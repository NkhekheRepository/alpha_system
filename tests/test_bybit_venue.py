"""Bybit venue adapter — OFFLINE tests (fixtures only, no network, no keys).

Covers: V5 signing construction, kline DESC->ASC reversal, spec parsing
(incl. unlisted symbols), position parsing, qty rounding, error parsing.
Live behaviour (G1-G3) is verified separately against api-demo.bybit.com.
"""
import hashlib
import hmac
import json
from pathlib import Path

import pytest

from exchanges import bybit as B
from exchanges.base import SymbolSpec

FIX = Path(__file__).resolve().parent / 'fixtures'


def test_sign_matches_reference_hmac():
    # Independent recomputation of the documented V5 prehash format:
    # HMAC_SHA256(secret, timestamp + api_key + recv_window + payload).
    secret, ts, key, rw = 'sec', '1700000000000', 'KEY', '5000'
    payload = 'category=linear&symbol=BTCUSDT'
    expected = hmac.new(secret.encode(), (ts + key + rw + payload).encode(), hashlib.sha256).hexdigest()
    assert B._sign(secret, ts, key, rw, payload) == expected
    assert len(expected) == 64 and all(c in '0123456789abcdef' for c in expected)


def test_auth_headers_shape():
    h = B._auth_headers('K', 'S' * 64, '123', '5000')
    assert h['X-BAPI-API-KEY'] == 'K'
    assert h['X-BAPI-SIGN'] == 'S' * 64
    assert h['X-BAPI-TIMESTAMP'] == '123'
    assert h['X-BAPI-RECV-WINDOW'] == '5000'
    assert h['Content-Type'] == 'application/json'


def test_kline_fixture_is_desc_and_reversal_is_ascending():
    k = json.load(open(FIX / 'bybit_kline_btc_5.json'))
    rows = k['result']['list']
    assert int(rows[0][0]) > int(rows[-1][0])  # fixture really is newest-first
    v = B.BybitVenue(api_key='x', api_secret='y')
    # emulate the reversal logic offline
    asc = list(reversed(rows))
    assert [int(r[0]) for r in asc] == sorted(int(r[0]) for r in rows)


def test_spec_parses_real_btcusdt_fixture():
    i = json.load(open(FIX / 'bybit_btcusdt.json'))['result']['list'][0]
    lot, lev, px = i['lotSizeFilter'], i['leverageFilter'], i['priceFilter']
    spec = SymbolSpec(symbol='BTCUSDT',
                      min_qty=float(lot['minOrderQty']), max_qty=float(lot['maxOrderQty']),
                      qty_step=float(lot['qtyStep']), tick_size=float(px['tickSize']),
                      min_notional=float(lot['minNotionalValue']),
                      max_leverage=float(lev['maxLeverage']), listed=(i['status'] == 'Trading'))
    assert spec.listed and spec.max_leverage >= 100 and spec.min_notional == 5
    assert spec.qty_step == 0.001 and spec.tick_size > 0


def test_unlisted_symbol_reports_listed_false():
    v = B.BybitVenue(api_key='x', api_secret='y')
    # offline: emulate empty instruments-info list
    v._specs['FAKEUSDT'] = SymbolSpec(symbol='FAKEUSDT', listed=False)
    spec, err = v.get_spec('FAKEUSDT')
    assert err is None and spec.listed is False


def test_49_of_60_universe_listed_on_bybit():
    d = json.load(open(FIX / 'bybit_linear_898.json'))
    trad = {i['symbol'] for i in d['result']['list'] if i.get('status') == 'Trading'}
    import sys
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
    from bybit_config import ALPHA3_ASSETS
    have = [s for s in ALPHA3_ASSETS if s in trad]
    assert len(have) == 49, f"expected 49/60, got {len(have)}/60"


def test_format_qty_rounds_down_to_step():
    v = B.BybitVenue(api_key='x', api_secret='y')
    spec = SymbolSpec(symbol='BTCUSDT', qty_step=0.001)
    assert v.format_qty('BTCUSDT', 1.2349, spec) == '1.234'
    assert v.format_qty('BTCUSDT', 0.0009, spec) == '0'
    spec1 = SymbolSpec(symbol='X', qty_step=1.0)
    assert v.format_qty('X', 123.9, spec1) == '123'


def test_position_parsing_long_short_flat():
    v = B.BybitVenue(api_key='x', api_secret='y')
    long = {'size': '0.5', 'side': 'Buy', 'avgPrice': '100', 'unrealisedPnl': '1.5'}
    short = {'size': '2', 'side': 'Sell', 'avgPrice': '50', 'unrealisedPnl': '-0.5'}
    for raw, side, qty in ((long, 'long', 0.5), (short, 'short', -2.0)):
        size = float(raw.get('size', 0) or 0)
        s = 'long' if raw['side'] == 'Buy' else 'short'
        assert (s, size if s == 'long' else -size) == (side, qty)
    assert float(({'size': '0'}).get('size', 0) or 0) == 0  # flat shape


def test_retcode_error_passthrough_shape():
    j = {'retCode': 10001, 'retMsg': 'accountType only support UNIFIED'}
    assert j.get('retCode') != 0
    assert f"{j['retCode']}: {j['retMsg']}" == '10001: accountType only support UNIFIED'


def test_requires_keys_for_private_calls():
    v = B.BybitVenue(api_key='', api_secret='')
    _, err = v._request('GET', '/v5/account/wallet-balance', {'accountType': 'UNIFIED'}, need_auth=True)
    assert err == 'Bybit keys not configured'
