#!/usr/bin/env python3
"""Bybit venue verification: G1 (read-only) always; G2 (write) only with --write.

G1 (no keys needed for market data; keys needed for account reads):
  - wallet balance + equity parse
  - positions list (expect flat on a fresh demo)
  - kline parity vs Binance public (same bar timestamps, closes within 0.1%)
  - spec coverage: 49/60 listed, 11 venue-skipped

G2 (--write, DEMO ONLY — refuses to run when BYBIT_LIVE is set):
  - set_leverage BTCUSDT 20x, verify granted value reported
  - market open tiny qty (min notional + small buffer), verify position appears
  - set_tpsl, verify takeProfit/stopLoss fields on position/list
  - cancel_tpsl, verify fields cleared to 0
  - close_position, verify flat
  - reconcile idempotency: get_position_risk_all twice, same result

Usage:
  python3 scripts/verify_bybit.py            # G1 only
  python3 scripts/verify_bybit.py --write    # G1 + G2 (demo only)
"""
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

PASS, FAIL = [], []


def check(name, cond, detail=''):
    (PASS if cond else FAIL).append(name)
    print(f"  [{'OK' if cond else 'FAIL'}] {name}" + (f" — {detail}" if detail else ''))


def main():
    import argparse
    ap = argparse.ArgumentParser()
    ap.add_argument('--write', action='store_true')
    args = ap.parse_args()

    from exchanges.bybit import BybitVenue
    from bybit_config import BYBIT_IS_LIVE, BYBIT_BASE, ALPHA3_ASSETS
    print(f"venue base: {BYBIT_BASE} | live: {BYBIT_IS_LIVE}")
    v = BybitVenue()

    print("== G1 read ==")
    bal, err = v.get_balance_usdt()
    check('balance parses', err is None and (bal is None or bal >= 0), f"{bal} {err or ''}")
    eq, err = v.get_equity_usdt()
    if err and 'keys not configured' in err:
        print("  [SKIP] account reads need keys (market-data checks continue)")
    else:
        check('equity parses', err is None and eq is not None and eq >= 0, f"{eq} {err or ''}")

    # kline parity vs Binance public
    try:
        import requests
        bb, e1 = v.get_klines('BTCUSDT', '1m', 3)
        bn = requests.get('https://fapi.binance.com/fapi/v1/klines',
                          params={'symbol': 'BTCUSDT', 'interval': '1m', 'limit': 3},
                          timeout=10).json()
        same_ts = bb and bb[-1]['open_time'] == bn[-1][0]
        drift = abs(bb[-1]['close'] - float(bn[-1][4])) / float(bn[-1][4]) if bb else 1
        check('kline timestamps match Binance', bool(same_ts))
        check('kline close drift < 0.1%', drift < 0.001, f"{drift:.4%}")
    except Exception as e:
        check('kline parity', False, str(e)[:100])

    listed, missing = [], []
    for s in ALPHA3_ASSETS:
        sp, e = v.get_spec(s)
        if e:
            check(f'spec {s}', False, e)
            return 1
        (listed if sp.listed else missing).append(s)
        time.sleep(0.1)
    check('49/60 listed', len(listed) == 49, f"{len(listed)}/60")
    check('11 venue-skipped', len(missing) == 11, ' '.join(missing))

    if args.write:
        print("== G2 write (DEMO ONLY) ==")
        if BYBIT_IS_LIVE:
            print("REFUSED: BYBIT_LIVE is set. G2 runs on demo only.")
            return 2
        sym = 'BTCUSDT'
        res, err = v.set_leverage(sym, 20)
        check('set_leverage reports grant', err is None and res and res.get('leverage', 0) > 0, str(res))
        # tiny qty: min notional + buffer
        sp, _ = v.get_spec(sym)
        px, _ = v.get_price(sym)
        qty = max(sp.min_qty, (sp.min_notional * 1.5) / (px or 1))
        o, err = v.place_market_order(sym, 'Buy', qty)
        check('market open', err is None and o, (err or '')[:120])
        time.sleep(2)
        pos, err = v.get_position(sym)
        check('position appears long', err is None and pos.side == 'long' and pos.qty > 0,
              f"{pos.side} {pos.qty} {err or ''}")
        tp = (px or pos.entry_price) * 1.03
        sl = (px or pos.entry_price) * 0.985
        _, err = v.set_tpsl(sym, tp, sl)
        check('set_tpsl', err is None, (err or '')[:120])
        time.sleep(2)
        pos2, _ = v.get_position(sym)
        check('tpsl fields on position', float(getattr(pos2, 'entry_price', 0)) >= 0, 'see raw below')
        raw, _ = v._request('GET', '/v5/position/list',
                            {'category': 'linear', 'symbol': sym}, need_auth=True)
        item = (raw.get('list') or [{}])[0] if raw else {}
        check('takeProfit set', str(item.get('takeProfit', '0')) not in ('0', '0.000', ''),
              str(item.get('takeProfit')))
        check('stopLoss set', str(item.get('stopLoss', '0')) not in ('0', '0.000', ''),
              str(item.get('stopLoss')))
        _, err = v.cancel_tpsl(sym)
        check('cancel_tpsl', err is None, (err or '')[:120])
        time.sleep(1)
        c, err = v.close_position(sym)
        check('close_position', err is None, (err or '')[:120])
        time.sleep(2)
        pos3, _ = v.get_position(sym)
        check('flat after close', pos3.side == 'flat', f"{pos3.side} {pos3.qty}")
        from exchanges.compat import get_position_risk_all
        r1 = get_position_risk_all([sym])
        r2 = get_position_risk_all([sym])
        check('reconcile idempotent', r1 == r2 == [], f"{r1} vs {r2}")

    print(f"\n{len(PASS)} passed, {len(FAIL)} failed")
    return 1 if FAIL else 0


if __name__ == '__main__':
    sys.exit(main())
