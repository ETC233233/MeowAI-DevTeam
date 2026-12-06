# Issue #11 P2 — 只读预算中心 UI 设计文档（设计稿，本切片不实现）

| 项 | 值 |
| --- | --- |
| 目标 | 为 Owner 与 Leader 提供透明、不可伪造、严格只读的预算与额度态势视图 |
| 严格边界 | **纯只读展示**：无充值入口、无修改预算上限入口、无修改账号权限/角色开关入口、无编辑或查看 `MEOWTEAM_COLLECTOR_SECRET` 入口 |
| 计账诚实度 | 界面必须醒目标注：`committed` 为**按预留估算值记账（`estimated_reservation_units`）**，真实模型 Provider 与外部采集器为 **`NOT_CONNECTED`** |
| 实施状态 | 设计文档（本切片不编写前端 HTML/JS/CSS 实现） |

---

## 1. 信息架构（Information Architecture）

预算中心作为现有本地控制台（`http://127.0.0.1:8765/`）内的**只读面板**（仅 `owner` / `leader` 角色可见，Agent 令牌访问返回 `403`），分为 4 个垂直区块：

1. **顶部状态横幅（Trust & Mode Banner）**：
   * 固定展示：`门禁状态: Fail-Closed Enabled` | `采集器签名校验: configured / missing / invalid` | `计账模式: 预留估算值（非真实 token/金额）` | `真实 Provider: NOT_CONNECTED`。
   * 当 `collector_secret` 缺失或全部额度池无有效签名快照时，横幅高亮为警示态，明确提示“当前所有受控队列领取将被 fail-closed 拦截”。
2. **额度池状态卡（Quota Pools Grid）**：
   * 按 5 个逻辑池平铺：`gemini`、`antigravity_claude_gpt`、`deepseek`、`work_codex`、`dot`。
   * 每张卡片展示：**可信状态徽章**、**来源（`source`）**、**采集时间（`checked_at`）**、**有效期/过期时间（`expires_at` / `ttl_seconds`）**、**必需窗口明细**（如 `5h %` 与 `weekly %`，缺失项标红 `MISSING`）、**当前预留（`reserved`）**、**估算已记账（`committed [est]`）**、**当日剩余预算额度（`remaining`）**、**Provider 接入状态**。
3. **成员策略与共享池绑定表（Members & Policy Table）**：
   * 只读列出 `gemini-neon`、`gemini-hydrogen`（服务端暂停 `PAUSED`）、`deepseek`（仅充值提醒）、`claude`（需 Owner 逐单审批 `APPROVAL_REQUIRED`）、`codex`（默认禁用 `DISABLED`）、`gpt`（无 Owner `account_bindings` 时标 `UNBOUND / FAIL-CLOSED`）。
4. **近期拦截与充值提醒流（Denials & Recharge Alerts Feed）**：
   * 只读时间倒序流：展示最近 `budget.denied` 事件与 `RECHARGE_REMINDER` 提醒，包含时间、成员、池、拒绝码（`QUOTA_UNKNOWN` / `QUOTA_UNVERIFIED` / `QUOTA_STALE` / `CONFIG_INVALID` / `TARGET_DISABLED` / `APPROVAL_REQUIRED` / `QUOTA_EXHAUSTED`）与拒绝原因原文。

---

## 2. 字段规范与空态 / 异常态定义

### 2.1 核心展示字段

| 字段 | 含义与展示规则 |
| --- | --- |
| `source` | 仅当签名验证通过且命中 `TRUSTED_COLLECTOR_SOURCES` 时显示注册采集器 ID；否则显示 `未验证（unverified）` |
| `checked_at` / `expires_at` | UTC ISO-8601 + 相对时间（如 `3m ago / expires in 12m`）；过期标红 `STALE` |
| `trust_status` | 严格枚举：`snapshot`（绿）、`historical`（橙/过期）、`unverified`（红/无签名或非受控源）、`invalid_ttl`（红/非法 TTL）、`unknown`（灰/缺文件或缺必需窗口） |
| `windows` | 百分比池必须同时显示 `5h` 与 `weekly` 两列；任一为空显示 `MISSING (fail-closed)` |
| `reserved` / `committed` | 显式后缀标注 `(est)`，悬浮提示说明“按预留估算值记账，非真实厂商消耗” |
| `provider_status` | 统一显示 `NOT_CONNECTED`（直到真实采集器与 provider 接入并验收） |
| `deny_reason` | 原样展示服务端返回的 `code` 与 `reason`，禁止前端二次猜测或美化为“可用” |

### 2.2 四态规范（只读态 / 空态 / 过期态 / 不可信态）与禁用控件

* **只读态（Read-Only）**：全页仅提供“刷新（GET）”操作，无任何写表单或状态切换按钮；Agent 令牌访问返回 `403`。
* **空态（Empty / `unknown`）**：无观测文件、池未配置或缺少任一必需窗口（如缺 `weekly_pct`）时，卡片状态标灰 `UNKNOWN`，数值列统一显示 `—`（**禁止渲染 `0` 或 `100%` 误导用户**），缺失窗口标红 `MISSING (fail-closed)`；告警流为空时显示“暂无拦截记录或充值提醒”。
* **过期态（Stale / `historical`）**：`checked_at` 超过 `ttl_seconds` 或当前时间已过 `expires_at` 时，卡片边框与徽章标橙 `STALE (QUOTA_STALE)`，显示已过期时长（如 `expired 18m ago`）并提示“已自动 fail-closed 拦截，等待受控采集器刷新”。
* **不可信态（Untrusted / `unverified` / `invalid_ttl`）**：`MEOWTEAM_COLLECTOR_SECRET` 未配置/无效、观测无有效 HMAC 签名、`source` 不在 `TRUSTED_COLLECTOR_SOURCES` 白名单、或 `ttl_seconds`/`expires_at` 非法时，卡片标红 `UNVERIFIED` 或 `INVALID_TTL`，顶部横幅同步告警，提示“不可信观测已被 fail-closed 拒绝”。
* **严格禁止出现的 UI 控件**：
  * 禁止“充值 / Top-up”按钮；
  * 禁止“修改日上限 / 编辑预算 / 忽略门禁”表单；
  * 禁止“启用 Hydrogen / 启用 Codex / 修改角色权限”开关；
  * 禁止任何输入框或弹窗展示、复制或编辑 `MEOWTEAM_COLLECTOR_SECRET`。

---

## 3. Wireframe（文本线框图）

```text
+------------------------------------------------------------------------------------+
| [只读] MeowAI 预算中心          Role: owner/leader            [刷新 (Read-Only)]   |
+------------------------------------------------------------------------------------+
| [!] Gate: FAIL-CLOSED  |  Collector Key: MISSING/CONFIGURED  |  Provider: NOT_CONN |
|     记账口径: committed 为按预留估算值记账（estimated_reservation_units）            |
+------------------------------------------------------------------------------------+
| 额度池 (Quota Pools)                                                               |
| +-----------------------------+  +-----------------------------+  +--------------+ |
| | gemini              [UNVER] |  | antigravity_claude_gpt [UNK]|  | deepseek [OK]| |
| | Source: 未验证              |  | Source: —                   |  | Src: wallet  | |
| | Checked: —  Expires: —      |  | Checked: —  Expires: —      |  | Checked: 2m  | |
| | 5h: MISSING | Weekly: MISS  |  | 5h: MISSING | Weekly: MISS  |  | Bal: 50 CNY  | |
| | Res: 0.0 | Com(est): 0.0    |  | Res: 0.0 | Com(est): 0.0    |  | Res: 0.05    | |
| | Cap Rem: 100.0 %            |  | Cap Rem: 100.0 %            |  | Rem: 9.95 CNY| |
| +-----------------------------+  +-----------------------------+  +--------------+ |
| +-----------------------------+  +-----------------------------+                   |
| | work_codex       [DISABLED] |  | dot             [UNBOUND]   |                   |
| | Policy: 默认禁用            |  | No verified collector       |                   |
| +-----------------------------+  +-----------------------------+                   |
+------------------------------------------------------------------------------------+
| 成员策略 (Members — Read-Only)                                                     |
| Member           | Pool                   | Policy State        | Res / Com(est)   |
| -----------------+------------------------+---------------------+----------------- |
| gemini-neon      | gemini                 | ENABLED             | 0.0 / 1.0 (est)  |
| gemini-hydrogen  | gemini                 | PAUSED (server)     | 0.0 / 0.0 (est)  |
| deepseek         | deepseek               | ENABLED (alert-only)| 0.0 / 0.05 (est) |
| claude           | antigravity_claude_gpt | OWNER APPROVAL REQ  | 0.0 / 0.0 (est)  |
| codex            | work_codex             | DISABLED (default)  | 0.0 / 0.0 (est)  |
| gpt              | dot (no owner binding) | FAIL-CLOSED         | 0.0 / 0.0 (est)  |
+------------------------------------------------------------------------------------+
| 近期拒绝与充值提醒 (Denials & Alerts — Read-Only)                                  |
| 19:20:01Z | QUOTA_UNVERIFIED | gemini | gemini-neon | unsigned observation         |
| 19:15:10Z | RECHARGE_REMINDER| deepseek | deepseek  | [deepseek] Balance low       |
+------------------------------------------------------------------------------------+
```

---

## 4. 所需只读 API 契约

UI 仅消费以下**只读端点**（全部要求 `Authorization: Bearer <owner|leader token>`，Agent 调用返回 `403`）：

| 方法与路径 | 状态 | 返回结构与用途 |
| --- | --- | --- |
| `GET /api/v1/budget` | **已实现**（`meowteam/server.py`） | 返回 `accounting_mode`、`provider_status`、`pools{}`（`unit`, `daily_cap`, `reserved`, `committed`, `remaining`）、`members{}`、`alerts[]` |
| `GET /api/v1/budget/observations` | **P2 实施时新增（只读）** | 封装 `read_quota_center(..., collector_secret=...)` 的只读快照，返回每池 `status`、`source`、`checked_at`、`expires_at`、`ttl_seconds`、`metrics[]`（绝不返回 `signature` 原文或 `collector_secret`） |
| `GET /api/v1/budget/policy` | **P2 实施时新增（只读）** | 返回只读策略摘要：`collector_secret_configured: bool`、`assignee_enabled{}`、`approval_assignees[]`、`account_bindings[]`（仅 `assignee/pool/account_id/confirmed_by/confirmed_at`） |
| `GET /api/v1/events?after=...` | **已实现**（`meowteam/server.py`） | 过滤 `type == "budget.denied"` 用于展示完整拒绝历史与审计追踪 |
