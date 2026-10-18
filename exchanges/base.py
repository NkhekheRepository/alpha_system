"""Venue interface — every exchange adapter implements Venue.

All quantities are in CONTRACTS (base-asset units for linear USDT perps,
identical to Binance `quantity`). Prices are quote-currency floats.
Methods return (result_dict_or_None, error_str_or_None) unless noted —
the same contract demo_trader.py established, so runner call sites barely move.
"""
from dataclasses import dataclass, field
from typing import Dict, List, Optional, Tuple


@dataclass
class SymbolSpec:
    symbol: str
    min_qty: float = 0.0
    max_qty: float = 1e12
    qty_step: float = 1.0
    tick_size: float = 0.01
    min_notional: float = 5.0
    max_leverage: float = 20.0
    listed: bool = True  # False -> venue does not trade this symbol at all


@dataclass
class Position:
    symbol: str
    side: str            # 'long' | 'short' | 'flat'
    qty: float           # signed contracts (+long / -short), 0 when flat
    entry_price: float = 0.0
    unrealised_pnl: float = 0.0


@dataclass
class KlineBar:
    open_time: int
    open: float
    high: float
    low: float
    close: float
    volume: float
    close_time: int


class Venue:
    name = 'base'

    # -- market data (keyless on both venues) --
    def get_klines(self, symbol: str, interval: str = '1m', limit: int = 201) -> Tuple[Optional[List[dict]], Optional[str]]:
        """Recent klines ASCENDING by time; each dict has
        open_time/open/high/low/close/volume/close_time. Returns (bars, err)."""
        raise NotImplementedError

    def get_price(self, symbol: str) -> Tuple[Optional[float], Optional[str]]:
        """Last price. Returns (price, err)."""
        raise NotImplementedError

    def get_spec(self, symbol: str) -> Tuple[Optional[SymbolSpec], Optional[str]]:
        """Lot/leverage/notional limits; listed=False when absent on venue."""
        raise NotImplementedError

    # -- account (keys required) --
    def get_balance_usdt(self) -> Tuple[Optional[float], Optional[str]]:
        """Available USDT. Returns (balance, err)."""
        raise NotImplementedError

    def get_equity_usdt(self) -> Tuple[Optional[float], Optional[str]]:
        """Total equity incl. unrealised PnL. Returns (equity, err)."""
        raise NotImplementedError

    def get_position(self, symbol: str) -> Tuple[Position, Optional[str]]:
        """Signed position for one symbol (flat when none)."""
        raise NotImplementedError

    def set_leverage(self, symbol: str, leverage: float) -> Tuple[Optional[dict], Optional[str]]:
        """Set leverage; returns ACTUAL leverage granted (venues clamp)."""
        raise NotImplementedError

    def place_market_order(self, symbol: str, side: str, qty: float, reduce_only: bool = False) -> Tuple[Optional[dict], Optional[str]]:
        """Market order. side in ('BUY','SELL'). Returns (order, err)."""
        raise NotImplementedError

    def set_tpsl(self, symbol: str, tp_price: float, sl_price: float) -> Tuple[Optional[dict], Optional[str]]:
        """Attach full-position TP+SL that survives runner death."""
        raise NotImplementedError

    def cancel_tpsl(self, symbol: str) -> Tuple[Optional[dict], Optional[str]]:
        """Remove TP/SL protection for a symbol."""
        raise NotImplementedError

    def close_position(self, symbol: str) -> Tuple[Optional[dict], Optional[str]]:
        """Market-close the full live position (reduce-only)."""
        raise NotImplementedError

    # -- qty math (pure, venue-aware) --
    def format_qty(self, symbol: str, qty: float, spec: Optional[SymbolSpec] = None) -> str:
        """Round DOWN to qty_step; returns decimal string for the wire."""
        raise NotImplementedError
