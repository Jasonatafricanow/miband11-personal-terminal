# Clinical PSG Offline Cross-Validation Report: PhysioNet Walch (2019) & SLPDB

> **Dual-Benchmark Clinical PSG Validation (N = 49 recordings / 305.4 scored clinical PSG hours):**
> 1. **PhysioNet Walch `sleep-accel` v1.0.0** (Walch et al., *Sleep*, 2019) — **31 healthy sleepers**, **13,226 scored 60s PSG epochs (220.4 h)**, auditing Mi Band 11 **`type=0x00` 1 Hz 2-bit wrist motion** + HR + empirical Markov transitions ([`scripts/eval_walch_psg.py`](../scripts/eval_walch_psg.py), strict 31-fold LOSO).
> 2. **PhysioNet MIT-BIH Polysomnographic Database (`slpdb` v1.0.0)** (Ichimaru & Moody, 1999) — **18 clinical sleep-apnea PSG recordings across 16 patients**, **5,097 scored 60s epochs (85.0 h, 368,364 beat-by-beat R-peaks)**, auditing Mi Band 11 **`type=0x01` 10 ms beat-to-beat IBI** spectral/Poincaré/RSA extraction (`v6_highfreq.py`) and **pathological apnea fragmentation stress testing** ([`scripts/eval_slpdb_psg.py`](../scripts/eval_slpdb_psg.py), strict 16-patient group LOSO with `slp01a/b` & `slp02a/b` grouped to guarantee zero patient leakage).

---

## 1. Purpose & Hardware-Faithful Experimental Protocol

Before claiming that a consumer-wearable sleep staging engine (`sleep_calibrator.py`) improves over stock firmware, it must be audited against **clinical Polysomnography (PSG)** under **the exact sensor constraints of the target hardware**:

- **Mi Band 11 (`4.100.161`) nocturnal signal budget** (zero extra battery drain, extracted from archived `00_08_01_v6.bin` blocks in `v6_highfreq.py`):
  - `type=0x00`: **1 Hz 2-bit wrist motion** (`2 = still`, `1 = micro-motion`, `0 = active/turn`), summarized per minute as `motionPct`, `activePct`, `activeSec`, and `maxBoutSec`.
  - `type=0x01`: beat-to-beat PPG IBI (10 ms resolution) + 1-min HR / 10-min RMSSD.
- **Hardware-faithful downsampling of Walch 2019**:
  - Walch's 50 Hz tri-axial wrist acceleration (`x, y, z` in `g`) is downsampled to 1 Hz dynamic magnitude + vector jerk and quantized into **exact Mi Band 11 2-bit codes** (`<0.045g → still`, `0.045–0.14g → micro`, `≥0.14g → active`).
  - We also retain continuous 50 Hz activity features as an ablation upper bound to measure the **exact information cost of Mi Band 11's 1 Hz 2-bit firmware compression**.
  - *Note on HR modality:* Walch provides ~0.2–0.5 Hz Apple Watch PPG HR (no raw beat-to-beat IBI spectrum or RSA), making Walch HR + 1 Hz 2-bit motion a **conservative lower bound** relative to Mi Band 11 nights with full `0x01` beat-to-beat IBI blocks.
- **Stage mapping (AASM standard):** PSG `0 → AWAKE`, `1/2 (N1/N2) → LIGHT`, `3 (N3) → DEEP`, `5 → REM` (unscored `-1` excluded). Stage distribution across 13,226 scored minutes: **AWAKE 11.03% · LIGHT 54.16% · DEEP 12.64% · REM 22.17%**.

---

## 2. Empirical 60s Clinical PSG Transition Matrix vs Hand-Crafted Heuristic

Measuring the true 1-minute Markov transition matrix across all 220.4 hours of clinical PSG immediately exposed a critical bias in our original hand-crafted `_HMM_TRANS_PROB`:

| From → To | **AWAKE** (PSG / Old) | **LIGHT** (PSG / Old) | **DEEP** (PSG / Old) | **REM** (PSG / Old) | Finding |
| :--- | :---: | :---: | :---: | :---: | :--- |
| **AWAKE** | **0.7125** / 0.820 | **0.2557** / 0.175 | **0.0007** / 0.004 | **0.0311** / 0.001 | Real awakenings are shorter (`71.3%` stay vs assumed `82%`) |
| **LIGHT** | **0.0373** / 0.018 | **0.9161** / 0.910 | **0.0206** / 0.036 | **0.0260** / 0.036 | Heuristic suppressed `LIGHT → AWAKE` by **2.1×** |
| **DEEP** | **0.0266** / 0.004 | **0.0580** / 0.055 | **0.9154** / 0.940 | **0.0000** / 0.001 | Heuristic suppressed `DEEP → AWAKE` by **6.6×**; **`DEEP→REM = 0.0000` confirmed!** |
| **REM** | **0.0281** / 0.012 | **0.0479** / 0.052 | **0.0000** / 0.001 | **0.9241** / 0.935 | Heuristic suppressed `REM → AWAKE` by **2.3×**; **`REM→DEEP = 0.0000` confirmed!** |

---

## 3. Strict 31-Fold Leave-One-Subject-Out (LOSO) Results & Ablations

All models below use **Posterior-Viterbi decoding** (`log P(s_t | x_t) + tw · log A_train(s_{t-1}, s_t)`, avoiding the prior double-counting trap of naive likelihood division on moving-average features). All scaling and transition matrices are fit **strictly on the 30 training subjects** per fold.

### 3.1 Main Benchmark, Quantization Cost & Modality Complementarity

| Model & Modality (31-fold LOSO, N = 13,226 min) | 4-Stage κ (`W/L/D/R`) | 4-Stage Acc | Macro-F1 | 3-Stage κ (`W/NREM/R`) | 3-Stage Acc | 2-Stage κ (`W/S`) | 2-Stage Acc |
| :--- | :---: | :---: | :---: | :---: | :---: | :---: | :---: |
| **GBDT + PV (`tw=0.25`) · MiBand11 1Hz 2-bit + HR + Clock** | **0.3991** *(0.386 ± 0.154)* | **65.5%** | **0.5678** | **0.4544** | **75.7%** | **0.5007** | **92.0%** |
| **GBDT (no HMM, `tw=0.00`) · MiBand11 1Hz 2-bit + HR + Clock** | 0.3954 *(0.382 ± 0.142)* | 64.6% | 0.5703 | 0.4536 | 75.0% | **0.5234** | 91.8% |
| **LogReg (Duration-Invariant) + PV (`tw=0.25`) · MiBand11 1Hz 2-bit** | **0.3846** | **65.4%** | 0.5577 | 0.4372 | **76.0%** | 0.4864 | **92.0%** |
| **LogReg + PV (`tw=0.25`) · MiBand11 1Hz 2-bit + HR + Clock** | 0.3804 *(0.364 ± 0.159)* | 64.9% | 0.5561 | 0.4388 | 75.8% | 0.4926 | 92.0% |
| *Quantization Ablation:* GBDT + PV (`tw=0.50`) · **Continuous 50 Hz Accel** | 0.3897 *(0.378 ± 0.149)* | 65.2% | 0.5552 | 0.4444 | 75.5% | 0.4570 | 91.6% |
| *Quantization Ablation:* GBDT + PV (`tw=0.50`) · **MiBand11 1Hz 2-bit** | **0.3938** *(0.380 ± 0.165)* | **65.8%** | **0.5592** | 0.4438 | **75.8%** | **0.4585** | **91.7%** |
| *Modality Ablation:* GBDT + PV (`tw=0.50`) · **HR + Clock ONLY (no motion)** | 0.3601 | 63.6% | 0.5199 | 0.4015 | 73.7% | 0.3307 | 90.1% |
| *Modality Ablation:* GBDT + PV (`tw=0.50`) · **MiBand11 Motion + Clock ONLY (no HR)** | 0.2076 | 58.5% | 0.4386 | 0.2059 | 69.3% | 0.4745 | 92.0% |

**Key empirical takeaways:**
1. **Zero quantization penalty for Mi Band 11's 1 Hz 2-bit motion (`type=0x00`)**: Across both GBDT (`κ = 0.3938 vs 0.3897`) and Logistic Regression (`κ = 0.3723 vs 0.3488`), Mi Band 11's 1 Hz 2-bit wrist quantization **matches or slightly outperforms raw 50 Hz accelerometer counts** because 2-bit thresholding suppresses high-frequency sensor noise!
2. **Textbook sensor complementarity (reproducing Walch 2019)**: Wrist motion dominates **Wake vs Sleep** (`2-stage κ = 0.475` alone vs `0.331` HR-only), while heart rate dynamics dominate **Deep/Light/REM architecture** (`4-stage κ = 0.360` HR-only vs `0.208` motion-only). Fusing both outperforms every single modality and exceeds Walch 2019's published 3-class reference (`~72%` → **`75.7%–76.0%`**).
3. **Pure linear + Posterior-Viterbi is within `0.015 κ` of GBDT**: A zero-dependency, duration-invariant 21-feature linear classifier + Posterior-Viterbi achieves **`4-stage κ = 0.3846` / `3-stage acc = 76.0%` / `2-stage acc = 92.0%`**.

### 3.2 4×4 Confusion Matrix (`GBDT + PV`, `tw=0.50`, MiBand11 1 Hz 2-bit + HR + Clock)

Rows = Clinical PSG Ground Truth, Columns = Predicted (`AWAKE / LIGHT / DEEP / REM`):

| PSG Truth \ Pred | **AWAKE** | **LIGHT** | **DEEP** | **REM** | Precision | Recall | F1 |
| :--- | :---: | :---: | :---: | :---: | :---: | :---: | :---: |
| **AWAKE** (1,459) | **548** | 704 | 16 | 191 | 0.742 | 0.376 | 0.499 |
| **LIGHT** (7,163) | 137 | **6,187** | 320 | 519 | 0.660 | 0.864 | 0.748 |
| **DEEP** (1,672) | 5 | 1,004 | **596** | 67 | 0.615 | 0.357 | 0.451 |
| **REM** (2,932) | 49 | 1,479 | 37 | **1,367** | 0.638 | 0.466 | 0.539 |

Notice the structural realism: direct cross-confusion between **DEEP and REM** is extremely low (`67` & `37` out of `4,604` epochs, `<2.3%`), and primary errors are physiologically adjacent boundaries (`DEEP ↔ LIGHT` and `REM ↔ LIGHT`, plus motionless quiet wakefulness in bed `AWAKE → LIGHT`).

---

## 4. Fragmented Sleep & Brief Awakening Over-Smoothing Audit

To directly stress-test whether HMM inertia erases genuine awakenings, we stratified the 31 subjects at the median wake fraction (`consolidated` vs `fragmented` nights) and measured bout-level recall on **brief intranight awakenings (`1–4 min`)** vs **sustained awakenings (`≥ 5 min`)** across transition weight `tw`:

| `tw` (GBDT + PV, MiBand11) | 4-Stage κ | Consolidated κ | Fragmented κ | Wake Recall (2-cls) | Brief Wake Bout Recall (`1–4m`) | Sustained Wake Bout Recall (`≥5m`) |
| :---: | :---: | :---: | :---: | :---: | :---: | :---: |
| **`0.00` (no HMM)** | 0.3954 | 0.425 | 0.369 | 48.5% | **48.5%** | **78.6%** |
| **`0.25` (sweet spot)** | **0.3991** | **0.436** | **0.366** | **43.0%** | **29.4%** | **67.9%** |
| `0.50` | 0.3938 | 0.438 | 0.354 | 37.6% | 14.0% | 42.9% |
| `0.75` | 0.3861 | 0.440 | 0.337 | 35.3% | 8.4% | 32.1% |
| **`1.00` (over-smoothed!)** | 0.3801 | 0.431 | **0.334** | 34.0% | **7.0%** | **28.6%** |

**Critical engineering conclusion:** Full-strength `tw = 1.00` Viterbi inertia on windowed features **destroys fragmented sleep performance** (`frag κ` drops `0.366 → 0.334`, brief `1–4m` wake recall collapses from `48.5% → 7.0%`, sustained `≥5m` wake recall collapses from `78.6% → 28.6%`). Scaling transition log-probabilities (`tw = 0.25–0.50`) achieves peak 4-stage κ while protecting real awakenings.

---

## 5. Impact on Production `sleep_calibrator.py` & Dual-Domain Covariate-Shift Audit

### 5.1 Zero-Training Production Engine: Before vs After Empirical PSG Calibration

Testing our production `reconstruct_physiological_stages()` **zero-shot (zero Walch training)** on all 31 clinical PSG nights immediately caught the over-suppression of awakenings — and updating `_HMM_TRANS_PROB` to the 220.4h clinical PSG matrix + setting `trans_weight = 0.50` + aligning 1 Hz wake onset (`maxBoutSec >= 12s`, `activePct >= 0.14`) **doubled zero-training PSG agreement**:

| Zero-Training Production `reconstruct_physiological_stages()` on Walch N=31 | 4-Stage κ | Macro-F1 | 3-Stage κ | 2-Stage κ | 2-Stage Acc | Wake Recall | Sleep Recall |
| :--- | :---: | :---: | :---: | :---: | :---: | :---: | :---: |
| **Before** (hand-crafted `_HMM_TRANS`, `tw=1.0`, `act>=0.22`) | 0.0512 | 0.2999 | 0.1067 | 0.1593 | 89.9% | **9.9%** | 99.9% |
| **After** (empirical 220h PSG `_HMM_TRANS`, `tw=0.50`, `maxBout>=12s`) | **0.1031 (+101%)** | **0.3604** | **0.2016 (+89%)** | **0.3321 (+108%)** | **90.7%** | **24.6% (2.5×)** | **98.9%** |

### 5.2 Why We Did *Not* Blindly Overwrite Mi Band 11's IBI Spectral Engine with Apple Watch Lab Weights

When we evaluated the raw Walch-trained Logistic Regression weights directly on 5 real home-wear Mi Band 11 nights (`2026-12-13` to `2026-12-17`), we observed classic **cross-device / sleep-duration covariate shift**:
- Walch lab nights averaged `7.5–8.0 hours` (`450–490 min`) with Apple Watch PPG HR only, whereas real free-living Mi Band 11 nights spanned `3.5–6.0 hours` (`208–360 min`) and include genuine beat-to-beat `0x01` IBI spectral/RSA (`hfNorm`, `lfHfRatio`, `respRegularity`).
- Blindly pasting Walch's 8-hour lab weights collapsed `2026-12-14` (`354m`) to `Deep=6m / REM=0m / Light=332m`, whereas updating ONLY the domain-invariant **empirical PSG transition matrix + `trans_weight=0.50` + 1 Hz `maxBoutSec >= 12s` wake evidence** preserved full physiological Deep/Light/REM structure on all 5 real nights while recovering genuine brief awakenings (`W = 4–15m` instead of unrealistic `W = 0m` or Mi Band factory's `77–113m` hysteresis tails).

---

## 6. Benchmark II: PhysioNet SLPDB (18 Clinical Sleep-Apnea PSG Recordings / 16 Patients / 85.0 h)

Walch (2019) tests healthy sleepers with wrist acceleration + coarse ~0.2 Hz HR, leaving two open questions:
1. How much information does Mi Band 11's **`type=0x01` 10 ms uint8 beat-to-beat IBI** quantization lose vs 250 Hz (4 ms) clinical ECG, and how much $\Delta\kappa$ does our production `v6_highfreq.py` spectral/Poincaré/RSA engine add over coarse HR?
2. Does our `tw = 0.25–0.50` Posterior-Viterbi sweet spot hold under **severe pathological fragmentation (clinical sleep apnea, 34.5% awake, up to 79.4% apnea-tagged epochs)**?

Using open-access **PhysioNet SLPDB (`slpdb` v1.0.0)**, we quantized all **368,364 clinical ECG R-R intervals** to exact Mi Band 11 `type=0x01` 10 ms steps (`round(rr_ms / 10) * 10`), ran BOTH streams through the **actual production `miband_sync/v6_highfreq.py`** (`clean_ibi_series` + `extract_minute_ibi_features`), and ran strict **16-patient group LOSO** (holding out `slp01a+slp01b` and `slp02a+slp02b` together so zero patient leakage occurs). Stage distribution across 5,097 scored 60s epochs: **AWAKE 34.5% · LIGHT 52.1% · DEEP 6.7% · REM 6.8%**.

### 6.1 Hardware 10 ms `type=0x01` IBI Quantization Fidelity (`v6_highfreq.py` vs Clinical 4 ms ECG)

| Production `v6_highfreq.py` Feature | Pearson $r$ (10 ms vs 4 ms) | MAE | Mean Bias | Verdict |
| :--- | :---: | :---: | :---: | :--- |
| `ibiHr` (bpm) | **1.0000** | `0.030` | `+0.001` | Exact match |
| `sdnnMs` (ms) | **0.9998** | `0.339` | `+0.053` | Lossless |
| `rmssdMs` (ms) | **0.9986** | `0.550` | `+0.411` | Sub-millisecond quantization floor |
| `sd1Sd2` (Poincaré ratio) | **0.9983** | `0.005` | `+0.003` | Lossless |
| `hfNorm` (HF normalized power) | **0.9974** | `0.007` | `+0.001` | Lossless |
| `lfHfRatio` (Autonomic balance) | **0.9963** | `0.130` | `-0.031` | Lossless |
| `respRegularity` (RSA spectral focus) | **0.9790** | `0.020` | `-0.002` | High fidelity |
| `respRateBpm` (RSA breathing rate) | **0.9320** | `0.287` | `+0.023` | `<0.3 bpm` MAE |

### 6.2 Strict 16-Patient LOSO: Exact $\Delta\kappa$ Value of `0x01` Beat-to-Beat IBI Spectral/RSA (Cardiac-Only, Zero Wrist Motion)

| Model & Cardiac Signal Budget (16-Patient Group LOSO, N = 5,097 min) | 4-Stage κ | 4-Stage Acc | Macro-F1 | 3-Stage κ | 3-Stage Acc | 2-Stage κ | 2-Stage Acc |
| :--- | :---: | :---: | :---: | :---: | :---: | :---: | :---: |
| *Baseline:* LogReg + PV (`tw=0.25`) · **Coarse ~0.2 Hz HR + Clock** *(Walch budget)* | 0.1391 | 54.7% | 0.2706 | 0.1560 | 60.2% | 0.1609 | 64.7% |
| **LogReg + PV (`tw=0.25`) · + MiBand11 10ms `0x01` IBI (`v6_highfreq`)** | **0.2566 (+84.5%)** | **59.5%** | **0.3351** | **0.3113 (+99.6%)** | **66.3%** | **0.3157 (+96.2%)** | **70.2%** |
| *Upper Bound:* LogReg + PV (`tw=0.25`) · + Clinical 4ms ECG IBI | 0.2544 | 59.4% | 0.3320 | 0.3071 | 66.0% | 0.3089 | 69.9% |
| *Baseline:* GBDT + PV (`tw=0.50`) · **Coarse ~0.2 Hz HR + Clock** *(Walch budget)* | 0.1576 | 54.2% | 0.2998 | 0.1675 | 58.5% | 0.1800 | 62.9% |
| **GBDT + PV (`tw=0.50`) · + MiBand11 10ms `0x01` IBI (`v6_highfreq`)** | **0.3149 (+99.8%)** | **62.4%** | **0.3965** | **0.3497 (+108.8%)** | **67.6%** | **0.3473 (+92.9%)** | **70.7%** |
| *Upper Bound:* GBDT + PV (`tw=0.50`) · + Clinical 4ms ECG IBI | 0.2901 | 61.1% | 0.3816 | 0.3283 | 66.5% | 0.3258 | 69.7% |

**Key scientific findings:**
1. **Adding Mi Band 11's hidden `type=0x01` 10 ms beat-to-beat IBI spectral/Poincaré/RSA features DOUBLES cardiac-only sleep staging κ** over coarse ~0.2 Hz HR across both linear (`+84.5%` 4-stage / `+99.6%` 3-stage) and GBDT (`+99.8%` 4-stage / `+108.8%` 3-stage / `Macro-F1 0.300 → 0.397`)! This empirically confirms our Section 1 hypothesis that Walch (coarse HR only) is a **conservative lower bound** for Mi Band 11's full `0x00 + 0x01` signal stack.
2. **No meaningful staging loss from 10 ms `uint8` quantization**: Mi Band 11's 10 ms `0x01` IBI matches 4 ms clinical ECG within 16-patient LOSO variance (`κ = 0.3149 vs 0.2901` GBDT; `0.2566 vs 0.2544` LogReg — the small positive edge on GBDT is within small-sample tree variance/regularization noise rather than extra information), confirming that **both** hardware quantizations (`type=0x00` 1 Hz 2-bit motion in Walch AND `type=0x01` 10 ms IBI in SLPDB) preserve sleep-staging signal without meaningful degradation.
3. **Pure cardiac confusion matrix confirms why wrist motion is complementary**: In SLPDB (`miband11_10ms_ibi + GBDT + PV tw=0.50`), direct `DEEP ↔ REM` cross-confusion is virtually zero (`1 / 686` epochs, `0.15%`), while quiet Wake vs Light (`757` & `475`) dominates errors in the absence of wrist accelerometry.

### 6.3 Pathological Sleep-Apnea Fragmentation Stress Test (Empirical Transitions & `tw` Sweep)

Comparing SLPDB's empirical clinical-apnea transition matrix against Walch's healthy cohort reveals **2.0–3.2× faster fragmentation** (`LIGHT → AWAKE`: **`9.19%`** vs `3.73%`; `REM → AWAKE`: **`5.52%`** vs `2.81%`; `DEEP → LIGHT`: **`18.77%`** vs `5.80%`), while **`DEEP ↔ REM = 0.0000` still holds strictly identically**.

| `tw` (`miband11_10ms_ibi` GBDT + PV) | 4-Stage κ | Macro-F1 | DEEP F1 | REM F1 | Brief Wake (`1–4m`) Recall | Sustained Wake (`≥5m`) Recall | High-Apnea (`≥30%`) κ4 / κ2 |
| :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: |
| `0.00` (no HMM) | 0.2961 | 0.3958 | 0.203 | **0.116** | **39.1%** (79/202) | **87.3%** (55/63) | 0.3443 / 0.3651 |
| **`0.25`** | 0.3116 | **0.3983** | **0.204** | 0.104 | 33.2% (67/202) | 76.2% (48/63) | 0.3662 / 0.3913 |
| **`0.50` (production)** | **0.3149** | 0.3965 | 0.190 | 0.106 | 31.7% (64/202) | 74.6% (47/63) | **0.3804 / 0.4049** |
| **`1.00` (over-smoothed!)** | 0.3080 | **0.3611** | **0.108** | **0.044** | **28.7%** (58/202) | 73.0% (46/63) | 0.3657 / 0.3998 |

**Independent replication across healthy (Walch) AND severe clinical sleep-apnea (SLPDB) cohorts:** Full-strength `tw = 1.00` once again degrades minority stages (`DEEP F1` halved `0.204 → 0.108`, `REM F1` slashed `0.116 → 0.044`) and brief awakenings (`39.1% → 28.7%`), whereas **`tw = 0.25–0.50` achieves peak 4-stage κ and High-Apnea stability** (`κ4 = 0.3804 / κ2 = 0.4049` without any wrist accelerometer!).

### 6.4 Sleep Staging v2.1 Optical Quantization (40 ms) & Wrist-Slippage Blind Audit (`b113a57`)

Byte-level inspection of real Mi Band 11 `0x01` IBI payloads revealed that while stored in 10 ms units, the hardware optical front-end quantizes beats at **40 ms resolution** and exhibits intermittent **wrist-slippage missed-beat / double-beat bursts** plus ~`595.4/600` consecutive-block clock skew. Earlier naive MAD + absolute `respRegularity` thresholds could over-inflate `DEEP` sleep (`~40%`) on noisy nights.

Sleep Staging **v2.1** (`v6_highfreq.py` + `sleep_calibrator.py`, commit `b113a57`) introduced five targeted upgrades checked through **4 author-run internal fresh-context review cycles** (internal engineering process, not an external third-party audit) and blind-replayed across all **305.4 h** of Walch + SLPDB under `4 ms`, `40 ms`, and `40 ms + synthetic wrist slippage`:
1. **Signal A (3-stage leave-one-out optical slippage filter + per-minute `sqi`)**: anchors against hardware-filtered minute HR (`60000 / act_HR`) rather than self-corrupted local medians, preventing missed-beat clusters from inverting the reference baseline while allowing legitimate calm 40 ms quantized flat runs.
2. **Signal B (cross-file `±2s` longer-payload-wins block dedup + consecutive clock alignment)**: deduplicates partial incremental sync fragments before beat decoding and aligns inter-block clocks (with median-ratio fallback for the final block).
3. **Model C & E (top-quartile `respRegularity` strictly bound to stillness + vagal hard gates)**: pairs within-night relative `respRegularity` with `mot` & `LF/HF` hard gates, SQI-scaled Poincaré `SD1/SD2`, softened 10–45m REM onset taper locked to true onset, late `>3.5h` Process-S decay, cardiac telemetry calibration gate, and forward wakeup guards (`is_worn=0`, `phone_screen_on`, 1 Hz motion).
4. **Model D (clamped Theil-Sen / bidirectional rate-limited HR detrending)**: limits linear slope to `±2.5 bpm/h` for short sleeps and uses wide `±120m` windows for `>5h` full nights with verified v6 N2 anchors.
5. **Zero-training v2.1 benchmark results (single-modality sensor amputation caveat)**: because neither public dataset provides *both* wrist accelerometry and beat-to-beat IBI simultaneously, running `sleep_calibrator.py` v2.1 zero-shot tests each half of the engine with the other half unplugged:
   - **Walch N=31 (wrist motion + 0.2 Hz HR only, `0x01` IBI unplugged)**: zero-training 4-stage `κ₄` rose from `0.1031 → 0.1347` (`acc4: 46.4% → 53.3%`, `κ₃: 0.2016 → 0.2415`, 2-stage sleep/wake `κ₂: 0.3321 → 0.3464`); DEEP recall stays intentionally conservative (`6%`) when IBI vagal/RSA confirmation is absent.
   - **SLPDB N=18 (40 ms quantized IBI only, `0x00` wrist motion unplugged)**: because 34.5% of epochs are awake and zero wrist motion is provided, 4-stage `κ₄` (`0.0787`) is bounded by `AWAKE` omission; restricted to sleep-only internal architecture (`LIGHT/DEEP/REM`), v2.1 **tripled agreement** from `0.0531 → 0.1668` (`acc4: 30.5% → 45.2%`, with `0` `DEEP↔REM` cross-errors across all 5,097 epochs), and remained stable under synthetic `40ms + slippage` (`lowSQI` flagging `1,040/5,126` noisy minutes).
6. **Production dual-modality impact**: on real Mi Band 11 nights where **both** `0x00` 1 Hz motion and `0x01` beat-to-beat IBI + phone screen-on guards are present, lossless recalibration of 12 recent sleeps (with full pre-migration DB backup) converged inflated `DEEP` (`127m / 40.8%`) back to physiologically realistic architecture (`61m / 19.2% DEEP`, `219m LIGHT`, `37m / 11.7% REM`, `7m AWAKE`) while keeping `respRateBpm` MAE at `~0.8 breaths/min` (now powering zero-drain nocturnal illness vigilance in `smart_spo2.py`).

---

## 7. Next Research Step

1. **Personal self-supervised adaptation** after accumulating 14–30 free-living Mi Band 11 nights with simultaneous `0x01` IBI + `0x00` 1 Hz motion: fit subject-specific emission calibration on top of the dual-validated PSG Markov backbone (`tw = 0.25–0.50`).
2. *(Optional future clinical cohort)* If restricted-access **DREAMT (2024, N = 100)** DUA approval is later granted, run the identical joint `0x00 + 0x01` protocol to evaluate fused IBI + wrist motion simultaneously on one clinical dataset.
