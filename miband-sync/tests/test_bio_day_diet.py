"""Tests for sleep-linked biological-day diet carryover and always-on last-meal timer."""

from __future__ import annotations

from dataclasses import replace
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from miband_sync import band_bridge
from miband_sync.config import Config
from miband_sync.raw_store import HealthRawStore, SleepSessionRow


def _make_sleep_row(start_iso: str, end_iso: str, wake_date: str, total_min: int, deep_min: int = 60, rem_min: int = 40) -> SleepSessionRow:
    s_ms = int(datetime.fromisoformat(start_iso).timestamp() * 1000)
    e_ms = int(datetime.fromisoformat(end_iso).timestamp() * 1000)
    return SleepSessionRow(
        device_id="miband11-test",
        start_ts_ms=s_ms,
        wakeup_ts_ms=e_ms,
        into_bed_ts_ms=s_ms,
        wake_date=wake_date,
        is_awake=0,
        total_min=total_min,
        deep_min=deep_min,
        light_min=max(0, total_min - deep_min - rem_min),
        rem_min=rem_min,
        awake_min=10,
        source="nas_ble",
    )


def test_cross_midnight_biological_day_keeps_all_meals_and_last_meal_ago(tmp_path: Path, monkeypatch: Any) -> None:
    cfg = replace(
        Config.from_env(tmp_path),
        device_id="miband11-test",
        nutrition_member_id="jason",
        nutrition_webhook_url="http://127.0.0.1:3456/api/health-webhook",
    )
    store = HealthRawStore(cfg.raw_db_path)
    # Main sleep woke up on 2026-12-15 09:57+08:00; user is still awake on 2026-12-16 05:05+08:00
    store.upsert_sleep_sessions(
        [
            _make_sleep_row("2026-12-14T06:54:00+08:00", "2026-12-14T11:00:00+08:00", "2026-12-14", 210),
            _make_sleep_row("2026-12-15T06:29:00+08:00", "2026-12-15T09:57:00+08:00", "2026-12-15", 181),
        ]
    )

    fixed_now = datetime(2026, 12, 15, 21, 5, 0, tzinfo=timezone.utc)  # 2026-12-16 05:05+08:00

    class _FakeDateTime(datetime):
        @classmethod
        def now(cls, tz=None):  # type: ignore[override]
            return fixed_now if tz is None else fixed_now.astimezone(tz)

    monkeypatch.setattr(band_bridge, "datetime", _FakeDateTime)

    snap_payload = {
        "date": "2026-12-16",
        "today": {"date": "2026-12-16", "carb_level": "standard", "intake_kcal": 0},
        "meals": [],
        "history": [
            {"date": "2026-12-15", "carb_level": "standard", "intake_kcal": 1245, "p_g": 57.5, "c_g": 143.5, "f_g": 49.0},
            {"date": "2026-12-16", "carb_level": "standard", "intake_kcal": 0, "p_g": 0, "c_g": 0, "f_g": 0},
        ],
        "supplements": [],
        "profile": {"weight_kg": 70.0},
    }
    hh_payload = {
        "members": [
            {
                "memberId": "jason",
                "nutrition": {
                    "targets": {"kcal": 2251, "p": 197, "c": 197, "f": 75},
                    "remaining": {"kcal": 2251, "p": 197, "c": 197, "f": 75},
                },
                "latest": {"weightTrendKg": 70.0},
            }
        ]
    }
    meals_1215 = {
        "ok": True,
        "date": "2026-12-15",
        "intakeKcal": 1245,
        "proteinG": 57.5,
        "carbG": 143.5,
        "fatG": 49.0,
        "meals": [
            {"slot": "午餐", "name": "金枪鱼火腿芝士三明治", "weight_g": 70, "kcal": 178, "created_at": "2026-12-15T05:56:42Z"},
            {"slot": "午餐", "name": "成员B炒的白菜蛋炒饭", "weight_g": 188, "kcal": 281, "created_at": "2026-12-15T06:10:00Z"},
            {"slot": "晚餐", "name": "白木耳炒五花肉+蒜泥菜心白胡椒泡饭", "weight_g": 420, "kcal": 475, "created_at": "2026-12-15T14:37:53Z"},
            {"slot": "加餐", "name": "外卖清汤瘦肉丸（一大碗）", "weight_g": 220, "kcal": 312, "created_at": "2026-12-15T19:50:02Z"},
        ],
    }

    def fake_get(url: str, timeout: float = 4.0):
        if url.endswith("/api/snapshot"):
            return snap_payload
        if url.endswith("/api/household"):
            return hh_payload
        if url.endswith("/api/session"):
            return {"csrfToken": "tok"}
        return {}

    def fake_post(url: str, payload: dict[str, Any], headers=None, timeout: float = 4.0):
        assert payload["tool"] == "get_meal_history"
        if payload["args"]["date"] == "2026-12-15":
            return meals_1215
        return {"ok": True, "meals": []}

    monkeypatch.setattr(band_bridge, "_get_json", fake_get)
    monkeypatch.setattr(band_bridge, "_post_json", fake_post)

    res = band_bridge.build_band_summary(store, cfg)
    diet = res["diet"]
    assert res["cycle"]["resetCalendarDate"] == "2026-12-15"
    assert diet["date"] == "2026-12-15"
    assert diet["mealsScope"] == "today"
    assert diet["intakeKcal"] == 1245
    assert diet["remKcal"] == 2251 - 1245
    assert diet["remP"] == round(197 - 57.5)
    assert len(diet["meals"]) == 4
    # Newest first: 瘦肉丸 -> 泡饭 -> 蛋炒饭 -> 三明治
    assert diet["meals"][0]["slot"] == "加餐"
    assert "瘦肉丸" in diet["meals"][0]["name"]
    assert diet["meals"][1]["slot"] == "晚餐"
    assert "白木耳" in diet["meals"][1]["name"]
    # Always exposes elapsed since last meal even in today mode
    assert diet["lastMealTs"] == int(datetime(2026, 12, 15, 19, 50, 2, tzinfo=timezone.utc).timestamp())
    assert diet["lastMealAgo"] == "1时14分前"
    assert diet["lastMealSlot"] == "加餐"

    # Compact RPK wire payload must stay strictly under Band 11's 2KB interconnect limit
    import json

    compact = band_bridge.compact_summary_for_rpk(res, max_bytes=1750)
    wire = json.dumps(compact, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    assert len(wire) <= 1750
    assert len(compact["diet"]["meals"]) == 4
    assert compact["diet"]["intakeKcal"] == 1245
    assert compact["diet"]["lastMealTs"] == diet["lastMealTs"]
