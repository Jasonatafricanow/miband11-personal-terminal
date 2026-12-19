# 8-Year Multi-Vendor Longitudinal Physiology Case Study: Why Local-First Wearable Ownership Matters

> **中文导读 / Executive Summary:** 本文基于作者本人 **2018–2026 年跨三代穿戴硬件（Garmin FR935 → Apple Watch Ultra → Xiaomi Smart Band 11）的 8 年脱敏纵向体征档案**（累计 2,300+ 个监测日、270+ 万条传感器样本、421 条跨平台 GPS 轨迹），从实证角度回答一个核心架构命题：**为什么连续记录个人生理机能极其关键，以及为什么必须用本地私有化边缘管线（如本仓库的 Mi Band 11 + NAS 架构）替代封闭厂商云。**
>
> *Privacy & Redaction Notice:* All personally identifiable information (names, exact birthdates, raw geographic coordinates, city/venue names, device nicknames, and family-member records) has been strictly redacted. Body-mass shifts are reported as relative deltas (`Δ kg` / `%`), while physiological rates (`RHR`, `HRV`, `SpO2`, `VO2Max`, sleep hours) represent genuine anonymized N=1 empirical measurements.

---

## 1. The 8-Year Empirical Curve (`2018–2026`, Three Hardware Eras)

Tracking a single individual across 8 years (`2018-10 → 2026-12`) reveals something no single-week fitness dashboard can show: **cardiorespiratory fitness is highly elastic in both directions**, and macro-scale physiological drift happens slowly over years — until a sudden lifestyle shock or structured training block flips every biomarker in tandem.

```mermaid
xychart-beta
    title "8-Year Resting Heart Rate (RHR, bpm) Trajectory Across 3 Wearables (Anonymized N=1)"
    x-axis ["18H2", "19H2", "20H2", "21H2", "22H2", "23H2", "24Q1", "24-06*", "25-05", "25-08", "26-12"]
    y-axis "Resting Heart Rate (bpm)" 50 --> 76
    line [56.7, 56.0, 58.2, 61.2, 64.2, 70.2, 67.5, 57.9, 57.2, 68.6, 56.0]
```
<sub><em>*24-06 marks the peak of a 16-week structured stair-climber + core + football reconditioning block (`-9.6 bpm RHR`), followed by rapid 3-month detraining in mid-2025 (`+11.4 bpm RHR`) and local-first recovery tracking in 2026-12 on Mi Band 11.</em></sub>

### Five Distinct Physiological Eras

| Era | Hardware & Pipeline | RHR (bpm) | HRV SDNN (ms) | SpO2 (%) | VO2Max (Vendor Scale) | Relative Mass Shift | Activity & Sleep Profile |
| :--- | :--- | :---: | :---: | :---: | :---: | :---: | :--- |
| **Era 1: Endurance Peak** (`2018–2019`) | Garmin FR935 (Cloud Export) | **56.0–56.7** (`minHR 48.6`) | — | — | **48.5–53.6** (peak `56.0`) | Baseline (`0%`) | `7,000–8,200` steps/d · high cycling/running volume · `7.39–7.54 h` sleep (`00:49–01:40` onset) |
| **Era 2: Multi-Year Detraining** (`2020–2023H1`) | Garmin FR935 | `57.4 → 64.2` (`+8 bpm`) | — | — | `44.8–47.4` | Gradual drift (`+18%` to `+22%`) | Steps fell to `2,264/d` trough (`2022H1`) · onset drifted to `02:40` · sleep held `7.11–7.34 h` |
| **Era 3: Peak Load & Circadian Stress** (`2023H2–2024Q1`) | Apple Watch Ultra (Partial iCloud) | **67.0–71.8** (8-yr high) | `35.2–40.4` (trough) | `92.8–94.8%` | `27.8–32.5` *(Apple scale)* | Peak (`+24%` vs Era 1) | Cross-timezone schedule + late onset (`03:10` med) · watchOS raw `4.58 h` → de-truncated `5.89 h` |
| **Era 4: 16-Week Reconditioning** (`2024-04 → 2024-07`) | Apple Watch Ultra | **`67.5 → 57.9`** (**`-9.6 bpm`**) | **`39.7 → 50.8`** (**`+28.0%`**) | **`93.8 → 96.4%`** (**`+2.6 pp`**) | **`27.8 → 38.0`** (**`+36.7%`**) | **`-7.4 kg` (`-10.0%`)** in 100 days | `66` stair-climber (`47.4h`, avg `145` / max `186 bpm`) + `22` core + small-sided football (`max 197 bpm`) |
| **Era 5: Fast Detraining → Local-First Reboot** (`2025-05..08` → `2026-12`) | AWU → **Mi Band 11 + NAS** | **`57.2 → 68.6`** (`+11.4` in 90d) → `54–58` (quiet days) | **`60.8 → 40.4`** (`-33%` in 90d) → 10ms IBI `RMSSD` | `95.7 → 93.5%` → `95–96%` | `34.9 → 30.9` | Partial rebound (`+5%`), then stabilized | Rebuilding on local-first NAS pipeline (`10ms IBI`, `1Hz` motion, HMM sleep, 7d `LnRMSSD`, 14d `SRI`) |

---

## 2. Three High-Signal Physiological Findings (Only Visible with Longitudinal Data)

### Finding A: Synchronized Multi-System Reversal in 100 Days (`2024-03 → 2024-07`)

```mermaid
xychart-beta
    title "16-Week Structured Reconditioning Cascade (2024-03 to 2024-07)"
    x-axis ["24-03 (Pre)", "24-04 (M1)", "24-05 (M2)", "24-06 (M3)", "24-07 (M4)"]
    y-axis "RHR (bpm) / HRV (ms)" 35 --> 72
    line [67.5, 66.2, 58.4, 57.9, 60.4]
    line [39.7, 40.6, 44.5, 48.9, 50.8]
```
<sub><em>Top series: monthly mean Resting Heart Rate (bpm, lower is better). Bottom series: monthly median HRV SDNN (ms, higher is better).</em></sub>

- **Cardiovascular remodeling**: Once aerobic training volume crossed `11–25 h/month` (predominantly Zone 3–4 stair climbing + small-sided football), RHR dropped **`9.6 bpm`** within 8 weeks while median HRV SDNN climbed **`+28%`** (`39.7 → 50.8 ms`) and Apple-estimated VO2Max jumped **`+10.2`** (`27.8 → 38.0`).
- **Nocturnal oxygenation tracks body-mass & ventilatory load**: Mean nocturnal `SpO2` climbed monotonically from **`93.8%` → `94.2%` → `95.5%` → `96.0%` → `96.4%`** (`+2.6 percentage points`) as body mass fell `10.0%` — and fell right back (`95.7% → 93.5%`) during the 2025 detraining rebound. Without multi-year tracking, a single-month reading of `93.8%` vs `96.4%` would look like random sensor variance rather than a systematic physiological response.
- **Overreaching ceiling warning**: During the heaviest training months (`2024-05` `40` workouts / `24.7 h`; `2024-06` `23` workouts / `17.9 h`), de-truncated sleep dipped to `5.39 h → 4.65 h`; HRV only broke past `50 ms` once sleep rebounded to `6.68 h` in July — confirming why training load must be coupled to sleep recovery rather than tracked in isolation.

### Finding B: High-Elasticity Detraining Happens Faster Than Expected (`2025-05 → 2025-08`)
- Between May and August 2025 (a 90-day drop in structured aerobic volume), **all four cardiovascular markers regressed simultaneously**:
  - `RHR`: **`57.2 → 62.3 → 68.5 → 68.6 bpm` (`+11.4 bpm`)**
  - `HRV SDNN`: **`60.8 → 48.5 → 40.4 ms` (`-33.6%`)**
  - `SpO2`: **`95.7% → 93.5%` (`-2.2 pp`)**
  - `VO2Max`: **`34.9 → 30.9`**
- **Takeaway for personal monitoring**: For a high-elasticity responder, 8–12 weeks of sedentary desk focus + late sleep is enough to erase months of conditioning. Passive "check the app once a quarter" fails; continuous baseline monitoring with automated rolling thresholds (`7d LnRMSSD + SWC/CV` and `14d SRI`) is required to catch drift in week 2 rather than month 4.

### Finding C: Two Single-Lead ECG Audits (`512 Hz`, Lead I)
- Both archived smartwatch ECG strips (`2024-01`, `2024-06`) confirmed normal **Sinus Rhythm** with zero arrhythmia flags, providing a clean cardiac baseline alongside the `197–199 bpm` peak athletic HR observed in running and small-sided football.

---

## 3. Four Structural Failures of Vendor Health Clouds (Proven Empirically)

Migrating 8 years of personal data across Garmin, Apple, and Xiaomi exposed **four systemic failure modes** that directly motivated building `miband11-personal-terminal`:

### Failure 1: Silent Cloud Sync Truncation ("Swiss-Cheese Data Loss")
- In a real `449.5 MB` Apple Health iCloud export (`1,048,434` records), **two massive multi-month voids** (`10 months` and `9 months`) appeared alongside an isolated single synced day floating in the middle of an empty 10-month gap.
- Even worse, **high-frequency 5-second optical HR streams** (which the watch *only* activates during an active Workout session — e.g., `232` samples in `19.3 min`) were present in the export while the corresponding **`<Workout>` and `<WorkoutRoute>` GPX entities were completely missing** (`Workouts = 0` across entire quarters).
- **Root cause**: Vendor cloud health syncs download record types asynchronously in non-chronological chunks with **no cryptographic manifest (`manifest.sha256`), no completeness checksum, and no user-facing integrity error**. If you sell or reset a watch before verifying every table, silent partial sync looks identical to "you stopped exercising."

### Failure 2: Black-Box Algorithm Regressions & Schedule Cutoff Artifacts
- **watchOS 10 Sleep Schedule Hard-Cutoff**: Auditing `222` Apple Watch nights against concurrent 5-minute HR and StepCount bins revealed that **`25.3%` of nights ended abruptly within a 30-minute window (`08:10–08:40`)** when the Sleep Focus alarm ended — and **`55.9%` (`124/222`) of nights showed active on-wrist sleeping HR + zero steps continuing after watchOS stopped recording** (mean missed sleep **`+108 min/night`**). Raw vendor reports falsely showed **`4.58 h/night`**, whereas strict HR+step de-truncation restored true sleep to **`5.67 h/night`**.
- **Cross-Generation Metric Drift**: Switching from watchOS 10 to watchOS 11 silently removed `InBed` logging, breaking naive `Asleep / InBed` sleep efficiency comparisons across years unless recalculated from watch-only `Asleep / (Asleep + WASO)`.
- **Cross-Timezone Wall-Clock Flattening**: Exporting health archives converts historical timestamps into the exporting phone's current offset (`+0800`), making `UTC+2` overseas sleep appear as `06:00 → 15:00` daytime naps unless each night is restored from official `<MetadataEntry key="HKTimeZone">` metadata (and cross-checked against solar `TimeInDaylight` hours).

### Failure 3: Vendor Scale Lock-In & Zero Cross-Platform Transfer
- Garmin reported `VO2Max = 45–56` while Apple Watch reported `VO2Max = 28–38` on the exact same individual — incompatible proprietary scales locked inside mutually hostile formats (`.fit`, `450 MB XML`, `.bin`).
- Every time you switch hardware ecosystems, your **personal baseline resets to zero**, forcing you to choose between paying an ecosystem tax forever or losing years of longitudinal context.

### Failure 4: Semantic Misclassification of Multi-Sport Behavior
- Because legacy watches lacked dedicated small-sided football profiles, real 5-a-side matches were logged under generic `Running`, burying high-intensity sprint/HR sessions (`avg 169–178 bpm`, `max 197 bpm`, `20.8 km/h` max speed) inside ordinary run logs.
- Applying open **geometric pitch classification** (`miband_sync/geo_calibration.py: classify_pitch_football_track`) — combining bounding box (`≤ 145 m`), central-ellipse interior fill (`≥ 22%`), sharp `≥ 100°` heading reversal rate (`≥ 15%`), and path-to-diagonal tortuosity (`≥ 10×`) — cleanly separated genuine small-sided football (`30–35%` center fill, `25–60%` reversals, `40–105×` tortuosity) from hollow 400 m track / neighborhood loops (`1–16%` center fill, `0–1.4%` reversals).

---

## 4. How `miband11-personal-terminal` Solves All Four by Design

```mermaid
flowchart TB
    subgraph Legacy["Historical Multi-Vendor Imports (Lossless Archives)"]
        G["Garmin .fit / Connect (2018-2023)"]
        A["Apple Health export.zip (2023-2025)<br/>Auto HKTimeZone + HR/Step De-truncation + Pitch Classifier"]
        T["Google Timeline.json / GPX / KML"]
    end

    subgraph Live["Live Local-First Edge Telemetry (2026+)"]
        MB["$30 Mi Band 11 (Stock FW 4.100.161)<br/>10ms IBI · 1Hz Motion · 1Hz Workout HR/Stride"]
        BR["Headless Android SPPv2 Bridge<br/>30d Local Raw .bin Vault + Connected-GPS"]
        MB <-->|"BT Classic SPP Ch5"| BR
    end

    subgraph NAS["Self-Hosted NAS Single Source of Truth (Zero Vendor Cloud)"]
        VAULT["Immutable Raw Vault + SHA-256 Manifests<br/>raw_bin/*.bin · SQLite PRAGMA integrity_check"]
        ENG["Auditable, Reversible Algorithms<br/>HMM+Viterbi Sleep · 7d LnRMSSD · 14d SRI · Pitch Heatmap"]
        ISO["Physically Isolated Family Vaults<br/>Separate Directory · SQLite mode=ro · 0 Cross-Contamination"]
        MCP["3-Tool MCP Server + Governed MR-Mem<br/>Owner-Approved Proposals + Physical /purge Rollback"]
    end

    G --> VAULT
    A --> VAULT
    T --> VAULT
    BR --> VAULT
    VAULT --> ENG --> MCP
```

| Vendor Cloud Failure | Local-First Architecture Fix in This Repo | Verification Artifact |
| :--- | :--- | :--- |
| **Silent cloud sync truncation** | Immutable raw `.bin` vault on phone (30d) + NAS permanent storage + **`manifest.sha256`** & `PRAGMA integrity_check` on every archive | `BandLocalRawVault`, `scripts/import_apple_health.py` |
| **Black-box sleep / timezone distortions** | Raw `10ms IBI` + `1Hz` motion preserved forever; open Borbély HMM+Viterbi calibrator with **1-command lossless rollback** (`--revert`); automatic `HKTimeZone` per-night local-clock restoration | `v6_highfreq.py`, `sleep_calibrator.py`, [PSG_VALIDATION_REPORT.md](PSG_VALIDATION_REPORT.md) |
| **Cross-vendor baseline lock-in** | Hardware-agnostic NAS SQLite schemas unifying historical Garmin/Apple exports with live `$30` Mi Band 11 streams + optional read-only member-isolated family vaults (`mode=ro`, `/family`) | `family_vault.py`, `web_console.py`, `import_apple_health.py` |
| **Hidden multi-sport semantics** | Open geometric pitch detector (`centerFillPct` + `reversalPct` + `tortuosity`) + 2D PCA satellite pitch projection & heatmap engine | `geo_calibration.py`, `football_store.py` |
| **Unverified AI memory pollution** | 3-tool MCP server (`miband-mcp v2.2.0`) + owner-token-gated `DRAFT → APPROVED → COMMITTED` governance + physical `/v1/memory/purge` rollback + 6-layer guardrails | `mcp_server.py`, `memory_governance.py`, [AI_AGENT_CLOSED_LOOP.md](AI_AGENT_CLOSED_LOOP.md) |

---

## 5. Key Takeaway

A `$30` stock wearable coupled with an open, raw-preserving NAS pipeline beats a `$800` closed-cloud ecosystem on the single property that matters most over a 10-to-30-year healthspan: **continuous, auditable, cryptographically verified custody of your own physiological truth**.

Hardware generations come and go every 2–4 years. Your resting heart rate, vagal tone, sleep architecture, and training-response curves belong to **you** — not to whichever cloud subscription you happened to pay in 2023.

> **Further Empirical Evidence:** For anonymized before/after reconciliation tables of the real 3-device 8-year lossless merge (`vault_merger.py`), production Mi Band 11 sleep dehysteresis/HMM/IBI calibration nights, Connected-GPS ZUPT ablation, multi-site arm-swing denoising benchmarks, and exact cross-repo commit traceability, see **[REAL_WORLD_MERGE_AND_CALIBRATION_CASES.md](REAL_WORLD_MERGE_AND_CALIBRATION_CASES.md)**.
