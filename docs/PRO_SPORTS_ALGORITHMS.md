# 进阶与专业运动科学算法体系参考（Pro Sports Algorithms Reference）

本文档系统汇总 `miband-sync` 已落地的**全场景专业运动科学算法栈**（覆盖**跑步、越野/徒步、公路骑行、游泳、力量/壶铃/HIIT 与球类对抗**），标明每项算法的学术文献依据、精确公式、所需传感器输入、防造假质控门控与代码入口。

> **核心工程红线（拒绝“伪专业指标”）**：每项算法均设置严格的生理与数据质量门控（如稳态时长、心率区间、坡度范围、防忘停表上限、运动模式匹配）；凡样本不满足模型物理前提时，一律如实返回 `null` 与 `gateReason`，绝不用粗糙猜值凑满仪表盘。

---

## 一、全运动算法总览矩阵

| 算法模块 | 适用运动 | 学术文献 / 行业标准 | 核心输出指标 | 最低传感器输入 | 代码入口 |
| :--- | :--- | :--- | :--- | :--- | :--- |
| **1. 坡度代谢代价、GAP、NGP 与爬升 VAM** | 跑步 / 越野 / 徒步 / 健走 / 骑行 | Minetti et al. (2002) *J Appl Physiol*; TrainingPeaks 30s 4次方 NGP | `gapPaceSecKm`, `ngpPaceSecKm`, `elevationGainM`, `vamMetersPerHour` | 1 Hz 速度 + 气压计/GPS 海拔 | `pro_sports.py`: `minetti_energy_cost`, `compute_gap_and_elevation` |
| **2. 有氧解耦（Pa:Hr）与步态漂移** | 跑步 / 骑行 / 越野 / 健走 | Joe Friel / TrainingPeaks Aerobic Decoupling (`EF1 vs EF2`) | `decouplingPct`, `efFirstHalf`, `efSecondHalf`, `cadenceDriftPct`, `strideDriftPct` | 1 Hz 速度 + 心率（`>=12m` 稳态） | `pro_sports.py`: `compute_aerobic_decoupling` |
| **3. 亚极量 $\text{VO}_2\max$ 与静息基线锚点** | 跑步 / 全人群基线 | ACSM 跑步代谢方程 + Swain et al. (1998) `%HRR ≈ %VO2R`; Uth et al. (2004) | `vo2maxSubmax`, `uthRestingAnchor`, `validWindows` | 1 Hz 户外跑步速度 (`>=8 km/h`) + 心率 + 个人 RHR/HRmax | `pro_sports.py`: `estimate_vo2max_submax_running`, `estimate_vo2max_uth` |
| **4. VDOT 跑力指数、完赛预测与训练配速** | 跑步 / 路跑备赛 | Jack Daniels & Jimmy Gilbert (1979) *Oxygen Power* | `vdot`, 5K/10K/半马/全马预测秒数, `E/M/T/I` 训练配速 | 距离 + 耗时（或单次 1 Hz 最佳持续段） | `pro_sports.py`: `compute_daniels_vdot`, `predict_race_times_from_vdot` |
| **5. 最大平均速度曲线（MMP）与临界速度（CS / $D'$）** | 跑步 / 骑行 / 间歇 / 球类 | Jones & Vanhatalo (2017) 2-Parameter Hyperbolic Critical Speed | `mmpCurve (10s..60m)`, `csMps`, `csPaceSecKm`, `dPrimeM`, `r2` | 1 Hz 连续速度序列 | `pro_sports.py`: `compute_mean_maximal_speed_curve`, `fit_critical_speed` |
| **6. 通用代谢功率 & 公路骑行机械功率（NP/VI）** | 跑步 / 球类 / 间歇 / 骑行 | Di Prampero (2005) & Osgnach (2010); Martin et al. (1998) *J Appl Biomech*; Coggan NP | `avgPowerWkg`, `peakPowerWkg`, `highPowerSec`; `avgPowerW`, `normalizedPowerW`, `variabilityIndex` | 1 Hz 速度 + 加速度 + 坡度 + 体重 | `pro_sports.py`: `compute_metabolic_power_profile`, `estimate_cycling_power` |
| **7. PMC 体能-疲劳模型（CTL/ATL/TSB）与 Foster 单调性/应变** | **全运动跨设备统一** | Banister Impulse-Response / Coggan PMC (`42d/7d`); Foster (1998) Monotony & Strain | `hrTss`, `ctl`, `atl`, `tsb`, `ctlRamp7d`, `peakCtlAllTime`, `monotony7d`, `strain7d` | 历史+实时 `sport_workouts`（自动兼容 8 年合并主库） | `pro_sports.py`: `compute_hr_tss`, `compute_pmc_and_foster` |
| **8. Seiler 3 区间强度分布（TID）与极化指数（PI）** | **全运动周期训练结构** | Stephen Seiler 3-Zone Model; Treff et al. (2019 / 2024) Polarization Index | `z1Pct/z2Pct/z3Pct`, `polarizationIndex`, `classification (polarized/pyramidal/threshold)` | 1 Hz 心率区间或场次均心率 | `pro_sports.py`: `compute_seiler_tid` |
| **9. 1 Hz 基础遥测、GPS 滤波与高频 IMU 去噪底座** | 全运动（含手环 11 / FR935 / 未来 Pod） | Banister TRIMP / Edwards 5-Zone / Firstbeat EPOC / 尾段门控 HRR60 / **默认 10Hz 兼容 Kalman-RTS + 步幅耦合 ZUPT** / 3 档情景分离 Brage 残差 / 84 天零初始化 EWMA ACWR（内外分离）/ 低 $\beta$ Madgwick + 上臂刚体杠杆臂补偿 / Plews `LnRMSSD` / Phillips `SRI` | `banisterTrimp`, `hrr60/120`, `PlayerLoad`, 上臂 6 轴补偿线加速度 (`RMSE 0.37 m/s²`), `SLEEP_HR_ELEV`, `84d ACWR`, `LnRMSSD SWC/CV`, `SRI` | 手环 11 1 Hz v9 / Garmin 25 Hz IMU / 100 Hz 6 轴 Pod | `xiaomi_sports.py`, `imu_denoiser.py`, `garmin_fit.py`, `football_store.py`, `intervention_agent.py` |

---

## 二、核心算法原理与质控门控详述

### 1. Minetti (2002) 坡度代谢代价、GAP、NGP 与 VAM
Garmin Forerunner 935 等专业运动表配备气压高度计，直接给出 1 Hz 连续海拔。直接看表观配速在爬坡/越野/徒步中严重失真，因此引入 Minetti 等人（2002）在 `-45% .. +45%` 坡度区间实测拟合的五次多项式净代谢代价（单位 $\text{J}\cdot\text{kg}^{-1}\cdot\text{m}^{-1}$）：

- **跑步**：$C_r(i) = 155.4 i^5 - 30.4 i^4 - 43.3 i^3 + 46.3 i^2 + 19.5 i + 3.6$（平地基准 $3.6$）
- **徒步 / 健走**：$C_w(i) = 280.5 i^5 - 58.7 i^4 - 76.8 i^3 + 51.9 i^2 + 19.6 i + 2.5$（平地基准 $2.5$）
- **等耗能平地速度（GAP）**：$v_{\text{GAP}} = v \cdot \text{clamp}\left(\frac{C(i)}{C(0)},\ 0.55,\ 4.5\right)$
- **标准化坡度配速（NGP）**：对移动段 $v_{\text{GAP}}$ 做 30 秒滑动均值后取 4 次方均值再开 4 次方根（反映变速/起伏对生理负荷的非线性放大）。
- **抗抖动门控**：海拔先经 5 点中值平滑；坡度必须在连续非暂停段内跨越 `>= 20 m` 水平距离才计算；累计爬升/下降采用 `1.5 m` 滞回迟滞，彻底过滤气压微小波动与 GPS 海拔跳变；`VAM`（爬升速率 `m/h`）仅统计坡度 `>= +3%` 且累计爬升 `>= 10 m`、时长 `>= 60 s` 的真实爬坡段。

### 2. 有氧解耦（`Pa:Hr`）与步态疲劳漂移
用于评估耐力有氧底座是否扎实、是否存在脱水/过热/糖原耗竭：
- **效率因子**：$\text{EF} = \frac{\bar{v}_{\text{GAP}} \times 60}{\overline{\text{HR}}}$（单位：米/次心跳）；
- **解耦率**：$\text{Pa:Hr} = \frac{\text{EF}_1 - \text{EF}_2}{\text{EF}_1} \times 100\%$；
- **判读基准**：`< 5%` 为有氧紧耦合（`aerobic_coupled`，有氧基础扎实）；`5–10%` 为轻度漂移（`mild_drift`）；`> 10%` 为显著解耦（`decoupled`）；
- **质控门控**：要求有效移动时长 `>= 12 分钟`，并自动剔除前 5 分钟（或短程前 15%）热身心率动力学滞后期；同步对比前后半程步频与步幅变化率（`cadenceDriftPct`、`strideDriftPct`）以区分“心肺疲劳”与“下肢神经肌肉掉形”。

### 3. 亚极量 $\text{VO}_2\max$（ACSM + Swain）与 Uth 静息基线
- **静息非运动锚点（Uth et al., 2004）**：$\text{VO}_2\max_{\text{Uth}} = 15.3 \times \frac{\text{HR}_{\max}}{\text{RHR}}$，直接利用合并主库 8 年真实峰值心率与近 14 日静息心率中位数提供客观基线参考。
- **动态亚极量户外跑步 $\text{VO}_2\max$**：
  - 依据 ACSM 跑步代谢方程计算耗氧量：$\text{VO}_2 = 3.5 + 0.2 \cdot v_{\text{m/min}} + 0.9 \cdot v_{\text{m/min}} \cdot i$；
  - 依据 Swain et al. (1998) 实证等价关系 $\% \text{VO}_2\text{R} \approx \% \text{HRR}$，外推：$\text{VO}_2\max = 3.5 + \frac{\text{VO}_2 - 3.5}{\% \text{HRR}}$；
  - **四重质控门控**：仅在 4 分钟连续稳态跑步窗口内生效，且必须同时满足 `速度 >= 8.0 km/h (2.22 m/s)`（ACSM 下界）、`平均坡度绝对值 <= 8%`、`%HRR ∈ [0.60, 0.90]`、窗口内心率变异系数 `CV <= 5.5%`；多窗口取中位数，步行或高间歇停顿自动拒算并返回 `gateReason`。

### 4. Jack Daniels & Gilbert (1979) VDOT 与临界速度（CS / $D'$）
- **VDOT 跑力公式**：
  $$\text{VDOT} = \frac{-4.60 + 0.182258 v + 0.000104 v^2}{0.8 + 0.1894393 e^{-0.012778 t} + 0.2989558 e^{-0.1932605 t}}$$
  并通过二分反演预测 5K / 10K / 半马 / 全马等效完赛时间，以及 Easy / Marathon / Threshold / Interval 训练配速带。
- **最大平均速度曲线（MMP）与 2 参数双曲临界速度（CS / $D'$）**：
  - 在非暂停连续段内用 $O(N)$ 前缀和滑窗扫描 `10s / 30s / 1m / 3m / 5m / 10m / 20m / 30m / 60m` 历史最佳持续配速；
  - 对 `3–30 分钟` 区间内 `>= 3` 个有效极值点拟合线性距离-时间模型 $d(t) = \text{CS} \cdot t + D'$，输出有氧临界速度 `CS`（有氧稳态上限）与无氧做功储备 `D'`（米）及拟合优度 $R^2$。

### 5. 通用代谢功率（Di Prampero / Osgnach）与公路骑行机械功率（Martin 1998）
- **全运动代谢功率**：将纵向加速度与坡度合成为等效坡度 $ES = a / g + i$、等效质量 $EM = \sqrt{1 + ES^2}$，计算瞬时代谢功率 $P_{\text{met}} = C(ES) \cdot EM \cdot v \cdot k_t$（平地/公路 $k_t=1.0$，草地足球 $k_t=1.29$），捕捉变速跑/间歇/球类对抗中被平地配速掩盖的高强度加速能耗（`>= 20 W/kg` 高功率时间与距离）。
- **Martin et al. (1998) 公路骑行估算功率**：
  $$P_{\text{mech}} = \frac{\frac{1}{2}\rho C_d A v^3 + C_{rr} m g v + m g i v + m a v}{\eta_{\text{drive}}}$$
  自动结合主库最新体重与默认车重，输出平均功率、**Coggan 30 秒标准化功率（`NP`）**、功率变异指数（`VI = NP / AP`）与总机械功（`kJ`）。

### 6. Coggan PMC（`CTL` / `ATL` / `TSB`）、Foster 单调性/应变 & Seiler 极化指数
- **`hrTSS` 标定**：将 Banister TRIMP 按“1 小时处于乳酸阈值 `~0.85 HRR` = `100 hrTSS`”归一化，实现跨跑步/骑行/游泳/球类/力量统一记账；单场时长硬上限 `12 小时`、单场 `hrTSS` 硬上限 `450`，彻底免疫“忘停手表 24–33 小时”污染 8 年体能曲线。
- **Banister / Coggan PMC**：
  - 慢性体能负荷 $\text{CTL}_t = \text{CTL}_{t-1} + (\text{TSS}_t - \text{CTL}_{t-1}) / 42$（42 天时间常数）；
  - 急性疲劳负荷 $\text{ATL}_t = \text{ATL}_{t-1} + (\text{TSS}_t - \text{ATL}_{t-1}) / 7$（7 天时间常数）；
  - 竞技状态平衡 $\text{TSB}_t = \text{CTL}_{t-1} - \text{ATL}_{t-1}$ 与 7 天爬坡率 `ctlRamp7d`；自动追溯 8 年全史最高 `peakCtlAllTime` 及其日期。
- **Foster (1998) 周期结构监控**：
  - $\text{Monotony} = \frac{\text{Mean}_{7d}}{\text{SD}_{7d}}$，$\text{Strain} = \text{Sum}_{7d} \times \text{Monotony}$；
  - 当 `Monotony >= 2.0` 时触发 `high_overtraining_risk` 预警（提示缺乏“强弱交替”，上呼吸道感染与过度训练风险显著上升）。
- **Seiler 3 区间 TID 与 Treff (2019 / 2024) 极化指数**：
  - 将 5 区间心率映射至 Seiler 三区间（`Z1 < LT1` = HR Z1+Z2，`Z2 LT1..LT2` = HR Z3，`Z3 > LT2` = HR Z4+Z5）；
  - 计算 $\text{PI} = \log_{10}((z_1 / z_2) \times z_3 \times 100)$（兼容 Treff 2024 零 `Z2` 安全钳位与纯低/纯高强度边界），自动判定 `polarized (PI > 2.0)` / `pyramidal` / `threshold` / `low_intensity_base` / `high_intensity`。

---

## 三、在线接口与数据流集成

| 接口 | 鉴权 | 用途 |
| :--- | :--- | :--- |
| `POST /api/mobile/sports/upload-track` | Owner / Mobile Bearer Token | 上传 Garmin `.FIT`/`.GPX`：原始归档 → ±10 分钟手环 11 运动合拢 → 25 Hz IMU 分析 → 自动运行 `analyze_pro_workout()` 写入 `proMetrics` → 暴露给 Health Connect |
| `GET /api/mobile/sports/pro-profile?days=90` | Owner / Mobile Bearer Token | 拉取个人 8 年统一主库的完整进阶运动画像（`anchors`、`pmc`、`monotony7d/strain7d`、`seilerTid28d/90d`、`vo2max`、`vdot`、`sportMix90d`、`aerobicDecouplingHistory`、`recentProWorkouts`） |
| `GET /api/sports/pro-profile?days=90` | 局域网/本机只读（同 `/api/data`） | 供 NAS 本地看板直读同一份进阶运动画像 |

> 另见：[PRO_SPORTS_TELEMETRY_ROADMAP.md](PRO_SPORTS_TELEMETRY_ROADMAP.md)（四阶段落地路线与摆臂去噪基准实测）、[REAL_WORLD_MERGE_AND_CALIBRATION_CASES.md](REAL_WORLD_MERGE_AND_CALIBRATION_CASES.md)（真实后台合拢/校准实证案例集）与 [FOOTBALL_POD_HARDWARE_SPEC.md](FOOTBALL_POD_HARDWARE_SPEC.md)（Phase 3 便携 10Hz GNSS + 100Hz 6轴运动 Pod 硬件规范）。
