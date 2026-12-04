"""Fast deterministic Balatro scorer & Joker/Card order optimizer."""

from __future__ import annotations

import math
from dataclasses import dataclass, field
from typing import Any

from auto_balatro.engine.hand_eval import DEFAULT_BASE_HANDS, evaluate_poker_hand
from auto_balatro.models import CardModel, GameStateModel


@dataclass(slots=True)
class ScoreResult:
    allowed: bool
    disallow_reason: str | None = None
    hand_type: str = "High Card"
    hand_level: int = 1
    chips: float = 0.0
    mult: float = 0.0
    total_score: int = 0
    expected_score: int = 0  # Includes EV of probabilistic effects (e.g. Lucky / Bloodstone)
    scoring_card_indices: list[int] = field(default_factory=list)
    rng_notes: list[str] = field(default_factory=list)
    end_of_round_gold_dollars: int = 0
    blue_seal_triggers: int = 0


def _resolve_joker_target(jokers: list[CardModel], idx: int, depth: int = 0) -> CardModel | None:
    """Resolve Blueprint (copies right) and Brainstorm (copies leftmost) chains safely."""
    if depth > 6 or idx < 0 or idx >= len(jokers):
        return None
    j = jokers[idx]
    if j.debuff or j.hidden:
        return None
    if j.key == "j_blueprint":
        return _resolve_joker_target(jokers, idx + 1, depth + 1)
    if j.key == "j_brainstorm":
        if idx == 0:
            return None
        return _resolve_joker_target(jokers, 0, depth + 1)
    return j


def _extra_num(card: CardModel, subkey: str | None = None, default: float = 0.0) -> float:
    ex = card.ability.get("extra")
    if isinstance(ex, (int, float)):
        return float(ex)
    if isinstance(ex, dict) and subkey is not None:
        v = ex.get(subkey)
        if isinstance(v, (int, float)):
            return float(v)
    return default


def score_play(
    state: GameStateModel,
    played_cards: list[CardModel],
    held_cards: list[CardModel],
    jokers_override: list[CardModel] | None = None,
) -> ScoreResult:
    """ deterministically score `played_cards` (in left-to-right order) with `held_cards` remaining in hand."""
    if not played_cards:
        return ScoreResult(allowed=False, disallow_reason="No cards selected")

    jokers = jokers_override if jokers_override is not None else state.jokers.cards
    resolved_jokers = [_resolve_joker_target(jokers, i) for i in range(len(jokers))]
    active_keys = {rj.key for rj in resolved_jokers if rj is not None}

    four_fingers = "j_four_fingers" in active_keys
    shortcut = "j_shortcut" in active_keys
    smeared = "j_smeared" in active_keys
    splash = "j_splash" in active_keys
    pareidolia = "j_pareidolia" in active_keys

    ev_hand = evaluate_poker_hand(
        played_cards,
        four_fingers=four_fingers,
        shortcut=shortcut,
        smeared=smeared,
        splash=splash,
    )
    hand_type = ev_hand.hand_type
    scoring_cards = ev_hand.scoring_cards
    contained = ev_hand.contained_hands

    # Check Boss Blind restrictions (when active and not disabled by Chicot/Luchador)
    blind = state.blinds.active
    blind_key = blind.key if (blind and not blind.disabled) else ""

    if blind_key == "bl_psychic" and len(played_cards) < 5:
        return ScoreResult(
            allowed=False,
            disallow_reason="The Psychic requires playing 5 cards (fewer than 5 cards will not score!)",
            hand_type=hand_type,
        )

    h_stats = state.poker_hands.get(hand_type)
    if blind_key == "bl_eye" and h_stats and h_stats.played_this_round > 0:
        return ScoreResult(
            allowed=False,
            disallow_reason=f"The Eye forbids repeating poker hand types this round ({hand_type} already played)",
            hand_type=hand_type,
        )

    only_hand = state.current_round.only_hand
    if blind_key == "bl_mouth" and isinstance(only_hand, str) and only_hand and only_hand != hand_type:
        return ScoreResult(
            allowed=False,
            disallow_reason=f"The Mouth locks you into playing only {only_hand} this round",
            hand_type=hand_type,
        )

    # Base hand chips & mult
    if h_stats:
        level = h_stats.level
        chips = float(h_stats.chips)
        mult = float(h_stats.mult)
        if blind_key == "bl_arm" and level > 1:
            level -= 1
            chips = max(0.0, chips - float(h_stats.l_chips))
            mult = max(1.0, mult - float(h_stats.l_mult))
    else:
        level = 1
        base_c, base_m = DEFAULT_BASE_HANDS.get(hand_type, (5.0, 1.0))
        chips, mult = float(base_c), float(base_m)

    if blind_key == "bl_flint":
        chips = max(float(math.floor(chips * 0.5 + 0.5)), 1.0)
        mult = max(float(math.floor(mult * 0.5 + 0.5)), 1.0)

    ev_mult = mult
    rng_notes: list[str] = []
    prob_norm = max(1.0, float(state.run.probabilities_normal or 1.0))

    if any(c.hidden for c in played_cards):
        rng_notes.append("Includes face-down card(s); hidden cards are conservatively treated as 0 bonus")

    # Pre-find first scoring face card for Photograph
    first_face_card_id: int | None = None
    for sc in scoring_cards:
        if sc.is_face(pareidolia):
            first_face_card_id = id(sc)
            break

    # Pre-find lowest rank non-stone held card for Raised Fist (Balatro picks rightmost lowest if tied, triggers on it)
    non_stone_held = [hc for hc in held_cards if not hc.is_stone and not hc.hidden and hc.effective_rank_id() >= 2]
    raised_fist_card_id: int | None = None
    if non_stone_held:
        min_rank = min(hc.effective_rank_id() for hc in non_stone_held)
        for hc in reversed(non_stone_held):
            if hc.effective_rank_id() == min_rank:
                raised_fist_card_id = id(hc)
                break

    # =========================================================================
    # PHASE 1: Played Scoring Cards (left-to-right)
    # =========================================================================
    for sc_idx, sc in enumerate(scoring_cards):
        if sc.debuff or sc.hidden:
            continue

        retriggers = 1
        if sc.seal == "Red":
            retriggers += 1

        for rj in resolved_jokers:
            if rj is None:
                continue
            if rj.key == "j_hanging_chad" and sc_idx == 0:
                retriggers += int(_extra_num(rj, default=2))
            elif rj.key == "j_sock_and_buskin" and sc.is_face(pareidolia):
                retriggers += 1
            elif rj.key == "j_hack" and sc.effective_rank_id() in (2, 3, 4, 5):
                retriggers += 1
            elif rj.key == "j_dusk" and state.current_round.hands_left == 1:
                retriggers += 1
            elif rj.key == "j_seltzer":
                retriggers += 1

        rank_id = sc.effective_rank_id()
        is_face = sc.is_face(pareidolia)

        for _ in range(retriggers):
            # 1a. Card base & enhancement chips
            card_chips = float(sc.effective_nominal())
            if sc.is_stone:
                card_chips += float(sc.ability.get("bonus") or 50)
            elif sc.enhancement == "m_bonus":
                card_chips += float(sc.ability.get("bonus") or 30)
            card_chips += float(sc.ability.get("perma_bonus") or 0)
            if sc.edition == "foil":
                card_chips += 50.0
            chips += card_chips

            # 1b. Card enhancement & edition mult
            if sc.enhancement == "m_mult":
                m_add = float(sc.ability.get("mult") or 4.0)
                mult += m_add
                ev_mult += m_add
            elif sc.enhancement == "m_lucky":
                p = min(1.0, prob_norm / 5.0)
                ev_mult += 20.0 * p
                if p >= 1.0:
                    mult += 20.0
                elif "Lucky card (+20 Mult @ " not in "".join(rng_notes):
                    rng_notes.append(f"Lucky card (+20 Mult @ {int(p * 100)}%)")
            elif sc.enhancement == "m_glass":
                mult *= 2.0
                ev_mult *= 2.0

            if sc.edition == "holo":
                mult += 10.0
                ev_mult += 10.0
            elif sc.edition == "polychrome":
                mult *= 1.5
                ev_mult *= 1.5

            # 1c. Per-card Jokers (left-to-right)
            for rj in resolved_jokers:
                if rj is None:
                    continue
                jk = rj.key
                if jk == "j_greedy_joker" and sc.matches_suit("D", smeared):
                    v = _extra_num(rj, "s_mult", 3.0)
                    mult += v
                    ev_mult += v
                elif jk == "j_lusty_joker" and sc.matches_suit("H", smeared):
                    v = _extra_num(rj, "s_mult", 3.0)
                    mult += v
                    ev_mult += v
                elif jk == "j_wrathful_joker" and sc.matches_suit("S", smeared):
                    v = _extra_num(rj, "s_mult", 3.0)
                    mult += v
                    ev_mult += v
                elif jk == "j_gluttenous_joker" and sc.matches_suit("C", smeared):
                    v = _extra_num(rj, "s_mult", 3.0)
                    mult += v
                    ev_mult += v
                elif jk == "j_onyx_agate" and sc.matches_suit("C", smeared):
                    v = _extra_num(rj, default=7.0)
                    mult += v
                    ev_mult += v
                elif jk == "j_arrowhead" and sc.matches_suit("S", smeared):
                    chips += _extra_num(rj, default=50.0)
                elif jk == "j_bloodstone" and sc.matches_suit("H", smeared):
                    p = min(1.0, prob_norm / 2.0)
                    xm = _extra_num(rj, "Xmult", 1.5)
                    if p >= 1.0:
                        mult *= xm
                        ev_mult *= xm
                    else:
                        ev_mult *= (1.0 - p) + p * xm
                        if "Bloodstone" not in "".join(rng_notes):
                            rng_notes.append(f"Bloodstone (×{xm} @ {int(p * 100)}%)")
                elif jk == "j_fibonacci" and rank_id in (14, 2, 3, 5, 8):
                    v = _extra_num(rj, default=8.0)
                    mult += v
                    ev_mult += v
                elif jk == "j_even_steven" and rank_id in (2, 4, 6, 8, 10):
                    v = _extra_num(rj, default=4.0)
                    mult += v
                    ev_mult += v
                elif jk == "j_odd_todd" and rank_id in (14, 3, 5, 7, 9):
                    chips += _extra_num(rj, default=31.0)
                elif jk == "j_scholar" and rank_id == 14:
                    chips += _extra_num(rj, "chips", 20.0)
                    v = _extra_num(rj, "mult", 4.0)
                    mult += v
                    ev_mult += v
                elif jk == "j_walkie_talkie" and rank_id in (10, 4):
                    chips += _extra_num(rj, "chips", 10.0)
                    v = _extra_num(rj, "mult", 4.0)
                    mult += v
                    ev_mult += v
                elif jk == "j_scary_face" and is_face:
                    chips += _extra_num(rj, default=30.0)
                elif jk == "j_smiley" and is_face:
                    v = _extra_num(rj, default=5.0)
                    mult += v
                    ev_mult += v
                elif jk == "j_photograph" and id(sc) == first_face_card_id:
                    xm = _extra_num(rj, default=2.0)
                    mult *= xm
                    ev_mult *= xm
                elif jk == "j_triboulet" and rank_id in (12, 13):
                    xm = _extra_num(rj, default=2.0)
                    mult *= xm
                    ev_mult *= xm
                elif jk == "j_ancient":
                    anc_suit = state.current_round.ancient_suit
                    if anc_suit and sc.matches_suit(anc_suit, smeared):
                        xm = _extra_num(rj, default=1.5)
                        mult *= xm
                        ev_mult *= xm
                elif jk == "j_idol":
                    idol = state.current_round.idol_card or {}
                    i_suit, i_rank = idol.get("suit"), idol.get("rank")
                    if i_suit and i_rank and sc.rank == i_rank and sc.matches_suit(i_suit, smeared):
                        xm = _extra_num(rj, default=2.0)
                        mult *= xm
                        ev_mult *= xm

    # =========================================================================
    # PHASE 2: Held-in-Hand Cards (left-to-right!)
    # =========================================================================
    mime_count = sum(1 for rj in resolved_jokers if rj is not None and rj.key == "j_mime")
    end_gold_dollars = 0
    blue_seals = 0

    for hc in held_cards:
        if hc.seal == "Blue" and not hc.debuff:
            blue_seals += 1
        if hc.debuff or hc.hidden:
            continue

        h_retriggers = 1 + (1 if hc.seal == "Red" else 0) + mime_count
        if hc.enhancement == "m_gold":
            end_gold_dollars += 3 * h_retriggers

        for _ in range(h_retriggers):
            if hc.enhancement == "m_steel":
                h_xm = float(hc.ability.get("h_x_mult") or 1.5)
                mult *= h_xm
                ev_mult *= h_xm

            for rj in resolved_jokers:
                if rj is None:
                    continue
                if rj.key == "j_raised_fist" and id(hc) == raised_fist_card_id:
                    rf_add = 2.0 * float(hc.effective_nominal())
                    mult += rf_add
                    ev_mult += rf_add
                elif rj.key == "j_shoot_the_moon" and hc.effective_rank_id() == 12:
                    stm = _extra_num(rj, default=13.0)
                    mult += stm
                    ev_mult += stm
                elif rj.key == "j_baron" and hc.effective_rank_id() == 13:
                    bxm = _extra_num(rj, default=1.5)
                    mult *= bxm
                    ev_mult *= bxm

    # =========================================================================
    # PHASE 3: Main Joker Row (left-to-right) + Editions + Baseball Card
    # =========================================================================
    baseball_count = sum(1 for rj in resolved_jokers if rj is not None and rj.key == "j_baseball")
    all_held_black = bool(held_cards) and all(
        (hc.matches_suit("S", smeared) or hc.matches_suit("C", smeared))
        for hc in held_cards
        if not hc.is_stone and not hc.hidden
    )

    for raw_j, rj in zip(jokers, resolved_jokers):
        if not raw_j.debuff and not raw_j.hidden:
            if raw_j.edition == "foil":
                chips += 50.0
            elif raw_j.edition == "holo":
                mult += 10.0
                ev_mult += 10.0

        if rj is not None:
            jk = rj.key
            ab = rj.ability

            # Standard flat / scaling Joker effects
            if jk == "j_joker":
                m = float(ab.get("mult") or 4.0)
                mult += m
                ev_mult += m
            elif jk in ("j_jolly", "j_zany", "j_mad", "j_crazy", "j_droll"):
                req_type = str(ab.get("type") or _joker_hand_type(jk))
                if req_type in contained:
                    tm = float(ab.get("t_mult") or 8.0)
                    mult += tm
                    ev_mult += tm
            elif jk in ("j_sly", "j_wily", "j_clever", "j_devious", "j_crafty"):
                req_type = str(ab.get("type") or _joker_hand_type(jk))
                if req_type in contained:
                    chips += float(ab.get("t_chips") or 50.0)
            elif jk == "j_half" and len(played_cards) <= int(_extra_num(rj, "size", 3)):
                hm = _extra_num(rj, "mult", 20.0)
                mult += hm
                ev_mult += hm
            elif jk == "j_stencil":
                xm = float(ab.get("x_mult") or max(1, state.jokers.limit - len(jokers) + 1))
                mult *= xm
                ev_mult *= xm
            elif jk == "j_banner":
                chips += float(state.current_round.discards_left) * _extra_num(rj, default=30.0)
            elif jk == "j_mystic_summit" and state.current_round.discards_left == 0:
                mm = _extra_num(rj, "mult", 15.0)
                mult += mm
                ev_mult += mm
            elif jk == "j_abstract":
                am = float(len(jokers)) * _extra_num(rj, default=3.0)
                mult += am
                ev_mult += am
            elif jk == "j_supernova":
                sn = float((h_stats.played if h_stats else 0) + 1)
                mult += sn
                ev_mult += sn
            elif jk == "j_BULL" or jk == "j_bull":
                chips += max(0.0, float(state.run.dollars)) * _extra_num(rj, default=2.0)
            elif jk == "j_bootstraps":
                tiers = max(0, state.run.dollars // int(_extra_num(rj, "dollars", 5) or 5))
                bm = float(tiers) * _extra_num(rj, "mult", 2.0)
                mult += bm
                ev_mult += bm
            elif jk == "j_swashbuckler":
                sw = float(ab.get("mult") or sum(j.sell_cost for j in jokers if j is not raw_j))
                mult += sw
                ev_mult += sw
            elif jk == "j_fortune_teller":
                ft = float(state.run.consumeable_usage_total.get("tarot", 0))
                mult += ft
                ev_mult += ft
            elif jk == "j_erosion":
                missing = max(0, state.run.starting_deck_size - state.playing_cards_total)
                em = float(missing) * _extra_num(rj, default=4.0)
                mult += em
                ev_mult += em
            elif jk == "j_blue_joker":
                chips += float(state.deck_remaining.count) * _extra_num(rj, default=2.0)
            elif jk == "j_acrobat" and state.current_round.hands_left == 1:
                xm = _extra_num(rj, default=3.0)
                mult *= xm
                ev_mult *= xm
            elif jk == "j_card_sharp" and h_stats and h_stats.played_this_round > 0:
                xm = _extra_num(rj, "Xmult", 3.0)
                mult *= xm
                ev_mult *= xm
            elif jk == "j_blackboard" and all_held_black:
                xm = _extra_num(rj, default=3.0)
                mult *= xm
                ev_mult *= xm
            elif jk in ("j_duo", "j_trio", "j_family", "j_order", "j_tribe"):
                req_type = _joker_hand_type(jk)
                if req_type in contained:
                    xm = float(ab.get("x_mult") or _extra_num(rj, default=2.0))
                    mult *= xm
                    ev_mult *= xm
            elif jk == "j_seeing_double":
                has_club = any(sc.matches_suit("C", smeared) for sc in scoring_cards)
                has_other = any(
                    any(sc.matches_suit(s, smeared) for s in ("H", "D", "S")) for sc in scoring_cards
                )
                if has_club and has_other:
                    xm = _extra_num(rj, default=2.0)
                    mult *= xm
                    ev_mult *= xm
            elif jk == "j_flower_pot":
                suits_hit = {
                    s for s in ("H", "D", "C", "S") if any(sc.matches_suit(s, smeared) for sc in scoring_cards)
                }
                if len(suits_hit) >= 4:
                    xm = _extra_num(rj, default=3.0)
                    mult *= xm
                    ev_mult *= xm
            elif jk == "j_drivers_license":
                if int(ab.get("driver_tally") or 0) >= 16:
                    xm = _extra_num(rj, default=3.0)
                    mult *= xm
                    ev_mult *= xm
            elif jk == "j_loyalty_card":
                if ab.get("loyalty_remaining") == 0:
                    xm = _extra_num(rj, "Xmult", 4.0)
                    mult *= xm
                    ev_mult *= xm
            else:
                # Generic dynamic reader for scaling Jokers (Green Joker, Ride the Bus, Red Card,
                # Spare Trousers, Flash Card, Popcorn, Gros Michel, Cavendish, Ramen, Hologram,
                # Constellation, Vampire, Obelisk, Campfire, Throwback, Wee, Runner, Square, Castle, Ice Cream, etc.)
                chips += _extract_generic_chips(rj)
                g_mult = _extract_generic_add_mult(rj)
                mult += g_mult
                ev_mult += g_mult
                g_xmult = _extract_generic_x_mult(rj)
                if g_xmult > 1.0:
                    mult *= g_xmult
                    ev_mult *= g_xmult

        if not raw_j.debuff and not raw_j.hidden:
            if raw_j.edition == "polychrome":
                mult *= 1.5
                ev_mult *= 1.5
            if baseball_count > 0 and raw_j.rarity == 2:
                for _ in range(baseball_count):
                    mult *= 1.5
                    ev_mult *= 1.5

    # Observatory Voucher (Planet cards in consumable slot give ×1.5 for their hand, locale-independent)
    if "v_observatory" in state.run.used_vouchers:
        for cons in state.consumables.cards:
            if cons.set == "Planet" and (
                PLANET_KEY_TO_HAND.get(cons.key) == hand_type or (hand_type in cons.effect_text)
            ):
                mult *= 1.5
                ev_mult *= 1.5

    # =========================================================================
    # PHASE 4: Plasma Deck balancing
    # =========================================================================
    if state.run.deck_key == "b_plasma":
        bal = math.floor((chips + mult) / 2.0)
        ev_bal = math.floor((chips + ev_mult) / 2.0)
        total = int(bal * bal)
        ev_total = int(ev_bal * ev_bal)
    else:
        total = int(math.floor(chips * mult))
        ev_total = int(math.floor(chips * ev_mult))

    return ScoreResult(
        allowed=True,
        hand_type=hand_type,
        hand_level=level,
        chips=round(chips, 1),
        mult=round(mult, 2),
        total_score=total,
        expected_score=ev_total,
        scoring_card_indices=[c.index for c in scoring_cards],
        rng_notes=rng_notes,
        end_of_round_gold_dollars=end_gold_dollars,
        blue_seal_triggers=blue_seals,
    )


PLANET_KEY_TO_HAND: dict[str, str] = {
    "c_pluto": "High Card",
    "c_mercury": "Pair",
    "c_uranus": "Two Pair",
    "c_venus": "Three of a Kind",
    "c_saturn": "Straight",
    "c_jupiter": "Flush",
    "c_earth": "Full House",
    "c_mars": "Four of a Kind",
    "c_neptune": "Straight Flush",
    "c_planet_x": "Five of a Kind",
    "c_ceres": "Flush House",
    "c_eris": "Flush Five",
}


def _joker_hand_type(jk: str) -> str:
    mapping = {
        "j_jolly": "Pair",
        "j_sly": "Pair",
        "j_duo": "Pair",
        "j_zany": "Three of a Kind",
        "j_wily": "Three of a Kind",
        "j_trio": "Three of a Kind",
        "j_mad": "Two Pair",
        "j_clever": "Two Pair",
        "j_family": "Four of a Kind",
        "j_crazy": "Straight",
        "j_devious": "Straight",
        "j_order": "Straight",
        "j_droll": "Flush",
        "j_crafty": "Flush",
        "j_tribe": "Flush",
    }
    return mapping.get(jk, "")


def _extract_generic_chips(rj: CardModel) -> float:
    ab = rj.ability
    ex = ab.get("extra")
    if isinstance(ex, dict) and isinstance(ex.get("chips"), (int, float)):
        # Runner, Square, Wee, Castle, Ice Cream
        if rj.key in ("j_runner", "j_square", "j_wee", "j_castle", "j_ice_cream", "j_stuntman"):
            return float(ex["chips"])
    if isinstance(ab.get("t_chips"), (int, float)) and ab["t_chips"] > 0:
        return float(ab["t_chips"])
    return 0.0


def _extract_generic_add_mult(rj: CardModel) -> float:
    ab = rj.ability
    if isinstance(ab.get("mult"), (int, float)) and ab["mult"] > 0:
        return float(ab["mult"])
    ex = ab.get("extra")
    if isinstance(ex, dict) and isinstance(ex.get("mult"), (int, float)):
        if rj.key in ("j_gros_michel", "j_popcorn", "j_red_card", "j_spare_trousers", "j_flash"):
            return float(ex["mult"])
    return 0.0


def _extract_generic_x_mult(rj: CardModel) -> float:
    ab = rj.ability
    for k in ("x_mult", "caino_xmult"):
        v = ab.get(k)
        if isinstance(v, (int, float)) and v > 1.0:
            return float(v)
    ex = ab.get("extra")
    if isinstance(ex, dict):
        for k in ("Xmult", "x_mult"):
            v = ex.get(k)
            if isinstance(v, (int, float)) and v > 1.0 and rj.key in ("j_cavendish", "j_ramen", "j_yorick"):
                return float(v)
    return 1.0


def suggest_optimal_joker_order(
    state: GameStateModel,
    played_cards: list[CardModel],
    held_cards: list[CardModel],
    jokers_override: list[CardModel] | None = None,
) -> tuple[list[int], ScoreResult] | None:
    """Search for a better Joker left-to-right order (exact permutations for <=6 Jokers)."""
    jokers = jokers_override if jokers_override is not None else state.jokers.cards
    n = len(jokers)
    if n <= 1 or n > 6:
        return None

    import itertools

    current_res = score_play(state, played_cards, held_cards, jokers)
    best_score = current_res.total_score
    best_perm: tuple[int, ...] | None = None
    best_res = current_res

    has_order_sensitive = any(
        j.edition in ("polychrome", "holo")
        or j.key in ("j_blueprint", "j_brainstorm", "j_baseball")
        or _extract_generic_x_mult(j) > 1.0
        or j.key
        in (
            "j_duo",
            "j_trio",
            "j_family",
            "j_order",
            "j_tribe",
            "j_acrobat",
            "j_card_sharp",
            "j_blackboard",
            "j_stencil",
            "j_drivers_license",
            "j_loyalty_card",
            "j_seeing_double",
            "j_flower_pot",
        )
        for j in jokers
    )
    if not has_order_sensitive:
        return None

    for perm in itertools.permutations(range(n)):
        cand_jokers = [jokers[i] for i in perm]
        res = score_play(state, played_cards, held_cards, cand_jokers)
        if res.total_score > best_score:
            best_score = res.total_score
            best_perm = perm
            best_res = res

    if best_perm is not None and list(best_perm) != list(range(n)):
        return list(best_perm), best_res
    return None


def suggest_optimal_hand_order(
    state: GameStateModel,
    played_indices: list[int],
) -> tuple[list[int], ScoreResult] | None:
    """Check if rearranging `G.hand` (+Mult left of XMult in both played & held cards) yields higher score."""
    hand = state.hand.cards
    if len(hand) <= 1:
        return None

    played_set = set(played_indices)
    cur_played = [c for c in hand if c.index in played_set]
    cur_held = [c for c in hand if c.index not in played_set]
    cur_res = score_play(state, cur_played, cur_held)

    # Order played: +Mult (Empress / Holo) -> neutral -> XMult (Glass / Polychrome)
    opt_played = sorted(
        cur_played,
        key=lambda c: (
            2
            if (c.enhancement == "m_glass" or c.edition == "polychrome")
            else (0 if (c.enhancement == "m_mult" or c.edition == "holo") else 1),
            c.index,
        ),
    )
    # Order held: +Mult (Queens / non-Steel / non-King) LEFT of XMult (Steel / Baron Kings)
    opt_held = sorted(
        cur_held,
        key=lambda c: (1 if (c.enhancement == "m_steel" or c.effective_rank_id() == 13) else 0, c.index),
    )

    opt_res = score_play(state, opt_played, opt_held)
    if opt_res.total_score <= cur_res.total_score:
        return None

    # Build full 0-based `G.hand` permutation placing opt_played followed by opt_held
    new_hand_order = [c.index for c in opt_played] + [c.index for c in opt_held]
    if new_hand_order == [c.index for c in hand]:
        return None
    return new_hand_order, opt_res
