"""Universe validation: drop symbols this venue cannot trade / has no data for.

The universe is venue-neutral (bybit_config), so delisted or not-yet-listed names
used to log BOOTSTRAP FAIL every cycle while staying in ASSETS. validate_universe
resolves the session universe once, in place, before bootstrap.
"""
import types

import alpha3_dry_runner as R


class _Venue:
    def get_spec(self, sym):
        if sym == 'DEADUSDT':
            return types.SimpleNamespace(symbol=sym, listed=False), None
        if sym == 'ERRUSDT':
            return None, '10001: params error'
        return types.SimpleNamespace(symbol=sym, listed=True), None

    def get_klines(self, sym, interval='1m', limit=3):
        if sym == 'EMPTYUSDT':
            return [], None
        return [{'open_time': 1, 'close_time': 2, 'close': 1.0}], None


def test_drops_unlisted_and_empty_and_prunes_state(monkeypatch):
    monkeypatch.setattr(R, 'VENUE', _Venue())
    monkeypatch.setattr(R, 'ASSETS', ['GOODUSDT', 'DEADUSDT', 'EMPTYUSDT', 'ERRUSDT'])
    state = {'price_history': {'DEADUSDT': [1], 'GOODUSDT': [1]},
             'orderbook_history': {'DEADUSDT': [1]}, 'open_positions': {}}

    kept, dropped = R.validate_universe(state, verbose=False)

    assert kept == ['GOODUSDT']
    assert R.ASSETS == ['GOODUSDT']
    assert {s for s, _ in dropped} == {'DEADUSDT', 'EMPTYUSDT', 'ERRUSDT'}
    assert 'DEADUSDT' not in state['price_history']
    assert 'GOODUSDT' in state['price_history']


def test_never_drops_a_symbol_with_an_open_position(monkeypatch):
    monkeypatch.setattr(R, 'VENUE', _Venue())
    monkeypatch.setattr(R, 'ASSETS', ['DEADUSDT', 'GOODUSDT'])
    state = {'price_history': {}, 'orderbook_history': {},
             'open_positions': {'DEADUSDT': {'symbol': 'DEADUSDT'}}}

    kept, dropped = R.validate_universe(state, verbose=False)

    assert kept == ['DEADUSDT', 'GOODUSDT']
    assert dropped == []
