# AI Agent & Long-Term Memory Closed-Loop Architecture (`v2.2.0` / `miband-mcp v2.2.0`)

> 将穿戴式体征遥测从「本地采集与看板前端」升维为可审计、可治理、可物理回滚且一键可复现的 **Wearable Telemetry → Evidence-Based Calibration → 3-Tool MCP Server → Governed MR-Mem Long-Term Memory → 6-Layer Safety Guardrails → Proactive Wrist Intervention → Episodic Writeback** 全链路 AI Agent 闭环。
>
> **版本对应关系**：该架构引入于项目主版本 **`v2.2.0`** · MCP 协议服务端引入版本 **`miband-mcp v2.2.0`**（当前 `main` 已向后兼容演进至 **`v2.3.0`**，新增 `view="guide"` 与 `health://guide/interpretation` 资源，遵循 MCP `2024-11-05`）· 长期记忆后端 **MR-Mem TrueSpan v4.1.1** + **Statebar-MCP** · 引入节点自动化测试快照 `111 passed`（当前 `main v2.5.0` 全量已扩充至 **`187 passed`**）。

---

## 1. 端到端闭环架构（Detect → Recall → Guardrail → Reason → Act → Govern & Remember）

```mermaid
flowchart LR
    Band["Mi Band 11 (SPPv2 / Vela)"] -->|"raw-bin / HRV / HR / Sleep / Stress / Breathing"| SQLite["NAS SQLite Truth (health_raw.db & football.db)"]
    SQLite -->|"Boundary / Dehysteresis / 4-Stage"| Cal["sleep_calibrator.py (manual_calibrated / algo_calibrated)"]
    Cal --> SQLite
    SQLite -->|"28d EWMA & 6-Signal Detector"| MCP["miband-mcp v2.2.0 (3 Orthogonal Tools)"]
    MCP -->|"POST /v1/memory/search & Certified /add & /purge"| MRMem["MR-Mem TrueSpan v4.1.1 (:8882)"]
    MCP -->|"POST /v1/observe & GET /v1/snapshot"| Statebar["Statebar-MCP (:8765)"]
    MCP -->|"Action Record Draft -> Owner Approver Token"| Gov["memory_governance.py (DRAFT -> APPROVED -> COMMITTED / PURGE)"]
    Gov -->|"Certified Commit / Physical Rollback"| MRMem
    MRMem -->|"Historical Patterns & Preferences"| Reasoner["Grounded LLM / Deterministic Policy Fallback"]
    Statebar -->|"Live Context & Active States"| Reasoner
    SQLite -->|"4-State Wrist / PC Presence / Away"| Guard["6-Layer Defense-in-Depth Guardrails"]
    Reasoner -->|"Structured JSON Action"| Guard
    Guard -->|"Allowed: desk_alert -> mobile_outbox.json"| Phone["Android SPPv2 Bridge (android-bridge/ · NAS direct fallback)"]
    Phone -->|"Native Wrist Alert + RPK Launch"| Band
    Guard -->|"Optional Webhook"| Agent["Companion Agent / Mind-Runtime (:8881)"]
    Guard -->|"Episodic Receipt Writeback"| MRMem
```

### 核心工程设计原则

1. **零额外依赖的标准 MCP 服务（`miband_sync/mcp_server.py`）**：
   - 纯 Python 标准库实现 **Model Context Protocol (`2024-11-05`)** 换行分隔 JSON-RPC 2.0 协议，直接通过 `miband-sync mcp-serve` 挂载到任意 MCP 宿主（Claude Desktop、Antigravity、Cursor、Mind-Runtime 等）。
   - 刻意将工具面收束为 **3 个职责正交的工具**（Observe / Memory & Governance / Act），把旧版 9 工具保留为内部静默兼容别名而不暴露 Schema，最大限度减少 LLM 上下文 Token 占用与工具选择时的注意力污染。
2. **严格租户与作用域隔离（Zero-Leak Memory Isolation）**：
   - `miband_sync/memory_bridge.py` 对接 **MR-Mem TrueSpan v4.1.1**（`/v1/memory/{add,search,purge}`）时，强制隔离在独立 `user_id=health:owner`、`scope=health:wearable`、`compile_profile=work`，确保穿戴数值遥测绝不污染日常闲聊会话记忆。
   - 所有日摘要、行动记录修订版与干预回执均携带内容寻址 SHA-256 `request_id` 并在本地 SQLite 记账，天然幂等防重复写入。
3. **生产级防记忆污染治理（`memory_governance.py`）**：
   - 默认开启 **`MRMEM_REQUIRE_APPROVAL=true`** 硬闸门，禁止算法直接把未经核验的原始体征或推测分段裸写进 MR-Mem 长期记忆；任何误判均支持经 `/v1/memory/purge` 物理级联清除回滚或原子修订至 `r+1`。
4. **纵深安全护栏后置硬裁决 + 离线确定性兜底**：
   - 6 重安全护栏位于推理层之后执行硬裁决——**即便上游 LLM 请求 `channel: "band_wrist"`，只要命中任一安全红线，系统仍强制降级为 `memory_only` 并标记 `guardrailOverridden: true`**。
   - 配置 `MIBAND_AGENT_LLM_URL` 时调用 OpenAI 兼容 `/chat/completions`（`response_format: json_object`）；未配置 API Key、断网或超时时无缝回落至同契约的 `deterministic_policy`，保证边缘 NAS 与 CI 环境 100% 可用。

---

## 2. MCP 极简三工具契约（`miband-mcp v2.2.0` · Observe / Memory / Act）

### 2.1 对外暴露的 3 个正交工具

| 工具名 | 读写注解 | 核心参数 | 功能与返回内容 |
| :--- | :--- | :--- | :--- |
| **`miband.query`** | `readOnlyHint: true`<br>`idempotentHint: true` | `view`: `"overview"` (默认) \| `"snapshot"` \| `"readiness"` \| `"anomalies"` \| `"timeline"`<br>`date`: 可选 `YYYY-MM-DD`<br>`lookback_days`: `7..60`（默认 `28`） | 统一只读观测入口：`overview` 一次返回快照 + 28 天 EWMA 准备度 + 异常列表；`timeline` 返回 7 源融合全天行为分段（含书房办公内确定性 `desk_break` 起身活动） |
| **`miband.memory`** | `readOnlyHint: false`<br>`openWorldHint: true` | `action`: `"recall"` \| `"propose"` \| `"list"` \| `"get"` \| `"edit"` \| `"approve"` \| `"reject"` \| `"rollback"` \| `"amend"` \| `"sync"`<br>`proposal_id`, `edits`, `actor`, `approver_token`, `reason`, `note`, `date`, `query`, `target`, `dry_run`, `commit` | 统一长期记忆检索与治理入口：检索 MR-Mem/Statebar、生成本地行动记录草稿（`propose`）、主人带令牌审定入库（`approve`）、物理级联清除回滚（`rollback`）、原子修订 `r+1`（`amend`）及受控同步（`sync`） |
| **`miband.intervene`** | `readOnlyHint: false`<br>`openWorldHint: true` | `date`: 可选 `YYYY-MM-DD`<br>`dry_run`: 默认 `true`<br>`write_memory`: 默认 `false`<br>`force`: 默认 `false`<br>`include_recent_ledger`: 可选 | 执行完整主动干预闭环：28d EWMA 异常检测 → 记忆召回 → 6 重安全护栏裁决 → LLM/确定性策略合成建议 → 仅在 `dry_run=false` 且护栏放行时入队腕端提醒（`mobile_outbox.json`）→ 干预回执写回 MR-Mem |

### 2.2 内部静默向后兼容别名映射（不暴露于 `tools/list`）

| 旧版工具名（`v2.1.0`） | 内部静默路由目标（`v2.2.0`） |
| :--- | :--- |
| `miband.get_physiological_snapshot` | `miband.query(view="snapshot")` |
| `miband.get_ewma_readiness` | `miband.query(view="readiness")` |
| `miband.detect_physiological_anomalies` | `miband.query(view="anomalies")` |
| `miband.get_day_behavior_timeline` | `miband.query(view="timeline")` |
| `miband.recall_health_memory` | `miband.memory(action="recall")` |
| `miband.sync_health_memory` | `miband.memory(action="sync")` |
| `miband.propose_daily_action_record` | `miband.memory(action="propose")` |
| `miband.manage_memory_proposal` | `miband.memory(action=...)` |
| `miband.run_proactive_intervention` | `miband.intervene(...)` |

### 2.3 MCP 宿主接入配置示例

```json
{
  "mcpServers": {
    "miband-health": {
      "command": "miband-sync",
      "args": ["--data-dir", "/path/to/miband/data", "mcp-serve"],
      "env": {
        "MRMEM_URL": "http://127.0.0.1:8882",
        "MRMEM_API_TOKEN": "<YOUR_HEALTH_SCOPED_TOKEN>",
        "MRMEM_HEALTH_USER_ID": "health:owner",
        "MRMEM_HEALTH_SCOPE": "health:wearable",
        "MRMEM_REQUIRE_APPROVAL": "true",
        "MRMEM_APPROVER_TOKEN": "<OWNER_ONLY_APPROVER_TOKEN>",
        "STATEBAR_URL": "http://127.0.0.1:8765/v1/observe"
      }
    }
  }
}
```

---

## 3. 生产级防记忆污染治理：准入、防自批与物理回滚（`memory_governance.py`）

为防止算法误判（如将午睡误判为久坐、将固件睡眠截断写进长期记忆）污染 MR-Mem 且无法清除，系统落地完整的 SQLite 治理账本（`memory_proposals` + `memory_proposal_audit`）：

```mermaid
stateDiagram-v2
    [*] --> DRAFT: "propose (7-source timeline + vitals)"
    DRAFT --> EDITED: "edit (owner token)"
    DRAFT --> REJECTED: "reject (owner token)"
    EDITED --> REJECTED: "reject (owner token)"
    DRAFT --> APPROVED: "approve (owner token)"
    EDITED --> APPROVED: "approve (owner token)"
    APPROVED --> COMMITTED: "POST /v1/memory/add (session_id=miband11-action-DATE-rN)"
    COMMITTED --> ROLLED_BACK: "rollback -> POST /v1/memory/purge OK"
    COMMITTED --> ROLLBACK_PENDING: "rollback -> purge failed (fail-closed)"
    ROLLBACK_PENDING --> ROLLED_BACK: "retry rollback -> purge OK"
    COMMITTED --> SUPERSEDED: "amend -> purge old OK -> spawn DRAFT r+1"
    SUPERSEDED --> DRAFT: "new revision r+1"
```

### 治理核心安全约束

1. **默认阻断裸写（`MRMEM_REQUIRE_APPROVAL=true`）**：直接调用 `sync-memory` / `POST /api/agent/sync-memory` 写 MR-Mem 时返回 `blocked: true, reason: "approval_required"`，强迫走「行动记录草稿 → 审定 → 入库」路径。
2. **独立审批令牌彻底防 Agent 自批（`MRMEM_APPROVER_TOKEN`）**：一旦配置该令牌，所有变更操作（`edit` / `approve` / `reject` / `rollback` / `amend`）**即便来自 `127.0.0.1` 环回或 MCP 调用**，也必须通过 `X-Approver-Token` / `Authorization: Bearer` / `approver_token` 常量时间比对校验；未配置时严格 fail-closed 仅放行本机环回。
3. **版本化会话隔离与级联物理回滚**：
   - 认定入库使用独立会话 `session_id = miband11-action-<YYYY-MM-DD>-r<rev>`（`source_kind="user_authored"`），同时永久保留算法原始快照 `original_payload_json` 供前后 Diff 审计。
   - 回滚调用 MR-Mem TrueSpan v4.1.1 **`POST /v1/memory/purge`**（`strict_retract_contaminated_sb=true`）精准物理清除该会话；上游清除失败时绝不谎称成功，而是转入 `ROLLBACK_PENDING` 等待重试。
   - `amend` 严格遵守「先物理清除旧版（失败即中止）→ 标记 `SUPERSEDED` → 创建 `r+1` 修订版」的原子顺序，杜绝新旧两版脏记忆并存。

---

## 4. 6 类 EWMA 异常检测规则与 6 重纵深安全护栏

### 4.1 多信号异常检测规则（`intervention_agent.py` · 严格将目标日排除出个人基线防稀释）

| 异常代码 | 观测指标 | 触发条件（相对 28 天 EWMA 基线 `alpha=0.22`） | 严重度分级 |
| :--- | :--- | :--- | :--- |
| `hrv_drop` | `sleepHrvMs` / `LnRMSSD` | 较 EWMA 基线下降 `>= 20%`、或 `< 32 ms`、或 Plews `LnRMSSD` 突破个人 `SWC`（`z <= -1.25` 或 `7d < swcLow` 且 `CV < 2.2%` 交感饱和风险） | `high`: 下降 `>= 28%`、`< 30 ms` 或交感饱和预警；其余 `medium` |
| `rhr_spike` | `rhrBpm` | 高于个人基线 `>= +5.0 bpm` | `high`: `>= +8.0 bpm`；其余 `medium` |
| `sleep_debt` | `sleepHours` / `deepSleepPct` | 总睡眠 `< 5.5h`，或 `< 6.2h` 且深睡 `< 12%` | `high`: `< 4.5h`；其余 `medium` |
| `acute_stress_sedentary` | `stress` + `seatedMin` | 清醒静坐 `>= 45m` 且当前/日均压力 `>= 72/100` | `high`: 压力 `>= 80` 且静坐 `>= 60m`；其余 `medium` |
| `spo2_dip` | `spo2Min` | 静息血氧最低 `<= 93%` | `high`: `<= 91%`；其余 `medium` |
| `acute_load_mismatch` | `acwrRatio` + 恢复不足 | 28 天运动负荷比 `ACWR >= 1.35` 且同时存在 `hrv_drop`/`rhr_spike`/`sleep_debt` 之一 | `high`: `ACWR >= 1.50`；其余 `medium` |

### 4.2 6 重纵深安全护栏（推理后硬裁决）

| 护栏名称 | 触发条件 | 裁决动作 |
| :--- | :--- | :--- |
| `sleep_or_off_wrist_guard` | 手环 4 态为 `SLEEP` / `SUSPECTED_SLEEP` / `OFF_WRIST` 或存在睡眠信号 | 严格禁止手腕震动，强制降级 `memory_only`（`force=true` 亦不可绕过） |
| `meeting_guard` | PC 活跃心跳报告 `inMeeting=True` | 抑制腕端打扰，静默记账（`force=true` 亦不可绕过） |
| `away_or_driving_guard` | 手机 Home-LAN 外出或车载蓝牙连接中 | 抑制腕端弹窗与 RPK 拉起 |
| `cooldown_guard` | 同一异常指纹在 `MIBAND_AGENT_COOLDOWN_MIN`（默认 120 分钟）内已触达 | 拦截重复提醒，消除通知疲劳 |
| `daily_budget_guard` | 当日腕端主动干预达到 `MIBAND_AGENT_MAX_DAILY_ALERTS`（默认 4 次） | 达到预算上限后转静默 |
| **Non-Diagnostic Boundary** | 全链路强制附加非诊断声明；对 `spo2_dip <= 91%` 等高危信号仅提示静坐复测与就医建议 | 严禁输出医疗诊断结论 |

---

## 5. 一键复现端到端闭环演示（零外部凭证）

克隆仓库后可直接运行独立闭环演示脚本——自动构建 14 天个人基线 + 1 天 HRV 骤降/高压力测试库，在本地拉起 MR-Mem TrueSpan v4.1.1 与 Statebar-MCP 协议兼容测试桩，并通过真实 JSON-RPC 2.0 `MiBandMcpServer` 跑完全部 7 步验证：

```bash
python scripts/demo_agent_closed_loop.py
# 输出完整机器可读 JSON 轨迹：
python scripts/demo_agent_closed_loop.py --json
```

### 实测运行输出（`v2.2.0` 已验证）

```text
=== Mi Band 11 x MCP x MR-Mem Proactive Health Agent Closed-Loop Demo ===
1. MCP Handshake   : miband-mcp v2.2.0 (MCP 2024-11-05, 3 tools)
2. Admission Gate  : directBlocked=True | agentSelfApproveBlocked=True | certified=COMMITTED (miband11-action-2026-12-16-r1) | Statebar=15d
3. EWMA Detection  : date=2026-12-16 readiness=31/100 | baseline HRV=61.0ms RHR=54.0bpm
   - [HIGH] hrv_drop: 2026-12-16 睡眠 HRV(RMSSD) 均值 42ms，较个人 EWMA 基线 61.0ms 下降 31.1%
   - [MEDIUM] rhr_spike: 2026-12-16 静息心率 61 bpm，高于个人 EWMA 基线 54.0 bpm (+7.0 bpm)
   - [MEDIUM] sleep_debt: 2026-12-16 睡眠 4.8h（深睡 11%），低于基线 7.4h
   - [MEDIUM] acute_stress_sedentary: 当前压力 75/100 且连续静坐 65 分钟
4. Sleep Guardrail : suppressedBy=['sleep_or_off_wrist_guard'] -> channel=memory_only wristQueued=False
5. Proactive Act   : trace=48f2b985381a reasoner=deterministic_policy memHits=4 -> channel=band_wrist
   Wrist Alert     : [恢复偏弱·建议减量] HRV 42ms、静息心率偏高；结合历史记录，今日改为轻度拉伸与补水。
   Action / RPK    : reduce_training_load / launchRpk=com.jason.focus
   Memory Writeback: MR-Mem ok=True | Statebar ok=True
6. Cooldown Guard  : suppressedBy=['cooldown_guard'] -> wristQueued=False
7. Closed-Loop Qry : hits=3 traceRecalled=True
   Recalled Text   : [2026-12-16 穿戴体征异常检测] 触发信号: hrv_drop, rhr_spike, sleep_debt。证据: 2026-12-16 睡眠 HRV(RMSSD) 均值 42ms，较个人 EWMA 基线 61.0ms 下降 31.1%；2026-12-16 静息心率 61 bpm，高于个人 EWMA 基线
```

---

## 6. CLI、HTTP API 与环境变量参考

### 6.1 CLI 常用运维命令

```bash
# 1. 启动零依赖 MCP stdio 服务（3 正交工具）
miband-sync --data-dir /data mcp-serve

# 2. 基于原始遥测证据校准指定日期睡眠（auto / dehysteresis / reconstruct / boundaries_only）
miband-sync --data-dir /data calibrate-sleep --date 2026-12-17 --mode auto

# 3. 行动记录治理流：生成草稿 -> 查看 -> 主人认定入库 -> 必要时物理清除回滚
miband-sync --data-dir /data memory-propose --date 2026-12-16
miband-sync --data-dir /data memory-list --status DRAFT
miband-sync --data-dir /data memory-approve <proposal_id> --actor owner
miband-sync --data-dir /data memory-rollback <proposal_id> --reason "修正午睡边界"

# 4. 执行单次主动健康评估（默认 dry-run；加 --live 才写入手环 outbox 并回写 MR-Mem）
miband-sync --data-dir /data run-health-agent
miband-sync --data-dir /data run-health-agent --live
```

### 6.2 NAS `:8788`（`web_console.py`）关联 HTTP 端点

| 端点 | 鉴权策略 | 说明 |
| :--- | :--- | :--- |
| `GET /api/agent/status` | Mobile/Loopback Auth | 返回异常检测、MR-Mem/Statebar 探活与最近 10 条干预台账 |
| `POST /api/agent/evaluate` | Mobile/Loopback Auth | 触发单次主动干预闭环（默认 `dryRun: true`） |
| `POST /api/agent/sync-memory` | Mobile/Loopback Auth | 同步 Statebar 或受控 MR-Mem 摘要（开启准入闸门时默认拦截 MR-Mem 裸写） |
| `GET /api/memory/proposals` / `/{id}` | Mobile/Loopback Auth | 列出/查看行动记录草稿及审计历史 |
| `POST /api/memory/proposals/generate` | Mobile/Loopback Auth | 由 7 源时间轴生成当日行动记录草稿（`DRAFT`） |
| `POST /api/memory/proposals/{edit,approve,reject,rollback,amend}` | **独立 `MRMEM_APPROVER_TOKEN`**（环回亦强校） | 主人编辑、认定入库、拒绝、物理 `/v1/memory/purge` 回滚与原子修订 `r+1` |
| `POST /api/mobile/sleep/calibrate` / `revert` | Mobile/Loopback Auth | 触发证据驱动睡眠校准（自动留存可回滚快照），或按 `calibrationId` 一键无损回退至原厂会话与分期 |

### 6.3 关键环境变量

| 环境变量 | 默认值 | 作用 |
| :--- | :--- | :--- |
| `MRMEM_URL` / `MRMEM_API_TOKEN` | `http://127.0.0.1:8882` / `""` | MR-Mem TrueSpan v4.1.1 服务地址与健康域专用 Token |
| `MRMEM_HEALTH_USER_ID` / `MRMEM_HEALTH_SCOPE` | `health:owner` / `health:wearable` | 租户与作用域隔离键 |
| `MRMEM_REQUIRE_APPROVAL` | `true` | 生产默认开启防裸写准入硬闸门 |
| `MRMEM_APPROVER_TOKEN` | `""`（未配仅限环回） | 主人审批独立令牌，彻底阻断 Agent 自批 |
| `STATEBAR_URL` / `STATEBAR_API_TOKEN` | `""` | Statebar-MCP 实时语义状态观测地址与令牌 |
| `MIBAND_AGENT_LLM_URL` / `MIBAND_AGENT_LLM_API_KEY` / `MIBAND_AGENT_LLM_MODEL` | `""` / `""` / `gpt-4o-mini` | 可选 OpenAI 兼容推理接口；未配时自动走 `deterministic_policy` |
| `MIBAND_AGENT_COOLDOWN_MIN` / `MIBAND_AGENT_MAX_DAILY_ALERTS` | `120` / `4` | 同指纹提醒冷却分钟数与每日腕端主动干预硬预算 |

---

## 7. 回归测试覆盖与故障降级矩阵（`v2.2.0` 引入快照 `111 passed`；当前 `main` 全量 `187 passed`）

| 能力域 | 对应测试集 | 故障降级 / 安全保证 |
| :--- | :--- | :--- |
| **3 工具 MCP 协议与静默旧别名** | `tests/test_mcp_and_agent_loop.py` | 仅对外广告 3 个工具 Schema；旧 9 工具名内部静默路由兼容 |
| **MR-Mem 准入闸门、防自批与物理回滚** | `tests/test_memory_governance.py` | 未配置 `MRMEM_API_TOKEN` 时安全 fail-closed；`/v1/memory/purge` 失败转 `ROLLBACK_PENDING` 绝不假成功 |
| **6 重护栏与 LLM 越权拦截** | `tests/test_mcp_and_agent_loop.py` | LLM 超时/返回非法 JSON 自动回落 `deterministic_policy`；LLM 请求震动命中睡眠/会议护栏强制降级 `memory_only` |
| **v6 逐拍 IBI/1Hz + HMM 睡眠校准 + LnRMSSD/SRI** | `tests/test_sleep_calibrator.py` | 无 `v6` 高频块时无缝降级分钟心率+10m HRV；校准后免疫旧截断包覆写并保留原 `client_record_id` 原位替换 |
| **全仓协议、时间轴、血氧自愈、主站接力与表盘** | `tests/test_*.py`（当前 `main` 共 187 项全绿） | 边缘 NAS 断网时完整保留本地 `health_raw.db` + 手机 `BandLocalRawVault` 双备份，零数据丢失；Phone ⇄ NAS 自动接力零抢链 |
