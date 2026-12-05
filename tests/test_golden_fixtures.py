"""Golden real-game snapshot regression tests (schema v4 parsing + engine invariants)."""

from __future__ import annotations

import json
import time
from pathlib import Path

from auto_balatro.engine.advisor import build_advice_context
from auto_balatro.models import GameStateModel

FIXTURES_DIR = Path(__file__).parent / "fixtures"


def _load_fixture(name: str) -> GameStateModel:
    raw = json.loads((FIXTURES_DIR / name).read_text(encoding="utf-8"))
    return GameStateModel.model_validate(raw)


def test_golden_ante1_opening_hand():
    state = _load_fixture("ante1_opening_hand.json")
    assert state.bridge_schema_version == 4
    ctx = build_advice_context(state, top_k=5)
    assert ctx["phase"] == "SELECTING_HAND"
    # Royal Flush (Straight Flush: A-K-Q-J-T spades) clears 300 in 1 hand!
    top = ctx["top_plays"][0]
    assert top["hand_type"] == "Straight Flush"
    assert top["lethal"] is True
    assert ctx["multi_hand_pace"]["status"] == "lethal_now"
    assert "smart_pause_triggers" not in ctx


def test_golden_endless_12card_steel_baron_mime_hanging_chad():
    state = _load_fixture("endless_steel_baron_mime_12card.json")
    t0 = time.perf_counter()
    ctx = build_advice_context(state, top_k=5)
    elapsed_ms = (time.perf_counter() - t0) * 1000.0

    # Must stay fast even on 12-card full exhaustive sweep + Top-15 k! reorder!
    assert elapsed_ms < 120.0
    top = ctx["top_plays"][0]
    # Card index 11 (9♦ Glass/Polychrome/RedSeal) MUST be included (no 11-card truncation!)
    assert 11 in top["indices"]
    assert 0 in top["indices"]
    # Moving 9♦ left of 9♣ unlocks Hanging Chad retriggers (huge multiplier gain!)
    assert top["requires_hand_rearrange"] is True
    assert top["recommended_hand_order"][:2] == [11, 0]
    assert top["reordered_score"] > top["exact_score"] * 5
    # Exact high-ante Steel + Baron + Mime + Blueprint + Driver's License score easily clears 150M!
    assert top["reordered_score"] > 1_000_000_000_000
    assert top["reordered_lethal"] is True
    # At 150M target, a 0-Glass High Card clears (~1.1B) -> value_maximizing_lethal_play protects Glass and NO false Glass alarm!
    assert ctx["value_maximizing_lethal_play"]["glass_cards_played"] == 0
    assert "smart_pause_triggers" not in ctx

    # When blind target jumps to 500B (only Glass play clears!), scarce Glass smart pause MUST trigger!
    state.blinds.active.chips_target = 500_000_000_000  # type: ignore[union-attr]
    ctx_hard = build_advice_context(state, top_k=3)
    assert any("Scarce Glass shatter risk" in p for p in ctx_hard.get("smart_pause_triggers", []))


def test_golden_shop_blueprint_full_slots_and_fool_memory():
    state = _load_fixture("shop_blueprint_full_slots.json")
    ctx = build_advice_context(state)
    assert ctx["phase"] == "SHOP"
    assert ctx["status"]["last_tarot_planet"]["key"] == "c_hermit"
    assert ctx["deck_summary"]["enhancement_counts"]["m_steel"] == 6
    # Egg should be flagged `blueprint_compat: False` in advisor jokers list!
    egg = [j for j in ctx["jokers"] if j["key"] == "j_egg"][0]
    assert egg["blueprint_compat"] is False
    # Smart pause triggers for Blueprint (full slots), Spectral Pack, and Hieroglyph!
    pauses = " | ".join(ctx.get("smart_pause_triggers", []))
    assert "Blueprint" in pauses and "FULL (5/5)" in pauses
    assert "Spectral Pack" in pauses
    assert "Hieroglyph" in pauses


def test_golden_blind_select_the_plant_with_retcon():
    state = _load_fixture("blind_select_the_plant_retcon.json")
    ctx = build_advice_context(state)
    assert ctx["phase"] == "BLIND_SELECT"
    assert ctx["can_reroll_boss"] is True
    pauses = " | ".join(ctx.get("smart_pause_triggers", []))
    assert "The Plant" in pauses
    assert "Boss Reroll available" in pauses
