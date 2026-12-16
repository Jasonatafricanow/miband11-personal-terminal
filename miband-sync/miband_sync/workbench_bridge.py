"""Compact WorkBench bridge for Mi Band 11 Vela QuickApp (com.jason.workbench).

Pulls live NOW / NEXT / prioritized task list & counts from local WorkBench
(`GET /api/mobile/today`) and forwards one-tap wrist actions (`set_now`, `done`,
`defer_later`, `clear_now`) to `POST /api/mobile/action`.
"""

from __future__ import annotations

import hashlib
import json
import logging
import re
import sqlite3
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from .config import Config
from .http_utils import http_json_request

logger = logging.getLogger("miband_sync.workbench_bridge")


def _trim(text: str, limit: int) -> str:
    s = " ".join(str(text or "").split()).strip()
    if len(s) <= limit:
        return s
    return s[: max(1, limit - 1)] + "…"


def _compact_task(card: dict[str, Any] | None) -> dict[str, Any] | None:
    if not card or not isinstance(card, dict):
        return None
    return {
        "id": str(card.get("id") or ""),
        "title": _trim(str(card.get("title") or ""), 28),
        "fullTitle": _trim(str(card.get("title") or ""), 64),
        "prio": int(card.get("priority") or 2),
        "state": str(card.get("state") or ""),
        "slot": str(card.get("slot") or ""),
        "due": str(card.get("due_label") or "")[:11],
        "next": _trim(str(card.get("next_action") or ""), 48),
    }


def _wb_request(
    config: Config,
    path: str,
    *,
    method: str = "GET",
    payload: dict[str, Any] | None = None,
    timeout: float = 5.0,
) -> tuple[int, Any]:
    url = f"{config.workbench_url.rstrip('/')}{path}"
    return http_json_request(
        method,
        url,
        payload=payload,
        token=config.workbench_owner_token,
        timeout=timeout,
    )


_REQUEST_KIND_CN = {
    "decision": "拍板",
    "question": "回复",
    "review": "审阅",
    "confirm": "确认",
    "input": "补充",
    "approval": "审批",
}


def _strip_parens(s: str) -> str:
    return re.sub(r"[（(][^）)]{1,120}[）)]", "", s)


def _extract_core_question(raw_title: str, limit: int = 34) -> str:
    """Strip diagnostic preamble (e.g. '已实测...；') and keep the concise decision core."""
    s = " ".join(str(raw_title or "").split()).strip()
    if not s:
        return ""
    for cue in ("执行前请确认", "请确认", "请拍板", "需确认", "请决定", "需要你"):
        idx = s.find(cue)
        if idx != -1:
            s = s[idx:]
            break
    s = _strip_parens(s)
    s = re.sub(r"\s+", " ", s).strip(" ：:；;。.")
    return _trim(s, limit)


def _extract_recommendation(ask: str, limit: int = 38) -> str:
    """Extract a single crisp recommendation line from markdown ask text."""
    if not ask:
        return ""
    for raw_line in ask.splitlines():
        s = raw_line.strip()
        if "推荐" not in s or s.startswith("|") or s.startswith("#"):
            continue
        s = re.sub(r"^[-*•\d.\s]+", "", s)
        s = s.replace("**", "").replace("`", "")
        # Prefer substring right after "A（推荐）：" / "推荐："
        m = re.search(r"推荐[）)\s]*[：:]?\s*(.+)", s)
        if m:
            s = m.group(1)
        s = _strip_parens(s)
        s = re.sub(r"^[：:\s]*[A-D]\s*[：:\s]*", "", s)
        s = re.sub(r"\s+", " ", s).strip(" ：:；;。.")
        if s:
            return _trim("推荐：" + s, limit)
    return ""


def _build_wrist_options(kind_cn: str, rec: str, digest: str) -> list[dict[str, str]]:
    if kind_cn == "审批":
        return [
            {"id": "approve", "label": "批准执行", "sub": _trim(digest or "同意此次操作", 24), "style": "green"},
            {"id": "reject", "label": "拒绝审批", "sub": "驳回本次审批申请", "style": "red"},
            {"id": "snooze", "label": "稍后处理", "sub": "暂缓手环置顶", "style": "slate"},
        ]
    if rec:
        return [
            {"id": "approve_rec", "label": "按推荐拍板", "sub": _trim(rec.replace("推荐：", ""), 26), "style": "green"},
            {"id": "decline", "label": "暂不改 / 驳回", "sub": "维持现状，暂不执行", "style": "red"},
            {"id": "snooze", "label": "去电脑细看", "sub": "暂缓手环置顶", "style": "slate"},
        ]
    return [
        {"id": "confirm", "label": "确认继续", "sub": "同意按当前方案推进", "style": "green"},
        {"id": "decline", "label": "驳回 / 暂停", "sub": "暂不执行并退回", "style": "red"},
        {"id": "snooze", "label": "去电脑细看", "sub": "暂缓手环置顶", "style": "slate"},
    ]


def _wrist_decisions_path(config: Config) -> Path:
    return config.data_dir / "wrist_decisions.json"


def _load_wrist_decisions(config: Config) -> dict[str, dict[str, Any]]:
    p = _wrist_decisions_path(config)
    if not p.is_file():
        return {}
    try:
        data = json.loads(p.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except (OSError, json.JSONDecodeError) as exc:
        logger.warning("Failed reading wrist decisions %s: %s", p, exc)
        return {}


def _save_wrist_decision(config: Config, request_id: str, record: dict[str, Any]) -> None:
    p = _wrist_decisions_path(config)
    p.parent.mkdir(parents=True, exist_ok=True)
    cur = _load_wrist_decisions(config)
    cur[request_id] = record
    p.write_text(json.dumps(cur, ensure_ascii=False, indent=2), encoding="utf-8")


def _clean_ask_summary(raw_json: str, limit: int = 180) -> tuple[str, str]:
    """Return (readable_detail, recommendation_line) from human_action_requests.request_json."""
    if not raw_json:
        return "", ""
    try:
        obj = json.loads(raw_json)
    except (json.JSONDecodeError, TypeError) as exc:
        logger.debug("Ignoring malformed WorkBench request_json: %s", exc)
        return "", ""
    if not isinstance(obj, dict):
        return "", ""
    ask = str(obj.get("ask") or obj.get("reason") or obj.get("summary") or "").strip()
    if not ask:
        return "", ""
    rec = _extract_recommendation(ask, limit=38)
    for marker in ("请您拍板", "请拍板", "请确认", "请选择", "需要你"):
        idx = ask.find(marker)
        if idx != -1:
            ask = ask[idx:]
            break
    lines: list[str] = []
    for raw_line in ask.splitlines():
        s = raw_line.strip()
        if not s or s.startswith("|---") or s.startswith("|"):
            continue
        s = re.sub(r"^#+\s*", "", s)
        s = _strip_parens(s.replace("**", "").replace("`", "")).strip()
        if s:
            lines.append(s)
    text = "\n".join(lines)
    if len(text) > limit:
        text = text[: max(1, limit - 1)].rstrip() + "…"
    return text, rec


def _list_sqlite_tables(conn: sqlite3.Connection) -> set[str]:
    rows = conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'").fetchall()
    return {str(r[0]) for r in rows}


def _load_needs_me_items(
    db_path: Path | None,
    resolved_ids: set[str] | None = None,
    *,
    warnings_out: list[str] | None = None,
) -> list[dict[str, Any]]:
    """Read pending approvals + human_action_requests from WorkBench SQLite (read-only).

    Explicitly inspects `sqlite_master` and logs/records schema drift warnings instead of
    silently swallowing `sqlite3.OperationalError`.
    """
    if not db_path or not db_path.is_file():
        return []
    skip = resolved_ids or set()
    items: list[dict[str, Any]] = []

    def _warn(code: str, msg: str, *args: Any, level: int = logging.WARNING) -> None:
        logger.log(level, msg, *args)
        if warnings_out is not None and code not in warnings_out:
            warnings_out.append(code)

    try:
        uri = f"file:{db_path.as_posix()}?mode=ro"
        conn = sqlite3.connect(uri, uri=True, timeout=2.0)
        conn.row_factory = sqlite3.Row
        try:
            tables = _list_sqlite_tables(conn)
            has_tasks = "tasks" in tables
            if not has_tasks:
                _warn("missing_table:tasks", "WorkBench SQLite missing optional table 'tasks' (%s)", db_path, level=logging.DEBUG)

            def _task_meta(tid: str) -> dict[str, Any]:
                if not tid or not has_tasks:
                    return {}
                try:
                    tr = conn.execute(
                        "SELECT id, title, state, priority, next_action FROM tasks WHERE id = ?",
                        (tid,),
                    ).fetchone()
                    if tr:
                        return {
                            "taskTitle": _trim(str(tr["title"] or ""), 32),
                            "taskState": str(tr["state"] or ""),
                            "taskPrio": int(tr["priority"] or 2),
                            "taskNext": _trim(str(tr["next_action"] or ""), 40),
                        }
                except sqlite3.OperationalError as exc:
                    _warn(
                        f"schema_error:tasks:{exc}",
                        "WorkBench SQLite schema mismatch querying tasks (id=%s): %s",
                        tid,
                        exc,
                    )
                return {}

            # 1. Pending tool/action approvals (highest priority)
            if "approval_requests" not in tables:
                _warn(
                    "missing_table:approval_requests",
                    "WorkBench SQLite missing table 'approval_requests' (%s)",
                    db_path,
                    level=logging.DEBUG,
                )
            else:
                try:
                    rows = conn.execute(
                        """
                        SELECT id, task_id, requested_by, tool_name, request_summary, created_at
                        FROM approval_requests
                        WHERE status = 'pending'
                        ORDER BY created_at DESC
                        LIMIT 6
                        """
                    ).fetchall()
                    for r in rows:
                        rid = str(r["id"] or "")
                        if rid in skip:
                            continue
                        summary = str(r["request_summary"] or r["tool_name"] or "待审批事项").strip()
                        tid = str(r["task_id"] or "")
                        tmeta = _task_meta(tid)
                        short_title = _trim(tmeta.get("taskTitle") or _extract_core_question(summary, 16) or summary, 16)
                        digest = _extract_core_question(summary, 32)
                        items.append(
                            {
                                "id": rid,
                                "taskId": tid,
                                "itemType": "approval",
                                "kind": "审批",
                                "urgency": "interrupt",
                                "title": short_title,
                                "fullTitle": short_title,
                                "digest": digest,
                                "rec": "",
                                "detail": _trim(f"{digest}（{r['tool_name'] or '操作审批'}）", 120),
                                "options": _build_wrist_options("审批", "", digest),
                                "due": "",
                                **tmeta,
                            }
                        )
                except sqlite3.OperationalError as exc:
                    _warn(
                        f"schema_error:approval_requests:{exc}",
                        "WorkBench SQLite schema mismatch querying approval_requests: %s",
                        exc,
                    )

            # 2. Pending / in-progress human action requests
            if "human_action_requests" not in tables:
                _warn(
                    "missing_table:human_action_requests",
                    "WorkBench SQLite missing table 'human_action_requests' (%s)",
                    db_path,
                    level=logging.DEBUG,
                )
            else:
                try:
                    rows = conn.execute(
                        """
                        SELECT id, task_id, request_kind, title, request_json, due_at, urgency, status, created_at
                        FROM human_action_requests
                        WHERE status IN ('pending', 'in_progress')
                        ORDER BY
                            CASE urgency WHEN 'interrupt' THEN 0 WHEN 'notify' THEN 1 ELSE 2 END,
                            due_at IS NULL,
                            due_at ASC,
                            created_at DESC
                        LIMIT 8
                        """
                    ).fetchall()
                    for r in rows:
                        rid = str(r["id"] or "")
                        if rid in skip:
                            continue
                        rk = str(r["request_kind"] or "").strip().lower()
                        kind_cn = _REQUEST_KIND_CN.get(rk, "待处理")
                        raw_title = str(r["title"] or "待我处理事项").strip()
                        due_raw = str(r["due_at"] or "")
                        tid = str(r["task_id"] or "")
                        tmeta = _task_meta(tid)
                        detail_txt, rec_txt = _clean_ask_summary(str(r["request_json"] or ""), 180)
                        digest = _extract_core_question(raw_title, 32)
                        short_title = _trim(tmeta.get("taskTitle") or digest or raw_title, 16)
                        items.append(
                            {
                                "id": rid,
                                "taskId": tid,
                                "itemType": "human_action",
                                "kind": kind_cn,
                                "urgency": str(r["urgency"] or "notify"),
                                "title": short_title,
                                "fullTitle": short_title,
                                "digest": digest,
                                "rec": rec_txt,
                                "detail": detail_txt,
                                "options": _build_wrist_options(kind_cn, rec_txt, digest),
                                "due": due_raw[5:16].replace("T", " ") if len(due_raw) >= 16 else due_raw[:10],
                                **tmeta,
                            }
                        )
                except sqlite3.OperationalError as exc:
                    _warn(
                        f"schema_error:human_action_requests:{exc}",
                        "WorkBench SQLite schema mismatch querying human_action_requests: %s",
                        exc,
                    )
        finally:
            conn.close()
    except sqlite3.Error as exc:
        _warn(f"sqlite_error:{exc}", "WorkBench SQLite read failed (%s): %s", db_path, exc)
        return []
    return items[:8]


def _format_today_payload(raw: dict[str, Any], config: Config) -> dict[str, Any]:
    now_local = datetime.now(timezone.utc).astimezone(config.tzinfo)
    counts_raw = raw.get("counts") or {}
    now_card = _compact_task(raw.get("now_slot"))
    next_slots_raw = raw.get("next_slots") or {}
    next_slots = [
        c
        for c in (
            _compact_task(next_slots_raw.get("NEXT1")),
            _compact_task(next_slots_raw.get("NEXT2")),
        )
        if c is not None
    ]
    items = [
        c
        for c in (_compact_task(t) for t in (raw.get("next_items") or [])[:10])
        if c is not None
    ]
    resolved_ids = set(_load_wrist_decisions(config).keys())
    needs_me_items = _load_needs_me_items(config.workbench_db_path, resolved_ids=resolved_ids)
    # If DB is available, trust filtered active count; otherwise fall back to API count
    needs_me_count = (
        len(needs_me_items)
        if (config.workbench_db_path and config.workbench_db_path.is_file())
        else int(counts_raw.get("needs_me") or 0)
    )
    return {
        "ok": True,
        "kind": "wb_today",
        "updatedAt": now_local.strftime("%H:%M"),
        "counts": {
            "doing": int(counts_raw.get("doing") or 0),
            "needsMe": needs_me_count,
            "stale": int(counts_raw.get("stale") or 0),
            "activeNext": int(counts_raw.get("active_next") or 0),
        },
        "needsMeItems": needs_me_items,
        "nowSlot": now_card,
        "nextSlots": next_slots,
        "items": items,
    }


def build_workbench_summary(config: Config) -> dict[str, Any]:
    status, data = _wb_request(config, "/api/mobile/today", method="GET")
    if status != 200 or not isinstance(data, dict) or not data.get("ok"):
        now_local = datetime.now(timezone.utc).astimezone(config.tzinfo)
        resolved_ids = set(_load_wrist_decisions(config).keys())
        needs_me_items = _load_needs_me_items(config.workbench_db_path, resolved_ids=resolved_ids)
        return {
            "ok": False,
            "kind": "wb_today",
            "updatedAt": now_local.strftime("%H:%M"),
            "error": f"WorkBench HTTP {status}",
            "counts": {"doing": 0, "needsMe": len(needs_me_items), "stale": 0, "activeNext": 0},
            "needsMeItems": needs_me_items,
            "nowSlot": None,
            "nextSlots": [],
            "items": [],
        }
    return _format_today_payload(data, config)


def forward_workbench_action(
    config: Config,
    *,
    action: str,
    task_id: str = "",
    reason: str = "",
) -> tuple[int, dict[str, Any]]:
    allowed = {"set_now", "done", "defer_later", "restore_later", "clear_now"}
    act = str(action or "").strip()
    if act not in allowed:
        return 400, {"ok": False, "kind": "wb_today", "actionResult": f"不支持操作: {act}"}

    now_iso = datetime.now(timezone.utc).replace(microsecond=0).isoformat()
    bucket = now_iso[:16]
    digest = hashlib.sha256(f"{act}:{task_id}:{bucket}".encode("utf-8")).hexdigest()[:12]
    body: dict[str, Any] = {
        "action": act,
        "idempotency_key": f"miband11:wb:{digest}",
        "reason": reason or f"小米手环快捷操作({act})",
    }
    if task_id:
        body["task_id"] = task_id

    status, resp = _wb_request(config, "/api/mobile/action", method="POST", payload=body)
    label_map = {
        "set_now": "已设为 NOW",
        "done": "已标记完成",
        "defer_later": "已推迟",
        "restore_later": "已恢复",
        "clear_now": "已清空 NOW",
    }
    if status == 200 and isinstance(resp, dict) and resp.get("ok"):
        today_raw = resp.get("today")
        out = _format_today_payload(today_raw, config) if isinstance(today_raw, dict) else build_workbench_summary(config)
        out["actionResult"] = label_map.get(act, "已更新")
        return status, out
    summary = build_workbench_summary(config)
    summary["actionResult"] = f"操作失败({status})"
    return status, summary


def forward_workbench_decision(
    config: Config,
    *,
    request_id: str,
    item_type: str = "human_action",
    decision: str = "approve_rec",
    label: str = "",
) -> tuple[int, dict[str, Any]]:
    """Record or submit an owner decision (拍板/审批) from the Mi Band 11."""
    rid = str(request_id or "").strip()
    dec = str(decision or "").strip()
    if not rid or dec not in {"approve", "reject", "approve_rec", "confirm", "decline"}:
        summary = build_workbench_summary(config)
        summary["actionResult"] = "无效拍板选项"
        return 400, summary

    now_iso = datetime.now(timezone.utc).replace(microsecond=0).isoformat()
    digest = hashlib.sha256(f"dec:{rid}:{dec}:{now_iso[:16]}".encode("utf-8")).hexdigest()[:12]
    action_name = "decide_approval" if item_type == "approval" else "respond_human_action"
    approved = dec in {"approve", "approve_rec", "confirm"}
    body: dict[str, Any] = {
        "action": action_name,
        "request_id": rid,
        "approve": approved,
        "status": "completed" if approved else "declined",
        "decision": dec,
        "answer": label or dec,
        "idempotency_key": f"miband11:dec:{digest}",
        "reason": f"小米手环拍板：{label or dec}",
    }
    status, resp = _wb_request(config, "/api/mobile/action", method="POST", payload=body)
    label_map = {
        "approve": "已批准",
        "reject": "已拒绝",
        "approve_rec": "已按推荐拍板",
        "confirm": "已确认继续",
        "decline": "已驳回",
    }
    if status == 200 and isinstance(resp, dict) and resp.get("ok"):
        out = build_workbench_summary(config)
        out["actionResult"] = label_map.get(dec, "已拍板")
        return 200, out

    # Current WorkBench /api/mobile/action does not expose respond_human_action/decide_approval yet:
    # persist the owner's explicit wrist decision locally so the band immediately clears the pin
    # and keeps an auditable record at wrist_decisions.json until WorkBench mobile API adds writeback.
    _save_wrist_decision(
        config,
        rid,
        {
            "requestId": rid,
            "itemType": item_type,
            "decision": dec,
            "label": label or label_map.get(dec, dec),
            "decidedAt": now_iso,
            "syncedToWorkbench": False,
            "workbenchHttpStatus": status,
        },
    )
    out = build_workbench_summary(config)
    out["actionResult"] = label_map.get(dec, "已记录拍板")
    return 200, out
