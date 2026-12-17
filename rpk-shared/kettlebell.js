/**
 * Calibrated 3-axis 20Hz biomechanical kettlebell rep counter for Mi Band 11 Vela QuickApp.
 *
 * Root cause fixed from v0.2.10 real-world testing (50 real 5kg swings -> 81 counted):
 * 1. Previous `Math.abs(mag - g0)` folded BOTH the bottom hip-hinge positive peak (+1.5..+2.9g)
 *    AND the top weightless float trough (-0.5..-0.9g) into two separate peaks ~0.85s apart,
 *    causing ~1.6x-1.8x double-counting per swing.
 * 2. Previous code had no low-pass filter, no peak-persistence check, and zero blanking after
 *    `vibrator.vibrate("short")`, allowing haptic buzz and wrist glances to inject false reps.
 *
 * v0.2.11 uses SIGNED low-pass filtered vertical/radial acceleration (`magEma - g0`) with
 * adaptive positive-load arming, 2-sample persistence, unload completion, haptic blanking,
 * and a 950ms minimum inter-rep refractory window.
 */

export const DEFAULT_KB_G0 = 9.30;

export function createKettlebellCounter(startMs, opts) {
  const cfg = opts || {};
  return {
    startMs: Number(startMs) || 0,
    g0: Number(cfg.g0) || DEFAULT_KB_G0,
    calSum: 0,
    calCount: 0,
    magEma: null,
    emaAlpha: Number(cfg.emaAlpha) || 0.45,
    minHighThr: Number(cfg.minHighThr) || 4.5,
    maxHighThr: Number(cfg.maxHighThr) || 9.0,
    lowThr: cfg.lowThr !== undefined ? Number(cfg.lowThr) : 0.8,
    minRepIntervalMs: Number(cfg.minRepIntervalMs) || 950,
    buzzBlankMs: Number(cfg.buzzBlankMs) || 200,
    settleMs: Number(cfg.settleMs) || 600,
    reps: 0,
    peakG: 0,
    rollingPeakSigned: 0,
    curSwingPeak: 0,
    highStreak: 0,
    inSwing: false,
    armedAtMs: 0,
    lastRepMs: 0,
    lastBuzzMs: 0
  };
}

export function markKettlebellBuzz(state, nowMs) {
  if (state) state.lastBuzzMs = Number(nowMs) || 0;
}

/**
 * Feed one 3-axis accelerometer sample `(x, y, z)` in m/s^2 at timestamp `nowMs`.
 * Returns `{ counted: boolean, reps: number, peakG: number }`.
 */
export function feedKettlebellSample(state, x, y, z, nowMs) {
  if (!state) return { counted: false, reps: 0, peakG: 0 };
  const now = Number(nowMs) || 0;
  const ax = Number(x) || 0;
  const ay = Number(y) || 0;
  const az = Number(z) || 0;
  const mag = Math.sqrt(ax * ax + ay * ay + az * az);

  // Startup settling + static gravity baseline calibration (first 600ms)
  if (now - state.startMs < state.settleMs) {
    if (mag >= 7.5 && mag <= 11.5) {
      state.calSum += mag;
      state.calCount += 1;
      state.g0 = state.calSum / state.calCount;
    }
    state.magEma = state.magEma === null ? mag : state.emaAlpha * mag + (1 - state.emaAlpha) * state.magEma;
    return { counted: false, reps: state.reps, peakG: state.peakG };
  }

  // Blank out mechanical impulse from the watch's own haptic rep buzz
  if (state.lastBuzzMs > 0 && now - state.lastBuzzMs < state.buzzBlankMs) {
    return { counted: false, reps: state.reps, peakG: state.peakG };
  }

  const gTotal = mag / state.g0;
  if (gTotal > state.peakG) state.peakG = gTotal;

  // 20Hz low-pass EMA strips jitter and brief wrist shocks while preserving 0.4-1.0Hz swing envelope
  if (state.magEma === null) {
    state.magEma = mag;
  } else {
    state.magEma = state.emaAlpha * mag + (1 - state.emaAlpha) * state.magEma;
  }

  // SIGNED dynamic load above gravity:
  //   - Bottom hip-hinge reversal / press drive: strongly POSITIVE (+5..+27 m/s^2)
  //   - Top weightless float: strongly NEGATIVE (-5..-8 m/s^2) -> NEVER arms a second rep!
  const signedDyn = state.magEma - state.g0;

  // Adaptive positive threshold once vigorous swings establish the user's envelope
  const adaptiveThr =
    state.reps >= 2 && state.rollingPeakSigned > 0
      ? Math.max(state.minHighThr, Math.min(state.maxHighThr, state.rollingPeakSigned * 0.32))
      : state.minHighThr;

  if (!state.inSwing) {
    if (signedDyn >= adaptiveThr) {
      state.highStreak += 1;
      if (signedDyn > state.curSwingPeak) state.curSwingPeak = signedDyn;
      // Require 2 consecutive samples (~100ms @ 20Hz) above threshold to reject single-sample bumps
      if (state.highStreak >= 2) {
        state.inSwing = true;
        state.armedAtMs = now;
      }
    } else {
      state.highStreak = 0;
      state.curSwingPeak = 0;
    }
    return { counted: false, reps: state.reps, peakG: state.peakG };
  }

  // Currently ARMED after positive load peak
  if (signedDyn > state.curSwingPeak) state.curSwingPeak = signedDyn;

  // Abandon stale armed state if user put bell down without unloading within 3.5s
  if (now - state.armedAtMs > 3500) {
    state.inSwing = false;
    state.highStreak = 0;
    state.curSwingPeak = 0;
    return { counted: false, reps: state.reps, peakG: state.peakG };
  }

  // Complete rep once signed load drops into top-float / lockout unloading zone
  if (signedDyn <= state.lowThr) {
    const canCount = state.lastRepMs === 0 || now - state.lastRepMs >= state.minRepIntervalMs;
    state.inSwing = false;
    state.highStreak = 0;
    const peakThisRep = state.curSwingPeak;
    state.curSwingPeak = 0;
    if (canCount) {
      state.reps += 1;
      state.lastRepMs = now;
      state.rollingPeakSigned =
        state.rollingPeakSigned === 0 ? peakThisRep : 0.75 * state.rollingPeakSigned + 0.25 * peakThisRep;
      return { counted: true, reps: state.reps, peakG: state.peakG };
    }
  }

  return { counted: false, reps: state.reps, peakG: state.peakG };
}
