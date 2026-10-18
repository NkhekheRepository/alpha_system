#!/usr/bin/env python3
"""Compute features at each LABELED signal point for meta-labeler training.

All features use only data up to and including the signal bar (no look-ahead).
Output: models/labeled_features.csv

Usage:
    python3 scripts/engineer_features.py
"""

import sys
from pathlib import Path

import numpy as np
import pandas as pd

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
try:
    from meta_labeler_config import K, H, TP_PCT, SL_PCT, FEE_RATE, HOLDINGS
except ModuleNotFoundError:  # imported as scripts.engineer_features (package mode)
    from scripts.meta_labeler_config import K, H, TP_PCT, SL_PCT, FEE_RATE, HOLDINGS
sys.path.insert(0, str(Path(__file__).resolve().parent))
try:
    from meta_features import compute_orderbook_features_at_index, compute_features_at_index, FEATURE_ORDER
except ModuleNotFoundError:  # package mode
    from scripts.meta_features import compute_orderbook_features_at_index, compute_features_at_index, FEATURE_ORDER

KLINE_DIR = Path(__file__).resolve().parent.parent / 'models' / 'kline_data'
LABEL_FILE = Path(__file__).resolve().parent.parent / 'models' / 'labeled_signals.csv'
OUT_FILE = Path(__file__).resolve().parent.parent / 'models' / 'labeled_features.csv'


def _rolling_mean(x, w):
    """Vectorized rolling mean with NaN for insufficient data."""
    out = np.full(len(x), np.nan)
    cs = np.cumsum(np.insert(x, 0, 0))
    out[w-1:] = (cs[w:] - cs[:-w]) / w
    return out


def _rolling_std(x, w):
    """Vectorized rolling std via cumulative sums."""
    out = np.full(len(x), np.nan)
    cs = np.cumsum(x)
    cs2 = np.cumsum(x**2)
    for i in range(w-1, len(x)):
        s = cs[i] - (cs[i-w] if i >= w else 0)
        s2 = cs2[i] - (cs2[i-w] if i >= w else 0)
        mean = s / w
        var = s2 / w - mean**2
        out[i] = np.sqrt(max(var, 0))
    return out


def _ema(x, span):
    """Exponential moving average (manual recursion, seeded at x[0]).

    MUST match the live inference EMA (alpha3_dry_runner._ema and
    meta_features._ema) exactly — the meta-labeler is only valid if the feature
    the live runner feeds at inference is the same function the model was
    trained on. Previously this used pandas ewm(adjust=True, min_periods=span),
    which differs in interior values; unified to the recursive form so the
    train/serve _ema is one formula everywhere.
    """
    alpha = 2 / (span + 1)
    ema = np.full(len(x), np.nan)
    ema[0] = x[0]
    for i in range(1, len(x)):
        ema[i] = alpha * x[i] + (1 - alpha) * ema[i-1]
    return ema


def compute_features_at_indices(closes, highs, lows, volumes, indices, ob_history=None, timestamps=None):
    """Serve-identical features at specific bar indices (optimized-exact).

    UNIFIED 2026-09-27 (Phase 2): values are BIT-identical to the canonical
    single-bar implementation (meta_features.compute_features_at_index) —
    pinned by test_train_serve_fully_unified — but computed via series-level
    precomputes + per-signal EMA/consec/time tails instead of one full
    200-bar slice per signal (~10x faster; 3.7M-signal regen feasible).

    Exactness notes (each verified by the parity test):
    - Rolling means use the same cumsum identity as _rolling_mean; a 200-slice
      mean equals the full-series mean over the same bars by construction.
    - Rolling std uses sliding_window_view + np.std (same kernel as per-slice
      np.std, ddof=0).
    - ATR's slice TR[0]=0 vs full-series TR never enters the trailing-14
      window (window covers slice positions 186..199), so cumsum rolling is exact.
    - trend_slope replicates the canonical off-by-one VERBATIM:
      (ma50[idx-1] - ma50[idx-20]) / ma50[idx-20].
    - MACD EMAs use scipy lfilter with seeding identical to _ema (ema[0]=x[0]).
    - Indices with <200 bars of history yield NaN rows (dropped downstream by
      dropna; serve can never score them either).
    """
    if timestamps is None:
        raise ValueError("compute_features_at_indices requires timestamps (bar open epoch ms); positional time features are meaningless")
    closes = np.asarray(closes, dtype=np.float64)
    highs = np.asarray(highs, dtype=np.float64)
    lows = np.asarray(lows, dtype=np.float64)
    volumes = np.asarray(volumes, dtype=np.float64)
    n = len(closes)
    idx_arr = np.asarray(indices, dtype=int)
    ts_all = np.asarray(timestamps, dtype=np.float64)
    if len(ts_all) != n:
        raise ValueError("timestamps length must match series length")
    from scipy.signal import lfilter

    # --- series precomputes (all O(n)) ---
    cs = np.cumsum(np.insert(closes, 0, 0.0))
    vs = np.cumsum(np.insert(volumes, 0, 0.0))

    def _rmean(w):
        out = np.full(n, np.nan)
        out[w - 1:] = (cs[w:] - cs[:-w]) / w
        return out

    ma20 = _rmean(20)
    ma50 = _rmean(50)
    ma100 = _rmean(100)
    ma200 = _rmean(200)
    volma10 = np.full(n, np.nan)
    volma10[9:] = (vs[10:] - vs[:-10]) / 10
    volma20 = np.full(n, np.nan)
    volma20[19:] = (vs[20:] - vs[:-20]) / 20
    volma50 = np.full(n, np.nan)
    volma50[49:] = (vs[50:] - vs[:-50]) / 50

    from numpy.lib.stride_tricks import sliding_window_view
    std10 = np.full(n, np.nan)
    std10[9:] = np.std(sliding_window_view(closes, 10), axis=1)
    std20 = np.full(n, np.nan)
    std20[19:] = np.std(sliding_window_view(closes, 20), axis=1)
    std50 = np.full(n, np.nan)
    std50[49:] = np.std(sliding_window_view(closes, 50), axis=1)

    tr = np.zeros(n)
    tr[1:] = np.maximum(highs[1:] - lows[1:],
                        np.maximum(np.abs(highs[1:] - closes[:-1]),
                                   np.abs(lows[1:] - closes[:-1])))
    tcs = np.cumsum(np.insert(tr, 0, 0.0))
    atr14 = np.full(n, np.nan)
    atr14[13:] = (tcs[14:] - tcs[:-14]) / 14

    up = (highs[1:] > highs[:-1]).astype(float)
    dn = (lows[1:] < lows[:-1]).astype(float)
    cu = np.cumsum(np.insert(up, 0, 0.0))
    cd = np.cumsum(np.insert(dn, 0, 0.0))
    hh5 = np.full(n, np.nan)
    ll5 = np.full(n, np.nan)
    hh5[5:] = cu[5:] - cu[:-5]
    ll5[5:] = cd[5:] - cd[:-5]
    if n > 4:
        hh5[4] = cu[4]  # == count over bars 0..4 (cu[0] == 0)
        ll5[4] = cd[4]

    hl = highs - lows
    ts_s = ts_all / 1000.0
    frac = (ts_s % 86400.0) / 86400.0
    dow_mon0 = ((ts_s // 86400).astype(int) + 3) % 7
    hour_sin = np.sin(2 * np.pi * frac)
    hour_cos = np.cos(2 * np.pi * frac)
    dow_sin = np.sin(2 * np.pi * dow_mon0 / 7)
    dow_cos = np.cos(2 * np.pi * dow_mon0 / 7)

    keys = list(FEATURE_ORDER[:36])
    cols = {f: np.full(len(idx_arr), np.nan) for f in keys}
    for j, idx in enumerate(idx_arr):
        idx = int(idx)
        if idx < 200 or idx >= n:
            continue
        c0 = closes[idx]
        # --- momentum / streaks / accel (elementwise) ---
        cols['ret_5'][j] = (c0 - closes[idx - 5]) / closes[idx - 5]
        cols['ret_10'][j] = (c0 - closes[idx - 10]) / closes[idx - 10]
        cols['ret_20'][j] = (c0 - closes[idx - 20]) / closes[idx - 20]
        cols['ret_50'][j] = (c0 - closes[idx - 50]) / closes[idx - 50]
        cols['hh_streak_5'][j] = hh5[idx]
        cols['ll_streak_5'][j] = ll5[idx]
        cols['momentum_accel'][j] = ((c0 - closes[idx - 5]) - (closes[idx - 5] - closes[idx - 10])) / c0
        # --- RSI (tiny-slice EMA, as canonical) ---
        for period in (7, 14):
            deltas = np.diff(closes[idx - period:idx + 1])
            gains = np.where(deltas > 0, deltas, 0.0)
            losses = np.where(deltas < 0, -deltas, 0.0)
            ag = _ema(gains, period)[-1]
            al = _ema(losses, period)[-1]
            rs = ag / (al + 1e-10)
            cols[f'rsi_{period}'][j] = 100 - (100 / (1 + rs))
        # --- MACD (lfilter on the 200-slice, seeded as _ema) ---
        sl = slice(idx - 199, idx + 1)
        cc = closes[sl]
        e12 = lfilter([2 / 13], [1, -(1 - 2 / 13)], cc, zi=[cc[0] * (1 - 2 / 13)])[0]
        e26 = lfilter([2 / 27], [1, -(1 - 2 / 27)], cc, zi=[cc[0] * (1 - 2 / 27)])[0]
        ml = e12 - e26
        sg = lfilter([2 / 10], [1, -(1 - 2 / 10)], ml, zi=[ml[0] * (1 - 2 / 10)])[0]
        cols['macd'][j] = ml[-1] / c0
        cols['macd_signal'][j] = sg[-1] / c0
        cols['macd_hist'][j] = (ml[-1] - sg[-1]) / c0
        # --- volatility / bands / volume / regime (precomputed lookups) ---
        cols['vol_10'][j] = std10[idx] / c0
        cols['vol_20'][j] = std20[idx] / c0
        cols['vol_50'][j] = std50[idx] / c0
        cols['atr_14'][j] = atr14[idx] / c0
        m20, s20 = ma20[idx], std20[idx]
        if s20 > 0 and m20 > 0:
            up_, lo_ = m20 + 2 * s20, m20 - 2 * s20
            cols['bb_pos'][j] = (c0 - lo_) / (up_ - lo_)
            cols['bb_width'][j] = (up_ - lo_) / m20
        else:
            cols['bb_pos'][j] = 0.5
            cols['bb_width'][j] = 0
        hl0 = hl[idx]
        cols['range_ratio'][j] = hl0 / c0 if c0 > 0 else 0
        cols['close_position'][j] = (c0 - lows[idx]) / hl0 if hl0 > 0 else 0.5
        cols['vol_ratio_10'][j] = volumes[idx] / volma10[idx] if volma10[idx] > 0 else 1
        cols['vol_ratio_20'][j] = volumes[idx] / volma20[idx] if volma20[idx] > 0 else 1
        cols['vol_ratio_50'][j] = volumes[idx] / volma50[idx] if volma50[idx] > 0 else 1
        cols['vol_spike'][j] = volumes[idx] / volma50[idx] if volma50[idx] > 0 else 1
        for w, mv in ((20, ma20), (50, ma50), (100, ma100), (200, ma200)):
            m = mv[idx]
            cols[f'price_vs_ma{w}'][j] = (c0 - m) / m if m > 0 else 0
        m2, m5, m1 = ma20[idx], ma50[idx], ma100[idx]
        cols['ma50_ma20_cross'][j] = (m2 - m5) / m5 if m5 > 0 else 0
        cols['ma100_ma50_cross'][j] = (m5 - m1) / m1 if m1 > 0 else 0
        # trend_slope replicates the canonical off-by-one VERBATIM:
        # (ma50[idx-1] - ma50[idx-20]) / ma50[idx-20]
        tb = ma50[idx - 20]
        cols['trend_slope'][j] = (ma50[idx - 1] - tb) / tb if tb > 0 else 0
        # --- consec_direction (capped run, as canonical) ---
        sign = np.sign(c0 - closes[idx - 1])
        consec = 0
        for k in range(idx, max(idx - 20, 0), -1):
            if k > 0 and np.sign(closes[k] - closes[k - 1]) == sign:
                consec += 1
            else:
                break
        cols['consec_direction'][j] = consec * sign
        # --- time (precomputed) ---
        cols['hour_sin'][j] = hour_sin[idx]
        cols['hour_cos'][j] = hour_cos[idx]
        cols['dow_sin'][j] = dow_sin[idx]
        cols['dow_cos'][j] = dow_cos[idx]
    return cols


def main():
    import gc
    labels_df = pd.read_csv(LABEL_FILE)
    print(f"Loaded {len(labels_df):,} total signals")

    # Filter to ONLY labeled signals (non-NaN labels)
    labeled = labels_df.dropna(subset=['label']).copy()
    missing = [sym for sym in HOLDINGS if not (KLINE_DIR / f"{sym}_1m.csv").exists()]
    if missing:
        raise FileNotFoundError(f"missing kline data for configured assets: {', '.join(missing)}")
    print(f"  Labeled (TP/SL): {len(labeled):,} ({100*len(labeled)/len(labels_df):.1f}%)")

    # Incremental disk-backed write to avoid OOM on 54-asset surface (3.3M rows).
    # Previously all_klines + all_dfs held ~2GB in RAM -> OOM on 3.2G box at 54 assets.
    # Now: load one symbol at a time, dropna per-symbol, stream to temp file, concat via disk.
    # Per-symbol dropna == global dropna (row-wise).
    tmp_path = OUT_FILE.with_suffix('.tmp.csv')
    if OUT_FILE.exists():
        OUT_FILE.unlink()
    first_write = not tmp_path.exists()
    existing_symbols = set()
    if not first_write:
        for chunk in pd.read_csv(tmp_path, usecols=['symbol'], chunksize=500_000):
            existing_symbols.update(chunk['symbol'].dropna().unique())
        print(f"Resuming temporary features with {len(existing_symbols)} symbols")
    n_written = 0
    total_before = 0
    total_after = 0
    feat_cols_ref = None

    for sym in HOLDINGS:
        if sym in existing_symbols:
            continue
        csv_path = KLINE_DIR / f"{sym}_1m.csv"
        if not csv_path.exists():
            continue
        # Load klines for this symbol only (free after use)
        df_k = pd.read_csv(csv_path).sort_values('open_time').reset_index(drop=True)
        k = {
            'closes': df_k['close'].values.astype(np.float64),
            'highs': df_k['high'].values.astype(np.float64),
            'lows': df_k['low'].values.astype(np.float64),
            'volumes': df_k['volume'].values.astype(np.float64),
            'open_times': df_k['open_time'].values.astype(np.int64),
        }
        del df_k
        sym_labels = labeled[labeled['symbol'] == sym].copy()
        if len(sym_labels) == 0:
            del k; gc.collect(); continue
        time_idxs = sym_labels['time_idx'].values.astype(int)
        print(f"  {sym}: computing {len(time_idxs):,} features...", end='', flush=True)

        feat = compute_features_at_indices(k['closes'], k['highs'], k['lows'], k['volumes'], time_idxs, ob_history=None, timestamps=k['open_times'])
        open_times = k['open_times'][time_idxs]
        del k; gc.collect()

        feat_names = list(feat.keys())
        if feat_cols_ref is None:
            feat_cols_ref = feat_names
        feat_matrix = np.column_stack([feat[f] for f in feat_names])
        del feat
        feat_df = pd.DataFrame(feat_matrix, columns=feat_names)
        del feat_matrix

        combined = pd.concat([sym_labels.reset_index(drop=True), feat_df], axis=1)
        combined['open_time'] = open_times  # bar open epoch-ms, for timestamp-based purge (NEVER a model feature)
        del feat_df
        before = len(combined)
        combined = combined.dropna()
        after = len(combined)
        total_before += before
        total_after += after
        coverage = (after / before * 100) if before else 0
        # Also report raw feature coverage pre-dropna for parity with old log
        print(f" {len(feat_names)} features, {coverage:.0f}% kept ({after:,}/{before:,})")

        # Stream to temp file
        combined.to_csv(tmp_path, mode='w' if first_write else 'a', header=first_write, index=False)
        first_write = False
        n_written += after
        del combined, sym_labels
        gc.collect()

    if n_written == 0:
        print("No features written — check HOLDINGS / kline_data")
        return

    # Atomic move tmp -> final
    tmp_path.rename(OUT_FILE)
    print(f"\nDropped {total_before - total_after:,} rows with NaN features ({total_after:,} remaining)")
    print(f"Saved: {OUT_FILE}")
    # Re-read header only for feature column report (cheap)
    result_head = pd.read_csv(OUT_FILE, nrows=5)
    feat_cols = [c for c in result_head.columns if c not in ['time_idx','symbol','direction','entry_price','label','barrier_bar']]
    print(f"Feature columns ({len(feat_cols)}): {feat_cols}")
    # For WR stats, need to count labels without loading full file into RAM twice — stream in chunks
    n_tp = n_sl = 0
    for chunk in pd.read_csv(OUT_FILE, usecols=['label'], chunksize=500000):
        n_tp += int((chunk['label'] == 1).sum())
        n_sl += int((chunk['label'] == 0).sum())
    print(f"Labeled: {n_tp} TP / {n_sl} SL (WR {100*n_tp/(n_tp+n_sl):.1f}%)")


if __name__ == '__main__':
    main()