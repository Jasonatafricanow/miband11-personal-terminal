"""Unit tests for evidence-based sleep calibration, dehysteresis, stage reconstruction & overwrite guard."""

from __future__ import annotations

from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

from miband_sync.config import Config
from miband_sync.intervention_agent import (
    compute_ewma_readiness,
    compute_hrv_autonomic_metrics,
    compute_sleep_regularity_index,
)
from miband_sync.mobile_bridge import export_health_connect_delta
from miband_sync.raw_store import (
    ActivityMinuteRow,
    HealthRawStore,
    HrvSampleRow,
    MindfulnessSessionRow,
    SleepSessionRow,
    SleepStageRow,
)
from miband_sync.sleep_calibrator import (
    STAGE_CODE_AWAKE,
    STAGE_CODE_DEEP,
    STAGE_CODE_LIGHT,
    STAGE_CODE_REM,
    apply_sleep_calibration,
    compute_cohen_kappa,
    detect_calibrated_boundaries,
    find_sleep_start_for_date,
    reconstruct_physiological_stages,
    viterbi_decode_sleep_stages,
)
from miband_sync.v6_highfreq import (
    extract_minute_ibi_features,
    parse_v6_highfreq_blocks,
)

TZ = ZoneInfo("Asia/Shanghai")
DEV = "miband11-demo"


def _ts_ms(year: int, month: int, day: int, hour: int, minute: int, sec: int = 0) -> int:
    return int(datetime(year, month, day, hour, minute, sec, tzinfo=TZ).timestamp() * 1000)


def test_dehysteresis_prunes_motionless_awake_tails_and_keeps_real_walk(tmp_path: Path) -> None:
    store = HealthRawStore(tmp_path / "raw.db")
    start_ms = _ts_ms(2026, 12, 16, 11, 30)
    wake_ms = _ts_ms(2026, 12, 16, 15, 30)  # 240 min

    # Seed 240 minutes of sleep-level telemetry, except 13:30..13:40 real bathroom walk
    act_rows: list[ActivityMinuteRow] = []
    for off in range(240):
        t = start_ms + off * 60_000
        if 120 <= off < 130:
            # Real wake-up walk
            act_rows.append(
                ActivityMinuteRow(
                    device_id=DEV,
                    ts_ms=t,
                    local_date="2026-12-16",
                    steps=18,
                    heart_rate=92,
                    spo2=None,
                    stress=45,
                    distance_cm=1200,
                    active_calories=4,
                    energy=None,
                    raw_intensity=3,
                    raw_kind=1,
                    is_worn=1,
                    source="mobile_spp",
                )
            )
        else:
            # Motionless asleep (0 steps, HR 62-66, raw_kind=7)
            act_rows.append(
                ActivityMinuteRow(
                    device_id=DEV,
                    ts_ms=t,
                    local_date="2026-12-16",
                    steps=0,
                    heart_rate=64,
                    spo2=None,
                    stress=18,
                    distance_cm=0,
                    active_calories=0,
                    energy=None,
                    raw_intensity=0,
                    raw_kind=7,
                    is_worn=1,
                    source="mobile_spp",
                )
            )
    store.upsert_activity_minutes(act_rows)

    # Firmware wrongly marked two 30m motionless AWAKE spans (12:00..12:30, 14:10..14:40) + real 13:30..13:40
    store.upsert_sleep_sessions(
        [
            SleepSessionRow(
                device_id=DEV,
                start_ts_ms=start_ms,
                wakeup_ts_ms=wake_ms,
                into_bed_ts_ms=start_ms,
                wake_date="2026-12-16",
                is_awake=1,
                total_min=170,
                deep_min=30,
                light_min=110,
                rem_min=30,
                awake_min=70,
                source="mobile_spp",
            )
        ]
    )
    store.upsert_sleep_stages(
        [
            SleepStageRow(DEV, start_ms, STAGE_CODE_LIGHT, "LIGHT", "mobile_spp"),
            SleepStageRow(DEV, start_ms + 30 * 60_000, STAGE_CODE_AWAKE, "AWAKE", "mobile_spp"),  # 30m false hysteresis
            SleepStageRow(DEV, start_ms + 60 * 60_000, STAGE_CODE_DEEP, "DEEP", "mobile_spp"),
            SleepStageRow(DEV, start_ms + 90 * 60_000, STAGE_CODE_LIGHT, "LIGHT", "mobile_spp"),
            SleepStageRow(DEV, start_ms + 120 * 60_000, STAGE_CODE_AWAKE, "AWAKE", "mobile_spp"),  # 10m real walk
            SleepStageRow(DEV, start_ms + 130 * 60_000, STAGE_CODE_REM, "REM", "mobile_spp"),
            SleepStageRow(DEV, start_ms + 160 * 60_000, STAGE_CODE_AWAKE, "AWAKE", "mobile_spp"),  # 30m false hysteresis
            SleepStageRow(DEV, start_ms + 190 * 60_000, STAGE_CODE_LIGHT, "LIGHT", "mobile_spp"),
        ]
    )

    res = apply_sleep_calibration(
        store,
        DEV,
        tz=TZ,
        raw_start_ts_ms=start_ms,
        new_start_ts_ms=start_ms,
        new_wakeup_ts_ms=wake_ms,
        mode="auto",
    )
    assert res["ok"] is True
    assert res["mode"] == "dehysteresis"
    # False 60m hysteresis was restored to LIGHT; genuine 10m walk stayed AWAKE
    assert res["after"]["awakeMin"] == 10
    assert res["after"]["deepMin"] == 30
    assert res["after"]["remMin"] == 30
    assert res["after"]["lightMin"] == 170
    assert res["after"]["totalMin"] == 230


def test_truncated_sleep_boundary_extension_reconstruct_and_overwrite_guard(tmp_path: Path) -> None:
    cfg = Config.from_env(tmp_path)
    cfg = Config(**{**cfg.__dict__, "device_id": DEV})
    store = HealthRawStore(cfg.raw_db_path)

    # Breathing exercise ended at 01:50:54
    store.upsert_mindfulness_sessions(
        [
            MindfulnessSessionRow(
                device_id=DEV,
                start_ts_ms=_ts_ms(2026, 12, 17, 1, 48, 9),
                end_ts_ms=_ts_ms(2026, 12, 17, 1, 50, 54),
                duration_sec=165,
                source="band_breathing",
            )
        ]
    )

    # Minute telemetry from 01:45 to 06:15
    act_rows: list[ActivityMinuteRow] = []
    t0 = _ts_ms(2026, 12, 17, 1, 45)
    for off in range(270):  # 01:45 .. 06:14
        t = t0 + off * 60_000
        # 01:45..01:54 (off 0..9): awake/breathing winding down (HR 75 -> 70)
        if off < 10:
            hr, steps, inten, kind, stress = 74, 0, 1, 1, 35
        # 01:55..02:54 (off 10..69): early sleep & SWS (HR 57-59, k7, low stress)
        elif off < 70:
            hr, steps, inten, kind, stress = 58, 0, 0, 7, 16
        # 02:55..03:14 (off 70..89): light sleep transition (HR 63-64)
        elif off < 90:
            hr, steps, inten, kind, stress = 64, 0, 0, 1, 24
        # 03:15..03:49 (off 90..124): deep sleep block (HR 56-58, k7)
        elif off < 125:
            hr, steps, inten, kind, stress = 57, 0, 0, 7, 15
        # 03:50..04:39 (off 125..174): REM block (motionless k7, variable elevated HR 67..77)
        elif off < 175:
            hr = 76 if (off % 2 == 0) else 67
            steps, inten, kind, stress = 0, 0, 7, 28
        # 04:40..05:57 (off 175..252): light sleep through 05:57 (23m past truncated 05:34!)
        elif off <= 252:
            hr, steps, inten, kind, stress = 62, 0, 0, 7 if off % 3 != 0 else 1, 18
        # 05:58..06:14 (off 253..269): true wakeup HR spike + walking
        else:
            hr, steps, inten, kind, stress = 85, (6 if off >= 260 else 0), 2, 1, 40
        act_rows.append(
            ActivityMinuteRow(
                device_id=DEV,
                ts_ms=t,
                local_date="2026-12-17",
                steps=steps,
                heart_rate=hr,
                spo2=None,
                stress=stress,
                distance_cm=steps * 70,
                active_calories=1 if steps else 0,
                energy=None,
                raw_intensity=inten,
                raw_kind=kind,
                is_worn=1,
                source="mobile_spp",
            )
        )
    store.upsert_activity_minutes(act_rows)

    # 10-min sleep HRV samples starting 02:10 (including 4 samples before truncated 02:48!)
    hrv_data = [
        (2, 10, 56), (2, 20, 59), (2, 30, 78), (2, 40, 51),
        (2, 50, 46), (3, 10, 48), (3, 20, 54), (3, 30, 52),
        (4, 0, 21), (4, 10, 25), (4, 20, 23), (4, 50, 34), (5, 10, 41),
    ]
    store.upsert_hrv_samples(
        [
            HrvSampleRow(DEV, _ts_ms(2026, 12, 17, hh, mm), "2026-12-17", val, "mobile_spp")
            for hh, mm, val in hrv_data
        ]
    )

    # Firmware truncated sleep row: 02:48 -> 05:34 (166m, 0 stages -> misses 180m main sleep threshold!)
    raw_start = _ts_ms(2026, 12, 17, 2, 48)
    raw_wake = _ts_ms(2026, 12, 17, 5, 34)
    store.upsert_sleep_sessions(
        [
            SleepSessionRow(
                device_id=DEV,
                start_ts_ms=raw_start,
                wakeup_ts_ms=raw_wake,
                into_bed_ts_ms=raw_start,
                wake_date="2026-12-17",
                is_awake=1,
                total_min=166,
                deep_min=None,
                light_min=None,
                rem_min=None,
                awake_min=None,
                hrv_avg=39,
                hrv_min=21,
                hrv_max=54,
                source="mobile_spp",
            )
        ]
    )

    # Before calibration, 166m does not qualify as >=180m main sleep
    assert store.get_latest_long_sleep(DEV, min_total_min=180) is None
    assert find_sleep_start_for_date(store, DEV, "2026-12-17") == raw_start

    det = detect_calibrated_boundaries(store, DEV, raw_start_ms=raw_start, raw_wake_ms=raw_wake)
    assert det["startTsMs"] == _ts_ms(2026, 12, 17, 1, 55)
    assert det["wakeupTsMs"] == _ts_ms(2026, 12, 17, 5, 57)

    res = apply_sleep_calibration(store, DEV, tz=TZ, raw_start_ts_ms=raw_start, mode="auto")
    assert res["ok"] is True
    assert res["mode"] == "reconstruct"
    assert res["recordId"] == f"miband11:sleep:{raw_start}"
    assert res["after"]["spanMin"] == 242
    assert res["after"]["deepMin"] > 40
    assert res["after"]["remMin"] > 20
    assert res["after"]["lightMin"] > 40
    assert res["after"]["hrvMax"] == 78
    assert res["after"]["hrvMin"] == 21
    assert res["after"]["stagesCount"] >= 4

    # Now Dec 17 crosses 180m and qualifies as main sleep!
    main_sl = store.get_latest_long_sleep(DEV, min_total_min=180)
    assert main_sl is not None
    assert main_sl["start_ts_ms"] == _ts_ms(2026, 12, 17, 1, 55)
    assert main_sl["total_min"] >= 230

    # Simulate subsequent band SPP sync re-uploading the original truncated 02:48 -> 05:34 raw row + stages
    inserted_sessions = store.upsert_sleep_sessions(
        [
            SleepSessionRow(
                device_id=DEV,
                start_ts_ms=raw_start,
                wakeup_ts_ms=raw_wake,
                into_bed_ts_ms=raw_start,
                wake_date="2026-12-17",
                is_awake=1,
                total_min=166,
                deep_min=None,
                light_min=None,
                rem_min=None,
                awake_min=None,
                source="mobile_spp",
            )
        ]
    )
    assert inserted_sessions == 0  # Blocked by overlap guard!

    inserted_stages = store.upsert_sleep_stages(
        [
            SleepStageRow(DEV, raw_start + 10 * 60_000, STAGE_CODE_AWAKE, "AWAKE", "mobile_spp"),
        ]
    )
    assert inserted_stages == 0  # Protected inside calibrated window!

    all_sessions = store.query_sleep_sessions(since="2026-12-17", device_id=DEV)
    assert len(all_sessions) == 1
    assert all_sessions[0]["source"] == "manual_calibrated"
    assert all_sessions[0]["client_record_id"] == f"miband11:sleep:{raw_start}"

    # Verify Health Connect export preserves original recordId (so phone replaces in-place!) + full stages
    exp = export_health_connect_delta(store, cfg, since_ms=0, sleep_since_ms=0, include_diet=False)
    assert len(exp["sleepSessions"]) == 1
    sl_exp = exp["sleepSessions"][0]
    assert sl_exp["recordId"] == f"miband11:sleep:{raw_start}"
    assert sl_exp["startTsMs"] == _ts_ms(2026, 12, 17, 1, 55)
    assert sl_exp["wakeupTsMs"] == _ts_ms(2026, 12, 17, 5, 57)
    stage_names = {s["stageName"] for s in sl_exp["stages"]}
    assert {"DEEP", "LIGHT", "REM"}.issubset(stage_names)


def test_v6_highfreq_ibi_rsa_and_1hz_motion_parsing() -> None:
    import math
    import struct
    import zlib

    # Build a realistic synthetic 00_08_01_v6.bin containing:
    # 1) A type=0x00 1Hz 2-bit wrist motion block (150B = 600s: first 120s active 0x00, rest still 0xAA)
    # 2) A type=0x01 beat-to-beat 10ms IBI block with clean 0.25 Hz (15 bpm) RSA sinusoidal modulation
    ts0 = _ts_ms(2026, 12, 17, 2, 0) // 1000
    buf = bytearray(b"\x00" * 70)

    # 0x00 1Hz motion block (150 bytes = 600s)
    mot_payload = bytes([0x00] * 30 + [0xAA] * 120)
    buf += b"\xfb\xfa\xfc\xff" + bytes([17]) + struct.pack("<Q", ts0 * 10**9) + bytes([0x00, 0x00]) + struct.pack(">H", len(mot_payload))
    buf += mot_payload

    # 0x01 beat-to-beat IBI block (600 beats ~10 min at 60 bpm + 0.25Hz RSA wave -> 15 breaths/min)
    ibi_bytes = bytearray()
    t_cum = 0.0
    for _ in range(600):
        ibi_ms = 1000.0 + 40.0 * math.sin(2.0 * math.pi * 0.25 * t_cum)
        ibi_bytes.append(int(round(ibi_ms / 10.0)))
        t_cum += ibi_ms / 1000.0
    buf += b"\xfb\xfa\xfc\xff" + bytes([17]) + struct.pack("<Q", ts0 * 10**9) + bytes([0x01, 0x01]) + struct.pack(">H", len(ibi_bytes))
    buf += ibi_bytes

    crc = zlib.crc32(buf) & 0xFFFFFFFF
    buf += struct.pack("<I", crc)

    parsed = parse_v6_highfreq_blocks(bytes(buf))
    assert parsed["ibiBlockCount"] == 1
    assert parsed["motionBlockCount"] == 1
    assert len(parsed["ibiBeats"]) >= 550

    m0 = ts0 // 60
    assert parsed["motion1hzByMin"][m0]["activePct"] == 1.0
    assert parsed["motion1hzByMin"][m0 + 5]["motionPct"] == 0.0

    feats = extract_minute_ibi_features(parsed["ibiBeats"], window_sec=180)
    assert (m0 + 4) in feats
    f_mid = feats[m0 + 4]
    assert 58.0 <= f_mid["ibiHr"] <= 62.0
    assert f_mid["hfNorm"] >= 0.70  # Pure 0.25Hz RSA sits cleanly inside HF (0.15..0.40Hz)
    assert 13.5 <= f_mid["respRateBpm"] <= 16.5  # Recovered ~15 breaths/min!
    assert f_mid["respRegularity"] >= 0.65


def test_hmm_viterbi_transition_constraints_and_cohen_kappa() -> None:
    # Sequence: 15m LIGHT -> 45m DEEP -> 10m LIGHT -> 35m REM -> 15m LIGHT
    emissions: list[tuple[float, float, float, float]] = []
    for i in range(120):
        if i < 15:
            emissions.append((-1.0, 1.5, -1.0, -1.5))
        elif i < 60:
            emissions.append((-2.0, 0.2, 2.2, -1.5))
        elif i < 70:
            emissions.append((-1.5, 1.8, -0.5, -0.5))
        elif i < 105:
            emissions.append((-2.0, 0.2, -1.5, 2.2))
        else:
            emissions.append((-1.0, 1.5, -1.0, -1.0))

    decoded = viterbi_decode_sleep_stages(emissions, elapsed_mins=list(range(120)))
    assert len(decoded) == 120
    assert STAGE_CODE_DEEP in decoded
    assert STAGE_CODE_REM in decoded
    # Verify zero physiologically impossible direct DEEP -> REM or AWAKE -> REM transitions
    for a, b in zip(decoded, decoded[1:], strict=False):
        assert not (a == STAGE_CODE_DEEP and b == STAGE_CODE_REM)
        assert not (a == STAGE_CODE_AWAKE and b == STAGE_CODE_REM)

    perfect = compute_cohen_kappa(decoded, decoded)
    assert perfect["accuracy"] == 1.0
    assert perfect["kappa"] == 1.0


def test_lnrmssd_swc_cv_and_14d_sri_regularity(tmp_path: Path) -> None:
    cfg = Config.from_env(tmp_path)
    cfg = Config(**{**cfg.__dict__, "device_id": DEV})
    store = HealthRawStore(cfg.raw_db_path)

    # 1. Plews LnRMSSD / SWC / sympathetic saturation test
    history_sat = [
        {"date": f"2026-12-{d:02d}", "sleepHrvMs": 62 if d <= 8 else (60 if d <= 10 else 44)}
        for d in range(1, 16)
    ]
    auto_sat = compute_hrv_autonomic_metrics(history_sat, "2026-12-15")
    assert auto_sat["currentLnRmssd"] is not None
    assert auto_sat["swcLow"] is not None
    assert auto_sat["currentLnRmssd"] < auto_sat["swcLow"]
    assert auto_sat["autonomicStatus"] in ("suppressed", "sympathetic_saturation_risk")

    # Perfectly flat suppressed 7-day window triggers sympathetic_saturation_risk (low CV < 2.2%)
    history_flat = [{"date": f"2026-12-{d:02d}", "sleepHrvMs": 65 if d % 2 == 0 else 58} for d in range(1, 10)]
    history_flat += [{"date": f"2026-12-{d:02d}", "sleepHrvMs": 42} for d in range(10, 17)]
    auto_flat = compute_hrv_autonomic_metrics(history_flat, "2026-12-16")
    assert auto_flat["rolling7dCvPct"] == 0.0
    assert auto_flat["autonomicStatus"] == "sympathetic_saturation_risk"

    # 2. Phillips 2017 / Windred 2024 Sleep Regularity Index (SRI)
    # Seed 8 perfectly regular nights (>= 6 consecutive 24h pairs -> statisticallyValid=True, SRI == 100.0)
    rows = []
    for day in range(8, 16):
        st = _ts_ms(2026, 12, day, 23, 0)
        wk = _ts_ms(2026, 12, day + 1, 7, 0)
        rows.append(
            SleepSessionRow(
                device_id=DEV,
                start_ts_ms=st,
                wakeup_ts_ms=wk,
                into_bed_ts_ms=st,
                wake_date=f"2026-12-{day + 1:02d}",
                is_awake=1,
                total_min=480,
                deep_min=100,
                light_min=260,
                rem_min=120,
                awake_min=0,
                hrv_avg=58,
                hrv_min=40,
                hrv_max=78,
                source="mobile_spp",
            )
        )
    store.upsert_sleep_sessions(rows)
    sri_perf = compute_sleep_regularity_index(store, cfg, as_of_date="2026-12-16", window_days=14)
    assert sri_perf["consecutivePairs"] >= 6
    assert sri_perf["statisticallyValid"] is True
    assert sri_perf["sriScore"] == 100.0
    assert sri_perf["tier"] == "excellent"
    assert sri_perf["midpointSdMin"] == 0.0

    # Verify compute_ewma_readiness exposes both hrvAutonomic and sleepRegularity
    readiness = compute_ewma_readiness(store, cfg, as_of_date="2026-12-16")
    assert readiness["hrvAutonomic"]["rolling7dSamples"] >= 5
    assert readiness["sleepRegularity"]["sriScore"] == 100.0

    # Irregular alternating schedule (<6 pairs -> statisticallyValid=False, tier='preliminary', low SRI)
    store_irr = HealthRawStore(tmp_path / "raw_irr.db")
    cfg_irr = Config(**{**cfg.__dict__, "raw_db_path": tmp_path / "raw_irr.db"})
    irr_rows = []
    for day in range(10, 16):
        st = _ts_ms(2026, 12, day, 23, 0) + (0 if day % 2 == 0 else 6 * 3600_000)
        wk = st + 420 * 60_000
        wk_date = datetime.fromtimestamp(wk / 1000.0, tz=TZ).strftime("%Y-%m-%d")
        irr_rows.append(
            SleepSessionRow(
                device_id=DEV, start_ts_ms=st, wakeup_ts_ms=wk, into_bed_ts_ms=st,
                wake_date=wk_date, is_awake=1, total_min=420,
                deep_min=80, light_min=240, rem_min=100, awake_min=0,
                hrv_avg=52, hrv_min=35, hrv_max=70, source="mobile_spp",
            )
        )
    store_irr.upsert_sleep_sessions(irr_rows)
    sri_irr = compute_sleep_regularity_index(store_irr, cfg_irr, as_of_date="2026-12-16", window_days=14)
    assert sri_irr["statisticallyValid"] is False
    assert sri_irr["tier"] == "preliminary"
    assert sri_irr["sriScore"] is not None and sri_irr["sriScore"] < 55.0
    assert sri_irr["midpointSdMin"] is not None and sri_irr["midpointSdMin"] > 120.0


def test_mad_ibi_cleaning_1hz_dehysteresis_and_calibration_rollback(tmp_path: Path) -> None:
    from miband_sync.sleep_calibrator import dehysteresis_firmware_stages
    from miband_sync.v6_highfreq import clean_ibi_series

    # 1. MAD IBI cleaning removes missed-beat 2100ms double-IBIs and sudden 620ms ectopic spikes
    beats = [(float(i), 1000.0 + (20.0 if i % 2 == 0 else -20.0)) for i in range(60)]
    beats[15] = (15.0, 2100.0)  # missed beat artifact
    beats[30] = (30.0, 620.0)   # ectopic spike
    cleaned = clean_ibi_series(beats)
    cleaned_vals = [v for _, v in cleaned]
    assert 2100.0 not in cleaned_vals
    assert 620.0 not in cleaned_vals
    assert len(cleaned) == 58

    # 2. 1Hz dehysteresis keeps a 20s sustained arousal bout as AWAKE while pruning a 3s sleep twitch
    st_ms = _ts_ms(2026, 12, 16, 12, 0)
    wk_ms = st_ms + 60 * 60_000
    st_m = st_ms // 60_000
    act_rows = [
        {"ts_ms": (st_m + k) * 60_000, "steps": 0, "heart_rate": 64, "raw_intensity": 0, "raw_kind": 7}
        for k in range(60)
    ]
    fw_stages = [
        {"ts_ms": st_ms, "stage_code": STAGE_CODE_LIGHT, "stage_name": "LIGHT"},
        {"ts_ms": st_ms + 10 * 60_000, "stage_code": STAGE_CODE_AWAKE, "stage_name": "AWAKE"},  # 20m fw AWAKE
        {"ts_ms": st_ms + 30 * 60_000, "stage_code": STAGE_CODE_LIGHT, "stage_name": "LIGHT"},
    ]
    v6_hf = {
        "ibiByMin": {},
        "motion1hzByMin": {
            # Minute +10: only 3s twitch -> pruned! Minute +15: 20s sustained bout -> kept AWAKE!
            st_m + 10: {"totalSec": 60.0, "activeSec": 3.0, "microSec": 1.0, "stillSec": 56.0, "maxBoutSec": 3.0, "motionPct": 0.06, "activePct": 0.05},
            st_m + 15: {"totalSec": 60.0, "activeSec": 22.0, "microSec": 3.0, "stillSec": 35.0, "maxBoutSec": 20.0, "motionPct": 0.39, "activePct": 0.37},
        },
    }
    _, totals = dehysteresis_firmware_stages(
        DEV, start_ts_ms=st_ms, wakeup_ts_ms=wk_ms, firmware_stages=fw_stages, activity_rows=act_rows, v6_highfreq=v6_hf
    )
    assert totals["awake"] == 1
    assert totals["light"] == 59

    # 3. Reversible calibration rollback restores exact pre-calibration session & stages
    store = HealthRawStore(tmp_path / "rb.db")
    raw_st = _ts_ms(2026, 12, 17, 2, 48)
    raw_wk = _ts_ms(2026, 12, 17, 5, 34)
    store.upsert_sleep_sessions(
        [
            SleepSessionRow(
                device_id=DEV, start_ts_ms=raw_st, wakeup_ts_ms=raw_wk, into_bed_ts_ms=raw_st,
                wake_date="2026-12-17", is_awake=1, total_min=166,
                deep_min=None, light_min=None, rem_min=None, awake_min=None,
                hrv_avg=39, hrv_min=21, hrv_max=54, source="mobile_spp",
            )
        ]
    )
    cal = store.calibrate_sleep_session(
        DEV,
        start_ts_ms=_ts_ms(2026, 12, 17, 1, 57),
        wakeup_ts_ms=_ts_ms(2026, 12, 17, 5, 57),
        wake_date="2026-12-17",
        total_min=240,
        deep_min=60, light_min=120, rem_min=60, awake_min=0,
        stages=[SleepStageRow(DEV, _ts_ms(2026, 12, 17, 1, 57), STAGE_CODE_LIGHT, "LIGHT", "algo_calibrated")],
    )
    cal_id = int(cal["calibration_id"])
    assert len(store.query_sleep_sessions(since="2026-12-17", device_id=DEV)) == 1
    assert store.query_sleep_sessions(since="2026-12-17", device_id=DEV)[0]["source"] == "manual_calibrated"

    rev = store.revert_sleep_calibration(DEV, cal_id)
    assert rev["ok"] is True
    assert rev["restoredSessions"] == 1
    restored = store.query_sleep_sessions(since="2026-12-17", device_id=DEV)
    assert len(restored) == 1
    assert restored[0]["start_ts_ms"] == raw_st
    assert restored[0]["total_min"] == 166
    assert restored[0]["source"] == "mobile_spp"
    assert store.query_sleep_stages(_ts_ms(2026, 12, 17, 1, 50), _ts_ms(2026, 12, 17, 6, 0), device_id=DEV) == []


def test_web_console_sleep_calibrate_and_revert_endpoint(tmp_path: Path) -> None:
    import json
    import threading
    import urllib.error
    import urllib.request
    from dataclasses import replace
    from http.server import ThreadingHTTPServer

    from miband_sync.web_console import make_console_handler

    cfg = replace(Config.from_env(tmp_path), device_id=DEV, timezone="Asia/Shanghai")
    store = HealthRawStore(cfg.raw_db_path)
    raw_st = _ts_ms(2026, 12, 17, 2, 48)
    raw_wk = _ts_ms(2026, 12, 17, 5, 34)
    store.upsert_sleep_sessions(
        [
            SleepSessionRow(
                device_id=DEV,
                start_ts_ms=raw_st,
                wakeup_ts_ms=raw_wk,
                into_bed_ts_ms=raw_st,
                wake_date="2026-12-17",
                is_awake=1,
                total_min=166,
                deep_min=None,
                light_min=None,
                rem_min=None,
                awake_min=None,
                hrv_avg=39,
                hrv_min=21,
                hrv_max=54,
                source="mobile_spp",
            )
        ]
    )
    act_rows = [
        ActivityMinuteRow(
            device_id=DEV,
            ts_ms=_ts_ms(2026, 12, 17, 1, 50) + k * 60_000,
            local_date="2026-12-17",
            steps=0,
            heart_rate=62,
            spo2=98,
            stress=None,
            distance_cm=0,
            active_calories=0,
            energy=None,
            raw_intensity=0,
            raw_kind=7,
            is_worn=1,
            source="mobile_spp",
        )
        for k in range(260)
    ]
    store.upsert_activity_minutes(act_rows)

    srv = ThreadingHTTPServer(("127.0.0.1", 0), make_console_handler(cfg, store))
    port = srv.server_address[1]
    threading.Thread(target=srv.serve_forever, daemon=True).start()

    def _post(path: str, payload: dict) -> tuple[int, dict]:
        req = urllib.request.Request(
            f"http://127.0.0.1:{port}{path}",
            data=json.dumps(payload).encode("utf-8"),
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        try:
            with urllib.request.urlopen(req, timeout=5) as resp:
                return resp.status, json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as err:
            return err.code, json.loads(err.read().decode("utf-8"))

    try:
        # Missing calibrationId -> 400
        st_bad, body_bad = _post("/api/mobile/sleep/revert", {})
        assert st_bad == 400
        assert body_bad["ok"] is False

        # Calibrate via HTTP -> returns calibrationId
        st_cal, body_cal = _post(
            "/api/mobile/sleep/calibrate",
            {
                "date": "2026-12-17",
                "newStartTsMs": _ts_ms(2026, 12, 17, 1, 57),
                "newWakeupTsMs": _ts_ms(2026, 12, 17, 5, 57),
                "mode": "reconstruct",
            },
        )
        assert st_cal == 200
        assert body_cal["ok"] is True
        cal_id = int(body_cal["calibrationId"])
        assert cal_id > 0

        # Revert via HTTP -> restores exact original session
        st_rev, body_rev = _post("/api/mobile/sleep/revert", {"calibrationId": cal_id})
        assert st_rev == 200
        assert body_rev["ok"] is True
        assert body_rev["restoredSessions"] == 1
        restored = store.query_sleep_sessions(since="2026-12-17", device_id=DEV)
        assert len(restored) == 1
        assert restored[0]["start_ts_ms"] == raw_st
        assert restored[0]["total_min"] == 166
        assert restored[0]["source"] == "mobile_spp"

        # Repeating revert is idempotent
        st_dup, body_dup = _post("/api/mobile/sleep/revert", {"calibrationId": cal_id})
        assert st_dup == 200
        assert body_dup["alreadyReverted"] is True

        # Non-existent calibrationId -> 400
        st_nf, body_nf = _post("/api/mobile/sleep/revert", {"calibrationId": 999999})
        assert st_nf == 400
        assert body_nf["ok"] is False
    finally:
        srv.shutdown()
        srv.server_close()


def test_cli_utf8_no_bom_and_calibrate_rollback_args(tmp_path: Path, capsys) -> None:
    import json

    from miband_sync import cli

    # Regression guard: cli.py must never have a UTF-8 BOM or mojibake default Chinese names
    cli_path = Path(cli.__file__)
    cli_bytes = cli_path.read_bytes()
    assert not cli_bytes.startswith(b"\xef\xbb\xbf")
    cli_text = cli_bytes.decode("utf-8")
    assert 'default="个人中枢"' in cli_text
    assert cli_text.count('default="个人中枢"') == 2

    # End-to-end CLI --list-history and --revert
    cfg = Config.from_env(tmp_path)
    store = HealthRawStore(cfg.raw_db_path)
    raw_st = _ts_ms(2026, 12, 17, 2, 48)
    raw_wk = _ts_ms(2026, 12, 17, 5, 34)
    store.upsert_sleep_sessions(
        [
            SleepSessionRow(
                device_id=cfg.device_id,
                start_ts_ms=raw_st,
                wakeup_ts_ms=raw_wk,
                into_bed_ts_ms=raw_st,
                wake_date="2026-12-17",
                is_awake=1,
                total_min=166,
                deep_min=None,
                light_min=None,
                rem_min=None,
                awake_min=None,
                hrv_avg=39,
                hrv_min=21,
                hrv_max=54,
                source="mobile_spp",
            )
        ]
    )
    cal = store.calibrate_sleep_session(
        cfg.device_id,
        start_ts_ms=_ts_ms(2026, 12, 17, 1, 57),
        wakeup_ts_ms=_ts_ms(2026, 12, 17, 5, 57),
        wake_date="2026-12-17",
        total_min=240,
        deep_min=60,
        light_min=120,
        rem_min=60,
        awake_min=0,
        stages=[],
    )
    cal_id = int(cal["calibration_id"])

    rc_hist = cli.main(["--data-dir", str(tmp_path), "calibrate-sleep", "--list-history"])
    assert rc_hist == 0
    hist_out = json.loads(capsys.readouterr().out)
    assert hist_out["ok"] is True
    assert any(int(h["id"]) == cal_id for h in hist_out["history"])

    rc_rev = cli.main(["--data-dir", str(tmp_path), "calibrate-sleep", "--revert", str(cal_id)])
    assert rc_rev == 0
    rev_out = json.loads(capsys.readouterr().out)
    assert rev_out["ok"] is True
    assert rev_out["restoredSessions"] == 1


def test_empirical_psg_transition_matrix_and_trans_weight_sensitivity() -> None:
    from miband_sync.sleep_calibrator import _HMM_TRANS_PROB, viterbi_decode_sleep_stages

    # Rows sum to 1.0, DEEP <-> REM suppressed, and * -> AWAKE calibrated to 220h Walch clinical PSG
    for row in _HMM_TRANS_PROB:
        assert abs(sum(row) - 1.0) < 1e-6
    assert _HMM_TRANS_PROB[2][3] <= 0.001  # DEEP -> REM
    assert _HMM_TRANS_PROB[3][2] <= 0.001  # REM -> DEEP
    assert _HMM_TRANS_PROB[1][0] >= 0.03   # LIGHT -> AWAKE no longer 2x over-suppressed

    # Brief 2-min real awakening inside LIGHT sleep: heavy tw=2.0 suppresses it, calibrated tw=0.35 preserves it
    emissions = [(0.0, 1.0, -0.5, -0.5)] * 30
    emissions[14] = (2.6, 0.2, -2.0, -2.0)
    emissions[15] = (2.6, 0.2, -2.0, -2.0)
    path_light_tw = viterbi_decode_sleep_stages(emissions, trans_weight=0.35)
    path_heavy_tw = viterbi_decode_sleep_stages(emissions, trans_weight=2.0)
    assert STAGE_CODE_AWAKE in path_light_tw[14:16]
    assert path_heavy_tw[14:16].count(STAGE_CODE_AWAKE) <= path_light_tw[14:16].count(STAGE_CODE_AWAKE)


def test_auto_calibrate_recent_sleep_and_overwrite_protection(tmp_path: Path) -> None:
    from miband_sync.sleep_calibrator import auto_calibrate_recent_sleep_sessions

    cfg = Config.from_env(tmp_path)
    store = HealthRawStore(cfg.raw_db_path)

    # Seed an unstaged 3h firmware sleep (14:10..17:10) with realistic HR/HRV activity minutes
    st_ms = _ts_ms(2026, 12, 17, 14, 10)
    wk_ms = _ts_ms(2026, 12, 17, 17, 10)
    store.upsert_sleep_sessions(
        [
            SleepSessionRow(
                device_id=cfg.device_id,
                start_ts_ms=st_ms,
                wakeup_ts_ms=wk_ms,
                into_bed_ts_ms=st_ms,
                wake_date="2026-12-17",
                is_awake=1,
                total_min=180,
                deep_min=0,
                light_min=0,
                rem_min=0,
                awake_min=0,
                hrv_avg=52,
                hrv_min=25,
                hrv_max=74,
                source="mobile_spp",
            )
        ]
    )
    act_rows = []
    for m in range(180):
        hr = 58 if 20 <= m < 65 else (66 if 100 <= m < 135 else 62)
        act_rows.append(
            ActivityMinuteRow(
                device_id=cfg.device_id,
                ts_ms=st_ms + m * 60_000,
                local_date="2026-12-17",
                steps=0,
                heart_rate=hr,
                spo2=None,
                stress=18,
                distance_cm=0,
                active_calories=0,
                energy=0,
                raw_intensity=0,
                raw_kind=7,
                source="mobile_spp",
                is_worn=1,
            )
        )
    store.upsert_activity_minutes(act_rows)

    now_ms = _ts_ms(2026, 12, 17, 17, 25)
    cals = auto_calibrate_recent_sleep_sessions(
        store,
        cfg.device_id,
        tz=TZ,
        raw_bin_dir=tmp_path / "raw_bin",
        now_ms=now_ms,
    )
    assert len(cals) == 1
    cal = cals[0]
    assert cal["mode"] == "reconstruct"
    assert cal["after"]["source"] == "algo_calibrated"
    assert cal["after"]["stagesCount"] >= 2
    assert (cal["after"]["deepMin"] or 0) + (cal["after"]["lightMin"] or 0) + (cal["after"]["remMin"] or 0) > 100
    # Original Health Connect client_record_id preserved for zero-duplicate in-place replace
    assert cal["recordId"] == f"miband11:sleep:{st_ms}"

    # 1. Second auto-calibrate run must be a no-op (already `algo_calibrated`)
    assert auto_calibrate_recent_sleep_sessions(
        store, cfg.device_id, tz=TZ, raw_bin_dir=tmp_path / "raw_bin", now_ms=now_ms + 600_000
    ) == []

    # 2. Subsequent raw firmware re-sync (unstaged) must NOT overwrite `algo_calibrated`!
    resync_written = store.upsert_sleep_sessions(
        [
            SleepSessionRow(
                device_id=cfg.device_id,
                start_ts_ms=st_ms,
                wakeup_ts_ms=wk_ms,
                into_bed_ts_ms=st_ms,
                wake_date="2026-12-17",
                is_awake=1,
                total_min=180,
                deep_min=0,
                light_min=0,
                rem_min=0,
                awake_min=0,
                hrv_avg=52,
                hrv_min=None,
                hrv_max=None,
                source="mobile_spp",
            )
        ]
    )
    assert resync_written == 0
    with store._connect() as conn:
        rows_after = [
            dict(r)
            for r in conn.execute(
                "SELECT * FROM sleep_sessions WHERE device_id = ? AND start_ts_ms >= ?",
                (cfg.device_id, st_ms - 3600_000),
            ).fetchall()
        ]
    assert len(rows_after) == 1
    assert rows_after[0]["source"] == "algo_calibrated"
    assert (rows_after[0]["deep_min"] or 0) + (rows_after[0]["light_min"] or 0) + (rows_after[0]["rem_min"] or 0) > 100


def test_v6_cross_file_block_dedup_longer_payload_and_signal_b_last_block(tmp_path: Path) -> None:
    import struct
    import zlib

    from miband_sync.v6_highfreq import load_v6_highfreq_for_window

    def _make_v6_bin(blocks: list[tuple[int, int, bytes]]) -> bytes:
        buf = bytearray(b"\x00" * 64)
        for ts_s, blk_type, payload in blocks:
            buf += (
                b"\xfb\xfa\xfc\xff"
                + bytes([17])
                + struct.pack("<Q", ts_s * 10**9)
                + bytes([blk_type, blk_type])
                + struct.pack(">H", len(payload))
                + payload
            )
        buf += struct.pack("<I", zlib.crc32(buf) & 0xFFFFFFFF)
        return bytes(buf)

    ts0 = _ts_ms(2026, 12, 19, 16, 0) // 1000
    # 600 beats * 1000ms = 600.0s nominal sum per block, spaced 595s apart (ratio ~ 0.99167)
    full_600 = bytes([100] * 600)  # 100 * 10ms = 1000ms
    trunc_200 = bytes([100] * 200)
    partial_300 = bytes([100] * 300)

    # File A (earlier): full block 0, full block 1, partial block 2
    (tmp_path / "20261219T080000_00_08_01_v6.bin").write_bytes(
        _make_v6_bin([(ts0, 0x01, full_600), (ts0 + 595, 0x01, full_600), (ts0 + 1190, 0x01, partial_300)])
    )
    # File B (later, ±1s ts jitter): truncated block 0 (must NOT overwrite!), full block 1, full block 2 (must win!)
    (tmp_path / "20261219T083000_00_08_01_v6.bin").write_bytes(
        _make_v6_bin([(ts0 + 1, 0x01, trunc_200), (ts0 + 596, 0x01, full_600), (ts0 + 1191, 0x01, full_600)])
    )

    loaded = load_v6_highfreq_for_window(tmp_path, ts0 * 1000, (ts0 + 1800) * 1000)
    assert loaded["filesScanned"] == 2
    assert loaded["ibiBlockCount"] == 3  # ±2s cross-file dedup collapsed 6 -> 3 blocks
    assert 0.988 <= loaded["clockScaleRatio"] <= 0.996  # ~595/600 = 0.99167
    # Both early minutes (block 0 from file A, not truncated file B) and late minutes (block 2 from file B) covered!
    m0 = ts0 // 60
    assert (m0 + 4) in loaded["ibiByMin"]
    assert (m0 + 25) in loaded["ibiByMin"]
    # IBI value itself must stay untouched at 60 bpm (clock alignment scales timestamps only, never ibi_ms!)
    assert 59.5 <= loaded["ibiByMin"][m0 + 25]["ibiHr"] <= 60.5


def test_signal_a_optical_slippage_bounded_mad_sqi_blocks_false_rem() -> None:
    from miband_sync.v6_highfreq import clean_ibi_series

    # Build a 10-minute beat stream: minutes 0..3 clean 920ms, minutes 4..6 severe post-turn slippage
    # (alternating 520ms / 1480ms / 2120ms bursts while wrist is motionless!), minutes 7..9 clean 920ms
    ts0 = _ts_ms(2026, 12, 19, 21, 0) // 1000
    raw_beats: list[tuple[float, float]] = []
    t = float(ts0)
    for k in range(620):
        rel_m = (t - ts0) / 60.0
        if 4.0 <= rel_m < 7.0:
            # Heavy optical slippage: ~25% wild jumps >= 300ms
            if k % 4 == 0:
                ibi = 520.0
            elif k % 4 == 2:
                ibi = 1520.0 if (k % 8 == 2) else 2120.0
            else:
                ibi = 920.0
        else:
            ibi = 920.0 + (20.0 if k % 2 == 0 else -20.0)
        raw_beats.append((t, ibi))
        t += ibi / 1000.0

    cleaned = clean_ibi_series(raw_beats)
    # Bounded MAD + neighbor pre-filter must eliminate the 520ms / 1520ms / 2120ms optical spikes
    bad_surviving = [v for _, v in cleaned if v <= 600.0 or v >= 1450.0]
    assert len(bad_surviving) == 0

    feats = extract_minute_ibi_features(cleaned, raw_beats=raw_beats)
    m0 = ts0 // 60
    assert feats[m0 + 2]["sqi"] >= 0.90  # Clean window
    assert feats[m0 + 5]["sqi"] <= 0.20  # Severe optical slippage window flagged low SQI

    # Feed low-SQI motionless minutes with fake REM-like spectral metrics into stage decoder -> must stay LIGHT!
    st_ms = ts0 * 1000
    wk_ms = st_ms + 120 * 60_000
    act_rows = [{"ts_ms": (m0 + i) * 60_000, "steps": 0, "heart_rate": 65, "raw_intensity": 0, "raw_kind": 7} for i in range(120)]
    ibi_map = {}
    mot_map = {}
    for i in range(120):
        m = m0 + i
        mot_map[m] = {"totalSec": 60.0, "activeSec": 0.0, "microSec": 0.0, "stillSec": 60.0, "maxBoutSec": 0.0, "motionPct": 0.0, "activePct": 0.0}
        if 70 <= i < 100:
            # Simulated post-turn slippage: extreme fake REM numbers, but sqi = 0.05
            ibi_map[m] = {
                "ibiHr": 73.0, "ibiHr60s": 73.0, "ibiHrSd": 12.0, "rmssdMs": 20.0, "sdnnMs": 80.0,
                "sd1Sd2": 0.20, "hfNorm": 0.25, "lfHfRatio": 3.0, "respRateBpm": 16.0, "respRegularity": 0.25,
                "beatCount": 120.0, "sqi": 0.05,
            }
        else:
            ibi_map[m] = {
                "ibiHr": 65.0, "ibiHr60s": 65.0, "ibiHrSd": 3.0, "rmssdMs": 40.0, "sdnnMs": 45.0,
                "sd1Sd2": 0.50, "hfNorm": 0.52, "lfHfRatio": 0.92, "respRateBpm": 15.0, "respRegularity": 0.70,
                "beatCount": 180.0, "sqi": 1.0,
            }
    _, totals = reconstruct_physiological_stages(
        DEV, start_ts_ms=st_ms, wakeup_ts_ms=wk_ms, activity_rows=act_rows, hrv_rows=[],
        v6_highfreq={"ibiByMin": ibi_map, "motion1hzByMin": mot_map},
    )
    assert totals["rem"] == 0  # Low-SQI optical slippage must NOT hallucinate REM!


def test_model_c_quantile_bound_to_model_e_hard_gate_on_fragmented_night() -> None:
    # A fragmented 180m sleep with top-20% respRegularity=0.92, low-ish HR, but sympathetic LF/HF >= 1.25
    # or restless motionPct >= 0.08 -> Model C quantile must NOT gift free DEEP sleep!
    st_ms = _ts_ms(2026, 12, 19, 23, 0)
    wk_ms = st_ms + 180 * 60_000
    m0 = st_ms // 60_000
    act_rows = [{"ts_ms": (m0 + i) * 60_000, "steps": 0, "heart_rate": 66, "raw_intensity": 0, "raw_kind": 7} for i in range(180)]
    ibi_map = {}
    mot_map = {}
    for i in range(180):
        m = m0 + i
        is_top20 = 30 <= i < 66
        # Half of top-20% fails vagal gate (LF/HF=1.35, HF=0.42), other half fails stillness gate (mot=10%)
        mot_pct = 0.10 if (48 <= i < 66) else 0.0
        hf = 0.72 if (48 <= i < 66) else 0.42
        lfhf = 0.39 if (48 <= i < 66) else 1.38
        mot_map[m] = {
            "totalSec": 60.0, "activeSec": 6.0 if mot_pct > 0 else 0.0, "microSec": 0.0,
            "stillSec": 54.0 if mot_pct > 0 else 60.0, "maxBoutSec": 6.0 if mot_pct > 0 else 0.0,
            "motionPct": mot_pct, "activePct": mot_pct,
        }
        ibi_map[m] = {
            "ibiHr": 60.0 if is_top20 else 66.0, "ibiHr60s": 60.0 if is_top20 else 66.0,
            "ibiHrSd": 2.5, "rmssdMs": 45.0, "sdnnMs": 45.0, "sd1Sd2": 0.65,
            "hfNorm": hf, "lfHfRatio": lfhf, "respRateBpm": 14.0,
            "respRegularity": 0.92 if is_top20 else 0.65, "beatCount": 180.0, "sqi": 1.0,
        }
    _, totals = reconstruct_physiological_stages(
        DEV, start_ts_ms=st_ms, wakeup_ts_ms=wk_ms, activity_rows=act_rows, hrv_rows=[],
        v6_highfreq={"ibiByMin": ibi_map, "motion1hzByMin": mot_map},
    )
    assert totals["deep"] == 0


def test_model_d_robust_hr_detrend_short_clamped_and_long_u_shape() -> None:
    from miband_sync.sleep_calibrator import _compute_detrended_hr_baseline

    # 1. Short 120m sleep: early DEEP (56 bpm) -> mid LIGHT (62 bpm) -> late REM (68 bpm)
    # Head-tail naive line would give +6 bpm/h; clamped Theil-Sen must bound slope tightly!
    short_pts = [(t, 56.0 if t < 40 else (62.0 if t < 80 else 68.0)) for t in range(120)]
    base_s, _ = _compute_detrended_hr_baseline(120, short_pts, 62.0)
    slope_s_per_h = (base_s[-1] - base_s[0]) / (119.0 / 60.0)
    assert abs(slope_s_per_h) <= 1.0  # Clamped well below head-tail +6 bpm/h
    assert base_s[20] - 56.0 >= 4.0   # Early DEEP preserved below baseline
    assert 68.0 - base_s[100] >= 4.0  # Late REM preserved above baseline

    # 2. Long 480m (8h) overnight sleep with nocturnal U-shaped nadir (66 -> 56 -> 64 bpm)
    long_pts = []
    for t in range(480):
        # Smooth parabola bottoming at t=240m (56 bpm)
        u = ((t - 240.0) / 240.0) ** 2
        hr = 56.0 + (10.0 if t < 240 else 8.0) * u
        long_pts.append((t, hr))
    base_l, _ = _compute_detrended_hr_baseline(480, long_pts, 60.0)
    assert base_l[240] < base_l[0] - 4.0    # Captures first-half downward descent
    assert base_l[240] < base_l[479] - 3.0  # Captures second-half pre-wake ascent


def test_wakeup_phone_screen_on_guard_and_softened_rem_onset_lock(tmp_path: Path) -> None:
    store = HealthRawStore(tmp_path / "raw.db")
    st_ms = _ts_ms(2026, 12, 19, 1, 0)
    raw_wk_ms = _ts_ms(2026, 12, 19, 6, 0)
    # Motionless low-HR telemetry continues until 06:30, but user turns on phone screen at 06:08!
    act_rows = [
        ActivityMinuteRow(
            device_id=DEV, ts_ms=st_ms + i * 60_000, local_date="2026-12-19",
            steps=0, heart_rate=60, spo2=None, stress=None, distance_cm=0,
            active_calories=0, energy=None, raw_intensity=0, raw_kind=7, is_worn=1, source="mobile_spp",
        )
        for i in range(330)  # 01:00..06:29
    ]
    store.upsert_activity_minutes(act_rows)
    screen_on = _ts_ms(2026, 12, 19, 6, 8)
    det = detect_calibrated_boundaries(
        store, DEV, raw_start_ms=st_ms, raw_wake_ms=raw_wk_ms, phone_screen_on_ms=screen_on
    )
    assert det["wakeupTsMs"] <= _ts_ms(2026, 12, 19, 6, 7)

    # First 10m hard REM lock vs 20..44m softened REM taper (allows genuine afternoon-nap rebound REM)
    emissions = [(-1.5, 0.7, -0.5, 2.0) for _ in range(50)]
    path = viterbi_decode_sleep_stages(emissions, elapsed_mins=list(range(50)))
    assert all(c != STAGE_CODE_REM for c in path[:10])  # First 10m strictly blocked!
    assert STAGE_CODE_REM in path[20:45]                # Strong physiological REM allowed between 20..44m!


def test_adversarial_regressions_c1_c2_c3_m1_m2_m3_m4_m5(tmp_path: Path) -> None:
    import json
    import math
    import random
    import struct
    import zlib

    from miband_sync.sleep_calibrator import (
        _compute_detrended_hr_baseline,
        _first_phone_screen_on_after,
        auto_calibrate_recent_sleep_sessions,
    )
    from miband_sync.v6_highfreq import (
        _decode_aligned_ibi_blocks,
        _dedup_blocks_by_ts,
        clean_ibi_series,
    )

    # C1 & M4: Exact floating-point time-reversal symmetry across N=480, N=360, and noisy N=481
    for n_len, step_at in ((480, 150), (360, 120)):
        pts_fwd = [(t, 72.0 if t < step_at else 56.0) for t in range(n_len)]
        pts_rev = [(n_len - 1 - t, y) for t, y in reversed(pts_fwd)]
        b_fwd, _ = _compute_detrended_hr_baseline(n_len, pts_fwd, 62.0)
        b_rev, _ = _compute_detrended_hr_baseline(n_len, pts_rev, 62.0)
        assert max(abs(b_fwd[t] - b_rev[n_len - 1 - t]) for t in range(n_len)) < 1e-9

    rng = random.Random(42)
    noisy_481 = [(t, 62.0 + 4.0 * math.cos(2.0 * math.pi * t / 480.0) + rng.gauss(0.0, 1.5)) for t in range(481)]
    noisy_rev = [(480 - t, y) for t, y in reversed(noisy_481)]
    bn_f, _ = _compute_detrended_hr_baseline(481, noisy_481, 62.0)
    bn_r, _ = _compute_detrended_hr_baseline(481, noisy_rev, 62.0)
    assert max(abs(bn_f[t] - bn_r[480 - t]) for t in range(481)) < 1e-9

    flat_u = [
        (
            t,
            68.0
            if t < 90
            else (
                68.0 - 12.0 * (t - 90) / 90.0
                if t < 180
                else (56.0 if t < 300 else (56.0 + 10.0 * (t - 300) / 90.0 if t < 390 else 66.0))
            ),
        )
        for t in range(480)
    ]
    b_u, _ = _compute_detrended_hr_baseline(480, flat_u, 62.0)
    assert b_u[240] <= 58.5  # Flat nocturnal nadir not amputated by global Q15/Q85 cut!
    assert b_u[0] >= 63.0    # Early descent preserved!

    early_desc = [(t, 68.0 - 10.0 * t / 120.0 if t < 120 else 58.0) for t in range(480)]
    b_ed, _ = _compute_detrended_hr_baseline(480, early_desc, 60.0)
    assert b_ed[0] >= 62.0  # Not amputated down to 58.5!

    # Cycle-2 Major #1: HR-only 300m night (no v6, no HRV) must NOT disable [Q15, Q85] trim!
    st_hr_only = _ts_ms(2026, 12, 19, 0, 0)
    wk_hr_only = st_hr_only + 300 * 60_000
    m_ho = st_hr_only // 60_000
    act_ho = []
    for i in range(300):
        if i < 40:
            hr_i = 59 if i % 2 == 0 else 60
        elif i >= 260:
            hr_i = 69 if i % 2 == 0 else 70
        else:
            hr_i = 61 + (i % 7)  # 61..67, median 64
        act_ho.append({"ts_ms": (m_ho + i) * 60_000, "steps": 0, "heart_rate": hr_i, "raw_intensity": 0, "raw_kind": 7})
    _, tot_ho = reconstruct_physiological_stages(
        DEV, start_ts_ms=st_hr_only, wakeup_ts_ms=wk_hr_only, activity_rows=act_ho, hrv_rows=[]
    )
    assert tot_ho["deep"] >= 20 and tot_ho["rem"] >= 25

    # C2: Isolated 1-minute HR surge bypass (activePct=0.10, maxBout=8s so mod_motion_with_arousal is FALSE!)
    st_ms = _ts_ms(2026, 12, 19, 1, 0)
    wk_ms = st_ms + 120 * 60_000
    m0 = st_ms // 60_000
    act_c2 = [
        {
            "ts_ms": (m0 + i) * 60_000,
            "steps": 0,
            "heart_rate": 97 if 50 <= i < 60 else 62,
            "raw_intensity": 1 if 50 <= i < 60 else 0,
            "raw_kind": 1 if 50 <= i < 60 else 7,
        }
        for i in range(120)
    ]
    mot_c2 = {
        m0 + i: {
            "totalSec": 60.0,
            "activeSec": 6.0 if 50 <= i < 60 else 0.0,
            "microSec": 0.0,
            "stillSec": 54.0 if 50 <= i < 60 else 60.0,
            "maxBoutSec": 8.0 if 50 <= i < 60 else 0.0,
            "motionPct": 0.10 if 50 <= i < 60 else 0.0,
            "activePct": 0.10 if 50 <= i < 60 else 0.0,
        }
        for i in range(120)
    }
    _, tot_c2 = reconstruct_physiological_stages(
        DEV, start_ts_ms=st_ms, wakeup_ts_ms=wk_ms, activity_rows=act_c2, hrv_rows=[],
        v6_highfreq={"ibiByMin": {}, "motion1hzByMin": mot_c2},
    )
    assert tot_c2["awake"] >= 8

    # C3: Leave-one-out Stage 3 rejects period-2 alternating optical slippage (600/1200ms) & flags 750/1030ms low SQI
    t = 1797640000.0
    alt_big = []
    for k in range(300):
        v = 600.0 if k % 2 == 0 else 1200.0
        alt_big.append((t, v))
        t += v / 1000.0
    cleaned_big = clean_ibi_series(alt_big)
    assert len(cleaned_big) <= 15  # >=95% rejected (previously 288/300 slipped through!)
    f_big = extract_minute_ibi_features(cleaned_big, raw_beats=alt_big)
    assert f_big and all(v["sqi"] == 0.0 for v in f_big.values())

    t = 1797640000.0
    alt_280 = []
    for k in range(220):
        v = 750.0 if k % 2 == 0 else 1030.0
        alt_280.append((t, v))
        t += v / 1000.0
    f_alt = extract_minute_ibi_features(clean_ibi_series(alt_280), raw_beats=alt_280)
    assert f_alt and all(v["sqi"] <= 0.10 for v in f_alt.values())

    # M1 & Minor 1: Partial block doesn't pollute clockScaleRatio; 0xFF advances gap; dt=570 doesn't interleave; -1s tie keeps newer
    ts0 = 1797640000
    _, ratio_m1 = _decode_aligned_ibi_blocks(
        [(ts0, bytes([100] * 300)), (ts0 + 595, bytes([100] * 600)), (ts0 + 1190, bytes([100] * 600))]
    )
    assert 0.990 <= ratio_m1 <= 0.994  # Partial 300s block ignored; exact 595/600 = 0.99167 preserved!

    beats_ff, _ = _decode_aligned_ibi_blocks([(ts0, bytes([100] * 100 + [255] * 20 + [100] * 100))])
    assert len(beats_ff) == 200
    assert (beats_ff[100][0] - beats_ff[99][0]) >= 50.0  # 20 * 2.55s dropout gap preserved!

    beats_570, _ = _decode_aligned_ibi_blocks([(ts0, bytes([96] * 625)), (ts0 + 570, bytes([96] * 625))])
    in_ov = [b for b in beats_570 if ts0 + 570 <= b[0] < ts0 + 600]
    assert len(in_ov) <= 33  # Zero beat interleaving across early 570s flush!

    dedup_tie = _dedup_blocks_by_ts([(ts0 + 1, b"A" * 150), (ts0, b"B" * 150)], tol_sec=2)
    assert len(dedup_tie) == 1 and dedup_tie[0][1] == b"B" * 150  # Newer copy wins even with -1s jitter!

    # M2: sqi=0.0 stubs never poison ref_ibi into free REM and never satisfy v6_cov in auto_calibrate
    ibi_m2 = {}
    mot_m2 = {}
    act_m2 = [{"ts_ms": (m0 + i) * 60_000, "steps": 0, "heart_rate": 65, "raw_intensity": 0, "raw_kind": 7} for i in range(120)]
    for i in range(120):
        m = m0 + i
        mot_m2[m] = {"totalSec": 60.0, "activeSec": 0.0, "microSec": 0.0, "stillSec": 60.0, "maxBoutSec": 0.0, "motionPct": 0.0, "activePct": 0.0}
        if 60 <= i < 68:
            ibi_m2[m] = {
                "ibiHr": 65.5, "ibiHr60s": 65.5, "ibiHrSd": 1.5, "rmssdMs": 35.0, "sdnnMs": 40.0,
                "sd1Sd2": 0.45, "hfNorm": 0.42, "lfHfRatio": 1.38, "respRateBpm": 15.0, "respRegularity": 0.65,
                "beatCount": 180.0, "sqi": 1.0,
            }
        else:
            ibi_m2[m] = {
                "ibiHr": 63.16, "ibiHr60s": 63.16, "ibiHrSd": 0.0, "rmssdMs": 0.0, "sdnnMs": 0.0,
                "sd1Sd2": 0.45, "hfNorm": 0.5, "lfHfRatio": 1.0, "respRateBpm": 15.0, "respRegularity": 0.3,
                "beatCount": 0.0, "sqi": 0.0,
            }
    _, tot_m2 = reconstruct_physiological_stages(
        DEV, start_ts_ms=st_ms, wakeup_ts_ms=wk_ms, activity_rows=act_m2, hrv_rows=[],
        v6_highfreq={"ibiByMin": ibi_m2, "motion1hzByMin": mot_m2},
    )
    assert tot_m2["rem"] == 0

    # End-to-end M2: real slippage-only v6 .bin (sqi=0.0 stubs) with 0 activity rows must NOT trigger auto_calibrate!
    store_m2 = HealthRawStore(tmp_path / "m2.db")
    slip_dir = tmp_path / "m2_raw_bin"
    slip_dir.mkdir()
    slip_buf = bytearray(b"\x00" * 64)
    st_s = st_ms // 1000
    slip_payload = bytes([60, 120] * 300)  # 600ms/1200ms period-2 optical slippage -> sqi = 0.0
    for blk_i in range(6):
        slip_buf += (
            b"\xfb\xfa\xfc\xff"
            + bytes([17])
            + struct.pack("<Q", (st_s + blk_i * 595) * 10**9)
            + bytes([0x01, 0x01])
            + struct.pack(">H", len(slip_payload))
            + slip_payload
        )
    slip_buf += struct.pack("<I", zlib.crc32(slip_buf) & 0xFFFFFFFF)
    (slip_dir / "20261219T010000_00_08_01_v6.bin").write_bytes(bytes(slip_buf))
    store_m2.upsert_sleep_sessions(
        [
            SleepSessionRow(
                device_id=DEV, start_ts_ms=st_ms, wakeup_ts_ms=st_ms + 60 * 60_000,
                into_bed_ts_ms=st_ms, wake_date="2026-12-19", is_awake=1, total_min=60,
                deep_min=0, light_min=0, rem_min=0, awake_min=0, source="mobile_spp",
            )
        ]
    )
    assert auto_calibrate_recent_sleep_sessions(
        store_m2, DEV, tz=TZ, raw_bin_dir=slip_dir, now_ms=st_ms + 90 * 60_000
    ) == []

    # M3: Fallback branch blocks DEEP when HRV is severely suppressed (18ms vs 55ms median)
    act_m3 = [
        {"ts_ms": (m0 + i) * 60_000, "steps": 0, "heart_rate": 58 if 30 <= i < 70 else 64, "raw_intensity": 0, "raw_kind": 7}
        for i in range(120)
    ]
    hrv_m3 = [
        {"ts_ms": (m0 + i) * 60_000, "hrv_ms": 18 if 30 <= i < 70 else 55}
        for i in range(0, 120, 10)
    ]
    _, tot_m3 = reconstruct_physiological_stages(
        DEV, start_ts_ms=st_ms, wakeup_ts_ms=wk_ms, activity_rows=act_m3, hrv_rows=hrv_m3,
    )
    assert tot_m3["deep"] == 0

    # M5 & Minor #2: Forward wakeup stops on is_worn=0, pre-wake phone_screen_on, & survives malformed/non-dict JSONL
    store_m5 = HealthRawStore(tmp_path / "m5.db")
    raw_wk = _ts_ms(2026, 12, 19, 6, 0)
    store_m5.upsert_activity_minutes(
        [
            ActivityMinuteRow(
                device_id=DEV, ts_ms=st_ms + i * 60_000, local_date="2026-12-19",
                steps=0, heart_rate=None if i >= 301 else 60, spo2=None, stress=None,
                distance_cm=0, active_calories=0, energy=None, raw_intensity=0, raw_kind=0,
                is_worn=0 if i >= 301 else 1, source="mobile_spp",
            )
            for i in range(360)
        ]
    )
    det_unworn = detect_calibrated_boundaries(store_m5, DEV, raw_start_ms=st_ms, raw_wake_ms=raw_wk)
    assert det_unworn["wakeupTsMs"] == raw_wk  # Must NOT extend onto unworn charger!

    tl = tmp_path / "mobile_timeline.jsonl"
    tl.write_text(
        "{malformed json line\n"
        '["phone_screen_on"]\n'
        '{"kind": "phone_screen_on", "tsMs": "bad"}\n'
        + json.dumps({"kind": "phone_screen_on", "tsMs": raw_wk - 60_000}) + "\n",
        encoding="utf-8",
    )
    pre_on = _first_phone_screen_on_after(tmp_path, raw_wk, raw_wk + 60 * 60_000)
    assert pre_on == raw_wk - 60_000  # Survived bad/non-dict JSONL lines & detected screen already ON!
    det_pre_on = detect_calibrated_boundaries(
        store_m5, DEV, raw_start_ms=st_ms, raw_wake_ms=raw_wk, phone_screen_on_ms=pre_on
    )
    assert det_pre_on["wakeupTsMs"] == raw_wk


def test_cycle3_partial_v6_extrapolation_and_cardiac_auto_calibrate_gate(tmp_path: Path) -> None:
    import struct
    import zlib

    from miband_sync.sleep_calibrator import auto_calibrate_recent_sleep_sessions

    # 1. Partial-v6 480m U-shaped night (v6 only in 2nd half [270..479], full 480m minute HR present):
    # Must NOT discard uncovered 1st half HR or extrapolate baseline down to 50 bpm!
    st_ms = _ts_ms(2026, 12, 19, 0, 0)
    wk_ms = st_ms + 480 * 60_000
    m0 = st_ms // 60_000
    act_u = []
    ibi_half = {}
    for i in range(480):
        u = ((i - 240.0) / 240.0) ** 2
        circ = 58.0 + (8.0 if i < 240 else 7.0) * u
        if 30 <= i < 130:  # 100m DEEP in 1st half
            hr = circ - 5.0
            hf, lfhf = 0.78, 0.28
        elif 320 <= i < 450:  # 130m REM in 2nd half
            hr = circ + 5.0
            hf, lfhf = 0.30, 2.30
        else:
            hr = circ
            hf, lfhf = 0.52, 0.92
        act_u.append(
            {"ts_ms": (m0 + i) * 60_000, "steps": 0, "heart_rate": int(round(hr)), "raw_intensity": 0, "raw_kind": 7}
        )
        if i >= 270:
            ibi_half[m0 + i] = {
                "ibiHr": hr, "ibiHr60s": hr, "ibiHrSd": 3.0 if hf > 0.4 else 6.0,
                "rmssdMs": 45.0, "sdnnMs": 45.0, "sd1Sd2": 0.50 if hf > 0.4 else 0.30,
                "hfNorm": hf, "lfHfRatio": lfhf, "respRateBpm": 15.0,
                "respRegularity": 0.72 if hf > 0.4 else 0.40, "beatCount": 180.0, "sqi": 1.0,
            }
    _, tot_half = reconstruct_physiological_stages(
        DEV, start_ts_ms=st_ms, wakeup_ts_ms=wk_ms, activity_rows=act_u, hrv_rows=[],
        v6_highfreq={"ibiByMin": ibi_half, "motion1hzByMin": {}},
    )
    assert tot_half["deep"] >= 40   # 1st-half DEEP preserved (was 0m before fix!)
    assert tot_half["rem"] <= 155   # No runaway REM inflation (was 233m before fix!)

    # 2. Mixed 180m night: 0..89 v6 DEEP (hfNorm=0.66) + 90..179 unverified LIGHT(63)/REM(70)
    wk180 = st_ms + 180 * 60_000
    act_mix = []
    ibi_mix = {}
    for i in range(180):
        hr = 57.0 if i < 90 else (63.0 if i < 140 else 70.0)
        act_mix.append(
            {"ts_ms": (m0 + i) * 60_000, "steps": 0, "heart_rate": int(hr), "raw_intensity": 0, "raw_kind": 7}
        )
        if i < 90:
            ibi_mix[m0 + i] = {
                "ibiHr": 57.0, "ibiHr60s": 57.0, "ibiHrSd": 2.2, "rmssdMs": 55.0, "sdnnMs": 45.0,
                "sd1Sd2": 0.75, "hfNorm": 0.66, "lfHfRatio": 0.52, "respRateBpm": 14.0,
                "respRegularity": 0.85, "beatCount": 180.0, "sqi": 1.0,
            }
    _, tot_mix = reconstruct_physiological_stages(
        DEV, start_ts_ms=st_ms, wakeup_ts_ms=wk180, activity_rows=act_mix, hrv_rows=[],
        v6_highfreq={"ibiByMin": ibi_mix, "motion1hzByMin": {}},
    )
    assert tot_mix["deep"] >= 50  # 0..89 v6 DEEP preserved (was 0m before fix!)

    # 3. Slippage 0x01 + VALID 0x00 1Hz motion .bin (0 activity rows) must NOT wipe valid firmware stages!
    store_g = HealthRawStore(tmp_path / "gate.db")
    rdir = tmp_path / "gate_raw_bin"
    rdir.mkdir()
    buf = bytearray(b"\x00" * 64)
    st_s = st_ms // 1000
    slip_pl = bytes([60, 120] * 300)
    mot_pl = bytes([0xAA] * 150)
    for bi in range(18):
        ts_b = st_s + bi * 595
        buf += (
            b"\xfb\xfa\xfc\xff" + bytes([17]) + struct.pack("<Q", ts_b * 10**9)
            + bytes([0x00, 0x00]) + struct.pack(">H", len(mot_pl)) + mot_pl
        )
        buf += (
            b"\xfb\xfa\xfc\xff" + bytes([17]) + struct.pack("<Q", ts_b * 10**9)
            + bytes([0x01, 0x01]) + struct.pack(">H", len(slip_pl)) + slip_pl
        )
    buf += struct.pack("<I", zlib.crc32(buf) & 0xFFFFFFFF)
    (rdir / "20261219T000000_00_08_01_v6.bin").write_bytes(bytes(buf))
    store_g.upsert_sleep_sessions(
        [
            SleepSessionRow(
                device_id=DEV, start_ts_ms=st_ms, wakeup_ts_ms=wk180, into_bed_ts_ms=st_ms,
                wake_date="2026-12-19", is_awake=1, total_min=180,
                deep_min=50, light_min=90, rem_min=40, awake_min=0, source="mobile_spp",
            )
        ]
    )
    store_g.upsert_sleep_stages(
        [
            SleepStageRow(DEV, st_ms, STAGE_CODE_LIGHT, "LIGHT", "mobile_spp"),
            SleepStageRow(DEV, st_ms + 30 * 60_000, STAGE_CODE_DEEP, "DEEP", "mobile_spp"),
            SleepStageRow(DEV, st_ms + 80 * 60_000, STAGE_CODE_LIGHT, "LIGHT", "mobile_spp"),
            SleepStageRow(DEV, st_ms + 120 * 60_000, STAGE_CODE_REM, "REM", "mobile_spp"),
            SleepStageRow(DEV, st_ms + 160 * 60_000, STAGE_CODE_LIGHT, "LIGHT", "mobile_spp"),
        ]
    )
    # 3A: Motion-only v6 (PPG slipped to sqi=0.0, 0 activity rows) -> auto_calibrate must NOT fire!
    assert auto_calibrate_recent_sleep_sessions(
        store_g, DEV, tz=TZ, raw_bin_dir=rdir, now_ms=wk180 + 30 * 60_000
    ) == []
    # 3B: HR-less activity_minutes (heart_rate=None) -> auto_calibrate must STILL NOT fire!
    store_g.upsert_activity_minutes(
        [
            ActivityMinuteRow(
                device_id=DEV, ts_ms=st_ms + i * 60_000, local_date="2026-12-19",
                steps=0, heart_rate=None, spo2=None, stress=None, distance_cm=0,
                active_calories=0, energy=None, raw_intensity=0, raw_kind=7, is_worn=1, source="mobile_spp",
            )
            for i in range(180)
        ]
    )
    assert auto_calibrate_recent_sleep_sessions(
        store_g, DEV, tz=TZ, raw_bin_dir=rdir, now_ms=wk180 + 30 * 60_000
    ) == []
    # Original valid firmware stages must remain 100% intact!
    sess_after = store_g.query_sleep_sessions(since="2026-12-19", device_id=DEV)[0]
    assert sess_after["deep_min"] == 50 and sess_after["rem_min"] == 40 and sess_after["source"] == "mobile_spp"


def test_psg_calibrated_high_lfhf_sleeper_no_rem_explosion_and_late_process_s() -> None:
    # 1. Sleeper with naturally elevated sympathetic baseline (lfhf_med = 2.50, hf_med = 0.29 — e.g. stress,
    # illness, fatigue, or apnea like SLPDB): calm N2 at LF/HF=2.50 must stay LIGHT, NOT explode to 55% REM!
    st_ms = _ts_ms(2026, 12, 19, 0, 0)
    wk_ms = st_ms + 240 * 60_000
    m0 = st_ms // 60_000
    act_rows = []
    ibi_map = {}
    mot_map = {}
    for i in range(240):
        m = m0 + i
        is_true_rem = 150 <= i < 185
        hr = 75.0 if is_true_rem else 69.0
        hf = 0.16 if is_true_rem else 0.29
        lfhf = 5.25 if is_true_rem else 2.45
        act_rows.append({"ts_ms": m * 60_000, "steps": 0, "heart_rate": int(hr), "raw_intensity": 0, "raw_kind": 7})
        mot_map[m] = {"totalSec": 60.0, "activeSec": 0.0, "microSec": 0.0, "stillSec": 60.0, "maxBoutSec": 0.0, "motionPct": 0.0, "activePct": 0.0}
        ibi_map[m] = {
            "ibiHr": hr, "ibiHr60s": hr, "ibiHrSd": 5.5 if is_true_rem else 2.8,
            "rmssdMs": 30.0, "sdnnMs": 45.0, "sd1Sd2": 0.22 if is_true_rem else 0.34,
            "hfNorm": hf, "lfHfRatio": lfhf, "respRateBpm": 16.0,
            "respRegularity": 0.38 if is_true_rem else 0.55, "beatCount": 180.0, "sqi": 1.0,
        }
    _, tot = reconstruct_physiological_stages(
        DEV, start_ts_ms=st_ms, wakeup_ts_ms=wk_ms, activity_rows=act_rows, hrv_rows=[],
        v6_highfreq={"ibiByMin": ibi_map, "motion1hzByMin": mot_map},
    )
    # Must catch the real REM bout (150..185 = 35m) WITHOUT flipping calm LF/HF=2.45 LIGHT into REM!
    assert 20 <= tot["rem"] <= 55
    assert tot["light"] >= 180

    # 2. Late-night Process-S negative decay (>3.5h): identical mild-DEEP emissions win in Q1 (t=40..70)
    # while staying LIGHT in Q4 (t=400..430) — with ZERO free positive early DEEP bonus!
    emissions = [(-1.5, 0.70, 0.0, -0.5) for _ in range(460)]
    for t in range(40, 75):
        emissions[t] = (-1.5, 0.65, 1.15, -0.5)
    for t in range(400, 435):
        emissions[t] = (-1.5, 0.65, 1.15, -0.5)
    path = viterbi_decode_sleep_stages(emissions, elapsed_mins=list(range(460)))
    assert path[40:75].count(STAGE_CODE_DEEP) >= 25
    assert path[400:435].count(STAGE_CODE_DEEP) == 0





