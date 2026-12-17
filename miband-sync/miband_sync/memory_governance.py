"""Human-in-the-Loop MR-Mem Production Admission, Certification & Physical Rollback Governance.

Enforces the production memory integrity invariant:
1. Algorithm generates a structured Daily Action Record (`DRAFT`) from the 7-source fused
   behavior timeline + physiological telemetry (`health_raw.db`) — NEVER writes MR-Mem directly.
2. Owner reviews and optionally edits misclassified segments (`EDITED`), preserving the
   immutable original algorithm output for full before/after diff auditability.
3. Authenticated owner explicitly certifies (`APPROVED`) before committing to MR-Mem
   TrueSpan v4.1.1 (`COMMITTED`) under a revision-scoped `session_id`
   (`miband11-action-<YYYY-MM-DD>-r<rev>`).
4. Any erroneous committed record can be independently rolled back (`ROLLED_BACK`) via
   MR-Mem's physical cascade deletion endpoint (`POST /v1/memory/purge`, with
   `strict_retract_contaminated_sb=True`) or atomically amended (`SUPERSEDED` -> `r+1`).
"""

from __future__ import annotations

import copy
import hashlib
import json
import logging
import sqlite3
from datetime import datetime, timezone
from typing import Any

from .aggregator import aggregate_day
from .config import Config
from .intervention_agent import detect_physiological_anomalies
from .memory_bridge import MrMemClient, StatebarClient
from .mobile_bridge import build_day_activity_timeline
from .raw_store import HealthRawStore

logger = logging.getLogger("miband_sync.memory_governance")

GOVERNANCE_SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS memory_proposals (
    proposal_id             TEXT PRIMARY KEY,
    day_date                TEXT NOT NULL,
    revision                INTEGER NOT NULL,
    supersedes_proposal_id  TEXT,
    status                  TEXT NOT NULL,
    source_hash             TEXT NOT NULL,
    original_payload_json   TEXT NOT NULL,
    current_payload_json    TEXT NOT NULL,
    narrative_text          TEXT NOT NULL,
    confidence              REAL NOT NULL DEFAULT 0.0,
    algorithm_warnings_json TEXT NOT NULL DEFAULT '[]',
    approved_by             TEXT,
    approved_at             TEXT,
    approval_note           TEXT,
    mrmem_user_id           TEXT,
    mrmem_scope             TEXT,
    mrmem_session_id        TEXT,
    mrmem_request_id        TEXT,
    mrmem_window_id         TEXT,
    committed_at            TEXT,
    rollback_reason         TEXT,
    rolled_back_by          TEXT,
    rolled_back_at          TEXT,
    mrmem_purge_result_json TEXT,
    created_at              TEXT NOT NULL,
    updated_at              TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_memory_proposals_day_rev
    ON memory_proposals (day_date, revision DESC);
CREATE INDEX IF NOT EXISTS idx_memory_proposals_status
    ON memory_proposals (status, updated_at DESC);

CREATE TABLE IF NOT EXISTS memory_proposal_audit (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    proposal_id  TEXT NOT NULL,
    action       TEXT NOT NULL,
    actor        TEXT NOT NULL,
    reason       TEXT NOT NULL DEFAULT '',
    detail_json  TEXT NOT NULL DEFAULT '{}',
    created_at   TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_memory_proposal_audit_pid
    ON memory_proposal_audit (proposal_id, id ASC);
"""

_KIND_LABELS_ZH: dict[str, str] = {
    "sleep_main": "主睡眠",
    "sleep_nap": "午睡/补觉",
    "desk_work": "书房办公",
    "desk_break": "久坐起身活动",
    "bed_rest": "卧床休息",
    "outing": "外出活动",
    "driving": "驾车出行",
    "walk": "步行",
    "workout": "运动训练",
    "breathing": "呼吸正念",
    "meal": "饮食",
    "hr_alert": "心率提醒",
}

_EDITABLE_STATUSES = frozenset({"DRAFT", "EDITED"})
_APPROVABLE_STATUSES = frozenset({"DRAFT", "EDITED", "APPROVED"})
_ROLLBACKABLE_STATUSES = frozenset({"DRAFT", "EDITED", "APPROVED", "COMMITTED", "ROLLBACK_PENDING"})


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def ensure_governance_schema(store: HealthRawStore) -> None:
    with store._connect() as conn:
        conn.executescript(GOVERNANCE_SCHEMA_SQL)


def _log_audit(
    conn: sqlite3.Connection,
    *,
    proposal_id: str,
    action: str,
    actor: str,
    reason: str = "",
    detail: dict[str, Any] | None = None,
) -> None:
    conn.execute(
        """
        INSERT INTO memory_proposal_audit (proposal_id, action, actor, reason, detail_json, created_at)
        VALUES (?, ?, ?, ?, ?, ?)
        """,
        (
            proposal_id,
            action,
            str(actor or "unknown").strip()[:64],
            str(reason or "").strip()[:500],
            json.dumps(detail or {}, ensure_ascii=False),
            _utc_now_iso(),
        ),
    )


def _compact_segment(seg: dict[str, Any]) -> dict[str, Any]:
    return {
        "kind": str(seg.get("kind") or "activity"),
        "start": str(seg.get("start") or ""),
        "end": str(seg.get("end") or ""),
        "durationMin": int(seg.get("durationMin") or 0),
        "label": str(seg.get("title") or seg.get("label") or "")[:80],
        "place": str(seg.get("place") or "")[:48],
        "source": str(seg.get("source") or ""),
    }


def render_action_record_narrative(payload: dict[str, Any]) -> str:
    """Render a structured, human-auditable Chinese Daily Action Record for MR-Mem."""
    day = str(payload.get("date") or "")
    vitals = payload.get("vitals") if isinstance(payload.get("vitals"), dict) else {}
    summary = payload.get("summary") if isinstance(payload.get("summary"), dict) else {}
    segments = payload.get("segments") if isinstance(payload.get("segments"), list) else []
    anomalies = payload.get("anomalies") if isinstance(payload.get("anomalies"), list) else []
    owner_note = str(payload.get("ownerNote") or "").strip()

    vital_bits: list[str] = []
    if vitals.get("sleepHours") is not None:
        sl = f"睡眠 {float(vitals['sleepHours']):.1f}h"
        if vitals.get("deepSleepPct") is not None:
            sl += f"(深睡 {float(vitals['deepSleepPct']):.0f}%)"
        vital_bits.append(sl)
    if vitals.get("sleepHrvMs") is not None:
        vital_bits.append(f"睡眠HRV {int(vitals['sleepHrvMs'])}ms")
    if vitals.get("rhrBpm") is not None:
        vital_bits.append(f"静息心率 {int(vitals['rhrBpm'])}bpm")
    if vitals.get("spo2Min") is not None:
        vital_bits.append(f"血氧最低 {int(vitals['spo2Min'])}%")
    if vitals.get("stressAvg") is not None:
        vital_bits.append(f"均压 {float(vitals['stressAvg']):.0f}")
    if summary.get("bandSteps") is not None:
        vital_bits.append(f"步数 {int(summary['bandSteps'])}")
    if summary.get("waterCount") is not None:
        vital_bits.append(f"饮水 {int(summary['waterCount'])}杯({int(summary.get('waterMl') or 0)}mL)")
    if summary.get("deskBreakCount"):
        vital_bits.append(f"久坐起身活动 {int(summary['deskBreakCount'])}次")
    if vitals.get("readinessScore") is not None:
        vital_bits.append(f"准备度 {int(vitals['readinessScore'])}/100")

    seg_lines: list[str] = []
    for seg in segments[:80]:
        if not isinstance(seg, dict):
            continue
        kind = str(seg.get("kind") or "activity")
        kind_zh = _KIND_LABELS_ZH.get(kind, kind)
        start = str(seg.get("start") or "")
        end = str(seg.get("end") or "")
        dur = int(seg.get("durationMin") or 0)
        label = str(seg.get("label") or kind_zh).strip()
        place = str(seg.get("place") or "").strip()
        span = f"{start}-{end}" if (start and end) else (start or "--")
        part = f"{span} {label}"
        if dur > 0:
            part += f"({dur}m)"
        if place and place not in label:
            part += f"@{place}"
        seg_lines.append(part)

    lines = [f"[{day} 经认证每日行动与体征记录]"]
    if vital_bits:
        lines.append("体征汇总：" + "，".join(vital_bits) + "。")
    if seg_lines:
        lines.append("行动轨迹：" + "；".join(seg_lines) + "。")
    else:
        lines.append("行动轨迹：当日暂无分段行为记录。")
    if anomalies:
        ev_bits = [str(a.get("evidence") or a.get("code") or "") for a in anomalies[:3] if isinstance(a, dict)]
        if ev_bits:
            lines.append("算法标记波动：" + "；".join(ev_bits) + "。")
    if owner_note:
        lines.append(f"主人补充认定：{owner_note}")
    return "\n".join(lines)


def _row_to_proposal_dict(row: sqlite3.Row, audit_rows: list[sqlite3.Row] | None = None) -> dict[str, Any]:
    orig = json.loads(row["original_payload_json"])
    curr = json.loads(row["current_payload_json"])
    warnings = json.loads(row["algorithm_warnings_json"] or "[]")
    purge_res = json.loads(row["mrmem_purge_result_json"]) if row["mrmem_purge_result_json"] else None
    out: dict[str, Any] = {
        "proposalId": row["proposal_id"],
        "date": row["day_date"],
        "revision": int(row["revision"]),
        "supersedesProposalId": row["supersedes_proposal_id"],
        "status": row["status"],
        "sourceHash": row["source_hash"],
        "hasEdits": orig != curr,
        "confidence": float(row["confidence"]),
        "algorithmWarnings": warnings,
        "originalPayload": orig,
        "currentPayload": curr,
        "narrativeText": row["narrative_text"],
        "approval": {
            "approvedBy": row["approved_by"],
            "approvedAt": row["approved_at"],
            "note": row["approval_note"],
        },
        "mrmem": {
            "userId": row["mrmem_user_id"],
            "scope": row["mrmem_scope"],
            "sessionId": row["mrmem_session_id"],
            "requestId": row["mrmem_request_id"],
            "windowId": row["mrmem_window_id"],
            "committedAt": row["committed_at"],
        },
        "rollback": {
            "reason": row["rollback_reason"],
            "rolledBackBy": row["rolled_back_by"],
            "rolledBackAt": row["rolled_back_at"],
            "purgeResult": purge_res,
        },
        "createdAt": row["created_at"],
        "updatedAt": row["updated_at"],
    }
    if audit_rows is not None:
        out["auditTrail"] = [
            {
                "id": int(a["id"]),
                "action": a["action"],
                "actor": a["actor"],
                "reason": a["reason"],
                "detail": json.loads(a["detail_json"] or "{}"),
                "createdAt": a["created_at"],
            }
            for a in audit_rows
        ]
    return out


def generate_action_record_proposal(
    store: HealthRawStore,
    config: Config,
    *,
    day_date: str | None = None,
    actor: str = "algorithm",
    force_new: bool = False,
) -> dict[str, Any]:
    """Generate a reviewable, un-committed Daily Action Record proposal (`DRAFT`) for `day_date`.

    Strictly stages in local SQLite (`memory_proposals`) and NEVER writes directly to MR-Mem.
    """
    ensure_governance_schema(store)
    timeline = build_day_activity_timeline(store, config, date_str=(day_date or "").strip())
    resolved_day = str(timeline.get("date") or day_date or datetime.now(config.tzinfo).strftime("%Y-%m-%d"))

    daily = aggregate_day(store, resolved_day, device_id=config.device_id, tz=config.tzinfo)
    hrv_avg = store.get_day_sleep_hrv_avg(config.device_id, resolved_day)
    det = detect_physiological_anomalies(store, config, as_of_date=resolved_day)

    compact_segments = [_compact_segment(s) for s in (timeline.get("segments") or []) if isinstance(s, dict)]
    summary = dict(timeline.get("summary") or {})
    vitals = {
        "sleepHours": daily.sleep_hours,
        "deepSleepPct": daily.deep_sleep_pct,
        "sleepHrvMs": hrv_avg,
        "rhrBpm": daily.rhr_bpm,
        "spo2Min": daily.spo2_min,
        "spo2Avg": daily.spo2_avg,
        "stressAvg": daily.stress_avg,
        "steps": daily.steps,
        "activeKcal": daily.active_kcal,
        "readinessScore": det.get("readinessScore"),
        "readinessTier": det.get("readinessTier"),
    }

    warnings: list[str] = []
    confidence = 0.90
    if not compact_segments:
        warnings.append("no_behavior_segments: 当日暂无 7 源行为分段，请确认手环数据是否同步完整")
        confidence -= 0.35
    if daily.sleep_hours is None:
        warnings.append("missing_sleep: 当日尚未入库主睡眠记录")
        confidence -= 0.15
    elif daily.deep_sleep_pct is None:
        warnings.append("missing_sleep_stages: 睡眠缺少深浅睡分期明细")
        confidence -= 0.08
    if daily.sleep_hours is not None and daily.sleep_hours < 4.5:
        warnings.append("short_sleep_verify: 睡眠时长偏短(<4.5h)，请核对是否漏记分段或午睡")
    if det.get("anomalies"):
        warnings.append(f"anomalies_flagged:{','.join(a['code'] for a in det['anomalies'])}")
    confidence = round(max(0.2, min(0.98, confidence)), 2)

    payload: dict[str, Any] = {
        "date": resolved_day,
        "measuredAt": daily.measured_at,
        "summary": summary,
        "vitals": vitals,
        "segments": compact_segments,
        "anomalies": det.get("anomalies") or [],
        "ownerNote": "",
    }
    canonical = json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    source_hash = hashlib.sha256(canonical.encode("utf-8")).hexdigest()[:16]
    narrative = render_action_record_narrative(payload)
    now_iso = _utc_now_iso()

    with store._connect() as conn:
        if not force_new:
            existing = conn.execute(
                """
                SELECT * FROM memory_proposals
                WHERE day_date = ? AND source_hash = ? AND status IN ('DRAFT', 'EDITED', 'APPROVED', 'COMMITTED')
                ORDER BY revision DESC LIMIT 1
                """,
                (resolved_day, source_hash),
            ).fetchone()
            if existing is not None:
                audits = conn.execute(
                    "SELECT * FROM memory_proposal_audit WHERE proposal_id = ? ORDER BY id ASC",
                    (existing["proposal_id"],),
                ).fetchall()
                return {
                    "ok": True,
                    "reused": True,
                    "proposal": _row_to_proposal_dict(existing, audits),
                }

        rev_row = conn.execute(
            "SELECT COALESCE(MAX(revision), 0) AS max_rev FROM memory_proposals WHERE day_date = ?",
            (resolved_day,),
        ).fetchone()
        revision = int(rev_row["max_rev"] or 0) + 1
        proposal_id = f"mp-{resolved_day.replace('-', '')}-r{revision}-{source_hash[:6]}"
        payload_json = json.dumps(payload, ensure_ascii=False)
        conn.execute(
            """
            INSERT INTO memory_proposals (
                proposal_id, day_date, revision, supersedes_proposal_id, status,
                source_hash, original_payload_json, current_payload_json, narrative_text,
                confidence, algorithm_warnings_json, created_at, updated_at
            ) VALUES (?, ?, ?, NULL, 'DRAFT', ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                proposal_id,
                resolved_day,
                revision,
                source_hash,
                payload_json,
                payload_json,
                narrative,
                confidence,
                json.dumps(warnings, ensure_ascii=False),
                now_iso,
                now_iso,
            ),
        )
        _log_audit(
            conn,
            proposal_id=proposal_id,
            action="GENERATE",
            actor=actor,
            reason="algorithm_daily_action_ledger",
            detail={"segmentCount": len(compact_segments), "confidence": confidence, "warnings": warnings},
        )
        row = conn.execute("SELECT * FROM memory_proposals WHERE proposal_id = ?", (proposal_id,)).fetchone()
        audits = conn.execute(
            "SELECT * FROM memory_proposal_audit WHERE proposal_id = ? ORDER BY id ASC",
            (proposal_id,),
        ).fetchall()
        return {
            "ok": True,
            "reused": False,
            "proposal": _row_to_proposal_dict(row, audits),
        }


def list_action_proposals(
    store: HealthRawStore,
    *,
    status: str | None = None,
    day_date: str | None = None,
    limit: int = 30,
) -> dict[str, Any]:
    ensure_governance_schema(store)
    clauses: list[str] = []
    params: list[Any] = []
    if status and status.strip():
        clauses.append("status = ?")
        params.append(status.strip().upper())
    if day_date and day_date.strip():
        clauses.append("day_date = ?")
        params.append(day_date.strip())
    where = ("WHERE " + " AND ".join(clauses)) if clauses else ""
    lim = max(1, min(100, int(limit)))
    with store._connect() as conn:
        rows = conn.execute(
            f"SELECT * FROM memory_proposals {where} ORDER BY day_date DESC, revision DESC LIMIT ?",
            (*params, lim),
        ).fetchall()
        proposals = [_row_to_proposal_dict(r) for r in rows]
    return {"ok": True, "count": len(proposals), "proposals": proposals}


def get_action_proposal(store: HealthRawStore, proposal_id: str) -> dict[str, Any]:
    ensure_governance_schema(store)
    pid = str(proposal_id or "").strip()
    with store._connect() as conn:
        row = conn.execute("SELECT * FROM memory_proposals WHERE proposal_id = ?", (pid,)).fetchone()
        if row is None:
            return {"ok": False, "error": f"proposal not found: {pid}"}
        audits = conn.execute(
            "SELECT * FROM memory_proposal_audit WHERE proposal_id = ? ORDER BY id ASC",
            (pid,),
        ).fetchall()
        return {"ok": True, "proposal": _row_to_proposal_dict(row, audits)}


def _apply_payload_edits(base_payload: dict[str, Any], edits: dict[str, Any]) -> tuple[dict[str, Any], str, dict[str, Any]]:
    """Apply structured owner edits to a proposal payload and return `(updated_payload, narrative, diff_summary)`."""
    updated = copy.deepcopy(base_payload)
    segs = list(updated.get("segments") or [])
    diff_summary: dict[str, Any] = {}

    if isinstance(edits.get("replaceSegments"), list):
        old_n = len(segs)
        segs = [_compact_segment(s) for s in edits["replaceSegments"] if isinstance(s, dict)]
        diff_summary["replacedSegments"] = {"before": old_n, "after": len(segs)}
    else:
        if isinstance(edits.get("updateSegments"), list):
            patched: list[int] = []
            for patch in edits["updateSegments"]:
                if not isinstance(patch, dict) or "index" not in patch:
                    continue
                idx = int(patch["index"])
                if 0 <= idx < len(segs):
                    cur_s = dict(segs[idx])
                    for k in ("kind", "start", "end", "durationMin", "label", "place", "source"):
                        if k in patch and patch[k] is not None:
                            cur_s[k] = patch[k]
                    segs[idx] = _compact_segment(cur_s)
                    patched.append(idx)
            if patched:
                diff_summary["updatedSegmentIndices"] = patched

        if isinstance(edits.get("dropSegmentIndices"), list):
            drop_set = {int(i) for i in edits["dropSegmentIndices"] if isinstance(i, int) or str(i).isdigit()}
            if drop_set:
                segs = [s for i, s in enumerate(segs) if i not in drop_set]
                diff_summary["droppedSegmentIndices"] = sorted(drop_set)

        if isinstance(edits.get("appendSegments"), list):
            added = [_compact_segment(s) for s in edits["appendSegments"] if isinstance(s, dict)]
            if added:
                segs.extend(added)
                diff_summary["appendedSegmentCount"] = len(added)

    updated["segments"] = segs

    if isinstance(edits.get("summaryOverrides"), dict):
        sm = dict(updated.get("summary") or {})
        sm.update(edits["summaryOverrides"])
        updated["summary"] = sm
        diff_summary["summaryOverrides"] = list(edits["summaryOverrides"].keys())

    if isinstance(edits.get("vitalOverrides"), dict):
        vt = dict(updated.get("vitals") or {})
        vt.update(edits["vitalOverrides"])
        updated["vitals"] = vt
        diff_summary["vitalOverrides"] = list(edits["vitalOverrides"].keys())

    if "ownerNote" in edits and edits["ownerNote"] is not None:
        updated["ownerNote"] = str(edits["ownerNote"]).strip()[:400]
        diff_summary["ownerNoteUpdated"] = True

    custom_narr = str(edits.get("customNarrative") or "").strip()
    narrative = custom_narr if custom_narr else render_action_record_narrative(updated)
    if custom_narr:
        diff_summary["customNarrativeUsed"] = True
    return updated, narrative, diff_summary


def edit_action_proposal(
    store: HealthRawStore,
    proposal_id: str,
    *,
    edits: dict[str, Any],
    actor: str,
    reason: str = "",
) -> dict[str, Any]:
    """Modify an un-committed proposal (`DRAFT` or `EDITED`) before owner approval."""
    ensure_governance_schema(store)
    pid = str(proposal_id or "").strip()
    who = str(actor or "").strip()
    if not who:
        return {"ok": False, "error": "actor is required"}
    if not isinstance(edits, dict) or not edits:
        return {"ok": False, "error": "edits object is required"}

    with store._connect() as conn:
        row = conn.execute("SELECT * FROM memory_proposals WHERE proposal_id = ?", (pid,)).fetchone()
        if row is None:
            return {"ok": False, "error": f"proposal not found: {pid}"}
        if row["status"] not in _EDITABLE_STATUSES:
            return {
                "ok": False,
                "error": (
                    f"cannot edit proposal in status {row['status']!r}; "
                    "use amend_action_proposal for COMMITTED records so MR-Mem is rolled back first"
                ),
            }
        cur_payload = json.loads(row["current_payload_json"])
        updated, narrative, diff_summary = _apply_payload_edits(cur_payload, edits)
        now_iso = _utc_now_iso()
        conn.execute(
            """
            UPDATE memory_proposals
            SET status = 'EDITED', current_payload_json = ?, narrative_text = ?, updated_at = ?
            WHERE proposal_id = ?
            """,
            (json.dumps(updated, ensure_ascii=False), narrative, now_iso, pid),
        )
        _log_audit(
            conn,
            proposal_id=pid,
            action="EDIT",
            actor=who,
            reason=reason or "owner_edit_action_record",
            detail=diff_summary,
        )
        new_row = conn.execute("SELECT * FROM memory_proposals WHERE proposal_id = ?", (pid,)).fetchone()
        audits = conn.execute(
            "SELECT * FROM memory_proposal_audit WHERE proposal_id = ? ORDER BY id ASC",
            (pid,),
        ).fetchall()
        return {"ok": True, "diffSummary": diff_summary, "proposal": _row_to_proposal_dict(new_row, audits)}


def approve_and_commit_proposal(
    store: HealthRawStore,
    config: Config,
    proposal_id: str,
    *,
    actor: str,
    note: str = "",
    commit_to_mrmem: bool = True,
    mrmem_client: MrMemClient | None = None,
    statebar_client: StatebarClient | None = None,
) -> dict[str, Any]:
    """Certify (`APPROVED`) a reviewed Action Record and optionally commit to MR-Mem TrueSpan v4.1.1."""
    ensure_governance_schema(store)
    pid = str(proposal_id or "").strip()
    who = str(actor or "").strip()
    if not who:
        return {"ok": False, "error": "actor is required for approval"}

    with store._connect() as conn:
        row = conn.execute("SELECT * FROM memory_proposals WHERE proposal_id = ?", (pid,)).fetchone()
        if row is None:
            return {"ok": False, "error": f"proposal not found: {pid}"}
        if row["status"] == "COMMITTED":
            audits = conn.execute(
                "SELECT * FROM memory_proposal_audit WHERE proposal_id = ? ORDER BY id ASC",
                (pid,),
            ).fetchall()
            return {"ok": True, "alreadyCommitted": True, "proposal": _row_to_proposal_dict(row, audits)}
        if row["status"] not in _APPROVABLE_STATUSES:
            return {"ok": False, "error": f"cannot approve proposal in status {row['status']!r}"}

        now_iso = _utc_now_iso()
        if row["status"] != "APPROVED":
            conn.execute(
                """
                UPDATE memory_proposals
                SET status = 'APPROVED', approved_by = ?, approved_at = ?, approval_note = ?, updated_at = ?
                WHERE proposal_id = ?
                """,
                (who, now_iso, str(note or "").strip()[:300], now_iso, pid),
            )
            _log_audit(
                conn,
                proposal_id=pid,
                action="APPROVE",
                actor=who,
                reason=note or "owner_certified",
                detail={"previousStatus": row["status"]},
            )
        row = conn.execute("SELECT * FROM memory_proposals WHERE proposal_id = ?", (pid,)).fetchone()

    commit_result: dict[str, Any] = {"skipped": True, "reason": "commit_to_mrmem=False"}
    statebar_result: dict[str, Any] = {"skipped": True}

    if commit_to_mrmem:
        if mrmem_client is None and not config.mrmem_push_enabled:
            commit_result = {
                "ok": False,
                "skipped": True,
                "reason": "MRMEM_PUSH_ENABLED is false; proposal saved as APPROVED and ready to commit once enabled",
            }
        else:
            mm = mrmem_client or MrMemClient.from_config(config)
            payload = json.loads(row["current_payload_json"])
            day = str(row["day_date"])
            rev = int(row["revision"])
            session_id = f"miband11-action-{day}-r{rev}"
            request_id = f"miband11:action:{pid}"
            measured_at = str(payload.get("measuredAt") or _utc_now_iso())

            commit_result = mm.add_episode(
                session_id=session_id,
                request_id=request_id,
                facets=["daily_action_record", "certified_health_log", "wearable_telemetry"],
                occurred_at_hint=measured_at,
                source_kind="user_authored",
                messages=[
                    {
                        "role": "user",
                        "content": str(row["narrative_text"]),
                        "timestamp": measured_at,
                    }
                ],
            )
            now_commit = _utc_now_iso()
            with store._connect() as conn:
                if commit_result.get("ok"):
                    conn.execute(
                        """
                        UPDATE memory_proposals
                        SET status = 'COMMITTED',
                            mrmem_user_id = ?,
                            mrmem_scope = ?,
                            mrmem_session_id = ?,
                            mrmem_request_id = ?,
                            mrmem_window_id = ?,
                            committed_at = ?,
                            updated_at = ?
                        WHERE proposal_id = ?
                        """,
                        (
                            str(commit_result.get("userId") or mm.user_id),
                            str(commit_result.get("scope") or mm.scope),
                            session_id,
                            request_id,
                            str(commit_result.get("windowId") or ""),
                            now_commit,
                            now_commit,
                            pid,
                        ),
                    )
                    _log_audit(
                        conn,
                        proposal_id=pid,
                        action="COMMIT",
                        actor=who,
                        reason="committed_to_mrmem",
                        detail={
                            "sessionId": session_id,
                            "requestId": request_id,
                            "windowId": commit_result.get("windowId"),
                            "httpStatus": commit_result.get("status"),
                        },
                    )
                else:
                    _log_audit(
                        conn,
                        proposal_id=pid,
                        action="COMMIT_FAILED",
                        actor=who,
                        reason="mrmem_commit_error",
                        detail={
                            "sessionId": session_id,
                            "httpStatus": commit_result.get("status"),
                            "response": commit_result.get("response"),
                        },
                    )

            if commit_result.get("ok") and (statebar_client is not None or config.statebar_push_enabled):
                sb = statebar_client or StatebarClient.from_config(config)
                statebar_result = sb.observe(
                    event_id=f"sb:action:{pid}",
                    text=str(row["narrative_text"]),
                    observed_at=measured_at,
                    session_id=session_id,
                    platform=config.nutrition_source,
                )

    latest = get_action_proposal(store, pid)
    overall_ok = (not commit_to_mrmem) or bool(commit_result.get("ok")) or bool(commit_result.get("skipped"))
    return {
        "ok": overall_ok,
        "commitResult": commit_result,
        "statebarResult": statebar_result,
        "proposal": latest.get("proposal"),
    }


def reject_action_proposal(
    store: HealthRawStore,
    proposal_id: str,
    *,
    actor: str,
    reason: str,
) -> dict[str, Any]:
    """Reject a draft/edited/approved proposal so it is never committed to MR-Mem."""
    ensure_governance_schema(store)
    pid = str(proposal_id or "").strip()
    who = str(actor or "").strip()
    why = str(reason or "").strip()
    if not who or not why:
        return {"ok": False, "error": "actor and reason are required"}

    with store._connect() as conn:
        row = conn.execute("SELECT * FROM memory_proposals WHERE proposal_id = ?", (pid,)).fetchone()
        if row is None:
            return {"ok": False, "error": f"proposal not found: {pid}"}
        if row["status"] == "COMMITTED":
            return {"ok": False, "error": "cannot reject a COMMITTED proposal; use rollback_action_proposal"}
        now_iso = _utc_now_iso()
        conn.execute(
            "UPDATE memory_proposals SET status = 'REJECTED', rollback_reason = ?, rolled_back_by = ?, rolled_back_at = ?, updated_at = ? WHERE proposal_id = ?",
            (why[:500], who[:64], now_iso, now_iso, pid),
        )
        _log_audit(conn, proposal_id=pid, action="REJECT", actor=who, reason=why)
    return get_action_proposal(store, pid)


def rollback_action_proposal(
    store: HealthRawStore,
    config: Config,
    proposal_id: str,
    *,
    actor: str,
    reason: str,
    mrmem_client: MrMemClient | None = None,
) -> dict[str, Any]:
    """Independently roll back a proposal, invoking MR-Mem `POST /v1/memory/purge` if committed.

    Fail-closed: if the proposal was committed to MR-Mem and the physical purge fails
    (e.g. HTTP 401/403/500 or unreachable), status transitions to `ROLLBACK_PENDING` rather
    than claiming success, allowing safe idempotent retry.
    """
    ensure_governance_schema(store)
    pid = str(proposal_id or "").strip()
    who = str(actor or "").strip()
    why = str(reason or "").strip()
    if not who or not why:
        return {"ok": False, "error": "actor and non-empty rollback reason are required"}

    with store._connect() as conn:
        row = conn.execute("SELECT * FROM memory_proposals WHERE proposal_id = ?", (pid,)).fetchone()
        if row is None:
            return {"ok": False, "error": f"proposal not found: {pid}"}
        if row["status"] == "ROLLED_BACK":
            audits = conn.execute(
                "SELECT * FROM memory_proposal_audit WHERE proposal_id = ? ORDER BY id ASC",
                (pid,),
            ).fetchall()
            return {"ok": True, "alreadyRolledBack": True, "proposal": _row_to_proposal_dict(row, audits)}
        if row["status"] not in _ROLLBACKABLE_STATUSES:
            return {"ok": False, "error": f"cannot roll back proposal in status {row['status']!r}"}

        was_committed = row["status"] in ("COMMITTED", "ROLLBACK_PENDING") and bool(row["mrmem_session_id"])
        session_id = str(row["mrmem_session_id"] or "")
        uid = str(row["mrmem_user_id"] or config.mrmem_user_id)
        scope = str(row["mrmem_scope"] or config.mrmem_scope)

    purge_res: dict[str, Any]
    if was_committed:
        mm = mrmem_client or MrMemClient.from_config(config)
        purge_res = mm.purge_session(
            session_id=session_id,
            user_id=uid,
            scope=scope,
            strict_retract_contaminated_sb=True,
        )
        purged_ok = bool(purge_res.get("ok"))
    else:
        purge_res = {"skipped": True, "reason": "proposal_not_committed_to_mrmem"}
        purged_ok = True

    now_iso = _utc_now_iso()
    next_status = "ROLLED_BACK" if purged_ok else "ROLLBACK_PENDING"
    with store._connect() as conn:
        conn.execute(
            """
            UPDATE memory_proposals
            SET status = ?,
                rollback_reason = ?,
                rolled_back_by = ?,
                rolled_back_at = ?,
                mrmem_purge_result_json = ?,
                updated_at = ?
            WHERE proposal_id = ?
            """,
            (
                next_status,
                why[:500],
                who[:64],
                now_iso,
                json.dumps(purge_res, ensure_ascii=False),
                now_iso,
                pid,
            ),
        )
        _log_audit(
            conn,
            proposal_id=pid,
            action="ROLLBACK" if purged_ok else "ROLLBACK_FAILED",
            actor=who,
            reason=why,
            detail={"sessionId": session_id, "purgeResult": purge_res},
        )

    latest = get_action_proposal(store, pid)
    return {
        "ok": purged_ok,
        "retryable": not purged_ok,
        "mrmemPurge": purge_res,
        "proposal": latest.get("proposal"),
    }


def amend_action_proposal(
    store: HealthRawStore,
    config: Config,
    proposal_id: str,
    *,
    edits: dict[str, Any],
    actor: str,
    reason: str,
    auto_approve: bool = False,
    auto_commit: bool = False,
    mrmem_client: MrMemClient | None = None,
    statebar_client: StatebarClient | None = None,
) -> dict[str, Any]:
    """Correct a committed (or approved/draft) record: physically roll back old version, then spawn r+1.

    Fail-closed: if the old version was committed to MR-Mem and physical purge fails, aborts
    immediately so stale erroneous memory and the amended revision can never coexist.
    """
    ensure_governance_schema(store)
    pid = str(proposal_id or "").strip()
    who = str(actor or "").strip()
    why = str(reason or "").strip()
    if not who or not why:
        return {"ok": False, "error": "actor and non-empty amend reason are required"}
    if not isinstance(edits, dict) or not edits:
        return {"ok": False, "error": "edits object is required"}

    old_res = get_action_proposal(store, pid)
    if not old_res.get("ok"):
        return old_res
    old_prop = old_res["proposal"]

    rollback_res: dict[str, Any] = {"skipped": True}
    if old_prop["status"] in ("COMMITTED", "ROLLBACK_PENDING"):
        rollback_res = rollback_action_proposal(
            store,
            config,
            pid,
            actor=who,
            reason=f"superseded_by_amendment: {why}",
            mrmem_client=mrmem_client,
        )
        if not rollback_res.get("ok"):
            return {
                "ok": False,
                "error": "failed to purge previous MR-Mem session; amendment aborted fail-closed",
                "rollbackResult": rollback_res,
            }

    day = str(old_prop["date"])
    updated_payload, narrative, diff_summary = _apply_payload_edits(old_prop["currentPayload"], edits)
    canonical = json.dumps(updated_payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    source_hash = hashlib.sha256(canonical.encode("utf-8")).hexdigest()[:16]
    now_iso = _utc_now_iso()

    with store._connect() as conn:
        conn.execute(
            "UPDATE memory_proposals SET status = 'SUPERSEDED', updated_at = ? WHERE proposal_id = ?",
            (now_iso, pid),
        )
        _log_audit(conn, proposal_id=pid, action="SUPERSEDE", actor=who, reason=why)

        rev_row = conn.execute(
            "SELECT COALESCE(MAX(revision), 0) AS max_rev FROM memory_proposals WHERE day_date = ?",
            (day,),
        ).fetchone()
        new_rev = int(rev_row["max_rev"] or 0) + 1
        new_pid = f"mp-{day.replace('-', '')}-r{new_rev}-{source_hash[:6]}"
        conn.execute(
            """
            INSERT INTO memory_proposals (
                proposal_id, day_date, revision, supersedes_proposal_id, status,
                source_hash, original_payload_json, current_payload_json, narrative_text,
                confidence, algorithm_warnings_json, created_at, updated_at
            ) VALUES (?, ?, ?, ?, 'EDITED', ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                new_pid,
                day,
                new_rev,
                pid,
                source_hash,
                json.dumps(old_prop["originalPayload"], ensure_ascii=False),
                json.dumps(updated_payload, ensure_ascii=False),
                narrative,
                float(old_prop.get("confidence") or 0.9),
                json.dumps(old_prop.get("algorithmWarnings") or [], ensure_ascii=False),
                now_iso,
                now_iso,
            ),
        )
        _log_audit(
            conn,
            proposal_id=new_pid,
            action="AMEND",
            actor=who,
            reason=why,
            detail={"supersedes": pid, "diffSummary": diff_summary},
        )

    approval_res: dict[str, Any] | None = None
    if auto_approve or auto_commit:
        approval_res = approve_and_commit_proposal(
            store,
            config,
            new_pid,
            actor=who,
            note=f"amendment_certified: {why}",
            commit_to_mrmem=bool(auto_commit),
            mrmem_client=mrmem_client,
            statebar_client=statebar_client,
        )

    new_prop = get_action_proposal(store, new_pid)["proposal"]
    return {
        "ok": True if approval_res is None else bool(approval_res.get("ok")),
        "supersededProposalId": pid,
        "rollbackResult": rollback_res,
        "diffSummary": diff_summary,
        "approvalResult": approval_res,
        "proposal": new_prop,
    }
