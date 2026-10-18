"""Feature parity: runner compute_meta_features MUST equal meta_features.compute_features_at_index.

This is the duplication that caused the Wave 8/9 bugs (two copies of feature logic
that can silently diverge). The meta-labeler is only valid if both paths agree.
"""
import numpy as np
import alpha3_dry_runner as R
from scripts import meta_features as MF
from scripts import engineer_features as EF


def _series(n=210, seed=7):
    r = np.random.default_rng(seed)
    close = 100.0 + np.cumsum(r.normal(0, 0.5, n))
    high = close + np.abs(r.normal(0, 0.3, n))
    low = close - np.abs(r.normal(0, 0.3, n))
    vol = np.abs(r.normal(1000, 200, n)) + 100
    return close, high, low, vol


def _stamps(n, base_ms=1756000000000):
    # Synthetic bar-open epoch-ms, 1m spacing, spanning >24h for n>=1440.
    return (base_ms + np.arange(n) * 60000).astype(np.int64)


def test_parity_at_live_idx():
    c, h, l, v = _series()
    ts = _stamps(210)
    idx = 200  # the index the runner actually uses after 201-bar bootstrap
    fr = R.compute_meta_features(c, h, l, v, idx, timestamps=ts)
    fm = MF.compute_features_at_index(c, h, l, v, idx, timestamps=ts)
    assert fr is not None and fm is not None
    assert set(fr.keys()) == set(fm.keys()) == set(R.FEATURE_ORDER)
    for f in R.FEATURE_ORDER:
        assert np.isclose(fr[f], fm[f], equal_nan=True), f"mismatch at {f}: {fr[f]} vs {fm[f]}"


def test_parity_at_later_idx():
    c, h, l, v = _series(n=260, seed=3)
    ts = _stamps(260)
    idx = 250
    fr = R.compute_meta_features(c, h, l, v, idx, timestamps=ts)
    fm = MF.compute_features_at_index(c, h, l, v, idx, timestamps=ts)
    assert fr is not None and fm is not None
    for f in R.FEATURE_ORDER:
        assert np.isclose(fr[f], fm[f], equal_nan=True), f"mismatch at {f}: {fr[f]} vs {fm[f]}"
    # Verify orderbook features are NaN (not available for historical data)
    for f in ['spread_bps', 'imb_1', 'imb_5', 'depth_5', 'depth_10', 
              'vwap_mid_5', 'kyle_lambda_5', 'spread_roll_10', 'imb_5_roll_20', 'spread_bps_dup']:
        assert np.isnan(fr[f]), f"orderbook feature {f} should be NaN for historical data"
        assert np.isnan(fm[f]), f"orderbook feature {f} should be NaN for historical data"


def test_boundary_asymmetry_documented():
    # Known edge: runner accepts idx==199, meta_features requires idx>=200.
    # Live usage always has 201 bars (idx=200), so this never bites in production,
    # but we record it so a future refactor does not widen the gap.
    c, h, l, v = _series(n=205)
    ts = _stamps(205)
    fr = R.compute_meta_features(c, h, l, v, 199, timestamps=ts)
    fm = MF.compute_features_at_index(c, h, l, v, 199, timestamps=ts)
    assert fr is not None          # runner computes at 199
    assert fm is None              # meta_features returns None at 199


def test_train_path_matches_serve_path():
    # 3-way parity on TIME features: the TRAINING implementation
    # (engineer_features, vectorized) must derive hour/dow from the same real
    # timestamps as the serve implementations. This pair — train vs serve —
    # was the untested one (old tests covered only serve-vs-serve).
    # NOTE: remaining features (RSI warmup, consec_direction definition,
    # trend_slope windows) are covered by
    # test_known_train_serve_warmup_divergence_documented below — Phase-2 debt.
    c, h, l, v = _series(n=400, seed=11)
    ts = _stamps(400)
    idxs = [200, 250, 300, 399]
    fe = EF.compute_features_at_indices(c, h, l, v, idxs, timestamps=ts)
    for j, idx in enumerate(idxs):
        fm = MF.compute_features_at_index(c, h, l, v, idx, timestamps=ts)
        assert fm is not None
        for f in ('hour_sin', 'hour_cos', 'dow_sin', 'dow_cos'):
            a, b = fe[f][j], fm[f]
            assert np.isclose(a, b, equal_nan=True), f"train/serve TIME mismatch at {f} idx={idx}: {a} vs {b}"


def test_train_serve_fully_unified():
    # PHASE 2 LANDED 2026-09-27: training now calls the canonical single-bar
    # implementation per signal, so RSI warmup / consec_direction /
    # trend_slope definitions are IDENTICAL train-vs-serve. The frozen bundle
    # predates unification and is stale until the Phase-2 retrain lands —
    # tracked by test_model_artifact_predates_unification below.
    c, h, l, v = _series(n=400, seed=11)
    ts = _stamps(400)
    fe = EF.compute_features_at_indices(c, h, l, v, [200, 300], timestamps=ts)
    fm200 = MF.compute_features_at_index(c, h, l, v, 200, timestamps=ts)
    fm300 = MF.compute_features_at_index(c, h, l, v, 300, timestamps=ts)
    for f in MF.FEATURE_ORDER[:36]:
        assert np.isclose(fe[f][0], fm200[f], equal_nan=True), f"{f} @200"
        assert np.isclose(fe[f][1], fm300[f], equal_nan=True), f"{f} @300"


def test_time_features_vary_with_wall_clock():
    # Regression guard for the frozen-constants bug: time features must vary
    # across a 24h span. Positional (idx % 1440) encodings on a pinned live
    # idx collapsed hour_sin/hour_cos/dow_* to constants at serve time.
    c, h, l, v = _series(n=1600, seed=5)
    ts = _stamps(1600)
    hours = [MF.compute_features_at_index(c, h, l, v, i, timestamps=ts)['hour_sin'] for i in range(200, 1600, 60)]
    assert max(hours) - min(hours) > 1.0, f"hour_sin frozen: range {max(hours)-min(hours):.3f}"
    # 1600 bars ~= 26.7h > 24h: must cross a UTC-midnight boundary at least once.
    dows = {MF.compute_features_at_index(c, h, l, v, i, timestamps=ts)['dow_sin'] for i in range(200, 1600, 60)}
    assert len(dows) > 1, "dow_sin frozen across days"


def test_dow_epoch_anchor():
    # 1970-01-01T00:00Z was a Thursday -> dow Monday=0 must be 3.
    tf = MF.time_features_from_epoch(0 + 12 * 3600 * 1000)  # epoch noon, still Thursday
    import math
    assert math.isclose(tf['dow_sin'], np.sin(2 * np.pi * 3 / 7), rel_tol=1e-9)
    assert math.isclose(tf['dow_cos'], np.cos(2 * np.pi * 3 / 7), rel_tol=1e-9)
    # Noon UTC -> hour fraction 0.5
    assert math.isclose(tf['hour_sin'], np.sin(np.pi), abs_tol=1e-9)
    assert math.isclose(tf['hour_cos'], np.cos(np.pi), abs_tol=1e-9)


def test_timestamps_required():
    # Silent positional fallback is banned: all three implementations must
    # raise without timestamps.
    import pytest
    c, h, l, v = _series()
    with pytest.raises(ValueError):
        MF.compute_features_at_index(c, h, l, v, 200)
    with pytest.raises(ValueError):
        R.compute_meta_features(c, h, l, v, 200)
    with pytest.raises(ValueError):
        EF.compute_features_at_indices(c, h, l, v, [200])
