#!/usr/bin/env python3
import sys, json, joblib, os, gc, random
from collections import Counter
from pathlib import Path
import numpy as np
import pandas as pd
from sklearn.ensemble import RandomForestClassifier
from sklearn.metrics import roc_auc_score, accuracy_score, precision_score, recall_score

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from meta_labeler_config import (
    K, H, TP_PCT, SL_PCT, FEE_RATE, HOLDINGS,
    PURGE_BARS, EMBARGO_BARS, N_SPLITS, MIN_TRADES_PER_FOLD,
    PROB_THRESHOLD_DEFAULT, RF_PARAMS,
)

FEATURE_FILE = Path(__file__).resolve().parent.parent / 'models' / 'labeled_features.csv'
MODEL_FILE = Path(__file__).resolve().parent.parent / 'models' / 'meta_labeler.joblib'
METRICS_FILE = Path(__file__).resolve().parent.parent / 'models' / 'meta_labeler_metrics.json'

def purged_kfold_indices(n_samples, times_ms=None, n_splits=N_SPLITS, purge=PURGE_BARS, embargo=EMBARGO_BARS):
    """Purged K-fold with TIMESTAMP-based exclusion (Phase 2, 2026-09-27).

    The old index-based purge removed `purge` ROWS around each test block, but
    rows are time-major/interleaved (~1.5 rows/timestamp), so 100 index-rows
    covered only ~66 timestamps < the 100-bar (100-minute) label horizon —
    labels bled across the boundary. Now exclusion is computed on bar open
    time: train rows within `purge` minutes before test-start or
    `purge+embargo` minutes after test-end are dropped. Falls back to the
    legacy index purge only when timestamps are unavailable.
    """
    indices = np.arange(n_samples)
    fold_size = n_samples // n_splits
    folds = []
    for i in range(n_splits):
        test_start = i * fold_size
        test_end = (i + 1) * fold_size if i < n_splits - 1 else n_samples
        test_idx = indices[test_start:test_end]
        if times_ms is not None:
            t = np.asarray(times_ms, dtype=np.float64)
            t0, t1 = t[test_start], t[test_end - 1]
            gap_ms = purge * 60_000
            egap_ms = (purge + embargo) * 60_000
            keep = (t < t0 - gap_ms) | (t > t1 + egap_ms)
            keep[test_start:test_end] = False
            train_idx = indices[keep]
        else:
            purge_start = max(0, test_start - purge)
            purge_end = min(n_samples, test_end + purge + embargo)
            train_idx = np.concatenate([indices[:purge_start], indices[purge_end:]])
        folds.append((train_idx, test_idx))
    return folds

def compute_metrics(y_true, y_pred, y_prob, prefix=""):
    return {
        f"{prefix}auc": float(roc_auc_score(y_true, y_prob)),
        f"{prefix}accuracy": float(accuracy_score(y_true, y_pred)),
        f"{prefix}precision": float(precision_score(y_true, y_pred, zero_division=0)),
        f"{prefix}recall": float(recall_score(y_true, y_pred, zero_division=0)),
        f"{prefix}n_samples": int(len(y_true)),
    }

def find_best_threshold(y_true, y_prob, thresholds=np.linspace(0.5, 0.9, 9)):
    best_thresh, best_score = 0.5, 0
    for thresh in thresholds:
        y_pred = (y_prob >= thresh).astype(int)
        if y_pred.sum() > 0:
            p = precision_score(y_true, y_pred, zero_division=0)
            r = recall_score(y_true, y_pred, zero_division=0)
            f1 = 2 * p * r / (p + r) if (p + r) > 0 else 0
            if f1 > best_score:
                best_score, best_thresh = f1, thresh
    return best_thresh, best_score

def load_balanced_sample(limit):
    samples_by_symbol = {sym: None for sym in HOLDINGS}
    counts = Counter()
    for chunk in pd.read_csv(FEATURE_FILE, chunksize=100_000):
        for sym in HOLDINGS:
            group = chunk[chunk['symbol'].eq(sym)]
            if group.empty:
                continue
            counts[sym] += len(group)
            current = samples_by_symbol[sym]
            if current is None:
                current = group.sample(n=min(limit, len(group)), random_state=42)
            else:
                current = pd.concat([current, group], ignore_index=True)
                if len(current) > limit:
                    current = current.sample(n=limit, random_state=42)
            samples_by_symbol[sym] = current
    missing = [sym for sym in HOLDINGS if samples_by_symbol[sym] is None]
    if missing:
        raise ValueError(f"training sample has no rows for configured assets: {', '.join(missing)}")
    df = pd.concat([samples_by_symbol[sym] for sym in HOLDINGS], ignore_index=True)
    df.sort_values(['time_idx', 'symbol'], inplace=True)
    return df, counts


def main():
    sample_per_symbol = 10_000
    print(f"Loading data from {FEATURE_FILE.name} using deterministic per-asset sampling...")
    df, counts = load_balanced_sample(sample_per_symbol)
    for col in df.columns:
        try:
            df[col] = pd.to_numeric(df[col])
        except (TypeError, ValueError):
            pass
    # Timestamp-major order: folds and the timestamp purge assume time order
    # (time_idx is positional per symbol and not comparable across symbols).
    df.sort_values(['open_time', 'symbol'], inplace=True, ignore_index=True)

    print(f"Sampled {len(df):,} rows across {len(counts)} assets.")
    exclude = ['time_idx', 'symbol', 'direction', 'entry_price', 'label', 'barrier_bar', 'open_time']
    feat_cols = [c for c in df.columns if c not in exclude]
    if 'open_time' not in df.columns:
        raise ValueError("labeled features lack open_time — regenerate with engineer_features (Phase 2 unification); timestamp purge requires it")
    X = df[feat_cols].values.astype(np.float32)
    y = df['label'].values.astype(np.int8)
    times_ms = df['open_time'].values.astype(np.int64)
    del df
    gc.collect()

    folds = purged_kfold_indices(len(X), times_ms=times_ms)
    all_test_probs, all_test_labels, fold_metrics = [], [], []

    for fold_idx, (train_idx, test_idx) in enumerate(folds):
        if len(test_idx) < MIN_TRADES_PER_FOLD:
            raise ValueError(f"fold {fold_idx + 1} has only {len(test_idx):,} rows")
        print(f"  Fold {fold_idx + 1}/{N_SPLITS}: train={len(train_idx):,}, test={len(test_idx):,}")
        X_train, y_train = X[train_idx], y[train_idx]
        X_test, y_test = X[test_idx], y[test_idx]

        model = RandomForestClassifier(**RF_PARAMS)  # single source (config); n_jobs=1: 3GB box OOM-kills at 2
        model.fit(X_train, y_train)

        test_prob = model.predict_proba(X_test)[:, 1]
        test_pred = (test_prob >= PROB_THRESHOLD_DEFAULT).astype(int)
        metrics = compute_metrics(y_test, test_pred, test_prob, f"fold{fold_idx}_")
        fold_metrics.append(metrics)
        print(f"    Test AUC: {metrics['fold'+str(fold_idx)+'_auc']:.3f}")

        all_test_probs.extend(test_prob)
        all_test_labels.extend(y_test)
        del model, X_train, y_train, X_test, y_test
        gc.collect()

    all_test_probs = np.array(all_test_probs, dtype=np.float32)
    all_test_labels = np.array(all_test_labels, dtype=np.int8)
    # Persist OOF predictions (Phase 2): the honest threshold curve must be
    # built from out-of-fold probabilities, never in-sample ones. ~2.3MB.
    np.save(str(MODEL_FILE.with_name('oof_probs.npy')), all_test_probs)
    np.save(str(MODEL_FILE.with_name('oof_labels.npy')), all_test_labels)
    if not np.any(all_test_probs >= PROB_THRESHOLD_DEFAULT):
        raise RuntimeError(f"OOF has no positive predictions at threshold {PROB_THRESHOLD_DEFAULT}")
    # DECOUPLED (Phase 2): select best_threshold on the FIRST time-half of OOF
    # and report its held-out quality on the SECOND half. Selecting and
    # reporting on the same OOF was a self-selection artifact.
    half = len(all_test_labels) // 2
    best_threshold, _ = find_best_threshold(all_test_labels[:half], all_test_probs[:half])
    held = (all_test_probs[half:] >= best_threshold).astype(int)
    best_threshold_heldout = {
        "precision": float(precision_score(all_test_labels[half:], held, zero_division=0)),
        "recall": float(recall_score(all_test_labels[half:], held, zero_division=0)),
        "n": int(half),
    }
    print(f"  best_threshold={best_threshold:.2f} held-out precision={best_threshold_heldout['precision']:.3f} recall={best_threshold_heldout['recall']:.3f}")
    model_params = dict(RF_PARAMS)
    oof_metrics = compute_metrics(
        all_test_labels,
        (all_test_probs >= PROB_THRESHOLD_DEFAULT).astype(int),
        all_test_probs,
        "oof_",
    )
    print(f"\n  Global OOF AUC: {oof_metrics['oof_auc']:.3f}")

    model = RandomForestClassifier(**RF_PARAMS)  # single source (config)
    model.fit(X, y)
    coverage = {sym: int(counts[sym]) for sym in HOLDINGS}
    model_data = {
        'model': model,
        'features': feat_cols,
        'threshold': PROB_THRESHOLD_DEFAULT,
        'best_threshold': best_threshold,
        'best_threshold_heldout': best_threshold_heldout,
        'oof_metrics': oof_metrics,
        'fold_metrics': fold_metrics,
        'config': {
            'K': K,
            'H': H,
            'TP_PCT': TP_PCT,
            'SL_PCT': SL_PCT,
            'FEE_RATE': FEE_RATE,
            'HOLDINGS': list(HOLDINGS),
            'PURGE_BARS': PURGE_BARS,
            'EMBARGO_BARS': EMBARGO_BARS,
            'N_SPLITS': N_SPLITS,
            'THRESHOLD': PROB_THRESHOLD_DEFAULT,
            'BEST_THRESHOLD': best_threshold,
            'SAMPLING': 'deterministic_per_asset_reservoir',
            'SAMPLE_PER_SYMBOL': sample_per_symbol,
            'RF_PARAMS': model_params,
            'MODEL_PARAMS': model_params,
        },
        'feature_importance': model.feature_importances_.tolist(),
        'trained_on': str(pd.Timestamp.utcnow()),
        'n_samples': len(X),
        'coverage': coverage,
    }
    joblib.dump(model_data, MODEL_FILE)
    with open(METRICS_FILE, 'w') as f:
        json.dump({
            'oof_metrics': oof_metrics,
            'fold_metrics': fold_metrics,
            'threshold': PROB_THRESHOLD_DEFAULT,
            'best_threshold': best_threshold,
            'n_samples': len(X),
            'coverage': coverage,
        }, f, indent=2)
    print("Saved model and metrics.")


if __name__ == '__main__':
    main()
