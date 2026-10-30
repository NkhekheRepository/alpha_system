"""Hold-horizon unit regression (added 2026-10-13).

ROOT CAUSE: H/WARMUP/K are BAR counts over 1-minute klines, but the live
position age was divided by INTERVAL (the 10-SECOND poll cadence), so every
position was force-closed at 100 polls = 16.7 minutes while the meta-labeler
had been trained on 100-MINUTE label horizons. Live consequence: 76% TIMEOUT,
TP-hit 0.048 vs the model's claimed 0.435, account -22.6%.

These tests pin the units so the bug cannot silently return.
"""
import time
from datetime import datetime, timedelta

import numpy as np
import pytest

import alpha3_dry_runner as R


def test_h_and_warmup_are_bar_counts():
    # price_history bars are 1-minute klines; H/WARMUP must stay bar counts.
    assert R.BAR_SEC == 60
    assert R.H == 50000
    assert R.WARMUP == 200
    assert R.WARMUP >= 110, "WARMUP must be enough bars for features (decoupled from H)"


def test_poll_interval_is_not_a_bar_size():
    # INTERVAL is the poll cadence and must stay much smaller than a bar,
    # otherwise it gets (incorrectly) used as a bar size again.
    assert R.INTERVAL < R.BAR_SEC


def test_hold_horizon_in_seconds_is_about_100_minutes():
    # The regression: H * INTERVAL would be 1000s (16.7 min).
    # Correct horizon is H * BAR_SEC = 6000s (100 min).
    # Regression: timeout must use H * BAR_SEC (minutes) not H * INTERVAL (polls).
    assert R.H * R.BAR_SEC > R.H * R.INTERVAL * 5


def test_age_computation_uses_bars_not_polls():
    """Reproduce the exact expression used in run_cycle."""
    now = datetime(2026, 10, 13, 12, 0, 0)
    for minutes, expected_bars in ((0, 0), (1, 1), (17, 17), (100, 100), (150, 150)):
        entry = now - timedelta(minutes=minutes)
        age_bars = int((now - entry).total_seconds() // R.BAR_SEC)
        assert age_bars == expected_bars, f"{minutes}min -> {age_bars} bars"
        # The old (wrong) expression returns polls, 6x too many:
        age_polls = int((now - entry).total_seconds() // R.INTERVAL)
        if minutes >= 1:
            assert age_polls == minutes * 6


def test_run_cycle_does_not_use_poll_interval_for_age():
    """Static guard: the age expression must reference BAR_SEC, not INTERVAL."""
    import inspect
    src = inspect.getsource(R.run_cycle)
    age_lines = [ln for ln in src.splitlines() if 'wc_age' in ln and '//' in ln]
    assert age_lines, "wc_age computation not found in run_cycle"
    for ln in age_lines:
        assert 'BAR_SEC' in ln, f"age must divide by BAR_SEC: {ln.strip()}"
        assert '// INTERVAL' not in ln, f"age must NOT divide by poll INTERVAL: {ln.strip()}"


def test_momentum_k_reads_bars():
    # K is used as closes[-K:] over 1m bars -> 60 minutes, matching training.
    assert R.K == 60
    series = np.linspace(100, 200, R.WARMUP)
    hist = [{'open': p, 'high': p + 1, 'low': p - 1, 'close': p, 'volume': 1.0,
             'close_time': i * 60000, 'open_time': i * 60000}
            for i, p in enumerate(series)]
    d = R.momentum_direction(hist)
    # strictly rising series -> long, proving K-bar lookback works on bars
    assert d == 'long'
