"""Runner helper sanity: state schema + feature array conversion."""
import numpy as np
import alpha3_dry_runner as R


def test_default_state_schema():
    s = R.default_state()
    for key in ('capital', 'equity', 'effective_equity', 'open_positions',
                'trades', 'total_trades', 'total_wins', 'total_losses',
                'cooldown_remaining', 'stake_pct', 'leverage'):
        assert key in s


def test_default_state_accepts_configurable_base_equity():
    s = R.default_state(250.0)
    assert s['capital'] == 250.0
    assert s['equity'] == 250.0
    assert s['start_capital'] == 250.0


def test_default_state_rejects_invalid_base_equity():
    for value in (0, -1, float('inf'), float('nan')):
        try:
            R.default_state(value)
        except ValueError:
            continue
        raise AssertionError(f'invalid base equity accepted: {value}')


def test_account_equity_uses_exchange_margin_balance(monkeypatch):
    import binance_config
    import demo_trader

    class Response:
        def raise_for_status(self):
            return None

        def json(self):
            return {'totalMarginBalance': '123.45', 'totalWalletBalance': '120.00'}

    monkeypatch.setattr(demo_trader, '_API_KEY', 'key')
    monkeypatch.setattr(demo_trader, '_API_SECRET', 'secret')
    monkeypatch.setattr(binance_config, 'sign_query', lambda params, secret: params)
    monkeypatch.setattr(demo_trader, 'rate_limited_request', lambda *args, **kwargs: Response())
    monkeypatch.setattr(demo_trader, '_headers', lambda: {})
    assert demo_trader.get_account_equity() == 123.45


def test_features_to_array_shape():
    feat = {f: 1.0 for f in R.FEATURE_ORDER}
    arr = R.features_to_array(feat)
    assert arr.shape == (1, 46)
    assert arr.dtype == np.float32


def test_features_to_array_none():
    assert R.features_to_array(None) is None
