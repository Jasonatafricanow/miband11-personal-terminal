from __future__ import annotations

import json
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from pathlib import Path

from miband_sync.config import Config
from miband_sync.mobile_bridge import build_day_activity_timeline
from miband_sync.raw_store import ActivityMinuteRow, HealthRawStore, MindfulnessSessionRow, SleepSessionRow
from miband_sync.sleep_calibrator import detect_calibrated_boundaries


def test_detect_boundaries_sweeps_across_mild_n1_hr_wave_and_respects_screen_off(tmp_path: Path):
    db_path = tmp_path / "health_raw.db"
    store = HealthRawStore(db_path)
    tz = timezone(timedelta(hours=8))
    dev = "miband11-test"

    # Replicate 2026-12-18 night: breathing 01:56-01:59, screen off 01:56, settling 02:00-02:02 (85->80),
    # early N1/N2 sleep 02:03-02:44 (66-74 bpm, brief 73-74 wave at 02:39-02:42), raw sleep 02:45-05:15 (med 68)
    base = datetime(2026, 12, 18, 1, 55, tzinfo=tz)
    t_base = int(base.timestamp() * 1000)

    def _ms(hh: int, mm: int) -> int:
        return int(datetime(2026, 12, 18, hh, mm, tzinfo=tz).timestamp() * 1000)

    store.upsert_mindfulness_sessions(
        [
            MindfulnessSessionRow(
                device_id=dev,
                start_ts_ms=_ms(1, 56),
                end_ts_ms=_ms(1, 59),
                duration_sec=161,
                session_type="breathing",
                hr_before=87,
                hr_after=85,
                source="band_breathing",
            )
        ]
    )

    rows = []
    for m in range(210):  # 01:55 .. 05:24
        ts = t_base + m * 60_000
        dt = datetime.fromtimestamp(ts / 1000.0, tz=tz)
        hhmm = dt.hour * 100 + dt.minute
        if hhmm <= 202:
            hr = 85 if hhmm < 202 else 80
        elif 203 <= hhmm <= 238:
            hr = 70
        elif 239 <= hhmm <= 242:
            hr = 74  # brief +6 bpm mild light-sleep wave that previously walled off onset
        elif 243 <= hhmm <= 515:
            hr = 68
        else:
            hr = 82
        rows.append(
            ActivityMinuteRow(
                device_id=dev,
                ts_ms=ts,
                local_date="2026-12-18",
                steps=0,
                heart_rate=hr,
                spo2=None,
                stress=None,
                distance_cm=0,
                active_calories=0,
                energy=None,
                raw_intensity=0,
                raw_kind=7 if hhmm >= 309 else 1,
                source="test",
                is_worn=1,
            )
        )
    store.upsert_activity_minutes(rows)

    det = detect_calibrated_boundaries(
        store,
        dev,
        raw_start_ms=_ms(2, 45),
        raw_wake_ms=_ms(5, 15),
        phone_screen_off_ms=_ms(1, 56),
    )
    # Should sweep smoothly past the 02:39-02:42 74bpm wave all the way to 02:03!
    assert det["startTsMs"] == _ms(2, 3)

    # If user was scrolling phone until 02:20, phone_screen_off_ms MUST block sweeping before 02:21!
    det_phone = detect_calibrated_boundaries(
        store,
        dev,
        raw_start_ms=_ms(2, 45),
        raw_wake_ms=_ms(5, 15),
        phone_screen_off_ms=_ms(2, 20),
    )
    assert det_phone["startTsMs"] == _ms(2, 21)


def test_timeline_suppresses_nighttime_doze_wifi_exit_during_sleep(tmp_path: Path):
    db_path = tmp_path / "health_raw.db"
    store = HealthRawStore(db_path)
    tz = timezone(timedelta(hours=8))
    dev = "miband11-test"
    cfg = replace(Config.from_env(base_dir=tmp_path), data_dir=tmp_path, raw_db_path=db_path, device_id=dev)

    def _ms(hh: int, mm: int) -> int:
        return int(datetime(2026, 12, 18, hh, mm, tzinfo=tz).timestamp() * 1000)

    store.upsert_sleep_sessions(
        [
            SleepSessionRow(
                device_id=dev,
                start_ts_ms=_ms(2, 5),
                wakeup_ts_ms=_ms(5, 24),
                into_bed_ts_ms=_ms(2, 5),
                wake_date="2026-12-18",
                is_awake=0,
                total_min=194,
                deep_min=55,
                light_min=120,
                rem_min=19,
                awake_min=5,
                source="algo_calibrated",
                hrv_avg=46,
                hrv_min=30,
                hrv_max=64,
            )
        ]
    )
    rows = [
        ActivityMinuteRow(
            device_id=dev,
            ts_ms=_ms(2, 0) + i * 60_000,
            local_date="2026-12-18",
            steps=0,
            heart_rate=68,
            spo2=None,
            stress=None,
            distance_cm=0,
            active_calories=0,
            energy=None,
            raw_intensity=0,
            raw_kind=7,
            source="test",
            is_worn=1,
        )
        for i in range(210)
    ]
    store.upsert_activity_minutes(rows)

    # Inject phantom Android Doze wifi_home_exit at 02:50 -> wifi_home_enter at 05:15 while sleeping!
    evs = [
        {"tsMs": _ms(1, 56), "kind": "phone_screen_off", "label": "screen"},
        {"tsMs": _ms(2, 50), "kind": "wifi_home_exit", "label": "home_lan"},
        {"tsMs": _ms(5, 15), "kind": "phone_screen_on", "label": "screen"},
        {"tsMs": _ms(5, 16), "kind": "wifi_home_enter", "label": "home_lan"},
    ]
    (tmp_path / "mobile_timeline.jsonl").write_text(
        "\n".join(json.dumps(e) for e in evs) + "\n", encoding="utf-8"
    )

    tl = build_day_activity_timeline(store, cfg, date_str="2026-12-18")
    kinds = [s["kind"] for s in tl["segments"]]
    assert "sleep_main" in kinds
    assert "outing" not in kinds, f"Phantom Doze outing leaked into timeline: {tl['segments']}"


def test_sustained_pre_wake_phone_trims_wakeup_and_late_events_recalibrate(tmp_path: Path) -> None:
    from zoneinfo import ZoneInfo

    from miband_sync.band_bridge import load_water_state, record_water_drink, resolve_sleep_cycle
    from miband_sync.mobile_bridge import ingest_mobile_timeline_events
    from miband_sync.sleep_calibrator import auto_calibrate_recent_sleep_sessions

    tz_sh = ZoneInfo("Asia/Shanghai")
    db_path = tmp_path / "health_raw.db"
    store = HealthRawStore(db_path)
    dev = "miband11-test"
    cfg = replace(
        Config.from_env(base_dir=tmp_path),
        data_dir=tmp_path,
        raw_db_path=db_path,
        device_id=dev,
        nutrition_push_enabled=False,
    )

    def _ms(hh: int, mm: int, ss: int = 0) -> int:
        return int(datetime(2026, 12, 23, hh, mm, ss, tzinfo=tz_sh).timestamp() * 1000)

    # Seed Dec 23 morning: asleep 00:15..04:31, wakes at 04:32 & plays phone motionless in bed until 06:22.
    # Firmware misreads motionless phone-scrolling as sleep until 05:18 (raw 00:40..05:18).
    rows = []
    t0 = _ms(0, 10)
    for off in range(380):  # 00:10 .. 06:29
        ts = t0 + off * 60_000
        dt = datetime.fromtimestamp(ts / 1000.0, tz=tz_sh)
        hhmm = dt.hour * 100 + dt.minute
        if hhmm < 15:
            hr, inten, kind = 78, 1, 1
        elif hhmm < 431:
            hr, inten, kind = 63, 0, 7
        elif hhmm <= 432:
            hr, inten, kind = 86, 1, 0
        elif hhmm <= 538:
            hr, inten, kind = 68, 0, 0
        else:
            hr, inten, kind = 88, 2, 0
        rows.append(
            ActivityMinuteRow(
                device_id=dev,
                ts_ms=ts,
                local_date="2026-12-23",
                steps=0,
                heart_rate=hr,
                spo2=None,
                stress=20,
                distance_cm=0,
                active_calories=0,
                energy=None,
                raw_intensity=inten,
                raw_kind=kind,
                source="mobile_spp",
                is_worn=1,
            )
        )
    store.upsert_activity_minutes(rows)

    raw_start = _ms(0, 40)
    raw_wake = _ms(5, 18)
    store.upsert_sleep_sessions(
        [
            SleepSessionRow(
                device_id=dev,
                start_ts_ms=raw_start,
                wakeup_ts_ms=raw_wake,
                into_bed_ts_ms=_ms(0, 19),
                wake_date="2026-12-23",
                is_awake=1,
                total_min=250,
                deep_min=25,
                light_min=145,
                rem_min=80,
                awake_min=28,
                source="mobile_spp",
            )
        ]
    )

    # Step 1 (Race): raw-bin calibration runs BEFORE phone_screen_on arrives -> extends 05:18 -> 05:38!
    now_0624 = _ms(6, 24)
    cals1 = auto_calibrate_recent_sleep_sessions(store, dev, tz=tz_sh, now_ms=now_0624)
    assert len(cals1) == 1
    assert cals1[0]["after"]["wakeupTsMs"] == _ms(5, 38)

    # Lock today's sleep cycle and log 3 cups of water on this cycle
    now_utc = datetime.fromtimestamp(now_0624 / 1000.0, tz=timezone.utc)
    cyc1 = resolve_sleep_cycle(store, cfg, today_str="2026-12-23", now_utc=now_utc)
    assert cyc1["anchorLabel"] == "12-23 05:38醒"
    for _ in range(3):
        record_water_drink(cfg.data_dir, cycle_key=cyc1["key"], tz=tz_sh)
    assert load_water_state(cfg.data_dir, cyc1["key"])["count"] == 3

    # Step 2: Late phone_screen_on (04:32:21) + phone_screen_off (06:22:24) arrive -> triggers auto recalibration!
    res = ingest_mobile_timeline_events(
        store,
        cfg,
        [
            {"tsMs": _ms(0, 8, 38), "kind": "phone_screen_off", "label": "screen"},
            {"tsMs": _ms(4, 32, 21), "kind": "phone_screen_on", "label": "screen"},
            {"tsMs": _ms(6, 22, 24), "kind": "phone_screen_off", "label": "screen"},
        ],
        now_ms=now_0624 + 1000,
    )
    assert res["ok"] is True
    assert res["accepted"] == 3
    assert res["calibratedSleeps"] == 1
    sessions = store.query_sleep_sessions(since="2026-12-23", device_id=dev)
    assert len(sessions) == 1
    assert sessions[0]["wakeup_ts_ms"] == _ms(4, 32)
    assert sessions[0]["client_record_id"] == f"miband11:sleep:{raw_start}"
    assert sessions[0]["source"] == "algo_calibrated"

    # Sleep cycle already refreshed anchorLabel to 04:32醒 while preserving cycle key & 3 cups of water!
    cyc2 = resolve_sleep_cycle(store, cfg, today_str="2026-12-23", now_utc=now_utc)
    assert cyc2["anchorLabel"] == "12-23 04:32醒"
    assert cyc2["key"] == cyc1["key"]
    assert load_water_state(cfg.data_dir, cyc2["key"])["count"] == 3

    # Step 3: Strictly idempotent on subsequent runs!
    assert auto_calibrate_recent_sleep_sessions(store, dev, tz=tz_sh, now_ms=now_0624 + 5000) == []


def test_brief_midnight_screen_check_does_not_trim_wakeup(tmp_path: Path) -> None:
    from zoneinfo import ZoneInfo

    from miband_sync.sleep_calibrator import apply_sleep_calibration

    tz_sh = ZoneInfo("Asia/Shanghai")
    db_path = tmp_path / "health_raw.db"
    store = HealthRawStore(db_path)
    dev = "miband11-test"

    def _ms(hh: int, mm: int, ss: int = 0) -> int:
        return int(datetime(2026, 12, 23, hh, mm, ss, tzinfo=tz_sh).timestamp() * 1000)

    t0 = _ms(0, 0)
    store.upsert_activity_minutes(
        [
            ActivityMinuteRow(
                device_id=dev,
                ts_ms=t0 + i * 60_000,
                local_date="2026-12-23",
                steps=0,
                heart_rate=62 if i <= 318 else 88,
                spo2=None,
                stress=18,
                distance_cm=0,
                active_calories=0,
                energy=None,
                raw_intensity=0 if i <= 318 else 2,
                raw_kind=7 if i <= 318 else 0,
                source="mobile_spp",
                is_worn=1,
            )
            for i in range(340)
        ]
    )
    store.upsert_sleep_sessions(
        [
            SleepSessionRow(
                device_id=dev,
                start_ts_ms=_ms(0, 30),
                wakeup_ts_ms=_ms(5, 18),
                into_bed_ts_ms=_ms(0, 30),
                wake_date="2026-12-23",
                is_awake=1,
                total_min=288,
                deep_min=40,
                light_min=200,
                rem_min=48,
                awake_min=0,
                source="mobile_spp",
            )
        ]
    )
    # Brief 1-min clock check at 04:20 -> 04:21, then sleeps soundly until 05:18!
    evs = [
        {"tsMs": _ms(4, 20, 0), "kind": "phone_screen_on"},
        {"tsMs": _ms(4, 21, 0), "kind": "phone_screen_off"},
    ]
    (tmp_path / "mobile_timeline.jsonl").write_text("\n".join(json.dumps(e) for e in evs) + "\n", encoding="utf-8")

    cal = apply_sleep_calibration(store, dev, tz=tz_sh, raw_start_ts_ms=_ms(0, 30), mode="auto")
    assert cal["after"]["wakeupTsMs"] == _ms(5, 18)


def test_open_screen_on_deep_sleep_guard_and_manual_protection_and_late_v6_recal(tmp_path: Path) -> None:
    import os
    import struct
    import time
    import zlib
    from zoneinfo import ZoneInfo

    from miband_sync.sleep_calibrator import apply_sleep_calibration, auto_calibrate_recent_sleep_sessions

    tz_sh = ZoneInfo("Asia/Shanghai")
    db_path = tmp_path / "health_raw.db"
    store = HealthRawStore(db_path)
    dev = "miband11-test"

    def _ms(hh: int, mm: int, ss: int = 0) -> int:
        return int(datetime(2026, 12, 23, hh, mm, ss, tzinfo=tz_sh).timestamp() * 1000)

    t0 = _ms(0, 0)
    store.upsert_activity_minutes(
        [
            ActivityMinuteRow(
                device_id=dev,
                ts_ms=t0 + i * 60_000,
                local_date="2026-12-23",
                steps=0,
                heart_rate=62 if i <= 318 else 88,
                spo2=None,
                stress=18,
                distance_cm=0,
                active_calories=0,
                energy=None,
                raw_intensity=0 if i <= 318 else 2,
                raw_kind=7 if i <= 318 else 0,
                source="mobile_spp",
                is_worn=1,
            )
            for i in range(340)
        ]
    )
    store.upsert_sleep_sessions(
        [
            SleepSessionRow(
                device_id=dev,
                start_ts_ms=_ms(0, 30),
                wakeup_ts_ms=_ms(5, 18),
                into_bed_ts_ms=_ms(0, 30),
                wake_date="2026-12-23",
                is_awake=1,
                total_min=288,
                deep_min=40,
                light_min=200,
                rem_min=48,
                awake_min=0,
                source="mobile_spp",
            )
        ]
    )

    # 1. Missed SCREEN_OFF (unpaired open screen_on at 04:20) followed by 50m deep k=7 still sleep -> must NOT trim!
    (tmp_path / "mobile_timeline.jsonl").write_text(
        json.dumps({"tsMs": _ms(4, 20, 0), "kind": "phone_screen_on"}) + "\n",
        encoding="utf-8",
    )
    now_ms = _ms(6, 0)
    cals = auto_calibrate_recent_sleep_sessions(store, dev, tz=tz_sh, now_ms=now_ms)
    assert len(cals) == 1
    assert cals[0]["after"]["wakeupTsMs"] == _ms(5, 18)

    # 2. Late-arriving v6 .bin triggers recalibration ONCE, then becomes idempotent!
    raw_dir = tmp_path / "raw_bin"
    raw_dir.mkdir()
    buf = bytearray(b"\x00" * 64)
    st_s = _ms(0, 30) // 1000
    ibi_payload = bytes([96] * 600)
    for blk_i in range(6):
        buf += (
            b"\xfb\xfa\xfc\xff"
            + bytes([17])
            + struct.pack("<Q", (st_s + blk_i * 595) * 10**9)
            + bytes([0x01, 0x01])
            + struct.pack(">H", len(ibi_payload))
            + ibi_payload
        )
    buf += struct.pack("<I", zlib.crc32(buf) & 0xFFFFFFFF)
    v6_path = raw_dir / "20261222T163000_00_08_01_v6.bin"
    v6_path.write_bytes(bytes(buf))
    # Backdate initial calibration history row by 60s to simulate v6 arriving 1 min later
    old_iso = datetime.fromtimestamp(time.time() - 60.0, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    with store.connect() as conn:
        conn.execute("UPDATE sleep_calibration_history SET created_at = ?", (old_iso,))
    os.utime(v6_path, (time.time() - 1.0, time.time() - 1.0))

    cals_v6 = auto_calibrate_recent_sleep_sessions(store, dev, tz=tz_sh, raw_bin_dir=raw_dir, now_ms=now_ms)
    assert len(cals_v6) == 1
    assert auto_calibrate_recent_sleep_sessions(store, dev, tz=tz_sh, raw_bin_dir=raw_dir, now_ms=now_ms) == []

    # 3. Blink-smoothed paired phone usage (04:32-04:50, 2m blink, 04:52-05:30) trims algo_calibrated -> 04:32!
    blink_evs = [
        {"tsMs": _ms(4, 32, 0), "kind": "phone_screen_on"},
        {"tsMs": _ms(4, 50, 0), "kind": "phone_screen_off"},
        {"tsMs": _ms(4, 52, 0), "kind": "phone_screen_on"},
        {"tsMs": _ms(5, 30, 0), "kind": "phone_screen_off"},
    ]
    (tmp_path / "mobile_timeline.jsonl").write_text(
        "\n".join(json.dumps(e) for e in blink_evs) + "\n", encoding="utf-8"
    )
    cals_blink = auto_calibrate_recent_sleep_sessions(store, dev, tz=tz_sh, raw_bin_dir=raw_dir, now_ms=now_ms)
    assert len(cals_blink) == 1
    assert cals_blink[0]["after"]["wakeupTsMs"] == _ms(4, 32)

    # 4. manual_calibrated session is NEVER overwritten by late phone_screen_on!
    cur_st = cals_blink[0]["after"]["startTsMs"]
    apply_sleep_calibration(
        store,
        dev,
        tz=tz_sh,
        raw_start_ts_ms=cur_st,
        new_start_ts_ms=cur_st,
        new_wakeup_ts_ms=_ms(5, 10),
        mode="boundaries_only",
        source_label="manual_calibrated",
    )
    assert auto_calibrate_recent_sleep_sessions(store, dev, tz=tz_sh, raw_bin_dir=raw_dir, now_ms=now_ms) == []
    final_s = store.query_sleep_sessions(since="2026-12-23", device_id=dev)
    assert len(final_s) == 1
    assert final_s[0]["wakeup_ts_ms"] == _ms(5, 10)
    assert final_s[0]["source"] == "manual_calibrated"


def test_orphaned_pre_wake_screen_on_does_not_forge_paired_sleep_amputation(tmp_path: Path) -> None:
    """Missed SCREEN_OFF before a later ON->OFF must never merge into a forged paired pre-wake trim."""
    from zoneinfo import ZoneInfo

    from miband_sync.sleep_calibrator import apply_sleep_calibration

    tz_sh = ZoneInfo("Asia/Shanghai")
    db_path = tmp_path / "health_raw.db"
    store = HealthRawStore(db_path)
    dev = "miband11-test"

    def _ms(hh: int, mm: int, ss: int = 0) -> int:
        return int(datetime(2026, 12, 23, hh, mm, ss, tzinfo=tz_sh).timestamp() * 1000)

    t0 = _ms(0, 0)
    store.upsert_activity_minutes(
        [
            ActivityMinuteRow(
                device_id=dev,
                ts_ms=t0 + i * 60_000,
                local_date="2026-12-23",
                steps=0,
                heart_rate=62 if i <= 318 else 88,
                spo2=None,
                stress=18,
                distance_cm=0,
                active_calories=0,
                energy=None,
                raw_intensity=0 if i <= 318 else 2,
                raw_kind=7 if i <= 318 else 0,
                source="mobile_spp",
                is_worn=1,
            )
            for i in range(360)
        ]
    )
    store.upsert_sleep_sessions(
        [
            SleepSessionRow(
                device_id=dev,
                start_ts_ms=_ms(0, 30),
                wakeup_ts_ms=_ms(5, 18),
                into_bed_ts_ms=_ms(0, 30),
                wake_date="2026-12-23",
                is_awake=1,
                total_min=288,
                deep_min=40,
                light_min=200,
                rem_min=48,
                awake_min=0,
                source="mobile_spp",
            )
        ]
    )

    # 04:00 brief clock-check loses SCREEN_OFF -> user sleeps 45m -> wakes & scrolls 04:45..05:30!
    evs = [
        {"tsMs": _ms(4, 0, 0), "kind": "phone_screen_on"},
        {"tsMs": _ms(4, 45, 0), "kind": "phone_screen_on"},
        {"tsMs": _ms(5, 30, 0), "kind": "phone_screen_off"},
    ]
    (tmp_path / "mobile_timeline.jsonl").write_text("\n".join(json.dumps(e) for e in evs) + "\n", encoding="utf-8")

    cal = apply_sleep_calibration(store, dev, tz=tz_sh, raw_start_ts_ms=_ms(0, 30), mode="auto")
    # Must trim to real wakeup 04:45, NOT amputate 04:00..04:45 sleep!
    assert cal["after"]["wakeupTsMs"] == _ms(4, 45)

