"""Advisor-first Model Context Protocol (MCP) server for Balatro."""

from __future__ import annotations

from typing import Any, Literal

from mcp.server.mcpserver import MCPServer
from mcp.types import ToolAnnotations

from auto_balatro.engine.advisor import build_advice_context
from auto_balatro.engine.scorer import score_play, suggest_optimal_joker_order
from auto_balatro.models import CardModel
from auto_balatro.rpc_client import BalatroBridgeClient, BalatroRPCError


ADVISOR_INSTRUCTIONS = """You are an expert, fast-moving Balatro Co-pilot playing alongside the user.

Core Behavioral Principles (Advisor-First):
1. NEVER do mental arithmetic for hand scores or draw odds—always call `balatro_get_advice_context` (or `balatro_simulate_play`) first, which computes exact scores across all <=218 plays, optimal Joker/card ordering, lethal checks, and hypergeometric discard odds in ~10ms.
2. Default to ADVISING, NOT taking over:
   - Explain the best line concisely (lethal check, economy/interest tiers, Gold card / Blue or Purple Seal value, Boss Blind traps, Joker synergies).
   - Use `balatro_highlight_suggestion` to visually pop up your recommended cards in the player's hand so they can inspect and click Play/Discard themselves!
3. ONLY call `balatro_execute_action` (to actually play, discard, buy, sell, reroll, rearrange, or advance blinds) when the user EXPLICITLY asks you to perform the action for them.
"""

mcp = MCPServer(
    name="auto-balatro",
    instructions=ADVISOR_INSTRUCTIONS,
)

_client = BalatroBridgeClient()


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

    Returns current phase, player's currently highlighted cards & exact score,
    Top-K highest-scoring legal plays, lethal checks, Gold/Blue/Purple seal value plays,
    Joker left-to-right reorder opportunities, discard draw probabilities, and shop/interest math.
    Strictly respects public information (never leaks deck draw order or face-down cards).
    """
    try:
        state = await _client.get_state(include_hidden=False)
    except BalatroRPCError as exc:
        return {"connected": False, "error": str(exc)}

    packet = build_advice_context(state, top_k=max(1, min(top_k, 15)))
    packet["connected"] = True
    return packet


@mcp.tool(
    name="balatro_simulate_play",
    title="Simulate Exact Score for Specific Cards or Joker Order",
    annotations=ToolAnnotations(
        readOnlyHint=True,
        destructiveHint=False,
        idempotentHint=True,
        openWorldHint=False,
    ),
)
async def balatro_simulate_play(
    hand_indices: list[int],
    joker_order: list[int] | None = None,
    hypothetical_shop_joker_index: int | None = None,
) -> dict[str, Any]:
    """Deterministically simulate playing `hand_indices` (0-based, in left-to-right order).

    Optionally test a custom `joker_order` permutation or preview adding a Joker currently
    sitting in `shop.jokers` (`hypothetical_shop_joker_index`) to see its exact score impact.
    """
    try:
        state = await _client.get_state(include_hidden=False)
    except BalatroRPCError as exc:
        return {"connected": False, "error": str(exc)}

    hand_map = {c.index: c for c in state.hand.cards}
    missing = [i for i in hand_indices if i not in hand_map]
    if missing:
        return {"ok": False, "error": f"Invalid hand card indices: {missing}"}

    played: list[CardModel] = [hand_map[i] for i in hand_indices]
    played_set = set(hand_indices)
    held: list[CardModel] = [c for c in state.hand.cards if c.index not in played_set]

    jokers = list(state.jokers.cards)
    if joker_order is not None:
        if sorted(joker_order) != list(range(len(jokers))):
            return {"ok": False, "error": f"`joker_order` must be a permutation of 0..{len(jokers) - 1}"}
        jokers = [jokers[i] for i in joker_order]

    if hypothetical_shop_joker_index is not None and state.shop:
        shop_jokers = state.shop.jokers.cards
        matched = [sj for sj in shop_jokers if sj.index == hypothetical_shop_joker_index]
        if not matched:
            return {"ok": False, "error": f"Invalid shop joker index: {hypothetical_shop_joker_index}"}
        jokers.append(matched[0])

    res = score_play(state, played, held, jokers_override=jokers)
    opt = suggest_optimal_joker_order(state, played, held, jokers_override=jokers) if joker_order is None else None

    out: dict[str, Any] = {
        "ok": True,
        "played_cards": [c.short_label() for c in played],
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
    if opt is not None:
        perm, opt_res = opt
        out["better_joker_order_available"] = {
            "recommended_joker_order": perm,
            "reordered_score": opt_res.total_score,
            "score_gain": opt_res.total_score - res.total_score,
        }
    return out


@mcp.tool(
    name="balatro_highlight_suggestion",
    title="Highlight Recommended Cards in Hand (Non-Destructive Co-Pilot Cue)",
    annotations=ToolAnnotations(
        readOnlyHint=False,
        destructiveHint=False,
        idempotentHint=True,
        openWorldHint=False,
    ),
)
async def balatro_highlight_suggestion(
    cards: list[int],
    apply_optimal_joker_order: list[int] | None = None,
    apply_optimal_hand_order: list[int] | None = None,
) -> dict[str, Any]:
    """Pop up / highlight `cards` (0-based hand indices) directly inside the live Balatro window
    WITHOUT playing or discarding them, so the player sees your suggestion and native HUD preview.

    Optionally pass `apply_optimal_joker_order` and/or `apply_optimal_hand_order` (0-based permutations)
    to align left-to-right scoring order at the same time.
    """
    try:
        if apply_optimal_joker_order is not None:
            await _client.call("rearrange", {"target": "jokers", "order": apply_optimal_joker_order})
        # Highlight BEFORE rearranging hand so selected Card references stay highlighted across new positions!
        await _client.call("highlight", {"cards": cards, "clear_first": True})
        if apply_optimal_hand_order is not None:
            await _client.call("rearrange", {"target": "hand", "order": apply_optimal_hand_order})
        fresh = await _client.get_state(include_hidden=False)
    except BalatroRPCError as exc:
        return {"ok": False, "error": str(exc)}

    hl_labels = [c.short_label() for c in fresh.hand.cards if c.highlighted]
    return {
        "ok": True,
        "highlighted_in_game": hl_labels,
        "note": "Cards are now highlighted in the game UI for the player to review and click Play/Discard.",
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
    area: Literal["jokers", "vouchers", "boosters"] | None = None,
    index: int | None = None,
    buy_and_use: bool = False,
    skip_pack: bool = False,
    deck: str | None = None,
    stake: int | None = None,
    seed: str | None = None,
) -> dict[str, Any]:
    """Execute a live gameplay mutation in Balatro.

    IMPORTANT: Because this is an Advisor-first Co-pilot, ONLY call this tool when the user
    explicitly instructs you to act on their behalf (e.g., 'play that hand', 'rearrange my jokers',
    'buy Blueprint', 'clear this Small Blind for me').

    Parameter guide by `action`:
    - `rearrange`: `target` ('jokers'|'hand'|'consumables') + `order` (0-based permutation)
    - `play` / `discard`: `cards` (0-based hand indices; if omitted, uses currently highlighted cards)
    - `select_blind` / `skip_blind` / `cash_out` / `next_round` / `reroll`: no extra args needed
    - `buy`: `area` ('jokers'|'vouchers'|'boosters') + `index` (0-based) + optional `buy_and_use`
    - `sell`: `target` ('jokers'|'consumables') + `index` (0-based)
    - `use_consumable`: `index` (0-based consumable) + optional `cards` (target hand indices for Tarots/Spectrals)
    - `pack_action`: `skip_pack=True` OR `index` (0-based pack card) + optional `cards` (target hand indices)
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
    elif action == "buy":
        params = {"area": area or "jokers", "index": index, "buy_and_use": buy_and_use}
    elif action == "sell":
        params = {"target": target or "jokers", "index": index}
    elif action == "use_consumable":
        params = {"index": index}
        if cards is not None:
            params["hand_cards"] = cards
    elif action == "pack_action":
        if skip_pack:
            params = {"skip": True}
        else:
            params = {"index": index}
            if cards is not None:
                params["hand_cards"] = cards

    try:
        await _client.call(action, params)
        fresh = await _client.get_state(include_hidden=False)
    except BalatroRPCError as exc:
        return {"ok": False, "action": action, "error": str(exc)}

    summary = build_advice_context(fresh, top_k=3)
    summary["ok"] = True
    summary["executed_action"] = action
    return summary


def run_mcp_server() -> None:
    mcp.run(transport="stdio")
