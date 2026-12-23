# 小米手环 11 去云端个人终端 — 完整开发与踩坑日志

> 本文档完整记录从零接管 **Xiaomi Smart Band 11（`miwear.watch.q66cn` / 固件 `4.100.161`）** 到演进至 **项目主版本 `v2.5.1`（2026-12-24，全 23 个开发阶段，当前 `main` 全量单测 `201 passed`）** 的全周期迭代、硬核踩坑全景复盘与后续路线（所有个人隐私标识已脱敏；各历史阶段标注的单测数为对应历史节点快照）。
>
> **版本口径说明**：
> - **项目与后端主版本**：`v1.0.0 → v1.6.x`（NAS 蓝牙与腕端闭环）→ `v2.0.0`（手机无头 SPPv2 接管与 7 源时间轴）→ `v2.1.0`（AI Agent / MR-Mem 准入回滚治理闭环与工程清债）→ `v2.2.0`（Health Connect 全链路加固、MCP 3 工具收束、高频生理校准引擎、双基准临床 PSG 验证与 Phone ⇄ NAS 自动接力）→ `v2.3.0`（8 年跨端纵向档案、家庭只读隔离看板、地理标定与健康同步生产级加固）→ `v2.4.0`（三端 8 年主库无损去重合并、Garmin `.FIT`/25 Hz IMU 融合与摆臂去噪基准、全场景专业运动科学算法栈 `pro_sports.py` 与 `中枢 v1.5.15` 双推闭环）→ `v2.5.0`（睡眠分期算法 v2.1、运动 v3 双表合拢加固、双档自适应血氧调度与零耗电 4 信号生病预警、`中枢 v1.5.16` 单调时钟本地血氧防泄漏与有序拆链）→ **`v2.5.1`**（多用户 HMAC RBAC 临床看板与原生 MCP 解读指南、安全加固与代码信息密度反熵棘轮、醒前持续亮屏前裁与晚到 `phone_screen`/`v6.bin` 自动重算、深专注 `0x1A` 解析与回笼觉续睡解锁）
> - **子组件版本**：MCP 协议服务端 **`miband-mcp v2.3.0`**；Android 宿主端 **`中枢 v1.5.16`**；腕端表盘 **`个人中枢 v4.16`**；快应用 **`个人健康 v0.5.13` / `WorkBench v0.1.10` / `专注起身 v0.2.13` / `足球状态 v0.2.1`**。

---

## 一、核心目标与运行拓扑

- **核心诉求**：脱离强制账号绑定、交互臃肿的官方「小米运动健康」，在**零小米云端**前提下，以**极低存在感**持续采集高粒度睡眠与体征数据写入家庭 NAS，并把高频自用的个人健康（饮食/菜谱/补剂/睡眠）与个人任务中枢（WorkBench）搬到 212×520 跑道屏上。
- **典型部署环境**：
  - 手环：Xiaomi Smart Band 11（`M2616B1`，固件 `4.100.161`，212×520 跑道屏，上下半圆 `R=106`）
  - 家庭 NAS：Linux + BlueZ `hci0`（书房近距离常连，`<0.7s` 无感重连）
  - 外出兜底：Android 手机 + F-Droid Gadgetbridge `2026.11.1`（离线采集与 DB 导入 fallback）

---

## 二、全周期开发与迭代时间线

### 版本与 23 阶段快速索引（单测基线为各历史节点快照）

| 阶段 | 项目版本 | 日期 | 核心里程碑 | 单测基线 |
| :--- | :--- | :--- | :--- | :--- |
| **Phase 0–8** | `v0.1 – v1.0.0` | 2026-12-12 | 本地免登录提取 AuthKey、NAS SPP Ch5 加密建链、双 Vela 快应用、`WatchFace V2` 纯 Python 编译器上线 | — |
| **阶段九–十** | `v1.1.0 – v1.2.0` | 2026-12-13 | 代码级审计加固、足球竞技状态模块（快应用 + GPX 5 维 + NAS 瓷白看板）与硬件边界调研 | `35 passed` |
| **阶段十一–十二** | `v1.3.0 – v1.3.4` | 2026-12-14 ~ 15 | 饮食/运动换算、自适应主睡眠周期、常驻喝水 ×8 与 5× 深度续航/性能大优化 | — |
| **阶段十三–十五** | `v1.4.0 – v1.5.4` | 2026-12-15 | 4 态活动分类器、`DeskCoach` 办公护航、隐身全天 HRV 压力与真机 16s 3 轴 20Hz 拉伸/壶铃标定 | — |
| **阶段十六** | `v1.6.0 – v1.6.2` | 2026-12-16 | 旗舰视觉与原生应用折叠、智能静息血氧开窗、2KB RPK 硬预算、10 文件分页安全 ACK、表盘 `v4.16` 距睡计时 | `56 passed` |
| **阶段十七** | `v1.7.0 → v2.0.0` | 2026-12-16 | Android 纯 Kotlin `android-bridge` SPPv2 接管并退役 Gadgetbridge、Health Connect v2 + 睡眠 HRV + 原生「呼吸」正念拆包、7 源全天时间轴与血氧粘滞排障 | `80 passed` |
| **阶段十八** | `v2.1.0` | 2026-12-16 | AI Agent 主动干预闭环、MR-Mem 准入/物理 `/v1/memory/purge` 回滚治理、全仓工程清债（`http_utils`/`web_console`/`rpk-shared`）、久坐防静默与 `desk_break` 微活动切分 | `93 passed` |
| **阶段十九** | `v2.2.0` | 2026-12-17 | 睡眠分期防覆写 & 手机 `中枢 v1.4.15–v1.5.11`、**`miband-mcp v2.2.0` 3 正交工具**、**双基准临床 PSG（Walch N=31 + SLPDB N=18）离线 LOSO 验证**、`TYPE_SPORTS` 1 Hz `Details v9` + ZUPT GPS 去噪、Phone ⇄ NAS 自动接力、昼夜节律三层护栏与本地卫星轨迹标定引擎 | `125 passed` |
| **阶段二十** | `v2.3.0` | 2026-12-18 | 混合地理语义标定 + KML/GeoJSON 多边形边界、家庭成员只读隔离看板 (`/family`)、Google 时间轴 & Apple Health（自动 `HKTimeZone` 还原）流式导入、8 年纵向生理实证案例报告、球场几何自动识别、多维遥测精修与只读病后恢复追踪、非环回鉴权 fail-closed 安全加固、SQLite 句柄/补剂幂等/DailySummary 零翻滚与哨兵边界/`readinessScore` 碎片化与节律扣分加固 | `145 passed` |
| **阶段二十一** | `v2.4.0` | 2026-12-19 | `TYPE_SPORTS` v9 全面升级（步行模式慢跑 GPS 保真、`中枢 v1.5.14` Scoped WakeLock 与增量跳过、12 项审计 Bug 清零 + 默认 10 Hz Kalman-RTS / 1 Hz 心率融 GPX / 84d EWMA ACWR / 3 档 Brage 残差）、**三端 8 年历史库无损去重合并（`vault_merger.py`）与实盘上线**、**Garmin `.FIT` / 25 Hz CIQ IMU 解码（`garmin_fit.py`）与多部位摆臂去噪下限实测 / 上臂刚体杠杆臂补偿突破（`imu_denoiser.py`）**、**全场景专业运动科学算法栈（`pro_sports.py`：GAP/NGP/VAM、`Pa:Hr` 解耦、亚极量 $\text{VO}_2\max$、VDOT、CS/$D'$、骑行功率/NP、Coggan PMC + Foster 单调性/应变、Seiler TID/PI）**与 **`中枢 v1.5.15` `.FIT`/`.GPX` 自动目录/分享合拢双推 NAS & Health Connect** | `162 passed` |
| **阶段二十二** | `v2.5.0` | 2026-12-19 ~ 20 | **睡眠分期算法 v2.1**（`b113a57`：40ms 光学滑移 SQI 清洗 / 跨文件 `±2s` 块去重与时钟对齐 / 限斜率去趋势心率 / 迷走与静止硬门控 / 12 场真实夜间睡眠无损重算）、**运动 v3 双表合拢与后置打磨**（`e253e8e` / `ee8d74b`）、**双档自适应 `SmartSpo2Scheduler` + 零耗电 4 信号生病预警**（`smart_spo2.py` / `2a6ebca`：日常 3h/2.5h、预警/生病 60m/45m、单次低血氧 15m 防死循环复测、手动开关 API 与重入 POSIX `flock` 原子锁）及 **`中枢 v1.5.16` 单调时钟本地血氧自关 + 重连强关 + 有序拆链防泄漏**（`fc6d495` / `b00e03c`） | `185 passed` |
| **阶段二十三** | **`v2.5.1`** | **2026-12-21 ~ 24** | 多用户 HMAC RBAC 临床看板与原生 `health://guide/interpretation` MCP 指南、安全与 CI 最小权限加固（`ec8a60f` / `2159ac1`）、**代码信息密度脱水与反熵棘轮**（`33428d2` → `a6d2768`：拆分 `mobile_timeline`/`football_geo`、Ruff 单调基线锁至 `726` + 模块 LOC 棘轮）、**醒前持续卧床亮屏前裁与晚到 `phone_screen`/`v6.bin` 幂等自动重算**（`a2b2ac6`）及 **深专注 `0x1A`（`deep_focus`）解析与 `algo_calibrated` 回笼觉续睡解锁**（`5235fa3`） | **`201 passed`** |

---

### Phase 0：本地免登录接管基线
- 纯本地免登录提取 32 位 AuthKey 并做好离线备份，在不重置手环、不解绑前提下卸载官方 `com.mi.health`。
- 通过 F-Droid Gadgetbridge 完成初次加密连通与蓝牙/通知权限授齐，确立「书房 NAS 蓝牙直连为主、外出手机 Gadgetbridge 为兜底」的双轨方案。

### Phase 1：NAS 蓝牙直连与静默健康数据管道（`miband-sync`）
1. **协议勘探与加密握手**：
   - 发现手环 11 在 BLE GATT 鉴权阶段返回 `type=1, subtype=16`；参照 Gadgetbridge `MiBand10/11Coordinator` 切换至 **BT Classic SPP RFCOMM Channel 5**（`0x1101`）。
   - 在 NAS BlueZ 完成永久 `Pair / Bond / Trust / WakeAllowed`，实现 `<0.7s` 秒级无感重连。
   - 纯 Python 实现 `XiaomiSppPacketV1` 探测 → `XiaomiSppPacketV2`（`0xA5A5` + CRC-16/ARC）→ `XiaomiAuthService`（HKDF-SHA256 + AES-128-CCM/CTR）及零依赖 Protobuf2 编解码。
2. **双层静默采集与防清队列保护**：
   - 落地 `miband-ble-daemon.service`（每 300s 静默同步），默认 `ack_on_device=False` 避免清除手环本地原始队列。
   - Layer 1 原始 `.bin` 归档（`raw_bin/`）+ SQLite 结构化存储（`health_raw.db`）；Layer 2 幂等推送下游健康 Webhook，并保留 Gadgetbridge DB/ZIP 导入接口。

### Phase 2：免手机 OTA 通道 + 双定制 Vela 快应用（`.rpk`）
1. **打通免手机 OTA 与 `@system.interconnect` 握手**：
   - 实现 `XiaomiDataUploadService`（`type=22` + `CHANNEL_DATA=2` 12KB 分片与 CRC-32），支持 NAS 直接将 `.rpk` 与 `.face` 推送安装到手环。
   - 补齐 `wear_thirdparty_app.proto`（`type=20`）握手：`subtype=6 (REQUEST_PHONE_APP_STATUS)` → `subtype=7 (SYNC_PHONE_APP_STATUS=CONNECTED)`，彻底解决快应用「主机离线」。
2. **双快应用演进**：
   - **`个人健康`（`com.jason.healthband` `v0.1 → v0.3.4`，code=8）**：5 页面适配 212×520 跑道屏（饮食 / 菜谱 / 补剂一键打卡 / 睡眠体征），写 `wf_data.txt` 桥接表盘并自动冲刷离线打卡队列 `wf_pending_dose.txt`；`v0.3.3` 修复跨页 `conn=null`；`v0.3.4` 接入 `@system.app` 支持 `autoClose` 450ms 自动退回表盘与 `updated_seq` 版本号。
   - **`WorkBench`（`com.jason.workbench` `v0.1.0 → v0.1.7`，code=8）**：对接本地 WorkBench API 与只读 SQLite，置顶展示精简提炼后的「待我处理」拍板项、NOW 焦点与高优待办；`v0.1.4` 根除跨页假离线并落地真实拍板选项；`v0.1.6` 导出完整任务详情字段；`v0.1.7` 接入 `@system.app` 450ms 自动退回与 `updated_seq`。

### Phase 3：纯 Python WatchFace V2 编译器与「个人中枢」表盘全周期迭代（`v1.0 → v4.2`）
- 确认手环 11 原厂启动器不开放第三方 `.rpk` 桌面小组件，遂复刻 WatchFace V2（`0x5AA53412`）无签名格式为纯 Python 编译器 `watchface_builder.py`，并用探针表盘 `LuaProbe11` 实机验证手环 11 原生支持 **Lua + LVGL + MiSans + `dataman` + 触控 + 读取快应用沙箱目录（`FS OK #03`）**。

| 版本 | WatchFace ID | 关键演进 |
|---|---|---|
| **v1.0** | `167299100` | 首版双卡片中枢跑通；暴露字偏小、空间未充分利用。 |
| **v2.0** | `167299102` | 放大字号至 `20–62px`；暴露黑底像开发板、健康页静态、WorkBench 需严格优先「待我处理」。 |
| **v3.0** | `167299103` | 4× 超采样 PNG 极光玻璃背景 + WorkBench 严格「待我处理」优先（红警/静谧态切换）+ 健康 3 页签交互中枢（补剂点按勾选、饮食营养条与菜谱翻页、睡眠与 4 宫格实时传感器）。 |
| **v3.1** | `167299104` | 重构为浅色**「晨雾瓷白」**陶瓷磨砂日间风格（含表盘选择器高清预览图）。 |
| **v3.2** | `167299105` | 新增按中英文视觉宽度逐字换行的 `wrap_utf8` + 裁切容器，根治中文冲出圆角边框。 |
| **v3.3** | `167299106` | 打通表盘内直接交互：待我页内置拍板/驳回/暂缓，可做页支持设 NOW / 完成 / 推迟并写入 `wf_pending_wb.txt`。 |
| **v3.4–v3.5** | `167299107`–`108` | 实机探测手环 11 表盘 Lua 全局 API（`navigator`、`activity`、`topic`、`dataman`、`vibrator`、`screen`），实锤无法从表盘跳转第三方 `.rpk`，随即清理探测代码。 |
| **v3.6** | `167299109` | 小屏防误触重排：主操作全宽整行，次操作拉宽中缝，底部栏留足 45px 呼吸空间。 |
| **v3.7–v3.8** | `167299110`–`111` | 任务模块升级为「列表 → 全文详情页」（支持再次点击详情卡片返回列表）、`设为 NOW` 真实置顶列表 #1、去除冗余提示文字。 |
| **v3.9** | `167299112` | `< 返回表盘` 放大至 `164×44` 下移至 `y=34`，改用 `EVENT.PRESSED` + `clear_flag(EVENT_BUBBLE)` 彻底解决顶部点击无响应。 |
| **v4.0** | `167299113` | 满屏利用 212×520 上下圆弧：顶弧内嵌二级页实时小钟，底弧内嵌同步/体征/任务计数印章。 |
| **v4.1** | `167299114` | 修复菜谱 `• (U+2022)` 缺字错位（改 `· U+00B7` + `18px` `wrap_utf8`），配合后端完成补剂去重。 |
| **v4.2** | `167299115` | 修复「待我为空时设置新 NOW 不顶替首页」：本地状态迁入可写快应用目录 + `updated_seq` 版本对账 + 返回表盘强制 `render_home()` + 首页深蓝 `★ 当前 NOW / 置顶` 视觉 + 详情按钮全切无冒泡即时响应。 |

### Phase 4：数据链路精修与 `SleepDetails v6` 逆向破译
- **补剂去重**：`band_bridge.py` 合并补剂计划与常备药箱时按 `medicationId` 与规范化名称/别名去重。
- **小米手环 11 `SleepDetails v6` 破译**：
  - 对比手环同步的真实 13.7KB `*_00_08_01_v6.bin` 原始样本，定位 v6 的 **3 字节位图头** + **24B 扩展头** + 流式 `fb fa fc ff` 数据包，过滤掉 `len != 13` 的多片中间 `type=16` 遥测记录，精准提取最终睡眠总时长/深睡/浅睡/REM/清醒汇总与 `type=17` 全部分期（总分期分钟数与入睡—醒来跨度 100% 比特级吻合），补齐单元测试（19/19 通过）。

### Phase 5：变化驱动自动同步（0.45s 静默退回表盘）
- 实机测试确认：直接推 `RPK_MESSAGE` 不会唤醒后台挂起的快应用，而 `RPK_LAUNCH` 可在 ~0.7s 内唤醒快应用完成双向同步。
- NAS 守护进程新增每 60s 哈希比对 + `auto_push_state.json` 持久化 + 3 分钟冷却：仅当健康或 WorkBench 数据真正变化时唤醒对应快应用并下发 `autoClose: true`，快应用写完 `wf_data.txt` 并冲刷完离线队列后延迟 `450ms` 自动 `app.terminate()` 退回表盘；用户手动打开快应用绝不触发自动关闭。

---

## 三、踩过的坑与工程解法全景复盘（16 个硬核实机坑）

### A. 蓝牙协议与连接层
| # | 踩坑现象 | 根因定位 | 最终解法 |
|---|---|---|---|
| 1 | BLE GATT 鉴权失败返回 `type=1, subtype=16` | 手环 10/11 主数据通道改走 BT Classic SPP，BLE GATT 不开放完整 MiWear 会话 | 切换 **BT Classic SPP RFCOMM Channel 5** + BlueZ 永久 `Pair/Trust/WakeAllowed` |
| 2 | 停守护进程后紧接 OTA 偶发 `ConnectionAbortedError: [Errno 103]` | BlueZ 释放 RFCOMM socket 需要 2~4 秒冷却，立即重连撞上拆链竞态 | 停守护进程后固定 `sleep 4` + 3 次退避重试 |
| 3 | 担心同步拉取导致手环本地原始队列被清空 | 协议发 `FETCH_ACK` 会清理手环未同步标记 | 默认 `ack_on_device=False` 只读拉取，所有 `.bin` 原样归档 `raw_bin/` |

### B. 健康二进制解析与业务聚合层
| # | 踩坑现象 | 根因定位 | 最终解法 |
|---|---|---|---|
| 4 | 昨晚睡眠未同步，`sleep_sessions=0` | 原始包已落盘，但手环 11 升级为 **`SleepDetails v6`**（3B 位图头 + 24B 扩展头 + 中间 `len=26/39` 分片），旧解析器仅支持 `v1..v5` | 逆向补齐 v6 解析，过滤 `len != 13` 中间包并保留最终最大汇总与最新分期，补齐单测并支持历史 `.bin` 回填 |
| 5 | 补剂打卡重复显示同一补剂 | 计划补剂与药箱列表合并时未按 `medicationId` 与别名去重 | `band_bridge.py` 增加 `medicationId` + 规范化别名去重 |
| 6 | 待我处理文案过长、手腕上难以快速决策 | 完整审批/长文本直接透传至 212px 窄屏 | `workbench_bridge.py` 增加手腕精简提炼引擎（短标题 + 一句核心卡点 + 自动提取 `推荐：` + 真实拍板按钮） |

### C. Vela 快应用与通信层
| # | 踩坑现象 | 根因定位 | 最终解法 |
|---|---|---|---|
| 7 | 快应用首页在线，进二级页点击操作却报「主机离线」 | `aiot-toolkit` webpack 按 `.ux` 页面隔离打包，二级页拿到独立的 `store.js` 副本导致 `conn = null` | 改为 `globalThis` 跨页单例 + `ensureConn()` + `router.push params` + `@system.storage` 兜底 |
| 8 | 早期快应用全程提示「主机离线」 | NAS 未响应手环发来的 `type=20 subtype=6 (REQUEST_PHONE_APP_STATUS)` | 开启 `auto_accept_rpk=True`，自动回复 `subtype=7 (CONNECTED=1)` |
| 9 | 表盘不会自动同步 NAS 新数据；直接发 `RPK_MESSAGE` 无响应 | Lua 表盘无蓝牙 API，只能读快应用写的 `wf_data.txt`；快应用在后台被系统挂起不收直接消息 | 落地**变化触发 `RPK_LAUNCH` + `autoClose: true` + `450ms` `app.terminate()`**，并加 `1.2s` 请求去重与 3 分钟冷却 |

### D. 表盘沙盒、LVGL 渲染与小屏交互层
| # | 踩坑现象 | 根因定位 | 最终解法 |
|---|---|---|---|
| 10 | 原生桌面小组件不能挂第三方 App，表盘也无法跳转快应用 | 固件 `4.100.161` 启动器锁死原生卡片；实机探测 Lua 运行时证实无第三方 `.rpk` 跳转接口 | 把高频交互直接内置进 Lua 表盘二级视图（补剂打卡、腕上拍板、任务详情与设 NOW） |
| 11 | WorkBench 中文标题冲出圆角卡片边界 | Vela LVGL 对无空格长中文默认不换行 | 实现按中英文视觉宽度逐字换行的 `wrap_utf8()` + 独立透明裁切容器 |
| 12 | 顶部 `< 返回表盘` 经常点击无反应 | 按钮过于贴顶（`y=20`）被系统顶部下拉手势拦截，且 `EVENT.CLICKED` + 冒泡易丢失 | 放大至 `164×44` 下移至 `y=34`，改用 `EVENT.PRESSED` + `clear_flag(EVENT_BUBBLE)` |
| 13 | 菜谱中 `•` 符号导致显示异常/错位 | 内置 `MiSans` 字体对 `• (U+2022)` 渲染异常且单行高度不足 | 改用标准中点 `· (U+00B7)` + `18px` `wrap_utf8` 双行容器 |
| 14 | 212×520 跑道屏上下圆弧大片空白，视觉像开发板 | 早期黑底纯矩形布局未贴合 `R=106` 圆弧几何 | 4× 超采样重渲染浅色「晨雾瓷白」PNG，顶部放日期与实时小钟，底部放同步/体征/任务印章 |

### E. 状态持久化与跨端同步层
| # | 踩坑现象 | 根因定位 | 最终解法 |
|---|---|---|---|
| 15 | 「待我」为空时设新 `NOW`，返回表盘首页未顶替 | ① 本地状态写在 `/data/` 根目录存在写权限/重载丢失风险；② `local_now_title` 无条件压过 `w_data.now_title` 导致跨端修改被旧缓存遮盖；③ 返回首页未强制 `render_home()` 且按钮为 `CLICKED` | ① 迁至已验证可写的 `/data/quickapp/files/com.jason.workbench/wf_wb_local.txt`；② 快应用写入 `updated_seq`，表盘按版本号自动淘汰旧本地覆盖；③ `show_view(0)` 强制 `render_home()` + 按钮全切 `make_instant_btn` + 深蓝 `★ 当前 NOW / 置顶` 样式 |
| 16 | Lua 局部函数前向引用陷阱（审查拦截） | 顶部返回按钮回调在 `local function render_home()` 声明之前调用，会落入全局 `nil` 导致返回失效 | 提前 `local render_home` 前向声明，统一在 `show_view(0)` 内安全刷新 |


---

## 阶段九：v1.1.0 代码级审计与稳定性加固（2026-12-13）

基于外部代码审计意见，集中修补了 4 类工程可靠性与语义隐患，并将测试矩阵由 19 项扩充至 29 项：

1. **睡眠数据语义修复（`aggregator.py` / `xiaomi_health.py` / `band_bridge.py`）**：
   - 修复无分期白天午睡拉低当日 `deepSleepPct` 的分母污染问题（深睡占比改为仅以有分期覆盖的睡眠时长作分母），并为每段睡眠标记 `kind`（`main` / `nap`）；
   - 新增多源重叠睡眠会话去重合并（5 分钟内起止或 ≥50% 重叠时优先保留有完整分期的记录），防止 `SleepDetails` / `SleepStages` / Gadgetbridge 重复累加；
   - `SleepDetails v6` 扫描器增加 `hdr_len` / 时间戳边界 / 分期一致性校验，防御内联 HR/SpO2 噪声中的伪 `fb fa fc ff` 魔数与损坏汇总包。
2. **Daemon 状态机抽离与竞态加固（`daemon.py` / `cli.py`）**：
   - 将变化驱动自动推送逻辑抽离为可单测的 `AutoPushCoordinator` + `AutoPushStateStore`；
   - `autoClose` 窗口从 15s 收紧至 6s，且任何交互式用户命令（`log_dose` / `wb_action` / `wb_decision`）立即取消挂起的 `autoClose`，彻底消除手动打开 App 被误关竞态；
   - `launch_rpk` 失败改为 30s 短退避（不锁 180s 冷却），双 App 同时变化时自动串行续推，`auto_push_state.json` 改为 `tmp + os.replace` 原子落盘。
3. **协议帧同步与 OTA NACK 重传（`xiaomi_v2.py`）**：
   - 修复 `V2StreamDecoder` 丢弃跨 chunk 拆分的尾部 `0xA5` 前导字节缺陷，增加超长伪包长（`>64512`）与 CRC 错包安全重同步；
   - OTA 分片上传支持按精确 `seq` 校验 ACK、`PACKET_TYPE_NACK` 触发最多 3 次重传、断连立即中止；明确文档与代码传输边界（生产仅走 BT Classic SPP Ch5，无 BLE→SPP 隐式回退）。
4. **安全与部署边界收口（`miwear_ble.py` / `deploy/` / `compose.yaml`）**：
   - 新增 `authkey.txt` POSIX 权限检查（宽于 `0600` 告警）与 HTTP 非 loopback 无 Token `401` fail-closed 单测；
   - 补齐宿主机 `systemd` 服务与启动脚本模板（`deploy/miband-ble-daemon.service.example` / `deploy/run-daemon.sh.example`），明确拆分 Docker `serve` 与宿主机 `ble-daemon` 边界。

---

## 阶段十：v1.2.0 足球竞技状态模块（手环快应用 + NAS 瓷白看板 + 实机卡点记录，2026-12-13）

面向个人业余足球训练与复盘场景，落地了独立快应用 `com.jason.football`（`足球状态 v0.2.0`）与零额外依赖的晨雾瓷白浅色局域网看板（`miband-sync football-web --port 8788`）：

1. **手环端 `足球状态 v0.2.0`（`band-football-rpk/`）**：
   - 采用晨雾瓷白浅色模式（`#eef4f1` / `#ffffff` / `#059669`）与无重叠 3 段 Flex 布局（顶部弧区无位移动态 Toast、中部核心视图、底部弧区低频工具胶囊），短页面禁用 `<scroll>` 防误拖，详页使用 `wrapLines()` 逐行渲染并支持点按即退。
   - 内置 **15m 两轮折返启动测试**：通过 Vela `@system.sensor` 50Hz 采样 6 轴加速度计 + 陀螺仪转向识别，200ms 峰值分桶降采样（每轮 ≤30 点）随 `fb_save_test` 上传 `r1Trace` / `r2Trace`，满 5 次自动建立个人启动基线。
2. **NAS 后端与局域网浅色看板（`football_store.py` / `football_bridge.py` / `football_web.py`）**：
   - 独立 SQLite `football.db` 持久化实测历史、球赛记录与场地校准模板（`pitch_presets`），自动扫描 `<data_dir>/football_inbox/` 收件箱 `.gpx` 文件，并支持从 `health_raw.db` 抓取同一时段的小米手环分钟心率做零 GPS 快速补录（不虚构跑动距离与热力图，无心率时降级为 sRPE）。
   - 提炼 **核心运动能力 5 维**：最大速度（3 点平滑防单点跳变）、启动加速度（物理限幅 ≤5.8 m/s² 的峰值与低速起步均值）、球场覆盖范围（占比 % + 覆盖面积 m²）、跑动距离（含高速跑/冲刺）、纯跑动时长（区分移动时长与在场有效时长）。
   - **卫星图球场估算与平行套用矫正**：2D PCA 自动估算球场朝向与尺寸，内置中国大陆 **WGS-84 → GCJ-02** 自动转换；网页支持切换高德卫星图（GCJ-02）/ Esri 卫星图（WGS-84）/ 纯绿茵模式，鼠标/手指直接拖动完成**平行平移纠偏**与球场白框微调，实时重算覆盖率，并按 300m 半径自动记住同球场校准模板；同时内置客户端 `<canvas>` 1080×1440 晨雾瓷白浅色微信分享长图（脱敏绿茵热力图，不暴露真实位置）。

### F. 足球模块实机验证卡点与硬件边界（Blockers）

| # | 卡点 / 现象 | 实机验证结论与根因 | 影响与后续可行方向 |
|---|---|---|---|
| 17 | **小米手环 11 标准版无独立 GNSS/GPS 芯片**（实机户外脱机实测确认） | 虽然 HyperOS 4 运动界面在开「户外跑/足球」时会弹出 `GNSS` 图标，但脱离手机在户外实测证实：先提示「没有连接手机无法定位」，跳过后永久停留在「卫星信号弱是否等待信号连接」。`M2616B1` 仅内置 6 轴 IMU + 地磁罗盘 + 光学心率/血氧，无独立卫星定位芯片 | 单戴手环 11 踢球时无法获取 GPS 经纬度，因而无法直接测算真实最大速度（km/h）、GPS 启动加速度与卫星球场覆盖范围；心率/步数/睡眠仍完整保存在手环本地闪存并自动同步 NAS |
| 18 | **手机 Gadgetbridge 暂不支持小米 V2 Connected GPS 回推** | 离家脱离 NAS 蓝牙范围时，手机 Gadgetbridge 可用同一 `AuthKey` 接管手环并同步心率/步数，但尚未实现小米私有协议把手机 GPS 坐标实时推送给无 GPS 手环 | 即使出门连着 Gadgetbridge，手环原生运动仍无法直接获得 GPS 轨迹；若不换硬件，需用手机端独立 GPS 记录器（如 OpenTracks + Gadgetbridge 联动或任意 GPX App）录轨迹，并在 NAS 端按时间戳合并 `health_raw.db` 手环心率；若需完全不带手机上场，则需带独立 GNSS 的手表/Pro 手环或足球专用 GPS 传感器 |
| 19 | **Vela 第三方 `.rpk` 无系统级运动后台常驻权限** | 第三方快应用息屏数分钟后易被手环 OS 挂起省电，无法像系统原生运动一样熄屏低功耗稳跑 90 分钟 | 快应用适合短时高频 50Hz IMU 采样（如赛前 15m 折返测试）与赛后复盘展示，不适合直接充当 90 分钟全时熄屏运动记录器 |
| 20 | **系统原生运动二进制文件（`TYPE_SPORTS = 1`）解析器尚未接入** | `miband-sync` SPP 通道已能拉取并归档 `TYPE_SPORTS = 1` 原始 `.bin`（当前标记 `sports_archived`），但尚未完成 Mi Band 11 `SportSummary / SportDetails / SportGps` 二进制解析 | 后续采集到真实系统「运动 → 足球」原始 `.bin` 样本后，可补齐解析器实现「手环原生录运动 → 回家靠近 NAS 全自动入库足球复盘」，彻底省去手动补录时间段 |

---

## 阶段十一：v1.3.0 饮食明细与运动量换算、瓷白快应用重构、自适应主睡眠周期与常驻喝水 ×8（2026-12-14）

围绕日常高频腕上健康交互，完成了表盘（`个人中枢 v4.6`）、快应用（`个人健康 v0.5.0`）与 NAS 桥接守护进程的端到端体验升级，并将测试矩阵扩充至 38 项全通过：

1. **表盘 & 快应用「饮食明细 + 等价运动量 + 上次进食回溯」（`band_bridge.py` / `watchface_builder.py` / `diet.ux`）**：
   - 修复上游 `meal_logs` 多数记录 `kcal=null` 的问题：优先取显式热量，缺省按 Atwater 公式（`4P + 4C + 9F`）自动补算，并按个人体重通过 `MET × 体重 / 60` 换算为**慢跑（MET 8.3）/ 踢球（MET 7.0）/ 快走（MET 3.8）**分钟数。
   - 今日未记录餐食时，自动经 `/api/mcp-dispatch` (`get_meal_history`) 回溯最近一次进食批次（按热量降序）、展示暖琥珀卡片与**基于时间戳动态走字的距今时间**，且不污染今日 `intakeKcal`。
   - 表盘「饮食」卡片支持点击钻取「已吃明细列表 → 单品热量与三项运动量换算卡」，单品卡点击即退；新增 Lua 顶层 `local < 190` 单测护栏（规避 Lua 5.3/5.4 `MAXVARS=200` 静默加载失败雷区，当前 174）。
2. **「个人健康」快应用全量晨雾瓷白浅色化 + 弧形穹顶重构（`band-health-rpk/ v0.5.0`）**：
   - 彻底清除全应用 5 页面及桌面卡片 Dark Mode（`DARK_SCAN_CLEAN`），统一 `#eef4f1` / `#ffffff` 晨雾瓷白浅色风与上下弧形穹顶三段式布局，去掉冗余大返回条与 70px 同步条，Toast 原地显示于顶部穹顶不挤压内容。
   - 首页与睡眠页改为**一屏静态无滚动**：首页 400px 主舞台铺满饮食大卡（进食/距今独立满宽条防挤压）+ 补剂/睡眠并排双砖 + 双行菜谱预览。
3. **补剂 5 秒防误触自动消除 + 常驻「喝水 ×8」（含负数超额）+ 自适应主睡眠周期（`raw_store.py` / `band_bridge.py` / `daemon.py`）**：
   - 补剂卡片点击后立即变绿打勾并进入 **5 秒撤销倒计时**，5 秒内再点即撤销，倒计时归零自动从待服列表消除并写入队列/直连上报 NAS，完成条区分「已排队待同步」与「✓ NAS 已确认入库」。
   - 补剂栏常驻清透水蓝 **`喝水 ×8`** 卡片（永不空场）：点击打绿勾 5 秒后自动复位且计数减 1，喝超 8 杯自然进入负数计数（`×-1`、`×-2`… 表示超额 `+1`、`+2`），经 `log_water` 原子持久化至 `<data_dir>/water_state.json`。
   - **三层自适应生物日重置**：(1) 统计近 14 天个人睡眠中位基线动态推导主睡眠门槛（`clamp(0.65 × baseline, 120..240m)`，取代写死 180 分钟）；(2) 结合分期与当日主导度判定主睡眠（90 分钟内分段合并，短午睡不误触发）；(3) `<data_dir>/sleep_cycle_state.json` 落实**自然日最多刷新一次兜底**（熬夜跨 00:00 仍算前一周期，同一自然日睡两次 4-5h 绝不二次重置）。
   - 顺手修复 `daemon.py` `content_hash()` 因 `diet.lastMealAgo` 每分钟变化引起的 3 分钟误唤醒抖动，以及 `store.js` 待传队列并发重入竞态。

---

## 阶段十二：v1.3.1–v1.3.4 喝水队列幂等修复与 5× 深度续航/性能大优化（2026-12-14 ~ 2026-12-15）

在实机连续观察腕上打卡与电量曲线时，发现耗电约 **1.04%/h**（满电约 4 天），经全链路追踪定位到后台重复重放与高频亮屏唤醒，随后一次性完成了表盘、双快应用与 NAS 守护进程的深度省电重构：

1. **表盘 5 秒喝水防误触与跨沙盒队列幂等（`v1.3.1–v1.3.2`）**：
   - 将表盘倒计时收拢为单一 `lvgl.Timer`，修复连续点击喝水触发 Lua 定时器泄漏报错与 4 秒刷新打断 5 秒倒计时的问题。
   - 确立表盘侧 `wf_supp_local.txt` 的 `_water` 为绝对计数值，快应用同步时改发 `log_water(absCount)` 实现严格幂等；在 `band-health-rpk` 引入 `@system.storage` 偏移游标（`wf_pending_dose_cursor_v1`），即使 Vela 跨沙盒 `file.delete` 无法删除表盘创建的文件也不会重复扣减。
   - 守护进程新增静默 `queue_sweep` 机制，定时将表盘离线补剂/喝水操作冲刷入库 NAS。
2. **定位并根治 `1.04%/h` 耗电元凶（`v1.3.3–v1.3.4`）**：
   - **元凶一：`band-workbench-rpk` 离线队列死循环重放**：由于缺少 `@system.storage` 游标，每次静默唤醒都把历史 `wf_pending_wb.txt` 全部重发一遍。升级至 `v0.1.9`（`code=10`）引入 `wf_pending_wb_cursor_v1` + `fromQueue: true` + `onShow()` 优先冲刷队列，并将健康与任务快应用 `autoClose` 延时从 `450ms` 压缩至 **`150ms`**。
   - **元凶二：每 5 分钟全量重拉 20 个历史 `.bin` 文件（耗时 10.3s）**：在 `xiaomi_v2.py` 实现增量拉取 `fetch_activity_files(..., skip_existing_past=True)`，跳过已归档的历史天文件，同步耗时从 **10.3s 骤降至 1.85s**；同步将 `V2 ACK/DATA` 帧日志降级至 `DEBUG` 减少 NAS 磁盘写放大。
   - **元凶三：表盘每 4 秒无条件读闪存 + 夜间睡眠仍后台唤醒**：表盘 `个人中枢 v4.8` 改为 25 秒轮询 + 文本脏检查（内容未变不重绘 LVGL）；守护进程新增 `is_band_recently_idle()` 睡眠/离腕静默门控（入睡或摘表期间禁止 `auto-push` 亮屏），并将周期调优为 `--health-interval 900 --queue-sweep-interval 2700 --auto-push-interval 120` + 每小时电量打点。
   - **实机续航验收**：满电 `100%` 起跑，9 小时后剩余 **`98%`**（折合 **~0.22%/h**，较优化前下降近 5 倍）；11.5 小时含 3 次完整 OTA 刷机后仍剩余 **`95%`**。

---

## 阶段十三：v1.4.0–v1.5.1 权限深度调研、4 态识别、「办公护航」与晨雾瓷白「专注起身」快应用（2026-12-15）

系统调研小米手环 11 可触达的全部协议与传感器能力后，落地了「不依赖厂商云端、手环与电脑协同」的腕上专注与久坐护航体系：

1. **逆向 `DailyDetails v4` 隐藏字段与 4 态识别（`v1.4.0`，`xiaomi_health.py` / `raw_store.py`）**：
   - 解码出旧版跳过的 `g2` 与 `g6` 原始位段：`raw_kind = g2 >> 5`（`7`=睡眠/深静、`1`=清醒静坐、`2/3`=步行）与 `raw_intensity = g6 >> 10`（手腕微动强度 `0..63`），全量回填历史 678 个归档 `.bin` 文件（4,467 分钟记录）。
   - 构建 4 态分类器 `classify_band_activity_state()`（`SLEEP` / `OFF_WRIST` / `AWAKE_SEDENTARY` / `ACTIVE`）：即便零步数，只要手腕有微动且心率处于清醒区间，即可准确识别「清醒办公久坐」而非误判睡眠。
2. **原生 MiWear 通知直推 + Windows PC 在线心跳 + `DeskCoach` 引擎（`v1.4.0`）**：
   - 打通 `CMD_TYPE_NOTIFICATION (7)` 原生通知推送（`subtype=0` 下发通知、`subtype=7` 开启通知亮屏），并通过 `openOnPhone=False`（字段 13）彻底消除无效的「在手机上打开」按钮（`v1.5.1`）。
   - 配套 Windows 轻量后台心跳工具 [pc_presence_heartbeat.py](miband-sync/tools/pc_presence_heartbeat.py) 与计划任务安装脚本 [install_pc_heartbeat.ps1](miband-sync/tools/install_pc_heartbeat.ps1)，每 60s 上报键盘鼠标空闲秒数、锁屏状态与前台进程名至 NAS `:8788/api/pc-presence`。
   - `DeskCoach` 融合手环 4 态 + 电脑活跃度 + WorkBench `NOW` 任务 + 喝水余量：专注打字期间自动启动心流保护（满 55 分钟不硬打断，等键鼠停顿 ≥25s 或满 70 分钟上限再提醒），提醒时顺带提示还差几杯水，并直接调用 `launch_rpk("com.jason.focus")` 一步直达拉伸页。
3. **第 4 套晨雾瓷白快应用 `专注起身`（`band-focus-rpk/`，`com.jason.focus` `v0.1.0 → v0.2.2`）**：
   - **三页签扁平顶栏交互（`[ 番茄 | 拉伸 | 壶铃 ]`）**：`v0.2.1` 将三页签从下弧窄区移至顶部平坦满宽区（`y=66..110`，宽 192px），彻底解决圆弧屏边缘误触/点不到壶铃的问题；底部弧顶仅留不可点击的今日汇总印章。
   - **息屏安全番茄钟 + 多模态相对专注评分（`v1.4.1–v1.5.0`）**：关联 WorkBench 当前 `NOW` 任务，计时由 NAS 兜底（手环可放心息屏），到点自动拉取末段体征并结合「连续在座 + 心率平稳/防犯困 + 手腕微动 + 电脑活跃与切窗稳定度 + 完成率」给出 `0–100`（`S/A/B/C`）分及相对近期个人均值的差值。
   - **6 轴 IMU 实测 2 分钟拉伸 & 2 分钟每日壶铃快练（`v1.5.0`）**：同时订阅 `subscribeAccelerometer` 与 `subscribeGyroscope`；拉伸页每 30 秒震动切节并实时显示真实活动度与峰值 G；壶铃页支持 `12/16/20/24kg` 档位、峰谷算法自动计次、每下轻震反馈与均频（次/分）统计，完成后自动清零久坐计时并支持一键补水（修复跨应用 `log_water` 脏标记，确保同步刷新表盘）。

---

## 阶段十四：v1.5.2 原生应用精简与「隐身全天 HRV 压力感知」（2026-12-15）

1. **原生应用列表极简治理（`CMD_TYPE_SYSTEM = 2` / `subtype=29, 30` `DisplayItems`）**：
   - 完整备份手环 32 个原生应用条目后，通过协议隐藏其余 26 个低频/冗余原生图标（含可由右滑面板替代的「设置」以及原生「压力」图标），仅保留 6 个高频入口：**运动、心率、血氧、睡眠、微信支付、呼吸放松**。
2. **后台静默开启全天压力采集（`CMD_TYPE_HEALTH = 8` / `subtype=14, 15`）**：
   - 隐藏原生「压力」图标的同时，通过协议向 `Health.stress (field 10)` 下发 `allDayTracking=True`、`relaxReminder.enabled=False`（且必须携带 `unknown2=80` 阈值字段），实现零打扰全天 HRV 压力后台采集。
3. **无独立栏目的轻量压力感知落地（`个人中枢 v4.9` + `专注起身 v0.2.3` + `个人健康 v0.5.7`）**：
   - **表盘 `个人中枢 v4.9`（ID `167299122`）**：复用首页底部弧顶与体征副标题，按 `<60` 浅灰松弛 / `60–74` 琥珀建议小休 / `≥75` 玫红需呼吸放松轻展示；`daemon.py` 将具体压力数值纳入 `VOLATILE_SLEEP_KEYS`，确保 `±1` 波动零唤醒，仅在跨档位变化时才触发推送。
   - **番茄钟 `专注起身 v0.2.3`**：顶部副标题轻带 `· 压XX`，倒计时卡片副标题随压力档位自动给出轻量建议（偏紧自动建议 15 分钟轻量任务，偏高点击开始时轻震温和提示先做 2 分钟放松，再点仍可启动）；并将全程 HRV 压力纳入专注评分与 `DeskCoach`（压力 `≥75` 且久坐 `≥35` 分钟跳过心流延后提前提醒放松）。
   - 单元测试总数扩充至 **48 项全通过**（含 Lua 顶层 `local < 190` 门禁、压力档位/哈希抗抖动/高压提前提醒与专注扣分单测）。

### G. 续航调优、办公护航与原生系统控制踩坑（#21–#28）

| # | 踩坑现象 | 根因定位 | 最终解法 |
|---|---|---|---|
| 21 | 早期日常耗电约 `1.04%/h`，远高于手环常规水平 | ① `band-workbench-rpk` 缺少存储游标导致离线队列反复重放；② 每 5 分钟全量重拉 20 个历史 `.bin`（10.3s）；③ 表盘 4s 轮询 + 夜间睡眠仍唤醒快应用 | 补齐双快应用游标 + `150ms` `autoClose` + 增量 SPP（1.85s）+ 表盘 25s 脏检查 + 睡眠/离腕静默门控，实测降至 **~0.22%/h** |
| 22 | `g6 & 0x3FF == 0` 导致佩戴状态被误判为 `OFF_WRIST` | 实机充电后重戴记录显示，心率覆盖率 `100%`（均值 91 bpm）时 `g6` 低位仍为 `0` | `OFF_WRIST` 判定改为以 `steps == 0 and hr_cov < 0.45` 为准，不再盲信 `g6` 低位 |
| 23 | 推送 MiWear 原生通知后手环不自动亮屏 | 手环默认关闭 `screen_on_on_notifications`，且设置子命令应为 `subtype=7` 而非 `1` | 修正 `NOTIF_SUBTYPE_SCREEN_ON = 7`，守护进程连上后自动确保开启 |
| 24 | 久坐通知卡片底部出现无用的「在手机上打开」按钮，点按无法进快应用 | Protobuf `Notification3` 字段 13（`openOnPhone`）默认为 `True`，且原生通知本身不能直接跳转第三方 `.rpk` | 显式设置 `openOnPhone=False`，同时将提示写入 `pendingAlert` 并由守护进程直接 `launch_rpk("com.jason.focus")` |
| 25 | 在 `com.jason.focus` 点「喝水 +1」后，表盘喝水数字不自动刷新 | `daemon.py` 处理 `log_water` 后无条件把 `HEALTH_PKG` 标记为已同步，清除了脏状态 | 仅当命令来源为 `com.jason.healthband` 时才 `mark_synced(HEALTH_PKG)`，跨应用打卡保留脏标记触发静默同步 |
| 26 | 跑道屏底部的三页签栏中「壶铃」经常点不到 | 212×520 底部圆弧（`y=456..496`）有效可触宽度仅 ~134px，184px 宽底栏两侧被弧边裁切 | 将三页签栏整体上移至顶部平坦满宽区（`y=66..110`），底弧仅保留 ≤132px 不可点状态印章 |
| 27 | `POST /api/pc-presence` 报 HTTP 400 | 服务端误读不存在的 `config.api_token` 属性 | 改为读取环境变量 `MIBAND_PRESENCE_TOKEN` |
| 28 | 通过 `CMD_TYPE_HEALTH subtype=15` 开启全天压力一直超时无响应 | `Health.stress.relaxReminder` 内缺少 `unknown2=80` 阈值字段时，固件静默丢弃整条配置包 | 补齐 `pb_varint(2, 80)` 后立即生效，`subtype=14` 回读确认 `allDayTracking=1` |
| 29 | 2 分钟起身拉伸切换动作时完全感觉不到震动 | Vela `@system.vibrator.vibrate()` 仅接受 `{ mode: "short" \| "long" }`，传入 `{ duration: ms }` 被手环静默忽略 | 统一修正为 `mode: "short" \| "long"`，落地换节双脉冲（`long + short`）、第 3 步中段未走动轻震与结束双长震 |
| 30 | 初版 16 秒 50Hz 传感器标定探针（`v0.2.5`）点开后仅顶部亮红点、屏幕卡死无震动无上报 | 将高频采样数组放入响应式 `private` 并在 50Hz 回调内直接改写 `this.probeLiveA/G`，把低功耗手环的 QuickJS/Vela UI 渲染线程彻底打满（顶部红点即 HyperOS 高频传感器占用指示灯） | 确立硬原则：**所有高频传感器缓冲一律置于模块级纯 JS 变量（脱离 `private` 响应式代理），仅在 1Hz 定时器里向界面同步标量**，采样档位改用 `interval: "ui"`（实测 20Hz）后丝滑稳定 |
| 31 | 误以为手环 11 快应用能拿到 6 轴陀螺仪与硬件计步，且写死 `9.80` 重力基准 | 实机双轮探针实锤：`subscribeGyroscope` 全程返回 `0` 样本、`subscribeStepCounter` 报 `code=203` 不支持、且真实静置重力模长为 `~9.27 m/s²`（比 `9.80` 偏低 `0.53`） | 重构为纯 **3 轴 20Hz 动态基线（`g0 ≈ 9.30`）标定算法**（`v1.5.4`），利用向心均值门控区分「绕肩」与「走动/端杯走」，并严格按单手腕物理边界收紧 UI 宣称 |
| 32 | 12.5h 电量复盘发现 `queue_sweep` 触发高达 61 次、每次重连都重拉 12 个旧 `.bin`（6.75s） | ① `_last_sweep_ts` 与 `last_health_ts` 仅存在内存中，每次走出书房回来重连就立刻双快应用亮屏唤醒 + 全量同步；② `FETCH_TODAY` 里的老 15 分钟 `DailyDetails v4` 切片未被增量跳过 | `v1.5.5` 将 `sweep` 与 `healthSyncEpoch` 原子持久化进 `auto_push_state.json`，扩展增量跳过至 `FETCH_TODAY` 中超过 1h 且已归档的老 `DailyDetails v4`（保留最新 2 段与 `DailySummary v5`），并将参数调优为 `1200s / 5400s / 180s / 300s` |
| 33 | 表盘血氧读数显示异常巨数 **`氧8388607`** | 手环 11 `dataman` 按 `(value << 8) \| meta` 打包；无近期血氧数据时下发 `0x7FFFFF00`（右移 8 位为 `INT24_MAX = 8388607` 无数据哨兵） | `v4.13` 为全部 `dataman` 订阅回调加入严格生理区间校验（血氧 `50..100`、心率 `30..230`、电量 `0..100`、步数/热量上限），遇哨兵值干净显示 `--` |
| 34 | 尝试用 `SET_SPO2(mode=2, interval=90)` 或 `mode=1 (仅睡眠)` 控制血氧频率均不生效 | 真机实测固件 `4.100.161` 硬忽略 `interval`（回读恒为 `0`），且拒绝 `mode=1`（直接弹回 `0`），仅支持二元 `mode=0(关) / mode=2(静息自动测)` | 落地 NAS 上下文联动 `SmartSpo2Scheduler`：融合手环 4 态与 PC 空闲度，仅在清醒静坐每 90m / 睡眠每 180m 临时开窗 4 分钟（真机实测 90–130s 出数）后自动关闭 `mode=0`，并持久化断连自愈围栏 |
| 35 | 跨午夜未主睡时（凌晨 03:50 记加餐到前一日），手环饮食变成 `已 0 · 余 2251`，晚餐泡饭消失 | 补剂与喝水已联动睡眠生物日，但饮食仍按自然日 0 点硬切，触发回退后只截取单笔最新加餐 | `band_bridge.py` 将饮食正式并入睡眠生物日周期，跨午夜未主睡前延续前一日全天餐食（按最新优先）并重算剩余配额；同时全天候下发 `lastMealTs` 实时展示距上次进食时长 |
| 36 | 健康数据更新后，手环表盘与快应用始终卡在旧时间点 `14:10` 不刷新 | 餐食增至 4 项叠加运动量/菜谱/压力字段后，单条 `get_summary` JSON 涨至 **`2,447 字节`**，超过手环 11 `@system.interconnect` 的 **2 KB 单包上限** 被静默丢弃；且旧 `wf_data.txt` 无条件覆盖新表盘种子 | 新增 `compact_summary_for_rpk()`（实机压至 **`1,299 字节`**，硬上限 `< 1,750 B`），运动量由 `store.js` 就地换算；表盘新增 `updated_seq` 防回退守卫 |
| 37 | 表盘健康二级页底部出现半截被裁切的怪异电量字符 | `view_health` 底部 `y=484` 窄弧处写入了过宽的 `电100% · 同步HH:MM`，左侧被跑道屏底圆角裁切 | 精简为居中 **`同步 HH:MM`**，与主表盘底弧风格统一且零裁切 |
| 38 | 完成 2 分钟起身拉伸后，久坐计时仍不重置并一路涨到 `198 分钟`，每隔 45 分钟反复震动弹窗 | ① `daemon.py` 用临时 `DeskCoach(data_dir).mark_break_taken()` 写磁盘，但 `cli.py` 常驻内存里的 `desk_coach` 从未重载磁盘状态，下次评估直接把旧 `sedentaryStartTs` 写回覆盖；② `hist_start` 往回推演久坐起点时未约束 `>= lastBreakTs`；③ 离开电脑锁屏/空闲时未清零计时 | `DeskCoach` 每次 `evaluate/mark_break_taken/snapshot` 前先原子重载磁盘态；强制 `sedentaryStartTs >= lastBreakTs` 杜绝时光倒流；离开电脑（锁屏或 `idleSec >= 240`）且手环未确认为静坐时自动清零；增加连续忽略退避冷却与 `current_seated_minutes()` 对齐显示 |
| 39 | 守护进程长时间运行后，健康分钟表停更数小时、`classify_band_activity_state` 长期报 `UNKNOWN`，连带走路无法清零久坐、血氧也停止自动开窗 | 此前为防清空本地队列写死 `ack_on_device=False`，实测手环 11 的 `FETCH_TODAY` 与 `FETCH_PAST` 各自硬上限为 **10 个未确认文件 ID**；当天满 10 段后所有新数据全部被堵在队列后方无法拉出 | `fetch_activity_files(..., ack_archived=True)`：仅在 `.bin` 确认安全落盘 `raw_bin/` 后，对超过 20–30 分钟的历史切片发 `FETCH_ACK` 并自动分页推进，同时保留最新 `<20m` 实时写入切片不 ACK，兼顾零丢数据与永不堵死 |
| 40 | 室内走动时「专注起身」第 3 步漏检步行（仅记 4 步），且全程照做活动度也只有 `57%` | ① 原峰值门限 `g0 + 2.2` 对室内穿拖鞋/端杯/看表慢走过严，且房间小转身或停顿接水易打断 `gaitStreak === 3`；② 旧 `activeScore` 把 4 步共 120s 全部算入分母（含第 1 步慢呼吸和要求静止的第 4 步远眺），数学上限被锁死在 50–60% | `专注起身 v0.2.9` 下调室内步态峰谷门限（`g0 + 1.35 / +0.45`，步频 `280–1150ms`，2 步起计，转身软重置，仍保留向心均值门控防绕臂串扰），并将 `activeScore` 重构为分步目标达成度加权（舒展 25 + 绕臂 25 + 走动 30 + 远眺静稳 20），同步将久坐唤醒震动收敛为单次轻震 |
| 41 | 真机 `sleep_sessions` 明明有 5 段睡眠，但 `list_merged_sleep_episodes()` 返回空数组 | 小米手环 11 `ACTIVITY/SLEEP/SUMMARY v6` 写入的已完成睡眠段 `is_awake` 标记为 `1`（代表已睡醒结算），而旧 SQL 写死了 `is_awake = 0` | 改为 `(is_awake = 0 OR COALESCE(total_min, 0) > 0)` 并加入重叠行去重，同时用 `merge_gap_min=15` 保留主睡眠之外的独立补觉/小睡分段 |
| 42 | Android 手机端 SPPv2 握手阶段卡在鉴权无响应或首包错位 | 手机端初版未消费 `SessionConfig (seq=0)` 的固件应答帧，且 V1 唤醒探针等待窗口过短，导致后续加密帧序号偏移 | 修正 `MiWearSppSession` 消费 `SessionConfig seq=0`、补齐 V1 版本探针等待并将 V2 TX 序号改为原子递增，vivo X Fold5 实机一次通连 |
| 43 | 手机通知转发到手环无弹窗或不亮屏 | ① 手机端初版未设置亮屏标记且使用了手环不识别的伪造包名；② 多线程并发写 V2 帧造成 TX 序号竞态 | 改用实证兼容的包名 ID + 显式开启通知亮屏标记 + 原子化 V2 TX 序号锁，并补齐一键「发送测试通知」自检入口 |
| 44 | 主睡眠醒来后，手环表盘的补给与喝水指标仍停留在上一周期不归零 | 双重根因：① `band-health-rpk v0.5.12` 的 `writeWatchfaceBridge()` 内局部变量 `let done = 0` 遮蔽了外层完成回调 `const done = () => ...`，导致回调报 `TypeError` 且 `wf_data.txt` 静默失写；② 手机接管后缺少 NAS 端 `sync_water_state_cycle` 主动切周期与静默 `launch_rpk` 刷新 | 升级至 `band-health-rpk v0.5.13`（重命名为 `finishBridge` 与 `suppDone`，并同时挂 `success/fail/complete`），NAS 补齐 `sync_water_state_cycle` 并在主睡切换后通过手机桥下发静默 `launch_rpk` 刷新 |
| 45 | 部分真实 `SleepDetails v6` 原始包解析丢失分期或时间戳异常 | 真实固件 `4.100.161` 会在部分睡眠包写出 `hdr_len == 17 (0x11)` 扩展头，且遥测子包采用纳秒级时间戳，旧解析器仅按 24 字节头与秒级时间戳读取 | 升级 `xiaomi_health.py` 兼容 `hdr_len == 17` 与纳秒级时间戳，并从既有 `raw_bin/` 全量无损回填 10 分钟级睡眠 HRV RMSSD |
| 46 | 全天行为时间轴大段出现误判「摘表（`OFF_WRIST`）」 | `DailyDetails v4` 中部分有效佩戴分钟（心率正常在测）的原始佩戴位被误写为 `is_worn = 0`，直接拉低了佩戴置信度 | 修复 `raw_store.py` / `xiaomi_health.py` 佩戴判别规则（结合有效心率/步数/微动综合校正 `is_worn`），回填历史错误行并校准 7 源分类器 |
| 47 | 手机接管首日傍晚手环耗电明显加快 | 现场回读 `GET_SPO2` 发现手环仍卡在 `mode=2`（关窗包丢失导致红光高频静息常测）；同时下午午睡期间 `DeskCoach` 误判久坐反复亮屏震动 | 现场下发 `SET_SPO2(0)` 并加入血氧开窗超时自愈围栏；`DeskCoach` 补齐午睡退出滞回、离线/离家静默门控，从根源消除午睡误震 |
| 48 | 久坐提醒拉起「专注起身」后，页面常驻前台挡住表盘 | 未开始拉伸时快应用不会自动退出，抬腕看表盘必须先手动划走退出 | 改为久坐自动拉起后 **2 分钟内未点击开始拉伸则自动静默退出**回表盘，既保留及时提醒又不霸占表盘 |
| 49 | 手机桥模式下如何接管手环系统运动记录与户外轨迹 | 手环 11 标准版无独立 GNSS；此前缺少 `TYPE_SPORTS` 系统运动二进制解析与手机经纬度回推链路 | 新增 `xiaomi_sports.py` 解析系统运动并映射至 Health Connect `ExerciseSessionRecord`，手机桥在检测到运动开启时按需触发 Connected-GPS 实时回推并在运动结束自动同步 |
| 50 | 单靠手环步数难以准确区分「书房深耕 / 午睡 / 外出通勤 / 驾车」 | 仅靠手腕步数与心率在室内低步数办公与外出乘车之间存在天然特征重叠 | 构建 **7 源全天行为时间轴**（融合手环分钟表 + 睡眠 + PC 60s 心跳 + 零权限 Home-LAN 在家/外出 + 车载蓝牙驾车监听 + 饮食/运动），完成全天画像基准标定 |

---

## 阶段十五：v1.5.3–v1.5.4 换节双震修复、真机 16 秒传感器双轮标定与 3 轴 20Hz 算法重构（2026-12-15）

### 1. 问题起点与自我审计
在 `v1.5.3`（`专注起身 v0.2.4`）修复 Vela 震动接口（`{ duration }` → `{ mode: "short" | "long" }`）并初版加入步态走动识别后，主动对这套启发式算法做了严格自审，暴露出 5 个不可回避的漏洞：
- 陀螺仪在手环 11 Vela 上是否回调及物理单位（`rad/s` vs `deg/s`）未经实机验证；
- `subscribeStepCounter` 是否开放及起跳延迟未经实机验证；
- 戴表手「端水杯走路」时手臂几乎不摆动，依赖陀螺仪门槛会导致漏判；而「原地绕肩」的 1–2Hz 周期容易串扰计步，用全局步数验收会被刷过；
- 写死 `|mag - 9.8|` 未做重力零偏校准；
- 单手腕传感器在物理上测不到颈椎转动与眼球远眺，UI 不能过度宣称。

### 2. 真机 16 秒 4 段标定探针与双轮实测数据（Xiaomi Smart Band 11, `4.100.161`）
在排除 `v0.2.5` 高频响应式赋值堵死 UI 线程的踩坑（#30）后，通过非响应式 `v0.2.6` 探针（`interval: "ui"`，实测稳定 **20Hz**，每段 4 秒 ≈ 80 样本）在真机上连续完成 **2 轮完整实测**：

| 测试阶段（每段 4s，~80 样本） | 第 1 轮 `均值 ± 标准差`（`P90` / `Max`） | 第 2 轮 `均值 ± 标准差`（`P90` / `Max`） | 陀螺仪样本 `ng` | `stepCounter` |
| :--- | :--- | :--- | :---: | :--- |
| **1. 保持静止（`still`）** | `9.49 ± 0.88`（`P90=9.49` / `Max=17.29`*） | **`9.27 ± 0.39`**（`P90=9.27` / `Max=11.22`） | `0` | `code=203` 不支持 |
| **2. 绕肩摆臂（`arm`）** | **`13.79 ± 6.21`**（`P90=24.49` / `Max=26.57`） | **`17.21 ± 9.28`**（`P90=31.06` / `Max=33.44`） | `0` | `code=203` 不支持 |
| **3. 正常走路（`walk`）** | **`10.92 ± 5.36`**（`P90=18.63` / `Max=36.12`） | **`9.89 ± 2.94`**（`P90=14.35` / `Max=17.52`） | `0` | `code=203` 不支持 |
| **4. 端杯走路（`cupWalk`）** | **`9.51 ± 2.24`**（`P90=10.63` / `Max=20.90`） | **`9.92 ± 2.73`**（`P90=12.73` / `Max=23.17`） | `0` | `code=203` 不支持 |

> *注：第 1 轮静止段 `Max=17.29` 为刚点完按钮放手瞬间的瞬态冲击；实际重构代码跳过开场前 `600ms` 过滤按钮冲击。*

### 3. 标定后的 3 轴 20Hz 牛顿物理判别器与工程取舍（`专注起身 v0.2.7`）
- **实锤硬件边界**：手环 11 Vela 快应用实际仅提供 **3 轴加速度计（~20Hz）**（无陀螺仪回调、无计步传感器 API），且静态重力模长为 **`~9.27 m/s²`**（故采用 `g0 = 9.30` 起步并在静稳窗口动态微调，绝不写死 `9.80`）。
- **核心物理分离特征（无需陀螺仪！）**：
  1. **绕肩/大幅画圈 vs 走路**：圆周挥臂产生持续正向向心加速度 $a_c = \omega^2 r$，把 4s 均值硬拉高至 `13.8–17.2 m/s²`（`mean - g0 ≥ 2.5` 且 `std ≥ 3.2`）；而走路（无论自然摆臂还是端水杯）是围绕重力基线的上下对称震荡（`mean - g0 < 2.5`）。加入滚动向心均值门控后，**原地绕肩彻底不会误刷步数**。
  2. **端杯走路兼容性**：即使端着水杯稳走，脚跟着地的冲击波仍稳定传到手腕（`std 2.24–2.73`，为静止的 6 倍，峰值 `20.9–23.2 m/s²`）。改用纯加速度落脚峰谷（`mag ≥ g0 + 2.2` → `≤ g0 + 0.8`）+ `320–950ms` 步频节律 + 相邻步距差 `≤ 280ms` 一致性校验 + 连续 `≥3` 步起计，**同时覆盖正常走路与端杯走路，同时过滤随机晃手**。
  3. **严格隔离验收与诚实 UI 边界**：第 3 步「走动并接杯水」的走动判定**只统计第 3 步 30 秒窗口内的新增步数（`≥8` 步）**，彻底杜绝前两步凑数；UI 标注诚实改为 **`3轴20Hz`**，4 步回执改为单手腕物理上真正可测的 **`舒展 / 绕臂 / 走动 / 静稳`**，不再过度宣称颈椎或眼球识别；壶铃模块同步升级为非响应式 `20Hz` + `g0 = 9.30` 基线。

---

## 阶段十六：v1.6.0 旗舰视觉重构、智能静息血氧、生物日饮食与 2KB 通道封版（2026-12-16）

本轮完成系统整体打磨与关键边界修复，项目进入 **`v1.6.0` 阶段性封版**（功能冻结，转入纯日常佩戴与第二轮零 OTA 续航长测）：

1. **4 套旗舰级 4× 超采样图标 + 原生菜单折叠治理**：
   - 新增 `scripts/render_app_icons.py`，为 4 套自研快应用绘制 384×384→96×96 RGBA 圆形玻璃徽章图标并全量 OTA 上机；
   - 实证手环 11 `DisplayItems (subtype=30)` 会剔除第三方 `com.jason.*` 排序条目，遂将保留的 6 个原生应用（运动/心率/血氧/睡眠/微信支付/呼吸放松）统一折叠进 1 行「更多」（`inMore=True, disabled=False`），**在完整保留右滑小组件的前提下让 4 套自研应用直达主菜单第一屏**。
2. **「个人中枢 v4.12 → v4.15」顶部电量弧与 `dataman` 全量防御**：
   - 将主表盘顶弧装饰光环升级为 **0–100% 实时电量进度弧**（圆心 `(106,106)`、`R=98`、`220°→320°` 精确 `1°=1%` 三角函数裁切，满电翠青 / 中电琥珀 / 低电玫红），腾出中部瓷白胶囊清爽同显 **`心XX · 氧XX · XXXX步`**；
   - 修复 `dataman` 无数据 `0x7FFFFF`（`8388607`）哨兵溢出、清理健康页底部 `y=484` 被圆角裁切的冗余电量字样，并引入种子与实时缓存 `updated_seq` 单调递增防回退守卫。
3. **上下文联动「智能静息血氧开窗」（`SmartSpo2Scheduler`）**：
   - 补齐 `Health.GET_SPO2 (subtype=8)` / `SET_SPO2 (subtype=9)` 协议编解码；实机测得开启 `mode=2` 后 **~90–130 秒**即在静息状态自动出数（`98%`）。
   - NAS 守护进程融合手环 4 态与 PC 在线空闲度，仅在**清醒静坐 ≥10m 且键鼠自然停顿 ≥20s（默认每 90m，打字兜底宽限 20m）或睡眠中（每 180m）**开窗 4 分钟，到期精确关闭 `mode=0` 并持久化断连自愈围栏，彻底消除全天红光续航焦虑。
4. **睡眠生物日饮食联动 + 全天候距上次进食计时 + 2KB RPK 硬预算**：
   - 饮食模块正式接入 `resolve_sleep_cycle` 生物日：跨午夜未主睡前自动延续前一日完整餐食（最新优先）与剩余配额，主睡醒来自动切换新配额；表盘与 `个人健康 v0.5.10` 全天候实时展示距上次进食时长；
   - 新增 `compact_summary_for_rpk()` 将健康同步包从 `2,447 B` 压至 **`1,299 B`**（硬上限 `< 1,750 B`），根治手环 11 `@system.interconnect` 2 KB 静默丢包问题；
   - 澄清 README 中 AuthKey 失效风险边界（恢复出厂/解绑仅作废当前凭证，重配对重提取即可恢复，绝非永久锁死设备）。
5. **封版基线与验收**：
   - 全套单元测试 **`56 passed`** + 脱敏扫描 `PRIVACY_SCAN_CLEAN`；
   - 当前在线封版基线：表盘 `个人中枢 v4.15`（`167299128`）、`个人健康 v0.5.10`（`code=24`）、`WorkBench v0.1.10`（`code=11`）、`专注起身 v0.2.8`（`code=10`）、`足球状态 v0.2.1`（`code=10`）、NAS `miband-ble-daemon.service` 在线（`2026-12-16 05:30 / 100%` 起算第二轮零 OTA 续航标定）。

### v1.6.1 实测热修复（久坐重置、10 文件队列解堵与室内步态重构）
- **根治 198 分钟久坐不重置与反复骚扰**：修复 `DeskCoach` 跨实例磁盘状态覆盖、`hist_start` 时光倒流拉回 `lastBreakTs` 之前、离开电脑未清零及连续提醒无退避四处问题；`focus_state` 返回 `seatedMin` 与 `DeskCoach` 严格对齐。
- **根治手环 11 `FETCH_TODAY` 10 文件分页锁死**：新增 `ack_archived=True` 安全分页 ACK（严格先落盘 `raw_bin/` 再确认历史切片，始终保留最新 `<20m` 实时切片），打通停更数小时的健康数据流。
- **`专注起身 v0.2.9`（`code=11`）室内步态与公平分步评分**：放宽室内拖鞋/端杯/转身步态检出并重构 `activeScore` 为 4 步目标达成度加权（含第 4 步远眺静稳分），同时收敛弹窗震动避免双重重震。

### v1.6.2 第一批体验升级（距上次睡眠计时 + 主睡眠后额外小睡明细）
- **修复真机睡眠读取（`is_awake=1`）并拆分小睡分段**：`raw_store.list_merged_sleep_episodes()` 兼容手环 11 v6 已醒结算标记，`band_bridge.py` 按 `merge_gap_min=15` 拆分主睡眠与主睡眠之后（或两轮主睡眠之间）的额外小睡段，输出 `lastSleepEndTs` / `extraSleeps` 并保持 `compact_summary_for_rpk()` 严格 `< 1,750 B`，`content_hash()` 自动忽略 `lastSleepAgo` 文本抖动。
- **`个人中枢 v4.16`（`167299129`）+ `个人健康 v0.5.11`（`code=25`）**：主表盘底弧与体征睡眠卡本地 `os.time()` 实时走表展示 **「距睡 X.Xh」**；点进「表盘 → 体征 → 主睡眠」或快应用睡眠页，可直接查看主睡眠后的所有补觉/小睡明细（日期、起止时间、时长与分页，零新增顶层 Lua local）。

---

## 阶段十七：v1.7.0 → v2.0.0 手机 SPPv2 无头桥接管、Gadgetbridge 退役与全天行为/续航深度治理（2026-12-16）

本阶段完成了从「NAS 蓝牙直连 + Gadgetbridge 辅助」到 **「Android 手机主站无头 SPPv2 接管 + NAS 单一业务真相源」** 的架构跃迁，并完成首轮全天实机排障与算法标定：

### 1. Health Connect `schemaVersion: 2` 与原生睡眠 HRV RMSSD 落库
- **原生睡眠 HRV 解码与回填**：在 `xiaomi_health.py` 与 `raw_store.py` 中补齐 `SleepDetails v6` 的 10 分钟级睡眠 HRV RMSSD 提取及 `hdr_len == 17` / 纳秒级遥测兼容，历史睡眠段全量无损回填并输出均值/范围。
- **全字段 Health Connect 对齐（`/api/mobile/health/export`）**：
  - 修复 5 处端云对齐隐患：新增完整 15 分钟 `heartRateBuckets[]` 防分页截断、静息心率改用 `tsMs` 做单调版本号、饮食改读带完整宏量的 `nutritionMeals[]`、喝水改用自然日 `hydrationDaily[]` + `updatedAtMs`（支持 `-1` 撤回）、步数按手环大数字 1:1 对齐（`stepsReconcileDelta > 0` 写尾部补齐条、`== 0` 删除补齐条）。
  - 补齐 `HeartRateVariabilityRmssdRecord`、`DistanceRecord`、`TotalCaloriesBurnedRecord`、`Weight/Height/BMR`、`ExerciseSessionRecord`（壶铃/足球/系统运动）与 `MindfulnessSessionRecord`（`breathing` 官方正念呼吸字段）。
- **原生「呼吸」正念二进制逆向与全链路落地（`00_06_00_v2` vs `00_09_00_v2`）**：
  - 经实机跑完原生「呼吸」训练并对比同日全部原始 `.bin` 证实：小米手环 11 原生「呼吸」**不生成独立活动子类型**，而是把 1–2s 密集心率流（`sample_type=0x11`）追加写入当日 `00_06_00_v2`（`ManualSamples`）文件；同期识别出 `00_09_00_v2` 为高低心率警报（`ACTIVITY/HR_ALERT/DETAILS`），避免误判为正念。
  - 在 `xiaomi_health.py` 实现 `extract_breathing_sessions_from_manual_samples()`（按连续密集流 `>=45s`、唯一样本 `>=15`、均采样间隔 `<=5s` 与普通 3–15s 手动测心率精准剥离），提取 `hr_before → hr_after` 落库 `mindfulness_sessions`，直通 `/api/mobile/health/export` → `MindfulnessSessionRecord.MINDFULNESS_SESSION_TYPE_BREATHING` 与全天行为时间轴 `breathing` 分段；实机已连续两日（12-16 午间与 12-17 睡前）验证入库与导出。
  - 在 `save_raw_activity_bin()` 新增 **12B 空墓碑防覆盖保护 + 同日多批增量保留（`*_inc_*.bin`）**，防止后续同步的空包覆写已采集的呼吸原始二进制。

### 2. Stage 2B 手机无头 SPPv2 蓝牙桥实机通连与 Gadgetbridge 退役
- **零依赖 Kotlin 协议栈（`android-bridge/`）**：完整移植 `HKDF-SHA256`、`AES-128-CCM/CTR`、`CRC-16/ARC`、`V2StreamDecoder`、Channel-5 分片重组与 Protobuf2 编解码，并修复实机握手 `SessionConfig (seq=0)` 消费、V1 探针等待与原子 V2 TX 序号（跨语言黄金向量测试全绿）。
- **Android 15（OriginOS 5）实机能力闭环**：
  - 以 `foregroundServiceType="connectedDevice|location"` + `CompanionDeviceManager (CDM)` 常驻接管手环 RFCOMM Ch5（**正式停用 NAS `miband-ble-daemon.service` 并退役 Gadgetbridge**）；
  - 打通 `raw-bin` 增量同步安全 ACK、RPK 实时透传（断网本地暂存补发）、手机通知亮屏转发、免电脑无线 RPK/表盘 OTA（通过 NAS outbox 下发）以及运动开始按需触发 **Connected-GPS 实时经纬度回推**。
  - 新增 `xiaomi_sports.py` 解析手环 `TYPE_SPORTS` 系统运动二进制记录并同步 Health Connect。

### 3. 全天 7 源行为时间轴、睡眠生物日闭环与首日耗电深度排障
- **补给与喝水主睡眠归零修复（`band-health-rpk v0.5.13`）**：定位并根治 `v0.5.12` 中 `let done = 0` 遮蔽回调 `done()` 导致 `wf_data.txt` 静默失写的隐蔽 Bug；NAS 补齐 `sync_water_state_cycle` 并在主睡切换后通过手机桥静默拉起表盘刷新，经手机无线 OTA 直接实机刷入验证生效。
- **7 源全天行为时间轴与基准标定**：融合手环分钟表（修正 `is_worn` 误判 0 并回填历史行）、睡眠分段、PC 60s 心跳、手机零权限 Home-LAN 在家/外出监测、车载蓝牙驾车状态、饮食与运动记录，校准全天活动分类器（消除误判摘表与午睡混淆）。
- **异常耗电排障与 `DeskCoach` 加固**：定位傍晚耗电偏快根因为 **血氧 `mode=2` 粘滞未关闭** + **下午午睡期 `DeskCoach` 反复久坐误震**；现场关停血氧 `mode=2` 并上线自愈围栏，同步为 `DeskCoach` 补齐睡眠退出滞回、午睡/外出/离线静默门控，以及久坐自动拉起番茄钟 **2 分钟未操作自动退出回表盘**。
- **回归验证**：`miband-sync` 全套单测扩展至 **`80 passed`**，`android-bridge` 跨语言协议测试全绿，脱敏扫描 `PRIVACY_SCAN_CLEAN`。

---

## 阶段十八：v2.1.0 AI Agent 闭环落地（MCP Server + MR-Mem 长期记忆桥 + 纵深护栏主动健康干预，2026-12-16）

补齐从「穿戴采集与看板前端」迈向「AI 系统架构闭环」的最后一段，将真实生理遥测通过标准 MCP 与长期记忆层连成可验证、可复现的自主干预闭环：

1. **零依赖 MCP 服务端（`miband_sync/mcp_server.py` + `miband-sync mcp-serve`）**：
   - 纯 Python stdlib 实现标准 JSON-RPC 2.0 (`protocolVersion: "2024-11-05"`) stdio 服务端，提供 7 个带读写注解与 JSON Schema 的工具（`miband.get_physiological_snapshot`、`miband.get_ewma_readiness`、`miband.detect_physiological_anomalies`、`miband.get_day_behavior_timeline`、`miband.sync_health_memory`、`miband.recall_health_memory`、`miband.run_proactive_intervention`）。
2. **MR-Mem TrueSpan v4.1.1 & Statebar-MCP 幂等记忆桥（`miband_sync/memory_bridge.py`）**：
   - 精确对齐 MR-Mem TrueSpan v4.1.1 (`/v1/memory/add`、`/v1/memory/search`，`source_kind="tool_log"`、`compile_profile="work"`、严格隔离在 `user_id=health:owner` / `scope=health:wearable`) 与 Statebar-MCP (`/v1/observe` 对象式 `source` 契约、`/v1/snapshot`、`/v1/state`)。
   - 基于 SQLite `webhook_pushes` 与内容寻址 SHA-256 `request_id` 实现 100% 幂等同步与干预回执回写，避免重复写库或污染对话记忆。
3. **28 天 EWMA 多信号检测 + 6 重纵深安全护栏主动干预引擎（`miband_sync/intervention_agent.py`）**：
   - 实现 `hrv_drop`、`rhr_spike`、`sleep_debt`、`acute_stress_sedentary`、`spo2_dip`、`acute_load_mismatch` 6 类多信号异常检测（严格将目标日排除出个人基线防稀释）与可解释的 0–100 准备度拆解。
   - 支持 OpenAI 兼容 JSON-Schema LLM 推理与离线确定性策略无损兜底；在推理之后执行 **睡眠/摘表、会议、离家驾车、冷却窗口、日预算上限与非诊断声明** 6 重硬护栏裁决（即便 LLM 请求腕端震动也会被强制降级），通过 `enqueue_mobile_outbox_command` 经手机 SPPv2 桥下发至手环并将完整轨迹回写 MR-Mem。
4. **实机部署、一键复现演示与回归门禁**：
   - 新增 NAS `:8788` `/api/agent/{status,evaluate,sync-memory}` 与 CLI `sync-memory` / `run-health-agent` / `mcp-serve`；在 NAS 实机基于真实体征库跑通 EWMA 检测、stdio MCP 握手、Statebar 实时召回与 MR-Mem `:8882` 探活（未配 Token 时按安全设计 fail-closed 降级）。
   - 新增零凭证一键闭环演示脚本 `scripts/demo_agent_closed_loop.py` 与架构文档 `docs/AI_AGENT_CLOSED_LOOP.md`，全套 `pytest` 增至 **`86 passed`**。
5. **三项高频迭代工程债务系统清债（架构师代码质量收口）**：
   - **前后端解耦 + 统一 HTTP 底座**：抽离 `miband_sync/http_utils.py` 统一收拢 6 处重复 `urllib.request` 客户端（`workbench_bridge` / `band_bridge` / `webhook_pusher` / `memory_bridge` / `intervention_agent`）与双 HTTP 服务端（`web_console.py` / `server.py`）的 `JsonHttpHandlerMixin` 响应、包体限制与常量时间 Bearer 鉴权样板；将原 `football_web.py` 中 1,051 行内联 HTML 完整拆至 `miband_sync/web_assets/readiness_console.html`（已配置 `pyproject.toml` 打包），主服务正名为 `web_console.py` + `miband-sync web-console`，`football_web.py` 保留为 24 行向后兼容门面。
   - **消除桥接层静默吞异常**：移除 `workbench_bridge.py` 中全部 3 处 `except sqlite3.OperationalError: pass`，改为启动前检查 `sqlite_master` 表集合 + 区分可选表缺失与列漂移显式打 `WARNING` 并输出诊断列表；同步清理 `band_bridge.py`、`football_bridge.py`、`mobile_bridge.py`、`memory_bridge.py` 的裸 `except: pass` 静默吞错。
   - **快应用公共通信抽离**：抽离 `rpk-shared/interconnect.js`，统一 4 套 `band-*-rpk` 快应用的 `@system.interconnect` 生命周期、JSON 解帧、`wf_data.txt` 字段清洗与 150ms 静默 `autoClose`，经实机 Vela `aiot build` 编译与 Node ESM 断言双验证；全套 Python 单测增至 **`88 passed`**，脱敏扫描 `PRIVACY_SCAN_CLEAN`。
6. **生产级 MR-Mem 长期记忆准入与物理回滚治理（`memory_governance.py`）**：
   - **默认阻断未经认定的原始体征裸写**：新增 `MRMEM_REQUIRE_APPROVAL=true` 默认硬闸门与独立 `MRMEM_APPROVER_TOKEN` 鉴权（环回与 MCP 同样强校，防止 Agent 自批）。
   - **先生成 7 源行动记录草稿，再认定入库**：新增 SQLite `memory_proposals` + `memory_proposal_audit` 治理账本与 7 个 `/api/memory/proposals/*` 接口、2 个治理 MCP 工具（总计 9 个工具）及 4 个 CLI 子命令，保留算法原始快照支持前后 Diff 审计与分段修正。
   - **独立物理回滚与原子修订（`r+1`）**：对接 MR-Mem `POST /v1/memory/purge`（`strict_retract_contaminated_sb=true`）精准清除错误 `session_id`，失败自动进入 `ROLLBACK_PENDING`（fail-closed 不造假），支持 `amend` 原子先清旧版再入新版；全套单测增至 **`91 passed`**，NAS 实机已成功生成 `2026-12-16` 16 分段真实行动记录草稿并验证裸写门禁生效。
7. **久坐防误静默修复 & 书房办公确定性久坐微活动切分**：
   - **修复久坐「睡觉不抢了但清醒也不提示」双根因**：① `DeskCoach.evaluate` 此前对未锁屏 PC `idleSec=300..599s`（5–9 分钟看文档/停顿）误触发无 PC 午睡保护并反复写入 `lastSleepTs` 清空久坐计时；改为引入 `pc_at_desk`（未锁屏 `<10m`），仅在离席/锁屏/关机时触发午睡保护；② `raw_store.classify_band_activity_state` 此前 30 分钟窗口内走 25 步（如接杯水）会让 `ACTIVE` 粘滞整整 30 分钟清空久坐计时；改为要求尾部 10 分钟有步数或 30 分钟累计 `>=120` 步才维持 `ACTIVE`，其余回落 `AWAKE_SEDENTARY` 并计入静坐尾段。
   - **书房办公内确定性久坐活动全量纳入时间轴与行动记录**：`FocusSessionStore.record_break_done` 新增 `breakHistory[]`、`DeskCoach.mark_break_taken` 新增 `breakLog[]`；`build_day_activity_timeline` 抽取引导拉伸（`focus_break`）、打卡起身（`desk_coach`）以及书房办公块内确定性 `>=20` 步起身活动（`band_steps+pc`）作为一等 `desk_break` 分段切分 `书房办公` 并汇总 `deskBreakCount/Min/Steps`；同步修复 `memory_governance.py` 读取 `title` 与移除 24 段截断上限，全套单测增至 **`93 passed`**。

---

## 阶段十九：v2.2.0 Health Connect 全链路加固、MCP 3 工具收束与生理证据睡眠校准引擎（2026-12-17）

本阶段聚焦于「生产数据可靠性与端到端闭环可用性」，同步解决 Google Health 睡眠分层展示异常、MCP 工具过多引发的 Agent 注意力污染，以及原厂固件睡眠误判与截断问题：

1. **睡眠分期入库冻结修复、HRV 退化兜底与 Health Connect 同步加固（`中枢 v1.4.11 → v1.4.12`）**：
   - **修复 NAS 睡眠分期反向覆盖与单点 HRV 覆盖 Bug**：定位 `raw_store.upsert_sleep_sessions` 中 `COALESCE(old, excluded)` 将 12-13/12-14 主睡眠分期冻死在中途快照，改为在尊重 `manual_calibrated` 的前提下优先升级更完整分期、禁止 `0/0/0/0` 无分期包覆写有分期记录，且不让单点 HRV 覆盖多点范围；`xiaomi_health.py` 修复无分期多段午睡时长回退，`mobile_bridge.py` 在导出时用 `hrv_samples` 补全睡中真实 HRV 均值/范围；重跑 7 份 v6 睡眠 `.bin` 完成全量历史回填。
   - **中枢 Android 端双端留存与 Health Connect 加固（`v1.4.11` → `v1.4.12`）**：改为按已授权限过滤写入（缺一项可选权限不再拖死睡眠/步数/心率同步）、按记录类型隔离写入并透出具体报错，对分期发生变更或手动同步的睡眠记录先 `deleteRecords` 再写入以强制 Google Health 重绘深/浅/REM/清醒分层图；补齐 `TotalCaloriesBurnedRecord` 按 `已过时段 BMR + 活动热量` 对齐、新增手机端本地 30 天 `.bin` 留存保险箱与断网待传箱（`BandLocalRawVault`），并将手机桥离线 `raw-bin` 单轮翻页上限从 3 页扩至 8 页。
2. **MCP 协议层工具收束防注意力污染（`miband-mcp v2.2.0`：9 工具 → 3 正交工具）**：
   - 将阶段十八累积的 9 个碎片化 MCP 工具收束为 **`miband.query`（只读观测：`overview/snapshot/readiness/anomalies/timeline`）**、**`miband.memory`（长期记忆检索与鉴权/回滚治理）**、**`miband.intervene`（6 重护栏主动干预）** 3 个职责正交的核心工具，大幅压减传给 Agent 的工具 Schema Token 占用，消除同类工具间的选择歧义与注意力污染；9 个旧工具名仅作为内部静默分发别名保留兼容，不再在 `tools/list` 中暴露。
3. **基于生理遥测证据的睡眠边界校准、去微觉醒滞回与 4 阶段睡眠重建引擎（`sleep_calibrator.py`）**：
   - **针对原厂固件两类典型算法缺陷落地透明可溯源校准**：
     - **去微觉醒滞回（`dehysteresis`）**：针对手环偶发震动/翻身后长达 18–33 分钟的假性 `AWAKE` 粘滞，逐分钟核查步数、腕动强度与心率，保留真实起身/翻身微醒片段，将其余零步低心率静卧段恢复为 `LIGHT`（实测 12-16 睡眠表观清醒由 `113m / 33.4%` 校准回真实 `6m / 1.8%`，净睡 `332m` 并完整保留全段 HRV `55ms [21–81]`）；
     - **边界补齐与 4 阶段生理重建（`detect_calibrated_boundaries` + `reconstruct`）**：结合睡前呼吸正念结束时刻、分钟级心率/运动/压力、`raw_kind=7` 及 10 分钟级睡眠 HRV RMSSD，自动前后扫回被固件漏记的入睡/醒来窗口并重建 `DEEP / LIGHT / REM / AWAKE` 分期（实测 12-17 由固件截断的 `02:48→05:34 / 166m 无分期` 校准为 `01:53→05:57 / 244m`，深睡 `49m (20.1%)`、浅睡 `130m (53.3%)`、REM `65m (26.6%)`、完整 13 点 HRV `46ms (21–78)`，顺利跨过 3 小时主睡眠周期阈值并安全保留当日已打卡饮水记录）。
   - **防回滚、防重叠重复与 Health Connect 原位替换**：`raw_store.py` 新增 `manual_calibrated` 时间区间重叠护栏与 `algo_calibrated` 分期保护（实机模拟重新同步旧截断包 `02:48→05:34` 返回 `0` 行不产生幽灵重复），并持久化保留原 `client_record_id` 使手机端 `中枢 v1.4.12` 自动先删后插完成 Google Health 原位更新；提供 CLI `calibrate-sleep` 与 HTTP `POST /api/mobile/sleep/calibrate`，新增 `tests/test_sleep_calibrator.py`，全套单测增至 **`95 passed`**。
4. **隐藏高频信号开采 + HMM Viterbi v2 + 运动科学恢复度与昼夜节律指标落地（`v6_highfreq.py` / `sleep_calibrator.py` / `intervention_agent.py`）**：
   - **逆向开采 `SleepDetails v6` 隐藏高频遥测（零额外耗电）**：在 NAS 既有 `00_08_01_v6.bin` `fb fa fc ff` 扩展块中证实并解码两路高频原生流——**`type=0x01` 逐拍 PPG IBI（10 ms 精度，每 10 分钟块累加耗时精确 `596.8–597.8s`，时间戳验证为块起始点 MAE `1.22 bpm`）** 与 **`type=0x00` 1 Hz 2-bit 腕动/姿态流（150B=600s，`2=静卧/1=微动/0=翻身`）**；新增零依赖纯 Python `v6_highfreq.py` 提取频域 `LF/HF`、`HF_norm`、Poincaré `SD1/SD2` 及 RSA/EDR 衍生呼吸率与规律度（实机 12-17 夜间平均呼吸率 `11.7 bpm [9.1..18.1]`）。
   - **升级 HMM + Viterbi 全局 4 阶段解码（`sleep_calibrator.py` v2）**：用生理转移矩阵（强惩罚 `AWAKE→REM`、`DEEP→REM`、`REM→DEEP`）+ Borbély 双过程超日节律先验替代独立 5 分钟窗，实机重跑 12-17（融合 87m 逐拍 IBI + 180m 1Hz 腕动）消除醒前虚假深睡段，输出 `01:53→05:57 / 244m`（深 `67m` · 浅 `110m` · REM `67m` · 清醒 `0m`，13 段）；新增 `compute_cohen_kappa()` 并在 12-13/14/15 完整原厂夜跑通内部自检。
   - **运动科学 `LnRMSSD` (7d SWC/CV) + 14 天睡眠规律指数 `SRI`**：依据 *Plews & Buchheit* 体系接入自然对数 `LnRMSSD`、7 日滚动均值/变异系数 `CV` 与个人最小有意义变化带 `SWC (±0.5 SD)`（实机 12-17 `LnRMSSD 3.829 vs SWC_low 3.997, z=-2.61, 7d CV 2.38%` 成功捕获此前固定 `-20%` 阈值漏掉的 `-19.6%` 自主神经抑制）；依据 *Phillips (2017) / Windred (2024)* 接入无边界畸变的连续 24h 匹配 `SRI (0–100)` 与循环睡眠中点标准差（实机 12-17 `SRI=31.4`, 中点漂移 `284.8 min`），全套单测增至 **`98 passed`**。
   - **双轨审计与 MAD 清洗 / 1 Hz 秒级去滞回 / 可回滚快照加固**：实机审计 12-17 全部 9 个 `0x01` 块证实未清洗漏拍伪差会把原始 RMSSD 抬高至 `93–197ms`，升级 `[350, 1600]ms` + 21 拍滑窗 **MAD 剔除** + 严格相邻拍差分后精准回落至 `43.6–63.5ms`（与手环 `inline1` 一致）；1 Hz `type=0x00` 秒级审计证实 12-16 五段原厂 18–33m `AWAKE` 中多段仅有 `3–4s` 翻身微动（`0.2%–1.2%` 活跃），同时检出 12-17 `01:55–01:56` 存在 `27s` 真实连续腕动并自动将入睡边界精准收束至 **`01:57→05:57 / 240m`**（深 `63m` · 浅 `110m` · REM `67m` · 清醒 `0m`）；新增 `sleep_calibration_history` 校准快照表与 `--revert` / `/api/mobile/sleep/revert` 一键无损回退，为 14 天 `SRI` 补齐 `consecutivePairs >= 6` 统计门控（低样本标 `preliminary` 不误报），全套单测增至 **`101 passed`**。
   - **外部 PSG 离线验证前期就绪**：已将 PhysioNet 开源临床黄金基准数据集 **Walch Sleep-Accel (2019, 31 例 Apple Watch + 30s PSG, 125 文件 / 2.35 GB)** 全量下载至独立研究目录并通过 100% SHA-256 校验，下一步将按小米手环 11 量化精度开展离线 PSG 交叉验证。
5. **文档与契约全面收口（非破坏性声明 + 一致性对齐）**：
   - 在 README 顶部补充双语「非破坏性、100% 可逆与原厂边界声明」（零硬刷固件、重装官方 App 即可恢复出厂）；统一 `README.md`、`README.zh-CN.md`、`DEV_LOG.md` 与 `docs/AI_AGENT_CLOSED_LOOP.md` 的项目主版本（`v2.2.0`）、MCP 协议版本（`miband-mcp v2.2.0` / 3 工具）、测试基线（`109 passed`）与已闭环卡点状态。
6. **真实户外 Connected-GPS 取证、1 Hz `Details v9` 入库对齐、两层可消融 GPS 去噪与 `中枢 v1.4.13`**：
   - **状态机优先根治 Connected-GPS 精确 60 秒断流 Bug**：首轮 27 分钟户外健走实测发现 `01_16_02_v2.bin` 仅录到前 60 秒（`60` 个轨迹点）；取证证实小米手环 11（`4.100.161`）未主动订阅时不推送 `WorkoutLiveStats`，导致 `BandWorkoutGpsBridge` 原 60 秒 `WORKOUT_ALIVE_TIMEOUT_MS` 看门狗精确在第 60 秒掐断手机 GPS。在 `中枢 v1.4.13` 中改为以 `WorkoutStatus`（`START/PAUSE/RESUME/STOP`）为权威状态源：**`PAUSE`（`status=1`）真关 `LocationManager` GPS 零耗电零漂移、`RESUME`（`status=2`）秒级重开并清空旧锚点以首个有效点重锚定**、`STOP` / 断连即时停机（仅保留 4h / 60m 暂停遗忘兜底）；手机端同步前置 Layer 1 门控（流式精度 `≤25m`、陈旧/重复时间戳 `≤10s`、步行模式 `>8.0 km/h` 单秒跳点剔除），并重写蓝牙桥上传完成与 Health Connect 同步结果的分类人话提示与实时界面刷新。
   - **拆包 40 KB `TYPE_SPORTS` `DETAIL_DETAILS v9` 入库 `sport_workout_samples` 与两层可消融 GPS 去噪**：在实测二进制中定位出 23 字节分段头（含 4 字节段间暂停分隔符）与精确 25 字节/秒的 1 Hz 遥测帧（`byte0 & 0x0F` 秒级步数、`byte1` 1 Hz 心率、`u16@+6` 0.1m 距离增量、`u16@+8` 步幅 cm，实测 2 段汇总 `726+809=1,535` 步、`471+327=798m` 与 Summary 100% 吻合）；新增 `sport_workout_samples` 1 Hz SQLite 表将手环秒级生理遥测与 GPS 经纬度按 `ts_sec` 对齐入库（NAS 实盘入库 `1,595` 秒，其中 `60` 秒双源融合、`883` 秒室内零步频）；`xiaomi_sports.py` 实现可独立消融的两层去噪（**Layer 1**：`acc≤25m` + 步行 `≤8.0 km/h` 跳点裁剪，实盘将门口毛刺 `10.57/10.86 → 8.00 km/h`、清除 8 个尖峰；**Layer 2**：1 Hz 零步频 `>=5s` ZUPT 锚定 + **步数恢复首个有效 GPS 点零跳变重锚定**，室内漂移消融测试由 43.9m 压回真实步行 21m 且换门出门无距离跳变）。
   - **顺带根治 3 处实盘数据瑕疵**：① 修复 `DailySummary v5` `standing` 3 字节为 **24-bit 逐小时站立位图**并加 `0..24` 范围哨兵防护（`12-16: 12846957→11h`、`12-17: 321→3h`，且修复 `upsert_daily_summaries` 允许合法值覆盖旧脏值）；② `append_mobile_timeline_events` 按 `(tsMs, kind)` 写入与读取双层去重（压缩 NAS 重复 `wifi_home_exit/enter`）；③ `build_day_activity_timeline` 优先加载结构化运动并从外出区间扣除重叠运动、将同段餐食自动融合进运动分段（消除 08:01–08:26 外出与 08:01–08:28 户外健走双条叠片）。
7. **PhysioNet Walch (2019) N=31 临床 PSG 离线 31 折 LOSO 交叉验证与 HMM 转移矩阵经验标定（[docs/PSG_VALIDATION_REPORT.md](docs/PSG_VALIDATION_REPORT.md)）**：
   - **硬件忠实 1 Hz 2-bit 量化零损失实证**：将 Walch 31 例（`13,226` 分钟 / `220.4` 小时临床 PSG）50 Hz 腕动严格降采样至小米手环 11 `type=0x00` 1 Hz 2-bit 编码，严格 31 折留一受试者（LOSO）交叉验证显示：`GBDT + Posterior-Viterbi (tw=0.25)` 达 **4 阶段 $\kappa=0.3991$（acc `65.5%`）、3 阶段 $\kappa=0.4544$（acc `75.7%`）、2 阶段 $\kappa=0.5007$（acc `92.0%`）**，与连续 50 Hz 加速度（`4-cls κ=0.3897`）对比**零信息损失**；纯线性无时长依赖 `LogReg + PV (tw=0.25)` 亦达 **4 阶段 $\kappa=0.3846$（3 阶段 `76.0%` / 2 阶段 `92.0%`）**。
   - **暴露并修复原启发式吃掉清醒段缺陷**：220.4 小时临床 PSG 经验转移矩阵证实 `DEEP↔REM = 0.0000`，同时暴露原手写矩阵把 `* → AWAKE` 压低了 `2–6×`、且 `tw=1.0` 会把 `1–4m` 短暂觉醒召回率压垮至 `7.0%`（碎片化夜 $\kappa$ 跌至 `0.334`）。据此将 `sleep_calibrator.py` 升级为 220h 临床 PSG 经验转移矩阵 + `trans_weight=0.50` + 1 Hz `maxBoutSec>=12s` 觉醒门控（同时实证跨设备时长协变量偏移，不盲贴 8h 实验室权重覆写手环 `0x01` IBI 频谱引擎），零训练生产引擎在 Walch 31 例上 `2-cls κ` 由 `0.159→0.332`（`+108%`）、清醒召回由 `9.9%→24.6%`（`2.5×`），并补齐 `DeskCoach` 基于 `pc_presence_history.jsonl` + 手环无步数起立信号 `last_active_ts` 的离席重置防误报机制（解决离席 9.5 分钟回座 12.5 分钟即误报久坐 58 分钟的实盘 Bug）。
8. **PhysioNet SLPDB（18 例 / 16 患者临床睡眠呼吸暂停 PSG / 85.0h / 36.8 万心拍）10 ms `0x01` IBI 频域增益与碎片化压力测试（[`scripts/eval_slpdb_psg.py`](scripts/eval_slpdb_psg.py)）**：
   - **硬件 10 ms `type=0x01` 量化保真度实证**：将 250 Hz（4 ms）临床 ECG 逐拍 R-R 间期精确量化至小米手环 11 `type=0x01` 10 ms 步长，并直接输入生产模块 `v6_highfreq.py` 计算特征：与 4 ms 临床 ECG 对比，`ibiHr r=1.0000`、`sdnnMs r=0.9998`、`rmssdMs r=0.9986 (MAE 0.55 ms)`、`sd1Sd2 r=0.9983`、`hfNorm r=0.9974`、`lfHfRatio r=0.9963`、`respRegularity r=0.9790`、`respRateBpm r=0.9320 (MAE 0.29 bpm)`，且下游 16 患者严格分组 LOSO（`slp01a/b`、`slp02a/b` 按患者合并零泄漏）分期 $\kappa$ **零量化损失**。
   - **量化证明逐拍 `0x01` IBI 频域/RSA 让纯心率分期 $\kappa$ 翻倍**：在无腕动纯心脏信号条件下，相对粗粒度 ~0.2 Hz 心率基线（Walch 口径），加入手环 `0x01` 10 ms IBI 频域/Poincaré/RSA 后 `LogReg + PV (tw=0.25)` 4 阶段 $\kappa$ 由 `0.1391 → 0.2566 (+84.5%)`、3 阶段由 `0.1560 → 0.3113 (+99.6%)`；`GBDT + PV (tw=0.50)` 4 阶段 $\kappa$ 由 `0.1576 → 0.3149 (+99.8%)`、3 阶段由 `0.1675 → 0.3497 (+108.8%)`、`Macro-F1` 由 `0.300 → 0.397`，直接证实 Walch 仅为手环完整 `0x00 + 0x01` 栈的保守下界。
   - **重度病理碎片化过平滑复现**：SLPDB 经验转移矩阵显示呼吸暂停患者 `LIGHT→AWAKE` 达 `9.19%`（健康人群 2.5×），`DEEP↔REM = 0.0000` 依然严格成立；`tw=1.00` 再次导致稀有分期崩溃（`DEEP F1` 腰斩 `0.204→0.108`、`REM F1` 跌至 `0.044`、`1–4m` 短醒召回跌至 `28.7%`），在健康与病理双队列独立锁定 **`tw=0.25–0.50`** 为最优带。
9. **Phone ⇄ NAS 自动主站接力租约 + 手机重连 `GET_SPO2` 巡检自愈（`中枢 v1.4.14` · `108 passed`）**：
   - **NAS 端自动 RFCOMM Ch5 租约仲裁（`daemon.py` + `cli.py`）**：新增 `evaluate_master_lease()`、`write_nas_master_state()` 与 `--phone-failover-timeout 1200`（默认 20 分钟）。手机桥在线时 NAS 守护进程静默保持 `STANDBY`（写 `nas_master_state.json`，零 RFCOMM 触碰、零抢链）；手机断连或心跳超 20 分钟自动拉起接管；手机恢复在线 15 秒内主动断链让权；已在 NAS 实机启动 `miband-ble-daemon.service` 并实证进入 `{"mode":"standby","reason":"phone_master_active"}`，补齐全生命周期状态机回归单测（`108 passed`）。
   - **Android 端重连 `GET_SPO2 (type=8, subtype=8)` 自愈巡检 + 通知防震动轰炸阀（`中枢 v1.4.14` / `android-bridge/`）**：补齐 `MiWearProto.encodeHealthGetSpo2()` / `decodeHealthSpo2Mode()` 与 `MiWearSppSession.getSpo2Mode()` 跨语言协议与单测，`BandBridgeService` 每次重连握手后主动查表并在非授权窗强关粘滞 `mode=2`；同步针对上午实机取证（87 分钟内微信连发 119 次、74% 间隔 `≤15s`）在 `BandNotificationFilter` 与 `BandNotificationListenerService` 新增 **手机亮屏自动静音（`PowerManager.isInteractive`）** 与 **同会话 30 秒防连震冷却（自动剥离未读数后缀，来电始终豁免）**，并随心跳向 NAS 上报 `notifCount` / `notifSuppressed`；NAS `mobile_bridge.py` 新增按电量变化/整点增量落盘的 `battery_history.jsonl` 及 `summarize_battery_history()`，全套单测增至 `109 passed`。
   - **自适应个人心率基线「卧床休息 / 卧床刷手机 / 闭目静休」识别（`mobile_bridge.py` + `中枢 v1.4.15`）**：基于当日睡中与书房办公实测心率自动计算个人静卧过渡带上限（实盘 12-17 睡中 64 vs 书房 90 → 阈值 `80.9 bpm`），叠加连续 ≥12m 零/低步数与腕动轻静门控，无需陀螺仪即精准补全全天 5 段共 225 分钟卧床休息（睡前躺平、醒后赖床、午睡前放松）；手机端 `中枢 v1.4.15` 新增零权限零射频唤醒 `PhoneScreenMonitor`（过滤 `<15s` 通知亮屏瞥视，随 3m 心跳静默捎带 `phone_screen_on/off`），在 NAS 自动拆分 `卧床刷手机` 与 `闭目静休`。
   - **全自动入库睡眠校对 → 手机原位重绘 Google Health 闭环（`sleep_calibrator.py` + `mobile_bridge.py` + `raw_store.py` + `中枢 v1.4.15` · `111 passed`）**：以后每次睡醒经手机桥上传 `raw-bin` 至 NAS 后，`ingest_mobile_raw_bins()` 立即调用 `auto_calibrate_recent_sleep_sessions()` 以我们自研 PSG 标定 HMM + 10ms IBI + 1Hz 腕动引擎自动优化校对原厂睡眠（写 `algo_calibrated` 并防后续旧包覆盖、保留无损回滚快照与原 `client_record_id`）；并在返回 `calibratedSleeps > 0` 时由手机 `BandBridgeService` 立即触发 `HealthConnectSyncManager.syncIncremental(forceReplaceSleep = true)`，自动先删后插把校对后的 4 阶段睡眠无重复原位更新至 Google Health Connect（同步实机校准当日下午 `14:10→17:11` 3h 无分期睡眠，输出 `D=37/L=98/R=40/W=6` 完整 19 段两周期结构）。
   - **手机桥深度续航排障与三项零损省电重构（`android-bridge` + `中枢 v1.4.16`）**：基于 `battery_history.jsonl` 逐格掉电取证（全天 `0.87%/h`、午睡底噪 `0.58%/h`、`17:14–18:36` 峰值 `1.46%/h`）定位并根治三处隐蔽软件耗电源：① 修复 `MiWearSppSession.sendRpkMessage` 每次回包重发 `SYNC_PHONE_APP_STATUS(1)` 反复触发手环 Vela `conn.onopen` 引发的 **10.6 Hz 乒乓死循环风暴**（实盘 2 分钟轰出 1,385 次 `focus_state`），改为仅对首次/未同步应用发一次状态帧、回复来信零重发；② 为 `SetSpo2Mode(2)` 增加手机本地协程 + `AlarmManager.setAndAllowWhileIdle` 防 Doze 双重精确 4 分钟关停定时器，消除 Android Doze 下红光血氧超窗滞留；③ 新增 `BandRadioPowerPolicy` 将 3 分钟 HTTP 心跳与蓝牙 `fetchBattery()` 彻底解耦（480 次/天 → 搭 `raw-bin` 顺风车，单独射频唤醒归零），日常 `raw-bin` 跳过冗余 `FETCH_PAST`（仅重连/换日/每 3h 扫描），息屏超 25 分钟自动降频至 45 分钟同步并在亮屏醒来后立即补传。
   - **零手环耗电后台自动运动识别升级（`%HRR` + 手机 `ActivityRecognition` + 自动直写 Health Connect，`中枢 v1.4.17` · `114 passed`）**：手机端新增 `PhoneActivityMonitor` 接入 Android 硬件 Sensor Hub 低功耗 `ActivityRecognition` Transition API（`ON_BICYCLE / WALKING / RUNNING / IN_VEHICLE / STILL`，显式 Intent + `FLAG_MUTABLE` 兼容 Android 14/15，静默捎带心跳上报）；NAS 端 `mobile_bridge.py` 升级为个人 14 日中位数 RHR 的 **Karvonen `%HRR` 储备心率模型**（`resolve_personal_hrr_baseline` + `detect_auto_workouts`），将零步数骑行与原地力量/壶铃（支持 3 分钟组间歇）精准解耦并屏蔽乘车误报，同时把已沉淀（结束 `≥10m`）且与原厂运动去重的自动识别训练直接导出至 `workouts[]` 自动同步 Google Health Connect `ExerciseSessionRecord`（5 日实盘回放 0 误报，全套 `pytest` 增至 `114 passed`）。
   - **腕上壶铃计次算法实盘根治双计与重量 UI 清晰化（`band-focus-rpk v0.2.11` · `rpk-shared/kettlebell.js`）**：基于 5 kg × 50 次（87 秒、`peakG = 3.88g`）实测误计为 81 次（1.62×）的实盘样本定位根因——原 `Math.abs(mag - g0)` 将单次摇摆底端正向过载（`+2.5g`）与顶端失重漂浮（`-0.75g`）折叠成双峰导致一摆两计，叠加 `buzz("short")` 震动无消隐窗口与看表抖动误触发；重构为纯函数有符号低通 EMA 状态机 `rpk-shared/kettlebell.js`（仅正向过载触发 + 2 样本持久化 + 自适应峰值门槛 + 200 ms 震动消隐 + 950 ms 不应期，Node 4 场景仿真 50/20/30/0 零误差），并将重量选择改为 `重量 X kg` + `±1 kg` 微调与 `5kg/8kg/12kg/16kg` 清晰单位预设，经手机桥无线 OTA 刷入手环并修正当日 NAS 记录。
   - **早期轻睡入睡前扫升级与 Android Doze 夜间假外出双端根治（`sleep_calibrator.py` + `mobile_bridge.py` + `中枢 v1.5.11` · `116 passed`）**：针对 12-18 实盘入睡复盘（`01:59` 呼吸放松结束、`02:03` 心率断崖入睡，但 `02:39–02:42` 轻睡微波动 73–74 bpm 曾挡住前扫），将 `detect_calibrated_boundaries` 前扫心率上限优化为 `min(sleep_hr_med+7, rhr+12)` 并接入 `mobile_timeline.jsonl` 手机息屏底线防侵占睡前刷手机，全自动将 12-18 睡眠从原厂 `02:45→05:15 (150m 无分期)` 校准为 `02:03→05:24 (195m 净睡 · D55/L96/R44/W6 · HRV 46ms)` 并自然触发新生物日周期；同步双端根治夜间手机进 Doze 休眠 Wi-Fi 导致睡眠显示为「外出活动」的双重漏洞——手机端 `HomeContextMonitor` 新增 `LanProbeOutcome.INCONCLUSIVE_DOZE`（息屏/Doze 未切蜂窝网时保态不发假离家），NAS 端 `_emit_outing()` 扣除睡眠区间并过滤零步数息屏假外出，全套 Python 单测增至 `116 passed`。
   - **昼夜节律主动护栏与 14 天 SRI 漂移引擎落地（`intervention_agent.py` + `mobile_bridge.py` + `config.py` · `121 passed`）**：基于多年可穿戴纵向基线复盘，在主动干预引擎与手机心跳下发闭环中落地三层昼夜节律防失控护栏：① **深夜专注熔断（`late_night_focus_cutoff`，默认 `02:30` / `03:30+` 两级升级）**，仅在手环明确清醒、电脑/腕端存在真实活跃证据且当晚尚未入睡时触发，熟睡或早醒后严格静默；② **通宵次日防过午锁死与午后控睡护栏（`post_allnighter_noon_guard`）**，识别醒过 `12:00`、极晚短睡及短主睡后 `12:30–16:30` 午后易昏睡窗口，阻断“补觉清空睡压→次晚再通宵”锯齿反弹；③ **增强 14 天滚动 Phillips `SRI` 与早期漂移监控（`circadian_sri_drift`）**，统计近 14 天 `≥2h` 入睡跳变、极晚睡、过午起与连续晚睡前科；同步修复 `_emit_outing()` 对车载蓝牙驾驶夹断外出段的保留逻辑，支持通过 `MIBAND_USER_HR_MAX` 与 `MIBAND_CIRCADIAN_*` 环境变量按个人历史心肺/作息基线定制，全套 `pytest` 增至 **`121 passed`**。
   - **多年 GPS 轨迹地理标定引擎与本地卫星交互地图看板（`geo_calibration.py` + `web_assets/tracks_map.html` + `web_console.py` · `125 passed`）**：新增纯标准库地理标定模块 `geo_calibration.py`，提供 ① 精确 `WGS-84 ↔ GCJ-02` 跨区坐标防护（中国大陆自动转换、海外保持纯 WGS-84）与度分秒 DMS 解析；② **野外无路保真型 OSRM `/match` 几何贴路引擎**（路网偏离 `≤60m` 贴合道路中心线消除漂移，`>60m` 或无路区严格保留原始 WGS-84 并高亮标注野外越野段）；③ **Gemini API `Grounding with Google Maps` 语义地点标定**（支持自动降级免费 OSM Nominatim 反查）与 **多格式野外点位导入器（`.kml/.kmz/.gpx/.csv/.geojson`）+ 历史轨迹空间交叉匹配**；④ 私有 NAS 控制台新增 `/tracks` 多底图（Esri 卫星/地形/OSM）交互地图看板，且标定地点通过 `lookup_calibrated_place()` 自动反哺中枢外出时间轴，全套 `pytest` 增至 **`125 passed`**。

---

## 阶段二十：v2.3.0 8 年纵向生理档案、家庭隔离看板与生产级健康同步加固（2026-12-18）

本阶段围绕「多年多设备历史资产沉淀、家庭多成员隐私隔离、复杂实盘边界故障根治与安全加固」推进：

1. **混合地理语义标注与多边形野外点位渲染（`44fde7e` / `08012f9` / `16b4668`）**：
   - `/tracks` 看板升级为 OSM + Gemini 混合标注、支持 `public_ref` 参考点图层、右键自定义地点标定、起止 `routeLabel` 生成与多年度轨迹上限提升；完整解析并渲染 KML / GeoJSON `Polygon` 矿区/野外边界。
2. **家庭成员物理只读隔离看板、Google 时间轴 & Apple Health 流式导入与 8 年实证报告（`d7e16ba` / `c5509aa` / `2df9095` / `c98ea01`）**：
   - 新增 `family_vault.py` 与 `/family` 只读看板（SQLite `mode=ro` 成员目录物理隔离，零交叉污染）；
   - 新增流式 `scripts/import_apple_health.py` 与 Google `Timeline.json` 导入器，自动按 `HKTimeZone` 元数据逐晚还原跨时区真实入睡/醒来时钟，并对 watchOS 睡眠硬截断做 HR/步数多传感器去截断；
   - `geo_calibration.py` 新增 **几何足球场自动识别器（`classify_pitch_football_track`）**，通过中心填充率 `centerFillPct` 与折返率 `reversalPct` 从普通“跑步/步行”轨迹中自动捞出踢球比赛；
   - 沉淀脱敏长文实证案例 **[docs/LONGITUDINAL_PHYSIOLOGY_CASE_STUDY.md](docs/LONGITUDINAL_PHYSIOLOGY_CASE_STUDY.md)**，用 8 年三代穿戴数据实证厂商云四大结构性缺陷（静默同步残缺、睡眠硬截断、跨厂商锁死与多运动误分类）。
3. **复杂实盘遥测精修、非环回安全 fail-closed 与数据库/同步硬加固（`7737664` / `9f27ef9` / `4bdab90` / `c9ae461` / `d489a86` / `8df7b81`）**：
   - **遥测与恢复追踪（`7737664`）**：优化睡前呼吸放松后入睡判定、新增手机 VPN 抖动防误报外出护栏、晚间卧床识别、午睡切分以及只读病后恢复期追踪（`evaluate_illness_recovery_tracker`）；
   - **安全与网关加固（`9f27ef9`）**：NAS `:8788` 非环回访问全面 fail-closed 强校验 Bearer 令牌，PC 心跳 `/api/pc-presence` 支持读取统一网关令牌文件；
   - **SQLite、补剂幂等与 DailySummary 哨兵边界（`4bdab90` / `c9ae461` / `d489a86` / `8df7b81`）**：
     - 全量 `HealthRawStore` 连接改用 `contextmanager` 自动关闭句柄杜绝泄漏；补剂打卡支持客户端 `event_id` 与时间戳双重幂等校验；
     - 拦截跨日零点 `DailySummary v5` 归档清零覆写、保护 `upsert` 期间有效 RHR 与心率极值、按分钟 PPG 步数/心率对账，并加固 `DailySummary` 哨兵上限与 fail-closed 归档保护；
     - `readinessScore` 正式纳入睡眠碎片化惩罚、单调昼夜节律风险扣分与夜间最低 HRV（`minSessionHrvMs`）。

---

## 阶段二十一：v2.4.0 全场景进阶专业运动遥测体系、三端主库合拢与双推闭环（2026-12-19）

本阶段将运动分析从「单一足球复盘」全面升格为**全场景进阶专业运动数据体系（Pro Sports Telemetry）**，覆盖跑步、越野/徒步、公路骑行、游泳、力量/壶铃/HIIT 与球类对抗：

1. **步行模式慢跑 GPS 保真、v9 遥测升级与跨运动统一 ACWR（`b7b40bf` / `81fdfdf` + `中枢 v1.5.14`）**：
   - 修复步行模式提速慢跑被 GPS 速度上限误裁的问题（`中枢 v1.5.14` 同步引入 Scoped `WakeLock`、时间轴事件单飞冲刷与基于采集时间的 `raw-bin` 增量跳过）；修复运动后恢复期高心率误触发二次自动运动；表盘定时器调优为 25s + 按需刷新，WorkBench 401 鉴权错误显式告警；
   - `xiaomi_sports.py` 与 `football_store.py` 升级 1 Hz `Details v9` 卡尔曼-RTS 平滑、小场足球适配、代谢功率核算与跨多运动统一 28 天 EWMA ACWR。
2. **三端 8 年历史主库无损去重合并与实盘上线（`vault_merger.py` · `16a5cf2`）**：
   - 法医审计实证历史 Apple Health 库因 iCloud 空间耗尽存在大段数据空洞，且 2023 年过渡期混有佳明 Connect 搬运副本与幽灵空天；
   - 新增幂等无损合并器 `vault_merger.py`，保留原始包只读冷归档，将佳明 Connect（2018–2023）、原机 FR935（2019–2023）、Apple Watch（2023–2026）与实时小米手环 11 统一合拢进 NAS 单一主库 `health_raw.db`（实盘日汇总 `2,108` 天、睡眠 `1,726` 段、运动 `475` 场、体征 `408` 条，真实 8 年最高心率 `202 bpm`），并加装 `source NOT LIKE 'archive_%'` 隔离护栏严防历史归档误推 Health Connect 或日常 Webhook。
3. **Garmin `.FIT`/25 Hz IMU 解码、多部位摆臂去噪下限实测与上臂刚体补偿突破（`garmin_fit.py` / `imu_denoiser.py`）**：
   - 新增零依赖纯 Python `.FIT` 解码器 `garmin_fit.py`（CRC-16、1 Hz GPS/心率/海拔/步频/HRV + 25 Hz CIQ `SensorLogger` `mesg 162/164/165/167` 与开发者字段）；
   - 在真实多部位 50 Hz 开源基准（MHEALTH N=10 腕/胸 + RealWorld HAR 50 Hz 前臂/上臂/腰/胸跑跳）上跑通四组摆臂去噪下限实测：证实单腕 3 轴存在 `+6.80 m/s²` 向心偏置（适合宏观 `PlayerLoad`、`r=0.932`）、双臂标量平均因向心项偶对称失效、而**上臂 6 轴刚体杠杆臂补偿（`lever_arm_compensate()` + 低 $\beta$ Madgwick）将起跑/冲刺误差从 `1.78` 骤降至 `0.37 m/s²`（`r=0.936`，峰值误差 5.6%）**，追平腰部真值（`0.38 m/s²`）；同步落地实场 25 Hz CIQ 采集模板与分析脚本。
4. **全场景专业运动科学算法补齐（`pro_sports.py` · [docs/PRO_SPORTS_ALGORITHMS.md](docs/PRO_SPORTS_ALGORITHMS.md) · `160 passed`）**：
   - 新增零依赖 `pro_sports.py` 填补 8 大主流专业耐力与综合运动科学算法（全部带防造假质控门控）：
     - **Minetti (2002) 坡度代谢代价、GAP、30s 四次方 NGP 与爬升 VAM**；
     - **Joe Friel / TrainingPeaks 有氧解耦（`Pa:Hr`）、效率因子（`EF`）与后程步频/步幅漂移**；
     - **ACSM + Swain (1998) 亚极量户外跑步 $\text{VO}_2\max$** 与 **Uth (2004) 静息锚点**；
     - **Jack Daniels & Gilbert (1979) VDOT 跑力、5K–全马二分预测与 E/M/T/I 配速带**；
     - **最大平均速度曲线（MMP `10s..60m`）与 2 参数双曲临界速度（`CS` / `D'`）**；
     - **Di Prampero / Osgnach 通用代谢功率** & **Martin (1998) 公路骑行机械功率 + Coggan 30s `NP`/`VI`**；
     - **Coggan PMC（`CTL` 42d / `ATL` 7d / `TSB` Form / 7d 爬坡率 / 全史峰值）+ `hrTSS`（带 12h/450 防忘停表硬上限）+ Foster (1998) 周单调性（`>=2.0` 过训/生病预警）与应变**；
     - **Seiler 3 区间强度分布（TID）与 Treff (2019/2024) 极化指数（`PI > 2.0`）**；
   - 接入 `ingest_garmin_fit_upload()` 自动计算并回写 `proMetrics`，新增 `GET /api/mobile/sports/pro-profile`（及 `/api/sports/pro-profile`）全史进阶画像接口并已在 NAS 实盘验证通过。
5. **手机端多设备合拢与双路推送闭环（`中枢 v1.5.15` · `ce24579`）**：
   - 新增 `SportsTrackSyncManager.kt` 与 **「进阶运动合拢（.FIT / .GPX）」** 卡片：支持 SAF 自动目录监控（兼容 Gadgetbridge / 佳明目录）、手动导入及系统「分享 → 中枢」直入，SHA-256 本地防重 + 30 分钟后台静默扫描；
   - 上传至 NAS `POST /_miband/api/mobile/sports/upload-track` 后与 ±10 分钟手环 11 运动自动合并（`merged_garmin935_miband11`），立即触发 Health Connect 增量同步并复用同一 `clientRecordId` 原地更新（设备元信息标记 `Garmin Forerunner 935`），实现 **一路入 NAS 主库、一路推 Google Health Connect，零重复记账**；
   - 全场景四阶段路线已落盘 **[docs/PRO_SPORTS_TELEMETRY_ROADMAP.md](docs/PRO_SPORTS_TELEMETRY_ROADMAP.md)**、实证脱敏合拢与校准案例集落盘 **[docs/REAL_WORLD_MERGE_AND_CALIBRATION_CASES.md](docs/REAL_WORLD_MERGE_AND_CALIBRATION_CASES.md)**，并同步 `android-bridge/` 采集期增量跳过补丁与 **[docs/FOOTBALL_POD_HARDWARE_SPEC.md](docs/FOOTBALL_POD_HARDWARE_SPEC.md)**。
6. **运动解析深度审计清零：12 项实盘 Bug 修复 + 4 项方法学升级（`84a49e7` · `162 passed`）**：
   - **4 项方法学升级**：① `smooth_gps_kalman_rts()` 默认开启并保留状态速度、兼容 10 Hz 采样（修复 `dt=max(1.0)` 导致 10 Hz 速度放大 10 倍）；② `scan_football_inbox()` / `_fuse_band_hr_into_points()` 自动将手环 1 Hz 心率融入裸 GPX（`<10%` 匹配率拒塞），`write_workout_gpx()` 写入 `<gpxtpx:hr>`/`<speed>`/`<hAcc>`；③ `compute_28d_load_trend()` 升级为 **84 天零初始化 EWMA ACWR** 并拆分内部心肺 TRIMP 与外部机械负荷（根治第 28→29 天休息日 ACWR 断崖暴涨，并将成熟高负荷 `ACWR ≥ 1.50` 纳入 `readinessScore` 扣分）；④ `compute_hr_motion_residuals()` 升级为 **3 档情景分离 Brage 心率-动作残差**（睡眠 / 运动后 EPOC / 清醒严格隔离互不串台，精准检出夜间 `SLEEP_HR_ELEV` 发烧异常且不再把运动后恢复期误报为压力）。
   - **12 项审计 Bug 修复**：根治 Watch `0.995s` 采样撞秒造出 2× 假冲刺；静止 0 步禁止 `dist_dm` 漏出 `28 km/h` 假极速并结合实测步幅裁剪慢跑尖峰，同时放行足球 `23.4 km/h` 冲刺、骑行 0 步距离与公开水域游泳距离；`HRR-60s` 补齐 60s 末段防再加速门控；防止残缺 60s GPS 覆写完整 Summary 并实现同批次 ±10s 运动自动归并；修复 `list_sport_workouts(limit=N)` 按最新 N 条升序返回；修复 `upsert_match` 重算心肺负荷与校准文案；补齐 `test_football_bridge.py` / `test_xiaomi_sports.py` 大回归套件，全套 Python 单测增至 **`162 passed`**，公开库隐私审计 `0` 命中。

---

## 阶段二十二：v2.5.0 睡眠分期算法 v2.1、双档自适应血氧与零耗电生病预警、`中枢 v1.5.16` 防泄漏闭环（2026-12-19 → 12-20）

围绕实机使用中暴露的两个核心痛点——“单场睡眠深度占比虚高至 `40.8%`”与“日常血氧省电 vs 生病期密集监测的权衡及 `mode=2` 边界泄漏风险”，完成两轮架构级升级，并通过作者自组织的多轮隔离上下文 AI 内部自审（非第三方独立机构背书）与全量单测回归落盘上线：

1. **睡眠分期算法 v2.1（`b113a57` · 4 轮内部隔离上下文自审 + 305.4h 双 PSG 离线盲测）**：
   - **Signal A（3 阶段留一法光学滑移清洗 + 逐分钟 `sqi`）**：针对手环 11 实测 40 ms 粗量化与腕部滑动丢拍/双拍伪差，以硬件滤波分钟心率（`60000 / act_HR`）为参考锚点，避免漏拍段局部中位数反转反杀真拍，同时不误杀平静深睡期的 40ms 量化平直串。
   - **Signal B（跨文件 `±2s` 长包优先块去重 + 连续块时钟对齐）**：先按更长载荷跨文件合并去重再解码心跳，按连续块跨度比例对齐时钟（末块按前序中位比率 `~595.4/600` 兜底）。
   - **Model C/D/E（去趋势心率、迷走/静止硬门控与前向唤醒护栏）**：当晚前 25% 呼吸规律度严格绑定静止 + 迷走（`mot`/`LF/HF`）硬门控；短睡采用限斜率（`±2.5 bpm/h`）Theil-Sen 鲁棒回归、长睡采用 `±120m` 双向限速去趋势；引入 SQI 折权 `SD1/SD2`、锁定真入睡点的 10–45m 渐进 REM 放开、>3.5h 后程 Process-S 衰减与摘表/亮屏/1Hz 前向唤醒护栏。
   - **实盘重算验收**：在 `4ms / 40ms / 40ms+slippage` 305.4h 双临床 PSG 盲测达标后，对 NAS 近 12 场真实小米手环 11 睡眠执行无损重算（保留全库备份），虚高场次深度睡眠由 **`127m (40.8%)` 收敛至 `61m (19.2%)`**（浅睡 `219m` / REM `37m` / 清醒 `7m`），同时提取出高稳定度的夜间呼吸率基线（`~11.7 次/分`）。
2. **运动 v3 双表合拢与策略加固（`e253e8e` / `ee8d74b`）**：
   - 新增 `sport_workouts.gps_valid_sec` 覆盖护栏与迁移回填、GPX 原始轨迹归档镜像（`archive_raw_track_file`）、FR935 `.fit` 先传后补手环心率回填（`backfill_pending_match_hr`）、非足球双表去重与收件箱影子缓存、Web 手动上传个人 HRR 基线、Brage 残差排除 `football.db` 与 `focus_state.json` 壶铃恢复窗，以及夜间睡眠心率异常抬高（`sleep_hr_elevation`）策略决策。
3. **双档自适应 `SmartSpo2Scheduler` 与零耗电早期生病预警（`de73998` / `2a6ebca` · 4 轮内部隔离上下文自审 · 该节点全量 `185 passed`）**：
   - 先增设 `MIBAND_MOBILE_SMART_SPO2` 开关验证 2h52m 零血氧采样对照（`72%→70%`），随后在 `smart_spo2.py` + `daemon.py` 上线双档自适应调度：
     - **日常省电档（`normal`）**：清醒静坐每 **3h (`10800s`)** / 睡眠每 **2.5h (`9000s`)**，日耗 `<1%`；
     - **零额外耗电 4 信号早期生病预警（`elevated_auto`：睡眠 `45m / 2700s`、清醒 `60m / 3600s`）**：每 15 分钟联合检查夜间睡眠中位心率（`≥+5.5 bpm`）、夜间 HRV（`LnRMSSD < SWC_low` 且 `z≤-0.8`）、严格睡眠窗内 v6 夜间呼吸率（`≥+2.0 次/分`，`spo2_rr_cache.json` 按场次缓存）、近 18h Brage 非运动静息/睡眠心率残差；`≥2` 项触发证据锚定 36h 升档（次日出现完整 `≥4h` 健康睡眠则自动提前恢复省电档）；
     - **单次低血氧 15 分钟确认复测**：静息 `≤94%`（含单次 `≤91%`，过滤运动伪影）触发唯一一次 15 分钟确认复测（`retestedSpo2TsMs` + 90m 冷却防死循环，中间正常读数打断连续确认）；`windowHistory` 封顶 `opened_at + window_sec + 30s` 使 `stuck_all_day_guard` 既不误杀合法 15m 复测也不因离线延迟关窗致盲；
     - **并发安全与手动接口**：`AutoPushStateStore` 与 `spo2_rr_cache.json` 升级可重入每路径 `RLock` + POSIX `flock(2)` 深度计数锁（内部第二轮自审检出并根治了 Linux 同线程双 fd `flock` 自死锁，并补齐 Windows CI 模拟 POSIX `flock` 回归测试）+ `mkstemp` 唯一临时文件 + 字段级原子合并；上线鉴权接口 `GET /api/mobile/spo2/status`（`?refresh=1` 30s 节流）与 `POST /api/mobile/spo2/mode`（`sick`/`normal`/`auto` + 12h 静默且允许更新低血氧突破）以及只读 `/api/desk-status` 最小摘要；NAS 实盘联调已开启 `MIBAND_MOBILE_SMART_SPO2=1` 运行验证通过。
4. **Android `中枢 v1.5.16` 血氧防泄漏加固与无线 ADB 实机安装（`fc6d495`）**：
   - 修复 `BandBridgeService.kt` 四类潜在 `mode=2` 粘滞边界：改用单调时钟 `SystemClock.elapsedRealtime()` + `spo2Lock` 同步；仅在 `setSpo2Mode(0)` 成功后清零 deadline；断连重连 `GET_SPO2` 巡检见 `mode=2` 一律强关 `mode=0`；`stopBridgeCleanly()`/`onDestroy()` 通过 `!loopJob.isCompleted` 将拆链关窗所有权留给 `runConnectionLoop` 的 `finally` 块，严格在关 socket 前发送 `setSpo2Mode(0)` + 150ms RFCOMM 刷新；`ACTION_CLOSE_SPO2_WINDOW` 持有 10s `PARTIAL_WAKE_LOCK`（带 `invokeOnCompletion` 兜底释放）；同步 `MiWearProto.kt` proto3 默认 `0` 解码至双仓，构建 `Zhongshu-v1.5.16.apk`（`versionCode=43`）并经 Wi-Fi ADB 实机覆盖升级验通。

---

## 阶段二十三：v2.5.1 安全与反熵棘轮收口、醒前持续亮屏前裁与晚到证据自动重算、深专注 `0x1A` 同步（2026-12-21 → 12-24）

1. **多用户隔离临床看板、安全加固与代码信息密度反熵棘轮（`ec8a60f` / `2159ac1` / `33428d2` → `a6d2768`）**：
   - 收口多用户 HMAC RBAC 临床账本 Web UI 与原生 `health://guide/interpretation` MCP 解读指南；完成存储型 XSS、Zip 导入体积上限、Docker/PowerShell 边界与 Release 工作流最小权限加固。
   - 执行 4 轮代码信息密度脱水与架构拆分：拆出零债务子模块 `mobile_timeline.py` / `football_geo.py`，公开 `store.connect()`，收窄 `126/132` 处宽泛 `BLE001` 捕获，将全仓 Ruff 存量基线压低 `-340` 并通过 `scripts/check_ruff_baseline.py` 锁定在 `726` 零回退，同时落地 `tests/test_density_ratchets.py` 守卫核心大模块 LOC 上限与红线模块完整性。
2. **睡眠醒前持续卧床亮屏前裁、晚到证据自动重算与生物周期原地刷新（`a2b2ac6`）**：
   - **三层叠加根因复盘**：实盘复现「凌晨 4:32 已醒并在床上持续玩手机近 2 小时，却被显示为 05:38 醒」的完整现场——① `raw-bin` 比 `POST /api/mobile/timeline/events` 早到 `168 ms` 且 `v6.bin` 晚到 `17 min`，导致首次自动校准拿不到亮屏和 1Hz 高频证据反而向后多扩了 `20 min`；② `auto_calibrate_recent_sleep_sessions()` 此前跳过 `algo_calibrated` 且 `sleep_cycle_state.json` 单日锁死，晚到证据永远无法触发二次校正；③ `detect_calibrated_boundaries()` 仅在醒前亮屏时拦住外扩，不会将固件偏晚的 `raw_wake_ms` 向前裁剪回真实亮屏起手时刻。
   - **三处闭环修复**：
     - **`sleep_calibrator.py`**：新增 `_load_phone_screen_events` / `_merge_phone_screen_spans` / `_sustained_pre_wake_screen_on`（`≥10 min` 持续亮屏、`≤3 min` 短闪合并、`≥5 min` 醒前窗），自动前裁醒来边界并同步重算收缩窗 HRV；内置 `_has_long_still_sleep_run`（连续 `≥25 min` 零步数静息低心率门控）杜绝系统漏发 `SCREEN_OFF` 误裁；开放近期 `algo_calibrated` 会话基于原始基线的幂等重评（仅在时间/总睡/清醒变动或晚到 `v6.bin` 出现新分期时落盘，严守 `manual_calibrated` 与原 `client_record_id` 不变）。
     - **`v6_highfreq.py` + `mobile_bridge.py` + `web_console.py`**：`load_v6_highfreq_for_window()` 暴露 `latestFileMtime` 支撑单次幂等重评；`POST /api/mobile/timeline/events` 接入 `ingest_mobile_timeline_events()`，晚到 `phone_screen_*` 与晚到 `v6.bin` 均自动触发校准重检、生物周期刷新与营养接口重推。
     - **`band_bridge.py`**：新增 `_resolve_same_day_locked_cycle()`，当日内主睡眠因自动校准前裁/修正醒来时刻时原地更新 `anchorTs`/`anchorLabel`/`sleepMin` 并严格保留原 `key`，确保 `water_state.json` 当日喝水计数绝不重置。
   - **实盘与回归验收**：在 `test_sleep_doze_fixes.py` 补齐 3 组端到端回归（含 168ms 竞态、短看时间不误裁、漏 `SCREEN_OFF` 深睡护栏、短闪合并、晚到 `v6.bin` 单次幂等重算与 `manual_calibrated` 保护）；NAS 实盘上线后该晚睡眠由 `00:15→05:38 (311m)` 准确修正为 `00:20→04:32 (249m, HRV 55ms)`，表盘与 Health Connect 原位无重复同步，两段卧床玩手机恢复显示。
3. **深专注运动（`0x1A` / `deep_focus`）解析与 `algo_calibrated` 回笼觉续睡解锁（`5235fa3`）**：
   - 在 `xiaomi_health.py`、`xiaomi_sports.py`、`pro_sports.py` 同步 `SUBTYPE_ESPORTS_FOCUS = 0x1A`（`deep_focus`）解析与 5 档专注心率带提取，并在耐力/球类 PMC、ACWR 与亚极量 $\text{VO}_2\max$ 统计中自动隔离非体能专注记录；
   - 在 `raw_store.py` 补齐 `_unlock_and_extend_algo_sleep()`：当用户醒后短暂间隙再次回笼觉续睡超过 `15 min` 时，允许新固件会话解锁覆盖旧的 `algo_calibrated` 截断记录，后续再由自动校准器统一重算完整整晚睡眠；全仓测试增至 **`201 passed`**（Ruff 债务维持 `726/726` 零回退）。

---

## 当前遗留卡点与后续改进路线

### 1. 已明确但待实机观测的边界
1. **小米手环 11 `v2.5.0 / v1.5.16` 稳定态纯净续航基线**：高频算法迭代暂告一段落后，择机开展 48–72h 零 OTA 手机主站净续航基线（预期 `0.20–0.25%/h`），同步实测双档自适应血氧日常 `<1%/天` 开销与零 `mode=2` 泄漏。
2. **Garmin Forerunner 935 硬件锁边界**：原厂固件与 Connect IQ 封锁第三方读取陀螺仪，软件侧最高可挖掘 `25 Hz 3 轴加速度 + 1 Hz GPS + 外接 BLE 0x180D 心率 + HRV`；完整 10Hz GNSS + 100Hz 6 轴高动态运动需留给 Phase 3 便携 Pod。

### 2. 下一阶段改进方案（详见 [docs/PRO_SPORTS_TELEMETRY_ROADMAP.md](docs/PRO_SPORTS_TELEMETRY_ROADMAP.md)）
- **优先待办（前端交互与信息架构二次重构）**：
  1. 一体化健康检视台（`/app/health/`）的后端多用户隔离、服务内置通用 Agent 解读指引（MCP `instructions` + `health://guide/interpretation` Resource + HTTP `/api/agent/interpretation-guide`）及宿主 App `v1.5.17` 路由已收口上线；
  2. **待办**：结合手机端与桌面端实机使用体验，对前端交互动线、信息层级、移动端手势与高频录入流程做二次重构（视觉原型与演示截图继续严格仅使用模拟数据，不动现有后端接口与隔离契约）。
- **Phase 1（旧 FR935 数据线到货即执行）**：
  1. 挂载 FR935 原机存储全量扫描并增量补齐官网导出包遗漏的原始 `.FIT`；
  2. 侧载自研极简 25 Hz CIQ 录制器，在同一场跑步与变向冲刺中实测手腕 vs 上臂 25 Hz 去噪下限，并验证外接小米手环 11 BLE 心率广播。
- **Phase 2（多运动进阶看板 UI）**：
  1. 在 NAS Web 控制台接入已上线的 `/api/sports/pro-profile`，呈现全运动 Coggan PMC（CTL/ATL/TSB）、Foster 单调性预警、Seiler 极化分布、跑步 GAP/Pa:Hr/VDOT、骑行功率/VAM 与球类专项战术子视图；
  2. 积累 14–30 晚自由佩戴 `0x01 IBI + 0x00 1Hz` 夜间数据，解锁个人自监督发射层校准与高统计效力 `SRI` 周报。
- **Phase 3（可选便携专业运动 Pod，见 [docs/FOOTBALL_POD_HARDWARE_SPEC.md](docs/FOOTBALL_POD_HARDWARE_SPEC.md)）**：
  1. 基于 `nRF52840 + u-blox MAX-M10S (10Hz) + ICM-42688-P (100Hz 6轴) + W25Q128JV (16MB)` 打造后腰夹/上臂带双形态通用运动 Pod，支持 BLE `0x180D` 心率直连与 `FPOD v2` 容器；
  2. 若后续获批 PhysioNet 受限数据集 DREAMT (2024, N=100) DUA，在同一协议下跑通 `0x00 腕动 + 0x01 IBI` 联合临床验证。






