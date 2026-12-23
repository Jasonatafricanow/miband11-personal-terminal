"""Persistent SQLite store, GPX analyzer, Band-HR quick match logger, and 28d EWMA trend for Football Readiness."""

from __future__ import annotations

import hashlib
import json
import logging
import math
import re
import sqlite3
import statistics
import struct
import threading
import xml.etree.ElementTree as ET
from bisect import bisect_left
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

from .raw_store import HealthRawStore

logger = logging.getLogger("miband_sync.football_store")
_DEFAULT_TZ = ZoneInfo("Asia/Shanghai")

SCHEMA_SQL = """
PRAGMA journal_mode = WAL;
PRAGMA synchronous = NORMAL;

CREATE TABLE IF NOT EXISTS sprint_tests (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    ts          INTEGER NOT NULL UNIQUE,
    date_str    TEXT NOT NULL,
    r1_dur      REAL NOT NULL,
    r2_dur      REAL NOT NULL,
    r1_peak_g   REAL NOT NULL DEFAULT 0.0,
    r2_peak_g   REAL NOT NULL DEFAULT 0.0,
    r1_turn     INTEGER NOT NULL DEFAULT 0,
    r2_turn     INTEGER NOT NULL DEFAULT 0,
    samples     INTEGER NOT NULL DEFAULT 0,
    trace_json  TEXT NOT NULL DEFAULT '{}',
    created_at  TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_sprint_tests_ts ON sprint_tests (ts DESC);

CREATE TABLE IF NOT EXISTS matches (
    id                INTEGER PRIMARY KEY AUTOINCREMENT,
    session_id        TEXT NOT NULL UNIQUE,
    date_str          TEXT NOT NULL,
    start_ts_ms       INTEGER NOT NULL,
    end_ts_ms         INTEGER NOT NULL,
    title             TEXT NOT NULL,
    source            TEXT NOT NULL,
    active_min        REAL NOT NULL,
    stripped_idle_min REAL NOT NULL DEFAULT 0.0,
    dist_km           REAL,
    hsr_m             INTEGER,
    sprints           INTEGER,
    drop_pct          REAL,
    avg_hr            INTEGER,
    max_hr            INTEGER,
    accels            INTEGER,
    decels            INTEGER,
    max_spd_kmh       REAL,
    burnout           INTEGER NOT NULL,
    burst             INTEGER,
    stamina           INTEGER,
    cardio_load       REAL NOT NULL,
    mech_load         REAL NOT NULL DEFAULT 0.0,
    total_load        REAL NOT NULL,
    load_method       TEXT NOT NULL,
    conf_level        TEXT NOT NULL,
    conf_score        INTEGER NOT NULL,
    summary           TEXT NOT NULL,
    heatmap_json      TEXT NOT NULL DEFAULT '[]',
    hr_zones_json     TEXT NOT NULL DEFAULT '{}',
    half_json         TEXT NOT NULL DEFAULT '{}',
    degradations_json TEXT NOT NULL DEFAULT '[]',
    rpe               INTEGER,
    moving_min        REAL,
    peak_accel_mps2   REAL,
    launch_accel_mps2 REAL,
    coverage_pct      REAL,
    covered_area_m2   INTEGER,
    geo_json          TEXT NOT NULL DEFAULT '{}',
    metabolic_json    TEXT NOT NULL DEFAULT '{}',
    created_at        TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_matches_start ON matches (start_ts_ms DESC);

CREATE TABLE IF NOT EXISTS pitch_presets (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    name            TEXT NOT NULL DEFAULT '',
    anchor_lat      REAL NOT NULL,
    anchor_lon      REAL NOT NULL,
    offset_east_m   REAL NOT NULL DEFAULT 0.0,
    offset_north_m  REAL NOT NULL DEFAULT 0.0,
    pitch_len_m     REAL NOT NULL DEFAULT 62.0,
    pitch_wid_m     REAL NOT NULL DEFAULT 42.0,
    pitch_rot_deg   REAL NOT NULL DEFAULT 0.0,
    tile_source     TEXT NOT NULL DEFAULT 'gaode',
    updated_at      TEXT NOT NULL
);
"""

MAX_HUMAN_SPEED_MPS = 10.6
MAX_HUMAN_ACCEL_MPS2 = 5.8
HSR_SPEED_MPS = 4.17
SPRINT_SPEED_MPS = 5.50
SMALL_SIDED_PITCH_MAX_LEN_M = 52.0    # 5v5/6v6 small-sided pitches (<52m); 7v7/8v8/11v11 >=52m
SMALL_SIDED_HSR_SPEED_MPS = 3.61      # 13.0 km/h for 5v5/6v6 small-sided pitches (<52m)
SMALL_SIDED_SPRINT_SPEED_MPS = 4.58   # 16.5 km/h for 5v5/6v6 small-sided pitches (<52m)
SMALL_SIDED_ACCEL_MPS2 = 1.60         # 1.6 m/s^2 for tight-space bursts
MOVING_SPEED_MPS = 1.20

_GCJ_A = 6378245.0
_GCJ_EE = 0.00669342162296594323


def is_in_china(lat: float, lon: float) -> bool:
    return 72.004 <= lon <= 137.8347 and 0.8293 <= lat <= 55.8271


def _gcj_transform_lat(x: float, y: float) -> float:
    ret = -100.0 + 2.0 * x + 3.0 * y + 0.2 * y * y + 0.1 * x * y + 0.2 * math.sqrt(abs(x))
    ret += (20.0 * math.sin(6.0 * x * math.pi) + 20.0 * math.sin(2.0 * x * math.pi)) * 2.0 / 3.0
    ret += (20.0 * math.sin(y * math.pi) + 40.0 * math.sin(y / 3.0 * math.pi)) * 2.0 / 3.0
    ret += (160.0 * math.sin(y / 12.0 * math.pi) + 320.0 * math.sin(y * math.pi / 30.0)) * 2.0 / 3.0
    return ret


def _gcj_transform_lon(x: float, y: float) -> float:
    ret = 300.0 + x + 2.0 * y + 0.1 * x * x + 0.1 * x * y + 0.1 * math.sqrt(abs(x))
    ret += (20.0 * math.sin(6.0 * x * math.pi) + 20.0 * math.sin(2.0 * x * math.pi)) * 2.0 / 3.0
    ret += (20.0 * math.sin(x * math.pi) + 40.0 * math.sin(x / 3.0 * math.pi)) * 2.0 / 3.0
    ret += (150.0 * math.sin(x / 12.0 * math.pi) + 300.0 * math.sin(x / 30.0 * math.pi)) * 2.0 / 3.0
    return ret


def wgs84_to_gcj02(lat: float, lon: float) -> tuple[float, float]:
    """Convert raw GPS WGS-84 coordinates into China GCJ-02 (Mars) coordinates for Gaode/Tencent tiles."""
    if not is_in_china(lat, lon):
        return (lat, lon)
    dlat = _gcj_transform_lat(lon - 105.0, lat - 35.0)
    dlon = _gcj_transform_lon(lon - 105.0, lat - 35.0)
    radlat = lat / 180.0 * math.pi
    magic = math.sin(radlat)
    magic = 1.0 - _GCJ_EE * magic * magic
    sqrtmagic = math.sqrt(magic)
    dlat = (dlat * 180.0) / ((_GCJ_A * (1.0 - _GCJ_EE)) / (magic * sqrtmagic) * math.pi)
    dlon = (dlon * 180.0) / (_GCJ_A / sqrtmagic * math.cos(radlat) * math.pi)
    return (lat + dlat, lon + dlon)


def _estimate_pitch_geometry(xy_pts: list[tuple[float, float]]) -> tuple[float, float, float, float, float]:
    """Estimate pitch center (dx, dy), length_m, width_m, and orientation angle (deg CCW from East) via 2D PCA."""
    if len(xy_pts) < 10:
        return (0.0, 0.0, 62.0, 42.0, 0.0)
    mx = sum(p[0] for p in xy_pts) / len(xy_pts)
    my = sum(p[1] for p in xy_pts) / len(xy_pts)
    sxx = sum((p[0] - mx) ** 2 for p in xy_pts) / len(xy_pts)
    syy = sum((p[1] - my) ** 2 for p in xy_pts) / len(xy_pts)
    sxy = sum((p[0] - mx) * (p[1] - my) for p in xy_pts) / len(xy_pts)
    angle_rad = 0.5 * math.atan2(2.0 * sxy, sxx - syy)
    cos_a, sin_a = math.cos(angle_rad), math.sin(angle_rad)
    us = sorted((p[0] - mx) * cos_a + (p[1] - my) * sin_a for p in xy_pts)
    vs = sorted(-(p[0] - mx) * sin_a + (p[1] - my) * cos_a for p in xy_pts)
    lo_i = max(0, int(len(us) * 0.02))
    hi_i = min(len(us) - 1, int(len(us) * 0.98))
    u_lo, u_hi = us[lo_i], us[hi_i]
    v_lo, v_hi = vs[lo_i], vs[hi_i]
    # Add small touchline buffer (players rarely stand right on both lines simultaneously)
    raw_len = (u_hi - u_lo) + 4.0
    raw_wid = (v_hi - v_lo) + 4.0
    if raw_wid > raw_len:
        raw_len, raw_wid = raw_wid, raw_len
        angle_rad += math.pi / 2.0
    angle_deg = math.degrees(angle_rad)
    while angle_deg > 90.0:
        angle_deg -= 180.0
    while angle_deg <= -90.0:
        angle_deg += 180.0
    pitch_len = round(max(34.0, min(110.0, raw_len)), 1)
    pitch_wid = round(max(22.0, min(74.0, raw_wid)), 1)
    # Re-center on midpoints of robust bounding box
    u_mid = 0.5 * (u_lo + u_hi)
    v_mid = 0.5 * (v_lo + v_hi)
    dx = round(mx + u_mid * cos_a - v_mid * sin_a, 2)
    dy = round(my + u_mid * sin_a + v_mid * cos_a, 2)
    return (dx, dy, pitch_len, pitch_wid, round(angle_deg, 1))


def project_pitch_heatmap_and_coverage(
    track_xy: list[list[float]],
    *,
    pitch_dx_m: float,
    pitch_dy_m: float,
    pitch_len_m: float,
    pitch_wid_m: float,
    pitch_rot_deg: float,
    cols: int = 15,
    rows: int = 10,
) -> tuple[list[list[float]], float, int]:
    """Project local ENU track points onto calibrated pitch rectangle; returns (heatmap, coverage_pct, covered_area_m2)."""
    grid = [[0.0 for _ in range(cols)] for _ in range(rows)]
    visited = [[False for _ in range(cols)] for _ in range(rows)]
    if not track_xy or pitch_len_m <= 1.0 or pitch_wid_m <= 1.0:
        return (grid, 0.0, 0)

    rad = math.radians(pitch_rot_deg)
    cos_a, sin_a = math.cos(rad), math.sin(rad)
    half_l = pitch_len_m / 2.0
    half_w = pitch_wid_m / 2.0

    def _to_uv(x: float, y: float) -> tuple[float, float]:
        rx, ry = x - pitch_dx_m, y - pitch_dy_m
        return (rx * cos_a + ry * sin_a, -rx * sin_a + ry * cos_a)

    prev_uv: tuple[float, float] | None = None
    for pt in track_xy:
        u, v = _to_uv(float(pt[0]), float(pt[1]))
        # Rasterize short segments between consecutive samples so sprints don't skip cells
        if prev_uv is not None:
            du, dv = u - prev_uv[0], v - prev_uv[1]
            seg_len = math.hypot(du, dv)
            if 0.0 < seg_len <= 18.0:
                steps = max(1, int(seg_len / 2.5))
                for s in range(1, steps + 1):
                    iu = prev_uv[0] + du * (s / steps)
                    iv = prev_uv[1] + dv * (s / steps)
                    if -half_l <= iu <= half_l and -half_w <= iv <= half_w:
                        cx = max(0, min(cols - 1, int((iu + half_l) / pitch_len_m * cols)))
                        cy = max(0, min(rows - 1, int((half_w - iv) / pitch_wid_m * rows)))
                        visited[cy][cx] = True
        if -half_l <= u <= half_l and -half_w <= v <= half_w:
            cx = max(0, min(cols - 1, int((u + half_l) / pitch_len_m * cols)))
            cy = max(0, min(rows - 1, int((half_w - v) / pitch_wid_m * rows)))
            grid[cy][cx] += 1.0
            visited[cy][cx] = True
        prev_uv = (u, v)

    covered_cells = sum(1 for r in visited for cell in r if cell)
    cov_pct = round(100.0 * covered_cells / (cols * rows), 1)
    cov_area = int(round((cov_pct / 100.0) * pitch_len_m * pitch_wid_m))

    smooth = [[0.0 for _ in range(cols)] for _ in range(rows)]
    for r_i in range(rows):
        for c_i in range(cols):
            acc_v, wsum = 0.0, 0.0
            for dr in (-1, 0, 1):
                for dc in (-1, 0, 1):
                    rr, cc = r_i + dr, c_i + dc
                    if 0 <= rr < rows and 0 <= cc < cols:
                        w = 2.0 if (dr == 0 and dc == 0) else 0.7
                        acc_v += grid[rr][cc] * w
                        wsum += w
            smooth[r_i][c_i] = acc_v / wsum
    mx = max((v for row in smooth for v in row), default=1.0) or 1.0
    heatmap = [[round(v / mx, 3) for v in row] for row in smooth]
    return (heatmap, cov_pct, cov_area)


def _utc_now() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def _rewrite_summary_coverage(summary: str, cov_pct: float, cov_area: int) -> str:
    """Keep summary text coverage % and m² strictly synchronized after pitch calibration/preset updates."""
    if not summary:
        return summary
    repl = f"覆盖球场 {cov_pct:.0f}%（{cov_area}m²）"
    if re.search(r"覆盖球场\s*[\d.]+%（\d+m²）", summary):
        return re.sub(r"覆盖球场\s*[\d.]+%（\d+m²）", repl, summary)
    return summary


def _rewrite_summary_pitch_mode(summary: str, is_small_sided: bool) -> str:
    if not summary:
        return summary
    mode_tag = "小场模式" if is_small_sided else "标准场"
    return re.sub(r"(小场模式|标准场)", mode_tag, summary)


def _rewrite_summary_metrics(
    summary: str,
    *,
    peak_accel_mps2: float | None = None,
    hmpd_m: int | None = None,
    peak_power_wkg: float | None = None,
) -> str:
    if not summary:
        return summary
    out = summary
    if peak_accel_mps2 is not None and re.search(r"启动峰值\s*[\d.]+m/s²", out):
        out = re.sub(r"启动峰值\s*[\d.]+m/s²", f"启动峰值 {float(peak_accel_mps2):.2f}m/s²", out)
    if hmpd_m is not None and peak_power_wkg is not None and re.search(r"高代谢跑\s*\d+m（峰值\s*[\d.]+W/kg）", out):
        out = re.sub(
            r"高代谢跑\s*\d+m（峰值\s*[\d.]+W/kg）",
            f"高代谢跑 {int(hmpd_m)}m（峰值 {float(peak_power_wkg):.1f}W/kg）",
            out,
        )
    return out


def _apply_pitch_calibration_metadata(
    metabolic: dict[str, Any],
    summary: str,
    *,
    cov_pct: float,
    cov_area: int,
    pitch_len_m: float,
    recomputed: bool = False,
    prev_pitch_len_m: float | None = None,
) -> tuple[dict[str, Any], str]:
    """Synchronize metabolic pitch_mode/thresholds and summary text after pitch calibration or preset apply.

    When `pitch_len_m` crosses the 52m small-sided / full-pitch boundary and mechanical metrics were NOT
    recomputed (`recomputed=False`), keep the computed `pitch_mode` & thresholds honest (recording
    `metrics_computed_under_pitch_mode` and `calibrated_pitch_mode` separately) so `max_spd_kmh < sprint_thresh_kmh`
    can never contradict a stale non-zero `sprints` count.
    """
    met = dict(metabolic or {})
    new_summary = _rewrite_summary_coverage(str(summary or ""), cov_pct, cov_area)
    if pitch_len_m > 0.0:
        is_small_cal = pitch_len_m < SMALL_SIDED_PITCH_MAX_LEN_M
        target_mode = "small_sided" if is_small_cal else "full_pitch"
        computed_mode = str(met.get("metrics_computed_under_pitch_mode") or met.get("pitch_mode") or "")
        if not computed_mode and new_summary:
            if "小场模式" in new_summary:
                computed_mode = "small_sided"
            elif "标准场" in new_summary:
                computed_mode = "full_pitch"
        if not computed_mode and prev_pitch_len_m is not None and float(prev_pitch_len_m) > 0.0:
            computed_mode = "small_sided" if float(prev_pitch_len_m) < SMALL_SIDED_PITCH_MAX_LEN_M else "full_pitch"
        crossed_boundary = bool(computed_mode) and computed_mode != target_mode
        if met or crossed_boundary:
            met["calibrated_pitch_len_m"] = round(float(pitch_len_m), 1)
            met["calibrated_pitch_mode"] = target_mode
            if recomputed or not crossed_boundary:
                met["pitch_mode"] = target_mode
                met["hsr_thresh_kmh"] = round((SMALL_SIDED_HSR_SPEED_MPS if is_small_cal else HSR_SPEED_MPS) * 3.6, 1)
                met["sprint_thresh_kmh"] = round((SMALL_SIDED_SPRINT_SPEED_MPS if is_small_cal else SPRINT_SPEED_MPS) * 3.6, 1)
                met["accel_thresh_mps2"] = SMALL_SIDED_ACCEL_MPS2 if is_small_cal else 2.0
                met["metrics_computed_under_pitch_mode"] = target_mode
                met["metrics_recomputed"] = bool(recomputed or not crossed_boundary)
            else:
                # Boundary crossed without raw track bytes: do NOT overwrite computed thresholds to lie!
                met["pitch_mode"] = computed_mode
                met["metrics_computed_under_pitch_mode"] = computed_mode
                met["metrics_recomputed"] = False
        if recomputed or not crossed_boundary:
            new_summary = _rewrite_summary_pitch_mode(new_summary, is_small_cal)
    return met, new_summary


def _match_source_priority(session_id: str, source: str) -> int:
    """Source hierarchy for multi-device same-match canonicalization: FIT (4) > GPX (3) > BandHR/Quick (2) > Monitor (1)."""
    sid = str(session_id or "")
    src = str(source or "")
    if sid.startswith("fit_") or src.startswith("garmin_fit_"):
        return 4
    if sid.startswith("gpx_") or src.startswith("gpx_"):
        return 3
    if sid.startswith("garmin_mon_") or src.startswith("garmin_monitor"):
        return 1
    if sid.startswith(("bandhr_", "quick_")) or src in ("miband11_hr", "manual_rpe"):
        return 2
    return 2


def _match_hr_rank(m: dict[str, Any]) -> int:
    """Heart-rate precision rank: 1 Hz (`1hz_track` / `1hz_band` = 3) > 1-min/legacy (2) > none (0).

    `1hz_track` and `1hz_band` share rank 3 so an auto-copied Mi Band GPX (`<gpxtpx:hr>`) can never clobber
    a higher-priority Garmin FIT's directly fused 1 Hz Mi Band HR or mislabel it as native FIT HR.
    """
    if m.get("avg_hr") is None:
        return 0
    met = m.get("metabolic") or {}
    res = str(met.get("hr_resolution") or "")
    if res in ("1hz_track", "1hz_band"):
        return 3
    if res == "1min_band":
        return 2
    return 2


def _match_canonical_rank(m: dict[str, Any]) -> tuple[int, int, int, float, str]:
    """Total deterministic precedence key for canonicalizing overlapping same-match records (zero ping-pong)."""
    sid = str(m.get("session_id") or "")
    return (
        _match_source_priority(sid, str(m.get("source") or "")),
        _match_hr_rank(m),
        int(m.get("conf_score") or 0),
        round(float(m.get("active_min") or 0.0), 1),
        sid,
    )


_DB_LOCKS_GUARD = threading.Lock()
_DB_LOCKS: dict[str, threading.RLock] = {}


def _get_db_lock(db_path: Path) -> threading.RLock:
    key = str(db_path.resolve()).lower()
    with _DB_LOCKS_GUARD:
        lk = _DB_LOCKS.get(key)
        if lk is None:
            lk = threading.RLock()
            _DB_LOCKS[key] = lk
        return lk


def _matches_overlap_same_session(a_st: int, a_en: int, b_st: int, b_en: int) -> bool:
    """True iff two match windows genuinely represent the same match (>=50% intersection of shorter duration).

    Prevents merging consecutive back-to-back matches separated by a short break (0% intersection)
    while reliably merging dual-watch recordings (FR935 + Mi Band 11) or re-synced batches (85-100% overlap).
    """
    if a_st <= 0 or a_en <= a_st or b_st <= 0 or b_en <= b_st:
        return False
    inter = min(a_en, b_en) - max(a_st, b_st)
    if inter <= 0:
        return False
    min_dur = min(a_en - a_st, b_en - b_st)
    return (inter / float(max(1, min_dur))) >= 0.50


def _resolve_match_source_path(data_dir: Path | None, source_path: str | None) -> Path | None:
    """Safely resolve a relative `geo.source_path` strictly inside `data_dir` (blocks path traversal)."""
    if not data_dir or not source_path:
        return None
    sp = str(source_path).strip().replace("\\", "/")
    if not sp or sp.startswith("/") or ".." in sp.split("/"):
        return None
    try:
        base = data_dir.resolve()
        cand = (base / sp).resolve()
        cand.relative_to(base)
        return cand if cand.is_file() else None
    except (OSError, ValueError):
        return None


def archive_raw_track_file(data_dir: Path, raw_bytes: bytes, *, start_ts_ms: int, ext: str = ".gpx") -> str:
    """Immutably archive raw GPX/FIT bytes under `<data_dir>/raw_sports/` and return its relative POSIX path."""
    raw_dir = data_dir / "raw_sports"
    raw_dir.mkdir(parents=True, exist_ok=True)
    sha12 = hashlib.sha256(raw_bytes).hexdigest()[:12]
    st_sec = max(0.0, float(start_ts_ms) / 1000.0)
    stamp = datetime.fromtimestamp(st_sec, tz=timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    clean_ext = ext.lower() if ext.startswith(".") else f".{ext.lower()}"
    arch_path = raw_dir / f"{stamp}_{sha12}{clean_ext}"
    if not arch_path.is_file():
        arch_path.write_bytes(raw_bytes)
    return f"raw_sports/{arch_path.name}"


def _transfer_hr_rescaled(
    target: dict[str, Any],
    donor: dict[str, Any],
    *,
    merged_from_sid: str | None = None,
) -> None:
    """Transfer HR zones & cardio_load from `donor` onto `target`, proportionally rescaled to `target['active_min']`."""
    if donor.get("avg_hr") is None:
        return
    old_avg_hr = float(donor["avg_hr"])
    old_active = float(donor.get("active_min") or 0.0)
    new_active = float(target.get("active_min") or 0.0)
    old_zones = dict(donor.get("hr_zones") or {})
    old_zones_sum = sum(float(v) for v in old_zones.values() if isinstance(v, (int, float)))
    old_method = str(donor.get("load_method") or "")
    old_cardio = float(donor.get("cardio_load") or 0.0)

    target["avg_hr"] = donor["avg_hr"]
    target["max_hr"] = donor.get("max_hr")
    # 1) Custom (hr_rest, hr_max) TRIMP is preserved linearly without default-parameter drift.
    # 2) Valid matches with partial PPG HR validity (old_zones_sum < old_active) are NEVER inflated.
    # 3) Corrupted rows whose old_zones_sum > old_active * 1.10 (e.g. 47.3 vs 31.9) or TRIMP > 4.37 * active_min are healed.
    # 4) Zero active_min zeros out both HR zones and cardio_load.
    eff_old_dur = (
        old_zones_sum
        if (old_zones_sum > 0.5 and (old_active <= 0.5 or old_zones_sum > old_active * 1.10))
        else old_active
    )
    if new_active <= 0.0:
        target["hr_zones"] = {k: 0.0 for k in old_zones}
        new_cardio = 0.0
    else:
        if eff_old_dur > 0.5 and abs(new_active - eff_old_dur) > 0.5:
            z_scale = new_active / eff_old_dur
            target["hr_zones"] = {k: round(float(v) * z_scale, 1) for k, v in old_zones.items()}
        else:
            target["hr_zones"] = old_zones
        if eff_old_dur > 0.5:
            scaled_cardio = old_cardio * (new_active / eff_old_dur)
            if "TRIMP" in old_method and scaled_cardio > new_active * 4.37:
                new_cardio = round(_bannister_trimp(new_active, old_avg_hr), 1)
            else:
                new_cardio = round(scaled_cardio, 1)
        elif "TRIMP" in old_method:
            new_cardio = round(_bannister_trimp(new_active, old_avg_hr), 1)
        else:
            new_cardio = round(old_cardio, 1)

    target["cardio_load"] = new_cardio
    target["load_method"] = old_method
    donor_met = donor.get("metabolic") or {}
    t_met = dict(target.get("metabolic") or {})
    if donor_met.get("hr_resolution") and donor_met.get("hr_resolution") != "none":
        t_met["hr_resolution"] = donor_met["hr_resolution"]
    elif _match_hr_rank(donor) >= 2 and t_met.get("hr_resolution") in (None, "", "none"):
        t_met["hr_resolution"] = "1min_band" if str(donor.get("source") or "") == "miband11_hr" else "legacy"
    if merged_from_sid:
        t_met["hr_merged_from"] = merged_from_sid
    if target.get("metabolic") is not None or t_met:
        target["metabolic"] = t_met

    hz = target["hr_zones"]
    high_hr_min = float(hz.get("Z4 阈值", 0.0)) + float(hz.get("Z5 极限", 0.0))
    if target.get("dist_km") is None and float(target.get("mech_load") or 0.0) == 0.0:
        target["total_load"] = round(float(target["cardio_load"]), 1)
        rpe_v = int(target.get("rpe") or 7)
        target["burnout"] = int(max(45, min(98, round(46 + min(26, float(target["cardio_load"]) * 0.16) + rpe_v * 2.5 + min(10, high_hr_min * 0.3)))))
    else:
        target["total_load"] = round(0.55 * float(target["cardio_load"]) + 0.45 * float(target.get("mech_load") or 0.0), 1)
        dist_v = float(target.get("dist_km") or 0.0)
        hsr_v = int(target.get("hsr_m") or 0)
        hmpd_v = int((target.get("metabolic") or {}).get("hmpd_m") or 0)
        target["burnout"] = int(max(42, min(99, round(54 + 18 * (dist_v / 6.5) + 12 * (max(hsr_v, hmpd_v) / 700.0) + min(12, high_hr_min * 0.35)))))


def _recompute_pitch_mode_for_match(
    m: dict[str, Any],
    *,
    cov_pct: float,
    cov_area: int,
    pitch_len_m: float,
    data_dir: Path | None = None,
    raw_bytes: bytes | None = None,
    filename: str = "",
    raw_store: HealthRawStore | None = None,
    device_id: str = "",
    prev_pitch_len_m: float | None = None,
) -> dict[str, Any]:
    """Apply pitch calibration metadata and recompute mechanical metrics if crossing the 52m boundary with raw bytes.

    Preserves all existing HR / cardio_load / RPE / title / source fields untouched so re-running on an
    HR-less Apple Watch GPX never wipes externally fused heart-rate load. Passes `raw_store`/`device_id`
    when available so externally fused Mi Band HR stays consistent inside `active_mask`.
    """
    out = dict(m)
    met = dict(out.get("metabolic") or {})
    geo = dict(out.get("geo") or {})
    summary = str(out.get("summary") or "")
    computed_mode = str(met.get("metrics_computed_under_pitch_mode") or met.get("pitch_mode") or "")
    if not computed_mode and summary:
        if "小场模式" in summary:
            computed_mode = "small_sided"
        elif "标准场" in summary:
            computed_mode = "full_pitch"
    if not computed_mode and prev_pitch_len_m is not None and float(prev_pitch_len_m) > 0.0:
        computed_mode = "small_sided" if float(prev_pitch_len_m) < SMALL_SIDED_PITCH_MAX_LEN_M else "full_pitch"
    target_mode = "small_sided" if (pitch_len_m > 0.0 and pitch_len_m < SMALL_SIDED_PITCH_MAX_LEN_M) else "full_pitch"
    crossed = pitch_len_m > 0.0 and bool(computed_mode) and computed_mode != target_mode

    src_bytes = raw_bytes
    src_name = filename
    if crossed and src_bytes is None:
        sp = _resolve_match_source_path(data_dir, geo.get("source_path"))
        if sp is not None:
            try:
                src_bytes = sp.read_bytes()
                src_name = sp.name
            except OSError as exc:
                logger.warning("Could not read archived track %s for cross-52m recalibration: %s", sp, exc)
                src_bytes = None

    if crossed and src_bytes is not None:
        try:
            is_fit = src_name.lower().endswith(".fit") or (len(src_bytes) >= 12 and src_bytes[8:12] == b".FIT")
            if is_fit:
                recalc = analyze_fit_bytes(
                    src_bytes,
                    filename=src_name or "match.fit",
                    pitch_len_override_m=pitch_len_m,
                    raw_store=raw_store,
                    device_id=device_id,
                )
            else:
                recalc = analyze_gpx_bytes(
                    src_bytes,
                    filename=src_name or "match.gpx",
                    pitch_len_override_m=pitch_len_m,
                    raw_store=raw_store,
                    device_id=device_id,
                )
            for mk in (
                "hsr_m",
                "sprints",
                "accels",
                "decels",
                "drop_pct",
                "half",
                "mech_load",
                "burst",
                "stamina",
                "peak_accel_mps2",
                "launch_accel_mps2",
            ):
                out[mk] = recalc[mk]
            re_met = dict(recalc.get("metabolic") or {})
            for rk in (
                "pitch_mode",
                "hsr_thresh_kmh",
                "sprint_thresh_kmh",
                "accel_thresh_mps2",
                "hmpd_m",
                "vhmpd_m",
                "avg_power_wkg",
                "peak_power_wkg",
                "total_energy_kj_kg",
                "metabolic_kcal",
            ):
                if rk in re_met:
                    met[rk] = re_met[rk]
            cardio_v = float(out.get("cardio_load") or 0.0)
            mech_v = float(out.get("mech_load") or 0.0)
            out["total_load"] = round(0.55 * cardio_v + 0.45 * mech_v, 1)
            hz = dict(out.get("hr_zones") or {})
            high_hr_min = float(hz.get("Z4 阈值", 0.0)) + float(hz.get("Z5 极限", 0.0))
            dist_v = float(out.get("dist_km") or 0.0)
            hsr_v = int(out.get("hsr_m") or 0)
            hmpd_v = int(met.get("hmpd_m") or 0)
            out["burnout"] = int(max(42, min(99, round(54 + 18 * (dist_v / 6.5) + 12 * (max(hsr_v, hmpd_v) / 700.0) + min(12, high_hr_min * 0.35)))))
            met, new_summary = _apply_pitch_calibration_metadata(
                met,
                summary,
                cov_pct=cov_pct,
                cov_area=cov_area,
                pitch_len_m=pitch_len_m,
                recomputed=True,
            )
            new_summary = _rewrite_summary_metrics(
                new_summary,
                peak_accel_mps2=out.get("peak_accel_mps2"),
                hmpd_m=met.get("hmpd_m"),
                peak_power_wkg=met.get("peak_power_wkg"),
            )
            out["metabolic"] = met
            out["summary"] = new_summary
            return out
        except (OSError, ValueError, KeyError, TypeError, ET.ParseError, struct.error) as exc:
            logger.warning("Cross-52m mechanical recomputation failed, keeping computed thresholds intact: %s", exc)

    met, new_summary = _apply_pitch_calibration_metadata(
        met,
        summary,
        cov_pct=cov_pct,
        cov_area=cov_area,
        pitch_len_m=pitch_len_m,
        recomputed=False,
        prev_pitch_len_m=prev_pitch_len_m,
    )
    if out.get("metabolic") is not None or met:
        out["metabolic"] = met
    out["summary"] = new_summary
    return out


def _haversine_m(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    r = 6371000.0
    p1, p2 = math.radians(lat1), math.radians(lat2)
    dp = math.radians(lat2 - lat1)
    dl = math.radians(lon2 - lon1)
    a = math.sin(dp / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2) ** 2
    return 2 * r * math.atan2(math.sqrt(a), math.sqrt(max(0.0, 1 - a)))


class FootballStore:
    """SQLite persistence for wrist 15m sprint tests and real football matches."""

    def __init__(self, db_path: Path | str) -> None:
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = _get_db_lock(self.db_path)
        with self._connect() as conn:
            conn.executescript(SCHEMA_SQL)
            # Non-breaking migrations for existing football.db files
            cols = {row[1] for row in conn.execute("PRAGMA table_info(matches)").fetchall()}
            migrations = [
                ("moving_min", "REAL"),
                ("peak_accel_mps2", "REAL"),
                ("launch_accel_mps2", "REAL"),
                ("coverage_pct", "REAL"),
                ("covered_area_m2", "INTEGER"),
                ("geo_json", "TEXT NOT NULL DEFAULT '{}'"),
                ("metabolic_json", "TEXT NOT NULL DEFAULT '{}'"),
            ]
            for col_name, col_def in migrations:
                if col_name not in cols:
                    conn.execute(f"ALTER TABLE matches ADD COLUMN {col_name} {col_def}")

    @contextmanager
    def _connect(self) -> Iterator[sqlite3.Connection]:
        conn = sqlite3.connect(str(self.db_path), timeout=30.0)
        conn.row_factory = sqlite3.Row
        try:
            with conn:
                yield conn
        finally:
            conn.close()

    # ---------------- Sprint Tests ----------------
    def save_sprint_test(self, payload: dict[str, Any], *, tz: ZoneInfo) -> dict[str, Any]:
        ts = int(payload.get("ts") or datetime.now(timezone.utc).timestamp())
        date_str = datetime.fromtimestamp(ts, tz=timezone.utc).astimezone(tz).strftime("%Y-%m-%d %H:%M")
        r1 = round(max(0.5, float(payload.get("r1Dur") or 0.5)), 2)
        r2 = round(max(0.5, float(payload.get("r2Dur") or r1)), 2)
        r1_g = round(float(payload.get("r1PeakG") or 0.0), 2)
        r2_g = round(float(payload.get("r2PeakG") or 0.0), 2)
        r1_t = 1 if payload.get("r1Turn") else 0
        r2_t = 1 if payload.get("r2Turn") else 0
        samples = int(payload.get("samples") or 0)
        trace = {
            "r1": payload.get("r1Trace") or [],
            "r2": payload.get("r2Trace") or [],
        }
        with self._connect() as conn:
            conn.execute(
                """INSERT INTO sprint_tests (
                       ts, date_str, r1_dur, r2_dur, r1_peak_g, r2_peak_g,
                       r1_turn, r2_turn, samples, trace_json, created_at
                   ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                   ON CONFLICT(ts) DO UPDATE SET
                       r1_dur=excluded.r1_dur, r2_dur=excluded.r2_dur,
                       r1_peak_g=excluded.r1_peak_g, r2_peak_g=excluded.r2_peak_g,
                       r1_turn=excluded.r1_turn, r2_turn=excluded.r2_turn,
                       samples=excluded.samples, trace_json=excluded.trace_json""",
                (ts, date_str, r1, r2, r1_g, r2_g, r1_t, r2_t, samples, json.dumps(trace), _utc_now()),
            )
            row = conn.execute("SELECT * FROM sprint_tests WHERE ts = ?", (ts,)).fetchone()
        return self._sprint_row_to_dict(row)

    def list_sprint_tests(self, limit: int = 60) -> list[dict[str, Any]]:
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT * FROM sprint_tests ORDER BY ts ASC LIMIT ?",
                (max(1, min(limit, 200)),),
            ).fetchall()
        return [self._sprint_row_to_dict(r) for r in rows]

    def delete_sprint_test(self, test_id: int) -> bool:
        with self._connect() as conn:
            cur = conn.execute("DELETE FROM sprint_tests WHERE id = ?", (int(test_id),))
            return cur.rowcount > 0

    def _sprint_row_to_dict(self, r: sqlite3.Row) -> dict[str, Any]:
        try:
            trace = json.loads(r["trace_json"] or "{}")
        except json.JSONDecodeError:
            trace = {}
        r1, r2 = float(r["r1_dur"]), float(r["r2_dur"])
        ret = round(min(105.0, 100.0 * r1 / r2), 1) if r2 > 0 else 100.0
        return {
            "id": int(r["id"]),
            "ts": int(r["ts"]),
            "date": str(r["date_str"]),
            "r1Dur": r1,
            "r2Dur": r2,
            "r1PeakG": float(r["r1_peak_g"]),
            "r2PeakG": float(r["r2_peak_g"]),
            "r1Turn": bool(r["r1_turn"]),
            "r2Turn": bool(r["r2_turn"]),
            "samples": int(r["samples"]),
            "retentionPct": ret,
            "trace": trace,
        }

    # ---------------- Pitch Calibration Presets ----------------
    def find_nearby_pitch_preset(self, lat: float, lon: float, max_dist_m: float = 300.0) -> dict[str, Any] | None:
        with self._connect() as conn:
            rows = conn.execute("SELECT * FROM pitch_presets ORDER BY updated_at DESC").fetchall()
        best: dict[str, Any] | None = None
        best_d = max_dist_m + 1.0
        for r in rows:
            d = _haversine_m(lat, lon, float(r["anchor_lat"]), float(r["anchor_lon"]))
            if d <= max_dist_m and d < best_d:
                best_d = d
                best = dict(r)
        return best

    def save_pitch_preset(
        self,
        *,
        anchor_lat: float,
        anchor_lon: float,
        offset_east_m: float,
        offset_north_m: float,
        pitch_len_m: float,
        pitch_wid_m: float,
        pitch_rot_deg: float,
        tile_source: str = "gaode",
        name: str = "",
    ) -> dict[str, Any]:
        with self._lock:
            existing = self.find_nearby_pitch_preset(anchor_lat, anchor_lon, max_dist_m=220.0)
            now = _utc_now()
            with self._connect() as conn:
                if existing:
                    conn.execute(
                        """UPDATE pitch_presets SET
                               name=?, anchor_lat=?, anchor_lon=?,
                               offset_east_m=?, offset_north_m=?,
                               pitch_len_m=?, pitch_wid_m=?, pitch_rot_deg=?,
                               tile_source=?, updated_at=?
                           WHERE id=?""",
                        (
                            name or existing.get("name") or "",
                            float(anchor_lat),
                            float(anchor_lon),
                            float(offset_east_m),
                            float(offset_north_m),
                            float(pitch_len_m),
                            float(pitch_wid_m),
                            float(pitch_rot_deg),
                            tile_source,
                            now,
                            int(existing["id"]),
                        ),
                    )
                    pid = int(existing["id"])
                else:
                    cur = conn.execute(
                        """INSERT INTO pitch_presets (
                               name, anchor_lat, anchor_lon,
                               offset_east_m, offset_north_m,
                               pitch_len_m, pitch_wid_m, pitch_rot_deg,
                               tile_source, updated_at
                           ) VALUES (?,?,?,?,?,?,?,?,?,?)""",
                        (
                            name,
                            float(anchor_lat),
                            float(anchor_lon),
                            float(offset_east_m),
                            float(offset_north_m),
                            float(pitch_len_m),
                            float(pitch_wid_m),
                            float(pitch_rot_deg),
                            tile_source,
                            now,
                        ),
                    )
                    pid = int(cur.lastrowid)
                row = conn.execute("SELECT * FROM pitch_presets WHERE id = ?", (pid,)).fetchone()
            return dict(row)

    def calibrate_match_pitch(
        self,
        match_id: int,
        *,
        offset_east_m: float,
        offset_north_m: float,
        pitch_dx_m: float,
        pitch_dy_m: float,
        pitch_len_m: float,
        pitch_wid_m: float,
        pitch_rot_deg: float,
        tile_source: str = "gaode",
        pitch_name: str = "",
        save_preset: bool = True,
        raw_store: HealthRawStore | None = None,
        device_id: str = "",
    ) -> dict[str, Any]:
        """Apply parallel satellite drift offset & pitch box calibration to a match and recompute coverage/heatmap."""
        with self._lock:
            with self._connect() as conn:
                row = conn.execute("SELECT * FROM matches WHERE id = ?", (int(match_id),)).fetchone()
                if not row:
                    raise ValueError(f"match id={match_id} not found")
                geo = json.loads(row["geo_json"] or "{}")
                if not geo or "center_lat" not in geo:
                    raise ValueError("该场比赛不含 GPS 坐标，无法进行卫星球场校准")

                p_len = round(max(25.0, min(125.0, float(pitch_len_m))), 1)
                p_wid = round(max(15.0, min(90.0, float(pitch_wid_m))), 1)
                p_rot = round(float(pitch_rot_deg), 1)
                off_e = round(float(offset_east_m), 2)
                off_n = round(float(offset_north_m), 2)
                pdx = round(float(pitch_dx_m), 2)
                pdy = round(float(pitch_dy_m), 2)
                tsrc = tile_source if tile_source in ("gaode", "esri", "plain") else "gaode"

                track_xy = geo.get("track_xy") or []
                heatmap, cov_pct, cov_area = project_pitch_heatmap_and_coverage(
                    track_xy,
                    pitch_dx_m=pdx,
                    pitch_dy_m=pdy,
                    pitch_len_m=p_len,
                    pitch_wid_m=p_wid,
                    pitch_rot_deg=p_rot,
                )
                prev_p_len = float(geo.get("pitch_len_m") or 0.0) or None
                geo["offset_east_m"] = off_e
                geo["offset_north_m"] = off_n
                geo["pitch_dx_m"] = pdx
                geo["pitch_dy_m"] = pdy
                geo["pitch_len_m"] = p_len
                geo["pitch_wid_m"] = p_wid
                geo["pitch_rot_deg"] = p_rot
                geo["tile_source"] = tsrc
                geo["calibrated"] = True
                if pitch_name:
                    geo["pitch_name"] = pitch_name

                cur_dict = self._match_row_to_dict(row)
                cur_dict["geo"] = geo
                recalced = _recompute_pitch_mode_for_match(
                    cur_dict,
                    cov_pct=cov_pct,
                    cov_area=cov_area,
                    pitch_len_m=p_len,
                    data_dir=self.db_path.parent,
                    raw_store=raw_store,
                    device_id=device_id,
                    prev_pitch_len_m=prev_p_len,
                )

                conn.execute(
                    """UPDATE matches SET
                           heatmap_json = ?, coverage_pct = ?, covered_area_m2 = ?, geo_json = ?,
                           hsr_m = ?, sprints = ?, accels = ?, decels = ?, drop_pct = ?,
                           half_json = ?, mech_load = ?, total_load = ?, burst = ?, stamina = ?,
                           burnout = ?, peak_accel_mps2 = ?, launch_accel_mps2 = ?,
                           metabolic_json = ?, summary = ?
                       WHERE id = ?""",
                    (
                        json.dumps(heatmap),
                        cov_pct,
                        cov_area,
                        json.dumps(geo, ensure_ascii=False),
                        recalced.get("hsr_m"),
                        recalced.get("sprints"),
                        recalced.get("accels"),
                        recalced.get("decels"),
                        recalced.get("drop_pct"),
                        json.dumps(recalced.get("half") or {}, ensure_ascii=False),
                        float(recalced.get("mech_load") or 0.0),
                        float(recalced.get("total_load") or 0.0),
                        recalced.get("burst"),
                        recalced.get("stamina"),
                        int(recalced.get("burnout") or row["burnout"]),
                        recalced.get("peak_accel_mps2"),
                        recalced.get("launch_accel_mps2"),
                        json.dumps(recalced.get("metabolic") or {}, ensure_ascii=False),
                        str(recalced.get("summary") or ""),
                        int(match_id),
                    ),
                )
                updated = conn.execute("SELECT * FROM matches WHERE id = ?", (int(match_id),)).fetchone()

            if save_preset:
                c_lat = float(geo["center_lat"])
                c_lon = float(geo["center_lon"])
                m_lat = 111132.0
                m_lon = 111320.0 * math.cos(math.radians(c_lat))
                anchor_lat = c_lat + pdy / m_lat
                anchor_lon = c_lon + pdx / m_lon
                self.save_pitch_preset(
                    anchor_lat=anchor_lat,
                    anchor_lon=anchor_lon,
                    offset_east_m=off_e,
                    offset_north_m=off_n,
                    pitch_len_m=p_len,
                    pitch_wid_m=p_wid,
                    pitch_rot_deg=p_rot,
                    tile_source=tsrc,
                    name=pitch_name,
                )
            return self._match_row_to_dict(updated)

    # ---------------- Matches ----------------
    def has_session_id(self, session_id: str) -> bool:
        with self._connect() as conn:
            row = conn.execute("SELECT 1 FROM matches WHERE session_id = ? LIMIT 1", (str(session_id),)).fetchone()
            return row is not None

    def get_match_by_session_id(self, session_id: str) -> dict[str, Any] | None:
        with self._connect() as conn:
            row = conn.execute("SELECT * FROM matches WHERE session_id = ? LIMIT 1", (str(session_id),)).fetchone()
            return self._match_row_to_dict(row) if row is not None else None

    def upsert_match(
        self,
        m: dict[str, Any],
        *,
        raw_bytes: bytes | None = None,
        filename: str = "",
        raw_store: HealthRawStore | None = None,
        device_id: str = "",
    ) -> dict[str, Any]:
        # Serialize read-modify-write per football.db under ThreadingHTTPServer (zero TOCTOU race).
        with self._lock:
            return self._upsert_match_locked(
                m,
                raw_bytes=raw_bytes,
                filename=filename,
                raw_store=raw_store,
                device_id=device_id,
            )

    def _upsert_match_locked(
        self,
        m: dict[str, Any],
        *,
        raw_bytes: bytes | None = None,
        filename: str = "",
        raw_store: HealthRawStore | None = None,
        device_id: str = "",
    ) -> dict[str, Any]:
        # Preserve existing manual pitch calibration / HR / RPE on re-ingest unless incoming explicitly supplies them,
        # AND canonicalize overlapping multi-source recordings (>=50% overlap, e.g. FR935 FIT + Mi Band 11 GPX)
        # at ingest time using a total deterministic ordering so football.db never splits or ping-pongs rows.
        m = dict(m)
        geo = dict(m.get("geo") or {})
        m["geo"] = geo
        m_sid = str(m["session_id"])
        m_st = int(m["start_ts_ms"])
        m_en = int(m["end_ts_ms"])

        with self._connect() as conn:
            existing_row = conn.execute("SELECT * FROM matches WHERE session_id = ?", (m_sid,)).fetchone()
            cand_rows = conn.execute(
                """SELECT * FROM matches
                   WHERE session_id != ? AND start_ts_ms <= ? AND end_ts_ms >= ?""",
                (m_sid, m_en, m_st),
            ).fetchall()

        def _migrate_calibration(
            dst: dict[str, Any],
            src_geo: dict[str, Any],
            *,
            dst_raw_bytes: bytes | None = raw_bytes,
            dst_filename: str = filename,
        ) -> bool:
            dst_geo = dict(dst.get("geo") or {})
            if not (src_geo.get("calibrated") and not dst_geo.get("calibrated") and "center_lat" in dst_geo):
                return False
            prev_p_len = float(dst_geo.get("pitch_len_m") or 0.0) or None
            for gk in (
                "offset_east_m",
                "offset_north_m",
                "pitch_dx_m",
                "pitch_dy_m",
                "pitch_len_m",
                "pitch_wid_m",
                "pitch_rot_deg",
                "tile_source",
                "pitch_name",
            ):
                if gk in src_geo:
                    dst_geo[gk] = src_geo[gk]
            if "center_lat" in src_geo and "center_lon" in src_geo:
                new_c_lat = float(dst_geo["center_lat"])
                new_c_lon = float(dst_geo["center_lon"])
                old_c_lat = float(src_geo["center_lat"])
                old_c_lon = float(src_geo["center_lon"])
                m_lat_r = 111132.0
                m_lon_r = 111320.0 * math.cos(math.radians(new_c_lat))
                dst_geo["pitch_dx_m"] = round(float(dst_geo.get("pitch_dx_m") or 0.0) + (old_c_lon - new_c_lon) * m_lon_r, 2)
                dst_geo["pitch_dy_m"] = round(float(dst_geo.get("pitch_dy_m") or 0.0) + (old_c_lat - new_c_lat) * m_lat_r, 2)
            dst_geo["calibrated"] = True
            hm, cov_pct, cov_area = project_pitch_heatmap_and_coverage(
                dst_geo.get("track_xy") or [],
                pitch_dx_m=float(dst_geo.get("pitch_dx_m") or 0.0),
                pitch_dy_m=float(dst_geo.get("pitch_dy_m") or 0.0),
                pitch_len_m=float(dst_geo.get("pitch_len_m") or 62.0),
                pitch_wid_m=float(dst_geo.get("pitch_wid_m") or 42.0),
                pitch_rot_deg=float(dst_geo.get("pitch_rot_deg") or 0.0),
            )
            dst["heatmap"] = hm
            dst["coverage_pct"] = cov_pct
            dst["covered_area_m2"] = cov_area
            dst["geo"] = dst_geo
            recalced = _recompute_pitch_mode_for_match(
                dst,
                cov_pct=cov_pct,
                cov_area=cov_area,
                pitch_len_m=float(dst_geo.get("pitch_len_m") or 0.0),
                data_dir=self.db_path.parent,
                raw_bytes=dst_raw_bytes,
                filename=dst_filename,
                raw_store=raw_store,
                device_id=device_id,
                prev_pitch_len_m=prev_p_len,
            )
            dst.update(recalced)
            return True

        if existing_row is not None:
            ex_dict = self._match_row_to_dict(existing_row)
            ex_geo = dict(ex_dict.get("geo") or {})
            if ex_geo.get("source_path") and not geo.get("source_path"):
                geo["source_path"] = ex_geo["source_path"]
                m["geo"] = geo
            _migrate_calibration(m, ex_geo)
            geo = dict(m.get("geo") or {})
            if m.get("rpe") is None and ex_dict.get("rpe") is not None:
                m["rpe"] = ex_dict["rpe"]
            if _match_hr_rank(m) < _match_hr_rank(ex_dict):
                _transfer_hr_rescaled(m, ex_dict)

        # Canonicalize overlapping matches from different sources/hashes (e.g. FIT vs GPX, Batch1 vs Batch2 GPX)
        overlaps = [
            self._match_row_to_dict(r)
            for r in cand_rows
            if _matches_overlap_same_session(m_st, m_en, int(r["start_ts_ms"]), int(r["end_ts_ms"]))
        ]
        delete_ids: list[int] = []
        if overlaps:
            m_hr = _match_hr_rank(m)
            m_rank = _match_canonical_rank(m)
            m_sp = str((m.get("geo") or {}).get("source_path") or "").strip()

            def _ov_beats_incoming(ov: dict[str, Any]) -> bool:
                ov_sp = str((ov.get("geo") or {}).get("source_path") or "").strip()
                # If the SAME file on disk was overwritten in place (same source_path, new hash) with equal-or-better
                # source/HR rank, incoming represents the live file on disk and replaces the obsolete hash.
                if m_sp and ov_sp and m_sp == ov_sp:
                    ov_p = _match_source_priority(ov["session_id"], str(ov.get("source") or ""))
                    m_p = _match_source_priority(m_sid, str(m.get("source") or ""))
                    if ov_p > m_p:
                        return True
                    if ov_p == m_p and _match_hr_rank(ov) > m_hr:
                        return True
                    return False
                # Otherwise use total deterministic ordering to prevent equal-rank inbox ping-pong!
                return _match_canonical_rank(ov) >= m_rank

            dominant = [ov for ov in overlaps if _ov_beats_incoming(ov)]
            if dominant:
                winner = max(dominant, key=_match_canonical_rank)
                changed = False
                if winner.get("rpe") is None and m.get("rpe") is not None:
                    winner["rpe"] = m["rpe"]
                    changed = True
                if _migrate_calibration(winner, dict(m.get("geo") or {}), dst_raw_bytes=None, dst_filename=""):
                    changed = True
                if m_hr > _match_hr_rank(winner):
                    _transfer_hr_rescaled(winner, m, merged_from_sid=m_sid)
                    changed = True
                prune_existing_id = int(existing_row["id"]) if existing_row is not None else None
                if changed or prune_existing_id is not None:
                    with self._connect() as conn:
                        if prune_existing_id is not None and prune_existing_id != int(winner["id"]):
                            conn.execute("DELETE FROM matches WHERE id = ?", (prune_existing_id,))
                        if changed:
                            conn.execute(
                                """UPDATE matches SET
                                       heatmap_json = ?, coverage_pct = ?, covered_area_m2 = ?, geo_json = ?,
                                       hsr_m = ?, sprints = ?, accels = ?, decels = ?, drop_pct = ?,
                                       half_json = ?, mech_load = ?, burst = ?, stamina = ?,
                                       peak_accel_mps2 = ?, launch_accel_mps2 = ?,
                                       avg_hr = ?, max_hr = ?, hr_zones_json = ?,
                                       cardio_load = ?, total_load = ?, load_method = ?,
                                       burnout = ?, rpe = ?, metabolic_json = ?, summary = ?
                                   WHERE id = ?""",
                                (
                                    json.dumps(winner.get("heatmap") or []),
                                    winner.get("coverage_pct"),
                                    winner.get("covered_area_m2"),
                                    json.dumps(winner.get("geo") or {}, ensure_ascii=False),
                                    winner.get("hsr_m"),
                                    winner.get("sprints"),
                                    winner.get("accels"),
                                    winner.get("decels"),
                                    winner.get("drop_pct"),
                                    json.dumps(winner.get("half") or {}, ensure_ascii=False),
                                    float(winner.get("mech_load") or 0.0),
                                    winner.get("burst"),
                                    winner.get("stamina"),
                                    winner.get("peak_accel_mps2"),
                                    winner.get("launch_accel_mps2"),
                                    winner.get("avg_hr"),
                                    winner.get("max_hr"),
                                    json.dumps(winner.get("hr_zones") or {}, ensure_ascii=False),
                                    float(winner.get("cardio_load") or 0.0),
                                    float(winner.get("total_load") or 0.0),
                                    str(winner.get("load_method") or ""),
                                    int(winner.get("burnout") or 60),
                                    winner.get("rpe"),
                                    json.dumps(winner.get("metabolic") or {}, ensure_ascii=False),
                                    str(winner.get("summary") or ""),
                                    int(winner["id"]),
                                ),
                            )
                        up_row = conn.execute("SELECT * FROM matches WHERE id = ?", (int(winner["id"]),)).fetchone()
                    return self._match_row_to_dict(up_row)
                return winner

            # Incoming `m` beats or replaces all overlapping older rows: migrate RPE, calibration & superior HR
            overlaps.sort(key=_match_canonical_rank, reverse=True)
            for ov in overlaps:
                if m.get("rpe") is None and ov.get("rpe") is not None:
                    m["rpe"] = ov["rpe"]
                _migrate_calibration(m, dict(ov.get("geo") or {}))
                geo = dict(m.get("geo") or {})
                if _match_hr_rank(ov) > _match_hr_rank(m):
                    _transfer_hr_rescaled(m, ov, merged_from_sid=ov["session_id"])
                delete_ids.append(int(ov["id"]))

        # If GPX/FIT match has geo & is not yet manually calibrated, auto-apply saved nearby pitch preset (within 300m)
        geo = dict(m.get("geo") or {})
        if geo and "center_lat" in geo and not geo.get("calibrated"):
            preset = self.find_nearby_pitch_preset(float(geo["center_lat"]), float(geo["center_lon"]), max_dist_m=300.0)
            if preset:
                c_lat = float(geo["center_lat"])
                c_lon = float(geo["center_lon"])
                m_lat = 111132.0
                m_lon = 111320.0 * math.cos(math.radians(c_lat))
                pdx = round((float(preset["anchor_lon"]) - c_lon) * m_lon, 2)
                pdy = round((float(preset["anchor_lat"]) - c_lat) * m_lat, 2)
                prev_p_len_auto = float(geo.get("pitch_len_m") or 0.0) or None
                geo["offset_east_m"] = float(preset["offset_east_m"])
                geo["offset_north_m"] = float(preset["offset_north_m"])
                geo["pitch_dx_m"] = pdx
                geo["pitch_dy_m"] = pdy
                geo["pitch_len_m"] = float(preset["pitch_len_m"])
                geo["pitch_wid_m"] = float(preset["pitch_wid_m"])
                geo["pitch_rot_deg"] = float(preset["pitch_rot_deg"])
                geo["tile_source"] = str(preset["tile_source"] or "gaode")
                geo["calibrated"] = True
                geo["preset_applied"] = True
                if preset.get("name"):
                    geo["pitch_name"] = str(preset["name"])
                hm, cov_pct, cov_area = project_pitch_heatmap_and_coverage(
                    geo.get("track_xy") or [],
                    pitch_dx_m=pdx,
                    pitch_dy_m=pdy,
                    pitch_len_m=geo["pitch_len_m"],
                    pitch_wid_m=geo["pitch_wid_m"],
                    pitch_rot_deg=geo["pitch_rot_deg"],
                )
                m = dict(m)
                m["heatmap"] = hm
                m["coverage_pct"] = cov_pct
                m["covered_area_m2"] = cov_area
                m["geo"] = geo
                m = _recompute_pitch_mode_for_match(
                    m,
                    cov_pct=cov_pct,
                    cov_area=cov_area,
                    pitch_len_m=float(geo.get("pitch_len_m") or 0.0),
                    data_dir=self.db_path.parent,
                    raw_bytes=raw_bytes,
                    filename=filename,
                    raw_store=raw_store,
                    device_id=device_id,
                    prev_pitch_len_m=prev_p_len_auto,
                )

        with self._connect() as conn:
            for did in delete_ids:
                conn.execute("DELETE FROM matches WHERE id = ?", (did,))
            conn.execute(
                """INSERT INTO matches (
                       session_id, date_str, start_ts_ms, end_ts_ms, title, source,
                       active_min, stripped_idle_min, dist_km, hsr_m, sprints, drop_pct,
                       avg_hr, max_hr, accels, decels, max_spd_kmh,
                       burnout, burst, stamina, cardio_load, mech_load, total_load,
                       load_method, conf_level, conf_score, summary,
                       heatmap_json, hr_zones_json, half_json, degradations_json, rpe,
                       moving_min, peak_accel_mps2, launch_accel_mps2, coverage_pct, covered_area_m2, geo_json,
                       metabolic_json, created_at
                   ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
                   ON CONFLICT(session_id) DO UPDATE SET
                       title=excluded.title, source=excluded.source, active_min=excluded.active_min,
                       stripped_idle_min=excluded.stripped_idle_min, dist_km=excluded.dist_km,
                       hsr_m=excluded.hsr_m, sprints=excluded.sprints, drop_pct=excluded.drop_pct,
                       avg_hr=excluded.avg_hr, max_hr=excluded.max_hr, accels=excluded.accels,
                       decels=excluded.decels, max_spd_kmh=excluded.max_spd_kmh,
                       burnout=excluded.burnout, burst=excluded.burst, stamina=excluded.stamina,
                       cardio_load=excluded.cardio_load, mech_load=excluded.mech_load,
                       total_load=excluded.total_load, load_method=excluded.load_method,
                       conf_level=excluded.conf_level, conf_score=excluded.conf_score,
                       summary=excluded.summary, heatmap_json=excluded.heatmap_json,
                       hr_zones_json=excluded.hr_zones_json, half_json=excluded.half_json,
                       degradations_json=excluded.degradations_json, rpe=excluded.rpe,
                       moving_min=excluded.moving_min, peak_accel_mps2=excluded.peak_accel_mps2,
                       launch_accel_mps2=excluded.launch_accel_mps2, coverage_pct=excluded.coverage_pct,
                       covered_area_m2=excluded.covered_area_m2, geo_json=excluded.geo_json,
                       metabolic_json=excluded.metabolic_json""",
                (
                    m["session_id"],
                    m["date_str"],
                    int(m["start_ts_ms"]),
                    int(m["end_ts_ms"]),
                    m["title"],
                    m["source"],
                    float(m["active_min"]),
                    float(m.get("stripped_idle_min") or 0.0),
                    m.get("dist_km"),
                    m.get("hsr_m"),
                    m.get("sprints"),
                    m.get("drop_pct"),
                    m.get("avg_hr"),
                    m.get("max_hr"),
                    m.get("accels"),
                    m.get("decels"),
                    m.get("max_spd_kmh"),
                    int(m["burnout"]),
                    m.get("burst"),
                    m.get("stamina"),
                    float(m["cardio_load"]),
                    float(m.get("mech_load") or 0.0),
                    float(m["total_load"]),
                    m["load_method"],
                    m["conf_level"],
                    int(m["conf_score"]),
                    m["summary"],
                    json.dumps(m.get("heatmap") or []),
                    json.dumps(m.get("hr_zones") or {}, ensure_ascii=False),
                    json.dumps(m.get("half") or {}, ensure_ascii=False),
                    json.dumps(m.get("degradations") or [], ensure_ascii=False),
                    m.get("rpe"),
                    m.get("moving_min"),
                    m.get("peak_accel_mps2"),
                    m.get("launch_accel_mps2"),
                    m.get("coverage_pct"),
                    m.get("covered_area_m2"),
                    json.dumps(geo, ensure_ascii=False),
                    json.dumps(m.get("metabolic") or {}, ensure_ascii=False),
                    _utc_now(),
                ),
            )
            row = conn.execute("SELECT * FROM matches WHERE session_id = ?", (m["session_id"],)).fetchone()
        return self._match_row_to_dict(row)

    def list_matches(self, limit: int = 60) -> list[dict[str, Any]]:
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT * FROM matches ORDER BY start_ts_ms DESC LIMIT ?",
                (max(1, min(limit, 200)),),
            ).fetchall()
        return [self._match_row_to_dict(r) for r in rows]

    def backfill_pending_match_hr(
        self,
        raw_store: HealthRawStore,
        *,
        device_id: str,
        tz: ZoneInfo,
        min_ts_ms: int = 0,
        max_ts_ms: int = 0,
        hr_rest: float = 57.0,
        hr_max: float = 188.0,
    ) -> list[dict[str, Any]]:
        """Upgrade HR-less or 1-min-fallback matches (especially archived `raw_sports/*.fit`) once band HR arrives."""
        if not device_id:
            return []
        if min_ts_ms <= 0:
            min_ts_ms = max(0, int((datetime.now(timezone.utc) - timedelta(hours=48)).timestamp() * 1000))
        with self._lock:
            with self._connect() as conn:
                # Filter pending HR rows directly in SQL so >50 already-filled newer matches can never push out older pending matches
                hr_pending_clause = (
                    "(avg_hr IS NULL OR (COALESCE(metabolic_json, '') NOT LIKE '%\"1hz_track\"%' "
                    "AND COALESCE(metabolic_json, '') NOT LIKE '%\"1hz_band\"%'))"
                )
                if max_ts_ms > 0:
                    rows = conn.execute(
                        f"""SELECT * FROM matches
                            WHERE end_ts_ms >= ? AND start_ts_ms <= ? AND {hr_pending_clause}
                            ORDER BY start_ts_ms DESC LIMIT 200""",
                        (int(min_ts_ms), int(max_ts_ms)),
                    ).fetchall()
                else:
                    rows = conn.execute(
                        f"""SELECT * FROM matches
                            WHERE end_ts_ms >= ? AND {hr_pending_clause}
                            ORDER BY start_ts_ms DESC LIMIT 200""",
                        (int(min_ts_ms),),
                    ).fetchall()

            upgraded: list[dict[str, Any]] = []
            for row in rows:
                cur_sid = str(row["session_id"])
                # Re-verify row still exists (guards against earlier loop iteration consolidating legacy overlapping rows)
                cur = self.get_match_by_session_id(cur_sid)
                if cur is None:
                    continue
                cur_rank = _match_hr_rank(cur)
                if cur_rank >= 3:
                    continue
                geo = dict(cur.get("geo") or {})
                sp_rel = str(geo.get("source_path") or "").strip().replace("\\", "/")
                sp = _resolve_match_source_path(self.db_path.parent, sp_rel)
                if sp is not None:
                    try:
                        raw = sp.read_bytes()
                        is_fit = sp.suffix.lower() == ".fit" or (len(raw) >= 12 and raw[8:12] == b".FIT")
                        pitch_ov = float(geo["pitch_len_m"]) if geo.get("calibrated") and geo.get("pitch_len_m") else None
                        if is_fit:
                            re_rec = analyze_fit_bytes(
                                raw,
                                filename=sp.name,
                                title=str(cur.get("title") or ""),
                                tz=tz,
                                hr_rest=hr_rest,
                                hr_max=hr_max,
                                pitch_len_override_m=pitch_ov,
                                raw_store=raw_store,
                                device_id=device_id,
                            )
                        else:
                            re_rec = analyze_gpx_bytes(
                                raw,
                                filename=sp.name,
                                title=str(cur.get("title") or ""),
                                tz=tz,
                                hr_rest=hr_rest,
                                hr_max=hr_max,
                                pitch_len_override_m=pitch_ov,
                                raw_store=raw_store,
                                device_id=device_id,
                            )
                        if _match_hr_rank(re_rec) > cur_rank:
                            # For in-place overwritten `football_inbox/` files, keep the new content hash `session_id`
                            # so subsequent `scan_football_inbox` hits the exact hash instead of desyncing;
                            # for immutable `raw_sports/` archives, preserve the original `session_id`.
                            if not sp_rel.startswith("football_inbox/"):
                                re_rec["session_id"] = cur["session_id"]
                            re_geo = dict(re_rec.get("geo") or {})
                            re_geo["source_path"] = sp_rel
                            re_rec["geo"] = re_geo
                            upgraded.append(
                                self.upsert_match(
                                    re_rec,
                                    raw_bytes=raw,
                                    filename=sp.name,
                                    raw_store=raw_store,
                                    device_id=device_id,
                                )
                            )
                    except (OSError, sqlite3.Error, ValueError, KeyError, TypeError, ET.ParseError, struct.error) as exc:
                        logger.warning(
                            "Pending HR re-analysis skipped for %s (%s): %s", cur["session_id"], sp.name, exc
                        )
                    # Never fall through into raw unfiltered fallback when an archived track file exists
                    continue

                # Direct fallback ONLY when no archived raw track file exists on disk
                st_ms = int(cur["start_ts_ms"])
                en_ms = int(cur["end_ts_ms"])
                if st_ms <= 0 or en_ms <= st_ms:
                    continue
                try:
                    hr_pairs: list[tuple[float, float]] = []
                    new_res = ""
                    with raw_store.connect() as rconn:
                        s_rows = rconn.execute(
                            """SELECT ts_sec, CAST(ROUND(AVG(heart_rate)) AS INTEGER) AS heart_rate
                               FROM sport_workout_samples
                               WHERE device_id = ? AND ts_sec >= ? AND ts_sec <= ?
                                 AND heart_rate BETWEEN 40 AND 220
                                 AND source != 'garmin_935_fit'
                               GROUP BY ts_sec
                               ORDER BY ts_sec ASC""",
                            (device_id, st_ms // 1000 - 60, en_ms // 1000 + 60),
                        ).fetchall()
                        dur_for_gate = max(1.0, float(cur.get("active_min") or ((en_ms - st_ms) / 60000.0)))
                        if len(s_rows) >= max(10, int(dur_for_gate * 15)):
                            for idx_s, sr in enumerate(s_rows):
                                dt_s = 1.0
                                if idx_s > 0:
                                    gap = int(sr["ts_sec"]) - int(s_rows[idx_s - 1]["ts_sec"])
                                    dt_s = float(min(5, max(1, gap)))
                                hr_pairs.append((float(sr["heart_rate"]), dt_s))
                            new_res = "1hz_band"
                        elif cur_rank == 0:
                            m_rows = rconn.execute(
                                """SELECT ts_ms, heart_rate FROM activity_minutes
                                   WHERE device_id = ? AND ts_ms >= ? AND ts_ms <= ?
                                     AND heart_rate BETWEEN 40 AND 220
                                   ORDER BY ts_ms ASC""",
                                (device_id, st_ms - 60_000, en_ms + 60_000),
                            ).fetchall()
                            if len(m_rows) >= max(3, int(dur_for_gate * 0.35)):
                                hr_pairs = [(float(mr["heart_rate"]), 60.0) for mr in m_rows]
                                new_res = "1min_band"
                    if hr_pairs and new_res:
                        hr_zones = _calc_hr_zones(hr_pairs, hr_max=hr_max)
                        tot_dt = sum(dt for _, dt in hr_pairs)
                        avg_hr = int(round(sum(h * dt for h, dt in hr_pairs) / max(1.0, tot_dt)))
                        max_hr = int(round(max(h for h, _ in hr_pairs)))
                        active_min = float(cur.get("active_min") or 0.0)
                        if active_min <= 0.0:
                            hr_zones = {k: 0.0 for k in hr_zones}
                            cardio = 0.0
                        else:
                            zones_sum = sum(float(v) for v in hr_zones.values())
                            cap_min = math.floor(active_min * 10.0 + 1e-9) / 10.0
                            if zones_sum > cap_min:
                                z_sc = cap_min / zones_sum if zones_sum > 0.0 else 0.0
                                hr_zones = {k: round(float(v) * z_sc, 1) for k, v in hr_zones.items()}
                                # Iteratively trim 0.1 rounding overshoot so sum(hr_zones) <= active_min strictly
                                for _ in range(len(hr_zones) + 2):
                                    overshoot = round(sum(hr_zones.values()) - cap_min, 1)
                                    if overshoot <= 0.0 or not hr_zones:
                                        break
                                    max_zk = max(hr_zones, key=lambda k: hr_zones[k])
                                    if hr_zones[max_zk] <= 0.0:
                                        break
                                    dec = min(hr_zones[max_zk], overshoot)
                                    hr_zones[max_zk] = round(max(0.0, hr_zones[max_zk] - dec), 1)
                            cardio = round(_bannister_trimp(active_min, float(avg_hr), hr_rest=hr_rest, hr_max=hr_max), 1)
                        mech_v = float(cur.get("mech_load") or 0.0)
                        is_gpsless = cur.get("dist_km") is None and mech_v == 0.0
                        tot_v = round(cardio, 1) if is_gpsless else round(0.55 * cardio + 0.45 * mech_v, 1)
                        met = dict(cur.get("metabolic") or {})
                        met["hr_resolution"] = new_res
                        met["hr_fused_from"] = "miband11"
                        high_hr_min = float(hr_zones.get("Z4 阈值", 0.0)) + float(hr_zones.get("Z5 极限", 0.0))
                        if is_gpsless:
                            rpe_v = int(cur.get("rpe") or 7)
                            burnout = int(max(45, min(98, round(46 + min(26, cardio * 0.16) + rpe_v * 2.5 + min(10, high_hr_min * 0.3)))))
                        else:
                            dist_v = float(cur.get("dist_km") or 0.0)
                            hsr_v = int(cur.get("hsr_m") or 0)
                            hmpd_v = int(met.get("hmpd_m") or 0)
                            burnout = int(max(42, min(99, round(54 + 18 * (dist_v / 6.5) + 12 * (max(hsr_v, hmpd_v) / 700.0) + min(12, high_hr_min * 0.35)))))
                        with self._connect() as conn:
                            conn.execute(
                                """UPDATE matches SET
                                       avg_hr = ?, max_hr = ?, hr_zones_json = ?,
                                       cardio_load = ?, total_load = ?, load_method = ?,
                                       burnout = ?, metabolic_json = ?
                                   WHERE id = ?""",
                                (
                                    avg_hr,
                                    max_hr,
                                    json.dumps(hr_zones, ensure_ascii=False),
                                    cardio,
                                    tot_v,
                                    "Bannister TRIMP",
                                    burnout,
                                    json.dumps(met, ensure_ascii=False),
                                    int(cur["id"]),
                                ),
                            )
                            up_r = conn.execute("SELECT * FROM matches WHERE id = ?", (int(cur["id"]),)).fetchone()
                        if up_r is not None:
                            upgraded.append(self._match_row_to_dict(up_r))
                except (sqlite3.Error, OSError, ValueError, KeyError, TypeError) as exc:
                    logger.warning("Direct band HR backfill skipped for %s: %s", cur["session_id"], exc)
            return upgraded

    def delete_match(self, match_id: int) -> bool:
        with self._lock:
            with self._connect() as conn:
                cur = conn.execute("DELETE FROM matches WHERE id = ?", (int(match_id),))
                return cur.rowcount > 0

    def _match_row_to_dict(self, r: sqlite3.Row) -> dict[str, Any]:
        return {
            "id": int(r["id"]),
            "session_id": str(r["session_id"]),
            "date": str(r["date_str"]),
            "start_ts_ms": int(r["start_ts_ms"]),
            "end_ts_ms": int(r["end_ts_ms"]),
            "title": str(r["title"]),
            "source": str(r["source"]),
            "active_min": float(r["active_min"]),
            "stripped_idle_min": float(r["stripped_idle_min"]),
            "dist_km": r["dist_km"],
            "hsr_m": r["hsr_m"],
            "sprints": r["sprints"],
            "drop_pct": r["drop_pct"],
            "avg_hr": r["avg_hr"],
            "max_hr": r["max_hr"],
            "accels": r["accels"],
            "decels": r["decels"],
            "max_spd_kmh": r["max_spd_kmh"],
            "burnout": int(r["burnout"]),
            "burst": r["burst"],
            "stamina": r["stamina"],
            "cardio_load": float(r["cardio_load"]),
            "mech_load": float(r["mech_load"]),
            "total_load": float(r["total_load"]),
            "load_method": str(r["load_method"]),
            "conf_level": str(r["conf_level"]),
            "conf_score": int(r["conf_score"]),
            "summary": str(r["summary"]),
            "heatmap": json.loads(r["heatmap_json"] or "[]"),
            "hr_zones": json.loads(r["hr_zones_json"] or "{}"),
            "half": json.loads(r["half_json"] or "{}"),
            "degradations": json.loads(r["degradations_json"] or "[]"),
            "rpe": r["rpe"],
            "moving_min": r["moving_min"],
            "peak_accel_mps2": r["peak_accel_mps2"],
            "launch_accel_mps2": r["launch_accel_mps2"],
            "coverage_pct": r["coverage_pct"],
            "covered_area_m2": r["covered_area_m2"],
            "geo": json.loads(r["geo_json"] or "{}") if "geo_json" in r.keys() else {},
            "metabolic": json.loads(r["metabolic_json"] or "{}") if "metabolic_json" in r.keys() else {},
        }


# ---------------- Analytics Helpers ----------------

def _calc_hr_zones(hr_dt_pairs: list[tuple[float, float]], hr_max: float = 188.0) -> dict[str, float]:
    zones = {"Z1 热身": 0.0, "Z2 有氧": 0.0, "Z3 节奏": 0.0, "Z4 阈值": 0.0, "Z5 极限": 0.0}
    for hr, dt_sec in hr_dt_pairs:
        pct = hr / hr_max
        if pct < 0.60:
            zones["Z1 热身"] += dt_sec / 60.0
        elif pct < 0.70:
            zones["Z2 有氧"] += dt_sec / 60.0
        elif pct < 0.80:
            zones["Z3 节奏"] += dt_sec / 60.0
        elif pct < 0.90:
            zones["Z4 阈值"] += dt_sec / 60.0
        else:
            zones["Z5 极限"] += dt_sec / 60.0
    return {k: round(v, 1) for k, v in zones.items()}


def _edwards_load(zones: dict[str, float]) -> float:
    return (
        zones.get("Z1 热身", 0) * 1.0
        + zones.get("Z2 有氧", 0) * 2.0
        + zones.get("Z3 节奏", 0) * 3.0
        + zones.get("Z4 阈值", 0) * 4.0
        + zones.get("Z5 极限", 0) * 5.0
    ) * 0.65


def _bannister_trimp(active_min: float, avg_hr: float, hr_rest: float = 57.0, hr_max: float = 188.0) -> float:
    hrr = max(0.0, min(1.0, (avg_hr - hr_rest) / max(30.0, hr_max - hr_rest)))
    return active_min * hrr * 0.64 * math.exp(1.92 * hrr)


def _metabolic_power_wkg(speed_mps: float, accel_mps2: float, *, kt_grass: float = 1.29) -> float:
    """di Prampero (2005) / Osgnach (2010) instantaneous metabolic power on grass (W/kg)."""
    if speed_mps <= 0.0:
        return 0.0
    a = max(-4.5, min(4.5, float(accel_mps2)))
    es = a / 9.81
    em = math.sqrt(es * es + 1.0)
    ec = (
        155.4 * (es ** 5)
        - 30.4 * (es ** 4)
        - 43.3 * (es ** 3)
        + 46.3 * (es ** 2)
        + 19.5 * es
        + 3.6
    ) * em * kt_grass
    return min(65.0, max(0.0, max(0.5, ec) * float(speed_mps)))


def _fuse_band_hr_into_points(
    raw_pts: list[tuple[datetime, float, float, float | None, float | None, float | None]],
    raw_store: HealthRawStore | None,
    device_id: str,
    *,
    max_gap_sec: float = 45.0,
    hr_resolution_out: dict[str, str] | None = None,
) -> tuple[list[tuple[datetime, float, float, float | None, float | None, float | None]], bool]:
    """Fuse Mi Band 11 1 Hz workout HR (or 1-min activity HR) into GPX/FIT points lacking heart rate."""
    if not raw_pts or raw_store is None or not device_id:
        return raw_pts, False
    hr_present = sum(1 for p in raw_pts if p[3] is not None)
    if hr_present >= max(5, len(raw_pts) // 5):
        return raw_pts, False
    ts_vals = [p[0].timestamp() for p in raw_pts]
    st_ms = int(min(ts_vals) * 1000) - 60_000
    en_ms = int(max(ts_vals) * 1000) + 60_000
    span_sec = max(1.0, max(ts_vals) - min(ts_vals))
    band_hr_pts: list[tuple[float, float]] = []
    # Scale 1 Hz density threshold by track duration (seconds), NOT trackpoint count, so both
    # 5-10 Hz pods (36k pts/hr) and sparse 0.2 Hz tracks (720 pts/hr) classify 1 Hz band HR accurately!
    min_dense = max(5, int(span_sec * 0.25))
    res_tag = ""
    try:
        with raw_store.connect() as conn:
            s_rows = conn.execute(
                """
                SELECT ts_sec, CAST(ROUND(AVG(heart_rate)) AS INTEGER) AS heart_rate
                FROM sport_workout_samples
                WHERE device_id = ? AND ts_sec >= ? AND ts_sec <= ?
                  AND heart_rate BETWEEN 40 AND 220
                  AND source != 'garmin_935_fit'
                GROUP BY ts_sec
                ORDER BY ts_sec ASC
                """,
                (device_id, st_ms // 1000, en_ms // 1000),
            ).fetchall()
            if len(s_rows) >= min_dense:
                band_hr_pts = [(float(r["ts_sec"]), float(r["heart_rate"])) for r in s_rows]
                res_tag = "1hz_band"
            else:
                m_rows = conn.execute(
                    """
                    SELECT ts_ms, heart_rate FROM activity_minutes
                    WHERE device_id = ? AND ts_ms >= ? AND ts_ms <= ?
                      AND heart_rate BETWEEN 40 AND 220
                    ORDER BY ts_ms ASC
                    """,
                    (device_id, st_ms, en_ms),
                ).fetchall()
                merged_hr: dict[float, float] = {float(r["ts_ms"]) / 1000.0: float(r["heart_rate"]) for r in m_rows}
                for r in s_rows:
                    merged_hr[float(r["ts_sec"])] = float(r["heart_rate"])
                band_hr_pts = sorted(merged_hr.items())
                if band_hr_pts:
                    res_tag = "1min_band"
    except (sqlite3.Error, OSError, ValueError, TypeError) as exc:
        logger.warning("Failed to query Mi Band HR for GPX/FIT fusion: %s", exc)
        band_hr_pts = []
    if not band_hr_pts:
        return raw_pts, False
    band_ts = [t for t, _ in band_hr_pts]
    nb = len(band_ts)
    fused_pts: list[tuple[datetime, float, float, float | None, float | None, float | None]] = []
    matched = 0
    for p in raw_pts:
        if p[3] is not None:
            fused_pts.append(p)
            continue
        t_s = p[0].timestamp()
        pos = bisect_left(band_ts, t_s)
        best_idx = -1
        best_diff = max_gap_sec + 1.0
        for cand in (pos - 1, pos):
            if 0 <= cand < nb:
                diff = abs(band_ts[cand] - t_s)
                if diff < best_diff:
                    best_diff = diff
                    best_idx = cand
        if best_idx >= 0 and best_diff <= max_gap_sec:
            fused_pts.append((p[0], p[1], p[2], band_hr_pts[best_idx][1], p[4], p[5]))
            matched += 1
        else:
            fused_pts.append(p)
    if matched < max(3, len(raw_pts) // 10):
        return raw_pts, False
    if hr_resolution_out is not None and res_tag:
        hr_resolution_out["hr_resolution"] = res_tag
    return fused_pts, True


def analyze_gpx_bytes(
    raw_bytes: bytes,
    *,
    filename: str = "match.gpx",
    title: str = "",
    tz: ZoneInfo = _DEFAULT_TZ,
    hr_rest: float = 57.0,
    hr_max: float = 188.0,
    body_mass_kg: float = 75.0,
    pitch_len_override_m: float | None = None,
    raw_store: HealthRawStore | None = None,
    device_id: str = "",
) -> dict[str, Any]:
    """Parse real GPX track, filter GPS/HR noise, compute di Prampero metabolic power & small-sided metrics."""
    root = ET.fromstring(raw_bytes)
    raw_pts: list[tuple[datetime, float, float, float | None, float | None, float | None]] = []
    for trkpt in root.iter():
        if not trkpt.tag.endswith("trkpt"):
            continue
        lat = float(trkpt.attrib["lat"])
        lon = float(trkpt.attrib["lon"])
        dt_val: datetime | None = None
        hr_val: float | None = None
        spd_val: float | None = None
        hacc_val: float | None = None
        for ch in trkpt.iter():
            tag = ch.tag.split("}")[-1].lower()
            if tag == "time" and ch.text:
                dt_val = datetime.fromisoformat(ch.text.strip().replace("Z", "+00:00"))
            elif tag == "hr" and ch.text:
                try:
                    hr_val = float(ch.text.strip())
                except ValueError:
                    pass
            elif tag == "speed" and ch.text:
                try:
                    sv = float(ch.text.strip())
                    if math.isfinite(sv) and 0.0 <= sv <= MAX_HUMAN_SPEED_MPS:
                        spd_val = sv
                except ValueError:
                    pass
            elif tag == "hacc" and ch.text:
                try:
                    hv = float(ch.text.strip())
                    if math.isfinite(hv) and hv > 0.0:
                        hacc_val = hv
                except ValueError:
                    pass
        if dt_val is not None:
            raw_pts.append((dt_val, lat, lon, hr_val, spd_val, hacc_val))

    if len(raw_pts) < 10:
        raise ValueError("GPX 轨迹点太少（少于 10 个有效点）")

    hr_res_box: dict[str, str] = {}
    raw_pts, fused_band_hr = _fuse_band_hr_into_points(raw_pts, raw_store, device_id, hr_resolution_out=hr_res_box)
    extra_meta = (
        {"hr_fused_from": "miband11", "hr_resolution": hr_res_box.get("hr_resolution") or "1min_band"}
        if fused_band_hr
        else None
    )

    return analyze_track_points(
        raw_pts,
        raw_bytes=raw_bytes,
        filename=filename,
        title=title,
        source="gpx_fused_miband" if fused_band_hr else "gpx_upload",
        sid_prefix="gpx_",
        tz=tz,
        hr_rest=hr_rest,
        hr_max=hr_max,
        body_mass_kg=body_mass_kg,
        pitch_len_override_m=pitch_len_override_m,
        extra_metabolic=extra_meta,
    )


def analyze_fit_bytes(
    raw_bytes: bytes,
    *,
    filename: str = "match.fit",
    title: str = "",
    tz: ZoneInfo = _DEFAULT_TZ,
    hr_rest: float = 57.0,
    hr_max: float = 188.0,
    body_mass_kg: float = 75.0,
    pitch_len_override_m: float | None = None,
    raw_store: HealthRawStore | None = None,
    device_id: str = "",
) -> dict[str, Any]:
    """Parse Garmin `.FIT` track (with optional 25 Hz SensorLogger IMU & Mi Band 11 HR fallback)."""
    from .garmin_fit import parse_fit_bytes
    from .imu_denoiser import clean_arm_swing_imu

    parsed = parse_fit_bytes(raw_bytes)
    raw_pts = parsed.to_track_points()
    if len(raw_pts) < 10:
        raise ValueError("FIT 轨迹点太少（少于 10 个有效 GPS 点）")

    # If Garmin FIT lacks HR (e.g. optical sensor disabled or off-wrist), fill from Mi Band 11 health_raw.db
    hr_res_box: dict[str, str] = {}
    raw_pts, fused_band_hr = _fuse_band_hr_into_points(
        raw_pts, raw_store, device_id, max_gap_sec=90.0, hr_resolution_out=hr_res_box
    )

    extra_meta: dict[str, Any] = {
        "fitSport": parsed.sport,
        "fitCrcValid": parsed.crc_valid,
        "hrFusedFromMiBand11": fused_band_hr,
    }
    if fused_band_hr:
        extra_meta["hr_resolution"] = hr_res_box.get("hr_resolution") or "1min_band"
    if len(parsed.accel_samples) >= 50:
        ax = [s.ax_mps2 for s in parsed.accel_samples]
        ay = [s.ay_mps2 for s in parsed.accel_samples]
        az = [s.az_mps2 for s in parsed.accel_samples]
        dur = parsed.accel_samples[-1].ts_utc - parsed.accel_samples[0].ts_utc
        fs = round((len(parsed.accel_samples) - 1) / dur, 2) if dur > 0.2 else 25.0
        has_g = all(s.gx_rads is not None for s in parsed.accel_samples)
        gx = [float(s.gx_rads or 0.0) for s in parsed.accel_samples] if has_g else None
        gy = [float(s.gy_rads or 0.0) for s in parsed.accel_samples] if has_g else None
        gz = [float(s.gz_rads or 0.0) for s in parsed.accel_samples] if has_g else None
        imu_res = clean_arm_swing_imu(ax, ay, az, fs, gx=gx, gy=gy, gz=gz)
        extra_meta["imu_25hz"] = imu_res.summary()

    return analyze_track_points(
        raw_pts,
        raw_bytes=raw_bytes,
        filename=filename,
        title=title,
        source="garmin_fit_fused_miband" if fused_band_hr else "garmin_fit_upload",
        sid_prefix="fit_",
        tz=tz,
        hr_rest=hr_rest,
        hr_max=hr_max,
        body_mass_kg=body_mass_kg,
        pitch_len_override_m=pitch_len_override_m,
        extra_metabolic=extra_meta,
    )


def analyze_track_points(
    raw_pts: list[tuple[datetime, float, float, float | None, float | None, float | None]],
    *,
    raw_bytes: bytes,
    filename: str = "match.gpx",
    title: str = "",
    source: str = "gpx_upload",
    sid_prefix: str = "gpx_",
    tz: ZoneInfo = _DEFAULT_TZ,
    hr_rest: float = 57.0,
    hr_max: float = 188.0,
    body_mass_kg: float = 75.0,
    pitch_len_override_m: float | None = None,
    extra_metabolic: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Format-agnostic football trajectory & sports-science analyzer (supports GPX, FIT, and 5-10 Hz pods)."""
    if len(raw_pts) < 10:
        raise ValueError("轨迹点太少（少于 10 个有效点）")

    raw_pts = list(raw_pts)
    raw_pts.sort(key=lambda p: p[0])

    pos_dts = [
        (raw_pts[i][0] - raw_pts[i - 1][0]).total_seconds()
        for i in range(1, len(raw_pts))
        if (raw_pts[i][0] - raw_pts[i - 1][0]).total_seconds() > 0.0
    ]
    med_dt = statistics.median(pos_dts) if pos_dts else 1.0
    dedup_min_dt = 0.25 if med_dt >= 0.8 else 0.02

    def _pick_valid_f(a: float | None, b: float | None) -> float | None:
        if a is not None and math.isfinite(a):
            return a
        if b is not None and math.isfinite(b):
            return b
        return a if a is not None else b

    # Deduplicate same-second timestamp collisions cleanly BEFORE dropping hAcc > 25m fixes:
    # Watch6,18 samples at ~0.995s and floors to integer seconds, producing occasional dt=0.0s pairs
    # separated by 1 full second of physical motion (>=0.35m). When both points have valid accuracy
    # (hAcc <= 25m), keep the chronologically LATER coordinate so the NEXT interval stays 1.0s, and
    # record `extra_dt` (+med_dt) on idx > 0 so the preceding 2-second displacement divides by 2.0s!
    # If one point in a duplicate pair has poor accuracy (>25m), always prefer the good-accuracy fix.
    dedup_pts: list[tuple[datetime, float, float, float | None, float | None, float | None]] = []
    dedup_extra_dt: list[float] = []
    dup_ts_dropped = 0
    for item in raw_pts:
        if dedup_pts and (item[0] - dedup_pts[-1][0]).total_seconds() < dedup_min_dt:
            dup_ts_dropped += 1
            prev = dedup_pts[-1]
            prev_acc, cur_acc = prev[5], item[5]
            prev_bad_acc = prev_acc is not None and prev_acc > 25.0
            cur_bad_acc = cur_acc is not None and cur_acc > 25.0
            dup_sep_m = _haversine_m(prev[1], prev[2], item[1], item[2])
            if (
                len(dedup_pts) > 1
                and not prev_bad_acc
                and not cur_bad_acc
                and med_dt >= 0.8
                and dup_sep_m >= 0.35
            ):
                dedup_extra_dt[-1] += med_dt
            if prev_bad_acc != cur_bad_acc:
                use_cur_pos = prev_bad_acc
            else:
                use_cur_pos = (dup_sep_m >= 0.35) or (cur_acc is not None and (prev_acc is None or cur_acc < prev_acc))
            kept_acc = cur_acc if use_cur_pos else prev_acc
            dedup_pts[-1] = (
                prev[0],
                item[1] if use_cur_pos else prev[1],
                item[2] if use_cur_pos else prev[2],
                _pick_valid_f(item[3], prev[3]) if use_cur_pos else _pick_valid_f(prev[3], item[3]),
                _pick_valid_f(item[4], prev[4]) if use_cur_pos else _pick_valid_f(prev[4], item[4]),
                kept_acc,
            )
        else:
            dedup_pts.append(item)
            dedup_extra_dt.append(0.0)

    # Filter remaining poor-accuracy (>25m) outliers AFTER dedup (preserving fallback if <10 remain)
    good_indices = [i for i, p in enumerate(dedup_pts) if p[5] is None or p[5] <= 25.0]
    acc_dropped = (len(dedup_pts) - len(good_indices)) if len(good_indices) >= 10 else 0
    if acc_dropped:
        pts: list[tuple[datetime, float, float, float | None, float | None, float | None]] = []
        extra_dt_by_idx: dict[int, float] = {}
        carry_ex = 0.0
        for i, p in enumerate(dedup_pts):
            if p[5] is not None and p[5] > 25.0:
                carry_ex += dedup_extra_dt[i]
                continue
            cur_ex = dedup_extra_dt[i] + (carry_ex if pts else 0.0)
            carry_ex = 0.0
            if cur_ex > 0.0 and pts:
                extra_dt_by_idx[len(pts)] = cur_ex
            pts.append(p)
    else:
        pts = dedup_pts
        extra_dt_by_idx = {i: ex for i, ex in enumerate(dedup_extra_dt) if ex > 0.0 and i > 0}

    if len(pts) < 10:
        raise ValueError("GPX 去重后有效轨迹点太少（少于 10 个）")

    # QC + velocity calculation (cross-check Doppler <speed> against positional displacement)
    cleaned: list[tuple[float, float | None, float | None, float, float | None, float]] = []
    gps_dropped = 0
    hr_dropped = 0
    hr_total = 0
    doppler_used = 0
    t0 = pts[0][0]
    last_gps: tuple[float, float, float] | None = None
    last_hr: tuple[float, float] | None = None
    pending_ex_dt = 0.0

    for idx_p, (dt_v, lat, lon, hr, dop_spd, _hacc) in enumerate(pts):
        el = (dt_v - t0).total_seconds()
        own_ex_dt = extra_dt_by_idx.get(idx_p, 0.0)
        spd = 0.0
        g_lat: float | None = lat
        g_lon: float | None = lon
        stored_ex_dt = 0.0
        if last_gps is not None:
            clock_gap = el - last_gps[0]
            eff_ex_dt = own_ex_dt if clock_gap > 5.0 else (own_ex_dt + pending_ex_dt)
            dt_s = clock_gap + eff_ex_dt
            dist = _haversine_m(last_gps[1], last_gps[2], lat, lon)
            pos_spd = dist / max(0.05, dt_s)
            if pos_spd > MAX_HUMAN_SPEED_MPS:
                gps_dropped += 1
                g_lat, g_lon, spd = None, None, 0.0
                # Carry extra_dt forward to the next valid GPS fix so dropped spikes never drop elapsed time
                pending_ex_dt = eff_ex_dt if clock_gap <= 5.0 else 0.0
                stored_ex_dt = 0.0
            else:
                if dop_spd is not None:
                    # Cross-check Doppler against positional speed; after >3s pause gaps reset velocity to 0
                    # so an un-corroborated single-sample post-gap Doppler glitch cannot fabricate max_spd.
                    if clock_gap > 3.0:
                        spd = 0.0
                    elif dop_spd > max(pos_spd * 1.8 + 2.0, 4.5):
                        spd = pos_spd
                    else:
                        spd = dop_spd
                        doppler_used += 1
                else:
                    spd = 0.0 if clock_gap > 5.0 else pos_spd
                last_gps = (el, lat, lon)
                pending_ex_dt = 0.0
                stored_ex_dt = eff_ex_dt
        else:
            # First trackpoint (i=0) has no positional cross-check yet -> leave spd=0.0
            last_gps = (el, lat, lon)
            pending_ex_dt = 0.0
            stored_ex_dt = 0.0

        c_hr = hr
        if hr is not None:
            hr_total += 1
            bad_hr = (not math.isfinite(hr)) or hr < 42.0 or hr > 210.0
            if not bad_hr and last_hr is not None:
                dt_s_hr = max(0.5, el - last_hr[0])
                if abs(hr - last_hr[1]) / dt_s_hr > 35.0:
                    bad_hr = True
            if bad_hr:
                hr_dropped += 1
                c_hr = None
            else:
                last_hr = (el, hr)
        cleaned.append((el, g_lat, g_lon, spd, c_hr, stored_ex_dt))

    # Active play mask (time-scaled ~±15s rolling window, supporting both 1 Hz and 5-10 Hz tracks)
    n = len(cleaned)
    half_win = max(15, min(150, int(round(15.0 / max(0.1, med_dt)))))
    prefix = [0.0] * (n + 1)
    for i, item in enumerate(cleaned):
        prefix[i + 1] = prefix[i] + item[3]
    active_mask = [False] * n
    for i in range(n):
        lo, hi = max(0, i - half_win), min(n, i + half_win + 1)
        avg_sp = (prefix[hi] - prefix[lo]) / max(1, hi - lo)
        hr_v = cleaned[i][4] or 0.0
        if avg_sp >= 0.75 or (avg_sp >= 0.45 and hr_v >= 122.0):
            active_mask[i] = True

    active_idx = [i for i, a in enumerate(active_mask) if a]
    if not active_idx:
        active_mask = [True] * n
        active_idx = list(range(n))
    mid_split = active_idx[len(active_idx) // 2]

    # Local ENU projection + PCA pitch estimation FIRST so small-sided (<52m) thresholds adapt cleanly
    valid_geo = [(x[1], x[2]) for i, x in enumerate(cleaned) if active_mask[i] and x[1] is not None and x[2] is not None]
    if not valid_geo:
        valid_geo = [(x[1], x[2]) for x in cleaned if x[1] is not None and x[2] is not None]
    lats = sorted(p[0] for p in valid_geo)
    lons = sorted(p[1] for p in valid_geo)
    c_lat, c_lon = lats[len(lats) // 2], lons[len(lons) // 2]
    m_lat = 111132.0
    m_lon = 111320.0 * math.cos(math.radians(c_lat))
    in_cn = is_in_china(c_lat, c_lon)
    gcj_lat, gcj_lon = wgs84_to_gcj02(c_lat, c_lon)

    pre_active_xy = [
        ((x[2] - c_lon) * m_lon, (x[1] - c_lat) * m_lat)
        for i, x in enumerate(cleaned)
        if active_mask[i] and x[1] is not None and x[2] is not None
    ]
    pitch_dx_m, pitch_dy_m, pitch_len_m, pitch_wid_m, pitch_rot_deg = _estimate_pitch_geometry(pre_active_xy)
    eff_pitch_len = float(pitch_len_override_m) if pitch_len_override_m is not None else pitch_len_m
    is_small_sided = eff_pitch_len < SMALL_SIDED_PITCH_MAX_LEN_M
    hsr_thresh = SMALL_SIDED_HSR_SPEED_MPS if is_small_sided else HSR_SPEED_MPS
    sprint_thresh = SMALL_SIDED_SPRINT_SPEED_MPS if is_small_sided else SPRINT_SPEED_MPS
    accel_thresh = SMALL_SIDED_ACCEL_MPS2 if is_small_sided else 2.0
    sprint_min_dur = 0.8 if is_small_sided else 1.0

    # Velocity smoothing ONLY across valid non-dropped GPS samples (never blend spd=0.0 from dropped spikes!)
    use_doppler = doppler_used >= max(5, int(n * 0.5))
    w_side = 0.15 if use_doppler else 0.25
    w_mid = 1.0 - 2.0 * w_side
    raw_spds = [x[3] for x in cleaned]
    smooth_spds: list[float] = [0.0] * n
    for i in range(n):
        if cleaned[i][1] is None:
            smooth_spds[i] = 0.0
            continue
        if (
            0 < i < n - 1
            and cleaned[i - 1][1] is not None
            and cleaned[i + 1][1] is not None
            and (cleaned[i][0] - cleaned[i - 1][0]) <= 3.0
            and (cleaned[i + 1][0] - cleaned[i][0]) <= 3.0
        ):
            smooth_spds[i] = w_side * raw_spds[i - 1] + w_mid * raw_spds[i] + w_side * raw_spds[i + 1]
        else:
            smooth_spds[i] = raw_spds[i]

    total_dist_m = 0.0
    hsr_m = 0.0
    h1_hsr = 0.0
    h2_hsr = 0.0
    h1_sp = 0
    h2_sp = 0
    accels = 0
    decels = 0
    max_spd = 0.0
    active_sec = 0.0
    moving_sec = 0.0
    pos_accels: list[float] = []
    launch_accels: list[float] = []
    hr_pairs: list[tuple[float, float]] = []
    in_sprint = False
    sp_dur = 0.0
    last_acc_t = -10.0
    last_dec_t = -10.0
    active_xy_spd: list[tuple[float, float, float]] = []
    total_energy_j_kg = 0.0
    hmpd_m = 0.0
    vhmpd_m = 0.0
    active_powers: list[tuple[float, float]] = []

    for i, (el, lat, lon, spd, hr, ex_dt) in enumerate(cleaned):
        if not active_mask[i]:
            in_sprint = False
            sp_dur = 0.0
            continue
        clock_dt = (el - cleaned[i - 1][0]) if i > 0 else 1.0
        # On signal dropout / pause gaps (>5s), do NOT fabricate 5s of distance, sprints, or metabolic power
        is_gap = i > 0 and clock_dt > 5.0
        if is_gap:
            in_sprint = False
            sp_dur = 0.0
            dt_s = 0.0
        else:
            dt_s = max(0.05, min(6.5, clock_dt + ex_dt))

        if hr is not None and dt_s > 0.0:
            hr_pairs.append((hr, dt_s))
        if lat is None or lon is None:
            # Dropped GPS teleport point: never feed spd=0 into acceleration or metabolic power
            in_sprint = False
            sp_dur = 0.0
            continue

        sm_spd = smooth_spds[i]
        active_sec += dt_s
        if sm_spd >= MOVING_SPEED_MPS:
            moving_sec += dt_s
        d_m = spd * dt_s
        total_dist_m += d_m
        if not is_gap and i > 0 and sm_spd > max_spd:
            max_spd = sm_spd
        is_h1 = i <= mid_split
        if sm_spd >= hsr_thresh:
            hsr_m += d_m
            if is_h1:
                h1_hsr += d_m
            else:
                h2_hsr += d_m
        if sm_spd >= sprint_thresh and not is_gap:
            sp_dur += dt_s
            if not in_sprint and sp_dur >= sprint_min_dur:
                in_sprint = True
                if is_h1:
                    h1_sp += 1
                else:
                    h2_sp += 1
        else:
            in_sprint = False
            sp_dur = 0.0

        acc_for_power = 0.0
        v_for_power = sm_spd
        if i > 0 and not is_gap:
            # Find nearest prior valid sample with 0.4 <= dt <= 2.5s (1 sample back on 1 Hz; ~5 samples on 10 Hz!)
            prev_i: int | None = None
            for back in range(i - 1, max(-1, i - 35), -1):
                if not active_mask[back]:
                    break
                if back + 1 <= i and (cleaned[back + 1][0] - cleaned[back][0]) > 5.0:
                    break
                if cleaned[back][1] is None:
                    # Do not differentiate across a dropped GPS spike
                    break
                dt_win = (el - cleaned[back][0]) + sum(cleaned[k][5] for k in range(back + 1, i + 1))
                if dt_win > 3.5:
                    break
                if dt_win >= 0.4:
                    prev_i = back
                    break
            if prev_i is not None:
                dt_acc = (el - cleaned[prev_i][0]) + sum(cleaned[k][5] for k in range(prev_i + 1, i + 1))
                v_cur_a = raw_spds[i] if use_doppler else sm_spd
                v_prev_a = raw_spds[prev_i] if use_doppler else smooth_spds[prev_i]
                acc = (v_cur_a - v_prev_a) / dt_acc
                if abs(acc) <= MAX_HUMAN_ACCEL_MPS2:
                    acc_for_power = acc
                    # Phase-align interval average acceleration [prev_i, i] with interval midpoint speed
                    # so 1 Hz backward differentiation never inflates acceleration peak power (+17-27%)
                    # or underestimates deceleration braking power.
                    v_for_power = 0.5 * (smooth_spds[prev_i] + sm_spd)
                    if acc >= 0.6:
                        pos_accels.append(acc)
                        if v_prev_a <= 2.8 and acc >= 1.0:
                            launch_accels.append(acc)
                    if acc >= accel_thresh and el - last_acc_t >= 2.5:
                        accels += 1
                        last_acc_t = el
                    elif acc <= -accel_thresh and el - last_dec_t >= 2.5:
                        decels += 1
                        last_dec_t = el

        if dt_s > 0.0:
            p_wkg = _metabolic_power_wkg(v_for_power, acc_for_power)
            total_energy_j_kg += p_wkg * dt_s
            active_powers.append((el, p_wkg))
            if p_wkg >= 20.0:
                hmpd_m += d_m
            if p_wkg >= 35.0:
                vhmpd_m += d_m

        ex = (lon - c_lon) * m_lon
        ny = (lat - c_lat) * m_lat
        active_xy_spd.append((ex, ny, sm_spd))

    # Downsample ENU track to <= 500 points for instant browser satellite rendering & live recalibration
    max_pts = 500
    if len(active_xy_spd) > max_pts:
        step = len(active_xy_spd) / max_pts
        track_xy = [
            [
                round(active_xy_spd[int(k * step)][0], 2),
                round(active_xy_spd[int(k * step)][1], 2),
                round(active_xy_spd[int(k * step)][2], 2),
            ]
            for k in range(max_pts)
        ]
    else:
        track_xy = [[round(p[0], 2), round(p[1], 2), round(p[2], 2)] for p in active_xy_spd]

    heatmap, coverage_pct, covered_area_m2 = project_pitch_heatmap_and_coverage(
        track_xy,
        pitch_dx_m=pitch_dx_m,
        pitch_dy_m=pitch_dy_m,
        pitch_len_m=pitch_len_m,
        pitch_wid_m=pitch_wid_m,
        pitch_rot_deg=pitch_rot_deg,
    )

    pos_accels.sort()
    if len(pos_accels) >= 5:
        peak_accel_mps2 = round(pos_accels[max(0, int(len(pos_accels) * 0.98) - 1)], 2)
    elif pos_accels:
        peak_accel_mps2 = round(pos_accels[-1], 2)
    else:
        peak_accel_mps2 = 0.0

    launch_accels.sort(reverse=True)
    if launch_accels:
        top_n = launch_accels[: min(8, len(launch_accels))]
        launch_accel_mps2 = round(sum(top_n) / len(top_n), 2)
    else:
        launch_accel_mps2 = peak_accel_mps2

    avg_power_wkg = total_energy_j_kg / max(1.0, active_sec)
    contig_pair_powers = [
        0.5 * (active_powers[k][1] + active_powers[k - 1][1])
        for k in range(1, len(active_powers))
        if 0.0 < (active_powers[k][0] - active_powers[k - 1][0]) <= 2.5
    ]
    if contig_pair_powers:
        peak_power_wkg = max(contig_pair_powers)
    elif active_powers:
        peak_power_wkg = max(p for _, p in active_powers)
    else:
        peak_power_wkg = 0.0
    hmpd_int = int(round(hmpd_m))
    vhmpd_int = int(round(vhmpd_m))
    metabolic_obj = {
        "pitch_mode": "small_sided" if is_small_sided else "full_pitch",
        "hsr_thresh_kmh": round(hsr_thresh * 3.6, 1),
        "sprint_thresh_kmh": round(sprint_thresh * 3.6, 1),
        "accel_thresh_mps2": accel_thresh,
        "speed_source": "doppler_gpx" if use_doppler else "position_diff",
        "velocity_alignment": "midpoint",
        "sampling_rate_hz": round(1.0 / max(0.05, med_dt), 1),
        "avg_power_wkg": round(avg_power_wkg, 2),
        "peak_power_wkg": round(peak_power_wkg, 1),
        "hmpd_m": hmpd_int,
        "vhmpd_m": vhmpd_int,
        "total_energy_kj_kg": round(total_energy_j_kg / 1000.0, 2),
        "metabolic_kcal": round(total_energy_j_kg * float(body_mass_kg) / 4184.0, 1),
        "dup_ts_dropped": dup_ts_dropped,
        "acc_dropped": acc_dropped,
    }

    moving_min = round(moving_sec / 60.0, 1)
    geo_obj = {
        "center_lat": round(c_lat, 6),
        "center_lon": round(c_lon, 6),
        "gcj_lat": round(gcj_lat, 6),
        "gcj_lon": round(gcj_lon, 6),
        "in_china": in_cn,
        "offset_east_m": 0.0,
        "offset_north_m": 0.0,
        "pitch_dx_m": pitch_dx_m,
        "pitch_dy_m": pitch_dy_m,
        "pitch_len_m": pitch_len_m,
        "pitch_wid_m": pitch_wid_m,
        "pitch_rot_deg": pitch_rot_deg,
        "tile_source": "gaode" if in_cn else "esri",
        "calibrated": False,
        "track_xy": track_xy,
    }

    rec_min = round((pts[-1][0] - t0).total_seconds() / 60.0, 1)
    active_min = round(active_sec / 60.0, 1)
    stripped_min = round(max(0.0, rec_min - active_min), 1)
    dist_km = round(total_dist_m / 1000.0, 2)
    hsr_int = int(round(hsr_m))
    sprint_cnt = h1_sp + h2_sp
    h1_hi = h1_hsr + h1_sp * 25.0
    h2_hi = h2_hsr + h2_sp * 25.0
    drop_pct = round(max(0.0, 100.0 * (h1_hi - h2_hi) / max(1.0, h1_hi)), 1) if h1_hi > 0 else 0.0

    hr_zones = _calc_hr_zones(hr_pairs, hr_max=hr_max)
    avg_hr = int(round(sum(h for h, _ in hr_pairs) / len(hr_pairs))) if hr_pairs else None
    max_hr = int(round(max(h for h, _ in hr_pairs))) if hr_pairs else None
    hr_valid_pct = round(100.0 * (hr_total - hr_dropped) / hr_total, 1) if hr_total else 0.0
    gps_valid_pct = round(100.0 * (len(pts) - gps_dropped) / len(pts), 1)

    degs: list[str] = []
    if dup_ts_dropped:
        degs.append(f"已去重 {dup_ts_dropped} 个同秒重复 GPS 点")
    if acc_dropped:
        degs.append(f"已过滤 {acc_dropped} 个低精度 (>25m) GPS 点")
    if gps_dropped:
        degs.append(f"已拦截 {gps_dropped} 个 GPS 漂移异常点")
    if hr_dropped:
        degs.append(f"已过滤 {hr_dropped} 个心率跳变点")

    use_edwards = hr_total == 0 or hr_valid_pct < 80.0
    if avg_hr is not None and not use_edwards:
        cardio = _bannister_trimp(active_min, avg_hr, hr_rest=hr_rest, hr_max=hr_max)
        load_method = "Bannister TRIMP"
    elif hr_pairs:
        cardio = _edwards_load(hr_zones)
        load_method = "Edwards 5-Zone"
        degs.append("心率噪点偏多，心肺负荷降级为 Edwards 5 区间")
    else:
        cardio = active_min * 1.15
        load_method = "GPS 时长估算 (无心率)"

    mech = (hsr_int / 10.0) * 0.55 + (hmpd_int / 10.0) * 0.35 + (accels + decels) * 1.15 + sprint_cnt * 1.8
    total_load = round(0.55 * cardio + 0.45 * mech, 1)
    high_hr_min = hr_zones["Z4 阈值"] + hr_zones["Z5 极限"]
    burnout = int(max(42, min(99, round(54 + 18 * (dist_km / 6.5) + 12 * (max(hsr_int, hmpd_int) / 700.0) + min(12, high_hr_min * 0.35)))))
    burst = int(max(45, min(99, round(55 + min(28, sprint_cnt * 1.4) + min(16, accels * 0.35)))))
    stamina = int(max(45, min(99, round(92 - drop_pct * 0.75))))
    conf_score = int(round(0.65 * gps_valid_pct + 0.35 * (hr_valid_pct if hr_total else gps_valid_pct)))
    conf_level = "高可信" if conf_score >= 85 else ("中等可信" if conf_score >= 65 else "低可信")

    local_start = t0.astimezone(tz)
    date_str = local_start.strftime("%Y-%m-%d")
    sid = sid_prefix + hashlib.sha256(raw_bytes).hexdigest()[:12]
    clean_title = title.strip() or f"{date_str[5:]} 球赛 ({Path(filename).stem[:14]})"
    if extra_metabolic:
        metabolic_obj = {**metabolic_obj, **extra_metabolic}
    if not metabolic_obj.get("hr_resolution"):
        metabolic_obj["hr_resolution"] = "1hz_track" if avg_hr is not None else "none"
    metabolic_obj["metrics_computed_under_pitch_mode"] = metabolic_obj.get("pitch_mode")

    mode_tag = "小场模式" if is_small_sided else "标准场"
    summary = (
        f"跑动 {dist_km:.2f}km（纯移动 {moving_min:.0f}分 / 在场 {active_min:.0f}分，{mode_tag}），"
        f"最大速度 {round(max_spd * 3.6, 1)}km/h，启动峰值 {peak_accel_mps2:.2f}m/s²，"
        f"高代谢跑 {hmpd_int}m（峰值 {peak_power_wkg:.1f}W/kg），"
        f"覆盖球场 {coverage_pct:.0f}%（{covered_area_m2}m²）。"
    )

    return {
        "session_id": sid,
        "date_str": date_str,
        "start_ts_ms": int(t0.timestamp() * 1000),
        "end_ts_ms": int(pts[-1][0].timestamp() * 1000),
        "title": clean_title,
        "source": source,
        "active_min": active_min,
        "moving_min": moving_min,
        "stripped_idle_min": stripped_min,
        "dist_km": dist_km,
        "hsr_m": hsr_int,
        "sprints": sprint_cnt,
        "drop_pct": drop_pct,
        "avg_hr": avg_hr,
        "max_hr": max_hr,
        "accels": accels,
        "decels": decels,
        "max_spd_kmh": round(max_spd * 3.6, 1),
        "peak_accel_mps2": peak_accel_mps2,
        "launch_accel_mps2": launch_accel_mps2,
        "coverage_pct": coverage_pct,
        "covered_area_m2": covered_area_m2,
        "geo": geo_obj,
        "metabolic": metabolic_obj,
        "burnout": burnout,
        "burst": burst,
        "stamina": stamina,
        "cardio_load": round(cardio, 1),
        "mech_load": round(mech, 1),
        "total_load": total_load,
        "load_method": load_method,
        "conf_level": conf_level,
        "conf_score": conf_score,
        "summary": summary,
        "heatmap": heatmap,
        "hr_zones": hr_zones,
        "half": {"h1_hsr_m": int(round(h1_hsr)), "h2_hsr_m": int(round(h2_hsr)), "h1_sprints": h1_sp, "h2_sprints": h2_sp},
        "degradations": degs,
    }


def build_quick_match_from_band_hr(
    raw_store: HealthRawStore,
    *,
    device_id: str,
    tz: ZoneInfo,
    date_str: str,
    start_hhmm: str,
    duration_min: int,
    title: str = "",
    rpe: int = 7,
    hr_rest: float = 57.0,
    hr_max: float = 188.0,
) -> dict[str, Any]:
    """Log a match with zero GPS watch by reading real Mi Band 11 minute-by-minute HR from health_raw.db."""
    y, mo, d = (int(p) for p in date_str.split("-"))
    hh, mm = (int(p) for p in start_hhmm.split(":"))
    start_dt = datetime(y, mo, d, hh, mm, tzinfo=tz)
    dur = max(15, min(240, int(duration_min)))
    end_dt = start_dt + timedelta(minutes=dur)
    start_ms = int(start_dt.timestamp() * 1000)
    end_ms = int(end_dt.timestamp() * 1000)

    # Pull real Mi Band 11 activity_minutes HR & steps during the match window
    hr_pairs: list[tuple[float, float]] = []
    steps_sum = 0
    with raw_store.connect() as conn:
        rows = conn.execute(
            """SELECT ts_ms, heart_rate, steps FROM activity_minutes
               WHERE device_id = ? AND ts_ms >= ? AND ts_ms <= ?
               ORDER BY ts_ms ASC""",
            (device_id, start_ms, end_ms),
        ).fetchall()
        for r in rows:
            hr = r["heart_rate"]
            if hr is not None and 45 <= int(hr) <= 210:
                hr_pairs.append((float(hr), 60.0))
            if r["steps"]:
                steps_sum += int(r["steps"])

    hr_zones = _calc_hr_zones(hr_pairs, hr_max=hr_max)
    avg_hr = int(round(sum(h for h, _ in hr_pairs) / len(hr_pairs))) if hr_pairs else None
    max_hr = int(round(max(h for h, _ in hr_pairs))) if hr_pairs else None
    degs: list[str] = ["无独立 GPS：仅统计手环心率负荷与主观 RPE（不虚构跑动距离与热力图）"]

    if len(hr_pairs) >= max(10, int(dur * 0.4)):
        cardio = _bannister_trimp(float(dur), float(avg_hr), hr_rest=hr_rest, hr_max=hr_max)
        load_method = "小米手环心率 TRIMP"
        conf_level = "中等可信"
        conf_score = 78
    elif hr_pairs:
        cardio = _edwards_load(hr_zones)
        load_method = "手环心率 Edwards (降级)"
        conf_level = "中等可信"
        conf_score = 68
    else:
        # sRPE fallback when band was not worn
        cardio = float(dur) * max(1, min(10, int(rpe))) * 0.22
        load_method = "主观 RPE × 时长"
        conf_level = "低可信"
        conf_score = 55
        degs.append("该时段手环未采集到分钟心率，负荷按 RPE × 时长估算")

    high_hr_min = hr_zones["Z4 阈值"] + hr_zones["Z5 极限"]
    burnout = int(max(45, min(98, round(46 + min(26, cardio * 0.16) + int(rpe) * 2.5 + min(10, high_hr_min * 0.3)))))
    clean_title = title.strip() or f"{date_str[5:]} 球赛 ({start_hhmm})"
    sid = f"bandhr_{date_str}_{start_hhmm.replace(':', '')}_{dur}"

    steps_note = f"，手环计步 {steps_sum}" if steps_sum >= 500 else ""
    if avg_hr:
        summary = (
            f"手环实录 {len(hr_pairs)} 分钟心率（均 {avg_hr} / 峰 {max_hr} bpm，高强度区间 {high_hr_min:.0f} 分钟{steps_note}），"
            f"RPE {rpe}/10，已自动计入 28 天心肺负荷趋势。"
        )
    else:
        summary = f"记录踢球 {dur} 分钟{steps_note}，主观疲劳 RPE {rpe}/10（未匹配到手环心率，已按 sRPE 计入负荷趋势）。"

    return {
        "session_id": sid,
        "date_str": date_str,
        "start_ts_ms": start_ms,
        "end_ts_ms": end_ms,
        "title": clean_title,
        "source": "miband11_hr" if hr_pairs else "manual_rpe",
        "active_min": float(dur),
        "stripped_idle_min": 0.0,
        "dist_km": None,
        "hsr_m": None,
        "sprints": None,
        "drop_pct": None,
        "avg_hr": avg_hr,
        "max_hr": max_hr,
        "accels": None,
        "decels": None,
        "max_spd_kmh": None,
        "burnout": burnout,
        "burst": None,
        "stamina": None,
        "cardio_load": round(cardio, 1),
        "mech_load": 0.0,
        "total_load": round(cardio, 1),
        "load_method": load_method,
        "conf_level": conf_level,
        "conf_score": conf_score,
        "summary": summary,
        "heatmap": [],
        "hr_zones": hr_zones,
        "half": {},
        "degradations": degs,
        "metabolic": {"hr_resolution": "1min_band" if avg_hr is not None else "none"},
        "rpe": int(rpe),
    }


def _ewma_7_28(daily_series: list[float]) -> tuple[float, float, float]:
    """Zero-initialized EWMA (lambda_a=2/8, lambda_c=2/29) over an 84-day warmup window — zero boundary cliff."""
    la, lc = 2.0 / 8.0, 2.0 / 29.0
    ea, ec = 0.0, 0.0
    for v in daily_series:
        ea = v * la + ea * (1.0 - la)
        ec = v * lc + ec * (1.0 - lc)
    if sum(daily_series) <= 0.0:
        return 0.0, 0.0, 1.0
    acute_7d = round(ea * 7.0, 1)
    chronic_28d = round(max(1.0, ec * 7.0), 1)
    ratio = round(acute_7d / chronic_28d, 2) if chronic_28d > 0 else 1.0
    return acute_7d, chronic_28d, ratio


def compute_28d_load_trend(
    matches: list[dict[str, Any]],
    *,
    tz: ZoneInfo,
    extra_sessions: list[dict[str, Any]] | None = None,
    as_of_date: str | None = None,
    warmup_days: int = 84,
) -> dict[str, Any]:
    """Compute real 7d vs 28d EWMA load trend with 84d zero-init warmup and Internal/Mechanical split."""
    extras = list(extra_sessions or [])
    if not matches and not extras:
        return {
            "acute_7d": 0.0,
            "chronic_28d": 0.0,
            "ratio": 1.0,
            "basis": "internal_cardio_trimp",
            "warmup_days": int(max(29, warmup_days)),
            "internal": {"acute_7d": 0.0, "chronic_28d": 0.0, "ratio": 1.0},
            "mechanical": {"acute_7d": 0.0, "chronic_28d": 0.0, "ratio": 1.0, "has_data": False},
            "combined": {"acute_7d": 0.0, "chronic_28d": 0.0, "ratio": 1.0},
            "label": "暂无真实球赛负荷",
            "expl": "上传一场 GPX 轨迹或点击「补录一场球」后，自动建立 28 天个人负荷常态。",
            "consecutive_high": 0,
            "sessions_28d": 0,
            "active_days_28d": 0,
            "multisport": False,
            "history": [],
        }

    if as_of_date:
        today_local = datetime.strptime(as_of_date, "%Y-%m-%d").date()
    else:
        today_local = datetime.now(timezone.utc).astimezone(tz).date()
    win = max(29, int(warmup_days))
    daily_internal = [0.0] * win  # 0 = (win-1)d ago ... (win-1) = today
    daily_mech = [0.0] * win
    daily_total = [0.0] * win
    recent_list: list[dict[str, Any]] = []
    match_ranges: list[dict[str, Any]] = []

    # Defense-in-depth multi-source dedup across `matches` BEFORE accumulating daily EWMA series
    # (prevents double-counting even if legacy/external DB rows contain dual-watch FR935 + Mi Band overlaps).
    deduped_matches: list[dict[str, Any]] = []
    ordered_candidates = sorted(
        list(matches),
        key=_match_canonical_rank,
        reverse=True,
    )
    for m in ordered_candidates:
        st_m = int(m.get("start_ts_ms") or 0)
        en_m = int(m.get("end_ts_ms") or 0)
        ov_win = next(
            (
                kept
                for kept in deduped_matches
                if _matches_overlap_same_session(
                    st_m, en_m, int(kept.get("start_ts_ms") or 0), int(kept.get("end_ts_ms") or 0)
                )
            ),
            None,
        )
        if ov_win is not None:
            # If the lower-priority duplicate has higher HR rank (e.g. Band HR on an HR-less FIT), borrow its cardio
            # proportionally rescaled to ov_win's active_min (zeroing when ov_win.active_min <= 0.5).
            if _match_hr_rank(m) > _match_hr_rank(ov_win) and float(m.get("cardio_load") or 0.0) > 0.0:
                m_cardio = float(m["cardio_load"])
                m_act = float(m.get("active_min") or 0.0)
                ov_act = float(ov_win.get("active_min") or 0.0)
                if ov_act <= 0.5:
                    borrowed_c = 0.0
                elif m_act > 0.5 and abs(ov_act - m_act) > 0.5:
                    scaled_c = m_cardio * (ov_act / m_act)
                    if "TRIMP" in str(m.get("load_method") or "") and scaled_c > ov_act * 4.37 and m.get("avg_hr") is not None:
                        borrowed_c = round(_bannister_trimp(ov_act, float(m["avg_hr"])), 1)
                    else:
                        borrowed_c = round(scaled_c, 1)
                else:
                    borrowed_c = round(m_cardio, 1)
                ov_win["cardio_load"] = borrowed_c
                ov_win["avg_hr"] = m.get("avg_hr")
                ov_win["metabolic"] = {**(ov_win.get("metabolic") or {}), "hr_resolution": (m.get("metabolic") or {}).get("hr_resolution")}
                mech_w = float(ov_win.get("mech_load") or 0.0)
                if ov_win.get("dist_km") is None and mech_w == 0.0:
                    ov_win["total_load"] = round(borrowed_c, 1)
                else:
                    ov_win["total_load"] = round(0.55 * borrowed_c + 0.45 * mech_w, 1)
            continue
        deduped_matches.append(dict(m))
    deduped_matches.sort(key=lambda x: (str(x.get("date") or ""), int(x.get("start_ts_ms") or 0)))

    for m in deduped_matches:
        st_m = int(m.get("start_ts_ms") or 0)
        en_m = int(m.get("end_ts_ms") or 0)
        try:
            d = datetime.strptime(m["date"], "%Y-%m-%d").date()
        except ValueError:
            continue
        days_ago = (today_local - d).days
        idx_m: int | None = None
        tot_v = float(m.get("total_load") or 0.0)
        cardio_v = float(m.get("cardio_load") if m.get("cardio_load") is not None else tot_v)
        mech_v = float(m.get("mech_load") or 0.0)
        recent_ref: dict[str, Any] | None = None
        if 0 <= days_ago < win:
            idx_m = (win - 1) - days_ago
            daily_internal[idx_m] += cardio_v
            daily_mech[idx_m] += mech_v
            daily_total[idx_m] += tot_v
            if days_ago <= 28:
                recent_ref = {
                    "date": m["date"],
                    "title": m["title"],
                    "sport": "football",
                    "total": round(tot_v, 1),
                    "cardio": round(cardio_v, 1),
                    "mech": round(mech_v, 1),
                    "burnout": int(m.get("burnout") or 50),
                }
                recent_list.append(recent_ref)
        if st_m > 0 and en_m > st_m:
            lm = str(m.get("load_method") or "")
            is_hrless = m.get("avg_hr") is None and ("无心率" in lm or "GPS 时长估算" in lm)
            match_ranges.append(
                {
                    "start": st_m,
                    "end": en_m,
                    "idx": idx_m,
                    "is_hrless": is_hrless,
                    "cardio_v": cardio_v,
                    "mech_v": mech_v,
                    "tot_v": tot_v,
                    "recent_ref": recent_ref,
                    "upgraded": False,
                }
            )

    used_extra = False
    for ex in extras:
        st_e = int(ex.get("start_ts_ms") or 0)
        en_e = int(ex.get("end_ts_ms") or 0)
        load_val = float(ex.get("total_load") or 0.0)
        cardio_v = float(ex.get("cardio_load") if ex.get("cardio_load") is not None else load_val)
        mech_v = float(ex.get("mech_load") or 0.0)
        # Anti-double-count: if overlapping an existing football match (±10 min), skip double-counting,
        # BUT if the football match is an HR-less GPS fallback stub, upgrade its cardio_load using the
        # overlapping band workout's real 1 Hz TRIMP instead of masking real heart-rate load!
        if st_e > 0 and en_e > st_e:
            ov = next(
                (mr for mr in match_ranges if st_e <= mr["end"] + 600_000 and en_e >= mr["start"] - 600_000),
                None,
            )
            if ov is not None:
                if ov["is_hrless"] and not ov["upgraded"] and cardio_v > 0.0 and ov["idx"] is not None:
                    m_idx = int(ov["idx"])
                    daily_internal[m_idx] += cardio_v - ov["cardio_v"]
                    new_tot = round(0.55 * cardio_v + 0.45 * ov["mech_v"], 1)
                    daily_total[m_idx] += new_tot - ov["tot_v"]
                    ov["cardio_v"] = cardio_v
                    ov["tot_v"] = new_tot
                    ov["upgraded"] = True
                    if ov["recent_ref"] is not None:
                        ov["recent_ref"]["cardio"] = round(cardio_v, 1)
                        ov["recent_ref"]["total"] = new_tot
                continue
        try:
            d = datetime.strptime(str(ex["date"]), "%Y-%m-%d").date()
        except (KeyError, ValueError):
            continue
        days_ago = (today_local - d).days
        if 0 <= days_ago < win and (load_val > 0.0 or cardio_v > 0.0):
            idx = (win - 1) - days_ago
            daily_internal[idx] += cardio_v
            daily_mech[idx] += mech_v
            daily_total[idx] += load_val
            used_extra = True
            if days_ago <= 28:
                recent_list.append(
                    {
                        "date": str(ex["date"]),
                        "title": str(ex.get("title") or "综合训练"),
                        "sport": str(ex.get("sport") or "workout"),
                        "total": round(load_val, 1),
                        "cardio": round(cardio_v, 1),
                        "mech": round(mech_v, 1),
                        "burnout": int(ex.get("burnout") or 50),
                    }
                )

    recent_list.sort(key=lambda x: x["date"])

    int_a, int_c, int_r = _ewma_7_28(daily_internal)
    mech_a, mech_c, mech_r = _ewma_7_28(daily_mech)
    tot_a, tot_c, tot_r = _ewma_7_28(daily_total)
    has_internal = sum(daily_internal) > 0.0
    has_mech = sum(daily_mech) > 0.0

    # Primary ACWR uses homogeneous Internal Cardio TRIMP across all sports (fallback to combined only if no cardio)
    if has_internal:
        acute_7d, chronic_28d, ratio = int_a, int_c, int_r
        basis = "internal_cardio_trimp"
    else:
        acute_7d, chronic_28d, ratio = tot_a, tot_c, tot_r
        basis = "combined_fallback"

    active_days_28d = len({x["date"] for x in recent_list})
    delta_pct = int(round((ratio - 1.0) * 100))
    unit_noun = "次综合训练" if used_extra else "场真实球赛"

    if len(recent_list) < 3 or active_days_28d < 3:
        label = "基线积累中"
        expl = f"近 28 天已记录 {len(recent_list)} {unit_noun}（{active_days_28d} 个训练日），累计满 3 个训练日后常态对比会更稳。"
    elif ratio >= 1.25:
        label = "近期负荷明显上冲"
        expl = f"近 7 天心肺负荷比过去一个月常态高 +{delta_pct}%，下一次高强度前建议预留 48–72 小时恢复窗口。"
    elif ratio >= 1.08:
        label = "近期负荷温和上升"
        expl = f"近 7 天心肺负荷略高于过去一个月常态（{delta_pct:+d}%），处于良性加量区间。"
    elif ratio >= 0.85:
        label = "负荷节奏平稳"
        expl = f"近 7 天心肺负荷与过去一个月常态基本持平（{delta_pct:+d}%），身体节奏稳定。"
    else:
        label = "近期出勤偏少"
        expl = f"近 7 天心肺负荷低于过去一个月常态（{delta_pct:+d}%），重回高强度前把热身做足。"

    return {
        "acute_7d": acute_7d,
        "chronic_28d": chronic_28d,
        "ratio": ratio,
        "basis": basis,
        "warmup_days": win,
        "internal": {"acute_7d": int_a, "chronic_28d": int_c, "ratio": int_r},
        "mechanical": {"acute_7d": mech_a, "chronic_28d": mech_c, "ratio": mech_r, "has_data": has_mech},
        "combined": {"acute_7d": tot_a, "chronic_28d": tot_c, "ratio": tot_r},
        "label": label,
        "expl": expl,
        "sessions_28d": len(recent_list),
        "active_days_28d": active_days_28d,
        "multisport": used_extra,
        "history": recent_list[-12:],
    }


_INBOX_SHADOW_LOCK = threading.Lock()
# Maps (resolved_db_path_lower, resolved_file_path_lower) ->
#   (shadowed_sid, winner_sid, shadowed_hr_rank, has_raw_store, hr_watermark)
# Avoids re-parsing lower-rank inbox GPX files on every /api/data poll once a higher-rank match (e.g. FIT)
# has canonically superseded them, while auto-invalidating on file change, winner deletion, winner HR downgrade,
# raw_store becoming available, or new Band HR arriving in health_raw.db for an HR-less/1-min winner.
_INBOX_SHADOW_CACHE: dict[tuple[str, str], tuple[str, str, int, bool, tuple[int, int]]] = {}


def _band_hr_watermark(
    raw_store: HealthRawStore | None,
    device_id: str,
    start_ts_ms: int,
    end_ts_ms: int,
) -> tuple[int, int]:
    """Cheap indexed Band HR row-count watermark `(sws_hr_cnt, act_hr_cnt)` over `[start, end] ± 2 min`."""
    if raw_store is None or not device_id or start_ts_ms <= 0 or end_ts_ms <= start_ts_ms:
        return (0, 0)
    st_s = max(0, int(start_ts_ms // 1000) - 120)
    en_s = int(end_ts_ms // 1000) + 120
    try:
        with raw_store.connect() as conn:
            c1 = int(
                conn.execute(
                    """
                    SELECT COUNT(*) FROM sport_workout_samples
                    WHERE device_id = ? AND ts_sec BETWEEN ? AND ? AND heart_rate IS NOT NULL
                    """,
                    (device_id, st_s, en_s),
                ).fetchone()[0]
            )
            c2 = int(
                conn.execute(
                    """
                    SELECT COUNT(*) FROM activity_minutes
                    WHERE device_id = ? AND ts_ms BETWEEN ? AND ? AND heart_rate IS NOT NULL
                    """,
                    (device_id, max(0, int(start_ts_ms) - 120_000), int(end_ts_ms) + 120_000),
                ).fetchone()[0]
            )
            return (c1, c2)
    except (sqlite3.Error, OSError, ValueError, TypeError):
        return (-1, -1)


def scan_football_inbox(
    inbox_dir: Path,
    fb_store: FootballStore,
    *,
    tz: ZoneInfo,
    raw_store: HealthRawStore | None = None,
    device_id: str = "",
    hr_rest: float = 57.0,
    hr_max: float = 188.0,
) -> list[dict[str, Any]]:
    """Auto-ingest any new .gpx or .fit files dropped into <data_dir>/football_inbox/ without overwriting."""
    if not inbox_dir.is_dir():
        return []
    imported: list[dict[str, Any]] = []
    db_key = str(fb_store.db_path.resolve()).lower()
    has_raw = raw_store is not None and bool(device_id)
    seen_files: set[str] = set()
    inbox_files: list[Path] = []
    for p in sorted(list(inbox_dir.glob("*.gpx")) + list(inbox_dir.glob("*.fit")) + list(inbox_dir.glob("*.FIT"))):
        key = str(p.resolve()).lower()
        if key not in seen_files:
            seen_files.add(key)
            inbox_files.append(p)
    for p in inbox_files:
        try:
            file_key = str(p.resolve()).lower()
            raw = p.read_bytes()
            is_fit = p.suffix.lower() == ".fit" or (len(raw) >= 12 and raw[8:12] == b".FIT")
            prefix = "fit_" if is_fit else "gpx_"
            sid = prefix + hashlib.sha256(raw).hexdigest()[:12]
            existing = fb_store.get_match_by_session_id(sid)
            if existing is not None:
                # Re-check HR-less OR 1-min-fallback existing matches once 1 Hz band HR arrives in health_raw.db
                if _match_hr_rank(existing) >= 3 or not has_raw:
                    continue
            else:
                with _INBOX_SHADOW_LOCK:
                    shadow = _INBOX_SHADOW_CACHE.get((db_key, file_key))
                if shadow is not None and shadow[0] == sid:
                    _, winner_sid, shadowed_hr_rank, cached_has_raw, cached_wm = shadow
                    winner = fb_store.get_match_by_session_id(winner_sid)
                    can_skip = False
                    if winner is not None:
                        w_hr = _match_hr_rank(winner)
                        if w_hr >= 3:
                            can_skip = True
                        elif not has_raw:
                            can_skip = w_hr >= shadowed_hr_rank
                        elif cached_has_raw and w_hr >= shadowed_hr_rank and cached_wm != (-1, -1):
                            cur_wm = _band_hr_watermark(
                                raw_store,
                                device_id,
                                int(winner.get("start_ts_ms") or 0),
                                int(winner.get("end_ts_ms") or 0),
                            )
                            can_skip = cur_wm == cached_wm
                    if can_skip:
                        continue
                    with _INBOX_SHADOW_LOCK:
                        _INBOX_SHADOW_CACHE.pop((db_key, file_key), None)
            ex_title = str(existing["title"]) if existing is not None and existing.get("title") else ""
            ex_geo = (existing.get("geo") or {}) if existing is not None else {}
            pitch_ov = float(ex_geo["pitch_len_m"]) if ex_geo.get("calibrated") and ex_geo.get("pitch_len_m") else None
            if is_fit:
                rec = analyze_fit_bytes(
                    raw,
                    filename=p.name,
                    title=ex_title,
                    tz=tz,
                    hr_rest=hr_rest,
                    hr_max=hr_max,
                    pitch_len_override_m=pitch_ov,
                    raw_store=raw_store,
                    device_id=device_id,
                )
            else:
                rec = analyze_gpx_bytes(
                    raw,
                    filename=p.name,
                    title=ex_title,
                    tz=tz,
                    hr_rest=hr_rest,
                    hr_max=hr_max,
                    pitch_len_override_m=pitch_ov,
                    raw_store=raw_store,
                    device_id=device_id,
                )
            if existing is not None and _match_hr_rank(rec) <= _match_hr_rank(existing):
                continue
            try:
                rel_sp = p.resolve().relative_to(fb_store.db_path.parent.resolve()).as_posix()
                rec_geo = dict(rec.get("geo") or {})
                rec_geo["source_path"] = rel_sp
                rec["geo"] = rec_geo
            except (OSError, ValueError):
                pass
            saved = fb_store.upsert_match(rec, raw_bytes=raw, filename=p.name, raw_store=raw_store, device_id=device_id)
            if saved.get("session_id") == rec["session_id"]:
                with _INBOX_SHADOW_LOCK:
                    _INBOX_SHADOW_CACHE.pop((db_key, file_key), None)
                imported.append(saved)
            elif saved.get("session_id"):
                wm = (
                    _band_hr_watermark(
                        raw_store,
                        device_id,
                        int(saved.get("start_ts_ms") or 0),
                        int(saved.get("end_ts_ms") or 0),
                    )
                    if has_raw and _match_hr_rank(saved) < 3
                    else (0, 0)
                )
                with _INBOX_SHADOW_LOCK:
                    if len(_INBOX_SHADOW_CACHE) >= 2048:
                        _INBOX_SHADOW_CACHE.clear()
                    _INBOX_SHADOW_CACHE[(db_key, file_key)] = (
                        sid,
                        str(saved["session_id"]),
                        _match_hr_rank(rec),
                        has_raw,
                        wm,
                    )
        except (OSError, sqlite3.Error, ValueError, KeyError, TypeError, ET.ParseError, struct.error) as exc:
            logger.warning("Failed to ingest football inbox file %s: %s", p.name, exc)
            continue
    return imported


def generate_demo_gpx_bytes(*, tz: ZoneInfo = _DEFAULT_TZ) -> bytes:
    """Generate a realistic 40-minute China-pitch GPX sample (with sprints & launches) for satellite calibration testing."""
    now_local = datetime.now(timezone.utc).astimezone(tz)
    t0 = (now_local - timedelta(hours=2)).astimezone(timezone.utc).replace(microsecond=0)
    # Real open football pitch (Beijing Workers' Stadium WGS-84, crisp on Gaode GCJ-02 & Esri satellite tiles)
    lat0, lon0 = 39.93018, 116.44720
    m_lat = 111132.0
    m_lon = 111320.0 * math.cos(math.radians(lat0))
    pts: list[str] = []
    x, y = 0.0, 0.0
    total_sec = 40 * 60
    for s in range(total_sec):
        t = (t0 + timedelta(seconds=s)).strftime("%Y-%m-%dT%H:%M:%SZ")
        # Create realistic football speed profile: mostly jog/walk + periodic explosive sprints every 75s
        cyc = s % 75
        if 10 <= cyc <= 17:
            # Explosive sprint burst (~7.2 m/s = 26 km/h, launch accel ~3.2 m/s^2)
            spd = 1.2 + min(6.2, (cyc - 9) * 2.4) if cyc <= 13 else max(1.5, 7.4 - (cyc - 13) * 1.4)
        elif 40 <= cyc <= 52:
            # High-speed run (~4.6 m/s)
            spd = 4.6
        elif 62 <= cyc <= 70:
            # Brief standing recovery (excluded from moving_min)
            spd = 0.4
        else:
            spd = 2.0 + 0.6 * math.sin(s / 9.0)

        # Keep player roaming realistically across a 92x58m N-S pitch (with slight intentional 5m drift for demo)
        ang = math.sin(s / 21.0) * 2.4 + math.cos(s / 37.0) * 1.6
        nx = x + spd * math.cos(ang)
        ny = y + spd * math.sin(ang)
        if abs(nx) > 27.0:
            nx = math.copysign(26.5, nx)
        if abs(ny) > 45.0:
            ny = math.copysign(44.5, ny)
        x, y = nx, ny
        lat = lat0 + (y + 5.0) / m_lat
        lon = lon0 + (x - 4.0) / m_lon
        hr = int(142 + min(34, spd * 4.5) + 6 * math.sin(s / 50.0))
        pts.append(
            f'<trkpt lat="{lat:.6f}" lon="{lon:.6f}"><time>{t}</time>'
            f'<extensions><gpxtpx:TrackPointExtension><gpxtpx:hr>{hr}</gpxtpx:hr>'
            f'</gpxtpx:TrackPointExtension></extensions></trkpt>'
        )
    xml = (
        '<?xml version="1.0" encoding="UTF-8"?>'
        '<gpx version="1.1" xmlns="http://www.topografix.com/GPX/1/1" '
        'xmlns:gpxtpx="http://www.garmin.com/xmlschemas/TrackPointExtension/v1">'
        "<trk><name>演示球赛 · 卫星校准测试</name><trkseg>"
        + "".join(pts)
        + "</trkseg></trk></gpx>"
    )
    return xml.encode("utf-8")
