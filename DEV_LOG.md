# 小米手环 11 去云端个人终端 — 完整开发与踩坑日志

> 本文档完整记录从零接管 **Xiaomi Smart Band 11（`miwear.watch.q66cn` / 固件 `4.100.161`）** 到演进至 **`v1.5.3`**（「NAS 蓝牙静默采集 + 4 套晨雾瓷白 Vela 快应用 + 个人中枢表盘 v4.9 + 5× 续航优化 + 办公护航与 6 轴 IMU 番茄/拉伸步态走动识别/壶铃 + 隐身全天 HRV 压力感知」）的全周期迭代与 **29 个实机踩坑/硬件卡点复盘**（所有个人隐私标识已脱敏）。

---

## 一、核心目标与运行拓扑

- **核心诉求**：脱离强制账号绑定、交互臃肿的官方「小米运动健康」，在**零小米云端**前提下，以**极低存在感**持续采集高粒度睡眠与体征数据写入家庭 NAS，并把高频自用的个人健康（饮食/菜谱/补剂/睡眠）与个人任务中枢（WorkBench）搬到 212×520 跑道屏上。
- **典型部署环境**：
  - 手环：Xiaomi Smart Band 11（`M2616B1`，固件 `4.100.161`，212×520 跑道屏，上下半圆 `R=106`）
  - 家庭 NAS：Linux + BlueZ `hci0`（书房近距离常连，`<0.7s` 无感重连）
  - 外出兜底：Android 手机 + F-Droid Gadgetbridge `2026.11.1`（离线采集与 DB 导入 fallback）

---

## 二、全周期开发与迭代时间线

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
| 29 | 2 分钟起身拉伸切换动作时完全感觉不到震动 | Vela `@system.vibrator.vibrate()` 仅接受 `{ mode: "short" \| "long" }`，传入 `{ duration: ms }` 被手环静默忽略 | `v1.5.3`（`专注起身 v0.2.4`）修正为 `mode: "short" \| "long"` 并实现换节双脉冲（`long + short`）、第 3 步未走动中段轻震提醒与 6 轴 IMU 实时动作分类 + 320–950ms 节律步态走动核验（融合硬件计步） |



