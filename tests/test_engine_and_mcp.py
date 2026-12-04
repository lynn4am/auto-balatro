"""Unit & integration tests for scoring, Joker/hand order optimization, probabilities, and MCP tools."""

from __future__ import annotations

import time
from typing import Any
import pytest

from auto_balatro.config import AutoBalatroConfig
from auto_balatro.engine.advisor import build_advice_context
from auto_balatro.engine.hand_eval import evaluate_poker_hand
from auto_balatro.engine.probabilities import compute_discard_outs, compute_economy_summary
from auto_balatro.engine.scorer import score_play, suggest_optimal_hand_order, suggest_optimal_joker_order
import auto_balatro.mcp_server as mcp_mod
from auto_balatro.models import (
    ActiveBlindModel,
    BlindsContainerModel,
    CardAreaModel,
    CardModel,
    CurrentRoundModel,
    FullDeckSummaryModel,
    GameStateModel,
    PackModel,
    PokerHandStats,
    RunInfoModel,
    ShopModel,
    SpecialDeckCardModel,
)
from auto_balatro.rpc_client import BalatroBridgeClient


def make_card(
    idx: int,
    rank: str,
    suit: str,
    *,
    enhancement: str | None = None,
    edition: str | None = None,
    seal: str | None = None,
    debuff: bool = False,
    highlighted: bool = False,
) -> CardModel:
    return CardModel(
        index=idx,
        key=enhancement or "c_base",
        set="Enhanced" if enhancement else "Default",
        rank=rank,
        suit=suit,
        enhancement=enhancement,
        edition=edition,
        seal=seal,
        debuff=debuff,
        highlighted=highlighted,
    )


def make_joker(
    idx: int,
    key: str,
    name: str,
    *,
    edition: str | None = None,
    rarity: int = 1,
    ability: dict[str, Any] | None = None,
) -> CardModel:
    return CardModel(
        index=idx,
        key=key,
        set="Joker",
        name=name,
        edition=edition,
        rarity=rarity,
        ability=ability or {},
    )


def test_four_fingers_straight_flush():
    cards = [
        make_card(0, "A", "H"),
        make_card(1, "K", "H"),
        make_card(2, "Q", "H"),
        make_card(3, "J", "H"),
        make_card(4, "T", "D"),
    ]
    assert evaluate_poker_hand(cards, four_fingers=False).hand_type == "Straight"
    ev_ff = evaluate_poker_hand(cards, four_fingers=True)
    assert ev_ff.hand_type == "Straight Flush"
    assert len(ev_ff.scoring_cards) == 5


def test_stone_card_always_scores_with_pair():
    cards = [
        make_card(0, "A", "S"),
        make_card(1, "A", "H"),
        make_card(2, "2", "C", enhancement="m_stone"),
    ]
    ev = evaluate_poker_hand(cards)
    assert ev.hand_type == "Pair"
    assert len(ev.scoring_cards) == 3

    state = GameStateModel(phase="SELECTING_HAND", stage="RUN")
    res = score_play(state, cards, [])
    assert res.total_score == 164


def test_photograph_hanging_chad_and_joker_order_optimization():
    jokers = [
        make_joker(0, "j_duo", "The Duo", ability={"x_mult": 2.0}),
        make_joker(1, "j_hanging_chad", "Hanging Chad", ability={"extra": 2}),
        make_joker(2, "j_photograph", "Photograph", ability={"extra": 2}),
        make_joker(3, "j_joker", "Joker", ability={"mult": 15.0}),
    ]
    played = [make_card(0, "K", "H"), make_card(1, "K", "S")]
    state = GameStateModel(
        phase="SELECTING_HAND",
        stage="RUN",
        jokers=CardAreaModel(count=4, limit=5, cards=jokers),
        hand=CardAreaModel(count=2, limit=8, cards=played),
    )

    assert score_play(state, played, []).total_score == 2350
    opt = suggest_optimal_joker_order(state, played, [])
    assert opt is not None
    _, good_res = opt
    assert good_res.total_score == 3100


def test_hand_order_optimization_held_queen_left_of_steel():
    # Hand: [0: A♠ (play), 1: 5♣ (Steel, held), 2: Q♥ (held, Shoot the Moon +13)]
    # In current order [1, 2], Steel triggers BEFORE Shoot the Moon: (1 * 1.5) + 13 = 14.5 mult * 16 chips = 232
    # In optimal order [0, 2, 1], Queen triggers BEFORE Steel: (1 + 13) * 1.5 = 21.0 mult * 16 chips = 336!
    hand = [
        make_card(0, "A", "S"),
        make_card(1, "5", "C", enhancement="m_steel"),
        make_card(2, "Q", "H"),
    ]
    jokers = [make_joker(0, "j_shoot_the_moon", "Shoot the Moon", ability={"extra": 13})]
    state = GameStateModel(
        phase="SELECTING_HAND",
        stage="RUN",
        hand=CardAreaModel(count=3, limit=8, highlighted_limit=5, cards=hand),
        jokers=CardAreaModel(count=1, limit=5, cards=jokers),
    )

    cur_res = score_play(state, [hand[0]], [hand[1], hand[2]])
    assert cur_res.total_score == 232

    hand_opt = suggest_optimal_hand_order(state, [0])
    assert hand_opt is not None
    perm, opt_res = hand_opt
    assert perm == [0, 2, 1]
    assert opt_res.total_score == 336


def test_blueprint_brainstorm_and_observatory_chinese_locale():
    # [0: Joker (+10), 1: Blueprint (-> Brainstorm -> Joker +10), 2: Brainstorm (-> Joker +10)]
    jokers = [
        make_joker(0, "j_joker", "Joker", ability={"mult": 10}),
        make_joker(1, "j_blueprint", "Blueprint"),
        make_joker(2, "j_brainstorm", "Brainstorm"),
    ]
    played = [
        make_card(0, "A", "H"),
        make_card(1, "K", "H"),
        make_card(2, "9", "H"),
        make_card(3, "5", "H"),
        make_card(4, "2", "H"),
    ]
    # Planet Jupiter with Chinese effect_text (no English "Flush" substring!)
    jupiter = CardModel(index=0, key="c_jupiter", set="Planet", name="木星", effect_text="等级+1 同花")
    state = GameStateModel(
        phase="SELECTING_HAND",
        stage="RUN",
        run=RunInfoModel(used_vouchers=["v_observatory"]),
        jokers=CardAreaModel(count=3, limit=5, cards=jokers),
        consumables=CardAreaModel(count=1, limit=2, cards=[jupiter]),
    )
    res = score_play(state, played, [])
    # Base Flush: 35 + (11+10+9+5+2)=72 chips; mult: (4 + 10 + 10 + 10) * 1.5 (Observatory) = 51 => 72 * 51 = 3672
    assert res.total_score == 3672


def test_plasma_deck_and_psychic_boss():
    played = [make_card(0, "A", "H"), make_card(1, "A", "S")]
    state_psychic = GameStateModel(
        phase="SELECTING_HAND",
        stage="RUN",
        blinds=BlindsContainerModel(active=ActiveBlindModel(key="bl_psychic", name="The Psychic", boss=True)),
    )
    res_blocked = score_play(state_psychic, played, [])
    assert not res_blocked.allowed
    assert "5 cards" in (res_blocked.disallow_reason or "")

    state_plasma = GameStateModel(
        phase="SELECTING_HAND",
        stage="RUN",
        run=RunInfoModel(deck_key="b_plasma"),
    )
    assert score_play(state_plasma, played, []).total_score == 289


def test_advisor_context_speed_and_gold_card_value():
    hand = [
        make_card(0, "A", "H", highlighted=True),
        make_card(1, "K", "H", highlighted=True),
        make_card(2, "Q", "H", highlighted=True),
        make_card(3, "J", "H", highlighted=True),
        make_card(4, "T", "H", enhancement="m_gold", highlighted=True),
        make_card(5, "9", "H"),
        make_card(6, "2", "C", seal="Purple"),
        make_card(7, "3", "D"),
    ]
    deck = [make_card(i, "5", "H") for i in range(10)] + [make_card(10 + i, "8", "S") for i in range(20)]

    state = GameStateModel(
        phase="SELECTING_HAND",
        stage="RUN",
        ready_for_input=True,
        run=RunInfoModel(ante=1, round=1, dollars=27, interest_cap=25),
        current_round=CurrentRoundModel(hands_left=3, discards_left=2, chips_scored=0),
        blinds=BlindsContainerModel(active=ActiveBlindModel(key="bl_small", name="Small Blind", chips_target=300)),
        poker_hands={"Straight Flush": PokerHandStats(level=1, chips=100, mult=8)},
        hand=CardAreaModel(count=len(hand), limit=8, highlighted_limit=5, cards=hand),
        deck_remaining=CardAreaModel(count=len(deck), cards=deck),
    )

    t0 = time.perf_counter()
    ctx = build_advice_context(state, top_k=5)
    elapsed_ms = (time.perf_counter() - t0) * 1000.0

    assert elapsed_ms < 50.0
    assert ctx["player_currently_highlighted"]["lethal_this_hand"] is True
    assert ctx["value_maximizing_lethal_play"]["end_of_round_gold_dollars"] == 3
    assert ctx["economy"]["spend_while_keeping_max_interest"] == 2
    assert any("Purple Seal" in n for n in ctx.get("tactical_notes", []))

    outs = compute_discard_outs(state)
    assert outs["deck_remaining"] == 30
    assert compute_economy_summary(state)["current_interest_earned"] == 5


@pytest.mark.asyncio
async def test_mcp_highlight_and_simulate_call_order(monkeypatch):
    calls: list[tuple[str, dict[str, Any]]] = []

    fake_state = GameStateModel(
        phase="SELECTING_HAND",
        stage="RUN",
        ready_for_input=True,
        hand=CardAreaModel(
            count=3,
            limit=8,
            cards=[
                make_card(0, "A", "S", highlighted=True),
                make_card(1, "A", "H", highlighted=True),
                make_card(2, "5", "D"),
            ],
        ),
        jokers=CardAreaModel(count=1, limit=5, cards=[make_joker(0, "j_joker", "Joker", ability={"mult": 10})]),
        shop=ShopModel(
            jokers=CardAreaModel(
                count=1,
                limit=2,
                cards=[make_joker(0, "j_duo", "The Duo", ability={"x_mult": 2.0})],
            )
        ),
    )

    class FakeClient(BalatroBridgeClient):
        async def call(self, method: str, params: dict[str, Any] | None = None) -> dict[str, Any]:
            calls.append((method, params or {}))
            return {}

        async def get_state(self, include_hidden: bool = False) -> GameStateModel:
            return fake_state

    monkeypatch.setattr(mcp_mod, "_client", FakeClient(AutoBalatroConfig()))

    sim = await mcp_mod.balatro_simulate_play(hand_indices=[0, 1], hypothetical_shop_joker_index=0)
    assert sim["ok"] is True
    # Base Pair (10+11+11=32 chips, 2 mult) -> +10 Joker = 12 -> x2 Duo = 24 => 32 * 24 = 768
    assert sim["exact_score"] == 768

    hl = await mcp_mod.balatro_highlight_suggestion(
        cards=[0, 1],
        apply_optimal_joker_order=[0],
        apply_optimal_hand_order=[1, 0, 2],
    )
    assert hl["ok"] is True
    # Verify order: rearrange(jokers) -> highlight(cards) -> rearrange(hand)!
    assert [c[0] for c in calls] == ["rearrange", "highlight", "rearrange"]
    assert calls[0][1]["target"] == "jokers"
    assert calls[2][1]["target"] == "hand"


def test_steel_joker_stone_joker_and_order_optimization():
    # Steel Joker (7 steel cards -> X2.4) placed BEFORE +20 Joker -> reorder should move Steel right!
    jokers = [
        make_joker(0, "j_steel_joker", "Steel Joker", ability={"extra": 0.2, "steel_tally": 7}),
        make_joker(1, "j_stone", "Stone Joker", ability={"extra": 25, "stone_tally": 4}),
        make_joker(2, "j_joker", "Joker", ability={"mult": 20}),
    ]
    played = [make_card(0, "A", "S"), make_card(1, "A", "H")]
    state = GameStateModel(
        phase="SELECTING_HAND",
        stage="RUN",
        jokers=CardAreaModel(count=3, limit=5, cards=jokers),
        hand=CardAreaModel(count=2, limit=8, cards=played),
    )

    # Base Pair: 10 + 11 + 11 = 32 chips + 100 (Stone Joker) = 132 chips
    # Current order: Mult = (2 * 2.4) + 20 = 24.8 => floor(132 * 24.8) = 3273
    res_cur = score_play(state, played, [])
    assert res_cur.total_score == 3273

    # Reordered: Joker (+20 -> 22) THEN Steel Joker (*2.4 -> 52.8) => floor(132 * 52.8) = 6969
    opt = suggest_optimal_joker_order(state, played, [])
    assert opt is not None
    _, res_opt = opt
    assert res_opt.total_score == 6969


def test_standard_pack_labels_shop_deck_summary_and_fool_memory():
    pack_cards = [
        make_card(0, "A", "C", enhancement="m_steel", seal="Red"),
        make_card(1, "T", "S", enhancement="m_glass", edition="foil"),
    ]
    summary = FullDeckSummaryModel(
        total_cards=48,
        suit_counts={"H": 10, "D": 12, "C": 13, "S": 13},
        rank_counts={"K": 8, "A": 4},
        enhancement_counts={"m_steel": 6, "m_glass": 2},
        seal_counts={"Red": 3, "Blue": 2},
        special_cards=[
            SpecialDeckCardModel(rank="T", suit="D", rank_id=10, enhancement="m_glass", edition="foil")
        ],
    )
    state_pack = GameStateModel(
        phase="STANDARD_PACK",
        stage="RUN",
        is_pack_phase=True,
        ready_for_input=True,
        run=RunInfoModel(last_tarot_planet_key="c_hermit", last_tarot_planet_name="The Hermit"),
        pack=PackModel(choices_remaining=1, count=2, cards=pack_cards),
        full_deck_summary=summary,
    )
    ctx = build_advice_context(state_pack)
    assert ctx["status"]["last_tarot_planet"]["key"] == "c_hermit"
    assert ctx["pack"]["cards"][0]["rank"] == "A"
    assert ctx["pack"]["cards"][0]["suit"] == "C"
    assert "A♣" in ctx["pack"]["cards"][0]["label"]
    assert ctx["deck_summary"]["enhancement_counts"]["m_glass"] == 2
    assert "T♦(glass/foil)" in ctx["deck_summary"]["special_cards"]


def test_twelve_card_turtle_bean_and_mega_hand_no_truncation():
    # 12-card hand where card index 11 is a Glass Red Seal Ace completing a Pair of Aces!
    hand_12 = [
        make_card(0, "2", "C"),
        make_card(1, "3", "D"),
        make_card(2, "4", "H"),
        make_card(3, "5", "S"),
        make_card(4, "7", "C"),
        make_card(5, "8", "D"),
        make_card(6, "9", "H"),
        make_card(7, "T", "S"),
        make_card(8, "J", "C"),
        make_card(9, "Q", "D"),
        make_card(10, "A", "H"),
        make_card(11, "A", "S", enhancement="m_glass", seal="Red"),
    ]
    state_12 = GameStateModel(
        phase="SELECTING_HAND",
        stage="RUN",
        ready_for_input=True,
        poker_hands={"Pair": PokerHandStats(level=15, chips=220, mult=16)},
        hand=CardAreaModel(count=12, limit=12, highlighted_limit=5, cards=hand_12),
    )
    t0 = time.perf_counter()
    ctx_12 = build_advice_context(state_12, top_k=3)
    elapsed_ms = (time.perf_counter() - t0) * 1000.0
    assert elapsed_ms < 100.0
    assert 11 in ctx_12["top_plays"][0]["indices"]
    assert 10 in ctx_12["top_plays"][0]["indices"]

    # 15-card mega hand where index 14 completes a 5-card Heart Flush
    hand_15 = [make_card(i, str((i % 7) + 2), "C") for i in range(10)] + [
        make_card(10, "A", "H"),
        make_card(11, "K", "H"),
        make_card(12, "Q", "H"),
        make_card(13, "J", "H"),
        make_card(14, "9", "H", enhancement="m_glass"),
    ]
    state_15 = GameStateModel(
        phase="SELECTING_HAND",
        stage="RUN",
        ready_for_input=True,
        poker_hands={"Flush": PokerHandStats(level=10, chips=170, mult=22)},
        hand=CardAreaModel(count=15, limit=15, highlighted_limit=5, cards=hand_15),
    )
    ctx_15 = build_advice_context(state_15, top_k=3)
    assert ctx_15["top_plays"][0]["hand_type"] == "Flush"
    assert 14 in ctx_15["top_plays"][0]["indices"]


def test_win_screen_and_high_ante_value_fishing_discards():
    win_state = GameStateModel(phase="ROUND_EVAL", stage="RUN", win_screen_active=True, ready_for_input=True)
    win_ctx = build_advice_context(win_state)
    assert win_ctx["phase"] == "WIN_SCREEN"
    assert "continue_endless" in win_ctx["note"]

    # Lv.39 Pair run with Trading Card + Ramen + Baron, hunting remaining Steel/Kings in deck
    hand = [
        make_card(0, "K", "S", enhancement="m_steel"),
        make_card(1, "4", "H"),
        make_card(2, "6", "H"),
        make_card(3, "8", "H"),
        make_card(4, "2", "C"),
        make_card(5, "3", "D"),
        make_card(6, "5", "C"),
        make_card(7, "7", "D"),
    ]
    deck = [make_card(i, "K", "H", enhancement="m_steel") for i in range(6)] + [
        make_card(10 + i, "9", "S", seal="Blue") for i in range(2)
    ] + [make_card(20 + i, "4", "C") for i in range(12)]
    jokers = [
        make_joker(0, "j_baron", "Baron", ability={"extra": 1.5}),
        make_joker(1, "j_trading", "Trading Card", ability={"extra": 3}),
        make_joker(2, "j_ramen", "Ramen", ability={"x_mult": 1.9}),
    ]
    state_late = GameStateModel(
        phase="SELECTING_HAND",
        stage="RUN",
        current_round=CurrentRoundModel(discards_left=3, discards_used=0),
        poker_hands={"Pair": PokerHandStats(level=39, chips=580, mult=40), "Flush": PokerHandStats(level=1, chips=35, mult=4)},
        hand=CardAreaModel(count=8, limit=8, highlighted_limit=5, cards=hand),
        deck_remaining=CardAreaModel(count=len(deck), cards=deck),
        jokers=CardAreaModel(count=3, limit=5, cards=jokers),
    )
    outs = compute_discard_outs(state_late)
    assert outs["plans"][0]["kind"] == "value_fish"
    assert any("Trading Card" in a for a in outs["joker_discard_alerts"])
    assert any("Ramen" in a for a in outs["joker_discard_alerts"])


@pytest.mark.asyncio
async def test_shop_full_slot_joker_swap_simulation(monkeypatch):
    # SHOP phase: G.hand is EMPTY! Full 2-slot jokers: Blueprint + Joker (+10).
    # Shop offers Steel Joker (with 5 Steel cards in deck -> X2.0). Replacing Joker (+10) vs keeping!
    shop_state = GameStateModel(
        phase="SHOP",
        stage="RUN",
        ready_for_input=True,
        poker_hands={"Pair": PokerHandStats(level=20, chips=300, mult=25, played=40)},
        jokers=CardAreaModel(
            count=2,
            limit=2,
            cards=[
                make_joker(0, "j_blueprint", "Blueprint", rarity=3),
                make_joker(1, "j_joker", "Joker", rarity=1, ability={"mult": 10}),
            ],
        ),
        shop=ShopModel(
            jokers=CardAreaModel(
                count=1,
                limit=2,
                cards=[make_joker(0, "j_steel_joker", "Steel Joker", rarity=2, ability={"extra": 0.2})],
            )
        ),
        full_deck_summary=FullDeckSummaryModel(
            total_cards=45,
            suit_counts={"S": 15, "H": 10, "D": 10, "C": 10},
            rank_counts={"K": 10, "A": 4},
            enhancement_counts={"m_steel": 5},
        ),
    )

    class FakeShopClient(BalatroBridgeClient):
        async def get_state(self, include_hidden: bool = False) -> GameStateModel:
            return shop_state

    monkeypatch.setattr(mcp_mod, "_client", FakeShopClient(AutoBalatroConfig()))

    res = await mcp_mod.balatro_simulate_play(
        replace_joker_index=1,
        hypothetical_shop_joker_index=0,
    )
    assert res["ok"] is True
    assert res["hand_type"] == "Pair"
    assert "hand_note" in res
    comp = res["swap_comparison"]
    assert comp["replaced_joker"] == "Joker"
    assert comp["added_joker"] == "Steel Joker"
    # With 5 steel cards (X2.0) copied by Blueprint (X2.0 * X2.0 = X4.0) vs +10 copied (+20), Steel Joker crushes +10!
    assert comp["optimal_score_delta"] > 0
    assert comp["optimal_score_ratio"] > 2.0
