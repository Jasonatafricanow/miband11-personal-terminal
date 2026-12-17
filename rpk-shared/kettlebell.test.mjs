import assert from "node:assert/strict";
import {
  createKettlebellCounter,
  feedKettlebellSample,
  markKettlebellBuzz,
} from "./kettlebell.js";

function simOldAbs(samples) {
  let g0 = 9.3;
  let inSwing = false;
  let lastRep = 0;
  let reps = 0;
  const start = samples[0].t;
  for (const s of samples) {
    if (s.t - start < 600) continue;
    const mag = Math.hypot(s.x, s.y, s.z);
    const aDyn = Math.abs(mag - g0);
    if (!inSwing) {
      if (aDyn >= 4.2) inSwing = true;
    } else if (aDyn <= 1.8 && s.t - lastRep >= 700) {
      inSwing = false;
      lastRep = s.t;
      reps++;
    }
  }
  return reps;
}

function simNew(samples, addBuzzSpike = true) {
  const st = createKettlebellCounter(samples[0].t);
  let buzzUntil = 0;
  for (const s of samples) {
    let { x, y, z } = s;
    if (addBuzzSpike && s.t < buzzUntil) {
      z += 6.0; // simulate haptic motor shock right after rep count
    }
    const res = feedKettlebellSample(st, x, y, z, s.t);
    if (res.counted) {
      markKettlebellBuzz(st, s.t);
      buzzUntil = s.t + 120;
    }
  }
  return st;
}

// 1. Reproduce user's exact 50 swings in 87s (T=1.74s/rep, peak ~3.5-3.9g bottom, ~0.25g top float) + watch glance
const s50 = [];
for (let t = 0; t < 800; t += 50) s50.push({ t, x: 0, y: 0, z: 9.3 });
let curT = 800;
for (let rep = 0; rep < 50; rep++) {
  const period = 1720 + (rep % 3) * 20;
  for (let dt = 0; dt < period; dt += 50) {
    const phase = dt / period;
    const bottom = 23.0 * Math.exp(-Math.pow((phase - 0.15) / 0.1, 2));
    const topFloat = -7.0 * Math.exp(-Math.pow((phase - 0.65) / 0.16, 2));
    const mag = Math.max(0.5, 9.3 + bottom + topFloat);
    s50.push({ t: curT + dt, x: 0, y: 0, z: mag });
  }
  curT += period;
  if (rep === 24) {
    for (let dt = 0; dt < 2500; dt += 50) {
      const twist = dt === 600 ? 5.0 : dt >= 550 && dt <= 750 ? 2.8 : 0;
      s50.push({ t: curT + dt, x: 0, y: 0, z: 9.3 + twist });
    }
    curT += 2500;
  }
}
const old50 = simOldAbs(s50);
const new50 = simNew(s50);
console.log(`Scenario 1 (50 swings + glance + buzz): OLD=${old50}, NEW=${new50.reps}, peakG=${new50.peakG.toFixed(2)}`);
assert.ok(old50 >= 75, `Old algorithm expected >=75 overcount, got ${old50}`);
assert.equal(new50.reps, 50, `New algorithm expected exact 50 reps, got ${new50.reps}`);

// 2. Slow goblet squat / overhead press (20 reps, T=2.4s, peak ~1.65g, unload -2.2 m/s^2)
const s20 = [];
for (let t = 0; t < 800; t += 50) s20.push({ t, x: 0, y: 0, z: 9.3 });
curT = 800;
for (let rep = 0; rep < 20; rep++) {
  const period = 2400;
  for (let dt = 0; dt < period; dt += 50) {
    const phase = dt / period;
    const drive = 6.2 * Math.exp(-Math.pow((phase - 0.25) / 0.12, 2));
    const decel = -2.2 * Math.exp(-Math.pow((phase - 0.65) / 0.15, 2));
    s20.push({ t: curT + dt, x: 0, y: 0, z: 9.3 + drive + decel });
  }
  curT += period;
}
const new20 = simNew(s20);
console.log(`Scenario 2 (20 slow goblet squats/presses): NEW=${new20.reps}`);
assert.equal(new20.reps, 20);

// 3. Fast 5kg swings (30 reps, 45 rpm = 1.33s/rep)
const s30 = [];
for (let t = 0; t < 800; t += 50) s30.push({ t, x: 0, y: 0, z: 9.3 });
curT = 800;
for (let rep = 0; rep < 30; rep++) {
  const period = 1330;
  for (let dt = 0; dt < period; dt += 50) {
    const phase = dt / period;
    const bottom = 18.0 * Math.exp(-Math.pow((phase - 0.18) / 0.11, 2));
    const topFloat = -6.5 * Math.exp(-Math.pow((phase - 0.66) / 0.16, 2));
    s30.push({ t: curT + dt, x: 0, y: 0, z: Math.max(0.5, 9.3 + bottom + topFloat) });
  }
  curT += period;
}
const new30 = simNew(s30);
console.log(`Scenario 3 (30 fast 45rpm 5kg swings): NEW=${new30.reps}`);
assert.equal(new30.reps, 30);

// 4. Desk typing + single-sample wrist jolts -> 0 reps
const s0 = [];
for (let t = 0; t < 20000; t += 50) {
  const jitter = t % 2000 === 0 ? 5.2 : Math.sin(t / 150) * 1.2;
  s0.push({ t, x: 0, y: 0, z: 9.3 + jitter });
}
const new0 = simNew(s0);
console.log(`Scenario 4 (desk typing + single-sample jolts): NEW=${new0.reps}`);
assert.equal(new0.reps, 0);

console.log("ALL 4 BIOMECHANICAL KETTLEBELL SCENARIOS PASSED 100%!");
