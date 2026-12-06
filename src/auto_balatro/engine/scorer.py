"""Fast deterministic Balatro scorer, Joker/Hand order optimizer & candidate generator."""

from __future__ import annotations

import itertools
import math
from collections import defaultdict
from dataclasses import dataclass, field

from auto_balatro.engine.hand_eval import DEFAULT_BASE_HANDS, EvaluatedHand, evaluate_poker_hand
from auto_balatro.models import CardModel, GameStateModel, RANK_ORDER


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

# All 29 vanilla Jokers with `blueprint_compat = false` in Balatro 1.0.1o `game.lua`.
# Used as a fallback when fixtures omit `blueprint_compat`, while live bridge v4+ exports it directly.
VANILLA_BLUEPRINT_INCOMPATIBLE: frozenset[str] = frozenset(
    {
        "j_four_fingers",
        "j_credit_card",
        "j_chaos",
        "j_delayed_grat",
        "j_pareidolia",
        "j_egg",
        "j_splash",
        "j_sixth_sense",
        "j_shortcut",
        "j_cloud_9",
        "j_rocket",
        "j_midas_mask",
        "j_gift",
        "j_turtle_bean",
        "j_to_the_moon",
        "j_juggler",
        "j_drunkard",
        "j_golden",
        "j_trading",
        "j_mr_bones",
        "j_troubadour",
        "j_smeared",
        "j_ring_master",
        "j_merry_andy",
        "j_oops",
        "j_invisible",
        "j_satellite",
        "j_astronomer",
        "j_chicot",
    }
)

ORDER_SENSITIVE_JOKERS: frozenset[str] = frozenset(
    {
        "j_blueprint",
        "j_brainstorm",
        "j_baseball",
        "j_steel_joker",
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
        "j_cavendish",
        "j_ramen",
        "j_yorick",
        "j_caino",
        "j_obelisk",
        "j_vampire",
        "j_throwback",
        "j_campfire",
        "j_hit_the_road",
        "j_photograph",
        "j_triboulet",
        "j_ancient",
        "j_idol",
        "j_bloodstone",
        "j_baron",
        "j_hanging_chad",
    }
)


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
    warnings: list[str] = field(default_factory=list)
    end_of_round_gold_dollars: int = 0
    played_dollars: int = 0
    expected_played_dollars: float = 0.0
    blue_seal_triggers: int = 0
    glass_cards_played: int = 0


@dataclass(slots=True)
class ScoringContext:
    """Pre-resolved invariant context shared across all subset evaluations in a turn."""

    jokers: list[CardModel]
    resolved_jokers: list[CardModel | None]
    four_fingers: bool
    shortcut: bool
    smeared: bool
    splash: bool
    pareidolia: bool
    blind_key: str
    prob_norm: float
    mime_count: int
    baseball_count: int
    has_observatory: bool
    has_hanging_chad: bool
    has_photograph: bool
    has_played_order_joker: bool
    has_held_order_joker: bool
    steel_deck_count: int
    stone_deck_count: int
    enhanced_deck_count: int
    skips: int
    stencil_xmult: float


def _resolve_joker_target(jokers: list[CardModel], idx: int, depth: int = 0) -> CardModel | None:
    """Resolve Blueprint (copies right) and Brainstorm (copies leftmost) chains safely.

    Respects `blueprint_compat = false` (exported from Balatro `center.blueprint_compat` plus
    the complete 29-Joker vanilla fallback list) when resolving copied targets (`depth > 0`).
    """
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
    if depth > 0 and ((not j.blueprint_compat) or (j.key in VANILLA_BLUEPRINT_INCOMPATIBLE)):
        return None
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


def _deck_enhancement_count(state: GameStateModel, enh_key: str) -> int:
    if state.full_deck_summary is not None:
        return int(state.full_deck_summary.enhancement_counts.get(enh_key, 0))
    # Fallback when full_deck_summary isn't provided (e.g. unit test fixtures)
    return sum(
        1 for c in (*state.hand.cards, *state.deck_remaining.cards) if c.enhancement == enh_key
    )


def _deck_total_enhanced_count(state: GameStateModel) -> int:
    if state.full_deck_summary is not None:
        return sum(int(v) for v in state.full_deck_summary.enhancement_counts.values())
    return sum(1 for c in (*state.hand.cards, *state.deck_remaining.cards) if c.enhancement)


def build_scoring_context(
    state: GameStateModel,
    jokers_override: list[CardModel] | None = None,
    *,
    joker_limit_override: int | None = None,
) -> ScoringContext:
    jokers = jokers_override if jokers_override is not None else state.jokers.cards
    resolved_jokers = [_resolve_joker_target(jokers, i) for i in range(len(jokers))]
    active_keys = {rj.key for rj in resolved_jokers if rj is not None}

    blind = state.blinds.active
    blind_key = blind.key if (blind and not blind.disabled) else ""

    raw_limit = joker_limit_override if joker_limit_override is not None else state.jokers.limit
    joker_limit = max(raw_limit, len(jokers))
    stencil_copies = sum(1 for j in jokers if j.key == "j_stencil")
    stencil_xmult = float(max(1, joker_limit - len(jokers) + stencil_copies))

    has_chad = "j_hanging_chad" in active_keys
    has_photo = "j_photograph" in active_keys
    has_played_order = has_chad or has_photo or bool(
        active_keys
        & {
            "j_sock_and_buskin",
            "j_hack",
            "j_dusk",
            "j_seltzer",
            "j_triboulet",
            "j_ancient",
            "j_idol",
            "j_bloodstone",
            "j_smiley",
            "j_fibonacci",
            "j_even_steven",
            "j_scholar",
            "j_walkie_talkie",
            "j_onyx_agate",
            "j_greedy_joker",
            "j_lusty_joker",
            "j_wrathful_joker",
            "j_gluttenous_joker",
        }
    )
    has_held_add_mult = bool(active_keys & {"j_shoot_the_moon", "j_raised_fist"})
    has_held_order = has_held_add_mult

    return ScoringContext(
        jokers=jokers,
        resolved_jokers=resolved_jokers,
        four_fingers="j_four_fingers" in active_keys,
        shortcut="j_shortcut" in active_keys,
        smeared="j_smeared" in active_keys,
        splash="j_splash" in active_keys,
        pareidolia="j_pareidolia" in active_keys,
        blind_key=blind_key,
        prob_norm=max(1.0, float(state.run.probabilities_normal or 1.0)),
        mime_count=sum(1 for rj in resolved_jokers if rj is not None and rj.key == "j_mime"),
        baseball_count=sum(1 for rj in resolved_jokers if rj is not None and rj.key == "j_baseball"),
        has_observatory="v_observatory" in state.run.used_vouchers,
        has_hanging_chad=has_chad,
        has_photograph=has_photo,
        has_played_order_joker=has_played_order,
        has_held_order_joker=has_held_order,
        steel_deck_count=_deck_enhancement_count(state, "m_steel"),
        stone_deck_count=_deck_enhancement_count(state, "m_stone"),
        enhanced_deck_count=_deck_total_enhanced_count(state),
        skips=int(state.run.skips or 0),
        stencil_xmult=stencil_xmult,
    )


def score_play(
    state: GameStateModel,
    played_cards: list[CardModel],
    held_cards: list[CardModel],
    jokers_override: list[CardModel] | None = None,
    *,
    ctx: ScoringContext | None = None,
    ev_hand_override: EvaluatedHand | None = None,
    joker_limit_override: int | None = None,
    card_sharp_active_override: bool | None = None,
) -> ScoreResult:
    """Deterministically score `played_cards` (left-to-right) with `held_cards` remaining in hand."""
    if not played_cards:
        return ScoreResult(allowed=False, disallow_reason="No cards selected")

    if ctx is None or jokers_override is not None or joker_limit_override is not None:
        ctx = build_scoring_context(
            state,
            jokers_override=jokers_override,
            joker_limit_override=joker_limit_override,
        )

    jokers = ctx.jokers
    resolved_jokers = ctx.resolved_jokers
    smeared = ctx.smeared
    pareidolia = ctx.pareidolia
    blind_key = ctx.blind_key
    prob_norm = ctx.prob_norm

    ev_hand = (
        ev_hand_override
        if ev_hand_override is not None
        else evaluate_poker_hand(
            played_cards,
            four_fingers=ctx.four_fingers,
            shortcut=ctx.shortcut,
            smeared=smeared,
            splash=ctx.splash,
        )
    )
    hand_type = ev_hand.hand_type
    scoring_cards = ev_hand.scoring_cards
    contained = ev_hand.contained_hands

    # Boss Blind play-legality gates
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
    warnings: list[str] = []

    if any(c.hidden for c in played_cards):
        rng_notes.append("Includes face-down card(s); hidden cards are conservatively treated as 0 bonus")
    if any(c.hidden for c in held_cards):
        rng_notes.append("Includes face-down held card(s); hidden Steel/Baron/Queen bonuses conservatively treated as 0")

    # Boss Blind non-blocking hazard warnings (The Ox, The Tooth, The Hook, Verdant Leaf)
    if blind_key == "bl_ox":
        most_played = state.current_round.most_played_poker_hand
        if not most_played and state.poker_hands:
            vis = [(k, v.played) for k, v in state.poker_hands.items() if v.visible]
            if vis:
                most_played = max(vis, key=lambda kv: kv[1])[0]
        if most_played and hand_type == most_played and state.run.dollars > 0:
            warnings.append(
                f"The Ox sets money to $0 if you play {hand_type} (loses ${state.run.dollars})!"
            )
    elif blind_key == "bl_tooth":
        warnings.append(f"The Tooth costs -$1 per played card (-${len(played_cards)} total)")
    elif blind_key == "bl_hook" and held_cards:
        has_held_value = any(
            hc.enhancement in ("m_steel", "m_gold")
            or hc.seal == "Blue"
            or hc.effective_rank_id() in (12, 13)
            for hc in held_cards
        ) or any(rj is not None and rj.key == "j_blackboard" for rj in resolved_jokers)
        if has_held_value:
            warnings.append(
                "The Hook randomly discards 2 held cards BEFORE scoring — Steel/Baron/Blue Seal/Blackboard values may drop!"
            )
            rng_notes.append("The Hook randomly discards 2 held cards before Phase 2")
    elif blind_key == "bl_final_leaf" and any(c.debuff for c in played_cards):
        warnings.append("Verdant Leaf debuffs all cards until 1 Joker is sold")

    # =========================================================================
    # PHASE 0: `context.before` Pre-Scoring Joker Scaling & Resets (not copied by Blueprint)
    # =========================================================================
    pre_chips_override: dict[int, float] = {}
    pre_mult_override: dict[int, float] = {}
    pre_xmult_override: dict[int, float] = {}
    vampired_card_ids: set[int] = set()

    for j in jokers:
        if j.debuff or j.hidden:
            continue
        jk = j.key
        ab = j.ability
        jid = id(j)
        if jk == "j_green_joker":
            cur = float(ab.get("mult") or 0.0)
            pre_mult_override[jid] = cur + _extra_num(j, "hand_add", 1.0)
        elif jk == "j_ride_the_bus":
            cur = float(ab.get("mult") or 0.0)
            has_scoring_face = any(sc.is_face(pareidolia) and not sc.debuff for sc in scoring_cards)
            if has_scoring_face:
                pre_mult_override[jid] = 0.0
                if cur > 0:
                    warnings.append(
                        f"Ride the Bus resets from +{int(cur)} Mult to 0 (scoring face card played)"
                    )
            else:
                pre_mult_override[jid] = cur + _extra_num(j, default=1.0)
        elif jk == "j_obelisk":
            cur_xm = float(ab.get("x_mult") or 1.0)
            played_after = (h_stats.played if h_stats else 0) + 1
            if state.poker_hands:
                # Matches Balatro 1.0.1o `state_events.lua:574` + `card.lua:3545`:
                # `hands[hand_type].played` increments BEFORE `context.before`, so ties reset too!
                has_other_ge = any(
                    k != hand_type and v.visible and v.played >= played_after
                    for k, v in state.poker_hands.items()
                )
                obelisk_resets = not has_other_ge
            else:
                obelisk_resets = state.current_round.most_played_poker_hand == hand_type
            if obelisk_resets:
                pre_xmult_override[jid] = 1.0
                if cur_xm > 1.0:
                    warnings.append(
                        f"Obelisk resets from ×{cur_xm:.1f} to ×1.0 (playing most-played hand '{hand_type}')"
                    )
            else:
                pre_xmult_override[jid] = cur_xm + _extra_num(j, default=0.2)
        elif jk in ("j_trousers", "j_spare_trousers"):
            cur = float(ab.get("mult") or _extra_num(j, "mult", 0.0))
            if "Two Pair" in contained or "Full House" in contained:
                pre_mult_override[jid] = cur + _extra_num(j, default=2.0)
        elif jk == "j_square":
            if len(played_cards) == 4:
                cur = _extra_num(j, "chips", 0.0)
                pre_chips_override[jid] = cur + _extra_num(j, "chip_mod", 4.0)
        elif jk == "j_runner":
            if "Straight" in contained:
                cur = _extra_num(j, "chips", 0.0)
                pre_chips_override[jid] = cur + _extra_num(j, "chip_mod", 15.0)
        elif jk == "j_vampire":
            stripped = 0
            for sc in scoring_cards:
                if sc.enhancement and not sc.debuff and not sc.hidden and id(sc) not in vampired_card_ids:
                    vampired_card_ids.add(id(sc))
                    stripped += 1
            if stripped > 0:
                gain = _extra_num(j, default=0.1) * stripped
                cur_xm = float(ab.get("x_mult") or 1.0)
                pre_xmult_override[jid] = cur_xm + gain
                warnings.append(
                    f"Vampire strips enhancements from {stripped} scoring card(s) (+{gain:.1f} XMult)"
                )

    wee_jokers = [j for j in jokers if not j.debuff and not j.hidden and j.key == "j_wee"]
    for wj in wee_jokers:
        pre_chips_override[id(wj)] = _extra_num(wj, "chips", 0.0)

    first_face_card_id: int | None = None
    for sc in scoring_cards:
        if sc.is_face(pareidolia):
            first_face_card_id = id(sc)
            break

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
    glass_cards_played = 0
    played_dollars = -len(played_cards) if blind_key == "bl_tooth" else 0
    ev_played_dollars = float(played_dollars)
    for sc_idx, sc in enumerate(scoring_cards):
        if sc.debuff or sc.hidden:
            continue
        sc_enh = None if id(sc) in vampired_card_ids else sc.enhancement
        sc_is_stone = sc.is_stone and (id(sc) not in vampired_card_ids)
        if sc_enh == "m_glass":
            glass_cards_played += 1

        retriggers = 1 + (1 if sc.seal == "Red" else 0)
        rank_id = sc.effective_rank_id()
        is_face = sc.is_face(pareidolia)

        for rj in resolved_jokers:
            if rj is None:
                continue
            jk = rj.key
            if jk == "j_hanging_chad" and sc_idx == 0:
                retriggers += int(_extra_num(rj, default=2))
            elif jk == "j_sock_and_buskin" and is_face:
                retriggers += 1
            elif jk == "j_hack" and rank_id in (2, 3, 4, 5):
                retriggers += 1
            elif jk == "j_dusk" and state.current_round.hands_left == 1:
                retriggers += 1
            elif jk == "j_seltzer":
                retriggers += 1

        for _ in range(retriggers):
            card_chips = float(sc.effective_nominal())
            if sc_is_stone:
                card_chips += float(sc.ability.get("bonus") or 50)
            elif sc_enh == "m_bonus":
                card_chips += float(sc.ability.get("bonus") or 30)
            card_chips += float(sc.ability.get("perma_bonus") or 0)
            if sc.edition == "foil":
                card_chips += 50.0
            chips += card_chips

            if sc.seal == "Gold":
                played_dollars += 3
                ev_played_dollars += 3.0

            if sc_enh == "m_mult":
                m_add = float(sc.ability.get("mult") or 4.0)
                mult += m_add
                ev_mult += m_add
            elif sc_enh == "m_lucky":
                p = min(1.0, prob_norm / 5.0)
                ev_mult += 20.0 * p
                p_cash = min(1.0, prob_norm / 15.0)
                ev_played_dollars += 20.0 * p_cash
                if p_cash >= 1.0:
                    played_dollars += 20
                if p >= 1.0:
                    mult += 20.0
                elif not any(n.startswith("Lucky card") for n in rng_notes):
                    rng_notes.append(f"Lucky card (+20 Mult @ {int(p * 100)}%)")
            elif sc_enh == "m_glass":
                mult *= 2.0
                ev_mult *= 2.0

            if sc.edition == "holo":
                mult += 10.0
                ev_mult += 10.0
            elif sc.edition == "polychrome":
                mult *= 1.5
                ev_mult *= 1.5

            if rank_id == 2 and wee_jokers:
                for wj in wee_jokers:
                    pre_chips_override[id(wj)] += _extra_num(wj, "chip_mod", 8.0)

            for rj in resolved_jokers:
                if rj is None:
                    continue
                jk = rj.key
                if jk == "j_rough_gem" and sc.matches_suit("D", smeared):
                    rg = int(_extra_num(rj, default=1.0))
                    played_dollars += rg
                    ev_played_dollars += float(rg)
                elif jk == "j_ticket" and sc_enh == "m_gold":
                    gt = int(_extra_num(rj, default=4.0))
                    played_dollars += gt
                    ev_played_dollars += float(gt)
                elif jk == "j_business" and is_face:
                    p_biz = min(1.0, prob_norm / 2.0)
                    ev_played_dollars += 2.0 * p_biz
                    if p_biz >= 1.0:
                        played_dollars += 2
                elif jk == "j_greedy_joker" and sc.matches_suit("D", smeared):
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
                        if not any(n.startswith("Bloodstone") for n in rng_notes):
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
    # PHASE 2: Held-in-Hand Cards (left-to-right)
    # =========================================================================
    end_gold_dollars = 0
    blue_seals = 0

    for hc in held_cards:
        if hc.seal == "Blue" and not hc.debuff:
            blue_seals += 1
        if hc.debuff or hc.hidden:
            continue

        h_retriggers = 1 + (1 if hc.seal == "Red" else 0) + ctx.mime_count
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
    # Matches Balatro 1.0.1o `card.lua` Blackboard: empty held hand triggers ×3 (0 == 0),
    # while any held Stone Card (or hidden card) breaks Blackboard.
    all_held_black = all(
        (not hc.is_stone)
        and (not hc.hidden)
        and (hc.matches_suit("S", smeared) or hc.matches_suit("C", smeared))
        for hc in held_cards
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

            if jk == "j_joker":
                m = float(ab.get("mult") or 4.0)
                mult += m
                ev_mult += m
            elif jk in ("j_jolly", "j_zany", "j_mad", "j_crazy", "j_droll"):
                req_type = _joker_hand_type(jk) or str(ab.get("type") or "")
                if req_type in contained:
                    tm = float(ab.get("t_mult") or 8.0)
                    mult += tm
                    ev_mult += tm
            elif jk in ("j_sly", "j_wily", "j_clever", "j_devious", "j_crafty"):
                req_type = _joker_hand_type(jk) or str(ab.get("type") or "")
                if req_type in contained:
                    chips += float(ab.get("t_chips") or 50.0)
            elif jk == "j_half" and len(played_cards) <= int(_extra_num(rj, "size", 3)):
                hm = _extra_num(rj, "mult", 20.0)
                mult += hm
                ev_mult += hm
            elif jk == "j_stencil":
                xm = ctx.stencil_xmult
                mult *= xm
                ev_mult *= xm
            elif jk == "j_steel_joker":
                tally = ab.get("steel_tally")
                steel_n = int(tally) if isinstance(tally, (int, float)) else ctx.steel_deck_count
                if steel_n > 0:
                    xm = 1.0 + _extra_num(rj, default=0.2) * steel_n
                    mult *= xm
                    ev_mult *= xm
            elif jk == "j_stone":
                tally = ab.get("stone_tally")
                stone_n = int(tally) if isinstance(tally, (int, float)) else ctx.stone_deck_count
                if stone_n > 0:
                    chips += _extra_num(rj, default=25.0) * stone_n
            elif jk == "j_stuntman":
                chips += _extra_num(rj, "chip_mod", _extra_num(rj, "chips", 250.0))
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
            elif jk in ("j_bull", "j_BULL"):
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
            elif jk == "j_card_sharp":
                if card_sharp_active_override is not None:
                    cs_active = card_sharp_active_override
                elif state.phase != "SELECTING_HAND":
                    # Avoid leaking stale `played_this_round` from the previous blind during Shop/Pack/Blind-Select!
                    cs_active = False
                else:
                    cs_active = bool(h_stats and h_stats.played_this_round > 0)
                if cs_active:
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
                raw_tally = ab.get("driver_tally")
                enh_n = int(raw_tally) if isinstance(raw_tally, (int, float)) else ctx.enhanced_deck_count
                if enh_n >= 16:
                    xm = _extra_num(rj, default=3.0)
                    mult *= xm
                    ev_mult *= xm
            elif jk == "j_loyalty_card":
                if ab.get("loyalty_remaining") == 0:
                    xm = _extra_num(rj, "Xmult", 4.0)
                    mult *= xm
                    ev_mult *= xm
            else:
                rjid = id(rj)
                chips += pre_chips_override[rjid] if rjid in pre_chips_override else _extract_generic_chips(rj)
                g_mult = pre_mult_override[rjid] if rjid in pre_mult_override else _extract_generic_add_mult(rj)
                mult += g_mult
                ev_mult += g_mult
                g_xmult = pre_xmult_override[rjid] if rjid in pre_xmult_override else _extract_generic_x_mult(rj, ctx)
                if g_xmult > 1.0:
                    mult *= g_xmult
                    ev_mult *= g_xmult

        if not raw_j.debuff and not raw_j.hidden:
            if raw_j.edition == "polychrome":
                mult *= 1.5
                ev_mult *= 1.5
            if ctx.baseball_count > 0 and raw_j.rarity == 2:
                for _ in range(ctx.baseball_count):
                    mult *= 1.5
                    ev_mult *= 1.5

    # Observatory Voucher (locale-independent via Planet center key)
    if ctx.has_observatory:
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

    if glass_cards_played > 0:
        shatter_pct = min(100, int(round((prob_norm / 4.0) * 100)))
        rng_notes.append(f"Glass shatter risk: {glass_cards_played} card(s) @ {shatter_pct}% each (once per card)")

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
        warnings=warnings,
        end_of_round_gold_dollars=end_gold_dollars,
        played_dollars=played_dollars,
        expected_played_dollars=round(ev_played_dollars, 2),
        blue_seal_triggers=blue_seals,
        glass_cards_played=glass_cards_played,
    )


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
    if isinstance(ex, dict):
        if isinstance(ex.get("chips"), (int, float)) and rj.key in (
            "j_runner",
            "j_square",
            "j_wee",
            "j_castle",
            "j_ice_cream",
            "j_stuntman",
        ):
            return float(ex["chips"])
        if isinstance(ex.get("chip_mod"), (int, float)) and rj.key == "j_stuntman":
            return float(ex["chip_mod"])
    if isinstance(ab.get("t_chips"), (int, float)) and ab["t_chips"] > 0:
        return float(ab["t_chips"])
    return 0.0


def _extract_generic_add_mult(rj: CardModel) -> float:
    ab = rj.ability
    if isinstance(ab.get("mult"), (int, float)) and ab["mult"] > 0:
        return float(ab["mult"])
    ex = ab.get("extra")
    if isinstance(ex, dict) and isinstance(ex.get("mult"), (int, float)):
        if rj.key in ("j_gros_michel", "j_popcorn", "j_red_card", "j_trousers", "j_spare_trousers", "j_flash"):
            return float(ex["mult"])
    return 0.0


def _extract_generic_x_mult(rj: CardModel, ctx: ScoringContext | None = None) -> float:
    ab = rj.ability
    if rj.key == "j_steel_joker":
        tally = ab.get("steel_tally")
        steel_n = int(tally) if isinstance(tally, (int, float)) else (ctx.steel_deck_count if ctx else 0)
        return 1.0 + _extra_num(rj, default=0.2) * steel_n if steel_n > 0 else 1.0
    if rj.key == "j_drivers_license":
        raw_tally = ab.get("driver_tally")
        enh_n = int(raw_tally) if isinstance(raw_tally, (int, float)) else (ctx.enhanced_deck_count if ctx else 0)
        return _extra_num(rj, default=3.0) if enh_n >= 16 else 1.0
    if rj.key == "j_throwback":
        raw_xm = ab.get("x_mult")
        if isinstance(raw_xm, (int, float)) and raw_xm > 1.0:
            return float(raw_xm)
        skips = ctx.skips if ctx else 0
        return 1.0 + _extra_num(rj, default=0.25) * skips if skips > 0 else 1.0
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


def generate_candidate_plays(
    hand_cards: list[CardModel],
    max_play: int,
    forced_cards: list[CardModel],
    *,
    four_fingers: bool = False,
    smeared: bool = False,
) -> list[list[CardModel]]:
    """Generate legal card subsets without ever blindly truncating 12-card hands.

    - <= 12 free cards: 100% exact exhaustive enumeration (<= 1,585 subsets, < 15ms with ScoringContext).
    - > 12 free cards (e.g. Serpent / Cryptid mega-hands): exact 1..3 card plays + structure-aware
      4..5 card Flush / Straight / Multi-of-a-kind / Full House / Enhanced candidates.
    """
    forced_ids = {id(c) for c in forced_cards}
    free_cards = [c for c in hand_cards if id(c) not in forced_ids]
    min_free = max(0, 1 - len(forced_cards))
    max_free = max(0, max_play - len(forced_cards))

    if len(free_cards) <= 12:
        out: list[list[CardModel]] = []
        for r in range(min_free, min(max_free, len(free_cards)) + 1):
            for combo in itertools.combinations(free_cards, r):
                out.append(sorted(forced_cards + list(combo), key=lambda c: c.index))
        return out

    # Ultra-large hand (> 12 free cards): exact 1..3 + structure-aware 4..5 candidates
    seen: set[tuple[int, ...]] = set()
    candidates: list[list[CardModel]] = []

    def _add(cards: list[CardModel]) -> None:
        if not (1 <= len(cards) <= max_play):
            return
        ordered = sorted(cards, key=lambda c: c.index)
        sig = tuple(c.index for c in ordered)
        if sig not in seen:
            seen.add(sig)
            candidates.append(ordered)

    # 1. All 1..3 free card combinations (exact for High Card / Pair / Two Pair / Trips + Steel/Baron holds)
    for r in range(min_free, min(3, max_free, len(free_cards)) + 1):
        for combo in itertools.combinations(free_cards, r):
            _add(forced_cards + list(combo))

    if max_free < 4:
        return candidates

    def _card_play_priority(c: CardModel) -> tuple[int, int, int]:
        enh_bonus = 3 if c.enhancement in ("m_glass", "m_mult", "m_bonus") else (1 if c.is_stone else 0)
        ed_bonus = 3 if c.edition in ("polychrome", "holo") else (1 if c.edition == "foil" else 0)
        seal_bonus = 2 if c.seal == "Red" else 0
        # Penalize playing Steel/Gold/Blue Seal cards slightly when picking top 4-5 card play buckets
        hold_penalty = -2 if (c.enhancement in ("m_steel", "m_gold") or c.seal == "Blue") else 0
        return (enh_bonus + ed_bonus + seal_bonus + hold_penalty, c.effective_rank_id(), -c.index)

    # 2. Per-suit Flush candidates (top 7 cards of each suit -> all 4..5 combos)
    suits = ["H", "S"] if smeared else ["H", "D", "C", "S"]
    for s in suits:
        suited = sorted(
            (c for c in free_cards if c.matches_suit(s, smeared=smeared)),
            key=_card_play_priority,
            reverse=True,
        )[:7]
        min_need = max(4 if four_fingers else 5, len(forced_cards) + 4) - len(forced_cards)
        for r in range(max(4, min_need), min(max_free, len(suited)) + 1):
            for combo in itertools.combinations(suited, r):
                _add(forced_cards + list(combo))

    # 3. Rank groups (4oaK, 5oaK, Full House, Flush House, Flush Five)
    by_rank: dict[int, list[CardModel]] = defaultdict(list)
    for c in free_cards:
        rid = c.effective_rank_id()
        if rid >= 2:
            by_rank[rid].append(c)
    for g in by_rank.values():
        g.sort(key=_card_play_priority, reverse=True)

    multi_ranks = [g for g in by_rank.values() if len(g) >= 2]
    for g in multi_ranks:
        if len(g) >= 4 and max_free >= 4:
            _add(forced_cards + g[:4])
        if len(g) >= 5 and max_free >= 5:
            _add(forced_cards + g[:5])
    # Full House / Two Pair + 1 combinations from top rank groups
    trips_groups = [g for g in multi_ranks if len(g) >= 3]
    for tg in trips_groups[:6]:
        for pg in multi_ranks[:8]:
            if tg[0].effective_rank_id() != pg[0].effective_rank_id() and max_free >= 5:
                _add(forced_cards + tg[:3] + pg[:2])

    # 4. Straight / Straight Flush windows (best card per rank)
    rank_best: dict[int, CardModel] = {r: g[0] for r, g in by_rank.items()}
    if 14 in rank_best:
        rank_best[1] = rank_best[14]
    for low in range(1, 11):
        win = [rank_best[r] for r in range(low, low + 5) if r in rank_best]
        if len(win) == 5 and max_free >= 5:
            _add(forced_cards + win)

    # 5. Top-10 overall high-priority cards (catches Stone + Pair / Glass + Red Seal hybrids)
    top_pool = sorted(free_cards, key=_card_play_priority, reverse=True)[:10]
    for r in range(4, min(max_free, len(top_pool)) + 1):
        for combo in itertools.combinations(top_pool, r):
            _add(forced_cards + list(combo))

    return candidates


def suggest_optimal_joker_order(
    state: GameStateModel,
    played_cards: list[CardModel],
    held_cards: list[CardModel],
    jokers_override: list[CardModel] | None = None,
    *,
    joker_limit_override: int | None = None,
    card_sharp_active_override: bool | None = None,
) -> tuple[list[int], ScoreResult] | None:
    """Search for a better Joker left-to-right order (exact permutations for <=6 Jokers)."""
    jokers = jokers_override if jokers_override is not None else state.jokers.cards
    n = len(jokers)
    if n <= 1 or n > 6:
        return None

    base_ctx = build_scoring_context(
        state,
        jokers_override=jokers,
        joker_limit_override=joker_limit_override,
    )
    ev_hand = evaluate_poker_hand(
        played_cards,
        four_fingers=base_ctx.four_fingers,
        shortcut=base_ctx.shortcut,
        smeared=base_ctx.smeared,
        splash=base_ctx.splash,
    )
    current_res = score_play(
        state,
        played_cards,
        held_cards,
        ctx=base_ctx,
        ev_hand_override=ev_hand,
        card_sharp_active_override=card_sharp_active_override,
    )
    best_score = current_res.total_score
    best_perm: tuple[int, ...] | None = None
    best_res = current_res

    has_order_sensitive = any(
        j.edition in ("polychrome", "holo")
        or j.key in ORDER_SENSITIVE_JOKERS
        or _extract_generic_x_mult(j, base_ctx) > 1.0
        for j in jokers
    )
    if not has_order_sensitive:
        return None

    # Pre-reuse invariant context fields across all permutations (Joker order never changes hand evaluation or deck counts!)
    for perm in itertools.permutations(range(n)):
        cand_jokers = [jokers[i] for i in perm]
        cand_resolved = [_resolve_joker_target(cand_jokers, i) for i in range(n)]
        cand_ctx = ScoringContext(
            jokers=cand_jokers,
            resolved_jokers=cand_resolved,
            four_fingers=base_ctx.four_fingers,
            shortcut=base_ctx.shortcut,
            smeared=base_ctx.smeared,
            splash=base_ctx.splash,
            pareidolia=base_ctx.pareidolia,
            blind_key=base_ctx.blind_key,
            prob_norm=base_ctx.prob_norm,
            mime_count=sum(1 for rj in cand_resolved if rj is not None and rj.key == "j_mime"),
            baseball_count=sum(1 for rj in cand_resolved if rj is not None and rj.key == "j_baseball"),
            has_observatory=base_ctx.has_observatory,
            has_hanging_chad=base_ctx.has_hanging_chad,
            has_photograph=base_ctx.has_photograph,
            has_played_order_joker=base_ctx.has_played_order_joker,
            has_held_order_joker=base_ctx.has_held_order_joker,
            steel_deck_count=base_ctx.steel_deck_count,
            stone_deck_count=base_ctx.stone_deck_count,
            enhanced_deck_count=base_ctx.enhanced_deck_count,
            skips=base_ctx.skips,
            stencil_xmult=base_ctx.stencil_xmult,
        )
        res = score_play(
            state,
            played_cards,
            held_cards,
            ctx=cand_ctx,
            ev_hand_override=ev_hand,
            card_sharp_active_override=card_sharp_active_override,
        )
        if res.total_score > best_score:
            best_score = res.total_score
            best_perm = perm
            best_res = res

    if best_perm is not None and list(best_perm) != list(range(n)):
        return list(best_perm), best_res
    return None


def build_representative_hand(state: GameStateModel) -> tuple[list[CardModel], list[CardModel], str]:
    """Synthesize a representative played + held hand during SHOP / PACK / BLIND_SELECT from the player's build."""
    primary = "Pair"
    if state.poker_hands:
        best_h = max(
            ((k, v) for k, v in state.poker_hands.items() if v.visible),
            key=lambda kv: (kv[1].level, kv[1].played),
            default=("Pair", None),
        )
        primary = best_h[0]

    top_suit = "S"
    top_rank = "K"
    held: list[CardModel] = []
    if state.full_deck_summary:
        ds = state.full_deck_summary
        if ds.suit_counts:
            top_suit = max(ds.suit_counts.items(), key=lambda kv: kv[1])[0]
        if ds.rank_counts:
            top_rank = max(ds.rank_counts.items(), key=lambda kv: (kv[1], RANK_ORDER.get(kv[0], 0)))[0]
        steel_n = ds.enhancement_counts.get("m_steel", 0)
        for i in range(min(2, steel_n)):
            held.append(
                CardModel(
                    index=10 + i,
                    key="m_steel",
                    set="Enhanced",
                    rank=top_rank,
                    suit=top_suit,
                    rank_id=RANK_ORDER.get(top_rank, 10),
                    enhancement="m_steel",
                )
            )

    def _mk(i: int, r: str, s: str) -> CardModel:
        return CardModel(index=i, key="c_base", set="Default", rank=r, suit=s, rank_id=RANK_ORDER[r])

    other_suits = [s for s in ("S", "H", "D", "C") if s != top_suit]
    if primary == "High Card":
        played = [_mk(0, top_rank, top_suit)]
    elif primary == "Pair":
        played = [_mk(0, top_rank, top_suit), _mk(1, top_rank, other_suits[0])]
    elif primary == "Two Pair":
        r2 = "Q" if top_rank != "Q" else "J"
        played = [_mk(0, top_rank, top_suit), _mk(1, top_rank, other_suits[0]), _mk(2, r2, top_suit), _mk(3, r2, other_suits[0])]
    elif primary == "Three of a Kind":
        played = [_mk(0, top_rank, top_suit), _mk(1, top_rank, other_suits[0]), _mk(2, top_rank, other_suits[1])]
    elif primary == "Straight":
        played = [_mk(0, "A", top_suit), _mk(1, "K", other_suits[0]), _mk(2, "Q", top_suit), _mk(3, "J", other_suits[1]), _mk(4, "T", other_suits[2])]
    elif primary == "Flush":
        played = [_mk(0, "A", top_suit), _mk(1, "K", top_suit), _mk(2, "Q", top_suit), _mk(3, "9", top_suit), _mk(4, "7", top_suit)]
    elif primary == "Full House":
        r2 = "Q" if top_rank != "Q" else "J"
        played = [_mk(0, top_rank, top_suit), _mk(1, top_rank, other_suits[0]), _mk(2, top_rank, other_suits[1]), _mk(3, r2, top_suit), _mk(4, r2, other_suits[0])]
    elif primary == "Four of a Kind":
        played = [_mk(0, top_rank, "S"), _mk(1, top_rank, "H"), _mk(2, top_rank, "D"), _mk(3, top_rank, "C")]
    elif primary == "Straight Flush":
        played = [_mk(0, "A", top_suit), _mk(1, "K", top_suit), _mk(2, "Q", top_suit), _mk(3, "J", top_suit), _mk(4, "T", top_suit)]
    elif primary == "Five of a Kind":
        played = [_mk(i, top_rank, ("S", "H", "D", "C", top_suit)[i]) for i in range(5)]
    elif primary == "Flush House":
        r2 = "Q" if top_rank != "Q" else "J"
        played = [_mk(0, top_rank, top_suit), _mk(1, top_rank, top_suit), _mk(2, top_rank, top_suit), _mk(3, r2, top_suit), _mk(4, r2, top_suit)]
    else:  # Flush Five
        played = [_mk(i, top_rank, top_suit) for i in range(5)]

    note = f"Auto-synthesized representative '{primary}' hand (plus {len(held)} held Steel card(s) from deck) because G.hand is empty in {state.phase}."
    return played, held, note


def _order_held_cards_optimal(cur_held: list[CardModel]) -> list[CardModel]:
    """Order held cards left-to-right: plain +Mult triggers (Queens/lowest) < Steel Queens < Steel/Baron Kings."""
    def _tier(c: CardModel) -> tuple[int, int]:
        is_steel = c.enhancement == "m_steel"
        is_king = c.effective_rank_id() == 13
        is_queen = c.effective_rank_id() == 12
        if is_steel and is_queen:
            return (1, c.index)
        if is_steel or is_king:
            return (2, c.index)
        return (0, c.index)

    return sorted(cur_held, key=_tier)


def _played_card_trigger_weight(c: CardModel, ctx: ScoringContext) -> tuple[int, int, int]:
    """Fast O(1) priority for placing high-leverage card first under Hanging Chad / Photograph."""
    x_power = 0
    if c.enhancement == "m_glass":
        x_power += 4
    if c.edition == "polychrome":
        x_power += 3
    if c.seal == "Red":
        x_power += 2
    if ctx.has_photograph and c.is_face(ctx.pareidolia):
        x_power += 4
    add_power = (2 if c.edition == "holo" else 0) + (1 if c.enhancement == "m_mult" else 0)
    return (x_power, add_power, c.effective_rank_id())


def fast_reorder_score_probe(
    state: GameStateModel,
    played: list[CardModel],
    held: list[CardModel],
    ctx: ScoringContext,
    base_ev: EvaluatedHand | None = None,
) -> int:
    """O(k) fast score probe to catch reorder-dependent lethal plays during 1,585-subset sweeps."""
    # Held-card order ONLY affects score when a held +Mult Joker (Shoot the Moon / Raised Fist) coexists with Steel/Baron!
    if ctx.has_held_order_joker:
        opt_held = _order_held_cards_optimal(held)
        held_changed = [c.index for c in opt_held] != [c.index for c in held]
    else:
        opt_held = held
        held_changed = False

    scoring = base_ev.scoring_cards if base_ev is not None else played
    best = 0
    if len(scoring) >= 2 and (ctx.has_hanging_chad or ctx.has_photograph):
        # Put highest multiplicative/retrigger scoring card in slot 0 (Hanging Chad / Photograph anchor!)
        top_card = max(scoring, key=lambda c: _played_card_trigger_weight(c, ctx))
        if top_card is not scoring[0] or held_changed:
            new_scoring = [top_card] + [c for c in scoring if c is not top_card]
            if base_ev is not None:
                cand_ev = EvaluatedHand(
                    hand_type=base_ev.hand_type,
                    scoring_cards=new_scoring,
                    contained_hands=base_ev.contained_hands,
                )
                best = max(best, score_play(state, played, opt_held, ctx=ctx, ev_hand_override=cand_ev).total_score)
            else:
                best = max(best, score_play(state, new_scoring, opt_held, ctx=ctx).total_score)

    if len(scoring) >= 2 and any(
        c.enhancement == "m_glass" or c.edition == "polychrome" for c in scoring
    ) and any(c.enhancement == "m_mult" or c.edition == "holo" for c in scoring):
        cand_scoring = sorted(
            scoring,
            key=lambda c: (
                2 if (c.enhancement == "m_glass" or c.edition == "polychrome") else (0 if (c.enhancement == "m_mult" or c.edition == "holo") else 1),
                c.index,
            ),
        )
        if [c.index for c in cand_scoring] != [c.index for c in scoring] or held_changed:
            if base_ev is not None:
                cand_ev = EvaluatedHand(
                    hand_type=base_ev.hand_type,
                    scoring_cards=cand_scoring,
                    contained_hands=base_ev.contained_hands,
                )
                best = max(best, score_play(state, played, opt_held, ctx=ctx, ev_hand_override=cand_ev).total_score)
            else:
                best = max(best, score_play(state, cand_scoring, opt_held, ctx=ctx).total_score)
    elif held_changed:
        best = max(best, score_play(state, played, opt_held, ctx=ctx, ev_hand_override=base_ev).total_score)

    return best


def suggest_optimal_hand_order(
    state: GameStateModel,
    played_indices: list[int],
    *,
    ctx: ScoringContext | None = None,
) -> tuple[list[int], ScoreResult] | None:
    """Exact permutation search over `cur_played` (<=5! = 120 perms, <0.3ms) + optimal held order.

    Handles Hanging Chad, Photograph, Red Seal, Glass/Polychrome vs +Mult, Shoot the Moon, Raised Fist,
    and Baron/Steel interactions without relying on brittle static sort weights.
    """
    hand = state.hand.cards
    if len(hand) <= 1:
        return None

    if ctx is None:
        ctx = build_scoring_context(state)

    played_set = set(played_indices)
    cur_played = [c for c in hand if c.index in played_set]
    cur_held = [c for c in hand if c.index not in played_set]
    base_ev = evaluate_poker_hand(
        cur_played,
        four_fingers=ctx.four_fingers,
        shortcut=ctx.shortcut,
        smeared=ctx.smeared,
        splash=ctx.splash,
    )
    cur_res = score_play(state, cur_played, cur_held, ctx=ctx, ev_hand_override=base_ev)
    if not cur_res.allowed:
        return None

    opt_held = _order_held_cards_optimal(cur_held)

    scoring_list = base_ev.scoring_cards
    scoring_ids = {id(c) for c in scoring_list}
    non_scoring_list = [c for c in cur_played if id(c) not in scoring_ids]

    # Check if played-card permutation can change score at all
    played_sensitive = len(scoring_list) > 1 and (
        ctx.has_played_order_joker
        or any(
            c.enhancement in ("m_glass", "m_mult", "m_lucky")
            or c.edition in ("polychrome", "holo")
            or c.seal == "Red"
            for c in scoring_list
        )
    )

    best_score = cur_res.total_score
    best_res = cur_res
    best_played = cur_played

    if played_sensitive and len(scoring_list) <= 5:
        # Permuting only the scoring cards (2! for Pair vs 5! with dead kickers) is exact and up to 60x faster!
        for perm in itertools.permutations(scoring_list):
            perm_scoring = list(perm)
            cand_played = perm_scoring + non_scoring_list
            cand_ev = EvaluatedHand(
                hand_type=base_ev.hand_type,
                scoring_cards=perm_scoring,
                contained_hands=base_ev.contained_hands,
            )
            res = score_play(state, cand_played, opt_held, ctx=ctx, ev_hand_override=cand_ev)
            if res.total_score > best_score:
                best_score = res.total_score
                best_res = res
                best_played = cand_played
    else:
        res_h = score_play(state, cur_played, opt_held, ctx=ctx, ev_hand_override=base_ev)
        if res_h.total_score > best_score:
            best_score = res_h.total_score
            best_res = res_h

    if best_score <= cur_res.total_score:
        return None

    # Build minimal valid full-hand permutation preserving relative left-to-right order of best_played & opt_held
    new_hand_order = [c.index for c in best_played] + [c.index for c in opt_held]
    if new_hand_order == [c.index for c in hand]:
        return None
    return new_hand_order, best_res
