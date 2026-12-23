"""Xiaomi MiWear `TYPE_SPORTS` (file_type=1) binary parsers + GPX track writer.

Ports Gadgetbridge's verified `WorkoutSummaryParser` & `WorkoutGpsParser` layouts
(covering Outdoor Run/Walk, Cycling, Indoor Cycling, Treadmill, Freestyle/Strength/Soccer,
HIIT, Pool Swimming, Elliptical, Rowing, Jump Rope) plus a resilient future-version
header probe so newer Mi Band 11 firmware summary versions never drop workout metadata.
"""

from __future__ import annotations

import json
import logging
import math
import re
import statistics
import struct
import zlib
from datetime import datetime, timezone
from itertools import pairwise
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from xml.sax.saxutils import escape as xml_escape

from .raw_store import SportWorkoutRow, SportWorkoutSampleRow

logger = logging.getLogger("miband_sync.xiaomi_sports")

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
SUBTYPE_ESPORTS_FOCUS = 0x1A  # Native Mi Band 11 Esports/Game mode -> repurposed as High-Focus Mode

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
    SUBTYPE_ESPORTS_FOCUS: ("deep_focus", "高专注模式"),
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

    if subtype == SUBTYPE_ESPORTS_FOCUS:
        return _decode_esports_focus_summary(body)

    return None


def _decode_esports_focus_summary(body: bytes) -> dict[str, Any] | None:
    """Decode Mi Band 11 Esports / High-Focus Mode (`0x1A`, v1) 127-byte summary."""
    if len(body) < 34:
        return None
    t_start, t_end, active_sec = struct.unpack_from("<III", body, 14)
    cal_burnt, cal_total = struct.unpack_from("<HH", body, 26)
    hr_avg, hr_max, hr_min = struct.unpack_from("<BBB", body, 30)
    out: dict[str, Any] = {
        "time_start": int(t_start),
        "time_end": int(t_end),
        "active_sec": int(active_sec),
        "calories_burnt": int(cal_burnt),
        "calories_total": int(cal_total),
        "hr_avg": int(hr_avg),
        "hr_max": int(hr_max),
        "hr_min": int(hr_min),
        "focus_mode": True,
    }
    if len(body) >= 56:
        hz1, hz2, hz3 = struct.unpack_from("<III", body, 44)
        if hz1 + hz2 + hz3 > 0:
            out["focus_hr_zones_sec"] = [int(hz1), int(hz2), int(hz3)]
    if len(body) >= 74:
        sz1, sz2, sz3 = struct.unpack_from("<III", body, 62)
        if sz1 + sz2 + sz3 > 0:
            out["focus_stress_zones_sec"] = [int(sz1), int(sz2), int(sz3)]
    if len(body) >= 81:
        s_min, s_mid, s_max = struct.unpack_from("<BBB", body, 78)
        if s_max > 0:
            out["focus_stress_min"] = int(s_min)
            out["focus_stress_mid"] = int(s_mid)
            out["focus_stress_max"] = int(s_max)
    return out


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


def _attach_focus_zones(hr_zones: dict[str, Any], vals: dict[str, Any]) -> None:
    """Attach High-Focus Mode (`0x1A`) HR/stress zone breakdown onto `hr_zones`."""
    if not vals.get("focus_mode"):
        return
    hr_zones["focusMode"] = True
    for dst_k, src_k in (
        ("focusHrZonesSec", "focus_hr_zones_sec"),
        ("focusStressZonesSec", "focus_stress_zones_sec"),
    ):
        if vals.get(src_k):
            hr_zones[dst_k] = vals[src_k]
    for dst_k, src_k in (
        ("focusStressMin", "focus_stress_min"),
        ("focusStressMid", "focus_stress_mid"),
        ("focusStressMax", "focus_stress_max"),
    ):
        if vals.get(src_k) is not None:
            hr_zones[dst_k] = int(vals[src_k])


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
    hr_zones: dict[str, Any] = {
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
    _attach_focus_zones(hr_zones, vals)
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


def parse_esports_focus_details_v1(
    file_id: Any,
    data: bytes,
    *,
    device_id: str,
    source: str = "band_sport",
) -> list[SportWorkoutSampleRow]:
    """Parse Mi Band 11 Esports/High-Focus (`01_1A_00_v1.bin`) 1 Hz 3-byte telemetry stream."""
    body = _verify_or_strip_crc(data)
    if body is None or len(body) < 21:
        return []
    dur_sec = struct.unpack_from("<I", body, 10)[0]
    t_start = struct.unpack_from("<I", body, 14)[0]
    if not (1_500_000_000 <= t_start <= 4_102_444_800):
        t_start = int(file_id.ts_sec)
    max_recs = (len(body) - 18) // 3
    n_recs = min(int(dur_sec) if 0 < dur_sec <= max_recs else max_recs, max_recs)
    workout_start_ms = int(t_start) * 1000
    rows: list[SportWorkoutSampleRow] = []
    for i in range(n_recs):
        hr_bpm = int(body[18 + i * 3])
        if 30 <= hr_bpm <= 230:
            rows.append(
                SportWorkoutSampleRow(
                    device_id=device_id,
                    workout_start_ms=workout_start_ms,
                    ts_sec=int(t_start) + i,
                    segment_idx=0,
                    steps=0,
                    heart_rate=hr_bpm,
                    dist_dm=0,
                    is_stationary=1,
                    source=source,
                )
            )
    return rows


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
    hr_by_sec: dict[int, int] | None = None,
) -> Path:
    """Write strict GPX 1.1 with Garmin TrackPointExtension HR and namespaced MiBand telemetry."""
    out_path = Path(out_path)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    lines = [
        '<?xml version="1.0" encoding="UTF-8"?>',
        '<gpx version="1.1" creator="miband-sync" xmlns="http://www.topografix.com/GPX/1/1" '
        'xmlns:gpxtpx="http://www.garmin.com/xmlschemas/TrackPointExtension/v1" '
        'xmlns:miband="https://miband-sync.local/gpx/1">',
        f"  <trk><name>{xml_escape(name)}</name><trkseg>",
    ]
    for pt in points:
        ts_sec = int(pt["tsSec"])
        iso = datetime.fromtimestamp(ts_sec, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        ele = f"<ele>{pt['alt']:.1f}</ele>" if pt.get("alt") is not None else ""
        hr_val = pt.get("hr")
        if hr_val is None and hr_by_sec is not None:
            hr_val = hr_by_sec.get(ts_sec)
        ext_parts: list[str] = []
        if hr_val is not None:
            try:
                hr_i = int(round(float(hr_val)))
                if 25 <= hr_i <= 240:
                    ext_parts.append(f"<gpxtpx:TrackPointExtension><gpxtpx:hr>{hr_i}</gpxtpx:hr></gpxtpx:TrackPointExtension>")
            except (TypeError, ValueError):
                pass
        # Emit smoothed Kalman/denoised velocity under <miband:kalmanSpeed> (NOT bare <speed>, which downstream
        # football analyzers treat as raw GNSS Doppler velocity) and <miband:hAcc> in a proper XML namespace.
        spd_val = pt.get("speedMps")
        if spd_val is not None:
            try:
                spd_f = float(spd_val)
                if math.isfinite(spd_f) and 0.0 <= spd_f <= 45.0:
                    ext_parts.append(f"<miband:kalmanSpeed>{spd_f:.2f}</miband:kalmanSpeed>")
            except (TypeError, ValueError):
                pass
        acc_val = pt.get("accM")
        if acc_val is not None:
            try:
                acc_f = float(acc_val)
                if math.isfinite(acc_f) and acc_f > 0.0:
                    ext_parts.append(f"<miband:hAcc>{acc_f:.2f}</miband:hAcc>")
            except (TypeError, ValueError):
                pass
        ext = f"<extensions>{''.join(ext_parts)}</extensions>" if ext_parts else ""
        lines.append(f'    <trkpt lat="{pt["lat"]:.7f}" lon="{pt["lon"]:.7f}">{ele}<time>{iso}</time>{ext}</trkpt>')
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
_WALKING_JOG_MAX_MPS = 5.0  # 18.0 km/h ceiling when stride telemetry is absent; tightened by measured stride_cm when present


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
          `u16 @ +6`     = distance delta in decimeters (0.1 m; bit 15 `0x8000` is Xiaomi's 1.0 km auto-lap split flag!),
          `u16 @ +8`     = stride length in cm,
          `u8  @ +14`    = band DSP-filtered cadence (spm, 0..250),
          `u16 @ +15`    = band IMU+GPS fused instantaneous pace (sec/km, 90..3600).
    """
    body = _verify_or_strip_crc(data)
    if body is None or len(body) < 42:
        return None

    pos = 19
    segments: list[dict[str, Any]] = []
    samples: list[dict[str, Any]] = []
    steps_by_sec: dict[int, int] = {}
    cadence_by_sec: dict[int, int] = {}
    hr_by_sec: dict[int, int] = {}
    stride_by_sec: dict[int, int] = {}
    has_hw_cadence = False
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
            marker == 0x7F
            and count == 0
            and 1_500_000_000 <= seg_start_ts <= 4_102_444_800
            and rec_end <= len(body)
        ):
            # Firmware emits empty 0-record sentinel headers at workout end or empty pauses; skip cleanly
            pos = rec_end
            continue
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
            # Bit 15 (0x8000) of dist_dm is Xiaomi firmware's 1.0 km auto-lap split flag; mask to 15-bit decimeters.
            # Filter 0xFFFF sentinel or physically impossible >500 dm/s (50 m/s).
            dist_raw = struct.unpack_from("<H", body, r + 6)[0]
            dist_dm_cand = 0 if dist_raw == 0xFFFF else (dist_raw & 0x7FFF)
            dist_dm = dist_dm_cand if dist_dm_cand <= 500 else 0
            stride_cm = struct.unpack_from("<H", body, r + 8)[0]
            cad_raw = body[r + 14]
            pace_raw = struct.unpack_from("<H", body, r + 15)[0]
            step_1s = int(b0 & 0x0F)
            ts_sec = int(seg_start_ts + idx)
            hr_val = int(hr_raw) if 25 <= hr_raw <= 240 else None
            stride_val = int(stride_cm) if 15 <= stride_cm <= 250 else None
            cad_val = int(cad_raw) if cad_raw <= 250 else None
            if cad_val is not None and cad_val >= 30:
                has_hw_cadence = True
            pace_val = int(pace_raw) if 90 <= pace_raw <= 3600 else None
            samples.append(
                {
                    "tsSec": ts_sec,
                    "segmentIdx": seg_idx,
                    "steps": step_1s,
                    "hr": hr_val,
                    "distDm": int(dist_dm),
                    "strideCm": stride_val,
                    "cadenceSpm": cad_val,
                    "paceSecKm": pace_val,
                }
            )
            steps_by_sec[ts_sec] = step_1s
            if cad_val is not None:
                cadence_by_sec[ts_sec] = cad_val
            if hr_val is not None:
                hr_by_sec[ts_sec] = hr_val
            if stride_val is not None:
                stride_by_sec[ts_sec] = stride_val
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
    if not has_hw_cadence:
        cadence_by_sec = {}
        for s in samples:
            s["cadenceSpm"] = None
    return {
        "startTsSec": int(getattr(file_id, "ts_sec", 0) or segments[0]["startTsSec"]),
        "segments": segments,
        "samples": samples,
        "stepsBySec": steps_by_sec,
        "cadenceBySec": cadence_by_sec,
        "hrBySec": hr_by_sec,
        "strideBySec": stride_by_sec,
        "totalSteps": int(total_steps),
        "totalDistanceM": round(total_dist_dm / 10.0, 1),
        "pauseCount": max(0, len(segments) - 1),
    }


def _find_companion_bin_files(
    raw_dir: Path | None,
    file_id: Any,
    *,
    detail_type: int,
    ts_tolerance_sec: int = 10,
) -> list[Path]:
    """Find companion `*_01_<sub:02X>_<dt:02X>_v*.bin` files (exact first, then ±ts_tolerance_sec, deduplicated)."""
    if raw_dir is None:
        return []
    base = Path(raw_dir)
    if not base.is_dir():
        return []
    ts_sec = int(getattr(file_id, "ts_sec", 0) or 0)
    sub = int(getattr(file_id, "subtype", 0) or 0)
    if ts_sec <= 0:
        return []
    stamp = datetime.fromtimestamp(ts_sec, tz=timezone.utc).strftime("%Y%m%dT%H%M%S")
    dt_hex_set = {f"{detail_type:02X}", f"{detail_type:02x}"}
    sub_hex_set = {f"{sub:02X}", f"{sub:02x}"}
    seen: set[Path] = set()
    ordered: list[Path] = []

    def _add(p: Path) -> None:
        rp = p.resolve()
        if rp not in seen:
            seen.add(rp)
            ordered.append(p)

    for sh in sorted(sub_hex_set):
        for dh in sorted(dt_hex_set):
            for p in sorted(base.glob(f"{stamp}_01_{sh}_{dh}_v*.bin")):
                _add(p)

    if ts_tolerance_sec > 0:
        near: list[tuple[int, Path]] = []
        for sh in sorted(sub_hex_set):
            for dh in sorted(dt_hex_set):
                for p in base.glob(f"*_01_{sh}_{dh}_v*.bin"):
                    prefix = p.name.split("_", 1)[0]
                    try:
                        cand_ts = int(datetime.strptime(prefix, "%Y%m%dT%H%M%S").replace(tzinfo=timezone.utc).timestamp())
                    except ValueError:
                        continue
                    diff = abs(cand_ts - ts_sec)
                    if 0 < diff <= ts_tolerance_sec:
                        near.append((diff, p))
        near.sort(key=lambda item: (item[0], item[1].name))
        for _, p in near:
            _add(p)
    return ordered


def _decode_companion_fid(raw: bytes, filename: str, fallback_fid: Any) -> Any:
    """Decode a companion `.bin` file's own 7-byte header so v9 Summary isn't parsed with a v2 GPS version."""
    if len(raw) >= 7:
        ts_s, _tz, ver, flg = struct.unpack_from("<IbBB", raw, 0)
        sub = (flg & 0x7F) >> 2
        if ver == 0:
            m = re.search(r"_v(\d+)\.bin$", filename, re.IGNORECASE)
            if m:
                ver = int(m.group(1))
        return SimpleNamespace(
            ts_sec=int(ts_s) if ts_s else int(getattr(fallback_fid, "ts_sec", 0)),
            subtype=int(sub) if sub else int(getattr(fallback_fid, "subtype", 0)),
            version=int(ver),
        )
    return fallback_fid


def load_companion_sport_meta(
    raw_dir: Path | None,
    file_id: Any,
    *,
    ts_tolerance_sec: int = 10,
) -> tuple[str | None, str | None]:
    """Resolve true `(exercise_type, title_cn)` from companion `01_<sub:02X>_01_v*.bin` Summary (e.g. 0x16 soccer)."""
    for p in _find_companion_bin_files(raw_dir, file_id, detail_type=1, ts_tolerance_sec=ts_tolerance_sec):
        try:
            raw = p.read_bytes()
            if len(raw) < 20:
                continue
            comp_fid = _decode_companion_fid(raw, p.name, file_id)
            w_row = parse_workout_summary(comp_fid, raw, device_id="_probe", source="_probe")
            # Subtype 0x16 is Xiaomi's multi-sport container that defaults to "walking" when xiaomi_type is None;
            # treat 0x16 as authoritative ONLY when xiaomi_type is explicitly parsed!
            is_auth_meta = w_row is not None and bool(w_row.exercise_type) and (
                w_row.xiaomi_type is not None
                or (int(comp_fid.subtype) != SUBTYPE_OUTDOOR_WALKING_V2 and w_row.exercise_type != "exercise_other")
            )
            if is_auth_meta:
                return str(w_row.exercise_type), str(w_row.title)
        except (OSError, ValueError, struct.error, IndexError, KeyError, TypeError, zlib.error) as exc:
            logger.warning("Failed probing companion summary %s: %s", p.name, exc)
            continue
    return None, None


def load_companion_workout_extras(
    raw_dir: Path | None,
    file_id: Any,
    *,
    ts_tolerance_sec: int = 10,
) -> tuple[dict[int, int] | None, dict[int, int] | None, dict[int, int] | None, dict[int, int] | None]:
    """Locate & decode companion `*_01_<sub:02X>_00_v*.bin` (±10s tolerance) -> (steps, cadence, hr, stride_cm)."""
    for p in _find_companion_bin_files(raw_dir, file_id, detail_type=0, ts_tolerance_sec=ts_tolerance_sec):
        try:
            raw = p.read_bytes()
            if len(raw) < 42:
                continue
            comp_fid = _decode_companion_fid(raw, p.name, file_id)
            parsed = parse_workout_details_v9(comp_fid, raw)
            if parsed and parsed.get("stepsBySec"):
                cad = dict(parsed.get("cadenceBySec") or {})
                hr = dict(parsed.get("hrBySec") or {})
                stride = dict(parsed.get("strideBySec") or {})
                return dict(parsed["stepsBySec"]), (cad or None), (hr or None), (stride or None)
        except (OSError, ValueError, struct.error, IndexError, KeyError, TypeError, zlib.error) as exc:
            logger.warning("Failed decoding companion workout details %s: %s", p.name, exc)
            continue
    return None, None, None, None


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
            cadence_spm=int(s["cadenceSpm"]) if s.get("cadenceSpm") is not None else None,
            pace_sec_km=int(s["paceSecKm"]) if s.get("paceSecKm") is not None else None,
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


def _mean_heading_jitter_deg(pts: list[dict[str, Any]]) -> float:
    """Mean absolute step-to-step heading change (degrees) on contiguous moving segments (>=0.6m steps, 1–10 Hz)."""
    bearings: list[tuple[int, float]] = []
    for idx in range(1, len(pts)):
        a, b = pts[idx - 1], pts[idx]
        if a.get("stationaryClamped") or b.get("stationaryClamped") or b.get("reanchored"):
            continue
        dt = float(b["tsSec"]) - float(a["tsSec"])
        if not (0.05 <= dt <= 5.0):
            continue
        lat_m = math.radians(0.5 * (float(a["lat"]) + float(b["lat"])))
        dy = (float(b["lat"]) - float(a["lat"])) * 111132.0
        dx = (float(b["lon"]) - float(a["lon"])) * 111320.0 * math.cos(lat_m)
        if math.hypot(dx, dy) >= 0.6:
            bearings.append((idx, math.degrees(math.atan2(dy, dx))))
    diffs: list[float] = []
    for (i1, b1), (i2, b2) in pairwise(bearings):
        if i2 == i1 + 1:
            d = abs(((b2 - b1 + 180.0) % 360.0) - 180.0)
            diffs.append(d)
    return round(sum(diffs) / len(diffs), 2) if diffs else 0.0


def _kalman_rts_1d(
    ts_list: list[float] | list[int],
    obs: list[float],
    r_vars: list[float],
    q_accel: float,
) -> tuple[list[float], list[float]]:
    """1D constant-velocity Kalman filter + Rauch-Tung-Striebel (RTS) backward smoother (supports 1–10 Hz)."""
    n = len(obs)
    if n < 2 or not all(math.isfinite(x) for x in obs):
        return list(obs), [0.0] * n
    q_safe = max(0.0, float(q_accel)) if math.isfinite(q_accel) else 0.6

    # State: [pos, vel] — initialize v0=0 with wide velocity uncertainty so obs[1] isn't double-counted
    x_filt: list[tuple[float, float]] = []
    p_filt: list[tuple[float, float, float]] = []  # symmetric 2x2: (p00, p01, p11)
    x_pred_list: list[tuple[float, float]] = []
    p_pred_list: list[tuple[float, float, float]] = []

    r0 = max(1e-3, float(r_vars[0])) if math.isfinite(r_vars[0]) else 9.0
    x0 = obs[0]
    v0 = 0.0
    p00, p01, p11 = r0, 0.0, 16.0

    x_filt.append((x0, v0))
    p_filt.append((p00, p01, p11))
    x_pred_list.append((x0, v0))
    p_pred_list.append((p00, p01, p11))

    for k in range(1, n):
        dt = max(0.05, float(ts_list[k]) - float(ts_list[k - 1]))
        px, pv = x_filt[-1]
        a00, a01, a11 = p_filt[-1]

        # Predict: F = [[1, dt], [0, 1]]
        xp = px + pv * dt
        vp = pv
        q00 = q_safe * (dt ** 4) / 4.0
        q01 = q_safe * (dt ** 3) / 2.0
        q11 = q_safe * (dt ** 2)
        pp00 = a00 + 2.0 * dt * a01 + (dt ** 2) * a11 + q00
        pp01 = a01 + dt * a11 + q01
        pp11 = a11 + q11

        x_pred_list.append((xp, vp))
        p_pred_list.append((pp00, pp01, pp11))

        # Update: H = [1, 0]
        rk = max(1e-3, float(r_vars[k])) if math.isfinite(r_vars[k]) else 9.0
        s_val = pp00 + rk
        if s_val <= 1e-12:
            x_filt.append((xp, vp))
            p_filt.append((max(1e-6, pp00), pp01, max(1e-6, pp11)))
            continue
        k0 = pp00 / s_val
        k1 = pp01 / s_val
        innov = obs[k] - xp
        xf = xp + k0 * innov
        vf = vp + k1 * innov
        pf00 = max(1e-6, (1.0 - k0) * pp00)
        pf01 = (1.0 - k0) * pp01
        pf11 = max(1e-6, pp11 - k1 * pp01)

        x_filt.append((xf, vf))
        p_filt.append((pf00, pf01, pf11))

    # RTS backward smoother
    xs = [x_filt[-1][0]] * n
    vs = [x_filt[-1][1]] * n
    for k in range(n - 2, -1, -1):
        dt = max(0.05, float(ts_list[k + 1]) - float(ts_list[k]))
        pf00, pf01, pf11 = p_filt[k]
        pp00, pp01, pp11 = p_pred_list[k + 1]
        det = pp00 * pp11 - pp01 * pp01
        if det <= 1e-12:
            xs[k], vs[k] = x_filt[k]
            continue
        inv00 = pp11 / det
        inv01 = -pp01 / det
        inv11 = pp00 / det
        # M = P_filt[k] * F^T = [[pf00 + dt*pf01, pf01], [pf01 + dt*pf11, pf11]]
        m00 = pf00 + dt * pf01
        m01 = pf01
        m10 = pf01 + dt * pf11
        m11 = pf11
        # Gain C = M * P_pred_inv
        c00 = m00 * inv00 + m01 * inv01
        c01 = m00 * inv01 + m01 * inv11
        c10 = m10 * inv00 + m11 * inv01
        c11 = m10 * inv01 + m11 * inv11
        dx = xs[k + 1] - x_pred_list[k + 1][0]
        dv = vs[k + 1] - x_pred_list[k + 1][1]
        xs[k] = x_filt[k][0] + c00 * dx + c01 * dv
        vs[k] = x_filt[k][1] + c10 * dx + c11 * dv

    return xs, vs


def smooth_gps_kalman_rts(
    points: list[dict[str, Any]],
    *,
    q_move: float = 0.6,
    _vel_indices_out: set[int] | None = None,
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    """2D decoupled East/North constant-velocity Kalman-RTS smoother respecting ZUPT/re-anchor bounds."""
    if len(points) < 3:
        return [dict(p) for p in points], {
            "rawHeadingJitterDeg": 0.0,
            "smoothHeadingJitterDeg": 0.0,
            "segmentsSmoothed": 0,
            "distanceM": 0.0,
        }

    out = [dict(p) for p in points]
    raw_jitter = _mean_heading_jitter_deg(out)
    n = len(out)
    seg_count = 0
    kalman_vel_indices: set[int] = set()

    def _is_valid_coord(pt: dict[str, Any]) -> bool:
        try:
            return math.isfinite(float(pt["lat"])) and math.isfinite(float(pt["lon"]))
        except (KeyError, TypeError, ValueError):
            return False

    i = 0
    while i < n:
        if out[i].get("stationaryClamped") or not _is_valid_coord(out[i]):
            i += 1
            continue
        j = i
        while j + 1 < n:
            if out[j + 1].get("stationaryClamped") or out[j + 1].get("reanchored") or not _is_valid_coord(out[j + 1]):
                break
            dt = float(out[j + 1]["tsSec"]) - float(out[j]["tsSec"])
            if not (0.05 <= dt <= 10.0):
                break
            j += 1
        if j - i + 1 >= 3:
            seg = out[i : j + 1]
            c_lat = sum(float(p["lat"]) for p in seg) / len(seg)
            c_lon = sum(float(p["lon"]) for p in seg) / len(seg)
            m_lat = 111132.0
            m_lon = 111320.0 * math.cos(math.radians(c_lat))
            ts_l = [float(p["tsSec"]) for p in seg]
            ex = [(float(p["lon"]) - c_lon) * m_lon for p in seg]
            ny = [(float(p["lat"]) - c_lat) * m_lat for p in seg]
            # Preserve dual-frequency (accM ~ 1.5m -> std ~ 0.75m) resolution without over-smoothing
            r_vars = [
                max(0.75, min(20.0, float(p.get("accM") or 6.0) * 0.5)) ** 2
                for p in seg
            ]
            sx, vx = _kalman_rts_1d(ts_l, ex, r_vars, q_move)
            sy, vy = _kalman_rts_1d(ts_l, ny, r_vars, q_move)
            for k_off in range(len(seg)):
                out[i + k_off]["lat"] = c_lat + sy[k_off] / m_lat
                out[i + k_off]["lon"] = c_lon + sx[k_off] / m_lon
                out[i + k_off]["speedMps"] = round(math.hypot(vx[k_off], vy[k_off]), 2)
                kalman_vel_indices.add(i + k_off)
            seg_count += 1
        i = j + 1

    # Re-sync ZUPT stationary bouts onto their smoothed entry anchor so no stop jump is introduced
    k = 0
    while k < n:
        if not out[k].get("stationaryClamped"):
            k += 1
            continue
        k_end = k
        while k_end + 1 < n and out[k_end + 1].get("stationaryClamped"):
            k_end += 1
        if k > 0 and not out[k - 1].get("stationaryClamped"):
            a_lat = float(out[k - 1]["lat"])
            a_lon = float(out[k - 1]["lon"])
            for m in range(k, k_end + 1):
                out[m]["lat"] = a_lat
                out[m]["lon"] = a_lon
                out[m]["speedMps"] = 0.0
        k = k_end + 1

    dist_m = 0.0
    for idx in range(1, len(out)):
        if out[idx].get("stationaryClamped") or out[idx].get("reanchored"):
            continue
        seg_d = _haversine_m(out[idx - 1]["lat"], out[idx - 1]["lon"], out[idx]["lat"], out[idx]["lon"])
        if seg_d < 250.0:
            dist_m += seg_d

    if _vel_indices_out is not None:
        _vel_indices_out.update(kalman_vel_indices)

    return out, {
        "rawHeadingJitterDeg": raw_jitter,
        "smoothHeadingJitterDeg": _mean_heading_jitter_deg(out),
        "segmentsSmoothed": seg_count,
        "distanceM": round(dist_m, 1),
        "kalmanVelCount": len(kalman_vel_indices),
    }


def analyze_workout_telemetry(
    samples: list[dict[str, Any]],
    *,
    exercise_type: str = "walking",
    rhr_bpm: float = 58.0,
    hr_max_bpm: float = 190.0,
    sex: str = "male",
) -> dict[str, Any]:
    """Scientific 1 Hz workout analytics: Banister TRIMP, Edwards 5-Zone, multi-phase gait, gated HRR, efficiency & EPOC."""
    empty_res: dict[str, Any] = {
        "exerciseType": exercise_type,
        "sampleCount": 0,
        "durationSec": 0,
        "banisterTrimp": 0.0,
        "edwardsTrimp": 0.0,
        "hrZonesSec": {"Z1": 0, "Z2": 0, "Z3": 0, "Z4": 0, "Z5": 0},
        "phases": [],
        "hrr60": None,
        "hrr120": None,
        "hrrPeakHr": None,
        "hrrPeakTsSec": None,
        "hrrGateReason": "no_samples",
        "cardiacEfficiencyMPerBeat": None,
        "peakEpocProxyScore": 0.0,
        "endEpocProxyScore": 0.0,
        "epocMethod": "dual_exp_hrr_proxy",
        "peakEpocMlKg": 0.0,
        "endEpocMlKg": 0.0,
        "totalDistanceM": 0.0,
    }
    if not samples:
        return empty_res

    by_ts: dict[int, dict[str, Any]] = {}
    for raw in samples:
        ts = raw.get("ts_sec") if raw.get("ts_sec") is not None else raw.get("tsSec")
        if ts is None:
            continue
        ts_i = int(ts)
        hr = raw.get("heart_rate") if raw.get("heart_rate") is not None else raw.get("hr")
        steps = raw.get("steps")
        cad = raw.get("cadence_spm") if raw.get("cadence_spm") is not None else raw.get("cadenceSpm")
        pace = raw.get("pace_sec_km") if raw.get("pace_sec_km") is not None else raw.get("paceSecKm")
        dist_dm = raw.get("dist_dm") if raw.get("dist_dm") is not None else raw.get("distDm")
        stride_cm = raw.get("stride_cm") if raw.get("stride_cm") is not None else raw.get("strideCm")
        spd = raw.get("speed_mps") if raw.get("speed_mps") is not None else raw.get("speedMps")
        is_stat = bool(raw.get("is_stationary") or raw.get("stationaryClamped"))
        entry = {
            "ts": ts_i,
            "hr": int(hr) if hr is not None and 25 <= int(hr) <= 240 else None,
            "steps": int(steps) if steps is not None and 0 <= int(steps) <= 15 else None,
            "cad": int(cad) if cad is not None and 0 <= int(cad) <= 260 else None,
            "pace": int(pace) if pace is not None and 90 <= int(pace) <= 3600 else None,
            "dist_dm": int(dist_dm) if dist_dm is not None and 0 <= int(dist_dm) <= 500 else None,
            "stride_cm": int(stride_cm) if stride_cm is not None and 15 <= int(stride_cm) <= 250 else None,
            "spd": float(spd) if spd is not None and math.isfinite(float(spd)) and 0.0 <= float(spd) <= 25.0 else None,
            "stat": is_stat,
        }
        prev_e = by_ts.get(ts_i)
        if prev_e is None:
            by_ts[ts_i] = entry
        else:
            # Merge duplicate-timestamp rows preserving non-null fields
            for key in ("hr", "steps", "cad", "pace", "dist_dm", "stride_cm", "spd"):
                if entry[key] is not None:
                    prev_e[key] = entry[key]
            prev_e["stat"] = bool(prev_e["stat"] or entry["stat"])

    if not by_ts:
        return empty_res
    norm = [by_ts[t] for t in sorted(by_ts.keys())]
    n = len(norm)

    hr_max_safe = max(100.0, float(hr_max_bpm)) if math.isfinite(hr_max_bpm) else 190.0
    rhr_safe = max(30.0, min(hr_max_safe - 30.0, float(rhr_bpm))) if math.isfinite(rhr_bpm) else 58.0
    hr_span = max(30.0, hr_max_safe - rhr_safe)
    k_factor = 1.67 if str(sex).lower().startswith("f") else 1.92
    banister = 0.0
    zones = {"Z1": 0, "Z2": 0, "Z3": 0, "Z4": 0, "Z5": 0}
    # Dual-exponential %HRR EPOC proxy (fast alactic tau=45s + slow lactic/thermal tau=1500s)
    epoc_fast = 0.0
    epoc_slow = 0.0
    epoc = 0.0
    peak_epoc = 0.0

    # Derive per-second dt & explicit pause breaks (>5s gaps NEVER integrate 5s of fake work or merge phases!)
    dts: list[int] = [1] * n
    seg_ids: list[int] = [0] * n
    cur_seg = 0
    for i in range(1, n):
        raw_dt = norm[i]["ts"] - norm[i - 1]["ts"]
        if raw_dt > 5:
            cur_seg += 1
            dts[i] = 1
        else:
            dts[i] = max(1, raw_dt)
        seg_ids[i] = cur_seg

    # Require >=5 active step/cadence seconds on ambulatory sports so 1 pothole bump in biking
    # or arm strokes in swimming/rowing neither wipe non-ambulatory dist_dm nor bypass HRR gating.
    is_ambulatory = not str(exercise_type).lower().startswith(
        ("biking", "cycling", "swimming", "rowing", "ski", "snowboard")
    )
    active_cad_secs = sum(1 for r in norm if (r["cad"] or 0) >= 30 or (r["steps"] or 0) > 0)
    has_cad_or_steps = is_ambulatory and active_cad_secs >= 5
    has_speed_signal = any(
        (r["spd"] or 0.0) > 0.2 or r["pace"] is not None or (r["dist_dm"] or 0) > 0
        for r in norm
    )

    eff_cad: list[float] = []
    eff_spd: list[float] = []
    for i, r in enumerate(norm):
        # Cadence: prefer hardware DSP cadence_spm; fallback to 8s step rate within same contiguous segment
        if r["cad"] is not None:
            cad_spm = float(r["cad"])
        else:
            lo = max(0, i - 3)
            hi = min(n, lo + 8)
            lo = max(0, hi - 8)
            step_vals = [norm[k]["steps"] for k in range(lo, hi) if seg_ids[k] == seg_ids[i] and norm[k]["steps"] is not None]
            cad_spm = (sum(step_vals) / max(1, len(step_vals))) * 60.0 if step_vals else 0.0
        eff_cad.append(cad_spm)

        # Speed: honor explicit GPS speed (including 0.0!) -> motion-gated IMU+GPS pace -> motion-gated v9 dist_dm
        step_now = int(r["steps"] or 0)
        inst_cad_active = r["cad"] is not None and int(r["cad"]) >= 30
        inst_moving = (step_now > 0) or inst_cad_active
        if r["stat"]:
            v = 0.0
        elif r["spd"] is not None:
            v = float(r["spd"])
        elif r["pace"] is not None:
            v = 0.0 if (has_cad_or_steps and not inst_moving) else (1000.0 / float(r["pace"]))
        elif r["dist_dm"] is not None and r["dist_dm"] <= 150:
            if has_cad_or_steps and not inst_moving:
                v = 0.0
            else:
                raw_v = float(r["dist_dm"]) / 10.0
                if has_cad_or_steps and cad_spm >= 30.0:
                    stride_m = (float(r["stride_cm"]) / 100.0) if r.get("stride_cm") else 1.15
                    v = min(raw_v, max(2.2, (cad_spm / 60.0) * max(0.85, stride_m * 1.4) + 0.6))
                else:
                    v = min(raw_v, _SPORT_MAX_SPEED_MPS.get(exercise_type, 10.0))
        else:
            v = 0.0
        eff_spd.append(v)

        # 1 Hz Banister TRIMP, Edwards 5-Zone & dual-exponential %HRR EPOC proxy
        hr = r["hr"]
        dt_s = dts[i]
        # Decay fast (alactic, tau=45s) & slow (lactic/thermal, tau=1500s) components across pause gaps
        if i > 0 and seg_ids[i] != seg_ids[i - 1]:
            gap_s = max(0, norm[i]["ts"] - norm[i - 1]["ts"])
            epoc_fast *= math.exp(-gap_s / 45.0)
            epoc_slow *= math.exp(-gap_s / 1500.0)
            epoc = epoc_fast + epoc_slow
        if hr is not None:
            hrr = max(0.0, min(1.0, (float(hr) - rhr_safe) / hr_span))
            banister += (dt_s / 60.0) * hrr * 0.64 * math.exp(k_factor * hrr)
            pct_max = float(hr) / hr_max_safe
            if pct_max < 0.60:
                zones["Z1"] += dt_s
            elif pct_max < 0.70:
                zones["Z2"] += dt_s
            elif pct_max < 0.80:
                zones["Z3"] += dt_s
            elif pct_max < 0.90:
                zones["Z4"] += dt_s
            else:
                zones["Z5"] += dt_s
            epoc_fast = epoc_fast * math.exp(-dt_s / 45.0) + (0.45 * (hrr ** 2.0) * dt_s if hrr >= 0.35 else 0.0)
            epoc_slow = epoc_slow * math.exp(-dt_s / 1500.0) + (0.022 * (hrr ** 2.8) * dt_s if hrr >= 0.45 else 0.0)
            epoc_fast = min(40.0, epoc_fast)
            epoc_slow = min(140.0, epoc_slow)
            epoc = min(180.0, epoc_fast + epoc_slow)
            if epoc > peak_epoc:
                peak_epoc = epoc
        else:
            # Decay both EPOC components during brief PPG dropouts instead of freezing state
            epoc_fast *= math.exp(-dt_s / 45.0)
            epoc_slow *= math.exp(-dt_s / 1500.0)
            epoc = epoc_fast + epoc_slow

    edwards = (
        zones["Z1"] * 1.0
        + zones["Z2"] * 2.0
        + zones["Z3"] * 3.0
        + zones["Z4"] * 4.0
        + zones["Z5"] * 5.0
    ) / 60.0

    # Smooth speed & cadence within contiguous non-gap segments for clean multi-phase gait segmentation
    labels: list[str] = []
    for i in range(n):
        lo, hi = max(0, i - 3), min(n, i + 4)
        idxs = [k for k in range(lo, hi) if seg_ids[k] == seg_ids[i]]
        v_sm = sum(eff_spd[k] for k in idxs) / max(1, len(idxs))
        c_sm = sum(eff_cad[k] for k in idxs) / max(1, len(idxs))
        if norm[i]["stat"] or (c_sm < 30.0 and v_sm < 0.40):
            labels.append("STOP")
        elif c_sm >= 175.0 or v_sm >= 3.33:
            labels.append("RUN")
        elif c_sm >= 141.0 or v_sm >= 2.15:
            labels.append("JOG")
        elif v_sm >= 1.35 or c_sm >= 112.0:
            labels.append("BRISK_WALK")
        else:
            labels.append("SLOW_WALK")

    # Group contiguous labels strictly within the same non-pause segment
    def _group_runs(seq: list[str]) -> list[tuple[str, int, int, int]]:
        runs: list[tuple[str, int, int, int]] = []
        s_i = 0
        while s_i < len(seq):
            e_i = s_i
            while e_i + 1 < len(seq) and seq[e_i + 1] == seq[s_i] and seg_ids[e_i + 1] == seg_ids[s_i]:
                e_i += 1
            runs.append((seq[s_i], s_i, e_i, seg_ids[s_i]))
            s_i = e_i + 1
        return runs

    # Greedily absorb shortest transient blips (< 12s) into the longer same-segment neighbor (no ping-pong!)
    if n >= 30:
        for _ in range(max(4, n // 4)):
            runs = _group_runs(labels)
            candidates: list[tuple[int, int]] = []
            for r_idx, (_lbl, s_i, e_i, sid) in enumerate(runs):
                dur = sum(dts[s_i : e_i + 1])
                has_same_seg_nbr = (r_idx > 0 and runs[r_idx - 1][3] == sid) or (
                    r_idx + 1 < len(runs) and runs[r_idx + 1][3] == sid
                )
                if dur < 12 and has_same_seg_nbr:
                    candidates.append((dur, r_idx))
            if not candidates:
                break
            candidates.sort()
            _, r_idx = candidates[0]
            _lbl, s_i, e_i, sid = runs[r_idx]
            left = runs[r_idx - 1] if (r_idx > 0 and runs[r_idx - 1][3] == sid) else None
            right = runs[r_idx + 1] if (r_idx + 1 < len(runs) and runs[r_idx + 1][3] == sid) else None
            if left and right:
                if left[0] == right[0]:
                    repl = left[0]
                else:
                    left_dur = sum(dts[left[1] : left[2] + 1])
                    right_dur = sum(dts[right[1] : right[2] + 1])
                    repl = left[0] if left_dur >= right_dur else right[0]
            elif left:
                repl = left[0]
            else:
                repl = right[0]  # type: ignore[index]
            for k in range(s_i, e_i + 1):
                labels[k] = repl

    phases: list[dict[str, Any]] = []
    moving_hr_dist_m = 0.0
    moving_beats = 0.0
    total_dist_m = 0.0
    for lbl, s_i, e_i, _sid in _group_runs(labels):
        seg_dist = 0.0
        seg_hr_dist = 0.0
        seg_beats = 0.0
        seg_hrs: list[int] = []
        seg_cads: list[float] = []
        seg_spds: list[float] = []
        for k in range(s_i, e_i + 1):
            d_k = eff_spd[k] * dts[k]
            seg_dist += d_k
            total_dist_m += d_k
            seg_spds.append(eff_spd[k])
            if eff_cad[k] >= 30.0:
                seg_cads.append(eff_cad[k])
            if norm[k]["hr"] is not None:
                seg_hrs.append(norm[k]["hr"])
                seg_hr_dist += d_k
                seg_beats += (float(norm[k]["hr"]) / 60.0) * dts[k]
        if lbl != "STOP":
            moving_hr_dist_m += seg_hr_dist
            moving_beats += seg_beats
        dur_s = max(1, sum(dts[s_i : e_i + 1]))
        phases.append(
            {
                "label": lbl,
                "startTsSec": norm[s_i]["ts"],
                "endTsSec": norm[e_i]["ts"],
                "durationSec": dur_s,
                "distanceM": round(seg_dist, 1),
                "avgSpeedKmh": round((seg_dist / dur_s) * 3.6, 2),
                "maxSpeedKmh": round(max(seg_spds, default=0.0) * 3.6, 2),
                "avgCadenceSpm": round(sum(seg_cads) / len(seg_cads), 1) if seg_cads else 0.0,
                "avgHr": round(sum(seg_hrs) / len(seg_hrs), 1) if seg_hrs else None,
                "maxHr": max(seg_hrs) if seg_hrs else None,
                "efficiencyMPerBeat": round(seg_hr_dist / seg_beats, 3) if (lbl != "STOP" and seg_beats > 10.0) else None,
            }
        )

    # Gated HRR-60s and HRR-120s:
    # - 5s smoothed HR peak prevents 1s optical spikes
    # - Picks the LAST timestamp within 1.5 bpm of peak so plateau runs measure recovery from deceleration start
    # - Requires real motion signal (cadence/steps OR speed) proving low-exertion post-peak recovery
    hr_pts = [(norm[i]["ts"], float(norm[i]["hr"]), eff_cad[i], eff_spd[i]) for i in range(n) if norm[i]["hr"] is not None]
    hrr60: float | None = None
    hrr120: float | None = None
    peak_hr: int | None = None
    peak_ts: int | None = None
    gate_reason = "ok"
    min_peak_hr = rhr_safe + 0.55 * hr_span
    if not hr_pts:
        gate_reason = "no_hr_samples"
    elif not (has_cad_or_steps or has_speed_signal):
        gate_reason = "no_motion_signal_for_hrr_gate"
    else:
        m_hr = len(hr_pts)
        sm_hrs: list[float] = []
        for idx_h in range(m_hr):
            t_cur = hr_pts[idx_h][0]
            win_vals = [hr_pts[j][1] for j in range(max(0, idx_h - 2), min(m_hr, idx_h + 3)) if abs(hr_pts[j][0] - t_cur) <= 5]
            # 5-point median eliminates 1-2s optical HR spikes while preserving true plateaus
            sm_hrs.append(float(statistics.median(win_vals)) if win_vals else hr_pts[idx_h][1])
        max_sm_hr = max(sm_hrs)
        if max_sm_hr < min_peak_hr:
            peak_idx = sm_hrs.index(max_sm_hr)
            peak_ts = hr_pts[peak_idx][0]
            peak_hr = int(round(max_sm_hr))
            gate_reason = "peak_hr_below_moderate_threshold"
        else:
            # Group contiguous near-peak bouts (>= max_sm_hr - 1.5, gap <= 15s) and take ONLY each bout's
            # trailing edge so recovery is measured from true deceleration start (never backing into a plateau!).
            near_peak_idxs = [idx_h for idx_h, v in enumerate(sm_hrs) if v >= max_sm_hr - 1.5]
            bout_ends: list[int] = []
            for idx_h in near_peak_idxs:
                if not bout_ends or (hr_pts[idx_h][0] - hr_pts[bout_ends[-1]][0]) > 15:
                    bout_ends.append(idx_h)
                else:
                    bout_ends[-1] = idx_h
            end_hr_ts = hr_pts[-1][0]
            ends_with_room = [b_end for b_end in bout_ends if end_hr_ts - hr_pts[b_end][0] >= 55]
            peak_idx = ends_with_room[-1] if ends_with_room else bout_ends[-1]
            peak_ts = hr_pts[peak_idx][0]
            peak_hr = int(round(sm_hrs[peak_idx]))

            rec60 = [p for p in hr_pts if peak_ts + 15 <= p[0] <= peak_ts + 65]
            at60_pts = [p for p in hr_pts if peak_ts + 55 <= p[0] <= peak_ts + 65]
            at60 = [p[1] for p in at60_pts]
            distinct_rec60 = len({p[0] for p in rec60})
            if not at60 or distinct_rec60 < 20:
                gate_reason = "insufficient_post_peak_duration"
            else:
                def _has_sustained_reaccel(win_pts: list[tuple[int, float, float, float]]) -> bool:
                    consec = 0
                    for p in win_pts:
                        fast_cad = has_cad_or_steps and p[2] >= 150.0
                        fast_spd = has_speed_signal and p[3] >= 3.0
                        if fast_cad or fast_spd:
                            consec += 1
                            if consec >= 10:
                                return True
                        else:
                            consec = 0
                    return False

                cad_ok = (not has_cad_or_steps) or ((sum(p[2] for p in rec60) / len(rec60)) < 130.0)
                spd_ok = (not has_speed_signal) or ((sum(p[3] for p in rec60) / len(rec60)) < 1.8)
                at60_cad_ok = (not has_cad_or_steps) or (
                    (sum(p[2] for p in at60_pts) / len(at60_pts)) < 120.0 and max(p[2] for p in at60_pts) < 150.0
                )
                at60_spd_ok = (not has_speed_signal) or (
                    (sum(p[3] for p in at60_pts) / len(at60_pts)) < 1.6 and max(p[3] for p in at60_pts) < 2.5
                )
                if not (cad_ok and spd_ok):
                    gate_reason = "no_post_peak_recovery_window"
                elif not (at60_cad_ok and at60_spd_ok) or _has_sustained_reaccel(rec60):
                    gate_reason = "reacceleration_during_hrr_window"
                else:
                    hrr60 = round(float(peak_hr) - (sum(at60) / len(at60)), 1)
                    rec120 = [p for p in hr_pts if peak_ts + 65 <= p[0] <= peak_ts + 125]
                    at120_pts = [p for p in hr_pts if peak_ts + 115 <= p[0] <= peak_ts + 125]
                    at120 = [p[1] for p in at120_pts]
                    if at120 and len({p[0] for p in rec120}) >= 20:
                        cad120_ok = (not has_cad_or_steps) or ((sum(p[2] for p in rec120) / len(rec120)) < 130.0)
                        spd120_ok = (not has_speed_signal) or ((sum(p[3] for p in rec120) / len(rec120)) < 1.8)
                        at120_cad_ok = (not has_cad_or_steps) or (
                            (sum(p[2] for p in at120_pts) / len(at120_pts)) < 120.0 and max(p[2] for p in at120_pts) < 150.0
                        )
                        at120_spd_ok = (not has_speed_signal) or (
                            (sum(p[3] for p in at120_pts) / len(at120_pts)) < 1.6 and max(p[3] for p in at120_pts) < 2.5
                        )
                        if cad120_ok and spd120_ok and at120_cad_ok and at120_spd_ok and not _has_sustained_reaccel(rec120):
                            hrr120 = round(float(peak_hr) - (sum(at120) / len(at120)), 1)

    efficiency = round(moving_hr_dist_m / moving_beats, 3) if moving_beats > 20.0 else None
    peak_epoc_r = round(peak_epoc, 1)
    end_epoc_r = round(epoc, 1)
    return {
        "exerciseType": exercise_type,
        "sampleCount": n,
        "durationSec": max(1, sum(dts)),
        "banisterTrimp": round(banister, 2),
        "edwardsTrimp": round(edwards, 2),
        "hrZonesSec": zones,
        "phases": phases,
        "hrr60": hrr60,
        "hrr120": hrr120,
        "hrrPeakHr": peak_hr,
        "hrrPeakTsSec": peak_ts,
        "hrrGateReason": gate_reason,
        "cardiacEfficiencyMPerBeat": efficiency,
        "peakEpocProxyScore": peak_epoc_r,
        "endEpocProxyScore": end_epoc_r,
        "epocMethod": "dual_exp_hrr_proxy",
        "peakEpocMlKg": peak_epoc_r,
        "endEpocMlKg": end_epoc_r,
        "totalDistanceM": round(total_dist_m, 1),
    }


def denoise_gps_track(
    points: list[dict[str, Any]],
    *,
    steps_by_sec: dict[int, int] | None = None,
    cadence_spm_by_sec: dict[int, int] | None = None,
    stride_cm_by_sec: dict[int, int] | None = None,
    exercise_type: str = "walking",
    max_accuracy_m: float = 25.0,
    stationary_min_sec: int = 5,
    enable_zupt: bool = True,
    use_kalman_rts: bool = True,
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
            "smootherMode": "kalman_rts" if use_kalman_rts else "ma3",
            "rawPoints": len(points),
            "cleanPoints": len(points),
            "validGpsCoverageSec": 0,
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
    for a, b in pairwise(ordered):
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
    # Integrate valid GPS coverage ONLY across points that genuinely passed Layer 1a accuracy filtering (`good_acc`),
    # NEVER across the fallback `work = dedup` when all fixes are >max_accuracy_m indoor junk!
    # Accumulate only adjacent intervals 0 < dt <= 15s so 0.2–1.0 Hz valid sparse tracks qualify while >15s indoor
    # dropouts contribute 0s (never gifting 15 free seconds per dropout).
    if len(good_acc) >= 2:
        valid_gps_coverage_sec = 0
        for ga, gb in pairwise(good_acc):
            dt_g = int(gb["tsSec"]) - int(ga["tsSec"])
            if 0 < dt_g <= 15:
                valid_gps_coverage_sec += dt_g
    else:
        valid_gps_coverage_sec = 0
    work = good_acc if len(good_acc) >= 2 else dedup

    # Layer 2: Zero-Cadence Stationary Anchor Clamping (ZUPT) + First-Valid-Fix Re-Anchor on Resume
    has_hw_cad = bool(cadence_spm_by_sec and any(v is not None and int(v) >= 30 for v in cadence_spm_by_sec.values()))
    use_zupt = bool(enable_zupt and (steps_by_sec or has_hw_cad))
    stationary_flags = [False] * len(work)
    reanchor_flags = [False] * len(work)
    stationary_clamped = 0
    reanchored_count = 0
    if use_zupt and (steps_by_sec or has_hw_cad):
        step_keys = list(steps_by_sec.keys()) if steps_by_sec else list((cadence_spm_by_sec or {}).keys())
        min_step_ts = min(step_keys)
        max_step_ts = max(step_keys)
        zero_mask = []
        for p in work:
            t = int(p["tsSec"])
            if min_step_ts <= t <= max_step_ts:
                st_zero = (not steps_by_sec) or (int(steps_by_sec.get(t, 0)) == 0)
                cad_active = has_hw_cad and int((cadence_spm_by_sec or {}).get(t) or 0) >= 30
                zero_mask.append(st_zero and not cad_active)
            else:
                zero_mask.append(False)

        i = 0
        while i < len(work):
            if not zero_mask[i]:
                i += 1
                continue
            j = i
            while j + 1 < len(work) and zero_mask[j + 1]:
                # Verify no non-zero steps/cadence occurred during a GPS gap between j and j+1
                t_cur = int(work[j]["tsSec"])
                t_nxt = int(work[j + 1]["tsSec"])
                if t_nxt > t_cur + 1 and any(
                    (steps_by_sec and int(steps_by_sec.get(t, 0)) > 0)
                    or (has_hw_cad and int((cadence_spm_by_sec or {}).get(t) or 0) >= 30)
                    for t in range(t_cur + 1, t_nxt)
                ):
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

    valid_strides = [int(v) for v in (stride_cm_by_sec or {}).values() if v is not None and 25 <= int(v) <= 220]
    median_stride_cm = float(statistics.median(valid_strides)) if valid_strides else None

    def _lookup_stride_cm(ts_sec: int) -> float | None:
        if not stride_cm_by_sec:
            return None
        v = stride_cm_by_sec.get(ts_sec)
        if v is not None and 25 <= int(v) <= 220:
            return float(v)
        for delta in (1, -1, 2, -2, 3, -3):
            v2 = stride_cm_by_sec.get(ts_sec + delta)
            if v2 is not None and 25 <= int(v2) <= 220:
                return float(v2)
        return median_stride_cm

    def _local_max_mps(ts_sec: int) -> float:
        if not use_cadence_cap:
            return max_mps
        # Prefer band DSP-filtered hardware cadence (`cadence_spm`, zero burst aliasing)
        if has_hw_cad and cadence_spm_by_sec and ts_sec in cadence_spm_by_sec:
            cad_hw = cadence_spm_by_sec.get(ts_sec)
            if cad_hw is not None:
                cad_i = int(cad_hw)
                if cad_i >= 30:
                    cadence_sps = float(cad_i) / 60.0
                    if cadence_sps >= _WALKING_JOG_CADENCE_SPS:
                        stride_cm = _lookup_stride_cm(ts_sec)
                        if stride_cm is not None:
                            jog_cap = cadence_sps * max(0.85, (stride_cm / 100.0) * 1.35) + 0.45
                        else:
                            jog_cap = cadence_sps * 1.75 + 0.55
                        return min(_WALKING_JOG_MAX_MPS, max(max_mps, jog_cap))
                    return min(max_mps, max(0.4, cadence_sps * 0.90 + 0.35))
                if not steps_by_sec or int(steps_by_sec.get(ts_sec, 0)) == 0:
                    # Hardware DSP explicitly reports stopped & zero step -> enforce stationary low-speed floor
                    return 0.4
        if not steps_by_sec or not (min_step_ts <= ts_sec <= max_step_ts):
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
            stride_cm = _lookup_stride_cm(ts_sec)
            if stride_cm is not None:
                jog_cap = cadence_sps * max(0.85, (stride_cm / 100.0) * 1.35) + 0.45
            else:
                jog_cap = cadence_sps * 1.75 + 0.55
            return min(_WALKING_JOG_MAX_MPS, max(max_mps, jog_cap))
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

    # Smooth continuous moving interior points (never across stationary/reanchor bounds)
    kalman_vel_idx: set[int] = set()
    if use_kalman_rts:
        smoothed, _krts_stats = smooth_gps_kalman_rts(work, _vel_indices_out=kalman_vel_idx)
    else:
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

    # Recompute clean distance (zero bridge jump across re-anchor!) & preserve Kalman-RTS state velocity when enabled
    clean_dist = 0.0
    effective_max_mps = max_mps
    for idx in range(1, len(smoothed)):
        a, b = smoothed[idx - 1], smoothed[idx]
        is_kvel = idx in kalman_vel_idx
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
        if use_kalman_rts and is_kvel and b.get("speedMps") is not None:
            b["speedMps"] = round(min(seg_cap, max(0.0, float(b["speedMps"]))), 2)
        else:
            b["speedMps"] = round(min(seg_cap, seg / dt), 2)
    if smoothed:
        is_kvel0 = 0 in kalman_vel_idx
        if stationary_flags[0]:
            smoothed[0]["speedMps"] = 0.0
        elif use_kalman_rts and is_kvel0 and smoothed[0].get("speedMps") is not None:
            smoothed[0]["speedMps"] = round(min(_local_max_mps(int(smoothed[0]["tsSec"])), max(0.0, float(smoothed[0]["speedMps"]))), 2)
        else:
            smoothed[0]["speedMps"] = smoothed[1]["speedMps"] if len(smoothed) > 1 else 0.0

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
        "smootherMode": "kalman_rts" if use_kalman_rts else "ma3",
        "rawPoints": len(ordered),
        "cleanPoints": len(smoothed),
        "validGpsCoverageSec": valid_gps_coverage_sec,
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
    cadence_spm_by_sec: dict[int, int] | None = None,
    hr_by_sec: dict[int, int] | None = None,
    stride_cm_by_sec: dict[int, int] | None = None,
    exercise_type_override: str | None = None,
    raw_dir: Path | None = None,
    denoise: bool = True,
    enable_zupt: bool = True,
    use_kalman_rts: bool = True,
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
            if math.isfinite(acc_val) and acc_val > 0.0:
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
    if exercise_type_override:
        ex_type = str(exercise_type_override)
        comp_ex, comp_title = load_companion_sport_meta(raw_dir, file_id)
        if comp_ex == ex_type and comp_title:
            title_cn = comp_title
        else:
            matched_title = next(
                (t for sl, t in XIAOMI_WORKOUT_TYPE_MAP.values() if sl == ex_type),
                None,
            ) or next(
                (t for sl, t in SPORTS_SUBTYPE_DEFAULT_MAP.values() if sl == ex_type),
                None,
            )
            if matched_title:
                title_cn = matched_title
    else:
        comp_ex, comp_title = load_companion_sport_meta(raw_dir, file_id)
        if comp_ex:
            ex_type = comp_ex
        if comp_title:
            title_cn = comp_title
    stats: dict[str, Any] = {}
    eff_steps = steps_by_sec
    eff_cad = cadence_spm_by_sec
    eff_hr = hr_by_sec
    eff_stride = stride_cm_by_sec
    if eff_steps is None or eff_cad is None or eff_hr is None or eff_stride is None:
        comp_steps, comp_cad, comp_hr, comp_stride = load_companion_workout_extras(raw_dir, file_id)
        if eff_steps is None:
            eff_steps = comp_steps
        if eff_cad is None:
            eff_cad = comp_cad
        if eff_hr is None:
            eff_hr = comp_hr
        if eff_stride is None:
            eff_stride = comp_stride
    # Capture full raw GPS time span BEFORE Layer 1a drops >25m indoor junk fixes so mixed outdoor+indoor
    # tracks never truncate `end_ts_ms`/`raw_span_sec` to an early outdoor fragment and fake 100% coverage!
    raw_start_sec = int(file_id.ts_sec) if file_id.ts_sec > 0 else min(int(p["tsSec"]) for p in points)
    raw_end_sec = max(max(int(p["tsSec"]) for p in points), raw_start_sec + 1)

    if denoise:
        points, stats = denoise_gps_track(
            points,
            steps_by_sec=eff_steps,
            cadence_spm_by_sec=eff_cad,
            stride_cm_by_sec=eff_stride,
            exercise_type=ex_type,
            enable_zupt=enable_zupt,
            use_kalman_rts=use_kalman_rts,
        )
        dist_m = float(stats["cleanDistanceM"])
        clean_max_kmh = float(stats["cleanMaxSpeedKmh"])
    else:
        points.sort(key=lambda p: p["tsSec"])
        good_raw_pts = [p for p in points if p.get("accM") is None or float(p["accM"]) <= 25.0]
        dist_m = 0.0
        good_max_spd = 0.0
        for a, b in pairwise(good_raw_pts):
            seg = _haversine_m(a["lat"], a["lon"], b["lat"], b["lon"])
            if seg < 250.0:
                dist_m += seg
            if a.get("speedMps") is not None and 0.0 <= float(a["speedMps"]) < 45.0:
                good_max_spd = max(good_max_spd, float(a["speedMps"]))
        if good_raw_pts and good_raw_pts[-1].get("speedMps") is not None and 0.0 <= float(good_raw_pts[-1]["speedMps"]) < 45.0:
            good_max_spd = max(good_max_spd, float(good_raw_pts[-1]["speedMps"]))
        clean_max_kmh = round(good_max_spd * 3.6, 2) if good_max_spd > 0.2 else 0.0

    start_sec = raw_start_sec
    end_sec = max(raw_end_sec, points[-1]["tsSec"]) if points else raw_end_sec

    saved_gpx: str | None = None
    if gpx_dir is not None:
        stamp = datetime.fromtimestamp(start_sec, tz=timezone.utc).strftime("%Y%m%dT%H%M%SZ")
        gpx_file = write_workout_gpx(
            points,
            Path(gpx_dir) / f"{stamp}_{ex_type}.gpx",
            name=title_cn,
            hr_by_sec=eff_hr,
        )
        saved_gpx = str(gpx_file)

    raw_span_sec = max(1, end_sec - start_sec)
    # Use bounded valid post-accM-filter GPS coverage integral (0 < dt <= 15s on good_acc points; 0 if <2 valid fixes)
    # stored in dedicated `gps_valid_sec` (never overloading wall-clock `duration_sec`), AND suppress spiderweb
    # distance/speed completely when <2 fixes passed Layer 1a accuracy filtering (`gps_valid_sec == 0`).
    if denoise:
        gps_valid_sec = min(raw_span_sec, max(0, int(stats.get("validGpsCoverageSec") or 0)))
    else:
        good_raw = [p for p in points if p.get("accM") is None or float(p["accM"]) <= 25.0]
        cov_raw = 0
        if len(good_raw) >= 2:
            for ga, gb in pairwise(good_raw):
                dt_g = int(gb["tsSec"]) - int(ga["tsSec"])
                if 0 < dt_g <= 15:
                    cov_raw += dt_g
        gps_valid_sec = min(raw_span_sec, cov_raw)
    row = SportWorkoutRow(
        device_id=device_id,
        start_ts_ms=start_sec * 1000,
        end_ts_ms=end_sec * 1000,
        duration_sec=raw_span_sec,
        file_subtype=int(file_id.subtype),
        xiaomi_type=None,
        exercise_type=ex_type,
        title=title_cn,
        distance_m=(int(round(dist_m)) if (gps_valid_sec > 0 and dist_m >= 5.0) else None),
        speed_max_kmh=(round(clean_max_kmh, 2) if (gps_valid_sec > 0 and clean_max_kmh > 0.7) else None),
        has_gps=1,
        gps_valid_sec=gps_valid_sec,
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


def build_workout_track_payload(
    store: Any,
    *,
    device_id: str,
    tz: Any,
    start_ts_ms: int | None = None,
    hr_rest: float = 58.0,
    hr_max: float = 190.0,
    max_points: int = 500,
) -> dict[str, Any]:
    """Assemble phase-tagged 1 Hz workout GPS track + telemetry for the shared Leaflet map.

    When `start_ts_ms` is omitted, automatically selects the latest workout that has GPS samples.
    Preserves phase transitions, peak speed, and peak HR while bounding point count to `max_points`.
    """
    from .geo_calibration import guess_region, wgs84_to_gcj02

    recent_rows = list(reversed(store.list_sport_workouts(device_id, limit=60)))
    gps_workouts: list[dict[str, Any]] = []
    target_row: dict[str, Any] | None = None
    req_ms = int(start_ts_ms) if start_ts_ms and int(start_ts_ms) > 0 else None

    for w in recent_rows:
        st_ms = int(w.get("start_ts_ms") or 0)
        if st_ms <= 0:
            continue
        if int(w.get("has_gps") or 0) > 0 or w.get("gpx_path"):
            dt_l = datetime.fromtimestamp(st_ms / 1000.0, tz=timezone.utc).astimezone(tz)
            gps_workouts.append(
                {
                    "startTsMs": st_ms,
                    "date": dt_l.strftime("%Y-%m-%d"),
                    "startTime": dt_l.strftime("%H:%M"),
                    "title": str(w.get("title") or w.get("exercise_type") or "运动"),
                    "exerciseType": str(w.get("exercise_type") or "walking"),
                    "durationSec": int(w.get("duration_sec") or 0),
                    "distanceM": w.get("distance_m"),
                    "speedMaxKmh": w.get("speed_max_kmh"),
                    "hrAvg": w.get("hr_avg"),
                }
            )
        if req_ms is not None and abs(st_ms - req_ms) <= 10_000 and target_row is None:
            target_row = w

    if req_ms is None:
        if gps_workouts:
            req_ms = int(gps_workouts[0]["startTsMs"])
            target_row = next(
                (w for w in recent_rows if int(w.get("start_ts_ms") or 0) == req_ms),
                None,
            )
        else:
            return {
                "ok": True,
                "found": False,
                "availableGpsWorkouts": [],
                "points": [],
                "phases": [],
            }

    samples = store.list_sport_workout_samples(device_id, req_ms, limit=25_000, tolerance_ms=10_000)
    if not samples:
        return {
            "ok": True,
            "found": False,
            "workoutStartMs": req_ms,
            "availableGpsWorkouts": gps_workouts[:20],
            "points": [],
            "phases": [],
        }

    ex_type_s = str((target_row or {}).get("exercise_type") or "walking")
    telemetry = analyze_workout_telemetry(
        samples,
        exercise_type=ex_type_s,
        rhr_bpm=hr_rest,
        hr_max_bpm=hr_max,
    )
    phases = list(telemetry.get("phases") or [])

    # Two-pointer phase lookup by ts_sec matching telemetry["phases"]
    p_idx = 0
    raw_gps: list[dict[str, Any]] = []
    t0_sec = int(samples[0].get("ts_sec") or (req_ms // 1000))
    for s in samples:
        lat = s.get("lat")
        lon = s.get("lon")
        if lat is None or lon is None:
            continue
        try:
            f_lat, f_lon = float(lat), float(lon)
        except (TypeError, ValueError):
            continue
        if not (-90.0 <= f_lat <= 90.0 and -180.0 <= f_lon <= 180.0) or (f_lat == 0.0 and f_lon == 0.0):
            continue
        ts_s = int(s.get("ts_sec") or t0_sec)
        while p_idx + 1 < len(phases) and ts_s > int(phases[p_idx].get("endTsSec") or 0):
            p_idx += 1
        ph_lbl = "STOP" if int(s.get("is_stationary") or 0) else "SLOW_WALK"
        ph_i = -1
        if p_idx < len(phases):
            ps = int(phases[p_idx].get("startTsSec") or 0)
            pe = int(phases[p_idx].get("endTsSec") or 0)
            if ps <= ts_s <= pe:
                ph_lbl = str(phases[p_idx].get("label") or ph_lbl)
                ph_i = p_idx
        spd_mps = s.get("speed_mps")
        spd_kmh = round(float(spd_mps) * 3.6, 2) if spd_mps is not None else None
        raw_hr = s.get("heart_rate") if s.get("heart_rate") is not None else s.get("hr")
        raw_gps.append(
            {
                "ts": ts_s,
                "offsetSec": max(0, ts_s - t0_sec),
                "lat": round(f_lat, 6),
                "lon": round(f_lon, 6),
                "speedKmh": spd_kmh,
                "hr": int(raw_hr) if raw_hr is not None else None,
                "cadence": int(s["cadence_spm"]) if s.get("cadence_spm") is not None else None,
                "altM": round(float(s["alt_m"]), 1) if s.get("alt_m") is not None else None,
                "phase": ph_lbl,
                "phaseIdx": ph_i,
            }
        )

    cap = max(50, min(2000, int(max_points or 500)))
    if len(raw_gps) > cap:
        keep_idx: set[int] = {0, len(raw_gps) - 1}
        # Preserve every phase boundary + peak speed + peak HR
        for i in range(1, len(raw_gps)):
            if raw_gps[i]["phaseIdx"] != raw_gps[i - 1]["phaseIdx"] or raw_gps[i]["phase"] != raw_gps[i - 1]["phase"]:
                keep_idx.add(i - 1)
                keep_idx.add(i)
        spd_candidates = [(p["speedKmh"], i) for i, p in enumerate(raw_gps) if p["speedKmh"] is not None]
        if spd_candidates:
            keep_idx.add(max(spd_candidates)[1])
        hr_candidates = [(p["hr"], i) for i, p in enumerate(raw_gps) if p["hr"] is not None]
        if hr_candidates:
            keep_idx.add(max(hr_candidates)[1])
        rem_slots = max(0, cap - len(keep_idx))
        if rem_slots > 0:
            step = max(1.0, len(raw_gps) / float(rem_slots))
            pos = 0.0
            while int(pos) < len(raw_gps) and len(keep_idx) < cap:
                keep_idx.add(int(pos))
                pos += step
        sampled = [raw_gps[i] for i in sorted(keep_idx)]
    else:
        sampled = raw_gps

    region = "other"
    needs_gcj02 = False
    if sampled:
        lats = sorted(p["lat"] for p in sampled)
        lons = sorted(p["lon"] for p in sampled)
        med_lat = lats[len(lats) // 2]
        med_lon = lons[len(lons) // 2]
        region = guess_region(med_lat, med_lon)
        needs_gcj02 = region == "china_mainland"
        for p in sampled:
            if needs_gcj02:
                glat, glon = wgs84_to_gcj02(p["lat"], p["lon"])
                p["gcjLat"] = glat
                p["gcjLon"] = glon
            else:
                p["gcjLat"] = p["lat"]
                p["gcjLon"] = p["lon"]

    dt_start = datetime.fromtimestamp(req_ms / 1000.0, tz=timezone.utc).astimezone(tz)
    return {
        "ok": True,
        "found": bool(sampled),
        "workoutStartMs": req_ms,
        "date": dt_start.strftime("%Y-%m-%d"),
        "startTime": dt_start.strftime("%H:%M"),
        "title": str((target_row or {}).get("title") or (target_row or {}).get("exercise_type") or "运动"),
        "exerciseType": str((target_row or {}).get("exercise_type") or "walking"),
        "durationSec": int((target_row or {}).get("duration_sec") or telemetry.get("durationSec") or 0),
        "distanceM": (target_row or {}).get("distance_m") or telemetry.get("totalDistM"),
        "region": region,
        "needsGcj02": needs_gcj02,
        "rawPointCount": len(raw_gps),
        "pointCount": len(sampled),
        "phases": phases,
        "telemetrySummary": {
            "banisterTrimp": telemetry.get("banisterTrimp"),
            "edwardsTrimp": telemetry.get("edwardsTrimp"),
            "hrr60": telemetry.get("hrr60"),
            "hrr120": telemetry.get("hrr120"),
            "hrr60Status": telemetry.get("hrr60Status"),
            "hrr120Status": telemetry.get("hrr120Status"),
            "peakEpocProxyScore": telemetry.get("peakEpocProxyScore"),
            "cardiacEfficiencyMPerBeat": telemetry.get("cardiacEfficiencyMPerBeat"),
            "totalDistM": telemetry.get("totalDistM"),
        },
        "points": sampled,
        "availableGpsWorkouts": gps_workouts[:20],
    }
