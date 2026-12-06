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
    ActiveTagModel,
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
        intent="play",
        apply_optimal_joker_order=[0],
        apply_optimal_hand_order=[1, 0, 2],
        toast_text="Play Pair!",
    )
    assert hl["ok"] is True
    assert hl["intent"] == "play"
    assert hl["target_area"] == "hand"
    # Atomic single RPC call carrying joker_order + hand_order + intent + toast_text!
    assert [c[0] for c in calls] == ["highlight"]
    assert calls[0][1]["joker_order"] == [0]
    assert calls[0][1]["hand_order"] == [1, 0, 2]
    assert calls[0][1]["intent"] == "play"
    assert calls[0][1]["toast_text"] == "Play Pair!"

    # Also verify discard intent + Shop target_area highlighting
    hl_disc = await mcp_mod.balatro_highlight_suggestion(cards=[2], intent="discard")
    assert hl_disc["ok"] is True
    assert calls[1][1]["intent"] == "discard"
    assert calls[1][1]["target_area"] == "hand"

    hl_shop = await mcp_mod.balatro_highlight_suggestion(
        cards=[0], intent="buy", target_area="shop_jokers", toast_text="Buy The Duo!"
    )
    assert hl_shop["ok"] is True
    assert hl_shop["target_area"] == "shop_jokers"
    assert calls[2][1]["target_area"] == "shop_jokers"
    assert calls[2][1]["intent"] == "buy"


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


def test_hanging_chad_exact_hand_order_and_reorder_lethal():
    # Plain 9♣ at index 0, Glass Red Seal 9♦ at index 1 + Hanging Chad!
    # Un-reordered [0, 1]: 9♣ triggers 3x, 9♦(glass/RedSeal) triggers 2x (x4 mult)
    # Reordered [1, 0]: 9♦(glass/RedSeal) triggers 4x (x16 mult -> 4x score!)
    hand = [
        make_card(0, "9", "C"),
        make_card(1, "9", "D", enhancement="m_glass", seal="Red"),
        make_card(2, "2", "H"),
    ]
    jokers = [make_joker(0, "j_hanging_chad", "Hanging Chad", ability={"extra": 2})]
    state = GameStateModel(
        bridge_schema_version=3,
        phase="SELECTING_HAND",
        stage="RUN",
        ready_for_input=True,
        poker_hands={"Pair": PokerHandStats(level=10, chips=150, mult=11)},
        blinds=BlindsContainerModel(active=ActiveBlindModel(key="bl_big", name="Big Blind", chips_target=25000)),
        hand=CardAreaModel(count=3, limit=8, highlighted_limit=5, cards=hand),
        jokers=CardAreaModel(count=1, limit=5, cards=jokers),
    )

    ctx = build_advice_context(state, top_k=3)
    top = ctx["top_plays"][0]
    assert top["indices"] == [0, 1]
    assert top["lethal"] is False  # Current order misses 25,000 (~8,272)
    assert top["requires_hand_rearrange"] is True
    assert top["reordered_lethal"] is True  # Reordered hits ~34,672 (> 4x!)
    assert top["reordered_score"] > top["exact_score"] * 3.5
    assert top["recommended_hand_order"][:2] == [1, 0]
    assert ctx["hand_reorder_opportunity"]["reordered_score"] == top["reordered_score"]


@pytest.mark.asyncio
async def test_drivers_license_fallback_and_stale_bridge_warning(monkeypatch):
    # Driver's License with NO driver_tally (e.g. Shop preview), but 17 enhanced cards in full_deck_summary -> X3!
    summary = FullDeckSummaryModel(
        total_cards=48,
        enhancement_counts={"m_steel": 10, "m_glass": 4, "m_gold": 3},
    )
    played = [make_card(0, "A", "S"), make_card(1, "A", "H")]
    dl_joker = make_joker(0, "j_drivers_license", "Driver's License", ability={"extra": 3})
    state_stale = GameStateModel(
        bridge_schema_version=1,  # older bridge!
        phase="SELECTING_HAND",
        stage="RUN",
        ready_for_input=True,
        hand=CardAreaModel(count=2, limit=8, cards=played),
        jokers=CardAreaModel(count=1, limit=5, cards=[dl_joker]),
        full_deck_summary=summary,
    )
    # Pair base: (10+11+11)=32 chips, 2 mult * 3 (Driver's License) = 6 mult => 192
    assert score_play(state_stale, played, []).total_score == 192

    class FakeOldBridge(BalatroBridgeClient):
        async def get_state(self, include_hidden: bool = False) -> GameStateModel:
            return state_stale

    monkeypatch.setattr(mcp_mod, "_client", FakeOldBridge(AutoBalatroConfig()))
    pkt = await mcp_mod.balatro_get_advice_context(top_k=2)
    assert "stale_bridge_warning" in pkt


def test_low_hand_build_lv4_flush_protected_discards_and_core_pair_up():
    # Pair Lv.62 with stray Flush Lv.4!
    # Protected cards at low indices (0, 1) must NEVER be suggested for discard!
    hand = [
        make_card(0, "5", "H", enhancement="m_steel", seal="Red"),  # PROTECTED
        make_card(1, "3", "S", seal="Blue"),  # PROTECTED
        make_card(2, "9", "D", enhancement="m_glass", seal="Red"),  # CORE SINGLETON -> pair up!
        make_card(3, "4", "H"),
        make_card(4, "6", "H"),
        make_card(5, "8", "H"),
        make_card(6, "2", "C"),
        make_card(7, "7", "D"),
    ]
    deck = (
        [make_card(i, "9", "C") for i in range(3)]
        + [make_card(10 + i, "K", "H", enhancement="m_steel") for i in range(5)]
        + [make_card(20 + i, "Q", "S") for i in range(12)]
    )
    state = GameStateModel(
        bridge_schema_version=3,
        phase="SELECTING_HAND",
        stage="RUN",
        current_round=CurrentRoundModel(discards_left=3, discards_used=0),
        poker_hands={
            "Pair": PokerHandStats(level=62, chips=925, mult=63),
            "Flush": PokerHandStats(level=4, chips=80, mult=10),
            "Straight": PokerHandStats(level=1, chips=30, mult=4),
        },
        hand=CardAreaModel(count=8, limit=8, highlighted_limit=5, cards=hand),
        deck_remaining=CardAreaModel(count=len(deck), cards=deck),
    )

    outs = compute_discard_outs(state)
    kinds = [p["kind"] for p in outs["plans"]]
    assert "pair_up_core" in kinds
    assert outs["plans"][0]["kind"] in ("value_fish", "pair_up_core")
    # Verify NO plan ever recommends discarding index 0 (Steel/RedSeal), 1 (BlueSeal), or 2 (Glass/RedSeal)!
    for plan in outs["plans"]:
        for protected_idx in (0, 1, 2):
            assert protected_idx not in plan["suggested_discard_indices"]


def test_glass_preservation_lethal_and_full_consumable_slot_warnings():
    hand = [
        make_card(0, "A", "S", enhancement="m_glass"),
        make_card(1, "A", "H", enhancement="m_glass"),
        make_card(2, "K", "S"),
        make_card(3, "K", "H"),
        make_card(4, "5", "C", seal="Blue"),
        make_card(5, "4", "D", seal="Purple"),
    ]
    full_cons = [
        CardModel(index=0, key="c_hermit", set="Tarot", name="The Hermit"),
        CardModel(index=1, key="c_fool", set="Tarot", name="The Fool"),
    ]
    state = GameStateModel(
        bridge_schema_version=3,
        phase="SELECTING_HAND",
        stage="RUN",
        ready_for_input=True,
        current_round=CurrentRoundModel(hands_left=3, discards_left=2, chips_scored=0),
        blinds=BlindsContainerModel(active=ActiveBlindModel(key="bl_small", name="Small Blind", chips_target=1000)),
        poker_hands={"Pair": PokerHandStats(level=10, chips=150, mult=11)},
        hand=CardAreaModel(count=6, limit=8, highlighted_limit=5, cards=hand),
        consumables=CardAreaModel(count=2, limit=2, cards=full_cons),
    )

    ctx = build_advice_context(state, top_k=4)
    # Top raw score is Pair of Glass Aces (2 glass cards, shatter warning present)
    assert ctx["top_plays"][0]["glass_cards_played"] == 2
    assert any("Glass shatter risk: 2 card(s) @ 25%" in n for n in ctx["top_plays"][0]["rng_notes"])
    # Value-maximizing lethal line chooses the 0-Glass Pair of Kings (1870 >= 1000)!
    assert ctx["value_maximizing_lethal_play"]["glass_cards_played"] == 0
    assert ctx["value_maximizing_lethal_play"]["indices"] == [2, 3]
    # Consumable slots are FULL (2/2) -> Blue Seal planets capped to 0 and warnings emitted!
    assert ctx["value_maximizing_lethal_play"]["blue_seal_planet_if_lethal"] == 0
    notes_joined = " ".join(ctx.get("tactical_notes", []))
    assert "FULL (2/2)" in notes_joined and "Blue Seal" in notes_joined and "Purple Seal" in notes_joined


def test_blueprint_incompat_and_blackboard_edge_cases():
    # Blueprint copying an incompatible Joker (`j_oops` or custom `blueprint_compat=False`) yields NO copy!
    jokers_incompat = [
        make_joker(0, "j_blueprint", "Blueprint", rarity=3),
        CardModel(index=1, key="j_joker", set="Joker", name="Custom Passive", blueprint_compat=False, ability={"mult": 10}),
        make_joker(2, "j_four_fingers", "Four Fingers", rarity=2),
    ]
    played = [
        make_card(0, "A", "H"),
        make_card(1, "K", "H"),
        make_card(2, "9", "H"),
        make_card(3, "5", "H"),
        make_card(4, "2", "S"),
    ]
    state_bp = GameStateModel(
        phase="SELECTING_HAND",
        stage="RUN",
        jokers=CardAreaModel(count=3, limit=5, cards=jokers_incompat),
        hand=CardAreaModel(count=5, limit=8, cards=played),
    )
    res_bp = score_play(state_bp, played, [])
    # Four Fingers still active -> 4-card Flush (35 + 11+10+9+5 = 70 chips); Mult = 4 + 10 (own slot only, NOT copied!) = 14 => 980
    assert res_bp.hand_type == "Flush"
    assert res_bp.total_score == 980

    # Blackboard: empty held hand triggers ×3; held Stone card breaks it; black held hand triggers ×3!
    bb = [make_joker(0, "j_blackboard", "Blackboard", rarity=2, ability={"extra": 3})]
    st_bb = GameStateModel(
        phase="SELECTING_HAND",
        stage="RUN",
        jokers=CardAreaModel(count=1, limit=5, cards=bb),
    )
    pair_play = [make_card(0, "A", "H"), make_card(1, "A", "D")]
    # Pair base: (10+11+11)=32 chips, 2 mult -> with Blackboard x3 = 6 mult => 192; without = 64
    assert score_play(st_bb, pair_play, []).total_score == 192
    assert score_play(st_bb, pair_play, [make_card(2, "5", "S"), make_card(3, "9", "C")]).total_score == 192
    assert score_play(st_bb, pair_play, [make_card(2, "5", "S", enhancement="m_stone")]).total_score == 64


def test_phase1_phase2_joker_order_optimization():
    # [Photograph (×2), Smiley Face (+5)] -> reordering to [Smiley Face, Photograph] gives (2 + 5) * 2 = 14 vs (2 * 2) + 5 = 9!
    jokers_face = [
        make_joker(0, "j_photograph", "Photograph", ability={"extra": 2}),
        make_joker(1, "j_smiley", "Smiley Face", ability={"extra": 5}),
    ]
    played_k = [make_card(0, "K", "S"), make_card(1, "K", "H")]
    st_face = GameStateModel(
        phase="SELECTING_HAND",
        stage="RUN",
        jokers=CardAreaModel(count=2, limit=5, cards=jokers_face),
        hand=CardAreaModel(count=2, limit=8, cards=played_k),
    )
    cur_f = score_play(st_face, played_k, [])
    opt_f = suggest_optimal_joker_order(st_face, played_k, [])
    assert opt_f is not None
    assert opt_f[0] == [1, 0]
    assert opt_f[1].total_score > cur_f.total_score

    # [Baron (×1.5), Shoot the Moon (+13)] with held Queen + King -> order matters when same card or held sequence
    # Even stronger: [Baron, Blueprint] -> [Blueprint, Baron] doubles Baron!
    jokers_baron = [
        make_joker(0, "j_baron", "Baron", rarity=3, ability={"extra": 1.5}),
        make_joker(1, "j_blueprint", "Blueprint", rarity=3),
    ]
    st_baron = GameStateModel(
        phase="SELECTING_HAND",
        stage="RUN",
        jokers=CardAreaModel(count=2, limit=5, cards=jokers_baron),
    )
    played_hc = [make_card(0, "2", "C")]
    held_kings = [make_card(1, "K", "S"), make_card(2, "K", "H")]
    cur_b = score_play(st_baron, played_hc, held_kings)
    opt_b = suggest_optimal_joker_order(st_baron, played_hc, held_kings)
    assert opt_b is not None
    assert opt_b[0] == [1, 0]
    assert opt_b[1].total_score > cur_b.total_score


def test_context_before_scaling_resets_and_boss_warnings():
    # 1. Blueprint + Green Joker (+5 -> +6 in context.before -> BOTH copy +6 => +12 mult!)
    st_green = GameStateModel(
        phase="SELECTING_HAND",
        stage="RUN",
        jokers=CardAreaModel(
            count=2,
            limit=5,
            cards=[
                make_joker(0, "j_blueprint", "Blueprint", rarity=3),
                make_joker(1, "j_green_joker", "Green Joker", ability={"mult": 5, "extra": {"hand_add": 1, "discard_sub": 1}}),
            ],
        ),
    )
    res_g = score_play(st_green, [make_card(0, "A", "S")], [])
    # High Card: (5+11)=16 chips; mult = 1 + 6 + 6 = 13 => 208
    assert res_g.total_score == 208

    # 2. Ride the Bus resets on scoring face card & warns
    st_bus = GameStateModel(
        phase="SELECTING_HAND",
        stage="RUN",
        jokers=CardAreaModel(
            count=1,
            limit=5,
            cards=[make_joker(0, "j_ride_the_bus", "Ride the Bus", ability={"mult": 18, "extra": 1})],
        ),
    )
    res_bus_safe = score_play(st_bus, [make_card(0, "9", "S")], [])
    res_bus_reset = score_play(st_bus, [make_card(0, "K", "S")], [])
    assert res_bus_safe.mult == 20.0  # 1 + (18 + 1)
    assert res_bus_reset.mult == 1.0  # reset to 0!
    assert any("Ride the Bus resets" in w for w in res_bus_reset.warnings)

    # 3. Obelisk resets on tied most-played hand (matching Balatro 1.0.1o increment-before-check) & scales otherwise
    st_ob = GameStateModel(
        phase="SELECTING_HAND",
        stage="RUN",
        poker_hands={
            "Pair": PokerHandStats(level=1, chips=10, mult=2, played=5),
            "High Card": PokerHandStats(level=1, chips=5, mult=1, played=5),
            "Flush": PokerHandStats(level=1, chips=35, mult=4, played=2),
        },
        jokers=CardAreaModel(
            count=1,
            limit=5,
            cards=[make_joker(0, "j_obelisk", "Obelisk", rarity=3, ability={"x_mult": 3.0, "extra": 0.2})],
        ),
    )
    # Playing Pair takes Pair from 5 -> 6 (> High Card 5) -> RESETS Obelisk to 1.0!
    res_ob_reset = score_play(st_ob, [make_card(0, "7", "S"), make_card(1, "7", "H")], [])
    assert res_ob_reset.mult == 2.0
    assert any("Obelisk resets" in w for w in res_ob_reset.warnings)
    # Playing Flush takes Flush from 2 -> 3 (<= 5) -> scales 3.0 -> 3.2!
    flush_5 = [make_card(i, r, "H") for i, r in enumerate(["A", "K", "9", "5", "2"])]
    res_ob_grow = score_play(st_ob, flush_5, [])
    assert res_ob_grow.mult == pytest.approx(4.0 * 3.2)

    # 4. Vampire strips Glass enhancement BEFORE Phase 1 and gains +0.1 XMult
    st_vamp = GameStateModel(
        phase="SELECTING_HAND",
        stage="RUN",
        jokers=CardAreaModel(
            count=1,
            limit=5,
            cards=[make_joker(0, "j_vampire", "Vampire", rarity=2, ability={"x_mult": 2.0, "extra": 0.1})],
        ),
    )
    res_vamp = score_play(st_vamp, [make_card(0, "A", "S", enhancement="m_glass")], [])
    # Glass stripped (no x2!), Vampire becomes x2.1 => chips=16, mult=2.1 => floor(33.6)=33
    assert res_vamp.glass_cards_played == 0
    assert res_vamp.total_score == 33
    assert any("Vampire strips" in w for w in res_vamp.warnings)

    # 5. Wee Joker scales +8 per triggered 2 (Red Seal 2 triggers twice -> +16 chips!)
    st_wee = GameStateModel(
        phase="SELECTING_HAND",
        stage="RUN",
        jokers=CardAreaModel(
            count=1,
            limit=5,
            cards=[make_joker(0, "j_wee", "Wee Joker", rarity=3, ability={"extra": {"chips": 40, "chip_mod": 8}})],
        ),
    )
    res_wee = score_play(st_wee, [make_card(0, "2", "S", seal="Red")], [])
    # High Card (5) + 2 + 2 (Red Seal) + (40 + 16) Wee = 65 chips * 1 mult = 65
    assert res_wee.total_score == 65

    # 6. The Ox + The Hook warnings
    st_ox = GameStateModel(
        phase="SELECTING_HAND",
        stage="RUN",
        run=RunInfoModel(dollars=34),
        current_round=CurrentRoundModel(most_played_poker_hand="Pair"),
        blinds=BlindsContainerModel(active=ActiveBlindModel(key="bl_ox", name="The Ox", boss=True)),
    )
    res_ox = score_play(st_ox, [make_card(0, "8", "S"), make_card(1, "8", "H")], [])
    assert any("The Ox sets money to $0" in w for w in res_ox.warnings)

    st_hook = GameStateModel(
        phase="SELECTING_HAND",
        stage="RUN",
        blinds=BlindsContainerModel(active=ActiveBlindModel(key="bl_hook", name="The Hook", boss=True)),
    )
    res_hook = score_play(st_hook, [make_card(0, "A", "S")], [make_card(1, "K", "H", enhancement="m_steel")])
    assert any("The Hook" in w for w in res_hook.warnings)
    assert any("The Hook" in n for n in res_hook.rng_notes)


@pytest.mark.asyncio
async def test_multi_hand_pace_smart_pauses_compound_play_and_score_audit(monkeypatch, tmp_path):
    from auto_balatro import audit as audit_mod

    monkeypatch.setattr(audit_mod, "DEFAULT_AUDIT_LOG_PATH", tmp_path / "audit.jsonl")

    # 1. Pre-play state (Selecting Hand): Pair of Aces scores 32 * 2 = 64 deterministically
    pre_state = GameStateModel(
        bridge_schema_version=4,
        phase="SELECTING_HAND",
        stage="RUN",
        ready_for_input=True,
        run=RunInfoModel(ante=2, round=4, dollars=20),
        current_round=CurrentRoundModel(hands_left=2, discards_left=1, chips_scored=0),
        blinds=BlindsContainerModel(active=ActiveBlindModel(key="bl_small", name="Small Blind", chips_target=1000)),
        hand=CardAreaModel(
            count=3,
            limit=8,
            highlighted_limit=5,
            cards=[make_card(0, "A", "S"), make_card(1, "A", "H"), make_card(2, "5", "C")],
        ),
    )
    ctx_pre = build_advice_context(pre_state)
    assert ctx_pre["multi_hand_pace"]["avg_chips_needed_per_hand"] == 500
    assert ctx_pre["multi_hand_pace"]["status"] == "behind_pace"

    # 2. Simulate a real discrepancy after `play` settles: actual game scored 192 instead of predicted 64!
    after_mismatch = pre_state.model_copy(
        update={
            "current_round": CurrentRoundModel(hands_left=1, discards_left=1, chips_scored=192),
        }
    )
    rpc_log: list[tuple[str, dict[str, Any]]] = []
    states_seq = [pre_state, after_mismatch]

    class FakeAuditClient(BalatroBridgeClient):
        async def call(self, method: str, params: dict[str, Any] | None = None) -> dict[str, Any]:
            rpc_log.append((method, params or {}))
            return {}

        async def get_state(self, include_hidden: bool = False) -> GameStateModel:
            return states_seq.pop(0) if states_seq else after_mismatch

    monkeypatch.setattr(mcp_mod, "_client", FakeAuditClient(AutoBalatroConfig()))

    res = await mcp_mod.balatro_execute_action(
        action="play",
        cards=[1, 0],
        joker_order=[],
        hand_order=[1, 0, 2],
        toast_text="Play Pair!",
    )
    assert res["ok"] is True
    assert rpc_log[0][0] == "play"
    assert rpc_log[0][1]["hand_order"] == [1, 0, 2]
    assert rpc_log[0][1]["toast_text"] == "Play Pair!"
    assert "score_audit_mismatch" in res
    assert res["score_audit_mismatch"]["predicted_score"] == 64
    assert res["score_audit_mismatch"]["actual_score"] == 192
    # Survival danger triggered on last hand (hands_left=1, best=64 < remaining=808)!
    assert any("Survival danger" in p for p in res.get("smart_pause_triggers", []))
    # Audit JSONL written anonymously
    audit_file = tmp_path / "audit.jsonl"
    assert audit_file.exists()
    assert '"actual_score": 192' in audit_file.read_text(encoding="utf-8")

    # 3. Verify `reroll_boss` dispatch cleanly
    res_rb = await mcp_mod.balatro_execute_action(action="reroll_boss", toast_text="Reroll The Plant!")
    assert res_rb["ok"] is True
    assert rpc_log[-1] == ("reroll_boss", {"toast_text": "Reroll The Plant!"})


def test_cross_platform_lovely_config_and_asset_specs():
    from auto_balatro.cli import _resolve_lovely_asset_spec
    from auto_balatro.config import default_lovely_path, default_mods_dir
    from pathlib import Path

    assert _resolve_lovely_asset_spec("Darwin", "arm64") == ("aarch64-apple-darwin", ".tar.gz", "liblovely.dylib")
    assert _resolve_lovely_asset_spec("Darwin", "x86_64") == ("x86_64-apple-darwin", ".tar.gz", "liblovely.dylib")
    assert _resolve_lovely_asset_spec("Windows", "AMD64") == ("x86_64-pc-windows-msvc", ".zip", "version.dll")
    assert _resolve_lovely_asset_spec("Linux", "x86_64") == ("x86_64-unknown-linux-gnu", ".tar.gz", "liblovely.so")

    assert default_lovely_path(Path("/Games/Balatro/Balatro.exe"), "Windows").name == "version.dll"
    assert default_lovely_path(Path("/Games/Balatro/Balatro.app"), "Darwin").name == "liblovely.dylib"
    assert default_lovely_path(Path("/opt/balatro/Balatro"), "Linux").name == "liblovely.so"
    assert "Mods" in str(default_mods_dir("Windows"))
    assert "Mods" in str(default_mods_dir("Linux"))


@pytest.mark.asyncio
async def test_shop_card_sharp_no_stale_leak_and_stencil_negative_slot_math(monkeypatch):
    # SHOP phase: previous round left High Card `played_this_round=3`, Flush `played_this_round=0`.
    # Jokers: 2/4 slots occupied by [Card Sharp, Joker Stencil] -> Stencil has 4 - 2 + 1 = X3.
    # Shop offers a Negative Joker (+10 mult) -> adding it yields 3/5 slots -> Stencil MUST stay X3 (NOT drop to X2)!
    shop_state = GameStateModel(
        bridge_schema_version=5,
        phase="SHOP",
        stage="RUN",
        ready_for_input=True,
        poker_hands={
            "High Card": PokerHandStats(level=5, chips=45, mult=5, played=20, played_this_round=3),
            "Flush": PokerHandStats(level=5, chips=95, mult=12, played=2, played_this_round=0),
        },
        jokers=CardAreaModel(
            count=2,
            limit=4,
            cards=[
                make_joker(0, "j_card_sharp", "Card Sharp", rarity=2, ability={"extra": {"Xmult": 3}}),
                make_joker(1, "j_stencil", "Joker Stencil", rarity=2),
            ],
        ),
        shop=ShopModel(
            jokers=CardAreaModel(
                count=1,
                limit=2,
                cards=[
                    make_joker(0, "j_joker", "Negative Joker", edition="negative", rarity=1, ability={"mult": 10})
                ],
            )
        ),
    )

    class FakeShopClient(BalatroBridgeClient):
        async def get_state(self, include_hidden: bool = False) -> GameStateModel:
            return shop_state

    monkeypatch.setattr(mcp_mod, "_client", FakeShopClient(AutoBalatroConfig()))

    # 1. Baseline simulation in SHOP: stale `played_this_round=3` MUST NOT trigger Card Sharp!
    sim_base = await mcp_mod.balatro_simulate_play(synthetic_hand=["AS"])
    assert sim_base["ok"] is True
    # High Card Lv.5: (45+11)=56 chips; mult = 5 * 3 (Stencil X3, NO Card Sharp!) = 15 => 840
    assert sim_base["exact_score"] == 840
    # And Card Sharp repeat score is automatically reported alongside (840 * 3 = 2520)!
    assert sim_base["card_sharp_repeat_score"] == 2520

    # 2. Hypothetical purchase of Negative Joker (+10 Mult): virtual limit 4->5, count 2->3 -> Stencil STAYS X3!
    # Optimal order [Negative Joker (+10 -> 15), Stencil (*3 -> 45)]: 56 * 45 = 2520!
    sim_neg = await mcp_mod.balatro_simulate_play(synthetic_hand=["AS"], hypothetical_shop_joker_index=0)
    assert sim_neg["ok"] is True
    assert sim_neg["swap_comparison"]["simulated_optimal_score"] == 2520
    assert sim_neg["swap_comparison"]["baseline_optimal_score"] == 840

    # 3. Pure-sell simulation (replace_joker_index=0 sells Card Sharp -> 1/4 slots -> Stencil jumps to X4!)
    sim_sell = await mcp_mod.balatro_simulate_play(synthetic_hand=["AS"], replace_joker_index=0)
    assert sim_sell["ok"] is True
    # 56 * (5 * 4) = 1120 > 840!
    assert sim_sell["exact_score"] == 1120
    assert sim_sell["swap_comparison"]["added_joker"] is None
    assert sim_sell["swap_comparison"]["replaced_joker"] == "Card Sharp"


def test_played_economy_gold_seal_business_tooth_and_value_lethal():
    # Equal-score High Card tie: K♣(GoldSeal) (+3$ + 1$ Business EV) vs plain T♠ ($0)
    # Plus held Gold Card (+3$ on lethal) -> lethal value play should choose [K♣(GoldSeal)]!
    hand = [
        make_card(0, "T", "S"),
        make_card(1, "K", "C", seal="Gold"),
        make_card(2, "5", "H", enhancement="m_gold"),
    ]
    jokers = [make_joker(0, "j_business", "Business Card", ability={"extra": 2})]
    state = GameStateModel(
        bridge_schema_version=5,
        phase="SELECTING_HAND",
        stage="RUN",
        ready_for_input=True,
        blinds=BlindsContainerModel(active=ActiveBlindModel(key="bl_small", name="Small Blind", chips_target=100)),
        poker_hands={"High Card": PokerHandStats(level=10, chips=100, mult=10)},
        hand=CardAreaModel(count=3, limit=8, highlighted_limit=5, cards=hand),
        jokers=CardAreaModel(count=1, limit=5, cards=jokers),
    )
    ctx = build_advice_context(state, top_k=3)
    # K♣(GoldSeal) and T♠ both score (100+10)*10 = 1100, but K♣(GoldSeal) earns +$3 deterministic + $1 EV -> #1!
    assert ctx["top_plays"][0]["indices"] == [1]
    assert ctx["top_plays"][0]["played_dollars"] == 3
    assert ctx["top_plays"][0]["expected_played_dollars"] == 4.0

    # Verify The Tooth deducts -$1 per played card
    st_tooth = state.model_copy(
        update={
            "blinds": BlindsContainerModel(active=ActiveBlindModel(key="bl_tooth", name="The Tooth", boss=True, chips_target=100))
        }
    )
    res_1 = score_play(st_tooth, [hand[0]], [hand[1], hand[2]])
    res_2_plain = score_play(st_tooth, [hand[0], hand[2]], [hand[1]])
    res_3_with_gold_seal = score_play(st_tooth, hand, [])
    assert res_1.played_dollars == -1
    assert res_2_plain.played_dollars == -2
    # Playing 3 cards (-$3 Tooth) where K♣(GoldSeal) scores (+$3) nets $0 (+ $1 Business Card EV)!
    assert res_3_with_gold_seal.played_dollars == 0
    assert res_3_with_gold_seal.expected_played_dollars == 1.0


def test_status_visibility_shop_reorder_and_smart_pause_refinements():
    # 1. SHOP visibility: hand_size, owned_vouchers, active_tags + Shop joker_reorder_opportunity!
    shop_st = GameStateModel(
        bridge_schema_version=5,
        phase="SHOP",
        stage="RUN",
        ready_for_input=True,
        run=RunInfoModel(
            dollars=30,
            used_vouchers=["v_clearance_sale", "v_overstock_norm"],
            active_tags=[
                ActiveTagModel(key="tag_double", name="Double Tag"),
                ActiveTagModel(key="tag_negative", name="Negative Tag"),
            ],
        ),
        hand=CardAreaModel(count=0, limit=5, cards=[]),
        jokers=CardAreaModel(
            count=2,
            limit=5,
            cards=[
                make_joker(0, "j_card_sharp", "Card Sharp", rarity=2, ability={"extra": {"Xmult": 3}}),
                make_joker(1, "j_joker", "Joker", rarity=1, ability={"mult": 15}),
            ],
        ),
        shop=ShopModel(),
    )
    ctx_shop = build_advice_context(shop_st)
    assert ctx_shop["status"]["hand_size"] == 5
    assert ctx_shop["status"]["owned_vouchers"] == ["v_clearance_sale", "v_overstock_norm"]
    assert len(ctx_shop["status"]["active_tags"]) == 2
    assert ctx_shop["joker_reorder_opportunity"]["recommended_joker_order"] == [1, 0]

    # 2. BLIND_SELECT: The Psychic with hand_size=4 -> FATAL pause!
    st_psychic = GameStateModel(
        bridge_schema_version=5,
        phase="BLIND_SELECT",
        stage="RUN",
        hand=CardAreaModel(count=0, limit=4, cards=[]),
        blinds=BlindsContainerModel(
            blind_on_deck="Small",
            can_reroll_boss=True,
            choices={"boss": {"key": "bl_psychic", "name": "The Psychic", "chips_target": 5000}},
        ),
    )
    ctx_psy = build_advice_context(st_psychic)
    assert any("FATAL" in p and "The Psychic" in p for p in ctx_psy.get("smart_pause_triggers", []))

    # 3. BLIND_SELECT: The Needle with 7x overkill damage -> NO false pause!
    st_needle_easy = GameStateModel(
        bridge_schema_version=5,
        phase="BLIND_SELECT",
        stage="RUN",
        poker_hands={"High Card": PokerHandStats(level=20, chips=250, mult=25, played=30)},
        jokers=CardAreaModel(count=1, limit=5, cards=[make_joker(0, "j_duo", "The Duo", ability={"x_mult": 2.0})]),
        blinds=BlindsContainerModel(
            blind_on_deck="Boss",
            choices={"boss": {"key": "bl_needle", "name": "The Needle", "chips_target": 2000}},
        ),
    )
    ctx_ne = build_advice_context(st_needle_easy)
    assert "smart_pause_triggers" not in ctx_ne

    # 4. BLIND_SELECT: The Eye + Card Sharp when 1-hand estimate < target -> DOES pause!
    st_eye_cs = GameStateModel(
        bridge_schema_version=5,
        phase="BLIND_SELECT",
        stage="RUN",
        poker_hands={"High Card": PokerHandStats(level=5, chips=45, mult=5, played=20)},
        jokers=CardAreaModel(
            count=1,
            limit=5,
            cards=[make_joker(0, "j_card_sharp", "Card Sharp", rarity=2, ability={"extra": {"Xmult": 3}})],
        ),
        blinds=BlindsContainerModel(
            blind_on_deck="Boss",
            choices={"boss": {"key": "bl_eye", "name": "The Eye", "chips_target": 5000}},
        ),
    )
    ctx_eye = build_advice_context(st_eye_cs)
    assert any("The Eye disables Card Sharp" in p for p in ctx_eye.get("smart_pause_triggers", []))


def test_blackboard_trading_card_discard_synergy_and_gold_seal_fishing():
    # Hand has lower-rank Black junk (2♠) AND higher-rank Red junk (6♥) + Gold Seal K♦ (protected!)
    hand = [
        make_card(0, "2", "S"),
        make_card(1, "6", "H"),
        make_card(2, "K", "D", seal="Gold"),
        make_card(3, "9", "C"),
    ]
    deck = [make_card(0, "A", "S", seal="Gold")] + [make_card(i + 1, "5", "C") for i in range(5)]
    jokers = [
        make_joker(0, "j_blackboard", "Blackboard", ability={"extra": 3}),
        make_joker(1, "j_trading", "Trading Card", ability={"extra": 3}),
    ]
    state = GameStateModel(
        bridge_schema_version=5,
        phase="SELECTING_HAND",
        stage="RUN",
        current_round=CurrentRoundModel(discards_left=3, discards_used=0),
        hand=CardAreaModel(count=4, limit=8, highlighted_limit=5, cards=hand),
        deck_remaining=CardAreaModel(count=len(deck), cards=deck),
        jokers=CardAreaModel(count=2, limit=5, cards=jokers),
    )
    outs = compute_discard_outs(state)
    assert outs["special_cards_in_deck"]["gold_seal"] == 1
    # Trading Card alert must pick [1:6♥] (Red card for Blackboard!) ahead of [0:2♠], and NEVER Gold Seal [2:K♦]!
    tc_alert = [a for a in outs["joker_discard_alerts"] if "Trading Card" in a][0]
    assert "[1:6♥]" in tc_alert and "Blackboard" in tc_alert
    for plan in outs["plans"]:
        assert 2 not in plan["suggested_discard_indices"]


@pytest.mark.asyncio
async def test_execute_action_propagates_timeout_settled_false(monkeypatch):
    fake_state = GameStateModel(bridge_schema_version=5, phase="NEW_ROUND", stage="RUN", ready_for_input=False)

    class FakeTimeoutClient(BalatroBridgeClient):
        async def call(self, method: str, params: dict[str, Any] | None = None) -> dict[str, Any]:
            return {"settled": False, "warning": "Action timed out waiting for animation settlement"}

        async def get_state(self, include_hidden: bool = False) -> GameStateModel:
            return fake_state

    monkeypatch.setattr(mcp_mod, "_client", FakeTimeoutClient(AutoBalatroConfig()))
    res = await mcp_mod.balatro_execute_action(action="select_blind")
    assert res["ok"] is True
    assert res["action_settled"] is False
    assert "timed out" in res["bridge_warning"]


def test_hidden_held_card_audit_exempt_and_rank_bounds_guard():
    from auto_balatro.audit import compute_play_prediction, evaluate_play_audit

    # Hand sorted by rank (`desc`): [0:A♠, 1:4♥, 2:??(hidden), 3:2♣] -> rank_bounds MUST be "2..4"
    hand_desc = [
        make_card(0, "A", "S"),
        make_card(1, "4", "H"),
        CardModel(index=2, key="hidden", name="Face-down Card", hidden=True),
        make_card(3, "2", "C"),
    ]
    st_desc = GameStateModel(
        bridge_schema_version=5,
        phase="SELECTING_HAND",
        stage="RUN",
        ready_for_input=True,
        run=RunInfoModel(ante=2, round=4),
        hand=CardAreaModel(count=4, limit=8, sort_mode="desc", cards=hand_desc),
    )
    ctx_desc = build_advice_context(st_desc, top_k=2)
    hidden_entry = [h for h in ctx_desc["hand"] if h["index"] == 2][0]
    assert hidden_entry["rank_bounds"] == "2..4"

    # Held hidden card MUST exempt play from score audit false alarms!
    pred = compute_play_prediction(st_desc, cards=[0])
    assert pred is not None and pred.has_hidden_cards is True
    after_surprise = st_desc.model_copy(
        update={"current_round": CurrentRoundModel(hands_left=3, chips_scored=pred.predicted_score * 2)}
    )
    assert evaluate_play_audit(pred, after_surprise, audit_log_path=None) is None

    # Suit-sorted OR manually dragged non-monotonic hand MUST NOT emit misleading `rank_bounds`!
    st_suit = st_desc.model_copy(
        update={"hand": CardAreaModel(count=4, limit=8, sort_mode="suit desc", cards=hand_desc)}
    )
    ctx_suit = build_advice_context(st_suit, top_k=2)
    assert "rank_bounds" not in [h for h in ctx_suit["hand"] if h["index"] == 2][0]

    hand_dragged = [
        make_card(0, "2", "C"),
        CardModel(index=1, key="hidden", name="Face-down Card", hidden=True),
        make_card(2, "A", "S"),
    ]
    st_drag = st_desc.model_copy(
        update={"hand": CardAreaModel(count=3, limit=8, sort_mode="desc", cards=hand_dragged)}
    )
    ctx_drag = build_advice_context(st_drag, top_k=2)
    assert "rank_bounds" not in [h for h in ctx_drag["hand"] if h["index"] == 1][0]


def test_zero_discard_burglar_max_cycle_variant_and_remaining_deck_counts():
    # Burglar (0 discards): non-lethal High Card Q♠ + 4 plain junk + 1 protected held Steel 3♦
    hand = [
        make_card(0, "Q", "S"),
        make_card(1, "9", "H"),
        make_card(2, "7", "D"),
        make_card(3, "5", "C"),
        make_card(4, "2", "H"),
        make_card(5, "3", "D", enhancement="m_steel"),
    ]
    deck = [make_card(0, "A", "S"), make_card(1, "K", "S"), make_card(2, "K", "H")]
    state = GameStateModel(
        bridge_schema_version=5,
        phase="SELECTING_HAND",
        stage="RUN",
        ready_for_input=True,
        current_round=CurrentRoundModel(hands_left=7, discards_left=0, chips_scored=0),
        blinds=BlindsContainerModel(active=ActiveBlindModel(key="bl_big", name="Big Blind", chips_target=5000)),
        poker_hands={"High Card": PokerHandStats(level=5, chips=45, mult=5)},
        hand=CardAreaModel(count=6, limit=8, highlighted_limit=5, cards=hand),
        deck_remaining=CardAreaModel(count=3, includes_hidden_hand_cards=0, cards=deck),
    )
    ctx = build_advice_context(state, top_k=3)
    top0 = ctx["top_plays"][0]
    assert top0["indices"] == [0]
    assert "max_cycle_variant" in top0
    mcv = top0["max_cycle_variant"]
    assert mcv["cards_cycled"] == 5
    # Must dump all 4 plain junk cards (1,2,3,4) while NEVER dumping held Steel card (5)!
    assert set(mcv["indices"]) == {0, 1, 2, 3, 4}
    assert 5 not in mcv["indices"]
    # Even with discards_left == 0, remaining suit & rank distributions are visible!
    da = ctx["discard_analysis"]
    assert da["remaining_suits"] == {"S": 2, "H": 1}
    assert da["remaining_ranks"] == {"A": 1, "K": 2}

    # On The Tooth (-$1/card), dumping extra kickers loses money -> NO max_cycle_variant!
    st_tooth = state.model_copy(
        update={
            "blinds": BlindsContainerModel(
                active=ActiveBlindModel(key="bl_tooth", name="The Tooth", boss=True, chips_target=5000)
            )
        }
    )
    ctx_t = build_advice_context(st_tooth, top_k=2)
    assert "max_cycle_variant" not in ctx_t["top_plays"][0]


def test_boss_prep_shop_readiness_and_low_fps_warning():
    # Boss-prep Shop (Big Defeated, Boss target 100,000, weak build + low FPS=2!)
    st_weak = GameStateModel(
        bridge_schema_version=5,
        fps=2,
        phase="SHOP",
        stage="RUN",
        ready_for_input=True,
        current_round=CurrentRoundModel(hands_left=4),
        blinds=BlindsContainerModel(
            choices={
                "small": {"key": "bl_small", "name": "Small Blind", "status": "Defeated", "chips_target": 50000},
                "big": {"key": "bl_big", "name": "Big Blind", "status": "Defeated", "chips_target": 75000},
                "boss": {"key": "bl_wall", "name": "The Wall", "status": "Upcoming", "chips_target": 100000},
            }
        ),
        poker_hands={"Pair": PokerHandStats(level=2, chips=25, mult=3, played=5)},
        shop=ShopModel(),
    )
    ctx_w = build_advice_context(st_weak)
    assert "low_fps_warning" in ctx_w and "2 FPS" in ctx_w["low_fps_warning"]
    assert ctx_w["upcoming_boss_readiness"]["boss"] == "The Wall"
    assert ctx_w["upcoming_boss_readiness"]["ratio"] < 1.0
    assert any("Boss-prep power gap" in p for p in ctx_w.get("smart_pause_triggers", []))


@pytest.mark.asyncio
async def test_auto_cash_out_play_preserves_score_audit_and_rpc_error_detail(monkeypatch):
    import httpx

    pre_state = GameStateModel(
        bridge_schema_version=5,
        phase="SELECTING_HAND",
        stage="RUN",
        ready_for_input=True,
        run=RunInfoModel(ante=1, round=1, dollars=4),
        current_round=CurrentRoundModel(hands_left=4, chips_scored=0),
        blinds=BlindsContainerModel(active=ActiveBlindModel(key="bl_small", name="Small Blind", chips_target=50)),
        hand=CardAreaModel(
            count=2, limit=8, cards=[make_card(0, "A", "S"), make_card(1, "A", "H")]
        ),
    )
    shop_after = GameStateModel(
        bridge_schema_version=5, phase="SHOP", stage="RUN", ready_for_input=True, shop=ShopModel()
    )
    calls: list[tuple[str, dict[str, Any]]] = []
    seq = [pre_state, shop_after]

    class FakeAutoCashClient(BalatroBridgeClient):
        async def call(self, method: str, params: dict[str, Any] | None = None) -> dict[str, Any]:
            calls.append((method, params or {}))
            # Predicted Pair of Aces is 32*2=64; report actual 200 to prove audit still fires across auto_cash_out!
            return {"settled": True, "auto_cashed_out": True, "pre_cash_out_chips_scored": 200}

        async def get_state(self, include_hidden: bool = False) -> GameStateModel:
            return seq.pop(0) if seq else shop_after

    monkeypatch.setattr(mcp_mod, "_client", FakeAutoCashClient(AutoBalatroConfig()))
    monkeypatch.setenv("AUTO_BALATRO_DISABLE_AUDIT", "1")
    res = await mcp_mod.balatro_execute_action(action="play", cards=[0, 1], auto_cash_out=True)
    assert res["ok"] is True
    assert calls[0][1]["auto_cash_out"] is True
    assert res["auto_cashed_out"] is True
    assert res["phase"] == "SHOP"
    assert res["score_audit_mismatch"]["predicted_score"] == 64
    assert res["score_audit_mismatch"]["actual_score"] == 200

    # Verify empty httpx.ReadTimeout("") produces non-empty error message
    class TimeoutClient(BalatroBridgeClient):
        def _get_async_client(self):
            class _Dummy:
                async def post(self, *args, **kwargs):
                    raise httpx.ReadTimeout("")
            return _Dummy()

    tc = TimeoutClient(AutoBalatroConfig())
    with pytest.raises(mcp_mod.BalatroRPCError) as ei:
        await tc.call("health")
    assert "ReadTimeout" in str(ei.value)
