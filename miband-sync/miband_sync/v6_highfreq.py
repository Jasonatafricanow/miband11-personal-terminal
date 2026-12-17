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
) -> list[tuple[float, float]]:
    """Filter PPG artifacts & missed-beat/ectopic spikes via physiological bounds + sliding-window MAD.

    Rejects non-physiological IBIs outside `[350, 1600]` ms (e.g. missed-beat 2000–2500ms double intervals)
    and beats deviating from the local 21-beat median by more than `max(45ms, 3.5 * 1.4826 * MAD)`.
    """
    in_bounds = [(t, ibi) for t, ibi in beats if min_ibi_ms <= ibi <= max_ibi_ms]
    if len(in_bounds) < 5:
        return in_bounds
    in_bounds.sort(key=lambda x: x[0])
    cleaned: list[tuple[float, float]] = []
    n = len(in_bounds)
    half = max(2, int(mad_window) // 2)
    for i, (t, ibi) in enumerate(in_bounds):
        lo = max(0, i - half)
        hi = min(n, i + half + 1)
        win = [in_bounds[k][1] for k in range(lo, hi)]
        med = statistics.median(win)
        mad = statistics.median(abs(x - med) for x in win)
        thresh = max(mad_floor_ms, mad_k * 1.4826 * mad)
        if abs(ibi - med) <= thresh:
            cleaned.append((t, ibi))
    return cleaned


def parse_v6_highfreq_blocks(data: bytes) -> dict[str, Any]:
    """Parse `type=0x01` (beat-to-beat 10ms IBI) and `type=0x00` (1Hz 2-bit motion) from a v6 sleep bin."""
    if len(data) < 32:
        return {"ibiBeats": [], "motion1hzByMin": {}, "ibiBlockCount": 0, "motionBlockCount": 0}

    end_limit = len(data) - 4  # exclude trailing CRC-32
    pos = 0
    raw_beats: list[tuple[float, float]] = []
    motion_by_min: dict[int, dict[str, float]] = {}
    ibi_blocks = 0
    motion_blocks = 0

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
            # Beat-to-beat PPG IBI in 10 ms units; block timestamp is verified START timestamp.
            cum_s = 0.0
            for raw_b in payload:
                ibi_ms = float(raw_b) * 10.0
                if 200.0 <= ibi_ms <= 2500.0:
                    raw_beats.append((float(ts_s) + cum_s, ibi_ms))
                    cum_s += ibi_ms / 1000.0
            ibi_blocks += 1

        elif blk_type == 0x00 and plen == 150 and valid_ts:
            # 150 bytes = 600 × 2-bit symbols (1 Hz over 10 min): 2=still, 1=micro, 0=active turn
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
            motion_blocks += 1

        pos = idx + hdr_len + max(1, plen)

    # Finalize per-minute motion ratios
    for slot in motion_by_min.values():
        tot = max(1.0, slot["totalSec"])
        slot["motionPct"] = round((slot["activeSec"] + 0.5 * slot["microSec"]) / tot, 4)
        slot["activePct"] = round(slot["activeSec"] / tot, 4)

    cleaned = clean_ibi_series(raw_beats)
    return {
        "ibiBeats": cleaned,
        "motion1hzByMin": motion_by_min,
        "ibiBlockCount": ibi_blocks,
        "motionBlockCount": motion_blocks,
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
) -> dict[int, dict[str, float]]:
    """Compute per-minute time-domain, Poincaré, frequency-domain (LF/HF) & RSA features from IBI."""
    if len(ibi_beats) < min_beats:
        return {}
    beats = sorted(ibi_beats, key=lambda x: x[0])
    min_m = int(beats[0][0] // 60)
    max_m = int(beats[-1][0] // 60)
    half_w = float(window_sec) / 2.0

    features: dict[int, dict[str, float]] = {}
    n = len(beats)
    left = 0
    right = 0

    for m_idx in range(min_m, max_m + 1):
        center_s = float(m_idx * 60 + 30)
        lo_s = center_s - half_w
        hi_s = center_s + half_w

        while left < n and beats[left][0] < lo_s:
            left += 1
        while right < n and beats[right][0] <= hi_s:
            right += 1

        win = beats[left:right]
        if len(win) < min_beats:
            continue
        # Ensure window actually spans at least 60% of requested duration (avoid fragmented edge noise)
        if (win[-1][0] - win[0][0]) < window_sec * 0.55:
            continue

        ibis = [v for _, v in win]
        mean_ibi = sum(ibis) / float(len(ibis))
        ibi_hr = 60000.0 / max(mean_ibi, 250.0)
        ihrs = [60000.0 / max(v, 250.0) for v in ibis]
        mean_ihr = sum(ihrs) / float(len(ihrs))
        ibi_hr_sd = math.sqrt(sum((x - mean_ihr) ** 2 for x in ihrs) / float(len(ihrs)))

        sdnn = math.sqrt(sum((x - mean_ibi) ** 2 for x in ibis) / float(len(ibis)))
        # Only compute successive beat diffs across contiguous beats (0.3..1.8 s) with physiological diff <= 160 ms
        s_diffs = [
            win[k + 1][1] - win[k][1]
            for k in range(len(win) - 1)
            if 0.30 <= (win[k + 1][0] - win[k][0]) <= 1.80
            and abs(win[k + 1][1] - win[k][1]) <= 160.0
        ]
        if len(s_diffs) < 20:
            continue
        rmssd = math.sqrt(sum(d * d for d in s_diffs) / float(len(s_diffs)))
        sd1 = rmssd / math.sqrt(2.0)
        sd2 = math.sqrt(max(1e-6, 2.0 * sdnn * sdnn - sd1 * sd1))
        sd1_sd2 = sd1 / max(sd2, 1e-6)

        grid = _resample_uniform_2hz(win, win[0][0], win[-1][0], fs=2.0)
        lf_p, hf_p, hf_norm, lf_hf, resp_bpm, resp_reg = _compute_lf_hf_rsa(grid, fs=2.0)

        features[m_idx] = {
            "ibiHr": round(ibi_hr, 2),
            "ibiHrSd": round(ibi_hr_sd, 2),
            "rmssdMs": round(rmssd, 1),
            "sdnnMs": round(sdnn, 1),
            "sd1Sd2": round(sd1_sd2, 3),
            "hfNorm": round(hf_norm, 3),
            "lfHfRatio": round(min(lf_hf, 12.0), 3),
            "respRateBpm": resp_bpm,
            "respRegularity": round(resp_reg, 3),
            "beatCount": float(len(win)),
        }

    return features


def load_v6_highfreq_for_window(
    raw_bin_dir: Path | str | None,
    start_ts_ms: int,
    end_ts_ms: int,
) -> dict[str, Any]:
    """Load & merge v6 high-frequency IBI spectral features + 1 Hz motion overlapping `[start_ts_ms, end_ts_ms]`."""
    empty = {
        "ibiByMin": {},
        "motion1hzByMin": {},
        "filesScanned": 0,
        "ibiBlockCount": 0,
        "motionBlockCount": 0,
    }
    if not raw_bin_dir:
        return empty
    rdir = Path(raw_bin_dir)
    if not rdir.is_dir():
        return empty

    lo_s = (start_ts_ms // 1000) - 5400
    hi_s = (end_ts_ms // 1000) + 5400
    all_beats: list[tuple[float, float]] = []
    merged_motion: dict[int, dict[str, float]] = {}
    files_scanned = 0
    ibi_blocks = 0
    motion_blocks = 0

    for fp in sorted(rdir.glob("*_00_08_01_v6*.bin")):
        try:
            raw = fp.read_bytes()
        except OSError:
            continue
        parsed = parse_v6_highfreq_blocks(raw)
        beats = [b for b in parsed["ibiBeats"] if lo_s <= b[0] <= hi_s]
        mot = {
            m: v
            for m, v in parsed["motion1hzByMin"].items()
            if (lo_s // 60) <= m <= (hi_s // 60)
        }
        if beats or mot:
            files_scanned += 1
            all_beats.extend(beats)
            ibi_blocks += parsed["ibiBlockCount"]
            motion_blocks += parsed["motionBlockCount"]
            for m, v in mot.items():
                prev = merged_motion.get(m)
                if prev is None or v["totalSec"] > prev["totalSec"]:
                    merged_motion[m] = v

    # Deduplicate overlapping beat timestamps from incremental archive copies
    if all_beats:
        all_beats.sort(key=lambda x: x[0])
        dedup_beats: list[tuple[float, float]] = [all_beats[0]]
        for b in all_beats[1:]:
            if b[0] - dedup_beats[-1][0] >= 0.25:
                dedup_beats.append(b)
        ibi_by_min = extract_minute_ibi_features(dedup_beats)
    else:
        ibi_by_min = {}

    return {
        "ibiByMin": ibi_by_min,
        "motion1hzByMin": merged_motion,
        "filesScanned": files_scanned,
        "ibiBlockCount": ibi_blocks,
        "motionBlockCount": motion_blocks,
    }
