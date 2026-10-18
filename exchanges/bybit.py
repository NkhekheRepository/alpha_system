"""Bybit V5 venue adapter (linear USDT perps, Unified account, one-way mode).

Auth: HMAC-SHA256(secret, timestamp + api_key + recv_window + payload)
  GET  -> payload = sorted, url-encoded query string (sent byte-identical)
  POST -> payload = compact JSON body (sent byte-identical)
Headers: X-BAPI-API-KEY / X-BAPI-SIGN / X-BAPI-TIMESTAMP / X-BAPI-RECV-WINDOW

Verified wire facts (public endpoints, 2026-10-11):
  - klines return NEWEST-FIRST and must be reversed to ascending
  - kline row: [start_ms, open, high, low, close, volume, turnover]
  - instruments-info exposes leverageFilter.maxLeverage + lotSizeFilter
    (minOrderQty/maxOrderQty/qtyStep/minNotionalValue) + priceFilter.tickSize
"""
import hashlib
import hmac
import json
import os
import time
from decimal import Decimal, ROUND_DOWN
from pathlib import Path
from typing import Dict, List, Optional, Tuple
from urllib.parse import urlencode

import requests

from .base import KlineBar, Position, SymbolSpec, Venue

try:
    from rate_limiter import SharedRateLimiter
except Exception:  # pragma: no cover - standalone use
    SharedRateLimiter = None

try:
    from bybit_config import (
        BYBIT_API_KEY, BYBIT_API_SECRET, BYBIT_BASE, BYBIT_RECV_WINDOW,
        BYBIT_CATEGORY, BYBIT_ACCOUNT_TYPE, BYBIT_POSITION_IDX, BYBIT_IS_LIVE,
    )
except Exception:  # pragma: no cover - config import failure surfaces at call time
    BYBIT_API_KEY = BYBIT_API_SECRET = ''
    BYBIT_BASE = 'https://api-demo.bybit.com'
    BYBIT_RECV_WINDOW = '5000'
    BYBIT_CATEGORY = 'linear'
    BYBIT_ACCOUNT_TYPE = 'UNIFIED'
    BYBIT_POSITION_IDX = 0
    BYBIT_IS_LIVE = False

INTERVAL_MAP = {'1m': '1', '3m': '3', '5m': '5', '15m': '15', '30m': '30',
                '1h': '60', '2h': '120', '4h': '240', '1d': 'D'}
INTERVAL_MS = {'1': 60_000, '3': 180_000, '5m': 300_000, '5': 300_000,
               '15': 900_000, '30': 1_800_000, '60': 3_600_000,
               '120': 7_200_000, '240': 14_400_000, 'D': 86_400_000}

RATE_LIMIT_CODES = {10006}  # in-band "too many visits" — retry with backoff


def _sign(secret: str, timestamp_ms: str, api_key: str, recv_window: str, payload: str) -> str:
    return hmac.new(secret.encode(), (timestamp_ms + api_key + recv_window + payload).encode(), hashlib.sha256).hexdigest()


def _auth_headers(api_key: str, signature: str, timestamp_ms: str, recv_window: str) -> dict:
    return {
        'X-BAPI-API-KEY': api_key,
        'X-BAPI-SIGN': signature,
        'X-BAPI-TIMESTAMP': timestamp_ms,
        'X-BAPI-RECV-WINDOW': recv_window,
        'Content-Type': 'application/json',
    }


class BybitVenue(Venue):
    name = 'bybit'

    def __init__(self, api_key: str = None, api_secret: str = None, base: str = '',
                 recv_window: str = '', budget_per_min: float = 500.0):
        # None = fall back to env/config; explicit '' = deliberately keyless
        # (lets tests assert unauthenticated behaviour even with keys in .env).
        self.api_key = BYBIT_API_KEY if api_key is None else api_key
        self.api_secret = BYBIT_API_SECRET if api_secret is None else api_secret
        self.base = (base or BYBIT_BASE).rstrip('/')
        self.recv_window = recv_window or BYBIT_RECV_WINDOW
        self._specs: Dict[str, SymbolSpec] = {}
        state_path = os.environ.get('BYBIT_RATE_LIMIT_STATE', '/tmp/alpha_system_bybit_rate_limit.json')
        self._limiter = SharedRateLimiter(state_path, capacity=float(
            os.environ.get('BYBIT_RATE_LIMIT_BUDGET_PER_MINUTE', budget_per_min))) if SharedRateLimiter else None

    # -- transport ------------------------------------------------------
    def _authed(self) -> bool:
        return bool(self.api_key and self.api_secret)

    def _request(self, method: str, path: str, params: Optional[dict] = None,
                 need_auth: bool = False, weight: int = 1, timeout: int = 10,
                 max_retries: int = 2) -> Tuple[Optional[dict], Optional[str]]:
        method = method.upper()
        params = dict(params or {})
        last_err = None
        for attempt in range(max_retries + 1):
            try:
                if self._limiter:
                    self._limiter.acquire(weight=weight, timeout=max(timeout, 30))
                if need_auth:
                    if not self._authed():
                        return None, 'Bybit keys not configured'
                    ts = str(int(time.time() * 1000))
                    if method == 'GET':
                        qs = urlencode(sorted(params.items()))
                        sig = _sign(self.api_secret, ts, self.api_key, self.recv_window, qs)
                        url = f"{self.base}{path}?{qs}" if qs else f"{self.base}{path}"
                        r = requests.request(method, url, headers=_auth_headers(
                            self.api_key, sig, ts, self.recv_window), timeout=timeout)
                    else:
                        body = json.dumps(params, separators=(',', ':'), sort_keys=True)
                        sig = _sign(self.api_secret, ts, self.api_key, self.recv_window, body)
                        r = requests.request(method, f"{self.base}{path}", data=body, headers=_auth_headers(
                            self.api_key, sig, ts, self.recv_window), timeout=timeout)
                else:
                    if method == 'GET':
                        r = requests.request(method, f"{self.base}{path}", params=params, timeout=timeout)
                    else:
                        r = requests.request(method, f"{self.base}{path}", json=params, timeout=timeout)
                try:
                    j = r.json()
                except Exception:
                    return None, f"HTTP {r.status_code}: non-JSON response"
                if isinstance(j, dict) and 'retCode' in j:
                    code = j.get('retCode')
                    if code == 0:
                        return j.get('result', {}), None
                    msg = f"{code}: {j.get('retMsg', '')}"
                    if code in RATE_LIMIT_CODES and attempt < max_retries:
                        time.sleep(2.0 ** attempt)
                        last_err = msg
                        continue
                    return None, msg
                if r.status_code == 200:
                    return j, None
                if r.status_code in (429,) and attempt < max_retries:
                    time.sleep(2.0 ** attempt)
                    last_err = f"HTTP {r.status_code}"
                    continue
                return None, f"HTTP {r.status_code}: {str(j)[:200]}"
            except Exception as e:  # network/timeout/limiter errors: retry
                last_err = f"{type(e).__name__}: {e}"
                if attempt < max_retries:
                    time.sleep(1.0)
                    continue
                return None, last_err
        return None, last_err or 'request failed'

    # -- market data ----------------------------------------------------
    def get_klines(self, symbol: str, interval: str = '1m', limit: int = 201) -> Tuple[Optional[List[dict]], Optional[str]]:
        iv = INTERVAL_MAP.get(interval, interval)
        ms = INTERVAL_MS.get(iv, 60_000)
        res, err = self._request('GET', '/v5/market/kline', {
            'category': BYBIT_CATEGORY, 'symbol': symbol,
            'interval': iv, 'limit': max(1, min(1000, limit))}, need_auth=False, weight=2)
        if err:
            return None, err
        rows = (res or {}).get('list', [])
        bars = []
        for k in reversed(rows):  # Bybit returns newest-first; we store ascending
            try:
                start = int(k[0])
                bars.append({
                    'open_time': start,
                    'open': float(k[1]), 'high': float(k[2]),
                    'low': float(k[3]), 'close': float(k[4]),
                    'volume': float(k[5]),
                    'close_time': start + ms - 1,
                })
            except (IndexError, TypeError, ValueError):
                continue
        return bars, None

    def get_price(self, symbol: str) -> Tuple[Optional[float], Optional[str]]:
        res, err = self._request('GET', '/v5/market/tickers', {
            'category': BYBIT_CATEGORY, 'symbol': symbol}, need_auth=False, weight=1)
        if err:
            return None, err
        try:
            return float((res.get('list') or [{}])[0].get('lastPrice', 0) or 0), None
        except (TypeError, ValueError):
            return None, 'ticker parse error'

    def get_spec(self, symbol: str) -> Tuple[Optional[SymbolSpec], Optional[str]]:
        if symbol in self._specs:
            return self._specs[symbol], None
        res, err = self._request('GET', '/v5/market/instruments-info', {
            'category': BYBIT_CATEGORY, 'symbol': symbol}, need_auth=False, weight=2)
        if err:
            # Bybit errors (10001 'symbol invalid') on unknown symbols instead
            # of returning an empty list — that means unlisted, not fatal.
            if 'symbol' in err.lower():
                spec = SymbolSpec(symbol=symbol, listed=False)
                self._specs[symbol] = spec
                return spec, None
            return None, err
        items = (res or {}).get('list', [])
        if not items:
            spec = SymbolSpec(symbol=symbol, listed=False)
            self._specs[symbol] = spec
            return spec, None
        i = items[0]
        lot = i.get('lotSizeFilter') or {}
        lev = i.get('leverageFilter') or {}
        px = i.get('priceFilter') or {}
        try:
            spec = SymbolSpec(
                symbol=symbol,
                min_qty=float(lot.get('minOrderQty', 0) or 0),
                max_qty=float(lot.get('maxOrderQty', 1e12) or 1e12),
                qty_step=float(lot.get('qtyStep', 1) or 1),
                tick_size=float(px.get('tickSize', 0.01) or 0.01),
                min_notional=float(lot.get('minNotionalValue', 5) or 5),
                max_leverage=float(lev.get('maxLeverage', 20) or 20),
                listed=(i.get('status') == 'Trading'),
            )
        except (TypeError, ValueError):
            return None, 'spec parse error'
        self._specs[symbol] = spec
        return spec, None

    # -- account --------------------------------------------------------
    def get_balance_usdt(self) -> Tuple[Optional[float], Optional[str]]:
        res, err = self._request('GET', '/v5/account/wallet-balance', {
            'accountType': BYBIT_ACCOUNT_TYPE, 'coin': 'USDT'}, need_auth=True, weight=5)
        if err:
            return None, err
        try:
            acct = (res.get('list') or [{}])[0]
            avail = acct.get('totalAvailableBalance')
            if avail not in (None, ''):
                return float(avail), None
            for c in acct.get('coin', []):
                if c.get('coin') == 'USDT':
                    return float(c.get('walletBalance', 0) or 0), None
            return 0.0, None
        except (TypeError, ValueError):
            return None, 'balance parse error'

    def get_equity_usdt(self) -> Tuple[Optional[float], Optional[str]]:
        res, err = self._request('GET', '/v5/account/wallet-balance', {
            'accountType': BYBIT_ACCOUNT_TYPE, 'coin': 'USDT'}, need_auth=True, weight=5)
        if err:
            return None, err
        try:
            acct = (res.get('list') or [{}])[0]
            eq = acct.get('totalEquity')
            if eq not in (None, ''):
                return float(eq), None
            for c in acct.get('coin', []):
                if c.get('coin') == 'USDT':
                    return float(c.get('equity', 0) or c.get('walletBalance', 0) or 0), None
            return 0.0, None
        except (TypeError, ValueError):
            return None, 'equity parse error'

    def get_position(self, symbol: str) -> Tuple[Position, Optional[str]]:
        res, err = self._request('GET', '/v5/position/list', {
            'category': BYBIT_CATEGORY, 'symbol': symbol}, need_auth=True, weight=5)
        if err:
            return Position(symbol=symbol, side='flat', qty=0.0), err
        try:
            items = res.get('list', []) or []
            p = items[0] if items else {}
            size = float(p.get('size', 0) or 0)
            if size <= 0:
                return Position(symbol=symbol, side='flat', qty=0.0), None
            side = (p.get('side') or '').lower()
            qty = size if side == 'buy' else -size
            return Position(symbol=symbol,
                            side='long' if qty > 0 else 'short', qty=qty,
                            entry_price=float(p.get('avgPrice', 0) or 0),
                            unrealised_pnl=float(p.get('unrealisedPnl', 0) or 0)), None
        except (TypeError, ValueError):
            return Position(symbol=symbol, side='flat', qty=0.0), 'position parse error'

    def set_leverage(self, symbol: str, leverage: float) -> Tuple[Optional[dict], Optional[str]]:
        spec, serr = self.get_spec(symbol)
        if serr:
            return None, serr
        if not spec.listed:
            return None, f"{symbol} not listed on venue"
        want = max(1.0, min(float(leverage), spec.max_leverage))
        body = {'category': BYBIT_CATEGORY, 'symbol': symbol,
                'buyLeverage': str(want), 'sellLeverage': str(want)}
        res, err = self._request('POST', '/v5/position/set-leverage', body, need_auth=True, weight=5)
        if err:
            # 110043 'leverage not modified': already at the requested value —
            # that IS success (Bybit reports no-change as an error).
            if '110043' in err or 'not modified' in err.lower():
                return {'symbol': symbol, 'leverage': want,
                        'maxLeverage': spec.max_leverage,
                        'clamped': want != float(leverage)}, None
            return None, err
        return {'symbol': symbol, 'leverage': want,
                'maxLeverage': spec.max_leverage,
                'clamped': want != float(leverage)}, None

    def place_market_order(self, symbol: str, side: str, qty: float, reduce_only: bool = False) -> Tuple[Optional[dict], Optional[str]]:
        spec, serr = self.get_spec(symbol)
        if serr:
            return None, serr
        if not spec.listed:
            return None, f"{symbol} not listed on venue"
        qty_str = self.format_qty(symbol, qty, spec)
        try:
            if float(qty_str) <= 0:
                return None, f"qty {qty} -> 0 after rounding to step {spec.qty_step}"
            # min-notional floor (mirrors the old Binance _format_qty bump):
            # Bybit rejects below minNotionalValue, so lift to it (+1% margin).
            px, _ = self.get_price(symbol)
            if px and px > 0 and float(qty_str) * px < spec.min_notional:
                qty_str = self.format_qty(symbol, spec.min_notional / px * 1.01, spec)
        except ValueError:
            return None, f"qty format error for {qty}"
        body = {'category': BYBIT_CATEGORY, 'symbol': symbol,
                'side': side.upper(), 'orderType': 'Market',
                'qty': qty_str, 'timeInForce': 'IOC',
                'positionIdx': BYBIT_POSITION_IDX}
        if reduce_only:
            body['reduceOnly'] = True
        res, err = self._request('POST', '/v5/order/create', body, need_auth=True, weight=5)
        if err:
            return None, err
        return res, None

    def set_tpsl(self, symbol: str, tp_price: float, sl_price: float) -> Tuple[Optional[dict], Optional[str]]:
        body = {'category': BYBIT_CATEGORY, 'symbol': symbol,
                'tpslMode': 'Full',
                'takeProfit': f"{tp_price:.8f}".rstrip('0').rstrip('.') if tp_price and tp_price > 0 else '0',
                'stopLoss': f"{sl_price:.8f}".rstrip('0').rstrip('.') if sl_price and sl_price > 0 else '0',
                'tpTriggerBy': 'LastPrice', 'slTriggerBy': 'LastPrice',
                'positionIdx': BYBIT_POSITION_IDX}
        res, err = self._request('POST', '/v5/position/trading-stop', body, need_auth=True, weight=5)
        if err:
            return None, err
        return res, None

    def cancel_tpsl(self, symbol: str) -> Tuple[Optional[dict], Optional[str]]:
        body = {'category': BYBIT_CATEGORY, 'symbol': symbol,
                'tpslMode': 'Full', 'takeProfit': '0', 'stopLoss': '0',
                'positionIdx': BYBIT_POSITION_IDX}
        res, err = self._request('POST', '/v5/position/trading-stop', body, need_auth=True, weight=5)
        if err:
            return None, err
        return res, None

    def close_position(self, symbol: str) -> Tuple[Optional[dict], Optional[str]]:
        pos, err = self.get_position(symbol)
        if err:
            return None, err
        if pos.side == 'flat' or pos.qty == 0:
            return {'symbol': symbol, 'closed': False, 'reason': 'already flat'}, None
        side = 'Sell' if pos.qty > 0 else 'Buy'
        spec, serr = self.get_spec(symbol)
        qty = abs(pos.qty)
        if not serr and spec and spec.listed:
            try:
                max_mkt = None
                qty = min(qty, 1e12)
            except Exception:
                pass
        return self.place_market_order(symbol, side, qty, reduce_only=True)

    # -- qty math -------------------------------------------------------
    def format_qty(self, symbol: str, qty: float, spec: Optional[SymbolSpec] = None) -> str:
        step = spec.qty_step if spec else 1.0
        try:
            step_d = Decimal(str(step))
            q = (Decimal(str(max(0.0, qty))) // step_d) * step_d
            return format(q.normalize() if q == q.to_integral_value() else q, 'f')
        except Exception:
            return '0'
