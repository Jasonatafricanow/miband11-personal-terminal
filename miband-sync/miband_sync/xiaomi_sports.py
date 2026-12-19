"""Xiaomi MiWear `TYPE_SPORTS` (file_type=1) binary parsers + GPX track writer.

Ports Gadgetbridge's verified `WorkoutSummaryParser` & `WorkoutGpsParser` layouts
(covering Outdoor Run/Walk, Cycling, Indoor Cycling, Treadmill, Freestyle/Strength/Soccer,
HIIT, Pool Swimming, Elliptical, Rowing, Jump Rope) plus a resilient future-version
header probe so newer Mi Band 11 firmware summary versions never drop workout metadata.
"""

from __future__ import annotations

import json
import math
import struct
import zlib
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from xml.sax.saxutils import escape as xml_escape

from .raw_store import SportWorkoutRow, SportWorkoutSampleRow

DETAIL_DETAILS = 0
DETAIL_SUMMARY = 1
DETAIL_GPS_TRACK = 2

# Subtype codes for file_type == 1 (SPORTS)
SUBTYPE_OUTDOOR_RUNNING = 0x01
SUBTYPE_OUTDOOR_WALKING_V1 = 0x02
SUBTYPE_TREADMILL = 0x03
SUBTYPE_OUTDOOR_CYCLING_V2 = 0x06
SUBTYPE_INDOOR_CYCLING = 0x07
SUBTYPE_FREESTYLE = 0x08
SUBTYPE_POOL_SWIMMING = 0x09
SUBTYPE_ELLIPTICAL = 0x0B
SUBTYPE_ROWING = 0x0D
SUBTYPE_JUMP_ROPE = 0x0E
SUBTYPE_HIIT = 0x10
SUBTYPE_OUTDOOR_WALKING_V2 = 0x16
SUBTYPE_OUTDOOR_CYCLING = 0x17

# Xiaomi workout type code -> (Health Connect exerciseType slug, Chinese title)
XIAOMI_WORKOUT_TYPE_MAP: dict[int, tuple[str, str]] = {
    1: ("running", "户外跑步"),
    2: ("walking", "户外健走"),
    3: ("hiking", "徒步"),
    4: ("hiking", "登山"),
    5: ("running", "越野跑"),
    6: ("biking", "户外骑行"),
    7: ("biking_stationary", "室内单车"),
    8: ("exercise_other", "自由训练"),
    9: ("swimming_pool", "泳池游泳"),
    10: ("swimming_open_water", "公开水域游泳"),
    11: ("elliptical", "椭圆机"),
    12: ("yoga", "瑜伽"),
    13: ("rowing_machine", "划船机"),
    14: ("jump_rope", "跳绳"),
    15: ("walking", "户外健走"),
    16: ("hiit", "HIIT 高强度间歇"),
    17: ("exercise_other", "铁人三项"),
    200: ("rock_climbing", "攀岩"),
    207: ("walking", "竞走"),
    300: ("stair_climbing_machine", "踏步机"),
    301: ("stair_climbing", "爬楼梯"),
    302: ("stair_climbing_machine", "踏步机"),
    303: ("strength_training", "核心训练"),
    304: ("stretching", "柔韧性训练"),
    305: ("pilates", "普拉提"),
    306: ("gymnastics", "体操"),
    307: ("stretching", "拉伸"),
    308: ("strength_training", "力量训练"),
    309: ("high_intensity_interval_training", "交叉训练"),
    310: ("calisthenics", "有氧操"),
    311: ("strength_training", "体能训练"),
    313: ("strength_training", "哑铃训练"),
    314: ("strength_training", "杠铃训练"),
    315: ("weightlifting", "举重"),
    316: ("strength_training", "硬拉训练"),
    317: ("hiit", "波比跳"),
    318: ("calisthenics", "仰卧起坐"),
    319: ("strength_training", "功能性训练"),
    320: ("strength_training", "上肢训练"),
    321: ("strength_training", "下肢训练"),
    322: ("strength_training", "腹肌训练"),
    323: ("strength_training", "背部训练"),
    324: ("biking_stationary", "动感单车"),
    330: ("martial_arts", "有氧搏击"),
    331: ("hiit", "战绳"),
    333: ("walking", "室内健走"),
    399: ("exercise_other", "室内健身"),
    500: ("boxing", "拳击"),
    502: ("martial_arts", "武术"),
    503: ("martial_arts", "太极"),
    600: ("soccer", "足球"),
    601: ("basketball", "篮球"),
    602: ("volleyball", "排球"),
    607: ("table_tennis", "乒乓球"),
    608: ("badminton", "羽毛球"),
    609: ("tennis", "网球"),
    616: ("soccer", "沙滩足球"),
    619: ("golf", "高尔夫"),
    621: ("soccer", "室内足球"),
    708: ("snowboarding", "单板滑雪"),
    709: ("skiing", "滑雪"),
    807: ("frisbee_disc", "飞盘"),
}

SPORTS_SUBTYPE_DEFAULT_MAP: dict[int, tuple[str, str]] = {
    SUBTYPE_OUTDOOR_RUNNING: ("running", "户外跑步"),
    SUBTYPE_OUTDOOR_WALKING_V1: ("walking", "户外健走"),
    SUBTYPE_TREADMILL: ("treadmill", "跑步机"),
    SUBTYPE_OUTDOOR_CYCLING_V2: ("biking", "户外骑行"),
    SUBTYPE_INDOOR_CYCLING: ("biking_stationary", "室内单车"),
    SUBTYPE_FREESTYLE: ("exercise_other", "自由训练"),
    SUBTYPE_POOL_SWIMMING: ("swimming_pool", "泳池游泳"),
    SUBTYPE_ELLIPTICAL: ("elliptical", "椭圆机"),
    SUBTYPE_ROWING: ("rowing_machine", "划船机"),
    SUBTYPE_JUMP_ROPE: ("jump_rope", "跳绳"),
    SUBTYPE_HIIT: ("hiit", "HIIT 高强度间歇"),
    SUBTYPE_OUTDOOR_WALKING_V2: ("walking", "户外运动"),
    SUBTYPE_OUTDOOR_CYCLING: ("biking", "户外骑行"),
}


def resolve_sport_meta(file_subtype: int, xiaomi_type: int | None) -> tuple[str, str]:
    if xiaomi_type is not None and xiaomi_type in XIAOMI_WORKOUT_TYPE_MAP:
        return XIAOMI_WORKOUT_TYPE_MAP[xiaomi_type]
    return SPORTS_SUBTYPE_DEFAULT_MAP.get(file_subtype, ("exercise_other", "运动训练"))


def _verify_or_strip_crc(data: bytes) -> bytes | None:
    if len(data) < 12:
        return None
    calc = zlib.crc32(data[:-4]) & 0xFFFFFFFF
    exp = struct.unpack_from("<I", data, len(data) - 4)[0]
    if calc == exp:
        return data[:-4]
    # Tolerate legacy missing-pad / no-CRC blobs (same heuristic as Gadgetbridge fixAndWrap)
    if len(data) >= 16 and data[7] == 0:
        return data[:-4]
    return None


class _FieldSpecReader:
    """Sequential little-endian reader mirroring Gadgetbridge `XiaomiSimpleActivityParser`."""

    def __init__(self, body: bytes, offset: int) -> None:
        self.body = body
        self.pos = offset
        self.values: dict[str, Any] = {}
        self.last_byte: int = 0

    def remaining(self) -> int:
        return max(0, len(self.body) - self.pos)

    def read_u8(self, key: str | None = None) -> int | None:
        if self.pos + 1 > len(self.body):
            return None
        v = self.body[self.pos]
        self.pos += 1
        self.last_byte = v
        if key:
            self.values[key] = v
        return v

    def read_u16(self, key: str | None = None) -> int | None:
        if self.pos + 2 > len(self.body):
            return None
        v = struct.unpack_from("<H", self.body, self.pos)[0]
        self.pos += 2
        if key:
            self.values[key] = v
        return v

    def read_u32(self, key: str | None = None) -> int | None:
        if self.pos + 4 > len(self.body):
            return None
        v = struct.unpack_from("<I", self.body, self.pos)[0]
        self.pos += 4
        if key:
            self.values[key] = v
        return v

    def read_f32(self, key: str | None = None) -> float | None:
        if self.pos + 4 > len(self.body):
            return None
        v = struct.unpack_from("<f", self.body, self.pos)[0]
        self.pos += 4
        if key and math.isfinite(v):
            self.values[key] = v
        return v if math.isfinite(v) else None

    def skip(self, n: int) -> None:
        if n <= 0:
            return
        if n == 1 and self.pos < len(self.body):
            self.last_byte = self.body[self.pos]
        self.pos = min(len(self.body), self.pos + n)

    def skip_if_prev_route_byte(self, n: int) -> None:
        if self.last_byte in (0xFC, 0xFD, 0xFF):
            self.skip(n)


def _decode_summary_fields(subtype: int, version: int, body: bytes) -> dict[str, Any] | None:
    """Decode known Gadgetbridge summary layouts; returns dict of extracted metrics or None."""
    if len(body) < 12:
        return None

    def _r(header_size: int) -> _FieldSpecReader | None:
        if 8 + header_size >= len(body):
            return None
        return _FieldSpecReader(body, 8 + header_size)

    # 1. Freestyle / Strength / Ball Sports / Soccer (`0x08`)
    if subtype == SUBTYPE_FREESTYLE:
        hs_map = {5: 3, 7: 5, 8: 6, 9: 6, 10: 6, 11: 7}
        hs = hs_map.get(version)
        if hs is None:
            return None
        r = _r(hs)
        if not r:
            return None
        r.read_u32("time_start")
        r.read_u32("time_end")
        r.read_u32("active_sec")
        r.read_u16("calories_burnt")
        r.read_u8("hr_avg")
        r.read_u8("hr_max")
        r.read_u8("hr_min")
        if version > 5:
            r.skip(6)
        r.read_f32("te_aerobic")
        if version > 6:
            r.skip(1)
        r.skip(1)
        r.read_u16("recovery_hours")
        r.read_u32("z_extreme")
        r.read_u32("z_anaerobic")
        r.read_u32("z_aerobic")
        r.read_u32("z_fat_burn")
        r.read_u32("z_warm_up")
        if version == 5:
            r.skip(10)
            r.read_u16("xiaomi_type")
        else:
            if version >= 11:
                r.skip(5)
            r.read_u16("calories_total")
            r.skip(4)
            r.read_f32("te_anaerobic")
            r.skip(1)
            if version >= 11:
                r.skip(5)
            r.read_u16("xiaomi_type")
            r.skip(2)
            r.skip(4)  # time_goal
            r.skip(2)  # cal_goal
            r.read_u16("workout_load")
        return r.values

    # 2. Outdoor Walking / Running / Hiking / Soccer GPS V2 (`0x16`)
    if subtype == SUBTYPE_OUTDOOR_WALKING_V2:
        hs_map = {1: 5, 2: 6, 4: 7, 5: 9, 6: 9, 9: 13}
        hs = hs_map.get(version)
        if hs is None:
            return None
        r = _r(hs)
        if not r:
            return None
        r.read_u16("xiaomi_type")
        r.read_u32("time_start")
        r.read_u32("time_end")
        r.read_u32("active_sec")
        r.skip(4)  # validDuration
        r.read_u32("distance_m")
        r.read_u16("calories_total")
        r.read_u16("calories_burnt")
        if version >= 5:
            r.read_u32("pace_avg")
        r.read_u32("pace_max")
        r.read_u32("pace_min")
        if version >= 5:
            r.read_f32("speed_avg")
        r.read_f32("speed_max")
        r.read_u32("steps")
        if version >= 5:
            r.skip(2)  # step_length_avg
            r.skip(2)  # step_rate_avg
        r.skip(2)  # step_rate_max
        r.read_u8("hr_avg")
        r.read_u8("hr_max")
        r.read_u8("hr_min")
        r.skip(20)
        r.read_f32("te_aerobic")
        if version == 1:
            r.skip(9)
        else:
            r.skip(1)
            r.read_f32("te_anaerobic")
            r.skip(6 if version >= 9 else 1)
            r.read_u8("vo2max")
            r.skip(2)
            r.read_u16("recovery_hours")
            r.skip(1)
        r.read_u32("z_extreme")
        r.read_u32("z_anaerobic")
        r.read_u32("z_aerobic")
        r.read_u32("z_fat_burn")
        r.read_u32("z_warm_up")
        if version == 6:
            r.skip(21)
            r.read_u16("workout_load")
        elif version >= 9:
            r.skip(46)
            r.read_u16("workout_load")
        return r.values

    # 3. Outdoor Cycling (`0x17`)
    if subtype == SUBTYPE_OUTDOOR_CYCLING:
        hs_map = {4: 6, 5: 6, 6: 7, 8: 8}
        hs = hs_map.get(version)
        if hs is None:
            return None
        r = _r(hs)
        if not r:
            return None
        r.read_u16("xiaomi_type")
        r.read_u32("time_start")
        r.read_u32("time_end")
        r.read_u32("active_sec")
        r.skip(4)
        r.read_u32("distance_m")
        r.read_u16("calories_total")
        r.read_u16("calories_burnt")
        r.read_u32("pace_max")
        r.read_u32("pace_min")
        if version >= 5:
            r.read_f32("speed_avg")
        r.read_f32("speed_max")
        r.read_u8("hr_avg")
        r.read_u8("hr_max")
        r.read_u8("hr_min")
        r.skip(20)  # elevation / altitude floats (5*4)
        r.read_f32("te_aerobic")
        r.skip(1)
        r.read_f32("te_anaerobic")
        r.skip(1)
        if version >= 7:
            r.skip(5)
        r.read_u8("vo2max")
        r.skip(2)
        r.read_u16("recovery_hours")
        r.skip(1)
        r.read_u32("z_extreme")
        r.read_u32("z_anaerobic")
        r.read_u32("z_aerobic")
        r.read_u32("z_fat_burn")
        r.read_u32("z_warm_up")
        if version >= 6:
            if version >= 7:
                r.skip(5)
            r.skip(14)  # goals
            r.skip(1)
            r.skip_if_prev_route_byte(8)
            r.read_u16("workout_load")
        return r.values

    # 4. Treadmill (`0x03`)
    if subtype == SUBTYPE_TREADMILL:
        hs_map = {5: 4, 9: 6, 10: 8, 11: 9, 13: 12}
        hs = hs_map.get(version)
        if hs is None:
            return None
        r = _r(hs)
        if not r:
            return None
        r.read_u32("time_start")
        r.read_u32("time_end")
        r.read_u32("active_sec")
        r.read_u32("distance_m")
        r.read_u16("calories_burnt")
        if version >= 10:
            r.read_u32("pace_avg")
        r.read_u32("pace_max")
        r.read_u32("pace_min")
        r.read_u32("steps")
        if version >= 10:
            r.skip(4)
        r.skip(2)
        r.read_u8("hr_avg")
        r.read_u8("hr_max")
        r.read_u8("hr_min")
        r.read_f32("te_aerobic")
        if version == 9:
            r.skip(4)
        else:
            if version >= 10:
                r.skip(1)
            r.read_u8("vo2max")
            if version >= 10:
                r.skip(1)
            r.skip(1)
        r.read_u16("recovery_hours")
        r.read_u32("z_extreme")
        r.read_u32("z_anaerobic")
        r.read_u32("z_aerobic")
        r.read_u32("z_fat_burn")
        r.read_u32("z_warm_up")
        return r.values

    # 5. HIIT (`0x10`)
    if subtype == SUBTYPE_HIIT and version in (5, 6):
        r = _r(4)
        if not r:
            return None
        r.read_u32("time_start")
        r.read_u32("time_end")
        r.read_u32("active_sec")
        r.read_u16("calories_burnt")
        r.read_u8("hr_avg")
        r.read_u8("hr_max")
        r.read_u8("hr_min")
        r.read_f32("te_aerobic")
        r.skip(2)
        r.read_u16("recovery_hours")
        r.read_u32("z_extreme")
        r.read_u32("z_anaerobic")
        r.read_u32("z_aerobic")
        r.read_u32("z_fat_burn")
        r.read_u32("z_warm_up")
        return r.values

    # 6. Outdoor Running / Walking V1 (`0x01`, `0x02`)
    if subtype in (SUBTYPE_OUTDOOR_RUNNING, SUBTYPE_OUTDOOR_WALKING_V1) and version in (3, 4):
        r = _r(4)
        if not r:
            return None
        r.read_u32("time_start")
        r.read_u32("time_end")
        r.read_u32("active_sec")
        r.read_u32("distance_m")
        if version == 3:
            r.read_u16("calories_burnt")
            r.read_u32("pace_max")
            r.read_u32("pace_min")
            r.read_f32("speed_max")
            r.read_u32("steps")
            r.skip(2)
        else:
            r.read_u32("calories_burnt")
            r.skip(12)
            r.read_u32("steps")
            r.skip(2)
        r.read_u8("hr_avg")
        r.read_u8("hr_max")
        r.read_u8("hr_min")
        return r.values

    # 7. Indoor Cycling (`0x07`) / Elliptical (`0x0B`) / Rowing (`0x0D`) / Jump Rope (`0x0E`) / Pool Swim (`0x09`)
    if subtype == SUBTYPE_INDOOR_CYCLING and version in (8, 9):
        r = _r(7 if version == 8 else 8)
        if not r:
            return None
        r.read_u32("time_start")
        r.read_u32("time_end")
        r.read_u32("active_sec")
        r.skip(4)
        r.read_u16("calories_burnt")
        r.skip(4)
        r.read_u8("hr_avg")
        r.read_u8("hr_max")
        r.read_u8("hr_min")
        r.read_f32("te_aerobic")
        r.skip(2)
        r.read_u16("recovery_hours")
        return r.values

    if subtype == SUBTYPE_POOL_SWIMMING and version in (6, 7, 8):
        hs = {6: 4, 7: 5, 8: 8}[version]
        r = _r(hs)
        if not r:
            return None
        r.read_u32("time_start")
        r.read_u32("time_end")
        r.read_u32("active_sec")
        r.read_u32("distance_m")
        r.read_u16("calories_burnt")
        return r.values

    if subtype in (SUBTYPE_ELLIPTICAL, SUBTYPE_ROWING, SUBTYPE_JUMP_ROPE):
        hs_tbl = {
            SUBTYPE_ELLIPTICAL: {3: 4, 4: 4, 5: 4, 6: 4},
            SUBTYPE_ROWING: {4: 4, 6: 5, 7: 5, 8: 6},
            SUBTYPE_JUMP_ROPE: {3: 5, 5: 5, 7: 6},
        }
        hs = hs_tbl[subtype].get(version)
        if hs is None:
            return None
        r = _r(hs)
        if not r:
            return None
        r.read_u32("time_start")
        r.read_u32("time_end")
        r.read_u32("active_sec")
        r.read_u16("calories_burnt")
        if subtype == SUBTYPE_ELLIPTICAL:
            r.read_u32("steps")
            if version >= 6:
                r.skip(2)
            r.skip(2)
        r.read_u8("hr_avg")
        r.read_u8("hr_max")
        r.read_u8("hr_min")
        return r.values

    return None


def _probe_unknown_summary_layout(file_ts_sec: int, subtype: int, body: bytes) -> dict[str, Any] | None:
    """Resilient fallback for unseen Mi Band 11 summary versions: anchors on `file_id.ts_sec`."""
    if len(body) < 24:
        return None
    for off in range(11, min(len(body) - 12, 30)):
        t_start, t_end, active_sec = struct.unpack_from("<III", body, off)
        if abs(int(t_start) - int(file_ts_sec)) <= 10 and t_start <= t_end <= t_start + 24 * 3600:
            if 0 <= active_sec <= max(60, (t_end - t_start) + 600):
                out: dict[str, Any] = {
                    "time_start": int(t_start),
                    "time_end": int(t_end),
                    "active_sec": int(active_sec) if active_sec > 0 else max(1, int(t_end - t_start)),
                }
                # On V2 outdoor subtypes (0x16/0x17), u16 immediately before time_start is xiaomi_type
                if subtype in (SUBTYPE_OUTDOOR_WALKING_V2, SUBTYPE_OUTDOOR_CYCLING) and off >= 10:
                    cand_type = struct.unpack_from("<H", body, off - 2)[0]
                    if cand_type in XIAOMI_WORKOUT_TYPE_MAP:
                        out["xiaomi_type"] = int(cand_type)
                # Try reading immediate calories/HR for Freestyle-like layouts
                if subtype in (SUBTYPE_FREESTYLE, SUBTYPE_HIIT, SUBTYPE_ROWING, SUBTYPE_JUMP_ROPE) and off + 17 <= len(body):
                    cal, ha, hmax, hmin = struct.unpack_from("<HBBB", body, off + 12)
                    if 0 < cal < 10000:
                        out["calories_burnt"] = int(cal)
                    if 35 <= ha <= 230 and 35 <= hmax <= 240 and 30 <= hmin <= ha <= hmax:
                        out["hr_avg"] = int(ha)
                        out["hr_max"] = int(hmax)
                        out["hr_min"] = int(hmin)
                return out
    return None


def parse_workout_summary(
    file_id: Any,
    data: bytes,
    *,
    device_id: str,
    source: str = "band_sport",
) -> SportWorkoutRow | None:
    """Parse a Xiaomi `TYPE_SPORTS` `DETAIL_SUMMARY (dt=1)` file into a `SportWorkoutRow`."""
    body = _verify_or_strip_crc(data)
    if body is None or len(body) < 20:
        return None
    vals = _decode_summary_fields(file_id.subtype, file_id.version, body)
    if vals is None or not vals.get("time_start"):
        vals = _probe_unknown_summary_layout(file_id.ts_sec, file_id.subtype, body)
    if not vals:
        return None

    t_start = int(vals.get("time_start") or file_id.ts_sec)
    t_end = int(vals.get("time_end") or t_start)
    if not (1_500_000_000 <= t_start <= 4_102_444_800):
        t_start = int(file_id.ts_sec)
    if t_end <= t_start or t_end > t_start + 48 * 3600:
        active_fb = int(vals.get("active_sec") or 60)
        t_end = t_start + max(1, active_fb)
    dur_sec = int(vals.get("active_sec") or 0)
    if dur_sec <= 0 or dur_sec > (t_end - t_start) + 600:
        dur_sec = max(1, t_end - t_start)

    x_type = vals.get("xiaomi_type")
    if x_type is not None:
        x_type = int(x_type) if int(x_type) > 0 else None
    ex_type, title_cn = resolve_sport_meta(file_id.subtype, x_type)

    cal = vals.get("calories_burnt") or vals.get("calories_total")
    hr_zones = {
        k: int(vals[src_k])
        for k, src_k in (
            ("warmUp", "z_warm_up"),
            ("fatBurn", "z_fat_burn"),
            ("aerobic", "z_aerobic"),
            ("anaerobic", "z_anaerobic"),
            ("extreme", "z_extreme"),
        )
        if vals.get(src_k) and int(vals[src_k]) > 0
    }
    spd_max = vals.get("speed_max")
    if spd_max is not None and not (0.0 < float(spd_max) < 150.0):
        spd_max = None

    return SportWorkoutRow(
        device_id=device_id,
        start_ts_ms=t_start * 1000,
        end_ts_ms=t_end * 1000,
        duration_sec=dur_sec,
        file_subtype=int(file_id.subtype),
        xiaomi_type=x_type,
        exercise_type=ex_type,
        title=title_cn,
        calories=int(cal) if cal and int(cal) > 0 else None,
        distance_m=int(vals["distance_m"]) if vals.get("distance_m") and int(vals["distance_m"]) > 0 else None,
        steps=int(vals["steps"]) if vals.get("steps") and int(vals["steps"]) > 0 else None,
        hr_avg=int(vals["hr_avg"]) if vals.get("hr_avg") and 20 <= int(vals["hr_avg"]) <= 240 else None,
        hr_min=int(vals["hr_min"]) if vals.get("hr_min") and 20 <= int(vals["hr_min"]) <= 240 else None,
        hr_max=int(vals["hr_max"]) if vals.get("hr_max") and 20 <= int(vals["hr_max"]) <= 240 else None,
        pace_avg_sec_km=int(vals["pace_avg"]) if vals.get("pace_avg") and 60 <= int(vals["pace_avg"]) <= 7200 else None,
        speed_max_kmh=round(float(spd_max), 2) if spd_max is not None else None,
        training_effect_aerobic=round(float(vals["te_aerobic"]), 1)
        if vals.get("te_aerobic") and 0.0 < float(vals["te_aerobic"]) <= 5.5
        else None,
        training_effect_anaerobic=round(float(vals["te_anaerobic"]), 1)
        if vals.get("te_anaerobic") and 0.0 < float(vals["te_anaerobic"]) <= 5.5
        else None,
        workout_load=int(vals["workout_load"]) if vals.get("workout_load") and 0 < int(vals["workout_load"]) < 2000 else None,
        recovery_hours=int(vals["recovery_hours"]) if vals.get("recovery_hours") and 0 < int(vals["recovery_hours"]) < 240 else None,
        vo2max=int(vals["vo2max"]) if vals.get("vo2max") and 15 <= int(vals["vo2max"]) <= 95 else None,
        hr_zones_json=json.dumps(hr_zones, separators=(",", ":")) if hr_zones else None,
        has_gps=0,
        gpx_path=None,
        source=source,
    )


def _haversine_m(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    r = 6_371_000.0
    p1, p2 = math.radians(lat1), math.radians(lat2)
    dp = math.radians(lat2 - lat1)
    dl = math.radians(lon2 - lon1)
    a = math.sin(dp / 2.0) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2.0) ** 2
    return 2.0 * r * math.atan2(math.sqrt(a), math.sqrt(max(0.0, 1.0 - a)))


def write_workout_gpx(
    points: list[dict[str, Any]],
    out_path: Path,
    *,
    name: str = "MiBand11 Workout",
) -> Path:
    out_path = Path(out_path)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    lines = [
        '<?xml version="1.0" encoding="UTF-8"?>',
        '<gpx version="1.1" creator="miband-sync" xmlns="http://www.topografix.com/GPX/1/1">',
        f"  <trk><name>{xml_escape(name)}</name><trkseg>",
    ]
    for pt in points:
        iso = datetime.fromtimestamp(int(pt["tsSec"]), tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        ele = f"<ele>{pt['alt']:.1f}</ele>" if pt.get("alt") is not None else ""
        lines.append(f'    <trkpt lat="{pt["lat"]:.7f}" lon="{pt["lon"]:.7f}">{ele}<time>{iso}</time></trkpt>')
    lines.append("  </trkseg></trk>")
    lines.append("</gpx>")
    out_path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return out_path


_SPORT_MAX_SPEED_MPS: dict[str, float] = {
    "walking": 2.222,    # 8.0 km/h ceiling for outdoor walking (clips cold-start/multipath spikes)
    "hiking": 2.361,     # 8.5 km/h
    "running": 9.5,      # 34.2 km/h
    "soccer": 9.5,       # 34.2 km/h
    "basketball": 8.5,
    "badminton": 8.5,
    "tennis": 8.5,
    "biking": 19.0,      # 68.4 km/h
}
# Cadence threshold (>=141 spm) proving real jogging/running inside walking/hiking mode
_WALKING_JOG_CADENCE_SPS = 2.35
_WALKING_JOG_MAX_MPS = 5.0  # 18.0 km/h upper bound for cadence-confirmed jogging in walking mode


def parse_workout_details_v9(
    file_id: Any,
    data: bytes,
) -> dict[str, Any] | None:
    """Decode Mi Band 11 `TYPE_SPORTS` `DETAIL_DETAILS (dt=0)` v9 per-second telemetry.

    Verified binary layout on Mi Band 11 (`01_16_00_v9.bin`):
    - Bytes `0..18`: 7B fileId + 1B pad + 8B bitmask + 3B reserved.
    - Repeating pause/resume segments (optionally separated by a 4-byte `00 00 00 00` delimiter):
        - 23-byte segment header `<IIBIIIH`:
          `(count, start_ts_sec, marker=0x7F, seg_dist_m, seg_dur_s, seg_steps, seg_pace_sec_km)`
        - `count` contiguous 25-byte 1 Hz records:
          `byte0 & 0x0F` = steps in that second,
          `byte1`        = HR bpm (25..240),
          `u16 @ +6`     = distance delta in decimeters (0.1 m),
          `u16 @ +8`     = stride length in cm.
    """
    body = _verify_or_strip_crc(data)
    if body is None or len(body) < 42:
        return None

    pos = 19
    segments: list[dict[str, Any]] = []
    samples: list[dict[str, Any]] = []
    steps_by_sec: dict[int, int] = {}
    total_steps = 0
    total_dist_dm = 0

    while pos + 23 <= len(body):
        # Between pause/resume segments, firmware emits a 4-byte 0x00000000 separator
        if (
            pos > 19
            and body[pos : pos + 4] == b"\x00\x00\x00\x00"
            and pos + 4 + 23 <= len(body)
            and body[pos + 4 + 8] == 0x7F
        ):
            pos += 4

        count, seg_start_ts, marker, seg_dist_m, seg_dur_s, seg_steps, seg_pace = struct.unpack_from(
            "<IIBIIIH", body, pos
        )
        rec_start = pos + 23
        rec_end = rec_start + count * 25
        if (
            marker != 0x7F
            or not (1 <= count <= 86_400)
            or not (1_500_000_000 <= seg_start_ts <= 4_102_444_800)
            or rec_end > len(body)
        ):
            break

        seg_parsed_steps = 0
        seg_parsed_dm = 0
        seg_idx = len(segments)
        for idx in range(count):
            r = rec_start + idx * 25
            b0 = body[r]
            hr_raw = body[r + 1]
            dist_dm = struct.unpack_from("<H", body, r + 6)[0]
            stride_cm = struct.unpack_from("<H", body, r + 8)[0]
            step_1s = int(b0 & 0x0F)
            ts_sec = int(seg_start_ts + idx)
            hr_val = int(hr_raw) if 25 <= hr_raw <= 240 else None
            stride_val = int(stride_cm) if 15 <= stride_cm <= 250 else None
            samples.append(
                {
                    "tsSec": ts_sec,
                    "segmentIdx": seg_idx,
                    "steps": step_1s,
                    "hr": hr_val,
                    "distDm": int(dist_dm),
                    "strideCm": stride_val,
                }
            )
            steps_by_sec[ts_sec] = step_1s
            seg_parsed_steps += step_1s
            seg_parsed_dm += int(dist_dm)

        total_steps += seg_parsed_steps
        total_dist_dm += seg_parsed_dm
        segments.append(
            {
                "startTsSec": int(seg_start_ts),
                "endTsSec": int(seg_start_ts + count),
                "count": int(count),
                "distanceM": int(seg_dist_m),
                "durationSec": int(seg_dur_s),
                "steps": int(seg_steps),
                "paceSecKm": int(seg_pace) if 60 <= seg_pace <= 7200 else None,
            }
        )
        pos = rec_end

    if not segments:
        return None
    return {
        "startTsSec": int(getattr(file_id, "ts_sec", 0) or segments[0]["startTsSec"]),
        "segments": segments,
        "samples": samples,
        "stepsBySec": steps_by_sec,
        "totalSteps": int(total_steps),
        "totalDistanceM": round(total_dist_dm / 10.0, 1),
        "pauseCount": max(0, len(segments) - 1),
    }


def load_companion_workout_steps(raw_dir: Path | None, file_id: Any) -> dict[int, int] | None:
    """Locate & decode a companion `*_01_<sub:02X>_00_v*.bin` 1 Hz details file for GPS denoising."""
    if raw_dir is None:
        return None
    base = Path(raw_dir)
    if not base.is_dir():
        return None
    ts_sec = int(getattr(file_id, "ts_sec", 0) or 0)
    sub = int(getattr(file_id, "subtype", 0) or 0)
    if ts_sec <= 0:
        return None
    stamp = datetime.fromtimestamp(ts_sec, tz=timezone.utc).strftime("%Y%m%dT%H%M%S")
    candidates: list[Path] = []
    for sub_hex in {f"{sub:02X}", f"{sub:02x}"}:
        candidates.extend(sorted(base.glob(f"{stamp}_01_{sub_hex}_00_v*.bin")))
    for p in candidates:
        try:
            raw = p.read_bytes()
            if len(raw) < 42:
                continue
            parsed = parse_workout_details_v9(file_id, raw)
            if parsed and parsed.get("stepsBySec"):
                return dict(parsed["stepsBySec"])
        except Exception:
            continue
    return None


def workout_details_to_sample_rows(
    details: dict[str, Any],
    *,
    device_id: str,
    source: str = "band_sport",
) -> list[SportWorkoutSampleRow]:
    workout_start_ms = int(details.get("startTsSec") or 0) * 1000
    if workout_start_ms <= 0:
        return []
    return [
        SportWorkoutSampleRow(
            device_id=device_id,
            workout_start_ms=workout_start_ms,
            ts_sec=int(s["tsSec"]),
            segment_idx=int(s.get("segmentIdx") or 0),
            steps=int(s["steps"]) if s.get("steps") is not None else None,
            heart_rate=int(s["hr"]) if s.get("hr") is not None else None,
            dist_dm=int(s["distDm"]) if s.get("distDm") is not None else None,
            stride_cm=int(s["strideCm"]) if s.get("strideCm") is not None else None,
            source=source,
        )
        for s in (details.get("samples") or [])
    ]


def gps_points_to_sample_rows(
    points: list[dict[str, Any]],
    *,
    device_id: str,
    workout_start_ms: int,
    source: str = "band_sport",
) -> list[SportWorkoutSampleRow]:
    if workout_start_ms <= 0:
        return []
    return [
        SportWorkoutSampleRow(
            device_id=device_id,
            workout_start_ms=int(workout_start_ms),
            ts_sec=int(p["tsSec"]),
            lat=float(p["lat"]),
            lon=float(p["lon"]),
            alt_m=float(p["alt"]) if p.get("alt") is not None else None,
            acc_m=float(p["accM"]) if p.get("accM") is not None else None,
            speed_mps=float(p["speedMps"]) if p.get("speedMps") is not None else None,
            is_stationary=1 if p.get("stationaryClamped") else 0,
            source=source,
        )
        for p in points
    ]


def denoise_gps_track(
    points: list[dict[str, Any]],
    *,
    steps_by_sec: dict[int, int] | None = None,
    exercise_type: str = "walking",
    max_accuracy_m: float = 25.0,
    stationary_min_sec: int = 5,
    enable_zupt: bool = True,
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    """Two-layer GPS denoising pipeline (independently ablatable via `enable_zupt`):

    - **Layer 1 (`acc <= 25m` + physical speed gate)**:
      Deduplicates timestamps, drops poor-accuracy fixes (`accM > 25m`), clips/interpolates
      single-second multipath jumps above sport speed ceiling (`walking: 8.0 km/h`), applies
      light `[0.25, 0.50, 0.25]` smoothing on moving interior points, and computes 3-second
      sustained rolling `cleanMaxSpeedKmh`.
    - **Layer 2 (`enable_zupt=True` + 1 Hz `steps_by_sec`)**:
      Zero-Cadence Stationary Clamping (ZUPT) locks GPS `(lat, lon)` onto the anchor during any
      `>= 5s` zero-step bout (killing indoor spider-web drift), AND on step resumption re-anchors
      cleanly onto the **first valid moving GPS fix** (zero distance jump when exiting a shop)
      instead of accumulating displacement from the stale indoor anchor.
    """
    if len(points) < 2:
        return list(points), {
            "layerMode": "layer1_2_zupt" if (enable_zupt and steps_by_sec) else "layer1_acc_speed",
            "rawPoints": len(points),
            "cleanPoints": len(points),
            "accDropped": 0,
            "stationaryClamped": 0,
            "reanchoredCount": 0,
            "spikesRemoved": 0,
            "rawDistanceM": 0.0,
            "cleanDistanceM": 0.0,
            "rawMaxSpeedKmh": 0.0,
            "cleanMaxSpeedKmh": 0.0,
        }

    ordered = sorted(points, key=lambda p: int(p["tsSec"]))
    # Raw telemetry metrics before denoising
    raw_dist = 0.0
    raw_max_mps = 0.0
    for a, b in zip(ordered, ordered[1:]):
        dt = int(b["tsSec"]) - int(a["tsSec"])
        seg = _haversine_m(a["lat"], a["lon"], b["lat"], b["lon"])
        if seg < 250.0:
            raw_dist += seg
        if dt > 0:
            raw_max_mps = max(raw_max_mps, min(45.0, seg / dt))
        if a.get("speedMps") is not None and 0.0 <= float(a["speedMps"]) < 45.0:
            raw_max_mps = max(raw_max_mps, float(a["speedMps"]))
    if ordered[-1].get("speedMps") is not None and 0.0 <= float(ordered[-1]["speedMps"]) < 45.0:
        raw_max_mps = max(raw_max_mps, float(ordered[-1]["speedMps"]))

    # Layer 1a: Deduplicate identical timestamps (keep better accuracy) & drop >25m accuracy outliers
    dedup: list[dict[str, Any]] = []
    for pt in ordered:
        cp = dict(pt)
        if dedup and int(dedup[-1]["tsSec"]) == int(cp["tsSec"]):
            prev_acc = dedup[-1].get("accM")
            cur_acc = cp.get("accM")
            if cur_acc is not None and (prev_acc is None or float(cur_acc) < float(prev_acc)):
                dedup[-1] = cp
        else:
            dedup.append(cp)

    good_acc = [p for p in dedup if p.get("accM") is None or float(p["accM"]) <= max_accuracy_m]
    acc_dropped = (len(dedup) - len(good_acc)) if len(good_acc) >= 2 else 0
    work = good_acc if len(good_acc) >= 2 else dedup

    # Layer 2: Zero-Cadence Stationary Anchor Clamping (ZUPT) + First-Valid-Fix Re-Anchor on Resume
    use_zupt = bool(enable_zupt and steps_by_sec)
    stationary_flags = [False] * len(work)
    reanchor_flags = [False] * len(work)
    stationary_clamped = 0
    reanchored_count = 0
    if use_zupt and steps_by_sec:
        min_step_ts = min(steps_by_sec.keys())
        max_step_ts = max(steps_by_sec.keys())
        zero_mask = []
        for p in work:
            t = int(p["tsSec"])
            if min_step_ts <= t <= max_step_ts:
                zero_mask.append(int(steps_by_sec.get(t, 0)) == 0)
            else:
                zero_mask.append(False)

        i = 0
        while i < len(work):
            if not zero_mask[i]:
                i += 1
                continue
            j = i
            while j + 1 < len(work) and zero_mask[j + 1]:
                # Verify no non-zero steps occurred in `steps_by_sec` during a GPS gap between j and j+1
                t_cur = int(work[j]["tsSec"])
                t_nxt = int(work[j + 1]["tsSec"])
                if t_nxt > t_cur + 1 and any(int(steps_by_sec.get(t, 0)) > 0 for t in range(t_cur + 1, t_nxt)):
                    break
                j += 1
            span_sec = int(work[j]["tsSec"]) - int(work[i]["tsSec"]) + 1
            if span_sec >= stationary_min_sec:
                anchor_idx = i - 1 if i > 0 else i
                a_lat = float(work[anchor_idx]["lat"])
                a_lon = float(work[anchor_idx]["lon"])
                for k in range(i, j + 1):
                    work[k]["lat"] = a_lat
                    work[k]["lon"] = a_lon
                    work[k]["speedMps"] = 0.0
                    work[k]["stationaryClamped"] = True
                    stationary_flags[k] = True
                    stationary_clamped += 1
                # First valid moving GPS point after stationary lock re-anchors cleanly (zero jump!)
                if j + 1 < len(work):
                    reanchor_flags[j + 1] = True
                    work[j + 1]["reanchored"] = True
                    reanchored_count += 1
            i = j + 1

    # Layer 1b: Physical Velocity Gate (optionally cadence-coupled when ZUPT is enabled) + Spike Interpolation
    max_mps = _SPORT_MAX_SPEED_MPS.get(exercise_type, 10.0)
    use_cadence_cap = use_zupt and exercise_type in ("walking", "hiking")
    min_step_ts = min(steps_by_sec.keys()) if (use_zupt and steps_by_sec) else 0
    max_step_ts = max(steps_by_sec.keys()) if (use_zupt and steps_by_sec) else -1

    # Build stationary-second set from ZUPT bouts so cadence windows stay inside the contiguous moving run
    # (preventing zero-step standing pauses from diluting cadence at abrupt jog starts/stops).
    stationary_sec_ranges: list[tuple[int, int]] = []
    if use_cadence_cap:
        si = 0
        while si < len(work):
            if not stationary_flags[si]:
                si += 1
                continue
            sj = si
            while sj + 1 < len(work) and stationary_flags[sj + 1]:
                sj += 1
            stationary_sec_ranges.append((int(work[si]["tsSec"]), int(work[sj]["tsSec"])))
            si = sj + 1

    def _moving_run_bounds(ts_sec: int) -> tuple[int, int]:
        lo = min_step_ts
        hi = max_step_ts
        for sa, sb in stationary_sec_ranges:
            if sb < ts_sec:
                if sb + 1 > lo:
                    lo = sb + 1
            elif sa > ts_sec:
                if sa - 1 < hi:
                    hi = sa - 1
                    break
        return lo, hi

    def _local_max_mps(ts_sec: int) -> float:
        if not use_cadence_cap or not steps_by_sec or not (min_step_ts <= ts_sec <= max_step_ts):
            return max_mps
        # Single boundary-shifted EVEN 8-second window inside the contiguous moving run [run_lo, run_hi]:
        # - Eliminates period-2 burst odd-window aliasing (4,0,4,0 @ 120 spm stays exact 2.0 sps even at start/end).
        # - Prevents phase-opposed mid-walk bursts (0,4 ... 4,0) from exceeding 18/8 = 2.25 < 2.35 sps.
        # - Avoids zero-step standing-pause dilution at abrupt jog starts/stops (141 spm hits 19/8 = 2.375 >= 2.35).
        run_lo, run_hi = _moving_run_bounds(ts_sec)
        run_len = run_hi - run_lo + 1
        if run_len <= 0:
            return max_mps
        win_len = min(8, run_len)
        if win_len >= 4 and (win_len % 2 == 1):
            win_len -= 1
        wa = ts_sec - (win_len // 2 - 1)
        wb = wa + win_len - 1
        if wa < run_lo:
            wa = run_lo
            wb = min(run_hi, wa + win_len - 1)
        if wb > run_hi:
            wb = run_hi
            wa = max(run_lo, wb - win_len + 1)
        n = max(1, wb - wa + 1)
        cadence_sps = sum(int(steps_by_sec.get(t, 0)) for t in range(wa, wb + 1)) / float(n)
        if cadence_sps >= _WALKING_JOG_CADENCE_SPS:
            return min(_WALKING_JOG_MAX_MPS, max(max_mps, cadence_sps * 1.75 + 0.55))
        return min(max_mps, max(0.4, cadence_sps * 0.90 + 0.35))

    def _span_max_mps(t_a: int, t_b: int) -> float:
        if not use_cadence_cap or t_b <= t_a:
            return _local_max_mps(t_b)
        if (t_b - t_a) <= 8:
            return max(_local_max_mps(t) for t in range(t_a, t_b + 1))
        return max(_local_max_mps(t_a), _local_max_mps(t_b))

    spikes_removed = 0
    for idx in range(1, len(work)):
        if stationary_flags[idx] or reanchor_flags[idx]:
            continue
        prev = work[idx - 1]
        cur = work[idx]
        dt = max(1, int(cur["tsSec"]) - int(prev["tsSec"]))
        seg = _haversine_m(prev["lat"], prev["lon"], cur["lat"], cur["lon"])
        vel = seg / dt
        local_cap = _span_max_mps(int(prev["tsSec"]), int(cur["tsSec"]))
        if vel > local_cap:
            spikes_removed += 1
            bridged = False
            if idx + 1 < len(work) and not stationary_flags[idx + 1] and not reanchor_flags[idx + 1]:
                nxt = work[idx + 1]
                dt_full = max(1, int(nxt["tsSec"]) - int(prev["tsSec"]))
                seg_full = _haversine_m(prev["lat"], prev["lon"], nxt["lat"], nxt["lon"])
                if seg_full / dt_full <= local_cap * 1.15:
                    frac = dt / dt_full
                    cur["lat"] = prev["lat"] + (nxt["lat"] - prev["lat"]) * frac
                    cur["lon"] = prev["lon"] + (nxt["lon"] - prev["lon"]) * frac
                    bridged = True
            if not bridged and seg > 0.0:
                scale = (local_cap * dt) / seg
                cur["lat"] = prev["lat"] + (cur["lat"] - prev["lat"]) * scale
                cur["lon"] = prev["lon"] + (cur["lon"] - prev["lon"]) * scale

    # Gentle [0.25, 0.50, 0.25] kernel on continuous moving interior points (never across stationary/reanchor bounds)
    smoothed = [dict(p) for p in work]
    for idx in range(1, len(work) - 1):
        if (
            stationary_flags[idx]
            or stationary_flags[idx - 1]
            or stationary_flags[idx + 1]
            or reanchor_flags[idx]
            or reanchor_flags[idx + 1]
        ):
            continue
        dt_l = int(work[idx]["tsSec"]) - int(work[idx - 1]["tsSec"])
        dt_r = int(work[idx + 1]["tsSec"]) - int(work[idx]["tsSec"])
        if 1 <= dt_l <= 3 and 1 <= dt_r <= 3:
            smoothed[idx]["lat"] = 0.25 * work[idx - 1]["lat"] + 0.5 * work[idx]["lat"] + 0.25 * work[idx + 1]["lat"]
            smoothed[idx]["lon"] = 0.25 * work[idx - 1]["lon"] + 0.5 * work[idx]["lon"] + 0.25 * work[idx + 1]["lon"]

    # Recompute clean distance (zero bridge jump across re-anchor!) & 3-second sustained rolling max speed
    clean_dist = 0.0
    effective_max_mps = max_mps
    for idx in range(1, len(smoothed)):
        a, b = smoothed[idx - 1], smoothed[idx]
        if stationary_flags[idx]:
            b["speedMps"] = 0.0
            continue
        if reanchor_flags[idx]:
            # Re-anchored fresh GPS coordinate after stationary lock -> do NOT add jump from stale anchor
            b["speedMps"] = 0.0
            continue
        dt = max(1, int(b["tsSec"]) - int(a["tsSec"]))
        seg = _haversine_m(a["lat"], a["lon"], b["lat"], b["lon"])
        if seg < 250.0:
            clean_dist += seg
        seg_cap = _span_max_mps(int(a["tsSec"]), int(b["tsSec"]))
        if seg_cap > effective_max_mps:
            effective_max_mps = seg_cap
        b["speedMps"] = round(min(seg_cap, seg / dt), 2)
    if smoothed:
        smoothed[0]["speedMps"] = 0.0 if stationary_flags[0] else (smoothed[1]["speedMps"] if len(smoothed) > 1 else 0.0)

    sustained_max_mps = 0.0
    for i in range(len(smoothed)):
        if stationary_flags[i]:
            continue
        t_i = int(smoothed[i]["tsSec"])
        for j in range(i + 1, min(len(smoothed), i + 8)):
            if stationary_flags[j] or reanchor_flags[j]:
                break
            t_j = int(smoothed[j]["tsSec"])
            dt = t_j - t_i
            if dt < 2:
                continue
            if dt > 6:
                break
            d_ij = _haversine_m(smoothed[i]["lat"], smoothed[i]["lon"], smoothed[j]["lat"], smoothed[j]["lon"])
            win_cap = max(_local_max_mps(t_i), _local_max_mps(t_j))
            v_ij = min(win_cap, d_ij / dt)
            if v_ij > sustained_max_mps:
                sustained_max_mps = v_ij
            if dt >= 3:
                break
    if sustained_max_mps <= 0.0:
        sustained_max_mps = max((float(p.get("speedMps") or 0.0) for p in smoothed), default=0.0)

    stats = {
        "layerMode": "layer1_2_zupt" if use_zupt else "layer1_acc_speed",
        "rawPoints": len(ordered),
        "cleanPoints": len(smoothed),
        "accDropped": acc_dropped,
        "stationaryClamped": stationary_clamped,
        "reanchoredCount": reanchored_count,
        "spikesRemoved": spikes_removed,
        "rawDistanceM": round(raw_dist, 1),
        "cleanDistanceM": round(clean_dist, 1),
        "rawMaxSpeedKmh": round(raw_max_mps * 3.6, 2),
        "cleanMaxSpeedKmh": round(min(effective_max_mps, sustained_max_mps) * 3.6, 2),
    }
    return smoothed, stats


def parse_workout_gps_with_samples(
    file_id: Any,
    data: bytes,
    *,
    device_id: str,
    gpx_dir: Path | None = None,
    source: str = "band_sport",
    steps_by_sec: dict[int, int] | None = None,
    raw_dir: Path | None = None,
    denoise: bool = True,
    enable_zupt: bool = True,
) -> tuple[SportWorkoutRow | None, list[dict[str, Any]], list[SportWorkoutSampleRow], dict[str, Any]]:
    """Decode `TYPE_SPORTS` `DETAIL_GPS_TRACK (dt=2)` into denoised trackpoints, GPX & DB sample rows."""
    body = _verify_or_strip_crc(data)
    if body is None or len(body) <= 9:
        return None, [], [], {}
    sample_size = {1: 12, 2: 18, 3: 26}.get(int(file_id.version), 0)
    if sample_size == 0:
        return None, [], [], {}

    pos = 9  # 7B file_id + 1B pad + 1B header
    points: list[dict[str, Any]] = []
    max_spd_mps = 0.0
    while pos + sample_size <= len(body):
        ts_sec, lon, lat = struct.unpack_from("<Iff", body, pos)
        alt: float | None = None
        spd_mps: float | None = None
        acc_m: float | None = None
        if file_id.version >= 2:
            acc_val, spd_raw = struct.unpack_from("<fH", body, pos + 12)
            if math.isfinite(acc_val) and 0.0 < acc_val < 500.0:
                acc_m = round(float(acc_val), 2)
            spd_mps = ((spd_raw & 0xFFF0) >> 4) / 10.0
            if spd_mps > max_spd_mps and spd_mps < 45.0:
                max_spd_mps = spd_mps
        if file_id.version >= 3:
            alt_val, _hdop = struct.unpack_from("<ff", body, pos + 18)
            if math.isfinite(alt_val) and -500.0 <= alt_val <= 9000.0:
                alt = float(alt_val)
        pos += sample_size

        # Filter Null Island (0, 0) & NaN/out-of-range placeholders
        if not (math.isfinite(lat) and math.isfinite(lon)):
            continue
        if abs(lat) < 0.001 and abs(lon) < 0.001:
            continue
        if not (-90.0 <= lat <= 90.0 and -180.0 <= lon <= 180.0):
            continue
        if not (1_500_000_000 <= ts_sec <= 4_102_444_800):
            continue
        points.append(
            {
                "tsSec": int(ts_sec),
                "lat": float(lat),
                "lon": float(lon),
                "alt": alt,
                "speedMps": spd_mps,
                "accM": acc_m,
            }
        )

    if len(points) < 2:
        return None, points, [], {}

    ex_type, title_cn = resolve_sport_meta(file_id.subtype, None)
    stats: dict[str, Any] = {}
    if denoise:
        eff_steps = steps_by_sec if steps_by_sec is not None else load_companion_workout_steps(raw_dir, file_id)
        points, stats = denoise_gps_track(
            points,
            steps_by_sec=eff_steps,
            exercise_type=ex_type,
            enable_zupt=enable_zupt,
        )
        dist_m = float(stats["cleanDistanceM"])
        clean_max_kmh = float(stats["cleanMaxSpeedKmh"])
    else:
        points.sort(key=lambda p: p["tsSec"])
        dist_m = 0.0
        for a, b in zip(points, points[1:]):
            seg = _haversine_m(a["lat"], a["lon"], b["lat"], b["lon"])
            if seg < 250.0:
                dist_m += seg
        clean_max_kmh = round(max_spd_mps * 3.6, 2) if max_spd_mps > 0.2 else 0.0

    start_sec = int(file_id.ts_sec) if file_id.ts_sec > 0 else points[0]["tsSec"]
    end_sec = max(points[-1]["tsSec"], start_sec + 1)

    saved_gpx: str | None = None
    if gpx_dir is not None:
        stamp = datetime.fromtimestamp(start_sec, tz=timezone.utc).strftime("%Y%m%dT%H%M%SZ")
        gpx_file = write_workout_gpx(points, Path(gpx_dir) / f"{stamp}_{ex_type}.gpx", name=title_cn)
        saved_gpx = str(gpx_file)

    row = SportWorkoutRow(
        device_id=device_id,
        start_ts_ms=start_sec * 1000,
        end_ts_ms=end_sec * 1000,
        duration_sec=max(1, end_sec - start_sec),
        file_subtype=int(file_id.subtype),
        xiaomi_type=None,
        exercise_type=ex_type,
        title=title_cn,
        distance_m=int(round(dist_m)) if dist_m >= 5.0 else None,
        speed_max_kmh=round(clean_max_kmh, 2) if clean_max_kmh > 0.7 else None,
        has_gps=1,
        gpx_path=saved_gpx,
        source=source,
    )
    sample_rows = gps_points_to_sample_rows(
        points,
        device_id=device_id,
        workout_start_ms=start_sec * 1000,
        source=source,
    )
    return row, points, sample_rows, stats


def parse_workout_gps(
    file_id: Any,
    data: bytes,
    *,
    device_id: str,
    gpx_dir: Path | None = None,
    source: str = "band_sport",
    steps_by_sec: dict[int, int] | None = None,
    raw_dir: Path | None = None,
    denoise: bool = True,
    enable_zupt: bool = True,
) -> tuple[SportWorkoutRow | None, list[dict[str, Any]]]:
    """Decode `TYPE_SPORTS` `DETAIL_GPS_TRACK (dt=2)` v1(12B) / v2(18B) / v3(26B) into denoised trackpoints + GPX."""
    row, points, _samples, _stats = parse_workout_gps_with_samples(
        file_id,
        data,
        device_id=device_id,
        gpx_dir=gpx_dir,
        source=source,
        steps_by_sec=steps_by_sec,
        raw_dir=raw_dir,
        denoise=denoise,
        enable_zupt=enable_zupt,
    )
    return row, points
