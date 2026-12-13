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
                        "profile": {"ewma_weight_kg": 71.4},
                        "today": {"date": "2026-12-12", "carb_level": "low", "is_training_day": 0, "intake_kcal": 535},
                        "meals": [{"slot": "午餐", "name": "熟白米饭", "weight_g": 170}],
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
                                "latest": {"weightTrendKg": 71.4, "sleepHours": 5.4, "sleepDate": "2026-12-11"},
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
            statebar_subject_id="xiyue-user",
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
