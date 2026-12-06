"""Automated predicted-vs-actual score audit for self-healing engine accuracy."""

from __future__ import annotations

import json
import os
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from auto_balatro.engine.scorer import score_play
from auto_balatro.models import CardModel, GameStateModel

RNG_SCORE_JOKERS: frozenset[str] = frozenset({"j_misprint", "j_space"})
DEFAULT_AUDIT_LOG_PATH = Path.home() / ".local/share/auto-balatro/score_audit.jsonl"


@dataclass(slots=True)
class PlayPrediction:
    predicted_score: int
    hand_type: str
    prev_chips_scored: int
    prev_round: int
    prev_ante: int
    has_score_rng: bool
    has_hidden_cards: bool
    played_labels: list[str]
    joker_keys: list[str]
    blind_key: str


def compute_play_prediction(
    state: GameStateModel,
    cards: list[int] | None = None,
    joker_order: list[int] | None = None,
    hand_order: list[int] | None = None,
) -> PlayPrediction | None:
    """Predict exact score for an upcoming `play` action matching Lua bridge execution order."""
    if state.phase != "SELECTING_HAND" or not state.hand.cards:
        return None

    jokers = list(state.jokers.cards)
    if joker_order is not None and sorted(joker_order) == list(range(len(jokers))):
        jokers = [jokers[i] for i in joker_order]

    hand_cards = list(state.hand.cards)
    hand_by_idx = {c.index: c for c in hand_cards}

    if cards is not None:
        if not cards or any(i not in hand_by_idx for i in cards):
            return None
        seen: set[int] = set()
        played_objs: list[CardModel] = []
        for i in cards:
            if i not in seen:
                seen.add(i)
                played_objs.append(hand_by_idx[i])
    else:
        played_objs = [c for c in hand_cards if c.highlighted]
        if not played_objs:
            return None

    played_ids = {id(c) for c in played_objs}

    if hand_order is not None and sorted(hand_order) == list(range(len(hand_cards))):
        reordered_hand = [hand_by_idx[i] for i in hand_order]
        played = [c for c in reordered_hand if id(c) in played_ids]
        held = [c for c in reordered_hand if id(c) not in played_ids]
    else:
        # Preserve caller's explicit non-ascending order (matches `preserve_order=true` in `actions.lua`)
        played = played_objs
        held = [c for c in hand_cards if id(c) not in played_ids]

    res = score_play(state, played, held, jokers_override=jokers)
    if not res.allowed:
        return None

    # Ignore pure Glass shatter notes (shattering occurs AFTER scoring and doesn't affect this hand's chips)
    has_rng = any(not n.startswith("Glass shatter") for n in res.rng_notes) or any(
        (not j.debuff and not j.hidden and j.key in RNG_SCORE_JOKERS) for j in jokers
    )
    has_hidden = any(c.hidden for c in (*played, *held, *jokers))
    blind_key = state.blinds.active.key if (state.blinds.active and not state.blinds.active.disabled) else ""

    return PlayPrediction(
        predicted_score=res.total_score,
        hand_type=res.hand_type,
        prev_chips_scored=int(state.current_round.chips_scored),
        prev_round=state.run.round,
        prev_ante=state.run.ante,
        has_score_rng=has_rng,
        has_hidden_cards=has_hidden,
        played_labels=[c.short_label() for c in played],
        joker_keys=[j.key for j in jokers],
        blind_key=blind_key,
    )


_UNSET = object()


def evaluate_play_audit(
    prediction: PlayPrediction | None,
    after_state: GameStateModel,
    *,
    chips_scored_override: int | None = None,
    threshold: float = 0.01,
    audit_log_path: Path | None | object = _UNSET,
) -> dict[str, Any] | None:
    """Compare predicted deterministic score against actual round chips delta after `play` settles."""
    if prediction is None or prediction.has_score_rng or prediction.has_hidden_cards:
        return None
    if chips_scored_override is not None:
        actual_delta = int(chips_scored_override) - prediction.prev_chips_scored
    else:
        if after_state.stage != "RUN" or after_state.run.round != prediction.prev_round:
            return None
        if after_state.phase not in ("SELECTING_HAND", "ROUND_EVAL", "GAME_OVER"):
            return None
        actual_delta = int(after_state.current_round.chips_scored) - prediction.prev_chips_scored
    if actual_delta <= 0 or prediction.predicted_score <= 0:
        return None

    rel_err = abs(actual_delta - prediction.predicted_score) / float(prediction.predicted_score)
    if rel_err <= threshold:
        return None

    mismatch: dict[str, Any] = {
        "predicted_score": prediction.predicted_score,
        "actual_score": actual_delta,
        "ratio": round(actual_delta / float(prediction.predicted_score), 4),
        "relative_error_pct": round(rel_err * 100.0, 2),
        "hand_type": prediction.hand_type,
        "played_cards": prediction.played_labels,
        "jokers": prediction.joker_keys,
        "blind_key": prediction.blind_key,
        "note": (
            "Predicted vs. actual score diverged by >1% with no scoring RNG — "
            "logged anonymously for scorer regression diagnosis."
        ),
    }

    resolved_log_path = DEFAULT_AUDIT_LOG_PATH if audit_log_path is _UNSET else audit_log_path
    if isinstance(resolved_log_path, Path) and os.environ.get("AUTO_BALATRO_DISABLE_AUDIT") != "1":
        record = {
            "ts": datetime.now(timezone.utc).isoformat(),
            "ante": prediction.prev_ante,
            "round": prediction.prev_round,
            **mismatch,
        }
        try:
            resolved_log_path.parent.mkdir(parents=True, exist_ok=True)
            with resolved_log_path.open("a", encoding="utf-8") as fh:
                fh.write(json.dumps(record, ensure_ascii=False) + "\n")
        except OSError:
            pass

    return mismatch
