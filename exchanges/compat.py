"""Exchange compat shim — same function names/shapes as demo_trader.py, one venue.

The Alpha-3 runner was written against Binance-flavoured helpers (dual
demo+testnet legs, algo orders, positionRisk dicts). This module exposes those
exact names backed by a single Bybit V5 venue, so runner call sites move
mechanically. The parallel testnet leg is RETIRED (Bybit has one demo);
TESTNET_* names alias the same venue for import compatibility only.

Return contracts mirror demo_trader.py:
  - *_position / *_balance -> float, or 0.0 / None on error (fail-soft reads)
  - place_*/set_leverage -> (result_dict_or_None, error_str_or_None)
  - cancel_* -> silent best-effort, returns None
  - get_position_risk_all() -> Binance-shaped [{symbol, positionAmt}] for reconcile
"""
import time
from typing import Dict, List, Optional, Tuple

from .bybit import BybitVenue

_VENUE: Optional[BybitVenue] = None


def venue() -> BybitVenue:
    global _VENUE
    if _VENUE is None:
        _VENUE = BybitVenue()
    return _VENUE


def _spec_dict(symbol: str) -> dict:
    sp, _ = venue().get_spec(symbol)
    if sp is None or not sp.listed:
        return {'stepSize': '1', 'maxQty': '1000000', 'minQty': '0',
                'tickSize': '0.01', 'minNotional': '5',
                'marketMaxQty': '1000000', 'marketMinQty': '0', 'marketStep': '1',
                'listed': False}
    return {'stepSize': str(sp.qty_step), 'maxQty': str(sp.max_qty),
            'minQty': str(sp.min_qty), 'tickSize': str(sp.tick_size),
            'minNotional': str(sp.min_notional),
            'marketMaxQty': str(sp.max_qty), 'marketMinQty': str(sp.min_qty),
            'marketStep': str(sp.qty_step), 'listed': True,
            'maxLeverage': sp.max_leverage}


def get_symbol_filters(symbol: str) -> dict:
    return _spec_dict(symbol)


def get_testnet_symbol_filters(symbol: str) -> dict:
    return _spec_dict(symbol)


def round_qty(symbol: str, qty: float) -> float:
    from decimal import Decimal, ROUND_DOWN
    try:
        sp, _ = venue().get_spec(symbol)
        step = Decimal(str(sp.qty_step if sp else 1.0))
        q = (Decimal(str(max(0.0, qty))) // step) * step
        return float(q)
    except Exception:
        return float(qty)


def get_demo_position(symbol: str) -> float:
    try:
        pos, _ = venue().get_position(symbol)
        return float(pos.qty or 0.0)
    except Exception:
        return 0.0


def get_testnet_position(symbol: str) -> float:
    return get_demo_position(symbol)


def get_position_risk_all(symbols: Optional[List[str]] = None) -> Optional[list]:
    """Binance-shaped positionRisk list for reconcile: [{symbol, positionAmt}]."""
    try:
        out = []
        for s in (symbols or []):
            pos, err = venue().get_position(s)
            if err:
                return None
            if abs(pos.qty or 0.0) > 0:
                out.append({'symbol': s, 'positionAmt': str(pos.qty)})
        return out
    except Exception:
        return None


def get_demo_usdt_balance() -> Optional[float]:
    try:
        bal, err = venue().get_balance_usdt()
        return bal if not err else None
    except Exception:
        return None


def get_testnet_usdt_balance() -> Optional[float]:
    return get_demo_usdt_balance()


def get_balance(asset: str = 'USDT') -> Optional[float]:
    if (asset or '').upper() != 'USDT':
        return None
    return get_demo_usdt_balance()


def get_account_equity() -> Optional[float]:
    try:
        eq, err = venue().get_equity_usdt()
        return eq if not err else None
    except Exception:
        return None


def place_market_order(symbol: str, side: str, quantity: float, reduce_only: bool = False):
    try:
        res, err = venue().place_market_order(symbol, side, quantity, reduce_only=reduce_only)
        if err:
            print(f"[compat] ORDER FAIL: {err} (symbol={symbol} side={side} qty={quantity})")
            return None, err
        return {'orderId': (res or {}).get('orderId', ''), 'status': 'NEW',
                'symbol': symbol, 'side': side, 'qty': quantity}, None
    except Exception as e:
        return None, str(e)


def place_limit_order(symbol: str, side: str, quantity: float, price: float, reduce_only: bool = False):
    try:
        from bybit_config import BYBIT_CATEGORY, BYBIT_POSITION_IDX
        v = venue()
        spec, serr = v.get_spec(symbol)
        if serr:
            return None, serr
        qty_str = v.format_qty(symbol, quantity, spec)
        body = {'category': BYBIT_CATEGORY, 'symbol': symbol, 'side': side.upper(),
                'orderType': 'Limit', 'qty': qty_str, 'price': str(price),
                'timeInForce': 'GTC', 'positionIdx': BYBIT_POSITION_IDX}
        if reduce_only:
            body['reduceOnly'] = True
        res, err = v._request('POST', '/v5/order/create', body, need_auth=True, weight=5)
        if err:
            return None, err
        return {'orderId': (res or {}).get('orderId', ''), 'status': 'NEW'}, None
    except Exception as e:
        return None, str(e)


def place_testnet_market_order(symbol: str, side: str, quantity: float, reduce_only: bool = False):
    return place_market_order(symbol, side, quantity, reduce_only=reduce_only)


def set_leverage(symbol: str, leverage: float = 20):
    """Returns (res, err); res['leverage'] is the ACTUAL granted leverage
    (venues clamp — compare against requested, do not assume equality)."""
    try:
        res, err = venue().set_leverage(symbol, leverage)
        if err:
            return None, err
        return {'symbol': symbol, 'leverage': (res or {}).get('leverage', leverage),
                'clamped': (res or {}).get('clamped', False)}, None
    except Exception as e:
        return None, str(e)


def set_leverage_all(symbols, leverage: float = 20):
    results = {}
    for sym in symbols:
        res, err = set_leverage(sym, leverage)
        results[sym] = (res, err)
        if err:
            print(f"  Leverage set {sym}: ERROR {err}")
        else:
            print(f"  Leverage set {sym}: {(res or {}).get('leverage', 'OK')}")
    return results


def set_testnet_leverage_all(symbols, leverage: float = 20):
    return set_leverage_all(symbols, leverage)


def cancel_algo_orders(symbol: str):
    """Cancel resting TP/SL protection (Bybit trading-stop). Best-effort, silent."""
    try:
        venue().cancel_tpsl(symbol)
    except Exception:
        pass
    return None


def set_tpsl(symbol: str, tp_price: float, sl_price: float):
    try:
        return venue().set_tpsl(symbol, tp_price, sl_price)
    except Exception as e:
        return None, str(e)
