"""Tests for pure-Python Garmin FIT decoder (1Hz + 25Hz SensorLogger) and arm-swing IMU denoiser."""

from __future__ import annotations

import math
import struct
from datetime import timezone

import pytest

from miband_sync.garmin_fit import (
    FIT_EPOCH_UNIX,
    GRAVITY_MPS2,
    MESG_ACCELEROMETER_DATA,
    MESG_GYROSCOPE_DATA,
    MESG_HRV,
    MESG_RECORD,
    MESG_SESSION,
    MESG_THREE_D_SENSOR_CALIBRATION,
    fit_crc16,
    parse_fit_bytes,
)
from miband_sync.imu_denoiser import (
    clean_arm_swing_imu,
    compute_player_load,
    estimate_arm_swing_freq,
    estimate_lag_samples,
    evaluate_against_torso,
    fuse_dual_arm_antiphase,
    lever_arm_compensate,
    madgwick_world_linear_accel,
    zero_phase_lowpass,
)


def _build_synthetic_fit(*, with_sensor_logger: bool = True) -> bytes:
    """Build a spec-compliant Garmin FIT binary with Session, Records, HRV, and 25 Hz SensorLogger."""
    body = bytearray()

    def add_def(ltype: int, gnum: int, fields: list[tuple[int, int, int]]) -> None:
        body.append(0x40 | (ltype & 0x0F))
        body.append(0)  # reserved
        body.append(0)  # little-endian
        body.extend(struct.pack("<H", gnum))
        body.append(len(fields))
        for fid, fsz, btype in fields:
            body.extend(bytes([fid, fsz, btype]))

    def add_data(ltype: int, payload: bytes) -> None:
        body.append(ltype & 0x0F)
        body.extend(payload)

    base_fit_ts = 1_100_000_000  # ~2024-11

    # Local 0: Session (mesg 18) -> start_time(2,u32), sport(5,enum), elapsed(7,u32), dist(9,u32), avg_hr(16,u8), max_hr(17,u8)
    add_def(0, MESG_SESSION, [(2, 4, 6), (5, 1, 0), (7, 4, 6), (9, 4, 6), (16, 1, 2), (17, 1, 2)])
    add_data(0, struct.pack("<IBIIBB", base_fit_ts, 1, 60_000, 25_000, 158, 184))

    # Local 1: Record (mesg 20) -> ts(253,u32), lat(0,s32), lon(1,s32), hr(3,u8), cad(4,u8), dist(5,u32), spd(73,u32)
    add_def(1, MESG_RECORD, [(253, 4, 6), (0, 4, 5), (1, 4, 5), (3, 1, 2), (4, 1, 2), (5, 4, 6), (73, 4, 6)])
    lat_sc = int(round(39.93018 / (180.0 / 2**31)))
    lon_sc = int(round(116.44720 / (180.0 / 2**31)))
    for i in range(10):
        add_data(
            1,
            struct.pack(
                "<IiiBBII",
                base_fit_ts + i,
                lat_sc + i * 120,
                lon_sc + i * 80,
                150 + i,
                88,  # 88 strides/min -> 176 spm running cadence
                i * 450,  # 4.5 m/s
                4500,  # 4.500 m/s
            ),
        )

    # Local 2: HRV (mesg 78) -> time(0, 5*u16)
    add_def(2, MESG_HRV, [(0, 10, 4)])
    add_data(2, struct.pack("<5H", 620, 615, 630, 0xFFFF, 0xFFFF))

    if with_sensor_logger:
        # Local 3: 3D Sensor Calibration (mesg 167): sensor_type(0,enum), cal_factor(1,u32), cal_divisor(2,u32), level_shift(3,u32)
        add_def(3, MESG_THREE_D_SENSOR_CALIBRATION, [(0, 1, 0), (1, 4, 6), (2, 4, 6), (3, 4, 6)])
        add_data(3, struct.pack("<BIII", 0, 1, 1000, 0))  # 1000 counts = 1.0 g

        # Local 4: Accelerometer Data (mesg 165): ts(253,u32), ts_ms(0,u16), offsets(1,25*u16), ax(2,25*s16), ay(3,25*s16), az(4,25*s16)
        add_def(
            4,
            MESG_ACCELEROMETER_DATA,
            [(253, 4, 6), (0, 2, 4), (1, 50, 4), (2, 50, 3), (3, 50, 3), (4, 50, 3)],
        )
        for sec in range(4):
            offsets = [i * 40 for i in range(25)]
            ax = [int(round(300 * math.sin(2 * math.pi * 1.5 * (sec + i / 25.0)))) for i in range(25)]
            ay = [0] * 25
            az = [1000] * 25  # +1.0 g
            add_data(
                4,
                struct.pack("<IH", base_fit_ts + sec, 0)
                + struct.pack("<25H", *offsets)
                + struct.pack("<25h", *ax)
                + struct.pack("<25h", *ay)
                + struct.pack("<25h", *az),
            )

        # Local 5: Gyroscope Data (mesg 164) pre-calibrated floats (5,6,7)
        add_def(
            5,
            MESG_GYROSCOPE_DATA,
            [(253, 4, 6), (0, 2, 4), (1, 50, 4), (5, 100, 8), (6, 100, 8), (7, 100, 8)],
        )
        for sec in range(4):
            offsets = [i * 40 for i in range(25)]
            zeros = [0.0] * 25
            add_data(
                5,
                struct.pack("<IH", base_fit_ts + sec, 0)
                + struct.pack("<25H", *offsets)
                + struct.pack("<25f", *zeros)
                + struct.pack("<25f", *zeros)
                + struct.pack("<25f", *zeros),
            )

    # Build 14-byte FIT header + header CRC + file CRC
    hdr_wo_crc = struct.pack("<BBHI4s", 14, 0x20, 2140, len(body), b".FIT")
    hdr_crc = fit_crc16(hdr_wo_crc)
    full_wo_crc = hdr_wo_crc + struct.pack("<H", hdr_crc) + bytes(body)
    file_crc = fit_crc16(full_wo_crc)
    return full_wo_crc + struct.pack("<H", file_crc)


def test_parse_fit_standard_and_25hz_sensor_logger() -> None:
    raw = _build_synthetic_fit(with_sensor_logger=True)
    parsed = parse_fit_bytes(raw)
    s = parsed.summary()

    assert parsed.crc_valid is True
    assert parsed.sport == "running"
    assert len(parsed.records) == 10
    assert s["gpsPointCount"] == 10
    assert s["avgCadenceSpm"] == pytest.approx(176.0, abs=0.5)
    assert s["maxSpeedKmh"] == pytest.approx(16.2, abs=0.1)
    assert parsed.hrv_rr_ms == [620.0, 615.0, 630.0]

    # 25 Hz SensorLogger accel + gyro merged cleanly
    assert len(parsed.accel_samples) == 100
    assert s["accelSampleHz"] == pytest.approx(25.0, abs=0.3)
    assert parsed.accel_samples[0].az_mps2 == pytest.approx(GRAVITY_MPS2, abs=0.05)
    assert parsed.accel_samples[0].gx_rads == pytest.approx(0.0, abs=1e-6)

    # Track points tuple format matches football_store
    pts = parsed.to_track_points()
    assert len(pts) == 10
    assert pts[0][0].tzinfo == timezone.utc
    assert pts[0][1] == pytest.approx(39.93018, abs=1e-4)
    assert pts[0][3] == 150.0
    assert pts[0][4] == pytest.approx(4.5, abs=1e-3)


def test_arm_swing_harmonic_notch_preserves_torso_surge() -> None:
    fs = 50.0
    n = int(fs * 20.0)
    f_stride = 1.45  # 174 spm
    ax, ay, az = [], [], []
    torso_surge = []
    for i in range(n):
        t = i / fs
        # Smooth 3.5s sprint acceleration surge peaking at +3.2 m/s^2 around t=10s
        surge = 3.2 * math.exp(-0.5 * ((t - 10.0) / 1.4) ** 2)
        torso_surge.append(surge)
        # Strong wrist arm-swing periodic interference at f_stride (tangential) + 2*f_stride (centripetal)
        swing_x = 9.0 * math.sin(2.0 * math.pi * f_stride * t) + 4.5 * math.cos(4.0 * math.pi * f_stride * t)
        swing_y = 3.5 * math.cos(2.0 * math.pi * f_stride * t)
        ax.append(surge + swing_x)
        ay.append(swing_y)
        az.append(GRAVITY_MPS2 + 2.5 * math.sin(4.0 * math.pi * f_stride * t))

    res = clean_arm_swing_imu(ax, ay, az, fs)
    assert res.stride_hz == pytest.approx(f_stride, abs=0.08)
    assert res.cadence_spm == pytest.approx(174.0, abs=10.0)
    assert res.player_load_cleaned < res.player_load_raw * 0.65

    raw_eval = evaluate_against_torso(res.raw_dyn_mag, torso_surge, fs)
    lpf_eval = evaluate_against_torso(res.lpf_dyn_mag, torso_surge, fs)
    notch_eval = evaluate_against_torso(res.notch_dyn_mag, torso_surge, fs)
    vec_lin_eval = evaluate_against_torso(res.notch_lpf_vec_lin, torso_surge, fs)
    # Pre-norm per-axis harmonic notch + LPF + Pythagorean projection beats post-norm LPF and recovers linear amplitude
    assert vec_lin_eval["lowFreqR"] > lpf_eval["lowFreqR"] + 0.20
    assert vec_lin_eval["lowFreqR"] > 0.85
    assert max(res.notch_lpf_vec_lin) > 2.2  # linear recovery vs ~0.5 m/s^2 for naive ||a||-g
    assert notch_eval["rmseMps2"] < raw_eval["rmseMps2"] * 0.55


def test_madgwick_world_frame_removes_gravity_under_pitch_swing() -> None:
    fs = 50.0
    n = int(fs * 10.0)
    # Pure arm pitch oscillation +-40 deg at 1.4 Hz with zero linear translation -> world accel must stay near 0
    amp = math.radians(40.0)
    w = 2.0 * math.pi * 1.4
    ax, ay, az, gx, gy, gz = [], [], [], [], [], []
    for i in range(n):
        t = i / fs
        theta = amp * math.sin(w * t)
        omega = amp * w * math.cos(w * t)
        # Body frame gravity rotated by pitch theta around Y axis
        ax.append(-GRAVITY_MPS2 * math.sin(theta))
        ay.append(0.0)
        az.append(GRAVITY_MPS2 * math.cos(theta))
        gx.append(0.0)
        gy.append(omega)
        gz.append(0.0)

    wx, wy, wz, horiz = madgwick_world_linear_accel(ax, ay, az, gx, gy, gz, fs, beta=0.04)
    # After 1s settling, horizontal gravity leak should stay tiny (< 0.8 m/s^2 vs 6.3 m/s^2 raw body X)
    settled_horiz_rms = math.sqrt(sum(v * v for v in horiz[100:]) / len(horiz[100:]))
    raw_ax_rms = math.sqrt(sum(v * v for v in ax[100:]) / len(ax[100:]))
    assert settled_horiz_rms < raw_ax_rms * 0.25


def test_dual_arm_antiphase_lag_lock_and_cancellation() -> None:
    fs = 50.0
    n = int(fs * 12.0)
    true_lag = 14  # right stream delayed by +14 samples (280 ms): rx[i + 14] == event at t = i/fs
    f_stride = 1.5
    lx, ly, lz = [], [], []
    rx_raw = [0.0] * true_lag
    ry_raw = [0.0] * true_lag
    rz_raw = [GRAVITY_MPS2] * true_lag
    torso = []
    for i in range(n):
        t = i / fs
        # Sync clap impulse at t=1.0s (common mode on both wrists)
        clap = 18.0 * math.exp(-0.5 * ((t - 1.0) / 0.04) ** 2)
        surge = 2.5 * math.exp(-0.5 * ((t - 7.0) / 1.0) ** 2) if t > 2.5 else 0.0
        swing = 8.0 * math.sin(2.0 * math.pi * f_stride * t) if t > 2.5 else 0.0
        torso.append(surge)
        lx.append(surge + swing + clap)
        ly.append(0.0)
        lz.append(GRAVITY_MPS2)
        rx_raw.append(surge - swing + clap)
        ry_raw.append(0.0)
        rz_raw.append(GRAVITY_MPS2)

    fused = fuse_dual_arm_antiphase(
        (lx, ly, lz),
        (rx_raw, ry_raw, rz_raw),
        fs,
        sync_window_sec=3.0,
    )
    assert fused["lagSamples"] == true_lag
    assert fused["syncCorr"] > 0.95
    fx, _, _ = fused["fusedXyz"]
    # After t=3s (idx 150..n), antiphase swing cancels to near zero leaving pure torso surge!
    err = math.sqrt(sum((fx[i] - torso[i]) ** 2 for i in range(150, len(fx))) / (len(fx) - 150))
    assert err < 0.05
    assert compute_player_load(lx, ly, lz, fs) > 0.0


def test_upper_arm_lever_arm_compensation_recovers_sprint_surge() -> None:
    fs = 50.0
    n = int(fs * 20.0)
    r_true = 0.13
    ax, ay, az, gx, gy, gz, true_surge = [], [], [], [], [], [], []
    w_freq = 2.0 * math.pi * 1.5
    amp = math.radians(32.0)
    thetas = []
    for i in range(n):
        t = i / fs
        surge = 3.5 * math.exp(-0.5 * ((t - 10.0) / 0.9) ** 2)
        true_surge.append(surge)
        # Smooth C^2 ramp-up after 1s standstill init
        u = max(0.0, min(1.0, (t - 1.0) / 1.0))
        active = u * u * (3.0 - 2.0 * u)
        thetas.append(active * amp * math.sin(w_freq * max(0.0, t - 1.0)))

    omegas = [(thetas[min(n - 1, i + 1)] - thetas[max(0, i - 1)]) * (0.5 * fs) for i in range(n)]
    alphas = [(omegas[min(n - 1, i + 1)] - omegas[max(0, i - 1)]) * (0.5 * fs) for i in range(n)]
    for i in range(n):
        theta, omega, alpha, surge = thetas[i], omegas[i], alphas[i], true_surge[i]
        ct, st = math.cos(theta), math.sin(theta)
        # Rigid humerus sensor with +Z pointing up toward shoulder -> r = (0, 0, -r_true)
        ax.append(ct * surge - st * GRAVITY_MPS2 - alpha * r_true)
        ay.append(0.0)
        az.append(st * surge + ct * GRAVITY_MPS2 + (omega * omega) * r_true)
        gx.append(0.0)
        gy.append(omega)
        gz.append(0.0)

    # Compare uncompensated vs rigid-body lever-arm compensated upper-arm 6-axis IMU (beta=0.01 sports AHRS)
    wx_u, wy_u, _, _ = madgwick_world_linear_accel(ax, ay, az, gx, gy, gz, fs, beta=0.01)
    horiz_u = [math.hypot(x, y) for x, y in zip(zero_phase_lowpass(wx_u, fs, 1.15), zero_phase_lowpass(wy_u, fs, 1.15))]
    ev_u = evaluate_against_torso(horiz_u[150:-100], true_surge[150:-100], fs)

    cx, cy, cz = lever_arm_compensate(ax, ay, az, gx, gy, gz, fs, lever_arm_m=(0.0, 0.0, -r_true))
    wx, wy, _, _ = madgwick_world_linear_accel(cx, cy, cz, gx, gy, gz, fs, beta=0.01)
    horiz = [math.hypot(x, y) for x, y in zip(zero_phase_lowpass(wx, fs, 1.15), zero_phase_lowpass(wy, fs, 1.15))]
    ev = evaluate_against_torso(horiz[150:-100], true_surge[150:-100], fs)
    assert ev["lowFreqR"] > 0.96
    assert ev["rmseMps2"] < 0.30
    assert ev["rmseMps2"] < ev_u["rmseMps2"] * 0.35
    assert max(horiz[150:-100]) == pytest.approx(3.5, abs=0.45)
