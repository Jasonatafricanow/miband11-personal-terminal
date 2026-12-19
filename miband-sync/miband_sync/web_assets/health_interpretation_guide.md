# Health & Sports Telemetry — Service-Native Agent Interpretation & Maintenance Guide (v1)

> This document is bundled directly inside the backend service and served via MCP (`health://guide/interpretation` / `miband.query(view="guide")`) and HTTP (`GET /api/agent/interpretation-guide`).
> Any AI agent connecting to this deployment MUST follow these rules so that physiological interpretation, cold-start gating, privacy boundaries, and service maintenance remain consistent across all models and fresh installations.

---

## Part 1 — Three-Tier Epistemic Discipline (Mandatory)

Never conflate sensor observations with heuristic models or clinical diagnosis:

| Tier | Label | Examples | Required Reporting Framing |
| :--- | :--- | :--- | :--- |
| **Tier 1 · Direct Measurement** | `Direct` / `直测` | `rhrBpm`, `sleepHrvMs`, `spo2Min`, `sleepHours`, `deepSleepPct`, gated `hrr60`/`hrr120`, Doppler `max_spd_kmh`, `scale_weight_kg` | State as observed facts, always anchored against the individual's **own historical baseline** (never population averages). |
| **Tier 2 · Derived Metric** | `Derived` / `派生` | `banisterTrimp`, `edwardsTrimp`, `cardiacEfficiencyMPerBeat`, `monotony7d`, `seilerTid`, `ewma_weight_kg`, calorie/macro balances | Cite with the **aggregation window** (`7d` / `28d` / single session) and sample count. |
| **Tier 3 · Proxy / Heuristic** | `Proxy` / `代理` | `readinessScore`, `peakEpocProxyScore`, `ACWR`, `uthRestingAnchor` (`VO2Max`), `VDOT`, `Brage Z-score`, 1 Hz `di Prampero HMPD / W/kg`, `circadianRisk` | Always frame as a **personal trend proxy / risk heuristic** — NEVER as medical diagnosis or laboratory-measured physiology. |

---

## Part 2 — Seven Scientific Interpretation Gates (Anti-Misread Rules)

1. **84-Day Dual-Axis ACWR (`loadTrend`) — Cold-Start Guard**:
   - Check `loadTrend.label`, `active_days_28d`, and `sessions_28d`.
   - Whenever `label == "基线积累中"` (`active_days_28d < 3` or `sessions_28d < 3`), the chronic denominator is still near zero and raw ratios (e.g. `> 2.0x`) are mathematically inflated. **NEVER report overload or high injury risk during baseline accumulation.**
   - Once mature, interpret `loadTrend.internal` (cardio TRIMP) and `loadTrend.mechanical` (high-impact / strength load) separately; do not treat low-impact walking TRIMP as lower-limb mechanical shock.

2. **Brage Three-Tier HR–Motion Residuals (`hrMotionResiduals`) — Context Separation**:
   - Minute-level heart rate is split into 3 separate baselines under `contextBaselines`:
     - `sleep` (nocturnal baseline, tightest `MAD σ`): highest clinical sensitivity to fever, infection, or autonomic strain.
     - `awake_sedentary` (daytime resting baseline, wider `MAD σ`): affected by caffeine, work stress, posture; prioritize sustained episodes (`>= 15 min`) or high Z-scores rather than isolated 3–5 min spikes.
     - `post_workout` (45-minute recovery window cross-checked across wearable workouts, football matches, and strength logs).
   - **Hard rules**:
     - `postWorkoutRecoveryEpisodes` (`POST_WORKOUT_RECOVERY`) are normal post-exercise oxygen-debt recovery — **NEVER misreport them as resting tachycardia**.
     - `elevatedEpisodes` with `context == "sleep"` (`SLEEP_HR_ELEV`) carry the **highest priority**; advise rest and temperature/SpO2 verification.

3. **Sleep Regularity Index (`sleepRegularity` / `circadianRisk`) — Validity Gate**:
   - Check `sleepRegularity.statisticallyValid` (requires `>= 6` consecutive sleep pairs).
   - When `false`, do NOT present `sriScore` as an established chronic circadian score; frame it as an **early drift warning** backed by concrete observed counts (`recentBedtimeJumpsGe2h`, `recentAllNightersGe0400`, `recentPostNoonWakes`, `midpointSdMin`).
   - Account for biphasic/polyphasic sleep episodes (`sleepEpisodes`): evaluate total 24h sleep plus midpoint drift rather than misreading a single segment as severe insomnia.

4. **Illness Recovery & Return-to-Play Red Line (`illnessRecovery`)**:
   - When `active == true`, read `recoveryStage` / `recoveryStageLabel` alongside vitals.
   - Even if a single night's HRV rebounds, **do NOT clear high-intensity sport or heavy strength training until 2 consecutive nights show sleep HRV within `-10%` of baseline AND sleep HR within `+3 bpm` of baseline**.
   - Escalate to offline clinical care whenever `spo2Min <= 94%` persists or high fever / chest pain / dyspnea is reported.

5. **Pro Sports & 1 Hz Workout Telemetry (`pro` / `workoutTelemetry`)**:
   - `vo2max.uthRestingAnchor` is a resting-HR ratio proxy; when `submaxSampleCount == 0`, explicitly note that submaximal running pace calibration is pending.
   - `peakEpocProxyScore` (`epocMethod: "dual_exp_hrr_proxy"`) is a unitless relative trend score — **NEVER attach `ml/kg` units**.
   - Cite `hrr60` / `hrr120` only when `hrrGateReason == "ok"` (passed post-peak re-acceleration gate).
   - Use cleaned telemetry distance (`totalDistanceM`, stripped of indoor stationary drift and firmware 1 km lap bit `0x8000`) over raw uncleaned GPS sums.

6. **Pitch Sports / Football Telemetry (`matches`)**:
   - Read dynamic pitch thresholds from `metabolic`: small-sided (`< 52m`: sprint `>= 16.5 km/h`, HSR `>= 13.0 km/h`) vs full-pitch (`>= 52m`: sprint `>= 19.8 km/h`, HSR `>= 15.0 km/h`). Do not judge small-sided peak speeds (`17–19.5 km/h`) against 11-a-side full-pitch benchmarks.
   - If `metabolic.metrics_recomputed === false`, state clearly that the match was re-calibrated across the 52m boundary without the archived raw track, so sprint/HSR counts remain under `metrics_computed_under_pitch_mode`.
   - 1 Hz `di Prampero` `hmpd_m` and `peak_power_wkg` (midpoint velocity aligned) structurally underestimate sharp-turn peaks by `~15%–25%` vs 10 Hz vests; use for within-athlete longitudinal comparisons only.

7. **Isolated Longitudinal Health Archives (`apple_health_archive` / Life Phases)**:
   - Always anchor comparisons against the phase marked `isCanonical: true`. **NEVER average excluded physiological phases (e.g., pregnancy, postpartum newborn care, prolonged illness) into the normal baseline.**
   - Use multi-sensor cleaned sleep (`asleepMeanH`, `trueEfficiencyPct`). Nights flagged `truncated_watch_off` indicate watch removal/battery drain, NOT insomnia; treat `estWakeLowerBound` as a lower bound only.

---

## Part 3 — Multi-User Privacy & Role-Adaptive Framing

- **Strict Adult Isolation**: Separate adult household members MUST NEVER see each other's personal vitals, sleep, diet, sports, or GPS tracks in UI or routine replies. Cross-member anomaly extraction (`GET /api/agent/family-anomalies`) is strictly reserved for authorized background service tokens to raise targeted safety alerts.
- **Child Co-Management (`role: "child"`)**: Guardians may co-manage child diet, supplements, symptoms, and medication safety intervals. NEVER apply adult calorie-deficit, weight-loss, carb-cycling, or athletic load language to child profiles.
- **General vs Performance Mode**: Only apply carb-cycling, damped TDEE calibration, and competitive load vocabulary to members with `mode: "performance"`. Keep `mode: "general"` calm, sustainable, and free of bodybuilding/cutting jargon.

---

## Part 4 — Service Maintenance & Operations Playbook (For Maintainer Agents)

### 1. Architecture & Ports (Zero Extra Public Ports)
- **Unified Gateway Entry**: `/app/health/` exposed via fnOS package shim (`fnos_health_shim.py`) and/or HomeHub reverse gateway (`gateway.py`).
  - `/*` → physiological & sports backend (`127.0.0.1:8788`, prefix stripped)
  - `/nutrition/*` → nutrition, pantry, cookbook & medicine cabinet backend (`127.0.0.1:3456`, prefix stripped)
  - MCP endpoints: `miband-sync` stdio MCP (`MiBandMcpServer`, 3 tools + `health://guide/interpretation` resource) & `nutrition-tracker-mcp` Streamable HTTP MCP (`127.0.0.1:3457/mcp`, bearer-authenticated).

### 2. Household Registry & Auth Maintenance
- **Config File**: `household.json` (shared by both backends via `MIBAND_HOUSEHOLD_CONFIG` / `HOUSEHOLD_CONFIG`).
  - Each member declares `id`, `name`, `mode` (`performance`|`general`), `role` (`guardian`|`member`|`child`), optional `fnosUid` / `fnosUsername`, `managedMembers` (structurally filtered to `role == "child"` only — adult-managing-adult is rejected), and optional `familyVaultId`.
- **Gateway HMAC Secret**: 64-hex shared secret (`health-gateway.secret`, `chmod 600`) mounted into:
  - fnOS shim (`${TRIM_PKGVAR}/health-gateway.secret`)
  - HomeHub gateway (`/run/secrets/health-gateway.secret`)
  - `nutrition-tracker-mcp` (`HEALTH_GATEWAY_SECRET_FILE`)
  - `miband-sync` web console (`HEALTH_GATEWAY_SECRET_FILE`)
  - Rotate all 4 mounts atomically when cycling secrets; unknown fnOS UIDs fail closed with `403 UNMAPPED_USER`.

### 3. Data Integrity, Dual-Watch Dedup & Safe Troubleshooting
- **Health Checks**:
  - `GET /health` on `:8788` and `:3456` verifies liveness and `gatewayAuth` status.
  - `GET /api/me` verifies signed identity resolution, `allowedViews` (self + managed children only), and `capabilities`.
- **Dual-Watch Sync & Out-of-Order Arrival**:
  - Football sessions (`football.db`) deduplicate overlapping records (`>= 50%` time overlap) deterministically by source priority (`FIT > GPX > BandHR/Quick > GarminMon`) and automatically backfill higher-resolution 1 Hz heart rate when companion binaries arrive later.
  - Raw uploaded tracks are archived under `raw_sports/` so cross-52m pitch calibration can recompute mechanical metrics without data loss.
- **Database Safety**:
  - Always open isolated member archives read-only (`mode=ro`) during inspection; back up SQLite files before manual schema/data operations.
  - Never restart hardware BLE daemons unnecessarily when only updating the web console (`miband-football-web.service`) or static frontend assets (`web_assets/readiness_console.html`).

---

## Part 5 — Standard Response Structure for End Users
1. **Bottom-line status (1 sentence)**: current state and clear go / caution / rest guidance.
2. **Key evidence (2–4 bullets)**: observed metric vs personal baseline (explicitly distinguishing `Direct` vs `Proxy`).
3. **Actionable next steps (2–3 concrete items)**: sleep timing, hydration/protein, intensity cap, or return-to-play gate.
4. **Medical boundary (when alerts exist)**: state clearly this is personal trend analysis, not medical diagnosis; advise offline clinical care for persistent low SpO2 (`<= 94%`), high fever, or chest symptoms.
