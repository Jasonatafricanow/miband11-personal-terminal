"""Compact Football Readiness bridge for Mi Band 11 QuickApp (com.jason.football) and NAS Web UI.

Shares a single SQLite source of truth (<data_dir>/football.db) alongside read-only HealthRawStore
(<data_dir>/health_raw.db) and auto-scans <data_dir>/football_inbox/ for dropped .gpx files.
"""

from __future__ import annotations

import json
import logging
import statistics
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from .aggregator import aggregate_day
from .config import Config
from .football_store import FootballStore, compute_28d_load_trend, scan_football_inbox
from .raw_store import HealthRawStore

logger = logging.getLogger("miband_sync.football_bridge")

COLD_START_MIN = 5


def get_football_store(config: Config) -> FootballStore:
    db_path = config.data_dir / "football.db"
    fb = FootballStore(db_path)
    # One-time migration from legacy football_tests.json if present
    legacy = config.data_dir / "football_tests.json"
    if legacy.is_file():
        try:
            arr = json.loads(legacy.read_text(encoding="utf-8"))
            if isinstance(arr, list):
                for item in arr:
                    if isinstance(item, dict) and item.get("ts"):
                        fb.save_sprint_test(item, tz=config.tzinfo)
            legacy.rename(config.data_dir / "football_tests.json.migrated")
        except Exception as exc:
            logger.warning("Legacy football_tests.json migration skipped: %s", exc)
    return fb


def _perf_score(t: dict[str, Any]) -> float:
    r1 = float(t.get("r1Dur") or 6.2)
    r2 = float(t.get("r2Dur") or r1)
    best_dur = max(3.0, min(r1, r2))
    peak_g = max(float(t.get("r1PeakG") or 0.0), float(t.get("r2PeakG") or 0.0))
    ret = min(1.05, r1 / max(0.5, r2))
    return (30.0 / best_dur) * 0.55 + min(5.0, peak_g) * 0.30 + ret * 1.5


def save_football_sprint_test(config: Config, payload: dict[str, Any]) -> dict[str, Any]:
    """Persist a wrist-recorded 15m shuttle sprint test (including IMU waveform trace) into football.db."""
    fb = get_football_store(config)
    return fb.save_sprint_test(payload, tz=config.tzinfo)


def build_football_dashboard_data(store: HealthRawStore, config: Config) -> dict[str, Any]:
    """Assemble full structured dataset for the Porcelain Light NAS Web Console."""
    fb = get_football_store(config)
    scan_football_inbox(config.data_dir / "football_inbox", fb, tz=config.tzinfo)

    now_local = datetime.now(timezone.utc).astimezone(config.tzinfo)
    dates = store.list_all_dates(device_id=config.device_id)
    latest_day = aggregate_day(store, dates[-1], device_id=config.device_id, tz=config.tzinfo) if dates else None

    rec_history: list[dict[str, Any]] = []
    rhr_vals: list[int] = []
    for d in dates[-14:]:
        rec = aggregate_day(store, d, device_id=config.device_id, tz=config.tzinfo)
        if rec.rhr_bpm is not None:
            rhr_vals.append(rec.rhr_bpm)
        rec_history.append(
            {
                "date": d,
                "sleepH": rec.sleep_hours,
                "deepPct": rec.deep_sleep_pct,
                "rhr": rec.rhr_bpm,
                "steps": rec.steps,
            }
        )
    rhr_base = round(sum(rhr_vals) / len(rhr_vals), 1) if rhr_vals else None

    sleep_h = latest_day.sleep_hours if latest_day else None
    deep_pct = latest_day.deep_sleep_pct if latest_day else None
    rhr = latest_day.rhr_bpm if latest_day else None

    weak: list[str] = []
    good: list[str] = []
    if sleep_h is not None:
        if sleep_h < 6.2:
            weak.append(f"睡{sleep_h:.1f}h偏短")
        elif sleep_h >= 7.2:
            good.append(f"睡{sleep_h:.1f}h")
    if deep_pct is not None and deep_pct < 16.0:
        weak.append(f"深睡{deep_pct:.0f}%偏低")
    if rhr is not None and rhr_base is not None:
        if rhr - rhr_base >= 4.0:
            weak.append(f"静息心率+{rhr - rhr_base:.0f}")
        elif rhr - rhr_base <= 1.0:
            good.append(f"静息{rhr}")

    if sleep_h is None and rhr is None:
        rec_tag = "待同步"
        rec_sub = "佩戴手环睡眠后更新"
    elif len(weak) >= 2:
        rec_tag = "恢复偏弱"
        rec_sub = " · ".join(weak[:2])
    elif len(weak) == 1:
        rec_tag = "恢复一般"
        rec_sub = " · ".join((weak + good)[:2])
    else:
        rec_tag = "恢复充分"
        rec_sub = " · ".join(good[:2]) if good else f"睡{sleep_h or '--'}h · 心率{rhr or '--'}"

    tests = fb.list_sprint_tests(limit=60)
    n_tests = len(tests)
    if n_tests == 0:
        pre = {
            "coldStart": True,
            "readyIndex": None,
            "readyStr": f"0/{COLD_START_MIN}",
            "progress": "冷启动",
            "status": "待首测",
            "deltaPct": None,
            "recTag": rec_tag,
            "recSub": rec_sub,
            "diag": f"在手环打开「足球状态」跑 5 次 15m 折返后自动解锁个人基线。当前恢复：{rec_tag}（{rec_sub}）。",
        }
    elif n_tests < COLD_START_MIN:
        last = tests[-1]
        r1, r2 = float(last["r1Dur"]), float(last["r2Dur"])
        ret = float(last["retentionPct"])
        pre = {
            "coldStart": True,
            "readyIndex": None,
            "readyStr": f"{n_tests}/{COLD_START_MIN}",
            "progress": "建档中",
            "status": f"{r1:.1f}s/{r2:.1f}s 保{ret:.0f}%",
            "deltaPct": None,
            "recTag": rec_tag,
            "recSub": rec_sub,
            "diag": f"已入库 {n_tests}/5 次手环 50Hz 实测，完成后解锁个人准备度百分比。当前恢复：{rec_tag}（{rec_sub}）。",
        }
    else:
        hist_scores = [_perf_score(x) for x in tests[:-1][-10:]]
        base = statistics.median(hist_scores) if hist_scores else _perf_score(tests[-1])
        cur = _perf_score(tests[-1])
        delta_pct = round(100.0 * (cur - base) / max(0.01, base), 1)
        ready_idx = int(max(55, min(100, round(88.0 + delta_pct * 1.4))))
        status = (
            "状态在线"
            if delta_pct >= 1.5
            else ("状态正常" if delta_pct >= -3.0 else "启动偏沉")
        )
        diag = (
            f"主动启动较个人基线 {delta_pct:+.1f}%，{rec_tag}（{rec_sub}）。"
            + ("下半场注意体能分配。" if rec_tag == "恢复偏弱" else "可按正常节奏投入。")
        )
        pre = {
            "coldStart": False,
            "readyIndex": ready_idx,
            "readyStr": f"{ready_idx}%",
            "progress": f"基线{n_tests}次",
            "status": status,
            "deltaPct": delta_pct,
            "recTag": rec_tag,
            "recSub": rec_sub,
            "diag": diag,
        }

    matches = fb.list_matches(limit=60)
    load_trend = compute_28d_load_trend(matches, tz=config.tzinfo)

    return {
        "ok": True,
        "updatedAt": now_local.strftime("%H:%M"),
        "today": now_local.strftime("%Y-%m-%d"),
        "pre": pre,
        "tests": list(reversed(tests[-20:])),
        "matches": matches,
        "loadTrend": load_trend,
        "recovery": {
            "date": latest_day.day_date if latest_day else "--",
            "sleepH": round(sleep_h, 1) if sleep_h is not None else None,
            "deepPct": round(deep_pct, 1) if deep_pct is not None else None,
            "rhr": rhr,
            "rhrBase": rhr_base,
            "history": rec_history,
        },
        "inboxDir": str(config.data_dir / "football_inbox"),
    }


def build_football_summary(store: HealthRawStore, config: Config, *, action_result: str = "") -> dict[str, Any]:
    """Assemble compact (<1.2 KB) Football Readiness JSON payload for Mi Band 11 QuickApp."""
    dash = build_football_dashboard_data(store, config)
    pre = dash["pre"]
    matches = dash["matches"]
    lt = dash["loadTrend"]
    rec = dash["recovery"]

    if matches:
        m = matches[0]
        tag = "手环心率" if m["source"] == "miband11_hr" else ("GPX实录" if m["source"] == "gpx_upload" else "手动记录")
        spd_part = f"{m['max_spd_kmh']:.1f}km/h" if m.get("max_spd_kmh") is not None else "无GPS"
        if m.get("peak_accel_mps2"):
            spd_part += f"·{m['peak_accel_mps2']:.1f}m/s²"
        match_out = {
            "date": m["date"][5:],
            "tag": tag,
            "title": m["title"][:12],
            "burnout": int(m["burnout"]),
            "activeMin": int(round(m["moving_min"] if m.get("moving_min") is not None else m["active_min"])),
            "distKm": f"{m['dist_km']:.2f}" if m.get("dist_km") is not None else "--",
            "hsrM": m["hsr_m"] if m.get("hsr_m") is not None else "--",
            "sprints": m["sprints"] if m.get("sprints") is not None else "--",
            "dropPct": int(round(m["drop_pct"])) if m.get("drop_pct") is not None else 0,
            "avgHr": m["avg_hr"] if m.get("avg_hr") is not None else "--",
            "maxHr": m["max_hr"] if m.get("max_hr") is not None else "--",
            "accels": m["accels"] if m.get("accels") is not None else "--",
            "decels": m["decels"] if m.get("decels") is not None else "--",
            "maxSpd": spd_part,
            "conf": f"覆盖{m['coverage_pct']:.0f}%" if m.get("coverage_pct") is not None else m["conf_level"],
            "summary": m["summary"],
        }
        load_out = {
            "ratio": f"{lt['ratio']:.2f}",
            "label": lt["label"],
            "expl": lt["expl"],
            "cardio": f"{m['cardio_load']:.0f}",
            "mech": f"{m['mech_load']:.0f}",
        }
    else:
        match_out = {
            "date": "示例",
            "tag": "原型示例",
            "title": "待导入真实球赛",
            "burnout": 85,
            "activeMin": 88,
            "distKm": "4.80",
            "hsrM": 779,
            "sprints": 19,
            "dropPct": 24,
            "avgHr": 141,
            "maxHr": 165,
            "accels": 82,
            "decels": 68,
            "maxSpd": "25.7km/h",
            "conf": "示例",
            "summary": "打开 NAS 网页端上传 GPX 或一键补录手环心率球赛后，此处自动切为你的真实数据。",
        }
        load_out = {
            "ratio": "1.00",
            "label": "暂无真实球赛",
            "expl": "在 NAS 足球看板上传 GPX 或补录一场球，自动统计 28 天心肺/机械负荷常态。",
            "cardio": "--",
            "mech": "--",
        }

    out: dict[str, Any] = {
        "ok": True,
        "updatedAt": dash["updatedAt"],
        "pre": {
            "readyStr": pre["readyStr"],
            "progress": pre["progress"],
            "status": pre["status"],
            "recTag": pre["recTag"],
            "recSub": pre["recSub"],
            "diag": pre["diag"],
        },
        "match": match_out,
        "load": load_out,
        "rec": {
            "sleepH": f"{rec['sleepH']:.1f}" if rec["sleepH"] is not None else "--",
            "deepPct": f"{rec['deepPct']:.0f}" if rec["deepPct"] is not None else "--",
            "rhr": str(rec["rhr"]) if rec["rhr"] is not None else "--",
        },
    }
    if action_result:
        out["actionResult"] = action_result
    return out
