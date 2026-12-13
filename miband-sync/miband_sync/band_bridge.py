"""Compact 4-module Band Bridge (diet, recipes, supplements, sleep) for Mi Band 11 Vela .rpk.

Pulls live data from local nutrition-tracker-mcp (http://127.0.0.1:3456) and merges it with
high-granularity sleep/vitals from HealthRawStore into a compact JSON payload (< 2 KB) ideal
for BLE RpkMessage (@system.interconnect) and HTTP preview.
"""

from __future__ import annotations

import hashlib
import json
import urllib.error
import urllib.request
from datetime import datetime, timezone
from typing import Any

from .aggregator import aggregate_day
from .config import Config
from .raw_store import HealthRawStore


def _get_json(url: str, timeout: float = 4.0) -> Any | None:
    req = urllib.request.Request(url, headers={"Accept": "application/json"}, method="GET")
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return json.loads(resp.read().decode("utf-8"))
    except (urllib.error.URLError, urllib.error.HTTPError, json.JSONDecodeError, OSError):
        return None


def _nutrition_base_url(config: Config) -> str:
    url = config.nutrition_webhook_url.rstrip("/")
    if url.endswith("/api/health-webhook"):
        return url[: -len("/api/health-webhook")]
    return url


def _short_name(name: str, limit: int = 12) -> str:
    s = (name or "").strip()
    for sep in ("（", "("):
        if sep in s:
            s = s.split(sep, 1)[0].strip()
    return s[:limit]


def build_band_summary(
    store: HealthRawStore,
    config: Config,
    *,
    nutrition_base_url: str | None = None,
) -> dict[str, Any]:
    """Assemble compact 4-tab payload: diet, recipes, supplements, sleep."""
    base = (nutrition_base_url or _nutrition_base_url(config)).rstrip("/")
    snap_raw = _get_json(f"{base}/api/snapshot")
    hh_raw = _get_json(f"{base}/api/household")
    kitchen_raw = _get_json(f"{base}/api/household?view=kitchen")
    meds_raw = _get_json(f"{base}/api/household?view=meds")
    nutrition_online = snap_raw is not None or hh_raw is not None
    snap = snap_raw or {}
    hh = hh_raw or {}
    kitchen = kitchen_raw or {}
    meds = meds_raw or {}

    owner_member: dict[str, Any] = {}
    for m in hh.get("members") or []:
        if m.get("memberId") == config.nutrition_member_id:
            owner_member = m
            break

    now_local = datetime.now(timezone.utc).astimezone(config.tzinfo)
    today_str = snap.get("date") or now_local.strftime("%Y-%m-%d")

    # 1. Diet (饮食)
    today_row = snap.get("today") or {}
    nut = owner_member.get("nutrition") or {}
    rem = nut.get("remaining") or {}
    tgt = nut.get("targets") or {}
    meals_raw = snap.get("meals") or []
    meals_compact = [
        {
            "slot": m.get("slot") or "",
            "name": _short_name(str(m.get("name") or ""), 10),
            "g": m.get("weight_g"),
        }
        for m in meals_raw[:5]
    ]
    carb_map = {"low": "低碳", "medium": "中碳", "high": "高碳"}
    diet = {
        "date": today_str,
        "carb": carb_map.get(str(today_row.get("carb_level") or nut.get("carbLevel") or ""), "常规"),
        "train": bool(today_row.get("is_training_day") or nut.get("training")),
        "intakeKcal": int(round(today_row["intake_kcal"])) if today_row.get("intake_kcal") is not None else None,
        "remKcal": rem.get("kcal"),
        "targetKcal": tgt.get("kcal"),
        "remP": rem.get("p"),
        "remC": rem.get("c"),
        "remF": rem.get("f"),
        "targetP": tgt.get("p"),
        "targetC": tgt.get("c"),
        "targetF": tgt.get("f"),
        "meals": meals_compact,
    }

    # 2. Recipes (菜谱)
    open_menus = kitchen.get("openMenus") or []
    cookbook = kitchen.get("cookbook") or []
    recent_dishes = kitchen.get("recentDishes") or []
    recipes = {
        "menus": [
            {
                "id": m.get("menuId") or m.get("id") or "",
                "title": _short_name(str(m.get("title") or m.get("name") or "待做菜单"), 14),
                "dishes": [_short_name(str(d.get("name") if isinstance(d, dict) else d), 12) for d in (m.get("dishes") or [])[:4]],
            }
            for m in open_menus[:3]
        ],
        "cookbook": [
            {
                "id": r.get("recipeId") or "",
                "name": _short_name(str(r.get("name") or ""), 12),
                "kind": r.get("kind") or "",
            }
            for r in cookbook[:8]
        ],
        "recent": [
            {
                "name": _short_name(str(d.get("name") or ""), 12),
                "date": str(d.get("date") or "")[-5:],
            }
            for d in recent_dishes[:4]
        ],
    }

    # 3. Supplements & Meds (补剂 — deduplicate cabinet items linked via medicationId or alias!)
    def _norm_key(text: str) -> str:
        s = _short_name(text, 32).lower()
        return "".join(ch for ch in s if ch.isalnum() or "\u4e00" <= ch <= "\u9fff")

    recent_by_med = {
        str(r.get("medication") or ""): r
        for r in (meds.get("recent") or [])
        if r.get("memberId") == config.nutrition_member_id
    }
    cabinet_by_id = {
        str(c.get("id") or ""): c
        for c in (meds.get("cabinet") or [])
        if c.get("id")
    }

    supps_out: list[dict[str, Any]] = []
    seen_med_ids: set[str] = set()
    seen_keys: set[str] = set()
    for s in snap.get("supplements") or []:
        if s.get("muted"):
            continue
        med_id = str(s.get("medicationId") or "").strip()
        if med_id:
            seen_med_ids.add(med_id)
        name_raw = str(s.get("name") or "")
        seen_keys.add(_norm_key(name_raw))
        for al in s.get("aliases") or []:
            seen_keys.add(_norm_key(str(al)))
        taken = bool(s.get("taken"))
        if not taken and med_id and med_id in cabinet_by_id:
            cab_name = str(cabinet_by_id[med_id].get("name") or "")
            if int((recent_by_med.get(cab_name) or {}).get("dosesLast24h") or 0) > 0:
                taken = True
        supps_out.append(
            {
                "id": str(s.get("id") or ""),
                "name": _short_name(name_raw, 10),
                "fullName": name_raw,
                "dose": str(s.get("dose") or ""),
                "timing": _short_name(str(s.get("timing") or ""), 8),
                "taken": taken,
                "kind": "supp",
            }
        )

    for c in meds.get("cabinet") or []:
        if not c.get("active", True):
            continue
        for_members = c.get("forMembers") or []
        if for_members and config.nutrition_member_id not in for_members:
            continue
        cid = str(c.get("id") or "").strip()
        full_name = str(c.get("name") or "")
        # Skip cabinet entries already represented by a linked/matching supplement
        if cid and cid in seen_med_ids:
            continue
        cand_keys = {_norm_key(full_name)} | {_norm_key(str(al)) for al in (c.get("aliases") or [])}
        cand_keys.discard("")
        if cand_keys & seen_keys:
            continue
        seen_keys.update(cand_keys)
        rec_info = recent_by_med.get(full_name) or {}
        taken_today = int(rec_info.get("dosesLast24h") or 0) > 0
        supps_out.append(
            {
                "id": cid,
                "name": _short_name(full_name, 10),
                "fullName": full_name,
                "dose": "1份",
                "timing": "每日",
                "taken": taken_today,
                "kind": "med",
            }
        )

    # 4. Sleep & Vitals (睡眠)
    dates = store.list_all_dates(device_id=config.device_id)
    latest_raw = (
        aggregate_day(store, dates[-1], device_id=config.device_id, tz=config.tzinfo)
        if dates
        else None
    )
    latest_hh = owner_member.get("latest") or {}
    sleep_hours = (
        latest_raw.sleep_hours
        if (latest_raw and latest_raw.sleep_hours is not None)
        else latest_hh.get("sleepHours")
    )
    deep_pct = (
        latest_raw.deep_sleep_pct
        if (latest_raw and latest_raw.deep_sleep_pct is not None)
        else latest_hh.get("deepSleepPct")
    )
    rhr_bpm = (
        latest_raw.rhr_bpm
        if (latest_raw and latest_raw.rhr_bpm is not None)
        else latest_hh.get("restingHeartRate")
    )
    sleep_date = (
        latest_raw.day_date
        if (latest_raw and latest_raw.sleep_hours is not None)
        else latest_hh.get("sleepDate")
    )
    eps = latest_raw.sleep_episodes if (latest_raw and latest_raw.sleep_episodes) else []
    main_eps = [e for e in eps if e.get("kind") == "main"]
    ep = max(main_eps or eps, key=lambda e: int(e.get("totalMin") or 0)) if eps else {}
    sleep = {
        "date": sleep_date,
        "hours": sleep_hours,
        "deepPct": deep_pct,
        "lightH": latest_raw.light_hours if latest_raw else None,
        "remH": latest_raw.rem_hours if latest_raw else None,
        "rhr": rhr_bpm,
        "spo2": latest_raw.spo2_avg if latest_raw else None,
        "start": str(ep.get("startAt") or "")[11:16] or None,
        "wake": str(ep.get("wakeupAt") or "")[11:16] or None,
        "weightKg": latest_hh.get("weightTrendKg") or (snap.get("profile") or {}).get("ewma_weight_kg"),
    }

    return {
        "ok": True,
        "nutritionOnline": nutrition_online,
        "updatedAt": now_local.strftime("%H:%M"),
        "memberId": config.nutrition_member_id,
        "diet": diet,
        "recipes": recipes,
        "supplements": supps_out[:10],
        "sleep": sleep,
    }


def forward_band_dose_action(
    config: Config,
    *,
    medication: str,
    amount: str = "1份",
    note: str = "小米手环快捷打卡",
    nutrition_base_url: str | None = None,
) -> tuple[int, Any]:
    """Forward a one-tap supplement/medication check-in from the band to /api/dose-webhook."""
    base = (nutrition_base_url or _nutrition_base_url(config)).rstrip("/")
    now_iso = datetime.now(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")
    # Minute-bucketed idempotency key prevents accidental double-taps on the tiny band screen
    minute_key = now_iso[:16]
    digest = hashlib.sha256(f"{config.nutrition_member_id}:{medication}:{minute_key}".encode("utf-8")).hexdigest()[:12]
    payload = {
        "memberId": config.nutrition_member_id,
        "medication": medication,
        "amount": amount,
        "takenAt": now_iso,
        "sourceEventId": f"miband11:dose:{digest}",
        "source": config.nutrition_source,
        "note": note,
    }
    body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    headers = {"Content-Type": "application/json; charset=utf-8"}
    if config.nutrition_webhook_token:
        headers["Authorization"] = f"Bearer {config.nutrition_webhook_token}"
    req = urllib.request.Request(f"{base}/api/dose-webhook", data=body, headers=headers, method="POST")
    try:
        with urllib.request.urlopen(req, timeout=10.0) as resp:
            return int(resp.status), json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as err:
        raw = err.read().decode("utf-8", "replace")
        try:
            return int(err.code), json.loads(raw)
        except json.JSONDecodeError:
            return int(err.code), {"ok": False, "error": raw}
    except urllib.error.URLError as err:
        return 0, {"ok": False, "error": str(err.reason)}
