"""Venue factory — EXCHANGE=bybit (default for the cutover) or binance (legacy)."""
import os

from .base import KlineBar, Position, SymbolSpec, Venue
from .bybit import BybitVenue

__all__ = ['KlineBar', 'Position', 'SymbolSpec', 'Venue', 'BybitVenue', 'get_venue']


def get_venue(name: str = '') -> Venue:
    which = (name or os.environ.get('EXCHANGE', 'bybit')).lower()
    if which == 'bybit':
        return BybitVenue()
    raise ValueError(f"unknown venue {which!r} (expected 'bybit')")
