"""Pure geographic, pitch geometry, calibration metadata, HR/metabolic math & demo GPX helpers.

Extracted from `football_store.py` so stateless coordinate transforms, pitch heatmap
rasterization, summary synchronization, physiological load formulas, and demo GPX
synthesis stay cleanly decoupled from SQLite persistence.
"""

from __future__ import annotations

import math
import re
from datetime import datetime, timedelta, timezone, tzinfo
from typing import Any
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

try:
    _DEFAULT_TZ: tzinfo = ZoneInfo("Asia/Shanghai")
except ZoneInfoNotFoundError:  # pragma: no cover - minimal environments without tzdata
    _DEFAULT_TZ = timezone(timedelta(hours=8))

MAX_HUMAN_SPEED_MPS = 10.6
MAX_HUMAN_ACCEL_MPS2 = 5.8
HSR_SPEED_MPS = 4.17
SPRINT_SPEED_MPS = 5.50
SMALL_SIDED_PITCH_MAX_LEN_M = 52.0  # 5v5/6v6 small-sided pitches (<52m); 7v7/8v8/11v11 >=52m
SMALL_SIDED_HSR_SPEED_MPS = 3.61  # 13.0 km/h for 5v5/6v6 small-sided pitches (<52m)
SMALL_SIDED_SPRINT_SPEED_MPS = 4.58  # 16.5 km/h for 5v5/6v6 small-sided pitches (<52m)
SMALL_SIDED_ACCEL_MPS2 = 1.60  # 1.6 m/s^2 for tight-space bursts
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


def _haversine_m(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    r = 6371000.0
    p1, p2 = math.radians(lat1), math.radians(lat2)
    dp = math.radians(lat2 - lat1)
    dl = math.radians(lon2 - lon1)
    a = math.sin(dp / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2) ** 2
    return 2 * r * math.atan2(math.sqrt(a), math.sqrt(max(0.0, 1 - a)))


def _estimate_pitch_geometry(xy_pts: list[tuple[float, float]]) -> tuple[float, float, float, float, float]:
    """Estimate pitch center (dx, dy), length_m, width_m, and orientation angle (deg CCW from East) via 2D PCA."""
    if len(xy_pts) < 10:
        return (0.0, 0.0, 62.0, 42.0, 0.0)
    n = len(xy_pts)
    mx = sum(p[0] for p in xy_pts) / n
    my = sum(p[1] for p in xy_pts) / n
    sxx = sum((p[0] - mx) ** 2 for p in xy_pts) / n
    syy = sum((p[1] - my) ** 2 for p in xy_pts) / n
    sxy = sum((p[0] - mx) * (p[1] - my) for p in xy_pts) / n
    angle_rad = 0.5 * math.atan2(2.0 * sxy, sxx - syy)
    cos_a, sin_a = math.cos(angle_rad), math.sin(angle_rad)
    us = sorted((p[0] - mx) * cos_a + (p[1] - my) * sin_a for p in xy_pts)
    vs = sorted(-(p[0] - mx) * sin_a + (p[1] - my) * cos_a for p in xy_pts)
    lo_i = max(0, int(len(us) * 0.02))
    hi_i = min(len(us) - 1, int(len(us) * 0.98))
    u_lo, u_hi = us[lo_i], us[hi_i]
    v_lo, v_hi = vs[lo_i], vs[hi_i]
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
    u_mid = 0.5 * (u_lo + u_hi)
    v_mid = 0.5 * (v_lo + v_hi)
    dx = round(mx + u_mid * cos_a - v_mid * sin_a, 2)
    dy = round(my + u_mid * sin_a + v_mid * cos_a, 2)
    return (dx, dy, pitch_len, pitch_wid, round(angle_deg, 1))


def _mark_pitch_cell(
    visited: list[list[bool]],
    u: float,
    v: float,
    *,
    pitch_len_m: float,
    pitch_wid_m: float,
    cols: int,
    rows: int,
    grid: list[list[float]] | None = None,
) -> None:
    half_l, half_w = pitch_len_m / 2.0, pitch_wid_m / 2.0
    if -half_l <= u <= half_l and -half_w <= v <= half_w:
        cx = max(0, min(cols - 1, int((u + half_l) / pitch_len_m * cols)))
        cy = max(0, min(rows - 1, int((half_w - v) / pitch_wid_m * rows)))
        visited[cy][cx] = True
        if grid is not None:
            grid[cy][cx] += 1.0


def _smooth_pitch_grid(grid: list[list[float]], rows: int, cols: int) -> list[list[float]]:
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
    return [[round(v / mx, 3) for v in row] for row in smooth]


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
    """Project local ENU track points onto calibrated pitch rectangle -> (heatmap, coverage_pct, covered_area_m2)."""
    grid = [[0.0 for _ in range(cols)] for _ in range(rows)]
    visited = [[False for _ in range(cols)] for _ in range(rows)]
    if not track_xy or pitch_len_m <= 1.0 or pitch_wid_m <= 1.0:
        return (grid, 0.0, 0)

    rad = math.radians(pitch_rot_deg)
    cos_a, sin_a = math.cos(rad), math.sin(rad)
    prev_uv: tuple[float, float] | None = None
    for pt in track_xy:
        rx, ry = float(pt[0]) - pitch_dx_m, float(pt[1]) - pitch_dy_m
        u, v = rx * cos_a + ry * sin_a, -rx * sin_a + ry * cos_a
        if prev_uv is not None:
            du, dv = u - prev_uv[0], v - prev_uv[1]
            seg_len = math.hypot(du, dv)
            if 0.0 < seg_len <= 18.0:
                steps = max(1, int(seg_len / 2.5))
                for s in range(1, steps + 1):
                    _mark_pitch_cell(
                        visited,
                        prev_uv[0] + du * (s / steps),
                        prev_uv[1] + dv * (s / steps),
                        pitch_len_m=pitch_len_m,
                        pitch_wid_m=pitch_wid_m,
                        cols=cols,
                        rows=rows,
                    )
        _mark_pitch_cell(
            visited, u, v, pitch_len_m=pitch_len_m, pitch_wid_m=pitch_wid_m, cols=cols, rows=rows, grid=grid
        )
        prev_uv = (u, v)

    covered_cells = sum(1 for r in visited for cell in r if cell)
    cov_pct = round(100.0 * covered_cells / (cols * rows), 1)
    cov_area = int(round((cov_pct / 100.0) * pitch_len_m * pitch_wid_m))
    return (_smooth_pitch_grid(grid, rows, cols), cov_pct, cov_area)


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
    return re.sub(r"(小场模式|标准场)", "小场模式" if is_small_sided else "标准场", summary)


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


def _infer_computed_pitch_mode(
    met: dict[str, Any], summary: str, prev_pitch_len_m: float | None = None
) -> str:
    computed_mode = str(met.get("metrics_computed_under_pitch_mode") or met.get("pitch_mode") or "")
    if not computed_mode and summary:
        if "小场模式" in summary:
            computed_mode = "small_sided"
        elif "标准场" in summary:
            computed_mode = "full_pitch"
    if not computed_mode and prev_pitch_len_m is not None and float(prev_pitch_len_m) > 0.0:
        computed_mode = "small_sided" if float(prev_pitch_len_m) < SMALL_SIDED_PITCH_MAX_LEN_M else "full_pitch"
    return computed_mode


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
    """Synchronize metabolic pitch_mode/thresholds and summary text after pitch calibration or preset apply."""
    met = dict(metabolic or {})
    new_summary = _rewrite_summary_coverage(str(summary or ""), cov_pct, cov_area)
    if pitch_len_m > 0.0:
        is_small_cal = pitch_len_m < SMALL_SIDED_PITCH_MAX_LEN_M
        target_mode = "small_sided" if is_small_cal else "full_pitch"
        computed_mode = _infer_computed_pitch_mode(met, new_summary, prev_pitch_len_m)
        crossed_boundary = bool(computed_mode) and computed_mode != target_mode
        if met or crossed_boundary:
            met["calibrated_pitch_len_m"] = round(float(pitch_len_m), 1)
            met["calibrated_pitch_mode"] = target_mode
            if recomputed or not crossed_boundary:
                met["pitch_mode"] = target_mode
                met["hsr_thresh_kmh"] = round(
                    (SMALL_SIDED_HSR_SPEED_MPS if is_small_cal else HSR_SPEED_MPS) * 3.6, 1
                )
                met["sprint_thresh_kmh"] = round(
                    (SMALL_SIDED_SPRINT_SPEED_MPS if is_small_cal else SPRINT_SPEED_MPS) * 3.6, 1
                )
                met["accel_thresh_mps2"] = SMALL_SIDED_ACCEL_MPS2 if is_small_cal else 2.0
                met["metrics_computed_under_pitch_mode"] = target_mode
                met["metrics_recomputed"] = bool(recomputed or not crossed_boundary)
            else:
                met["pitch_mode"] = computed_mode
                met["metrics_computed_under_pitch_mode"] = computed_mode
                met["metrics_recomputed"] = False
        if recomputed or not crossed_boundary:
            new_summary = _rewrite_summary_pitch_mode(new_summary, is_small_cal)
    return met, new_summary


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
        155.4 * (es**5)
        - 30.4 * (es**4)
        - 43.3 * (es**3)
        + 46.3 * (es**2)
        + 19.5 * es
        + 3.6
    ) * em * kt_grass
    return min(65.0, max(0.0, max(0.5, ec) * float(speed_mps)))


def _compute_match_burnout(
    *,
    dist_km: float,
    hsr_m: int,
    hmpd_m: int,
    hr_zones: dict[str, float],
) -> int:
    high_hr_min = float(hr_zones.get("Z4 阈值", 0.0)) + float(hr_zones.get("Z5 极限", 0.0))
    raw = 54 + 18 * (dist_km / 6.5) + 12 * (max(hsr_m, hmpd_m) / 700.0) + min(12, high_hr_min * 0.35)
    return int(max(42, min(99, round(raw))))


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


def generate_demo_gpx_bytes(*, tz: tzinfo = _DEFAULT_TZ) -> bytes:
    """Generate a realistic 40-minute China-pitch GPX sample (with sprints & launches) for calibration testing."""
    now_local = datetime.now(timezone.utc).astimezone(tz)
    t0 = (now_local - timedelta(hours=2)).astimezone(timezone.utc).replace(microsecond=0)
    lat0, lon0 = 39.93018, 116.44720
    m_lat = 111132.0
    m_lon = 111320.0 * math.cos(math.radians(lat0))
    pts: list[str] = []
    x, y = 0.0, 0.0
    for s in range(40 * 60):
        t = (t0 + timedelta(seconds=s)).strftime("%Y-%m-%dT%H:%M:%SZ")
        cyc = s % 75
        if 10 <= cyc <= 17:
            spd = 1.2 + min(6.2, (cyc - 9) * 2.4) if cyc <= 13 else max(1.5, 7.4 - (cyc - 13) * 1.4)
        elif 40 <= cyc <= 52:
            spd = 4.6
        elif 62 <= cyc <= 70:
            spd = 0.4
        else:
            spd = 2.0 + 0.6 * math.sin(s / 9.0)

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
            f"<extensions><gpxtpx:TrackPointExtension><gpxtpx:hr>{hr}</gpxtpx:hr>"
            f"</gpxtpx:TrackPointExtension></extensions></trkpt>"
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
