#!/usr/bin/env python3
"""Label-only grid over H x TP x SL at fixed K=60 (no features, no RF).

Answers: for each (H, TP, SL), what is the population TP-hit rate, timeout
rate, and does it clear the fee breakeven p_be=(SL+fee)/(TP+SL) at Bybit
0.055%/side? Only cells that clear proceed to model building (Phase 2 rule).

Uses multiprocessing per symbol. Output: models/label_grid_h_tpsl.json
"""
import sys, json, itertools
from pathlib import Path
from concurrent.futures import ProcessPoolExecutor
import numpy as np
import pandas as pd

sys.path.insert(0, str(Path(__file__).resolve().parent))
from generate_labels import compute_labels_vectorized

KLINE_DIR = Path(__file__).resolve().parent.parent / 'models' / 'kline_data'
OUT_FILE = Path(__file__).resolve().parent.parent / 'models' / 'label_grid_h_tpsl.json'

from meta_labeler_config import HOLDINGS

K_FIX = 60
H_GRID = [100, 200, 400]
TP_GRID = [0.03, 0.04, 0.05]
# SL is NEGATIVE by convention (generate_labels: sl_price = entry*(1+sl)).
SL_GRID = [-0.01, -0.015, -0.02]
FEE = 0.00055  # Bybit taker per side


def load_sym(sym):
    df = pd.read_csv(KLINE_DIR / f"{sym}_1m.csv").sort_values('open_time').reset_index(drop=True)
    return (sym, df['close'].values.astype(np.float64), df['high'].values.astype(np.float64),
            df['low'].values.astype(np.float64))


def label_one(args):
    sym, closes, highs, lows, K, H, tp, sl = args
    labels, bbars, dirs, entries = compute_labels_vectorized(closes, highs, lows, k=K, h=H, tp=tp, sl=sl)
    n_tp = int(np.nansum(labels == 1))
    n_sl = int(np.nansum(labels == 0))
    n_to = int(np.sum(np.isnan(labels)))
    return dict(tp=n_tp, sl=n_sl, timeout=n_to, n=len(labels))


def main():
    import time as _t
    print("Loading klines once...", flush=True)
    cache = {}
    for sym in HOLDINGS:
        s, c, h, l = load_sym(sym)
        cache[s] = (c, h, l)
    print(f"Loaded {len(cache)} symbols", flush=True)
    cfgs = list(itertools.product(H_GRID, TP_GRID, SL_GRID))
    print(f"Grid {len(cfgs)} configs at K={K_FIX}, fee={FEE}\n", flush=True)
    results = []
    for H, tp, sl in cfgs:
        t0 = _t.time()
        args = [(s, cache[s][0], cache[s][1], cache[s][2], K_FIX, H, tp, sl) for s in HOLDINGS]
        with ProcessPoolExecutor(max_workers=4) as ex:
            per = list(ex.map(label_one, args))
        n = sum(p['n'] for p in per)
        ntp = sum(p['tp'] for p in per)
        nsl = sum(p['sl'] for p in per)
        nto = sum(p['timeout'] for p in per)
        lab = ntp + nsl
        wr = ntp / lab if lab else 0
        tor = nto / n if n else 0
        be = (abs(sl) + FEE) / (tp + abs(sl))
        r = dict(H=H, TP=tp, SL=sl, n_total=n, n_tp=ntp, n_sl=nsl,
                 n_timeout=nto, wr=round(wr, 4), timeout_pct=round(100 * tor, 2),
                 breakeven=round(be, 4), margin=round(wr - be, 4),
                 clears=bool(wr > be))
        results.append(r)
        print(f"H={H:3d} TP={tp:.2f} SL={sl:.3f}: WR={wr:.3f} vs be={be:.3f} "
              f"({'CLEARS' if wr > be else 'below':6s}) TO={100*tor:.1f}% n={lab:,} [{_t.time()-t0:.0f}s]",
              flush=True)
    json.dump({'config': {'K': K_FIX, 'H_GRID': H_GRID, 'TP_GRID': TP_GRID,
                          'SL_GRID': SL_GRID, 'FEE': FEE},
               'results': results}, open(OUT_FILE, 'w'), indent=1)
    print(f"Saved: {OUT_FILE}", flush=True)


if __name__ == '__main__':
    main()
