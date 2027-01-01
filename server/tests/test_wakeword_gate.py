"""Wake-word retrain guards: source-level holdout, balanced ratios, and the promote-or-reject gate."""

from __future__ import annotations

import numpy as np
import pytest

from server.wakeword_trainer import (
    GATE_FALSE_ACCEPT_FLOOR,
    GATE_FALSE_ACCEPT_TOLERANCE,
    GATE_MISS_FLOOR,
    GATE_MISS_TOLERANCE,
    MIN_SPLIT_FP,
    MIN_SPLIT_REAL,
    WakeWordTrainer,
    gate_candidate,
    holdout_rates,
    split_holdout,
)


def test_split_holdout_is_disjoint_and_keeps_train() -> None:
    rng = np.random.default_rng(0)
    clips = list(range(20))
    train, hold = split_holdout(clips, 0.25, 3, 8, rng)
    assert sorted(train + hold) == clips and not set(train) & set(hold)
    assert len(hold) == 5 and len(train) == 15


def test_split_holdout_skips_tiny_sets_and_never_empties_train() -> None:
    rng = np.random.default_rng(0)
    train, hold = split_holdout([1, 2, 3], 0.9, 2, 6, rng)
    assert train == [1, 2, 3] and hold == []  # below min_total: nothing held out
    train, hold = split_holdout(list(range(6)), 0.99, 5, 6, rng)
    assert len(train) >= 1 and len(train) + len(hold) == 6


def test_split_holdout_is_deterministic_for_a_seed() -> None:
    a = split_holdout(list(range(30)), 0.2, 2, 6, np.random.default_rng(1234))
    b = split_holdout(list(range(30)), 0.2, 2, 6, np.random.default_rng(1234))
    assert a == b


def test_holdout_rates() -> None:
    r = holdout_rates([0.9, 0.8, 0.2, 0.1], [0.05, 0.9, 0.1, 0.2, 0.3], threshold=0.5)
    assert r["miss_rate"] == 0.5 and r["false_accept_rate"] == 0.2
    assert holdout_rates([], [], 0.5) == {"miss_rate": 0.0, "false_accept_rate": 0.0, "threshold": 0.5}


def _rates(miss: float, far: float) -> dict[str, float]:
    return {"miss_rate": miss, "false_accept_rate": far, "threshold": 0.7}


def test_gate_passes_equal_or_better() -> None:
    ok, reasons = gate_candidate(_rates(0.10, 0.05), _rates(0.15, 0.08))
    assert ok and reasons == []


def test_gate_rejects_miss_rate_regression_beyond_tolerance() -> None:
    ok, reasons = gate_candidate(_rates(0.10 + GATE_MISS_TOLERANCE + 0.02, 0.05), _rates(0.10, 0.05))
    assert not ok and any("miss rate regressed" in r for r in reasons)


def test_gate_rejects_false_accept_regression_beyond_tolerance() -> None:
    ok, reasons = gate_candidate(_rates(0.10, 0.05 + GATE_FALSE_ACCEPT_TOLERANCE + 0.02), _rates(0.10, 0.05))
    assert not ok and any("false-accept rate regressed" in r for r in reasons)


def test_gate_allows_small_wobble_within_tolerance() -> None:
    ok, _ = gate_candidate(_rates(0.10 + GATE_MISS_TOLERANCE, 0.05 + GATE_FALSE_ACCEPT_TOLERANCE), _rates(0.10, 0.05))
    assert ok


def test_gate_with_incumbent_is_relative_not_absolute() -> None:
    # The live model is itself mediocre (20% false accepts); a candidate that is no worse must be allowed through.
    ok, reasons = gate_candidate(_rates(0.0, 0.20), _rates(0.0, 0.20))
    assert ok and reasons == []
    # But one more false trigger than the live model is a regression (no slack on false accepts).
    ok, reasons = gate_candidate(_rates(0.0, 0.2192), _rates(0.0, 0.2000))
    assert not ok and any("false-accept rate regressed" in r for r in reasons)


def test_gate_enforces_absolute_floors_even_without_incumbent() -> None:
    ok, reasons = gate_candidate(_rates(GATE_MISS_FLOOR + 0.01, 0.0), None)
    assert not ok and any("above floor" in r for r in reasons)
    ok, reasons = gate_candidate(_rates(0.0, GATE_FALSE_ACCEPT_FLOOR + 0.01), None)
    assert not ok and any("false-accept" in r for r in reasons)
    assert gate_candidate(_rates(0.1, 0.05), None) == (True, [])


def test_evaluate_gate_refuses_when_holdout_too_small(tmp_path) -> None:
    info = WakeWordTrainer()._evaluate_gate(
        tmp_path / "cand.onnx", 0.7, None, 0.7, [np.zeros(32000, dtype=np.int16)], []
    )
    assert info["passed"] is False
    assert "holdout too small" in info["reasons"][0]


def test_split_constants_leave_room_for_a_real_holdout() -> None:
    # 15 enrollment clips + a few misses must produce >= 2 held-out positives; 71 false alarms >= 3 negatives.
    rng = np.random.default_rng(0)
    assert len(split_holdout(list(range(15)), 0.2, 2, MIN_SPLIT_REAL, rng)[1]) >= 2
    assert len(split_holdout(list(range(71)), 0.25, 3, MIN_SPLIT_FP, rng)[1]) >= 3


@pytest.mark.parametrize("n", [5, 7])
def test_real_positive_boundary(n: int) -> None:
    held = split_holdout(list(range(n)), 0.2, 2, MIN_SPLIT_REAL, np.random.default_rng(0))[1]
    assert (len(held) == 0) == (n < MIN_SPLIT_REAL)
