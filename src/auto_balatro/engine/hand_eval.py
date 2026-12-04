"""Exact Balatro poker hand detection & scoring-card subset resolution."""

from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass
from auto_balatro.models import CardModel


DEFAULT_BASE_HANDS: dict[str, tuple[float, float]] = {
    "Flush Five": (160, 16),
    "Flush House": (140, 14),
    "Five of a Kind": (120, 12),
    "Straight Flush": (100, 8),
    "Four of a Kind": (60, 7),
    "Full House": (40, 4),
    "Flush": (35, 4),
    "Straight": (30, 4),
    "Three of a Kind": (30, 3),
    "Two Pair": (20, 2),
    "Pair": (10, 2),
    "High Card": (5, 1),
}


@dataclass(slots=True)
class EvaluatedHand:
    hand_type: str
    scoring_cards: list[CardModel]
    contained_hands: set[str]


def _find_flush_cards(
    non_stone: list[CardModel],
    min_len: int,
    smeared: bool,
) -> list[CardModel] | None:
    if len(non_stone) < min_len:
        return None
    suits = ["H", "S"] if smeared else ["H", "D", "C", "S"]
    for s in suits:
        matched = [c for c in non_stone if c.matches_suit(s, smeared=smeared)]
        if len(matched) >= min_len:
            return matched
    return None


def _find_straight_cards(
    non_stone: list[CardModel],
    min_len: int,
    shortcut: bool,
) -> list[CardModel] | None:
    if len(non_stone) < min_len:
        return None

    by_rank: dict[int, list[CardModel]] = defaultdict(list)
    for c in non_stone:
        r = c.effective_rank_id()
        if r >= 2:
            by_rank[r].append(c)
            if r == 14:  # Ace can also play low as 1
                by_rank[1].append(c)

    if len(by_rank) < min_len:
        return None

    max_gap = 2 if shortcut else 1
    present_ranks = sorted(by_rank.keys(), reverse=True)

    # Search for a valid chain of length >= min_len
    for start_idx in range(len(present_ranks)):
        chain = [present_ranks[start_idx]]
        used_ids = {id(by_rank[present_ranks[start_idx]][0])}
        for nxt in present_ranks[start_idx + 1 :]:
            gap = chain[-1] - nxt
            if 1 <= gap <= max_gap:
                # Ensure Ace isn't used as both 14 and 1 simultaneously
                cand_list = [c for c in by_rank[nxt] if id(c) not in used_ids]
                if cand_list:
                    chain.append(nxt)
                    used_ids.add(id(cand_list[0]))
            elif gap > max_gap:
                break

        if len(chain) >= min_len:
            chosen_ids: set[int] = set()
            for r in chain:
                for c in by_rank[r]:
                    chosen_ids.add(id(c))
            return [c for c in non_stone if id(c) in chosen_ids]

    return None


def evaluate_poker_hand(
    played_cards: list[CardModel],
    *,
    four_fingers: bool = False,
    shortcut: bool = False,
    smeared: bool = False,
    splash: bool = False,
) -> EvaluatedHand:
    """Evaluate played cards (in left-to-right order) per Balatro 1.0.1o rules."""
    if not played_cards:
        return EvaluatedHand("High Card", [], set())

    stones = [c for c in played_cards if c.is_stone and not c.hidden]
    non_stone = [c for c in played_cards if not c.is_stone and not c.hidden]

    min_fs_len = 4 if four_fingers else 5

    # Group by rank
    rank_groups: dict[int, list[CardModel]] = defaultdict(list)
    for c in non_stone:
        r = c.effective_rank_id()
        if r >= 2:
            rank_groups[r].append(c)

    groups_desc = sorted(rank_groups.values(), key=lambda g: (len(g), g[0].effective_rank_id()), reverse=True)
    pairs = [g for g in groups_desc if len(g) >= 2]
    trips = [g for g in groups_desc if len(g) >= 3]
    quads = [g for g in groups_desc if len(g) >= 4]
    quints = [g for g in groups_desc if len(g) >= 5]

    flush_cards = _find_flush_cards(non_stone, min_fs_len, smeared)
    straight_cards = _find_straight_cards(non_stone, min_fs_len, shortcut)

    contained: set[str] = {"High Card"}
    if pairs:
        contained.add("Pair")
    if len(pairs) >= 2:
        contained.add("Two Pair")
    if trips:
        contained.add("Three of a Kind")
    if quads:
        contained.add("Four of a Kind")
    if quints:
        contained.add("Five of a Kind")
    if len(trips) >= 1 and len(pairs) >= 2:
        contained.add("Full House")
    if flush_cards is not None:
        contained.add("Flush")
    if straight_cards is not None:
        contained.add("Straight")
    if flush_cards is not None and straight_cards is not None:
        contained.add("Straight Flush")
    if quints and flush_cards is not None:
        contained.add("Flush Five")
    if "Full House" in contained and flush_cards is not None:
        contained.add("Flush House")

    # Top hand & base scoring cards (preserving left-to-right order in played_cards)
    primary_ids: set[int] = set()
    if "Flush Five" in contained:
        hand_type = "Flush Five"
        for c in quints[0]:
            primary_ids.add(id(c))
        for c in flush_cards or []:
            primary_ids.add(id(c))
    elif "Flush House" in contained:
        hand_type = "Flush House"
        for c in non_stone:
            primary_ids.add(id(c))
    elif "Five of a Kind" in contained:
        hand_type = "Five of a Kind"
        for c in quints[0]:
            primary_ids.add(id(c))
    elif "Straight Flush" in contained:
        hand_type = "Straight Flush"
        for c in flush_cards or []:
            primary_ids.add(id(c))
        for c in straight_cards or []:
            primary_ids.add(id(c))
    elif "Four of a Kind" in contained:
        hand_type = "Four of a Kind"
        for c in quads[0]:
            primary_ids.add(id(c))
    elif "Full House" in contained:
        hand_type = "Full House"
        trip_group = trips[0]
        for c in trip_group:
            primary_ids.add(id(c))
        for p in pairs:
            if p[0].effective_rank_id() != trip_group[0].effective_rank_id():
                for c in p:
                    primary_ids.add(id(c))
                break
    elif "Flush" in contained:
        hand_type = "Flush"
        for c in flush_cards or []:
            primary_ids.add(id(c))
    elif "Straight" in contained:
        hand_type = "Straight"
        for c in straight_cards or []:
            primary_ids.add(id(c))
    elif "Three of a Kind" in contained:
        hand_type = "Three of a Kind"
        for c in trips[0]:
            primary_ids.add(id(c))
    elif "Two Pair" in contained:
        hand_type = "Two Pair"
        for c in pairs[0]:
            primary_ids.add(id(c))
        for c in pairs[1]:
            primary_ids.add(id(c))
    elif "Pair" in contained:
        hand_type = "Pair"
        for c in pairs[0]:
            primary_ids.add(id(c))
    else:
        hand_type = "High Card"
        if non_stone:
            best = max(non_stone, key=lambda c: c.effective_rank_id())
            primary_ids.add(id(best))

    if splash:
        scoring = list(played_cards)
    else:
        stone_ids = {id(s) for s in stones}
        scoring = [c for c in played_cards if id(c) in primary_ids or id(c) in stone_ids]

    return EvaluatedHand(hand_type=hand_type, scoring_cards=scoring, contained_hands=contained)
