# 进阶与专业运动数据体系阶段性演进方案（Pro Sports Telemetry Roadmap）

本方案定义「小米手环 11 × 多端专业运动传感器 × NAS 个人数据主权中枢」的**全场景进阶运动遥测架构**，覆盖**跑步、越野/徒步、骑行、游泳、力量/壶铃/HIIT 及球类对抗（足球等作为专项子视图）**，而非局限于单一运动项目。

> **核心原则**：全天候轻感戴手环（零负担守住睡眠/HRV/静息心率基线），进阶训练按需叠加专业采集端（旧 Garmin Forerunner 935 → 未来 10Hz GNSS + 100Hz 6轴便携 Pod），所有设备在 **NAS 单一真相主库（`health_raw.db`）** 无损去重合拢，**一路沉淀长期生理/运动力学模型，一路幂等推送 Google Health Connect**，全程零云端锁定、零重复记账。

---

## 一、三层协同数据架构

```mermaid
flowchart LR
    subgraph Daily["全天候基线层（24×7）"]
        MB["Mi Band 11<br/>睡眠/HRV/RHR/步数/日常心率"]
    end

    subgraph Pro["进阶运动采集层（按需叠加）"]
        G935["Garmin Forerunner 935<br/>1Hz GPS/配速/步频 + 25Hz CIQ IMU<br/>(.FIT via USB / Gadgetbridge BLE)"]
        Pod["Phase 3 便携运动 Pod<br/>10Hz GNSS + 100Hz 6轴 IMU<br/>(腰夹 / 上臂刚体双形态)"]
    end

    subgraph Phone["手机中枢（HomeHub-Android）"]
        App["蓝牙桥 + .FIT/.GPX 自动目录监控/分享导入<br/>SHA-256 防重 + 自动触发双推"]
    end

    subgraph Core["NAS 单一真相主库"]
        DB["health_raw.db<br/>8年三端合并基线 + 实时多设备合拢<br/>原始包只读冷归档 (raw_sports/)"]
        Engine["多运动分析管线<br/>garmin_fit.py · imu_denoiser.py<br/>28d ACWR · LnRMSSD · 力学负荷"]
    end

    HC["Google Health Connect<br/>单条融合运动记录（零双记）"]

    MB -->|"BT Classic SPPv2"| App
    G935 -->|"USB / Gadgetbridge"| App
    Pod -.->|"BLE 5.0 2M PHY"| App
    App -->|"POST /api/mobile/sports/upload-track"| DB
    DB --> Engine
    DB -->|"Health Export v2 (含7日回看)"| App
    App -->|"clientRecordId 幂等更新"| HC
```

### 数据主权与去重铁律
1. **原始包只读冷归档**：所有历史导出包（Garmin Connect / 原机 `.FIT` / Apple Health `export.zip`）与实时上传的原始 `.FIT`/`.GPX` 均按只读文件原样留档（`raw_sports/`），分析与合并全部基于统一主库 `health_raw.db`，随时可重算回溯。
2. **三端历史基线无损合并（`vault_merger.py`）**：
   - 自动清洗云端残缺导致的“幽灵空天”（有零散卡路里但无步数/心率）、非手表端重复同步的睡眠与 `Connect` 搬运副本；
   - 原机 `.FIT` 与云端摘要同场互补（补齐高采样轨迹、步频、极速与最高心率），双戴重叠日按“穿戴完整度”自动仲裁；
   - 历史合并行统一标记 `source LIKE 'archive_%'`，严格隔离于实时 Health Connect 增量同步与日常 Webhook，确保绝不倒灌旧数据，同时为 **8 年历史最高心率（真实生理上限）与长期有氧趋势** 提供可靠基线。
3. **实时多设备同场合拢（`ingest_garmin_fit_upload`）**：
   - 运动时同戴小米手环 11 与专业表/Pod，上传 `.FIT` 后自动检索前后 **±10 分钟** 内的手环运动记录，**原地合并为同一条记录**（`source = 'merged_garmin935_miband11'`，复用同一 `start_ts_ms` 与 Health Connect `clientRecordId`）；
   - 若专业表佩戴于衣物外/上臂无光学心率，自动从 `health_raw.db` 回填手环 11 同时间段心率曲线；
   - 合并完成后手机立即触发 Health Connect 增量同步，Google Health 侧自动以更高版本号原地覆盖升级，杜绝“同一场运动记两笔”。

---

## 二、腕部 / 上臂 / 腰部 IMU 摆臂去噪下限实测结论

为了明确“旧表软件折腾能做到什么上限、什么时候必须上专用硬件 Pod”，本项目在真实多部位 50 Hz 公开开源数据集（**MHEALTH N=10 腕/胸同步** + **RealWorld HAR 50 Hz 上臂/前臂/腰部/胸部同步跑跳**）上完成了四组离线基准测试，并在 `miband_sync/imu_denoiser.py` 中落地了对应算法：

| 传感器位点与算法方案 | 相对躯干/腰部真值 RMSE (`m/s²`) | 波形相关系数 `r` | 瞬时峰值误差 | 工程结论 |
| :--- | :---: | :---: | :---: | :--- |
| **单手腕 3 轴（常规滤波 / 步频陷波）** | `~6.80`（含向心偏置） | `0.932`（宏观负荷） | 偏高 | 跑步摆臂引入显著向心加速度直流偏置；**适合算宏观机械负荷（`PlayerLoad`）**，不适合抓单次起步/急停加速度峰值 |
| **双臂反相标量平均** | 无法抵消向心项 | — | 失真 | 向心加速度 $\omega^2 r$ 为偶对称，左右臂同号相加，标量平均反而叠加噪声 |
| **双臂反相 3D 矢量融合** | `6.20`（较单腕降 `65%`） | 中高 | 中等 | 显著削弱一阶摆臂分量，但需双臂严格时间对齐且仍弱于单侧上臂方案 |
| **单侧上臂 3 轴（无陀螺仪）** | `4.16` | 较高 | 中等 | 跳过肘关节二次摆动，但仍残留肩关节旋转向心分量 |
| **单侧上臂 6 轴 + 刚体杠杆臂补偿**（`lever_arm_compensate` + 低 $\beta$ Madgwick） | **`0.37`** | **`0.936`** | **`5.6%`** | **关键突破**：上臂为单一刚性肱骨，利用陀螺仪扣除旋转向心+切向分量后，精度**直接追平腰部真值（`0.38 m/s²`, `r=0.934`, `8.0%`）** |

### Garmin Forerunner 935 实机硬件与软件边界
- **固件/破解边界**：Forerunner 935 无公开 Bootloader 解锁或第三方定制固件；虽然主板含物理陀螺仪，但原厂固件与 Connect IQ 均封锁了第三方读取陀螺仪接口。
- **可控最大挖掘能力**：
  - 通过 USB 侧载自研最小化 Connect IQ 录制应用（`.PRG` 放入 `GARMIN/APPS/`），可开启 **`SensorLogger` 25 Hz 3 轴加速度 + 1 Hz 多星 GPS + 外接 BLE 心率（支持订阅小米手环 11 `0x180D` 心率广播）+ HRV**，直接写入标准 `.FIT`（`mesg 165`）；
  - 运动后无需经过 Garmin Connect 云端：既可通过 **USB 数据线**直接拷贝原机 `.FIT`，也可在手机侧通过 **Gadgetbridge（0.90+）纯离线 BLE 拉取 `.FIT`** 到本地目录，再由 `HomeHub-Android` 自动扫描合拢（**硬红线**：严禁在 Gadgetbridge 中重复绑定小米手环 11，避免与中枢蓝牙桥抢占 RFCOMM 通道 5）。

---

## 三、四阶段落地路线（Phase 0 → Phase 3）

### Phase 0：底座上线、专业算法栈与手机一键双推闭环（✅ 已完成并上线）
- **后端核心模块**（`miband-sync/miband_sync/`，算法细节与公式见 [PRO_SPORTS_ALGORITHMS.md](PRO_SPORTS_ALGORITHMS.md)）：
  - `garmin_fit.py`：零依赖纯 Python `.FIT` 解码器（CRC-16 校验、1 Hz GPS/心率/速度/步频/HRV、25 Hz CIQ `SensorLogger` 高频加速度与开发者字段）；
  - `imu_denoiser.py`：零相位双二阶滤波、自适应步频谐波陷波、低 $\beta$（`0.02`）姿态解算、`lever_arm_compensate()` 上臂刚体杠杆臂补偿、双臂反相滞后对齐、`PlayerLoad` 机械负荷；
  - `pro_sports.py`：全场景专业运动科学算法引擎（Minetti 2002 GAP/NGP/VAM、Joe Friel `Pa:Hr` 有氧解耦与步态漂移、ACSM+Swain 亚极量 $\text{VO}_2\max$ 与 Uth 静息基线、Jack Daniels VDOT 跑力与完赛预测、MMP 与 2 参数临界速度 CS/$D'$、Di Prampero 通用代谢功率与 Martin 1998 公路骑行机械功率/NP、Coggan PMC `CTL 42d/ATL 7d/TSB` + Foster 1998 单调性/应变 + Seiler 3 区间 TID & Treff 极化指数），已接入 `POST /api/mobile/sports/upload-track` 自动回写及 `GET /api/mobile/sports/pro-profile`（`GET /api/sports/pro-profile`）全史画像接口；
  - `vault_merger.py`：三端历史库无损去重合并器（含完整审计表 `vault_merge_audit`）；
  - `POST /api/mobile/sports/upload-track`（及 Web 控制台 `.FIT`/`.GPX` 自动识别上传）：单次上传完成归档 → 合并手环 11 → 25 Hz IMU 分析 → 全运动进阶指标计算 → 自动场景识别 → 暴露给 Health Connect。
- **手机端闭环**（`HomeHub-Android v1.5.15`）：
  - 新增「**进阶运动合拢（.FIT / .GPX）**」卡片：支持绑定 SAF 自动目录（如 Gadgetbridge 导出文件夹）、手动选文件导入，以及从任意文件管理器/App 直接「**分享 → 中枢**」；
  - SHA-256 本地防重 + `HealthConnectSyncWorker` 30 分钟后台静默扫描；每次成功合拢后**立即触发 Health Connect 增量同步**，实现“一路入 NAS 主库，一路推 Google Health Connect”。

### Phase 1：旧表原机数据打捞与 25 Hz 实场标定（⏳ 数据线到货即执行）
1. **原机存储全量抢救**：数据线到货后挂载 FR935 USB 存储（`GARMIN/ACTIVITY/`、`GARMIN/MONITOR/`），执行幂等导入，核验并补全官网导出包可能遗漏的原始场次与细节字段；
2. **25 Hz 上臂 vs 手腕实测**：将自研极简 CIQ 25 Hz 录制器侧载进 FR935，在同一场跑步与变向冲刺训练中对比：
   - 手腕 25 Hz vs 上臂弹性带 25 Hz 的真实信噪比；
   - 同步验证 FR935 通过 BLE 订阅小米手环 11 心率广播的稳定性（高耗电可接受，仅运动时开启）；
3. **确定个人运动传感器长期分工**：评估 FR935 25 Hz 3 轴 + 1 Hz GPS 是否已满足当前跑步/球类/综合训练需求，或触发 Phase 3 定制 10 Hz GNSS + 100 Hz 6 轴运动 Pod。

### Phase 2：全场景进阶运动可视化看板（🔜 下一迭代）
核心算法层（`pro_sports.py`）与数据接口（`/api/sports/pro-profile`）已在 Phase 0 提前上线，Phase 2 聚焦在 NAS Web 端补齐**多运动通用可视化看板**（不再以足球作为唯一主入口，足球保留为专项战术子视图）：
- **全局体能与周期监控面板**：直接渲染 8 年 + 近 90 天 **Coggan PMC（CTL/ATL/TSB）曲线**、**Foster 7 日单调性/应变风险条**、**Seiler 3 区间极化分布环图**与 28 天 ACWR / 7 天 `LnRMSSD` 恢复联动；
- **分运动专项卡片**：
  - **跑步 / 越野 / 徒步**：展示 Minetti GAP/NGP、`Pa:Hr` 有氧解耦曲线、步频/步幅漂移、亚极量 $\text{VO}_2\max$ 与 VDOT/临界速度预测；
  - **骑行**：展示 Martin 估算机械功率、30s `NP`/`VI`、爬升 `VAM` 与心率区间分布；
  - **力量 / 壶铃 / HIIT**：展示训练容量、爆发加速度峰值与组间 `HRR60` 恢复率；
  - **球类对抗（足球等专项子视图）**：保留自动球场几何识别、卫星图平行矫正热力图、高代谢功率时间、急加速/急减速次数与燃尽指数。

### Phase 3：自研 10Hz GNSS + 100Hz 6轴专业运动 Pod（📦 硬件按需演进）
详细 BOM、电路堆叠与 BLE GATT 协议见 **[专业运动 Pod 硬件方案书](FOOTBALL_POD_HARDWARE_SPEC.md)**：
- **核心硬件**：`nRF52840 + u-blox MAX-M10S (10Hz 多星) + ICM-42688-P (100Hz ±16g 6轴) + W25Q128JV (16MB Flash)`；
- **双形态无感佩戴**：既可夹后腰（直接获取躯干重心真值），也可绑上臂（自动启用 `lever_arm_compensate()` 刚体杠杆臂补偿，摆脱紧身衣束缚）；
- **BLE `0x180D` 心率直连订阅**：运动时由 Pod 作为 BLE Central 直接监听小米手环 11 或心率带标准心率广播，原生写入 `FPOD v2` 容器；
- **完全复用现有管道**：手机一键拉取 `.fpod` → 上传 NAS 合拢 → 自动推送 Google Health Connect。

---

## 四、验收标准与后续检查点

| 阶段 | 核心验收指标 |
| :--- | :--- |
| **Phase 0（已上线）** | 1. NAS 统一主库三端零重复且 `archive_*` 零误推 Health Connect；<br>2. 手机导入 `.FIT`/`.GPX` 自动与同场手环 11 合并，Google Health 仅显示 1 条融合运动记录；<br>3. 全量单元测试 + 隐私扫描 0 命中。 |
| **Phase 1（数据线到货）** | 1. 完成 FR935 原机目录全量扫描与增量补录；<br>2. 拿到至少 2 场真实 25 Hz `mesg 165` 实测 `.FIT`，完成上臂/手腕摆臂去噪实机标定。 |
| **Phase 2（进阶看板）** | 跑步/骑行/力量/球类四类运动均具备专属进阶指标卡片，并统一汇入 28 天负荷与恢复看板。 |
| **Phase 3（可选硬件）** | V0.1 原型实场采集 10Hz GNSS + 100Hz 6轴数据，验证 `FPOD v2` 无线同步与 `lever_arm_compensate()` 实机误差 `< 0.5 m/s²`。 |
