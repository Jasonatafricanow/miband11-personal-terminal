"""Mi Band 11 SleepDetails v6 High-Frequency Telemetry Extractor & Spectral/RSA Engine.

Decodes two previously untapped native binary streams embedded inside `*_00_08_01_v6*.bin`
`fb fa fc ff` extension blocks (zero extra band battery cost — firmware writes them automatically):

1. `type=0x01` — **Beat-to-beat PPG Inter-Beat Intervals (IBI / RR series, 10 ms units)**:
   Each 10-minute block stores ~530–700 uint8 values (`byte * 10 ms`, summing to `~597–600 s`).
   Yields instantaneous heart rate (IHR), beat-to-beat RMSSD/SDNN, Poincaré SD1/SD2, frequency-domain
   autonomic power (`LF 0.04–0.15 Hz`, `HF 0.15–0.40 Hz`, `hf_norm`, `LF/HF`), and Respiratory Sinus
   Arrhythmia (RSA/EDR) derived respiratory rate + spectral regularity — all in zero-dep pure Python.

2. `type=0x00` — **1 Hz (1-second) 2-bit Wrist Movement / Posture Stream**:
   Each 10-minute block stores 150 bytes (`600 × 2-bit` LSB-first symbols):
   `2 (0b10)` = motionless rest (`0xAA`), `1 (0b01)` = micro-movement, `0 (0b00)` = active turn/motion.
   Provides 60× higher temporal resolution than 1-minute `activity_minutes` for onset detection,
   micro-arousal pruning, and REM muscle-atonia confirmation.
"""

from __future__ import annotations

import math
import statistics
import struct
from pathlib import Path
from typing import Any

_MAGIC = b"\xfb\xfa\xfc\xff"
_TWO_PI = 2.0 * math.pi


def _decode_block_ts_sec(ts_raw: int) -> int:
    if ts_raw > 10**15:
        return int(ts_raw // 10**9)
    if ts_raw > 10**11:
        return int(ts_raw // 1000)
    return int(ts_raw)


def clean_ibi_series(
    beats: list[tuple[float, float]],
    *,
    min_ibi_ms: float = 350.0,
    max_ibi_ms: float = 1600.0,
    mad_window: int = 21,
    mad_k: float = 3.5,
    mad_floor_ms: float = 45.0,
    mad_ceiling_ms: float = 42.0,
) -> list[tuple[float, float]]:
    """Filter PPG optical-slippage & missed/split-beat spikes via bounds + neighbor ratio + bounded MAD.

    Three-stage artifact rejection (never anchored to snapshot minute HR so real micro-arousals survive):
    1. Hard physiological bounds `[350, 1600]` ms (rejects missed-beat 2000–2500 ms double intervals).
    2. Immediate clean-neighbor ratio pre-filter (`±2` beats): rejects isolated missed beats (`>= 1.45×`)
       and split-peak false triggers (`<= 0.60×`) before MAD estimation.
    3. Leave-one-out sliding 21-beat median + **bounded** MAD (`mad <= mad_ceiling_ms`, threshold capped at
       `min(220 ms, 0.22 * med)`) excluding center beat `i` so period-2 alternating slippage (`[A, B, A, B]`)
       and optical bursts cannot mask themselves or inflate MAD into blindness.
    """
    in_bounds = [(t, ibi) for t, ibi in beats if min_ibi_ms <= ibi <= max_ibi_ms]
    if len(in_bounds) < 5:
        return in_bounds
    in_bounds.sort(key=lambda x: x[0])

    # Stage 2: Immediate ±2 neighbor ratio pre-filter (rejects isolated >=1.45x / <=0.60x spikes)
    pre_filtered: list[tuple[float, float]] = []
    n_in = len(in_bounds)
    for i, (t, ibi) in enumerate(in_bounds):
        neighbors = [
            in_bounds[k][1]
            for k in range(max(0, i - 2), min(n_in, i + 3))
            if k != i
        ]
        if neighbors:
            nb_med = statistics.median(neighbors)
            if ibi >= 1.45 * nb_med or ibi <= 0.60 * nb_med:
                continue
        pre_filtered.append((t, ibi))

    if len(pre_filtered) < 5:
        return pre_filtered

    # Stage 3: Leave-one-out sliding 21-beat median + bounded MAD (excludes center beat `i`!)
    cleaned: list[tuple[float, float]] = []
    n = len(pre_filtered)
    half = max(2, int(mad_window) // 2)
    for i, (t, ibi) in enumerate(pre_filtered):
        lo = max(0, i - half)
        hi = min(n, i + half + 1)
        win = [pre_filtered[k][1] for k in range(lo, hi) if k != i]
        if not win:
            cleaned.append((t, ibi))
            continue
        med = statistics.median(win)
        mad = statistics.median(abs(x - med) for x in win)
        eff_mad = min(mad, float(mad_ceiling_ms))
        raw_thresh = max(mad_floor_ms, mad_k * 1.4826 * eff_mad)
        cap_thresh = max(mad_floor_ms, min(220.0, 0.22 * med))
        thresh = min(raw_thresh, cap_thresh)
        if abs(ibi - med) <= thresh:
            cleaned.append((t, ibi))
    return cleaned


def _extract_v6_raw_blocks(data: bytes) -> tuple[list[tuple[int, bytes]], list[tuple[int, bytes]]]:
    """Scan a `00_08_01_v6.bin` buffer and return raw `(ts_sec, payload)` lists for `0x01` IBI & `0x00` motion."""
    if len(data) < 32:
        return ([], [])

    end_limit = len(data) - 4  # exclude trailing CRC-32
    pos = 0
    ibi_blocks: list[tuple[int, bytes]] = []
    motion_blocks: list[tuple[int, bytes]] = []

    while True:
        idx = data.find(_MAGIC, pos, end_limit)
        if idx == -1 or idx + 17 > end_limit:
            break
        hdr_len = data[idx + 4]
        if hdr_len < 17 or idx + hdr_len > end_limit:
            pos = idx + 4
            continue
        ts_raw = struct.unpack_from("<Q", data, idx + 5)[0]
        blk_type = data[idx + 14]
        plen = struct.unpack_from(">H", data, idx + 15)[0]
        if idx + hdr_len + plen > end_limit:
            plen_le = struct.unpack_from("<H", data, idx + 15)[0]
            if idx + hdr_len + plen_le <= end_limit:
                plen = plen_le
            else:
                pos = idx + 4
                continue

        payload = data[idx + hdr_len : idx + hdr_len + plen]
        ts_s = _decode_block_ts_sec(ts_raw)
        valid_ts = 1_500_000_000 <= ts_s <= 4_102_444_800

        if blk_type == 0x01 and plen >= 100 and valid_ts:
            ibi_blocks.append((ts_s, payload))
        elif blk_type == 0x00 and plen == 150 and valid_ts:
            motion_blocks.append((ts_s, payload))

        pos = idx + hdr_len + max(1, plen)

    return (ibi_blocks, motion_blocks)


def _dedup_blocks_by_ts(
    blocks: list[tuple[int, bytes]],
    *,
    tol_sec: int = 2,
) -> list[tuple[int, bytes]]:
    """Deduplicate overlapping blocks within `±tol_sec` keeping the **longest payload** (tie-break: later copy).

    Anchors each cluster to its first timestamp (preventing transitive chaining beyond `tol_sec`) and
    breaks exact length ties by original input order (`orig_idx`), so a newer file with `-1s..-2s`
    header jitter still beats an older equal-length copy.
    """
    if not blocks:
        return []
    ordered = sorted(enumerate(blocks), key=lambda kv: (kv[1][0], kv[0]))
    # Each cluster: [anchor_ts, best_orig_idx, best_ts, best_payload]
    clusters: list[list[Any]] = []
    for orig_idx, (ts_s, payload) in ordered:
        if clusters and abs(ts_s - int(clusters[-1][0])) <= tol_sec:
            cur = clusters[-1]
            prev_orig_idx = int(cur[1])
            prev_payload: bytes = cur[3]
            if len(payload) > len(prev_payload) or (
                len(payload) == len(prev_payload) and orig_idx > prev_orig_idx
            ):
                cur[1] = orig_idx
                cur[2] = ts_s
                cur[3] = payload
        else:
            clusters.append([ts_s, orig_idx, ts_s, payload])
    return [(int(c[2]), bytes(c[3])) for c in clusters]


def _decode_aligned_ibi_blocks(
    ibi_blocks: list[tuple[int, bytes]],
) -> tuple[list[tuple[float, float]], float]:
    """Decode deduplicated `0x01` blocks into `(timestamp_sec, ibi_ms)` with Signal-B clock alignment.

    Mi Band 11 PPG clock runs ~0.77% fast relative to wall clock (~600s nominal IBI sum per ~595.4s
    wall-clock block). Aligning beat timestamps linearly across **full** consecutive `[ts_k, ts_{k+1})`
    blocks eliminates 4.6s inter-block beat interleaving without distorting individual `ibi_ms` values:
    - Only records/applies consecutive clock ratio when raw `dt / raw_sum_s` already lies within
      `[0.97, 1.03]` (partial/truncated blocks never pollute the ratio or stretch timestamps).
    - Saturated `0xFF` (2550ms) dropout bytes advance `cum_s` as gaps without emitting bogus beats.
    - Final or gap-followed blocks fall back to the median observed consecutive ratio (or `1.0`).
    - Each block's emitted beat timestamps are strictly clipped before `next_block_ts - 0.20s` so
      early flushes (`dt < 580s`) never interleave beat trains across block boundaries.
    """
    if not ibi_blocks:
        return ([], 1.0)

    # First decode each block into `(ts_s, entries, total_span_s)` where entry is `(emit_beat, ibi_ms)`
    parsed_blocks: list[tuple[int, list[tuple[bool, float]], float]] = []
    for ts_s, payload in ibi_blocks:
        entries: list[tuple[bool, float]] = []
        total_span_s = 0.0
        for b in payload:
            ibi_ms = float(b) * 10.0
            if 200.0 <= ibi_ms <= 2500.0:
                entries.append((True, ibi_ms))
                total_span_s += ibi_ms / 1000.0
            elif ibi_ms > 2500.0:
                # Saturated dropout byte (e.g. 0xFF = 2550ms): preserve elapsed time gap without emitting beat
                entries.append((False, ibi_ms))
                total_span_s += ibi_ms / 1000.0
        if any(emit for emit, _ in entries):
            parsed_blocks.append((ts_s, entries, total_span_s))

    if not parsed_blocks:
        return ([], 1.0)

    staged: list[tuple[int, list[tuple[bool, float]], float | None, float | None]] = []
    observed_ratios: list[float] = []
    n_blks = len(parsed_blocks)
    for i, (ts_s, entries, raw_sum_s) in enumerate(parsed_blocks):
        next_ts: float | None = float(parsed_blocks[i + 1][0]) if (i + 1 < n_blks) else None
        ratio: float | None = None
        if next_ts is not None and raw_sum_s > 60.0:
            dt = next_ts - float(ts_s)
            if 580.0 <= dt <= 610.0:
                raw_ratio = dt / raw_sum_s
                # Only treat as a full contiguous clock-calibration block when raw ratio is physically ~1.0
                if 0.97 <= raw_ratio <= 1.03:
                    ratio = raw_ratio
                    observed_ratios.append(ratio)
        staged.append((ts_s, entries, ratio, next_ts))

    fallback_ratio = (
        max(0.97, min(1.03, float(statistics.median(observed_ratios))))
        if observed_ratios
        else 1.0
    )

    raw_beats: list[tuple[float, float]] = []
    for ts_s, entries, ratio, next_ts in staged:
        eff_ratio = ratio if ratio is not None else fallback_ratio
        cum_s = 0.0
        max_allowed_t = (next_ts - 0.20) if next_ts is not None else None
        for emit, ibi_ms in entries:
            t_beat = float(ts_s) + cum_s * eff_ratio
            if max_allowed_t is not None and t_beat >= max_allowed_t:
                break
            if emit:
                raw_beats.append((t_beat, ibi_ms))
            cum_s += ibi_ms / 1000.0

    # Defensive sort & strict micro-overlap guard
    if len(raw_beats) > 1:
        raw_beats.sort(key=lambda x: x[0])
        dedup_raw: list[tuple[float, float]] = [raw_beats[0]]
        for b in raw_beats[1:]:
            if b[0] - dedup_raw[-1][0] >= 0.20:
                dedup_raw.append(b)
        raw_beats = dedup_raw

    return (raw_beats, round(fallback_ratio, 5))


def _decode_motion_blocks(motion_blocks: list[tuple[int, bytes]]) -> dict[int, dict[str, float]]:
    """Decode deduplicated `0x00` 1 Hz 2-bit wrist movement blocks into per-minute motion telemetry."""
    motion_by_min: dict[int, dict[str, float]] = {}
    for ts_s, payload in motion_blocks:
        sec_offset = 0
        cur_bout = 0
        for byte in payload:
            for shift in (0, 2, 4, 6):
                sym = (byte >> shift) & 0x03
                m_idx = (ts_s + sec_offset) // 60
                slot = motion_by_min.get(m_idx)
                if slot is None:
                    slot = {
                        "totalSec": 0.0,
                        "activeSec": 0.0,
                        "microSec": 0.0,
                        "stillSec": 0.0,
                        "maxBoutSec": 0.0,
                    }
                    motion_by_min[m_idx] = slot
                slot["totalSec"] += 1.0
                if sym == 0:
                    slot["activeSec"] += 1.0
                    cur_bout += 1
                elif sym == 1:
                    slot["microSec"] += 1.0
                    cur_bout += 1
                else:
                    slot["stillSec"] += 1.0
                    cur_bout = 0
                if float(cur_bout) > slot["maxBoutSec"]:
                    slot["maxBoutSec"] = float(cur_bout)
                sec_offset += 1

    for slot in motion_by_min.values():
        tot = max(1.0, slot["totalSec"])
        slot["motionPct"] = round((slot["activeSec"] + 0.5 * slot["microSec"]) / tot, 4)
        slot["activePct"] = round(slot["activeSec"] / tot, 4)
    return motion_by_min


def parse_v6_highfreq_blocks(data: bytes) -> dict[str, Any]:
    """Parse `type=0x01` (beat-to-beat 40ms-quantized IBI) and `type=0x00` (1Hz 2-bit motion) from a v6 sleep bin."""
    if len(data) < 32:
        return {
            "ibiBeats": [],
            "rawIbiBeats": [],
            "motion1hzByMin": {},
            "ibiBlockCount": 0,
            "motionBlockCount": 0,
            "clockScaleRatio": 1.0,
        }

    ibi_blocks, motion_blocks = _extract_v6_raw_blocks(data)
    ibi_blocks = _dedup_blocks_by_ts(ibi_blocks, tol_sec=2)
    motion_blocks = _dedup_blocks_by_ts(motion_blocks, tol_sec=2)

    raw_beats, clock_ratio = _decode_aligned_ibi_blocks(ibi_blocks)
    motion_by_min = _decode_motion_blocks(motion_blocks)
    cleaned = clean_ibi_series(raw_beats)

    return {
        "ibiBeats": cleaned,
        "rawIbiBeats": raw_beats,
        "motion1hzByMin": motion_by_min,
        "ibiBlockCount": len(ibi_blocks),
        "motionBlockCount": len(motion_blocks),
        "clockScaleRatio": clock_ratio,
    }


def _resample_uniform_2hz(
    win_beats: list[tuple[float, float]],
    t_start: float,
    t_end: float,
    fs: float = 2.0,
) -> list[float]:
    """Linearly interpolate cleaned beat-to-beat IBI (ms) onto a uniform `fs` Hz grid."""
    n_samples = int(round((t_end - t_start) * fs))
    if n_samples < 32 or len(win_beats) < 16:
        return []
    out: list[float] = []
    j = 0
    m = len(win_beats)
    dt = 1.0 / fs
    for k in range(n_samples):
        tk = t_start + k * dt
        while j + 1 < m and win_beats[j + 1][0] < tk:
            j += 1
        if tk <= win_beats[0][0]:
            out.append(win_beats[0][1])
        elif j + 1 >= m:
            out.append(win_beats[-1][1])
        else:
            t0, v0 = win_beats[j]
            t1, v1 = win_beats[j + 1]
            span = t1 - t0
            if span <= 1e-6:
                out.append(v0)
            else:
                alpha = (tk - t0) / span
                out.append(v0 + alpha * (v1 - v0))
    return out


def _compute_lf_hf_rsa(
    samples: list[float],
    *,
    fs: float = 2.0,
) -> tuple[float, float, float, float, float, float]:
    """Compute pure-Python Hann-windowed DFT power in LF (0.04–0.15Hz) & HF (0.15–0.40Hz) + RSA."""
    n = len(samples)
    if n < 32:
        return (0.0, 0.0, 0.5, 1.0, 15.0, 0.3)

    mean_v = sum(samples) / float(n)
    # Apply Hann window to minimize spectral leakage across LF/HF boundary
    denom_w = max(1, n - 1)
    windowed = [
        (samples[i] - mean_v) * (0.5 - 0.5 * math.cos(_TWO_PI * i / denom_w))
        for i in range(n)
    ]

    df = fs / float(n)
    k_lo = max(1, int(math.floor(0.04 / df)))
    k_hi = min(n // 2, int(math.ceil(0.40 / df)))

    lf_power = 0.0
    hf_bins: list[tuple[float, float]] = []
    inv_n2 = 1.0 / float(n * n)

    for k in range(k_lo, k_hi + 1):
        freq = k * df
        ang_step = _TWO_PI * k / float(n)
        re = 0.0
        im = 0.0
        for i, x in enumerate(windowed):
            a = ang_step * i
            re += x * math.cos(a)
            im -= x * math.sin(a)
        psd = (re * re + im * im) * inv_n2
        if 0.04 <= freq < 0.15:
            lf_power += psd
        elif 0.15 <= freq <= 0.40:
            hf_bins.append((freq, psd))

    hf_power = sum(p for _, p in hf_bins)
    tot_power = lf_power + hf_power
    hf_norm = (hf_power / tot_power) if tot_power > 1e-9 else 0.5
    lf_hf = (lf_power / max(hf_power, 1e-9)) if tot_power > 1e-9 else 1.0

    # Respiratory Sinus Arrhythmia (RSA/EDR): peak frequency in HF band [0.15..0.40 Hz] = 9..24 bpm
    resp_rate_bpm = 15.0
    resp_regularity = 0.3
    if hf_bins and hf_power > 1e-9:
        peak_freq, _ = max(hf_bins, key=lambda kv: kv[1])
        resp_rate_bpm = round(peak_freq * 60.0, 1)
        band_power = sum(p for f, p in hf_bins if abs(f - peak_freq) <= 0.03)
        resp_regularity = min(1.0, max(0.0, band_power / hf_power))

    return (lf_power, hf_power, hf_norm, lf_hf, resp_rate_bpm, resp_regularity)


def extract_minute_ibi_features(
    ibi_beats: list[tuple[float, float]],
    *,
    window_sec: int = 180,
    min_beats: int = 45,
    raw_beats: list[tuple[float, float]] | None = None,
) -> dict[int, dict[str, float]]:
    """Compute per-minute time-domain, Poincaré, frequency-domain (LF/HF), RSA & Signal-A SQI features."""
    if len(ibi_beats) < min_beats and (not raw_beats or len(raw_beats) < min_beats):
        return {}
    beats = sorted(ibi_beats, key=lambda x: x[0])
    raw_sorted = sorted(raw_beats, key=lambda x: x[0]) if raw_beats else None

    if beats and raw_sorted:
        min_m = int(min(beats[0][0], raw_sorted[0][0]) // 60)
        max_m = int(max(beats[-1][0], raw_sorted[-1][0]) // 60)
    elif beats:
        min_m = int(beats[0][0] // 60)
        max_m = int(beats[-1][0] // 60)
    else:
        assert raw_sorted is not None
        min_m = int(raw_sorted[0][0] // 60)
        max_m = int(raw_sorted[-1][0] // 60)

    half_w = float(window_sec) / 2.0

    # Pre-bucket raw 60-second jumps (>= 260ms consecutive diffs) for crisp per-minute optical slippage detection
    raw_jumps_by_min: dict[int, int] = {}
    if raw_sorted:
        for k in range(1, len(raw_sorted)):
            t_prev, v_prev = raw_sorted[k - 1]
            t_cur, v_cur = raw_sorted[k]
            if 0.15 <= (t_cur - t_prev) <= 4.0 and abs(v_cur - v_prev) >= 260.0:
                m_k = int(t_cur // 60)
                raw_jumps_by_min[m_k] = raw_jumps_by_min.get(m_k, 0) + 1

    features: dict[int, dict[str, float]] = {}
    n = len(beats)
    left = 0
    right = 0
    n_raw = len(raw_sorted) if raw_sorted else 0
    r_left = 0
    r_right = 0

    for m_idx in range(min_m, max_m + 1):
        center_s = float(m_idx * 60 + 30)
        lo_s = center_s - half_w
        hi_s = center_s + half_w

        while left < n and beats[left][0] < lo_s:
            left += 1
        while right < n and beats[right][0] <= hi_s:
            right += 1
        win = beats[left:right]

        rwin: list[tuple[float, float]] = []
        if raw_sorted is not None:
            while r_left < n_raw and raw_sorted[r_left][0] < lo_s:
                r_left += 1
            while r_right < n_raw and raw_sorted[r_right][0] <= hi_s:
                r_right += 1
            rwin = raw_sorted[r_left:r_right]

        has_clean_span = len(win) >= min_beats and (win[-1][0] - win[0][0]) >= window_sec * 0.55
        has_raw_span = len(rwin) >= min_beats and (rwin[-1][0] - rwin[0][0]) >= window_sec * 0.55
        if not has_clean_span:
            if has_raw_span:
                # PPG sensor was active in this window, but severe optical slippage wiped out cleaned beats ->
                # emit explicit sqi=0.0 marker so stage decoder stays conservative instead of falling back blindly.
                ref_vals = [v for _, v in win] if win else [v for _, v in rwin if 350.0 <= v <= 1600.0]
                med_ibi = float(statistics.median(ref_vals)) if ref_vals else 950.0
                est_hr = round(60000.0 / max(med_ibi, 250.0), 2)
                features[m_idx] = {
                    "ibiHr": est_hr,
                    "ibiHr60s": est_hr,
                    "ibiHrSd": 0.0,
                    "rmssdMs": 0.0,
                    "sdnnMs": 0.0,
                    "sd1Sd2": 0.45,
                    "hfNorm": 0.5,
                    "lfHfRatio": 1.0,
                    "respRateBpm": 15.0,
                    "respRegularity": 0.3,
                    "beatCount": float(len(win)),
                    "sqi": 0.0,
                    "jumpCountMin": float(raw_jumps_by_min.get(m_idx, 0)),
                    "rejectRate": 1.0,
                    "maxGapSec": float(window_sec),
                }
            continue

        ibis = [v for _, v in win]
        mean_ibi = sum(ibis) / float(len(ibis))
        ibi_hr = 60000.0 / max(mean_ibi, 250.0)
        ihrs = [60000.0 / max(v, 250.0) for v in ibis]
        mean_ihr = sum(ihrs) / float(len(ihrs))
        ibi_hr_sd = math.sqrt(sum((x - mean_ihr) ** 2 for x in ihrs) / float(len(ihrs)))

        # Crisp 60-second HR inside `[m_idx*60, m_idx*60+60)` to preserve 1-min micro-arousal sharpness
        m_lo = float(m_idx * 60)
        m_hi = m_lo + 60.0
        ibis_60 = [v for t, v in win if m_lo <= t < m_hi]
        ibi_hr_60s = (
            60000.0 / max(sum(ibis_60) / float(len(ibis_60)), 250.0)
            if len(ibis_60) >= 20
            else ibi_hr
        )

        sdnn = math.sqrt(sum((x - mean_ibi) ** 2 for x in ibis) / float(len(ibis)))
        # Only compute successive beat diffs across contiguous beats (0.3..1.8 s) with physiological diff <= 160 ms
        s_diffs = [
            win[k + 1][1] - win[k][1]
            for k in range(len(win) - 1)
            if 0.30 <= (win[k + 1][0] - win[k][0]) <= 1.80
            and abs(win[k + 1][1] - win[k][1]) <= 160.0
        ]
        if len(s_diffs) < 20:
            if has_raw_span:
                features[m_idx] = {
                    "ibiHr": round(ibi_hr, 2),
                    "ibiHr60s": round(ibi_hr_60s, 2),
                    "ibiHrSd": round(ibi_hr_sd, 2),
                    "rmssdMs": 0.0,
                    "sdnnMs": round(sdnn, 1),
                    "sd1Sd2": 0.45,
                    "hfNorm": 0.5,
                    "lfHfRatio": 1.0,
                    "respRateBpm": 15.0,
                    "respRegularity": 0.3,
                    "beatCount": float(len(win)),
                    "sqi": 0.0,
                    "jumpCountMin": float(raw_jumps_by_min.get(m_idx, 0)),
                    "rejectRate": round(max(0.0, (len(rwin) - len(win)) / float(max(1, len(rwin)))), 3),
                    "maxGapSec": round(
                        max((win[k + 1][0] - win[k][0] for k in range(len(win) - 1)), default=0.0),
                        2,
                    ),
                }
            continue
        rmssd = math.sqrt(sum(d * d for d in s_diffs) / float(len(s_diffs)))
        sd1 = rmssd / math.sqrt(2.0)
        sd2 = math.sqrt(max(1e-6, 2.0 * sdnn * sdnn - sd1 * sd1))
        sd1_sd2 = sd1 / max(sd2, 1e-6)

        # Signal-A optical SQI ∈ [0, 1] from jump rate, rejection rate & clean beat gap
        max_gap_sec = max((win[k + 1][0] - win[k][0] for k in range(len(win) - 1)), default=0.0)
        jump_count_min = raw_jumps_by_min.get(m_idx, 0)
        if rwin:
            reject_rate = max(0.0, (len(rwin) - len(win)) / float(max(1, len(rwin))))
            raw_jump_pairs = sum(
                1
                for k in range(1, len(rwin))
                if 0.15 <= (rwin[k][0] - rwin[k - 1][0]) <= 4.0
                and abs(rwin[k][1] - rwin[k - 1][1]) >= 260.0
            )
            raw_jump_rate = raw_jump_pairs / float(max(1, len(rwin) - 1))
        else:
            reject_rate = 0.0
            raw_jump_rate = 0.0

        p_jmin = min(1.0, max(0.0, (float(jump_count_min) - 2.0) / 7.0))
        p_rej = min(1.0, max(0.0, (reject_rate - 0.05) / 0.25))
        p_jwin = min(1.0, max(0.0, (raw_jump_rate - 0.04) / 0.14))
        p_gap = min(1.0, max(0.0, (max_gap_sec - 4.5) / 15.5))
        sqi = max(0.0, min(1.0, (1.0 - p_jmin) * (1.0 - p_rej) * (1.0 - 0.85 * p_jwin) * (1.0 - p_gap)))

        grid = _resample_uniform_2hz(win, win[0][0], win[-1][0], fs=2.0)
        lf_p, hf_p, hf_norm, lf_hf, resp_bpm, resp_reg = _compute_lf_hf_rsa(grid, fs=2.0)

        features[m_idx] = {
            "ibiHr": round(ibi_hr, 2),
            "ibiHr60s": round(ibi_hr_60s, 2),
            "ibiHrSd": round(ibi_hr_sd, 2),
            "rmssdMs": round(rmssd, 1),
            "sdnnMs": round(sdnn, 1),
            "sd1Sd2": round(sd1_sd2, 3),
            "hfNorm": round(hf_norm, 3),
            "lfHfRatio": round(min(lf_hf, 12.0), 3),
            "respRateBpm": resp_bpm,
            "respRegularity": round(resp_reg, 3),
            "beatCount": float(len(win)),
            "sqi": round(sqi, 3),
            "jumpCountMin": float(jump_count_min),
            "rejectRate": round(reject_rate, 3),
            "maxGapSec": round(max_gap_sec, 2),
        }

    return features


def load_v6_highfreq_for_window(
    raw_bin_dir: Path | str | None,
    start_ts_ms: int,
    end_ts_ms: int,
) -> dict[str, Any]:
    """Load & merge v6 high-frequency IBI spectral features + 1 Hz motion overlapping `[start_ts_ms, end_ts_ms]`.

    Deduplicates raw `0x01` and `0x00` blocks **across files before beat decoding** with `±2s` timestamp
    tolerance (longer payload strictly wins) so partial/truncated incremental sync archives never overwrite
    fuller blocks or interleave clock-aligned beat timestamps.
    """
    empty = {
        "ibiByMin": {},
        "motion1hzByMin": {},
        "filesScanned": 0,
        "ibiBlockCount": 0,
        "motionBlockCount": 0,
        "clockScaleRatio": 1.0,
        "latestFileMtime": None,
    }
    if not raw_bin_dir:
        return empty
    rdir = Path(raw_bin_dir)
    if not rdir.is_dir():
        return empty

    lo_s = (start_ts_ms // 1000) - 5400
    hi_s = (end_ts_ms // 1000) + 5400
    collected_ibi_blocks: list[tuple[int, bytes]] = []
    collected_mot_blocks: list[tuple[int, bytes]] = []
    files_scanned = 0
    latest_mtime: float | None = None

    for fp in sorted(rdir.glob("*_00_08_01_v6*.bin")):
        try:
            raw = fp.read_bytes()
            fp_mtime = fp.stat().st_mtime
        except OSError:
            continue
        f_ibi, f_mot = _extract_v6_raw_blocks(raw)
        # Keep blocks whose ~600s span overlaps [lo_s, hi_s]
        ov_ibi = [(ts, pl) for ts, pl in f_ibi if (ts + 650) >= lo_s and ts <= hi_s]
        ov_mot = [(ts, pl) for ts, pl in f_mot if (ts + 650) >= lo_s and ts <= hi_s]
        if ov_ibi or ov_mot:
            files_scanned += 1
            if latest_mtime is None or fp_mtime > latest_mtime:
                latest_mtime = fp_mtime
            collected_ibi_blocks.extend(ov_ibi)
            collected_mot_blocks.extend(ov_mot)

    dedup_ibi_blocks = _dedup_blocks_by_ts(collected_ibi_blocks, tol_sec=2)
    dedup_mot_blocks = _dedup_blocks_by_ts(collected_mot_blocks, tol_sec=2)

    raw_beats, clock_ratio = _decode_aligned_ibi_blocks(dedup_ibi_blocks)
    raw_beats_win = [b for b in raw_beats if lo_s <= b[0] <= hi_s]
    cleaned_beats = clean_ibi_series(raw_beats_win)
    if cleaned_beats or raw_beats_win:
        all_ibi_feats = extract_minute_ibi_features(cleaned_beats, raw_beats=raw_beats_win)
        ibi_by_min = {
            m: v for m, v in all_ibi_feats.items() if (lo_s // 60) <= m <= (hi_s // 60)
        }
    else:
        ibi_by_min = {}

    all_motion = _decode_motion_blocks(dedup_mot_blocks)
    merged_motion = {
        m: v for m, v in all_motion.items() if (lo_s // 60) <= m <= (hi_s // 60)
    }

    return {
        "ibiByMin": ibi_by_min,
        "motion1hzByMin": merged_motion,
        "filesScanned": files_scanned,
        "ibiBlockCount": len(dedup_ibi_blocks),
        "motionBlockCount": len(dedup_mot_blocks),
        "clockScaleRatio": clock_ratio,
        "latestFileMtime": latest_mtime,
    }
