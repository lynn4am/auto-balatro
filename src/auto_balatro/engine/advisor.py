"""Advisor briefing builder: enumerates all legal plays in <15ms and ranks strategic options."""

from __future__ import annotations

import math
import time
from typing import Any

from auto_balatro.engine.hand_eval import evaluate_poker_hand
from auto_balatro.engine.probabilities import compute_discard_outs, compute_economy_summary, is_value_hold_card
from auto_balatro.engine.scorer import (
    VANILLA_BLUEPRINT_INCOMPATIBLE,
    build_representative_hand,
    build_scoring_context,
    fast_reorder_score_probe,
    generate_candidate_plays,
    score_play,
    suggest_optimal_hand_order,
    suggest_optimal_joker_order,
)
from auto_balatro.models import CardModel, GameStateModel

S_TIER_SHOP_JOKERS: frozenset[str] = frozenset(
    {
        "j_blueprint",
        "j_brainstorm",
        "j_baron",
        "j_mime",
        "j_dna",
        "j_invisible",
        "j_triboulet",
        "j_perkeo",
        "j_yorick",
        "j_caino",
        "j_chicot",
    }
)

FACE_BUILD_JOKERS: frozenset[str] = frozenset(
    {
        "j_baron",
        "j_photograph",
        "j_sock_and_buskin",
        "j_triboulet",
        "j_smiley",
        "j_scary_face",
        "j_pareidolia",
        "j_shoot_the_moon",
        "j_midas_mask",
        "j_reserved_parking",
        "j_business",
        "j_faceless",
    }
)


RANK_ID_TO_LABEL: dict[int, str] = {
    2: "2",
    3: "3",
    4: "4",
    5: "5",
    6: "6",
    7: "7",
    8: "8",
    9: "9",
    10: "T",
    11: "J",
    12: "Q",
    13: "K",
    14: "A",
}


def _compute_hidden_rank_bounds(hand_cards: list[CardModel], sort_mode: str | None) -> dict[int, str]:
    """Compute public rank-range hints for face-down hand cards ONLY when hand is demonstrably rank-sorted (`desc`)."""
    if sort_mode not in (None, "desc") or not any(c.hidden for c in hand_cards):
        return {}

    visible_ranks = [
        (pos, c.effective_rank_id())
        for pos, c in enumerate(hand_cards)
        if not c.hidden and not c.is_stone and c.effective_rank_id() >= 2
    ]
    if not visible_ranks:
        return {}
    # Verify monotonic non-increasing rank order across visible cards (protects against manual drag or suit sort!)
    for i in range(len(visible_ranks) - 1):
        if visible_ranks[i][1] < visible_ranks[i + 1][1]:
            return {}

    bounds: dict[int, str] = {}
    for pos, c in enumerate(hand_cards):
        if not c.hidden:
            continue
        left_hi = next((r for p, r in reversed(visible_ranks) if p < pos), None)
        right_lo = next((r for p, r in visible_ranks if p > pos), None)
        if left_hi is not None and right_lo is not None:
            if right_lo == left_hi:
                bounds[c.index] = RANK_ID_TO_LABEL.get(left_hi, str(left_hi))
            else:
                bounds[c.index] = f"{RANK_ID_TO_LABEL.get(right_lo, str(right_lo))}..{RANK_ID_TO_LABEL.get(left_hi, str(left_hi))}"
        elif left_hi is not None:
            bounds[c.index] = f"<={RANK_ID_TO_LABEL.get(left_hi, str(left_hi))}"
        elif right_lo is not None:
            bounds[c.index] = f">={RANK_ID_TO_LABEL.get(right_lo, str(right_lo))}"
    return bounds


def _serialize_card_entry(c: CardModel, *, include_cost: bool = False) -> dict[str, Any]:
    """Serialize a Shop or Booster Pack card, always exposing rank/suit/label for playing cards."""
    entry: dict[str, Any] = {
        "index": c.index,
        "name": c.name,
        "key": c.key,
        "set": c.set,
    }
    if c.set in ("Default", "Enhanced") or (c.rank and c.suit):
        entry["label"] = c.short_label()
        entry["rank"] = c.rank
        entry["suit"] = c.suit
        if c.debuff:
            entry["debuff"] = True
    if include_cost:
        entry["cost"] = c.cost
    if c.enhancement:
        entry["enhancement"] = c.enhancement
    if c.edition:
        entry["edition"] = c.edition
    if c.seal:
        entry["seal"] = c.seal
    if c.rental:
        entry["rental"] = True
    if c.eternal:
        entry["eternal"] = True
    if c.perish_tally is not None:
        entry["perishable"] = c.perish_tally
    if c.effect_text:
        entry["effect"] = c.effect_text
    return entry


def _format_deck_summary(state: GameStateModel) -> dict[str, Any] | None:
    ds = state.full_deck_summary
    if ds is None:
        return None
    special_labels = [sc.short_label() for sc in ds.special_cards]
    out: dict[str, Any] = {
        "total_cards": ds.total_cards,
        "suit_counts": ds.suit_counts,
        "rank_counts": ds.rank_counts,
        "enhancement_counts": ds.enhancement_counts,
        "seal_counts": ds.seal_counts,
        "edition_counts": ds.edition_counts,
    }
    if special_labels:
        out["special_cards"] = special_labels[:40]
        if len(special_labels) > 40:
            out["special_cards_truncated"] = len(special_labels) - 40
    return out


def build_advice_context(state: GameStateModel, top_k: int = 5) -> dict[str, Any]:
    """Build a compact, pre-calculated Advisor packet for the MCP LLM Co-pilot."""
    t0 = time.perf_counter()

    effective_phase = "WIN_SCREEN" if state.win_screen_active else state.phase
    out: dict[str, Any] = {
        "phase": effective_phase,
        "ready_for_input": state.ready_for_input,
    }
    if state.fps is not None:
        out["fps"] = state.fps
        if state.fps < 10:
            out["low_fps_warning"] = (
                f"Balatro is throttled to ~{state.fps} FPS (likely occluded window / macOS App Nap). "
                "Uncover a corner of the Balatro window to restore 10-15x faster animations!"
            )

    if state.stage != "RUN":
        out["note"] = "Not currently inside an active Balatro run (on main menu or splash)."
        return out

    active_blind = state.blinds.active
    chips_scored = int(state.current_round.chips_scored)
    chips_target = int(active_blind.chips_target) if active_blind else 0
    chips_remaining = max(0, chips_target - chips_scored)
    free_cons_slots = max(0, (state.consumables.limit or 2) - state.consumables.count)

    status_block: dict[str, Any] = {
        "ante": state.run.ante,
        "round": state.run.round,
        "deck": state.run.deck_name or state.run.deck_key,
        "stake": state.run.stake,
        "hand_size": state.hand.limit or len(state.hand.cards),
        "hands_left": state.current_round.hands_left,
        "discards_left": state.current_round.discards_left,
        "chips_scored": chips_scored,
        "chips_target": chips_target,
        "chips_remaining_to_win": chips_remaining,
        "consumable_slots": f"{state.consumables.count}/{state.consumables.limit or 2}",
    }
    if state.run.used_vouchers:
        status_block["owned_vouchers"] = state.run.used_vouchers
    if state.run.active_tags:
        status_block["active_tags"] = [t.model_dump(exclude_none=True) for t in state.run.active_tags]
    if state.run.last_tarot_planet_key:
        status_block["last_tarot_planet"] = {
            "key": state.run.last_tarot_planet_key,
            "name": state.run.last_tarot_planet_name or state.run.last_tarot_planet_key,
        }
    out["status"] = status_block

    if active_blind and active_blind.name:
        out["active_blind"] = {
            "name": active_blind.name,
            "key": active_blind.key,
            "boss": active_blind.boss,
            "disabled": active_blind.disabled,
            "effect": active_blind.effect_text,
        }

    out["economy"] = compute_economy_summary(state)

    out["jokers"] = [
        {
            "index": j.index,
            "name": j.name,
            "key": j.key,
            "edition": j.edition,
            "sell_cost": j.sell_cost,
            "debuff": j.debuff,
            "rental": j.rental,
            "perishable": j.perish_tally,
            **(
                {"blueprint_compat": False}
                if (not j.blueprint_compat or j.key in VANILLA_BLUEPRINT_INCOMPATIBLE)
                else {}
            ),
            "effect": j.effect_text,
        }
        for j in state.jokers.cards
    ]
    out["joker_slots"] = f"{state.jokers.count}/{state.jokers.limit}"

    out["consumables"] = [
        {"index": c.index, "name": c.name, "key": c.key, "set": c.set, "effect": c.effect_text}
        for c in state.consumables.cards
    ]

    smart_pauses: list[str] = []

    # Phase-specific analysis
    if state.win_screen_active:
        out["note"] = (
            "Ante 8 Boss defeated! Victory overlay is open — use `continue_endless` "
            "(or click Endless Mode in game) to dismiss it and proceed to Round Eval / Endless."
        )
    elif state.phase == "SELECTING_HAND" and state.hand.cards:
        hand_cards = state.hand.cards
        ctx = build_scoring_context(state)

        hidden_bounds = _compute_hidden_rank_bounds(hand_cards, state.hand.sort_mode)
        out["hand"] = [
            {
                "index": c.index,
                "label": c.short_label(),
                "highlighted": c.highlighted,
                "forced_selection": c.forced_selection,
                "debuff": c.debuff,
                **({"rank_bounds": hidden_bounds[c.index]} if c.index in hidden_bounds else {}),
            }
            for c in hand_cards
        ]

        # 1. Score what the human currently has highlighted (in exact current left-to-right G.hand order)
        highlighted = [c for c in hand_cards if c.highlighted]
        if highlighted:
            held_now = [c for c in hand_cards if not c.highlighted]
            hl_res = score_play(state, highlighted, held_now, ctx=ctx)
            hl_entry: dict[str, Any] = {
                "cards": [c.short_label() for c in highlighted],
                "indices": [c.index for c in highlighted],
                "allowed": hl_res.allowed,
                "disallow_reason": hl_res.disallow_reason,
                "hand_type": hl_res.hand_type,
                "exact_score": hl_res.total_score,
                "expected_score": hl_res.expected_score,
                "lethal_this_hand": hl_res.allowed and (hl_res.total_score >= chips_remaining),
                "glass_cards_played": hl_res.glass_cards_played,
                **({"played_dollars": hl_res.played_dollars} if hl_res.played_dollars != 0 else {}),
                **(
                    {"expected_played_dollars": hl_res.expected_played_dollars}
                    if hl_res.expected_played_dollars != float(hl_res.played_dollars)
                    else {}
                ),
                "rng_notes": hl_res.rng_notes,
            }
            if hl_res.warnings:
                hl_entry["warnings"] = hl_res.warnings
            out["player_currently_highlighted"] = hl_entry

        # 2. Phase A: Enumerate legal subsets (100% exact up to 12 free cards; structure-aware for >12 cards)
        max_play = min(state.hand.highlighted_limit or 5, len(hand_cards))
        forced_cards = [c for c in hand_cards if c.forced_selection]
        play_subsets = generate_candidate_plays(
            hand_cards,
            max_play,
            forced_cards,
            four_fingers=ctx.four_fingers,
            smeared=ctx.smeared,
        )

        candidates: list[dict[str, Any]] = []
        for played in play_subsets:
            played_ids = {id(c) for c in played}
            held = [c for c in hand_cards if id(c) not in played_ids]
            ev_hand = evaluate_poker_hand(
                played,
                four_fingers=ctx.four_fingers,
                shortcut=ctx.shortcut,
                smeared=ctx.smeared,
                splash=ctx.splash,
            )
            res = score_play(state, played, held, ctx=ctx, ev_hand_override=ev_hand)
            if not res.allowed:
                continue
            fast_probe = fast_reorder_score_probe(state, played, held, ctx, base_ev=ev_hand)
            potential_score = max(res.total_score, fast_probe)
            effective_blue = min(res.blue_seal_triggers, free_cons_slots)
            is_lethal_raw = res.total_score >= chips_remaining
            net_dollars_raw = res.played_dollars + (res.end_of_round_gold_dollars if is_lethal_raw else 0)
            ev_dollars_raw = round(
                res.expected_played_dollars + (res.end_of_round_gold_dollars if is_lethal_raw else 0.0), 2
            )
            candidates.append(
                {
                    "indices": [c.index for c in played],
                    "cards": [c.short_label() for c in played],
                    "hand_type": res.hand_type,
                    "level": res.hand_level,
                    "chips": res.chips,
                    "mult": res.mult,
                    "exact_score": res.total_score,
                    "expected_score": res.expected_score,
                    "lethal": is_lethal_raw,
                    "glass_cards_played": res.glass_cards_played,
                    "end_of_round_gold_dollars": res.end_of_round_gold_dollars,
                    **({"played_dollars": res.played_dollars} if res.played_dollars != 0 else {}),
                    **(
                        {"expected_played_dollars": res.expected_played_dollars}
                        if res.expected_played_dollars != float(res.played_dollars)
                        else {}
                    ),
                    "blue_seal_planet_if_lethal": effective_blue if is_lethal_raw else 0,
                    "rng_notes": res.rng_notes,
                    **({"warnings": res.warnings} if res.warnings else {}),
                    "_potential_score": potential_score,
                    "_played_dollars": res.played_dollars,
                    "_ev_played_dollars": res.expected_played_dollars,
                    "_net_dollars": net_dollars_raw,
                    "_ev_dollars": ev_dollars_raw,
                    "_raw_blue_seals": res.blue_seal_triggers,
                    "_played_objs": played,
                    "_held_objs": held,
                }
            )

        # Rank by potential score, breaking ties by Glass safety and net played+held cash!
        candidates.sort(
            key=lambda x: (
                x["_potential_score"],
                x["exact_score"],
                -x["glass_cards_played"],
                x["_net_dollars"],
                x["_ev_dollars"],
                -len(x["indices"]),
            ),
            reverse=True,
        )

        # Deduplicate redundant dead-kicker variants while keeping Top-15 distinct lines for exact k! reorder refinement
        refine_pool: list[dict[str, Any]] = []
        seen_sigs: set[tuple[Any, ...]] = set()
        for c in candidates:
            sig = (
                c["hand_type"],
                c["_potential_score"],
                c["exact_score"],
                c["glass_cards_played"],
                c["_net_dollars"],
                c["_ev_dollars"],
            )
            if sig not in seen_sigs:
                seen_sigs.add(sig)
                refine_pool.append(c)
                if len(refine_pool) >= max(15, top_k + 5):
                    break

        if len(refine_pool) < top_k:
            used_idx_tuples = {tuple(x["indices"]) for x in refine_pool}
            for c in candidates:
                if tuple(c["indices"]) not in used_idx_tuples:
                    refine_pool.append(c)
                    if len(refine_pool) >= top_k:
                        break

        # 3. Phase B: Exact k! played-card + held-card permutation search on the Top-15 candidates (<2ms total!)
        for c in refine_pool:
            hand_opt = suggest_optimal_hand_order(state, c["indices"], ctx=ctx)
            if hand_opt is not None:
                h_perm, h_res = hand_opt
                c["requires_hand_rearrange"] = True
                c["reordered_score"] = h_res.total_score
                c["reordered_lethal"] = h_res.total_score >= chips_remaining
                c["recommended_hand_order"] = h_perm
                c["_effective_best"] = h_res.total_score
                if h_res.played_dollars != 0:
                    c["played_dollars"] = h_res.played_dollars
                c["_played_dollars"] = h_res.played_dollars
                c["_ev_played_dollars"] = h_res.expected_played_dollars
                is_l = c["reordered_lethal"]
                c["_net_dollars"] = h_res.played_dollars + (h_res.end_of_round_gold_dollars if is_l else 0)
                c["_ev_dollars"] = round(
                    h_res.expected_played_dollars + (h_res.end_of_round_gold_dollars if is_l else 0.0), 2
                )
            else:
                c["_effective_best"] = c["exact_score"]

        refine_pool.sort(
            key=lambda x: (
                x["_effective_best"],
                -x["glass_cards_played"],
                x["_net_dollars"],
                x["_ev_dollars"],
                -len(x["indices"]),
            ),
            reverse=True,
        )

        # Value-maximizing lethal line: avoid shattering Glass cards first, then maximize net cash (played + held) & Blue Seals!
        all_lethal = [
            c for c in candidates if c["lethal"]
        ] + [
            c for c in refine_pool if c.get("reordered_lethal") and not c["lethal"]
        ]
        lethal_value_play: dict[str, Any] | None = None
        if all_lethal and refine_pool:
            top0 = refine_pool[0]
            best_val = max(
                all_lethal,
                key=lambda x: (
                    -x["glass_cards_played"],
                    x["_played_dollars"] + x["end_of_round_gold_dollars"],
                    x["_ev_played_dollars"] + x["end_of_round_gold_dollars"],
                    x["blue_seal_planet_if_lethal"],
                    -len(x["indices"]),
                    x.get("reordered_score", x["exact_score"]),
                ),
            )
            top0_net_cash = top0["_played_dollars"] + top0["end_of_round_gold_dollars"]
            top0_ev_cash = top0["_ev_played_dollars"] + top0["end_of_round_gold_dollars"]
            best_net_cash = best_val["_played_dollars"] + best_val["end_of_round_gold_dollars"]
            best_ev_cash = best_val["_ev_played_dollars"] + best_val["end_of_round_gold_dollars"]
            if (
                best_val["glass_cards_played"] < top0["glass_cards_played"]
                or best_net_cash > top0_net_cash
                or best_ev_cash > top0_ev_cash + 0.01
                or best_val["blue_seal_planet_if_lethal"] > top0["blue_seal_planet_if_lethal"]
            ):
                lethal_value_play = {k: v for k, v in best_val.items() if not k.startswith("_")}
                lethal_value_play["total_lethal_dollars"] = best_net_cash
                if abs(best_ev_cash - best_net_cash) > 0.01:
                    lethal_value_play["expected_total_lethal_dollars"] = round(best_ev_cash, 2)

        # Joker & Hand reorder banners on the #1 play
        if refine_pool:
            top_cand = refine_pool[0]
            # Evaluate Joker ordering against the best hand arrangement for top_cand
            eval_played = top_cand["_played_objs"]
            eval_held = top_cand["_held_objs"]
            if top_cand.get("recommended_hand_order"):
                by_idx = {c.index: c for c in hand_cards}
                n_play = len(top_cand["indices"])
                eval_played = [by_idx[i] for i in top_cand["recommended_hand_order"][:n_play]]
                eval_held = [by_idx[i] for i in top_cand["recommended_hand_order"][n_play:]]
            base_for_joker = top_cand.get("reordered_score", top_cand["exact_score"])
            joker_opt = suggest_optimal_joker_order(state, eval_played, eval_held)
            if joker_opt is not None and joker_opt[1].total_score > base_for_joker:
                opt_perm, opt_res = joker_opt
                out["joker_reorder_opportunity"] = {
                    "current_best_score": base_for_joker,
                    "reordered_score": opt_res.total_score,
                    "score_gain": opt_res.total_score - base_for_joker,
                    "recommended_joker_order": opt_perm,
                    "recommended_joker_names": [state.jokers.cards[i].name for i in opt_perm],
                }

            if top_cand.get("requires_hand_rearrange"):
                out["hand_reorder_opportunity"] = {
                    "current_best_score": top_cand["exact_score"],
                    "reordered_score": top_cand["reordered_score"],
                    "score_gain": top_cand["reordered_score"] - top_cand["exact_score"],
                    "recommended_hand_order": top_cand["recommended_hand_order"],
                }

            # Multi-hand pace tracker
            best_possible = out.get("joker_reorder_opportunity", {}).get(
                "reordered_score", top_cand["_effective_best"]
            )
            hands_left = max(0, state.current_round.hands_left)
            avg_needed = math.ceil(chips_remaining / hands_left) if hands_left > 0 else chips_remaining
            hands_needed = math.ceil(chips_remaining / best_possible) if best_possible > 0 else 99
            if best_possible >= chips_remaining:
                pace_status = "lethal_now"
            elif best_possible >= avg_needed:
                pace_status = "on_pace"
            else:
                pace_status = "behind_pace"
            out["multi_hand_pace"] = {
                "hands_left": hands_left,
                "avg_chips_needed_per_hand": avg_needed,
                "best_play_score": best_possible,
                "hands_needed_at_current_best": hands_needed,
                "on_pace": best_possible >= avg_needed,
                "status": pace_status,
            }

            # Smart Pause triggers for SELECTING_HAND
            if hands_left == 1 and best_possible < chips_remaining:
                smart_pauses.append(
                    f"Survival danger: final hand and best play ({best_possible:,}) is short of target ({chips_remaining:,})."
                )
            if top_cand["glass_cards_played"] > 0:
                has_glass_free_lethal = (
                    lethal_value_play is not None and lethal_value_play.get("glass_cards_played", 1) == 0
                )
                total_glass_in_deck = (
                    state.full_deck_summary.enhancement_counts.get("m_glass", 0)
                    if state.full_deck_summary
                    else sum(1 for c in (*hand_cards, *state.deck_remaining.cards) if c.enhancement == "m_glass")
                )
                if not has_glass_free_lethal and total_glass_in_deck <= 2 and best_possible >= avg_needed:
                    smart_pauses.append(
                        f"Scarce Glass shatter risk: top play uses {top_cand['glass_cards_played']}/{max(1, total_glass_in_deck)} "
                        f"Glass card(s) with no Glass-free lethal alternative."
                    )
            for w in top_cand.get("warnings", []):
                if any(tok in w for tok in ("Obelisk resets", "Ride the Bus resets", "The Ox sets money to $0")):
                    smart_pauses.append(f"Hazard on top play: {w}")

        # Tactical notes (Purple Seals & Blue Seals vs Consumable slot capacity!)
        notes: list[str] = []
        purple_seals = [c.short_label() for c in hand_cards if c.seal == "Purple" and not c.debuff]
        if purple_seals and state.current_round.discards_left > 0:
            if free_cons_slots > 0:
                notes.append(
                    f"Purple Seal card(s) in hand {purple_seals}: discarding yields free Tarot ({free_cons_slots} consumable slot(s) free)."
                )
            else:
                notes.append(
                    f"Purple Seal card(s) in hand {purple_seals}, but consumable slots are FULL ({state.consumables.count}/{state.consumables.limit or 2}) — use or sell a consumable before discarding to claim the Tarot!"
                )
        blue_seals_in_hand = [c.short_label() for c in hand_cards if c.seal == "Blue" and not c.debuff]
        if blue_seals_in_hand and free_cons_slots == 0:
            notes.append(
                f"Blue Seal card(s) in hand {blue_seals_in_hand}, but consumable slots are FULL ({state.consumables.count}/{state.consumables.limit or 2}) — free a slot before winning the blind to receive the Planet card!"
            )
        if notes:
            out["tactical_notes"] = notes

        # Attach `max_cycle_variant` on non-lethal <5-card top plays (critical for 0-discard / Burglar deck cycling!)
        has_baron = state.has_joker("j_baron")
        has_shoot_moon = state.has_joker("j_shoot_the_moon")
        has_blackboard = state.has_joker("j_blackboard")
        top_slice = refine_pool[:top_k]
        for c in top_slice:
            if c["lethal"] or c.get("reordered_lethal") or len(c["indices"]) >= max_play:
                continue
            base_idx_set = set(c["indices"])
            best_cycle: dict[str, Any] | None = None
            best_cycle_key: tuple[int, int, int] = (0, 0, 0)
            for alt in candidates:
                if len(alt["indices"]) <= len(c["indices"]):
                    continue
                if (
                    alt["exact_score"] != c["exact_score"]
                    or alt["glass_cards_played"] > c["glass_cards_played"]
                    or alt["_net_dollars"] < c["_net_dollars"]
                    or alt["_raw_blue_seals"] < c["_raw_blue_seals"]
                ):
                    continue
                if not base_idx_set.issubset(alt["indices"]):
                    continue
                extras = [x for x in alt["_played_objs"] if x.index not in base_idx_set]
                if any(x.hidden or is_value_hold_card(x, has_baron, has_shoot_moon) for x in extras):
                    continue
                red_dump = (
                    sum(
                        1
                        for x in extras
                        if x.is_stone or not (x.matches_suit("S", ctx.smeared) or x.matches_suit("C", ctx.smeared))
                    )
                    if has_blackboard
                    else 0
                )
                ck = (len(extras), red_dump, -sum(x.effective_rank_id() for x in extras))
                if ck > best_cycle_key:
                    best_cycle_key = ck
                    best_cycle = {
                        "indices": alt["indices"],
                        "extra_junk_dumped": [x.short_label() for x in extras],
                        "cards_cycled": len(alt["indices"]),
                    }
            if best_cycle is not None:
                c["max_cycle_variant"] = best_cycle

        out["top_plays"] = [
            {k: v for k, v in c.items() if not k.startswith("_")} for c in top_slice
        ]
        if lethal_value_play:
            out["value_maximizing_lethal_play"] = lethal_value_play

        out["discard_analysis"] = compute_discard_outs(state)

    elif state.phase == "SHOP" and state.shop:
        out["shop"] = {
            "jokers_and_cards": [_serialize_card_entry(c, include_cost=True) for c in state.shop.jokers.cards],
            "vouchers": [_serialize_card_entry(c, include_cost=True) for c in state.shop.vouchers.cards],
            "boosters": [_serialize_card_entry(c, include_cost=True) for c in state.shop.boosters.cards],
        }
        top_hands = sorted(
            (
                {"hand": k, "level": v.level, "chips": v.chips, "mult": v.mult, "played": v.played}
                for k, v in state.poker_hands.items()
                if v.visible
            ),
            key=lambda x: (x["played"], x["level"]),
            reverse=True,
        )
        out["build_hand_levels"] = top_hands[:5]
        ds = _format_deck_summary(state)
        if ds:
            out["deck_summary"] = ds

        # Check Joker ordering right inside SHOP (catches newly bought +Mult Jokers appended right of XMult!)
        if 2 <= len(state.jokers.cards) <= 6:
            rep_played, rep_held, _ = build_representative_hand(state)
            cs_on = True if state.has_joker("j_card_sharp") else None
            base_shop_res = score_play(state, rep_played, rep_held, card_sharp_active_override=cs_on)
            shop_joker_opt = suggest_optimal_joker_order(
                state, rep_played, rep_held, card_sharp_active_override=cs_on
            )
            if shop_joker_opt is not None and shop_joker_opt[1].total_score > base_shop_res.total_score:
                s_perm, s_res = shop_joker_opt
                out["joker_reorder_opportunity"] = {
                    "current_best_score": base_shop_res.total_score,
                    "reordered_score": s_res.total_score,
                    "score_gain": s_res.total_score - base_shop_res.total_score,
                    "recommended_joker_order": s_perm,
                    "recommended_joker_names": [state.jokers.cards[i].name for i in s_perm],
                    "note": "Estimated on representative primary hand (order Jokers before next blind).",
                }

        # Boss-prep Shop readiness check (last Shop before Boss Blind: Big Blind defeated/skipped, Boss upcoming)
        choices = state.blinds.choices if isinstance(state.blinds.choices, dict) else {}
        big_status = (choices.get("big") or {}).get("status") if isinstance(choices.get("big"), dict) else None
        boss_info = choices.get("boss") if isinstance(choices.get("boss"), dict) else None
        if (
            boss_info
            and big_status in ("Defeated", "Skipped")
            and boss_info.get("status") != "Defeated"
            and int(boss_info.get("chips_target") or 0) > 0
        ):
            boss_key = str(boss_info.get("key") or "")
            boss_name = str(boss_info.get("name") or "Boss Blind")
            boss_target = int(boss_info["chips_target"])
            rp, rh, _ = build_representative_hand(state)
            r1 = score_play(state, rp, rh, card_sharp_active_override=False)
            opt1 = suggest_optimal_joker_order(state, rp, rh, card_sharp_active_override=False)
            s1 = opt1[1].total_score if opt1 else r1.total_score
            if state.has_joker("j_card_sharp") and boss_key != "bl_eye":
                r_rep = score_play(state, rp, rh, card_sharp_active_override=True)
                opt_rep = suggest_optimal_joker_order(state, rp, rh, card_sharp_active_override=True)
                s_rep = opt_rep[1].total_score if opt_rep else r_rep.total_score
            else:
                s_rep = s1
            base_hands = max(1, state.current_round.hands_left or 4)
            eff_hands = 1 if boss_key == "bl_needle" else (base_hands + (3 if state.has_joker("j_burglar") else 0))
            est_cap = s1 + max(0, eff_hands - 1) * s_rep
            ratio = round(est_cap / float(boss_target), 2)
            readiness: dict[str, Any] = {
                "boss": boss_name,
                "boss_key": boss_key,
                "target": boss_target,
                "est_round_capacity": est_cap,
                "ratio": ratio,
            }
            if ratio < 1.0:
                readiness["advisory"] = "Power deficit before Boss — prioritize scoring Jokers/Planets/rerolls over long-term vouchers!"
                smart_pauses.append(
                    f"Boss-prep power gap: estimated round capacity ({est_cap:,}) is below upcoming {boss_name} "
                    f"target ({boss_target:,}, {ratio:.2f}x) — prioritize scoring upgrades before leaving Shop."
                )
            elif ratio < 1.2:
                readiness["advisory"] = "Tight margin vs upcoming Boss (<1.2x) — favor immediate scoring power."
            out["upcoming_boss_readiness"] = readiness

        jokers_full = state.jokers.limit > 0 and state.jokers.count >= state.jokers.limit
        for sj in state.shop.jokers.cards:
            if sj.key in S_TIER_SHOP_JOKERS or sj.rarity == 4:
                if jokers_full and sj.edition != "negative":
                    smart_pauses.append(
                        f"S-tier Joker '{sj.name}' (${sj.cost}) in Shop while Joker slots are FULL "
                        f"({state.jokers.count}/{state.jokers.limit}) — decide what to sell or skip."
                    )
                else:
                    smart_pauses.append(
                        f"Run-defining Joker '{sj.name}' (${sj.cost}) appeared in Shop."
                    )
        for sb in state.shop.boosters.cards:
            if "spectral" in sb.key.lower() or "spectral" in sb.name.lower():
                smart_pauses.append(
                    f"Spectral Pack '{sb.name}' (${sb.cost}) in Shop — high-variance/destructive choices."
                )
        for sv in state.shop.vouchers.cards:
            if sv.key in ("v_hieroglyph", "v_petroglyph"):
                smart_pauses.append(
                    f"Ante-reset Voucher '{sv.name}' (${sv.cost}) in Shop — permanently trades -1 hand/discard for -1 Ante."
                )

    elif state.phase == "BLIND_SELECT":
        out["blinds_preview"] = state.blinds.choices
        out["blind_on_deck"] = state.blinds.blind_on_deck
        out["can_reroll_boss"] = state.blinds.can_reroll_boss
        if state.blinds.boss_rerolled:
            out["boss_rerolled"] = True
        ds = _format_deck_summary(state)
        if ds:
            out["deck_summary"] = ds

        boss_choice = state.blinds.choices.get("boss") if isinstance(state.blinds.choices, dict) else None
        if isinstance(boss_choice, dict):
            bkey = str(boss_choice.get("key") or "")
            boss_target = int(boss_choice.get("chips_target") or 0)
            reroll_hint = " (Boss Reroll available for $10!)" if state.blinds.can_reroll_boss else ""
            active_jkeys = {j.key for j in state.jokers.cards if not j.debuff}
            hand_limit = state.hand.limit or 8

            def _est_one_hand_score() -> int:
                rp, rh, _ = build_representative_hand(state)
                r0 = score_play(state, rp, rh, card_sharp_active_override=False)
                opt_j = suggest_optimal_joker_order(state, rp, rh, card_sharp_active_override=False)
                return opt_j[1].total_score if opt_j else r0.total_score

            if bkey == "bl_psychic" and hand_limit < 5:
                smart_pauses.append(
                    f"FATAL Boss Blind ahead: The Psychic requires 5 cards, but hand size is only {hand_limit}{reroll_hint}!"
                )
            elif bkey == "bl_plant" and (active_jkeys & FACE_BUILD_JOKERS):
                smart_pauses.append(
                    f"Build-counter Boss Blind ahead: The Plant debuffs all face cards{reroll_hint}."
                )
            elif bkey == "bl_eye" and "j_card_sharp" in active_jkeys:
                est1 = _est_one_hand_score()
                if boss_target <= 0 or est1 < boss_target:
                    smart_pauses.append(
                        f"Build-counter Boss Blind ahead: The Eye disables Card Sharp (no repeat hand types) "
                        f"and 1-hand estimate ({est1:,}) is below target ({boss_target:,}){reroll_hint}."
                    )
            elif bkey == "bl_ox" and state.run.dollars >= 15:
                mp = state.current_round.most_played_poker_hand or "most-played hand"
                smart_pauses.append(
                    f"Economy-wipe Boss Blind ahead: The Ox sets ${state.run.dollars} to $0 if you play {mp}{reroll_hint}."
                )
            elif bkey == "bl_needle" and state.blinds.blind_on_deck == "Boss":
                est1 = _est_one_hand_score()
                if boss_target <= 0 or est1 < int(boss_target * 1.5):
                    smart_pauses.append(
                        f"One-shot Boss Blind on deck: The Needle (1 hand only; 1-hand estimate {est1:,} vs target {boss_target:,}){reroll_hint}."
                    )
            elif bkey == "bl_final_leaf" and state.blinds.blind_on_deck == "Boss":
                smart_pauses.append(
                    f"Finisher Boss on deck: Verdant Leaf (debuffs all cards until 1 Joker is sold){reroll_hint}."
                )

    elif state.is_pack_phase and state.pack:
        out["pack"] = {
            "choices_remaining": state.pack.choices_remaining,
            "cards": [_serialize_card_entry(c, include_cost=False) for c in state.pack.cards],
        }
        if state.hand.cards:
            out["hand_targets"] = [
                {"index": c.index, "label": c.short_label(), "highlighted": c.highlighted}
                for c in state.hand.cards
            ]
        ds = _format_deck_summary(state)
        if ds:
            out["deck_summary"] = ds

        if state.phase == "SPECTRAL_PACK":
            smart_pauses.append(
                "Spectral Pack is open — high-variance/destructive cards inside (confirm pick or skip)."
            )
        elif state.phase == "BUFFOON_PACK":
            jokers_full = state.jokers.limit > 0 and state.jokers.count >= state.jokers.limit
            for pc in state.pack.cards:
                if (pc.key in S_TIER_SHOP_JOKERS or pc.rarity == 4) and jokers_full and pc.edition != "negative":
                    smart_pauses.append(
                        f"S-tier Joker '{pc.name}' in Buffoon Pack while Joker slots are FULL — sell a Joker before picking or skip."
                    )

    elif state.phase == "ROUND_EVAL":
        out["note"] = "Blind cleared! Waiting at Round Evaluation screen (`cash_out` enters the Shop)."
    elif state.phase == "GAME_OVER":
        out["note"] = "Run ended (`won=true` if Ante 8 cleared, otherwise defeated)."

    if smart_pauses:
        out["smart_pause_triggers"] = smart_pauses

    out["compute_ms"] = round((time.perf_counter() - t0) * 1000.0, 2)
    return out
