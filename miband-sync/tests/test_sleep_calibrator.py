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
    for a, b in zip(decoded, decoded[1:]):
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

