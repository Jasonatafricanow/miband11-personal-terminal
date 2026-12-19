# miband11-personal-terminal

**English** | [简体中文完整文档](README.zh-CN.md)

[![License: MIT](https://img.shields.io/badge/License-MIT-059669.svg)](LICENSE)
[![Version](https://img.shields.io/badge/main-v2.5.0-0284c7.svg)](DEV_LOG.md)
[![Android Host](https://img.shields.io/badge/HomeHub--Android-v1.5.16-0f766e.svg)](docs/ANDROID_BRIDGE_SPEC.md)
[![Device](https://img.shields.io/badge/Mi%20Band%2011-4.100.161-334155.svg)](#verification-matrix)
[![Tests](https://img.shields.io/badge/pytest-185%20passed-059669.svg)](#verification-matrix)

> **Versioning & Two-Repo Boundary (to avoid version confusion):**
> - **This repo (`miband11-personal-terminal` / `miband-sync`)**: **`v2.5.0`** on `main` (latest tagged GitHub Release: `v2.2.0`; MCP protocol stays **`miband-mcp v2.2.0`**).
> - **Companion Android Host App (`HomeHub-Android`, separate repo)**: versioned independently (**`v1.4.13` → `v1.5.16`**). `android-bridge/` in *this* repo holds the pure-Kotlin SPPv2 protocol library (synced with capture-age incremental skip & proto3 `GET_SPO2` default-0 fix), while Android UI, Connected-GPS lifecycle (`BandWorkoutGpsBridge.kt`), Health Connect v2 sync, `.FIT`/`.GPX` dual-push (`ce24579`), and monotonic local SpO2 auto-close & ordered teardown (`fc6d495`) live in `HomeHub-Android`. See the **[Cross-Repo Commit & Empirical Casebook](docs/REAL_WORLD_MERGE_AND_CALIBRATION_CASES.md)** for full diff traceability.

**Turn a $30 stock Xiaomi Smart Band 11 into a cloud-free, local-first personal terminal & AI health pipeline — direct SPPv2 Bluetooth, 10 ms beat-to-beat IBI / 1 Hz motion sleep calibration, custom Lua/LVGL watchfaces, and a 3-tool MCP server on your own NAS.**

![Personal Hub v4.16 watchface rendered 1:1 from 4x supersampled assets](docs/screenshots/hero-watchface.png)
<sub><em>"Personal Hub v4.16" custom Lua/LVGL watchface + interactive companion apps on stock Mi Band 11 firmware (212×520, 1:1 pixel-rendered from real assets with anonymized sample data).</em></sub>

> [!IMPORTANT]
> **Strictly non-destructive & 100% reversible.** Zero firmware flashing, rooting, or bootloader exploits — everything runs on top of stock Mi Band 11 firmware (`4.100.161`) using only data exposed by the factory OS. Re-pairing with the official Mi Fitness app completely restores factory state.

---

## Stock Mi Fitness App vs. `miband11-personal-terminal`

| Dimension | Official Mi Fitness Cloud App | **`miband11-personal-terminal` (`v2.5.0`)** |
| --- | --- | --- |
| **Data Ownership & Cloud** | Vendor cloud account required; raw `.bin` files locked | **Zero vendor cloud**; raw `.bin` vault + SQLite (`health_raw.db`) live on your NAS |
| **Hidden High-Freq Telemetry** | Only coarse summary charts exposed | Extracts `SleepDetails v6` **10 ms beat-to-beat IBI (`0x01`)**, **1 Hz 2-bit wrist motion (`0x00`)**, native breathing streams, and 1 Hz `Details v9` workouts |
| **Sleep Calibration & Validation** | `<3h` naps drop stages; micro-arousal lag over-counts awake time | **HMM + Viterbi 4-stage calibration** with 1 Hz dehysteresis, lossless rollback (`--revert`), and **dual PhysioNet PSG LOSO audits (Walch N=31 + SLPDB N=18 apnea / 305.4h)** |
| **AI Agent & Watch Extensibility** | Closed UI, no local agent API | Zero-dependency **3-tool MCP server (`miband-mcp v2.2.0`)** + 6-layer safety guardrails + pure-Python WatchFace V2 Lua/LVGL compiler + 4 Vela QuickApps + Health Connect v2 sync |

---

## Try the Full Closed-Loop Demo in 1 Command (Zero Hardware, Zero API Keys)

```bash
git clone https://github.com/Jasonatafricanow/miband11-personal-terminal.git
cd miband11-personal-terminal
python scripts/demo_agent_closed_loop.py
```

The script synthesizes a 14-day baseline + HRV-drop stress day, boots local protocol stubs for MR-Mem TrueSpan v4.1.1 and Statebar-MCP, and runs real **MCP JSON-RPC 2.0** calls proving: **sleep guardrail block → awake desk-stress intervention using recalled memory → cooldown suppression → receipt writeback & recall**.

To run the full offline Python unit test suite (`185 passed`, plus Kotlin/ESM protocol tests):

```bash
cd miband-sync
python -m venv .venv && source .venv/bin/activate   # Windows: .venv\Scripts\activate
pip install -e ".[dev]"
pytest -q
```

---

## System Architecture (`v2.5.0`)

```mermaid
flowchart LR
    Band["Mi Band 11<br/>Stock FW 4.100.161<br/>Lua WatchFace + 4 QuickApps"] <-->|"BT Classic SPP Ch5<br/>SPPv2 + HKDF/AES-CCM"| Phone["Android Headless Bridge<br/>Zero-dep Kotlin (android-bridge/)<br/>Raw .bin Vault + OTA + Connected-GPS"]
    Phone <-->|"LAN / Tailscale HTTPS"| NAS["Home NAS Single Source of Truth<br/>web-console (:8788) + SQLite<br/>HMM Sleep Calibrator · 28d EWMA · DeskCoach"]
    Phone -->|"30m Idempotent Sync"| HC["Google Health Connect<br/>schemaVersion: 2"]
    NAS -->|"3 Orthogonal Tools"| MCP["miband-mcp v2.2.0<br/>query / memory / intervene"]
    MCP <-->|"Scoped Memory & Purge Rollback"| Mem["MR-Mem TrueSpan + Statebar-MCP"]
    MCP -->|"6-Layer Safety Guardrails"| Band
```

### Core Capabilities

- **Zero-Cloud SPPv2 Bluetooth Bridge & Auto-Failover (`android-bridge/` + `miband-sync/`)**: Reuses your locally extracted 16-byte AuthKey (no factory reset required) over BT Classic SPP RFCOMM Channel 5 (`SPPv2 0xA5A5 + CRC-16`, `HKDF-SHA256 + AES-128-CCM/CTR`). The phone acts strictly as a headless transport (20m paginated `.bin` sync with 30-day local vault, RPK proxy, phone notification forwarding with screen-on mute & 30s per-conversation anti-flood, wireless watchface/RPK OTA, on-demand Connected-GPS, reconnect `GET_SPO2` patrol, and Google Health Connect v2 sync); all computation stays on the NAS (including `battery_history.jsonl` drain-vs-vibration telemetry). `miband-ble-daemon` runs in automatic **Phone ⇄ NAS lease standby** (`--phone-failover-timeout 1200`): silent zero-contention `STANDBY` while the phone is active, automatic failover after 20 min phone disconnect/silence, and immediate yield within 15 s on phone return.
- **Hidden High-Frequency Signal Extraction & Sleep Staging v2.1 (`v6_highfreq.py`, `sleep_calibrator.py`)**:
  - Decodes stock `SleepDetails v6` beat-to-beat IBI (`type=0x01`, hardware 40 ms optical quantization in 10 ms units) with a **3-stage leave-one-out optical slippage filter**, bounded MAD rejection, per-minute optical `sqi`, and cross-file `±2s` longer-payload-wins block deduplication + consecutive-block clock alignment to compute `LF/HF`, `HF_norm`, SQI-scaled Poincaré `SD1/SD2`, and RSA-derived breathing rate — at zero extra band battery cost.
  - Decodes `type=0x00` 1 Hz 2-bit wrist motion (`maxBoutSec`) to separate 3–4 s turn-overs from sustained wakefulness, feeding a Borbély-prior HMM + Viterbi 4-stage sleep calibrator with clamped Theil-Sen / bidirectional rate-limited HR detrending (`±2.5 bpm/h`), stillness + vagal hard gates, softened 10–45m REM onset taper, late `>3.5h` Process-S decay, forward wakeup guards (`is_worn=0`, `phone_screen_on`), overlap-overwrite protection, and 1-command lossless rollback (`calibrate-sleep --revert <id>`).
  - Validated offline across **two open-access PhysioNet clinical PSG benchmarks (49 recordings / 305.4 h)** ([docs/PSG_VALIDATION_REPORT.md](docs/PSG_VALIDATION_REPORT.md)):
    - **Walch (2019, N=31 / 220.4 h, 31-fold LOSO, `eval_walch_psg.py`)**: confirms zero quantization loss for 1 Hz 2-bit wrist motion vs 50 Hz (`GBDT+PV tw=0.25`: 4-stage $\kappa = 0.399$, 3-stage $75.7\%$, 2-stage $92.0\%$).
    - **SLPDB Sleep-Apnea PSG (18 recordings / 16 patients / 85.0 h / 368k R-peaks, 16-patient group LOSO, `eval_slpdb_psg.py`)**: proves Mi Band 11's `0x01` IBI quantization preserves `r = 0.996–1.000` feature fidelity vs 4 ms clinical ECG with zero staging loss, **doubles cardiac-only staging κ (`+99.8%` 4-stage / `+108.8%` 3-stage)** over coarse ~0.2 Hz HR, and verifies Sleep v2.1 robustness under `4ms / 40ms / 40ms+slippage` blind stress testing.
  - Computes 84-day zero-init EWMA ACWR (internal vs mechanical split), Plews & Buchheit `LnRMSSD` (7-day SWC/CV), and 14-day Sleep Regularity Index (`SRI` with `consecutivePairs >= 6` statistical gate), plus 1 Hz `TYPE_SPORTS` `Details v9` cadence-coupled ZUPT & Kalman-RTS GPS denoising (`xiaomi_sports.py`).
- **Minimal 3-Tool MCP Server & Governed Memory (`miband-mcp v2.2.0`)**:
  - Deliberately consolidated into **3 orthogonal JSON-RPC 2.0 tools** to avoid LLM tool-schema attention pollution: `miband.query` (read-only telemetry & readiness), `miband.memory` (scoped MR-Mem recall + owner-token-gated `DRAFT → EDITED → APPROVED → COMMITTED` admission & fail-closed physical `/v1/memory/purge` rollback), and `miband.intervene` (6-layer guardrails: sleep, meeting, away/driving, cooldown, daily budget, non-diagnostic).
- **Longitudinal Multi-Vendor Continuity, Unified 3-Device Vault & Privacy-Isolated Dashboards (`vault_merger.py`, `geo_calibration.py`, `family_vault.py`, `scripts/import_apple_health.py`)**:
  - Losslessly merges 8 years of historical wearable archives (Garmin Connect + native FR935 `.fit`, Apple Health `export.zip` with automatic `HKTimeZone` per-night restoration & watchOS sleep de-truncation, Google `Timeline.json` / GPX / KML polygons) with live Mi Band 11 telemetry into one deduplicated NAS `health_raw.db` (strictly isolating `archive_*` rows from live Health Connect syncs while keeping raw bundles read-only), plus geometric pitch detection and physically isolated read-only family vaults (`/family`, SQLite `mode=ro`).
  - See **[docs/LONGITUDINAL_PHYSIOLOGY_CASE_STUDY.md](docs/LONGITUDINAL_PHYSIOLOGY_CASE_STUDY.md)** for the anonymized 8-year N=1 empirical case study demonstrating four structural failures of vendor health clouds and why local-first ownership matters.
- **Multi-Sport Pro Telemetry Stack & Garmin `.FIT`/25 Hz IMU Fusion (`garmin_fit.py`, `imu_denoiser.py`, `pro_sports.py`)**:
  - Zero-dependency Garmin `.FIT` decoder (1 Hz GPS/HR/altitude/cadence/HRV + 25 Hz CIQ `SensorLogger` IMU) with ±10 min live deduplicated fusion against concurrent Mi Band 11 workouts (`POST /api/mobile/sports/upload-track`) and instant dual sync to NAS + Google Health Connect (`HomeHub-Android v1.5.15` SAF directory watch & Share Intent).
  - Peer-reviewed cross-sport science engine (`pro_sports.py`, `xiaomi_sports.py`, `football_store.py`, `intervention_agent.py`, `GET /api/mobile/sports/pro-profile`, see **[docs/PRO_SPORTS_ALGORITHMS.md](docs/PRO_SPORTS_ALGORITHMS.md)**): Minetti (2002) GAP/NGP/VAM, Friel `Pa:Hr` aerobic decoupling & cadence/stride drift, ACSM+Swain submaximal $\text{VO}_2\max$ + Uth resting anchor, Daniels/Gilbert VDOT & race predictor, MMP & 2-parameter Critical Speed (`CS`/`D'`), universal Di Prampero metabolic power + Martin (1998) road cycling power/Coggan NP, Coggan PMC (`CTL 42d / ATL 7d / TSB`) + Foster (1998) Monotony/Strain, Seiler 3-zone TID & Treff Polarization Index, 10 Hz-ready Kalman-RTS GPS smoothing + 1 Hz band-HR fusion into GPX, 84-day zero-init EWMA ACWR (internal vs mechanical split), 3-tier context-separated Brage HR-motion residuals, plus multi-site arm-swing denoising (`lever_arm_compensate()` achieving `0.37 m/s²` upper-arm 6-axis RMSE vs waist truth).
- **Custom Wrist Ecosystem, Dual-Tier Adaptive SpO2 & Battery Governance (`smart_spo2.py`, `daemon.py`)**:
  - Pure-Python WatchFace V2 (`0x5AA53412`) compiler + 4 Vela QuickApps (Health Hub, WorkBench, Focus/Stretch with 20 Hz 3-axis calibration, Football), 8-source daily activity timeline, and flow-aware `DeskCoach`.
  - **Dual-Tier Adaptive `SmartSpo2Scheduler` + Zero-Drain Illness Vigilance (`smart_spo2.py`)**: stays in ultra-low-power `normal` tier (`3h` awake / `2.5h` sleep, `<1%/day` drain) and automatically escalates to `elevated_auto` (`60m` awake / `45m` sleep) when `>=2` zero-drain physiological signals fire (nocturnal HR `>=+5.5 bpm`, HRV `LnRMSSD` below `SWC_low` with `z <= -0.8`, nocturnal v6 `respRateBpm >=+2.0`, Brage 3-tier resting/sleep residuals) or on confirmed resting SpO2 `<=94%`, with deduplicated 15-min confirmation retests, manual `POST /api/mobile/spo2/mode` (`sick`/`normal`/`auto`), reentrant POSIX `flock` + field-scoped atomic state persistence, and `HomeHub-Android v1.5.16` monotonic local 240s auto-close + ordered teardown `mode=0` guard.

---

## Wrist UI Previews (212×520 AMOLED)

| Built-in Personal Health Hub (Hydration ×8, 5s Undo, Diet & Naps) | Vela QuickApp Suite (Light Porcelain UI, 150ms Auto-Close) |
| :---: | :---: |
| ![Personal Health Hub](docs/screenshots/health-hub.png) | ![Vela QuickApps](docs/screenshots/quickapps-companion.png) |

---

## Honest Hardware & Firmware Boundaries

This project is calibrated specifically for **Xiaomi Smart Band 11 (`miwear.watch.q66cn`, firmware `4.100.161`)** and documents its physical limits openly:

| Boundary | Observed Limit | Current Mitigation |
| --- | --- | --- |
| **No built-in GNSS / Gyroscope** | Standard Mi Band 11 has no standalone GPS; Vela exposes 20 Hz 3-axis accelerometer only (`gyro = 0 samples`, step callback returns `code=203`). | On-demand phone Connected-GPS for workouts; planned ESP32-C3 10 Hz GNSS + foot IMU pod ([spec](docs/FOOTBALL_POD_HARDWARE_SPEC.md)). |
| **SpO2 `mode=2` sticky red LED** | Firmware `4.100.161` ignores custom SpO2 intervals and rejects `mode=1`; a dropped BT link during close leaves `mode=2` stuck (~10%+ extra drain/half-day). | Dual-tier adaptive `SmartSpo2Scheduler` (`smart_spo2.py`, 3h/2.5h normal vs 60m/45m sick + 15m low-SpO2 retest + capped `windowHistory` `stuck_all_day_guard`) + `HomeHub-Android v1.5.16` monotonic `elapsedRealtime()` local auto-close, Doze WakeLock, reconnect `GET_SPO2 (8,8)` force-`mode=0`, and ordered teardown close. |
| **`<3h` nap staging & wake lag** | Stock firmware omits `TYPE17` stages for `<180m` naps and over-extends post-movement awake flags. | `sleep_calibrator.py` 1 Hz dehysteresis + HMM reconstruction + lossless rollback + Health Connect in-place replace. |
| **`@system.interconnect` 2 KB cap** | Payloads over ~2,048 B are silently dropped by firmware without error callbacks. | `compact_summary_for_rpk()` enforces a hard `<1,750 B` budget with unit-test gates. |
| **Single RFCOMM Ch5 master** | Phone bridge and NAS `ble-daemon` cannot hold SPP Ch5 simultaneously. | Automatic **Phone ⇄ NAS lease failover** (`evaluate_master_lease`, 20m timeout): NAS stays in silent `STANDBY` while phone is active and yields within 15s on return. |

---

## Verification Matrix

- **Automated tests (`185 pytest` + Android/ESM suites)**: `miband-sync/tests/` (`pytest -q`, `185 passed`) + `android-bridge/` cross-language SPPv2/HKDF/AES-CCM/GET_SPO2 golden vectors + `rpk-shared/` ESM assertions covering protocol framing, `SleepDetails v6` v2.1 40ms optical slippage SQI / clock alignment / 1Hz decoding, `TYPE_SPORTS` 1Hz + 10 Hz-ready Kalman-RTS/ZUPT GPS denoising & 1 Hz band-HR GPX fusion, HMM sleep calibration v2.1 & rollback, dual-tier adaptive `SmartSpo2Scheduler` / zero-drain physiological vigilance / 15m retest / POSIX `flock` reentrancy, 3-tier context-separated Brage HR-motion residuals, `LnRMSSD`/SRI, 84-day zero-init EWMA ACWR (internal vs mechanical), Phone ⇄ NAS master lease failover, `battery_history.jsonl`, Health Connect v2 export, 8-source timeline, WatchFace V2 compiler, `miband-mcp v2.2.0` 3-tool governance & 6-layer guardrails, Google Timeline & Apple Health streaming importers, read-only family vault isolation, 3-device lossless vault merger, Garmin `.FIT` / 25 Hz IMU denoising & upper-arm rigid-body lever-arm compensation, and the full `pro_sports.py` sports science stack (Minetti GAP/NGP/VAM, `Pa:Hr`, submax $\text{VO}_2\max$, VDOT, Critical Speed, Cycling Power/NP, Coggan PMC + Foster Monotony/Strain, Seiler TID/PI).
- **Clinical PSG benchmarks (`49 recordings / 305.4 h`)**: Offline strict LOSO cross-validation on **PhysioNet Walch 2019 (N=31 / 220.4 h)** + **PhysioNet SLPDB sleep-apnea PSG (18 recordings / 16 patients / 85.0 h / 368k beats)**, including Sleep v2.1 blind verification under `4ms / 40ms / 40ms+slippage` ([docs/PSG_VALIDATION_REPORT.md](docs/PSG_VALIDATION_REPORT.md)).
- **On-device verification**: Physical Mi Band 11 (`4.100.161`) + Android 15 phone (`HomeHub-Android v1.5.16`) + home NAS running continuous `raw-bin` sync, wireless OTA, native breathing capture, Sleep v2.1 lossless recalibration of 12 real nights (`DEEP 40.8% → 19.2%`) synced cleanly to Google Health Connect, live NAS adaptive SmartSpO2 vigilance & `sick`/`auto` toggle verification, outdoor 1 Hz Connected-GPS walk validation (`40 KB` `01_16_00_v9.bin`), live NAS `STANDBY` automatic failover lease, and live `miband-mcp v2.2.0` NAS integration.
- **In progress**: 48–72 h clean OTA-free phone-master battery baseline under `v2.5.0 / v1.5.16` (`target <= 0.25%/h`) and multi-sport outdoor Connected-GPS verification.
- **Audit boundary**: All unit tests (`185 passed`), internal fresh-context review cycles, and PhysioNet offline benchmarks are author-run and reproducible directly from this repository; they are **internal engineering checks, not external third-party clinical or institutional audits**.

---

## Repository Map & Further Reading

- `miband-sync/` — Python backend (SPPv2 protocol, binary parsers, Sleep v2.1 HMM/IBI calibrator, dual-tier adaptive `smart_spo2.py` + zero-drain illness vigilance, 8-source timeline, WatchFace V2 compiler, Phone ⇄ NAS failover lease, `miband-mcp v2.2.0`, 3-device vault merger, Garmin `.FIT` + 25 Hz IMU denoiser, `pro_sports.py` sports science stack, 10 Hz Kalman-RTS / 84d ACWR / 3-tier Brage residuals, geo/pitch calibration, read-only family vault, NAS console `:8788`, `185` pytest tests)
- `android-bridge/` — Zero-dependency Kotlin SPPv2 headless phone bridge (`GET_SPO2` patrol, proto3 default-0 decode + protocol tests)
- `band-{health,workbench,focus,football}-rpk/` & `rpk-shared/` — 4 Vela QuickApps + shared interconnect library
- `scripts/` — `demo_agent_closed_loop.py` · `eval_walch_psg.py` (Walch N=31 LOSO) · `eval_slpdb_psg.py` (SLPDB 16-patient apnea & 10ms IBI LOSO) · `render_showcase.py` · `miband-sync/scripts/import_apple_health.py`
- [docs/LONGITUDINAL_PHYSIOLOGY_CASE_STUDY.md](docs/LONGITUDINAL_PHYSIOLOGY_CASE_STUDY.md) — Anonymized 8-year 3-wearable physiological trajectory & empirical case for local-first data ownership
- [docs/REAL_WORLD_MERGE_AND_CALIBRATION_CASES.md](docs/REAL_WORLD_MERGE_AND_CALIBRATION_CASES.md) — Anonymized production casebook: 3-device 8-year lossless merge reconciliation, real sleep dehysteresis/HMM/IBI calibration, Connected-GPS ZUPT ablation, multi-site arm-swing denoising, & cross-repo commit traceability matrix
- [docs/PRO_SPORTS_ALGORITHMS.md](docs/PRO_SPORTS_ALGORITHMS.md) — Peer-reviewed multi-sport telemetry algorithm reference (Minetti GAP/NGP/VAM, `Pa:Hr`, submax $\text{VO}_2\max$, VDOT, Critical Speed, Cycling Power/NP, Coggan PMC + Foster Monotony/Strain, Seiler TID/PI)
- [docs/PRO_SPORTS_TELEMETRY_ROADMAP.md](docs/PRO_SPORTS_TELEMETRY_ROADMAP.md) — Multi-sport pro telemetry roadmap (Garmin `.FIT`/25 Hz IMU fusion, upper-arm lever-arm denoising, dual NAS + Health Connect sync, and Phase 3 10 Hz GNSS/100 Hz 6-axis Pod)
- [docs/FOOTBALL_POD_HARDWARE_SPEC.md](docs/FOOTBALL_POD_HARDWARE_SPEC.md) — Phase 3 portable 10 Hz GNSS + 100 Hz 6-axis multi-sport Pod hardware & BLE protocol spec
- [docs/PSG_VALIDATION_REPORT.md](docs/PSG_VALIDATION_REPORT.md) — Dual-benchmark clinical PSG validation (Walch N=31 + SLPDB N=18 apnea / 305.4 h)
- [docs/AI_AGENT_CLOSED_LOOP.md](docs/AI_AGENT_CLOSED_LOOP.md) — `miband-mcp v2.2.0` contract, MR-Mem isolation, and 6-layer guardrails
- [docs/ANDROID_BRIDGE_SPEC.md](docs/ANDROID_BRIDGE_SPEC.md) — Phone bridge protocol, Health Connect `schemaVersion: 2`, adaptive SpO2 API & `.FIT`/`.GPX` dual-push (`v1.5.16`)
- [docs/BATTERY_OPTIMIZATION_REPORT.md](docs/BATTERY_OPTIMIZATION_REPORT.md) — Multi-round battery, adaptive SpO2 & monotonic guard audit
- [DEV_LOG.md](DEV_LOG.md) · [README.zh-CN.md](README.zh-CN.md) — Complete 22-stage engineering log & full Chinese documentation

---

## Safety, Versioning & License

1. **Versioning scheme**: Repository and `miband-sync` package follow semver (**`v2.5.0`** on `main`; latest GitHub Release tag `v2.2.0`), while the MCP wire contract stays **`miband-mcp v2.2.0`**, the companion Android host app (`HomeHub-Android`) versions independently (**`v1.5.16`**), and wrist UI components evolve on their own counters — e.g., the custom Lua watchface "Personal Hub" started at `v4.2` in the initial commit and is currently `v4.16`.
2. **AuthKey recovery**: Factory-resetting the band or unpairing in Mi Fitness does **not** brick the device — it only rotates the 16-byte AuthKey; re-pairing and updating your local key file restores full operation.
3. **Privacy**: All MAC addresses, LAN IPs, device IDs, and sample metrics in this public repo are anonymized placeholders; real credentials live strictly in local `.env` / restricted key files.
4. **Credits**: Bluetooth handshake framing, Protobuf field IDs, and chunking mechanics build on research from [Gadgetbridge](https://codeberg.org/Freeyourgadget/Gadgetbridge) and community WatchFace V2 documentation.

Released under the [MIT License](LICENSE).

---

*If this cloud-free wearable & local health pipeline helped you, consider giving the repo a ⭐ so more self-hosters and builders can find it.*
