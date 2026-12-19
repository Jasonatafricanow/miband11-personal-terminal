"""Pure-Python zero-dependency Garmin FIT binary decoder.

Supports both standard sports activities (Forerunner 935 / Fenix / Epix) and
Connect IQ `Toybox.SensorLogging.SensorLogger` high-rate 25 Hz 3-axis IMU streams:

- Standard activity messages:
  - `file_id` (0), `session` (18), `lap` (19), `record` (20: 1 Hz GPS, HR, speed,
    cadence, fractional cadence, running dynamics), `hrv` (78: R-R intervals).
- High-rate Connect IQ SensorLogger messages:
  - `timestamp_correlation` (162) for sub-second UTC alignment
  - `gyroscope_data` (164) and `accelerometer_data` (165) packed sample arrays
  - `three_d_sensor_calibration` (167) scale/offset/orientation matrix calibration
  - `field_description` (206) & `developer_data_id` (207) custom CIQ developer fields
"""

from __future__ import annotations

import math
import struct
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any

# Garmin FIT epoch: 1989-12-31T00:00:00Z
FIT_EPOCH_UNIX = 631065600
SEMICIRCLES_TO_DEG = 180.0 / (2**31)
GRAVITY_MPS2 = 9.80665

# Global message numbers
MESG_FILE_ID = 0
MESG_SESSION = 18
MESG_LAP = 19
MESG_RECORD = 20
MESG_EVENT = 21
MESG_HRV = 78
MESG_TIMESTAMP_CORRELATION = 162
MESG_GYROSCOPE_DATA = 164
MESG_ACCELEROMETER_DATA = 165
MESG_THREE_D_SENSOR_CALIBRATION = 167
MESG_FIELD_DESCRIPTION = 206
MESG_DEVELOPER_DATA_ID = 207

# FIT base type number (bits 0..4) -> (struct code, element size, invalid sentinel)
_BASE_TYPES: dict[int, tuple[str, int, int | None]] = {
    0: ("B", 1, 0xFF),          # enum
    1: ("b", 1, 0x7F),          # sint8
    2: ("B", 1, 0xFF),          # uint8
    3: ("h", 2, 0x7FFF),        # sint16
    4: ("H", 2, 0xFFFF),        # uint16
    5: ("i", 4, 0x7FFFFFFF),    # sint32
    6: ("I", 4, 0xFFFFFFFF),    # uint32
    7: ("s", 1, None),          # string
    8: ("f", 4, None),          # float32
    9: ("d", 8, None),          # float64
    10: ("B", 1, 0x00),         # uint8z
    11: ("H", 2, 0x0000),       # uint16z
    12: ("I", 4, 0x00000000),   # uint32z
    13: ("B", 1, 0xFF),         # byte
    14: ("q", 8, 0x7FFFFFFFFFFFFFFF),  # sint64
    15: ("Q", 8, 0xFFFFFFFFFFFFFFFF),  # uint64
    16: ("Q", 8, 0x0000000000000000),  # uint64z
}

FIT_SPORT_MAP: dict[int, str] = {
    0: "generic",
    1: "running",
    2: "cycling",
    5: "swimming",
    10: "training",
    11: "walking",
    17: "hiking",
    20: "soccer",
    21: "tennis",
    22: "american_football",
    23: "basketball",
}


def fit_crc16(data: bytes) -> int:
    """Compute Garmin FIT nibble-table CRC-16."""
    crc_table = (
        0x0000, 0xCC01, 0xD801, 0x1400, 0xF001, 0x3C00, 0x2800, 0xE401,
        0xA001, 0x6C00, 0x7800, 0xB401, 0x5000, 0x9C01, 0x8801, 0x4400,
    )
    crc = 0
    for byte in data:
        tmp = crc_table[crc & 0x0F]
        crc = (crc >> 4) & 0x0FFF
        crc ^= tmp ^ crc_table[byte & 0x0F]
        tmp = crc_table[crc & 0x0F]
        crc = (crc >> 4) & 0x0FFF
        crc ^= tmp ^ crc_table[(byte >> 4) & 0x0F]
    return crc & 0xFFFF


@dataclass
class FitRecordPoint:
    ts_utc: float
    lat: float | None = None
    lon: float | None = None
    hr: float | None = None
    speed_mps: float | None = None
    distance_m: float | None = None
    cadence_spm: float | None = None
    altitude_m: float | None = None
    vertical_osc_mm: float | None = None
    stance_time_ms: float | None = None
    step_length_mm: float | None = None


@dataclass
class FitImuSample:
    ts_utc: float
    ax_mps2: float
    ay_mps2: float
    az_mps2: float
    gx_rads: float | None = None
    gy_rads: float | None = None
    gz_rads: float | None = None


@dataclass
class FitSensorCalibration:
    sensor_type: int = 0  # 0=accelerometer, 1=gyroscope, 2=compass
    calibration_factor: float = 1.0
    calibration_divisor: float = 1000.0
    level_shift: float = 0.0
    offset_cal: tuple[float, float, float] = (0.0, 0.0, 0.0)
    orientation_matrix: tuple[float, ...] = (1.0, 0.0, 0.0, 0.0, 1.0, 0.0, 0.0, 0.0, 1.0)

    def apply(self, raw_x: float, raw_y: float, raw_z: float) -> tuple[float, float, float]:
        """Convert raw SensorLogger counts to calibrated physical units (g for accel, deg/s for gyro)."""
        scale = self.calibration_factor / self.calibration_divisor if self.calibration_divisor else 1.0
        ox, oy, oz = self.offset_cal
        cx = (raw_x - self.level_shift) * scale - ox
        cy = (raw_y - self.level_shift) * scale - oy
        cz = (raw_z - self.level_shift) * scale - oz
        m = self.orientation_matrix
        if len(m) == 9:
            rx = m[0] * cx + m[1] * cy + m[2] * cz
            ry = m[3] * cx + m[4] * cy + m[5] * cz
            rz = m[6] * cx + m[7] * cy + m[8] * cz
            return (rx, ry, rz)
        return (cx, cy, cz)


@dataclass
class ParsedFitActivity:
    sport: str = "generic"
    sport_code: int | None = None
    sub_sport_code: int | None = None
    start_ts_utc: float | None = None
    total_elapsed_s: float | None = None
    total_distance_m: float | None = None
    avg_hr: float | None = None
    max_hr: float | None = None
    crc_valid: bool | None = None
    records: list[FitRecordPoint] = field(default_factory=list)
    accel_samples: list[FitImuSample] = field(default_factory=list)
    gyro_samples: list[tuple[float, float, float, float]] = field(default_factory=list)
    hrv_rr_ms: list[float] = field(default_factory=list)
    accel_cal: FitSensorCalibration | None = None
    gyro_cal: FitSensorCalibration | None = None
    developer_fields: dict[tuple[int, int], dict[str, Any]] = field(default_factory=dict)
    message_counts: dict[int, int] = field(default_factory=dict)

    def to_track_points(self) -> list[tuple[datetime, float, float, float | None, float | None, float | None]]:
        """Convert GPS records to `(dt_utc, lat, lon, hr, speed_mps, hacc)` tuples for `football_store`."""
        pts: list[tuple[datetime, float, float, float | None, float | None, float | None]] = []
        for r in self.records:
            if r.lat is None or r.lon is None:
                continue
            if not (-90.0 <= r.lat <= 90.0 and -180.0 <= r.lon <= 180.0):
                continue
            dt = datetime.fromtimestamp(r.ts_utc, tz=timezone.utc)
            pts.append((dt, r.lat, r.lon, r.hr, r.speed_mps, None))
        return pts

    def summary(self) -> dict[str, Any]:
        gps_pts = [r for r in self.records if r.lat is not None and r.lon is not None]
        hr_pts = [r.hr for r in self.records if r.hr is not None]
        cad_pts = [r.cadence_spm for r in self.records if r.cadence_spm is not None and r.cadence_spm > 0]
        spd_pts = [r.speed_mps for r in self.records if r.speed_mps is not None and r.speed_mps >= 0]
        accel_hz = 0.0
        if len(self.accel_samples) >= 2:
            dur = self.accel_samples[-1].ts_utc - self.accel_samples[0].ts_utc
            if dur > 0.1:
                accel_hz = round((len(self.accel_samples) - 1) / dur, 2)
        return {
            "sport": self.sport,
            "startTsUtc": self.start_ts_utc,
            "totalElapsedS": round(self.total_elapsed_s, 1) if self.total_elapsed_s is not None else None,
            "totalDistanceM": round(self.total_distance_m, 1) if self.total_distance_m is not None else None,
            "recordCount": len(self.records),
            "gpsPointCount": len(gps_pts),
            "hrSampleCount": len(hr_pts),
            "avgHr": round(sum(hr_pts) / len(hr_pts), 1) if hr_pts else self.avg_hr,
            "maxHr": round(max(hr_pts), 1) if hr_pts else self.max_hr,
            "avgCadenceSpm": round(sum(cad_pts) / len(cad_pts), 1) if cad_pts else None,
            "maxSpeedKmh": round(max(spd_pts) * 3.6, 2) if spd_pts else None,
            "accelSampleCount": len(self.accel_samples),
            "accelSampleHz": accel_hz,
            "gyroSampleCount": len(self.gyro_samples),
            "hrvCount": len(self.hrv_rr_ms),
            "crcValid": self.crc_valid,
        }


def _decode_field_value(raw: bytes, base_type_raw: int, endian: str) -> Any:
    bt = base_type_raw & 0x1F
    spec = _BASE_TYPES.get(bt)
    if spec is None:
        return None
    code, elem_sz, invalid = spec
    if code == "s":
        nul = raw.find(b"\x00")
        trimmed = raw if nul == -1 else raw[:nul]
        return trimmed.decode("utf-8", errors="ignore").strip()
    if len(raw) < elem_sz:
        return None
    count = len(raw) // elem_sz
    fmt = f"{endian}{count}{code}"
    try:
        vals = struct.unpack_from(fmt, raw, 0)
    except struct.error:
        return None

    if count == 1:
        v = vals[0]
        if code in ("f", "d"):
            return v if math.isfinite(v) else None
        if invalid is not None and v == invalid:
            return None
        return v

    out: list[Any] = []
    for v in vals:
        if code in ("f", "d"):
            out.append(v if math.isfinite(v) else None)
        elif invalid is not None and v == invalid:
            out.append(None)
        else:
            out.append(v)
    return out


def _as_list(val: Any) -> list[Any]:
    if val is None:
        return []
    if isinstance(val, list):
        return val
    return [val]


def _auto_scale_accel_unit(samples: list[FitImuSample], has_explicit_cal: bool) -> None:
    """Verify accel unit magnitude so stationary/mean gravity is in m/s^2 (~9.81) rather than g (~1.0) or mG (~1000)."""
    if has_explicit_cal or len(samples) < 5:
        return
    mags = [
        math.sqrt(s.ax_mps2 * s.ax_mps2 + s.ay_mps2 * s.ay_mps2 + s.az_mps2 * s.az_mps2)
        for s in samples[: min(len(samples), 500)]
    ]
    mags.sort()
    med = mags[len(mags) // 2]
    if 0.4 <= med <= 3.0:
        # Already in g -> convert to m/s^2
        for s in samples:
            s.ax_mps2 *= GRAVITY_MPS2
            s.ay_mps2 *= GRAVITY_MPS2
            s.az_mps2 *= GRAVITY_MPS2
    elif 400.0 <= med <= 3000.0:
        # Raw milli-g counts -> convert to m/s^2
        factor = GRAVITY_MPS2 / 1000.0
        for s in samples:
            s.ax_mps2 *= factor
            s.ay_mps2 *= factor
            s.az_mps2 *= factor


def parse_fit_bytes(raw_bytes: bytes, *, verify_crc: bool = True) -> ParsedFitActivity:
    """Decode a Garmin `.FIT` binary buffer into records, session metadata, HRV, and 25 Hz IMU samples."""
    if len(raw_bytes) < 14 or raw_bytes[8:12] != b".FIT":
        raise ValueError("Invalid FIT file header (missing '.FIT' signature)")

    hdr_size = raw_bytes[0]
    if hdr_size < 12 or hdr_size > len(raw_bytes):
        raise ValueError(f"Invalid FIT header size: {hdr_size}")
    data_size = struct.unpack_from("<I", raw_bytes, 4)[0]
    data_end = min(len(raw_bytes), hdr_size + data_size)

    crc_valid: bool | None = None
    if verify_crc and data_end + 2 <= len(raw_bytes):
        expected_crc = struct.unpack_from("<H", raw_bytes, data_end)[0]
        calc_crc = fit_crc16(raw_bytes[:data_end])
        crc_valid = calc_crc == expected_crc

    result = ParsedFitActivity(crc_valid=crc_valid)
    local_defs: dict[int, tuple[int, str, list[tuple[int, int, int]], list[tuple[int, int, int]]]] = {}
    last_timestamp: int = 0
    # Timestamp correlation anchor (system_timestamp -> utc_timestamp)
    ts_corr_offset_s: float = 0.0
    has_ts_corr = False

    # Deferred raw IMU blocks so calibration arriving later in the file can still be applied
    raw_accel_blocks: list[tuple[float, list[int], list[float], list[float], list[float], bool]] = []
    raw_gyro_blocks: list[tuple[float, list[int], list[float], list[float], list[float], bool]] = []

    pos = hdr_size
    while pos < data_end:
        hdr = raw_bytes[pos]
        pos += 1

        if hdr & 0x80:
            # Compressed timestamp header
            local_type = (hdr >> 5) & 0x03
            time_offset = hdr & 0x1F
            defn = local_defs.get(local_type)
            if defn is None:
                break
            gnum, endian, fdefs, ddefs = defn
            if (time_offset >= (last_timestamp & 0x1F)):
                cur_ts = (last_timestamp & ~0x1F) | time_offset
            else:
                cur_ts = ((last_timestamp & ~0x1F) + 0x20) | time_offset
            last_timestamp = cur_ts
            compressed_ts: int | None = cur_ts
        elif hdr & 0x40:
            # Definition message
            has_dev = bool(hdr & 0x20)
            local_type = hdr & 0x0F
            if pos + 5 > data_end:
                break
            arch = raw_bytes[pos + 1]
            endian = ">" if arch else "<"
            gnum = struct.unpack_from(f"{endian}H", raw_bytes, pos + 2)[0]
            nfields = raw_bytes[pos + 4]
            pos += 5
            fdefs = []
            for _ in range(nfields):
                if pos + 3 > data_end:
                    break
                fdefs.append((raw_bytes[pos], raw_bytes[pos + 1], raw_bytes[pos + 2]))
                pos += 3
            ddefs = []
            if has_dev and pos < data_end:
                ndev = raw_bytes[pos]
                pos += 1
                for _ in range(ndev):
                    if pos + 3 > data_end:
                        break
                    ddefs.append((raw_bytes[pos], raw_bytes[pos + 1], raw_bytes[pos + 2]))
                    pos += 3
            local_defs[local_type] = (gnum, endian, fdefs, ddefs)
            continue
        else:
            # Normal data message
            local_type = hdr & 0x0F
            defn = local_defs.get(local_type)
            if defn is None:
                break
            gnum, endian, fdefs, ddefs = defn
            compressed_ts = None

        result.message_counts[gnum] = result.message_counts.get(gnum, 0) + 1

        fields: dict[int, Any] = {}
        for fid, fsz, btype in fdefs:
            if pos + fsz > data_end:
                pos = data_end
                break
            chunk = raw_bytes[pos : pos + fsz]
            pos += fsz
            val = _decode_field_value(chunk, btype, endian)
            if val is not None:
                fields[fid] = val

        dev_vals: dict[tuple[int, int], Any] = {}
        for dfid, dfsz, dev_idx in ddefs:
            if pos + dfsz > data_end:
                pos = data_end
                break
            chunk = raw_bytes[pos : pos + dfsz]
            pos += dfsz
            meta = result.developer_fields.get((dev_idx, dfid))
            btype = int(meta["base_type"]) if meta and meta.get("base_type") is not None else 13
            dev_vals[(dev_idx, dfid)] = _decode_field_value(chunk, btype, endian)

        if 253 in fields and isinstance(fields[253], int):
            last_timestamp = fields[253]
        elif compressed_ts is not None and 253 not in fields:
            fields[253] = compressed_ts

        if gnum == MESG_FIELD_DESCRIPTION:
            dev_idx = int(fields.get(0) or 0)
            fnum = int(fields.get(1) or 0)
            result.developer_fields[(dev_idx, fnum)] = {
                "base_type": fields.get(2),
                "name": str(fields.get(3) or ""),
                "scale": fields.get(6),
                "offset": fields.get(7),
                "units": str(fields.get(8) or ""),
            }

        elif gnum == MESG_SESSION:
            sc = fields.get(5)
            if isinstance(sc, int):
                result.sport_code = sc
                result.sport = FIT_SPORT_MAP.get(sc, f"sport_{sc}")
            ssc = fields.get(6)
            if isinstance(ssc, int):
                result.sub_sport_code = ssc
            st = fields.get(2)
            if isinstance(st, int):
                result.start_ts_utc = float(st + FIT_EPOCH_UNIX)
            el = fields.get(7)
            if isinstance(el, int):
                result.total_elapsed_s = el / 1000.0
            dist = fields.get(9)
            if isinstance(dist, int):
                result.total_distance_m = dist / 100.0
            ahr = fields.get(16)
            if isinstance(ahr, int):
                result.avg_hr = float(ahr)
            mhr = fields.get(17)
            if isinstance(mhr, int):
                result.max_hr = float(mhr)

        elif gnum == MESG_RECORD:
            ts_raw = fields.get(253)
            if not isinstance(ts_raw, int):
                continue
            ts_utc = float(ts_raw + FIT_EPOCH_UNIX)
            lat_raw = fields.get(0)
            lon_raw = fields.get(1)
            lat = lat_raw * SEMICIRCLES_TO_DEG if isinstance(lat_raw, int) else None
            lon = lon_raw * SEMICIRCLES_TO_DEG if isinstance(lon_raw, int) else None
            alt_raw = fields.get(78) if 78 in fields else fields.get(2)
            alt = (alt_raw / 5.0 - 500.0) if isinstance(alt_raw, int) else None
            hr_raw = fields.get(3)
            hr = float(hr_raw) if isinstance(hr_raw, int) and 30 <= hr_raw <= 230 else None
            cad_raw = fields.get(4)
            frac_cad = fields.get(53)
            cad: float | None = None
            if isinstance(cad_raw, int):
                cad = float(cad_raw) + (float(frac_cad) / 128.0 if isinstance(frac_cad, int) else 0.0)
                # Running cadence in FIT is strides/min (single foot) -> steps/min is 2x for running
                if result.sport in ("running", "walking", "soccer", "generic") and 40.0 <= cad <= 120.0:
                    cad *= 2.0
            dist_raw = fields.get(5)
            dist = dist_raw / 100.0 if isinstance(dist_raw, int) else None
            spd_raw = fields.get(73) if 73 in fields else fields.get(6)
            spd = spd_raw / 1000.0 if isinstance(spd_raw, int) else None
            vosc = fields.get(39) / 10.0 if isinstance(fields.get(39), int) else None
            stance = fields.get(41) / 10.0 if isinstance(fields.get(41), int) else None
            step_len = fields.get(85) / 10.0 if isinstance(fields.get(85), int) else None

            result.records.append(
                FitRecordPoint(
                    ts_utc=ts_utc,
                    lat=lat,
                    lon=lon,
                    hr=hr,
                    speed_mps=spd,
                    distance_m=dist,
                    cadence_spm=cad,
                    altitude_m=alt,
                    vertical_osc_mm=vosc,
                    stance_time_ms=stance,
                    step_length_mm=step_len,
                )
            )

        elif gnum == MESG_HRV:
            rr_vals = _as_list(fields.get(0))
            for rv in rr_vals:
                if isinstance(rv, int) and 200 <= rv <= 2500:
                    result.hrv_rr_ms.append(float(rv))

        elif gnum == MESG_TIMESTAMP_CORRELATION:
            utc_ts = fields.get(253)
            sys_ts = fields.get(1)
            utc_ms = float(fields.get(4) or 0) / 1000.0
            sys_ms = float(fields.get(5) or 0) / 1000.0
            if isinstance(utc_ts, int) and isinstance(sys_ts, int):
                ts_corr_offset_s = (utc_ts + utc_ms) - (sys_ts + sys_ms)
                has_ts_corr = True

        elif gnum == MESG_THREE_D_SENSOR_CALIBRATION:
            stype = int(fields.get(0) or 0)
            cfac = float(fields.get(1) or 1.0)
            cdiv = float(fields.get(2) or 1000.0)
            lshift = float(fields.get(3) or 0.0)
            ocal_raw = _as_list(fields.get(4))
            ocal = (
                float(ocal_raw[0] or 0.0) if len(ocal_raw) > 0 else 0.0,
                float(ocal_raw[1] or 0.0) if len(ocal_raw) > 1 else 0.0,
                float(ocal_raw[2] or 0.0) if len(ocal_raw) > 2 else 0.0,
            )
            omat_raw = _as_list(fields.get(5))
            if len(omat_raw) == 9 and all(v is not None for v in omat_raw):
                omat = tuple(float(v) / 65535.0 for v in omat_raw)
            else:
                omat = (1.0, 0.0, 0.0, 0.0, 1.0, 0.0, 0.0, 0.0, 1.0)
            cal = FitSensorCalibration(
                sensor_type=stype,
                calibration_factor=cfac,
                calibration_divisor=cdiv,
                level_shift=lshift,
                offset_cal=ocal,
                orientation_matrix=omat,
            )
            if stype == 0:
                result.accel_cal = cal
            elif stype == 1:
                result.gyro_cal = cal

        elif gnum == MESG_ACCELEROMETER_DATA:
            ts_raw = fields.get(253)
            if not isinstance(ts_raw, int):
                continue
            ts_ms = float(fields.get(0) or 0) / 1000.0
            base_utc = float(ts_raw + FIT_EPOCH_UNIX) + ts_ms
            if has_ts_corr and ts_raw < 600_000_000:
                base_utc += ts_corr_offset_s
            offsets = [int(v) for v in _as_list(fields.get(1)) if isinstance(v, int)]
            # Prefer pre-calibrated float fields (5,6,7) if present; else raw counts (2,3,4)
            if 5 in fields and 6 in fields and 7 in fields:
                xs = [float(v) for v in _as_list(fields.get(5)) if v is not None]
                ys = [float(v) for v in _as_list(fields.get(6)) if v is not None]
                zs = [float(v) for v in _as_list(fields.get(7)) if v is not None]
                precal = True
            else:
                xs = [float(v) for v in _as_list(fields.get(2)) if v is not None]
                ys = [float(v) for v in _as_list(fields.get(3)) if v is not None]
                zs = [float(v) for v in _as_list(fields.get(4)) if v is not None]
                precal = False
            n = min(len(xs), len(ys), len(zs))
            if n > 0:
                if len(offsets) < n:
                    step_ms = int(round(1000.0 / max(1, n)))
                    offsets = [i * step_ms for i in range(n)]
                raw_accel_blocks.append((base_utc, offsets[:n], xs[:n], ys[:n], zs[:n], precal))

        elif gnum == MESG_GYROSCOPE_DATA:
            ts_raw = fields.get(253)
            if not isinstance(ts_raw, int):
                continue
            ts_ms = float(fields.get(0) or 0) / 1000.0
            base_utc = float(ts_raw + FIT_EPOCH_UNIX) + ts_ms
            if has_ts_corr and ts_raw < 600_000_000:
                base_utc += ts_corr_offset_s
            offsets = [int(v) for v in _as_list(fields.get(1)) if isinstance(v, int)]
            if 5 in fields and 6 in fields and 7 in fields:
                xs = [float(v) for v in _as_list(fields.get(5)) if v is not None]
                ys = [float(v) for v in _as_list(fields.get(6)) if v is not None]
                zs = [float(v) for v in _as_list(fields.get(7)) if v is not None]
                precal = True
            else:
                xs = [float(v) for v in _as_list(fields.get(2)) if v is not None]
                ys = [float(v) for v in _as_list(fields.get(3)) if v is not None]
                zs = [float(v) for v in _as_list(fields.get(4)) if v is not None]
                precal = False
            n = min(len(xs), len(ys), len(zs))
            if n > 0:
                if len(offsets) < n:
                    step_ms = int(round(1000.0 / max(1, n)))
                    offsets = [i * step_ms for i in range(n)]
                raw_gyro_blocks.append((base_utc, offsets[:n], xs[:n], ys[:n], zs[:n], precal))

    # Materialize calibrated 25 Hz accel samples
    acal = result.accel_cal
    for base_utc, offsets, xs, ys, zs, precal in raw_accel_blocks:
        for i in range(len(xs)):
            t = base_utc + offsets[i] / 1000.0
            if precal:
                # FIT calibrated_accel is in g -> convert to m/s^2
                ax, ay, az = xs[i] * GRAVITY_MPS2, ys[i] * GRAVITY_MPS2, zs[i] * GRAVITY_MPS2
            elif acal is not None:
                gx, gy, gz = acal.apply(xs[i], ys[i], zs[i])
                ax, ay, az = gx * GRAVITY_MPS2, gy * GRAVITY_MPS2, gz * GRAVITY_MPS2
            else:
                ax, ay, az = xs[i], ys[i], zs[i]
            result.accel_samples.append(FitImuSample(ts_utc=t, ax_mps2=ax, ay_mps2=ay, az_mps2=az))

    _auto_scale_accel_unit(result.accel_samples, has_explicit_cal=(acal is not None))

    gcal = result.gyro_cal
    for base_utc, offsets, xs, ys, zs, precal in raw_gyro_blocks:
        for i in range(len(xs)):
            t = base_utc + offsets[i] / 1000.0
            if precal:
                gx, gy, gz = math.radians(xs[i]), math.radians(ys[i]), math.radians(zs[i])
            elif gcal is not None:
                dx, dy, dz = gcal.apply(xs[i], ys[i], zs[i])
                gx, gy, gz = math.radians(dx), math.radians(dy), math.radians(dz)
            else:
                gx, gy, gz = math.radians(xs[i]), math.radians(ys[i]), math.radians(zs[i])
            result.gyro_samples.append((t, gx, gy, gz))

    # Merge nearest gyro sample into accel_samples if both streams exist
    if result.accel_samples and result.gyro_samples:
        gi = 0
        gn = len(result.gyro_samples)
        for s in result.accel_samples:
            while gi + 1 < gn and abs(result.gyro_samples[gi + 1][0] - s.ts_utc) <= abs(result.gyro_samples[gi][0] - s.ts_utc):
                gi += 1
            if abs(result.gyro_samples[gi][0] - s.ts_utc) <= 0.05:
                _, s.gx_rads, s.gy_rads, s.gz_rads = result.gyro_samples[gi]

    if result.start_ts_utc is None and result.records:
        result.start_ts_utc = result.records[0].ts_utc
    return result
