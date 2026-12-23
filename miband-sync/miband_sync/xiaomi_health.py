"""Xiaomi MiWear Activity File Fetcher & Binary Parsers (Sleep, Naps, Daily Summary, Daily Details).

Byte-exact Python port of Gadgetbridge 2026.11.1:
- XiaomiActivityFileId (7-byte descriptor)
- XiaomiActivityFileFetcher (chunk reassembly + CRC-32 validation)
- SleepDetailsParser (v1..v6, incl. Mi Band 11 v6; captures main sleep + daytime naps + sleep stages)
- SleepStagesParser (v2)
- DailySummaryParser (v2..v5, Mi Band 10/11 v5 32-slot bitmap)
- DailyDetailsParser + XiaomiComplexActivityParser (v1..v4 minute-by-minute HR/SpO2/stress/steps)
"""

from __future__ import annotations

import hashlib
import logging
import struct
import zlib
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

from .raw_store import (
    ActivityMinuteRow,
    DailySummaryRow,
    HealthRawStore,
    HrvSampleRow,
    ManualSampleRow,
    MindfulnessSessionRow,
    SleepSessionRow,
    SleepStageRow,
    SportWorkoutRow,
    SportWorkoutSampleRow,
)
from .xiaomi_sports import (
    SUBTYPE_ESPORTS_FOCUS,
    parse_esports_focus_details_v1,
    parse_workout_details_v9,
    parse_workout_gps_with_samples,
    parse_workout_summary,
    workout_details_to_sample_rows,
)

logger = logging.getLogger(__name__)

TYPE_ACTIVITY = 0
TYPE_SPORTS = 1

SUBTYPE_ACTIVITY_DAILY = 0x00
SUBTYPE_ACTIVITY_SLEEP_STAGES = 0x03
SUBTYPE_ACTIVITY_MANUAL_SAMPLES = 0x06
SUBTYPE_ACTIVITY_SLEEP = 0x08
SUBTYPE_ACTIVITY_HR_ALERT = 0x09

MANUAL_SAMPLE_TYPE_HR = 0x11
MANUAL_SAMPLE_TYPE_SPO2 = 0x12
MANUAL_SAMPLE_TYPE_STRESS = 0x13

# Mi Band 11 native Breathing ("呼吸") sessions write continuous 1–2s HR streams
# into `00_06_00_v2` (sample_type=0x11) rather than a dedicated file subtype.
# Verified on real Mi Band 11 data:
# - Manual HR spot-check: ~3 samples over 4s
# - Native Breathing session: 90 samples over 156s (max internal gap 7s)
BREATHING_MAX_GAP_SEC = 20
BREATHING_MIN_DURATION_SEC = 45
BREATHING_MIN_UNIQUE_SAMPLES = 15
BREATHING_MAX_AVG_INTERVAL_SEC = 5.0

DETAIL_DETAILS = 0x00
DETAIL_SUMMARY = 0x01
DETAIL_GPS_TRACK = 0x02

SLEEP_STAGE_NAMES = {
    0: "NOT_SLEEP",
    1: "UNKNOWN",
    2: "DEEP",
    3: "LIGHT",
    4: "REM",
    5: "AWAKE",
}


def _decode_sleep_details_stage(raw_stage: int) -> int:
    return {
        0: 5,  # AWAKE
        1: 3,  # LIGHT_SLEEP
        2: 2,  # DEEP_SLEEP
        3: 4,  # REM_SLEEP
        4: 0,  # NOT_SLEEP
    }.get(raw_stage, 1)


def _valid_bit(header: bytes, idx: int) -> bool:
    byte_idx = idx // 8
    if byte_idx >= len(header):
        return False
    return (header[byte_idx] & (1 << (7 - (idx % 8)))) != 0


@dataclass(frozen=True)
class ActivityFileId:
    raw: bytes
    ts_sec: int
    tz_qtr: int
    version: int
    file_type: int
    subtype: int
    detail_type: int

    @classmethod
    def from_bytes(cls, raw: bytes) -> ActivityFileId:
        if len(raw) < 7:
            raise ValueError(f"ActivityFileId requires 7 bytes, got {len(raw)}")
        ts_sec, tz_qtr, version, flags = struct.unpack_from("<IbBB", raw, 0)
        file_type = (flags >> 7) & 1
        subtype = (flags & 0x7F) >> 2
        detail_type = flags & 0x03
        return cls(
            raw=bytes(raw[:7]),
            ts_sec=ts_sec,
            tz_qtr=tz_qtr,
            version=version,
            file_type=file_type,
            subtype=subtype,
            detail_type=detail_type,
        )

    @property
    def is_valid(self) -> bool:
        return not (self.ts_sec == 0 and self.version == 0)

    @property
    def label(self) -> str:
        tname = "ACTIVITY" if self.file_type == TYPE_ACTIVITY else "SPORTS"
        sname = {
            (TYPE_ACTIVITY, SUBTYPE_ACTIVITY_DAILY): "DAILY",
            (TYPE_ACTIVITY, SUBTYPE_ACTIVITY_SLEEP_STAGES): "SLEEP_STAGES",
            (TYPE_ACTIVITY, SUBTYPE_ACTIVITY_MANUAL_SAMPLES): "MANUAL",
            (TYPE_ACTIVITY, SUBTYPE_ACTIVITY_SLEEP): "SLEEP",
            (TYPE_ACTIVITY, SUBTYPE_ACTIVITY_HR_ALERT): "HR_ALERT",
        }.get((self.file_type, self.subtype), f"0x{self.subtype:02X}")
        dname = {
            DETAIL_DETAILS: "DETAILS",
            DETAIL_SUMMARY: "SUMMARY",
            DETAIL_GPS_TRACK: "GPS",
        }.get(self.detail_type, f"0x{self.detail_type:02X}")
        dt = datetime.fromtimestamp(self.ts_sec, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        return f"{dt} {tname}/{sname}/{dname} v{self.version}"

    @property
    def filename(self) -> str:
        dt = datetime.fromtimestamp(self.ts_sec, tz=timezone.utc).strftime("%Y%m%dT%H%M%S")
        return f"{dt}_{self.file_type:02X}_{self.subtype:02X}_{self.detail_type:02X}_v{self.version}.bin"


class ActivityChunkAssembler:
    """Reassembles channel-5 activity chunks and validates trailing CRC-32."""

    def __init__(self) -> None:
        self._buf = bytearray()
        self._expected_total = 0

    def reset(self) -> None:
        self._buf.clear()
        self._expected_total = 0

    def add_chunk(self, chunk: bytes) -> tuple[ActivityFileId, bytes] | None:
        if len(chunk) < 4:
            logger.warning("Ignoring short activity chunk (%d bytes)", len(chunk))
            return None
        total, num = struct.unpack_from("<HH", chunk, 0)
        if num == 1:
            self._buf.clear()
            self._expected_total = total
        self._buf.extend(chunk[4:])
        logger.debug("Activity chunk %d/%d (+%dB, total_buf=%dB)", num, total, len(chunk) - 4, len(self._buf))
        if num != total:
            return None

        data = bytes(self._buf)
        self.reset()
        if len(data) < 12:
            logger.warning("Assembled activity file too short (%d bytes)", len(data))
            return None
        calc_crc = zlib.crc32(data[:-4]) & 0xFFFFFFFF
        exp_crc = struct.unpack_from("<I", data, len(data) - 4)[0]
        if calc_crc != exp_crc:
            logger.warning("Activity CRC32 mismatch: got 0x%08X expected 0x%08X", calc_crc, exp_crc)
            return None
        fid = ActivityFileId.from_bytes(data[:7])
        return fid, data


@dataclass
class ParsedActivityFile:
    file_id: ActivityFileId
    parser_name: str
    sleep_sessions: list[SleepSessionRow] = field(default_factory=list)
    sleep_stages: list[SleepStageRow] = field(default_factory=list)
    daily_summaries: list[DailySummaryRow] = field(default_factory=list)
    activity_minutes: list[ActivityMinuteRow] = field(default_factory=list)
    hrv_samples: list[HrvSampleRow] = field(default_factory=list)
    manual_samples: list[ManualSampleRow] = field(default_factory=list)
    mindfulness_sessions: list[MindfulnessSessionRow] = field(default_factory=list)
    sport_workouts: list[SportWorkoutRow] = field(default_factory=list)
    sport_workout_samples: list[SportWorkoutSampleRow] = field(default_factory=list)
    workout_details: dict[str, Any] | None = None
    raw_len: int = 0


def _local_date_str(ts_ms: int, tz: ZoneInfo) -> str:
    return datetime.fromtimestamp(ts_ms / 1000.0, tz=timezone.utc).astimezone(tz).strftime("%Y-%m-%d")


def _extract_v6_sleep_hrv(
    data: bytes,
    end_limit: int,
    *,
    device_id: str,
    tz: ZoneInfo,
    source: str,
    bed_time: int,
    wakeup_time: int,
) -> tuple[list[HrvSampleRow], int | None, int | None, int | None]:
    """Extract native 10-min Sleep HRV (RMSSD, ms) & summary stats from Mi Band 11 SleepDetails v6.

    Verified binary layout of `00_08_01_v6.bin`:
    - Offset 38..62 (24B v6 extra header):
        u16[0]  = nightly HRV avg (ms, 0 on naps)
        u16[2]  = nightly HRV median (ms)
        u16[3]  = P10 lower bound (ms)
        u16[4]  = P90 upper bound (ms)
        u32@50  = last in-sleep HRV sample timestamp (sec)
        u16@54  = nightly HRV max (ms)
        u16@56  = nightly HRV min (ms)
    - Offset 62: inline0 (1-min HR u8[]), header `<HHI` (unit=60, count, ts0) + `count` bytes.
    - Immediately after inline0, before first `fb fa fc ff` magic:
        inline1 (10-min HRV u16[]), header `<HHI` (unit=600, count, ts0) + `count * 2` bytes.
    """
    hrv_avg: int | None = None
    hrv_min: int | None = None
    hrv_max: int | None = None
    samples: list[HrvSampleRow] = []

    if end_limit < 70:
        return samples, hrv_avg, hrv_min, hrv_max

    hdr_avg = struct.unpack_from("<H", data, 38)[0]
    hdr_max, hdr_min = struct.unpack_from("<HH", data, 54)
    if 1 <= hdr_avg <= 250:
        hrv_avg = int(hdr_avg)
    if 1 <= hdr_min <= 250:
        hrv_min = int(hdr_min)
    if 1 <= hdr_max <= 250:
        hrv_max = int(hdr_max)

    magic_off = data.find(b"\xfb\xfa\xfc\xff", 62, end_limit)
    inline_end = magic_off if magic_off != -1 else end_limit

    pos = 62
    if pos + 8 <= inline_end:
        u0, c0, t0 = struct.unpack_from("<HHI", data, pos)
        if u0 in (60, 1, 10, 30, 300) and c0 <= 2000 and pos + 8 + c0 <= inline_end:
            pos += 8 + c0
            if pos + 8 <= inline_end:
                u1, c1, t1 = struct.unpack_from("<HHI", data, pos)
                if (
                    u1 in (600, 300, 60)
                    and 0 < c1 <= 500
                    and 1_500_000_000 <= t1 <= 4_102_444_800
                    and pos + 8 + c1 * 2 <= inline_end
                ):
                    raw_vals = struct.unpack_from(f"<{c1}H", data, pos + 8)
                    in_sleep_vals: list[int] = []
                    for i, val in enumerate(raw_vals):
                        if 1 <= val <= 250:
                            ts_sec = t1 + i * u1
                            ts_ms = ts_sec * 1000
                            samples.append(
                                HrvSampleRow(
                                    device_id=device_id,
                                    ts_ms=ts_ms,
                                    local_date=_local_date_str(ts_ms, tz),
                                    hrv_ms=int(val),
                                    source=source,
                                    metric="rmssd",
                                )
                            )
                            if bed_time <= 0 or wakeup_time <= 0 or (bed_time <= ts_sec <= wakeup_time):
                                in_sleep_vals.append(int(val))
                    if in_sleep_vals:
                        if hrv_avg is None:
                            hrv_avg = int(round(sum(in_sleep_vals) / len(in_sleep_vals)))
                        if hrv_min is None:
                            hrv_min = min(in_sleep_vals)
                        if hrv_max is None:
                            hrv_max = max(in_sleep_vals)
    return samples, hrv_avg, hrv_min, hrv_max


def parse_sleep_details_with_hrv(
    file_id: ActivityFileId,
    data: bytes,
    *,
    device_id: str,
    tz: ZoneInfo,
    source: str = "nas_ble",
) -> tuple[list[SleepSessionRow], list[SleepStageRow], list[HrvSampleRow]]:
    """Port of SleepDetailsParser.java (v1..v6, incl. Mi Band 11 v6 Sleep HRV RMSSD)."""
    version = file_id.version
    if version in (1, 2, 3, 4):
        header_size = 1
    elif version == 5:
        header_size = 2
    elif version == 6:
        header_size = 3
    else:
        logger.warning("Unsupported SleepDetails version %d for %s", version, file_id.label)
        return [], [], []

    end_limit = len(data) - 4  # strip CRC-32
    pos = 8  # 7B fileId + 1B padding
    if pos + header_size + 9 > end_limit:
        return [], [], []

    header = data[pos : pos + header_size]
    pos += header_size
    header_idx = 0

    is_awake = data[pos]
    pos += 1
    header_idx += 1

    bed_time, wakeup_time = struct.unpack_from("<II", data, pos)
    pos += 8
    header_idx += 2

    if version >= 4:
        if _valid_bit(header, header_idx) and pos < end_limit:
            pos += 1  # sleepQuality
        header_idx += 1

    into_bed_ts_ms: int | None = None
    if version >= 5 and pos + 17 <= end_limit:
        pos += 9  # 9B metadata
        bed_time_2, _wakeup_time_2 = struct.unpack_from("<II", data, pos)
        pos += 8
        if bed_time_2 > 0:
            into_bed_ts_ms = bed_time_2 * 1000
        header_idx += 5

    hrv_samples: list[HrvSampleRow] = []
    hrv_avg: int | None = None
    hrv_min: int | None = None
    hrv_max: int | None = None
    if version == 6:
        hrv_samples, hrv_avg, hrv_min, hrv_max = _extract_v6_sleep_hrv(
            data,
            end_limit,
            device_id=device_id,
            tz=tz,
            source=source,
            bed_time=bed_time,
            wakeup_time=wakeup_time,
        )

    # For v1..v5 skip inline HR/SpO2/snore arrays; v6 adds 24B extra header metadata before
    # inline arrays, so let the fb_fa_fc_ff packet scanner below jump cleanly past them.
    if version <= 5:
        # Skip inline HR samples (u8)
        if _valid_bit(header, header_idx) and pos + 4 <= end_limit:
            _unit, count = struct.unpack_from("<HH", data, pos)
            pos += 4
            if count > 0:
                if version >= 2:
                    pos += 4
                pos += count
        header_idx += 1

        # Skip inline SpO2 samples (u8)
        if _valid_bit(header, header_idx) and pos + 4 <= end_limit:
            _unit, count = struct.unpack_from("<HH", data, pos)
            pos += 4
            if count > 0:
                if version >= 2:
                    pos += 4
                pos += count
        header_idx += 1

        # Skip inline snore samples (f32)
        if version >= 3:
            if _valid_bit(header, header_idx) and pos + 4 <= end_limit:
                _unit, count = struct.unpack_from("<HH", data, pos)
                pos += 4
                if count > 0:
                    if version >= 2:
                        pos += 4
                    pos += count * 4
            header_idx += 1

    summaries_by_start: dict[int, SleepSessionRow] = {}
    stages: list[SleepStageRow] = []

    magic = b"\xfb\xfa\xfc\xff"  # 0xfffcfafb in little-endian
    try:
        while pos + 17 <= end_limit:
            m_idx = data.find(magic, pos, end_limit)
            if m_idx == -1 or m_idx + 17 > end_limit:
                break
            hdr_pos = m_idx + 4
            hdr_len = data[hdr_pos]
            ts_val = struct.unpack_from("<q", data, hdr_pos + 1)[0]
            pkt_type = data[hdr_pos + 10]
            data_len = (data[hdr_pos + 11] << 8) | data[hdr_pos + 12]
            payload_pos = hdr_pos + 13

            # Reject false magic matches inside inline HR/SpO2 arrays (Mi Band 11 v6 uses hdr_len=17)
            if hdr_len > 24 or ts_val < 1_000_000_000 or ts_val > 4_102_444_800 or payload_pos + data_len > end_limit:
                pos = m_idx + 4
                continue

            if pkt_type in (0x02, 0x03, 0x09, 0x0C, 0x0D, 0x0E, 0x0F, 0x12):
                pos = payload_pos
                continue

            pkt_data = data[payload_pos : payload_pos + data_len]
            pos = payload_pos + data_len

            if pkt_type == 16 and len(pkt_data) == 13:
                # Summary packet (BIG ENDIAN inside pkt_data); skip multi-chunk intermediate records (len != 13)
                sleep_dur, wake_dur, light_dur, rem_dur, deep_dur = struct.unpack_from(">HHHHH", pkt_data, 1)
                if sleep_dur == 0 or sleep_dur > 1440 or wake_dur > 1440:
                    continue
                if (light_dur + rem_dur + deep_dur) > sleep_dur + 30:
                    logger.warning(
                        "Skipping inconsistent SleepDetails summary packet (total=%d stages=%d+%d+%d)",
                        sleep_dur,
                        light_dur,
                        rem_dur,
                        deep_dur,
                    )
                    continue
                start_ms = bed_time * 1000
                wake_ms = wakeup_time * 1000 if wakeup_time > 0 else None
                anchor_ms = wake_ms or start_ms
                eff_sleep_dur = sleep_dur
                if (deep_dur + light_dur + rem_dur) == 0 and wake_ms and wake_ms > start_ms:
                    span_min = int(round((wake_ms - start_ms) / 60_000.0))
                    if 0 < span_min <= 1440:
                        eff_sleep_dur = max(sleep_dur, span_min)
                if start_ms > 0:
                    cand = SleepSessionRow(
                        device_id=device_id,
                        start_ts_ms=start_ms,
                        wakeup_ts_ms=wake_ms,
                        into_bed_ts_ms=into_bed_ts_ms,
                        wake_date=_local_date_str(anchor_ms, tz),
                        is_awake=1 if is_awake == 1 else 0,
                        total_min=eff_sleep_dur,
                        deep_min=deep_dur,
                        light_min=light_dur,
                        rem_min=rem_dur,
                        awake_min=wake_dur,
                        source=source,
                        hrv_avg=hrv_avg,
                        hrv_min=hrv_min,
                        hrv_max=hrv_max,
                    )
                    prev = summaries_by_start.get(start_ms)
                    cand_staged = 1 if (deep_dur + light_dur + rem_dur) > 0 else 0
                    prev_staged = (
                        1
                        if (prev is not None and ((prev.deep_min or 0) + (prev.light_min or 0) + (prev.rem_min or 0)) > 0)
                        else 0
                    )
                    # Prefer staged summaries over unstaged/zero-stage packets, then larger duration
                    if prev is None or (cand_staged, sleep_dur) >= (prev_staged, prev.total_min or 0):
                        summaries_by_start[start_ms] = cand
            elif pkt_type == 17 and len(pkt_data) >= 2:
                # Sleep stages (BIG ENDIAN uint16 pairs); keep latest non-empty stage packet
                parsed_stages: list[SleepStageRow] = []
                cur_ms = ts_val * 1000
                for off in range(0, len(pkt_data) - 1, 2):
                    val = struct.unpack_from(">H", pkt_data, off)[0]
                    raw_stage = val >> 12
                    offset_min = val & 0x0FFF
                    code = _decode_sleep_details_stage(raw_stage)
                    parsed_stages.append(
                        SleepStageRow(
                            device_id=device_id,
                            ts_ms=cur_ms,
                            stage_code=code,
                            stage_name=SLEEP_STAGE_NAMES.get(code, f"STAGE_{code}"),
                            source=source,
                        )
                    )
                    cur_ms += offset_min * 60_000
                if parsed_stages:
                    stages = parsed_stages
    except struct.error as exc:
        logger.warning("Partial SleepDetails parse on %s: %s", file_id.label, exc)

    summaries = list(summaries_by_start.values())

    # Fallback / daytime nap session when no type-16 summary packet was embedded
    if not summaries and bed_time > 0:
        start_ms = bed_time * 1000
        wake_ms = wakeup_time * 1000 if wakeup_time > 0 else None
        dur_min = None
        if wake_ms and wake_ms > start_ms:
            dur_min = int(round((wake_ms - start_ms) / 60_000.0))
        anchor_ms = wake_ms or start_ms
        summaries.append(
            SleepSessionRow(
                device_id=device_id,
                start_ts_ms=start_ms,
                wakeup_ts_ms=wake_ms,
                into_bed_ts_ms=into_bed_ts_ms,
                wake_date=_local_date_str(anchor_ms, tz),
                is_awake=1 if is_awake == 1 else 0,
                total_min=dur_min,
                deep_min=None,
                light_min=None,
                rem_min=None,
                awake_min=None,
                source=source,
                hrv_avg=hrv_avg,
                hrv_min=hrv_min,
                hrv_max=hrv_max,
            )
        )

    return summaries, stages, hrv_samples


def parse_sleep_details(
    file_id: ActivityFileId,
    data: bytes,
    *,
    device_id: str,
    tz: ZoneInfo,
    source: str = "nas_ble",
) -> tuple[list[SleepSessionRow], list[SleepStageRow]]:
    """Backward-compatible wrapper returning `(summaries, stages)` without HRV list."""
    summaries, stages, _hrv = parse_sleep_details_with_hrv(
        file_id, data, device_id=device_id, tz=tz, source=source
    )
    return summaries, stages


def parse_manual_samples(
    file_id: ActivityFileId,
    data: bytes,
    *,
    device_id: str,
    source: str = "nas_ble",
) -> list[ManualSampleRow]:
    """Port of ManualSamplesParser (`00_06_00_v2`): 6-byte entries `(u32 ts_sec, u8 type, u8 value)`.

    Verified on Mi Band 11:
    - 0x11 (17): Manual Heart Rate (bpm)
    - 0x12 (18): Manual SpO2 (%)
    - 0x13 (19): Manual Stress (1..100)
    """
    end_limit = len(data) - 4
    pos = 8
    rows: list[ManualSampleRow] = []
    while pos + 6 <= end_limit:
        ts_sec, sample_type, value = struct.unpack_from("<IBB", data, pos)
        pos += 6
        if 1_500_000_000 <= ts_sec <= 4_102_444_800:
            rows.append(
                ManualSampleRow(
                    device_id=device_id,
                    ts_ms=ts_sec * 1000,
                    sample_type=int(sample_type),
                    value=int(value),
                    source=source,
                )
            )
    return rows


def extract_breathing_sessions_from_manual_samples(
    rows: list[ManualSampleRow],
    *,
    device_id: str,
    source: str = "band_breathing",
) -> list[MindfulnessSessionRow]:
    """Infer native Mi Band 11 Breathing sessions from dense `sample_type=0x11` HR streams.

    On Mi Band 11 (`miwear.watch.q66cn`), native Breathing ("呼吸") exercises do not emit
    a separate activity file subtype; instead they append a continuous 1–2s HR stream
    (`sample_type=0x11`) into the daily `00_06_00_v2` ManualSamples file. Normal manual
    HR spot-checks last only ~3–15s (~3–6 samples), whereas a >=1 min Breathing session
    produces >=15 distinct timestamps spanning >=45s with average cadence <=5s/sample.
    """
    hr_rows = [
        r
        for r in rows
        if r.sample_type == MANUAL_SAMPLE_TYPE_HR and r.value is not None and 30 <= int(r.value) <= 220
    ]
    if len(hr_rows) < BREATHING_MIN_UNIQUE_SAMPLES:
        return []
    # Python's Timsort is stable: preserves intra-second band order for hr_before / hr_after.
    hr_rows.sort(key=lambda r: r.ts_ms)

    clusters: list[list[ManualSampleRow]] = []
    cur: list[ManualSampleRow] = [hr_rows[0]]
    for row in hr_rows[1:]:
        gap_sec = (row.ts_ms - cur[-1].ts_ms) / 1000.0
        if gap_sec <= BREATHING_MAX_GAP_SEC:
            cur.append(row)
        else:
            clusters.append(cur)
            cur = [row]
    clusters.append(cur)

    sessions: list[MindfulnessSessionRow] = []
    for cl in clusters:
        start_ms = cl[0].ts_ms
        end_ms = cl[-1].ts_ms
        duration_sec = int((end_ms - start_ms) // 1000)
        unique_ts = len({r.ts_ms for r in cl})
        if duration_sec < BREATHING_MIN_DURATION_SEC or unique_ts < BREATHING_MIN_UNIQUE_SAMPLES:
            continue
        avg_interval = duration_sec / max(1, unique_ts - 1)
        if avg_interval > BREATHING_MAX_AVG_INTERVAL_SEC:
            continue
        sessions.append(
            MindfulnessSessionRow(
                device_id=device_id,
                start_ts_ms=start_ms,
                end_ts_ms=end_ms,
                duration_sec=duration_sec,
                source=source,
                session_type="breathing",
                hr_before=int(cl[0].value) if cl[0].value is not None else None,
                hr_after=int(cl[-1].value) if cl[-1].value is not None else None,
            )
        )
    return sessions


def parse_hr_alert_file(data: bytes) -> dict[str, Any] | None:
    """Decode Mi Band 11 High/Low Heart Rate Alert (`00_09_00_v2.bin`) into a summary dict.

    Verified binary layout:
    - bytes 0..7: ActivityFileId (7B) + 0x00 pad (1B)
    - bytes 8..20: `<IIBBH` -> (start_sec, end_sec, alert_kind, threshold_bpm, sample_count)
      where `alert_kind == 1` indicates High HR Alert (e.g. threshold=120 bpm).
    - bytes 20..20+cnt*5: `cnt` 5-byte `<IB` `(ts_sec, hr_bpm)` samples
    - trailing 4B: CRC-32
    """
    if len(data) < 24:
        return None
    calc_crc = zlib.crc32(data[:-4]) & 0xFFFFFFFF
    exp_crc = struct.unpack_from("<I", data, len(data) - 4)[0]
    if calc_crc != exp_crc:
        return None
    fid = ActivityFileId.from_bytes(data[:7])
    if fid.file_type != TYPE_ACTIVITY or fid.subtype != SUBTYPE_ACTIVITY_HR_ALERT:
        return None
    start_sec, end_sec, kind, threshold, cnt = struct.unpack_from("<IIBBH", data, 8)
    if not (1_500_000_000 <= start_sec <= 4_102_444_800) or end_sec < start_sec:
        return None
    end_limit = len(data) - 4
    hrs: list[int] = []
    pos = 20
    for _ in range(cnt):
        if pos + 5 > end_limit:
            break
        _ts, bpm = struct.unpack_from("<IB", data, pos)
        pos += 5
        if 20 <= bpm <= 240:
            hrs.append(int(bpm))
    return {
        "startTsMs": int(start_sec) * 1000,
        "endTsMs": max(int(end_sec), int(start_sec) + 1) * 1000,
        "durationSec": max(1, int(end_sec - start_sec)),
        "alertKind": "high_hr" if kind == 1 else f"hr_alert_{kind}",
        "thresholdBpm": int(threshold),
        "sampleCount": len(hrs),
        "minHr": min(hrs) if hrs else None,
        "maxHr": max(hrs) if hrs else None,
        "avgHr": round(sum(hrs) / len(hrs), 1) if hrs else None,
    }


def parse_sleep_stages(
    file_id: ActivityFileId,
    data: bytes,
    *,
    device_id: str,
    tz: ZoneInfo,
    source: str = "nas_ble",
) -> tuple[list[SleepSessionRow], list[SleepStageRow]]:
    """Port of SleepStagesParser.java (version 2)."""
    if file_id.version != 2 or len(data) < 8 + 29 + 4:
        return [], []
    end_limit = len(data) - 4
    pos = 8 + 7  # fileId(7) + pad(1) + unk1(7)
    sleep_dur = struct.unpack_from("<H", data, pos)[0]
    pos += 2
    bed_time, wakeup_time = struct.unpack_from("<II", data, pos)
    pos += 8
    pos += 3  # unk2
    deep_dur, light_dur, rem_dur, wake_dur = struct.unpack_from("<HHHH", data, pos)
    pos += 8
    if bed_time == 0 or wakeup_time == 0 or sleep_dur == 0:
        return [], []

    start_ms = bed_time * 1000
    wake_ms = wakeup_time * 1000
    session = SleepSessionRow(
        device_id=device_id,
        start_ts_ms=start_ms,
        wakeup_ts_ms=wake_ms,
        into_bed_ts_ms=None,
        wake_date=_local_date_str(wake_ms, tz),
        is_awake=0,
        total_min=int(sleep_dur),
        deep_min=int(deep_dur),
        light_min=int(light_dur),
        rem_min=int(rem_dur),
        awake_min=int(wake_dur),
        source=source,
    )
    stages: list[SleepStageRow] = []
    if pos < end_limit:
        pos += 1  # unk3
        while pos + 5 <= end_limit:
            t_sec, phase = struct.unpack_from("<IB", data, pos)
            pos += 5
            stages.append(
                SleepStageRow(
                    device_id=device_id,
                    ts_ms=t_sec * 1000,
                    stage_code=phase,
                    stage_name=SLEEP_STAGE_NAMES.get(phase, f"STAGE_{phase}"),
                    source=source,
                )
            )
    return [session], stages


def parse_daily_summary(
    file_id: ActivityFileId,
    data: bytes,
    *,
    device_id: str,
    tz: ZoneInfo,
    source: str = "nas_ble",
) -> DailySummaryRow | None:
    """Port of DailySummaryParser.java (versions 2, 3, 4, 5 — Mi Band 10/11 uses v5)."""
    version = file_id.version
    header_size = {2: 2, 3: 3, 4: 3, 5: 4}.get(version, 0)
    if header_size == 0 or len(data) < 8 + header_size + 4:
        return None
    header = data[8 : 8 + header_size]
    if not any(header):
        return None

    slot_count = 15 if version == 2 else (32 if version == 5 else 21)
    pos = 8 + header_size
    end_limit = len(data) - 4

    # Slot byte sizes matching DailySummaryParser.SLOTS[0..31]
    slot_specs = [
        ("steps", "<I", 4),
        ("active_calories", "<H", 2),
        ("_res2", "B", 1),
        ("hr_resting", "B", 1),
        ("hr_max", "B", 1),
        ("_hr_max_ts", "<I", 4),
        ("hr_min", "B", 1),
        ("_hr_min_ts", "<I", 4),
        ("hr_avg", "B", 1),
        ("stress_avg", "B", 1),
        ("stress_max", "B", 1),
        ("stress_min", "B", 1),
        ("standing", "3B", 3),
        ("calories", "<H", 2),
        ("recovery_hours", "<H", 2),
        ("_res15", "B", 1),
        ("spo2_max", "B", 1),
        ("_spo2_max_ts", "<I", 4),
        ("spo2_min", "B", 1),
        ("_spo2_min_ts", "<I", 4),
        ("spo2_avg", "B", 1),
        ("_tl_day", "<H", 2),
        ("_tl_week", "<H", 2),
        ("_tl_level", "B", 1),
        ("_vit_light", "B", 1),
        ("_vit_mod", "B", 1),
        ("_vit_high", "B", 1),
        ("vitality_current", "<H", 2),
        ("_res28", "B", 1),
        ("_res29", "B", 1),
        ("_res30", "<H", 2),
        ("_res31", "<H", 2),
    ]

    vals: dict[str, int | None] = {}
    for idx in range(slot_count):
        name, fmt, size = slot_specs[idx]
        if pos + size > end_limit:
            break
        valid = _valid_bit(header, idx)
        if fmt == "3B":
            b0, b1, b2 = data[pos], data[pos + 1], data[pos + 2]
            val = b0 | (b1 << 8) | (b2 << 16)
            if name == "standing":
                # Xiaomi stores daily standing as a 24-bit hourly bitmask (bits 0..23 -> 0..24 standing hours)
                val = int(val).bit_count()
                if not (0 <= val <= 24):
                    valid = False
        else:
            val = struct.unpack_from(fmt, data, pos)[0]
        pos += size
        if valid and not name.startswith("_"):
            vals[name] = int(val)

    ts_ms = file_id.ts_sec * 1000
    day_date = _local_date_str(ts_ms, tz)
    return DailySummaryRow(
        device_id=device_id,
        day_date=day_date,
        ts_ms=ts_ms,
        steps=vals.get("steps"),
        hr_resting=vals.get("hr_resting"),
        hr_avg=vals.get("hr_avg"),
        hr_min=vals.get("hr_min"),
        hr_max=vals.get("hr_max"),
        spo2_avg=vals.get("spo2_avg"),
        spo2_min=vals.get("spo2_min"),
        spo2_max=vals.get("spo2_max"),
        stress_avg=vals.get("stress_avg"),
        stress_min=vals.get("stress_min"),
        stress_max=vals.get("stress_max"),
        calories=vals.get("calories"),
        active_calories=vals.get("active_calories"),
        standing=vals.get("standing"),
        recovery_hours=vals.get("recovery_hours"),
        vitality_current=vals.get("vitality_current"),
        source=source,
    )


class _ComplexActivityReader:
    """Port of XiaomiComplexActivityParser.java."""

    def __init__(self, header: bytes, data: bytes, pos: int, limit: int) -> None:
        self.header = header
        self.data = data
        self.pos = pos
        self.limit = limit
        self.current_group = -1
        self.current_bits = 0
        self.current_val = 0

    def reset(self) -> None:
        self.current_group = -1
        self.current_bits = 0
        self.current_val = 0

    def _nibble(self) -> int:
        hb = self.current_group // 2
        if hb >= len(self.header):
            return 0
        if self.current_group % 2 == 0:
            return (self.header[hb] & 0xF0) >> 4
        return self.header[hb] & 0x0F

    def next_group(self, n_bits: int) -> bool:
        self.current_group += 1
        nib = self._nibble()
        if (nib & 8) == 0:
            return False
        n_bytes = n_bits // 8
        if self.pos + n_bytes > self.limit:
            self.pos = self.limit
            return False
        if n_bits == 8:
            self.current_val = self.data[self.pos]
        elif n_bits == 16:
            self.current_val = struct.unpack_from("<H", self.data, self.pos)[0]
        elif n_bits == 32:
            self.current_val = struct.unpack_from("<I", self.data, self.pos)[0]
        self.pos += n_bytes
        self.current_bits = n_bits
        return True

    def is_valid(self, idx: int) -> bool:
        return (self._nibble() & (1 << (2 - idx))) != 0

    def get(self, idx: int, n_bits: int) -> int:
        shift = self.current_bits - idx - n_bits
        return (self.current_val >> shift) & ((1 << n_bits) - 1)


def parse_daily_details(
    file_id: ActivityFileId,
    data: bytes,
    *,
    device_id: str,
    tz: ZoneInfo,
    source: str = "nas_ble",
) -> list[ActivityMinuteRow]:
    """Port of DailyDetailsParser.java (versions 1..4)."""
    version = file_id.version
    header_size = {1: 4, 2: 4, 3: 5, 4: 6}.get(version, 0)
    if header_size == 0 or len(data) < 8 + header_size + 4:
        return []
    end_limit = len(data) - 4
    header = data[8 : 8 + header_size]
    reader = _ComplexActivityReader(header, data, 8 + header_size, end_limit)

    rows: list[ActivityMinuteRow] = []
    cur_sec = file_id.ts_sec
    while reader.pos < end_limit:
        reader.reset()
        steps = None
        active_cal = None
        dist_cm = None
        hr = None
        energy = None
        spo2 = None
        stress = None
        raw_kind = None
        raw_intensity = None
        is_worn = None
        extra_entry = 0

        if reader.next_group(16):
            if reader.is_valid(1):
                extra_entry = reader.get(1, 1)
            if reader.is_valid(2):
                steps = reader.get(2, 14)

        if reader.next_group(8):
            if reader.is_valid(1):
                active_cal = reader.get(2, 6)

        if reader.next_group(8):
            # Band 11 v4 hardware activity/sleep state enum in top 3 bits:
            # 7=sleep/still/off-wrist, 1=awake sedentary, 2/3=active/walking, 0=transition
            raw_kind = (reader.current_val >> 5) & 0x07

        if reader.next_group(16):
            if reader.is_valid(0):
                dist_cm = reader.get(0, 16) * 100

        if reader.next_group(8):
            if reader.is_valid(0):
                v = reader.get(0, 8)
                hr = v if 20 <= v <= 240 else None

        if reader.next_group(8):
            if reader.is_valid(0):
                energy = reader.get(0, 8)

        g6_present = False
        g6_low10 = 0
        if reader.next_group(16):
            # Band 11 v4 group 6: upper 6 bits = wrist micro-motion intensity (0..63),
            # lower 10 bits = hardware baseline (typically 228, but firmware may zero it after BT
            # host switchover while still worn; reconciled with active PPG/steps below).
            g6 = reader.current_val
            raw_intensity = (g6 >> 10) & 0x3F
            g6_present = True
            g6_low10 = g6 & 0x3FF

        if version >= 3:
            if reader.next_group(8):
                if reader.is_valid(0):
                    v = reader.get(0, 8)
                    spo2 = v if 50 <= v <= 100 else None
            if reader.next_group(8):
                if reader.is_valid(0):
                    v = reader.get(0, 8)
                    stress = v if 0 < v < 255 else None

        if g6_present:
            has_live_biometric = (
                (hr is not None and 25 <= hr <= 230)
                or (spo2 is not None and 50 <= spo2 <= 100)
                or (stress is not None and 1 <= stress < 100)
                or (steps is not None and steps > 0)
            )
            is_worn = 1 if (g6_low10 > 0 or has_live_biometric) else 0

        if extra_entry == 1 and reader.pos < end_limit:
            reader.pos += 1

        if version >= 4:
            reader.next_group(16)
            reader.next_group(16)

        ts_ms = cur_sec * 1000
        rows.append(
            ActivityMinuteRow(
                device_id=device_id,
                ts_ms=ts_ms,
                local_date=_local_date_str(ts_ms, tz),
                steps=steps,
                heart_rate=hr,
                spo2=spo2,
                stress=stress,
                distance_cm=dist_cm,
                active_calories=active_cal,
                energy=energy,
                raw_intensity=raw_intensity,
                raw_kind=raw_kind,
                is_worn=is_worn,
                source=source,
            )
        )
        cur_sec += 60
    return rows


def parse_activity_file(
    file_id: ActivityFileId,
    data: bytes,
    *,
    device_id: str,
    tz: ZoneInfo,
    source: str = "nas_ble",
    gpx_dir: Path | None = None,
    raw_dir: Path | None = None,
    workout_steps_by_sec: dict[int, int] | None = None,
    workout_cadence_by_sec: dict[int, int] | None = None,
    workout_hr_by_sec: dict[int, int] | None = None,
    workout_stride_by_sec: dict[int, int] | None = None,
    workout_exercise_type: str | None = None,
) -> ParsedActivityFile:
    out = ParsedActivityFile(file_id=file_id, parser_name="unhandled", raw_len=len(data))
    if file_id.file_type != TYPE_ACTIVITY:
        if file_id.file_type == TYPE_SPORTS:
            if file_id.detail_type == DETAIL_SUMMARY:
                out.parser_name = "WorkoutSummaryParser"
                w_row = parse_workout_summary(file_id, data, device_id=device_id, source=source)
                if w_row is not None:
                    out.sport_workouts.append(w_row)
            elif file_id.detail_type == DETAIL_GPS_TRACK:
                out.parser_name = "WorkoutGpsParser"
                g_row, _pts, g_samples, _stats = parse_workout_gps_with_samples(
                    file_id,
                    data,
                    device_id=device_id,
                    gpx_dir=gpx_dir,
                    source=source,
                    steps_by_sec=workout_steps_by_sec,
                    cadence_spm_by_sec=workout_cadence_by_sec,
                    hr_by_sec=workout_hr_by_sec,
                    stride_cm_by_sec=workout_stride_by_sec,
                    exercise_type_override=workout_exercise_type,
                    raw_dir=raw_dir,
                )
                if g_row is not None:
                    out.sport_workouts.append(g_row)
                out.sport_workout_samples.extend(g_samples)
            else:
                if int(file_id.subtype) == SUBTYPE_ESPORTS_FOCUS:
                    f_samples = parse_esports_focus_details_v1(
                        file_id, data, device_id=device_id, source=source
                    )
                    if f_samples:
                        out.parser_name = "EsportsFocusDetailsV1Parser"
                        out.sport_workout_samples.extend(f_samples)
                    else:
                        out.parser_name = "WorkoutDetailsArchived"
                else:
                    details = parse_workout_details_v9(file_id, data)
                    if details is not None:
                        out.parser_name = "WorkoutDetailsV9Parser"
                        out.workout_details = details
                        out.sport_workout_samples.extend(
                            workout_details_to_sample_rows(details, device_id=device_id, source=source)
                        )
                    else:
                        out.parser_name = "WorkoutDetailsArchived"
            return out
        out.parser_name = "sports_archived"
        return out

    if file_id.subtype == SUBTYPE_ACTIVITY_SLEEP:
        out.parser_name = "SleepDetailsParser"
        out.sleep_sessions, out.sleep_stages, out.hrv_samples = parse_sleep_details_with_hrv(
            file_id, data, device_id=device_id, tz=tz, source=source
        )
    elif file_id.subtype == SUBTYPE_ACTIVITY_SLEEP_STAGES and file_id.detail_type == DETAIL_DETAILS:
        out.parser_name = "SleepStagesParser"
        out.sleep_sessions, out.sleep_stages = parse_sleep_stages(
            file_id, data, device_id=device_id, tz=tz, source=source
        )
    elif file_id.subtype == SUBTYPE_ACTIVITY_MANUAL_SAMPLES:
        out.parser_name = "ManualSamplesParser"
        out.manual_samples = parse_manual_samples(
            file_id, data, device_id=device_id, source=source
        )
        out.mindfulness_sessions = extract_breathing_sessions_from_manual_samples(
            out.manual_samples, device_id=device_id, source="band_breathing"
        )
    elif file_id.subtype == SUBTYPE_ACTIVITY_HR_ALERT:
        # Mi Band 11 High/Low HR Alert (`00_09_00_v2`): header <IIBBH (start, end, kind, threshold, cnt)
        # followed by `cnt` 5-byte <IB (ts_sec, hr_bpm) samples. Archived losslessly in raw_bin/.
        out.parser_name = "HrAlertArchived"
    elif file_id.subtype == SUBTYPE_ACTIVITY_DAILY and file_id.detail_type == DETAIL_SUMMARY:
        out.parser_name = "DailySummaryParser"
        row = parse_daily_summary(file_id, data, device_id=device_id, tz=tz, source=source)
        if row is not None:
            out.daily_summaries.append(row)
    elif file_id.subtype == SUBTYPE_ACTIVITY_DAILY and file_id.detail_type == DETAIL_DETAILS:
        out.parser_name = "DailyDetailsParser"
        out.activity_minutes = parse_daily_details(
            file_id, data, device_id=device_id, tz=tz, source=source
        )
    return out


def commit_parsed_files(
    store: HealthRawStore,
    parsed_files: list[ParsedActivityFile],
    *,
    source: str = "nas_ble",
) -> dict[str, Any]:
    sleep_rows: list[SleepSessionRow] = []
    stage_rows: list[SleepStageRow] = []
    summary_rows: list[DailySummaryRow] = []
    minute_rows: list[ActivityMinuteRow] = []
    hrv_rows: list[HrvSampleRow] = []
    manual_rows: list[ManualSampleRow] = []
    mindfulness_rows: list[MindfulnessSessionRow] = []
    sport_rows: list[SportWorkoutRow] = []
    sport_sample_rows: list[SportWorkoutSampleRow] = []
    affected: set[str] = set()

    for pf in parsed_files:
        sleep_rows.extend(pf.sleep_sessions)
        stage_rows.extend(pf.sleep_stages)
        summary_rows.extend(pf.daily_summaries)
        minute_rows.extend(pf.activity_minutes)
        hrv_rows.extend(pf.hrv_samples)
        manual_rows.extend(pf.manual_samples)
        mindfulness_rows.extend(pf.mindfulness_sessions)
        sport_rows.extend(pf.sport_workouts)
        sport_sample_rows.extend(pf.sport_workout_samples)

    for s in sleep_rows:
        affected.add(s.wake_date)
    for d in summary_rows:
        affected.add(d.day_date)
    for m in minute_rows:
        affected.add(m.local_date)
    for h in hrv_rows:
        affected.add(h.local_date)

    c_sleep = store.upsert_sleep_sessions(sleep_rows)
    c_stage = store.upsert_sleep_stages(stage_rows)
    c_sum = store.upsert_daily_summaries(summary_rows)
    c_min = store.upsert_activity_minutes(minute_rows)
    c_hrv = store.upsert_hrv_samples(hrv_rows)
    c_man = store.upsert_manual_samples(manual_rows)
    c_mind = store.upsert_mindfulness_sessions(mindfulness_rows)
    # Always commit Summary rows (has_gps=0) before denoised GPS rows (has_gps=1) so denoised
    # max speed cleanly supersedes raw cold-start multipath spikes regardless of upload order.
    sport_rows_ordered = sorted(sport_rows, key=lambda r: (1 if r.has_gps else 0, int(r.start_ts_ms)))
    c_sport = store.upsert_sport_workouts(sport_rows_ordered)
    # Persist 1 Hz band details before GPS samples so timestamp-aligned rows fuse cleanly
    sport_samples_ordered = sorted(
        sport_sample_rows,
        key=lambda r: (1 if r.lat is not None else 0, int(r.workout_start_ms), int(r.ts_sec)),
    )
    c_wsamp = store.upsert_sport_workout_samples(sport_samples_ordered)

    counts = {
        "files": len(parsed_files),
        "sleep_sessions": c_sleep,
        "sleep_stages": c_stage,
        "daily_summaries": c_sum,
        "activity_minutes": c_min,
        "hrv_samples": c_hrv,
        "manual_samples": c_man,
        "mindfulness_sessions": c_mind,
        "sport_workouts": c_sport,
        "sport_workout_samples": c_wsamp,
        "affected_dates": sorted(affected),
    }
    store.record_ingest_run(
        source=source,
        origin_ref=f"spp-sync:{len(parsed_files)}files",
        file_sha256=None,
        counts=counts,
        status="ok",
    )
    return counts


def save_raw_activity_bin(raw_dir: Path, fid: ActivityFileId, data: bytes) -> Path:
    """Losslessly archive a MiWear `.bin` file without letting empty tombstones overwrite real data.

    - Empty 12-byte files (`7B file_id + 1B pad + 4B CRC`, 0B payload) never clobber an existing
      non-empty file with the same `fid.filename`.
    - Incremental same-day `00_06_00_v2` (`MANUAL_SAMPLES`) batches emitted after a prior ACK are
      preserved alongside the original file as `<stem>_inc_<sha8>.bin` so `reparse_raw_bin_dir`
      retains every batch losslessly.
    - Fixed-size `DailySummary` (`dt=1`) never lets a post-midnight all-zero header rollover file
      (e.g. 69-byte zeroed v5 summary) or a lower-step partial snapshot overwrite a valid higher-step
      archive; growing `DailyDetails` (`dt=0`) overwrites only when `len(data) >= existing_size`.
    """
    raw_dir = Path(raw_dir)
    raw_dir.mkdir(parents=True, exist_ok=True)
    target = raw_dir / fid.filename
    if not target.exists():
        target.write_bytes(data)
        return target

    existing = target.read_bytes()
    if existing == data:
        return target
    if len(data) <= 12 and len(existing) > 12:
        return target

    if fid.file_type == TYPE_ACTIVITY and fid.subtype == SUBTYPE_ACTIVITY_MANUAL_SAMPLES and len(existing) > 12:
        digest = hashlib.sha256(data).hexdigest()[:8]
        inc_path = raw_dir / f"{target.stem}_inc_{digest}.bin"
        if not inc_path.exists():
            inc_path.write_bytes(data)
        return inc_path

    if fid.file_type == TYPE_ACTIVITY and fid.subtype == SUBTYPE_ACTIVITY_DAILY and fid.detail_type == DETAIL_SUMMARY:
        hdr_size = {2: 2, 3: 3, 4: 3, 5: 4}.get(fid.version, 0)
        new_has_hdr = hdr_size > 0 and len(data) >= 8 + hdr_size + 4 and any(data[8 : 8 + hdr_size])
        old_has_hdr = hdr_size > 0 and len(existing) >= 8 + hdr_size + 4 and any(existing[8 : 8 + hdr_size])
        if old_has_hdr and not new_has_hdr:
            return target
        if old_has_hdr and new_has_hdr:
            try:
                old_row = parse_daily_summary(fid, existing, device_id="_chk", tz=timezone.utc, source="chk")
                new_row = parse_daily_summary(fid, data, device_id="_chk", tz=timezone.utc, source="chk")
            except (ValueError, struct.error, IndexError, TypeError, OverflowError):
                # Fail closed: preserve existing valid archive if incoming bytes cannot be parsed safely
                return target
            if old_row is not None:
                if new_row is None:
                    return target
                if old_row.steps is not None and (new_row.steps is None or new_row.steps < old_row.steps):
                    return target

    if fid.file_type == TYPE_ACTIVITY and fid.subtype == SUBTYPE_ACTIVITY_DAILY and fid.detail_type == DETAIL_DETAILS:
        if len(data) < len(existing):
            return target

    target.write_bytes(data)
    return target


def reparse_raw_bin_dir(
    store: HealthRawStore,
    raw_dir: Path,
    *,
    device_id: str,
    tz: ZoneInfo,
    subtypes: set[int] | None = None,
    source: str = "raw_bin_reparse",
    gpx_dir: Path | None = None,
) -> dict[str, Any]:
    """Re-parse archived `.bin` files in `raw_dir` (e.g. to backfill Sleep HRV v6, manual samples & sports)."""
    parsed: list[ParsedActivityFile] = []
    if not Path(raw_dir).is_dir():
        return {"files": 0, "hrv_samples": 0, "manual_samples": 0, "sport_workouts": 0}
    for p in sorted(Path(raw_dir).glob("*.bin")):
        try:
            data = p.read_bytes()
            if len(data) < 12:
                continue
            fid = ActivityFileId.from_bytes(data[:7])
            if not fid.is_valid:
                continue
            if subtypes is not None and fid.subtype not in subtypes:
                continue
            parsed.append(
                parse_activity_file(
                    fid,
                    data,
                    device_id=device_id,
                    tz=tz,
                    source=source,
                    gpx_dir=gpx_dir,
                    raw_dir=Path(raw_dir),
                )
            )
        except (OSError, ValueError, struct.error, IndexError, KeyError, TypeError, zlib.error) as exc:
            logger.warning("Skip reparse %s: %s", p.name, exc)
    if not parsed:
        return {"files": 0, "hrv_samples": 0, "manual_samples": 0}
    return commit_parsed_files(store, parsed, source=source)
