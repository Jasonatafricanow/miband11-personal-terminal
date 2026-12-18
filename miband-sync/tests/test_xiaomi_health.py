"""Unit tests for Xiaomi MiWear activity file assembler and binary parsers."""

from __future__ import annotations

import struct
import zlib
from zoneinfo import ZoneInfo

from miband_sync.xiaomi_health import (
    DETAIL_DETAILS,
    DETAIL_SUMMARY,
    MANUAL_SAMPLE_TYPE_HR,
    MANUAL_SAMPLE_TYPE_SPO2,
    MANUAL_SAMPLE_TYPE_STRESS,
    SUBTYPE_ACTIVITY_DAILY,
    SUBTYPE_ACTIVITY_HR_ALERT,
    SUBTYPE_ACTIVITY_MANUAL_SAMPLES,
    SUBTYPE_ACTIVITY_SLEEP,
    TYPE_ACTIVITY,
    ActivityChunkAssembler,
    ActivityFileId,
    parse_activity_file,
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
    sessions, stages = parse_sleep_details(fid, data, device_id="miband11-demo", tz=TZ)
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
    row = parse_daily_summary(fid, data, device_id="miband11-demo", tz=TZ)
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
    sessions, stages = parse_sleep_details(fid, data, device_id="miband11-demo", tz=TZ)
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
    pf1 = parse_activity_file(fid, data, device_id="miband11-demo", tz=TZ, source="nas_ble")
    assert len(pf1.sleep_sessions) == 1
    assert pf1.sleep_sessions[0].total_min == 240
    assert pf1.sleep_sessions[0].deep_min == 50

    store = HealthRawStore(tmp_path / "health_raw.db")
    commit_parsed_files(store, [pf1], source="nas_ble")
    rec1 = aggregate_day(store, "2026-12-13", device_id="miband11-demo", tz=TZ)
    # Re-parse and re-commit the exact same raw binary: must be 100% idempotent
    pf2 = parse_activity_file(fid, data, device_id="miband11-demo", tz=TZ, source="nas_ble")
    commit_parsed_files(store, [pf2], source="nas_ble")
    rec2 = aggregate_day(store, "2026-12-13", device_id="miband11-demo", tz=TZ)
    assert rec1.to_dict() == rec2.to_dict()
    assert store.stats()["counts"]["sleep_sessions"] == 1


def _build_manual_bin(file_ts: int, entries: list[tuple[int, int, int]]) -> tuple[ActivityFileId, bytes]:
    flags = (TYPE_ACTIVITY << 7) | (SUBTYPE_ACTIVITY_MANUAL_SAMPLES << 2) | DETAIL_DETAILS
    fid_bytes = struct.pack("<IbBB", file_ts, 32, 2, flags)
    body = bytearray(fid_bytes + b"\x00")
    for ts_sec, stype, val in entries:
        body += struct.pack("<IBB", ts_sec, stype, val)
    return ActivityFileId.from_bytes(fid_bytes), _wrap_crc(bytes(body))


def test_manual_samples_extracts_native_breathing_and_ignores_spot_check(tmp_path):
    from miband_sync.raw_store import HealthRawStore
    from miband_sync.xiaomi_health import commit_parsed_files

    base_ts = 1797391270  # 2026-12-16 11:21:10+08:00
    entries: list[tuple[int, int, int]] = [
        # Earlier manual SpO2, 4s manual HR spot-check, and manual stress (must NOT trigger breathing)
        (base_ts - 7200, MANUAL_SAMPLE_TYPE_SPO2, 96),
        (base_ts - 3600, MANUAL_SAMPLE_TYPE_HR, 75),
        (base_ts - 3597, MANUAL_SAMPLE_TYPE_HR, 74),
        (base_ts - 3596, MANUAL_SAMPLE_TYPE_HR, 72),
        (base_ts - 3500, MANUAL_SAMPLE_TYPE_STRESS, 26),
    ]
    # Native 156s breathing session: 79 samples every 2s dropping from 106 -> 76 bpm
    for i in range(79):
        hr = 106 if i == 0 else (76 if i == 78 else max(66, 106 - i // 2))
        entries.append((base_ts + i * 2, MANUAL_SAMPLE_TYPE_HR, hr))

    fid, data = _build_manual_bin(1797350400, entries)
    pf = parse_activity_file(fid, data, device_id="miband11-demo", tz=TZ, source="nas_ble")
    assert pf.parser_name == "ManualSamplesParser"
    assert len(pf.manual_samples) == len(entries)
    assert len(pf.mindfulness_sessions) == 1
    ms = pf.mindfulness_sessions[0]
    assert ms.session_type == "breathing"
    assert ms.source == "band_breathing"
    assert ms.start_ts_ms == base_ts * 1000
    assert ms.end_ts_ms == (base_ts + 78 * 2) * 1000
    assert ms.duration_sec == 156
    assert ms.hr_before == 106
    assert ms.hr_after == 76

    store = HealthRawStore(tmp_path / "health_raw.db")
    counts = commit_parsed_files(store, [pf], source="nas_ble")
    assert counts["mindfulness_sessions"] == 1
    rows = store.list_mindfulness_sessions("miband11-demo")
    assert len(rows) == 1
    assert rows[0]["hr_before"] == 106 and rows[0]["hr_after"] == 76


def test_manual_samples_splits_multiple_breathing_sessions():
    t1 = 1797391270
    t2 = t1 + 600  # 10 min later
    entries: list[tuple[int, int, int]] = []
    # Session 1: 60s (31 samples every 2s)
    for i in range(31):
        entries.append((t1 + i * 2, MANUAL_SAMPLE_TYPE_HR, 90 - (i % 10)))
    # Session 2: 90s (46 samples every 2s)
    for i in range(46):
        entries.append((t2 + i * 2, MANUAL_SAMPLE_TYPE_HR, 82 - (i % 8)))

    fid, data = _build_manual_bin(1797350400, entries)
    pf = parse_activity_file(fid, data, device_id="miband11-demo", tz=TZ, source="mobile_spp")
    assert len(pf.mindfulness_sessions) == 2
    assert pf.mindfulness_sessions[0].duration_sec == 60
    assert pf.mindfulness_sessions[1].duration_sec == 90


def test_empty_12byte_activity_file_and_hr_alert_subtype():
    # Empty 12-byte file (7B fileId + 1B pad + 0B payload + 4B CRC) must assemble cleanly
    fid_manual = struct.pack(
        "<IbBB",
        1797264000,
        32,
        2,
        (TYPE_ACTIVITY << 7) | (SUBTYPE_ACTIVITY_MANUAL_SAMPLES << 2) | DETAIL_DETAILS,
    )
    empty_bin = _wrap_crc(fid_manual + b"\x00")
    assert len(empty_bin) == 12
    asm = ActivityChunkAssembler()
    res = asm.add_chunk(struct.pack("<HH", 1, 1) + empty_bin)
    assert res is not None
    rx_fid, rx_data = res
    assert rx_data == empty_bin
    pf_empty = parse_activity_file(rx_fid, rx_data, device_id="miband11-demo", tz=TZ)
    assert pf_empty.manual_samples == []
    assert pf_empty.mindfulness_sessions == []

    # High/Low HR Alert subtype 0x09 (`00_09_00_v2`)
    fid_alert = struct.pack(
        "<IbBB",
        1797350401,
        32,
        2,
        (TYPE_ACTIVITY << 7) | (SUBTYPE_ACTIVITY_HR_ALERT << 2) | DETAIL_DETAILS,
    )
    alert_bin = _wrap_crc(fid_alert + b"\x00" + struct.pack("<IIBBH", 1797374416, 1797375021, 1, 120, 0))
    fid_a = ActivityFileId.from_bytes(fid_alert)
    assert "ACTIVITY/HR_ALERT/DETAILS" in fid_a.label
    pf_alert = parse_activity_file(fid_a, alert_bin, device_id="miband11-demo", tz=TZ)
    assert pf_alert.parser_name == "HrAlertArchived"
    assert pf_alert.mindfulness_sessions == []


def test_save_raw_activity_bin_protects_against_empty_tombstone_and_preserves_incremental(tmp_path):
    from miband_sync.xiaomi_health import save_raw_activity_bin

    fid, full_bin = _build_manual_bin(1797350400, [(1797391270, MANUAL_SAMPLE_TYPE_HR, 88)])
    _, empty_bin = _build_manual_bin(1797350400, [])
    _, second_bin = _build_manual_bin(1797350400, [(1797400000, MANUAL_SAMPLE_TYPE_HR, 72)])
    assert len(empty_bin) == 12

    p1 = save_raw_activity_bin(tmp_path, fid, full_bin)
    assert p1.read_bytes() == full_bin
    # Empty 12B tombstone MUST NOT overwrite the non-empty archived file
    save_raw_activity_bin(tmp_path, fid, empty_bin)
    assert (tmp_path / fid.filename).read_bytes() == full_bin
    # A second non-empty manual batch on the same day is preserved alongside as *_inc_*.bin
    p2 = save_raw_activity_bin(tmp_path, fid, second_bin)
    assert p2 != p1 and "_inc_" in p2.name
    assert p2.read_bytes() == second_bin
    assert (tmp_path / fid.filename).read_bytes() == full_bin


def test_upsert_sleep_sessions_upgrades_partial_stages_and_preserves_multi_sample_hrv(tmp_path):
    from miband_sync.config import Config
    from miband_sync.mobile_bridge import export_health_connect_delta
    from miband_sync.raw_store import HealthRawStore, HrvSampleRow, SleepSessionRow

    store = HealthRawStore(tmp_path / "health_raw.db")
    st_ms = 1797121740000
    wk_mid = 1797138420000
    wk_fin = 1797143340000

    # 1. Mid-sleep sync arrives first with partial stage counts
    store.upsert_sleep_sessions([
        SleepSessionRow(
            device_id="miband11-demo",
            start_ts_ms=st_ms,
            wakeup_ts_ms=wk_mid,
            into_bed_ts_ms=st_ms,
            wake_date="2026-12-13",
            is_awake=0,
            total_min=202,
            deep_min=29,
            light_min=137,
            rem_min=36,
            awake_min=76,
            source="nas_ble",
            hrv_avg=59,
            hrv_min=34,
            hrv_max=94,
        )
    ])
    # 2. Final post-wakeup sync arrives with complete stage counts -> MUST upgrade (not stay frozen!)
    store.upsert_sleep_sessions([
        SleepSessionRow(
            device_id="miband11-demo",
            start_ts_ms=st_ms,
            wakeup_ts_ms=wk_fin,
            into_bed_ts_ms=st_ms,
            wake_date="2026-12-13",
            is_awake=1,
            total_min=283,
            deep_min=48,
            light_min=197,
            rem_min=38,
            awake_min=77,
            source="raw_bin_reparse",
            hrv_avg=55,
            hrv_min=55,
            hrv_max=55,
        )
    ])
    # 3. Unstaged 0/0/0/0 packet MUST NOT overwrite complete staged breakdown
    store.upsert_sleep_sessions([
        SleepSessionRow(
            device_id="miband11-demo",
            start_ts_ms=st_ms,
            wakeup_ts_ms=wk_fin,
            into_bed_ts_ms=st_ms,
            wake_date="2026-12-13",
            is_awake=1,
            total_min=283,
            deep_min=0,
            light_min=0,
            rem_min=0,
            awake_min=0,
            source="mobile_spp",
        )
    ])
    eps = store.list_merged_sleep_episodes(device_id="miband11-demo")
    assert len(eps) == 1
    assert eps[0]["deep_min"] == 48
    assert eps[0]["light_min"] == 197
    assert eps[0]["rem_min"] == 38
    assert eps[0]["awake_min"] == 77
    # Multi-sample HRV (34..94) must NOT be collapsed by single-sample snapshot (55..55)
    assert eps[0]["hrv_avg"] == 59
    assert eps[0]["hrv_min"] == 34
    assert eps[0]["hrv_max"] == 94

    # 4. Short sleep with collapsed 1-sample HRV (27..27) gets enriched from persisted hrv_samples on export
    st2 = 1797446880000
    wk2 = 1797456840000
    store.upsert_sleep_sessions([
        SleepSessionRow(
            device_id="miband11-demo",
            start_ts_ms=st2,
            wakeup_ts_ms=wk2,
            into_bed_ts_ms=st2,
            wake_date="2026-12-17",
            is_awake=1,
            total_min=166,
            deep_min=0,
            light_min=0,
            rem_min=0,
            awake_min=0,
            source="mobile_spp",
            hrv_avg=27,
            hrv_min=27,
            hrv_max=27,
        )
    ])
    store.upsert_hrv_samples([
        HrvSampleRow("miband11-demo", st2 + 120_000, "2026-12-17", 45, "mobile_spp"),
        HrvSampleRow("miband11-demo", st2 + 720_000, "2026-12-17", 21, "mobile_spp"),
        HrvSampleRow("miband11-demo", st2 + 1320_000, "2026-12-17", 54, "mobile_spp"),
    ])
    cfg = Config.from_env(base_dir=tmp_path)
    cfg = Config(**{**cfg.__dict__, "device_id": "miband11-demo", "timezone": "Asia/Shanghai"})
    exp = export_health_connect_delta(store, cfg, since_ms=0, sleep_since_ms=0, include_diet=False)
    s2 = [s for s in exp["sleepSessions"] if s["startTsMs"] == st2][0]
    assert s2["hrvAvg"] == 40
    assert s2["hrvMin"] == 21
    assert s2["hrvMax"] == 54


def test_parse_daily_summary_v5_standing_24bit_hourly_bitmask():
    ts = 1797436800  # 2026-12-17 00:00:00+08
    flags = (TYPE_ACTIVITY << 7) | (SUBTYPE_ACTIVITY_DAILY << 2) | DETAIL_SUMMARY
    fid_bytes = struct.pack("<IbBB", ts, 32, 5, flags)
    # Mark slot 0 (steps) and slot 12 (standing) valid: byte0=0x80 (bit0), byte1=0x08 (bit12 -> 12-8=4 -> 0x80>>4=0x08)
    header = bytes([0x80, 0x08, 0x00, 0x00])
    # Slots 0..11 total bytes: 4+2+1+1+1+4+1+4+1+1+1+1 = 22 bytes, then slot 12 (standing) = 3 bytes
    slots = bytearray()
    slots += struct.pack("<I", 2500)  # 0 steps
    slots += bytes(18)                # slots 1..11
    # 0xC4076D (12,846,957 raw) = 11 standing hours set in the 24-hour bitmask
    slots += bytes([0x6D, 0x07, 0xC4])
    slots += bytes(40)
    data = _wrap_crc(fid_bytes + b"\x00" + header + bytes(slots))
    row = parse_daily_summary(ActivityFileId.from_bytes(fid_bytes), data, device_id="miband11-test", tz=TZ)
    assert row is not None
    assert row.steps == 2500
    assert row.standing == 11


def test_save_raw_activity_bin_guards_zero_rollover_and_lower_step_daily_summary(tmp_path):
    from miband_sync.xiaomi_health import save_raw_activity_bin

    ts = 1797436800  # 2026-12-17 00:00:00+08
    flags = (TYPE_ACTIVITY << 7) | (SUBTYPE_ACTIVITY_DAILY << 2) | DETAIL_SUMMARY
    fid_bytes = struct.pack("<IbBB", ts, 32, 5, flags)
    fid = ActivityFileId.from_bytes(fid_bytes)

    def _mk_summary(steps: int, zero_hdr: bool = False) -> bytes:
        hdr = bytes([0x00, 0x00, 0x00, 0x00]) if zero_hdr else bytes([0x80, 0x00, 0x00, 0x00])
        body = bytes(53) if zero_hdr else (struct.pack("<I", steps) + bytes(49))
        return _wrap_crc(fid_bytes + b"\x00" + hdr + body)

    full_bin = _mk_summary(2865)
    lower_bin = _mk_summary(120)
    zero_rollover_bin = _mk_summary(0, zero_hdr=True)
    higher_bin = _mk_summary(3120)
    assert len(zero_rollover_bin) == 69

    # 1. Valid snapshot archived
    save_raw_activity_bin(tmp_path, fid, full_bin)
    assert (tmp_path / fid.filename).read_bytes() == full_bin

    # 2. Post-midnight 69-byte all-zero rollover packet MUST NOT overwrite valid archive
    save_raw_activity_bin(tmp_path, fid, zero_rollover_bin)
    assert (tmp_path / fid.filename).read_bytes() == full_bin

    # 3. Lower-step partial snapshot MUST NOT downgrade valid archive
    save_raw_activity_bin(tmp_path, fid, lower_bin)
    assert (tmp_path / fid.filename).read_bytes() == full_bin

    # 3b. Partial snapshot omitting steps bit (steps=None) MUST NOT clobber valid archive
    hr_only_bin = _wrap_crc(fid_bytes + b"\x00" + bytes([0x10, 0x00, 0x00, 0x00]) + bytes(53))
    save_raw_activity_bin(tmp_path, fid, hr_only_bin)
    assert (tmp_path / fid.filename).read_bytes() == full_bin

    # 4. Higher-step valid snapshot DOES upgrade archive
    save_raw_activity_bin(tmp_path, fid, higher_bin)
    assert (tmp_path / fid.filename).read_bytes() == higher_bin







