# miband11-personal-terminal

**English** | [简体中文完整文档](README.zh-CN.md) | [LLM Guide](llms.txt)

[![GitHub Release](https://img.shields.io/github/v/release/Jasonatafricanow/miband11-personal-terminal?style=flat-square&color=0284C7)](https://github.com/Jasonatafricanow/miband11-personal-terminal/releases)
[![Official MCP Registry](https://img.shields.io/badge/MCP%20Registry-Official-0A66C2?style=flat-square)](https://registry.modelcontextprotocol.io/v0.1/servers/io.github.Jasonatafricanow%2Fmiband-mcp/versions/latest)
[![M8ven Score](https://m8ven.ai/badge/mcp/jasonatafricanow/miband11-personal-terminal)](https://m8ven.ai/mcp/jasonatafricanow/miband11-personal-terminal?s=readme)
[![CI](https://img.shields.io/github/actions/workflow/status/Jasonatafricanow/miband11-personal-terminal/ci.yml?branch=main&style=flat-square&label=CI)](https://github.com/Jasonatafricanow/miband11-personal-terminal/actions/workflows/ci.yml)
[![Tests](https://img.shields.io/badge/tests-201%20passed%20%28miband--sync%2Ftests%2F%29-059669?style=flat-square)](miband-sync/tests/)
[![Device](https://img.shields.io/badge/Mi%20Band%2011-Stock%20FW%204.100.161-334155?style=flat-square)](#verification-and-honest-boundaries)
[![License: MIT](https://img.shields.io/badge/license-MIT-059669?style=flat-square)](LICENSE)

<!-- mcp-name: io.github.Jasonatafricanow/miband-mcp -->

**Turn a $30 stock Xiaomi Smart Band 11 into a cloud-free, modular local-first personal terminal — direct Bluetooth (`SPPv2`), hidden high-frequency sleep & breathing telemetry, zero-drain illness-aware blood oxygen scheduling, a custom Lua watchface + 4 wrist apps, and a 3-tool governed MCP server on your own NAS.**

![Personal Hub watchface rendered 1:1 from 4x supersampled assets](docs/screenshots/hero-watchface.png)
<sub><em>Built-in "Personal Hub" custom Lua/LVGL watchface & companion wrist apps running on stock Mi Band 11 firmware (212×520, 1:1 pixel-rendered from real assets with anonymized sample data).</em></sub>

> [!IMPORTANT]
> - **100% Non-Destructive & Reversible**: Zero firmware flashing, rooting, or bootloader exploits — runs strictly on stock Mi Band 11 firmware (`4.100.161`). Re-pairing with the official Mi Fitness app restores factory state.
> - **Modular & Standalone Today**: Every module in this repository works **independently without any external private app** — you can run the complete cloud-free loop directly between Mi Band 11 and a Linux/NAS host (`miband-ble-daemon` + `web-console` + `miband-mcp` + wrist apps), or reuse `android-bridge/`, the watchface compiler, or the sports/sleep engines on their own.
> - **Companion Mobile Hub ([`HomeHub-Android`](https://github.com/Jasonatafricanow/HomeHub-Android))**: The full Android HCI host app (`v1.5.21`) + unified `nas-gateway` that ties the broader home-hub ecosystem together is now **open-source** at [Jasonatafricanow/HomeHub-Android](https://github.com/Jasonatafricanow/HomeHub-Android). Its zero-dependency Kotlin SPPv2 protocol library (`android-bridge/`) is also maintained directly in this repo.
> - **Offline Test Suite & Quick Verify**: **`201` offline Python unit & integration tests** live in **[`miband-sync/tests/`](miband-sync/tests/)** (`cd miband-sync && pytest -q`), alongside Kotlin golden vectors in [`android-bridge/`](android-bridge/), ESM checks in [`rpk-shared/kettlebell.test.mjs`](rpk-shared/kettlebell.test.mjs), and the 1-command zero-hardware MCP closed-loop demo (`python scripts/demo_agent_closed_loop.py`).

---

## Why We Built This — and What Changes in Practice

Stock wearable apps lock raw sensor files behind vendor clouds, omit sleep stages for `<3 h` naps, drag micro-arousals into `18–33 min` blocks of fake wakefulness, leave blood oxygen stuck in high-drain mode on link drops, and offer no local API for personal AI agents.

| Real-World Problem on Stock Mi Fitness | What This Pipeline Delivers (`v2.5.1`) | Reproducible Result |
| :--- | :--- | :--- |
| **Vendor cloud lock-in & fragmented 8-year history** | Direct local Bluetooth (`SPPv2`) → NAS raw `.bin` vault + SQLite (`health_raw.db`), plus a lossless multi-device merger (Garmin / Apple Watch / Mi Band 11) | 8 years merged losslessly (`2,108` days, `1,726` sleeps, `475` workouts, zero cloud dependency) |
| **`<3 h` naps output zero stages; micro-arousals & bed phone use skew boundaries** | Unlocks hidden stock `SleepDetails v6` **1 Hz 2-bit wrist motion** + **beat-to-beat IBI** at zero extra battery drain (`sleep_calibrator.py` v2.1 with sustained pre-wake phone-screen trimming, late-evidence auto-recalibration & 1-command `--revert`) | Recovers `<3 h` blank naps (`150m → 195m`), cuts fake wakefulness (`113m → 6m`), converges v1 over-inflated deep sleep (`40.8% → 19.2%`), trims sustained bed-scrolling wakeup (`05:38 → 04:32`) |
| **Blood oxygen burns battery (`mode=2`) or misses illness** | Dual-tier adaptive `SmartSpo2Scheduler` (`smart_spo2.py`): power-saving normal tier (`3 h` awake / `2.5 h` sleep) + **zero-drain 4-signal early illness auto-escalation** (`60 m / 45 m`) + 15-min low-SpO2 retest | `< 1%/day` normal SpO2 cost; extracts nocturnal breathing rate (`~0.8 breaths/min` MAE) from existing sleep IBI at zero extra LED drain |
| **No safe local interface for AI health agents** | Zero-dependency **3-tool MCP server (`miband-mcp`)** with owner-token-gated memory admission, physical rollback (`/v1/memory/purge`), and 6-layer safety guardrails | 1-command offline closed-loop demo proves sleep-block → memory-grounded alert → cooldown → writeback |
| **Closed wrist UI & weak outdoor workout analytics** | Pure-Python Lua/LVGL WatchFace V2 compiler + 4 built-in Vela wrist apps + Kalman-RTS/ZUPT GPS denoising + peer-reviewed sports science engine (`pro_sports.py`) | `< 1,750 B` interconnect budget enforced; `201` offline Python unit tests + Kotlin/ESM protocol suites |

---

## Try the Full Closed-Loop Demo in 1 Command (Zero Hardware, Zero API Keys)

<p align="center">
  <img src="docs/screenshots/closed-loop-demo.gif" width="840" alt="Live JSON-RPC 2.0 closed-loop demo: sleep guardrail block, EWMA anomaly detection, awake desk-stress alert, cooldown suppression, and MR-Mem recall">
</p>
<p align="center"><sub>Captured from <code>python scripts/demo_agent_closed_loop.py</code>: 100% local MCP JSON-RPC 2.0 closed loop proving sleep guardrail block → EWMA anomaly detection → memory-grounded wrist alert → cooldown suppression → MR-Mem recall.</sub></p>

```bash
git clone https://github.com/Jasonatafricanow/miband11-personal-terminal.git
cd miband11-personal-terminal
python scripts/demo_agent_closed_loop.py
```

The script synthesizes a 14-day baseline + HRV-drop stress day, boots local protocol-compatible stubs for MR-Mem TrueSpan and Statebar-MCP, and executes real **MCP JSON-RPC 2.0** calls proving: **sleep guardrail block → awake desk-stress alert using recalled memory → cooldown suppression → receipt writeback & recall** (plus `agentSelfApproveBlocked=True`).

Run the full offline Python test suite (`201 passed`):

```bash
cd miband-sync
python -m venv .venv && source .venv/bin/activate   # Windows: .venv\Scripts\activate
pip install -e ".[dev]"
pytest -q
```

---

## Modular Architecture (Every Layer Usable Standalone)

```mermaid
flowchart LR
    Band["Mi Band 11 (Stock FW 4.100.161)<br/>Built-in Lua WatchFace + 4 Wrist Apps"]
    Band <-->|"Direct NAS BT (Open-Source Standalone)<br/>or Android SPPv2 Bridge (android-bridge/)"| NAS["Home NAS Single Source of Truth<br/>web-console (:8788) · ble-daemon · SQLite<br/>Sleep v2.1 · Adaptive SpO2 · DeskCoach · Sports"]
    NAS -->|"3 Orthogonal Tools (JSON-RPC 2.0)"| MCP["miband-mcp<br/>query / memory / intervene"]
    MCP <-->|"Scoped Memory & Purge Rollback"| Mem["MR-Mem TrueSpan + Statebar-MCP"]
    MCP -->|"6-Layer Safety Guardrails"| Band
```

### Standalone Building Blocks

1. **Direct Cloud-Free Bluetooth Transport (`miband-sync/` + `android-bridge/`)**
   - Speaks Mi Band 11 BT Classic SPP Channel 5 (`SPPv2`, `HKDF-SHA256 + AES-128-CCM/CTR`) using your locally extracted 16-byte AuthKey (no reset required).
   - Works out-of-the-box via **`miband-ble-daemon`** on Linux/NAS; when paired with an Android host built on `android-bridge/` (such as [`HomeHub-Android`](https://github.com/Jasonatafricanow/HomeHub-Android)), `miband-ble-daemon` automatically yields into silent `STANDBY` and fails over after 20 min of phone silence.
2. **Sleep Calibration v2.1 & Clinical PSG Validation (`v6_highfreq.py`, `sleep_calibrator.py`)**
   - Extracts hidden `SleepDetails v6` **1 Hz 2-bit wrist motion (`0x00`)** and **beat-to-beat PPG intervals (`0x01`)** — applying 3-stage leave-one-out optical slippage filtering for Mi Band 11's 40 ms optical quantization, cross-file block deduplication & clock alignment, rate-limited HR detrending, stillness + vagal hard gates, sustained pre-wake phone-screen wakeup trimming (with missed-`SCREEN_OFF` deep-sleep guards), and idempotent auto-recalibration when `phone_screen_*` or `v6.bin` telemetry arrives late — with full snapshots and 1-command lossless rollback (`calibrate-sleep --revert <id>`).
   - **Two Distinct Numbers — Kept Strictly Separate** (see [docs/PSG_VALIDATION_REPORT.md](docs/PSG_VALIDATION_REPORT.md)):
     - *Hardware signal ceiling (offline LOSO `GBDT+PV`, **not shipped on NAS**)*: across **305.4 h of clinical PSG** (PhysioNet Walch N=31 + SLPDB N=18 sleep apnea), proves Mi Band 11's 1 Hz 2-bit motion (`κ₄ = 0.399`, matching 50 Hz) and 10 ms IBI (`κ₄ = 0.315`, matching 4 ms ECG within LOSO variance and doubling cardiac-only κ over coarse ~0.2 Hz HR) preserve sleep-staging signal without meaningful quantization loss, and identifies `tw = 0.25–0.50` as the anti-over-smoothing sweet spot.
     - *Why we ship a zero-training physiological engine instead of lab GBDT weights*: applying 8-hour lab Apple Watch weights directly to real 3.5–6 h free-living Mi Band 11 nights suffers severe covariate shift (collapsing a 354 m night to `Deep=6m / REM=0m`). We therefore transfer only the domain-invariant PSG transition matrix + `tw = 0.50` + 1 Hz wake criteria into `sleep_calibrator.py` v2.1.
     - *Zero-training `sleep_calibrator.py` v2.1 under single-modality amputated PSG tests*: because neither public dataset contains **both** wrist motion and beat-to-beat IBI, Walch tests v2.1 *without IBI* (`κ₄ = 0.135`, 2-stage sleep/wake `κ₂ = 0.346`, `>90%` acc), and SLPDB tests v2.1 *without wrist motion* (sleep-only `L/D/R κ = 0.167`, `3×` over v1 with `0` `DEEP↔REM` cross-errors). On real Mi Band 11 nights where both channels + screen-on guards are present, it eliminates stock `<3 h` blank nights and `113 m → 6 m` fake wakefulness.
3. **Dual-Tier Adaptive Blood Oxygen & Zero-Drain Illness Vigilance (`smart_spo2.py`, `daemon.py`)**
   - Stock firmware `4.100.161` only offers `mode=0 (OFF)` vs `mode=2 (ALL_DAY 10-min continuous red LED)`.
   - Our scheduler runs **normal power-saving mode** (`3 h` awake / `2.5 h` sleep, `< 1%/day` drain) and monitors **4 zero-extra-drain physiological signals** every 15 min (nocturnal HR `+5.5 bpm`, HRV `LnRMSSD` suppression, v6 nocturnal breathing rate `+2.0 breaths/min`, and Brage non-mechanical resting/sleep HR residuals). When `≥ 2` signals fire or resting SpO2 is confirmed `≤ 94%`, it auto-escalates to **Elevated/Sick mode** (`60 m` awake / `45 m` sleep), runs one deduplicated 15-min confirmation retest on isolated `≤ 94%` dips, exposes `GET/POST /api/mobile/spo2/{status,mode}`, and guards state persistence with reentrant POSIX `flock` + atomic field-scoped writes.
4. **Governed 3-Tool MCP Server & Proactive Health Agent (`mcp_server.py`, `memory_governance.py`, `intervention_agent.py`)**
   - Deliberately consolidated to **3 orthogonal JSON-RPC 2.0 tools** (`miband.query`, `miband.memory`, `miband.intervene`) to avoid tool-schema attention dilution.
   - Enforces owner-token-gated memory admission (`DRAFT → APPROVED → COMMITTED`, blocking agent self-approval even on loopback), fail-closed physical rollback (`/v1/memory/purge` → `ROLLBACK_PENDING` on failure), tenant-isolated memory scopes, and 6 post-reasoning safety guardrails (sleep, meeting, away/driving, cooldown, daily budget, non-diagnostic) that cannot be bypassed by LLM output.
5. **Multi-Vendor 8-Year Vault, Pro Sports Science & Built-In Wrist Suite**
   - Losslessly merges Garmin Connect / native `.FIT` (incl. 25 Hz IMU), Apple Health `export.zip`, Google `Timeline.json`, and live Mi Band 11 into one deduplicated SQLite vault (`vault_merger.py`, `garmin_fit.py`, `pro_sports.py`, `xiaomi_sports.py`) — covering GAP/NGP, aerobic decoupling (`Pa:Hr`), VDOT, Critical Speed, Coggan PMC + Foster Monotony, 84-day zero-init ACWR, 3-tier Brage residuals, and Kalman-RTS/ZUPT GPS denoising. Full formulas live in [docs/PRO_SPORTS_ALGORITHMS.md](docs/PRO_SPORTS_ALGORITHMS.md).
   - Includes a pure-Python WatchFace V2 compiler + 4 Vela wrist apps (Health Hub, WorkBench, Focus/Stretch, Football), flow-aware `DeskCoach`, and read-only isolated family vaults (`/family`).

---

## Wrist UI Previews (212×520 AMOLED)

| Built-in Personal Health Hub (Hydration ×8, 5s Undo, Diet & Naps) | Built-in Vela Wrist Apps (Light Porcelain UI, 150ms Auto-Close) |
| :---: | :---: |
| ![Personal Health Hub](docs/screenshots/health-hub.png) | ![Vela QuickApps](docs/screenshots/quickapps-companion.png) |

---

## Verification and Honest Boundaries

| Dimension | Verified Evidence | Explicit Limitations |
| :--- | :--- | :--- |
| **Automated Tests** | **`201 passed`** (`miband-sync/tests/`) + Kotlin `android-bridge/` golden vectors + `rpk-shared/` ESM checks | Author-run CI & internal fresh-context AI self-review cycles; **not an external third-party audit** |
| **Clinical PSG Benchmarks** | Reproducible offline LOSO scripts on **49 clinical PSG recordings (305.4 h)** ([Walch](scripts/eval_walch_psg.py) + [SLPDB](scripts/eval_slpdb_psg.py)) | Offline public datasets lack simultaneous wrist motion + beat-to-beat IBI; zero-training `sleep_calibrator.py` is not a clinical PSG replacement |
| **Hardware Scope** | Verified live on physical **Mi Band 11 (`4.100.161`)** + Linux NAS + Android 15 phone | Calibrated specifically for Mi Band 11 (`4.100.161`, N=1 longitudinal tuning); future stock OTA updates could alter undocumented binary layouts |
| **Physical Hardware Limits** | No built-in GNSS/gyro (on-demand phone GPS or planned 10 Hz pod); SpO2 `mode=2` sticky red LED mitigated by dual-side close + `stuck_all_day_guard`; `2 KB` interconnect cap enforced `< 1,750 B` | Clean 48–72 h OTA-free phone-master battery baseline under `v2.5.1` is scheduled next; full mobile HCI companion is open-sourced separately at [`HomeHub-Android`](https://github.com/Jasonatafricanow/HomeHub-Android) |

---

## Repository Map & Deep-Dive Docs

- `miband-sync/` — Python backend (SPPv2 daemon & failover, Sleep v2.1 calibrator, `smart_spo2.py` adaptive blood oxygen, `miband-mcp` 3-tool server & memory governance, 8-year vault merger, `pro_sports.py`, WatchFace V2 compiler, NAS web console `:8788`, `201` pytest tests)
- `android-bridge/` — Zero-dependency pure-Kotlin SPPv2 protocol library (reusable in any Android app)
- `band-{health,workbench,focus,football}-rpk/` & `rpk-shared/` — 4 built-in Vela wrist apps & shared interconnect library
- `scripts/` — `demo_agent_closed_loop.py` · `eval_walch_psg.py` · `eval_slpdb_psg.py` · `render_showcase.py`
- **Deep-Dive Documentation**:
  - [docs/PSG_VALIDATION_REPORT.md](docs/PSG_VALIDATION_REPORT.md) — Dual clinical PSG audit (Walch N=31 + SLPDB N=18 / 305.4 h, hardware ceiling vs zero-training v2.1)
  - [docs/AI_AGENT_CLOSED_LOOP.md](docs/AI_AGENT_CLOSED_LOOP.md) — `miband-mcp` 3-tool contract, MR-Mem admission/purge governance, and 6-layer guardrails
  - [docs/BATTERY_OPTIMIZATION_REPORT.md](docs/BATTERY_OPTIMIZATION_REPORT.md) — Multi-round battery audit & dual-tier adaptive SpO2 architecture
  - [docs/PRO_SPORTS_ALGORITHMS.md](docs/PRO_SPORTS_ALGORITHMS.md) & [docs/PRO_SPORTS_TELEMETRY_ROADMAP.md](docs/PRO_SPORTS_TELEMETRY_ROADMAP.md) — Cross-sport telemetry algorithms & roadmap
  - [docs/LONGITUDINAL_PHYSIOLOGY_CASE_STUDY.md](docs/LONGITUDINAL_PHYSIOLOGY_CASE_STUDY.md) & [docs/REAL_WORLD_MERGE_AND_CALIBRATION_CASES.md](docs/REAL_WORLD_MERGE_AND_CALIBRATION_CASES.md) — Anonymized 8-year empirical case studies & commit traceability
  - [docs/ANDROID_BRIDGE_SPEC.md](docs/ANDROID_BRIDGE_SPEC.md) & [docs/FOOTBALL_POD_HARDWARE_SPEC.md](docs/FOOTBALL_POD_HARDWARE_SPEC.md) — Mobile bridge API / Health Connect v2 spec & Phase 3 Pod spec
  - [DEV_LOG.md](DEV_LOG.md) · [README.zh-CN.md](README.zh-CN.md) — Full 22-stage engineering log & Chinese documentation

---

## Safety, Credits & License

- **AuthKey Recovery**: Factory-resetting or unpairing in Mi Fitness does **not** brick the band — it only rotates the 16-byte AuthKey.
- **Privacy**: All MACs, LAN IPs, device IDs, and sample metrics in this public repo are anonymized placeholders; real credentials stay in local `.env` / restricted key files.
- **Credits**: Bluetooth framing and Protobuf field conventions build on research from [Gadgetbridge](https://codeberg.org/Freeyourgadget/Gadgetbridge) and community WatchFace V2 notes.
- Released under the [MIT License](LICENSE).
