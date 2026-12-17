"""Offline Clinical Sleep-Apnea PSG & 10 ms Beat-to-Beat IBI Validation on PhysioNet SLPDB.

Evaluates Mi Band 11's `SleepDetails v6` (`type=0x01`, 10 ms quantized beat-to-beat IBI)
spectral/Poincare/RSA pipeline (`miband_sync.v6_highfreq`) on the open-access
MIT-BIH Polysomnographic Database (SLPDB v1.0.0: 18 clinical PSG recordings across
16 sleep-apnea patients, 85.6 hours, 368k beat-by-beat R-peaks, 30s R&K sleep stages):

1. Hardware-faithful quantization audit: quantizes 250 Hz (4 ms) clinical ECG R-R intervals
   to Mi Band 11's exact uint8 10 ms `type=0x01` resolution (`round(rr_ms / 10) * 10`), runs
   both streams through the ACTUAL production `v6_highfreq.clean_ibi_series()` and
   `extract_minute_ibi_features()`, and reports feature fidelity + staging delta-kappa.
2. Modality ablation under strict 16-patient group Leave-One-Subject-Out (LOSO) CV
   (grouping `slp01a+slp01b` and `slp02a+slp02b` so zero patient leakage occurs):
   - `coarse_hr_clock`: 1-min HR + 5-sec HR SD + Borbely clock proxy (Walch PPG budget)
   - `miband11_10ms_ibi`: + Mi Band 11 10 ms `0x01` spectral/Poincare/RSA (`v6_highfreq.py`)
   - `clinical_4ms_ibi`: + unquantized 4 ms ECG spectral/Poincare/RSA (upper bound)
3. Pathological fragmented-sleep & apnea over-smoothing stress test across Posterior-Viterbi
   transition weights `tw in {0.00, 0.25, 0.50, 1.00}`, stratifying brief awakenings (1-4 min)
   vs sustained awakenings (>=5 min) and high-apnea vs low-apnea cohorts.

Dataset:
  Ichimaru Y, Moody GB. Development of the polysomnographic database on CD-ROM.
  Psychiatry and Clinical Neurosciences. 1999;53(2):175-177. PhysioNet slpdb v1.0.0.
"""

from __future__ import annotations

import argparse
import json
import math
import re
import sys
import time
from pathlib import Path
from typing import Any

import numpy as np
from scipy.ndimage import uniform_filter1d
from sklearn.ensemble import HistGradientBoostingClassifier
from sklearn.linear_model import LogisticRegression
from sklearn.preprocessing import StandardScaler

REPO_ROOT = Path(__file__).resolve().parents[1] / "miband-sync"
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from miband_sync.v6_highfreq import (  # noqa: E402
    clean_ibi_series,
    extract_minute_ibi_features,
)

# Canonical 4-class order: 0=AWAKE, 1=LIGHT(N1+N2), 2=DEEP(S3+S4), 3=REM
CLASS_NAMES_4 = ("AWAKE", "LIGHT", "DEEP", "REM")
RK_STAGE_TO_4 = {"W": 0, "1": 1, "2": 1, "3": 2, "4": 2, "R": 3}
APNEA_TOKENS = frozenset({"H", "HA", "OA", "X", "CA", "CAA"})
# MIT-BIH WFDB QRS beat annotation codes (exclude non-beat rhythm/note markers such as 37)
WFDB_BEAT_CODES = frozenset({1, 2, 3, 4, 5, 6, 7, 8, 9, 10, 11, 12, 13, 31, 34, 38})


def parse_wfdb_annotations(path: Path) -> list[dict[str, Any]]:
    """Zero-dependency pure-Python MIT WFDB 2-byte annotation parser (.ecg / .st)."""
    raw = path.read_bytes()
    n = len(raw)
    i = 0
    t = 0
    out: list[dict[str, Any]] = []
    while i + 1 < n:
        w = raw[i] | (raw[i + 1] << 8)
        i += 2
        if w == 0:
            break
        code = w >> 10
        delta = w & 0x03FF
        if code == 59:  # SKIP: PDP-11 middle-endian 32-bit signed int
            if i + 4 > n:
                break
            hi16 = raw[i] | (raw[i + 1] << 8)
            lo16 = raw[i + 2] | (raw[i + 3] << 8)
            skip = (hi16 << 16) | lo16
            if skip >= 0x80000000:
                skip -= 0x100000000
            t += skip
            i += 4
        elif code in (60, 61, 62):  # NUM / SUB / CHN
            continue
        elif code == 63:  # AUX string (padded to even byte boundary)
            aux = raw[i : i + delta].rstrip(b"\x00").decode("ascii", errors="ignore").strip()
            i += delta + (delta & 1)
            if out:
                out[-1]["aux"] = aux
        else:
            t += delta
            out.append({"sample": t, "code": code, "aux": ""})
    return out


def _patient_group_id(rec_id: str) -> str:
    """Group split halves (`slp01a` + `slp01b` -> `slp01`) to guarantee zero patient leakage."""
    m = re.match(r"^(slp\d+)", rec_id)
    return m.group(1) if m else rec_id


def _map_3class(arr: np.ndarray) -> np.ndarray:
    out = np.empty_like(arr)
    out[arr == 0] = 0
    out[(arr == 1) | (arr == 2)] = 1
    out[arr == 3] = 2
    return out


def _map_2class(arr: np.ndarray) -> np.ndarray:
    return (arr > 0).astype(np.int64)


def _cohen_kappa_matrix(pred: np.ndarray, truth: np.ndarray, n_classes: int) -> dict[str, Any]:
    pred = np.asarray(pred, dtype=np.int64)
    truth = np.asarray(truth, dtype=np.int64)
    valid = (truth >= 0) & (truth < n_classes) & (pred >= 0) & (pred < n_classes)
    p = pred[valid]
    t = truth[valid]
    n = int(len(t))
    if n == 0:
        return {"n": 0, "accuracy": 0.0, "kappa": 0.0, "macroF1": 0.0, "perClass": {}, "cm": [[0] * n_classes for _ in range(n_classes)]}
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


def _interp_1d(arr: np.ndarray, default: float) -> np.ndarray:
    valid = np.isfinite(arr)
    if valid.sum() >= 2:
        xs = np.arange(len(arr), dtype=np.float64)
        return np.interp(xs, xs[valid], arr[valid])
    if valid.sum() == 1:
        return np.full(len(arr), float(arr[valid][0]), dtype=np.float64)
    return np.full(len(arr), float(default), dtype=np.float64)


def _extract_record_60s(data_root: Path, rec_id: str) -> dict[str, Any]:
    """Parse 1 SLPDB record -> 60s aligned PSG labels, coarse HR, 4ms ECG IBI, and Mi Band 11 10ms IBI."""
    hea_line0 = (data_root / f"{rec_id}.hea").read_text(encoding="utf-8").splitlines()[0].split()
    fs = float(hea_line0[2].split("/")[0])
    n_samples = int(hea_line0[3])
    dur_s = n_samples / fs

    st_anns = parse_wfdb_annotations(data_root / f"{rec_id}.st")
    ecg_anns = parse_wfdb_annotations(data_root / f"{rec_id}.ecg")

    # Align 30-second R&K epochs -> 60s minutes (Wake priority within mixed 60s minute, matching eval_walch_psg.py)
    max_st_s = max((a["sample"] / fs for a in st_anns), default=dur_s)
    n_min = max(1, int(math.floor((max_st_s + 30.0) / 60.0)))
    st_by_30s: dict[int, tuple[int, bool]] = {}
    apnea_ep_count = 0
    for a in st_anns:
        ep_idx = int(round((a["sample"] / fs) / 30.0))
        toks = a["aux"].split()
        stage_tok = toks[0] if toks else ""
        stage_4 = RK_STAGE_TO_4.get(stage_tok, -1)
        has_apnea = any(tok in APNEA_TOKENS for tok in toks[1:])
        if has_apnea:
            apnea_ep_count += 1
        st_by_30s[ep_idx] = (stage_4, has_apnea)

    y60 = np.full(n_min, -1, dtype=np.int64)
    apnea60 = np.zeros(n_min, dtype=np.int64)
    for m in range(n_min):
        s0, ap0 = st_by_30s.get(2 * m, (-1, False))
        s1, ap1 = st_by_30s.get(2 * m + 1, (-1, False))
        apnea60[m] = 1 if (ap0 or ap1) else 0
        if s0 >= 0 and s1 >= 0:
            if s0 == s1:
                y60[m] = s0
            elif s0 == 0 or s1 == 0:
                y60[m] = 0
            else:
                y60[m] = s1
        elif s0 >= 0:
            y60[m] = s0
        elif s1 >= 0:
            y60[m] = s1

    # Beat-by-beat R-peak timestamps (seconds) -> exact 4ms R-R intervals & Mi Band 11 10ms uint8 quantized IBI
    beat_ts = [a["sample"] / fs for a in ecg_anns if a["code"] in WFDB_BEAT_CODES]
    raw_beats_4ms: list[tuple[float, float]] = []
    raw_beats_10ms: list[tuple[float, float]] = []
    for k in range(1, len(beat_ts)):
        rr_ms = (beat_ts[k] - beat_ts[k - 1]) * 1000.0
        if 200.0 <= rr_ms <= 2500.0:
            t_cur = beat_ts[k - 1]
            raw_beats_4ms.append((t_cur, rr_ms))
            # Exact Mi Band 11 `type=0x01` uint8 quantization (10 ms step, clamped to [200..2500] ms)
            q_byte = max(20, min(250, int(round(rr_ms / 10.0))))
            raw_beats_10ms.append((t_cur, float(q_byte) * 10.0))

    # Run BOTH streams through ACTUAL production `miband_sync.v6_highfreq`!
    clean_4ms = clean_ibi_series(raw_beats_4ms)
    clean_10ms = clean_ibi_series(raw_beats_10ms)
    feat_4ms = extract_minute_ibi_features(clean_4ms, window_sec=180, min_beats=45)
    feat_10ms = extract_minute_ibi_features(clean_10ms, window_sec=180, min_beats=45)

    # Also simulate Walch-style coarse ~0.2 Hz (every 5 seconds) HR budget (NO beat-to-beat HRV/spectral!)
    coarse_hr_1m = np.full(n_min, np.nan, dtype=np.float64)
    coarse_hr_sd = np.full(n_min, np.nan, dtype=np.float64)
    coarse_rmssd_proxy = np.full(n_min, np.nan, dtype=np.float64)
    if clean_4ms:
        bt_arr = np.array([b[0] for b in clean_4ms], dtype=np.float64)
        hr_arr = 60000.0 / np.array([b[1] for b in clean_4ms], dtype=np.float64)
        # 5-second bin mean HR (simulating ~0.2 Hz Apple Watch / coarse PPG readout)
        bin5 = np.floor(bt_arr / 5.0).astype(np.int64)
        max_b5 = n_min * 12
        valid_b = (bin5 >= 0) & (bin5 < max_b5)
        b_idx = bin5[valid_b]
        b_hr = hr_arr[valid_b]
        sums = np.bincount(b_idx, weights=b_hr, minlength=max_b5)
        cnts = np.bincount(b_idx, minlength=max_b5)
        hr5 = np.where(cnts > 0, sums / np.maximum(cnts, 1), np.nan).reshape(n_min, 12)
        for m in range(n_min):
            vals = hr5[m][np.isfinite(hr5[m])]
            if len(vals) >= 1:
                coarse_hr_1m[m] = float(np.mean(vals))
            if len(vals) >= 3:
                coarse_hr_sd[m] = float(np.std(vals))
                ibi5 = 60000.0 / vals
                d5 = np.diff(ibi5)
                d5 = d5[np.abs(d5) < 250.0]
                if len(d5) >= 2:
                    coarse_rmssd_proxy[m] = float(np.sqrt(np.mean(d5 * d5)))

    keys = ("ibiHr", "ibiHrSd", "rmssdMs", "sdnnMs", "sd1Sd2", "hfNorm", "lfHfRatio", "respRateBpm", "respRegularity")
    defaults = {
        "ibiHr": 68.0, "ibiHrSd": 3.0, "rmssdMs": 38.0, "sdnnMs": 55.0,
        "sd1Sd2": 0.45, "hfNorm": 0.40, "lfHfRatio": 1.5, "respRateBpm": 15.0, "respRegularity": 0.35,
    }

    def _pack_v6(fmap: dict[int, dict[str, float]]) -> dict[str, np.ndarray]:
        out_d: dict[str, np.ndarray] = {}
        for k in keys:
            arr = np.full(n_min, np.nan, dtype=np.float64)
            for m_idx, d in fmap.items():
                if 0 <= m_idx < n_min and k in d:
                    arr[m_idx] = float(d[k])
            out_d[k] = _interp_1d(arr, defaults[k])
        return out_d

    return {
        "rec_id": rec_id,
        "patient_id": _patient_group_id(rec_id),
        "n_min": n_min,
        "y60": y60,
        "apnea60": apnea60,
        "apnea_ep_pct": round(100.0 * apnea_ep_count / max(1, len(st_anns)), 1),
        "coarse_hr": _interp_1d(coarse_hr_1m, 68.0),
        "coarse_hr_sd": _interp_1d(coarse_hr_sd, 2.5),
        "coarse_rmssd": _interp_1d(coarse_rmssd_proxy, 35.0),
        "v6_10ms": _pack_v6(feat_10ms),
        "v6_4ms": _pack_v6(feat_4ms),
        "valid_v6_mins": len(feat_10ms),
    }


def load_or_build_dataset(data_root: Path, cache_path: Path) -> list[dict[str, Any]]:
    if cache_path.is_file():
        z = np.load(cache_path, allow_pickle=True)
        return list(z["records"])
    rec_ids = sorted(p.stem for p in data_root.glob("*.hea"))
    t0 = time.time()
    records: list[dict[str, Any]] = []
    for idx, rid in enumerate(rec_ids, 1):
        rec = _extract_record_60s(data_root, rid)
        records.append(rec)
        print(
            f"  [{idx:2d}/{len(rec_ids)}] {rid:7s} (pt={rec['patient_id']}): "
            f"{rec['n_min']:3d}m valid={(rec['y60']>=0).sum():3d} apnea={rec['apnea_ep_pct']:4.1f}% "
            f"v6_10ms_mins={rec['valid_v6_mins']}",
            flush=True,
        )
    print(f"Extracted {len(records)} SLPDB records via production v6_highfreq.py in {time.time() - t0:.1f}s")
    np.savez_compressed(cache_path, records=np.array(records, dtype=object))
    return records


def _z_norm_robust(x: np.ndarray, floor_sd: float = 0.05) -> np.ndarray:
    med = float(np.median(x))
    iqr = float(np.percentile(x, 75) - np.percentile(x, 25)) / 1.35
    scale = max(floor_sd, iqr, float(np.std(x)) * 0.5)
    return np.clip((x - med) / scale, -4.0, 5.0)


def build_feature_matrix(rec: dict[str, Any], *, mode: str = "miband11_10ms_ibi") -> np.ndarray:
    """Strictly within-recording scale-invariant features (zero cross-patient leakage)."""
    n = int(rec["n_min"])

    # 1) Coarse ~0.2 Hz HR features (identical HR budget to Walch Apple Watch baseline)
    hr = rec["coarse_hr"].astype(np.float64)
    hr_sd = rec["coarse_hr_sd"].astype(np.float64)
    hr_rm = rec["coarse_rmssd"].astype(np.float64)

    hr_med = float(np.median(hr))
    hr_p10 = float(np.percentile(hr, 10))
    hr_iqr = max(2.5, float(np.percentile(hr, 75) - np.percentile(hr, 25)) / 1.35)
    hr_z = np.clip((hr - hr_med) / hr_iqr, -4.0, 5.0)
    hr_above_p10 = np.clip((hr - hr_p10) / hr_iqr, -2.0, 6.0)
    hr_ma5 = uniform_filter1d(hr_z, size=5, mode="nearest")
    hr_ma15 = uniform_filter1d(hr_z, size=15, mode="nearest")
    hr_ma30 = uniform_filter1d(hr_z, size=30, mode="nearest")
    hr_trend = hr_ma5 - hr_ma30
    hr_roll_sd5 = np.sqrt(np.maximum(0.0, uniform_filter1d(hr_z * hr_z, size=5, mode="nearest") - hr_ma5 * hr_ma5))
    hr_roll_sd15 = np.sqrt(np.maximum(0.0, uniform_filter1d(hr_z * hr_z, size=15, mode="nearest") - hr_ma15 * hr_ma15))
    hr_sd_z = _z_norm_robust(hr_sd, floor_sd=0.4)
    hr_rm_z = _z_norm_robust(np.log1p(np.clip(hr_rm, 1.0, 300.0)), floor_sd=0.15)
    hr_rm_ma5 = uniform_filter1d(hr_rm_z, size=5, mode="nearest")

    coarse_feats = np.column_stack([
        hr_z, hr_above_p10, hr_ma5, hr_ma15, hr_trend,
        hr_roll_sd5, hr_roll_sd15, hr_sd_z, hr_rm_z, hr_rm_ma5,
    ])

    # 2) Borbely homeostatic / ultradian clock proxy
    t_min = np.arange(n, dtype=np.float64)
    t_hr = t_min / 60.0
    rel = t_min / max(1.0, float(n - 1))
    proc_s = np.exp(-t_min / 150.0)
    cos95 = np.cos(2.0 * np.pi * t_min / 95.0)
    sin95 = np.sin(2.0 * np.pi * t_min / 95.0)
    clock_feats = np.column_stack([t_hr, rel, proc_s, cos95, sin95])

    if mode == "coarse_hr_clock":
        return np.hstack([coarse_feats, clock_feats])

    # 3) Beat-to-beat `v6_highfreq.py` Spectral / Poincare / RSA features (10ms Mi Band 11 OR 4ms clinical ECG)
    v6 = rec["v6_10ms"] if mode == "miband11_10ms_ibi" else rec["v6_4ms"]
    rmssd_l = _z_norm_robust(np.log1p(np.clip(v6["rmssdMs"], 1.0, 300.0)), floor_sd=0.12)
    sdnn_l = _z_norm_robust(np.log1p(np.clip(v6["sdnnMs"], 1.0, 400.0)), floor_sd=0.12)
    sd12_z = _z_norm_robust(v6["sd1Sd2"], floor_sd=0.05)
    hf_z = _z_norm_robust(v6["hfNorm"], floor_sd=0.06)
    lfhf_z = _z_norm_robust(np.log1p(np.clip(v6["lfHfRatio"], 0.0, 12.0)), floor_sd=0.15)
    ihr_sd_z = _z_norm_robust(np.log1p(np.clip(v6["ibiHrSd"], 0.0, 30.0)), floor_sd=0.12)
    resp_bpm_z = _z_norm_robust(v6["respRateBpm"], floor_sd=1.0)
    resp_reg_z = _z_norm_robust(v6["respRegularity"], floor_sd=0.06)

    # Multi-scale autonomic stability (5m & 15m rolling mean + respiratory rate variance)
    hf_ma5 = uniform_filter1d(hf_z, size=5, mode="nearest")
    hf_ma15 = uniform_filter1d(hf_z, size=15, mode="nearest")
    lfhf_ma5 = uniform_filter1d(lfhf_z, size=5, mode="nearest")
    rmssd_ma5 = uniform_filter1d(rmssd_l, size=5, mode="nearest")
    sdnn_ma5 = uniform_filter1d(sdnn_l, size=5, mode="nearest")
    sd12_ma5 = uniform_filter1d(sd12_z, size=5, mode="nearest")
    resp_reg_ma5 = uniform_filter1d(resp_reg_z, size=5, mode="nearest")
    resp_ma5 = uniform_filter1d(resp_bpm_z, size=5, mode="nearest")
    resp_sd5 = np.sqrt(np.maximum(0.0, uniform_filter1d(resp_bpm_z * resp_bpm_z, size=5, mode="nearest") - resp_ma5 * resp_ma5))

    ibi_feats = np.column_stack([
        rmssd_l, sdnn_l, sd12_z, hf_z, lfhf_z, ihr_sd_z, resp_bpm_z, resp_reg_z,
        hf_ma5, hf_ma15, lfhf_ma5, rmssd_ma5, sdnn_ma5, sd12_ma5, resp_reg_ma5, resp_sd5,
    ])
    return np.hstack([coarse_feats, ibi_feats, clock_feats])


def estimate_transition_matrix(ys: list[np.ndarray], n_classes: int = 4, alpha: float = 1.0) -> tuple[np.ndarray, np.ndarray]:
    counts = np.full((n_classes, n_classes), alpha, dtype=np.float64)
    init_c = np.full(n_classes, alpha, dtype=np.float64)
    for y in ys:
        valid = y[(y >= 0) & (y < n_classes)]
        if len(valid) > 0:
            init_c[valid[0]] += 1.0
        for a, b in zip(y[:-1], y[1:]):
            if 0 <= a < n_classes and 0 <= b < n_classes:
                counts[a, b] += 1.0
    return init_c / init_c.sum(), counts / counts.sum(axis=1, keepdims=True)


def viterbi_decode_probs(
    probs: np.ndarray,
    init_prob: np.ndarray,
    trans_prob: np.ndarray,
    *,
    trans_weight: float = 0.5,
) -> np.ndarray:
    n, k = probs.shape
    eps = 1e-9
    log_p = np.log(np.clip(probs, eps, 1.0))
    log_a = np.log(np.clip(trans_prob, eps, 1.0)) * float(trans_weight)
    log_pi = np.log(np.clip(init_prob, eps, 1.0))
    dp = np.zeros((n, k), dtype=np.float64)
    bp = np.zeros((n, k), dtype=np.int64)
    dp[0] = log_pi + log_p[0]
    for t in range(1, n):
        scores = dp[t - 1][:, None] + log_a
        bp[t] = np.argmax(scores, axis=0)
        dp[t] = scores[bp[t], np.arange(k)] + log_p[t]
    path = np.zeros(n, dtype=np.int64)
    path[-1] = int(np.argmax(dp[-1]))
    for t in range(n - 2, -1, -1):
        path[t] = bp[t + 1, path[t + 1]]
    return path


def audit_quantization_fidelity(records: list[dict[str, Any]]) -> dict[str, dict[str, float]]:
    """Measure exact feature agreement between clinical 4ms ECG and Mi Band 11 10ms `0x01` IBI."""
    out: dict[str, dict[str, float]] = {}
    for k in ("ibiHr", "rmssdMs", "sdnnMs", "sd1Sd2", "hfNorm", "lfHfRatio", "respRateBpm", "respRegularity"):
        a4 = np.concatenate([r["v6_4ms"][k] for r in records])
        a10 = np.concatenate([r["v6_10ms"][k] for r in records])
        r_corr = float(np.corrcoef(a4, a10)[0, 1]) if np.std(a4) > 1e-9 and np.std(a10) > 1e-9 else 1.0
        mae = float(np.mean(np.abs(a10 - a4)))
        bias = float(np.mean(a10 - a4))
        out[k] = {"pearsonR": round(r_corr, 4), "mae": round(mae, 3), "bias": round(bias, 3)}
    return out


def eval_patient_loso(
    records: list[dict[str, Any]],
    *,
    mode: str,
    classifier: str,
    decode_variants: list[tuple[str, bool, float]],
) -> dict[str, dict[str, Any]]:
    """Strict 16-patient group LOSO CV (zero leakage across `slp01a/b` & `slp02a/b`)."""
    feats = [build_feature_matrix(r, mode=mode) for r in records]
    ys = [r["y60"] for r in records]
    patients = sorted({r["patient_id"] for r in records})

    acc: dict[str, dict[str, list[Any]]] = {
        vname: {"pred": [], "truth": [], "k4": [], "k3": [], "k2": [], "full": []}
        for vname, _, _ in decode_variants
    }

    for hold_pt in patients:
        X_tr_list, y_tr_list, ys_tr_seq = [], [], []
        test_indices = []
        for idx, rec in enumerate(records):
            if rec["patient_id"] == hold_pt:
                test_indices.append(idx)
            else:
                valid = ys[idx] >= 0
                X_tr_list.append(feats[idx][valid])
                y_tr_list.append(ys[idx][valid])
                ys_tr_seq.append(ys[idx])

        X_tr = np.vstack(X_tr_list)
        y_tr = np.concatenate(y_tr_list)
        scaler = StandardScaler()
        X_tr_s = scaler.fit_transform(X_tr)

        if classifier == "logreg":
            clf = LogisticRegression(max_iter=500, C=0.5)
        elif classifier == "logreg_bal":
            clf = LogisticRegression(max_iter=500, C=0.5, class_weight="balanced")
        elif classifier == "gbdt":
            clf = HistGradientBoostingClassifier(
                max_iter=100,
                max_depth=4,
                learning_rate=0.06,
                min_samples_leaf=30,
                l2_regularization=2.5,
                random_state=42,
            )
        else:
            raise ValueError(classifier)

        clf.fit(X_tr_s, y_tr)
        init_p, trans_p = estimate_transition_matrix(ys_tr_seq, n_classes=4, alpha=1.0)

        for idx in test_indices:
            X_te_s = scaler.transform(feats[idx])
            probs = clf.predict_proba(X_te_s)
            full_probs = np.full((len(X_te_s), 4), 1e-6, dtype=np.float64)
            for col_i, cls_id in enumerate(clf.classes_):
                full_probs[:, int(cls_id)] = probs[:, col_i]

            y_te = ys[idx]
            valid_te = y_te >= 0
            t_v = y_te[valid_te]
            for vname, use_hmm, tw in decode_variants:
                pred_full = (
                    viterbi_decode_probs(full_probs, init_p, trans_p, trans_weight=tw)
                    if use_hmm
                    else np.argmax(full_probs, axis=1)
                )
                p_v = pred_full[valid_te]
                slot = acc[vname]
                slot["pred"].append(p_v)
                slot["truth"].append(t_v)
                slot["k4"].append(_cohen_kappa_matrix(p_v, t_v, 4)["kappa"])
                slot["k3"].append(_cohen_kappa_matrix(_map_3class(p_v), _map_3class(t_v), 3)["kappa"])
                slot["k2"].append(_cohen_kappa_matrix(_map_2class(p_v), _map_2class(t_v), 2)["kappa"])
                slot["full"].append((records[idx]["rec_id"], records[idx]["apnea_ep_pct"], pred_full, y_te))

    out: dict[str, dict[str, Any]] = {}
    for vname, _, _ in decode_variants:
        slot = acc[vname]
        P = np.concatenate(slot["pred"])
        T = np.concatenate(slot["truth"])
        out[vname] = {
            "m4": _cohen_kappa_matrix(P, T, 4),
            "m3": _cohen_kappa_matrix(_map_3class(P), _map_3class(T), 3),
            "m2": _cohen_kappa_matrix(_map_2class(P), _map_2class(T), 2),
            "recMeanKappa4": round(float(np.mean(slot["k4"])), 4),
            "recSdKappa4": round(float(np.std(slot["k4"])), 4),
            "recMeanKappa3": round(float(np.mean(slot["k3"])), 4),
            "recMeanKappa2": round(float(np.mean(slot["k2"])), 4),
            "full": slot["full"],
        }
    return out


def audit_apnea_fragmentation(full_seqs: list[tuple[str, float, np.ndarray, np.ndarray]]) -> dict[str, Any]:
    """Audit brief (1-4 min) vs sustained (>=5 min) awakening recall & high-apnea vs low-apnea kappa."""
    brief_tot = brief_hit = long_tot = long_hit = 0
    high_p, high_t, low_p, low_t = [], [], [], []
    for _rid, apnea_pct, pred, truth in full_seqs:
        valid = truth >= 0
        if apnea_pct >= 30.0:
            high_p.append(pred[valid])
            high_t.append(truth[valid])
        else:
            low_p.append(pred[valid])
            low_t.append(truth[valid])

        n = len(truth)
        i = 0
        while i < n:
            if truth[i] == 0:
                j = i
                while j < n and truth[j] == 0:
                    j += 1
                dur = j - i
                # Interior nocturnal awakenings (not recording start/end edge)
                if i > 0 and j < n:
                    detected = bool(np.any(pred[i:j] == 0))
                    if dur <= 4:
                        brief_tot += 1
                        brief_hit += int(detected)
                    else:
                        long_tot += 1
                        long_hit += int(detected)
                i = j
            else:
                i += 1

    m4_hi = _cohen_kappa_matrix(np.concatenate(high_p), np.concatenate(high_t), 4)
    m2_hi = _cohen_kappa_matrix(_map_2class(np.concatenate(high_p)), _map_2class(np.concatenate(high_t)), 2)
    m4_lo = _cohen_kappa_matrix(np.concatenate(low_p), np.concatenate(low_t), 4)
    m2_lo = _cohen_kappa_matrix(_map_2class(np.concatenate(low_p)), _map_2class(np.concatenate(low_t)), 2)
    return {
        "briefWake1to4m": {"total": brief_tot, "detected": brief_hit, "recall": round(brief_hit / max(1, brief_tot), 4)},
        "longWake5mPlus": {"total": long_tot, "detected": long_hit, "recall": round(long_hit / max(1, long_tot), 4)},
        "highApneaGe30": {"n": m4_hi["n"], "k4": m4_hi["kappa"], "acc4": m4_hi["accuracy"], "k2": m2_hi["kappa"], "acc2": m2_hi["accuracy"]},
        "lowApneaLt30": {"n": m4_lo["n"], "k4": m4_lo["kappa"], "acc4": m4_lo["accuracy"], "k2": m2_lo["kappa"], "acc2": m2_lo["accuracy"]},
    }


def main() -> None:
    ap = argparse.ArgumentParser(description="PhysioNet SLPDB 18-recording clinical apnea PSG + 10ms IBI validation")
    ap.add_argument("--data-dir", type=Path, required=True, help="Directory with slp*.hea/.ecg/.st files")
    ap.add_argument("--out-json", type=Path, default=None, help="Optional JSON summary output path")
    args = ap.parse_args()

    cache_path = args.data_dir / "cache_slpdb_60s.npz"
    records = load_or_build_dataset(args.data_dir, cache_path)
    n_patients = len({r["patient_id"] for r in records})
    tot_valid = sum(int((r["y60"] >= 0).sum()) for r in records)
    all_y = np.concatenate([r["y60"][r["y60"] >= 0] for r in records])
    dist = {CLASS_NAMES_4[c]: int((all_y == c).sum()) for c in range(4)}
    dist_pct = {k: round(100.0 * v / len(all_y), 1) for k, v in dist.items()}
    print(f"\n=== PhysioNet SLPDB Cohort: {len(records)} recordings / {n_patients} patients / {tot_valid} scored 60s epochs ({tot_valid/60:.1f} h) ===")
    print("4-class distribution:", dist, dist_pct)

    # 1) Empirical apnea PSG transition matrix
    _, emp_trans = estimate_transition_matrix([r["y60"] for r in records], n_classes=4, alpha=0.0)
    print("\n--- Empirical SLPDB Sleep-Apnea 1-Minute Transition Matrix ---")
    print("         " + "  ".join(f"{c:>7s}" for c in CLASS_NAMES_4))
    for i, cname in enumerate(CLASS_NAMES_4):
        print(f"  {cname:5s}  " + "  ".join(f"{emp_trans[i, j]:7.4f}" for j in range(4)))

    # 2) Hardware 10 ms quantization fidelity audit (actual production `v6_highfreq.py`)
    quant_fid = audit_quantization_fidelity(records)
    print("\n--- Mi Band 11 `type=0x01` 10ms IBI vs Clinical 4ms ECG Feature Fidelity (`v6_highfreq.py`) ---")
    for k, v in quant_fid.items():
        print(f"  {k:15s}  Pearson r={v['pearsonR']:.4f}  MAE={v['mae']:6.3f}  Bias={v['bias']:+6.3f}")

    # 3) Strict 16-patient group LOSO modality + quantization + tw sweep
    variants_full = [
        ("raw", False, 0.0),
        ("pv_tw025", True, 0.25),
        ("pv_tw050", True, 0.50),
        ("pv_tw100", True, 1.00),
    ]
    variants_key = [("raw", False, 0.0), ("pv_tw025", True, 0.25), ("pv_tw050", True, 0.50)]

    experiments: dict[str, dict[str, Any]] = {}
    for mode, clf_name, vlist in [
        ("coarse_hr_clock", "logreg", variants_key),
        ("miband11_10ms_ibi", "logreg", variants_full),
        ("clinical_4ms_ibi", "logreg", variants_key),
        ("coarse_hr_clock", "gbdt", variants_key),
        ("miband11_10ms_ibi", "gbdt", variants_full),
        ("clinical_4ms_ibi", "gbdt", variants_key),
    ]:
        t0 = time.time()
        res = eval_patient_loso(records, mode=mode, classifier=clf_name, decode_variants=vlist)
        key = f"{mode}__{clf_name}"
        experiments[key] = res
        print(f"\n=== 16-Patient LOSO: {key} ({time.time() - t0:.1f}s) ===")
        for vname, _, tw in vlist:
            d = res[vname]
            pc = d["m4"]["perClass"]
            f1_str = " ".join(f"{CLASS_NAMES_4[c][0]}={pc[c]['f1']:.3f}" for c in range(4))
            print(
                f"  {vname:10s} (tw={tw:.2f}): "
                f"4cls k={d['m4']['kappa']:.4f} acc={d['m4']['accuracy']:.4f} mF1={d['m4']['macroF1']:.4f} [{f1_str}] | "
                f"3cls k={d['m3']['kappa']:.4f} acc={d['m3']['accuracy']:.4f} | "
                f"2cls k={d['m2']['kappa']:.4f} acc={d['m2']['accuracy']:.4f}"
            )

    # 4) Apnea fragmentation & brief-awakening audit across tw
    print("\n--- Pathological Sleep-Apnea Fragmentation Stress Test (miband11_10ms_ibi__gbdt) ---")
    frag_audit: dict[str, Any] = {}
    for vname, _, tw in variants_full:
        fa = audit_apnea_fragmentation(experiments["miband11_10ms_ibi__gbdt"][vname]["full"])
        frag_audit[vname] = fa
        print(
            f"  {vname:10s} (tw={tw:.2f}): "
            f"BriefWake(1-4m)={fa['briefWake1to4m']['detected']}/{fa['briefWake1to4m']['total']} ({100*fa['briefWake1to4m']['recall']:.1f}%)  "
            f"LongWake(>=5m)={fa['longWake5mPlus']['detected']}/{fa['longWake5mPlus']['total']} ({100*fa['longWake5mPlus']['recall']:.1f}%)  "
            f"HighApnea(>=30%) k4={fa['highApneaGe30']['k4']:.4f}/k2={fa['highApneaGe30']['k2']:.4f}  "
            f"LowApnea(<30%) k4={fa['lowApneaLt30']['k4']:.4f}/k2={fa['lowApneaLt30']['k2']:.4f}"
        )

    # 5) Print best 4x4 confusion matrix
    best_gbdt = experiments["miband11_10ms_ibi__gbdt"]["pv_tw050"]["m4"]
    print("\n--- 4x4 Confusion Matrix: miband11_10ms_ibi + GBDT + PV (tw=0.50) ---")
    print("True\\Pred  " + "  ".join(f"{c:>6s}" for c in CLASS_NAMES_4))
    for i, cname in enumerate(CLASS_NAMES_4):
        print(f"{cname:9s}  " + "  ".join(f"{best_gbdt['cm'][i][j]:6d}" for j in range(4)))

    if args.out_json is not None:
        compact_exp = {}
        for k, v in experiments.items():
            compact_exp[k] = {
                vn: {mk: mv for mk, mv in vd.items() if mk != "full"}
                for vn, vd in v.items()
            }
        payload = {
            "cohort": {
                "recordings": len(records),
                "patients": n_patients,
                "scoredMinutes": tot_valid,
                "scoredHours": round(tot_valid / 60.0, 1),
                "classDist": dist,
                "classDistPct": dist_pct,
            },
            "empiricalTransitionMatrix": np.round(emp_trans, 4).tolist(),
            "quantizationFidelity10msVs4ms": quant_fid,
            "experiments": compact_exp,
            "apneaFragmentationAudit": frag_audit,
        }
        args.out_json.write_text(json.dumps(payload, indent=2), encoding="utf-8")
        print(f"\nSaved JSON report -> {args.out_json}")


if __name__ == "__main__":
    main()
