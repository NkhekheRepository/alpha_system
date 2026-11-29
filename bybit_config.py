#!/usr/bin/env python3
"""
Bybit V5 API configuration — supports mainnet and demo trading.

Set in .env (NEVER commit real keys; .env is gitignored):
  BYBIT_API_KEY=...        # from app.bybit.com (live) or demo.bybit.com (demo)
  BYBIT_API_SECRET=...
  BYBIT_DEMO=true          # api-demo.bybit.com (paper); false/absent = api.bybit.com (LIVE)
  BYBIT_RECV_WINDOW=5000   # signature validity window, ms (default 5000)

Account requirements (Unified Trading Account, one-way position mode):
  - Unified account with USDT linear perps enabled
  - Position mode: one-way (positionIdx=0); hedge mode is NOT supported
  - API key permissions: Derivatives trade read+write, Wallet read, Transfer OFF
  - IP restriction: none, or whitelist the server egress IP

Price feed (klines/tickers) works without keys on both networks.
Authenticated endpoints (orders, positions, balance) require keys.
"""

import os
from pathlib import Path

try:
    from dotenv import load_dotenv
    load_dotenv(Path(__file__).resolve().parent / '.env')
except Exception:
    pass

BYBIT_DEMO = os.environ.get('BYBIT_DEMO', '').lower() in ('1', 'true', 'yes', 'on')
BYBIT_LIVE = os.environ.get('BYBIT_LIVE', '').lower() in ('1', 'true', 'yes', 'on')

# Priority: LIVE (real money) > DEMO (paper) — never default to live.
if BYBIT_LIVE and not BYBIT_DEMO:
    BYBIT_BASE = 'https://api.bybit.com'
    BYBIT_IS_LIVE = True
else:
    BYBIT_BASE = 'https://api-demo.bybit.com'
    BYBIT_IS_LIVE = False

BYBIT_API_KEY = os.environ.get('BYBIT_API_KEY', '')
BYBIT_API_SECRET = os.environ.get('BYBIT_API_SECRET', '')
BYBIT_RECV_WINDOW = os.environ.get('BYBIT_RECV_WINDOW', '5000')

BYBIT_CATEGORY = 'linear'          # USDT-margined perpetuals only
BYBIT_ACCOUNT_TYPE = 'UNIFIED'     # Unified Trading Account
BYBIT_POSITION_IDX = 0             # one-way mode

# Alpha 3 tradable universe — venue-neutral (moved from binance_config.py on
# the Bybit cutover 2026-10-11; values unchanged). Symbols absent on a venue
# are excluded at runtime via Venue SKIP, never by editing this list.
ALPHA3_ASSETS = [
    'TRIAUSDT', 'QUSDT', 'MAGMAUSDT', 'TRADOORUSDT', 'APRUSDT', 'UAIUSDT',
    'DOODUSDT', 'BULLAUSDT', 'JCTUSDT', 'ZECUSDT', 'RAYSOLUSDT', 'XRPUSDT',
    'BTCUSDT', 'ETHUSDT', 'SOLUSDT', 'KOMAUSDT', 'VTHOUSDT', 'IOSTUSDT',
    'BEATUSDT', 'OPENAIUSDT', 'SNXUSDT', 'SUIUSDT', 'XLMUSDT', 'PUMPUSDT',
    '1000PEPEUSDT', 'BMTUSDT', 'EIGENUSDT', 'HEIUSDT', 'LINKUSDT', 'RENDERUSDT',
    'ROSEUSDT', 'XVGUSDT', 'ANTHROPICUSDT', 'HYPEUSDT', 'CRVUSDT', 'DASHUSDT',
    'ARBUSDT', 'INJUSDT', 'DOGEUSDT', 'UNIUSDT', 'JUPUSDT', 'XMRUSDT',
    'TAOUSDT', 'REZUSDT', 'FLOCKUSDT', 'ZESTUSDT', 'PONSUSDT', 'MARSCOINUSDT',
    'PAXGUSDT', 'FILUSDT', 'MTLUSDT', 'ARKUSDT', 'AINUSDT', 'POWERUSDT',
    'GUSDT', 'MYXUSDT', 'EVAAUSDT', 'ONEUSDT', 'NEARUSDT', 'STRKUSDT',
    'ARIAUSDT', 'PIEVERSEUSDT', 'ACEUSDT', 'ELSAUSDT', 'BLESSUSDT', 'DOSUSDT',
    'IDOLUSDT', 'AKEUSDT', 'SKYUSDT', 'NESAUSDT', 'HUSDT', 'MMTUSDT',
    'BTWUSDT', 'MUBARAKUSDT', 'BREVUSDT', 'CYBERUSDT', 'LSKUSDT', 'MONUSDT',
    'USELESSUSDT', 'LITUSDT', 'VVVUSDT', 'DGAIUSDT', 'ICNTUSDT', 'QNTUSDT',
    'ENSOUSDT', 'DRVUSDT', 'ENAUSDT', 'PUMPFUNUSDT', 'ZROUSDT', 'FARTCOINUSDT',
    'NIGHTUSDT', 'IRYSUSDT', 'PENGUUSDT', 'INITUSDT', 'WLDUSDT', 'TRUMPUSDT',
    'ALGOUSDT', 'AAVEUSDT', 'ONDOUSDT', 'WIFUSDT', '1000BONKUSDT', 'XPLUSDT',
    'TIAUSDT', 'VIRTUALUSDT', 'APTUSDT', 'AEROUSDT', 'ICPUSDT', 'ATOMUSDT',
    'ADAUSDT', 'OPUSDT', 'HBARUSDT',
]
ALPHA3_GROUP = 'pump'  # user-named universe group, surfaced in /status + dashboards
