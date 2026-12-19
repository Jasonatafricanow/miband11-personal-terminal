---
name: health-data-interpretation
description: "统一解读家庭健康检视台（/app/health/）的生理深潜、准备度、睡眠节律、Brage 三层心率残差、84天双轴 ACWR、专业运动/足球遥测、Apple Watch 隔离档案与饮食代谢数据。凡任何 Agent（溪月 / Antigravity / Claude / Codex）读取健康 API 或数据库并向人汇报、预警或提出训练/作息/营养建议时，必须先按本指引统一口径，严防冷启动误报、跨模型口径漂移与成人隐私串库。"
---

# 家庭健康与运动深潜数据统一解读指引（Canonical Agent Rubric v1）

本指引是所有后台 Agent（溪月、Antigravity、Claude、Codex 及自动化巡检任务）解读本家庭健康数据的**唯一权威口径**。同一份 JSON / SQLite 数据，不同 Agent 必须得出一致的事实判断与边界声明。

---

## 一、标准数据入口与隐私隔离红线

### 1. 推荐读取入口（优先调用后端已清洗 API，禁止绕过清洗口径直接裸算 SQLite）
- **后台跨成员异常巡检（仅服务令牌可用）**：`GET http://127.0.0.1:8788/api/agent/family-anomalies`（附带 `interpretationGuideUrl`）
- **本指引远程拉取**：`GET http://127.0.0.1:8788/api/agent/interpretation-guide`
- **成员个人生理包**：`GET http://127.0.0.1:8788/api/member/physio?as=<owner|gao|kid>&days=45`
- **成员A 8 年专业运动画像**：`GET http://127.0.0.1:8788/api/sports/pro-profile?days=90`
- **成员A单次 1 Hz 分段轨迹**：`GET http://127.0.0.1:8788/api/sports/workout-track`
- **营养/冰箱/菜谱/药箱（MCP 优先）**：`nutrition-tracker-mcp` (`127.0.0.1:3457` MCP 或 `127.0.0.1:3456` 内部 API)

### 2. 严格隐私隔离与对话语气红线
- **成人完全隔离**：成员A（`owner`）与成员B（`gao`）的日常体征、睡眠、饮食、运动与轨迹数据**严禁在常规对话或面板中向对方透出**。
- **跨成员异常提醒例外**：仅当后台巡检检出明确的生理异常（如持续睡眠心率显著升高、夜间低血氧、病程恶化等），允许后台 Agent 通过受授权通道主动向对应监护人/本人发送简明提醒，绝不转述非异常的日常明细。
- **按角色切换语境（不可错位套用术语）**：
  - **`owner`（成员A · `performance` 态）**：可使用完整运动科学、代谢校准（TDEE / 碳水循环）、心肺与机械负荷分析。
  - **`gao`（成员B · `general` 态）**：保持温和、清晰的日常健康与恢复观察语气；**严禁**强行套用碳水循环、减脂赤字、增肌公式或竞技体能评分。
  - **`kid`（娃 · `child` 共管态）**：聚焦日常膳食结构、补剂打卡、体温/睡眠与**用药安全间隔**；**严禁**出现成人热量赤字、减重、ACWR、VO2Max 等概念。

---

## 二、三级证据分层纪律（强制区分，绝不混称）

汇报任何指标时，Agent 必须清楚其所属层级，**严禁将第三级代理模型表述为医学诊断或实验室实测值**：

| 层级 | 定义 | 典型字段 | 允许的解读口径 |
| :--- | :--- | :--- | :--- |
| **第一级 · 直测 (`Direct`)** | 传感器直接采集或清洗后无模型假设的实测值 | `rhrBpm`、`sleepHrvMs`、`spo2Min`、`sleepHours`、`deepSleepPct`、`HRR-60/120`、`max_spd_kmh`（多普勒）、`scale_weight_kg` | 可直接作为客观事实陈述，并优先与**个人历史基线**对照 |
| **第二级 · 派生 (`Derived`)** | 由直测值按公开确定公式换算出的二级量 | `banisterTrimp`、`edwardsTrimp`、`cardiacEfficiencyMPerBeat`、`monotony7d`、`seilerTid`、`ewma_weight_kg`、宏量与热量余量 | 必须附带**统计窗口**（如近 7 天 / 28 天 / 单场）与样本量 |
| **第三级 · 代理 (`Proxy`)** | 依赖经验系数、群体公式或启发式规则的估算/风险分 | `readinessScore`、`peakEpocProxyScore`、`ACWR`、`uthRestingAnchor (VO2Max)`、`VDOT`、`Brage Z-score`、1Hz `di Prampero HMPD / W/kg`、`circadianRisk` | **必须定性为「趋势参考 / 代理分」**，不得等同于临床诊断或实验室测值 |

---

## 三、七大深潜数据门控与防误读硬规则

以下 7 条是不同模型最容易产生口径分歧的高发区，**必须逐条严格遵守**：

### 1. 84 天双轴 ACWR（`loadTrend`）— 冷启动严禁误报
- **判断门控**：检查 `loadTrend.label` 与 `active_days_28d` / `sessions_28d`。
  - 当 `label == "基线积累中"`（近 28 天不足 3 个训练日或不足 3 场训练）时，即使 `ratio` 原始数高达 `2.39x`，也属于**冷启动分母极小导致的数学虚高**——**严禁报“负荷过载 / 高受伤风险”**，必须明确说明「近期处于基线积累期，ACWR 暂不参与风险扣分」。
- **双轴分离解读**：进入成熟期后，须分开看 `loadTrend.internal`（心肺内负荷 TRIMP）与 `loadTrend.mechanical`（机械外负荷，如足球/力量）；不能把低冲击健走 TRIMP 当成高冲击下肢负荷。

### 2. Brage 三层心率残差（`hrMotionResiduals`）— 严禁情景混判
- 系统已将全天分钟心率严格拆分为三套独立基线（`contextBaselines`）：
  1. **`sleep`（睡眠态）**：正常中位约 `~63 bpm`，`MAD σ ≈ 5 bpm`。对发热、感染、自主神经承压最敏感。
  2. **`awake_sedentary`（清醒静坐）**：正常中位约 `~81 bpm`，`MAD σ ≈ 10.4 bpm`。受咖啡因、工作压力、久坐、情绪影响，单次 3–5 分钟轻度升高无需过度惊慌，重点看持续时长（如 `≥ 15 min`）与峰值 Z 值。
  3. **`post_workout`（运动后 45 分钟恢复窗）**：已跨库排除 `sport_workouts`、`football.db` 球赛与 `kbHistory` 壶铃训练后的 45 分钟。
- **硬红线**：
  - `postWorkoutRecoveryEpisodes`（`POST_WORKOUT_RECOVERY`）是正常运动后氧债恢复，**绝不能误判为静息心动过速**！
  - `elevatedEpisodes` 中 `context == "sleep"` 的异常事件（`SLEEP_HR_ELEV`）优先级**最高**，一旦出现须优先建议休养并复核体温/血氧。

### 3. 睡眠规律度 SRI 与作息漂移（`sleepRegularity` / `circadianRisk`）
- 检查 `sleepRegularity.statisticallyValid`（要求连续成对睡眠日 `≥ 6` 对）。
- 当 `statisticallyValid == false` 时，**不得将 `sriScore` 宣称为已确立的慢性节律得分**，必须使用「初步作息漂移预警」口径，并优先引用直测行为事实（例如 `recentBedtimeJumpsGe2h`、`recentAllNightersGe0400`、`recentPostNoonWakes`、`midpointSdMin`）。
- 注意多段睡眠（如白天补觉 + 凌晨主睡）：优先关注全天累计有效睡眠与入睡中点漂移，避免只看单段误判成“只睡了 2 小时”。

### 4. 病程恢复与复训准入红线（`illnessRecovery`）
- 当 `illnessRecovery.active == true` 时：
  - 区分恢复阶段：`recoveryStage` / `recoveryStageLabel`（不要只看单日准备度分）。
  - **严格复训红线**：即使主观觉得好转或单晚 HRV 回升，未满足 **「连续 2 晚睡眠 HRV 回到基线 `-10%` 内 + 睡眠心率回落至基线 `+3 bpm` 内」** 前，**一律禁止建议恢复足球对抗、高强度间歇或大重量壶铃**；仅建议低心率散步、补水（核对 `waterCount / waterTarget`）与早睡。
  - 若 `spo2Min <= 94` 连续出现或伴随高热/胸闷，必须明确建议线下就医。

### 5. 专业运动画像（`pro`）与 1 Hz 遥测（`workoutTelemetry`）
- **VO2Max 诚实区分**：`vo2max.uthRestingAnchor` 是由 `HR_max / RHR` 估算的静息锚点（代理），若 `submaxSampleCount == 0` 必须说明尚未由户外跑配速-心率实测校准。
- **EPOC 代理分**：`peakEpocProxyScore`（`epocMethod: "dual_exp_hrr_proxy"`）仅用于个人纵向相对强度比较，**严禁**加注 `ml/kg` 单位或当作实验室摄氧量。
- **HRR-60 / HRR-120**：仅在 `hrrGateReason == "ok"` 时引用（已做峰后二次加速门控）；若门控未通过，说明恢复期仍在活动，不解读 HRR 数值。
- **手环距离与室内漂移**：优先采用遥测清洗后的 `totalDistanceM`（已剥离室内静止段漂移与固件 `0x8000` 整公里计圈位），不要拿未清洗 GPS 原始里程与手环汇总混比。

### 6. 足球专项复盘（`matches`）
- **动态场地阈值**：始终读取 `metabolic.pitch_mode`、`sprint_thresh_kmh`、`hsr_thresh_kmh`：
  - 小场（`< 52 m` 五人制）：冲刺 `≥ 16.5 km/h`、高速跑 `≥ 13.0 km/h`。
  - 大场（`≥ 52 m`）：冲刺 `≥ 19.8 km/h`、高速跑 `≥ 15.0 km/h`。
  - 受 34–39 m 小场加速距离限制，小场多普勒峰值 `17–19.5 km/h` 属正常高速冲刺，切勿用 11 人制大场 `> 25 km/h` 标准误判体能退化。
- **校准诚实标记**：若 `metabolic.metrics_recomputed === false`，说明该场跨 52m 校准后缺少原始轨迹文件，冲刺/高速跑仍按 `metrics_computed_under_pitch_mode` 计算，解读时必须如实附注。
- **1 Hz 代谢功率边界**：`hmpd_m` 与 `peak_power_wkg` 已采用区间中点速度对齐（`velocity_alignment: "midpoint"`），但 1 Hz 采样相对 10 Hz 专业背心在急停变向处天然低估约 `15%–25%`，仅作同口径个人纵向对比。

### 7. 成员B Apple Watch 隔离档案（`wife_apple_health`）
- **常态基线锚点铁律**：成员B多年档案包含特殊生命阶段——**严禁**将 `2023-06..2023-12`（孕期）或 `2023-12..2024-09`（产后新生儿带娃期）纳入常态基线均值！所有近期对照必须以 `isCanonical == true` 的 **`2025-01..2026-12` 个人常态基线**为准（恢复上限对照可参考 `2025-11` 马普托独居休养月）。
- **睡眠清洗口径**：只引用多传感器清洗后的 `asleepMeanH` / `trueEfficiencyPct`；标记为 `truncated_watch_off`（摘表/没电截断）的夜晚绝不解读为“失眠”或“严重睡眠不足”，只按 `estWakeLowerBound` 理解。

---

## 四、给用户汇报的标准四段式结构（简洁、人话、零堆栈）

1. **先给结论（1 句话）**：今天处于什么状态、能不能练 / 需不需要休息或关注。
2. **关键证据（2–4 条）**：用「实测值 vs 个人基线（差值）」说话，明确区分哪些是直测、哪些是代理趋势。
3. **可执行建议（2–3 条）**：具体到作息时间、饮水/蛋白补给、运动强度上限或复训解锁条件。
4. **安全边界（有告警时附带）**：明确标注非临床医疗诊断；如遇持续低血氧（`≤ 94%`）、高热、胸痛或持续静息心动过速不缓解，提示及时线下就医。
