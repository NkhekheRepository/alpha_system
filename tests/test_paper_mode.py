"""Paper-only mode must never touch the venue.

Regression (2026-10-13): with BINANCE_DEMO_LIVE=false the runner was switched to
paper-only. The exit path called close_live_position() UNCONDITIONALLY, so on every
barrier the runner asked Bybit to reduce a position that does not exist there,
got "venue position unknown", and `continue`d WITHOUT booking the paper trade.
Exits would silently never book and the book would stall at MAX_OPEN_POSITIONS.
"""
import pytest

import alpha3_dry_runner as R

SINGLE = "BTCUSDT"


def _state():
    return {
        "capital": 100.0, "start_capital": 100.0, "equity": 100.0,
        "total_trades": 0, "total_wins": 0, "total_losses": 0,
        "consecutive_losses": 0, "cooldown_remaining": 0,
        "open_positions": {}, "trades": [], "price_history": {},
        "peak_equity": 100.0, "effective_equity": 100.0,
        "trading_enabled": True, "kill_armed": False,
    }


@pytest.fixture(autouse=True)
def paper_only(monkeypatch):
    monkeypatch.setattr(R, "DEMO_LIVE", False)
    monkeypatch.setattr(R, "TESTNET_LIVE", False)
    monkeypatch.setattr(R, "USE_LIVE", False)
    monkeypatch.setattr(R, "LIVE_VENUE_MODE", False)
    monkeypatch.setattr(R, "VENUE_TPSL_ENABLED", False, raising=False)
    monkeypatch.setattr(R, "ASSETS", [SINGLE])
    monkeypatch.setattr(R, "momentum_direction", lambda ph: None)
    monkeypatch.setattr(R, "get_orderbook", lambda s: None)


def test_paper_exit_never_calls_the_venue(monkeypatch):
    calls = []
    monkeypatch.setattr(R, "close_live_position", lambda s: (calls.append(s), (None, None))[1])
    monkeypatch.setattr(R, "venue_holds", lambda s: (calls.append(s), (True, None))[1])
    monkeypatch.setattr(R, "realized_for_symbol", lambda s, t: (calls.append(s), (None, None))[1])
    monkeypatch.setattr(R, "reconcile_live_performance", lambda st: calls.append("recon"))

    state = _state()
    state["open_positions"][SINGLE] = {
        "symbol": SINGLE, "direction": "long", "entry_price": 100.0, "quantity": 1.0,
        "notional": 100.0, "age": 1, "tp_price": 102.0, "sl_price": 98.5,
        "entry_time": "2026-01-01T00:00:00",
    }
    monkeypatch.setattr(R, "get_ohlcv", lambda s: {
        "open": 100, "high": 102.5, "low": 100, "close": 102.0,
        "volume": 1.0, "close_time": 700000})

    R.run_cycle(state, meta_model=None)

    assert calls == [], f"paper mode contacted the venue: {calls}"
    assert len(state["trades"]) == 1, "paper trade must book on barrier hit"
    assert state["trades"][0]["reason"] == "TP"
    assert SINGLE not in state["open_positions"]


def test_paper_mode_does_not_reconcile_venue_pnl(monkeypatch):
    """Venue equity must never overwrite the simulated book."""
    monkeypatch.setattr(R, "reconcile_live_performance", lambda st: {"error": "must not run"})
    state = _state()
    R.run_cycle(state, meta_model=None)
    assert state["equity"] == 100.0
    assert "realized_pnl" not in state
