"""Tests for the 4-module Mi Band 11 Band Bridge (diet, recipes, supplements, sleep)."""

from __future__ import annotations

import json
import threading
from datetime import datetime
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from zoneinfo import ZoneInfo

from miband_sync.band_bridge import build_band_summary, forward_band_dose_action
from miband_sync.config import Config
from miband_sync.raw_store import HealthRawStore, SleepSessionRow

TZ = ZoneInfo("Asia/Shanghai")


def _start_mock_health_plugin():
    dose_posts: list[dict] = []

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, fmt, *args):
            pass

        def _send(self, code: int, obj: dict):
            raw = json.dumps(obj, ensure_ascii=False).encode("utf-8")
            self.send_response(code)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

        def do_GET(self):
            if self.path == "/api/snapshot":
                self._send(
                    200,
                    {
                        "date": "2026-12-12",
                        "profile": {"ewma_weight_kg": 73.85},
                        "today": {"date": "2026-12-12", "carb_level": "low", "is_training_day": 0, "intake_kcal": 535},
                        "meals": [
                            {"slot": "午餐", "name": "熟白米饭", "weight_g": 170, "p": 4.4, "c": 44.0, "f": 0.5, "kcal": None},
                            {"slot": "晚餐", "name": "清炖羊肉（纯肉估）", "weight_g": 120, "p": 22.8, "c": 0.0, "f": 16.8, "kcal": None},
                        ],
                        "supplements": [
                            {"id": "creatine", "name": "一水肌酸 (Creatine)", "dose": "5g", "timing": "练后", "taken": False, "muted": False},
                            {"id": "vit_b", "name": "维生素B族", "dose": "0.6g", "timing": "随餐", "taken": False, "medicationId": "med_1", "muted": False},
                            {"id": "caffeine", "name": "咖啡因", "dose": "200mg", "timing": "练前", "taken": False, "muted": True},
                        ],
                    },
                )
                return
            if self.path == "/api/household":
                self._send(
                    200,
                    {
                        "ok": True,
                        "members": [
                            {
                                "memberId": "owner",
                                "nutrition": {
                                    "carbLevel": "low",
                                    "training": False,
                                    "remaining": {"kcal": 1846, "p": 178, "c": 103, "f": 80},
                                    "targets": {"kcal": 2381, "p": 197, "c": 171, "f": 101},
                                },
                                "latest": {"weightTrendKg": 73.85, "sleepHours": 5.4, "sleepDate": "2026-12-11"},
                            }
                        ],
                    },
                )
                return
            if self.path == "/api/household?view=kitchen":
                self._send(
                    200,
                    {
                        "ok": True,
                        "openMenus": [],
                        "cookbook": [{"recipeId": "kr_1", "name": "酸菜炖冻豆腐", "kind": "素"}],
                        "recentDishes": [{"name": "土豆炖翅根", "date": "2026-12-10"}],
                    },
                )
                return
            if self.path == "/api/household?view=meds":
                self._send(
                    200,
                    {
                        "ok": True,
                        "cabinet": [
                            {"id": "med_1", "name": "维生素B族（每份0.6克）", "forMembers": ["owner"], "active": True}
                        ],
                        "recent": [{"memberId": "owner", "medication": "维生素B族（每份0.6克）", "dosesLast24h": 1}],
                    },
                )
                return
            self._send(404, {"ok": False})

        def do_POST(self):
            if self.path == "/api/dose-webhook":
                if self.headers.get("Authorization") != "Bearer tok-123":
                    self._send(401, {"ok": False})
                    return
                n = int(self.headers.get("Content-Length", "0"))
                body = json.loads(self.rfile.read(n).decode("utf-8"))
                dose_posts.append(body)
                self._send(200, {"ok": True, "logged": body["medication"]})
                return
            self._send(404, {"ok": False})

    srv = HTTPServer(("127.0.0.1", 0), Handler)
    port = srv.server_address[1]
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return srv, f"http://127.0.0.1:{port}", dose_posts


def test_band_summary_and_dose_action(tmp_path: Path) -> None:
    store = HealthRawStore(tmp_path / "health_raw.db")
    start_ms = int(datetime(2026, 12, 11, 23, 30, tzinfo=TZ).timestamp() * 1000)
    wake_ms = int(datetime(2026, 12, 12, 7, 0, tzinfo=TZ).timestamp() * 1000)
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
                deep_min=110,
                light_min=250,
                rem_min=90,
                awake_min=10,
                source="nas_ble",
            )
        ]
    )

    srv, base_url, dose_posts = _start_mock_health_plugin()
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
            nutrition_webhook_url=f"{base_url}/api/health-webhook",
            nutrition_webhook_token="tok-123",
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
        summary = build_band_summary(store, cfg)
        assert summary["ok"] is True
        # Compact payload fits easily in a small BLE RpkMessage
        assert len(json.dumps(summary, ensure_ascii=False).encode("utf-8")) < 2048
        assert summary["diet"]["carb"] == "低碳"
        assert summary["diet"]["remKcal"] == 1846
        assert summary["diet"]["intakeRunMin"] > 0
        assert summary["diet"]["intakeBallMin"] > 0
        assert summary["diet"]["intakeWalkMin"] > 0
        meals = summary["diet"]["meals"]
        assert len(meals) == 2
        # Atwater fallback (4P+4C+9F) computes kcal when meal.kcal is None
        assert meals[0]["name"] == "熟白米饭"
        assert meals[0]["kcal"] == 198
        assert meals[0]["runMin"] > 0 and meals[0]["walkMin"] > meals[0]["runMin"]
        assert meals[1]["name"] == "清炖羊肉"
        assert meals[1]["kcal"] == 242
        assert summary["recipes"]["cookbook"][0]["name"] == "酸菜炖冻豆腐"
        # Muted supplement filtered out; linked cabinet med deduplicated & inherits taken=True from dosesLast24h=1
        names = [s["name"] for s in summary["supplements"]]
        assert names == ["一水肌酸", "维生素B族"]
        assert "咖啡因" not in names
        b_complex = [s for s in summary["supplements"] if s["name"] == "维生素B族"][0]
        assert b_complex["taken"] is True
        # High-granularity raw store overrides older nutrition sleep summary
        assert summary["sleep"]["hours"] == 7.5
        assert summary["sleep"]["deepPct"] == 24.4
        assert summary["sleep"]["start"] == "23:30"
        assert summary["sleep"]["wake"] == "07:00"

        code, resp = forward_band_dose_action(cfg, medication="维生素B族（每份0.6克）")
        assert code == 200 and resp["ok"] is True
        assert dose_posts[0]["memberId"] == "owner"
        assert dose_posts[0]["source"] == "miband11"
    finally:
        srv.shutdown()


def test_band_summary_falls_back_to_last_meal_when_today_empty(tmp_path: Path) -> None:
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, fmt, *args):
            pass

        def _send(self, code: int, obj: dict):
            raw = json.dumps(obj, ensure_ascii=False).encode("utf-8")
            self.send_response(code)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

        def do_GET(self):
            if self.path == "/api/snapshot":
                self._send(
                    200,
                    {
                        "date": "2026-12-14",
                        "profile": {"ewma_weight_kg": 73.85},
                        "today": {"date": "2026-12-14", "carb_level": "standard", "intake_kcal": 0},
                        "meals": [],
                        "history": [
                            {"date": "2026-12-12", "intake_kcal": 1191},
                            {"date": "2026-12-13", "intake_kcal": 630},
                            {"date": "2026-12-14", "intake_kcal": 0},
                        ],
                        "supplements": [],
                    },
                )
                return
            if self.path == "/api/session":
                self._send(200, {"csrfToken": "csrf-ok"})
                return
            if self.path == "/api/household":
                self._send(200, {"ok": True, "members": [{"memberId": "owner", "nutrition": {"remaining": {"kcal": 2248}, "targets": {"kcal": 2248}}, "latest": {"weightTrendKg": 73.85}}]})
                return
            if self.path.startswith("/api/household?view="):
                self._send(200, {"ok": True})
                return
            self._send(404, {"ok": False})

        def do_POST(self):
            if self.path == "/api/mcp-dispatch":
                assert self.headers.get("X-Nutrition-CSRF") == "csrf-ok"
                n = int(self.headers.get("Content-Length", "0"))
                body = json.loads(self.rfile.read(n).decode("utf-8"))
                assert body["tool"] == "get_meal_history"
                assert body["args"]["date"] == "2026-12-13"
                self._send(
                    200,
                    {
                        "ok": True,
                        "date": "2026-12-13",
                        "meals": [
                            {"slot": "午餐", "name": "清炒土豆丝", "weight_g": 120, "kcal": 130, "created_at": "2026-12-13T04:10:00.000Z"},
                            {"slot": "晚餐", "name": "清炖羊汤（两碗）", "weight_g": 500, "kcal": 98, "created_at": "2026-12-13T10:37:39.970Z"},
                            {"slot": "晚餐", "name": "清炖羊肉（纯肉估）", "weight_g": 120, "kcal": 242, "created_at": "2026-12-13T10:37:39.970Z"},
                        ],
                    },
                )
                return
            self._send(404, {"ok": False})

    srv = HTTPServer(("127.0.0.1", 0), Handler)
    port = srv.server_address[1]
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    try:
        store = HealthRawStore(tmp_path / "health_raw.db")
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
            nutrition_webhook_url=f"http://127.0.0.1:{port}/api/health-webhook",
            nutrition_webhook_token="",
            nutrition_member_id="owner",
            nutrition_source="miband11",
            nutrition_push_enabled=True,
            statebar_url="",
            statebar_token="",
            statebar_subject_id="",
            statebar_push_enabled=False,
            ble_adapter="hci0",
            ble_mac="",
            ble_mac_suffix="",
            ble_authkey_file=None,
            ble_authkey_hex="",
        )
        summary = build_band_summary(store, cfg)
        diet = summary["diet"]
        assert diet["intakeKcal"] == 0
        assert diet["mealsScope"] == "last"
        assert diet["lastMealDate"] == "12-13"
        assert diet["lastMealSlot"] == "晚餐"
        assert diet["lastMealTs"] > 1700000000
        assert diet["lastMealAgo"] != ""
        assert diet["lastMealKcal"] == 340
        assert diet["lastMealRunMin"] > 0
        # Only the latest dinner session (sorted by kcal desc), not lunch
        assert [m["name"] for m in diet["meals"]] == ["清炖羊肉", "清炖羊汤"]
    finally:
        srv.shutdown()


def test_long_sleep_cycle_resets_supplements_and_water_overflow(tmp_path: Path) -> None:
    from datetime import timedelta, timezone

    from miband_sync.band_bridge import load_water_state, record_water_drink, resolve_sleep_cycle

    store = HealthRawStore(tmp_path / "health_raw.db")
    # Pin an explicit timezone-aware anchor so calendar-date boundaries are deterministic!
    # Day 1: 2026-12-14 11:00 CST wake (210m main sleep)
    # Day 2 (stay-up): 2026-12-15 02:30 CST (still Day 1 cycle!)
    # Day 2 (1st main sleep): 2026-12-15 06:00 -> 10:30 CST (270m) -> triggers Day 2 reset ONCE
    # Day 2 (2nd 4.5h sleep same calendar day): 2026-12-15 15:00 -> 19:30 CST (270m) -> MUST NOT reset again!
    day0_wake = datetime(2026, 12, 13, 12, 0, tzinfo=TZ).astimezone(timezone.utc)
    day1_wake = datetime(2026, 12, 14, 11, 0, tzinfo=TZ).astimezone(timezone.utc)
    day1_nap_wake = datetime(2026, 12, 14, 16, 0, tzinfo=TZ).astimezone(timezone.utc)
    store.upsert_sleep_sessions(
        [
            SleepSessionRow(
                device_id="miband11-eeff",
                start_ts_ms=int((day0_wake - timedelta(minutes=220)).timestamp() * 1000),
                wakeup_ts_ms=int(day0_wake.timestamp() * 1000),
                into_bed_ts_ms=int((day0_wake - timedelta(minutes=220)).timestamp() * 1000),
                wake_date="2026-12-13",
                is_awake=0,
                total_min=220,
                deep_min=50,
                light_min=120,
                rem_min=50,
                awake_min=5,
                source="nas_ble",
            ),
            SleepSessionRow(
                device_id="miband11-eeff",
                start_ts_ms=int((day1_wake - timedelta(minutes=210)).timestamp() * 1000),
                wakeup_ts_ms=int(day1_wake.timestamp() * 1000),
                into_bed_ts_ms=int((day1_wake - timedelta(minutes=210)).timestamp() * 1000),
                wake_date="2026-12-14",
                is_awake=0,
                total_min=210,
                deep_min=45,
                light_min=120,
                rem_min=45,
                awake_min=5,
                source="nas_ble",
            ),
            SleepSessionRow(
                device_id="miband11-eeff",
                start_ts_ms=int((day1_nap_wake - timedelta(minutes=50)).timestamp() * 1000),
                wakeup_ts_ms=int(day1_nap_wake.timestamp() * 1000),
                into_bed_ts_ms=int((day1_nap_wake - timedelta(minutes=50)).timestamp() * 1000),
                wake_date="2026-12-14",
                is_awake=0,
                total_min=50,
                deep_min=0,
                light_min=50,
                rem_min=0,
                awake_min=0,
                source="nas_ble",
            ),
        ]
    )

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
        nutrition_webhook_url="http://127.0.0.1:1/api/health-webhook",
        nutrition_webhook_token="",
        nutrition_member_id="owner",
        nutrition_source="miband11",
        nutrition_push_enabled=False,
        statebar_url="",
        statebar_token="",
        statebar_subject_id="",
        statebar_push_enabled=False,
        ble_adapter="hci0",
        ble_mac="",
        ble_mac_suffix="",
        ble_authkey_file=None,
        ble_authkey_hex="",
    )

    # At 2026-12-15 02:30 CST (stayed up late), still anchored to 12-14 11:00 wake!
    now_late = datetime(2026, 12, 15, 2, 30, tzinfo=TZ).astimezone(timezone.utc)
    cyc1 = resolve_sleep_cycle(store, cfg, today_str="2026-12-15", now_utc=now_late)
    assert cyc1["mode"] == "sleep"
    assert cyc1["anchorTs"] == int(day1_wake.timestamp())
    assert cyc1["resetCalendarDate"] == "2026-12-14"

    # Drink 10 cups in cycle 1 -> remaining becomes -2 (8 - 10 = -2)
    w = record_water_drink(tmp_path, cyc1["key"], delta=10)
    assert w["count"] == 10 and w["remaining"] == -2
    assert load_water_state(tmp_path, cyc1["key"])["remaining"] == -2

    # First 4.5h main sleep on 12-15 waking at 10:30 CST -> resets ONCE for 2026-12-15
    day2_wake1 = datetime(2026, 12, 15, 10, 30, tzinfo=TZ).astimezone(timezone.utc)
    store.upsert_sleep_sessions(
        [
            SleepSessionRow(
                device_id="miband11-eeff",
                start_ts_ms=int((day2_wake1 - timedelta(minutes=270)).timestamp() * 1000),
                wakeup_ts_ms=int(day2_wake1.timestamp() * 1000),
                into_bed_ts_ms=int((day2_wake1 - timedelta(minutes=270)).timestamp() * 1000),
                wake_date="2026-12-15",
                is_awake=0,
                total_min=270,
                deep_min=65,
                light_min=150,
                rem_min=55,
                awake_min=5,
                source="nas_ble",
            )
        ]
    )
    now_noon = datetime(2026, 12, 15, 11, 0, tzinfo=TZ).astimezone(timezone.utc)
    cyc2 = resolve_sleep_cycle(store, cfg, today_str="2026-12-15", now_utc=now_noon)
    assert cyc2["key"] != cyc1["key"]
    assert cyc2["anchorTs"] == int(day2_wake1.timestamp())
    assert cyc2["resetCalendarDate"] == "2026-12-15"
    assert load_water_state(tmp_path, cyc2["key"])["remaining"] == 8

    # User drinks 3 cups in cycle 2
    assert record_water_drink(tmp_path, cyc2["key"], delta=3)["remaining"] == 5

    # Extreme case: user sleeps ANOTHER 4.5h on the SAME calendar day (15:00 -> 19:30 CST)
    day2_wake2 = datetime(2026, 12, 15, 19, 30, tzinfo=TZ).astimezone(timezone.utc)
    store.upsert_sleep_sessions(
        [
            SleepSessionRow(
                device_id="miband11-eeff",
                start_ts_ms=int((day2_wake2 - timedelta(minutes=270)).timestamp() * 1000),
                wakeup_ts_ms=int(day2_wake2.timestamp() * 1000),
                into_bed_ts_ms=int((day2_wake2 - timedelta(minutes=270)).timestamp() * 1000),
                wake_date="2026-12-15",
                is_awake=0,
                total_min=270,
                deep_min=60,
                light_min=160,
                rem_min=50,
                awake_min=5,
                source="nas_ble",
            )
        ]
    )
    now_eve = datetime(2026, 12, 15, 20, 0, tzinfo=TZ).astimezone(timezone.utc)
    cyc2_again = resolve_sleep_cycle(store, cfg, today_str="2026-12-15", now_utc=now_eve)
    # Once-per-calendar-day guard MUST keep cycle 2 locked & preserve the 3 cups!
    assert cyc2_again["key"] == cyc2["key"]
    assert cyc2_again["anchorTs"] == int(day2_wake1.timestamp())
    assert load_water_state(tmp_path, cyc2_again["key"])["remaining"] == 5


def test_sqlite_connect_context_managers_close_handles_and_dose_idempotency(tmp_path: Path) -> None:
    import sqlite3

    import pytest

    from miband_sync.football_store import FootballStore

    raw_store = HealthRawStore(tmp_path / "health_raw.db")
    with raw_store._connect() as conn:
        assert conn.execute("SELECT 1").fetchone()[0] == 1
    with pytest.raises(sqlite3.ProgrammingError):
        conn.execute("SELECT 1")

    fb_store = FootballStore(tmp_path / "football.db")
    with fb_store._connect() as fconn:
        assert fconn.execute("SELECT 1").fetchone()[0] == 1
    with pytest.raises(sqlite3.ProgrammingError):
        fconn.execute("SELECT 1")

    srv, base_url, dose_posts = _start_mock_health_plugin()
    try:
        cfg = Config.from_env(base_dir=tmp_path)
        cfg = Config(
            **{
                **cfg.__dict__,
                "nutrition_webhook_url": f"{base_url}/api/health-webhook",
                "nutrition_webhook_token": "tok-123",
                "nutrition_member_id": "owner",
                "nutrition_source": "miband11",
            }
        )
        # Replaying same client event_id or taken_at_ms produces identical sourceEventId across calls
        c1, _ = forward_band_dose_action(cfg, medication="维生素B族", event_id="q-42", taken_at_ms=1797275568000)
        c2, _ = forward_band_dose_action(cfg, medication="维生素B族", event_id="q-42", taken_at_ms=1797275999000)
        assert c1 == 200 and c2 == 200
        assert dose_posts[0]["sourceEventId"] == dose_posts[1]["sourceEventId"]

        c3, _ = forward_band_dose_action(cfg, medication="维生素D3", taken_at_ms=1797275568000)
        c4, _ = forward_band_dose_action(cfg, medication="维生素D3", taken_at_ms=1797275572000)
        assert c3 == 200 and c4 == 200
        assert dose_posts[2]["sourceEventId"] == dose_posts[3]["sourceEventId"]
        assert dose_posts[2]["takenAt"] == "2026-12-14T19:12:48Z"

        # Numeric event_id=0 is preserved; malformed/out-of-range/bool timestamps safely fall back to now()
        c5, _ = forward_band_dose_action(cfg, medication="维生素D3", event_id=0, taken_at_ms=999999999999999999)
        c6, _ = forward_band_dose_action(cfg, medication="维生素D3", event_id=0, taken_at_ms=True)  # type: ignore[arg-type]
        assert c5 == 200 and c6 == 200
        assert dose_posts[4]["sourceEventId"] == dose_posts[5]["sourceEventId"]
        assert not dose_posts[4]["takenAt"].startswith("1970-")
        assert not dose_posts[5]["takenAt"].startswith("1970-")
    finally:
        srv.shutdown()



