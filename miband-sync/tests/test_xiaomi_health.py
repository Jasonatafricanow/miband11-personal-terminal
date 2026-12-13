"""Unit tests for Xiaomi MiWear activity file assembler and binary parsers."""

from __future__ import annotations

import struct
import zlib
from zoneinfo import ZoneInfo

from miband_sync.xiaomi_health import (
    DETAIL_SUMMARY,
    SUBTYPE_ACTIVITY_DAILY,
    SUBTYPE_ACTIVITY_SLEEP,
    TYPE_ACTIVITY,
    ActivityChunkAssembler,
    ActivityFileId,
    parse_daily_summary,
    parse_sleep_details,
)

TZ = ZoneInfo("Asia/Shanghai")


def _wrap_crc(body: bytes) -> bytes:
    crc = zlib.crc32(body) & 0xFFFFFFFF
    return body + struct.pack("<I", crc)


def test_activity_file_id_decode():
    # Real file ID observed from Mi Band 11: 2026-12-12T16:00:00Z ACTIVITY/DAILY/SUMMARY v5
    raw = bytes.fromhex("806f1d6b200501")
    fid = ActivityFileId.from_bytes(raw)
    assert fid.is_valid
    assert fid.tz_qtr == 32  # UTC+8
    assert fid.version == 5
    assert fid.file_type == TYPE_ACTIVITY
    assert fid.subtype == SUBTYPE_ACTIVITY_DAILY
    assert fid.detail_type == DETAIL_SUMMARY


def test_chunk_assembler_multi_chunk_and_crc():
    fid_bytes = bytes.fromhex("806f1d6b200501")
    payload = _wrap_crc(fid_bytes + b"\x00" + b"\x01\x02\x03\x04\x05")
    asm = ActivityChunkAssembler()
    c1 = struct.pack("<HH", 2, 1) + payload[:10]
    c2 = struct.pack("<HH", 2, 2) + payload[10:]
    assert asm.add_chunk(c1) is None
    res = asm.add_chunk(c2)
    assert res is not None
    rx_fid, rx_data = res
    assert rx_fid.raw == fid_bytes
    assert rx_data == payload


def test_parse_sleep_details_v4_with_summary_and_nap_fallback():
    # Build a synthetic v4 SleepDetails file with bed_time & wakeup_time (e.g. 75-min afternoon nap)
    bed = 1797062400  # 2026-12-12 16:00:00+08
    wake = bed + 75 * 60
    flags = (TYPE_ACTIVITY << 7) | (SUBTYPE_ACTIVITY_SLEEP << 2) | 0
    fid_bytes = struct.pack("<IbBB", bed, 32, 4, flags)
    # header=0x00 (no inline HR/SpO2/snore/quality), is_awake=0, bed, wake
    body = fid_bytes + b"\x00" + bytes([0x00, 0]) + struct.pack("<II", bed, wake)
    data = _wrap_crc(body)
    fid = ActivityFileId.from_bytes(fid_bytes)
    sessions, stages = parse_sleep_details(fid, data, device_id="miband11-eeff", tz=TZ)
    assert len(sessions) == 1
    assert sessions[0].total_min == 75
    assert sessions[0].wake_date == "2026-12-12"
    assert stages == []


def test_parse_daily_summary_v5():
    ts = 1797091200  # 2026-12-13 00:00:00+08
    flags = (TYPE_ACTIVITY << 7) | (SUBTYPE_ACTIVITY_DAILY << 2) | DETAIL_SUMMARY
    fid_bytes = struct.pack("<IbBB", ts, 32, 5, flags)
    # Mark slot 0 (steps), slot 1 (active_cal), slot 3 (hr_resting) valid -> byte0 = 0b11010000 = 0xD0
    header = bytes([0xD0, 0x00, 0x00, 0x00])
    # Build minimal 32-slot buffer
    slots = bytearray()
    slots += struct.pack("<I", 4321)  # 0 steps
    slots += struct.pack("<H", 210)   # 1 active_calories
    slots += b"\x00"                  # 2 res
    slots += bytes([62])              # 3 hr_resting
    slots += bytes(60)                # remaining slots zeroed
    data = _wrap_crc(fid_bytes + b"\x00" + header + bytes(slots))
    fid = ActivityFileId.from_bytes(fid_bytes)
    row = parse_daily_summary(fid, data, device_id="miband11-eeff", tz=TZ)
    assert row is not None
    assert row.steps == 4321
    assert row.active_calories == 210
    assert row.hr_resting == 62
    assert row.day_date == "2026-12-13"


def test_parse_sleep_details_v6_miband11():
    # Synthetic Mi Band 11 SleepDetails v6 matching real 20261213T001646_00_08_01_v6.bin layout:
    # 7B fileId + 1B pad + 3B bitmap header + is_awake + bed + wake + sleepQuality
    # + 9B metadata + bed2 + wake2 + 24B v6 extra metadata + inline noise
    # + intermediate len=26 type-16 packet (must be skipped)
    # + final len=13 type-16 summary packet + type-17 stage packet.
    file_ts = 0x6B1DE3EE  # 2026-12-13 08:16:46+08
    bed = 0x6B1DE6CC      # 2026-12-13 08:29:00+08
    wake = 0x6B1E27F4     # 2026-12-13 13:07:00+08
    bed2 = 0x6B1DE5A0     # 2026-12-13 08:24:00+08
    flags = (TYPE_ACTIVITY << 7) | (SUBTYPE_ACTIVITY_SLEEP << 2) | DETAIL_SUMMARY
    fid_bytes = struct.pack("<IbBB", file_ts, 32, 6, flags)

    def _pkt(ts: int, pkt_type: int, payload: bytes) -> bytes:
        return (
            b"\xfb\xfa\xfc\xff"
            + bytes([0x04])
            + struct.pack("<q", ts)
            + bytes([0x00, pkt_type, (len(payload) >> 8) & 0xFF, len(payload) & 0xFF])
            + payload
        )

    header = bytes([0xDF, 0xFF, 0xF4])
    body = bytearray()
    body += fid_bytes + b"\x00" + header
    body += bytes([0])  # is_awake
    body += struct.pack("<II", bed, wake)
    body += bytes([0])  # sleepQuality
    body += bytes(9)    # 9B metadata
    body += struct.pack("<II", bed2, wake)
    body += bytes(24)   # v6 extra metadata
    body += bytes(32)   # inline HR/SpO2 filler
    # Intermediate multi-chunk type-16 packet (len=26) should be ignored
    body += _pkt(bed + 1800, 16, bytes(26))
    # Earlier smaller type-16 summary packet (len=13) should be superseded by final one
    earlier_summary = bytes([0x17]) + struct.pack(">HHHHH", 90, 10, 60, 15, 15) + b"\x16\x00"
    body += _pkt(bed + 3600, 16, earlier_summary)
    # Final type-16 summary packet (len=13): total=202, awake=76, light=137, rem=36, deep=29
    final_summary = bytes([0x17]) + struct.pack(">HHHHH", 202, 76, 137, 36, 29) + b"\x16\x00"
    body += _pkt(wake, 16, final_summary)
    # Type-17 stage packet (raw codes: 1=LIGHT, 2=DEEP, 3=REM, 0=AWAKE)
    stage_payload = struct.pack(
        ">HHHH",
        (1 << 12) | 137,
        (2 << 12) | 29,
        (3 << 12) | 36,
        (0 << 12) | 76,
    )
    body += _pkt(bed, 17, stage_payload)

    data = _wrap_crc(bytes(body))
    fid = ActivityFileId.from_bytes(fid_bytes)
    sessions, stages = parse_sleep_details(fid, data, device_id="miband11-eeff", tz=TZ)
    assert len(sessions) == 1
    s = sessions[0]
    assert s.wake_date == "2026-12-13"
    assert s.start_ts_ms == bed * 1000
    assert s.wakeup_ts_ms == wake * 1000
    assert s.into_bed_ts_ms == bed2 * 1000
    assert s.total_min == 202
    assert s.awake_min == 76
    assert s.light_min == 137
    assert s.rem_min == 36
    assert s.deep_min == 29
    assert len(stages) == 4
    assert [st.stage_name for st in stages] == ["LIGHT", "DEEP", "REM", "AWAKE"]


def test_sleep_details_v6_ignores_false_magic_corrupt_summary_and_is_idempotent(tmp_path):
    from miband_sync.aggregator import aggregate_day
    from miband_sync.raw_store import HealthRawStore
    from miband_sync.xiaomi_health import commit_parsed_files, parse_activity_file

    file_ts = 0x6B1DE3EE
    bed = 0x6B1DE6CC
    wake = 0x6B1E27F4
    bed2 = 0x6B1DE5A0
    flags = (TYPE_ACTIVITY << 7) | (SUBTYPE_ACTIVITY_SLEEP << 2) | DETAIL_SUMMARY
    fid_bytes = struct.pack("<IbBB", file_ts, 32, 6, flags)

    def _pkt(ts: int, pkt_type: int, payload: bytes) -> bytes:
        return (
            b"\xfb\xfa\xfc\xff"
            + bytes([0x04])
            + struct.pack("<q", ts)
            + bytes([0x00, pkt_type, (len(payload) >> 8) & 0xFF, len(payload) & 0xFF])
            + payload
        )

    body = bytearray()
    body += fid_bytes + b"\x00" + bytes([0xDF, 0xFF, 0xF4]) + bytes([0])
    body += struct.pack("<II", bed, wake) + bytes([0]) + bytes(9) + struct.pack("<II", bed2, wake) + bytes(24)
    # Inject false magic inside inline HR/SpO2 noise (bad hdr_len=0xFF, bogus timestamp)
    body += b"\x01\x02\xfb\xfa\xfc\xff\xff" + bytes(20)
    # Valid summary packet
    valid_summary = bytes([0x17]) + struct.pack(">HHHHH", 240, 20, 140, 50, 50) + b"\x16\x00"
    body += _pkt(wake, 16, valid_summary)
    # Corrupt summary packet whose stages exceed total_min by >30 -> must be rejected
    corrupt_summary = bytes([0x17]) + struct.pack(">HHHHH", 100, 0, 200, 200, 200) + b"\x16\x00"
    body += _pkt(wake + 60, 16, corrupt_summary)
    # Zero-stage larger summary packet & bogus wake_dur=60000 packet -> must NOT overwrite valid staged summary
    zero_stage_summary = bytes([0x17]) + struct.pack(">HHHHH", 300, 10, 0, 0, 0) + b"\x16\x00"
    body += _pkt(wake + 120, 16, zero_stage_summary)
    bogus_wake_summary = bytes([0x17]) + struct.pack(">HHHHH", 260, 60000, 150, 60, 50) + b"\x16\x00"
    body += _pkt(wake + 180, 16, bogus_wake_summary)

    data = _wrap_crc(bytes(body))
    fid = ActivityFileId.from_bytes(fid_bytes)
    pf1 = parse_activity_file(fid, data, device_id="miband11-eeff", tz=TZ, source="nas_ble")
    assert len(pf1.sleep_sessions) == 1
    assert pf1.sleep_sessions[0].total_min == 240
    assert pf1.sleep_sessions[0].deep_min == 50

    store = HealthRawStore(tmp_path / "health_raw.db")
    commit_parsed_files(store, [pf1], source="nas_ble")
    rec1 = aggregate_day(store, "2026-12-13", device_id="miband11-eeff", tz=TZ)
    # Re-parse and re-commit the exact same raw binary: must be 100% idempotent
    pf2 = parse_activity_file(fid, data, device_id="miband11-eeff", tz=TZ, source="nas_ble")
    commit_parsed_files(store, [pf2], source="nas_ble")
    rec2 = aggregate_day(store, "2026-12-13", device_id="miband11-eeff", tz=TZ)
    assert rec1.to_dict() == rec2.to_dict()
    assert store.stats()["counts"]["sleep_sessions"] == 1


