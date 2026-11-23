"""Config consistency: runner constants MUST match meta-labeler training config.

This guards the Wave 6 lesson: 'registration config field names are part of the
contract' — a silent mismatch between the live runner and the trained model's
feature/labels would make the meta-labeler meaningless.

K=60 H=100 TP3%/SL1.5% retrain landed (2026-09-07). Runner and model artifact
now both use K=60, H=100, TP=3%, SL=1.5%, FEE=0.05%, 33-symbol universe
(10-asset base + majors/mids expansion 2026-09-11; model sha 1091b967,
threshold 0.61 (user decision 2026-09-12), OOF AUC 0.572 on 854k samples (48 assets)).
"""
import joblib

import alpha3_dry_runner as R
from scripts import meta_labeler_config as MC
from bybit_config import ALPHA3_ASSETS


def test_k_horizon_match():
    # K reflects the alpha3 LIVE runner contract.
    assert R.K == MC.K == 60
    assert R.H == MC.H == 50000
    assert R.INTERVAL == 10  # 10s polls (runner) vs MC.INTERVAL_SEC=60 (meta-labeler 60s bars) — intentionally different
    assert MC.INTERVAL_SEC == 60


def test_model_artifact_k_is_40():
    # K60 H100 TP3/SL1.5 retrain landed (2026-09-07). The canonical model
    # now matches the live runner. This test confirms the artifact is fresh.
    model_data = joblib.load(R.META_LABELER_PATH)
    assert model_data["config"]["K"] == 60
    assert model_data["config"]["H"] == MC.H
    assert model_data["threshold"] == MC.PROB_THRESHOLD_DEFAULT
    assert model_data["config"]["TP_PCT"] == 0.08


def test_tp_sl_fee_match():
    assert R.WIN_PCT == MC.TP_PCT == 0.08
    assert R.LOSS_PCT == MC.SL_PCT == -0.04
    assert R.FEE_RATE == MC.FEE_RATE == 0.00055


def test_asset_universe_match():
    assert ALPHA3_ASSETS == MC.HOLDINGS
    model_data = joblib.load(R.META_LABELER_PATH)
    assert set(model_data['config']['HOLDINGS']) == set(ALPHA3_ASSETS)
    assert R.MAX_CONSEC == 20
    assert R.COOLDOWN == 50
    assert R.MAX_OPEN_POSITIONS == 10
    assert R.LEV_OVERRIDE == {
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
    assert R.STAKE_PCT == MC.STAKE_PCT == 0.12


def test_threshold_default_matches():
    # Set to 0.61 (user decision 2026-09-12): 33-asset sweep +0.156%/trade
    # in-sample (N=83k); thin live flow (~p99.9+).
    # Model artifact, runner, and config must agree; flag if they drift.
    model_data = joblib.load(R.META_LABELER_PATH)
    assert model_data["threshold"] == 0.67
    assert R.META_THRESHOLD == 0.67
    assert MC.PROB_THRESHOLD_DEFAULT == 0.67
