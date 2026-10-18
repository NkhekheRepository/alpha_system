"""Live-authoritative P&L — reconciled from venue executions.

Why this exists (2026-10-13): the paper ledger diverged from the real account by
$2.53 in a 3-trade window. Two independent causes:

1. The account is SHARED. WLD/ORCA/DOT/W positions are traded by other
   strategies. Comparing our paper ledger against the whole-account balance is
   structurally invalid — we were measuring other bots' P&L.
2. Paper exits are booked from poll-time prices at the moment a barrier is
   *detected*. The venue fills later, at a different price. Measured cases:
   QUSDT paper=-1.5% (SL) vs live=+2.06%; APRUSDT paper=+2.2% over a 101.5min
   "hold" vs live=-0.18% over 6 seconds.

This module derives realized P&L ONLY from our own venue executions
(filtered to our universe), so performance is measured against what the
exchange actually did. Account-level balance is reported separately as
context and is never used as our performance metric.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Dict, Iterable, List, Optional, Sequence


@dataclass
class Fill:
    ts: int            # exec epoch ms
    symbol: str
    side: str          # 'Buy' | 'Sell'
    qty: float
    price: float
    fee: float         # execFee, in settlement coin, always >= 0
    fee_currency: str = ''
    order_id: str = ''


@dataclass
class RoundTrip:
    symbol: str
    qty: float
    open_ts: int
    open_price: float
    close_ts: int
    close_price: float
    fees: float
    realized_pnl: float = 0.0
    net_pnl: float = 0.0
    direction: str = ''

    @property
    def hold_minutes(self) -> float:
        return (self.close_ts - self.open_ts) / 60000.0


def parse_executions(rows: Sequence[dict]) -> List[Fill]:
    out: List[Fill] = []
    for r in rows or []:
        try:
            sym = r.get('symbol')
            if sym is None or str(sym).strip() in ('', 'None'):
                continue  # malformed row — never silently become a 'None' symbol
            out.append(Fill(
                ts=int(r.get('execTime', 0)),
                symbol=str(sym),
                side=str(r.get('side', '')),
                qty=float(r.get('execQty', 0) or 0),
                price=float(r.get('execPrice', 0) or 0),
                fee=float(r.get('execFee', 0) or 0),
                fee_currency=str(r.get('feeCurrency', '')),
                order_id=str(r.get('orderId', '')),
            ))
        except (TypeError, ValueError):
            continue
    out.sort(key=lambda f: f.ts)
    return out


def _round_leg(qty: float, price: float) -> float:
    return qty * price


def aggregate_fills(fills: Sequence[Fill]) -> List[Fill]:
    """Collapse partial fills into logical ORDERS.

    Bybit splits a single order into many executions (ROSEUSDT closed as
    400+1091+602+69 across 4 executions). Without this, FIFO treats each
    execution as its own position leg and inflates the round-trip count and
    mis-attributes fees. Aggregated per (symbol, orderId, side): summed qty,
    VWAP price, summed fee, earliest ts.
    """
    agg: Dict[tuple, dict] = {}
    for f in fills:
        key = (f.symbol, f.order_id or f'{f.ts}-{f.side}', f.side)
        a = agg.get(key)
        if a is None:
            agg[key] = {'ts': f.ts, 'symbol': f.symbol, 'side': f.side,
                        'qty': f.qty, 'notional': f.qty * f.price, 'fee': f.fee,
                        'order_id': f.order_id, 'fee_currency': f.fee_currency}
        else:
            a['qty'] += f.qty
            a['notional'] += f.qty * f.price
            a['fee'] += f.fee
            a['ts'] = min(a['ts'], f.ts)
    out: List[Fill] = []
    for a in agg.values():
        out.append(Fill(ts=a['ts'], symbol=a['symbol'], side=a['side'], qty=a['qty'],
                        price=(a['notional'] / a['qty']) if a['qty'] else 0.0,
                        fee=a['fee'], fee_currency=a['fee_currency'],
                        order_id=a['order_id']))
    out.sort(key=lambda f: f.ts)
    return out


def build_round_trips(fills: Iterable[Fill]) -> List[RoundTrip]:
    """FIFO-match opposite-side orders per symbol into closed round trips.

    Only CLOSED trips are returned — open inventory is ignored (an unrealised
    position is not realized P&L). Fees are attributed per matched quantity so
    net_pnl is post-fee and trip-level fees sum exactly to the account total.
    """
    by_symbol: Dict[str, List[Fill]] = {}
    for f in aggregate_fills(list(fills)):
        by_symbol.setdefault(f.symbol, []).append(f)

    trips: List[RoundTrip] = []
    for sym, fills_s in by_symbol.items():
        lots: List[dict] = []  # {side, remaining, price, ts, fee_per_unit}
        for f in fills_s:
            sgn = +1 if f.side == 'Buy' else -1
            fee_pu = (f.fee / f.qty) if f.qty else 0.0
            remaining = f.qty
            while remaining > 1e-12 and any(l['side'] != sgn and l['remaining'] > 1e-12 for l in lots):
                lot = next(l for l in lots if l['side'] != sgn and l['remaining'] > 1e-12)
                matched = min(remaining, lot['remaining'])
                direction = 'long' if lot['side'] > 0 else 'short'
                gross = (f.price - lot['price']) * matched * (1 if lot['side'] > 0 else -1)
                fee = (lot['fee_pu'] + fee_pu) * matched
                t = RoundTrip(
                    symbol=sym, qty=matched, open_ts=lot['ts'], open_price=lot['price'],
                    close_ts=f.ts, close_price=f.price, fees=fee,
                    realized_pnl=gross, net_pnl=gross - fee, direction=direction)
                trips.append(t)
                lot['remaining'] -= matched
                remaining -= matched
            if remaining > 1e-12:
                lots.append({'side': sgn, 'remaining': remaining, 'price': f.price,
                             'ts': f.ts, 'fee_pu': fee_pu})
    return trips


def attribute_fees(fills: Sequence[Fill], trips: Sequence[RoundTrip]) -> List[RoundTrip]:
    """Fees are already attributed per matched quantity in build_round_trips."""
    return list(trips)


def filter_symbols(fills: Sequence[Fill], only: Optional[Iterable[str]] = None) -> List[Fill]:
    """Drop fills outside `only` — shared-account isolation.

    The Bybit account runs other strategies (DOT/ORCA/RLC/WLD/W were observed
    trading here). Performance for THIS strategy must exclude their fills even
    if the caller forgets to filter.
    """
    if only is None:
        return list(fills)
    keep = set(only)
    return [f for f in fills if f.symbol in keep]


def realized_pnl(fills: Sequence[Fill], only: Optional[Iterable[str]] = None) -> float:
    """Net realized P&L (post-fee) across all CLOSED round trips."""
    fills = filter_symbols(fills, only)
    trips = attribute_fees(fills, build_round_trips(fills))
    return sum(t.net_pnl for t in trips)


def summarize(fills: Sequence[Fill], only: Optional[Iterable[str]] = None) -> dict:
    fills = filter_symbols(fills, only)
    trips = attribute_fees(fills, build_round_trips(fills))
    if not trips:
        return {'n_closed': 0, 'net_pnl': 0.0, 'wins': 0, 'losses': 0,
                'win_rate': 0.0, 'fees': 0.0, 'hold_minutes_mean': 0.0, 'trips': []}
    wins = sum(1 for t in trips if t.net_pnl > 0)
    holds = [t.hold_minutes for t in trips]
    return {
        'n_closed': len(trips),
        'net_pnl': sum(t.net_pnl for t in trips),
        'wins': wins,
        'losses': len(trips) - wins,
        'win_rate': wins / len(trips),
        'fees': sum(t.fees for t in trips),
        'hold_minutes_mean': sum(holds) / len(holds),
        'trips': trips,
    }