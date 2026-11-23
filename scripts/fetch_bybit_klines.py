#!/usr/bin/env python3
"""Fetch Bybit linear USDT perpetual 1m klines for training.

Uses the public V5 market endpoint, keeps CSV order ascending, and mirrors the
`models/kline_data/<SYMBOL>_1m.csv` format consumed by the training pipeline.
"""

import argparse
import csv
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

import requests

API_BASE = 'https://api.bybit.com'
DATA_DIR = Path(__file__).resolve().parent.parent / 'models' / 'kline_data'
LIMIT = 1000
INTERVAL_MS = 60_000


def fetch_klines(symbol, start_ms, end_ms):
    all_rows = []
    cursor = end_ms
    while cursor > start_ms:
        params = {
            'category': 'linear',
            'symbol': symbol,
            'interval': '1',
            'startTime': start_ms,
            'endTime': cursor,
            'limit': LIMIT,
        }
        for attempt in range(5):
            try:
                r = requests.get(f'{API_BASE}/v5/market/kline', params=params, timeout=20)
                r.raise_for_status()
                payload = r.json()
                if payload.get('retCode') == 0:
                    rows = (payload.get('result') or {}).get('list') or []
                    break
                if payload.get('retCode') in (10006,) and attempt < 4:
                    time.sleep(2 ** attempt)
                    continue
                raise RuntimeError(f'{payload.get("retCode")}: {payload.get("retMsg")}')
            except Exception:
                if attempt == 4:
                    return all_rows
                time.sleep(2 ** attempt)
        if not rows:
            break
        all_rows.extend(rows)
        # Bybit returns newest-first; paginate backward with the oldest returned row.
        oldest = min(int(row[0]) for row in rows)
        if oldest <= start_ms or oldest >= cursor:
            break
        cursor = oldest - 1
        time.sleep(0.05)
    unique = {}
    for row in all_rows:
        try:
            unique[int(row[0])] = row
        except (TypeError, ValueError, IndexError):
            pass
    return [unique[k] for k in sorted(unique)]


def save_klines(symbol, rows):
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    path = DATA_DIR / f'{symbol}_1m.csv'
    with path.open('w', newline='') as f:
        writer = csv.writer(f)
        writer.writerow(['open_time', 'open', 'high', 'low', 'close', 'volume', 'close_time'])
        for row in rows:
            start = int(row[0])
            writer.writerow([start, row[1], row[2], row[3], row[4], row[5], start + INTERVAL_MS - 1])
    return path


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument('--symbols', required=True)
    ap.add_argument('--months', type=int, default=6)
    args = ap.parse_args()
    symbols = [s.strip().upper() for s in args.symbols.split(',') if s.strip()]
    end_ms = int(time.time() * 1000)
    start_ms = int((datetime.now(timezone.utc) - timedelta(days=args.months * 30)).timestamp() * 1000)
    print(f'Fetching {args.months} months of Bybit 1m klines for {len(symbols)} symbols')
    for symbol in symbols:
        t0 = time.time()
        rows = fetch_klines(symbol, start_ms, end_ms)
        if not rows:
            print(f'  {symbol}: NO DATA')
            continue
        path = save_klines(symbol, rows)
        days = (int(rows[-1][0]) - int(rows[0][0])) / 86_400_000 if len(rows) > 1 else 0
        print(f'  {symbol}: {len(rows):,} bars ({days:.0f}d) -> {path.name} ({time.time()-t0:.1f}s)')


if __name__ == '__main__':
    main()

