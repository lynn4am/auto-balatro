"""Hypergeometric discard draw odds (poker hands + value-card fishing), Joker alerts & interest math."""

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


def _is_value_hold_card(c: CardModel, has_baron: bool, has_shoot_moon: bool) -> bool:
    if c.debuff or c.hidden:
        return False
    if c.enhancement in ("m_steel", "m_gold", "m_glass"):
        return True
    if c.seal in ("Blue", "Red"):
        return True
    if c.edition == "polychrome":
        return True
    if has_baron and c.effective_rank_id() == 13:
        return True
    if has_shoot_moon and c.effective_rank_id() == 12:
        return True
    return False


def _joker_discard_alerts(state: GameStateModel) -> list[str]:
    """Emit concise, Joker-specific discard reminders/warnings when relevant."""
    alerts: list[str] = []
    hand = state.hand.cards
    cr = state.current_round

    for j in state.jokers.cards:
        if j.debuff or j.hidden:
            continue
        jk = j.key
        if jk == "j_trading" and cr.discards_used == 0:
            alerts.append("Trading Card (first discard): discard exactly 1 junk card to destroy it & earn +$3.")
        elif jk == "j_burnt" and cr.discards_used == 0:
            alerts.append("Burnt Joker (first discard): discarding your main poker hand upgrades its level by +1.")
        elif jk == "j_mail" and cr.mail_rank:
            matches = [c.short_label() for c in hand if c.rank == cr.mail_rank and not c.debuff]
            if matches:
                alerts.append(f"Mail-In Rebate (rank {cr.mail_rank}): discarding {matches} earns +$5 each.")
        elif jk == "j_castle" and cr.castle_suit:
            sym = SUIT_SYMBOLS.get(cr.castle_suit, cr.castle_suit)
            matches = [c.short_label() for c in hand if c.matches_suit(cr.castle_suit) and not c.debuff]
            if matches:
                alerts.append(f"Castle ({sym}): discarding {matches} permanently adds +3 Chips each.")
        elif jk == "j_ramen":
            alerts.append("Ramen penalty: every discarded card reduces Ramen by -0.01 XMult.")
        elif jk == "j_green_joker":
            alerts.append("Green Joker penalty: each discard reduces Green Joker by -1 Mult.")
        elif jk == "j_yorick":
            rem = j.ability.get("yorick_discards")
            if isinstance(rem, (int, float)):
                alerts.append(f"Yorick: {int(rem)} card discard(s) left until next +1 XMult.")
    return alerts


def compute_discard_outs(state: GameStateModel) -> dict[str, Any]:
    """Compute exact draw odds (value-card fishing + poker hand draws) from unordered `deck_remaining`."""
    hand = state.hand.cards
    deck = state.deck_remaining.cards
    discards_left = state.current_round.discards_left
    n_deck = len(deck)
    max_discard = min(state.hand.highlighted_limit or 5, len(hand), n_deck)

    special_in_deck = {
        "steel": sum(1 for c in deck if c.enhancement == "m_steel"),
        "glass": sum(1 for c in deck if c.enhancement == "m_glass"),
        "gold": sum(1 for c in deck if c.enhancement == "m_gold"),
        "blue_seal": sum(1 for c in deck if c.seal == "Blue"),
        "purple_seal": sum(1 for c in deck if c.seal == "Purple"),
        "red_seal": sum(1 for c in deck if c.seal == "Red"),
    }
    special_in_deck = {k: v for k, v in special_in_deck.items() if v > 0}

    if discards_left <= 0 or n_deck == 0 or not hand:
        return {
            "discards_left": discards_left,
            "deck_remaining": n_deck,
            "special_cards_in_deck": special_in_deck,
            "plans": [],
        }

    four_fingers = state.has_joker("j_four_fingers")
    smeared = state.has_joker("j_smeared")
    has_baron = state.has_joker("j_baron")
    has_shoot_moon = state.has_joker("j_shoot_the_moon")
    target_flush_len = 4 if four_fingers else 5

    # Detect whether player is deep into a High Card / Pair scaling build (so Lv.1 Flush draws don't drown out fishing)
    def _hand_lv(name: str) -> int:
        hs = state.poker_hands.get(name)
        return hs.level if hs else 1

    low_hand_build = max(_hand_lv("High Card"), _hand_lv("Pair")) >= 5 and max(
        _hand_lv("Flush"), _hand_lv("Straight")
    ) <= 2

    plans: list[dict[str, Any]] = []

    # 1. High-ante Value-Card Fishing (digging for Steel, Blue Seal, Purple Seal, Glass, Baron Kings, Moon Queens)
    junk_cards = [
        c for c in hand if not c.forced_selection and not _is_value_hold_card(c, has_baron, has_shoot_moon)
    ]
    # Also include Purple Seals at the front of discard candidates so discarding digs + generates Tarots!
    purple_in_hand = [c for c in hand if c.seal == "Purple" and not c.debuff and not c.forced_selection]
    dig_pool = purple_in_hand + [c for c in junk_cards if c not in purple_in_hand]
    dig_draws = min(max_discard, len(dig_pool))

    if dig_draws > 0:
        fishing_targets: list[tuple[str, int, int]] = []
        if has_baron:
            kings_left = sum(1 for dc in deck if dc.effective_rank_id() == 13)
            if kings_left > 0:
                fishing_targets.append(("Baron King", kings_left, 3))
        if has_shoot_moon:
            queens_left = sum(1 for dc in deck if dc.effective_rank_id() == 12)
            if queens_left > 0:
                fishing_targets.append(("Shoot the Moon Queen", queens_left, 3))
        if special_in_deck.get("steel", 0) > 0:
            fishing_targets.append(("Steel card", special_in_deck["steel"], 2))
        if special_in_deck.get("blue_seal", 0) > 0:
            fishing_targets.append(("Blue Seal", special_in_deck["blue_seal"], 2))
        if special_in_deck.get("glass", 0) > 0:
            fishing_targets.append(("Glass card", special_in_deck["glass"], 2))
        if special_in_deck.get("purple_seal", 0) > 0:
            fishing_targets.append(("Purple Seal", special_in_deck["purple_seal"], 1))

        # Combined "any key value card" draw probability if multiple types exist
        key_deck_count = sum(
            1
            for dc in deck
            if dc.enhancement in ("m_steel", "m_glass")
            or dc.seal in ("Blue", "Purple")
            or (has_baron and dc.effective_rank_id() == 13)
            or (has_shoot_moon and dc.effective_rank_id() == 12)
        )
        if key_deck_count > 0:
            p_any = _hypergeom_at_least(n_deck, key_deck_count, dig_draws, 1)
            if p_any >= 0.15:
                breakdown = ", ".join(f"{name}:{cnt}" for name, cnt, _ in fishing_targets[:4])
                plans.append(
                    {
                        "kind": "value_fish",
                        "target": f"Dig for value card ({breakdown}; {key_deck_count}/{n_deck} outs)",
                        "keep_indices": [c.index for c in hand if c not in dig_pool[:dig_draws]],
                        "suggested_discard_indices": [c.index for c in dig_pool[:dig_draws]],
                        "prob_next_discard": p_any,
                        "_priority": 3 if (low_hand_build or has_baron or special_in_deck.get("steel", 0) >= 2) else 1,
                    }
                )

    # 2. Flush draw plans
    flush_lv = _hand_lv("Flush")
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
                label = (
                    "Red (♥/♦)"
                    if (smeared and s == "H")
                    else ("Black (♠/♣)" if (smeared and s == "S") else SUIT_SYMBOLS.get(s, s))
                )
                plans.append(
                    {
                        "kind": "poker_hand",
                        "target": f"{label} Flush Lv.{flush_lv} (need {need}, {outs_in_deck}/{n_deck} outs)",
                        "keep_indices": [c.index for c in keep],
                        "suggested_discard_indices": [c.index for c in drop_candidates[:draws]],
                        "prob_next_discard": p_one,
                        "_priority": 0 if low_hand_build else 2,
                    }
                )

    # 3. Straight draw plans (4-card draws needing 1 rank)
    straight_lv = _hand_lv("Straight")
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
                    "kind": "poker_hand",
                    "target": f"Straight Lv.{straight_lv} needing '{r_label}' ({outs}/{n_deck} outs)",
                    "keep_indices": sorted(c.index for c in keep_cards),
                    "suggested_discard_indices": [c.index for c in drop[:draws]],
                    "prob_next_discard": p_str,
                    "_priority": 0 if low_hand_build else 2,
                }
                if best_straight_plan is None or p_str > best_straight_plan["prob_next_discard"]:
                    best_straight_plan = cand_plan

    if best_straight_plan and best_straight_plan["prob_next_discard"] >= 0.15:
        plans.append(best_straight_plan)

    # 4. Rank set improvement (Pairs / Trips -> Trips / Full House / 4oaK)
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
                        "kind": "poker_hand",
                        "target": f"Improve {cnt}x '{r}' -> {next_name} ({outs}/{n_deck} outs)",
                        "keep_indices": [c.index for c in keep],
                        "suggested_discard_indices": [c.index for c in drop[:draws]],
                        "prob_next_discard": p_hit_1,
                        "_priority": 1 if low_hand_build else 2,
                    }
                )

    plans.sort(key=lambda x: (x["_priority"], x["prob_next_discard"]), reverse=True)
    clean_plans = [{k: v for k, v in p.items() if not k.startswith("_")} for p in plans[:5]]

    out: dict[str, Any] = {
        "discards_left": discards_left,
        "deck_remaining": n_deck,
        "special_cards_in_deck": special_in_deck,
        "plans": clean_plans,
    }
    alerts = _joker_discard_alerts(state)
    if alerts:
        out["joker_discard_alerts"] = alerts
    return out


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
