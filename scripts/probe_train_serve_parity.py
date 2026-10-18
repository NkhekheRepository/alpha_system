#!/usr/bin/env python3
"""Train/serve feature parity probe (2026-10-12).

Answers: why does live model output cap at 0.577 when the sweep implies a
usable tail above 0.65? Compares per-feature distributions of LIVE features
(as the runner computes them) against TRAINING features (labeled_features.csv)
on the SAME symbols, and counts how many live values fall outside the training
observed range (a hard signal of a shifted feature).
"""
import sys, json
from pathlib import Path
import numpy as np
import pandas as pd

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
from scripts.meta_features import FEATURE_ORDER  # noqa: E402
import alpha3_dry_runner as R  # noqa: E402

MODEL_FEATURES = list(FEATURE_ORDER[:36])
FEAT_CSV = ROOT / 'models' / 'labeled_features.csv'
STATE = ROOT / 'dry_data' / 'alpha3_state.json'
SAMPLE_ROWS = 400_000


def live_features(sample_syms):
    st = json.load(open(STATE))
    ph_all = st.get('price_history', {})
    out = {}
    for s in sample_syms:
        ph = ph_all.get(s, [])
        if len(ph) < 200:
            continue
        idx = len(ph) - 1
        c = np.array([b['close'] for b in ph])
        h = np.array([b['high'] for b in ph])
        l = np.array([b['low'] for b in ph])
        v = np.array([b['volume'] for b in ph])
        ots = np.array([b.get('open_time', int(b['close_time']) - 59999) for b in ph])
        f = R.compute_meta_features(c, h, l, v, idx, None, timestamps=ots)
        if f is None:
            continue
        out[s] = {k: float(f[k]) for k in MODEL_FEATURES}
    return out


def training_features(syms):
    cols = ['symbol'] + MODEL_FEATURES
    keep = []
    for chunk in pd.read_csv(FEAT_CSV, usecols=cols, chunksize=200_000):
        sub = chunk[chunk['symbol'].isin(syms)]
        if not sub.empty:
            keep.append(sub)
        if sum(len(k) for k in keep) >= SAMPLE_ROWS:
            break
    return pd.concat(keep, ignore_index=True) if keep else pd.DataFrame()


def main():
    st = json.load(open(STATE))
    ph = st.get('price_history', {})
    syms = sorted(ph.keys())
    print(f"live symbols: {len(syms)} | training sample target: {SAMPLE_ROWS:,} rows")

    live = live_features(syms)
    print(f"live feature rows computed: {len(live)}")
    if not live:
        print("FAIL: no live features")
        return 1

    tr = training_features(syms)
    print(f"training rows sampled: {len(tr):,} | symbols: {tr['symbol'].nunique()}")
    if tr.empty:
        print("FAIL: no training rows")
        return 1

    lf = pd.DataFrame(live).T  # index=symbol, cols=features
    print()
    print("per-feature: live mean/std vs training mean/std, and live-outside-train-range count")
    print('%-20s %10s %10s | %10s %10s | %8s' % ('feature', 'live_mu', 'live_sd', 'tr_mu', 'tr_sd', 'outside'))
    flagged = []
    for f in MODEL_FEATURES:
        lv = lf[f].values.astype(float)
        tv = tr[f].dropna().values.astype(float)
        if len(tv) == 0:
            continue
        tmu, tsd = float(np.mean(tv)), float(np.std(tv))
        lmu, lsd = float(np.mean(lv)), float(np.std(lv))
        tmin, tmax = float(np.min(tv)), float(np.max(tv))
        outside = int(np.sum((lv < tmin) | (lv > tmax)))
        z = abs(lmu - tmu) / tsd if tsd > 0 else (0.0 if abs(lmu - tmu) < 1e-12 else 999.0)
        mark = ''
        if outside > 0:
            mark = '  <== OUTSIDE'
            flagged.append((f, outside, z))
        print('%-20s %10.4f %10.4f | %10.4f %10.4f | %3d/%-3d%s' % (
            f, lmu, lsd, tmu, tsd, outside, len(lv), mark))

    print()
    if flagged:
        print("=== FLAGGED (live values outside training observed range) ===")
        for f, n, z in sorted(flagged, key=lambda x: -x[1]):
            print(f"  {f:20} outside={n:3d}  |live_mu-train_mu|/train_sd = {z:.2f}")
    else:
        print("=== NO live values fall outside the training range ===")
        print("(feature-level distributions look compatible; ceiling cause is elsewhere)")

    # time-feature sanity: do live hours span a full day like training?
    print()
    print("=== time feature spans (live vs training) ===")
    for f in ('hour_sin', 'hour_cos', 'dow_sin', 'dow_cos'):
        tv = tr[f].dropna().values.astype(float)
        lv = lf[f].values.astype(float)
        print(f"  {f:9} live[{lv.min():+.3f},{lv.max():+.3f}] train[{tv.min():+.3f},{tv.max():+.3f}]")
    return 0


if __name__ == '__main__':
    sys.exit(main())
