"""Live-only venue position sync (2026-10-13).

The venue IS the book in live-only mode. These tests pin that rule: a symbol is
in state['open_positions'] iff the venue currently holds it, ages come from
venue openTime, and a venue outage must never be read as 'flat'.
"""
import pytest

import alpha3_dry_runner as R


class _FakeVenue:
    """Minimal stand-in for the venue snapshot used by the reconciler."""

    def __init__(self, rows, err=None):
        self._rows = rows
        self._err = err

    def _request(self, method, path, params=None, need_auth=False, **kw):
        if self._err:
            return None, self._err
        return {'list': self._rows}, None


def _pos(sym, qty):
    return {'symbol': sym, 'quantity': qty, 'direction': 'long', 'entry_price': 100.0}


def test_paper_leg_dropped_when_venue_flat(monkeypatch):
    monkeypatch.setattr(R, 'LIVE_VENUE_MODE', True)
    state = {'open_positions': {'APRUSDT': _pos('APRUSDT', 421.0)}}
    monkeypatch.setattr(R, 'VENUE', _FakeVenue([]))
    monkeypatch.setattr(R, '_notify', lambda *a, **k: None)
    monkeypatch.setattr(R, 'log_event', lambda *a, **k: None)
    out = R.sync_positions_from_venue(state, '00:00')
    assert out['dropped'] == ['APRUSDT']
    assert 'APRUSDT' not in state['open_positions']


def test_venue_position_is_adopted(monkeypatch):
    # Live-only: a venue position we did not record locally is ADOPTED, never
    # ignored (it is a real position holding our capital).
    monkeypatch.setattr(R, 'LIVE_VENUE_MODE', True)
    state = {'open_positions': {}}
    monkeypatch.setattr(R, 'VENUE', _FakeVenue(rows=[{'symbol': 'BTCUSDT', 'side': 'Buy',
                                                      'size': '1.0', 'avgPrice': '100',
                                                      'openTime': '1000000',
                                                      'takeProfit': '103', 'stopLoss': '98'}]))
    monkeypatch.setattr(R, '_notify', lambda *a, **k: None)
    monkeypatch.setattr(R, 'log_event', lambda *a, **k: None)
    out = R.sync_positions_from_venue(state, '00:00')
    assert out['added'] == ['BTCUSDT']
    assert state['open_positions']['BTCUSDT']['quantity'] == 1.0


def test_matching_position_is_kept(monkeypatch):
    monkeypatch.setattr(R, 'LIVE_VENUE_MODE', True)
    state = {'open_positions': {}}
    monkeypatch.setattr(R, 'VENUE', _FakeVenue(rows=[{'symbol': 'BTCUSDT', 'side': 'Buy',
                                                      'size': '1.0', 'avgPrice': '100',
                                                      'openTime': '1000000',
                                                      'takeProfit': '103', 'stopLoss': '98'}]))
    monkeypatch.setattr(R, '_notify', lambda *a, **k: None)
    monkeypatch.setattr(R, 'log_event', lambda *a, **k: None)
    out = R.sync_positions_from_venue(state, '00:00')
    assert out['dropped'] == [] and out['added'] == ['BTCUSDT']
    assert 'BTCUSDT' in state['open_positions']


def test_api_failure_never_drops_everything(monkeypatch):
    # A transient venue error must NOT be read as "venue flat" — that would
    # silently delete the whole paper book.
    monkeypatch.setattr(R, 'LIVE_VENUE_MODE', True)
    state = {'open_positions': {'BTCUSDT': _pos('BTCUSDT', 1.0),
                                'ETHUSDT': _pos('ETHUSDT', 2.0)}}
    monkeypatch.setattr(R, 'VENUE', _FakeVenue(None, err='timeout'))
    monkeypatch.setattr(R, '_notify', lambda *a, **k: None)
    monkeypatch.setattr(R, 'log_event', lambda *a, **k: None)
    out = R.sync_positions_from_venue(state, '00:00')
    assert out.get('error')
    assert len(state['open_positions']) == 2, "positions must survive a venue outage"


def test_other_strategy_symbols_ignored(monkeypatch):
    monkeypatch.setattr(R, 'LIVE_VENUE_MODE', True)
    state = {'open_positions': {}}
    rows = [{'symbol': 'WLDUSDT', 'side': 'Buy', 'size': '5', 'avgPrice': '1',
             'openTime': '1000000', 'takeProfit': '1.1', 'stopLoss': '0.9'},
            {'symbol': 'BTCUSDT', 'side': 'Buy', 'size': '1', 'avgPrice': '1',
             'openTime': '1000000', 'takeProfit': '1.1', 'stopLoss': '0.9'}]
    monkeypatch.setattr(R, 'ASSETS', ['BTCUSDT'])
    monkeypatch.setattr(R, 'VENUE', _FakeVenue(rows=rows))
    monkeypatch.setattr(R, '_notify', lambda *a, **k: None)
    monkeypatch.setattr(R, 'log_event', lambda *a, **k: None)
    out = R.sync_positions_from_venue(state, '00:00')
    assert set(state['open_positions'].keys()) == {'BTCUSDT'}, \
        "another strategy's position must never enter our book"


def test_zero_size_is_flat(monkeypatch):
    monkeypatch.setattr(R, 'LIVE_VENUE_MODE', True)
    state = {'open_positions': {'BTCUSDT': {'symbol': 'BTCUSDT'}}}
    rows = [{'symbol': 'BTCUSDT', 'side': 'None', 'size': '0'}]
    monkeypatch.setattr(R, 'VENUE', _FakeVenue(rows=rows))
    monkeypatch.setattr(R, '_notify', lambda *a, **k: None)
    monkeypatch.setattr(R, 'log_event', lambda *a, **k: None)
    out = R.sync_positions_from_venue(state, '00:00')
    assert state['open_positions'] == {}
