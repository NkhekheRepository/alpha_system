#!/usr/bin/env python3
"""ALPHA 3 DRY MODE RUNNER - triple-barrier paper (testnet spot, 5m cadence).

Engine: Alpha 3 / Alpha 1% clone — 10 assets (ALPHA3_ASSETS + ZEC, 5m polls),
momentum-K60 direction, H=100 hold, TP 3% / SL 1.5% market
barriers every poll, TIMEOUT at bar 100. Staking: 3% equity per trade (POS_PCT=0.03, compounding, no leverage)
on a 100 USDT synthetic base; barriers sourced from TB_CONFIG (alpha_1percent
parity: 2%/2%, vol flags). Matches alpha_3.py simulation energy & frequency
(5m candles, 50-min momentum window). Telegram bot is the main remote control
(state -> alpha3_live_state.json, commands <- alpha3_cmd.json).

Credibility: real-market resolution only — no synthetic flip.
Exchange: testnet spot (testnet.binance.vision/api/v3) when BINANCE_USE_TESTNET=true.
"""

import sys, os, json, csv, time, signal, argparse, tempfile
from pathlib import Path
from datetime import datetime, timedelta
from typing import Dict
import requests
import joblib
import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
sys.path.insert(0, str(Path(__file__).resolve().parent.parent / 'nkhekhe_quant_core'))
sys.path.insert(0, str(Path(__file__).resolve().parent))
from notify import send_message
from rate_limiter import rate_limited_request
try:
    from audit import log_event
except Exception:
    log_event = lambda *a, **k: None  # no-op if audit unavailable
try:
    from scripts.meta_features import compute_orderbook_features_at_index, time_features_from_epoch
except Exception:
    def compute_orderbook_features_at_index(*a, **k):
        return None
    def time_features_from_epoch(open_time_ms):
        raise ValueError("time_features_from_epoch unavailable (scripts.meta_features import failed)")

DEMO_LIVE = os.environ.get('BINANCE_DEMO_LIVE', 'true').lower() in ('1','true','yes','on')
_DEMO_IMPORT_ERR = None
place_market_order = None
place_limit_order = None
set_leverage_all = None
set_leverage = None
if DEMO_LIVE:
    try:
        from exchanges.compat import place_market_order, place_limit_order, set_leverage_all, set_leverage
    except Exception as e:
        import traceback as _tb
        _DEMO_IMPORT_ERR = f"{e}\n{_tb.format_exc()}"
        DEMO_LIVE = False

# Parallel testnet leg RETIRED on the Bybit cutover (2026-10-11): Bybit has a
# single demo (api-demo.bybit.com), so the dual demo+testnet hedge no longer
# exists. TESTNET_* compat names still alias the same venue for import
# compatibility, but this flag stays False so no second leg ever places.
TESTNET_LIVE = False
place_testnet_market_order = None
set_testnet_leverage_all = None


def _notify(text):
    try:
        send_message(text, bot='alpha2')
    except Exception:
        pass

def _place_live_market(symbol, side, qty, reduce_only=False):
    """Place live market order on the venue. Returns (res, err, None, None) —
    the trailing pair preserves the old 4-tuple unpacking at call sites
    (the retired parallel leg is always None)."""
    demo_res = demo_err = None
    if DEMO_LIVE:
        try:
            demo_res, demo_err = place_market_order(symbol, side, qty, reduce_only=reduce_only)
        except Exception as e:
            demo_err = str(e)
    return (demo_res, demo_err, None, None)


def _close_live_position(symbol):
    """Close the *actual* live position(s) by querying venue state.
    Derives side/qty from the real position (SELL if long, BUY if short) and
    uses reduce_only so the order never increases size. Handles positions
    larger than market max by chunking into max-sized reduce-only orders.
    Returns (res, err, None, None) of the last chunk (4-tuple kept for the
    old unpack sites; parallel leg retired on the Bybit cutover)."""
    import math, time
    demo_res = demo_err = None
    # Venue — chunk if needed (refetch each iteration for accuracy)
    if DEMO_LIVE:
        try:
            from exchanges.compat import get_demo_position, get_symbol_filters
            filt = get_symbol_filters(symbol)
            mmax = float(filt.get('marketMaxQty', filt.get('maxQty', '1000000')))
            last_res = last_err = None
            for _ in range(10):  # safety cap 10 chunks
                amt = get_demo_position(symbol)
                if abs(amt) < 1e-9:
                    last_err = None
                    break
                side = 'SELL' if amt > 0 else 'BUY'
                chunk = min(abs(amt), mmax)
                last_res, last_err = place_market_order(symbol, side, chunk, reduce_only=True)  # type: ignore
                if last_err is not None:
                    break
                time.sleep(0.25)
            demo_res, demo_err = last_res, last_err
            if demo_res is None and demo_err is None:
                demo_err = None  # already flat
        except Exception as e:
            demo_err = str(e)
    return (demo_res, demo_err, None, None)


# Venue-side TP/SL (2026-10-13). When enabled, exits are attached AT THE
# EXCHANGE so they fire the instant the barrier is touched instead of on the
# runner's next poll. Measured cost of runner-only exits (QUSDT
# 2026-10-14): barrier detected 04:31:39, venue had already moved; real
# fill +2.2% vs the +3.0% booked, and the runner's market close landed
# seconds-to-minutes after the trigger. Protected by ALPHA3_VENUE_TPSL so it
# can be rolled back without a code change.
# LIVE-ONLY: the exchange owns exits, so TP/SL is ON by default for live runs.
# Set ALPHA3_VENUE_TPSL=false to roll back to the runner-side barrier poll.
# Resolved lazily (LIVE_VENUE_MODE is defined further down this module).
def venue_tpsl_enabled():
    raw = os.environ.get('ALPHA3_VENUE_TPSL', '').strip().lower()
    if raw in ('0', 'false', 'no', 'off'):
        return False
    if raw in ('1', 'true', 'yes', 'on'):
        return True
    return bool(globals().get('LIVE_VENUE_MODE'))

_VENUE_POS_CACHE = {'ts': 0.0, 'data': None}

def _venue_positions(ttl=15.0):
    """Our universe's venue positions, cached briefly (one API call/TTL)."""
    now = time.time()
    if _VENUE_POS_CACHE['data'] is not None and (now - _VENUE_POS_CACHE['ts']) < ttl:
        return _VENUE_POS_CACHE['data']
    try:
        res, err = VENUE._request('GET', '/v5/position/list',
                                  {'category': 'linear', 'settleCoin': 'USDT'},
                                  need_auth=True)
    except Exception as e:
        return {'__error__': f'{type(e).__name__}: {e}'}
    if err:
        return {'__error__': err}
    out = {}
    for p in (res.get('list') or []):
        sym = p.get('symbol')
        if sym not in ASSETS:
            continue
        try:
            out[sym] = float(p.get('size', 0) or 0)
        except (TypeError, ValueError):
            out[sym] = 0.0
    _VENUE_POS_CACHE['ts'] = now
    _VENUE_POS_CACHE['data'] = out
    return out

def venue_holds(symbol):
    """(held: bool, err_or_None). err set => UNKNOWN, never assume flat."""
    snap = _venue_positions()
    if '__error__' in snap:
        return False, snap['__error__']
    try:
        return float(snap.get(symbol, 0.0) or 0.0) > 0, None
    except (TypeError, ValueError):
        return False, 'position parse error'

def close_live_position(symbol):
    """Close the live position if — and only if — the venue still holds it.

    PHASE 1 double-close guard: with venue-side TP/SL attached, the exchange
    can close the position between two runner cycles. Placing a reduce-only
    market close against an already-flat book is rejected by the venue AND
    would book a phantom close. Returns the 4-tuple (res, err, _, _) so it drops
    into the legacy unpack sites unchanged."""
    held, herr = venue_holds(symbol)
    if herr:
        # UNKNOWN — do not fire blind. Report; the next cycle retries.
        return None, f'venue position unknown: {herr}', None, None
    if not held:
        return {'symbol': symbol, 'closed': False, 'reason': 'venue already flat'}, None, None, None
    res, err = _close_live_position(symbol)
    return res, err, None, None

def realized_for_symbol(symbol, since_ms=0):
    """Venue-truth realized P&L for one symbol since `since_ms` (post-fee).

    PHASE 4: this is what a close should be BOOKED at. Barrier arithmetic
    books the trigger price, which the venue rarely fills."""
    try:
        res, err = VENUE._request('GET', '/v5/execution/list',
                                  {'category': 'linear', 'symbol': symbol,
                                   'limit': 50}, need_auth=True)
    except Exception as e:
        return None, f'{type(e).__name__}: {e}'
    if err:
        return None, err
    try:
        from exchanges.pnl import parse_executions, summarize
        rows = [r for r in (res.get('list') or [])
                if r.get('symbol') == symbol and int(r.get('execTime', 0) or 0) >= int(since_ms or 0)]
        s = summarize(parse_executions(rows))
        return {'net_pnl': float(s['net_pnl']), 'trips': int(s['n_closed']),
                'wins': int(s['wins']), 'fees': float(s['fees']),
                'trips_detail': s['trips']}, None
    except Exception as e:
        return None, f'pnl parse: {type(e).__name__}: {e}'


def check_commands(state):
    try:
        # External one-way kill trigger (flag file created by any process / human)
        if KILL_FILE.exists() and not state.get('kill_armed', False):
            engage_kill_switch(state)
        if CMD_FILE.exists():
            action = json.loads(CMD_FILE.read_text()).get('action')
            ts = datetime.utcnow().strftime('%H:%M:%S')
            if action == 'stop' and state.get('trading_enabled', True):
                state['trading_enabled'] = False
                print(f"  [{ts}] TRADING PAUSED via Telegram")
                _notify("\U0001F534 <b>TRADING PAUSED</b> - Alpha 3%: no new entries. Open positions still resolve.")
                try: log_event("alpha3", "trading_paused", {"via": "telegram"})
                except Exception: pass
            elif action == 'start' and not state.get('trading_enabled', True):
                state['trading_enabled'] = True
                print(f"  [{ts}] TRADING RESUMED via Telegram")
                _notify("\U0001F7E2 <b>TRADING RESUMED</b> - Alpha 3% active.")
                try: log_event("alpha3", "trading_resumed", {"via": "telegram"})
                except Exception: pass
            elif action == 'kill' and not state.get('kill_armed', False):
                engage_kill_switch(state)
            elif action == 'disarm' and state.get('kill_armed', False):
                disarm_kill_switch(state)
            CMD_FILE.unlink()
    except Exception:
        pass


def _flatten_positions(state):
    """Close ALL open positions, booking each as a realized trade.

    Shared by the human kill switch and graceful shutdown. Does NOT arm the kill
    switch and resets the circuit-breaker counters — a deliberate human close (or
    a shutdown) must not be punished by an extra cooldown. Returns
    (closed, kill_pnl, symbols).
    """
    closed = 0
    kill_pnl = 0.0
    symbols = []
    for s in list(state.get('open_positions', {}).keys()):
        pos = state['open_positions'][s]
        direction = pos.get('direction', 'long')
        entry = pos.get('entry_price', 0.0)
        qty = pos.get('quantity', 0.0)
        try:
            exit_p = get_price(s) or entry
        except Exception:
            exit_p = entry
        if direction == 'long':
            pct = (exit_p - entry) / entry if entry else 0.0
            pnl_d = qty * (exit_p - entry)
        else:
            pct = (entry - exit_p) / entry if entry else 0.0
            pnl_d = qty * (entry - exit_p)
        fee = qty * (entry + exit_p) * FEE_RATE
        pnl_d -= fee
        kill_pnl += pnl_d
        state['capital'] += pnl_d
        state['equity'] = state['capital']
        state['total_trades'] += 1
        if pnl_d > 0:
            state['total_wins'] += 1
        else:
            state['total_losses'] += 1
        trade = {
            'symbol': s, 'direction': direction,
            'entry_price': entry, 'exit_price': exit_p,
            'resolve': 'market', 'pnl_pct': pct,
            'pnl_dollars': pnl_d, 'reason': 'KILL',
            'entry_time': pos.get('entry_time'),
            'exit_time': datetime.utcnow().isoformat(),
        }
        state['trades'].append(trade)
        log_trade(trade, state)
        if DEMO_LIVE or TESTNET_LIVE:
            try:
                from exchanges.compat import cancel_algo_orders
                if DEMO_LIVE:
                    cancel_algo_orders(s)
                close_live_position(s)  # guarded: skips if venue already flat
            except Exception as e:
                _notify(f"⚠️ Kill close {s} failed: {e}")
        del state['open_positions'][s]
        closed += 1
        symbols.append(s)
        _notify(f"{'🟢' if pnl_d > 0 else '🔴'} <b>KILL CLOSE {s} {direction.upper()}</b> "
                f"PnL {pct:+.2%} (${pnl_d:+,.2f})")
    state['peak_equity'] = max(state.get('peak_equity', state['equity']), state['equity'])
    dd = (state['peak_equity'] - state['equity']) / state['peak_equity'] if state['peak_equity'] else 0.0
    state['max_drawdown'] = max(state.get('max_drawdown', 0.0), dd)
    # A human kill / shutdown is a deliberate reset: clear the circuit breaker so
    # trading can resume cleanly afterward (do not double-penalize the operator).
    state['consecutive_losses'] = 0
    state['cooldown_remaining'] = 0
    return closed, kill_pnl, symbols


def engage_kill_switch(state):
    """HUMAN-IN-THE-LOOP kill: close ALL open positions exactly once, then COOL.

    Each closed position is BOOKED (PnL realized into equity + trade log) and the
    aggregate kill PnL / metrics are written to the kill ledger. The runner keeps
    running (monitoring / status) but opens no new trades until /disarm.
    """
    ts = datetime.utcnow().strftime('%H:%M:%S')
    equity_before = float(state.get('equity', state.get('capital', CAP)))
    closed, kill_pnl, symbols = _flatten_positions(state)
    state['kill_armed'] = True
    state['trading_enabled'] = False
    equity_after = float(state.get('equity', state['capital']))
    _write_kill_ledger(state, equity_before, equity_after, kill_pnl, closed, symbols)
    if closed:
        _notify(f"🛑 <b>KILL SWITCH ENGAGED</b> — Alpha 3%: {closed} position(s) CLOSED (once), "
                f"kill PnL ${kill_pnl:+,.2f}. Runner in COOL. Send /disarm to re-arm.")
    else:
        _notify(f"🛑 <b>KILL SWITCH ENGAGED</b> — Alpha 3%: no open positions. Runner in COOL.")
    print(f"  [{ts}] KILL SWITCH ENGAGED — {closed} closed, kill PnL ${kill_pnl:+,.2f}, runner COOL")
    try: log_event("alpha3", "kill_switch_engaged", {"closed": closed, "kill_pnl": round(kill_pnl, 2), "equity_after": round(equity_after, 2)})
    except Exception: pass


def _write_kill_ledger(state, equity_before, equity_after, kill_pnl, closed, symbols):
    """Persist every kill engagement: PnL captured, metrics, context."""
    new = not KILL_LOG.exists()
    with open(KILL_LOG, 'a', newline='') as fh:
        w = csv.writer(fh)
        if new:
            w.writerow(['time', 'equity_before', 'equity_after', 'kill_pnl_total',
                        'n_closed', 'symbols', 'best_return_pct', 'worst_drawdown_pct',
                        'total_trades', 'win_rate'])
        wr = 100 * state['total_wins'] / state['total_trades'] if state['total_trades'] else 0.0
        w.writerow([datetime.utcnow().isoformat(), f"{equity_before:.2f}", f"{equity_after:.2f}",
                    f"{kill_pnl:.2f}", closed, "|".join(symbols),
                    f"{state.get('best_return_pct', 0.0) * 100:.2f}",
                    f"{state.get('worst_drawdown_pct', 0.0) * 100:.2f}",
                    state['total_trades'], f"{wr:.1f}"])


def disarm_kill_switch(state):
    """Re-arm after a human kill: clear the cool flag and resume trading."""
    state['kill_armed'] = False
    state['trading_enabled'] = True
    _notify("🟢 <b>KILL SWITCH DISARMED</b> — Alpha 3% trading re-enabled.")
    print(f"  KILL SWITCH DISARMED — trading re-enabled")
    try: log_event("alpha3", "kill_switch_disarmed", {})
    except Exception: pass


def _track_best_worst(state, effective):
    """Machine-in-the-loop visibility: track peak return and worst drawdown."""
    base = state.get('start_capital', CAP) or CAP
    ret = (effective - base) / base if base else 0.0
    state['best_return_pct'] = max(state.get('best_return_pct', 0.0), ret)
    peak = state.get('peak_equity', effective) or effective
    dd = (peak - effective) / peak if peak else 0.0
    state['worst_drawdown_pct'] = max(state.get('worst_drawdown_pct', 0.0), dd)


def check_daily_summary(state):
    now = datetime.utcnow()
    last = state.get('last_daily_summary')
    if last is None:
        state['last_daily_summary'] = now.isoformat()
        return False
    try:
        last_dt = datetime.fromisoformat(last)
        hours = (now - last_dt).total_seconds() / 3600
        if hours >= 24:
            state['last_daily_summary'] = now.isoformat()
            return True
    except Exception:
        pass
    return False

DATA_DIR = Path(__file__).resolve().parent / 'dry_data'
STATE_FILE = DATA_DIR / 'alpha3_state.json'
TRADE_LOG = DATA_DIR / 'alpha3_trades.csv'
EQUITY_LOG = DATA_DIR / 'alpha3_equity.csv'
CMD_FILE = DATA_DIR / 'alpha3_cmd.json'
KILL_FILE = DATA_DIR / 'alpha3_kill.flag'
KILL_LOG = DATA_DIR / 'alpha3_kill_log.csv'
FLATTEN_ON_SHUTDOWN = True  # systemctl stop / SIGTERM flattens all open positions

from bybit_config import ALPHA3_ASSETS, ALPHA3_GROUP, BYBIT_BASE, BYBIT_IS_LIVE
USE_LIVE = BYBIT_IS_LIVE  # live real-money gate (BYBIT_LIVE=true, BYBIT_DEMO unset); else paper
from exchanges.compat import venue as _venue
ASSETS = ALPHA3_ASSETS
VENUE = _venue()
INTERVAL = 10  # 10s POLL cadence (loop sleep + feature/price refresh only) — NOT a bar size
BAR_SEC = 60   # price_history holds 1-MINUTE klines. K, H and WARMUP are BAR counts
               # (momentum reads closes[-K:], WARMUP=len(history)>=110). Hold age MUST
               # be counted in bars. It was divided by INTERVAL (poll seconds) instead,
               # so live holds were capped at H*10s = 16.7 min against a model trained
               # on 100-minute labels -> 76% TIMEOUT, TP-hit 0.048 vs 0.435 claimed,
               # -22.6% live. Fixed 2026-10-13; do not reintroduce.

# Shared-account guard: when true, reconcile NEVER closes or opens positions and
# NEVER cancels algo orders — it only reports drift to Telegram/logs. This runner
# may share a live Binance account with other strategies, so auto-sweeps could
# close someone else's position. Bot's own entries/exits still place real orders.
SHARED_ACCOUNT = os.getenv('ALPHA3_SHARED_ACCOUNT', 'false').lower() in ('1', 'true', 'yes', 'on')

K = 60
H = 50000
WARMUP = 200  # 200 bars >= compute_meta_features idx-199 floor; H (hold horizon) is decoupled so entries keep running
MAX_CONSEC = 20  # user decision 2026-11-21: breaker after 20 consecutive losses
COOLDOWN = 50
MAX_OPEN_POSITIONS = 10  # user decision 2026-11-21: more concurrency, staking unchanged
CAP = 10.0
STAKE_PCT = 0.12
STAKE_PCT_TESTNET = 0.12
LEVERAGE = 20.0
LEV_OVERRIDE = {
    'ARKUSDT': 10,
    'BULLAUSDT': 10,
    'KOMAUSDT': 10,
    'BEATUSDT': 10,
    'HEIUSDT': 10,
    'ZESTUSDT': 10,
    'AINUSDT': 10,
    'MYXUSDT': 10,
    'EVAAUSDT': 10,
}
FEE_RATE = 0.00055  # 0.055% taker fee per fill (Bybit linear USDT perp) — fee = qty*(entry+exit)*FEE_RATE = 0.11% round-trip
WIN_PCT = 0.08
LOSS_PCT = -0.04  # -4% stop-loss (user decision 2026-11-18); artifact metadata updated without retraining

# Meta-labeler config
META_LABELER_PATH = Path(__file__).resolve().parent / 'models/meta_labeler.joblib'
META_THRESHOLD = 0.67  # user decision 2026-10-12 (from 0.65); sweep prec 0.586 [0.579,0.592] clears BE 0.346, n=21.7k; flow ~6x lower (~7 trades/day)

# Orderbook cache for microstructure features
_orderbook_cache = {}  # {symbol: {'bookTicker': {...}, 'depth': [...], 'ts': timestamp}}

def get_orderbook(symbol):
    # Retired on the Bybit cutover: the cycle passes ob=None already
    # (_fetch_one returns None) and the model drops ob keys at
    # FEATURE_ORDER[:36]. Kept as a stub so historical call sites survive.
    return None


def load_meta_labeler():
    try:
        model_data = joblib.load(META_LABELER_PATH)
        config = model_data.get('config', {})
        expected = {
            'K': K,
            'H': H,
            'TP_PCT': WIN_PCT,
            'SL_PCT': LOSS_PCT,
            'FEE_RATE': FEE_RATE,
        }
        for key, value in expected.items():
            if config.get(key) != value:
                raise ValueError(f"model config {key}={config.get(key)!r} != runtime {value!r}")
        if list(model_data.get('features', [])) != FEATURE_ORDER[:36]:
            raise ValueError("model feature order does not match runtime feature order")
        if set(config.get('HOLDINGS', [])) != set(ASSETS):
            raise ValueError("model training universe does not match runtime universe")
        artifact_threshold = float(model_data.get('threshold', 0.0))
        if not 0.5 <= artifact_threshold <= 0.9:
            raise ValueError(f"invalid model artifact threshold: {artifact_threshold}")
        return (model_data['model'], META_THRESHOLD, model_data['features'])
    except Exception as e:
        print(f"  [meta-labeler] Failed to load: {e}")
        raise SystemExit(2)


def features_to_model_array(feat_dict, model_order):
    """Build the inference array using ONLY the model's training columns.

    feat_dict carries 46 keys (36 trained + 10 live-only orderbook); the
    model was trained on 36. Selecting model_order keeps train/serve aligned
    and drops the NaN orderbook keys that previously vetoed every vote.
    Returns None if feat_dict is None or any training column is missing/NaN.
    """
    if feat_dict is None or not model_order:
        return None
    vals = [feat_dict.get(f, np.nan) for f in model_order]
    arr = np.array(vals, dtype=np.float32).reshape(1, -1)
    if np.any(np.isnan(arr)):
        bad = [f for f, v in zip(model_order, vals) if v is None or (isinstance(v, float) and np.isnan(v))]
        print(f"  FEATURE-INCOMPLETE: NaN in {bad} — no prediction (fail-open skip)")
        return None
    return arr


# Feature computation for meta-labeler (must match training exactly)
def _rolling_mean(x, w):
    out = np.full(len(x), np.nan)
    cs = np.cumsum(np.insert(x, 0, 0))
    out[w-1:] = (cs[w:] - cs[:-w]) / w
    return out


def _rolling_std(x, w):
    out = np.full(len(x), np.nan)
    cs = np.cumsum(x)
    cs2 = np.cumsum(x**2)
    for i in range(w-1, len(x)):
        s = cs[i] - (cs[i-w] if i >= w else 0)
        s2 = cs2[i] - (cs2[i-w] if i >= w else 0)
        mean = s / w
        var = s2 / w - mean**2
        out[i] = np.sqrt(max(var, 0))
    return out


def _ema(x, span):
    alpha = 2 / (span + 1)
    ema = np.full(len(x), np.nan)
    ema[0] = x[0]
    for i in range(1, len(x)):
        ema[i] = alpha * x[i] + (1 - alpha) * ema[i-1]
    return ema


def compute_meta_features(closes, highs, lows, volumes, idx, ob_history=None, timestamps=None):
    """Compute all 36 features at bar index idx (no look-ahead).

    timestamps: bar OPEN epoch-ms array aligned with closes (REQUIRED — the old
    positional (idx % 1440) time encoding measured array position, not time,
    and froze to constants at serve time since live idx is pinned).
    """
    n = len(closes)
    if idx < 199 or idx >= n:
        return None
    if timestamps is None:
        raise ValueError("compute_meta_features requires timestamps (bar open epoch ms); positional time features are meaningless")
    c = closes[idx-199:idx+1]
    h = highs[idx-199:idx+1]
    l = lows[idx-199:idx+1]
    v = volumes[idx-199:idx+1]
    i = 199

    feat = {}

    # Momentum
    for w in [5, 10, 20, 50]:
        feat[f'ret_{w}'] = (c[i] - c[i-w]) / c[i-w]

    # RSI
    for period in [7, 14]:
        deltas = np.diff(c[i-period:i+1])
        gains = np.where(deltas > 0, deltas, 0.0)
        losses = np.where(deltas < 0, -deltas, 0.0)
        avg_gain = _ema(gains, period)[-1]
        avg_loss = _ema(losses, period)[-1]
        rs = avg_gain / (avg_loss + 1e-10)
        feat[f'rsi_{period}'] = 100 - (100 / (1 + rs))

    # MACD
    ema12 = _ema(c, 12)
    ema26 = _ema(c, 26)
    macd_line = ema12 - ema26
    signal_line = _ema(macd_line, 9)
    feat['macd'] = macd_line[-1] / c[-1]
    feat['macd_signal'] = signal_line[-1] / c[-1]
    feat['macd_hist'] = (macd_line[-1] - signal_line[-1]) / c[-1]

    # Volatility
    for w in [10, 20, 50]:
        feat[f'vol_{w}'] = np.std(c[i-w+1:i+1]) / c[i]

    # ATR (14)
    tr = np.zeros(len(c))
    tr[1:] = np.maximum(h[1:] - l[1:],
                         np.maximum(np.abs(h[1:] - c[:-1]),
                                    np.abs(l[1:] - c[:-1])))
    atr = _rolling_mean(tr, 14)[-1]
    feat['atr_14'] = atr / c[-1]

    # BB
    ma20 = np.mean(c[-20:])
    std20 = np.std(c[-20:])
    if std20 > 0 and ma20 > 0:
        upper = ma20 + 2 * std20
        lower = ma20 - 2 * std20
        feat['bb_pos'] = (c[-1] - lower) / (upper - lower)
        feat['bb_width'] = (upper - lower) / ma20
    else:
        feat['bb_pos'] = 0.5
        feat['bb_width'] = 0

    # Range/close pos
    hl = h[-1] - l[-1]
    feat['range_ratio'] = hl / c[-1] if c[-1] > 0 else 0
    feat['close_position'] = (c[-1] - l[-1]) / hl if hl > 0 else 0.5

    # Volume
    for w in [10, 20, 50]:
        ma = np.mean(v[-w:])
        feat[f'vol_ratio_{w}'] = v[-1] / ma if ma > 0 else 1
    ma50 = np.mean(v[-50:])
    feat['vol_spike'] = v[-1] / ma50 if ma50 > 0 else 1

    # Regime
    for w in [20, 50, 100, 200]:
        ma = np.mean(c[-w:])
        feat[f'price_vs_ma{w}'] = (c[-1] - ma) / ma if ma > 0 else 0

    # MA crosses
    ma20v = np.mean(c[-20:])
    ma50v = np.mean(c[-50:])
    ma100v = np.mean(c[-100:])
    feat['ma50_ma20_cross'] = (ma20v - ma50v) / ma50v if ma50v > 0 else 0
    feat['ma100_ma50_cross'] = (ma50v - ma100v) / ma100v if ma100v > 0 else 0

    # Trend slope
    ma50_vals = [np.mean(c[j-50:j]) for j in range(len(c)-20, len(c))]
    if len(ma50_vals) > 1 and ma50_vals[0] > 0:
        feat['trend_slope'] = (ma50_vals[-1] - ma50_vals[0]) / ma50_vals[0]
    else:
        feat['trend_slope'] = 0

    # Microstructure
    consec = 0
    if i > 0:
        sign = np.sign(c[i] - c[i-1])
        for j in range(i, max(0, i-20), -1):
            if j > 0 and np.sign(c[j] - c[j-1]) == sign:
                consec += 1
            else:
                break
        feat['consec_direction'] = consec * sign
    else:
        feat['consec_direction'] = 0

    feat['hh_streak_5'] = sum(1 for j in range(i-4, i+1) if h[j] > h[j-1])
    feat['ll_streak_5'] = sum(1 for j in range(i-4, i+1) if l[j] < l[j-1])

    d1 = c[-1] - c[-6]
    d2 = c[-6] - c[-11]
    feat['momentum_accel'] = (d1 - d2) / c[-1]

    # Time
    # Time features from the bar's REAL timestamp (epoch ms). Positional
    # (idx % 1440) encodings are banned: live idx is pinned at len(history)-1.
    tf = time_features_from_epoch(timestamps[idx])
    feat['hour_sin'] = tf['hour_sin']
    feat['hour_cos'] = tf['hour_cos']
    feat['dow_sin'] = tf['dow_sin']
    feat['dow_cos'] = tf['dow_cos']

    # Orderbook microstructure features (always present, NaN for historical data)
    feat['spread_bps'] = np.nan
    feat['imb_1'] = np.nan
    feat['imb_5'] = np.nan
    feat['depth_5'] = np.nan
    feat['depth_10'] = np.nan
    feat['vwap_mid_5'] = np.nan
    feat['kyle_lambda_5'] = np.nan
    feat['spread_roll_10'] = np.nan
    feat['imb_5_roll_20'] = np.nan
    feat['spread_bps_dup'] = np.nan

    # If orderbook history is available, compute actual values
    if ob_history is not None and len(ob_history) > idx:
        ob_feat = compute_orderbook_features_at_index(ob_history, idx)
        if ob_feat:
            feat.update(ob_feat)

    return feat


FEATURE_ORDER = [
    'ret_5', 'ret_10', 'ret_20', 'ret_50',
    'rsi_7', 'rsi_14',
    'macd', 'macd_signal', 'macd_hist',
    'vol_10', 'vol_20', 'vol_50',
    'atr_14', 'bb_pos', 'bb_width',
    'range_ratio', 'close_position',
    'vol_ratio_10', 'vol_ratio_20', 'vol_ratio_50', 'vol_spike',
    'price_vs_ma20', 'price_vs_ma50', 'price_vs_ma100', 'price_vs_ma200',
    'ma50_ma20_cross', 'ma100_ma50_cross', 'trend_slope',
    'consec_direction', 'hh_streak_5', 'll_streak_5', 'momentum_accel',
    'hour_sin', 'hour_cos', 'dow_sin', 'dow_cos',
    # Orderbook microstructure features (10) - NaN for training, live at inference
    'spread_bps', 'imb_1', 'imb_5', 'depth_5', 'depth_10',
    'vwap_mid_5', 'kyle_lambda_5', 'spread_roll_10', 'imb_5_roll_20',
    'spread_bps_dup',
]


def features_to_array(feat_dict):
    if feat_dict is None:
        return None
    return np.array([feat_dict.get(f, np.nan) for f in FEATURE_ORDER], dtype=np.float32).reshape(1, -1)


def default_state(base_equity=CAP):
    base = float(base_equity)
    if not np.isfinite(base) or base <= 0:
        raise ValueError("base_equity must be a positive finite number")
    return {
        'capital': base, 'equity': base, 'effective_equity': base,
        'peak_equity': base, 'max_drawdown': 0.0,
        'price_history': {}, 'open_positions': {}, 'trades': [],
        'daily_pnl': 0.0, 'consecutive_losses': 0, 'cooldown_remaining': 0,
        'total_trades': 0, 'total_wins': 0, 'total_losses': 0,
        'last_update': None, 'start_time': datetime.utcnow().isoformat(),
        'trading_enabled': True,
        'kill_armed': False,
        'best_return_pct': 0.0,
        'worst_drawdown_pct': 0.0,
        'start_capital': base, 'stake_pct': None, 'leverage': None,
        'banner': '',
    }


def load_state(stake_pct, leverage, base_equity=None):
    initial_equity = CAP if base_equity is None else float(base_equity)
    state = default_state(initial_equity)
    state['stake_pct'] = stake_pct
    state['leverage'] = leverage
    if STATE_FILE.exists():
        try:
            with open(STATE_FILE, 'r') as fh:
                saved = json.load(fh)
            if base_equity is not None and (saved.get('total_trades', 0) or saved.get('open_positions')):
                raise ValueError("base_equity cannot change an existing ledger")
            if saved.get('stake_pct') == stake_pct and saved.get('leverage') == leverage:
                state.update(saved)
            else:
                print(f"  [migrate] stake {saved.get('stake_pct')}->{stake_pct} lev {saved.get('leverage')}->{leverage} — preserving DB ({saved.get('total_trades',0)}t, ${saved.get('equity',0):.2f})")
                state.update(saved)
                state['stake_pct'] = stake_pct
                state['leverage'] = leverage
                try: log_event("alpha3", "stake_migrated", {"old_stake": saved.get('stake_pct'), "new_stake": stake_pct, "old_lev": saved.get('leverage'), "new_lev": leverage, "equity": round(saved.get('equity',0),2), "trades": saved.get('total_trades',0)})
                except Exception: pass
            state['consecutive_losses'] = 0
            state['cooldown_remaining'] = 0
            if abs(state['capital'] - state['equity']) > 1e-9:
                state['capital'] = state['equity']
            for _sym, _pos in state['open_positions'].items():
                if isinstance(_pos, dict) and 'age' not in _pos:
                    _pos['age'] = 0
            _base = state.get('start_capital', initial_equity) or initial_equity
            _peak = state.get('peak_equity', state.get('equity', initial_equity)) or initial_equity
            _best = (state.get('best_return_pct', 0.0)
                     if isinstance(state.get('best_return_pct'), (int, float)) else 0.0)
            state['best_return_pct'] = max(_best, (_peak - _base) / _base if _base else 0.0)
            _worst = (state.get('worst_drawdown_pct', 0.0)
                      if isinstance(state.get('worst_drawdown_pct'), (int, float)) else 0.0)
            state['worst_drawdown_pct'] = max(_worst, state.get('max_drawdown', 0.0))
        except ValueError:
            raise
        except Exception as e:
            print(f"  [load_state warn] {e}")
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    return state


LIVE_RECONCILE_INTERVAL = 60  # seconds between venue-truth equity refreshes
LIVE_VENUE_MODE = False  # set True in main() for live runs


def reconcile_live_performance(state, force=False):
    """Venue-truth equity for THIS strategy only.

    Added 2026-10-13. The account is SHARED — other strategies trade DOT/ORCA/
    RLC/WLD/W here — so account balance is NOT our performance metric. Paper
    P&L is likewise invalid (booked at barrier-DETECTION price; the venue
    fills later, sometimes with the opposite outcome: QUSDT paper=-1.5% SL vs
    live=+2.06%).

    Our equity is therefore:
        start_capital
        + realized P&L from OUR executions only, post-fee (order-aggregated FIFO)
        + unrealised P&L on OUR positions only
    Account balance is stored separately as context and never used as ours.
    """
    now = time.time()
    last = state.get('_last_live_reconcile_ts', 0)
    if not force and (now - last) < LIVE_RECONCILE_INTERVAL:
        return None
    state['_last_live_reconcile_ts'] = now
    try:
        from exchanges.pnl import parse_executions, summarize
    except Exception as e:
        return {'error': f'pnl module unavailable: {e}'}
    try:
        v = VENUE
        base_ts = int(state.get('pnl_baseline_ts', 0) or 0)
        res, err = v._request('GET', '/v5/execution/list',
                              {'category': 'linear', 'limit': 200}, need_auth=True)
        if err:
            return {'error': err}
        rows = res.get('list') or []
        ours = [r for r in rows
                if r.get('symbol') in ASSETS
                and int(r.get('execTime', 0) or 0) >= base_ts]
        fills = parse_executions(ours)
        # Defence in depth: filter again inside the P&L layer so a future
        # caller cannot accidentally include another strategy's fills.
        summ = summarize(fills, only=ASSETS)
        realized = float(summ['net_pnl'])

        # unrealised on OUR positions only (single call, filtered by symbol)
        unreal = 0.0
        n_open = 0
        pres, perr = v._request('GET', '/v5/position/list',
                                {'category': 'linear', 'settleCoin': 'USDT'},
                                need_auth=True)
        if not perr:
            for p in (pres.get('list') or []):
                if p.get('symbol') not in ASSETS:
                    continue
                try:
                    sz = float(p.get('size', 0) or 0)
                except (TypeError, ValueError):
                    sz = 0.0
                if sz > 0:
                    n_open += 1
                    try:
                        unreal += float(p.get('unrealisedPnl', 0) or 0)
                    except (TypeError, ValueError):
                        pass

        base = float(state.get('start_capital', state.get('capital', 0)) or 0)
        equity = base + realized + unreal
        state['realized_pnl'] = realized
        state['unrealized_pnl'] = unreal
        state['venue_closed_trips'] = int(summ['n_closed'])
        state['venue_wins'] = int(summ['wins'])
        state['venue_losses'] = int(summ['losses'])
        state['venue_fees'] = float(summ['fees'])
        state['venue_open_positions'] = n_open
        state['capital'] = equity
        state['equity'] = equity
        state['effective_equity'] = equity
        state['peak_equity'] = max(state.get('peak_equity', equity), equity)
        pk = state['peak_equity']
        dd = (pk - equity) / pk if pk else 0.0
        state['max_drawdown'] = max(state.get('max_drawdown', 0.0), dd)
        # account-level context (NOT our performance)
        try:
            bal, berr = v.get_balance_usdt()
            if not berr and bal is not None:
                state['account_balance'] = float(bal)
        except Exception:
            pass
        return {'realized': realized, 'unrealized': unreal, 'equity': equity,
                'trips': summ['n_closed'], 'wins': summ['wins'],
                'fees': summ['fees'], 'open': n_open}
    except Exception as e:
        return {'error': f'{type(e).__name__}: {e}'}


def sync_positions_from_venue(state, ts=''):
    """LIVE-ONLY (2026-10-13): the venue IS the position book.

    Replaces the paper ledger as the source of open positions. Every field the
    exit logic needs comes from Bybit position/list, so nothing is simulated:

        direction / quantity / entry_price  <- side, size, avgPrice
        age (bars)                          <- openTime vs now, in 1m bars
        barriers                            <- takeProfit / stopLoss

    A symbol is in state['open_positions'] iff the venue currently holds it.
    Anything else is dropped, which is why stale local legs cannot survive.
    """
    if not LIVE_VENUE_MODE:
        return {'skipped': 'live-only position sync not enabled'}
    try:
        res, err = VENUE._request('GET', '/v5/position/list',
                                  {'category': 'linear', 'settleCoin': 'USDT'},
                                  need_auth=True)
    except Exception as e:
        return {'error': f'{type(e).__name__}: {e}'}
    if err:
        # NEVER treat an API failure as "venue flat".
        return {'error': err}

    now_ms = int(time.time() * 1000)
    now = datetime.utcnow()
    venue_legs = {}
    for p in (res.get('list') or []):
        sym = p.get('symbol')
        if sym not in ASSETS:
            continue
        try:
            size = float(p.get('size', 0) or 0)
        except (TypeError, ValueError):
            size = 0.0
        if size <= 0:
            continue
        side = (p.get('side') or '').lower()
        direction = 'long' if side == 'buy' else 'short'
        try:
            entry = float(p.get('avgPrice', 0) or 0)
        except (TypeError, ValueError):
            entry = 0.0
        open_ms = int(p.get('openTime', 0) or 0)
        age_bars = int(max(0, now_ms - open_ms) // (BAR_SEC * 1000)) if open_ms else 0
        tp = 0.0
        sl = 0.0
        try:
            tp = float(p.get('takeProfit', 0) or 0)
            sl = float(p.get('stopLoss', 0) or 0)
        except (TypeError, ValueError):
            tp = sl = 0.0
        # Barriers are DERIVED, not inherited. The venue can carry a stale
        # stopLoss from an EARLIER position in this symbol (observed
        # 2026-10-13: EIGENUSDT inherited -4.02% instead of -1.5%, i.e. ~2.7x
        # the intended risk). Trust the venue's value only if it matches what
        # this entry implies; otherwise recompute and re-attach.
        exp_tp = entry * ((1 - WIN_PCT) if direction == 'short' else (1 + WIN_PCT))
        exp_sl = entry * ((1 + abs(LOSS_PCT)) if direction == 'short' else (1 + LOSS_PCT))

        def _matches(a, b, tol=0.004):
            if a <= 0 or b <= 0:
                return False
            return abs(a - b) <= tol * max(abs(a), abs(b))

        tp_ok = _matches(tp, exp_tp)
        sl_ok = _matches(sl, exp_sl)
        if (not tp_ok or not sl_ok) and entry > 0:
            stale = []
            if sl and not sl_ok:
                stale.append(f"SL {sl:,.6g} != {exp_sl:,.6g}")
            if tp and not tp_ok:
                stale.append(f"TP {tp:,.6g} != {exp_tp:,.6g}")
            if tp == 0 and sl == 0:
                stale.append("no venue barriers")
            print(f"  [{ts}] BARRIER-MISMATCH {sym}: {'; '.join(stale)} "
                  f"— using computed TP {exp_tp:,.6g} / SL {exp_sl:,.6g}")
            try:
                from exchanges.compat import set_tpsl
                _r, _e = set_tpsl(sym, exp_tp, exp_sl)
                if _e:
                    print(f"  [{ts}] BARRIER-REATTACH {sym} failed: {str(_e)[:80]}"
                          f" — local barrier poll is the only exit")
            except Exception as _ex:
                print(f"  [{ts}] BARRIER-REATTACH {sym} exception: {_ex}")
        venue_legs[sym] = {
            'symbol': sym, 'direction': direction, 'quantity': abs(size),
            'entry_price': entry, 'age': age_bars, 'age_bars': age_bars,
            'tp_price': exp_tp,
            'sl_price': exp_sl,
            'entry_time': (datetime.utcfromtimestamp(open_ms / 1000).isoformat()
                           if open_ms else now.isoformat()),
            'venue_tpsl': bool(tp_ok and sl_ok),
            'venue_open_ms': open_ms,
        }

    local = state.get('open_positions', {}) or {}
    dropped = sorted(set(local.keys()) - set(venue_legs.keys()))
    added = sorted(set(venue_legs.keys()) - set(local.keys()))
    state['open_positions'] = venue_legs
    if dropped:
        print(f"  [{ts}] VENUE-CLOSE {len(dropped)}: {', '.join(dropped)} "
              f"no longer held by the venue")
        try:
            log_event("alpha3", "venue_position_gone", {"symbols": dropped})
        except Exception:
            pass
        # The venue exited it (TP/SL fired). Nothing else will ever book this
        # trade — the exit loop iterates OPEN positions and this one is gone.
        # So book it here, from the venue's own execution record.
        for sym in dropped:
            try:
                r, err = realized_for_symbol(sym, 0)
                if err or not r or not r.get('trips'):
                    continue
                trips = r['trips_detail']
                t = trips[-1]
                trade = {
                    'symbol': sym, 'direction': t.direction,
                    'entry_price': t.open_price, 'exit_price': t.close_price,
                    'resolve': 'venue', 'pnl_pct': (
                        (t.net_pnl / (t.qty * t.open_price)) if t.qty and t.open_price else 0.0),
                    'pnl_dollars': t.net_pnl, 'reason': 'VENUE',
                    'entry_time': datetime.utcfromtimestamp(t.open_ts / 1000).isoformat(),
                    'exit_time': datetime.utcfromtimestamp(t.close_ts / 1000).isoformat(),
                }
                state.setdefault('trades', []).append(trade)
                state['total_trades'] = state.get('total_trades', 0) + 1
                if t.net_pnl > 0:
                    state['total_wins'] = state.get('total_wins', 0) + 1
                else:
                    state['total_losses'] = state.get('total_losses', 0) + 1
                    state['consecutive_losses'] = state.get('consecutive_losses', 0) + 1
                print(f"  [{ts}] VENUE-BOOKED {sym} {t.direction.upper()} "
                      f"{t.open_price:,.6g} -> {t.close_price:,.6g} "
                      f"net ${t.net_pnl:+,.4f} (fee ${t.fees:.4f})")
                _notify(f"{'🟢' if t.net_pnl > 0 else '🔴'} <b>VENUE EXIT {sym} "
                        f"{t.direction.upper()}</b>\n"
                        f"{t.open_price:,.6g} → {t.close_price:,.6g}\n"
                        f"PnL: ${t.net_pnl:+,.4f} (post-fee)")
            except Exception as e:
                print(f"  [{ts}] VENUE-BOOK {sym} failed: {e}")
    if added:
        print(f"  [{ts}] VENUE-OPEN {len(added)}: {', '.join(added)}")
    return {'positions': len(venue_legs), 'dropped': dropped, 'added': added,
            'venue_positions': len(venue_legs)}


def sync_live_equity(state, equity):
    value = float(equity)
    if not np.isfinite(value) or value <= 0:
        raise ValueError("live equity must be a positive finite number")
    fresh = not state.get('total_trades', 0) and not state.get('open_positions')
    state['capital'] = value
    state['equity'] = value
    state['effective_equity'] = value
    state['account_equity'] = value
    if fresh:
        state['peak_equity'] = value
        state['start_capital'] = value
        state['max_drawdown'] = 0.0
        state['worst_drawdown_pct'] = 0.0
        state['best_return_pct'] = 0.0
    else:
        state['peak_equity'] = max(state.get('peak_equity', value), value)
        peak = state['peak_equity']
        state['worst_drawdown_pct'] = max(
            state.get('worst_drawdown_pct', 0.0),
            (peak - value) / peak if peak > 0 else 0.0,
        )
    return state


def save_state(state):
    state['last_update'] = datetime.utcnow().isoformat()
    # Atomic write: write to a temp file in the same directory then os.replace.
    # Previously this truncated the state file in place, so a crash mid-write
    # (or the bot/reconciler reading during truncate) saw a truncated/corrupt
    # JSON and load_state hard-failed, silently resetting the trading DB.
    fd, tmp = tempfile.mkstemp(dir=str(DATA_DIR), prefix='.alpha3_state.', suffix='.tmp')
    try:
        with os.fdopen(fd, 'w') as fh:
            json.dump(state, fh, indent=2, default=str)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp, STATE_FILE)
    except Exception:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def log_trade(trade, state):
    new = not TRADE_LOG.exists()
    with open(TRADE_LOG, 'a', newline='') as fh:
        w = csv.writer(fh)
        if new:
            w.writerow(['time', 'symbol', 'dir', 'entry', 'exit', 'resolve',
                        'pnl_pct', 'pnl_dollar', 'reason', 'equity', 'trades', 'wr'])
        w.writerow([trade['exit_time'], trade['symbol'], trade['direction'],
                    f"{trade['entry_price']:.2f}", f"{trade['exit_price']:.2f}",
                    trade['resolve'], f"{trade['pnl_pct']:.4f}",
                    f"{trade['pnl_dollars']:.2f}", trade['reason'],
                    f"{state['equity']:.2f}", state['total_trades'],
                    f"{100*state['total_wins']/state['total_trades']:.1f}"])


def get_effective_equity(state, prices):
    """Capital + unrealized P&L from open positions (mirrors Alpha 1)."""
    cap = float(state.get('capital', CAP))
    unrealized = 0.0
    positions = state.get('open_positions')
    if not isinstance(positions, dict):
        return cap
    for sym, pos in positions.items():
        if not isinstance(pos, dict):
            continue
        if sym not in prices:
            continue
        entry = pos.get('entry_price')
        qty = pos.get('quantity', 0)
        if entry is None or qty is None or qty <= 0:
            continue
        unrealized += (prices[sym] - float(entry)) * float(qty)
    return cap + unrealized


def log_equity(state):
    new = not EQUITY_LOG.exists()
    with open(EQUITY_LOG, 'a', newline='') as fh:
        w = csv.writer(fh)
        if new:
            w.writerow(['time', 'equity', 'effective_equity', 'trades', 'wr', 'cooldown'])
        wr = 100*state['total_wins']/state['total_trades'] if state['total_trades'] else 0.0
        eff = state.get('effective_equity', state['equity'])
        w.writerow([datetime.utcnow().isoformat(), f"{state['equity']:.2f}", f"{eff:.2f}",
                    state['total_trades'], f"{wr:.1f}", state['cooldown_remaining']])


def get_ohlcv(symbol):
    """Fetch latest 1m kline for OHLCV data (venue: Bybit, ascending bars)."""
    try:
        bars, err = VENUE.get_klines(symbol, '1m', 2)
        if err or not bars:
            return None
        return bars[-1]  # forming bar, same semantics as the old limit=1 fetch
    except Exception:
        pass
    return None


def get_price(symbol):
    """Backward compatibility — return close price."""
    ohlcv = get_ohlcv(symbol)
    return ohlcv['close'] if ohlcv else None


def momentum_direction(ph):
    """ph is list of OHLCV dicts or close prices."""
    if len(ph) < K + 1:
        return None
    # Extract close prices
    closes = [c['close'] if isinstance(c, dict) else c for c in ph]
    return 'long' if closes[-1] > closes[-1 - K] else 'short'


def run_cycle(state, meta_model=None, meta_threshold=META_THRESHOLD, meta_features=None):
    check_commands(state)
    now = datetime.utcnow()
    ts = now.strftime('%H:%M:%S')

    # KILL SWITCH (human-in-the-loop): if armed, flatten stragglers, take no new
    # trades, but keep the runner alive/monitoring with refreshed equity.
    if state.get('kill_armed', False):
        if state.get('open_positions'):
            engage_kill_switch(state)
        ohlcv_data = {}
        for s in ASSETS:
            o = get_ohlcv(s)
            if o is not None:
                ohlcv_data[s] = o
        prices = {s: o['close'] for s, o in ohlcv_data.items()}
        eff = get_effective_equity(state, prices)
        state['effective_equity'] = eff
        state['peak_equity'] = max(state.get('peak_equity', eff), eff)
        _track_best_worst(state, eff)
        log_equity(state)
        return state

    # parallel fetch with rate limiting to avoid Binance IP ban (max 20 req/s for klines)
    ohlcv_data = {}
    orderbook_data = {}
    try:
        from concurrent.futures import ThreadPoolExecutor, as_completed
        def _fetch_one(sym):
            time.sleep(0.25)
            return sym, get_ohlcv(sym), None
        with ThreadPoolExecutor(max_workers=3) as ex:
            futs = {ex.submit(_fetch_one, s): s for s in ASSETS}
            for fut in as_completed(futs):
                sym, o, ob = fut.result()
                if o is not None:
                    ohlcv_data[sym] = o
                if ob is not None:
                    orderbook_data[sym] = ob
    except Exception:
        # fallback sequential with throttle
        for s in ASSETS:
            o = get_ohlcv(s)
            if o is not None:
                ohlcv_data[s] = o
            time.sleep(0.25)
            time.sleep(0.15)
    if not ohlcv_data:
        print(f"  [{ts}] No OHLCV data, skip")
        return state

    # Extract close prices for backward compatibility
    prices = {s: o['close'] for s, o in ohlcv_data.items()}

    # Bootstrap OHLCV history if price_history has < 200 bars (need 200 for features)
    for s in ASSETS:
        ph = state['price_history'].get(s, [])
        if len(ph) < 200:
            print(f"  [{ts}] BOOTSTRAP START {s} ({len(ph)} bars)...")
            try:
                bars, err = VENUE.get_klines(s, '1m', 201)
                if err or not bars:
                    raise RuntimeError(err or 'empty klines')
                new_ph = bars
                state['price_history'][s] = new_ph[-201:]
                print(f"  [{ts}] BOOTSTRAP DONE {s} ({len(new_ph)} bars)")
            except Exception as e:
                print(f"  [{ts}] BOOTSTRAP FAIL {s}: {e}")

    # Continuous OHLCV history — momentum stays fresh even with open positions
    for s in ASSETS:
        if s in ohlcv_data:
            ph = state['price_history'].setdefault(s, [])
            ct = ohlcv_data[s].get('close_time')
            # Dedup: the API returns the in-progress (not-yet-closed) 1m bar
            # repeatedly, and the runner may poll more than once within the same
            # 1m bucket. Never append a bar whose close_time is already present;
            # replace the last bar in place instead (it is the same bucket).
            if ph and ph[-1].get('close_time') == ct:
                ph[-1] = ohlcv_data[s]
            else:
                ph.append(ohlcv_data[s])
            if len(ph) > 200:
                state['price_history'][s] = ph[-200:]

    # Continuous orderbook history — for microstructure features.
    # Capped at 25 snapshots/symbol (was 200; 2026-09-12 latency pass):
    # full depth snapshots are the multi-MB state bloat that slows every
    # Telegram read. Live inference uses only the 36 OHLCV features
    # (artifact 'features'; ob keys dropped at FEATURE_ORDER[:36]), so the
    # cap changes no model input. Existing entries trim on next append.
    for s in ASSETS:
        if s in orderbook_data:
            ob_hist = state.setdefault('orderbook_history', {}).setdefault(s, [])
            ob_hist.append(orderbook_data[s])
            if len(ob_hist) > 25:
                ob_hist[:] = ob_hist[-25:]

    # Exit evaluation ALWAYS runs, even during cooldown (cooldown gates entries only)
    for s in list(state['open_positions'].keys()):
        pos = state['open_positions'][s]
        # Wall-clock age: robust to failed polls / cooldown cycles
        try:
            wc_age = int((now - datetime.fromisoformat(pos['entry_time'])).total_seconds() // BAR_SEC)
        except Exception:
            wc_age = pos.get('age', 0)
        pos['age'] = max(pos.get('age', 0), wc_age)
        if s not in prices:
            continue
        # Back-compat: flip-era positions lack tp/sl + fix wrong short TP/SL (was swapped 0.98/0.965, both below)
        if 'tp_price' not in pos:
            pos['tp_price'] = pos['entry_price'] * ((1 - WIN_PCT) if pos['direction'] == 'short' else (1 + WIN_PCT))
            pos['sl_price'] = pos['entry_price'] * ((1 + abs(LOSS_PCT)) if pos['direction'] == 'short' else (1 + LOSS_PCT))
        direction = pos['direction']
        entry = pos['entry_price']
        tp = pos['tp_price']
        sl = pos['sl_price']
        last = prices[s]
        close_reason = None
        exit_p = None
        resolve = None
        pct = None
        if direction == 'long':
            if last >= tp:
                close_reason, exit_p, resolve, pct = 'TP', tp, 'market', (tp - entry) / entry
            elif last <= sl:
                close_reason, exit_p, resolve, pct = 'SL', sl, 'market', (sl - entry) / entry
        else:
            if last <= tp:
                close_reason, exit_p, resolve, pct = 'TP', tp, 'market', (entry - tp) / entry
            elif last >= sl:
                close_reason, exit_p, resolve, pct = 'SL', sl, 'market', (entry - sl) / entry
        if close_reason is None:
            if pos['age'] < H:
                continue
            close_reason, exit_p, resolve = 'TIMEOUT', last, 'market'
            pct = ((exit_p - entry) / entry if direction == 'long' else (entry - exit_p) / entry)

        # PHASE 3 — venue truth decides whether an order is needed at all.
        # With venue-side TP/SL the exchange may have already closed this
        # position between cycles; placing a reduce-only close against a flat
        # book is rejected and would book a phantom trade.
        venue_already_flat = False
        if LIVE_VENUE_MODE:
            held, herr = venue_holds(s)
            if herr:
                # UNKNOWN -> never fire blind; skip this cycle and retry.
                print(f"  [{ts}] EXIT-DEFER {s}: venue position unknown ({str(herr)[:60]}) — retry next cycle")
                continue
            if not held:
                venue_already_flat = True
                close_reason = 'VENUE'
                print(f"  [{ts}] VENUE-CLOSED {s}: exchange already exited this position "
                      f"(venue TP/SL fired) — booking at actual fill")

        # Only talk to the venue if this run actually places orders. In pure
        # PAPER mode there is no venue position to reduce, so calling
        # close_live_position() would error ("venue position unknown") and the
        # `continue` below would drop the paper trade entirely — exits would
        # never book and the book would stall at MAX_OPEN_POSITIONS.
        if not venue_already_flat and (DEMO_LIVE or TESTNET_LIVE or USE_LIVE):
            # Cancel venue protection BEFORE the manual close so the exchange
            # cannot race us into a second exit on the same tick.
            if venue_tpsl_enabled() and close_reason in ('TP', 'SL', 'TIMEOUT'):
                try:
                    from exchanges.compat import cancel_algo_orders
                    cancel_algo_orders(s)
                except Exception:
                    pass
            try:
                _, d_err, _, _t_err = close_live_position(s)
                if d_err:
                    print(f"  [{ts}] LIVE CLOSE {s} FAILED: {d_err}")
                    _notify(f"⚠️ Live close {s} failed: {d_err}")
                    continue  # keep the paper leg; retry next cycle
            except Exception as e:
                print(f"  [{ts}] LIVE CLOSE {s} EXCEPTION: {e}")
                _notify(f"⚠️ Live close {s} exception: {e}")
                continue
            _VENUE_POS_CACHE['ts'] = 0.0  # force refresh: position just changed
            time.sleep(0.6)  # let the fill land before reading it back

        # PHASE 4 — book at the ACTUAL venue fill, not the barrier arithmetic.
        venue_pnl, venue_err = (None, None)
        if LIVE_VENUE_MODE:
            since_ms = 0
            try:
                from datetime import datetime as _dt
                since_ms = int(_dt.fromisoformat(pos['entry_time']).timestamp() * 1000)
            except Exception:
                since_ms = 0
            venue_pnl, venue_err = realized_for_symbol(s, since_ms)

        del state['open_positions'][s]
        if venue_pnl and venue_pnl.get('trips'):
            pnl_d = float(venue_pnl['net_pnl'])
            trips = venue_pnl['trips_detail']
            if trips:
                last_trip = trips[-1]
                entry = last_trip.open_price or entry
                exit_p = last_trip.close_price or exit_p
            print(f"  [{ts}] VENUE-FILL {s}: booked ${pnl_d:+,.4f} "
                  f"(entry {entry:,.6g} -> exit {exit_p:,.6g}, fees ${venue_pnl['fees']:.4f})")
        else:
            pnl_d = pos['quantity'] * ((exit_p - entry) if direction == 'long'
                                       else (entry - exit_p))
            fee = pos['quantity'] * (entry + exit_p) * FEE_RATE
            pnl_d -= fee
            if venue_err:
                print(f"  [{ts}] BOOK-FALLBACK {s}: venue fill unavailable ({str(venue_err)[:60]}) "
                      f"— using barrier estimate ${pnl_d:+,.4f}")
        pct = pnl_d / (pos['quantity'] * entry) if entry and pos['quantity'] else 0.0
        # PAPER P&L is DIAGNOSTIC ONLY (2026-10-13). With venue fills it is a
        # faithful mirror, but equity/capital are owned by
        # reconcile_live_performance() (venue-truth) regardless.
        state['paper_capital'] = state.get('paper_capital', state['capital']) + pnl_d
        state['paper_realized'] = state.get('paper_realized', 0.0) + pnl_d
        # Paper-mode accounting: with no venue book to reconcile, the
        # locally-booked P&L IS the account. Promote it to capital/equity so
        # headline equity, peak/drawdown, CSV and daily summary all read the
        # real paper performance instead of a frozen $10.00.
        if not LIVE_VENUE_MODE:
            state['capital'] = state['paper_capital']
            state['equity'] = state['paper_capital']
            state['peak_equity'] = max(state.get('peak_equity', state['paper_capital']), state['paper_capital'])
            state['max_drawdown'] = max(state.get('max_drawdown', 0.0),
                (state['peak_equity'] - state['paper_capital']) / state['peak_equity'] if state['peak_equity'] else 0.0)
        state['total_trades'] += 1
        if pnl_d > 0:
            state['total_wins'] += 1
        else:
            state['total_losses'] += 1
        trade = {
            'symbol': s, 'direction': direction,
            'entry_price': entry, 'exit_price': exit_p,
            'resolve': resolve, 'pnl_pct': pct,
            'pnl_dollars': pnl_d, 'reason': close_reason,
            'entry_time': pos['entry_time'],
            'exit_time': datetime.utcnow().isoformat(),
        }
        state['trades'].append(trade)
        log_trade(trade, state)
        print(f"  [{ts}] CLOSED {s} {direction.upper()}: {close_reason} | "
              f"PnL {pct:+.2%} (${pnl_d:+,.2f}) | Equity ${state['equity']:,.2f}")
        emoji = '🟢' if pnl_d > 0 else '🔴'
        how = f"{close_reason} (market) at bar {pos['age']}"
        _notify(f"{emoji} <b>CLOSED {s} {direction.upper()} — ALPHA 3 DRY</b>\n"
                f"Exit: {how}\n"
                f"Entry: ${entry:,.2f} → Exit: ${exit_p:,.2f}\n"
                f"PnL: {pct:+.2%} (${pnl_d:+,.2f})\n"
                f"Equity: ${state['equity']:,.2f} | Trades: {state['total_trades']} "
                f"({state['total_wins']}W/{state['total_losses']}L)")
        try: log_event("alpha3", "trade_close", {"symbol": s, "direction": direction, "reason": close_reason, "pnl_pct": round(pct,6), "pnl_dollars": round(pnl_d,2), "equity": round(state['equity'],2)})
        except Exception: pass
        # NOTE: the live close + TP/SL cancel + venue-fill booking now happen
        # ABOVE (Phase 3/4), gated on venue truth. This legacy duplicate was
        # removed because it placed a second reduce-only close against a
        # position the venue may already have exited.

    # Circuit-breaker countdown: decremented per BAR (1-minute), not per poll.
    # The previous per-cycle decrement ran at the 10s poll cadence, so a 50-bar
    # cooldown actually lasted 500s (same 6x units bug as the hold horizon).
    if state.get('cooldown_remaining', 0) > 0:
        _cd_last = state.get('cooldown_last')
        try:
            if _cd_last is None:
                state['cooldown_last'] = now.isoformat()
            else:
                _elapsed = (now - datetime.fromisoformat(_cd_last)).total_seconds()
                if _elapsed >= BAR_SEC:
                    _bars = int(_elapsed // BAR_SEC)
                    state['cooldown_remaining'] = max(0, state['cooldown_remaining'] - _bars)
                    state['cooldown_last'] = (now - timedelta(seconds=_elapsed % BAR_SEC)).isoformat()
        except Exception:
            state['cooldown_last'] = now.isoformat()
        if state['cooldown_remaining'] == 0:
            state.pop('cooldown_last', None)
            print(f"  [{ts}] COOLDOWN EXPIRED — entries resumed")
            _notify("🛡 <b>Cooldown expired</b> — entries resumed")

    for s in ASSETS:
        if s not in state['open_positions'] and s in prices:
            # Circuit-breaker gate: cooldown halts ENTRIES only (exits ran above).
            if state.get('cooldown_remaining', 0) > 0:
                continue
            # staking guard: don't open if available margin is too low (prevents -2019/-2027 spam when fully invested)
            if DEMO_LIVE or TESTNET_LIVE:
                try:
                    from exchanges.compat import get_demo_usdt_balance, get_testnet_usdt_balance
                    avail = 0
                    if DEMO_LIVE:
                        avail = max(avail, get_demo_usdt_balance())
                    if TESTNET_LIVE:
                        avail = max(avail, get_testnet_usdt_balance())
                    if avail is not None and avail != 0 and avail < 5:  # synthetic SIM: 0 = no live balance -> allow paper entries
                        print(f"  [{ts}] SKIP {s}: available ${avail:.2f} < $5 — insufficient margin for new position")
                        continue
                except Exception:
                    pass
            d = momentum_direction(state['price_history'][s])
            if state.get('trading_enabled', True) and not state.get('kill_armed', False) and d is not None and len(state['price_history'][s]) >= WARMUP:
                # Meta-labeler filter (peak-era selective gate, restored 2026-09-22)
                if meta_model is not None:
                    ph = state['price_history'][s]
                    idx = len(ph) - 1
                    closes = np.array([c['close'] for c in ph])
                    highs = np.array([c['high'] for c in ph])
                    lows = np.array([c['low'] for c in ph])
                    volumes = np.array([c['volume'] for c in ph])
                    # Bar open epoch-ms; legacy entries lack open_time -> derive
                    # from close_time (1m bars: open = close - 59999ms).
                    ots = np.array([c.get('open_time', int(c['close_time']) - 59999) for c in ph])
                    ob_history = state.get('orderbook_history', {}).get(s, [])
                    feat = compute_meta_features(closes, highs, lows, volumes, idx, ob_history, timestamps=ots)
                    if feat is not None:
                        order = meta_features or FEATURE_ORDER[:36]
                        feat_arr = features_to_model_array(feat, order)
                        n_exp = getattr(meta_model, 'n_features_in_', len(order))
                        if feat_arr is not None and feat_arr.shape[1] != n_exp:
                            print(f"  [{ts}] META-SHAPE {s}: got {feat_arr.shape[1]} cols, model expects {n_exp} — SKIP (fail-open)")
                            feat_arr = None
                        if feat_arr is not None:
                            prob = meta_model.predict_proba(feat_arr)[0, 1]
                            if prob < meta_threshold:
                                print(f"  [{ts}] META-FILTER {s}: prob={prob:.3f} < {meta_threshold} — SKIP")
                                continue
                            print(f"  [{ts}] META-PASS {s}: prob={prob:.3f} >= {meta_threshold} — ENTER")
                            if len(state['open_positions']) >= MAX_OPEN_POSITIONS:
                                print(f"  [{ts}] MAXPOS-SKIP {s}: {len(state['open_positions'])}/{MAX_OPEN_POSITIONS} open — SKIP")
                                continue
                            # Venue listing guard (fail-CLOSED): only symbols that
                            # passed startup leverage setup may open. The old
                            # per-signal get_spec check was fail-open on
                            # transient errors (except: pass) — UAIUSDT traded
                            # 2026-10-12 on exactly such a hole. Session set
                            # has no exception path and no API calls.
                            _tradeable = globals().get('_SESSION_TRADEABLE') or set()
                            if _tradeable and s not in _tradeable:
                                print(f"  [{ts}] VENUE-SKIP {s}: not in session tradeable set — SKIP (no paper/live divergence)")
                                continue
                eff_lev = globals().get('_GRANTED_LEV', {}).get(s, LEV_OVERRIDE.get(s, state['leverage']))
                pos_val = state['capital'] * state['stake_pct'] * eff_lev
                # Live margin guard: keep paper/live synced — don't open paper if live would fail margin
                # Use actual leverage after fallback (10x for capped symbols needs $4, 20x needs $2)
                if DEMO_LIVE:
                    try:
                        from exchanges.compat import get_balance as _gb
                        _bal = _gb('USDT')
                        # Estimate required margin at actual leverage (capped symbols need double)
                        _is_capped = s in ('BTRUSDT',)
                        _eff_for_margin = 10 if _is_capped else eff_lev
                        _need = (state['capital'] * state['stake_pct'] * eff_lev) / _eff_for_margin
                        # For capped 10x: pos_val $40 at 10x needs $4; for 20x: $2
                        if _bal is not None and _bal != 0 and _bal < _need:
                            print(f"  [{ts}] MARGIN-SKIP {s}: need ${float(_need):.2f} have ${float(_bal):.2f} — SKIP (keeps paper/live synced)")
                            continue
                    except Exception:
                        pass
                qty = pos_val / prices[s]
                # Single venue: paper and live use the same staking.
                actual_qty = qty
                actual_notional = pos_val
                demo_qty = qty
                demo_notional = pos_val
                if DEMO_LIVE:
                    try:
                        from exchanges.compat import get_demo_usdt_balance, get_symbol_filters
                        try:
                            bal_d = get_demo_usdt_balance()
                            max_not_d = bal_d * STAKE_PCT * LEVERAGE
                            max_not_d = min(max_not_d, max(8000, bal_d * 0.5 * LEVERAGE))
                            max_qty_d = max_not_d / prices[s] if prices[s] else qty
                            dq = min(qty, max_qty_d)
                            # market lot size
                            try:
                                filt = get_symbol_filters(s)
                                mmax = float(filt.get('marketMaxQty', filt.get('maxQty', '1000000')))
                                if dq > mmax: dq = mmax
                            except: pass
                            demo_qty = dq
                            demo_notional = dq * prices[s]
                        except: pass
                        actual_qty = demo_qty
                        actual_notional = demo_notional
                    except Exception:
                        pass
                try:
                    from exchanges.compat import round_qty as _rq
                    if DEMO_LIVE:
                        demo_qty = _rq(s, demo_qty)
                    qty = demo_qty if DEMO_LIVE else qty
                    actual_qty = qty
                    if DEMO_LIVE:
                        demo_notional = demo_qty * prices[s]
                        actual_notional = demo_notional
                        actual_qty = demo_qty
                except Exception:
                    pass
                tp_p = prices[s] * ((1 - WIN_PCT) if d == 'short' else (1 + WIN_PCT))
                sl_p = prices[s] * ((1 + abs(LOSS_PCT)) if d == 'short' else (1 + LOSS_PCT))
                # LIVE-ONLY: we do NOT write a local paper position. The venue
                # is the book — sync_positions_from_venue() rebuilds
                # state['open_positions'] from Bybit (side/size/avgPrice/
                # openTime/takeProfit/stopLoss) on the next cycle. Recording
                # one here is exactly the simulated bookkeeping being removed.
                # Offline/dry runs keep the local book so tests and dry runs work.
                if not LIVE_VENUE_MODE:
                    state['open_positions'][s] = {
                        'symbol': s, 'direction': d,
                        'entry_price': prices[s], 'quantity': actual_qty,
                        'notional': actual_notional, 'age': 0,
                        'tp_price': tp_p, 'sl_price': sl_p,
                        'entry_time': datetime.utcnow().isoformat(),
                    }
                print(f"  [{ts}] ORDER SENT {s}: {d.upper()} {qty:.6g} @ market | "
                       f"TP ${tp_p:,.6g} SL ${sl_p:,.6g} | TIMEOUT bar {H}")
                _notify(f"🎯 <b>LIVE ORDER {s} {d.upper()}</b>\n"
                        f"Ref ${prices[s]:,.6g}\n"
                        f"TP: ${tp_p:,.6g} | SL: ${sl_p:,.6g} | TIMEOUT bar {H}\n"
                        f"Notional: ${pos_val:,.2f} (margin ${state['capital']*state['stake_pct']:,.2f} × {eff_lev:g}x)\n"
                        f"Equity: ${state['equity']:,.2f}")
                try: log_event("alpha3", "trade_open", {"symbol": s, "direction": d, "entry": round(prices[s],2), "notional": round(actual_notional,2), "tp": round(tp_p,2), "sl": round(sl_p,2)})
                except Exception: pass
                if DEMO_LIVE or TESTNET_LIVE:
                    try:
                        side = 'BUY' if d == 'long' else 'SELL'
                        # Use MARKET order for entry to match paper fill assumption.
                        # Venue-side TP/SL (ALPHA3_VENUE_TPSL) is attached below
                        # AFTER a confirmed fill; it accelerates exits without
                        # being a dependency — the barrier poll still exits if the
                        # venue rejects the trigger.
                        order, err = place_market_order(s, side, qty)
                        if order:
                            print(f"  📡 LIVE open {s}: {side} {qty:.6f} @ market -> {order.get('orderId')} {order.get('status')}")
                            _notify(f"📡 Live open {s}: {side} {qty:.6f} @ market")
                            # LIVE-ONLY: the exchange owns the exit. Attach the
                            # barriers immediately on fill so protection is not
                            # waiting on the next poll. Fail-open: if rejected,
                            # the local barrier check still exits the position.
                            if venue_tpsl_enabled():
                                try:
                                    from exchanges.compat import set_tpsl
                                    _tp_res, _tp_err = set_tpsl(s, tp_p, sl_p)
                                    if _tp_err:
                                        print(f"  ⚠️ VENUE-TPSL {s} not attached: {str(_tp_err)[:90]}"
                                              f" — local barrier poll remains the exit path")
                                    else:
                                        state.setdefault('tpsl_attached', {})[s] = True
                                        print(f"  🛡 VENUE-TPSL {s}: TP {tp_p:,.6g} / SL {sl_p:,.6g} attached at venue")
                                except Exception as _e:
                                    print(f"  ⚠️ VENUE-TPSL {s} attach exception: {_e}")
                        elif err:
                            print(f"  ⚠️ LIVE open {s} failed: {err}")
                            _notify(f"⚠️ Live open {s} failed: {err}")
                        else:
                            print(f"  ⚠️ LIVE open {s}: no order and no error (unknown)")
                    except Exception as e:
                        print(f"  ⚠️ LIVE open {s} exception: {e}")
                        _notify(f"⚠️ Live open {s} exception: {e}")

    # Equity ownership (2026-10-13): with live authoritative, equity/capital/
    # peak/dd come from reconcile_live_performance() (venue-truth, our symbols
    # only). The paper-derived figure is kept for diagnostics and must NOT
    # overwrite it.
    # PAPER MODE: the venue is NOT our book and must not overwrite simulated
    # equity. In paper-only runs equity is driven by the local exit engine.
    rec = reconcile_live_performance(state) if LIVE_VENUE_MODE else None
    if rec and rec.get('error'):
        print(f"  [{ts}] LIVE-PERF reconcile failed: {rec['error'][:120]}")
    elif rec:
        # Venue-truth position alignment must run AFTER live-perf (which fetches
        # the same position snapshot) and BEFORE exit evaluation next cycle.
        pdrift = sync_positions_from_venue(state, ts)
        if pdrift and pdrift.get('dropped'):
            state['venue_closes_seen'] = state.get('venue_closes_seen', 0) + len(pdrift['dropped'])
        if pdrift and pdrift.get('error'):
            print(f"  [{ts}] VENUE-POS-SYNC skipped: {pdrift['error'][:110]}")
    if not (DEMO_LIVE or USE_LIVE):
        eff = get_effective_equity(state, prices)
        state['effective_equity'] = eff
        state['peak_equity'] = max(state.get('peak_equity', eff), eff)
        _track_best_worst(state, eff)
    else:
        state['paper_effective_equity'] = get_effective_equity(state, prices)
        if rec and 'equity' in rec:
            _track_best_worst(state, state['equity'])

    log_equity(state)
    if check_daily_summary(state):
        print(f"  [{ts}] DAILY SUMMARY SENT")
        wr = 100*state['total_wins']/state['total_trades'] if state['total_trades'] else 0.0
        base = state.get('start_capital', CAP)
        _notify(f"📊 <b>DAILY SUMMARY — ALPHA 3 (venue-truth)</b>\n"
                f"━━━━━━━━━━━━━━━━━\n"
                f"💰 Our equity: ${state['equity']:,.2f} (base ${base:,.2f})\n"
                f"Realized (venue, post-fee): ${state.get('realized_pnl', 0.0):+,.2f}\n"
                f"Unrealized (our positions): ${state.get('unrealized_pnl', 0.0):+,.2f}\n"
                f"PnL: ${state['equity']-base:+,.2f} ({(state['equity']-base)/base*100:+.2f}%)\n"
                f"Max DD: {state['max_drawdown']*100:.2f}%\n\n"
                f"📈 Venue round trips: {state.get('venue_closed_trips', 0)} "
                f"({state.get('venue_wins', 0)}W/{state.get('venue_losses', 0)}L)\n"
                f"Fees paid: ${state.get('venue_fees', 0.0):,.2f}\n"
                f"Paper trips (diagnostic only): {state['total_trades']}\n\n"
                f"ℹ️ Account balance ${state.get('account_balance', 0.0):,.2f} is SHARED "
                f"with other strategies — not our performance.\n\n"
                f"🛡 Circuit breaker: {MAX_CONSEC} losses -> {COOLDOWN} bars")
        try: log_event("alpha3", "daily_summary", {"equity": round(state['equity'],2), "trades": state['total_trades'], "wr": round(wr,1)})
        except Exception: pass
    return state


def _signed_get(path='', params=''):
    """Venue position snapshot in Binance positionRisk shape.

    Retired the Binance HMAC path on the Bybit cutover: returns
    [{symbol, positionAmt}] via the venue interface (or None when the venue
    is unreachable — callers must NEVER treat None as flat).
    """
    try:
        from exchanges.compat import get_position_risk_all
        return get_position_risk_all(list(ASSETS))
    except Exception:
        return None


def reconcile_on_startup(state):
    """Boot-time paper/demo reconciliation.

    The paper ledger is the strategy source of truth; the demo-fapi hedge must
    mirror it. After any crash/kill they can drift, so on every boot:
      1. Cancel ALL resting algo orders on managed assets (exits are enforced
         by this runner's poll only).
      2. Paper leg with NO demo position  -> close paper at market, booking
         realized PnL with reason RECONCILE.
      3. Demo position with NO paper leg -> reduce-only market close (orphan).
    Never raises: a failed reconcile logs and continues (boot must survive).
    """
    if not (DEMO_LIVE or TESTNET_LIVE):
        return
    ts = datetime.utcnow().strftime('%H:%M:%S')
    try:
        # SHARED ACCOUNT: never cancel orders, never close, never open — only
        # detect drift vs the paper ledger and alert so the human decides. The
        # account may hold positions from other strategies that must not be swept.
        if SHARED_ACCOUNT:
            pos = _signed_get()
            if pos is None:
                print(f"  [{ts}] RECONCILE (shared): positionRisk unavailable — alert skip")
                return
            demo = {p['symbol']: p for p in pos if abs(float(p.get('positionAmt', 0))) > 0 and p['symbol'] in ASSETS}
            live = set(demo.keys())
            if TESTNET_LIVE:
                try:
                    from exchanges.compat import get_testnet_position
                    for s in ASSETS:
                        try:
                            if abs(float(get_testnet_position(s) or 0.0)) > 0:
                                live.add(s)
                        except Exception:
                            pass
                except Exception:
                    pass
            paper = set(state.get('open_positions', {}).keys())
            orphans = sorted(live - paper)
            missing = sorted(paper - live)
            if orphans:
                print(f"  [{ts}] RECONCILE (shared): {len(orphans)} live orphan(s) with no paper leg — {', '.join(orphans)} (ALERT ONLY, no close)")
                _notify(f"⚠️ <b>SHARED-ACCT drift</b>: live position(s) with no paper leg: {', '.join(orphans)} — NOT auto-closed")
                try: log_event("alpha3", "shared_acct_orphan_alert", {"symbols": orphans})
                except Exception: pass
            if missing:
                print(f"  [{ts}] RECONCILE (shared): {len(missing)} paper position(s) with no live leg — {', '.join(missing)} (ALERT ONLY)")
                _notify(f"⚠️ <b>SHARED-ACCT drift</b>: paper position(s) with no live leg: {', '.join(missing)}")
                try: log_event("alpha3", "shared_acct_missing_alert", {"symbols": missing})
                except Exception: pass
            save_state(state)
            return

        # 1) cancel resting algo orders for managed assets
        try:
            from exchanges.compat import cancel_algo_orders
            for s in ASSETS:
                try:
                    cancel_algo_orders(s)
                except Exception:
                    pass
        except Exception:
            pass

        pos = _signed_get('/fapi/v2/positionRisk')
        if pos is None:
            # NEVER treat an API failure as "demo flat" — that would close
            # every paper leg against a hedge that still exists.
            print(f"  [{ts}] RECONCILE skipped: positionRisk unavailable")
            return
        demo = {p['symbol']: p for p in pos if abs(float(p.get('positionAmt', 0))) > 0 and p['symbol'] in ASSETS}
        # Testnet leg: fetch separately (was undefined `testnet` -> NameError killed reconcile)
        testnet = {}
        if TESTNET_LIVE:
            try:
                from exchanges.compat import get_testnet_position
                for s in ASSETS:
                    try:
                        amt = float(get_testnet_position(s) or 0.0)
                    except Exception:
                        amt = 0.0
                    if abs(amt) > 0:
                        testnet[s] = {'positionAmt': str(amt)}
            except Exception:
                testnet = {}
        # Only reconcile our own universe — never touch the other Alpha's wallet (shared account)
        from exchanges.compat import place_market_order, round_qty as _rq

        # 2) paper is source of truth — live must follow paper (user: "align binance testnet to telegram bot not the other way round")
        # For each paper position, ensure demo/testnet have the same live position
        for s in list(state.get('open_positions', {}).keys()):
            p = state['open_positions'][s]
            demo_amt = float(demo[s]['positionAmt']) if s in demo else 0.0
            tn_amt = float(testnet[s]['positionAmt']) if s in testnet else 0.0
            paper_dir = p.get('direction', 'long')
            paper_qty = float(p.get('quantity', 0.0))
            has_demo = abs(demo_amt) > 0
            has_testnet = abs(tn_amt) > 0
            need_demo = DEMO_LIVE and (not has_demo or ('long' if demo_amt>0 else 'short') != paper_dir)
            need_testnet = TESTNET_LIVE and (not has_testnet or ('long' if tn_amt>0 else 'short') != paper_dir)
            if not need_demo and not need_testnet:
                continue  # already identical
            # need to place live order(s) to make live follow paper
            try:
                # if live has opposite direction, first flatten it
                if has_demo and ('long' if demo_amt>0 else 'short') != paper_dir:
                    print(f"  [{ts}] RECONCILE {s}: demo live {('long' if demo_amt>0 else 'short')} vs paper {paper_dir} -> flatten demo then re-open")
                    close_live_position(s)
                    has_demo = False
                if has_testnet and ('long' if tn_amt>0 else 'short') != paper_dir:
                    print(f"  [{ts}] RECONCILE {s}: testnet live {('long' if tn_amt>0 else 'short')} vs paper {paper_dir} -> flatten")
                    close_live_position(s)
                    has_testnet = False
                # now place missing live leg(s) to match paper
                side = 'BUY' if paper_dir == 'long' else 'SELL'
                qty = paper_qty
                # use live-capped qty for the order (paper qty is already capped, but ensure it respects marketMax)
                if need_demo or need_testnet:
                    _, d_err, _, _t_err = _place_live_market(s, side, qty)
                    if d_err is None:
                        print(f"  [{ts}] RECONCILE {s}: live now follows paper {paper_dir} qty {qty}")
                    else:
                        print(f"  [{ts}] RECONCILE {s}: live follow paper FAILED {d_err} — will retry next cycle")
                continue
            except Exception as e:
                print(f"  [{ts}] RECONCILE {s} paper->live failed: {e}")
                continue

        # 3) live position with no paper leg -> orphan sweep (venue)
        live_union = set(list(demo.keys()) + list(testnet.keys()))
        for s in sorted(live_union):
            if s in state.get('open_positions', {}):
                continue
            # _close_live_position handles the venue
            _, d_err, _, _t_err = close_live_position(s)
            if d_err is None:
                print(f"  [{ts}] RECONCILE {s}: orphan live leg swept reduce-only")
                _notify(f"🧹 <b>RECONCILE {s}</b>: orphan live position closed")
                try: log_event("alpha3", "reconcile_orphan_sweep", {"symbol": s})
                except Exception: pass
            else:
                print(f"  [{ts}] RECONCILE {s}: orphan sweep FAILED (demo {d_err} | testnet {t_err})")
                # suppress spam if one venue succeeded

        save_state(state)
    except Exception as e:
        print(f"  [{ts}] RECONCILE skipped: {e}")


def reconcile_orphans_periodic(state):
    """Lightweight periodic sweep: close any live leg with no paper counterpart.

    Called from the main loop (not only at boot) so a missed exit close can
    never leave a live position stranded. Only closes orphans — never opens.
    Telegram is notified mandatorily on every sweep outcome.
    """
    if not (DEMO_LIVE or TESTNET_LIVE):
        return
    ts = datetime.utcnow().strftime('%H:%M:%S')
    try:
        pos = _signed_get('/fapi/v2/positionRisk')
        if pos is None:
            return
        demo = {p['symbol'] for p in pos if abs(float(p.get('positionAmt', 0))) > 0 and p['symbol'] in ASSETS}
        live = set(demo)
        if TESTNET_LIVE:
            try:
                from exchanges.compat import get_testnet_position
                for s in ASSETS:
                    try:
                        if abs(float(get_testnet_position(s) or 0.0)) > 0:
                            live.add(s)
                    except Exception:
                        pass
            except Exception:
                pass
        for s in sorted(live):
            if s in state.get('open_positions', {}):
                continue
            if SHARED_ACCOUNT:
                print(f"  [{ts}] PERIODIC SWEEP {s}: live orphan with no paper leg (ALERT ONLY, no close)")
                _notify(f"⚠️ <b>SHARED-ACCT periodic</b>: live position {s} has no paper leg — NOT auto-closed")
                try: log_event("alpha3", "shared_acct_periodic_orphan_alert", {"symbol": s})
                except Exception: pass
                continue
            _, d_err, _, _t_err = close_live_position(s)
            if d_err:
                print(f"  [{ts}] PERIODIC SWEEP {s}: FAILED ({d_err})")
                _notify(f"⚠️ <b>SWEEP {s} failed</b>: {d_err} — will retry")
            else:
                print(f"  [{ts}] PERIODIC SWEEP {s}: orphan live leg closed")
                _notify(f"🧹 <b>SWEEP {s}</b>: orphan live position closed (no paper leg)")
                try: log_event("alpha3", "periodic_orphan_sweep", {"symbol": s})
                except Exception: pass
    except Exception as e:
        print(f"  [{ts}] PERIODIC SWEEP skipped: {e}")


def validate_universe(state=None, verbose=True):
    """Keep only symbols this venue can actually trade and that have klines.

    The static universe is venue-neutral by design (see bybit_config), so some
    names are absent/delisted on Bybit or have no kline history yet. Previously
    every one of them logged a BOOTSTRAP FAIL every cycle and stayed in ASSETS.
    This resolves the universe once per session, in place, before leverage setup
    and history bootstrap. Symbols with an open position are never dropped.
    """
    open_syms = set((state or {}).get('open_positions', {}).keys())
    kept, dropped = [], []
    for sym in list(ASSETS):
        if sym in open_syms:
            kept.append(sym)
            continue
        try:
            spec, err = VENUE.get_spec(sym)
        except Exception as e:
            spec, err = None, str(e)
        if err or spec is None or not getattr(spec, 'listed', False):
            dropped.append((sym, 'not listed' if not err else str(err)[:70]))
            continue
        try:
            bars, kerr = VENUE.get_klines(sym, '1m', 3)
        except Exception as e:
            bars, kerr = None, str(e)
        if kerr or not bars:
            dropped.append((sym, 'no klines' if not kerr else str(kerr)[:70]))
            continue
        kept.append(sym)
    if dropped:
        ASSETS[:] = kept
        if state is not None:
            for sym, _ in dropped:
                state.get('price_history', {}).pop(sym, None)
                state.get('orderbook_history', {}).pop(sym, None)
        if verbose:
            print(f"  UNIVERSE {len(kept) + len(dropped)} -> {len(kept)} tradeable")
            for sym, why in dropped:
                print(f"  UNIVERSE-DROP {sym}: {why}")
    elif verbose:
        print(f"  UNIVERSE {len(kept)} symbols validated")
    return kept, dropped


def main():
    ap = argparse.ArgumentParser(description='Alpha 3 Dry Mode Runner')
    ap.add_argument('--once', action='store_true', help='Single cycle')
    ap.add_argument('--status', action='store_true', help='Show status')
    ap.add_argument('--interval', type=int, default=INTERVAL, help='Poll seconds')
    ap.add_argument('--base-equity', type=float, default=None,
                    help='Initial paper equity; live uses Binance account equity')
    ap.add_argument('--seed', type=int, default=None,
                    help='RNG seed (default: OS entropy; fixed seed reproduces a run)')

    ap.add_argument('--stake', type=float, default=STAKE_PCT,
                    help='Margin fraction of equity per trade')
    ap.add_argument('--leverage', type=float, default=LEVERAGE,
                    help='Leverage multiplier on margin')
    ap.add_argument('--kill', action='store_true',
                    help='Set kill flag (running daemon flattens all positions + goes COOL) then exit')
    ap.add_argument('--disarm', action='store_true',
                    help='Clear kill switch and re-enable trading then exit')
    args = ap.parse_args()
    if args.base_equity is not None and (not np.isfinite(args.base_equity) or args.base_equity <= 0):
        ap.error('--base-equity must be a positive finite number')

    # Kill switch CLI (human-in-the-loop). The running daemon picks up the flag.
    if args.kill:
        KILL_FILE.touch()
        print("Kill flag set. The running Alpha 3 daemon will flatten all open positions "
              "and enter COOL (no new entries). Send /disarm to re-arm.")
        return
    if args.disarm:
        if KILL_FILE.exists():
            KILL_FILE.unlink()
        s = load_state(args.stake, args.leverage, args.base_equity)
        disarm_kill_switch(s)
        save_state(s)
        print("Kill switch disarmed. Trading re-enabled.")
        return

    print(f"  RNG seed:  {args.seed if args.seed is not None else 'OS-entropy (non-repeating)'}")

    if args.status:
        s = load_state(args.stake, args.leverage, args.base_equity)
        wr = 100*s['total_wins']/s['total_trades'] if s['total_trades'] else 0.0
        print(f"Alpha3 DRY (SIM) stake={args.stake*100:g}% x {args.leverage:g}x | equity ${s['equity']:,.2f} | "
              f"trades {s['total_trades']} ({s['total_wins']}W/{s['total_losses']}L, WR {wr:.1f}%) | "
              f"open {list(s['open_positions'].keys())} | CB disabled | trading {'ON' if s.get('trading_enabled', True) else 'PAUSED'}")
        return

    state = load_state(args.stake, args.leverage, args.base_equity)
    if USE_LIVE:
        # Live run: paper<->venue position reconciliation is authoritative here.
        # (Explicit flag, not DEMO_LIVE — that defaults True even offline.)
        globals()['LIVE_VENUE_MODE'] = True
        try:
            from exchanges.compat import get_account_equity
            bal = get_account_equity()
            if bal is None:
                raise RuntimeError("venue account equity unavailable")
            # LIVE-AUTHORITATIVE (2026-10-13): the account is SHARED, so the
            # account balance is only the STARTING BASE. From here on, equity
            # is owned by reconcile_live_performance() (our executions + our
            # positions only). sync_live_equity would overwrite equity with the
            # whole-account figure and re-import other bots' P&L — so it only
            # runs on a genuinely fresh ledger.
            fresh_ledger = (not state.get('total_trades', 0)
                            and not state.get('open_positions')
                            and not state.get('pnl_baseline_ts'))
            if fresh_ledger:
                sync_live_equity(state, bal)
                state['pnl_baseline_ts'] = int(time.time() * 1000)
                print(f"  Starting base from venue account: ${bal:,.2f} "
                      f"(live-authoritative P&L baseline armed)")
            else:
                print(f"  Account balance ${bal:,.2f} (shared account — context only, "
                      f"NOT our performance)")
                reconcile_live_performance(state, force=True)
        except Exception as e:
            raise SystemExit(f"Live equity unavailable: {e}")
    if state.get('kill_armed', False):
        print("  ⚠️  KILL SWITCH ARMED — runner is COOL (no new entries). Send /disarm to re-arm.")
    # Load meta-labeler
    meta_model, meta_threshold, meta_features = load_meta_labeler()
    if meta_model:
        print(f"  Meta-labeler: LOADED (threshold={meta_threshold:.2f}, features={len(meta_features) if meta_features else '?'})")
    else:
        print(f"  Meta-labeler: NOT LOADED (running without filter)")
    # Resolve the venue-neutral universe BEFORE leverage/history bootstrap so
    # delisted or data-less symbols stop generating per-cycle failures.
    validate_universe(state)
    # Set demo leverage (per-symbol overrides applied where the exchange rejects --leverage)
    from bybit_config import BYBIT_BASE
    print(f"  VENUE=bybit DEMO_LIVE={DEMO_LIVE} BASE={BYBIT_BASE if DEMO_LIVE else 'N/A'} USE_LIVE={USE_LIVE}")
    if _DEMO_IMPORT_ERR:
        print(f"  DEMO import failed: {_DEMO_IMPORT_ERR[:800]}")

    def _set_lev_with_backoff(sym, lev, max_retries=3):
        for attempt in range(max_retries):
            res, err = set_leverage(sym, lev)
            if not err:
                actual = float((res or {}).get('leverage', 0) or 0)
                if actual <= 0:
                    return None, f"exchange granted no leverage for {sym}"
                # Venues clamp (Bybit maxLeverage per instrument) — accept and
                # report; sizing reads the granted value via LEV cache below.
                # The old code aborted startup on any clamp; that made every
                # sub-20x instrument fatal.
                return {'symbol': sym, 'leverage': actual,
                        'clamped': bool((res or {}).get('clamped', actual != float(lev)))}, None
            if '418' in str(err) or 'Way too many requests' in str(err) or '10006' in str(err):
                wait = (2 ** attempt) * 2.0  # 2s, 4s, 8s
                print(f"  Set leverage {sym} {lev:g}x -> rate-limited (attempt {attempt+1}), waiting {wait:.0f}s...")
                time.sleep(wait)
                continue
            return None, err
        return None, err

    if DEMO_LIVE:
        GRANTED_LEV = globals().setdefault('_GRANTED_LEV', {})
        SESSION_TRADEABLE = globals().setdefault('_SESSION_TRADEABLE', set())
        SESSION_TRADEABLE.clear()
        for _sym in ASSETS:
            _lev = LEV_OVERRIDE.get(_sym, args.leverage)
            res, err = _set_lev_with_backoff(_sym, _lev)
            if err:
                print(f"  Set leverage {_sym} {_lev:g}x -> FAILED {err}")
                if ('-1121' in str(err) or 'Invalid symbol' in str(err)
                        or 'not listed on venue' in str(err)):
                    # Symbol not listed on this venue — skip it for this
                    # session, keep others.
                    print(f"  Venue SKIP {_sym}: absent here, excluded from session universe")
                    time.sleep(0.7)
                    continue
                raise SystemExit(2)
            else:
                _got = float((res or {}).get('leverage', _lev))
                _cl = ' (CLAMPED by venue)' if (res or {}).get('clamped') else ''
                GRANTED_LEV[_sym] = _got
                SESSION_TRADEABLE.add(_sym)
                print(f"  Set leverage {_sym} {_lev:g}x -> OK granted {_got:g}x{_cl}")
            time.sleep(0.7)  # throttle: 54 calls -> ~38s startup; keeps leverage API under rate limits
    # Paper/demo reconciliation BEFORE trading (cancels stale algos, closes
    # paper legs whose demo hedge vanished, sweeps demo orphans).
    reconcile_on_startup(state)
    stake = state['capital'] * args.stake * args.leverage
    print("=" * 60)
    print("  ALPHA 3 DRY MODE RUNNER - TRIPLE-BARRIER (TP/SL/TIMEOUT)")
    print("=" * 60)
    print(f"  Assets:   {' + '.join([s.replace('USDT','') for s in ASSETS])} ({args.interval}s polls, {len(ASSETS)} assets)")
    print(f"  Group:    {ALPHA3_GROUP}")
    print(f"  Engine:   momentum-K{K} direction, H={H} hold, breaker {MAX_CONSEC} losses -> {COOLDOWN} bars")
    print(f"  Exits:    TP {WIN_PCT*100:g}% / SL {abs(LOSS_PCT)*100:g}% market | TIMEOUT at bar {H} (market price)")
    print(f"  Capital:  ${state['capital']:,.2f} USDT")
    print(f"  Staking:  {args.stake*100:g}% margin (${state['capital']*args.stake:,.2f}) x {args.leverage:g}x = ${stake:,.2f}/trade (compounding)")
    print(f"  Interval: {args.interval}s")
    from bybit_config import BYBIT_BASE, BYBIT_IS_LIVE
    print(f"  Venue:    bybit ({'LIVE' if BYBIT_IS_LIVE else 'DEMO'} — {BYBIT_BASE})")
    print("=" * 60)
    sys.stdout.flush()

    running = True

    def handler(sig, frame):
        nonlocal running
        if FLATTEN_ON_SHUTDOWN:
            try:
                _flatten_positions(state)  # close positions, do NOT arm kill switch
                save_state(state)
            except Exception:
                pass
        print("\n  Shutting down...")
        running = False
    signal.signal(signal.SIGINT, handler)
    signal.signal(signal.SIGTERM, handler)

    cycle = 0
    while running:
        cycle += 1
        try:
            state = run_cycle(state, meta_model, meta_threshold, meta_features)
            save_state(state)
            if cycle % 60 == 0:
                reconcile_orphans_periodic(state)
            if args.once:
                print("  Single cycle done.")
                break
            time.sleep(args.interval)
        except KeyboardInterrupt:
            break
        except Exception as e:
            print(f"  ERROR cycle {cycle}: {e}")
            time.sleep(30)
    save_state(state)
    print(f"  Stopped. Equity: ${state['equity']:,.2f} | Trades: {state['total_trades']}")


if __name__ == '__main__':
    main()
