# 小米手环 11 去云端个人终端 — 完整开发与踩坑日志

> 本文档完整记录从零接管 **Xiaomi Smart Band 11（`miwear.watch.q66cn` / 固件 `4.100.161`）** 到落地「NAS 蓝牙静默采集 + 双定制 Vela 快应用 + 晨雾瓷白交互表盘 v4.2 + 变化驱动 0.45s 自动同步」的全周期迭代与 **16 个实机踩坑复盘**（所有个人隐私标识已脱敏）。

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
