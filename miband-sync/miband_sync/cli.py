"""Command-line entrypoint for miband-sync."""

from __future__ import annotations

import argparse
import asyncio
import json
import logging
import sys
from dataclasses import asdict
from pathlib import Path

from . import ble_probe
from .aggregator import aggregate_day
from .band_bridge import build_band_summary
from .config import Config
from .daemon import (
    AutoPushCoordinator,
    AutoPushStateStore,
    SmartSpo2Scheduler,
    content_hash,
    handle_rpk_command,
    maybe_auto_push_once,
)
from .desk_coach import DeskCoach, FocusSessionStore, load_pc_presence
from .gb_importer import import_gadgetbridge_file
from .intervention_agent import run_proactive_health_cycle
from .mcp_server import MiBandMcpServer
from .memory_bridge import sync_days_to_mrmem, sync_days_to_statebar
from .memory_governance import (
    approve_and_commit_proposal,
    generate_action_record_proposal,
    list_action_proposals,
    rollback_action_proposal,
)
from .miwear_ble import load_auth_key, redact_auth_key
from .raw_store import HealthRawStore
from .server import IngestPipeline, run_server
from .sleep_calibrator import apply_sleep_calibration, find_sleep_start_for_date
from .web_console import run_web_console
from .webhook_pusher import push_days_to_nutrition
from .watchface_builder import build_dashboard_watchface
from .workbench_bridge import build_workbench_summary
from .xiaomi_health import ActivityFileId, commit_parsed_files, parse_activity_file
from .xiaomi_proto import SPO2_MODE_ALL_DAY, SPO2_MODE_OFF
from .xiaomi_v2 import XiaomiBleV2Client, build_health_calendar_events


def main(argv: list[str] | None = None) -> int:
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s [%(name)s] %(message)s",
    )
    parser = argparse.ArgumentParser(
        prog="miband-sync",
        description="Mi Band 11 dual-path local health sync (NAS BLE + Gadgetbridge DB fallback)",
    )
    parser.add_argument("--data-dir", default="", help="Override MIBAND_DATA_DIR")
    sub = parser.add_subparsers(dest="cmd", required=True)

    p_import = sub.add_parser("import-db", help="Import a Gadgetbridge .db or .zip export into health_raw.db")
    p_import.add_argument("path", help="Path to Gadgetbridge.db or Gadgetbridge.zip")
    p_import.add_argument("--push", action="store_true", help="Also push affected days to nutrition-tracker-mcp")
    p_import.add_argument("--dry-run", action="store_true", help="Preview webhook payloads without POSTing")
    p_import.add_argument("--no-archive", action="store_true", help="Do not copy input file into archive_dir")

    p_push = sub.add_parser("push-nutrition", help="Push pending daily records to nutrition-tracker-mcp webhook")
    p_push.add_argument("--since", default=None, help="Only consider dates >= YYYY-MM-DD")
    p_push.add_argument("--force", action="store_true", help="Re-send even if identical payload was pushed")
    p_push.add_argument("--dry-run", action="store_true", help="Print events without sending HTTP requests")

    p_daily = sub.add_parser("daily", help="Print aggregated daily health records from health_raw.db")
    p_daily.add_argument("--since", default=None, help="Filter dates >= YYYY-MM-DD")

    sub.add_parser("status", help="Show raw store counts and last ingest status")
    sub.add_parser("band-summary", help="Print compact 4-module JSON payload for Mi Band 11 UI")
    sub.add_parser("wb-summary", help="Print compact WorkBench JSON payload for Mi Band 11 UI")
    sub.add_parser("scan-inbox", help="Run one-shot scan of inbox directory (SMB / Feiniu Sync)")
    sub.add_parser("serve", help="Run HTTP ingest/query server + inbox folder watcher")

    p_wc = sub.add_parser(
        "web-console",
        aliases=["football-web"],
        help="Run unified Readiness, Mobile Bridge & AI Health Agent HTTP console (:8788)",
    )
    p_wc.add_argument(
        "--host",
        default="127.0.0.1",
        help="Listen host (default 127.0.0.1; non-loopback requires HEALTH_GATEWAY_SECRET or API token)",
    )
    p_wc.add_argument("--port", type=int, default=8788, help="Listen port (default 8788)")

    p_ble = sub.add_parser("ble-probe", help="Phase 2: safe read-only BLE scan & GATT inspector on NAS hci0")
    p_ble.add_argument("--adapter", default="", help="BlueZ adapter (default from MIBAND_BLE_ADAPTER / hci0)")
    p_ble.add_argument("--mac", default="", help="Exact MAC address")
    p_ble.add_argument("--mac-suffix", default="", help="MAC suffix filter (e.g. AA:BB)")
    p_ble.add_argument("--timeout", type=float, default=12.0, help="Scan timeout seconds")
    p_ble.add_argument("--inspect-gatt", action="store_true", help="Connect read-only and list GATT characteristics")

    p_hs = sub.add_parser("ble-handshake", help="Connect to Mi Band 11 via V2 encrypted SPP/BLE and read info/battery/RPKs")
    p_hs.add_argument("--mac", default="", help="Override MIBAND_BLE_MAC")
    p_hs.add_argument("--transport", choices=["spp", "ble"], default="spp", help="Transport: spp (BT Classic RFCOMM ch5, default) or ble")
    p_hs.add_argument("--timeout", type=float, default=15.0, help="Connect timeout seconds")
    p_hs.add_argument("--sync-calendar", action="store_true", help="Also push 4-module health summary to Calendar widget")
    p_hs.add_argument("--sync-rpk", default="", help="Also push 4-module JSON to installed RPK package (e.g. com.jason.healthband)")

    p_sb = sub.add_parser("sync-band", help="One-shot direct SPP sync: pull sleep/naps/vitals -> raw DB -> nutrition-tracker -> Calendar/RPK")
    p_sb.add_argument("--mac", default="", help="Override MIBAND_BLE_MAC")
    p_sb.add_argument("--timeout", type=float, default=15.0, help="Connect timeout seconds")
    p_sb.add_argument("--no-push", action="store_true", help="Do not push to nutrition-tracker-mcp webhook")
    p_sb.add_argument("--sync-calendar", action="store_true", help="Also refresh Calendar widget after sync")
    p_sb.add_argument("--sync-rpk", default="", help="Also push updated summary JSON to RPK package")
    p_sb.add_argument("--ack-on-device", action="store_true", help="Ack/clear fetched files on band (default: keep intact)")

    p_dm = sub.add_parser("ble-daemon", help="Continuous study daemon: SPP auto-reconnect, sleep/vitals sync, live RPK bridge")
    p_dm.add_argument("--mac", default="", help="Override MIBAND_BLE_MAC")
    p_dm.add_argument("--health-interval", type=int, default=1200, help="Seconds between activity/sleep pulls (default 1200)")
    p_dm.add_argument("--ui-interval", type=int, default=120, help="Seconds between Calendar widget refresh checks (default 120)")
    p_dm.add_argument("--sync-calendar", action="store_true", help="Also push summary cards to native Calendar widget")
    p_dm.add_argument(
        "--no-auto-push-rpk",
        action="store_true",
        help="Disable change-triggered auto-launch sync for Health/WorkBench QuickApps",
    )
    p_dm.add_argument(
        "--auto-push-interval",
        type=int,
        default=180,
        help="Seconds between checking Health/WorkBench data changes for auto-push (default 180)",
    )
    p_dm.add_argument(
        "--auto-push-cooldown",
        type=int,
        default=300,
        help="Minimum seconds between auto-push launches per QuickApp (default 300)",
    )
    p_dm.add_argument(
        "--queue-sweep-interval",
        type=int,
        default=5400,
        help="Seconds between idle watchface queue sweeps per QuickApp (default 5400; 0 disables)",
    )
    p_dm.add_argument(
        "--no-desk-coach",
        action="store_true",
        help="Disable sedentary/hydration/flow native wrist notifications",
    )
    p_dm.add_argument(
        "--sedentary-min",
        type=int,
        default=55,
        help="Continuous awake sedentary minutes before native wrist stand-up reminder (default 55)",
    )
    p_dm.add_argument(
        "--no-smart-spo2",
        action="store_true",
        help="Disable context-aware periodic rest-window SpO2 scheduler",
    )
    p_dm.add_argument(
        "--spo2-interval",
        type=int,
        default=10800,
        help="Minimum seconds between awake rest-window SpO2 checks in normal tier (default 10800 = 180m)",
    )
    p_dm.add_argument(
        "--spo2-sleep-interval",
        type=int,
        default=9000,
        help="Minimum seconds between sleep rest-window SpO2 checks in normal tier (default 9000 = 150m)",
    )
    p_dm.add_argument(
        "--spo2-window",
        type=int,
        default=240,
        help="Seconds to keep SpO2 mode=ALL_DAY open per rest window before turning OFF (default 240 = 4m)",
    )
    p_dm.add_argument(
        "--phone-failover-timeout",
        type=int,
        default=1200,
        help="Seconds of Phone Bridge silence before NAS standby takes over RFCOMM Ch5 (default 1200 = 20m; 0 disables)",
    )
    p_dm.add_argument(
        "--rpk-packages",
        default="com.jason.healthband,com.jason.workbench,com.jason.football,com.jason.focus",
        help="Comma-separated Vela QuickApp package IDs to keep CONNECTED",
    )

    p_inst = sub.add_parser("install-rpk", help="Install/update a Vela .rpk directly onto Mi Band 11 over SPP")
    p_inst.add_argument("rpk_path", help="Path to compiled .rpk file")
    p_inst.add_argument("--mac", default="", help="Override MIBAND_BLE_MAC")
    p_inst.add_argument("--timeout", type=float, default=20.0, help="Connect timeout seconds")

    p_wf = sub.add_parser("watchface-list", help="List installed watchfaces on Mi Band 11")
    p_wf.add_argument("--mac", default="", help="Override MIBAND_BLE_MAC")
    p_wf.add_argument("--timeout", type=float, default=15.0, help="Connect timeout seconds")

    p_wfi = sub.add_parser("install-watchface", help="Install a WatchFace V2 (.face/.bin) directly onto Mi Band 11")
    p_wfi.add_argument("face_path", help="Path to .face/.bin file")
    p_wfi.add_argument("--mac", default="", help="Override MIBAND_BLE_MAC")
    p_wfi.add_argument("--activate", action="store_true", help="Immediately activate after install")
    p_wfi.add_argument("--timeout", type=float, default=20.0, help="Connect timeout seconds")

    p_wfb = sub.add_parser("build-watchface", help="Build live JasonHub Lua watchface seeded with current Health + WorkBench data")
    p_wfb.add_argument("--out", default="", help="Output .face path (default: <data_dir>/rpk/jason_hub_v1.face)")
    p_wfb.add_argument("--id", default="167299100", help="Numeric watchface ID")
    p_wfb.add_argument("--name", default="个人中枢", help="Watchface display name")
    p_wfb.add_argument("--install", action="store_true", help="Also OTA-install directly onto Mi Band 11")
    p_wfb.add_argument("--activate", action="store_true", help="Also activate after install")

    p_ntf = sub.add_parser("notify", help="Push a native MiWear notification + vibration directly to Mi Band 11")
    p_ntf.add_argument("--title", required=True, help="Notification title (max 32 chars)")
    p_ntf.add_argument("--body", default="", help="Notification body (max 240 chars)")
    p_ntf.add_argument("--app-name", default="个人中枢", help="App display name")
    p_ntf.add_argument("--mac", default="", help="Override MIBAND_BLE_MAC")
    p_ntf.add_argument("--timeout", type=float, default=15.0, help="Connect timeout seconds")

    sub.add_parser("backfill-raw", help="Re-parse all archived raw_bin/*.bin files into health_raw.db (upgrades v4 g2/g6 fields)")
    sub.add_parser("desk-status", help="Show current 4-state wrist classifier, PC presence, and Desk Coach state")
    sub.add_parser("mcp-serve", help="Run zero-dep Model Context Protocol (MCP JSON-RPC 2.0) server over stdio")

    p_smem = sub.add_parser("sync-memory", help="Idempotently sync daily wearable digests to MR-Mem TrueSpan v4.1.1 & Statebar")
    p_smem.add_argument("--target", choices=["mrmem", "statebar", "all"], default="all", help="Target service")
    p_smem.add_argument("--since", default=None, help="Only consider dates >= YYYY-MM-DD")
    p_smem.add_argument("--force", action="store_true", help="Re-send even if payload hash unchanged")
    p_smem.add_argument("--dry-run", action="store_true", help="Preview episodes without HTTP POST")

    p_mprop = sub.add_parser("memory-propose", help="Generate a reviewable Daily Action Record draft (DRAFT; never writes MR-Mem)")
    p_mprop.add_argument("--date", default="", help="Optional YYYY-MM-DD date (default: today)")
    p_mprop.add_argument("--force", action="store_true", help="Create a new revision even if source hash unchanged")

    p_mlist = sub.add_parser("memory-list", help="List staged/certified/committed/rolled-back Daily Action Record proposals")
    p_mlist.add_argument("--status", default="", help="Filter by status (DRAFT|EDITED|APPROVED|COMMITTED|ROLLED_BACK|SUPERSEDED)")
    p_mlist.add_argument("--date", default="", help="Filter by YYYY-MM-DD")
    p_mlist.add_argument("--limit", type=int, default=20, help="Max rows")

    p_mapp = sub.add_parser("memory-approve", help="Certify an Action Record proposal and optionally commit to MR-Mem")
    p_mapp.add_argument("proposal_id", help="Proposal ID (e.g. mp-20261216-r1-xxxxxx)")
    p_mapp.add_argument("--actor", default="owner", help="Certifying actor name")
    p_mapp.add_argument("--note", default="", help="Approval note")
    p_mapp.add_argument("--no-commit", action="store_true", help="Only mark APPROVED without POSTing to MR-Mem yet")

    p_mrb = sub.add_parser("memory-rollback", help="Roll back a proposal and physically purge its MR-Mem session if committed")
    p_mrb.add_argument("proposal_id", help="Proposal ID to roll back")
    p_mrb.add_argument("--reason", required=True, help="Mandatory audit reason for rollback")
    p_mrb.add_argument("--actor", default="owner", help="Operator name")

    p_agent = sub.add_parser("run-health-agent", help="Run proactive health intervention closed-loop (EWMA -> MR-Mem -> Guardrail -> Band)")
    p_agent.add_argument("--date", default="", help="Optional YYYY-MM-DD anchor date")
    p_agent.add_argument("--live", action="store_true", help="Live mode: enqueue wrist outbox alert & write back to MR-Mem (default: dry-run)")
    p_agent.add_argument("--write-memory", action="store_true", help="Write episodic trace to MR-Mem/Statebar even in dry-run")
    p_agent.add_argument("--force", action="store_true", help="Bypass cooldown/daily-budget guardrails for explicit operator runs")

    p_cs = sub.add_parser("calibrate-sleep", help="Evidence-based sleep boundary calibration, stage reconstruction & rollback")
    p_cs.add_argument("--start-ts-ms", type=int, default=0, help="Existing sleep session start_ts_ms")
    p_cs.add_argument("--date", default="", help="Select longest sleep session on wake_date (YYYY-MM-DD) when --start-ts-ms omitted")
    p_cs.add_argument("--new-start-ms", type=int, default=0, help="Explicit calibrated start_ts_ms (default: auto-detect)")
    p_cs.add_argument("--new-wake-ms", type=int, default=0, help="Explicit calibrated wakeup_ts_ms (default: auto-detect)")
    p_cs.add_argument(
        "--mode",
        choices=["auto", "dehysteresis", "reconstruct", "boundaries_only"],
        default="auto",
        help="Calibration mode (default: auto)",
    )
    p_cs.add_argument("--revert", type=int, default=0, help="Revert calibration history ID back to pre-calibration snapshot")
    p_cs.add_argument("--list-history", action="store_true", help="List recent reversible sleep calibration snapshots")

    args = parser.parse_args(argv)
    config = Config.from_env(Path(args.data_dir) if args.data_dir else None)
    store = HealthRawStore(config.raw_db_path)

    if args.cmd == "import-db":
        if args.push and not args.dry_run:
            pipeline = IngestPipeline(config, store)
            out = pipeline.ingest_file(Path(args.path), push=True, archive=not args.no_archive)
        else:
            report = import_gadgetbridge_file(
                Path(args.path),
                store,
                device_id=config.device_id,
                tz=config.tzinfo,
                mac_suffix=config.ble_mac_suffix,
            )
            out = {"ok": True, "import": asdict(report)}
            if args.dry_run and report.affected_dates:
                ps = push_days_to_nutrition(store, config, dates=report.affected_dates, dry_run=True)
                out["nutritionPush"] = asdict(ps)
        print(json.dumps(out, ensure_ascii=False, indent=2))
        return 0

    if args.cmd == "push-nutrition":
        ps = push_days_to_nutrition(
            store, config, since=args.since, force=args.force, dry_run=args.dry_run
        )
        print(json.dumps(asdict(ps), ensure_ascii=False, indent=2))
        return 0 if ps.pushed_failed == 0 else 1

    if args.cmd == "daily":
        dates = store.list_all_dates(device_id=config.device_id, since=args.since)
        days = [aggregate_day(store, d, device_id=config.device_id, tz=config.tzinfo).to_dict() for d in dates]
        print(json.dumps({"ok": True, "count": len(days), "days": days}, ensure_ascii=False, indent=2))
        return 0

    if args.cmd == "status":
        print(json.dumps({"ok": True, "dbPath": str(config.raw_db_path), **store.stats()}, ensure_ascii=False, indent=2))
        return 0

    if args.cmd == "band-summary":
        print(json.dumps(build_band_summary(store, config), ensure_ascii=False, indent=2))
        return 0

    if args.cmd == "wb-summary":
        print(json.dumps(build_workbench_summary(config), ensure_ascii=False, indent=2))
        return 0

    if args.cmd == "scan-inbox":
        pipeline = IngestPipeline(config, store)
        results = pipeline.scan_inbox_once()
        print(json.dumps({"ok": True, "processed": len(results), "results": results}, ensure_ascii=False, indent=2))
        return 0

    if args.cmd == "serve":
        run_server(config, store)
        return 0

    if args.cmd in ("web-console", "football-web"):
        run_web_console(config, store, host=args.host, port=args.port)
        return 0

    if args.cmd == "ble-probe":
        ble_args = [
            "--adapter",
            args.adapter or config.ble_adapter,
            "--mac",
            args.mac or config.ble_mac,
            "--mac-suffix",
            args.mac_suffix or config.ble_mac_suffix,
            "--timeout",
            str(args.timeout),
        ]
        if args.inspect_gatt:
            ble_args.append("--inspect-gatt")
        return ble_probe.main(ble_args)

    if args.cmd == "ble-handshake":
        mac = (args.mac or config.ble_mac).strip()
        if not mac:
            print(json.dumps({"ok": False, "error": "MIBAND_BLE_MAC is required"}, ensure_ascii=False), file=sys.stderr)
            return 1
        key = load_auth_key(config.ble_authkey_hex, config.ble_authkey_file)

        async def _run_hs() -> dict:
            client = XiaomiBleV2Client(mac, key, adapter=config.ble_adapter, transport=args.transport)
            try:
                await client.connect_and_authenticate(timeout=args.timeout)
                dev_info = await client.fetch_device_info()
                bat = await client.fetch_battery()
                rpks = await client.fetch_rpk_list()
                res: dict = {
                    "ok": True,
                    "mac": mac,
                    "authKey": redact_auth_key(key),
                    "deviceInfo": asdict(dev_info) if dev_info else None,
                    "battery": asdict(bat) if bat else None,
                    "rpks": [{"id": r.app_id, "name": r.name, "shaLen": len(r.sha)} for r in rpks],
                }
                if args.sync_calendar or args.sync_rpk:
                    summary = build_band_summary(store, config)
                    if args.sync_calendar:
                        events = build_health_calendar_events(summary, config.tzinfo)
                        await client.sync_calendar_events(events)
                        res["calendarSynced"] = [e.title for e in events]
                    if args.sync_rpk:
                        sent = await client.send_rpk_json(args.sync_rpk, summary)
                        res["rpkSynced"] = {"package": args.sync_rpk, "sent": sent}
                return res
            finally:
                await client.disconnect()

        try:
            out = asyncio.run(_run_hs())
        except Exception as exc:
            msg = str(exc) or type(exc).__name__
            print(json.dumps({"ok": False, "error": f"{type(exc).__name__}: {msg}"}, ensure_ascii=False, indent=2), file=sys.stderr)
            return 1
        print(json.dumps(out, ensure_ascii=False, indent=2))
        return 0

    if args.cmd == "sync-band":
        mac = (args.mac or config.ble_mac).strip()
        if not mac:
            print(json.dumps({"ok": False, "error": "MIBAND_BLE_MAC is required"}, ensure_ascii=False), file=sys.stderr)
            return 1
        key = load_auth_key(config.ble_authkey_hex, config.ble_authkey_file)

        async def _run_sync() -> dict:
            client = XiaomiBleV2Client(mac, key, adapter=config.ble_adapter, transport="spp")
            try:
                await client.connect_and_authenticate(timeout=args.timeout)
                raw_bin_dir = config.data_dir / "raw_bin"
                raw_files = await client.fetch_activity_files(
                    raw_bin_dir=raw_bin_dir,
                    ack_on_device=args.ack_on_device,
                )
                parsed = [
                    parse_activity_file(
                        fid,
                        data,
                        device_id=config.device_id,
                        tz=config.tzinfo,
                        source="nas_ble",
                    )
                    for fid, data in raw_files
                ]
                counts = commit_parsed_files(store, parsed, source="nas_ble")
                res: dict = {
                    "ok": True,
                    "mac": mac,
                    "files": [
                        {
                            "label": pf.file_id.label,
                            "filename": pf.file_id.filename,
                            "bytes": pf.raw_len,
                            "parser": pf.parser_name,
                            "sleepSessions": len(pf.sleep_sessions),
                            "sleepStages": len(pf.sleep_stages),
                            "dailySummaries": len(pf.daily_summaries),
                            "activityMinutes": len(pf.activity_minutes),
                        }
                        for pf in parsed
                    ],
                    "ingested": counts,
                }
                affected = counts.get("affected_dates") or []
                if affected and not args.no_push:
                    ps = push_days_to_nutrition(store, config, dates=affected)
                    res["nutritionPush"] = asdict(ps)
                res["daily"] = [
                    aggregate_day(store, d, device_id=config.device_id, tz=config.tzinfo).to_dict()
                    for d in affected
                ]
                if args.sync_calendar or args.sync_rpk:
                    summary = build_band_summary(store, config)
                    if args.sync_calendar:
                        events = build_health_calendar_events(summary, config.tzinfo)
                        await client.sync_calendar_events(events)
                        res["calendarSynced"] = [e.title for e in events]
                    if args.sync_rpk:
                        sent = await client.send_rpk_json(args.sync_rpk, summary)
                        res["rpkSynced"] = {"package": args.sync_rpk, "sent": sent}
                return res
            finally:
                await client.disconnect()

        try:
            out = asyncio.run(_run_sync())
        except Exception as exc:
            msg = str(exc) or type(exc).__name__
            print(json.dumps({"ok": False, "error": f"{type(exc).__name__}: {msg}"}, ensure_ascii=False, indent=2), file=sys.stderr)
            return 1
        print(json.dumps(out, ensure_ascii=False, indent=2))
        return 0

    if args.cmd == "ble-daemon":
        import time

        mac = (args.mac or config.ble_mac).strip()
        if not mac:
            print(json.dumps({"ok": False, "error": "MIBAND_BLE_MAC is required"}, ensure_ascii=False), file=sys.stderr)
            return 1
        key = load_auth_key(config.ble_authkey_hex, config.ble_authkey_file)
        log = logging.getLogger("miband_sync.daemon")

        async def _run_daemon() -> None:
            backoff = 5
            last_cal_hash = ""
            auto_push_enabled = not args.no_auto_push_rpk
            desk_coach_enabled = not args.no_desk_coach
            desk_coach = DeskCoach(
                config.data_dir,
                sedentary_min=int(args.sedentary_min),
            )
            coordinator = AutoPushCoordinator(
                AutoPushStateStore(config.data_dir / "auto_push_state.json"),
                cooldown_sec=float(args.auto_push_cooldown),
                queue_sweep_interval_sec=float(args.queue_sweep_interval),
            )
            smart_spo2_enabled = not args.no_smart_spo2
            spo2_sched = SmartSpo2Scheduler(
                coordinator,
                awake_interval_sec=float(args.spo2_interval),
                sleep_interval_sec=float(args.spo2_sleep_interval),
                window_sec=float(args.spo2_window),
            )

            from .daemon import evaluate_master_lease, write_nas_master_state

            last_standby_log_ts = 0.0
            while True:
                lease = evaluate_master_lease(
                    config.data_dir,
                    phone_timeout_sec=float(args.phone_failover_timeout),
                )
                if not lease["nasShouldConnect"]:
                    write_nas_master_state(config.data_dir, mode="standby", reason=lease["reason"])
                    now_m = time.monotonic()
                    if now_m - last_standby_log_ts >= 300.0:
                        log.info(
                            "Phone master active (age=%ss) — NAS standby yielding RFCOMM Ch5",
                            lease.get("phoneAgeSec"),
                        )
                        last_standby_log_ts = now_m
                    await asyncio.sleep(15.0)
                    continue

                write_nas_master_state(config.data_dir, mode="active", reason=lease["reason"])
                last_standby_log_ts = 0.0
                loop = asyncio.get_running_loop()
                rpk_queue: asyncio.Queue[tuple] = asyncio.Queue()

                def _on_rpk(ref, payload: bytes) -> None:
                    rx_ts = time.monotonic()
                    loop.call_soon_threadsafe(rpk_queue.put_nowait, (ref, payload, rx_ts))

                client = XiaomiBleV2Client(
                    mac,
                    key,
                    adapter=config.ble_adapter,
                    transport="spp",
                    on_rpk_message=_on_rpk,
                    auto_accept_rpk=True,
                )
                try:
                    await client.connect_and_authenticate(timeout=15.0)
                    backoff = 5
                    bat = await client.fetch_battery()
                    await client.fetch_rpk_list()
                    installed_pkgs = {a.app_id for a in client.rpk_apps}
                    for pkg in [p.strip() for p in args.rpk_packages.split(",") if p.strip()]:
                        if await client.sync_rpk_status(pkg, connected=True):
                            log.info("Notified band: %s companion status = CONNECTED", pkg)
                    try:
                        await client.set_notification_screen_on(True)
                    except Exception:
                        pass
                    # Reload persisted state fresh from disk on failover/reconnect so phone-bridge
                    # updates (windowOpen, manualSick, hashes) are never lost or clobbered!
                    coordinator.last_hashes = coordinator.state_store.load()
                    coordinator._meta = coordinator.state_store.load_meta()
                    spo2_sched.reload()
                    if smart_spo2_enabled and spo2_sched.needs_recovery_close():
                        try:
                            if await client.set_spo2_mode(SPO2_MODE_OFF):
                                spo2_sched.mark_closed(count_as_done=False)
                                log.info("SmartSpO2: closed dangling open window on reconnect -> mode=OFF")
                        except Exception as exc:
                            log.warning("SmartSpO2 recovery close error: %s", exc)
                    log.info("Daemon online with %s (battery=%s%%)", mac, bat.level if bat else "?")

                    init_m = time.monotonic()
                    # Respect persisted last health sync age across brief BT reconnects / daemon restarts
                    prev_health_age = coordinator.get_last_health_sync_age()
                    last_health_ts = init_m - min(float(args.health_interval), prev_health_age)
                    last_battery_ts = init_m
                    last_ui_ts = init_m - args.ui_interval
                    last_push_check_ts = init_m - max(0, args.auto_push_interval - 10)
                    follow_up_push = False
                    band_idle = False
                    coordinator.reset_connection_state()

                    async def _drain_rpk_queue() -> None:
                        nonlocal last_cal_hash
                        while not rpk_queue.empty():
                            ref, payload, rx_ts = rpk_queue.get_nowait()
                            res = await handle_rpk_command(
                                client,
                                store,
                                config,
                                coordinator,
                                ref,
                                payload,
                                sync_calendar=args.sync_calendar,
                                now=time.monotonic(),
                                rx_ts=rx_ts,
                            )
                            if res.get("calendar_invalidated"):
                                last_cal_hash = ""

                    last_lease_check_ts = init_m
                    while not client.disconnected_event.is_set():
                        # 0a. Phone ⇄ NAS automatic yield: immediately release RFCOMM Ch5 if Phone Bridge returns
                        if float(args.phone_failover_timeout) > 0 and (time.monotonic() - last_lease_check_ts >= 15.0):
                            last_lease_check_ts = time.monotonic()
                            cur_lease = evaluate_master_lease(
                                config.data_dir,
                                phone_timeout_sec=float(args.phone_failover_timeout),
                            )
                            if not cur_lease["nasShouldConnect"]:
                                log.info(
                                    "Phone master returned (age=%ss) — disconnecting NAS failover cleanly",
                                    cur_lease.get("phoneAgeSec"),
                                )
                                write_nas_master_state(config.data_dir, mode="standby", reason="yielded_to_phone")
                                break

                        # 0. Always service queued user/QuickApp commands first so pre-queued manual
                        # opens are never raced by a subsequent auto-push launch.
                        await _drain_rpk_queue()

                        # 1. Periodic health/sleep/nap pull (relaxed to 45m while sleeping/idle)
                        eff_health_interval = max(args.health_interval, 2700) if band_idle else args.health_interval
                        if time.monotonic() - last_health_ts >= eff_health_interval:
                            try:
                                raw_files = await client.fetch_activity_files(
                                    raw_bin_dir=config.data_dir / "raw_bin",
                                    ack_on_device=False,
                                    ack_archived=True,
                                    skip_existing_past=True,
                                )
                                parsed = [
                                    parse_activity_file(
                                        fid, data, device_id=config.device_id, tz=config.tzinfo, source="nas_ble"
                                    )
                                    for fid, data in raw_files
                                ]
                                counts = commit_parsed_files(store, parsed, source="nas_ble")
                                affected = counts.get("affected_dates") or []
                                if affected:
                                    ps = await asyncio.to_thread(push_days_to_nutrition, store, config, dates=affected)
                                    log.info(
                                        "Health sync done: files=%d sleep=%d min=%d pushed_ok=%d",
                                        counts["files"],
                                        counts["sleep_sessions"],
                                        counts["activity_minutes"],
                                        ps.pushed_ok,
                                    )
                                bstate_info = await asyncio.to_thread(
                                    store.classify_band_activity_state, config.device_id
                                )
                                new_idle = bstate_info.get("state") in ("SLEEP", "OFF_WRIST")
                                if new_idle != band_idle:
                                    band_idle = new_idle
                                    log.info(
                                        "Band activity state -> %s (%s: queue_sweep %s, health_interval=%ds)",
                                        bstate_info.get("state"),
                                        "IDLE/SLEEP" if band_idle else "ACTIVE/AWAKE",
                                        "paused" if band_idle else "active",
                                        max(args.health_interval, 2700) if band_idle else args.health_interval,
                                    )
                                last_health_ts = time.monotonic()
                                coordinator.note_health_sync()
                            except Exception as exc:
                                log.warning("Health sync cycle error: %s", exc)
                                last_health_ts = time.monotonic()

                        # 1b. Hourly battery telemetry sample for drain tracking (1 tiny packet/hr)
                        if time.monotonic() - last_battery_ts >= 3600:
                            try:
                                bat_now = await client.fetch_battery()
                                if bat_now:
                                    log.info("Battery check: %s%% (state=%s)", bat_now.level, bat_now.state)
                            except Exception as exc:
                                log.debug("Hourly battery check error: %s", exc)
                            last_battery_ts = time.monotonic()

                        # 2. Optional Calendar widget refresh when summary changes
                        if args.sync_calendar and (time.monotonic() - last_ui_ts >= args.ui_interval):
                            try:
                                summary = await asyncio.to_thread(build_band_summary, store, config)
                                cal_hash = content_hash(summary)
                                if cal_hash != last_cal_hash:
                                    events = build_health_calendar_events(summary, config.tzinfo)
                                    await client.sync_calendar_events(events)
                                    last_cal_hash = cal_hash
                                    log.info("Refreshed native Calendar widget (%d cards)", len(events))
                                last_ui_ts = time.monotonic()
                            except Exception as exc:
                                log.warning("Calendar widget refresh error: %s", exc)
                                last_ui_ts = time.monotonic()

                        # Drain any RPK messages that arrived during health/calendar sync before auto-push
                        await _drain_rpk_queue()

                        # 2b. Change-triggered auto-push via RPK_LAUNCH + autoClose (at most 1 app per check)
                        push_now = time.monotonic()
                        due_check = (push_now - last_push_check_ts >= args.auto_push_interval) or follow_up_push
                        if auto_push_enabled and due_check and not coordinator.has_active_wake(push_now):
                            last_push_check_ts = push_now
                            follow_up_push = False
                            try:
                                _launched, more_pending = await maybe_auto_push_once(
                                    client,
                                    store,
                                    config,
                                    coordinator,
                                    installed_pkgs,
                                    idle_mode=band_idle,
                                )
                                follow_up_push = more_pending
                            except Exception as exc:
                                log.warning("Auto-push check error: %s", exc)

                            # 2c. Desk Coach: 4-state wrist + PC heartbeat + WorkBench/Water native alert
                            if desk_coach_enabled:
                                try:
                                    from datetime import datetime as _dt

                                    binfo = await asyncio.to_thread(
                                        store.classify_band_activity_state, config.device_id
                                    )
                                    is_now_idle = (
                                        binfo.get("state") in ("SLEEP", "OFF_WRIST")
                                        or bool(binfo.get("sleep_signal"))
                                    )
                                    if is_now_idle != band_idle:
                                        band_idle = is_now_idle
                                        log.info(
                                            "Band activity state -> %s (%s: queue_sweep %s, health_interval=%ds)",
                                            binfo.get("state"),
                                            "IDLE/SLEEP" if band_idle else "ACTIVE/AWAKE",
                                            "paused" if band_idle else "active",
                                            max(args.health_interval, 2700) if band_idle else args.health_interval,
                                        )
                                    sinfo = await asyncio.to_thread(
                                        store.get_latest_stress, config.device_id
                                    )
                                    wb_snap = await asyncio.to_thread(build_workbench_summary, config)
                                    local_day = _dt.now(config.tzinfo).strftime("%Y-%m-%d")
                                    alert = desk_coach.evaluate(
                                        binfo,
                                        wb_summary=wb_snap if wb_snap.get("ok") else None,
                                        stress_info=sinfo,
                                        local_day=local_day,
                                    )
                                    if alert is not None and not band_idle:
                                        FocusSessionStore(config.data_dir).set_pending_alert(
                                            tab="break",
                                            title=alert.title,
                                            body=alert.body,
                                            reason=alert.reason,
                                        )
                                        await client.send_notification(
                                            alert.title,
                                            alert.body,
                                            app_name=alert.app_name,
                                            tz=config.tzinfo,
                                        )
                                        if "com.jason.focus" in installed_pkgs:
                                            await client.launch_rpk("com.jason.focus")
                                        log.info(
                                            "DeskCoach alert fired (%s, seated=%dm) + launched com.jason.focus: %s | %s",
                                            alert.reason,
                                            alert.seated_min,
                                            alert.title,
                                            alert.body,
                                        )
                                except Exception as exc:
                                    log.warning("DeskCoach check error: %s", exc)

                            # 2c2. Adaptive dual-tier SmartSpO2 rest-window scheduler (opens mode=2 for ~4m only when stationary)
                            if smart_spo2_enabled:
                                spo2_sched.reload()
                            if smart_spo2_enabled and not spo2_sched.window_open:
                                try:
                                    from .smart_spo2 import (
                                        detect_low_spo2_status,
                                        evaluate_physiological_vigilance,
                                        query_recent_spo2_samples,
                                    )

                                    sp_binfo = await asyncio.to_thread(
                                        store.classify_band_activity_state, config.device_id
                                    )
                                    sp_pc = await asyncio.to_thread(load_pc_presence, config.data_dir)
                                    sp_recent = await asyncio.to_thread(
                                        query_recent_spo2_samples, store, config.device_id
                                    )
                                    sp_now = time.time()
                                    sp_low = detect_low_spo2_status(
                                        sp_recent,
                                        now_ts=sp_now,
                                        low_threshold=spo2_sched.low_spo2_threshold,
                                    )
                                    await asyncio.to_thread(
                                        evaluate_physiological_vigilance,
                                        store,
                                        config,
                                        spo2_sched,
                                        recent_spo2_samples=sp_recent,
                                        low_spo2_override=sp_low,
                                        now_ts=sp_now,
                                    )
                                    sp_latest = sp_recent[0] if sp_recent else None
                                    needs_ret = bool(sp_low["pendingConfirmation"]) or (
                                        bool(sp_low["confirmedLow"])
                                        and str(sp_low.get("confirmReason") or "") == "severe_low_spo2"
                                    )
                                    sp_rest = sp_low.get("latestResting")
                                    if needs_ret and isinstance(sp_rest, dict):
                                        sp_last_ms = int(sp_rest["tsMs"])
                                        sp_last_val = int(sp_rest["spo2"])
                                        sp_last_resting = True
                                    else:
                                        sp_last_ms = (
                                            int(sp_latest["tsMs"])
                                            if sp_latest
                                            else await asyncio.to_thread(store.get_latest_spo2_ts_ms, config.device_id)
                                        )
                                        sp_last_val = int(sp_latest["spo2"]) if sp_latest else None
                                        sp_last_resting = bool(sp_latest["resting"]) if sp_latest else True
                                    ok_open, reason = spo2_sched.should_open_window(
                                        sp_binfo,
                                        sp_pc,
                                        latest_spo2_ts_ms=sp_last_ms,
                                        latest_spo2_value=sp_last_val,
                                        latest_spo2_resting=sp_last_resting,
                                        now_wall=sp_now,
                                    )
                                    if ok_open:
                                        if await client.set_spo2_mode(SPO2_MODE_ALL_DAY):
                                            ret_ts = sp_last_ms if reason.startswith("low_spo2_retest(") else None
                                            spo2_sched.mark_opened(now_wall=sp_now, retest_for_ts_ms=ret_ts)
                                            log.info(
                                                "SmartSpO2: opened %ds rest window (%s) -> mode=ALL_DAY",
                                                int(spo2_sched.window_sec),
                                                reason,
                                            )
                                    else:
                                        log.debug("SmartSpO2 skip: %s", reason)
                                except Exception as exc:
                                    log.warning("SmartSpO2 open check error: %s", exc)

                        # 2c3. Close active SpO2 rest window promptly once window_sec elapses (<=2s precision)
                        if smart_spo2_enabled and spo2_sched.should_close_window():
                            try:
                                if await client.set_spo2_mode(SPO2_MODE_OFF):
                                    spo2_sched.mark_closed(count_as_done=True)
                                    log.info(
                                        "SmartSpO2: closed rest window after %ds -> mode=OFF",
                                        int(spo2_sched.window_sec),
                                    )
                            except Exception as exc:
                                log.warning("SmartSpO2 close error: %s", exc)

                        # 2d. Check due NAS-backed Focus Pomodoro completion every loop (<=2s precision, screen OFF)
                        try:
                            from datetime import datetime as _dt

                            fstore_due = FocusSessionStore(config.data_dir)
                            due_act = fstore_due.peek_due_session()
                            if due_act is not None:
                                # Pull fresh today activity right before scoring so final minutes of HR/steps are included
                                try:
                                    raw_f = await client.fetch_activity_files(
                                        raw_bin_dir=config.data_dir / "raw_bin",
                                        ack_on_device=False,
                                        ack_archived=True,
                                        skip_existing_past=True,
                                    )
                                    parsed_f = [
                                        parse_activity_file(
                                            fid, data, device_id=config.device_id, tz=config.tzinfo, source="nas_ble"
                                        )
                                        for fid, data in raw_f
                                    ]
                                    commit_parsed_files(store, parsed_f, source="nas_ble")
                                except Exception as sync_exc:
                                    log.debug("Pre-score activity pull skipped: %s", sync_exc)
                                st_ms = int(float(due_act.get("startTs") or (time.time() - 1500)) * 1000)
                                en_ms = int(time.time() * 1000)
                                act_rows, rhr_val = await asyncio.to_thread(
                                    store.get_activity_window, config.device_id, st_ms, en_ms
                                )
                                f_alert = fstore_due.pop_due_alert(
                                    activity_rows=act_rows,
                                    rhr=rhr_val,
                                    local_day=_dt.now(config.tzinfo).strftime("%Y-%m-%d"),
                                )
                                if f_alert is not None:
                                    fstore_due.set_pending_alert(
                                        tab="focus",
                                        title=f_alert.title,
                                        body=f_alert.body,
                                        reason=f_alert.reason,
                                    )
                                    await client.send_notification(
                                        f_alert.title,
                                        f_alert.body,
                                        app_name=f_alert.app_name,
                                        tz=config.tzinfo,
                                    )
                                    if "com.jason.focus" in installed_pkgs:
                                        await client.launch_rpk("com.jason.focus")
                                    log.info("Focus Pomodoro due alert sent + launched com.jason.focus: %s | %s", f_alert.title, f_alert.body)
                        except Exception as exc:
                            log.warning("Focus Pomodoro check error: %s", exc)

                        # 3. Wait briefly for incoming RPK messages or disconnect
                        try:
                            ref, payload, rx_ts = await asyncio.wait_for(rpk_queue.get(), timeout=2.0)
                            res = await handle_rpk_command(
                                client,
                                store,
                                config,
                                coordinator,
                                ref,
                                payload,
                                sync_calendar=args.sync_calendar,
                                now=time.monotonic(),
                                rx_ts=rx_ts,
                            )
                            if res.get("calendar_invalidated"):
                                last_cal_hash = ""
                        except asyncio.TimeoutError:
                            pass
                except asyncio.CancelledError:
                    raise
                except Exception as exc:
                    log.info("Band not reachable or disconnected (%s); retrying in %ds...", exc, backoff)
                finally:
                    if smart_spo2_enabled and spo2_sched.window_open and not client.disconnected_event.is_set():
                        try:
                            if await client.set_spo2_mode(SPO2_MODE_OFF, timeout=3.0):
                                spo2_sched.mark_closed(count_as_done=False)
                                log.info("SmartSpO2: closed active window on shutdown -> mode=OFF")
                        except Exception:
                            pass
                    await client.disconnect()
                await asyncio.sleep(backoff)
                backoff = min(120, backoff * 2)

        try:
            asyncio.run(_run_daemon())
        except KeyboardInterrupt:
            return 0
        return 0

    if args.cmd == "install-rpk":
        mac = (args.mac or config.ble_mac).strip()
        if not mac:
            print(json.dumps({"ok": False, "error": "MIBAND_BLE_MAC is required"}, ensure_ascii=False), file=sys.stderr)
            return 1
        key = load_auth_key(config.ble_authkey_hex, config.ble_authkey_file)

        async def _run_install() -> dict:
            client = XiaomiBleV2Client(mac, key, adapter=config.ble_adapter, transport="spp")
            try:
                await client.connect_and_authenticate(timeout=args.timeout)
                return await client.install_rpk(Path(args.rpk_path))
            finally:
                await client.disconnect()

        try:
            out = asyncio.run(_run_install())
        except Exception as exc:
            print(json.dumps({"ok": False, "error": f"{type(exc).__name__}: {exc}"}, ensure_ascii=False, indent=2), file=sys.stderr)
            return 1
        print(json.dumps(out, ensure_ascii=False, indent=2))
        return 0 if out.get("ok") else 1

    if args.cmd == "watchface-list":
        mac = (args.mac or config.ble_mac).strip()
        if not mac:
            print(json.dumps({"ok": False, "error": "MIBAND_BLE_MAC is required"}, ensure_ascii=False), file=sys.stderr)
            return 1
        key = load_auth_key(config.ble_authkey_hex, config.ble_authkey_file)

        async def _run_wf() -> dict:
            client = XiaomiBleV2Client(mac, key, adapter=config.ble_adapter, transport="spp")
            try:
                await client.connect_and_authenticate(timeout=args.timeout)
                wfs = await client.fetch_watchface_list()
                return {"ok": True, "watchfaces": [asdict(w) for w in wfs]}
            finally:
                await client.disconnect()

        try:
            out = asyncio.run(_run_wf())
        except Exception as exc:
            print(json.dumps({"ok": False, "error": f"{type(exc).__name__}: {exc}"}, ensure_ascii=False, indent=2), file=sys.stderr)
            return 1
        print(json.dumps(out, ensure_ascii=False, indent=2))
        return 0

    if args.cmd == "install-watchface":
        mac = (args.mac or config.ble_mac).strip()
        if not mac:
            print(json.dumps({"ok": False, "error": "MIBAND_BLE_MAC is required"}, ensure_ascii=False), file=sys.stderr)
            return 1
        key = load_auth_key(config.ble_authkey_hex, config.ble_authkey_file)

        async def _run_wfi() -> dict:
            client = XiaomiBleV2Client(mac, key, adapter=config.ble_adapter, transport="spp")
            try:
                await client.connect_and_authenticate(timeout=args.timeout)
                return await client.install_watchface(Path(args.face_path), activate=args.activate)
            finally:
                await client.disconnect()

        try:
            out = asyncio.run(_run_wfi())
        except Exception as exc:
            print(json.dumps({"ok": False, "error": f"{type(exc).__name__}: {exc}"}, ensure_ascii=False, indent=2), file=sys.stderr)
            return 1
        print(json.dumps(out, ensure_ascii=False, indent=2))
        return 0 if out.get("ok") else 1

    if args.cmd == "build-watchface":
        health_s = build_band_summary(store, config)
        wb_s = build_workbench_summary(config)
        out_path = Path(args.out) if args.out else (config.data_dir / "rpk" / "jason_hub_v1.face")
        built = build_dashboard_watchface(
            out_path,
            health_summary=health_s,
            wb_summary=wb_s,
            wf_id=args.id,
            name=args.name,
        )
        res: dict = {"ok": True, "path": str(built), "size": built.stat().st_size, "id": args.id, "name": args.name}
        if args.install:
            mac = (config.ble_mac).strip()
            key = load_auth_key(config.ble_authkey_hex, config.ble_authkey_file)

            async def _run_inst() -> dict:
                client = XiaomiBleV2Client(mac, key, adapter=config.ble_adapter, transport="spp")
                try:
                    await client.connect_and_authenticate(timeout=20.0)
                    return await client.install_watchface(built, activate=args.activate)
                finally:
                    await client.disconnect()

            res["install"] = asyncio.run(_run_inst())
        print(json.dumps(res, ensure_ascii=False, indent=2))
        return 0

    if args.cmd == "notify":
        mac = (args.mac or config.ble_mac).strip()
        if not mac:
            print(json.dumps({"ok": False, "error": "MIBAND_BLE_MAC is required"}, ensure_ascii=False), file=sys.stderr)
            return 1
        key = load_auth_key(config.ble_authkey_hex, config.ble_authkey_file)

        async def _run_notify() -> dict:
            client = XiaomiBleV2Client(mac, key, adapter=config.ble_adapter, transport="spp")
            try:
                await client.connect_and_authenticate(timeout=args.timeout)
                nid = await client.send_notification(
                    args.title,
                    args.body,
                    app_name=args.app_name,
                    tz=config.tzinfo,
                )
                await asyncio.sleep(0.5)
                return {"ok": True, "notifId": nid, "title": args.title, "body": args.body}
            finally:
                await client.disconnect()

        try:
            out = asyncio.run(_run_notify())
        except Exception as exc:
            print(json.dumps({"ok": False, "error": f"{type(exc).__name__}: {exc}"}, ensure_ascii=False, indent=2), file=sys.stderr)
            return 1
        print(json.dumps(out, ensure_ascii=False, indent=2))
        return 0

    if args.cmd == "backfill-raw":
        raw_dir = config.data_dir / "raw_bin"
        parsed = []
        if raw_dir.is_dir():
            for fp in sorted(raw_dir.glob("*.bin")):
                data = fp.read_bytes()
                if len(data) < 12:
                    continue
                fid = ActivityFileId.from_bytes(data[:7])
                if not fid.is_valid:
                    continue
                parsed.append(
                    parse_activity_file(
                        fid,
                        data,
                        device_id=config.device_id,
                        tz=config.tzinfo,
                        source="nas_ble",
                    )
                )
        counts = commit_parsed_files(store, parsed, source="nas_ble")
        print(json.dumps({"ok": True, "backfilled": counts}, ensure_ascii=False, indent=2))
        return 0

    if args.cmd == "desk-status":
        bstate = store.classify_band_activity_state(config.device_id)
        pc = load_pc_presence(config.data_dir)
        coach = DeskCoach(config.data_dir)
        print(
            json.dumps(
                {
                    "ok": True,
                    "bandState": bstate,
                    "pcPresence": pc,
                    "coachState": coach.snapshot(),
                },
                ensure_ascii=False,
                indent=2,
            )
        )
        return 0

    if args.cmd == "mcp-serve":
        # Keep stdout strictly reserved for JSON-RPC frames
        logging.getLogger().handlers.clear()
        logging.basicConfig(
            stream=sys.stderr,
            level=logging.WARNING,
            format="%(asctime)s %(levelname)s [%(name)s] %(message)s",
        )
        MiBandMcpServer(store, config).serve_stdio()
        return 0

    if args.cmd == "sync-memory":
        out: dict[str, object] = {"ok": True, "target": args.target, "dryRun": bool(args.dry_run)}
        failed = 0
        if args.target in ("mrmem", "all"):
            mm_res = sync_days_to_mrmem(store, config, since=args.since, force=args.force, dry_run=args.dry_run)
            out["mrmem"] = asdict(mm_res)
            failed += mm_res.pushed_failed
        if args.target in ("statebar", "all"):
            sb_res = sync_days_to_statebar(store, config, since=args.since, force=args.force, dry_run=args.dry_run)
            out["statebar"] = asdict(sb_res)
            failed += sb_res.pushed_failed
        print(json.dumps(out, ensure_ascii=False, indent=2))
        return 0 if failed == 0 else 1

    if args.cmd == "memory-propose":
        res = generate_action_record_proposal(
            store,
            config,
            day_date=args.date.strip() or None,
            actor="cli_algorithm",
            force_new=bool(args.force),
        )
        print(json.dumps(res, ensure_ascii=False, indent=2))
        return 0

    if args.cmd == "memory-list":
        res = list_action_proposals(
            store,
            status=args.status.strip() or None,
            day_date=args.date.strip() or None,
            limit=args.limit,
        )
        print(json.dumps(res, ensure_ascii=False, indent=2))
        return 0

    if args.cmd == "memory-approve":
        res = approve_and_commit_proposal(
            store,
            config,
            args.proposal_id,
            actor=args.actor,
            note=args.note,
            commit_to_mrmem=not bool(args.no_commit),
        )
        print(json.dumps(res, ensure_ascii=False, indent=2))
        return 0 if res.get("ok") else 1

    if args.cmd == "memory-rollback":
        res = rollback_action_proposal(
            store,
            config,
            args.proposal_id,
            actor=args.actor,
            reason=args.reason,
        )
        print(json.dumps(res, ensure_ascii=False, indent=2))
        return 0 if res.get("ok") else 1

    if args.cmd == "run-health-agent":
        res = run_proactive_health_cycle(
            store,
            config,
            as_of_date=args.date.strip() or None,
            dry_run=not bool(args.live),
            write_memory=bool(args.write_memory),
            force=bool(args.force),
        )
        print(json.dumps(res, ensure_ascii=False, indent=2))
        return 0

    if args.cmd == "calibrate-sleep":
        if args.list_history:
            hist = store.list_sleep_calibration_history(config.device_id, limit=20)
            print(json.dumps({"ok": True, "history": hist}, ensure_ascii=False, indent=2))
            return 0
        if int(args.revert or 0) > 0:
            res = store.revert_sleep_calibration(config.device_id, int(args.revert))
            print(json.dumps(res, ensure_ascii=False, indent=2))
            return 0
        raw_st = int(args.start_ts_ms or 0)
        if raw_st <= 0:
            if not args.date.strip():
                print(json.dumps({"ok": False, "error": "Provide --start-ts-ms or --date YYYY-MM-DD"}, ensure_ascii=False), file=sys.stderr)
                return 1
            raw_st = find_sleep_start_for_date(store, config.device_id, args.date.strip())
        res = apply_sleep_calibration(
            store,
            config.device_id,
            tz=config.tzinfo,
            raw_start_ts_ms=raw_st,
            new_start_ts_ms=int(args.new_start_ms) if int(args.new_start_ms or 0) > 0 else None,
            new_wakeup_ts_ms=int(args.new_wake_ms) if int(args.new_wake_ms or 0) > 0 else None,
            mode=args.mode,
        )
        print(json.dumps(res, ensure_ascii=False, indent=2))
        return 0

    return 2


if __name__ == "__main__":
    raise SystemExit(main())
