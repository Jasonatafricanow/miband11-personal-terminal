"""Unit tests for pro_sports.py multi-sport science algorithms & longitudinal profile."""

from __future__ import annotations

import json
import math
import threading
import urllib.request
from datetime import datetime, timedelta, timezone
from http.server import ThreadingHTTPServer
from pathlib import Path
from zoneinfo import ZoneInfo

from miband_sync.config import Config
from miband_sync.pro_sports import (
    analyze_pro_workout,
    compute_aerobic_decoupling,
    compute_athlete_performance_profile,
    compute_daniels_vdot,
    compute_hr_tss,
    compute_mean_maximal_speed_curve,
    compute_metabolic_power_profile,
    compute_pmc_and_foster,
    compute_seiler_tid,
    estimate_cycling_power,
    estimate_vo2max_submax_running,
    estimate_vo2max_uth,
    fit_critical_speed,
    grade_adjusted_speed_mps,
    minetti_energy_cost,
    predict_race_times_from_vdot,
)
from miband_sync.raw_store import BodyMetricRow, DailySummaryRow, HealthRawStore, SportWorkoutRow, SportWorkoutSampleRow
from miband_sync.web_console import make_console_handler


def test_minetti_energy_cost_and_gap_physics():
    # Exact flat-ground constants from Minetti et al. (2002)
    assert abs(minetti_energy_cost(0.0, mode="running") - 3.6) < 1e-6
    assert abs(minetti_energy_cost(0.0, mode="walking") - 2.5) < 1e-6
    # Uphill +10% increases running energy cost significantly (~5.98 J/kg/m)
    up10 = minetti_energy_cost(0.10, mode="running")
    assert 5.7 < up10 < 6.3
    # Gentle downhill -10% reduces cost relative to flat, while extreme -40% rises again (eccentric braking)
    dn10 = minetti_energy_cost(-0.10, mode="running")
    dn40 = minetti_energy_cost(-0.40, mode="running")
    assert dn10 < 3.6
    assert dn40 > dn10
    # Uphill GAP speed is faster than actual ground speed
    gap_up = grade_adjusted_speed_mps(3.0, 0.10, mode="running")
    assert gap_up > 4.5


def test_aerobic_decoupling_coupled_vs_drifted_run():
    base_ts = 1_760_000_000
    # Coupled 30-min steady run (3.2 m/s, steady HR ~148)
    coupled_samples = [
        {"ts_sec": base_ts + t, "speed_mps": 3.2, "heart_rate": 148, "cadence_spm": 176, "alt_m": 50.0}
        for t in range(1800)
    ]
    res_c = analyze_pro_workout(coupled_samples, exercise_type="running", rhr_bpm=55.0, hr_max_bpm=195.0)
    dec_c = res_c["aerobicDecoupling"]
    assert dec_c["status"] == "aerobic_coupled"
    assert abs(dec_c["decouplingPct"]) < 1.0

    # Drifted 30-min run: same 3.2 m/s speed, HR drifts from 142 -> 168 (+18% HR drift -> >10% decoupling)
    drifted_samples = [
        {
            "ts_sec": base_ts + t,
            "speed_mps": 3.2,
            "heart_rate": int(round(142 + (26.0 * t / 1800.0))),
            "cadence_spm": 178 if t < 900 else 170,
            "alt_m": 50.0,
        }
        for t in range(1800)
    ]
    res_d = analyze_pro_workout(drifted_samples, exercise_type="running", rhr_bpm=55.0, hr_max_bpm=195.0)
    dec_d = res_d["aerobicDecoupling"]
    assert dec_d["decouplingPct"] > 6.5
    assert dec_d["status"] in ("mild_drift", "decoupled")
    assert dec_d["cadenceDriftPct"] < -3.0


def test_vo2max_submax_uth_and_daniels_vdot_roundtrip():
    # Uth resting anchor: 15.3 * 200 / 55 = 55.6
    assert abs((estimate_vo2max_uth(55.0, 200.0) or 0.0) - 55.6) <= 0.2

    # Steady submax outdoor run at 3.33 m/s (12 km/h = 200 m/min => ACSM VO2 = 43.5 ml/kg/min)
    # With RHR=55, HRmax=195 (span=140), HR=160 => %HRR = 105/140 = 0.75 => VO2max = 3.5 + 40/0.75 = 56.8
    base_ts = 1_760_000_000
    run_samples = [
        {"ts_sec": base_ts + t, "speed_mps": 3.333, "heart_rate": 160, "alt_m": 100.0}
        for t in range(600)
    ]
    res_run = analyze_pro_workout(run_samples, exercise_type="running", rhr_bpm=55.0, hr_max_bpm=195.0)
    assert res_run["vo2maxSubmax"]["gateReason"] == "ok"
    assert abs(res_run["vo2maxSubmax"]["vo2max"] - 56.8) < 0.8

    # Slow walk must be gated out (never fabricate running VO2max from walking)
    walk_samples = [
        {"ts_sec": base_ts + t, "speed_mps": 1.3, "heart_rate": 110, "alt_m": 100.0}
        for t in range(600)
    ]
    res_walk = analyze_pro_workout(walk_samples, exercise_type="walking", rhr_bpm=55.0, hr_max_bpm=195.0)
    assert res_walk["vo2maxSubmax"]["vo2max"] is None

    # Jack Daniels VDOT for 20:00 5K is ~49.8; round-trip prediction should recover 1200s within 3s
    vdot_20 = compute_daniels_vdot(5000.0, 1200.0)
    assert vdot_20 is not None and 49.0 <= vdot_20 <= 50.5
    preds = predict_race_times_from_vdot(vdot_20)
    assert abs(preds["predictedSec"]["5k"] - 1200) <= 3
    assert preds["predictedSec"]["10k"] > preds["predictedSec"]["5k"] * 2.0


def test_critical_speed_and_cycling_power_and_metabolic_power():
    # Exact hyperbolic efforts: CS = 3.8 m/s, D' = 220 m
    true_cs, true_dp = 3.8, 220.0
    mmp_map = {t: true_cs + (true_dp / t) for t in (180, 300, 600, 1200)}
    fit = fit_critical_speed(mmp_map)
    assert fit is not None
    assert abs(fit["csMps"] - true_cs) < 0.01
    assert abs(fit["dPrimeM"] - true_dp) < 0.5
    assert fit["r2"] > 0.999

    # Road cycling uphill at 5.0 m/s on +5% grade (81.5 kg total mass):
    # P_grav ≈ 81.5*9.80665*0.05*5 = 199.8W, P_roll ≈ 18.0W, P_aero ≈ 27.6W -> ~251W mechanical
    base_ts = 1_760_100_000
    cyc_samples = [
        {"ts_sec": base_ts + t, "speed_mps": 5.0, "heart_rate": 158, "alt_m": 100.0 + 0.25 * t}
        for t in range(300)
    ]
    res_cyc = analyze_pro_workout(cyc_samples, exercise_type="biking", rhr_bpm=55.0, hr_max_bpm=195.0, body_mass_kg=72.0)
    cp = res_cyc["cyclingPower"]
    assert cp is not None
    assert 225.0 <= cp["avgPowerW"] <= 280.0
    assert cp["normalizedPowerW"] >= cp["avgPowerW"] * 0.98
    assert res_cyc["gap"]["vamMetersPerHour"] is not None
    assert 820.0 <= res_cyc["gap"]["vamMetersPerHour"] <= 980.0

    # Metabolic power on flat + sprint acceleration run
    sprint_samples = [
        {
            "ts_sec": base_ts + t,
            "speed_mps": 2.5 + (3.0 if 50 <= t <= 65 else 0.0),
            "heart_rate": 165,
            "alt_m": 20.0,
        }
        for t in range(200)
    ]
    res_run = analyze_pro_workout(sprint_samples, exercise_type="running", rhr_bpm=55.0, hr_max_bpm=195.0)
    mp = res_run["metabolicPower"]
    assert mp is not None
    assert mp["peakPowerWkg"] > 20.0
    assert mp["highPowerSec"] > 0
    assert mp["totalEnergyKjKg"] > 1.5


def test_pmc_foster_monotony_and_seiler_polarization_index():
    # 1. Identical daily load 60 TSS for 42 days -> CTL approaches 60, Monotony shoots >= 2.0 (high risk)
    d0 = datetime(2026, 1, 1)
    uniform_loads = {(d0 + timedelta(days=i)).strftime("%Y-%m-%d"): 60.0 for i in range(42)}
    pmc_uni = compute_pmc_and_foster(uniform_loads, as_of_date="2026-02-11")
    assert pmc_uni["ctl"] > 35.0
    assert pmc_uni["monotony7d"] >= 2.0
    assert pmc_uni["monotonyRisk"] == "high_overtraining_risk"

    # 2. Well-polarized hard/easy alternating week -> low monotony (< 1.5)
    alt_week = {
        "2026-02-05": 110.0,
        "2026-02-06": 0.0,
        "2026-02-07": 95.0,
        "2026-02-08": 25.0,
        "2026-02-09": 0.0,
        "2026-02-10": 120.0,
        "2026-02-11": 0.0,
    }
    pmc_alt = compute_pmc_and_foster(alt_week, as_of_date="2026-02-11")
    assert pmc_alt["monotony7d"] < 1.5
    assert pmc_alt["monotonyRisk"] == "normal"

    # 3. Seiler 80/5/15 Polarized distribution -> PI = log10((0.80 / 0.05) * 0.15 * 100) = log10(240) ≈ 2.38 > 2.0
    tid_pol = compute_seiler_tid(800, 50, 150)
    assert tid_pol["classification"] == "polarized"
    assert abs(tid_pol["polarizationIndex"] - 2.38) < 0.02

    # 4. Pyramidal 75/20/5 -> PI = log10((0.75/0.20)*0.05*100) = log10(18.75) ≈ 1.27 <= 2.0
    tid_pyr = compute_seiler_tid(750, 200, 50)
    assert tid_pyr["classification"] == "pyramidal"
    assert tid_pyr["polarizationIndex"] < 2.0

    # 5. Zero-Z2 Treff (2024) safe edge case
    tid_z0 = compute_seiler_tid(850, 0, 150)
    assert tid_z0["z2Clamped"] is True
    assert tid_z0["classification"] == "polarized"

    # 6. hrTSS sanity: 1 hour at 0.85 HRR (~LTHR) == 100.0 hrTSS
    hr_at_85 = 55.0 + 0.85 * (195.0 - 55.0)
    assert abs(compute_hr_tss(duration_sec=3600, avg_hr=hr_at_85, rhr_bpm=55.0, hr_max_bpm=195.0) - 100.0) < 0.5


def test_athlete_profile_sqlite_and_http_endpoint(tmp_path: Path):
    store = HealthRawStore(tmp_path / "health_raw.db")
    dev = "dev_test"
    tz = ZoneInfo("Asia/Shanghai")

    # Seed resting HR + body weight + multi-sport workouts + 1 Hz running samples
    store.upsert_daily_summaries(
        [
            DailySummaryRow(
                device_id=dev,
                day_date="2026-12-18",
                ts_ms=1_797_580_800_000,
                steps=9500,
                hr_resting=54,
                hr_avg=72,
                hr_min=50,
                hr_max=201,
                spo2_avg=98,
                spo2_min=96,
                spo2_max=99,
                stress_avg=28,
                stress_min=15,
                stress_max=55,
                calories=2200,
                active_calories=480,
                standing=10,
                recovery_hours=None,
                vitality_current=None,
                source="band_v5",
            )
        ]
    )
    store.upsert_body_metrics(
        [BodyMetricRow(device_id=dev, day_date="2026-12-18", metric="weight_kg", value=71.5, unit="kg", source="archive_garmin")]
    )

    st_sec = int(datetime(2026, 12, 18, 7, 30, tzinfo=tz).timestamp())
    st_ms = st_sec * 1000
    store.upsert_sport_workouts(
        [
            SportWorkoutRow(
                device_id=dev,
                start_ts_ms=st_ms,
                end_ts_ms=st_ms + 1800_000,
                duration_sec=1800,
                exercise_type="running",
                title="晨跑 10K",
                distance_m=6000,
                hr_avg=160,
                hr_max=182,
                source="merged_garmin935_miband11",
            )
        ]
    )
    store.upsert_sport_workout_samples(
        [
            SportWorkoutSampleRow(
                device_id=dev,
                workout_start_ms=st_ms,
                ts_sec=st_sec + t,
                heart_rate=160,
                cadence_spm=176,
                alt_m=30.0,
                speed_mps=3.333,
                source="garmin_935_fit",
            )
            for t in range(1800)
        ]
    )

    prof = compute_athlete_performance_profile(store, dev, tz=tz, as_of_date="2026-12-19")
    assert prof["ok"] is True
    assert prof["anchors"]["rhrBpm"] == 54.0
    assert prof["anchors"]["hrMaxBpm"] == 201.0
    assert prof["anchors"]["bodyMassKg"] == 71.5
    assert prof["vo2max"]["uthRestingAnchor"] is not None
    assert prof["vo2max"]["submaxRunningMedian"] is not None
    assert prof["vdot"] is not None
    assert len(prof["recentProWorkouts"]) == 1
    assert prof["recentProWorkouts"][0]["decouplingPct"] is not None

    # Verify authenticated HTTP endpoint /api/mobile/sports/pro-profile
    base_cfg = Config.from_env(tmp_path)
    cfg = Config(**{**base_cfg.__dict__, "device_id": dev, "ingest_token": "tok-pro-test"})
    srv = ThreadingHTTPServer(("127.0.0.1", 0), make_console_handler(cfg, store))
    port = srv.server_address[1]
    th = threading.Thread(target=srv.serve_forever, daemon=True)
    th.start()
    try:
        req = urllib.request.Request(
            f"http://127.0.0.1:{port}/api/mobile/sports/pro-profile?days=30&date=2026-12-19",
            headers={"Authorization": "Bearer tok-pro-test"},
        )
        with urllib.request.urlopen(req, timeout=5) as resp:
            body = json.loads(resp.read().decode("utf-8"))
        assert body["ok"] is True
        assert body["anchors"]["hrMaxBpm"] == 201.0
        assert body["pmc"]["atl"] > 0.0
    finally:
        srv.shutdown()
        srv.server_close()
