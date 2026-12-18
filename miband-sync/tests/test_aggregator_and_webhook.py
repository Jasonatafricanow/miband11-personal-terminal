"""Tests for daily aggregation and nutrition-tracker-mcp webhook contract compatibility."""

from __future__ import annotations

import json
import threading
from datetime import datetime
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from zoneinfo import ZoneInfo

from miband_sync.aggregator import aggregate_day
from miband_sync.config import Config
from miband_sync.raw_store import DailySummaryRow, HealthRawStore, SleepSessionRow
from miband_sync.webhook_pusher import push_days_to_nutrition

TZ = ZoneInfo("Asia/Shanghai")


def _start_mock_nutrition_server():
    """Mimic nutrition-tracker-mcp /api/health-webhook auth + payload-hash dedup rules."""
    received: list[dict] = []
    seen_events: dict[tuple[str, str], str] = {}

    class MockNutrition(BaseHTTPRequestHandler):
        def log_message(self, fmt, *args):
            pass

        def do_POST(self):
            if self.path != "/api/health-webhook":
                self.send_response(404)
                self.end_headers()
                return
            if self.headers.get("Authorization") != "Bearer test-secret-token":
                self.send_response(401)
                self.end_headers()
                self.wfile.write(b'{"ok":false,"error":"unauthorized"}')
                return
            length = int(self.headers.get("Content-Length", "0"))
            body = json.loads(self.rfile.read(length).decode("utf-8"))
            received.append(body)
            src = f"HEALTH_WEBHOOK:{body.get('source', '')}"
            results = []
            for idx, ev in enumerate(body["events"]):
                key = (src, ev["sourceEventId"])
                sig = json.dumps(ev, sort_keys=True)
                if key in seen_events:
                    if seen_events[key] != sig:
                        results.append({"index": idx, "ok": False, "error": "sourceEventId conflict"})
                    else:
                        results.append({"index": idx, "ok": True, "duplicate": True})
                else:
                    seen_events[key] = sig
                    results.append({"index": idx, "ok": True, "ledgerDate": ev["measuredAt"][:10]})
            out = json.dumps({"ok": True, "succeeded": len(results), "failed": 0, "results": results}).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(out)))
            self.end_headers()
            self.wfile.write(out)

    srv = HTTPServer(("127.0.0.1", 0), MockNutrition)
    port = srv.server_address[1]
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    return srv, f"http://127.0.0.1:{port}/api/health-webhook", received


def test_aggregate_and_idempotent_webhook_push(tmp_path: Path) -> None:
    store = HealthRawStore(tmp_path / "health_raw.db")
    start_ms = int(datetime(2026, 12, 11, 23, 40, tzinfo=TZ).timestamp() * 1000)
    wake_ms = int(datetime(2026, 12, 12, 7, 10, tzinfo=TZ).timestamp() * 1000)
    store.upsert_sleep_sessions(
        [
            SleepSessionRow(
                device_id="miband11-eeff",
                start_ts_ms=start_ms,
                wakeup_ts_ms=wake_ms,
                into_bed_ts_ms=start_ms,
                wake_date="2026-12-12",
                is_awake=0,
                total_min=450,
                deep_min=108,
                light_min=252,
                rem_min=90,
                awake_min=10,
                source="gadgetbridge_db",
            )
        ]
    )
    store.upsert_daily_summaries(
        [
            DailySummaryRow(
                device_id="miband11-eeff",
                day_date="2026-12-12",
                ts_ms=wake_ms + 3600_000,
                steps=3200,
                hr_resting=54,
                hr_avg=65,
                hr_min=48,
                hr_max=110,
                spo2_avg=98,
                spo2_min=95,
                spo2_max=99,
                stress_avg=30,
                stress_min=18,
                stress_max=55,
                calories=1700,
                active_calories=180,
                standing=6,
                recovery_hours=10,
                vitality_current=50,
                source="gadgetbridge_db",
            )
        ]
    )

    now_dt = datetime(2026, 12, 12, 10, 0, tzinfo=TZ)
    rec = aggregate_day(store, "2026-12-12", device_id="miband11-eeff", tz=TZ, now_dt=now_dt)
    assert rec.sleep_hours == 7.5
    assert rec.deep_sleep_pct == 24.0
    assert rec.rhr_bpm == 54
    assert rec.steps == 3200
    assert rec.active_kcal == 180
    # Today's measuredAt must never be in the future
    assert datetime.fromisoformat(rec.measured_at) <= now_dt

    srv, url, received = _start_mock_nutrition_server()
    try:
        cfg = Config(
            data_dir=tmp_path,
            raw_db_path=tmp_path / "health_raw.db",
            inbox_dir=tmp_path / "inbox",
            archive_dir=tmp_path / "archive",
            timezone="Asia/Shanghai",
            device_id="miband11-eeff",
            listen_host="127.0.0.1",
            listen_port=0,
            ingest_token="",
            max_upload_bytes=1024 * 1024,
            watch_interval_sec=30,
            nutrition_webhook_url=url,
            nutrition_webhook_token="test-secret-token",
            nutrition_member_id="owner",
            nutrition_source="miband11",
            nutrition_push_enabled=True,
            statebar_url="http://127.0.0.1:8765/v1/observe",
            statebar_token="",
            statebar_subject_id="owner",
            statebar_push_enabled=False,
            ble_adapter="hci0",
            ble_mac="",
            ble_mac_suffix="EE:FF",
            ble_authkey_file=None,
            ble_authkey_hex="",
        )

        # 1st push sends 1 event
        p1 = push_days_to_nutrition(store, cfg, now_dt=now_dt)
        assert p1.pushed_ok == 1
        assert p1.pushed_failed == 0
        assert len(received) == 1
        assert received[0]["memberId"] == "owner"
        assert received[0]["source"] == "miband11"
        first_event_id = received[0]["events"][0]["sourceEventId"]

        # 2nd push with no changes is skipped locally (zero redundant HTTP calls)
        p2 = push_days_to_nutrition(store, cfg, now_dt=now_dt)
        assert p2.skipped_unchanged == 1
        assert p2.pushed_ok == 0
        assert len(received) == 1

        # Later in the day, steps grow from 3200 -> 7800: must produce NEW content-addressed sourceEventId
        store.upsert_daily_summaries(
            [
                DailySummaryRow(
                    device_id="miband11-eeff",
                    day_date="2026-12-12",
                    ts_ms=wake_ms + 8 * 3600_000,
                    steps=7800,
                    hr_resting=54,
                    hr_avg=67,
                    hr_min=48,
                    hr_max=124,
                    spo2_avg=98,
                    spo2_min=95,
                    spo2_max=99,
                    stress_avg=31,
                    stress_min=18,
                    stress_max=55,
                    calories=2100,
                    active_calories=340,
                    standing=11,
                    recovery_hours=10,
                    vitality_current=70,
                    source="nas_ble",
                )
            ]
        )
        p3 = push_days_to_nutrition(store, cfg, now_dt=datetime(2026, 12, 12, 18, 0, tzinfo=TZ))
        assert p3.pushed_ok == 1
        assert p3.pushed_failed == 0
        second_event_id = received[1]["events"][0]["sourceEventId"]
        assert second_event_id != first_event_id
        assert received[1]["events"][0]["steps"] == 7800
    finally:
        srv.shutdown()


def test_nap_does_not_dilute_deep_sleep_pct_and_classifies_kind(tmp_path: Path) -> None:
    store = HealthRawStore(tmp_path / "health_raw.db")
    night_start = int(datetime(2026, 12, 11, 23, 30, tzinfo=TZ).timestamp() * 1000)
    night_wake = int(datetime(2026, 12, 12, 5, 30, tzinfo=TZ).timestamp() * 1000)
    nap_start = int(datetime(2026, 12, 12, 13, 30, tzinfo=TZ).timestamp() * 1000)
    nap_wake = int(datetime(2026, 12, 12, 14, 30, tzinfo=TZ).timestamp() * 1000)

    store.upsert_sleep_sessions(
        [
            SleepSessionRow(
                device_id="miband11-eeff",
                start_ts_ms=night_start,
                wakeup_ts_ms=night_wake,
                into_bed_ts_ms=night_start,
                wake_date="2026-12-12",
                is_awake=0,
                total_min=360,
                deep_min=90,
                light_min=200,
                rem_min=70,
                awake_min=10,
                source="nas_ble",
            ),
            # Afternoon nap with no sleep stage breakdown
            SleepSessionRow(
                device_id="miband11-eeff",
                start_ts_ms=nap_start,
                wakeup_ts_ms=nap_wake,
                into_bed_ts_ms=None,
                wake_date="2026-12-12",
                is_awake=0,
                total_min=60,
                deep_min=None,
                light_min=None,
                rem_min=None,
                awake_min=None,
                source="nas_ble",
            ),
        ]
    )

    rec = aggregate_day(store, "2026-12-12", device_id="miband11-eeff", tz=TZ)
    assert rec.sleep_hours == 7.0  # 360 + 60 = 420 min
    assert rec.deep_sleep_pct == 25.0  # 90 / 360 = 25.0%, NOT diluted by unstaged nap (90 / 420 = 21.4%)
    assert [e["kind"] for e in rec.sleep_episodes] == ["main", "nap"]
    built = rec.to_nutrition_event(source_prefix="miband11")
    assert built is not None
    ev, _ = built
    assert len(ev["sleepEpisodes"]) == 2
    assert ev["sleepEpisodes"][0]["kind"] == "main"
    assert ev["sleepEpisodes"][0]["durationMin"] == 360
    assert ev["sleepEpisodes"][0]["deepMin"] == 90
    assert ev["sleepEpisodes"][1]["kind"] == "nap"
    assert ev["sleepEpisodes"][1]["durationMin"] == 60
    assert "deepMin" not in ev["sleepEpisodes"][1]


def test_overlapping_multisource_sleep_deduplicates_without_double_counting(tmp_path: Path) -> None:
    store = HealthRawStore(tmp_path / "health_raw.db")
    s1 = int(datetime(2026, 12, 12, 0, 10, tzinfo=TZ).timestamp() * 1000)
    w1 = int(datetime(2026, 12, 12, 7, 10, tzinfo=TZ).timestamp() * 1000)
    # Same sleep episode from another source with 2-minute start offset and missing stage fields
    s2 = s1 + 2 * 60_000
    w2 = w1 + 1 * 60_000

    store.upsert_sleep_sessions(
        [
            SleepSessionRow(
                device_id="miband11-eeff",
                start_ts_ms=s1,
                wakeup_ts_ms=w1,
                into_bed_ts_ms=s1,
                wake_date="2026-12-12",
                is_awake=0,
                total_min=420,
                deep_min=105,
                light_min=235,
                rem_min=80,
                awake_min=12,
                source="nas_ble",
            ),
            SleepSessionRow(
                device_id="miband11-eeff",
                start_ts_ms=s2,
                wakeup_ts_ms=w2,
                into_bed_ts_ms=None,
                wake_date="2026-12-12",
                is_awake=0,
                total_min=419,
                deep_min=None,
                light_min=None,
                rem_min=None,
                awake_min=None,
                source="gadgetbridge_db",
            ),
        ]
    )

    rec = aggregate_day(store, "2026-12-12", device_id="miband11-eeff", tz=TZ)
    assert len(rec.sleep_episodes) == 1
    assert rec.sleep_hours == 7.0
    assert rec.deep_sleep_pct == 25.0
    assert rec.sleep_episodes[0]["source"] == "nas_ble"


def test_interrupted_night_sleep_merges_two_non_overlapping_bouts(tmp_path: Path) -> None:
    store = HealthRawStore(tmp_path / "health_raw.db")
    b1_s = int(datetime(2026, 12, 11, 23, 30, tzinfo=TZ).timestamp() * 1000)
    b1_w = int(datetime(2026, 12, 12, 2, 30, tzinfo=TZ).timestamp() * 1000)
    b2_s = int(datetime(2026, 12, 12, 3, 15, tzinfo=TZ).timestamp() * 1000)
    b2_w = int(datetime(2026, 12, 12, 6, 15, tzinfo=TZ).timestamp() * 1000)

    store.upsert_sleep_sessions(
        [
            SleepSessionRow(
                device_id="miband11-eeff",
                start_ts_ms=b1_s,
                wakeup_ts_ms=b1_w,
                into_bed_ts_ms=b1_s,
                wake_date="2026-12-12",
                is_awake=0,
                total_min=180,
                deep_min=54,
                light_min=96,
                rem_min=30,
                awake_min=5,
                source="nas_ble",
            ),
            SleepSessionRow(
                device_id="miband11-eeff",
                start_ts_ms=b2_s,
                wakeup_ts_ms=b2_w,
                into_bed_ts_ms=b2_s,
                wake_date="2026-12-12",
                is_awake=0,
                total_min=180,
                deep_min=36,
                light_min=104,
                rem_min=40,
                awake_min=5,
                source="nas_ble",
            ),
        ]
    )

    rec = aggregate_day(store, "2026-12-12", device_id="miband11-eeff", tz=TZ)
    assert len(rec.sleep_episodes) == 2
    assert rec.sleep_hours == 6.0
    assert rec.deep_sleep_pct == 25.0  # (54 + 36) / (180 + 180)


def test_zero_stage_nap_and_duplicate_do_not_dilute_or_clobber_staged_sleep(tmp_path: Path) -> None:
    store = HealthRawStore(tmp_path / "health_raw.db")
    n_s = int(datetime(2026, 12, 11, 23, 30, tzinfo=TZ).timestamp() * 1000)
    n_w = int(datetime(2026, 12, 12, 5, 30, tzinfo=TZ).timestamp() * 1000)
    nap_s = int(datetime(2026, 12, 12, 13, 30, tzinfo=TZ).timestamp() * 1000)
    nap_w = int(datetime(2026, 12, 12, 14, 30, tzinfo=TZ).timestamp() * 1000)

    store.upsert_sleep_sessions(
        [
            SleepSessionRow(
                device_id="miband11-eeff",
                start_ts_ms=n_s,
                wakeup_ts_ms=n_w,
                into_bed_ts_ms=n_s,
                wake_date="2026-12-12",
                is_awake=0,
                total_min=360,
                deep_min=90,
                light_min=200,
                rem_min=70,
                awake_min=10,
                source="nas_ble",
            ),
            # Overlapping slightly longer duplicate with all-zero stage columns must NOT clobber real stages
            SleepSessionRow(
                device_id="miband11-eeff",
                start_ts_ms=n_s + 60_000,
                wakeup_ts_ms=n_w + 60_000,
                into_bed_ts_ms=None,
                wake_date="2026-12-12",
                is_awake=0,
                total_min=361,
                deep_min=0,
                light_min=0,
                rem_min=0,
                awake_min=0,
                source="gadgetbridge_db",
            ),
            # Daytime nap with all-zero stage columns must NOT dilute deep_sleep_pct
            SleepSessionRow(
                device_id="miband11-eeff",
                start_ts_ms=nap_s,
                wakeup_ts_ms=nap_w,
                into_bed_ts_ms=None,
                wake_date="2026-12-12",
                is_awake=0,
                total_min=60,
                deep_min=0,
                light_min=0,
                rem_min=0,
                awake_min=0,
                source="nas_ble",
            ),
        ]
    )

    rec = aggregate_day(store, "2026-12-12", device_id="miband11-eeff", tz=TZ)
    assert len(rec.sleep_episodes) == 2
    assert rec.sleep_hours == 7.0
    assert rec.deep_sleep_pct == 25.0
    assert [e["kind"] for e in rec.sleep_episodes] == ["main", "nap"]


def test_daily_summary_upsert_protects_rhr_extrema_and_aggregator_reconciles_minute_ppg(tmp_path: Path) -> None:
    from miband_sync.raw_store import ActivityMinuteRow

    store = HealthRawStore(tmp_path / "health_raw.db")
    day = "2026-12-17"
    base_ms = int(datetime(2026, 12, 17, 0, 0, tzinfo=TZ).timestamp() * 1000)

    # 1. Pre-sleep early-morning snapshot arrives first (high RHR=78, low steps=120)
    store.upsert_daily_summaries([
        DailySummaryRow(
            device_id="miband11-eeff",
            day_date=day,
            ts_ms=base_ms + 3 * 3600_000,
            steps=120,
            hr_resting=78,
            hr_avg=86,
            hr_min=75,
            hr_max=104,
            spo2_avg=96,
            spo2_min=96,
            spo2_max=96,
            stress_avg=36,
            stress_min=36,
            stress_max=36,
            calories=50,
            active_calories=40,
            standing=2,
            recovery_hours=None,
            vitality_current=1,
            source="mobile_spp",
        )
    ])
    # 2. Post-sleep snapshot upgrades resting HR down to 56 and hr_min to 55
    store.upsert_daily_summaries([
        DailySummaryRow(
            device_id="miband11-eeff",
            day_date=day,
            ts_ms=base_ms + 10 * 3600_000,
            steps=1800,
            hr_resting=56,
            hr_avg=72,
            hr_min=55,
            hr_max=149,
            spo2_avg=96,
            spo2_min=95,
            spo2_max=98,
            stress_avg=28,
            stress_min=14,
            stress_max=44,
            calories=310,
            active_calories=290,
            standing=8,
            recovery_hours=None,
            vitality_current=20,
            source="mobile_spp",
        )
    ])
    # 3. Late-night awake delta snapshot (22:00-23:31) has higher steps=2865 but awake-only RHR=74, hr_min=74, hr_max=104
    store.upsert_daily_summaries([
        DailySummaryRow(
            device_id="miband11-eeff",
            day_date=day,
            ts_ms=base_ms + 23 * 3600_000,
            steps=2865,
            hr_resting=74,
            hr_avg=84,
            hr_min=74,
            hr_max=104,
            spo2_avg=96,
            spo2_min=96,
            spo2_max=96,
            stress_avg=36,
            stress_min=36,
            stress_max=36,
            calories=430,
            active_calories=390,
            standing=10,
            recovery_hours=None,
            vitality_current=28,
            source="mobile_spp",
        )
    ])
    raw = store.query_day_raw(day, device_id="miband11-eeff")
    ds = raw["daily_summary"]
    assert ds["steps"] == 2865
    assert ds["hr_resting"] == 56
    assert ds["hr_min"] == 55
    assert ds["hr_max"] == 149
    assert ds["spo2_min"] == 95
    assert ds["spo2_max"] == 98
    assert ds["stress_min"] == 14
    assert ds["stress_max"] == 44

    # 4. Separate day with already-corrupted partial DailySummary (steps=42, RHR=70) vs full minute PPG (steps=1945, min=51, p05=55)
    day2 = "2026-12-14"
    base2 = int(datetime(2026, 12, 14, 0, 0, tzinfo=TZ).timestamp() * 1000)
    store.upsert_daily_summaries([
        DailySummaryRow(
            device_id="miband11-eeff",
            day_date=day2,
            ts_ms=base2 + 3 * 3600_000,
            steps=42,
            hr_resting=70,
            hr_avg=80,
            hr_min=66,
            hr_max=114,
            spo2_avg=None,
            spo2_min=None,
            spo2_max=None,
            stress_avg=None,
            stress_min=None,
            stress_max=None,
            calories=56,
            active_calories=51,
            standing=1,
            recovery_hours=None,
            vitality_current=2,
            source="raw_bin_reparse",
        )
    ])
    mins = []
    for i in range(200):
        hr = 51 if i < 5 else (55 if i < 30 else 76)
        st = 10 if i < 194 else (5 if i == 194 else 0)
        mins.append(
            ActivityMinuteRow(
                device_id="miband11-eeff",
                ts_ms=base2 + i * 60_000,
                local_date=day2,
                steps=st,
                heart_rate=hr,
                spo2=None,
                stress=None,
                distance_cm=None,
                active_calories=None,
                energy=None,
                raw_intensity=0,
                raw_kind=0,
                source="raw_bin_reparse",
            )
        )
    store.upsert_activity_minutes(mins)
    rec2 = aggregate_day(store, day2, device_id="miband11-eeff", tz=TZ)
    assert rec2.steps == 1945  # max(42, 1945) recovers truncated summary steps
    assert rec2.rhr_bpm == 55  # falls back to minute PPG p05 instead of corrupted 70
    assert rec2.hr_min == 51

    # 5. Initial INSERT with uint8 sentinels (0 / 255) is clamped to NULL; healthy full-day RHR=60 (min=49, p05=54) is NOT false-overridden
    day3 = "2026-12-16"
    base3 = int(datetime(2026, 12, 16, 0, 0, tzinfo=TZ).timestamp() * 1000)
    store.upsert_daily_summaries([
        DailySummaryRow(
            device_id="miband11-eeff",
            day_date=day3,
            ts_ms=base3 + 12 * 3600_000,
            steps=2155,
            hr_resting=60,
            hr_avg=72,
            hr_min=255,
            hr_max=0,
            spo2_avg=0,
            spo2_min=0,
            spo2_max=255,
            stress_avg=255,
            stress_min=0,
            stress_max=255,
            calories=347,
            active_calories=340,
            standing=11,
            recovery_hours=None,
            vitality_current=20,
            source="mobile_spp",
        )
    ])
    mins3 = [
        ActivityMinuteRow(
            device_id="miband11-eeff",
            ts_ms=base3 + i * 60_000,
            local_date=day3,
            steps=5,
            heart_rate=49 if i < 5 else (54 if i < 20 else 74),
            spo2=None,
            stress=None,
            distance_cm=None,
            active_calories=None,
            energy=None,
            raw_intensity=0,
            raw_kind=0,
            source="mobile_spp",
        )
        for i in range(200)
    ]
    store.upsert_activity_minutes(mins3)
    raw3 = store.query_day_raw(day3, device_id="miband11-eeff")
    assert raw3["daily_summary"]["hr_min"] is None
    assert raw3["daily_summary"]["hr_max"] is None
    assert raw3["daily_summary"]["spo2_min"] is None
    rec3 = aggregate_day(store, day3, device_id="miband11-eeff", tz=TZ)
    assert rec3.rhr_bpm == 60  # genuine RHR=60 (diff vs p05=6 < 8) must NOT be falsely overridden
    assert rec3.hr_min == 49
    assert rec3.hr_max == 74
    assert rec3.spo2_min is None



