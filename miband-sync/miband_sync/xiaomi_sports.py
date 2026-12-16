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

from .raw_store import SportWorkoutRow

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


def parse_workout_gps(
    file_id: Any,
    data: bytes,
    *,
    device_id: str,
    gpx_dir: Path | None = None,
    source: str = "band_sport",
) -> tuple[SportWorkoutRow | None, list[dict[str, Any]]]:
    """Decode `TYPE_SPORTS` `DETAIL_GPS_TRACK (dt=2)` v1(12B) / v2(18B) / v3(26B) into trackpoints + GPX."""
    body = _verify_or_strip_crc(data)
    if body is None or len(body) <= 9:
        return None, []
    sample_size = {1: 12, 2: 18, 3: 26}.get(int(file_id.version), 0)
    if sample_size == 0:
        return None, []

    pos = 9  # 7B file_id + 1B pad + 1B header
    points: list[dict[str, Any]] = []
    max_spd_mps = 0.0
    while pos + sample_size <= len(body):
        ts_sec, lon, lat = struct.unpack_from("<Iff", body, pos)
        alt: float | None = None
        spd_mps: float | None = None
        if file_id.version >= 2:
            _acc, spd_raw = struct.unpack_from("<fH", body, pos + 12)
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
        points.append({"tsSec": int(ts_sec), "lat": float(lat), "lon": float(lon), "alt": alt, "speedMps": spd_mps})

    if len(points) < 2:
        return None, points

    points.sort(key=lambda p: p["tsSec"])
    dist_m = 0.0
    for a, b in zip(points, points[1:]):
        seg = _haversine_m(a["lat"], a["lon"], b["lat"], b["lon"])
        if seg < 250.0:  # reject impossible single-step GPS jumps
            dist_m += seg

    ex_type, title_cn = resolve_sport_meta(file_id.subtype, None)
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
        speed_max_kmh=round(max_spd_mps * 3.6, 2) if max_spd_mps > 0.2 else None,
        has_gps=1,
        gpx_path=saved_gpx,
        source=source,
    )
    return row, points
