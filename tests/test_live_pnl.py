"""Venue-truth P&L reconciler tests (2026-10-13).

Covers the three bugs that made the paper ledger useless as a performance
metric on a shared account:
  1. shared account  -> must exclude other strategies' symbols
  2. partial fills   -> must aggregate into logical orders (not N legs)
  3. fee attribution -> net P&L must be post-fee and fees must sum exactly
"""
import pytest

from exchanges.pnl import (
    Fill, parse_executions, aggregate_fills, build_round_trips,
    attribute_fees, realized_pnl, summarize,
)


def _f(ts, sym, side, qty, px, fee, oid='o1'):
    return Fill(ts=ts, symbol=sym, side=side, qty=qty, price=px, fee=fee, order_id=oid)


# --- 1. shared account isolation -------------------------------------------
def test_other_strategy_symbols_excluded():
    # Shared account: another bot's winner must not enter OUR P&L.
    ours = [_f(1000, 'BTCUSDT', 'Buy', 1.0, 100.0, 0.05, 'a'),
            _f(2000, 'BTCUSDT', 'Sell', 1.0, 110.0, 0.055, 'b')]
    other = [_f(1500, 'WLDUSDT', 'Buy', 5.0, 2.0, 0.01, 'c'),
             _f(2500, 'WLDUSDT', 'Sell', 5.0, 3.0, 0.015, 'd')]
    only_symbols = {'BTCUSDT'}
    baseline = realized_pnl(ours, only_symbols)
    mixed = realized_pnl(ours + other, only_symbols)
    assert baseline == pytest.approx(mixed)
    assert baseline == pytest.approx(10.0 - 0.105)
    # Without the filter the other bot's P&L IS included (proving the filter
    # is what isolates us, not luck).
    assert realized_pnl(ours + other) != pytest.approx(baseline)


def test_summarize_respects_symbol_filter():
    ours = [_f(1000, 'BTCUSDT', 'Buy', 1.0, 100.0, 0.05, 'a'),
            _f(2000, 'BTCUSDT', 'Sell', 1.0, 110.0, 0.055, 'b')]
    other = [_f(1500, 'WLDUSDT', 'Buy', 5.0, 2.0, 0.01, 'c'),
             _f(2500, 'WLDUSDT', 'Sell', 5.0, 3.0, 0.015, 'd')]
    s = summarize(ours + other, {'BTCUSDT'})
    assert s['n_closed'] == 1
    assert s['trips'][0].symbol == 'BTCUSDT'


# --- 2. partial fill aggregation ------------------------------------------
def test_partial_fills_collapse_to_one_order():
    fills = [
        _f(1000, 'ROSEUSDT', 'Buy', 400, 0.01, 0.004, 'ord1'),
        _f(1001, 'ROSEUSDT', 'Buy', 1091, 0.01, 0.011, 'ord1'),
        _f(1002, 'ROSEUSDT', 'Buy', 602, 0.01, 0.006, 'ord1'),
        _f(2000, 'ROSEUSDT', 'Sell', 2093, 0.011, 0.021, 'ord2'),
    ]
    agg = aggregate_fills(fills)
    buys = [a for a in agg if a.side == 'Buy']
    sells = [a for a in agg if a.side == 'Sell']
    assert len(buys) == 1 and len(sells) == 1, "partial fills must collapse per order"
    assert buys[0].qty == pytest.approx(2093)


def test_partial_fill_produces_one_round_trip():
    fills = [
        _f(1000, 'ROSEUSDT', 'Buy', 400, 0.010, 0.004, 'ord1'),
        _f(1001, 'ROSEUSDT', 'Buy', 1091, 0.010, 0.011, 'ord1'),
        _f(2000, 'ROSEUSDT', 'Sell', 1491, 0.011, 0.015, 'ord2'),
    ]
    trips = attribute_fees(fills, build_round_trips(fills))
    assert len(trips) == 1, f"expected 1 round trip, got {len(trips)}"
    assert trips[0].qty == pytest.approx(1491)


# --- 3. fee attribution ----------------------------------------------------
def test_net_pnl_is_post_fee():
    fills = [_f(1000, 'BTCUSDT', 'Buy', 1.0, 100.0, 0.05, 'a'),
             _f(2000, 'BTCUSDT', 'Sell', 1.0, 103.0, 0.053, 'b')]
    s = summarize(fills)
    assert s['net_pnl'] == pytest.approx(3.0 - 0.103)
    assert s['fees'] == pytest.approx(0.103)


def test_short_direction_pnl():
    fills = [_f(1000, 'ETHUSDT', 'Sell', 2.0, 100.0, 0.10, 'a'),
             _f(2000, 'ETHUSDT', 'Buy', 2.0, 97.0, 0.10, 'b')]
    s = summarize(fills)
    assert s['trips'][0].direction == 'short'
    assert s['net_pnl'] == pytest.approx(6.0 - 0.20)


def test_open_position_is_not_counted_as_realized():
    fills = [_f(1000, 'BTCUSDT', 'Buy', 1.0, 100.0, 0.05, 'a')]
    s = summarize(fills)
    assert s['n_closed'] == 0
    assert s['net_pnl'] == 0.0, "unrealised inventory is not realized P&L"


def test_parse_executions_tolerates_garbage():
    rows = [{'execTime': '1000', 'symbol': 'BTCUSDT', 'side': 'Buy',
             'execQty': '1', 'execPrice': '100', 'execFee': '0.05'},
            {'symbol': None}, {'execTime': 'bad'}]
    out = parse_executions(rows)
    assert len(out) == 1
    assert out[0].symbol == 'BTCUSDT'


def test_parse_executions_sorts_by_time():
    rows = [{'execTime': '2000', 'symbol': 'A', 'side': 'Sell', 'execQty': '1',
             'execPrice': '1', 'execFee': '0'},
            {'execTime': '1000', 'symbol': 'A', 'side': 'Buy', 'execQty': '1',
             'execPrice': '1', 'execFee': '0'}]
    out = parse_executions(rows)
    assert [f.ts for f in out] == [1000, 2000]
    assert out[0].side == 'Buy'