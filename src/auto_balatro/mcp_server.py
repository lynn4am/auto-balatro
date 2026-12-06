"""Advisor-first Model Context Protocol (MCP) server for Balatro."""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any, Literal

from mcp.server.mcpserver import MCPServer
from mcp.types import ToolAnnotations

from auto_balatro.audit import compute_play_prediction, evaluate_play_audit
from auto_balatro.engine.advisor import build_advice_context
from auto_balatro.engine.scorer import build_representative_hand, score_play, suggest_optimal_joker_order
from auto_balatro.models import CardModel, GameStateModel, RANK_ORDER
from auto_balatro.rpc_client import BalatroBridgeClient, BalatroRPCError


EXPECTED_BRIDGE_SCHEMA_VERSION = 5
_PKG_DIR = Path(__file__).resolve().parent


def _latest_python_mtime() -> float:
    latest = 0.0
    for p in _PKG_DIR.rglob("*.py"):
        try:
            mt = p.stat().st_mtime
            if mt > latest:
                latest = mt
        except OSError:
            pass
    return latest


_BOOT_PY_MTIME = _latest_python_mtime()


def _detect_staleness(state: GameStateModel) -> dict[str, str]:
    warnings: dict[str, str] = {}
    if _latest_python_mtime() > _BOOT_PY_MTIME + 0.01:
        warnings["stale_mcp_warning"] = (
            "Python source files under src/auto_balatro/ were modified on disk after this MCP server started. "
            "Restart the MCP server/session to pick up the latest engine fixes."
        )
    if (state.bridge_schema_version or 0) < EXPECTED_BRIDGE_SCHEMA_VERSION:
        warnings["stale_bridge_warning"] = (
            f"Balatro is running Lua bridge schema v{state.bridge_schema_version or 1} "
            f"(expected v{EXPECTED_BRIDGE_SCHEMA_VERSION}). Restart Balatro to load the latest Lua bridge fixes."
        )
    return warnings


ADVISOR_INSTRUCTIONS = """You are an expert, fast-moving Balatro Co-pilot playing alongside the user.

Core Behavioral Principles (Advisor-First):
1. NEVER do mental arithmetic for hand scores or draw odds—always call `balatro_get_advice_context` (or `balatro_simulate_play`) first, which computes exact scores across all legal plays, optimal Joker/card ordering, lethal checks, multi-hand pace, and hypergeometric discard odds in ~5–15ms.
2. Default to ADVISING, NOT taking over:
   - Explain the best line concisely (lethal check, economy/interest tiers, Gold card / Blue or Purple Seal value, Boss Blind hazards, Joker synergies).
   - Use `balatro_highlight_suggestion` with `intent="play"` (blue), `intent="discard"` (red), or `intent="buy"` on Shop/Pack `target_area` (`shop_jokers`, `shop_vouchers`, `shop_boosters`, `pack`) so the player sees unambiguous native highlights and floating pixel cues without switching focus back to count card slots.
3. ONLY call `balatro_execute_action` when the user EXPLICITLY asks you to act for them, respecting Checkpointed Autopilot tiers:
   - Single-Blind Autopilot: finish the current blind and pause at Round Eval / Shop.
   - Per-Ante Cruise (default for multi-round autopilot): cruise through each Ante, keeping routine transition plays/discards/waits silent in chat (relying on concise in-game `toast_text` for visual narration). Only write chat updates for: (1) concise 2-line post-Boss Ante summaries, (2) major Shop build pivots/purchases, and (3) mandatory Smart Pauses or `low_fps_warning` alerts.
   - Mandatory Smart Pause: whenever `smart_pause_triggers` is non-empty (S-tier Joker with full slots, Spectral Pack, build-counter Boss Blind, Boss-prep Shop power gap, scarce Glass shatter risk, survival danger, or Obelisk/Ride the Bus/The Ox hazard), STOP and present a crisp 2-option decision to the user before proceeding.
   - Use atomic `joker_order` / `hand_order` + short `toast_text` directly on `play` / `discard` / `use_consumable`, and pass `auto_cash_out=True` on lethal `play` calls when no end-of-round detour is needed to land directly in Shop in one tool call!
"""

mcp = MCPServer(
    name="auto-balatro",
    instructions=ADVISOR_INSTRUCTIONS,
)

_client = BalatroBridgeClient()


def _parse_synthetic_card(spec: str, idx: int) -> CardModel:
    """Parse shorthand card like 'AS', 'KH(glass/RedSeal)', '5C(steel)', 'Stone'."""
    s = spec.strip()
    mods: list[str] = []
    if "(" in s and s.endswith(")"):
        base_part, mod_part = s.split("(", 1)
        s = base_part.strip()
        mods = [m.strip().lower() for m in mod_part[:-1].split("/") if m.strip()]

    enhancement: str | None = None
    edition: str | None = None
    seal: str | None = None
    for m in mods:
        if m in ("glass", "steel", "gold", "mult", "bonus", "wild", "lucky", "stone"):
            enhancement = f"m_{m}"
        elif m in ("foil", "holo", "polychrome", "negative"):
            edition = m
        elif m.endswith("seal"):
            seal = m[:-4].capitalize()

    if s.lower() == "stone":
        return CardModel(index=idx, key="m_stone", set="Enhanced", enhancement="m_stone", edition=edition, seal=seal)

    m_card = re.match(r"^(10|[2-9TJQKA])([HDCS♥♦♣♠])$", s, re.IGNORECASE)
    if not m_card:
        raise ValueError(f"Cannot parse synthetic card '{spec}' (expected e.g. 'AS', 'KH(glass/RedSeal)', '5C(steel)')")
    r_raw, suit_raw = m_card.group(1).upper(), m_card.group(2).upper()
    rank = "T" if r_raw == "10" else r_raw
    suit_map = {"♥": "H", "♦": "D", "♣": "C", "♠": "S", "H": "H", "D": "D", "C": "C", "S": "S"}
    suit = suit_map[suit_raw]
    return CardModel(
        index=idx,
        key=enhancement or "c_base",
        set="Enhanced" if enhancement else "Default",
        rank=rank,
        suit=suit,
        rank_id=RANK_ORDER[rank],
        enhancement=enhancement,
        edition=edition,
        seal=seal,
    )


@mcp.tool(
    name="balatro_get_advice_context",
    title="Get Balatro Live State & Pre-Computed Tactical Analysis",
    annotations=ToolAnnotations(
        readOnlyHint=True,
        destructiveHint=False,
        idempotentHint=True,
        openWorldHint=False,
    ),
)
async def balatro_get_advice_context(top_k: int = 5) -> dict[str, Any]:
    """Read the live Balatro run and run <15ms exact combinatorial analysis.

    Returns current phase (including WIN_SCREEN for Ante 8 victory overlay), player's currently
    highlighted cards & exact score, Top-K highest-scoring legal plays (supporting 12+ card hands),
    lethal checks, Gold/Blue/Purple seal value plays, Joker & hand reorder opportunities,
    high-ante value-card fishing + poker hand discard odds, The Fool memory, and unordered deck_summary.
    """
    try:
        state = await _client.get_state(include_hidden=False)
    except BalatroRPCError as exc:
        return {"connected": False, "error": str(exc)}

    packet = build_advice_context(state, top_k=max(1, min(top_k, 15)))
    packet["connected"] = True
    packet.update(_detect_staleness(state))
    return packet


@mcp.tool(
    name="balatro_simulate_play",
    title="Simulate Exact Score for Specific Cards, Joker Order, or Shop/Pack Joker Swap",
    annotations=ToolAnnotations(
        readOnlyHint=True,
        destructiveHint=False,
        idempotentHint=True,
        openWorldHint=False,
    ),
)
async def balatro_simulate_play(
    hand_indices: list[int] | None = None,
    joker_order: list[int] | None = None,
    hypothetical_shop_joker_index: int | None = None,
    hypothetical_pack_joker_index: int | None = None,
    replace_joker_index: int | None = None,
    synthetic_hand: list[str] | None = None,
    synthetic_held: list[str] | None = None,
    assume_repeat_hand: bool = False,
) -> dict[str, Any]:
    """Deterministically simulate playing a hand, swapping a Shop/Pack Joker, or selling a Joker.

    - In SELECTING_HAND: pass `hand_indices` (0-based left-to-right).
    - In SHOP / BUFFOON_PACK / BLIND_SELECT (when `G.hand` is empty): omit `hand_indices` to auto-generate
      a representative hand from your primary upgraded poker hand & deck, OR pass `synthetic_hand`
      (e.g. `["KS(glass)", "KH(glass)"]`) and optional `synthetic_held` (e.g. `["KC(steel)"]`).
    - Swap or pure-sell simulation:
      - Pass `hypothetical_shop_joker_index` or `hypothetical_pack_joker_index`, optionally combined with
        `replace_joker_index`, to compare buying/replacing a Joker (automatically adjusts virtual Joker slots
        for Negative-edition Jokers so `Joker Stencil` stays exact!).
      - Pass ONLY `replace_joker_index` (without any `hypothetical_*` index) to simulate purely selling that
        Joker — ideal for checking `Joker Stencil` (+1X per empty slot) or `Verdant Leaf`!
    - Outside SELECTING_HAND, `Card Sharp` defaults to first-hand scoring (`assume_repeat_hand=False`) so
      stale `played_this_round` from the previous blind never skews comparisons, and automatically reports
      `card_sharp_repeat_score` alongside when `Card Sharp` is present.
    """
    try:
        state = await _client.get_state(include_hidden=False)
    except BalatroRPCError as exc:
        return {"connected": False, "error": str(exc)}

    hand_note: str | None = None
    if synthetic_hand is not None:
        try:
            played = [_parse_synthetic_card(s, i) for i, s in enumerate(synthetic_hand)]
            held = [_parse_synthetic_card(s, 10 + i) for i, s in enumerate(synthetic_held or [])]
        except ValueError as exc:
            return {"ok": False, "error": str(exc)}
    elif hand_indices is not None:
        hand_map = {c.index: c for c in state.hand.cards}
        missing = [i for i in hand_indices if i not in hand_map]
        if missing:
            return {"ok": False, "error": f"Invalid hand card indices: {missing}"}
        played = [hand_map[i] for i in hand_indices]
        played_set = set(hand_indices)
        held = [c for c in state.hand.cards if c.index not in played_set]
    elif state.hand.cards:
        # Default to highlighted cards if any, otherwise first 2 cards
        hl = [c for c in state.hand.cards if c.highlighted]
        played = hl if hl else state.hand.cards[: min(2, len(state.hand.cards))]
        played_ids = {id(c) for c in played}
        held = [c for c in state.hand.cards if id(c) not in played_ids]
    else:
        played, held, hand_note = build_representative_hand(state)

    base_jokers = list(state.jokers.cards)
    jokers = list(base_jokers)

    candidate_joker: CardModel | None = None
    if hypothetical_shop_joker_index is not None:
        if not state.shop:
            return {"ok": False, "error": "Not currently in SHOP phase"}
        matched = [sj for sj in state.shop.jokers.cards if sj.index == hypothetical_shop_joker_index]
        if not matched:
            return {"ok": False, "error": f"Invalid shop joker index: {hypothetical_shop_joker_index}"}
        candidate_joker = matched[0]
    elif hypothetical_pack_joker_index is not None:
        if not state.pack:
            return {"ok": False, "error": "No booster pack is currently open"}
        matched = [pj for pj in state.pack.cards if pj.index == hypothetical_pack_joker_index]
        if not matched:
            return {"ok": False, "error": f"Invalid pack joker index: {hypothetical_pack_joker_index}"}
        candidate_joker = matched[0]

    replaced_joker: CardModel | None = None
    replaced_name: str | None = None
    if replace_joker_index is not None:
        if not (0 <= replace_joker_index < len(jokers)):
            return {"ok": False, "error": f"Invalid replace_joker_index: {replace_joker_index}"}
        replaced_joker = jokers[replace_joker_index]
        replaced_name = replaced_joker.name
        if candidate_joker is not None:
            jokers[replace_joker_index] = candidate_joker
        else:
            jokers.pop(replace_joker_index)
    elif candidate_joker is not None:
        jokers.append(candidate_joker)

    # Adjust virtual Joker slot limit for Negative-edition additions/removals (keeps Joker Stencil exact!)
    limit_delta = (1 if (candidate_joker is not None and candidate_joker.edition == "negative") else 0) - (
        1 if (replaced_joker is not None and replaced_joker.edition == "negative") else 0
    )
    sim_joker_limit = max(0, state.jokers.limit + limit_delta)

    if joker_order is not None:
        if sorted(joker_order) != list(range(len(jokers))):
            return {"ok": False, "error": f"`joker_order` must be a permutation of 0..{len(jokers) - 1}"}
        jokers = [jokers[i] for i in joker_order]

    cs_override: bool | None = assume_repeat_hand if state.phase != "SELECTING_HAND" else None

    res = score_play(
        state,
        played,
        held,
        jokers_override=jokers,
        joker_limit_override=sim_joker_limit,
        card_sharp_active_override=cs_override,
    )
    opt = (
        suggest_optimal_joker_order(
            state,
            played,
            held,
            jokers_override=jokers,
            joker_limit_override=sim_joker_limit,
            card_sharp_active_override=cs_override,
        )
        if joker_order is None
        else None
    )

    out: dict[str, Any] = {
        "ok": True,
        "played_cards": [c.short_label() for c in played],
        "held_cards": [c.short_label() for c in held],
        "allowed": res.allowed,
        "disallow_reason": res.disallow_reason,
        "hand_type": res.hand_type,
        "hand_level": res.hand_level,
        "chips": res.chips,
        "mult": res.mult,
        "exact_score": res.total_score,
        "expected_score": res.expected_score,
        "rng_notes": res.rng_notes,
        "end_of_round_gold_dollars": res.end_of_round_gold_dollars,
    }
    if res.played_dollars != 0:
        out["played_dollars"] = res.played_dollars
    if res.expected_played_dollars != float(res.played_dollars):
        out["expected_played_dollars"] = res.expected_played_dollars
    if res.warnings:
        out["warnings"] = res.warnings
    if hand_note:
        out["hand_note"] = hand_note

    # When simulating outside combat with Card Sharp, automatically report repeat-hand score alongside first-hand score!
    has_card_sharp = any((not j.debuff and not j.hidden and j.key == "j_card_sharp") for j in jokers)
    if has_card_sharp and state.phase != "SELECTING_HAND" and not assume_repeat_hand:
        rep_res = score_play(
            state,
            played,
            held,
            jokers_override=jokers,
            joker_limit_override=sim_joker_limit,
            card_sharp_active_override=True,
        )
        rep_opt = (
            suggest_optimal_joker_order(
                state,
                played,
                held,
                jokers_override=jokers,
                joker_limit_override=sim_joker_limit,
                card_sharp_active_override=True,
            )
            if joker_order is None
            else None
        )
        out["card_sharp_repeat_score"] = rep_res.total_score
        if rep_opt is not None:
            out["card_sharp_repeat_optimal_score"] = rep_opt[1].total_score

    if opt is not None:
        perm, opt_res = opt
        out["better_joker_order_available"] = {
            "recommended_joker_order": perm,
            "recommended_joker_names": [jokers[i].name for i in perm],
            "reordered_score": opt_res.total_score,
            "score_gain": opt_res.total_score - res.total_score,
        }

    # Include Before vs. After comparison whenever simulating a Joker addition, swap, or pure sell!
    if candidate_joker is not None or replace_joker_index is not None:
        base_res = score_play(
            state,
            played,
            held,
            jokers_override=base_jokers,
            joker_limit_override=state.jokers.limit,
            card_sharp_active_override=cs_override,
        )
        base_opt = suggest_optimal_joker_order(
            state,
            played,
            held,
            jokers_override=base_jokers,
            joker_limit_override=state.jokers.limit,
            card_sharp_active_override=cs_override,
        )
        base_best = base_opt[1].total_score if base_opt else base_res.total_score
        sim_best = opt[1].total_score if opt else res.total_score
        out["swap_comparison"] = {
            "replaced_joker": replaced_name,
            "added_joker": candidate_joker.name if candidate_joker else None,
            "baseline_score": base_res.total_score,
            "baseline_optimal_score": base_best,
            "simulated_score": res.total_score,
            "simulated_optimal_score": sim_best,
            "optimal_score_delta": sim_best - base_best,
            "optimal_score_ratio": round(sim_best / base_best, 3) if base_best > 0 else None,
        }

    return out


@mcp.tool(
    name="balatro_highlight_suggestion",
    title="Highlight Recommended Cards in Hand, Shop, or Pack (Non-Destructive Co-Pilot Cue)",
    annotations=ToolAnnotations(
        readOnlyHint=False,
        destructiveHint=False,
        idempotentHint=True,
        openWorldHint=False,
    ),
)
async def balatro_highlight_suggestion(
    cards: list[int],
    intent: Literal["play", "discard", "buy"] = "play",
    target_area: Literal["hand", "shop_jokers", "shop_vouchers", "shop_boosters", "pack"] = "hand",
    apply_optimal_joker_order: list[int] | None = None,
    apply_optimal_hand_order: list[int] | None = None,
    toast_text: str | None = None,
) -> dict[str, Any]:
    """Visually highlight recommended cards inside the live Balatro window WITHOUT ending the turn.

    - In `target_area="hand"` (default): pops up cards + native `juice_up()` + color-coded pixel cue
      (`intent="play"` -> Blue; `intent="discard"` -> Red), eliminating play-vs-discard misclicks.
    - In `target_area="shop_jokers"|"shop_vouchers"|"shop_boosters"|"pack"`: selects the recommended
      item (`card:highlight(true)` so its native BUY/USE button stays visible) + gold cue.
    - Optionally pass `apply_optimal_joker_order`, `apply_optimal_hand_order`, and a short `toast_text`
      (<= 30 chars) in one atomic call.
    """
    rpc_params: dict[str, Any] = {
        "cards": cards,
        "intent": intent,
        "target_area": target_area,
        "clear_first": True,
    }
    if apply_optimal_joker_order is not None:
        rpc_params["joker_order"] = apply_optimal_joker_order
    if apply_optimal_hand_order is not None:
        rpc_params["hand_order"] = apply_optimal_hand_order
    if toast_text is not None:
        rpc_params["toast_text"] = toast_text

    try:
        await _client.call("highlight", rpc_params)
        fresh = await _client.get_state(include_hidden=False)
    except BalatroRPCError as exc:
        return {"ok": False, "error": str(exc)}

    if target_area == "hand":
        hl_labels = [c.short_label() for c in fresh.hand.cards if c.highlighted]
        note = (
            "Cards highlighted in hand (DISCARD intent — red cue) for player review."
            if intent == "discard"
            else "Cards highlighted in hand (PLAY intent — blue cue) for player review."
        )
    elif target_area == "pack" and fresh.pack:
        hl_labels = [c.short_label() for c in fresh.pack.cards if c.highlighted]
        note = "Recommended Booster Pack card highlighted with native USE/SELECT cue."
    elif fresh.shop:
        area_obj = (
            fresh.shop.jokers
            if target_area == "shop_jokers"
            else (fresh.shop.vouchers if target_area == "shop_vouchers" else fresh.shop.boosters)
        )
        hl_labels = [c.short_label() for c in area_obj.cards if c.highlighted]
        note = f"Recommended Shop item highlighted in `{target_area}` with native BUY cue."
    else:
        hl_labels = []
        note = "Highlight cue sent."

    return {
        "ok": True,
        "target_area": target_area,
        "intent": intent,
        "highlighted_in_game": hl_labels,
        "note": note,
    }


@mcp.tool(
    name="balatro_execute_action",
    title="Execute Gameplay Action (Only When Explicitly Requested by Player)",
    annotations=ToolAnnotations(
        readOnlyHint=False,
        destructiveHint=True,
        idempotentHint=False,
        openWorldHint=False,
    ),
)
async def balatro_execute_action(
    action: Literal[
        "start_run",
        "rearrange",
        "play",
        "discard",
        "select_blind",
        "skip_blind",
        "reroll_boss",
        "continue_endless",
        "cash_out",
        "next_round",
        "reroll",
        "buy",
        "sell",
        "use_consumable",
        "pack_action",
    ],
    cards: list[int] | None = None,
    target: Literal["jokers", "hand", "consumables"] | None = None,
    order: list[int] | None = None,
    joker_order: list[int] | None = None,
    hand_order: list[int] | None = None,
    area: Literal["jokers", "vouchers", "boosters"] | None = None,
    index: int | None = None,
    buy_and_use: bool = False,
    auto_cash_out: bool = False,
    skip_pack: bool = False,
    deck: str | None = None,
    stake: int | None = None,
    seed: str | None = None,
    toast_text: str | None = None,
) -> dict[str, Any]:
    """Execute a live gameplay mutation in Balatro.

    IMPORTANT: Because this is an Advisor-first Co-pilot, ONLY call this tool when the user
    explicitly instructs you to act on their behalf (e.g., 'play that hand', 'rearrange my jokers',
    'buy Blueprint', 'reroll the Boss Blind', 'enter endless mode', 'cruise through this Ante').

    Parameter guide by `action`:
    - `start_run`: optional `deck` (e.g. 'b_red'), `stake` (1..8), `seed`
    - `rearrange`: `target` ('jokers'|'hand'|'consumables') + `order` (0-based permutation)
    - `play` / `discard`: `cards` (0-based hand indices; if omitted, uses currently highlighted cards),
      plus optional atomic `joker_order`, `hand_order`, `toast_text`, and (on `play`) `auto_cash_out=True`
      to seamlessly collect rewards and land directly in SHOP on lethal clears (automatically pauses at
      Ante 8 `WIN_SCREEN` and preserves exact score auditing!).
      For `play`, passing non-ascending indices like `[3, 2]` automatically aligns their left-to-right `T.x`
      order so card `3` triggers first (critical for Hanging Chad / Photograph).
    - `select_blind` / `skip_blind` / `reroll_boss` / `continue_endless` / `cash_out` / `next_round` / `reroll`:
      no extra args needed (`reroll_boss` requires Director's Cut or Retcon voucher and $10 in BLIND_SELECT)
    - `buy`: `area` ('jokers'|'vouchers'|'boosters') + `index` (0-based) + optional `buy_and_use`
    - `sell`: `target` ('jokers'|'consumables') + `index` (0-based)
    - `use_consumable`: `index` (0-based consumable) + optional `cards` (target hand indices), `joker_order`,
      `hand_order`. For Death (`c_death`), pass `[victim_index, copy_source_index]` (left turns into right).
    - `pack_action`: `skip_pack=True` OR `index` (0-based pack card) + optional `cards` (target hand indices).
    - `toast_text`: optional short native pixel cue (<= 30 chars) floated non-blockingly inside Balatro.
    """
    params: dict[str, Any] = {}
    if action == "start_run":
        if deck is not None:
            params["deck"] = deck
        if stake is not None:
            params["stake"] = stake
        if seed is not None:
            params["seed"] = seed
    elif action == "rearrange":
        params = {"target": target, "order": order}
    elif action in ("play", "discard"):
        if cards is not None:
            params["cards"] = cards
        if joker_order is not None:
            params["joker_order"] = joker_order
        if hand_order is not None:
            params["hand_order"] = hand_order
        if action == "play" and auto_cash_out:
            params["auto_cash_out"] = True
    elif action == "buy":
        params = {"area": area or "jokers", "index": index, "buy_and_use": buy_and_use}
    elif action == "sell":
        params = {"target": target or "jokers", "index": index}
    elif action == "use_consumable":
        params = {"index": index}
        if cards is not None:
            params["hand_cards"] = cards
        if joker_order is not None:
            params["joker_order"] = joker_order
        if hand_order is not None:
            params["hand_order"] = hand_order
    elif action == "pack_action":
        if skip_pack:
            params = {"skip": True}
        else:
            params = {"index": index}
            if cards is not None:
                params["hand_cards"] = cards

    if toast_text is not None:
        params["toast_text"] = toast_text

    play_prediction = None
    try:
        if action == "play":
            pre_state = await _client.get_state(include_hidden=False)
            play_prediction = compute_play_prediction(
                pre_state, cards=cards, joker_order=joker_order, hand_order=hand_order
            )
        rpc_res = await _client.call(action, params)
        fresh = await _client.get_state(include_hidden=False)
    except BalatroRPCError as exc:
        return {"ok": False, "action": action, "error": str(exc)}

    summary = build_advice_context(fresh, top_k=3)
    summary["ok"] = True
    summary["executed_action"] = action
    if isinstance(rpc_res, dict) and rpc_res.get("settled") is False:
        summary["action_settled"] = False
        if rpc_res.get("warning"):
            summary["bridge_warning"] = str(rpc_res["warning"])
    if isinstance(rpc_res, dict) and rpc_res.get("auto_cashed_out") is True:
        summary["auto_cashed_out"] = True
    if action == "play":
        pre_cash_chips = (
            rpc_res.get("pre_cash_out_chips_scored")
            if isinstance(rpc_res, dict) and rpc_res.get("pre_cash_out_chips_scored") is not None
            else None
        )
        mismatch = evaluate_play_audit(
            play_prediction,
            fresh,
            chips_scored_override=int(pre_cash_chips) if pre_cash_chips is not None else None,
        )
        if mismatch is not None:
            summary["score_audit_mismatch"] = mismatch
    summary.update(_detect_staleness(fresh))
    return summary


def run_mcp_server() -> None:
    mcp.run(transport="stdio")
