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
