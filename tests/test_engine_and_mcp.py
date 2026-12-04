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
    GameStateModel,
    PokerHandStats,
    RunInfoModel,
    ShopModel,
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
