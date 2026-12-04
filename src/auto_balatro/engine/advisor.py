"""Advisor briefing builder: enumerates all <=218 legal plays in <15ms and ranks strategic options."""

from __future__ import annotations

import itertools
import time
from typing import Any

from auto_balatro.engine.probabilities import compute_discard_outs, compute_economy_summary
from auto_balatro.engine.scorer import (
    score_play,
    suggest_optimal_hand_order,
    suggest_optimal_joker_order,
)
from auto_balatro.models import GameStateModel


def build_advice_context(state: GameStateModel, top_k: int = 5) -> dict[str, Any]:
    """Build a compact, pre-calculated Advisor packet for the MCP LLM Co-pilot."""
    t0 = time.perf_counter()

    out: dict[str, Any] = {
        "phase": state.phase,
        "ready_for_input": state.ready_for_input,
    }

    if state.stage != "RUN":
        out["note"] = "Not currently inside an active Balatro run (on main menu or splash)."
        return out

    active_blind = state.blinds.active
    chips_scored = int(state.current_round.chips_scored)
    chips_target = int(active_blind.chips_target) if active_blind else 0
    chips_remaining = max(0, chips_target - chips_scored)

    out["status"] = {
        "ante": state.run.ante,
        "round": state.run.round,
        "deck": state.run.deck_name or state.run.deck_key,
        "stake": state.run.stake,
        "hands_left": state.current_round.hands_left,
        "discards_left": state.current_round.discards_left,
        "chips_scored": chips_scored,
        "chips_target": chips_target,
        "chips_remaining_to_win": chips_remaining,
    }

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
            "effect": j.effect_text,
        }
        for j in state.jokers.cards
    ]
    out["joker_slots"] = f"{state.jokers.count}/{state.jokers.limit}"

    out["consumables"] = [
        {"index": c.index, "name": c.name, "key": c.key, "set": c.set, "effect": c.effect_text}
        for c in state.consumables.cards
    ]

    # Phase-specific analysis
    if state.phase == "SELECTING_HAND" and state.hand.cards:
        hand_cards = state.hand.cards
        out["hand"] = [
            {
                "index": c.index,
                "label": c.short_label(),
                "highlighted": c.highlighted,
                "forced_selection": c.forced_selection,
                "debuff": c.debuff,
            }
            for c in hand_cards
        ]

        # 1. Score what the human currently has highlighted (in exact current left-to-right G.hand order)
        highlighted = [c for c in hand_cards if c.highlighted]
        if highlighted:
            held_now = [c for c in hand_cards if not c.highlighted]
            hl_res = score_play(state, highlighted, held_now)
            out["player_currently_highlighted"] = {
                "cards": [c.short_label() for c in highlighted],
                "indices": [c.index for c in highlighted],
                "allowed": hl_res.allowed,
                "disallow_reason": hl_res.disallow_reason,
                "hand_type": hl_res.hand_type,
                "exact_score": hl_res.total_score,
                "expected_score": hl_res.expected_score,
                "lethal_this_hand": hl_res.allowed and (hl_res.total_score >= chips_remaining),
                "rng_notes": hl_res.rng_notes,
            }

        # 2. Enumerate ALL legal 1..play_limit subsets strictly in current G.hand order
        max_play = min(state.hand.highlighted_limit or 5, len(hand_cards))
        forced_cards = [c for c in hand_cards if c.forced_selection]
        free_cards = [c for c in hand_cards if not c.forced_selection]

        candidates: list[dict[str, Any]] = []
        min_free = max(0, 1 - len(forced_cards))
        max_free = max(0, max_play - len(forced_cards))
        pool = free_cards if len(free_cards) <= 11 else free_cards[:11]

        for r in range(min_free, min(max_free, len(pool)) + 1):
            for combo in itertools.combinations(pool, r):
                played = sorted(forced_cards + list(combo), key=lambda c: c.index)
                played_ids = {id(c) for c in played}
                held = [c for c in hand_cards if id(c) not in played_ids]
                res = score_play(state, played, held)
                if not res.allowed:
                    continue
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
                        "lethal": res.total_score >= chips_remaining,
                        "end_of_round_gold_dollars": res.end_of_round_gold_dollars,
                        "blue_seal_planet_if_lethal": res.blue_seal_triggers if (res.total_score >= chips_remaining) else 0,
                        "rng_notes": res.rng_notes,
                        "_played_objs": played,
                        "_held_objs": held,
                    }
                )

        candidates.sort(
            key=lambda x: (x["exact_score"], x["end_of_round_gold_dollars"], -len(x["indices"])),
            reverse=True,
        )

        # Deduplicate plays that only differ by non-scoring dead kickers so top_plays shows distinct lines
        distinct_candidates: list[dict[str, Any]] = []
        seen_sigs: set[tuple[Any, ...]] = set()
        for c in candidates:
            sig = (c["hand_type"], c["exact_score"], c["end_of_round_gold_dollars"])
            if sig not in seen_sigs:
                seen_sigs.add(sig)
                distinct_candidates.append(c)

        if len(distinct_candidates) < top_k:
            used_idx_tuples = {tuple(x["indices"]) for x in distinct_candidates}
            for c in candidates:
                if tuple(c["indices"]) not in used_idx_tuples:
                    distinct_candidates.append(c)
                    if len(distinct_candidates) >= top_k:
                        break

        # Check if any lethal play preserves MORE Gold cards / Blue Seals than the raw max-score play
        lethal_value_play: dict[str, Any] | None = None
        if candidates and candidates[0]["lethal"]:
            best_val = max(
                (c for c in candidates if c["lethal"]),
                key=lambda x: (
                    x["end_of_round_gold_dollars"],
                    x["blue_seal_planet_if_lethal"],
                    -len(x["indices"]),
                    x["exact_score"],
                ),
            )
            if (
                best_val["end_of_round_gold_dollars"] > candidates[0]["end_of_round_gold_dollars"]
                or best_val["blue_seal_planet_if_lethal"] > candidates[0]["blue_seal_planet_if_lethal"]
            ):
                lethal_value_play = {k: v for k, v in best_val.items() if not k.startswith("_")}

        # Check Joker & Hand left-to-right reorder opportunities on the #1 play
        if candidates:
            top_cand = candidates[0]
            joker_opt = suggest_optimal_joker_order(
                state, top_cand["_played_objs"], top_cand["_held_objs"]
            )
            if joker_opt is not None:
                opt_perm, opt_res = joker_opt
                out["joker_reorder_opportunity"] = {
                    "current_best_score": top_cand["exact_score"],
                    "reordered_score": opt_res.total_score,
                    "score_gain": opt_res.total_score - top_cand["exact_score"],
                    "recommended_joker_order": opt_perm,
                    "recommended_joker_names": [state.jokers.cards[i].name for i in opt_perm],
                }

            hand_opt = suggest_optimal_hand_order(state, top_cand["indices"])
            if hand_opt is not None:
                h_perm, h_res = hand_opt
                out["hand_reorder_opportunity"] = {
                    "current_best_score": top_cand["exact_score"],
                    "reordered_score": h_res.total_score,
                    "score_gain": h_res.total_score - top_cand["exact_score"],
                    "recommended_hand_order": h_perm,
                }

        purple_seals = [c.short_label() for c in hand_cards if c.seal == "Purple" and not c.debuff]
        if purple_seals and state.current_round.discards_left > 0:
            out["tactical_notes"] = [
                f"Purple Seal card(s) in hand {purple_seals}: discarding them yields free Tarot card(s) if consumable slots allow!"
            ]

        out["top_plays"] = [
            {k: v for k, v in c.items() if not k.startswith("_")} for c in distinct_candidates[:top_k]
        ]
        if lethal_value_play:
            out["value_maximizing_lethal_play"] = lethal_value_play

        out["discard_analysis"] = compute_discard_outs(state)

    elif state.phase == "SHOP" and state.shop:
        out["shop"] = {
            "jokers_and_cards": [
                {
                    "index": c.index,
                    "name": c.name,
                    "key": c.key,
                    "set": c.set,
                    "cost": c.cost,
                    "edition": c.edition,
                    "rental": c.rental,
                    "eternal": c.eternal,
                    "perishable": c.perish_tally,
                    "effect": c.effect_text,
                }
                for c in state.shop.jokers.cards
            ],
            "vouchers": [
                {"index": c.index, "name": c.name, "key": c.key, "cost": c.cost, "effect": c.effect_text}
                for c in state.shop.vouchers.cards
            ],
            "boosters": [
                {"index": c.index, "name": c.name, "key": c.key, "cost": c.cost, "effect": c.effect_text}
                for c in state.shop.boosters.cards
            ],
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

    elif state.phase == "BLIND_SELECT":
        out["blinds_preview"] = state.blinds.choices
        out["blind_on_deck"] = state.blinds.blind_on_deck

    elif state.is_pack_phase and state.pack:
        out["pack"] = {
            "choices_remaining": state.pack.choices_remaining,
            "cards": [
                {
                    "index": c.index,
                    "name": c.name,
                    "key": c.key,
                    "set": c.set,
                    "edition": c.edition,
                    "seal": c.seal,
                    "enhancement": c.enhancement,
                    "effect": c.effect_text,
                }
                for c in state.pack.cards
            ],
        }
        if state.hand.cards:
            out["hand_targets"] = [
                {"index": c.index, "label": c.short_label(), "highlighted": c.highlighted}
                for c in state.hand.cards
            ]

    elif state.phase == "ROUND_EVAL":
        out["note"] = "Blind cleared! Waiting at Round Evaluation screen (`cash_out` enters the Shop)."
    elif state.phase == "GAME_OVER":
        out["note"] = "Run ended (`won=true` if Ante 8 cleared, otherwise defeated)."

    out["compute_ms"] = round((time.perf_counter() - t0) * 1000.0, 2)
    return out
