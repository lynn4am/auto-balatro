"""Hypergeometric discard draw odds & shop interest economy calculator."""

from __future__ import annotations

import math
from collections import Counter
from typing import Any

from auto_balatro.models import CardModel, GameStateModel, SUIT_SYMBOLS


def _hypergeom_at_least(population: int, successes_in_pop: int, draws: int, min_needed: int) -> float:
    """Exact probability of drawing >= `min_needed` successes in `draws` from `population`."""
    if min_needed <= 0:
        return 1.0
    if draws <= 0 or population <= 0 or successes_in_pop < min_needed or draws < min_needed:
        return 0.0
    draws = min(draws, population)
    denom = math.comb(population, draws)
    if denom == 0:
        return 0.0
    max_k = min(draws, successes_in_pop)
    numer = 0
    failures = population - successes_in_pop
    for k in range(min_needed, max_k + 1):
        if draws - k <= failures:
            numer += math.comb(successes_in_pop, k) * math.comb(failures, draws - k)
    return round(numer / denom, 4)


def compute_discard_outs(state: GameStateModel) -> dict[str, Any]:
    """Compute exact draw probabilities from the unordered public `deck_remaining`."""
    hand = state.hand.cards
    deck = state.deck_remaining.cards
    discards_left = state.current_round.discards_left
    n_deck = len(deck)
    max_discard = min(state.hand.highlighted_limit or 5, len(hand), n_deck)

    if discards_left <= 0 or n_deck == 0 or not hand:
        return {"discards_left": discards_left, "deck_remaining": n_deck, "plans": []}

    four_fingers = state.has_joker("j_four_fingers")
    smeared = state.has_joker("j_smeared")
    target_flush_len = 4 if four_fingers else 5

    plans: list[dict[str, Any]] = []

    # 1. Flush draw plans
    suits_to_check = ["H", "S"] if smeared else ["H", "D", "C", "S"]
    for s in suits_to_check:
        keep = [c for c in hand if c.matches_suit(s, smeared=smeared)]
        need = target_flush_len - len(keep)
        if 1 <= need <= 2:
            drop_candidates = [c for c in hand if c not in keep and not c.forced_selection]
            draws = min(max_discard, len(drop_candidates))
            outs_in_deck = sum(1 for dc in deck if dc.matches_suit(s, smeared=smeared))
            p_one = _hypergeom_at_least(n_deck, outs_in_deck, draws, need)
            if p_one >= 0.12:
                label = "Red (♥/♦)" if (smeared and s == "H") else ("Black (♠/♣)" if (smeared and s == "S") else SUIT_SYMBOLS.get(s, s))
                plans.append(
                    {
                        "target": f"{label} Flush (need {need}, {outs_in_deck}/{n_deck} outs in deck)",
                        "keep_indices": [c.index for c in keep],
                        "suggested_discard_indices": [c.index for c in drop_candidates[:draws]],
                        "prob_next_discard": p_one,
                    }
                )

    # 2. Straight draw plans (4-card draws needing 1 rank, e.g. open-ended or gutshot)
    target_str_len = 4 if four_fingers else 5
    hand_rank_map: dict[int, CardModel] = {}
    for c in hand:
        rid = c.effective_rank_id()
        if rid >= 2 and rid not in hand_rank_map:
            hand_rank_map[rid] = c
            if rid == 14:
                hand_rank_map[1] = c

    deck_rank_id_counts = Counter(dc.effective_rank_id() for dc in deck if dc.effective_rank_id() >= 2)
    deck_rank_id_counts[1] = deck_rank_id_counts.get(14, 0)

    best_straight_plan: dict[str, Any] | None = None
    for low in range(1, 15 - target_str_len + 2):
        window = list(range(low, low + target_str_len))
        have_r = [r for r in window if r in hand_rank_map]
        missing_r = [r for r in window if r not in hand_rank_map]
        if len(missing_r) == 1:
            req_r = missing_r[0]
            outs = deck_rank_id_counts.get(req_r, 0)
            if outs > 0:
                keep_cards = list({id(hand_rank_map[r]): hand_rank_map[r] for r in have_r}.values())
                drop = [c for c in hand if c not in keep_cards and not c.forced_selection]
                draws = min(max_discard, len(drop))
                p_str = _hypergeom_at_least(n_deck, outs, draws, 1)
                r_label = {1: "A", 14: "A", 13: "K", 12: "Q", 11: "J", 10: "T"}.get(req_r, str(req_r))
                cand_plan = {
                    "target": f"Straight draw needing '{r_label}' ({outs}/{n_deck} outs)",
                    "keep_indices": sorted(c.index for c in keep_cards),
                    "suggested_discard_indices": [c.index for c in drop[:draws]],
                    "prob_next_discard": p_str,
                }
                if best_straight_plan is None or p_str > best_straight_plan["prob_next_discard"]:
                    best_straight_plan = cand_plan

    if best_straight_plan and best_straight_plan["prob_next_discard"] >= 0.15:
        plans.append(best_straight_plan)

    # 3. Rank set improvement (Pairs / Trips -> Trips / Four of a Kind)
    hand_ranks = Counter(c.rank for c in hand if c.rank and not c.is_stone and not c.hidden)
    deck_ranks = Counter(dc.rank for dc in deck if dc.rank and not dc.is_stone)
    for r, cnt in hand_ranks.most_common(3):
        outs = deck_ranks.get(r, 0)
        if cnt >= 2 and outs >= 1:
            keep = [c for c in hand if c.rank == r]
            drop = [c for c in hand if c.rank != r and not c.forced_selection]
            draws = min(max_discard, len(drop))
            p_hit_1 = _hypergeom_at_least(n_deck, outs, draws, 1)
            next_name = "Three of a Kind / Full House" if cnt == 2 else "Four of a Kind"
            if p_hit_1 >= 0.15:
                plans.append(
                    {
                        "target": f"Improve {cnt}x '{r}' -> {next_name} ({outs}/{n_deck} outs)",
                        "keep_indices": [c.index for c in keep],
                        "suggested_discard_indices": [c.index for c in drop[:draws]],
                        "prob_next_discard": p_hit_1,
                    }
                )

    plans.sort(key=lambda x: x["prob_next_discard"], reverse=True)

    # Key special cards left in deck
    special_in_deck = {
        "steel": sum(1 for c in deck if c.enhancement == "m_steel"),
        "glass": sum(1 for c in deck if c.enhancement == "m_glass"),
        "gold": sum(1 for c in deck if c.enhancement == "m_gold"),
        "blue_seal": sum(1 for c in deck if c.seal == "Blue"),
        "purple_seal": sum(1 for c in deck if c.seal == "Purple"),
    }
    special_in_deck = {k: v for k, v in special_in_deck.items() if v > 0}

    return {
        "discards_left": discards_left,
        "deck_remaining": n_deck,
        "special_cards_in_deck": special_in_deck,
        "plans": plans[:5],
    }


def compute_economy_summary(state: GameStateModel) -> dict[str, Any]:
    """Compute interest tiers and safe spend budget without losing interest."""
    dollars = state.run.dollars
    cap = state.run.interest_cap or 25
    per_tier = state.run.interest_amount or 1
    max_tiers = cap // 5

    current_tiers = max(0, min(dollars // 5, max_tiers))
    current_interest = current_tiers * per_tier

    floor_for_max_interest = cap
    floor_for_current_tier = current_tiers * 5

    return {
        "dollars": dollars,
        "bankrupt_at": state.run.bankrupt_at,
        "interest_cap_dollars": cap,
        "current_interest_earned": current_interest,
        "max_possible_interest": max_tiers * per_tier,
        "spend_without_losing_current_interest": max(0, dollars - floor_for_current_tier),
        "spend_while_keeping_max_interest": max(0, dollars - floor_for_max_interest),
        "reroll_cost": state.current_round.reroll_cost,
        "free_rerolls": state.current_round.free_rerolls,
    }
