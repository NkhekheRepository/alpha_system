#!/usr/bin/env python3
"""Generate sampled training features from per-symbol labeled parts.

Writes models/labeled_features.csv with the same 36 features as live/training.
"""
import os
import sys
import numpy as np
import pandas as pd
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from meta_labeler_config import K, HOLDINGS
sys.path.insert(0, str(Path(__file__).resolve().parent))
from engineer_features import compute_features_at_indices, KLINE_DIR

PARTS = Path(__file__).resolve().parent.parent / 'models' / 'labeled_parts'
OUT = Path(__file__).resolve().parent.parent / 'models' / 'labeled_features.csv'
SAMPLE = int(os.environ.get('SAMPLE_PER_SYMBOL', 1000))


def main():
    done = set()
    if OUT.exists():
        for chunk in pd.read_csv(OUT, usecols=['symbol'], chunksize=200000):
            done.update(chunk['symbol'].dropna().unique())
        print(f'Resuming; {len(done)} symbols already in feature file', flush=True)
    for sym in HOLDINGS:
        if sym in done:
            continue
        part = PARTS / f'{sym}.csv'
        if not part.exists():
            print(f'{sym}: no part, skip', flush=True)
            continue
        lab = pd.read_csv(part)
        lab = lab.dropna(subset=['label']).copy()
        if lab.empty:
            continue
        kl = pd.read_csv(KLINE_DIR / f'{sym}_1m.csv').sort_values('open_time').reset_index(drop=True)
        closes = kl['close'].values.astype(np.float64)
        highs = kl['high'].values.astype(np.float64)
        lows = kl['low'].values.astype(np.float64)
        vols = kl['volume'].values.astype(np.float64)
        ts = kl['open_time'].values.astype(np.int64)
        n = len(lab)
        idx = np.unique(np.linspace(200, max(200, n - 1), min(SAMPLE, n)).astype(int))
        idx = np.sort(idx)
        feat = compute_features_at_indices(closes, highs, lows, vols, idx, timestamps=ts)
        feat_df = pd.DataFrame({f: feat[f] for f in feat}, index=idx).sort_index()
        sel = lab.loc[lab['time_idx'].astype(int).isin(idx)].copy()
        sel = sel.sort_values('time_idx').reset_index(drop=True)
        if sel.empty:
            continue
        feat_rows = feat_df.loc[sel['time_idx'].astype(int).values].reset_index(drop=True)
        out = pd.concat([sel[['time_idx','symbol','direction','entry_price','label','barrier_bar']], feat_rows], axis=1)
        out['open_time'] = ts[out['time_idx'].astype(int).values]
        out = out.dropna()
        out.to_csv(OUT, index=False, mode='a' if OUT.exists() else 'w', header=not OUT.exists())
        print(f'{sym}: {len(out)} rows', flush=True)
    print('done', flush=True)

if __name__ == '__main__':
    main()
