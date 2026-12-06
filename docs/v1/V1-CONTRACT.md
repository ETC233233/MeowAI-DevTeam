# MeowAI DevTeam — V1 冻结最小契约（正式版）

> 冻结日期：2026-12-06
> 审批链路：Leader（`GPT-6.2 Sol`）定版，按 S0 → S1-01 → S1-02 / S1-03 → S1-04 → S1-05 顺序推进。
> 阶段 1 仅开放 `Antigravity 8766 + Neon` 一条真实自动化通道，接入现有 `127.0.0.1:8770` 工作台。

## 1. 四张核心表（单库 + 版本化迁移）

| 表 | 主键与关联 | 状态与写入约束 |
| :--- | :--- | :--- |
| `tasks` | `task_id`；记录 `active_attempt_id`、仓库、基准 SHA、验收命令标识 | `OPEN → VERIFIED → MERGED / CLOSED`（Owner 也可从 `OPEN` 关闭）。`MERGED` 须有实际合并 SHA，`CLOSED` 须有关闭原因。 |
| `attempts` | `attempt_id`；关联 `task_id`、`session_id`；`dispatch_id` 唯一 | `QUEUED → DISPATCHING → RUNNING → SUBMITTED → VERIFIED`；`DISPATCHING / RUNNING` 超时进 `RECONCILING`；终态 `FAILED / CANCELLED`。记录工作区、租约、提交 SHA 与验证证据引用。 |
| `sessions` | `session_id`；关联 `adapter_id`、提供方账户引用、外部会话引用 | `BINDING / ACTIVE / LOST / CLOSED`。记录 `trust_level`（`L1/L2/L3`）、请求模型与档位、可验证参数及依据。 |
| `events` | `event_id`；关联任务/Attempt/会话；报告 `(task_id, attempt_id, dispatch_id, report_id)` 唯一 | 仅追加。报告收件、状态推进与审计同一事务提交。 |

**核心执行语义**：
- 派单前先持久化 `dispatch_id`；同键同载荷重放返回原结果，同键不同载荷返回 `IDEMPOTENCY_CONFLICT`。
- 每个任务最多一个在途 Attempt；`DISPATCHING/RUNNING` 超时进入 `RECONCILING` 保留原派单与槽位，仅可信终止或确认后的 `CANCELLED` 才释放槽位（`CANCEL_REQUESTED` / `UNKNOWN` 均不得释放槽位或触发重派）。
- 基础设施保活（Bridge/进程/工作区）与任务进度分开记录。

## 2. 角色写权限

- **控制引擎**：四张表的唯一业务写入者。
- **Owner**（8770 同源登录 + CSRF）：建单、单次审计放行、审批合并或关闭（绑定具体 Attempt、提交 SHA 与验证证据）。
- **Bridge / 客户端**：通过引擎收件，成功回报最高推进到 `SUBMITTED`，**无权写 `VERIFIED / MERGED / DONE`**。
- **本地确定性 Verifier**：提交退出码、日志引用、实际测试 SHA 和白名单测试命令标识；引擎核对后推进 `VERIFIED` 并同事务更新任务。
- **GitHub / 外部 CI**：外部维护与证据来源；任务、会话、内部通信、额度凭据与审计保留本地。`/legacy` 若保留写入口亦须走同一引擎。

## 3. `ClientAdapter` 最小协议与会话可信等级

所有操作带 `task_id / attempt_id / dispatch_id`；回报额外带稳定 `report_id`。
- `dispatch` → `ACCEPTED / ALREADY_ACCEPTED` + 外部会话引用 + 可信等级与验证依据
- `status` → `RUNNING / SUBMITTED / FAILED / CANCELLED / UNKNOWN` + 最近可重放回报引用
- `cancel` → `CANCEL_REQUESTED / CANCELLED / UNKNOWN`
- 客户端回报入口 → `RECORDED / DUPLICATE`（`SUBMITTED` 须带提交 SHA）
- **可信等级**：8766 静态令牌基线记 `L1`；S1-02 须交付短期会话绑定 `L2`、`status/cancel` 与稳定 `report_id`；可验证参数与请求不一致直接拒绝绑定，无法独立校验字段标为未知；强校验实际参数方记 `L3`。
- **错误码**：`INVALID_REQUEST / AUTH_FAILED / SESSION_MISMATCH / IDEMPOTENCY_CONFLICT` 拒绝并审计；`UNSUPPORTED` 阻断；`UNAVAILABLE / TIMEOUT / UNKNOWN_DISPATCH` 在可能已送达时进 `RECONCILING`。

## 4. 双模门禁与 `model_profiles.json`

- **订阅池**：五态 `AVAILABLE / LOW / COOLDOWN / EXHAUSTED / UNKNOWN` + 并发槽位。阶段 1 仅开放 `Neon` 单槽位；`UNKNOWN` 或过期仅允许 Owner 在 8770 一次性审计放行（记录操作者/原因/账户/Attempt/有效期）；`COOLDOWN / EXHAUSTED / PAUSED` 持续阻断。
- **现金池（DeepSeek）与动态路由**：留待阶段 2（保留 PR #12 `d679dc6` 与 PR #13 `0b1512c` 基线）；Claude 保持 `PAUSED`。
- **`model_profiles.json`**：冻结 `schema_version` 与各模型 `provider / model_id / pool / role / status / default_effort / escalation / allowed_task_types`；阶段 1 固定路由 `Neon · high` 完成闭环联调。

## 5. 阶段 1 MeowLauncher 实机验收锁定

- 目标仓：本地 MeowLauncher Git 仓库（具体本地路径由运行时配置指定，不写入仓库契约）
- 干净基准提交：`f67848a32570bacb8d6dc8549d58ae4ce5ed3a84`（由 Git Worktree 隔离创建，严禁触碰原脏工作树）
- 确定性验证命令：`python tools/test_resource_filters.py`（S1-03 须在干净 `f67848a` Worktree 复核基线，S1-05 新增 1~2 条纯离线过滤边界回归用例）
