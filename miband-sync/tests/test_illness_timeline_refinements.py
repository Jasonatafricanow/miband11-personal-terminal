"""Regression tests for post-breathing onset bridge, VPN-flap outing guard,
evening/illness bed-rest recovery, afternoon-nap circadian split, and read-only
cross-scope MR-Mem illness recovery tracking."""

from __future__ import annotations

import json
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

from miband_sync.config import Config
from miband_sync.desk_coach import PC_PRESENCE_HISTORY_FILE
from miband_sync.intervention_agent import (
    detect_physiological_anomalies,
    evaluate_circadian_guardrails,
)
from miband_sync.memory_bridge import recall_recent_illness_context
from miband_sync.mobile_bridge import append_mobile_timeline_events, build_day_activity_timeline
from miband_sync.raw_store import (
    ActivityMinuteRow,
    DailySummaryRow,
    HealthRawStore,
    HrvSampleRow,
    MindfulnessSessionRow,
    SleepSessionRow,
)
from miband_sync.sleep_calibrator import detect_calibrated_boundaries

TZ = ZoneInfo("Asia/Shanghai")


def _cfg(tmp_path: Path, **overrides: Any) -> Config:
    base = Config.from_env(base_dir=tmp_path)
    vals = {
        **base.__dict__,
        "data_dir": tmp_path,
        "raw_db_path": tmp_path / "health_raw.db",
        "device_id": "miband11-test",
        "timezone": "Asia/Shanghai",
        **overrides,
    }
    return Config(**vals)


def _ms(day: str, hh: int, mm: int) -> int:
    y, m, d = (int(x) for x in day.split("-"))
    return int(datetime(y, m, d, hh, mm, tzinfo=TZ).timestamp() * 1000)


def test_post_breathing_onset_bridge_handles_elevated_illness_hr_and_cough_bump(tmp_path: Path) -> None:
    cfg = _cfg(tmp_path)
    store = HealthRawStore(cfg.raw_db_path)
    day = "2026-12-18"

    # Seed stale healthy daily RHR=58 (e.g. from afternoon nap) while acute cold raises tonight's
    # sleep HR median to 70 bpm: `hr_cap` must stay >= sleep_hr_med + 4 (74 bpm) instead of collapsing to 70!
    store.upsert_daily_summaries(
        [
            DailySummaryRow(
                cfg.device_id, day, _ms(day, 15, 0),
                2500, 58, 74, 55, 110, 97, 95, 99, 32, 18, 55, 1800, 120, 6, None, None, "test",
            )
        ]
    )

    # Breathing 21:29..21:32, screen off at 21:29, quiet sleep-level HR 67..71 from 21:35..21:41,
    # brief motionless 2-min HR bump (74, 79) at 21:42..21:43, firmware raw sleep 21:44..23:42 (med 70).
    store.upsert_mindfulness_sessions(
        [
            MindfulnessSessionRow(
                device_id=cfg.device_id,
                start_ts_ms=_ms(day, 21, 29),
                end_ts_ms=_ms(day, 21, 32),
                duration_sec=180,
                session_type="breathing",
                hr_before=82,
                hr_after=72,
                source="band_breathing",
            )
        ]
    )

    rows: list[ActivityMinuteRow] = []
    t_start = _ms(day, 21, 25)
    for idx in range(145):  # 21:25 .. 23:49
        ts = t_start + idx * 60_000
        dt = datetime.fromtimestamp(ts / 1000.0, tz=timezone.utc).astimezone(TZ)
        hhmm = dt.hour * 100 + dt.minute
        if hhmm <= 2132:
            hr = 80
        elif hhmm in (2133, 2134):
            hr = 76
        elif 2135 <= hhmm <= 2141:
            hr = 69
        elif hhmm == 2142:
            hr = 74
        elif hhmm == 2143:
            hr = 79  # brief motionless cough/turn bump during cold
        elif 2144 <= hhmm <= 2342:
            hr = 70
        else:
            hr = 82
        rows.append(
            ActivityMinuteRow(
                device_id=cfg.device_id,
                ts_ms=ts,
                local_date=day,
                steps=0,
                heart_rate=hr,
                spo2=None,
                stress=25,
                distance_cm=0,
                active_calories=0,
                energy=None,
                raw_intensity=0,
                raw_kind=7 if hhmm >= 2200 else 1,
                source="test",
                is_worn=1,
            )
        )
    store.upsert_activity_minutes(rows)

    det = detect_calibrated_boundaries(
        store,
        cfg.device_id,
        raw_start_ms=_ms(day, 21, 44),
        raw_wake_ms=_ms(day, 23, 42),
        phone_screen_off_ms=_ms(day, 21, 29),
    )
    assert det["startTsMs"] == _ms(day, 21, 35)
    assert det["onsetShiftMin"] == 9

    # Guard: if phone screen remained on until 21:40, bridge must NOT cross screen-off!
    det_guard = detect_calibrated_boundaries(
        store,
        cfg.device_id,
        raw_start_ms=_ms(day, 21, 44),
        raw_wake_ms=_ms(day, 23, 42),
        phone_screen_off_ms=_ms(day, 21, 40),
    )
    assert det_guard["startTsMs"] >= _ms(day, 21, 41)


def test_timeline_suppresses_vpn_wifi_flaps_zero_step_breaks_and_recovers_evening_bed_phone(
    tmp_path: Path, monkeypatch: Any
) -> None:
    cfg = _cfg(tmp_path)
    store = HealthRawStore(cfg.raw_db_path)
    monkeypatch.setattr(
        "miband_sync.mobile_bridge.fetch_health_connect_nutrition_bundle",
        lambda _c, days=3: {"meals": []},
    )
    day = "2026-12-18"

    # Sleep 02:03..05:24 (HR 66)
    store.upsert_sleep_sessions(
        [
            SleepSessionRow(
                device_id=cfg.device_id,
                start_ts_ms=_ms(day, 2, 3),
                wakeup_ts_ms=_ms(day, 5, 24),
                into_bed_ts_ms=_ms(day, 2, 3),
                wake_date=day,
                is_awake=0,
                total_min=201,
                deep_min=55,
                light_min=115,
                rem_min=31,
                awake_min=0,
                source="algo_calibrated",
            )
        ]
    )
    # Pre-sleep breathing 21:29..21:32
    store.upsert_mindfulness_sessions(
        [
            MindfulnessSessionRow(
                device_id=cfg.device_id,
                start_ts_ms=_ms(day, 21, 29),
                end_ts_ms=_ms(day, 21, 32),
                duration_sec=180,
                session_type="breathing",
                hr_before=80,
                hr_after=72,
                source="band_breathing",
            )
        ]
    )

    rows: list[ActivityMinuteRow] = []
    pc_lines: list[str] = []

    def _add_act(hh: int, mm: int, *, hr: int, steps: int = 0, inten: int = 0, kind: int = 1) -> None:
        rows.append(
            ActivityMinuteRow(
                device_id=cfg.device_id,
                ts_ms=_ms(day, hh, mm),
                local_date=day,
                steps=steps,
                heart_rate=hr,
                spo2=97,
                stress=30,
                distance_cm=0,
                active_calories=0,
                energy=None,
                raw_intensity=inten,
                raw_kind=kind,
                source="test",
                is_worn=1,
            )
        )

    for m in range(123, 324):
        _add_act(m // 60, m % 60, hr=66, kind=7)
    # 07:30..09:30 active desk work (HR 79)
    for m in range(450, 570):
        _add_act(m // 60, m % 60, hr=79, inten=1 if m % 4 == 0 else 0)
        pc_lines.append(json.dumps({"ts": _ms(day, m // 60, m % 60) / 1000.0, "active": True, "locked": False, "idleSec": 15}))
    # 18:35..19:02 active desk work (HR 75)
    for m in range(1115, 1143):
        _add_act(m // 60, m % 60, hr=75, inten=0)
        pc_lines.append(json.dumps({"ts": _ms(day, m // 60, m % 60) / 1000.0, "active": True, "locked": False, "idleSec": 15}))
    # 19:03..19:59 dinner at home (60 steps total, HR 90)
    for m in range(1143, 1200):
        _add_act(m // 60, m % 60, hr=90, steps=12 if m in (1150, 1155, 1165, 1175, 1185) else 0, inten=1 if m % 5 == 0 else 0)
    # 20:00..20:30 quiet rest in bed (0 steps, HR 78, int=0.2)
    for m in range(1200, 1230):
        _add_act(m // 60, m % 60, hr=78, inten=1 if m % 5 == 0 else 0)
    # 20:40..21:29 lying in bed scrolling phone with cold-elevated HR 77 (0 steps, int=0.2)
    for m in range(1240, 1289):
        _add_act(m // 60, m % 60, hr=77, inten=1 if m % 5 == 0 else 0)

    store.upsert_activity_minutes(rows)
    (tmp_path / PC_PRESENCE_HISTORY_FILE).write_text("\n".join(pc_lines) + "\n", encoding="utf-8")

    # Inject bare VPN/Tailscale Wi-Fi toggle flaps + phone screen ON during 20:49..21:29
    append_mobile_timeline_events(
        cfg,
        [
            {"tsMs": _ms(day, 7, 53), "kind": "wifi_home_exit", "label": "离开家"},
            {"tsMs": _ms(day, 8, 16), "kind": "wifi_home_enter", "label": "回到家"},
            {"tsMs": _ms(day, 18, 35), "kind": "wifi_home_exit", "label": "离开家"},
            {"tsMs": _ms(day, 20, 40), "kind": "wifi_home_enter", "label": "回到家"},
            {"tsMs": _ms(day, 20, 49), "kind": "phone_screen_on", "label": "screen"},
            {"tsMs": _ms(day, 21, 29), "kind": "phone_screen_off", "label": "screen"},
        ],
    )

    # Inject zero-step `pc_away_break` entries into desk_coach_state.json -> must NOT slice desk_work!
    (tmp_path / "desk_coach_state.json").write_text(
        json.dumps(
            {
                "breakLog": [
                    {"ts": _ms(day, 8, 10) / 1000.0, "source": "pc_away_break"},
                    {"ts": _ms(day, 8, 35) / 1000.0, "source": "pc_away_break"},
                ]
            }
        ),
        encoding="utf-8",
    )

    tl = build_day_activity_timeline(store, cfg, date_str=day)
    outings = [s for s in tl["segments"] if s["kind"] == "outing"]
    breaks = [s for s in tl["segments"] if s["kind"] == "desk_break"]
    beds = [s for s in tl["segments"] if s["kind"] == "bed_rest"]

    assert outings == [], f"VPN/Wi-Fi flaps leaked into outings: {outings}"
    assert breaks == [], f"Zero-step pc_away_break leaked into desk_break: {breaks}"
    assert any(b["start"] == "20:00" and b["end"] == "20:30" for b in beds), beds
    bed_phone = next((b for b in beds if b["start"] == "20:40"), None)
    assert bed_phone is not None, beds
    assert bed_phone["restSubKind"] == "bed_phone"
    assert "卧床刷手机" in bed_phone["title"]
    assert bed_phone["phoneScreenMin"] >= 39


def test_circadian_afternoon_nap_split_and_illness_modulation(tmp_path: Path) -> None:
    cfg = _cfg(tmp_path)
    store = HealthRawStore(cfg.raw_db_path)
    day = "2026-12-18"

    # Short morning main sleep (02:03..05:24) + long afternoon nap (13:36..15:40, 124m)
    store.upsert_sleep_sessions(
        [
            SleepSessionRow(
                device_id=cfg.device_id,
                start_ts_ms=_ms(day, 2, 3),
                wakeup_ts_ms=_ms(day, 5, 24),
                into_bed_ts_ms=_ms(day, 2, 3),
                wake_date=day,
                is_awake=0,
                total_min=201,
                deep_min=55,
                light_min=115,
                rem_min=31,
                awake_min=0,
                source="test",
            ),
            SleepSessionRow(
                device_id=cfg.device_id,
                start_ts_ms=_ms(day, 13, 36),
                wakeup_ts_ms=_ms(day, 15, 40),
                into_bed_ts_ms=_ms(day, 13, 36),
                wake_date=day,
                is_awake=0,
                total_min=124,
                deep_min=30,
                light_min=75,
                rem_min=19,
                awake_min=0,
                source="test",
            ),
        ]
    )

    now_1800 = datetime(2026, 12, 18, 18, 0, tzinfo=TZ).timestamp()
    healthy_circ = evaluate_circadian_guardrails(
        store, cfg, as_of_date=day, now_ts=now_1800, illness_active=False
    )
    h_codes = {s["code"]: s for s in healthy_circ["activeSignals"]}
    assert "post_allnighter_noon_guard" not in h_codes
    assert "excessive_afternoon_nap" in h_codes
    assert h_codes["excessive_afternoon_nap"]["severity"] == "high"
    assert h_codes["excessive_afternoon_nap"]["illnessModulated"] is False

    sick_circ = evaluate_circadian_guardrails(
        store, cfg, as_of_date=day, now_ts=now_1800, illness_active=True
    )
    s_nap = next(s for s in sick_circ["activeSignals"] if s["code"] == "excessive_afternoon_nap")
    assert s_nap["severity"] == "low"
    assert s_nap["illnessModulated"] is True
    assert "恢复期" in s_nap["evidence"]


class _FakeMrMemClient:
    def __init__(self, hits: list[dict[str, Any]]) -> None:
        self._hits = hits
        self.write_called = False

    def search(self, query: str, **kwargs: Any) -> dict[str, Any]:
        return {
            "ok": True,
            "status": 200,
            "userId": "demo:assistant",
            "scope": "",
            "abstained": False,
            "hitCount": len(self._hits),
            "hits": self._hits,
            "standing": [],
        }

    def add_episode(self, **kwargs: Any) -> dict[str, Any]:
        self.write_called = True
        return {"ok": False}


def test_cross_scope_readonly_illness_recall_and_recovery_tracker(tmp_path: Path) -> None:
    cfg = _cfg(tmp_path)
    store = HealthRawStore(cfg.raw_db_path)

    # Seed 4 prior healthy baseline days (HRV ~56ms, RHR ~58bpm) + acute illness day (HRV 37ms, sleep HR 70)
    for d in (14, 15, 16, 17):
        d_s = f"2026-12-{d:02d}"
        st = _ms(d_s, 1, 30)
        wk = _ms(d_s, 8, 0)
        store.upsert_sleep_sessions(
            [
                SleepSessionRow(
                    device_id=cfg.device_id,
                    start_ts_ms=st,
                    wakeup_ts_ms=wk,
                    into_bed_ts_ms=st,
                    wake_date=d_s,
                    is_awake=0,
                    total_min=390,
                    deep_min=90,
                    light_min=220,
                    rem_min=80,
                    awake_min=0,
                    hrv_avg=56,
                    hrv_min=42,
                    hrv_max=72,
                    source="test",
                )
            ]
        )
        store.upsert_hrv_samples([HrvSampleRow(cfg.device_id, st + 600_000, d_s, 56, "test")])
        store.upsert_activity_minutes(
            [
                ActivityMinuteRow(cfg.device_id, st + i * 60_000, d_s, 0, 60, 98, 22, 0, 0, None, 0, 7, "test", is_worn=1)
                for i in range(60)
            ]
        )

    day = "2026-12-18"
    st_ill = _ms(day, 21, 35)
    wk_ill = _ms(day, 23, 42)
    store.upsert_sleep_sessions(
        [
            SleepSessionRow(
                device_id=cfg.device_id,
                start_ts_ms=st_ill,
                wakeup_ts_ms=wk_ill,
                into_bed_ts_ms=st_ill,
                wake_date=day,
                is_awake=0,
                total_min=127,
                deep_min=25,
                light_min=80,
                rem_min=22,
                awake_min=0,
                hrv_avg=37,
                hrv_min=24,
                hrv_max=46,
                source="test",
            )
        ]
    )
    store.upsert_hrv_samples([HrvSampleRow(cfg.device_id, st_ill + 600_000, day, 37, "test")])
    store.upsert_activity_minutes(
        [
            ActivityMinuteRow(cfg.device_id, st_ill + i * 60_000, day, 0, 70, 95, 28, 0, 0, None, 0, 7, "test", is_worn=1)
            for i in range(60)
        ]
    )
    (tmp_path / "water_state.json").write_text(json.dumps({"count": 1, "target": 8}), encoding="utf-8")

    filler_hits = [
        {"id": f"fill:{i}", "kind": "summary", "timestamp": "2026-12-12T08:00:00Z", "text": f"日常工作讨论记录 #{i}"}
        for i in range(160)
    ]
    fake_mm = _FakeMrMemClient(
        filler_hits
        + [
            # Fiction noise must be filtered out
            {"id": "n1", "kind": "summary", "timestamp": "2026-12-18T02:00:00Z", "text": "讨论生病彩蛋剧情走向"},
            # Duplicate morning timestamps collapse into 1 mention and infer onset = 2026-12-17 ("昨晚起")
            {"id": "s1", "kind": "summary", "timestamp": "2026-12-17T21:31:46Z", "text": "用户反馈昨晚起轻微感冒流鼻涕且头脑昏沉"},
            {"id": "s2", "kind": "summary", "timestamp": "2026-12-17T21:33:50Z", "text": "用户反馈昨晚起轻微感冒流鼻涕且头脑昏沉"},
            {"id": "s3", "kind": "summary", "timestamp": "2026-12-18T13:27:33Z", "text": "用户睡前因感冒吃药犯困准备早点入睡"},
        ]
    )
    ctx = recall_recent_illness_context(cfg, as_of_date=day, client=fake_mm, use_cache=False)
    assert fake_mm.write_called is False
    assert ctx["active"] is True
    assert ctx["onsetDate"] == "2026-12-17"
    assert ctx["daysSinceOnset"] == 2
    assert "感冒" in ctx["symptoms"] and "流鼻涕/鼻塞" in ctx["symptoms"] and ctx["medicationMentioned"] is True
    assert ctx["mentionCount"] == 2  # deduped cleanly!

    det = detect_physiological_anomalies(
        store, cfg, as_of_date=day, now_ts=datetime(2026, 12, 18, 23, 50, tzinfo=TZ).timestamp(), illness_context_override=ctx
    )
    ir = det["illnessRecovery"]
    assert ir["active"] is True
    assert ir["recoveryStage"] == "acute_flare"
    assert ir["vitals"]["latestSleepHrvMs"] == 37
    assert ir["vitals"]["latestSleepHrBpm"] == 70.0
    assert ir["vitals"]["waterCount"] == 1
    assert any(a["code"] == "illness_recovery_watch" for a in det["anomalies"])

    # Once a later recovery mention arrives, status flips cleanly to resolved!
    fake_mm_done = _FakeMrMemClient(
        [
            {"id": "s1", "kind": "summary", "timestamp": "2026-12-17T21:31:46Z", "text": "用户反馈昨晚起轻微感冒流鼻涕"},
            {"id": "r1", "kind": "summary", "timestamp": "2026-12-21T04:00:00Z", "text": "用户反馈感冒好了，已经恢复正常"},
        ]
    )
    ctx_done = recall_recent_illness_context(cfg, as_of_date="2026-12-21", client=fake_mm_done, use_cache=False)
    assert ctx_done["active"] is False
    assert ctx_done["status"] == "resolved"
