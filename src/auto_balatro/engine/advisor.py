"""Advisor briefing builder: enumerates all legal plays in <15ms and ranks strategic options."""

from __future__ import annotations

import time
from typing import Any

from auto_balatro.engine.probabilities import compute_discard_outs, compute_economy_summary
from auto_balatro.engine.scorer import (
    build_scoring_context,
    fast_reorder_score_probe,
    generate_candidate_plays,
    score_play,
    suggest_optimal_hand_order,
    suggest_optimal_joker_order,
)
from auto_balatro.models import CardModel, GameStateModel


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
        "hands_left": state.current_round.hands_left,
        "discards_left": state.current_round.discards_left,
        "chips_scored": chips_scored,
        "chips_target": chips_target,
        "chips_remaining_to_win": chips_remaining,
        "consumable_slots": f"{state.consumables.count}/{state.consumables.limit or 2}",
    }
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
    if state.win_screen_active:
        out["note"] = (
            "Ante 8 Boss defeated! Victory overlay is open — use `continue_endless` "
            "(or click Endless Mode in game) to dismiss it and proceed to Round Eval / Endless."
        )
    elif state.phase == "SELECTING_HAND" and state.hand.cards:
        hand_cards = state.hand.cards
        ctx = build_scoring_context(state)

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
            hl_res = score_play(state, highlighted, held_now, ctx=ctx)
            out["player_currently_highlighted"] = {
                "cards": [c.short_label() for c in highlighted],
                "indices": [c.index for c in highlighted],
                "allowed": hl_res.allowed,
                "disallow_reason": hl_res.disallow_reason,
                "hand_type": hl_res.hand_type,
                "exact_score": hl_res.total_score,
                "expected_score": hl_res.expected_score,
                "lethal_this_hand": hl_res.allowed and (hl_res.total_score >= chips_remaining),
                "glass_cards_played": hl_res.glass_cards_played,
                "rng_notes": hl_res.rng_notes,
            }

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
            res = score_play(state, played, held, ctx=ctx)
            if not res.allowed:
                continue
            fast_probe = fast_reorder_score_probe(state, played, held, ctx)
            potential_score = max(res.total_score, fast_probe)
            effective_blue = min(res.blue_seal_triggers, free_cons_slots)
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
                    "glass_cards_played": res.glass_cards_played,
                    "end_of_round_gold_dollars": res.end_of_round_gold_dollars,
                    "blue_seal_planet_if_lethal": effective_blue if (res.total_score >= chips_remaining) else 0,
                    "rng_notes": res.rng_notes,
                    "_potential_score": potential_score,
                    "_raw_blue_seals": res.blue_seal_triggers,
                    "_played_objs": played,
                    "_held_objs": held,
                }
            )

        # Rank by potential score (so reorder-dependent Hanging Chad / Photograph lethal plays rise to the top!)
        candidates.sort(
            key=lambda x: (
                x["_potential_score"],
                x["exact_score"],
                -x["glass_cards_played"],
                x["end_of_round_gold_dollars"],
                -len(x["indices"]),
            ),
            reverse=True,
        )

        # Deduplicate redundant dead-kicker variants while keeping Top-15 distinct lines for exact k! reorder refinement
        refine_pool: list[dict[str, Any]] = []
        seen_sigs: set[tuple[Any, ...]] = set()
        for c in candidates:
            sig = (c["hand_type"], c["_potential_score"], c["exact_score"], c["glass_cards_played"], c["end_of_round_gold_dollars"])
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
            else:
                c["_effective_best"] = c["exact_score"]

        refine_pool.sort(
            key=lambda x: (
                x["_effective_best"],
                -x["glass_cards_played"],
                x["end_of_round_gold_dollars"],
                -len(x["indices"]),
            ),
            reverse=True,
        )

        # Value-maximizing lethal line: avoid shattering Glass cards first, then preserve Gold $ & Blue Seals!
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
                    x["end_of_round_gold_dollars"],
                    x["blue_seal_planet_if_lethal"],
                    -len(x["indices"]),
                    x.get("reordered_score", x["exact_score"]),
                ),
            )
            if (
                best_val["glass_cards_played"] < top0["glass_cards_played"]
                or best_val["end_of_round_gold_dollars"] > top0["end_of_round_gold_dollars"]
                or best_val["blue_seal_planet_if_lethal"] > top0["blue_seal_planet_if_lethal"]
            ):
                lethal_value_play = {k: v for k, v in best_val.items() if not k.startswith("_")}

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

        out["top_plays"] = [
            {k: v for k, v in c.items() if not k.startswith("_")} for c in refine_pool[:top_k]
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

    elif state.phase == "BLIND_SELECT":
        out["blinds_preview"] = state.blinds.choices
        out["blind_on_deck"] = state.blinds.blind_on_deck
        ds = _format_deck_summary(state)
        if ds:
            out["deck_summary"] = ds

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

    elif state.phase == "ROUND_EVAL":
        out["note"] = "Blind cleared! Waiting at Round Evaluation screen (`cash_out` enters the Shop)."
    elif state.phase == "GAME_OVER":
        out["note"] = "Run ended (`won=true` if Ante 8 cleared, otherwise defeated)."

    out["compute_ms"] = round((time.perf_counter() - t0) * 1000.0, 2)
    return out
