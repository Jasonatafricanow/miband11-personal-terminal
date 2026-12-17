"""Offline Clinical PSG Cross-Validation on PhysioNet Walch Sleep-Accel (2019, N=31).

Hardware-faithful evaluation of Mi Band 11's physiological sleep staging pipeline against
31 Apple Watch + clinical 30-second Polysomnography (PSG) nights:

1. Downsamples 50 Hz tri-axial wrist acceleration to Mi Band 11's exact 1 Hz 2-bit motion
   encoding (`type=0x00`: `2=still, 1=micro-motion, 0=active/turn`) while also retaining
   continuous 50 Hz activity counts to quantify firmware quantization loss.
2. Evaluates our ZERO-TRAINING production `reconstruct_physiological_stages()` HMM+Viterbi
   engine directly on all 31 clinical PSG nights.
3. Runs strict Leave-One-Subject-Out (31-fold LOSO, zero leakage) cross-validation for
   lightweight interpretable emission models (Logistic Regression / GBDT) with & without
   empirically learned HMM Viterbi decoding across 4-stage (W/L/D/R), 3-stage (W/NREM/REM),
   and 2-stage (Wake/Sleep) tasks.
4. Performs modality & quantization ablations plus a Fragmented-Sleep & Brief-Awakening
   (<5 min vs >=5 min) over-smoothing audit.

Dataset:
  Walch O, Huang Y, Forger D, Goldstein C. Sleep stage prediction with raw acceleration
  and photoplethysmography heart rate data derived from a consumer wearable device.
  Sleep. 2019;42(12):zsz180. PhysioNet sleep-accel v1.0.0.
"""

from __future__ import annotations

import argparse
import json
import math
import sys
import time
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd
from scipy.ndimage import uniform_filter1d
from sklearn.ensemble import HistGradientBoostingClassifier
from sklearn.linear_model import LogisticRegression
from sklearn.preprocessing import StandardScaler

# Allow importing miband_sync directly from repo root
REPO_ROOT = Path(__file__).resolve().parents[1] / "miband-sync"
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from miband_sync.sleep_calibrator import (  # noqa: E402
    STAGE_CODE_AWAKE,
    STAGE_CODE_DEEP,
    STAGE_CODE_LIGHT,
    STAGE_CODE_REM,
    _HMM_TRANS_PROB,
    compute_cohen_kappa,
    reconstruct_physiological_stages,
)

# Canonical 4-class index order: 0=AWAKE, 1=LIGHT, 2=DEEP, 3=REM
IDX_TO_CODE = (STAGE_CODE_AWAKE, STAGE_CODE_LIGHT, STAGE_CODE_DEEP, STAGE_CODE_REM)
CODE_TO_IDX = {c: i for i, c in enumerate(IDX_TO_CODE)}
CLASS_NAMES_4 = ("AWAKE", "LIGHT", "DEEP", "REM")

# Walch PSG label mapping: 0=Wake, 1=N1, 2=N2, 3=N3/Deep, 5=REM, -1=Unscored
PSG_TO_4 = {0: 0, 1: 1, 2: 1, 3: 2, 5: 3}


def _map_3class(arr: np.ndarray) -> np.ndarray:
    """Map 4-class [0=W, 1=L, 2=D, 3=R] -> 3-class [0=Wake, 1=NREM, 2=REM]."""
    out = np.empty_like(arr)
    out[arr == 0] = 0
    out[(arr == 1) | (arr == 2)] = 1
    out[arr == 3] = 2
    return out


def _map_2class(arr: np.ndarray) -> np.ndarray:
    """Map 4-class [0=W, 1=L, 2=D, 3=R] -> 2-class [0=Wake, 1=Sleep]."""
    return (arr > 0).astype(np.int64)


def _cohen_kappa_matrix(pred: np.ndarray, truth: np.ndarray, n_classes: int) -> dict[str, Any]:
    pred = np.asarray(pred, dtype=np.int64)
    truth = np.asarray(truth, dtype=np.int64)
    valid = (truth >= 0) & (truth < n_classes) & (pred >= 0) & (pred < n_classes)
    p = pred[valid]
    t = truth[valid]
    n = int(len(t))
    if n == 0:
        return {"n": 0, "accuracy": 0.0, "kappa": 0.0, "macroF1": 0.0, "cm": [[0] * n_classes for _ in range(n_classes)]}
    cm = np.zeros((n_classes, n_classes), dtype=np.int64)
    np.add.at(cm, (t, p), 1)
    po = float(np.trace(cm)) / float(n)
    row_s = cm.sum(axis=1).astype(np.float64)
    col_s = cm.sum(axis=0).astype(np.float64)
    pe = float(np.dot(row_s, col_s)) / float(n * n)
    kappa = (po - pe) / (1.0 - pe) if (1.0 - pe) > 1e-12 else 0.0

    f1s: list[float] = []
    per_cls: dict[int, dict[str, float]] = {}
    for c in range(n_classes):
        tp = float(cm[c, c])
        prec = tp / col_s[c] if col_s[c] > 0 else 0.0
        rec = tp / row_s[c] if row_s[c] > 0 else 0.0
        f1 = (2.0 * prec * rec / (prec + rec)) if (prec + rec) > 0 else 0.0
        per_cls[c] = {
            "support": int(row_s[c]),
            "predicted": int(col_s[c]),
            "precision": round(prec, 4),
            "recall": round(rec, 4),
            "f1": round(f1, 4),
        }
        if row_s[c] > 0:
            f1s.append(f1)
    return {
        "n": n,
        "accuracy": round(po, 4),
        "kappa": round(kappa, 4),
        "macroF1": round(float(np.mean(f1s)) if f1s else 0.0, 4),
        "perClass": per_cls,
        "cm": cm.tolist(),
    }


def _extract_subject_60s(data_root: Path, sid: str) -> dict[str, Any]:
    """Load 1 Walch subject and extract hardware-faithful 1-minute aligned features + PSG labels."""
    lbl_df = pd.read_csv(
        data_root / "labels" / f"{sid}_labeled_sleep.txt",
        sep=r"\s+",
        header=None,
        names=["t", "stage"],
    )
    t_lbl = lbl_df["t"].to_numpy(dtype=np.float64)
    s_lbl = lbl_df["stage"].to_numpy(dtype=np.int64)
    t_start = 0.0
    t_end = float(t_lbl[-1]) + 30.0
    n_min = int(math.floor((t_end - t_start) / 60.0))

    # Align 30s PSG epochs -> 60s minutes (pairs of 2x30s; if mixed, prioritize Wake > REM > Deep > Light
    # only if one is Wake else take the second/dominant epoch; skip unscored -1)
    y60 = np.full(n_min, -1, dtype=np.int64)
    lbl_map = {int(round(tt)): int(ss) for tt, ss in zip(t_lbl, s_lbl)}
    for m in range(n_min):
        s0 = PSG_TO_4.get(lbl_map.get(m * 60, -1), -1)
        s1 = PSG_TO_4.get(lbl_map.get(m * 60 + 30, -1), -1)
        if s0 >= 0 and s1 >= 0:
            if s0 == s1:
                y60[m] = s0
            elif s0 == 0 or s1 == 0:
                y60[m] = 0  # Any 30s wake within the minute preserves wake sensitivity
            else:
                y60[m] = s1
        elif s0 >= 0:
            y60[m] = s0
        elif s1 >= 0:
            y60[m] = s1

    # Load Apple Watch HR (comma-separated: time_sec,bpm)
    hr_df = pd.read_csv(
        data_root / "heart_rate" / f"{sid}_heartrate.txt",
        header=None,
        names=["t", "hr"],
    )
    hr_t = hr_df["t"].to_numpy(dtype=np.float64)
    hr_v = hr_df["hr"].to_numpy(dtype=np.float64)
    mask_hr = (hr_t >= -600.0) & (hr_t <= t_end + 600.0) & (hr_v >= 30.0) & (hr_v <= 180.0)
    hr_t = hr_t[mask_hr]
    hr_v = hr_v[mask_hr]

    # Per-minute HR mean, within-minute HR SD, successive HR-diff RMSSD proxy (ms)
    hr_mean = np.full(n_min, np.nan, dtype=np.float64)
    hr_sd_1m = np.full(n_min, np.nan, dtype=np.float64)
    rmssd_proxy = np.full(n_min, np.nan, dtype=np.float64)
    if len(hr_t) > 0:
        min_idx = np.floor(hr_t / 60.0).astype(np.int64)
        for m in range(n_min):
            vals = hr_v[min_idx == m]
            if len(vals) >= 1:
                hr_mean[m] = float(np.mean(vals))
            if len(vals) >= 3:
                hr_sd_1m[m] = float(np.std(vals))
                ibi_ms = 60000.0 / vals
                diffs = np.diff(ibi_ms)
                diffs = diffs[np.abs(diffs) < 250.0]
                if len(diffs) >= 2:
                    rmssd_proxy[m] = float(np.sqrt(np.mean(diffs * diffs)))

    # Interpolate brief missing HR minutes cleanly inside the night
    valid_hr = np.isfinite(hr_mean)
    if valid_hr.sum() >= 2:
        xs = np.arange(n_min, dtype=np.float64)
        hr_filled = np.interp(xs, xs[valid_hr], hr_mean[valid_hr])
    else:
        hr_filled = np.full(n_min, 62.0, dtype=np.float64)

    valid_sd = np.isfinite(hr_sd_1m)
    hr_sd_filled = np.interp(np.arange(n_min), np.where(valid_sd)[0], hr_sd_1m[valid_sd]) if valid_sd.sum() >= 2 else np.full(n_min, 2.0)

    valid_rm = np.isfinite(rmssd_proxy)
    rmssd_filled = np.interp(np.arange(n_min), np.where(valid_rm)[0], rmssd_proxy[valid_rm]) if valid_rm.sum() >= 2 else np.full(n_min, 40.0)

    # Load 50 Hz tri-axial wrist acceleration (space-separated: time_sec x y z)
    mot_df = pd.read_csv(
        data_root / "motion" / f"{sid}_acceleration.txt",
        sep=r"\s+",
        header=None,
        names=["t", "x", "y", "z"],
        dtype=np.float64,
    )
    mt = mot_df["t"].to_numpy(dtype=np.float64)
    in_win = (mt >= 0.0) & (mt < n_min * 60.0)
    mt = mt[in_win]
    mx = mot_df["x"].to_numpy(dtype=np.float64)[in_win]
    my = mot_df["y"].to_numpy(dtype=np.float64)[in_win]
    mz = mot_df["z"].to_numpy(dtype=np.float64)[in_win]

    # Dynamic acceleration magnitude deviation from gravity |sqrt(x^2+y^2+z^2) - 1.0| + jerk
    n_sec = n_min * 60
    sec_dyn = np.zeros(n_sec, dtype=np.float64)
    if len(mt) > 1:
        mag = np.sqrt(mx * mx + my * my + mz * mz)
        # First-difference vector jerk is immune to accelerometer bias/gravity calibration drift!
        dx = np.diff(mx, prepend=mx[0])
        dy = np.diff(my, prepend=my[0])
        dz = np.diff(mz, prepend=mz[0])
        jerk = np.sqrt(dx * dx + dy * dy + dz * dz)
        dyn = np.maximum(np.abs(mag - 1.0), jerk * 1.5)
        s_idx = np.clip(np.floor(mt).astype(np.int64), 0, n_sec - 1)
        # Peak dynamic acceleration per 1-second bin (fast vectorized reduce)
        np.maximum.at(sec_dyn, s_idx, dyn)

    # 1) Continuous 50Hz-derived activity count per minute (Walch 2019 style: sum of 1s dynamic bursts)
    sec_dyn_2d = sec_dyn.reshape(n_min, 60)
    cont_act_sum = sec_dyn_2d.sum(axis=1)
    cont_act_max = sec_dyn_2d.max(axis=1)
    cont_act_log = np.log1p(cont_act_sum * 10.0)

    # 2) Hardware-faithful Mi Band 11 `type=0x00` 1 Hz 2-bit wrist quantization:
    #    2 = still (<0.045g), 1 = micro-motion (0.045..0.14g), 0 = active/turn (>=0.14g)
    #    Thresholds chosen to match Mi Band 11 empirical nocturnal stillness (~92-97% still during sleep).
    q_active = (sec_dyn_2d >= 0.14)
    q_micro = (sec_dyn_2d >= 0.045) & (~q_active)
    q_any = q_active | q_micro

    mb_active_sec = q_active.sum(axis=1).astype(np.float64)
    mb_motion_sec = q_any.sum(axis=1).astype(np.float64)
    mb_active_pct = mb_active_sec / 60.0
    mb_motion_pct = mb_motion_sec / 60.0

    # Longest contiguous active/motion bout per minute (exact `maxBoutSec` used in sleep_calibrator.py!)
    mb_max_bout = np.zeros(n_min, dtype=np.float64)
    for m in range(n_min):
        row = q_any[m]
        if not row.any():
            continue
        cur = 0
        best = 0
        for v in row:
            if v:
                cur += 1
                if cur > best:
                    best = cur
            else:
                cur = 0
        mb_max_bout[m] = float(best)

    # Steps per minute (for zero-training reconstruct_physiological_stages)
    steps_1m = np.zeros(n_min, dtype=np.int64)
    steps_path = data_root / "steps" / f"{sid}_steps.txt"
    if steps_path.is_file():
        st_df = pd.read_csv(steps_path, header=None, names=["t", "s"])
        st_t = st_df["t"].to_numpy(dtype=np.float64)
        st_v = st_df["s"].to_numpy(dtype=np.float64)
        for tt, vv in zip(st_t, st_v):
            if 0.0 <= tt < n_min * 60.0 and vv > 0:
                # Walch steps are reported in 10-minute bins -> spread conservatively only if active
                idx = int(tt // 60.0)
                if 0 <= idx < n_min and mb_active_sec[idx] >= 5:
                    steps_1m[idx] += int(round(vv))

    return {
        "sid": sid,
        "n_min": n_min,
        "y60": y60,
        "hr": hr_filled,
        "hr_sd_1m": hr_sd_filled,
        "rmssd_proxy": rmssd_filled,
        "cont_act_log": cont_act_log,
        "cont_act_max": cont_act_max,
        "mb_active_pct": mb_active_pct,
        "mb_motion_pct": mb_motion_pct,
        "mb_active_sec": mb_active_sec,
        "mb_max_bout": mb_max_bout,
        "steps_1m": steps_1m,
    }


def load_or_build_dataset(data_root: Path, cache_path: Path) -> list[dict[str, Any]]:
    if cache_path.is_file():
        z = np.load(cache_path, allow_pickle=True)
        return list(z["subjects"])

    sids = sorted(p.name.split("_")[0] for p in (data_root / "labels").glob("*_labeled_sleep.txt"))
    t0 = time.time()
    subjects: list[dict[str, Any]] = []
    for idx, sid in enumerate(sids, 1):
        subj = _extract_subject_60s(data_root, sid)
        subjects.append(subj)
        print(f"  [{idx:2d}/{len(sids)}] {sid}: {subj['n_min']} min (valid={(subj['y60']>=0).sum()})", flush=True)
    print(f"Extracted {len(subjects)} subjects in {time.time() - t0:.1f}s")
    np.savez_compressed(cache_path, subjects=np.array(subjects, dtype=object))
    return subjects


def build_feature_matrix(subj: dict[str, Any], *, mode: str = "miband11_full") -> np.ndarray:
    """Build strictly within-night scale-invariant features (zero cross-subject leakage).

    Modes:
      - `miband11_full`: Mi Band 11 1 Hz 2-bit quantized motion + HR + Borbély clock proxy
      - `continuous_50hz`: Full continuous 50 Hz accel + HR + Borbély clock proxy (quantization upper bound)
      - `hr_clock_only`: HR + Borbély clock proxy only (no motion)
      - `motion_clock_only`: Mi Band 11 1 Hz 2-bit motion + Borbély clock proxy only (no HR)
    """
    n = int(subj["n_min"])
    hr = subj["hr"].astype(np.float64)
    hr_sd1 = subj["hr_sd_1m"].astype(np.float64)
    rmssd = subj["rmssd_proxy"].astype(np.float64)

    # Robust within-night personal HR normalization (median & IQR)
    hr_med = float(np.median(hr))
    hr_p10 = float(np.percentile(hr, 10))
    hr_iqr = max(3.0, float(np.percentile(hr, 75) - np.percentile(hr, 25)) / 1.35)
    hr_z = np.clip((hr - hr_med) / hr_iqr, -4.0, 5.0)
    hr_above_p10 = np.clip((hr - hr_p10) / hr_iqr, -2.0, 6.0)

    # Multi-scale HR dynamics (5m, 15m, 30m mean & local SD — captures REM variability & N3 stability!)
    hr_ma5 = uniform_filter1d(hr_z, size=5, mode="nearest")
    hr_ma15 = uniform_filter1d(hr_z, size=15, mode="nearest")
    hr_ma30 = uniform_filter1d(hr_z, size=30, mode="nearest")
    hr_diff_trend = hr_ma5 - hr_ma30
    hr_sq5 = uniform_filter1d(hr_z * hr_z, size=5, mode="nearest")
    hr_roll_sd5 = np.sqrt(np.maximum(0.0, hr_sq5 - hr_ma5 * hr_ma5))
    hr_sq15 = uniform_filter1d(hr_z * hr_z, size=15, mode="nearest")
    hr_roll_sd15 = np.sqrt(np.maximum(0.0, hr_sq15 - hr_ma15 * hr_ma15))
    hr_sd1_z = np.clip((hr_sd1 - np.median(hr_sd1)) / max(0.5, np.std(hr_sd1)), -3.0, 4.0)
    rmssd_log = np.log1p(np.clip(rmssd, 1.0, 300.0))
    rmssd_z = np.clip((rmssd_log - np.median(rmssd_log)) / max(0.15, np.std(rmssd_log)), -3.0, 3.0)
    rmssd_ma5 = uniform_filter1d(rmssd_z, size=5, mode="nearest")

    hr_feats = np.column_stack([
        hr_z,
        hr_above_p10,
        hr_ma5,
        hr_ma15,
        hr_diff_trend,
        hr_roll_sd5,
        hr_roll_sd15,
        hr_sd1_z,
        rmssd_z,
        rmssd_ma5,
    ])

    # Mi Band 11 1 Hz 2-bit quantized motion features (exact `v6_highfreq.py` fields!)
    mp = subj["mb_motion_pct"].astype(np.float64)
    ap = subj["mb_active_pct"].astype(np.float64)
    bout = np.log1p(subj["mb_max_bout"].astype(np.float64))
    mp_ma5 = uniform_filter1d(mp, size=5, mode="nearest")
    mp_ma15 = uniform_filter1d(mp, size=15, mode="nearest")
    ap_ma5 = uniform_filter1d(ap, size=5, mode="nearest")
    bout_ma5 = uniform_filter1d(bout, size=5, mode="nearest")
    still_run = uniform_filter1d((mp <= 0.03).astype(np.float64), size=11, mode="nearest")
    mb_mot_feats = np.column_stack([
        np.log1p(mp * 60.0),
        np.log1p(ap * 60.0),
        bout,
        np.log1p(mp_ma5 * 60.0),
        np.log1p(mp_ma15 * 60.0),
        np.log1p(ap_ma5 * 60.0),
        bout_ma5,
        still_run,
    ])

    # Continuous 50 Hz accel features (upper bound ablation)
    c_log = subj["cont_act_log"].astype(np.float64)
    c_max = np.log1p(subj["cont_act_max"].astype(np.float64) * 10.0)
    c_ma5 = uniform_filter1d(c_log, size=5, mode="nearest")
    c_ma15 = uniform_filter1d(c_log, size=15, mode="nearest")
    c_ma30 = uniform_filter1d(c_log, size=30, mode="nearest")
    c_sd5 = np.sqrt(np.maximum(0.0, uniform_filter1d(c_log * c_log, size=5, mode="nearest") - c_ma5 * c_ma5))
    cont_mot_feats = np.column_stack([c_log, c_max, c_ma5, c_ma15, c_ma30, c_sd5, bout, still_run])

    # Borbély two-process circadian / homeostatic clock proxy (Walch 2019!)
    t_min = np.arange(n, dtype=np.float64)
    t_hr = t_min / 60.0
    rel = t_min / max(1.0, float(n - 1))
    proc_s = np.exp(-t_min / 150.0)
    cos95 = np.cos(2.0 * np.pi * t_min / 95.0)
    sin95 = np.sin(2.0 * np.pi * t_min / 95.0)
    clock_feats = np.column_stack([t_hr, rel, proc_s, cos95, sin95])

    if mode == "miband11_full":
        return np.hstack([hr_feats, mb_mot_feats, clock_feats])
    if mode == "continuous_50hz":
        return np.hstack([hr_feats, cont_mot_feats, clock_feats])
    if mode == "hr_clock_only":
        return np.hstack([hr_feats, clock_feats])
    if mode == "motion_clock_only":
        return np.hstack([mb_mot_feats, clock_feats])
    raise ValueError(f"Unknown mode: {mode}")


def estimate_transition_matrix(ys: list[np.ndarray], n_classes: int = 4, alpha: float = 1.0) -> tuple[np.ndarray, np.ndarray]:
    """Empirical first-order Markov transition matrix + initial distribution from training PSG nights."""
    counts = np.full((n_classes, n_classes), alpha, dtype=np.float64)
    init_c = np.full(n_classes, alpha, dtype=np.float64)
    for y in ys:
        valid = y[(y >= 0) & (y < n_classes)]
        if len(valid) > 0:
            init_c[valid[0]] += 1.0
        for a, b in zip(y[:-1], y[1:]):
            if 0 <= a < n_classes and 0 <= b < n_classes:
                counts[a, b] += 1.0
    trans = counts / counts.sum(axis=1, keepdims=True)
    init = init_c / init_c.sum()
    return init, trans


def viterbi_decode_probs(
    probs: np.ndarray,
    init_prob: np.ndarray,
    trans_prob: np.ndarray,
    *,
    class_prior: np.ndarray | None = None,
    trans_weight: float = 1.0,
) -> np.ndarray:
    """Standard MAP Viterbi decoder converting calibrated posteriors P(s_t | x_t) into HMM sequence."""
    n, k = probs.shape
    eps = 1e-9
    log_p = np.log(np.clip(probs, eps, 1.0))
    if class_prior is not None:
        # Convert posterior P(s|x) to scaled emission likelihood log P(x|s) ~ log P(s|x) - log P(s)
        log_p = log_p - np.log(np.clip(class_prior, eps, 1.0))[None, :]
    log_a = np.log(np.clip(trans_prob, eps, 1.0)) * float(trans_weight)
    log_pi = np.log(np.clip(init_prob, eps, 1.0))

    dp = np.zeros((n, k), dtype=np.float64)
    bp = np.zeros((n, k), dtype=np.int64)
    dp[0] = log_pi + log_p[0]
    for t in range(1, n):
        scores = dp[t - 1][:, None] + log_a  # (prev, cur)
        bp[t] = np.argmax(scores, axis=0)
        dp[t] = scores[bp[t], np.arange(k)] + log_p[t]

    path = np.zeros(n, dtype=np.int64)
    path[-1] = int(np.argmax(dp[-1]))
    for t in range(n - 2, -1, -1):
        path[t] = bp[t + 1, path[t + 1]]
    return path


def eval_zero_training_production_calibrator(subjects: list[dict[str, Any]]) -> dict[str, Any]:
    """Run our exact production `reconstruct_physiological_stages()` with ZERO Walch training."""
    all_pred: list[np.ndarray] = []
    all_truth: list[np.ndarray] = []
    subj_kappas_4: list[float] = []
    subj_kappas_2: list[float] = []

    base_ms = 1_797_000_000_000  # arbitrary aligned epoch start
    for subj in subjects:
        n = int(subj["n_min"])
        y = subj["y60"]
        act_rows = []
        mot1hz_by_min = {}
        hrv_rows = []
        start_min = base_ms // 60_000
        for m in range(n):
            ts_ms = (start_min + m) * 60_000
            ap = float(subj["mb_active_pct"][m])
            mp = float(subj["mb_motion_pct"][m])
            inten = 2 if ap >= 0.22 else (1 if mp >= 0.05 else 0)
            act_rows.append(
                {
                    "ts_ms": ts_ms,
                    "steps": int(subj["steps_1m"][m]),
                    "heart_rate": int(round(subj["hr"][m])),
                    "raw_intensity": inten,
                    "raw_kind": 7 if mp < 0.10 else 0,
                    "stress": None,
                }
            )
            mot1hz_by_min[start_min + m] = {
                "motionPct": mp,
                "activePct": ap,
                "activeSec": float(subj["mb_active_sec"][m]),
                "maxBoutSec": float(subj["mb_max_bout"][m]),
            }
            if m % 10 == 5:
                hrv_rows.append({"ts_ms": ts_ms, "hrv_ms": int(round(np.clip(subj["rmssd_proxy"][m], 15.0, 140.0)))})

        stages, _totals = reconstruct_physiological_stages(
            device_id=f"walch-{subj['sid']}",
            start_ts_ms=start_min * 60_000,
            wakeup_ts_ms=(start_min + n) * 60_000,
            activity_rows=act_rows,
            hrv_rows=hrv_rows,
            v6_highfreq={"motion1hzByMin": mot1hz_by_min},
        )
        # Expand stages back to per-minute 4-class index array
        pred = np.full(n, 1, dtype=np.int64)
        for i, st in enumerate(stages):
            s_m = int(st.ts_ms // 60_000) - start_min
            e_m = (int(stages[i + 1].ts_ms // 60_000) - start_min) if (i + 1 < len(stages)) else n
            c_idx = CODE_TO_IDX.get(int(st.stage_code), 1)
            pred[max(0, s_m) : min(n, e_m)] = c_idx

        valid = y >= 0
        all_pred.append(pred[valid])
        all_truth.append(y[valid])
        subj_kappas_4.append(_cohen_kappa_matrix(pred[valid], y[valid], 4)["kappa"])
        subj_kappas_2.append(_cohen_kappa_matrix(_map_2class(pred[valid]), _map_2class(y[valid]), 2)["kappa"])

    P = np.concatenate(all_pred)
    T = np.concatenate(all_truth)
    return {
        "m4": _cohen_kappa_matrix(P, T, 4),
        "m3": _cohen_kappa_matrix(_map_3class(P), _map_3class(T), 3),
        "m2": _cohen_kappa_matrix(_map_2class(P), _map_2class(T), 2),
        "subjMeanKappa4": round(float(np.mean(subj_kappas_4)), 4),
        "subjSdKappa4": round(float(np.std(subj_kappas_4)), 4),
        "subjMeanKappa2": round(float(np.mean(subj_kappas_2)), 4),
        "perSubjectPred": all_pred,
        "perSubjectTruth": all_truth,
    }


def eval_loso_group(
    subjects: list[dict[str, Any]],
    *,
    mode: str = "miband11_full",
    classifier: str = "logreg_unbalanced",
    decode_variants: list[tuple[str, bool, float]],
) -> dict[str, dict[str, Any]]:
    """Strict 31-fold LOSO CV: fit ONCE per fold, decode multiple HMM transition-weight variants."""
    feats = [build_feature_matrix(s, mode=mode) for s in subjects]
    ys = [s["y60"] for s in subjects]
    n_subj = len(subjects)

    acc: dict[str, dict[str, list[Any]]] = {
        vname: {"pred": [], "truth": [], "k4": [], "k3": [], "k2": [], "full": []}
        for vname, _, _ in decode_variants
    }

    for hold in range(n_subj):
        X_tr_list = []
        y_tr_list = []
        ys_tr_seq = []
        for j in range(n_subj):
            if j == hold:
                continue
            valid = ys[j] >= 0
            X_tr_list.append(feats[j][valid])
            y_tr_list.append(ys[j][valid])
            ys_tr_seq.append(ys[j])
        X_tr = np.vstack(X_tr_list)
        y_tr = np.concatenate(y_tr_list)

        scaler = StandardScaler()
        X_tr_s = scaler.fit_transform(X_tr)
        X_te_s = scaler.transform(feats[hold])

        if classifier == "logreg":
            clf = LogisticRegression(max_iter=400, C=0.5, class_weight="balanced")
        elif classifier == "logreg_unbalanced":
            clf = LogisticRegression(max_iter=400, C=0.5)
        elif classifier == "gbdt":
            clf = HistGradientBoostingClassifier(
                max_iter=100,
                max_depth=4,
                learning_rate=0.07,
                min_samples_leaf=40,
                l2_regularization=2.0,
                random_state=42,
            )
        else:
            raise ValueError(classifier)

        clf.fit(X_tr_s, y_tr)
        probs = clf.predict_proba(X_te_s)
        full_probs = np.full((len(X_te_s), 4), 1e-6, dtype=np.float64)
        for col_i, cls_id in enumerate(clf.classes_):
            full_probs[:, int(cls_id)] = probs[:, col_i]

        init_p, trans_p = estimate_transition_matrix(ys_tr_seq, n_classes=4, alpha=1.0)
        prior = None if classifier == "logreg" else np.bincount(y_tr, minlength=4) / float(len(y_tr))
        y_te = ys[hold]
        valid_te = y_te >= 0
        t_v = y_te[valid_te]

        for vname, use_hmm, tw in decode_variants:
            if use_hmm:
                # Posterior-Viterbi (class_prior=None avoids prior double-counting on windowed features)
                pred_full = viterbi_decode_probs(
                    full_probs, init_p, trans_p, class_prior=None, trans_weight=tw
                )
            else:
                pred_full = np.argmax(full_probs, axis=1)
            p_v = pred_full[valid_te]
            slot = acc[vname]
            slot["pred"].append(p_v)
            slot["truth"].append(t_v)
            slot["k4"].append(_cohen_kappa_matrix(p_v, t_v, 4)["kappa"])
            slot["k3"].append(_cohen_kappa_matrix(_map_3class(p_v), _map_3class(t_v), 3)["kappa"])
            slot["k2"].append(_cohen_kappa_matrix(_map_2class(p_v), _map_2class(t_v), 2)["kappa"])
            slot["full"].append((subjects[hold]["sid"], pred_full, y_te))

    out: dict[str, dict[str, Any]] = {}
    for vname, _, _ in decode_variants:
        slot = acc[vname]
        P = np.concatenate(slot["pred"])
        T = np.concatenate(slot["truth"])
        out[vname] = {
            "m4": _cohen_kappa_matrix(P, T, 4),
            "m3": _cohen_kappa_matrix(_map_3class(P), _map_3class(T), 3),
            "m2": _cohen_kappa_matrix(_map_2class(P), _map_2class(T), 2),
            "subjMeanKappa4": round(float(np.mean(slot["k4"])), 4),
            "subjSdKappa4": round(float(np.std(slot["k4"])), 4),
            "subjMeanKappa3": round(float(np.mean(slot["k3"])), 4),
            "subjMeanKappa2": round(float(np.mean(slot["k2"])), 4),
            "perSubjFull": slot["full"],
        }
    return out


def audit_fragmented_sleep_and_brief_awakenings(
    per_subj_full: list[tuple[str, np.ndarray, np.ndarray]],
) -> dict[str, Any]:
    """Stratify consolidated vs fragmented nights & measure recall on brief (1-4m) vs sustained (>=5m) wakes."""
    wake_fracs = []
    for sid, pred, truth in per_subj_full:
        v = truth >= 0
        wf = float((truth[v] == 0).mean()) if v.any() else 0.0
        wake_fracs.append((sid, wf, pred, truth))
    med_wf = float(np.median([x[1] for x in wake_fracs]))

    cons_p, cons_t, frag_p, frag_t = [], [], [], []
    brief_total = brief_detected = 0
    sust_total = sust_detected = 0
    brief_min_total = brief_min_hit = 0
    sust_min_total = sust_min_hit = 0

    for _sid, wf, pred, truth in wake_fracs:
        v = truth >= 0
        if wf < med_wf:
            cons_p.append(pred[v])
            cons_t.append(truth[v])
        else:
            frag_p.append(pred[v])
            frag_t.append(truth[v])

        # Find true wake bouts inside sleep (exclude leading pre-sleep wake & final morning wake)
        sleep_idx = np.where(truth > 0)[0]
        if len(sleep_idx) < 2:
            continue
        s0, s1 = int(sleep_idx[0]), int(sleep_idx[-1])
        i = s0
        while i <= s1:
            if truth[i] != 0:
                i += 1
                continue
            j = i
            while j + 1 <= s1 and truth[j + 1] == 0:
                j += 1
            dur = j - i + 1
            hits = int((pred[i : j + 1] == 0).sum())
            if dur <= 4:
                brief_total += 1
                if hits > 0:
                    brief_detected += 1
                brief_min_total += dur
                brief_min_hit += hits
            else:
                sust_total += 1
                if hits > 0:
                    sust_detected += 1
                sust_min_total += dur
                sust_min_hit += hits
            i = j + 1

    m_cons = _cohen_kappa_matrix(np.concatenate(cons_p), np.concatenate(cons_t), 4)
    m_frag = _cohen_kappa_matrix(np.concatenate(frag_p), np.concatenate(frag_t), 4)
    return {
        "medianWakeFrac": round(med_wf, 4),
        "consolidated4": {"kappa": m_cons["kappa"], "acc": m_cons["accuracy"], "n": m_cons["n"]},
        "fragmented4": {"kappa": m_frag["kappa"], "acc": m_frag["accuracy"], "n": m_frag["n"]},
        "briefWakeBouts_1_4m": {
            "totalBouts": brief_total,
            "detectedBouts": brief_detected,
            "boutRecall": round(brief_detected / max(1, brief_total), 4),
            "minuteRecall": round(brief_min_hit / max(1, brief_min_total), 4),
        },
        "sustainedWakeBouts_ge5m": {
            "totalBouts": sust_total,
            "detectedBouts": sust_detected,
            "boutRecall": round(sust_detected / max(1, sust_total), 4),
            "minuteRecall": round(sust_min_hit / max(1, sust_min_total), 4),
        },
    }


def main() -> None:
    parser = argparse.ArgumentParser(description="PhysioNet Walch (2019) 31-subject PSG Offline Cross-Validation")
    parser.add_argument(
        "--data-root",
        type=Path,
        default=Path("./data/walch-sleep-accel"),
    )
    parser.add_argument(
        "--out-json",
        type=Path,
        default=Path("./walch_eval_results.json"),
    )
    args = parser.parse_args()

    cache_path = args.data_root / "cache_features_60s.npz"
    subjects = load_or_build_dataset(args.data_root, cache_path)
    total_min = sum(int((s["y60"] >= 0).sum()) for s in subjects)
    all_y = np.concatenate([s["y60"][s["y60"] >= 0] for s in subjects])
    dist = {CLASS_NAMES_4[c]: round(float((all_y == c).mean()), 4) for c in range(4)}

    # 1. Empirical PSG Transition Matrix vs our hand-crafted _HMM_TRANS_PROB
    emp_init, emp_trans = estimate_transition_matrix([s["y60"] for s in subjects], n_classes=4, alpha=0.0)
    print("\n=== 1. DATASET SUMMARY & EMPIRICAL PSG TRANSITION MATRIX (N=31) ===")
    print(f"Total scored 60s epochs: {total_min} ({total_min/60.0:.1f} hours) | Stage dist: {dist}")
    print("Empirical 60s PSG Transition Matrix [AWAKE, LIGHT, DEEP, REM]:")
    for idx, row in enumerate(emp_trans):
        hc = _HMM_TRANS_PROB[idx]
        print(
            f"  {CLASS_NAMES_4[idx]:5s} | PSG: {[round(float(x), 4) for x in row]}  vs  Our Heuristic: {[round(float(x), 4) for x in hc]}"
        )

    # 2. Zero-Training Production Calibrator Evaluation
    print("\n=== 2. ZERO-TRAINING PRODUCTION `reconstruct_physiological_stages()` ===")
    z_res = eval_zero_training_production_calibrator(subjects)
    print(
        f"  4-stage: kappa={z_res['m4']['kappa']:.4f} (subj mean={z_res['subjMeanKappa4']:.4f}±{z_res['subjSdKappa4']:.4f}), "
        f"acc={z_res['m4']['accuracy']:.4f}, macroF1={z_res['m4']['macroF1']:.4f}"
    )
    print(f"  3-stage (W/NREM/REM): kappa={z_res['m3']['kappa']:.4f}, acc={z_res['m3']['accuracy']:.4f}")
    print(
        f"  2-stage (Wake/Sleep): kappa={z_res['m2']['kappa']:.4f}, acc={z_res['m2']['accuracy']:.4f}, "
        f"wake_rec={z_res['m2']['perClass'][0]['recall']:.4f}, sleep_rec={z_res['m2']['perClass'][1]['recall']:.4f}"
    )
    print("  4x4 Confusion Matrix [rows=PSG truth, cols=pred] (W, L, D, R):", z_res["m4"]["cm"])

    # 3. 31-Fold LOSO Cross-Validation & Ablations (fit ONCE per group, decode all variants)
    print("\n=== 3. 31-FOLD LEAVE-ONE-SUBJECT-OUT (LOSO) BENCHMARK & ABLATIONS ===", flush=True)
    groups = [
        (
            "miband11_full",
            "logreg_unbalanced",
            [
                ("LogReg (no HMM) · MiBand11 1Hz-2bit + HR + Clock", False, 1.0),
                ("LogReg + HMM (tw=1.0) · MiBand11 1Hz-2bit + HR + Clock", True, 1.0),
                ("LogReg + HMM (tw=0.5) · MiBand11 1Hz-2bit + HR + Clock", True, 0.5),
            ],
        ),
        (
            "miband11_full",
            "logreg",
            [
                ("LogReg(bal) + HMM (tw=1.0) · MiBand11 1Hz-2bit + HR + Clock", True, 1.0),
            ],
        ),
        (
            "miband11_full",
            "gbdt",
            [
                ("GBDT (no HMM) · MiBand11 1Hz-2bit + HR + Clock", False, 1.0),
                ("GBDT + HMM (tw=1.0) · MiBand11 1Hz-2bit + HR + Clock", True, 1.0),
                ("GBDT + HMM (tw=0.6) · MiBand11 1Hz-2bit + HR + Clock", True, 0.6),
            ],
        ),
        (
            "continuous_50hz",
            "gbdt",
            [
                ("GBDT + HMM (tw=1.0) · Continuous 50Hz Accel + HR + Clock", True, 1.0),
            ],
        ),
        (
            "hr_clock_only",
            "gbdt",
            [
                ("GBDT + HMM (tw=1.0) · HR + Clock ONLY (no motion)", True, 1.0),
            ],
        ),
        (
            "motion_clock_only",
            "gbdt",
            [
                ("GBDT + HMM (tw=1.0) · MiBand11 Motion + Clock ONLY (no HR)", True, 1.0),
            ],
        ),
    ]
    loso_results: dict[str, Any] = {}
    for mode, clf_name, variants in groups:
        group_out = eval_loso_group(subjects, mode=mode, classifier=clf_name, decode_variants=variants)
        for label, _, _ in variants:
            r = group_out[label]
            frag = audit_fragmented_sleep_and_brief_awakenings(r["perSubjFull"])
            loso_results[label] = {
                "m4": r["m4"],
                "m3": r["m3"],
                "m2": r["m2"],
                "subjMeanKappa4": r["subjMeanKappa4"],
                "subjSdKappa4": r["subjSdKappa4"],
                "subjMeanKappa3": r["subjMeanKappa3"],
                "subjMeanKappa2": r["subjMeanKappa2"],
                "fragmentation": frag,
            }
            print(
                f"  {label:60s} | 4-cls k={r['m4']['kappa']:.4f} (acc={r['m4']['accuracy']:.4f}, F1={r['m4']['macroF1']:.4f}) "
                f"| 3-cls k={r['m3']['kappa']:.4f} | 2-cls k={r['m2']['kappa']:.4f} "
                f"| briefWakeRec={frag['briefWakeBouts_1_4m']['boutRecall']:.3f}",
                flush=True,
            )

    # Save structured JSON report
    report = {
        "dataset": "PhysioNet Walch Sleep-Accel v1.0.0 (2019)",
        "subjects": len(subjects),
        "totalScoredMinutes": total_min,
        "stageDistribution": dist,
        "empiricalPsgTransition60s": [[round(float(x), 4) for x in row] for row in emp_trans],
        "heuristicTransition60s": [[round(float(x), 4) for x in row] for row in _HMM_TRANS_PROB],
        "zeroTrainingProduction": {k: v for k, v in z_res.items() if not k.startswith("perSubject")},
        "losoBenchmarks": loso_results,
    }
    args.out_json.write_text(json.dumps(report, indent=2, ensure_ascii=False), encoding="utf-8")
    print(f"\nSaved full JSON results to: {args.out_json}")


if __name__ == "__main__":
    main()
