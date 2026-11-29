"""Shared constants for the Alpha 3 meta-labeler pipeline.

All parameters match alpha3_dry_runner.py exactly — the meta-labeler
must label what the runner actually trades.

K note (2026-09-07): alpha3 moved K=40 -> K=60, H=75 -> H=100, TP 2.5% -> 3%,
 SL 2% -> 1.5% (user deploy; barrier stats H100 WR26.7% K60 best).
 K here now reflects the live runner. The canonical model artifact
 (models/meta_labeler.joblib) stores config.K=60, same retrain date.
 Verified feature set is K-independent; the retrain is required because the
 label/signal set (momentum direction) changes with K.
"""

K = 60            # momentum lookback (bars, alpha3 live runner)
H = 50000          # hold horizon (bars)
WARMUP = 200        # bars before first entry allowed (entry only; keep independent of H so trades run)
TP_PCT = 0.08      # +8% take-profit (user decision 2026-10-30)
SL_PCT = -0.04     # -4% stop-loss (user decision 2026-11-18)
FEE_RATE = 0.00055  # 0.055% taker fee per side (Bybit linear USDT perp; was Binance 0.05%)
INTERVAL_SEC = 60  # 1-minute bars
HOLDINGS = [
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

# Training parameters
PURGE_BARS = H        # purge gap between train/test (≥ label horizon)
EMBARGO_BARS = H      # embargo after test set to prevent leakage
N_SPLITS = 5          # purged K-fold splits
MIN_TRADES_PER_FOLD = 20  # minimum trades for a valid fold
RF_PARAMS = {
    'n_estimators': 300,
    'max_depth': 12,
    'min_samples_leaf': 100,
    'max_features': 'sqrt',
    'class_weight': 'balanced_subsample',
    'random_state': 42,
    'n_jobs': 1,  # 3GB box OOM-kills at n_jobs=2 on 2.3M-row 33-asset surface (2026-09-11); fitted model bit-identical given random_state=42 (parallelism only)
}  # Phase-2 capacity (2026-09-27): 50 trees/depth-6/leaf-50 could not express tail structure; train_meta_labeler reads this dict (single source)
PROB_THRESHOLD_DEFAULT = 0.67

# Additional constants for Telegram bot compatibility
LEVERAGE = 20
STAKE_PCT = 0.12
WIN_PCT = 0.08    # +8% take-profit
LOSS_PCT = -0.04 # -4% stop-loss
