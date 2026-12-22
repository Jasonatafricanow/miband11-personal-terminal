"""Adversarial multi-user RBAC, cross-language HMAC, member physio & 1Hz workout-track API tests."""

from __future__ import annotations

import json
import sqlite3
import threading
import urllib.error
import urllib.request
from http.server import ThreadingHTTPServer
from pathlib import Path
from typing import Any

from miband_sync.config import Config
from miband_sync.health_auth import (
    load_household_registry,
    sign_gateway_headers,
    verify_gateway_headers,
)
from miband_sync.raw_store import HealthRawStore, SportWorkoutRow, SportWorkoutSampleRow
from miband_sync.web_console import make_console_handler

SECRET = "s" * 64
SERVICE_TOKEN = "svc-token-0123456789abcdef"

HOUSEHOLD_JSON = {
    "timeZone": "Asia/Shanghai",
    "primary": "owner",
    "assistantName": "Assistant",
    "members": [
        {
            "id": "owner",
            "name": "Member A",
            "mode": "performance",
            "role": "guardian",
            "fnosUid": 2001,
            "fnosUsername": "member_a",
            "managedMembers": ["kid"],
        },
        {
            "id": "partner",
            "name": "Member B",
            "mode": "general",
            "role": "guardian",
            "fnosUid": 2002,
            "fnosUsername": "member_b",
            "managedMembers": ["kid"],
            "familyVaultId": "member_b_apple_health",
        },
        {
            "id": "kid",
            "name": "Child",
            "mode": "general",
            "role": "child",
        },
    ],
}


def _http_req(
    url: str,
    *,
    method: str = "GET",
    headers: dict[str, str] | None = None,
    body: dict[str, Any] | None = None,
    follow_redirect: bool = False,
) -> tuple[int, dict[str, str], Any]:
    data = json.dumps(body).encode("utf-8") if body is not None else None
    hdrs = dict(headers or {})
    if data is not None:
        hdrs.setdefault("Content-Type", "application/json")
    req = urllib.request.Request(url, data=data, headers=hdrs, method=method)

    class _NoRedirect(urllib.request.HTTPRedirectHandler):
        def redirect_request(self, req, fp, code, msg, headers, newurl):
            return None

    opener = urllib.request.build_opener() if follow_redirect else urllib.request.build_opener(_NoRedirect())
    try:
        with opener.open(req, timeout=5) as resp:
            raw = resp.read().decode("utf-8", errors="replace")
            try:
                parsed: Any = json.loads(raw)
            except json.JSONDecodeError:
                parsed = raw
            return int(resp.status), {k.lower(): v for k, v in resp.headers.items()}, parsed
    except urllib.error.HTTPError as exc:
        raw = exc.read().decode("utf-8", errors="replace")
        try:
            parsed = json.loads(raw)
        except json.JSONDecodeError:
            parsed = raw
        return int(exc.code), {k.lower(): v for k, v in exc.headers.items()}, parsed


def _seed_partner_vault(data_dir: Path) -> None:
    fam_dir = data_dir.parent / "family" / "member_b_apple_health"
    fam_dir.mkdir(parents=True, exist_ok=True)
    db = fam_dir / "member_b_apple_health.db"
    conn = sqlite3.connect(db)
    conn.executescript(
        """
        CREATE TABLE profile_meta (key TEXT PRIMARY KEY, value_json TEXT);
        CREATE TABLE daily_summary (
            date TEXT PRIMARY KEY, year INT, steps REAL, resting_hr REAL,
            hrv_sdnn_median_ms REAL, spo2_mean_pct REAL, resp_rate_mean REAL,
            wrist_temp_c REAL, vo2max REAL
        );
        CREATE TABLE health_events_and_cycle (
            date TEXT, event_type TEXT, detail TEXT
        );
        """
    )
    conn.execute("INSERT INTO profile_meta VALUES (?,?)", ("member_label", json.dumps("Member B (Apple Watch)")))
    conn.execute("INSERT INTO profile_meta VALUES (?,?)", ("export_date", json.dumps("2026-12-18")))
    conn.execute("INSERT INTO profile_meta VALUES (?,?)", ("total_xml_records", json.dumps(1793028)))
    conn.execute(
        "INSERT INTO profile_meta VALUES (?,?)",
        (
            "life_phase_annotations",
            json.dumps(
                {
                    "phases": [
                        {
                            "id": "canonical_baseline",
                            "range": "2025-01..2025-12",
                            "label": "常态基线",
                            "signals": "常规作息",
                        }
                    ]
                }
            ),
        ),
    )
    conn.execute(
        "INSERT INTO daily_summary VALUES ('2025-06-01', 2025, 8200, 62.0, 40.0, 98.0, 14.0, 36.4, 33.0)"
    )
    conn.execute(
        "INSERT INTO daily_summary VALUES ('2026-12-18', 2026, 7100, 72.0, 32.0, 98.0, 15.0, 36.8, 32.5)"
    )
    conn.commit()
    conn.close()


def _seed_owner_workout(store: HealthRawStore, device_id: str) -> int:
    start_s = 1_797_644_291
    start_ms = start_s * 1000
    dur = 180
    store.upsert_sport_workouts(
        [
            SportWorkoutRow(
                device_id=device_id,
                start_ts_ms=start_ms,
                end_ts_ms=(start_s + dur) * 1000,
                duration_sec=dur,
                file_subtype=22,
                xiaomi_type=4,
                exercise_type="walking",
                title="晨间健走",
                distance_m=320,
                speed_max_kmh=9.6,
                hr_avg=118,
                hr_max=145,
                has_gps=1,
                gps_valid_sec=dur,
                source="mobile_spp",
            )
        ]
    )
    samples: list[SportWorkoutSampleRow] = []
    for i in range(dur):
        # 60s brisk walk, 60s jog, 60s stop
        if i < 60:
            spd, cad, hr, stat = 1.6, 118, 108, 0
        elif i < 120:
            spd, cad, hr, stat = 2.6, 154, 140, 0
        else:
            spd, cad, hr, stat = 0.0, 0, max(95, 140 - (i - 120)), 1
        samples.append(
            SportWorkoutSampleRow(
                device_id=device_id,
                workout_start_ms=start_ms,
                ts_sec=start_s + i,
                lat=31.2300 + i * 0.000015,
                lon=121.4700 + i * 0.000015,
                alt_m=10.5,
                speed_mps=spd,
                heart_rate=hr,
                steps=2 if not stat else 0,
                cadence_spm=cad,
                dist_dm=int(round(spd * 10)),
                is_stationary=stat,
                source="mobile_spp",
            )
        )
    store.upsert_sport_workout_samples(samples)
    return start_ms


def test_health_auth_unit_sanitization_and_signature(tmp_path: Path) -> None:
    cfg_path = tmp_path / "household.json"
    bad_cfg = {
        "primary": "owner",
        "members": [
            {"id": "owner", "name": "Member A", "role": "guardian", "fnosUid": 2001, "managedMembers": ["partner", "kid"]},
            {"id": "partner", "name": "Member B", "role": "guardian", "fnosUid": 2002, "managedMembers": ["kid"]},
            {"id": "kid", "name": "Child", "role": "child"},
        ],
    }
    cfg_path.write_text(json.dumps(bad_cfg), encoding="utf-8")
    reg = load_household_registry(cfg_path)
    # Non-child "partner" stripped structurally from owner's managed_members!
    assert reg.get("owner").managed_members == ("kid",)  # type: ignore[union-attr]

    now = 1_800_000_000
    hdrs = sign_gateway_headers(SECRET, source="fnos", uid=2002, username="member_b", is_admin=False, now_sec=now)
    # member_b matches partner via fnosUid
    actor, err = verify_gateway_headers(hdrs, secret=SECRET.encode("utf-8"), registry=reg, now_sec=now + 5)
    assert err is None and actor is not None
    assert actor.member_id == "partner"
    assert actor.allowed_members == ("partner", "kid")

    # Tampering fails with 401
    bad = dict(hdrs)
    bad["X-Health-Auth-Uid"] = "2001"
    actor2, err2 = verify_gateway_headers(bad, secret=SECRET.encode("utf-8"), registry=reg, now_sec=now + 5)
    assert actor2 is None and err2 is not None and err2[0] == 401

    # Expired fails with 401
    actor3, err3 = verify_gateway_headers(hdrs, secret=SECRET.encode("utf-8"), registry=reg, now_sec=now + 300)
    assert actor3 is None and err3 is not None and err3[0] == 401


def test_web_console_multiuser_rbac_physio_and_workout_track(tmp_path: Path) -> None:
    data_dir = tmp_path / "data" / "miband"
    data_dir.mkdir(parents=True)
    hh_path = tmp_path / "household.json"
    hh_path.write_text(json.dumps(HOUSEHOLD_JSON), encoding="utf-8")
    _seed_partner_vault(data_dir)

    cfg = Config(
        data_dir=data_dir,
        raw_db_path=data_dir / "health_raw.db",
        inbox_dir=data_dir / "inbox",
        archive_dir=data_dir / "archive",
        timezone="Asia/Shanghai",
        device_id="miband11-test",
        listen_host="127.0.0.1",
        listen_port=0,
        ingest_token=SERVICE_TOKEN,
        max_upload_bytes=10_000_000,
        watch_interval_sec=30,
        nutrition_webhook_url="http://127.0.0.1:3456/api/health-webhook",
        nutrition_webhook_token="",
        nutrition_member_id="owner",
        nutrition_source="miband11",
        nutrition_push_enabled=False,
        statebar_url="",
        statebar_token="",
        statebar_subject_id="owner",
        statebar_push_enabled=False,
        ble_adapter="hci0",
        ble_mac="",
        ble_mac_suffix="",
        ble_authkey_file=None,
        ble_authkey_hex="",
        health_gateway_secret=SECRET,
        household_config_path=hh_path,
    )
    store = HealthRawStore(cfg.raw_db_path)
    workout_start_ms = _seed_owner_workout(store, cfg.device_id)

    srv = ThreadingHTTPServer(("127.0.0.1", 0), make_console_handler(cfg, store))
    port = srv.server_address[1]
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    base = f"http://127.0.0.1:{port}"

    try:
        owner_h = sign_gateway_headers(SECRET, source="fnos", uid=2001, username="member_a", is_admin=True)
        partner_h = sign_gateway_headers(SECRET, source="fnos", uid=2002, username="member_b", is_admin=False)
        guest_h = sign_gateway_headers(SECRET, source="fnos", uid=2003, username="guest", is_admin=False)
        svc_h = {"X-API-Token": SERVICE_TOKEN}

        # 1. Health check stays open
        st, _, body = _http_req(f"{base}/health")
        assert st == 200 and body["gatewayAuth"] is True

        # 2. Unauthenticated blocked with 401; unmapped UID 2003 blocked with 403
        assert _http_req(f"{base}/api/me")[0] == 401
        assert _http_req(f"{base}/api/me", headers=guest_h)[0] == 403
        assert _http_req(f"{base}/", headers=guest_h)[0] == 403

        # 3. Standalone /family redirects to /
        st_fam, fam_hdrs, _ = _http_req(f"{base}/family", headers=owner_h)
        assert st_fam == 302 and fam_hdrs.get("location") == "/"

        # 4. Member B (partner) /api/me & capabilities & their own Apple Health archive
        st, _, partner_me = _http_req(f"{base}/api/me", headers=partner_h)
        assert st == 200
        assert partner_me["actor"]["memberId"] == "partner"
        assert [v["memberId"] for v in partner_me["allowedViews"]] == ["partner", "kid"]
        assert partner_me["capabilities"]["appleHealthArchive"] is True
        assert partner_me["capabilities"]["physioLive"] is False
        assert partner_me["capabilities"]["tracksVault"] is False

        st, _, partner_phys = _http_req(f"{base}/api/member/physio", headers=partner_h)
        assert st == 200 and partner_phys["kind"] == "apple_health_archive"
        assert "members" not in partner_phys["archive"]
        assert "isolatedDir" not in partner_phys["archive"]

        # Member B can switch to kid (co-managed)
        st, _, kid_phys = _http_req(f"{base}/api/member/physio?as=kid", headers=partner_h)
        assert st == 200 and kid_phys["kind"] == "child_profile"

        # 5. Strict adult isolation: Member B blocked from owner routes with 403
        for forbidden_url in (
            f"{base}/api/me?as=owner",
            f"{base}/api/member/physio?as=owner",
            f"{base}/api/data",
            f"{base}/api/sports/pro-profile",
            f"{base}/api/sports/workout-track",
            f"{base}/api/tracks/overview",
            f"{base}/tracks",
            f"{base}/api/agent/family-anomalies",
        ):
            assert _http_req(forbidden_url, headers=partner_h)[0] == 403, f"expected 403 on {forbidden_url}"
        assert _http_req(f"{base}/api/quick-match", method="POST", headers=partner_h, body={"date": "2026-12-19"})[0] == 403

        # 6. Strict adult isolation: Member A (owner) ALSO blocked from partner's archive via browser!
        assert _http_req(f"{base}/api/me?as=partner", headers=owner_h)[0] == 403
        assert _http_req(f"{base}/api/member/physio?as=partner", headers=owner_h)[0] == 403
        assert _http_req(f"{base}/api/family/overview?member=member_b_apple_health", headers=owner_h)[0] == 403
        assert _http_req(f"{base}/api/agent/family-anomalies", headers=owner_h)[0] == 403

        # 7. Member A (owner) gets full live data + ewmaReadiness + 1Hz phased workout track
        st, _, owner_me = _http_req(f"{base}/api/me", headers=owner_h)
        assert st == 200
        assert [v["memberId"] for v in owner_me["allowedViews"]] == ["owner", "kid"]
        assert owner_me["capabilities"]["physioLive"] is True
        assert owner_me["capabilities"]["proSports"] is True
        assert owner_me["capabilities"]["tracksVault"] is True

        st, _, owner_data = _http_req(f"{base}/api/data", headers=owner_h)
        assert st == 200 and isinstance(owner_data.get("ewmaReadiness"), dict)
        assert "readinessScore" in owner_data["ewmaReadiness"]
        assert "anomalies" in owner_data["ewmaReadiness"]

        st, _, trk = _http_req(
            f"{base}/api/sports/workout-track?start_ts_ms={workout_start_ms}&max_points=80",
            headers=owner_h,
        )
        assert st == 200 and trk["found"] is True
        assert trk["region"] == "china_mainland" and trk["needsGcj02"] is True
        assert trk["pointCount"] <= 80
        assert len(trk["phases"]) >= 2
        assert all("gcjLat" in p and "phase" in p for p in trk["points"])

        # 8. Background Agent service token CAN extract cross-member anomalies & canonical interpretation guide
        st, _, anom = _http_req(f"{base}/api/agent/family-anomalies", headers=svc_h)
        assert st == 200 and anom["ok"] is True
        assert anom.get("interpretationGuideSkill") == "health-data-interpretation"
        assert anom.get("interpretationGuideUrl") == "/api/agent/interpretation-guide"
        by_id = {m["memberId"]: m for m in anom["members"]}
        assert "owner" in by_id and "partner" in by_id
        assert any("静息心率" in a for a in by_id["partner"]["anomalies"])

        assert _http_req(f"{base}/api/agent/interpretation-guide", headers=owner_h)[0] == 403
        assert _http_req(f"{base}/api/agent/interpretation-guide", headers=partner_h)[0] == 403
        st_g, _, guide = _http_req(f"{base}/api/agent/interpretation-guide", headers=svc_h)
        assert st_g == 200 and guide["ok"] is True and guide["guideResource"] == "health://guide/interpretation"
        assert len(guide["quickRules"]) >= 5 and "Brage" in guide["markdown"] and "Maintenance" in guide["markdown"]
        st_md, _, guide_md = _http_req(f"{base}/api/agent/interpretation-guide?format=markdown", headers=svc_h)
        assert st_md == 200 and isinstance(guide_md, str) and "health://guide/interpretation" in guide_md

        # 9. /tracks redirects owner into unified panel tracks tab (legacy=1 fallback kept)
        st_tr, tr_hdrs, _ = _http_req(f"{base}/tracks", headers=owner_h)
        assert st_tr == 302 and tr_hdrs.get("location") == "/#sports-tracks"
    finally:
        srv.shutdown()
        srv.server_close()
