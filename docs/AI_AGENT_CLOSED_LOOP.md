# AI Agent & Long-Term Memory Closed-Loop Architecture (`miband-mcp v2.1.0`)

> 将穿戴式体征遥测从「本地采集与看板前端」升维为可审计、可复现的 **Wearable Telemetry → MCP Server → MR-Mem 长期记忆 → 安全护栏 → 主动健康干预 → 记忆回写** 全链路 AI Agent 闭环。

---

## 1. 端到端闭环架构（Detect → Recall → Guardrail → Reason → Act → Remember）

```mermaid
flowchart LR
    Band["Mi Band 11 (SPPv2 / Vela)"] -->|"raw-bin / HRV / HR / Sleep / Stress"| SQLite["NAS SQLite Truth (health_raw.db & football.db)"]
    SQLite -->|"28d EWMA & Multi-Signal Detector"| MCP["miband-mcp v2.1.0 (JSON-RPC 2.0 stdio / HTTP :8788)"]
    MCP -->|"POST /v1/memory/add & /search (scope: health:wearable)"| MRMem["MR-Mem TrueSpan v4.1.1 (:8882)"]
    MCP -->|"POST /v1/observe & GET /v1/snapshot"| Statebar["Statebar-MCP (:8765)"]
    MRMem -->|"Historical Patterns & Preferences"| Reasoner["Grounded LLM / Deterministic Policy Fallback"]
    Statebar -->|"Live Context & Active States"| Reasoner
    SQLite -->|"4-State Wrist / PC Presence / Away"| Guard["Defense-in-Depth Safety Guardrails"]
    Reasoner -->|"Structured JSON Action"| Guard
    Guard -->|"Allowed: desk_alert -> mobile_outbox.json"| Phone["Android SPPv2 Bridge"]
    Phone -->|"Native Wrist Alert + RPK Launch"| Band
    Guard -->|"Optional Webhook"| Agent["Companion Agent / Mind-Runtime (:8881)"]
    Guard -->|"Episodic Receipt Writeback"| MRMem
```

### 核心工程设计原则

1. **零额外依赖的标准 MCP 服务（`miband_sync/mcp_server.py`）**：
   - 纯 Python 标准库实现 **Model Context Protocol (`2024-11-05`)** 换行分隔 JSON-RPC 2.0 协议，直接通过 `miband-sync mcp-serve` 挂载到任意 MCP 宿主（Claude Desktop、Antigravity、Cursor、Mind-Runtime 等）。
   - 同时在 NAS `:8788` 暴露 3 个受鉴权 HTTP 端点：`GET /api/agent/status`、`POST /api/agent/evaluate`、`POST /api/agent/sync-memory`。
2. **严格租户与作用域隔离（Zero-Leak Memory Isolation）**：
   - `miband_sync/memory_bridge.py` 对接 **MR-Mem TrueSpan v4.1.1**（`POST /v1/memory/add`、`POST /v1/memory/search`）时，强制隔离在独立 `user_id=health:owner`、`scope=health:wearable`、`compile_profile=work`、`source_kind=tool_log`，确保穿戴数值遥测绝不污染日常闲聊记忆。
   - 所有日摘要与干预回执均携带内容寻址 SHA-256 `request_id`（`miband11:digest:<date>:<hash12>` / `miband11:intervention:<traceId>`）并在本地 SQLite `webhook_pushes` 记账，天然幂等防重复写入。
3. **纵深安全护栏（Defense-in-Depth Guardrails）**：
   - 护栏位于推理层之后做硬裁决——**即便上游大模型返回 `channel: "band_wrist"`，只要命中任一安全红线，系统仍强制降级为 `memory_only` 并标记 `guardrailOverridden: true`**。
   - 6 重确定性护栏：
     | 护栏名称 | 触发条件 | 裁决动作 |
     | :--- | :--- | :--- |
     | `sleep_or_off_wrist_guard` | 手环 4 态为 `SLEEP` / `SUSPECTED_SLEEP` / `OFF_WRIST` 或存在睡眠信号 | 严格禁止手腕震动，仅落记忆层 |
     | `meeting_guard` | PC 活跃心跳报告 `inMeeting=True` | 抑制腕端打扰，静默记账 |
     | `away_or_driving_guard` | 手机 Home-LAN 外出或车载蓝牙连接中 | 抑制腕端弹窗与 RPK 拉起 |
     | `cooldown_guard` | 同一异常指纹在 `MIBAND_AGENT_COOLDOWN_MIN`（默认 120 分钟）内已触达 | 拦截重复提醒，消除通知疲劳 |
     | `daily_budget_guard` | 当日腕端主动干预达到 `MIBAND_AGENT_MAX_DAILY_ALERTS`（默认 4 次） | 达到预算上限后转静默 |
     | **Non-Diagnostic Boundary** | 全链路强制附加非诊断声明；对 `spo2_dip <= 91%` 等高危信号仅提示静坐复测与就医建议 | 严禁输出医疗诊断结论 |
4. **LLM 严格结构化输出 + 离线确定性兜底（Graceful Degradation）**：
   - 配置 `MIBAND_AGENT_LLM_URL` 时调用 OpenAI 兼容 `/chat/completions`（`response_format: json_object`），所有判断必须引用真实 SQLite 指标与 MR-Mem 检索片段；
   - 未配置 API Key、离线或上游超时时，自动无缝回落至同契约的确定性策略合成器（`deterministic_policy`），保证边缘 NAS 断网与 CI 环境 100% 可用。

---

## 2. MCP 工具清单（`miband-mcp v2.1.0`）

| 工具名 | 读写属性 | 功能说明 |
| :--- | :--- | :--- |
| `miband.get_physiological_snapshot` | 只读 / 幂等 | 读取当前体征快照（睡眠、10 分钟睡眠 HRV RMSSD、静息心率、血氧、压力、步数、4 态分类、PC 在席、准备度评分） |
| `miband.get_ewma_readiness` | 只读 / 幂等 | 计算 28 天 EWMA 个人生理基线（HRV / RHR / 睡眠时长 / 足球 ACWR 负荷比）、0–100 综合准备度评分与逐项扣分拆解 |
| `miband.detect_physiological_anomalies` | 只读 / 幂等 | 检测 6 类多信号体征异常（`hrv_drop`、`rhr_spike`、`sleep_debt`、`acute_stress_sedentary`、`spo2_dip`、`acute_load_mismatch`）并输出 SQLite 证据链 |
| `miband.get_day_behavior_timeline` | 只读 / 幂等 | 返回 7 源融合全天行为时间轴（睡眠、办公、外出、驾车、步行、运动、饮食与饮水） |
| `miband.sync_health_memory` | 幂等写入 | 将变化的每日穿戴遥测摘要幂等写入 MR-Mem TrueSpan v4.1.1（`health:wearable`）与/或 Statebar-MCP（`/v1/observe`） |
| `miband.recall_health_memory` | 只读 / 幂等 | 从 MR-Mem 长期记忆与 Statebar 实时状态检索相似历史波动、个人偏好与过往干预效果 |
| `miband.propose_daily_action_record` | 本地草稿写入 | 由 7 源全天行为算法 + 体征库生成结构化「每日行动记录」草稿（`DRAFT`），**绝不直接写入 MR-Mem** |
| `miband.manage_memory_proposal` | 鉴权治理写入 | 审阅、修改行动分段、经主人独立 `approver_token` 认定后入库 MR-Mem、拒绝草稿，或对已入库记录执行物理级联回滚（`POST /v1/memory/purge`）与原子修订（`r+1`） |
| `miband.run_proactive_intervention` | 护栏写入（默认 `dry_run=true`） | 执行完整闭环：异常检测 → 记忆召回 → 护栏裁决 → 推理决策 → 腕端指令入队（`mobile_outbox.json`）→ 干预回执写回 MR-Mem |

### 生产级防记忆污染治理：行动记录准入 + 鉴权认定 + 物理回滚（`memory_governance.py`）

为防止算法误判（如将午睡误判为久坐、将摘表误判为睡眠）直接污染 MR-Mem 长期记忆且无法纠正，系统默认开启 **`MRMEM_REQUIRE_APPROVAL=true`** 硬闸门：

1. **禁止裸写**：直接调用 `sync-memory` / `POST /api/agent/sync-memory` 写入 MR-Mem 会被默认拒绝（`blocked: true, reason: "approval_required"`）。
2. **先出行动记录草稿（`DRAFT`）**：由 `POST /api/memory/proposals/generate`（或 `miband-sync memory-propose`）融合 7 源行为分段与生理指标生成结构化行动记录草稿并持久化保存 `original_payload_json` 不可变快照与算法置信度告警。
3. **独立令牌鉴权与主人认定（`EDITED → APPROVED → COMMITTED`）**：配置 `MRMEM_APPROVER_TOKEN` 后，所有修改、认定、回滚与修订请求（包括 `127.0.0.1` 环回与 MCP 调用）均须携带独立审批令牌（常量时间比对），**彻底阻断 Agent 自我审批**；认定后按修订号独立会话 `session_id = miband11-action-<YYYY-MM-DD>-r<rev>`（`source_kind="user_authored"`）写入 MR-Mem。
4. **独立物理回滚与原子修订（`ROLLED_BACK` / `SUPERSEDED → r+1`）**：
   - `POST /api/memory/proposals/rollback` 调用 MR-Mem TrueSpan v4.1.1 **`POST /v1/memory/purge`**（`strict_retract_contaminated_sb=true`）精准级联物理清除该条 `session_id`；若上游清除失败则 fail-closed 标记 `ROLLBACK_PENDING` 等待重试，绝不谎称回滚成功。
   - `POST /api/memory/proposals/amend` 先执行旧版物理清除（失败即中止，绝不让脏旧记忆与新版共存），将旧版标为 `SUPERSEDED`，再创建 `r+1` 修订版重新认定入库。

### MCP 宿主接入示例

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
        "STATEBAR_URL": "http://127.0.0.1:8765/v1/observe"
      }
    }
  }
}
```

---

## 3. 一键复现端到端闭环演示（零外部凭证）

克隆仓库后可直接运行独立闭环演示脚本（自动在本地拉起 TrueSpan v4.1.1 与 Statebar 协议兼容测试桩，并通过真实 JSON-RPC 2.0 `MiBandMcpServer` 跑完全部 7 步）：

```bash
python scripts/demo_agent_closed_loop.py
# 输出完整机器可读 JSON 轨迹：
python scripts/demo_agent_closed_loop.py --json
```

### 实测运行输出（已验证）

```text
=== Mi Band 11 x MCP x MR-Mem Proactive Health Agent Closed-Loop Demo ===
1. MCP Handshake   : miband-mcp v2.1.0 (MCP 2024-11-05, 7 tools)
2. Telemetry Sync  : MR-Mem pushed=15d | Statebar pushed=15d
3. EWMA Detection  : date=2026-12-16 readiness=31/100 | baseline HRV=61.0ms RHR=54.0bpm
   - [HIGH] hrv_drop: 2026-12-16 睡眠 HRV(RMSSD) 均值 42ms，较个人 EWMA 基线 61.0ms 下降 31.1%
   - [MEDIUM] rhr_spike: 2026-12-16 静息心率 61 bpm，高于个人 EWMA 基线 54.0 bpm (+7.0 bpm)
   - [MEDIUM] sleep_debt: 2026-12-16 睡眠 4.8h（深睡 11%），低于基线 7.4h
   - [MEDIUM] acute_stress_sedentary: 当前压力 75/100 且连续静坐 65 分钟
4. Sleep Guardrail : suppressedBy=['sleep_or_off_wrist_guard'] -> channel=memory_only wristQueued=False
5. Proactive Act   : trace=48f2b985381a reasoner=deterministic_policy memHits=6 -> channel=band_wrist
   Wrist Alert     : [恢复偏弱·建议减量] HRV 42ms、静息心率偏高；结合历史记录，今日改为轻度拉伸与补水。
   Action / RPK    : reduce_training_load / launchRpk=com.jason.focus
   Memory Writeback: MR-Mem ok=True | Statebar ok=True
6. Cooldown Guard  : suppressedBy=['cooldown_guard'] -> wristQueued=False
7. Closed-Loop Qry : hits=3 traceRecalled=True
   Recalled Text   : [2026-12-16 穿戴体征异常检测] 触发信号: hrv_drop, rhr_spike, sleep_debt...
```

---

## 4. CLI 与 NAS 实机联动命令

```bash
# 1. 启动 MCP stdio 服务（供任意 Agent 挂载）
miband-sync --data-dir /data mcp-serve

# 2. 预览将写入 MR-Mem / Statebar 的每日体征记忆摘要（不落库）
miband-sync --data-dir /data sync-memory --target all --dry-run

# 3. 执行单次主动健康评估（默认 dry-run；加 --live 才会将提醒写入手环 outbox 并回写 MR-Mem）
miband-sync --data-dir /data run-health-agent
miband-sync --data-dir /data run-health-agent --live
```
