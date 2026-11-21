"""Venue-side TP/SL + venue-truth exit tests (2026-10-13).

Phases 1-4:
  P1 venue_holds / close_live_position double-close guard
  P2 TP/SL attach is fail-open (entry survives a rejected trigger)
  P3 venue-fired exit books once, places no second order
  P4 close books at the ACTUAL fill, not the barrier price

The QUSDT 2026-10-14 case these encode: paper booked +$0.4304 (TP barrier
0.0479671) while the venue filled +$0.0695 (0.04654 -> 0.04686, fees $0.033).
"""
import numpy as np
import pytest

import alpha3_dry_runner as R


class _FakeVenue:
    def __init__(self, positions=None, executions=None, err=None, rows=None):
        self.positions = positions or {}
        self.executions = executions or []
        self.err = err
        self.rows = rows
        self.calls = []

    def _request(self, method, path, params=None, need_auth=False, **kw):
        self.calls.append((method, path))
        if self.err:
            return None, self.err
        if path == '/v5/position/list':
            if self.rows is not None:
                return {'list': list(self.rows)}, None
            return {'list': [{'symbol': s, 'size': str(v)}
                             for s, v in self.positions.items()]}, None
        if path == '/v5/execution/list':
            return {'list': list(self.executions)}, None
        return {}, None

    def get_balance_usdt(self):
        return 100.0, None


def _reset_cache():
    R._VENUE_POS_CACHE['ts'] = 0.0
    R._VENUE_POS_CACHE['data'] = None


# --- P1: double-close guard ------------------------------------------------
def test_no_order_when_venue_already_flat(monkeypatch):
    _reset_cache()
    monkeypatch.setattr(R, 'VENUE', _FakeVenue(positions={'BTCUSDT': 0}))
    placed = []
    monkeypatch.setattr(R, '_close_live_position',
                        lambda s: (placed.append(s), (None, 'SHOULD NOT HAPPEN'))[1])
    res, err, _tn_res, _tn_err = R.close_live_position('BTCUSDT')
    assert res and res.get('closed') is False, 'venue flat must short-circuit'
    assert placed == [], 'no order may be placed against a flat book'
    assert err is None


def test_order_placed_when_venue_holds(monkeypatch):
    _reset_cache()
    monkeypatch.setattr(R, 'VENUE', _FakeVenue(positions={'BTCUSDT': 2.0}))
    seen = []
    monkeypatch.setattr(R, '_close_live_position',
                        lambda s: (seen.append(s), ({'ok': True}, None))[1])
    res, err, _a, _b = R.close_live_position('BTCUSDT')
    assert err is None and res and res.get('ok')
    assert seen == ['BTCUSDT']


def test_venue_error_never_assumes_flat(monkeypatch):
    # An unreachable venue is UNKNOWN, not flat: firing blind risks a phantom.
    _reset_cache()
    monkeypatch.setattr(R, 'VENUE', _FakeVenue(err='timeout'))
    placed = []
    monkeypatch.setattr(R, '_close_live_position',
                        lambda s: (placed.append(s), (None, None))[1])
    res, err, _a, _b = R.close_live_position('BTCUSDT')
    assert err and 'unknown' in err
    assert placed == [], 'must not fire when venue state is unknown'


def test_venue_holds_parses_sizes(monkeypatch):
    _reset_cache()
    monkeypatch.setattr(R, 'ASSETS', ['BTCUSDT', 'ETHUSDT'])
    monkeypatch.setattr(R, 'VENUE', _FakeVenue(positions={'BTCUSDT': 1.5, 'ETHUSDT': 0}))
    assert R.venue_holds('BTCUSDT')[0] is True
    assert R.venue_holds('ETHUSDT')[0] is False


def test_position_cache_used_within_ttl(monkeypatch):
    _reset_cache()
    v = _FakeVenue(positions={'BTCUSDT': 1.0})
    monkeypatch.setattr(R, 'VENUE', v)
    R.venue_holds('BTCUSDT')
    n = len(v.calls)
    R.venue_holds('BTCUSDT')
    assert len(v.calls) == n, 'second read inside TTL must hit the cache'


# --- P4: book at real fill -------------------------------------------------
def test_realized_for_symbol_returns_post_fee_net(monkeypatch):
    rows = [
        {'execTime': '1000', 'symbol': 'QUSDT', 'side': 'Buy', 'execQty': '320',
         'execPrice': '0.04654', 'execFee': '0.01638', 'orderId': 'a'},
        {'execTime': '2000', 'symbol': 'QUSDT', 'side': 'Sell', 'execQty': '320',
         'execPrice': '0.04686', 'execFee': '0.01649', 'orderId': 'b'},
    ]
    monkeypatch.setattr(R, 'VENUE', _FakeVenue(executions=rows))
    out, err = R.realized_for_symbol('QUSDT', 0)
    assert err is None and out['trips'] == 1
    # gross (0.04686-0.04654)*320 = 0.1024 ; fees 0.03287
    assert out['net_pnl'] == pytest.approx(0.1024 - (0.01638 + 0.01649), abs=1e-9)
    assert out['net_pnl'] == pytest.approx(0.06953, abs=1e-4)


def test_realized_respects_since_timestamp(monkeypatch):
    rows = [
        {'execTime': '1000', 'symbol': 'QUSDT', 'side': 'Buy', 'execQty': '1',
         'execPrice': '1', 'execFee': '0', 'orderId': 'a'},
        {'execTime': '5000', 'symbol': 'QUSDT', 'side': 'Sell', 'execQty': '1',
         'execPrice': '2', 'execFee': '0', 'orderId': 'b'},
    ]
    monkeypatch.setattr(R, 'VENUE', _FakeVenue(executions=rows))
    out, _ = R.realized_for_symbol('QUSDT', 4000)
    assert out['trips'] == 0, 'fills before since_ms must be excluded'
    out2, _ = R.realized_for_symbol('QUSDT', 0)
    assert out2['trips'] == 1


def test_realized_error_is_reported_not_swallowed(monkeypatch):
    monkeypatch.setattr(R, 'VENUE', _FakeVenue(err='boom'))
    out, err = R.realized_for_symbol('QUSDT', 0)
    assert out is None and err


# --- P2/P3: flag + wiring ---------------------------------------------------
def test_venue_tpsl_offline_and_rollback(monkeypatch):
    # LIVE-ONLY default: ON when the venue is live, OFF offline.
    # ALPHA3_VENUE_TPSL=false must force OFF even when live (rollback switch).
    monkeypatch.delenv('ALPHA3_VENUE_TPSL', raising=False)
    monkeypatch.setattr(R, 'LIVE_VENUE_MODE', False)
    assert R.venue_tpsl_enabled() is False, 'offline must never rest venue orders'
    monkeypatch.setattr(R, 'LIVE_VENUE_MODE', True)
    assert R.venue_tpsl_enabled() is True, 'live-only: exchange owns exits'
    monkeypatch.setenv('ALPHA3_VENUE_TPSL', 'false')
    assert R.venue_tpsl_enabled() is False, 'rollback switch must win'
    monkeypatch.setenv('ALPHA3_VENUE_TPSL', 'true')
    monkeypatch.setattr(R, 'LIVE_VENUE_MODE', False)
    assert R.venue_tpsl_enabled() is True, 'explicit opt-in forces ON'


def test_position_sync_is_venue_authoritative(monkeypatch):
    # state['open_positions'] must come from the venue, incl. age from openTime.
    monkeypatch.setattr(R, 'LIVE_VENUE_MODE', True)
    v = _FakeVenue({'BTCUSDT': 2.0})
    monkeypatch.setattr(R, 'VENUE', v)
    import time as _t
    now_ms = int(_t.time() * 1000)
    # venue barriers must match what THIS entry implies (derived from the
    # runner's current WIN_PCT/LOSS_PCT), otherwise sync treats them as stale
    # and recomputes + re-attaches.
    exp_tp = 100.0 * (1 + R.WIN_PCT)
    exp_sl = 100.0 * (1 + R.LOSS_PCT)
    v.rows = [{'symbol': 'BTCUSDT', 'side': 'Buy', 'size': '2.0',
               'avgPrice': '100.0', 'openTime': str(now_ms - 600_000),  # 10 min ago
               'takeProfit': f'{exp_tp}', 'stopLoss': f'{exp_sl}'}]
    state = {'open_positions': {}}
    out = R.sync_positions_from_venue(state, '00:00')
    leg = state['open_positions']['BTCUSDT']
    assert out['positions'] == 1
    assert leg['direction'] == 'long'
    assert leg['entry_price'] == 100.0
    assert leg['age_bars'] == 10, 'age must be derived from venue openTime in bars'
    assert leg['venue_tpsl'] is True
    assert leg['tp_price'] == pytest.approx(exp_tp)
    assert leg['sl_price'] == pytest.approx(exp_sl)


def test_stale_venue_barriers_are_not_inherited(monkeypatch):
    # Regression (observed live 2026-10-13): a stopLoss left over from an
    # EARLIER position in the same symbol would be inherited by a new one,
    # widening the stop ~2.7x (EIGENUSDT got -4.02% instead of -1.5%).
    monkeypatch.setattr(R, 'LIVE_VENUE_MODE', True)
    monkeypatch.setattr(R, 'VENUE_TPSL_ENABLED', True, raising=False)
    v = _FakeVenue({})
    v.rows = [{'symbol': 'EIGENUSDT', 'side': 'Buy', 'size': '49',
               'avgPrice': '0.2688', 'openTime': '1700000000000',
               'takeProfit': '0', 'stopLoss': '0.20'}]  # 0.20 = clearly stale from an earlier entry
    monkeypatch.setattr(R, 'VENUE', v)
    monkeypatch.setattr(R, '_notify', lambda *a, **k: None)
    monkeypatch.setattr(R, 'log_event', lambda *a, **k: None)
    monkeypatch.setattr(R, 'set_tpsl', lambda s, t, l: ({'ok': True}, None), raising=False)
    state = {'open_positions': {}}
    R.sync_positions_from_venue(state, '00:00')
    leg = state['open_positions']['EIGENUSDT']
    # the stale 0.20 must NOT be inherited; recompute from this entry + LOSS_PCT.
    assert leg['sl_price'] == pytest.approx(0.2688 * (1 + R.LOSS_PCT), rel=1e-3)
    assert leg['sl_price'] != pytest.approx(0.20)
    assert leg['venue_tpsl'] is False, 'stale barriers are not valid protection'


def test_position_sync_drops_local_only_legs(monkeypatch):
    monkeypatch.setattr(R, 'LIVE_VENUE_MODE', True)
    monkeypatch.setattr(R, 'VENUE', _FakeVenue({}))
    state = {'open_positions': {'GHOSTUSDT': {'symbol': 'GHOSTUSDT'}}}
    out = R.sync_positions_from_venue(state, '00:00')
    assert state['open_positions'] == {}
    assert out['dropped'] == ['GHOSTUSDT']


def test_position_sync_error_preserves_positions(monkeypatch):
    monkeypatch.setattr(R, 'LIVE_VENUE_MODE', True)
    monkeypatch.setattr(R, 'VENUE', _FakeVenue(err='timeout'))
    state = {'open_positions': {'BTCUSDT': {'symbol': 'BTCUSDT'}}}
    out = R.sync_positions_from_venue(state, '00:00')
    assert out.get('error')
    assert 'BTCUSDT' in state['open_positions'], 'venue outage must not wipe positions'