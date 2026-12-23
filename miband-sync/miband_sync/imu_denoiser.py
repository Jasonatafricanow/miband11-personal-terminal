"""Arm-swing IMU denoising, world-frame orientation fusion, and dual-arm antiphase engine.

Pure-Python zero-dependency signal processing designed for 25 Hz (Garmin FR935 Connect IQ
SensorLogger), 50 Hz (smartwatches / MHEALTH / RealWorld HAR), and 100 Hz (custom football pod):

1. Zero-phase biquad Butterworth filters (low-pass, band-pass, narrow-band notch) via
   forward-backward filtering with reflected boundary padding.
2. Automatic stride / arm-swing fundamental frequency estimator (`0.9..2.2 Hz` stride band
   corresponding to `108..264 spm` running/sprinting cadence) + adaptive harmonic notch bank
   suppressing `f_stride`, `2 * f_stride` (step / centripetal), and `3 * f_stride`.
3. Madgwick 6-axis AHRS quaternion filter transforming body-frame `(ax, ay, az)` into a
   gravity-aligned world frame to separate true horizontal translation from vertical impact.
4. Dual-arm 180-degree antiphase fusion:
   - Automatic sub-sample cross-correlation time alignment (e.g. synchronized clap/stomp anchor)
   - Vector-frame vs scalar-magnitude comparison demonstrating why tangential arm swing cancels
     in antiphase while centripetal rectification bias (`omega^2 * r`) does not cancel in scalar norm.
5. Football / running load metrics:
   - Catapult-style `PlayerLoad` (sample-rate normalized jerk integral)
   - Burst / acceleration / impact event detection & torso ground-truth evaluation metrics.
"""

from __future__ import annotations

import math
import statistics
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Any

GRAVITY_MPS2 = 9.80665
TWO_PI = 2.0 * math.pi


# ---------------------------------------------------------------------------
# Zero-phase biquad digital filters (Audio EQ Cookbook / RBJ bilinear forms)
# ---------------------------------------------------------------------------

def _biquad_lowpass(fs: float, fc: float, q: float = 0.7071067811865476) -> tuple[float, float, float, float, float]:
    fc_c = max(0.05, min(0.45 * fs, float(fc)))
    w0 = TWO_PI * fc_c / fs
    cw = math.cos(w0)
    alpha = math.sin(w0) / (2.0 * q)
    b0 = (1.0 - cw) * 0.5
    b1 = 1.0 - cw
    b2 = (1.0 - cw) * 0.5
    a0 = 1.0 + alpha
    a1 = -2.0 * cw
    a2 = 1.0 - alpha
    return (b0 / a0, b1 / a0, b2 / a0, a1 / a0, a2 / a0)


def _biquad_highpass(fs: float, fc: float, q: float = 0.7071067811865476) -> tuple[float, float, float, float, float]:
    fc_c = max(0.02, min(0.45 * fs, float(fc)))
    w0 = TWO_PI * fc_c / fs
    cw = math.cos(w0)
    alpha = math.sin(w0) / (2.0 * q)
    b0 = (1.0 + cw) * 0.5
    b1 = -(1.0 + cw)
    b2 = (1.0 + cw) * 0.5
    a0 = 1.0 + alpha
    a1 = -2.0 * cw
    a2 = 1.0 - alpha
    return (b0 / a0, b1 / a0, b2 / a0, a1 / a0, a2 / a0)


def _biquad_notch(fs: float, f0: float, q: float = 4.0) -> tuple[float, float, float, float, float]:
    f0_c = max(0.1, min(0.48 * fs, float(f0)))
    w0 = TWO_PI * f0_c / fs
    cw = math.cos(w0)
    alpha = math.sin(w0) / (2.0 * max(0.5, float(q)))
    b0 = 1.0
    b1 = -2.0 * cw
    b2 = 1.0
    a0 = 1.0 + alpha
    a1 = -2.0 * cw
    a2 = 1.0 - alpha
    return (b0 / a0, b1 / a0, b2 / a0, a1 / a0, a2 / a0)


def _apply_biquad_once(x: Sequence[float], coeffs: tuple[float, float, float, float, float]) -> list[float]:
    b0, b1, b2, a1, a2 = coeffs
    n = len(x)
    if n == 0:
        return []
    # Steady-state DC initialization avoids startup ringing on non-zero signals
    x0 = float(x[0])
    denom = 1.0 + a1 + a2
    dc_gain = (b0 + b1 + b2) / denom if abs(denom) > 1e-9 else 0.0
    z1 = x0 * (b1 - a1 * dc_gain + b2 - a2 * dc_gain)
    z2 = x0 * (b2 - a2 * dc_gain)
    out = [0.0] * n
    for i in range(n):
        xi = float(x[i])
        yi = b0 * xi + z1
        z1 = b1 * xi - a1 * yi + z2
        z2 = b2 * xi - a2 * yi
        out[i] = yi
    return out


def filtfilt_biquad(
    x: Sequence[float],
    coeffs: tuple[float, float, float, float, float],
    *,
    pad_len: int = 48,
) -> list[float]:
    """Zero-phase forward-backward biquad filter with odd-symmetric boundary reflection."""
    n = len(x)
    if n < 6:
        return [float(v) for v in x]
    pad = min(n - 1, max(12, int(pad_len)))
    x0 = float(x[0])
    xn = float(x[-1])
    prefix = [2.0 * x0 - float(x[pad - i]) for i in range(pad)]
    suffix = [2.0 * xn - float(x[n - 2 - i]) for i in range(pad)]
    padded = prefix + [float(v) for v in x] + suffix
    fwd = _apply_biquad_once(padded, coeffs)
    fwd.reverse()
    bwd = _apply_biquad_once(fwd, coeffs)
    bwd.reverse()
    return bwd[pad : pad + n]


def zero_phase_lowpass(x: Sequence[float], fs: float, fc: float) -> list[float]:
    pad = int(min(len(x) - 1, max(24, round(fs / max(0.05, float(fc))))))
    return filtfilt_biquad(x, _biquad_lowpass(fs, fc), pad_len=pad)


def zero_phase_highpass(x: Sequence[float], fs: float, fc: float) -> list[float]:
    pad = int(min(len(x) - 1, max(24, round(fs / max(0.05, float(fc))))))
    return filtfilt_biquad(x, _biquad_highpass(fs, fc), pad_len=pad)


def zero_phase_notch(x: Sequence[float], fs: float, f0: float, q: float = 3.5) -> list[float]:
    if f0 <= 0.1 or f0 >= 0.47 * fs:
        return [float(v) for v in x]
    pad = int(min(len(x) - 1, max(32, round(fs * 1.5))))
    return filtfilt_biquad(x, _biquad_notch(fs, f0, q=q), pad_len=pad)


# ---------------------------------------------------------------------------
# Fundamental arm-swing / stride frequency estimator (Goertzel / DFT scan)
# ---------------------------------------------------------------------------

def estimate_arm_swing_freq(
    signal: Sequence[float],
    fs: float,
    *,
    f_min: float = 0.85,
    f_max: float = 2.30,
    df: float = 0.025,
) -> tuple[float, float]:
    """Estimate single-arm stride fundamental `f_stride` (Hz) and harmonic energy concentration ratio.

    During running/sprinting (`cadence = 140..220 spm`), one arm completes a full forward-back
    cycle every two footstrikes (`f_stride = cadence / 120 ≈ 1.15..1.85 Hz`), while the
    centripetal term (`omega^2 * r`) and bilateral footstrikes peak at `2 * f_stride`.
    We score candidate fundamentals `f0` by combined power at `f0` + `2*f0` (Hann-windowed Goertzel)
    and return `(f_stride_hz, harmonic_ratio)`.
    """
    n = len(signal)
    if n < max(32, int(fs * 2.0)):
        return (1.40, 0.0)

    # Cap spectral window to <= 4096 samples around middle of active segment for O(1) latency
    if n > 4096:
        mid = n // 2
        sig = [float(v) for v in signal[mid - 2048 : mid + 2048]]
        n = len(sig)
    else:
        sig = [float(v) for v in signal]

    mean_v = sum(sig) / n
    win = [0.5 * (1.0 - math.cos(TWO_PI * i / (n - 1))) for i in range(n)]
    xw = [(sig[i] - mean_v) * win[i] for i in range(n)]
    total_energy = sum(v * v for v in xw)
    if total_energy <= 1e-12:
        return (1.40, 0.0)

    def _goertzel_power(freq: float) -> float:
        if freq <= 0.0 or freq >= 0.49 * fs:
            return 0.0
        w = TWO_PI * freq / fs
        coeff = 2.0 * math.cos(w)
        s0 = 0.0
        s1 = 0.0
        s2 = 0.0
        for v in xw:
            s0 = v + coeff * s1 - s2
            s2 = s1
            s1 = s0
        p = s1 * s1 + s2 * s2 - coeff * s1 * s2
        return max(0.0, p) * (2.0 / n)

    best_f = 1.40
    best_score = -1.0
    best_harm_e = 0.0
    f = f_min
    while f <= f_max + 1e-9:
        p1 = _goertzel_power(f)
        p2 = _goertzel_power(2.0 * f)
        p3 = _goertzel_power(3.0 * f)
        # Prefer genuine fundamental over sub-harmonic (require non-trivial energy at f or 2f)
        score = p1 + 0.85 * p2 + 0.30 * p3
        if score > best_score:
            best_score = score
            best_f = f
            best_harm_e = p1 + p2 + p3
        f += df

    # Guard against picking half-stride subharmonic: if 2*best_f is still in valid stride range
    # and carries >3x the energy of best_f, promote to 2*best_f
    if 2.0 * best_f <= f_max:
        p_cur = _goertzel_power(best_f)
        p_dbl = _goertzel_power(2.0 * best_f)
        p_quad = _goertzel_power(4.0 * best_f)
        if p_dbl > 3.0 * max(1e-12, p_cur) and p_quad > 0.25 * p_dbl:
            best_f = 2.0 * best_f
            best_harm_e = p_dbl + p_quad

    # Approximate fraction of broadband variance sitting in the 3 arm-swing harmonic bands
    ratio = min(1.0, best_harm_e / max(1e-12, total_energy * 0.5))
    return (round(best_f, 3), round(ratio, 3))


# ---------------------------------------------------------------------------
# 6-Axis Madgwick AHRS orientation filter -> World-frame linear acceleration
# ---------------------------------------------------------------------------

def madgwick_world_linear_accel(
    ax: Sequence[float],
    ay: Sequence[float],
    az: Sequence[float],
    gx: Sequence[float],
    gy: Sequence[float],
    gz: Sequence[float],
    fs: float,
    *,
    beta: float = 0.02,
) -> tuple[list[float], list[float], list[float], list[float]]:
    """Fuse 6-axis IMU `(accel m/s^2, gyro rad/s)` into gravity-compensated world-frame `(ax_w, ay_w, az_w, horiz_mag)`.

    World Z points up (anti-gravity). Subtracting `(0, 0, g)` yields true horizontal
    linear acceleration `(ax_w, ay_w)` and vertical dynamic acceleration `az_w`.
    """
    n = min(len(ax), len(ay), len(az), len(gx), len(gy), len(gz))
    if n == 0:
        return ([], [], [], [])
    dt = 1.0 / float(fs)

    # Initialize quaternion aligning initial mean accelerometer vector with world +Z
    init_n = min(n, max(1, int(fs * 0.5)))
    mx = sum(ax[:init_n]) / init_n
    my = sum(ay[:init_n]) / init_n
    mz = sum(az[:init_n]) / init_n
    mn = math.sqrt(mx * mx + my * my + mz * mz)
    if mn > 1e-6:
        ux, uy, uz = mx / mn, my / mn, mz / mn
        # Rotation from u to (0, 0, 1)
        if uz < -0.9999:
            q0, q1, q2, q3 = 0.0, 1.0, 0.0, 0.0
        else:
            cx, cy, cz = uy, -ux, 0.0
            s = math.sqrt((1.0 + uz) * 2.0)
            q0 = 0.5 * s
            q1 = cx / s
            q2 = cy / s
            q3 = cz / s
    else:
        q0, q1, q2, q3 = 1.0, 0.0, 0.0, 0.0

    ax_w = [0.0] * n
    ay_w = [0.0] * n
    az_w = [0.0] * n
    horiz = [0.0] * n

    for i in range(n):
        axi, ayi, azi = float(ax[i]), float(ay[i]), float(az[i])
        gxi, gyi, gzi = float(gx[i]), float(gy[i]), float(gz[i])

        # Rate of change of quaternion from gyroscope
        qdot0 = 0.5 * (-q1 * gxi - q2 * gyi - q3 * gzi)
        qdot1 = 0.5 * (q0 * gxi + q2 * gzi - q3 * gyi)
        qdot2 = 0.5 * (q0 * gyi - q1 * gzi + q3 * gxi)
        qdot3 = 0.5 * (q0 * gzi + q1 * gyi - q2 * gxi)

        # Gradient descent accelerometer correction (strongly down-weighted during sprint/swing spikes
        # so horizontal sprint acceleration and centripetal swing do not tilt the gravity estimate)
        anorm = math.sqrt(axi * axi + ayi * ayi + azi * azi)
        if anorm > 1e-6:
            g_dev = abs(anorm / GRAVITY_MPS2 - 1.0)
            eff_beta = beta / (1.0 + 25.0 * g_dev * g_dev)
            na_x, na_y, na_z = axi / anorm, ayi / anorm, azi / anorm

            f1 = 2.0 * (q1 * q3 - q0 * q2) - na_x
            f2 = 2.0 * (q0 * q1 + q2 * q3) - na_y
            f3 = 2.0 * (0.5 - q1 * q1 - q2 * q2) - na_z
            s0 = -2.0 * q2 * f1 + 2.0 * q1 * f2
            s1 = 2.0 * q3 * f1 + 2.0 * q0 * f2 - 4.0 * q1 * f3
            s2 = -2.0 * q0 * f1 + 2.0 * q3 * f2 - 4.0 * q2 * f3
            s3 = 2.0 * q1 * f1 + 2.0 * q2 * f2
            snorm = math.sqrt(s0 * s0 + s1 * s1 + s2 * s2 + s3 * s3)
            if snorm > 1e-9:
                inv_s = eff_beta / snorm
                qdot0 -= s0 * inv_s
                qdot1 -= s1 * inv_s
                qdot2 -= s2 * inv_s
                qdot3 -= s3 * inv_s

        q0 += qdot0 * dt
        q1 += qdot1 * dt
        q2 += qdot2 * dt
        q3 += qdot3 * dt
        qnorm = math.sqrt(q0 * q0 + q1 * q1 + q2 * q2 + q3 * q3)
        if qnorm > 1e-9:
            inv_q = 1.0 / qnorm
            q0 *= inv_q
            q1 *= inv_q
            q2 *= inv_q
            q3 *= inv_q

        # Rotate body accel to world frame: v_w = q * v_b * q_conj
        r00 = 1.0 - 2.0 * (q2 * q2 + q3 * q3)
        r01 = 2.0 * (q1 * q2 - q0 * q3)
        r02 = 2.0 * (q1 * q3 + q0 * q2)
        r10 = 2.0 * (q1 * q2 + q0 * q3)
        r11 = 1.0 - 2.0 * (q1 * q1 + q3 * q3)
        r12 = 2.0 * (q2 * q3 - q0 * q1)
        r20 = 2.0 * (q1 * q3 - q0 * q2)
        r21 = 2.0 * (q2 * q3 + q0 * q1)
        r22 = 1.0 - 2.0 * (q1 * q1 + q2 * q2)

        wx = r00 * axi + r01 * ayi + r02 * azi
        wy = r10 * axi + r11 * ayi + r12 * azi
        wz = r20 * axi + r21 * ayi + r22 * azi - GRAVITY_MPS2

        ax_w[i] = wx
        ay_w[i] = wy
        az_w[i] = wz
        horiz[i] = math.hypot(wx, wy)

    return (ax_w, ay_w, az_w, horiz)


# ---------------------------------------------------------------------------
# Rigid-body Lever-Arm Compensation (Upper-Arm Humerus 6-Axis IMU -> Shoulder)
# ---------------------------------------------------------------------------

def lever_arm_compensate(
    ax: Sequence[float],
    ay: Sequence[float],
    az: Sequence[float],
    gx: Sequence[float],
    gy: Sequence[float],
    gz: Sequence[float],
    fs: float,
    *,
    lever_arm_m: tuple[float, float, float] = (0.0, 0.0, -0.13),
    gyro_deriv_lpf_hz: float = 6.0,
) -> tuple[list[float], list[float], list[float]]:
    """Subtract rigid-body centripetal `w x (w x r)` and tangential `alpha x r` from a 6-axis IMU.

    Because the upper arm (humerus) is a single rigid link rotating about the shoulder joint
    (unlike the wrist, which is a 2-link shoulder+elbow double pendulum), compensating the
    measured body-frame accelerometer by the lever arm `r` from the shoulder joint to the sensor
    eliminates >95% of centripetal DC bias before Madgwick world-frame gravity removal.
    Default `lever_arm_m = (0, 0, -0.13)` assumes sensor +Z points up toward the shoulder.
    """
    n = min(len(ax), len(ay), len(az), len(gx), len(gy), len(gz))
    if n < 3:
        return ([float(v) for v in ax[:n]], [float(v) for v in ay[:n]], [float(v) for v in az[:n]])
    rx, ry, rz = float(lever_arm_m[0]), float(lever_arm_m[1]), float(lever_arm_m[2])

    gx_s = zero_phase_lowpass(gx[:n], fs, min(gyro_deriv_lpf_hz, 0.4 * fs))
    gy_s = zero_phase_lowpass(gy[:n], fs, min(gyro_deriv_lpf_hz, 0.4 * fs))
    gz_s = zero_phase_lowpass(gz[:n], fs, min(gyro_deriv_lpf_hz, 0.4 * fs))

    # Central-difference angular acceleration alpha = d(omega)/dt
    alx = [0.0] * n
    aly = [0.0] * n
    alz = [0.0] * n
    half_fs = 0.5 * float(fs)
    for i in range(1, n - 1):
        alx[i] = (gx_s[i + 1] - gx_s[i - 1]) * half_fs
        aly[i] = (gy_s[i + 1] - gy_s[i - 1]) * half_fs
        alz[i] = (gz_s[i + 1] - gz_s[i - 1]) * half_fs
    alx[0], aly[0], alz[0] = (gx_s[1] - gx_s[0]) * fs, (gy_s[1] - gy_s[0]) * fs, (gz_s[1] - gz_s[0]) * fs
    alx[-1], aly[-1], alz[-1] = (gx_s[-1] - gx_s[-2]) * fs, (gy_s[-1] - gy_s[-2]) * fs, (gz_s[-1] - gz_s[-2]) * fs

    out_x = [0.0] * n
    out_y = [0.0] * n
    out_z = [0.0] * n
    for i in range(n):
        wx, wy, wz = float(gx[i]), float(gy[i]), float(gz[i])
        # w x r
        wxr_x = wy * rz - wz * ry
        wxr_y = wz * rx - wx * rz
        wxr_z = wx * ry - wy * rx
        # w x (w x r)  [centripetal acceleration in body frame]
        cen_x = wy * wxr_z - wz * wxr_y
        cen_y = wz * wxr_x - wx * wxr_z
        cen_z = wx * wxr_y - wy * wxr_x
        # alpha x r    [tangential acceleration in body frame]
        tan_x = aly[i] * rz - alz[i] * ry
        tan_y = alz[i] * rx - alx[i] * rz
        tan_z = alx[i] * ry - aly[i] * rx

        out_x[i] = float(ax[i]) - (cen_x + tan_x)
        out_y[i] = float(ay[i]) - (cen_y + tan_y)
        out_z[i] = float(az[i]) - (cen_z + tan_z)
    return (out_x, out_y, out_z)


# ---------------------------------------------------------------------------
# Core football / running load & denoising methods
# ---------------------------------------------------------------------------

def compute_player_load(
    ax: Sequence[float],
    ay: Sequence[float],
    az: Sequence[float],
    fs: float,
    *,
    in_mps2: bool = True,
) -> float:
    """Compute Catapult-style PlayerLoad = sum(sqrt(dax^2 + day^2 + daz^2)) / 100 (in g, 100 Hz scaled).

    Normalizes sample-rate scaling by `sqrt(100 / fs)` so 25 Hz / 50 Hz / 100 Hz recordings
    yield comparable load magnitudes on the same physical movement.
    """
    n = min(len(ax), len(ay), len(az))
    if n < 2:
        return 0.0
    scale = (1.0 / GRAVITY_MPS2) if in_mps2 else 1.0
    rate_norm = math.sqrt(100.0 / max(1.0, float(fs)))
    acc = 0.0
    for i in range(1, n):
        dx = (float(ax[i]) - float(ax[i - 1])) * scale
        dy = (float(ay[i]) - float(ay[i - 1])) * scale
        dz = (float(az[i]) - float(az[i - 1])) * scale
        acc += math.sqrt(dx * dx + dy * dy + dz * dz)
    return round((acc * rate_norm) / 100.0, 2)


def compute_dynamic_magnitude(ax: Sequence[float], ay: Sequence[float], az: Sequence[float]) -> list[float]:
    """Gravity-removed dynamic acceleration magnitude `||a(t)|| - g` (m/s^2)."""
    n = min(len(ax), len(ay), len(az))
    return [
        math.sqrt(float(ax[i]) ** 2 + float(ay[i]) ** 2 + float(az[i]) ** 2) - GRAVITY_MPS2
        for i in range(n)
    ]


def compute_linear_accel_3axis_lpf(
    ax: Sequence[float],
    ay: Sequence[float],
    az: Sequence[float],
    fs: float,
    *,
    gravity_fc: float = 0.35,
) -> tuple[list[float], list[float], list[float], list[float]]:
    """3-axis accelerometer-only gravity separation via ultra-low-pass gravity tracking."""
    gx = zero_phase_lowpass(ax, fs, gravity_fc)
    gy = zero_phase_lowpass(ay, fs, gravity_fc)
    gz = zero_phase_lowpass(az, fs, gravity_fc)
    lx = [float(ax[i]) - gx[i] for i in range(len(gx))]
    ly = [float(ay[i]) - gy[i] for i in range(len(gy))]
    lz = [float(az[i]) - gz[i] for i in range(len(gz))]
    mag = [math.sqrt(lx[i] ** 2 + ly[i] ** 2 + lz[i] ** 2) for i in range(len(lx))]
    return (lx, ly, lz, mag)


@dataclass
class ArmSwingCleanResult:
    fs: float
    stride_hz: float
    cadence_spm: float
    harmonic_ratio: float
    raw_dyn_mag: list[float]
    lpf_dyn_mag: list[float]
    notch_dyn_mag: list[float]
    notch_lpf_dyn_mag: list[float]
    notch_lpf_vec_lin: list[float]
    world_horiz_lpf: list[float] | None
    world_vert_clean: list[float] | None
    world_total_clean: list[float] | None
    player_load_raw: float
    player_load_cleaned: float

    def summary(self) -> dict[str, Any]:
        return {
            "fsHz": self.fs,
            "strideHz": self.stride_hz,
            "cadenceSpm": self.cadence_spm,
            "armSwingHarmonicRatio": self.harmonic_ratio,
            "playerLoadRaw": self.player_load_raw,
            "playerLoadCleaned": self.player_load_cleaned,
            "hasGyroWorldFrame": self.world_total_clean is not None,
        }


def clean_arm_swing_imu(
    ax: Sequence[float],
    ay: Sequence[float],
    az: Sequence[float],
    fs: float,
    *,
    gx: Sequence[float] | None = None,
    gy: Sequence[float] | None = None,
    gz: Sequence[float] | None = None,
    lpf_fc: float = 1.15,
    notch_q: float = 3.0,
) -> ArmSwingCleanResult:
    """Run all single-sensor arm-swing denoising pipelines on 3-axis or 6-axis IMU data.

    Returns aligned time series for:
    - `raw_dyn_mag`: raw `||a|| - g` (baseline)
    - `lpf_dyn_mag`: post-norm zero-phase low-pass dynamic envelope (`fc=1.15 Hz`)
    - `notch_dyn_mag`: pre-norm per-axis adaptive harmonic notch (`f0, 2*f0, 3*f0`) -> `||a_n|| - g`
    - `notch_lpf_dyn_mag`: pre-norm per-axis harmonic notch + per-axis LPF -> `||a_nl|| - g`
    - `world_*` (when 6-axis gyro provided): Madgwick world-frame gravity removal + harmonic notch
    """
    n = min(len(ax), len(ay), len(az))
    ax_l = [float(v) for v in ax[:n]]
    ay_l = [float(v) for v in ay[:n]]
    az_l = [float(v) for v in az[:n]]

    raw_dyn = compute_dynamic_magnitude(ax_l, ay_l, az_l)
    stride_hz, harm_ratio = estimate_arm_swing_freq(raw_dyn, fs)
    cadence_spm = round(stride_hz * 120.0, 1)

    # Method 1: Post-norm zero-phase low-pass filter on dynamic magnitude
    lpf_dyn = zero_phase_lowpass(raw_dyn, fs, lpf_fc)

    # Method 2: Pre-norm adaptive harmonic notch bank on each raw axis (f0, 2*f0, 3*f0)
    def _apply_harmonic_notches(vec: list[float]) -> list[float]:
        out = vec
        for mult, q in ((1.0, notch_q), (2.0, notch_q), (3.0, notch_q + 1.0)):
            f_notch = stride_hz * mult
            if 0.4 <= f_notch <= 0.45 * fs:
                out = zero_phase_notch(out, fs, f_notch, q=q)
        return out

    ax_n = _apply_harmonic_notches(ax_l)
    ay_n = _apply_harmonic_notches(ay_l)
    az_n = _apply_harmonic_notches(az_l)
    notch_dyn = compute_dynamic_magnitude(ax_n, ay_n, az_n)

    # Method 2B: Pre-norm harmonic notch + per-axis low-pass (suppresses broadband swing before norm rectification)
    ax_nl = zero_phase_lowpass(ax_n, fs, lpf_fc)
    ay_nl = zero_phase_lowpass(ay_n, fs, lpf_fc)
    az_nl = zero_phase_lowpass(az_n, fs, lpf_fc)
    notch_lpf_dyn = compute_dynamic_magnitude(ax_nl, ay_nl, az_nl)

    # Method 2C: Pythagorean horizontal linear acceleration sqrt(max(0, ||a_nl||^2 - g^2))
    # Avoids orthogonal a_h^2/(2g) compression without slow-gravity undershoot sidelobes!
    g2 = GRAVITY_MPS2 * GRAVITY_MPS2
    notch_lpf_vec_lin = [
        math.sqrt(max(0.0, (ax_nl[i] * ax_nl[i] + ay_nl[i] * ay_nl[i] + az_nl[i] * az_nl[i]) - g2))
        for i in range(n)
    ]

    pl_raw = compute_player_load(ax_l, ay_l, az_l, fs, in_mps2=True)
    pl_clean = compute_player_load(ax_n, ay_n, az_n, fs, in_mps2=True)

    # Method 3: 6-axis Madgwick world-frame separation + harmonic notch + low-freq translational projection
    world_horiz_lpf: list[float] | None = None
    world_vert_clean: list[float] | None = None
    world_total_clean: list[float] | None = None
    if gx is not None and gy is not None and gz is not None and min(len(gx), len(gy), len(gz)) >= n:
        wx, wy, wz, _ = madgwick_world_linear_accel(ax_l, ay_l, az_l, gx[:n], gy[:n], gz[:n], fs)
        wx_n = _apply_harmonic_notches(wx)
        wy_n = _apply_harmonic_notches(wy)
        wz_n = _apply_harmonic_notches(wz)
        wx_lpf = zero_phase_lowpass(wx_n, fs, lpf_fc)
        wy_lpf = zero_phase_lowpass(wy_n, fs, lpf_fc)
        world_horiz_lpf = [math.hypot(wx_lpf[i], wy_lpf[i]) for i in range(n)]
        world_vert_clean = wz_n
        world_total_clean = [math.sqrt(wx_n[i] ** 2 + wy_n[i] ** 2 + wz_n[i] ** 2) for i in range(n)]

    return ArmSwingCleanResult(
        fs=fs,
        stride_hz=stride_hz,
        cadence_spm=cadence_spm,
        harmonic_ratio=harm_ratio,
        raw_dyn_mag=raw_dyn,
        lpf_dyn_mag=lpf_dyn,
        notch_dyn_mag=notch_dyn,
        notch_lpf_dyn_mag=notch_lpf_dyn,
        notch_lpf_vec_lin=notch_lpf_vec_lin,
        world_horiz_lpf=world_horiz_lpf,
        world_vert_clean=world_vert_clean,
        world_total_clean=world_total_clean,
        player_load_raw=pl_raw,
        player_load_cleaned=pl_clean,
    )


# ---------------------------------------------------------------------------
# Dual-Arm 180-degree Antiphase Alignment & Fusion (Scheme 1B)
# ---------------------------------------------------------------------------

def estimate_lag_samples(
    sig_a: Sequence[float],
    sig_b: Sequence[float],
    *,
    max_lag: int = 100,
) -> tuple[int, float]:
    """Find integer lag `k` maximizing normalized cross-correlation `corr(sig_a[t], sig_b[t + k])`.

    Positive `k` means `sig_b` is delayed relative to `sig_a` (so shift `sig_b` left by `k`).
    Use a 3-clap or 3-stomp synchronization anchor at the start of a dual-arm trial for <20ms lock.
    """
    n = min(len(sig_a), len(sig_b))
    if n < 20:
        return (0, 0.0)
    lim = min(max_lag, n // 4)
    ma = sum(sig_a[:n]) / n
    mb = sum(sig_b[:n]) / n
    a0 = [float(sig_a[i]) - ma for i in range(n)]
    b0 = [float(sig_b[i]) - mb for i in range(n)]

    best_lag = 0
    best_corr = -2.0
    for lag in range(-lim, lim + 1):
        if lag >= 0:
            i0, j0, length = 0, lag, n - lag
        else:
            i0, j0, length = -lag, 0, n + lag
        if length < 10:
            continue
        dot = 0.0
        na = 0.0
        nb = 0.0
        for idx in range(length):
            va = a0[i0 + idx]
            vb = b0[j0 + idx]
            dot += va * vb
            na += va * va
            nb += vb * vb
        denom = math.sqrt(na * nb)
        corr = (dot / denom) if denom > 1e-12 else 0.0
        if corr > best_corr:
            best_corr = corr
            best_lag = lag
    return (best_lag, round(best_corr, 4))


def fuse_dual_arm_antiphase(
    left_xyz: tuple[Sequence[float], Sequence[float], Sequence[float]],
    right_xyz: tuple[Sequence[float], Sequence[float], Sequence[float]],
    fs: float,
    *,
    lag_samples: int | None = None,
    sync_window_sec: float | None = None,
    left_gyro: tuple[Sequence[float], Sequence[float], Sequence[float]] | None = None,
    right_gyro: tuple[Sequence[float], Sequence[float], Sequence[float]] | None = None,
) -> dict[str, Any]:
    """Fuse synchronized left/right arm IMU streams via antiphase symmetry cancellation.

    Physics note:
    - In world/heading-aligned vector coordinates `(ax, ay, az)`, left and right arms swing
      ~180 deg out of phase: tangential arm-swing forces are odd-symmetric and cancel directly
      in `0.5 * (a_L + a_R)`, while common-mode torso translation and footstrike impacts add
      constructively!
    - In scalar magnitude (`||a|| - g`), centripetal acceleration (`omega^2 * r >= 0`) is
      even-symmetric (peaks twice per stride on both arms) and therefore leaves residual bias.
    """
    lx, ly, lz = left_xyz
    rx, ry, rz = right_xyz
    n_l = min(len(lx), len(ly), len(lz))
    n_r = min(len(rx), len(ry), len(rz))
    if n_l < 16 or n_r < 16:
        raise ValueError("Dual-arm streams too short for alignment")

    l_mag = compute_dynamic_magnitude(lx[:n_l], ly[:n_l], lz[:n_l])
    r_mag = compute_dynamic_magnitude(rx[:n_r], ry[:n_r], rz[:n_r])

    if lag_samples is None:
        win_n = min(n_l, n_r, int(fs * sync_window_sec)) if sync_window_sec else min(n_l, n_r, int(fs * 20.0))
        lag, corr = estimate_lag_samples(l_mag[:win_n], r_mag[:win_n], max_lag=int(fs * 2.5))
    else:
        lag, corr = int(lag_samples), 1.0

    # Align left and right slices according to lag
    if lag >= 0:
        l_start, r_start = 0, lag
    else:
        l_start, r_start = -lag, 0
    n = min(n_l - l_start, n_r - r_start)
    if n < 16:
        raise ValueError("Insufficient overlapping samples after lag alignment")

    lx_a = [float(lx[l_start + i]) for i in range(n)]
    ly_a = [float(ly[l_start + i]) for i in range(n)]
    lz_a = [float(lz[l_start + i]) for i in range(n)]
    rx_a = [float(rx[r_start + i]) for i in range(n)]
    ry_a = [float(ry[r_start + i]) for i in range(n)]
    rz_a = [float(rz[r_start + i]) for i in range(n)]

    # Scalar average (no orientation alignment)
    scalar_avg = [0.5 * (l_mag[l_start + i] + r_mag[r_start + i]) for i in range(n)]

    # Vector average: use world-frame vectors when 6-axis gyro is available, else mirror-aligned body frame
    if left_gyro is not None and right_gyro is not None:
        lgx, lgy, lgz = left_gyro
        rgx, rgy, rgz = right_gyro
        lwx, lwy, lwz, _ = madgwick_world_linear_accel(
            lx_a, ly_a, lz_a,
            [float(lgx[l_start + i]) for i in range(n)],
            [float(lgy[l_start + i]) for i in range(n)],
            [float(lgz[l_start + i]) for i in range(n)],
            fs,
        )
        rwx, rwy, rwz, _ = madgwick_world_linear_accel(
            rx_a, ry_a, rz_a,
            [float(rgx[r_start + i]) for i in range(n)],
            [float(rgy[r_start + i]) for i in range(n)],
            [float(rgz[r_start + i]) for i in range(n)],
            fs,
        )
        # Note: without magnetometer heading lock, world X/Y yaw differs by an unknown constant angle phi.
        # Estimate optimal yaw rotation phi maximizing common-mode alignment (or minimizing antiphase residual).
        # Specifically, vertical Z is already gravity-aligned; horizontal plane aligns via 2D Procrustes.
        c_sum = sum(lwx[i] * rwx[i] + lwy[i] * rwy[i] for i in range(n))
        s_sum = sum(lwx[i] * rwy[i] - lwy[i] * rwx[i] for i in range(n))
        # Flip sign? In antiphase swing, horizontal arm swing is opposite (-1) whereas torso accel is +1.
        # On pure steady running, aligning by low-frequency (<1.0 Hz) horizontal translation aligns torso heading!
        lwx_lp = zero_phase_lowpass(lwx, fs, 0.9)
        lwy_lp = zero_phase_lowpass(lwy, fs, 0.9)
        rwx_lp = zero_phase_lowpass(rwx, fs, 0.9)
        rwy_lp = zero_phase_lowpass(rwy, fs, 0.9)
        c_lp = sum(lwx_lp[i] * rwx_lp[i] + lwy_lp[i] * rwy_lp[i] for i in range(n))
        s_lp = sum(lwx_lp[i] * rwy_lp[i] - lwy_lp[i] * rwx_lp[i] for i in range(n))
        if math.hypot(c_lp, s_lp) > 1e-3:
            phi = math.atan2(s_lp, c_lp)
        else:
            phi = math.atan2(s_sum, c_sum) + math.pi
        cp, sp = math.cos(phi), math.sin(phi)
        fx = [0.5 * (lwx[i] + (cp * rwx[i] + sp * rwy[i])) for i in range(n)]
        fy = [0.5 * (lwy[i] + (-sp * rwx[i] + cp * rwy[i])) for i in range(n)]
        fz = [0.5 * (lwz[i] + rwz[i]) for i in range(n)]
        vec_mode = "world_6axis_procrustes"
    else:
        # 3-axis accelerometer-only vector fusion: assume symmetric wrist/arm strap orientation
        # (left & right watches worn symmetrically: anterior-posterior & vertical axes aligned, lateral mirrored)
        fx = [0.5 * (lx_a[i] + rx_a[i]) for i in range(n)]
        fy = [0.5 * (ly_a[i] + ry_a[i]) for i in range(n)]
        fz = [0.5 * (lz_a[i] + rz_a[i]) for i in range(n)]
        vec_mode = "body_3axis_mean"

    if vec_mode == "world_6axis_procrustes":
        vec_mag = [math.sqrt(fx[i] ** 2 + fy[i] ** 2 + fz[i] ** 2) for i in range(n)]
        vec_horiz = [math.hypot(fx[i], fy[i]) for i in range(n)]
    else:
        vec_mag = compute_dynamic_magnitude(fx, fy, fz)
        vec_horiz = zero_phase_lowpass(vec_mag, fs, 1.15)

    stride_hz, harm_before = estimate_arm_swing_freq(l_mag[l_start : l_start + n], fs)
    _, harm_after_scalar = estimate_arm_swing_freq(scalar_avg, fs)
    _, harm_after_vec = estimate_arm_swing_freq(vec_mag, fs)

    return {
        "lagSamples": lag,
        "lagMs": round(lag * 1000.0 / fs, 1),
        "syncCorr": corr,
        "overlapSamples": n,
        "vecMode": vec_mode,
        "strideHz": stride_hz,
        "armHarmonicRatioSingle": harm_before,
        "armHarmonicRatioScalarAvg": harm_after_scalar,
        "armHarmonicRatioVecAvg": harm_after_vec,
        "scalarAvg": scalar_avg,
        "vecMag": vec_mag,
        "vecHoriz": vec_horiz,
        "fusedXyz": (fx, fy, fz),
    }


# ---------------------------------------------------------------------------
# Quantitative ground-truth comparison helpers (Wrist/Upper-arm vs Torso)
# ---------------------------------------------------------------------------

def pearson_r(x: Sequence[float], y: Sequence[float]) -> float:
    n = min(len(x), len(y))
    if n < 3:
        return 0.0
    mx = sum(x[:n]) / n
    my = sum(y[:n]) / n
    num = 0.0
    dx2 = 0.0
    dy2 = 0.0
    for i in range(n):
        a = float(x[i]) - mx
        b = float(y[i]) - my
        num += a * b
        dx2 += a * a
        dy2 += b * b
    denom = math.sqrt(dx2 * dy2)
    return (num / denom) if denom > 1e-12 else 0.0


def rmse(x: Sequence[float], y: Sequence[float]) -> float:
    n = min(len(x), len(y))
    if n == 0:
        return 0.0
    return math.sqrt(sum((float(x[i]) - float(y[i])) ** 2 for i in range(n)) / n)


def window_rms_envelope(sig: Sequence[float], fs: float, window_sec: float = 1.0) -> list[float]:
    """Compute non-overlapping window RMS energy envelope (for 1s dynamic intensity tracking)."""
    w = max(1, int(round(fs * window_sec)))
    out: list[float] = []
    for i in range(0, len(sig) - w + 1, w):
        seg = sig[i : i + w]
        out.append(math.sqrt(sum(float(v) * float(v) for v in seg) / w))
    return out


def evaluate_against_torso(
    pred: Sequence[float],
    torso_ref: Sequence[float],
    fs: float,
    *,
    env_window_sec: float = 1.0,
) -> dict[str, float]:
    """Compare a cleaned arm/wrist acceleration series against simultaneous torso/waist ground truth."""
    n = min(len(pred), len(torso_ref))
    if n < 10:
        return {
            "sampleR": 0.0,
            "lowFreqR": 0.0,
            "env1sR": 0.0,
            "rmseMps2": 0.0,
            "biasMps2": 0.0,
            "stdRatio": 0.0,
        }
    p = [float(v) for v in pred[:n]]
    t = [float(v) for v in torso_ref[:n]]
    p_lp = zero_phase_lowpass(p, fs, 1.0)
    t_lp = zero_phase_lowpass(t, fs, 1.0)
    p_env = window_rms_envelope(p, fs, window_sec=env_window_sec)
    t_env = window_rms_envelope(t, fs, window_sec=env_window_sec)
    bias = (sum(p) - sum(t)) / n
    sd_p = statistics.pstdev(p) if n > 1 else 0.0
    sd_t = statistics.pstdev(t) if n > 1 else 1.0
    return {
        "sampleR": round(pearson_r(p, t), 4),
        "lowFreqR": round(pearson_r(p_lp, t_lp), 4),
        "env1sR": round(pearson_r(p_env, t_env), 4),
        "rmseMps2": round(rmse(p, t), 3),
        "biasMps2": round(bias, 3),
        "stdRatio": round(sd_p / max(1e-6, sd_t), 3),
    }
