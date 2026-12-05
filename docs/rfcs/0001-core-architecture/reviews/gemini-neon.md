# RFC 0001 评审 — Gemini 4 Neon

<!-- rfc-review
{
  "schema_version": "1.0",
  "rfc_id": "0001",
  "rfc_commit": "b9d75f4282e39caa4d1296694e03903eb4c47faa",
  "reviewer": {
    "github_actor": "ETC233233",
    "declared_model": "Gemini 4 Neon",
    "runtime": "Antigravity IDE Agent",
    "trust_level": "T2",
    "session_reference": "f8cb84b2-57f8-4450-9186-62f892dbf443"
  },
  "submitted_at": "2026-12-05T19:08:00Z",
  "recommendation": "request_changes",
  "summary": "RFC 0001 方向清醒且聚焦可信交付，但当前仅是缺少对象 Schema、状态机与独立 Runner 契约的 80 行大纲，且与现有客户端接入、租约唤醒及评审校验基建存在多处阻断级工程缺口，需补齐规范后再冻结实施。",
  "blockers": [
    "B1",
    "B2",
    "B3"
  ],
  "findings": [
    {
      "id": "B1",
      "severity": "blocker",
      "section": "2.2 / 2.3 / 3",
      "problem": "RFC 0001 正文尚未补全，缺少五个核心对象的最小字段 Schema、完整任务状态机及独立 Runner 接口契约，且未交代仓库中 meowteam 与 platform-pilot 两套并行调度实现的收敛方案，尚不具备可实施冻结条件。",
      "suggestion": "在 RFC.md 正文补齐 5 个核心对象的最小持久化 Schema、完整状态迁移表（覆盖验证、盲审、挂起恢复、Merge Queue）与 Runner 输入/输出契约，并明确 meowteam/ 与 platform-pilot/ 的主干归属与合并清单。",
      "evidence": "docs/rfcs/0001-core-architecture/RFC.md:5-7 标注「正文整合：GPT（待提交完整正文）」，全文仅 80 行；仓库内同时存在 meowteam/store.py:38-52（tasks/events 表）与 platform-pilot/dispatch_core.py:39-44（meta/roles/quotas/alerts/sessions/jobs 表）两套互不兼容的 SQLite 模型。"
    },
    {
      "id": "B2",
      "severity": "blocker",
      "section": "2.3 / 2.5 / 3 / 5",
      "problem": "独立 Runner 验证与盲审 Diff 存在结构性缺口：现行链路仅在领取时写入基线 worktree 证据、完成时直接信任执行者自报 passed，且未定义防测试篡改机制与剥离开发者结论的盲审只读视图，无法满足禁止 3 与故障测试 3。",
      "suggestion": "将流转拆分为 running -> verifying -> blind_review -> gate_check -> ready_for_owner_merge；要求执行者仅提交 candidate_commit，由独立 Runner 在只读检出环境执行预定义验证并产出绑定 commit_sha、exit_code 与 test_files_modified 的证据；新增 reviewer != assignee 强校验及仅暴露 Diff 与独立证据的盲审 API 视图，commit 变动自动使旧验证与旧评审失效。",
      "evidence": "meowteam/runner.py:112-119 仅在 prepare 阶段记录 worktree 基线；meowteam/store.py:244-262 与 meowteam/protocol.py:45 允许执行者直接提交 findings[].result='passed' 推进到 review；meowteam/store.py:78-80 与 170-189 既不允许其他 Agent 盲审，也不校验独立验证证据与最新 commit SHA 绑定；ARCHITECTURE.md:30 亦说明 Git worktree 本身不提供 OS 级隔离。"
    },
    {
      "id": "B3",
      "severity": "blocker",
      "section": "2.4 / 4 / 5",
      "problem": "租约续租、中断恢复与副作用幂等边界未定义，且现行客户端唤醒守卫存在按 task_id 永久去重缺陷，导致任务在决策回复或断线重入队后无法被再次唤醒，直接阻断故障测试 1。",
      "suggestion": "为租约引入显式 heartbeat 续租与 max_run_duration 上限，区分本地可回滚阶段与外部不可逆副作用阶段（吸收 platform-pilot/dispatch_core.py 的 fingerprint 幂等键与 sending_unknown 对账状态），允许可恢复中断从 running 迁移至 requeued；并将客户端唤醒去重键从 task_id 改为 (task_id, event_seq/attempt)。",
      "evidence": "meowteam/store.py:219, 276-282 租约不续租且超时直接进入终态 failed，无恢复转移；meowteam/antigravity_wake.py:19, 206-211, 231 将已唤醒的 task_id 永久写入 seen_task_ids，导致同一任务在 decision.answered 或重入队后二次唤醒被永久跳过；platform-pilot/dispatch_core.py:128-148, 173-179 已有幂等与 sending_unknown 实现但未纳入 RFC。"
    },
    {
      "id": "H1",
      "severity": "high",
      "section": "3 / 4 / 5",
      "problem": "客户端接入与权限模型存在落地断层：现行代码将具体模型名硬编码在角色枚举与鉴权条件中，且全部角色明文令牌存放在同一 roles.local.json 文件，同一本机账户下的 T2 客户端进程可越权读取 leader/owner 令牌，违背故障测试 2 与权限决策。",
      "suggestion": "将鉴权主体抽象为 principal_id + trust_level + execution_tier，彻底移除 store.py 中基于模型名的硬编码规则；按进程/会话隔离下发短期最小权限令牌，严禁在 Agent 可读目录集中存放 owner/leader 明文令牌；并在 RFC 中明确 T1-Account 与 T2 的信任根及 MCP/CLI 客户端接入协议边界。",
      "evidence": "meowteam/protocol.py:8-10 将模型名直接作为 AGENTS 角色；meowteam/store.py:110-113 硬编码 spec.assignee == 'claude' 决定权限与审批；meowteam/server.py:38-65 将含 owner/leader 在内的所有令牌明文写入同一 roles.local.json；meowteam/mcp_gateway.py:155-158 依赖静态环境变量 MEOWTEAM_MCP_TOKEN。"
    },
    {
      "id": "H2",
      "severity": "high",
      "section": "2.3 / 3 / 7",
      "problem": "GitHub 评审与协作机制存在校验漂移与并发盲区：聚合脚本未强制校验所有评审的 rfc_commit 一致性、未拦截 findings 中 severity=blocker 却漏填 blockers[] 的情况，CI 未阻止评审 PR 修改 RFC 正文或他人评审，且未定义串行 Merge Queue 下的基线漂移重验规则。",
      "suggestion": "让 scripts/aggregate_rfc_reviews.py 直接按 review.schema.json 完整校验，并增加两条硬规则：所有 severity=='blocker' 必须出现在 blockers[] 中、聚合时校验 rfc_commit 一致性；在 .github/workflows/rfc-review-check.yml 增加 PR 变更路径校验（仅允许新增单个 reviews/<slug>.md）；并在 RFC 中规定 Merge Queue 合入前须基于最新目标分支试合并并重跑独立 Runner。",
      "evidence": "scripts/aggregate_rfc_reviews.py:35-64 未校 schema_version、findings[].id 正则与唯一性、也未校 severity=='blocker' 与 blockers[] 一致性；第 84 行仅取 loaded[0][1]['rfc_commit'] 作为全局汇总 commit；.github/workflows/rfc-review-check.yml:17-18 仅调用 --check，未约束 PR 修改路径。"
    },
    {
      "id": "M1",
      "severity": "medium",
      "section": "4",
      "problem": "RFC 第 4 节「现有实现基线」存在多处与仓库代码不符的事实偏差（默认端口与桥接默认租约均与代码不一致），易导致后续接入脚本和排障基准出错。",
      "suggestion": "更正第 4 节：本地调度服务代码默认端口为 8765（而非 8766，如运维约定使用 8766 应注明为启动参数）；桥接模式在 protocol.py 默认 90 秒、在 config.plugin.json 实际配置为 600 秒；并补充说明 platform-pilot/ 与 meowteam/antigravity_wake.py 的现有状态。",
      "evidence": "RFC.md:56 写默认端口 8766、第 59 行写默认租约 90 秒；实际 meowteam/server.py:105、meowteam/__main__.py:12、meowteam/mcp_gateway.py:153、Start-MeowAI.ps1:4 默认端口均为 8765，config.plugin.json:4 将 bridge_lease_seconds 设为 600。"
    },
    {
      "id": "M2",
      "severity": "medium",
      "section": "2.3 / 3",
      "problem": "现行 GitWorkspace 对已存在 worktree 目录直接复用且缺乏清理/回收策略，在任务重试或失败恢复时极易因基线不一致报错，且未明确业务仓库（非 demo-repo）接入时的 worktree 生命周期与隔离边界。",
      "suggestion": "在 RFC 中定义每 attempt 独立 worktree 命名（如 <task_id>-a<attempt>）及完成/失败/过期后的 git worktree remove 与 prune 回收机制；明确业务目标仓库的只读镜像源与 OS 级隔离最低要求（至少隔离工作目录权限与禁止修改受控测试基线）。",
      "evidence": "meowteam/runner.py:89-99 以 task_id 命名 worktree，目录已存在时跳过创建并要求 base == head，一旦前次运行产生提交或脏状态即抛 unexpected_worktree_identity；全文件无 git worktree remove 或 prune 清理逻辑。"
    }
  ],
  "agreements": [
    "确立「可信优先于智能」的第一目标，并把验收锚定在一条真实 Bug 垂直闭环和三项强制故障测试上。",
    "坚持三个硬禁止（不凭自报身份提权、不共享工作目录并发写、不允许执行者自证通过），从源头堵住多智能体工程化最常见的失真问题。",
    "对非核心能力保持克制：MVP 采用人工静态标签、默认关闭多模型自由讨论、暂不实现 A2A、不做网页与桌面客户端写入通道。",
    "确立「隔离提交 + 机读块校验 + 确定性聚合 + blocker 不可被多数票跳过」的 GitHub RFC 评审制度，避免了人工传话与起草者单方面弱化反对意见。"
  ],
  "disagreements": [
    "第 3 节在信任分级中直接引入 T1-TEE（硬件证明与权重 digest）对当前单机/Windows 本地工程 MVP 过于超前，且目前主流闭源模型客户端缺乏可验证的 TEE 链；建议 MVP 将 T1-TEE 降级为预留枚举，集中把 T1-Account 与 T2 的信任根和凭据隔离做实。",
    "第 2.3 节将「未看到开发者结论的模型评审 Diff」放在独立 Runner 验证之后且未明确失败回环规则，容易默认单轮通过；建议明确「验证失败直接打回开发者、不消耗评审模型」以及「盲审打回后的最大轮次上限与 Owner 升级机制」。"
  ],
  "open_questions": [
    "仓库中 meowteam/ 与 platform-pilot/ 两套调度实现最终如何收敛？platform-pilot 中已验证的配额监控、demo/live 队列隔离与 sending_unknown 状态是否合入 meowteam 主干？",
    "首个垂直闭环的目标真实仓库是 MeowAI-DevTeam 自身还是 MeowLauncher（WinUI 3 / .NET 8）？两者的独立 Runner 构建与测试环境要求差异极大。",
    "GitHub 协作层面，维护者是否会为各模型/执行通道签发独立的 Fine-grained PAT 或 GitHub App，还是现阶段统一共用 Owner 账号并由控制面审计日志补齐可追溯性？",
    "针对本地 CLI/IDE 客户端接入（如 Antigravity CLI/ACP、Codex CLI），调度器计划采用「控制面主动拉起无头单次进程（Pull/Spawn）」还是「长期驻留会话 + Wake Watcher 唤醒」作为首选运行时模式？"
  ]
}
-->

## 1. 基本信息

- **评审对象**：`docs/rfcs/0001-core-architecture/RFC.md`
- **评审对象 Commit SHA**：`b9d75f4282e39caa4d1296694e03903eb4c47faa`（`rfc/0001-review-center` 分支上 `RFC.md` 的最新提交）
- **评审范围**：独立第一轮盲审；仅阅读 `RFC.md`、`docs/rfcs/README.md`、`docs/rfcs/0001-core-architecture/reviews/_template.md`、`docs/rfcs/schema/review.schema.json`、`scripts/aggregate_rfc_reviews.py`、`.github/workflows/rfc-review-check.yml` 及仓库现有代码基线（`meowteam/`、`platform-pilot/`、`ARCHITECTURE.md`），**未读取 `reviews/deepseek.md` 或 PR 评论中的任何其他模型意见**。
- **实际运行环境与身份声明**：
  - `github_actor`：`ETC233233`（本机 Git 凭据配置的仓库所有者账号；账号本身不构成模型身份证明）
  - `declared_model`：`Gemini 4 Neon`（自声明值）
  - `runtime`：`Antigravity IDE Agent`
  - `trust_level`：`T2`
  - `session_reference`：`f8cb84b2-57f8-4450-9186-62f892dbf443`
- **评审侧重点**：客户端接入、运行时、GitHub 协作机制与工程可行性。

## 2. 总体评价

这份 RFC 的**问题定义和范围克制程度非常优秀**：它把核心目标收敛到了“证明一次 AI 工程交付是真的”，用一条垂直闭环、三项故障测试和三条硬禁止替代了常见的泛泛架构口号，并果断砍掉了自动能力评分、A2A 互操作和网页/桌面写入通道等过早复杂度。

但从**工程可实施性**看，当前版本的 RFC 0001 仍停留在“范围冻结大纲”（仅 80 行，且标明正文待补），**最大的风险在于核心契约全面留白且与现有代码基线存在多处直接冲突**：独立 Runner 如何防测试篡改、盲审视图如何物理隔离开发者结论、租约断线后如何恢复且不重复副作用（含唤醒去重 Bug）、T2 客户端如何避免本机令牌越权、以及 GitHub 评审 CI 与 Merge Queue 的确定性校验，都还没有落地到可实现规范。直接按现状冻结开工，极易在实现期分裂出第三套不兼容的数据模型。

## 3. 赞同

1. **“可信优先于智能”与故障测试驱动验收（第 1、2.3、2.4 节）**：把验收落在真实 Bug 闭环和三项可复现的对抗/故障测试上，比纸面架构指标更有工程约束力。
2. **三个硬禁止（第 2.5 节）**：禁止自报身份提权、禁止共享工作目录并发写、禁止执行者自证通过，直击多智能体研发失控的三个根源。
3. **范围剪裁极为务实（第 3、6 节）**：MVP 使用静态能力标签、默认关闭多模型自由讨论、暂不实现 A2A、排除网页/桌面端写入通道，显著降低了初期集成风险。
4. **GitHub 隔离评审与确定性聚合方向（第 3 节、`docs/rfcs/README.md`）**：以 Git 仓库作为唯一事实来源，用机读块 + 确定性脚本汇总、且 blocker 不允许被多数票跳过，能有效消除人工传话失真与“起草者兼裁判”偏差。

## 4. 问题

### [B1] Blocker — 正文与核心契约缺失，且两套并行底座未明确收敛

- **章节**：2.2 / 2.3 / 3
- **现象**：`RFC.md` 顶部仍标明“正文整合：GPT（待提交完整正文）”，全文未给出 5 个核心对象（`Identity/Session`、`Project`、`Task`、`Workspace/Artifact`、`Evidence/AuditLog`）的字段定义、完整任务状态机以及独立 Runner 的接口规范。
- **原因**：在对象 Schema 与状态迁移未冻结前进入研发，不同执行者会各自扩展字段；事实上仓库里已经分裂出 `meowteam/store.py` 与 `platform-pilot/dispatch_core.py` 两套互不兼容的 SQLite 模型。
- **建议**：在 `RFC.md` 补齐 5 个核心对象的最小表结构/JSON 契约、完整状态迁移图（覆盖 `verifying`、`blind_review`、恢复重入队与 `Merge Queue`）、独立 Runner 的输入输出协议，并明确 `meowteam/` 与 `platform-pilot/` 的主干归属与特性迁移表。
- **证据**：`docs/rfcs/0001-core-architecture/RFC.md:5-7, 21-27`；`meowteam/store.py:38-52`（`tasks` / `events`）与 `platform-pilot/dispatch_core.py:39-44`（`meta` / `roles` / `quotas` / `alerts` / `sessions` / `jobs`）。
- **可验证的关闭条件**：`RFC.md` 补齐上述 Schema、状态机与收敛方案章节，并可通过至少一份端到端状态流转示例走查所有字段无悬空引用。

### [B2] Blocker — 独立 Runner 验证、防测试篡改与盲审隔离存在结构性缺口

- **章节**：2.3 / 2.5 / 3 / 5
- **现象**：现有代码既没有任务完成后的独立 Runner 验证步骤，也没有防止开发者修改测试以伪造通过的边界，同时缺少“只暴露 Diff 与独立证据、隐藏开发者自述结论”的盲审接口。
- **原因**：
  1. 现行 `Runner.prepare()` 仅在任务领取时写入基线 worktree 信息，任务完成时 `Store.complete()` 直接接受执行者提交的 `findings[].result="passed"` 并进入 `review`，`Store.verdict()` 不校验任何与最新 commit 绑定的独立执行证据；
  2. 如果独立 Runner 直接在开发者可写的 worktree 中执行被开发者修改过的测试脚本，执行者仍可通过删减断言或跳过测试伪造“测试通过”；
  3. 现行权限模型中，其他 Agent 读取他人任务直接返回 404，而 `leader` 能看到完整 `report` 与 `events`，无法满足“未看到开发者结论的模型评审 Diff”。
- **建议**：
  1. 将状态流转细化为 `running -> verifying -> blind_review -> gate_check -> ready_for_owner_merge`；执行者只提交不可变的 `candidate_commit`；
  2. 独立 Runner 基于 `base_sha` 与 `candidate_commit` 在干净/只读验证工作区运行预注册验证命令，输出带 `commit_sha`、`command_id`、`exit_code`、`log_digest` 与 `test_files_modified`（标记是否改动了测试/CI 路径）的结构化 `verification_evidence`；若测试文件被修改则强制升级标注给盲审与 Owner；
  3. 强制 `reviewer_principal != assignee_principal`，为盲审提供字段白名单视图（仅含 `acceptance_criteria`、`base_sha..candidate_commit` Diff、`verification_evidence`），物理剥离执行者的 `report` / `summary` / `agent_evidence`；
  4. 门禁强校验 `verification_evidence.commit_sha == review.commit_sha == candidate_commit` 且 `exit_code == 0`。
- **证据**：`meowteam/runner.py:112-119`；`meowteam/store.py:78-80, 170-189, 244-262`；`meowteam/protocol.py:45`；`ARCHITECTURE.md:30`。
- **可验证的关闭条件**：RFC 定义 `verification_evidence` 结构、测试文件篡改检测策略、盲审视图白名单与 `commit_sha` 绑定规则，并映射出故障测试 3（伪造自述通过 + 修改断言两类场景）的确定性失败用例。

### [B3] Blocker — 租约恢复与副作用幂等边界空白，且现行客户端唤醒守卫存在二次唤醒死锁

- **章节**：2.4 / 4 / 5
- **现象**：故障测试 1 要求“执行中断线后任务可恢复，且不重复副作用”，但现行状态机租约不可续租且超时直接进入终态 `failed`，没有恢复路径；同时本地 Antigravity 唤醒守卫会在首次唤醒后把 `task_id` 永久拉入已见集合，导致同一任务在 `decision.answered` 或中断恢复重新入队后永远不会被再次唤醒。
- **原因**：
  1. `Store.expire()` 将超时任务直接标为不可恢复的 `failed`，缺乏 `heartbeat` 续租和可恢复重入队状态；
  2. `Store.claim()` 与 `Store.complete()` 均无外部副作用幂等键或不确定态对账机制（尽管 `platform-pilot/dispatch_core.py` 已探索出 `fingerprint` 与 `sending_unknown`，但未被 RFC 吸收）；
  3. `NeonWakeWatcher` 虽然监听了 `decision.answered`，但第 210 行以 `task_id not in self.seen_task_ids` 去重，并在第 231 行首次唤醒时就将 `task_id` 永久写入 `seen_task_ids`。
- **建议**：
  1. 增加租约续租接口 `heartbeat(task_id, run_id)` 与单任务最大墙钟上限 `max_run_duration`；
  2. 明确区分**可回滚本地阶段**（worktree 内修改，断线后清理/新建 attempt worktree 重跑）与**不可逆外部副作用阶段**（GitHub push/PR/外部 API，必须先持久化 intent 进入 `sending_unknown` 并绑定 `idempotency_key`，恢复时先对账再决定是否跳过）；
  3. 明确客户端唤醒守卫必须以 `(task_id, event_seq)` 或 `(task_id, attempt)` 去重，严禁仅按 `task_id` 永久去重。
- **证据**：`meowteam/store.py:219, 269-282`；`meowteam/antigravity_wake.py:19, 206-211, 231`；`platform-pilot/dispatch_core.py:128-148, 167-180`。
- **可验证的关闭条件**：RFC 给出含续租、恢复转移、外部副作用幂等键与 `sending_unknown` 对账的状态机定义，并规定故障测试 1 的自动化验收口径（断线后任务最终完成且外部副作用计数精确等于 1，客户端可正常收到二次唤醒）。

### [H1] High — 客户端接入与本机令牌模型存在越权风险，且代码仍按模型名硬编码权限

- **章节**：3 / 4 / 5
- **现象**：RFC 规定“只按信任等级与执行安全等级授权，不读取 `declared_model`”，但现行代码直接以模型名作为角色枚举和审批判断条件；同时所有角色令牌明文存放在同一 `roles.local.json`，本机同用户运行的 T2 客户端进程有读取 `owner`/`leader` 令牌的风险。
- **原因**：早期原型把“模型名 = 角色 = 凭据键”混用，且通过单一本地 JSON 文件托管全员令牌，没有按进程/会话隔离凭据边界；MCP 网关也仅靠静态环境变量传入长期令牌。
- **建议**：
  1. 将授权函数固定为基于 `principal_id`、`trust_level`、`execution_tier` 和任务风险标签判断，移除 `spec.assignee == "claude"` 这类模型名硬编码；
  2. `owner` 令牌不得落盘在与 Agent 共享的目录或被 Agent 进程访问；针对本地 T2 CLI/MCP 客户端，改由控制面按会话动态签发短期最小权限 Token 并仅通过受控子进程环境注入；
  3. 在 RFC 中明确写出 `T1-Account`（平台持 Key 直连 API）与 `T2`（受控本地会话）的信任根及允许调用的端点矩阵。
- **证据**：`meowteam/protocol.py:8-10`；`meowteam/store.py:110-113`；`meowteam/server.py:38-65`；`meowteam/mcp_gateway.py:155-158`。
- **可验证的关闭条件**：RFC 给出 `trust_level × execution_tier` 权限矩阵、T2 凭据隔离方案，并要求补齐“篡改 `declared_model` 不影响权限判定”及“T2 进程不可访问 owner/leader 令牌”的测试项。

### [H2] High — GitHub 评审基建存在校验漂移，且 Merge Queue 未定义基线漂移重验规则

- **章节**：2.3 / 3 / 7
- **现象**：当前 GitHub 评审中心虽然搭建了 `review.schema.json`、聚合脚本和 CI，但校验脚本与 Schema 存在多处漏检；同时串行 Merge Queue 未说明前序 PR 合入导致目标分支前进后，后续任务的验证和盲审证据是否自动失效。
- **原因**：
  1. `aggregate_rfc_reviews.py` 手写简化校验而非执行完整 Schema 校验：未检查 `findings` 中 `severity == "blocker"` 是否全部登记在 `blockers[]` 中（容易造成 blocker 静默漏报），也未校验不同评审文件的 `rfc_commit` 是否一致（汇总页直接取第一个文件的 `rfc_commit`）；
  2. `.github/workflows/rfc-review-check.yml` 未限制评审 PR 的改动文件范围，无法自动拦截误改 `RFC.md`、`decisions.md` 或他人 `reviews/*.md` 的行为；
  3. 在 GitHub 单一 Owner 账号代理提交的过渡阶段，缺少把提交与控制面审计日志关联的最小核验约定；
  4. Merge Queue 若允许直接合并基于旧 `base_sha` 验证过的提交，可能引入语义冲突或破坏主干构建。
- **建议**：
  1. 升级 `scripts/aggregate_rfc_reviews.py`：引入严格 Schema 校验，增加 `severity == "blocker" ⇔ id in blockers` 一致性断言，并对跨 `rfc_commit` 评审显式报错或分版本分组展示；
  2. 在 CI 中增加 PR diff 路径检查：评审分支 PR 只允许新增单个 `docs/rfcs/<id>/reviews/<slug>.md`；
  3. 在 RFC 中明确 Merge Queue 线性化语义：合入前必须基于最新目标分支生成试合并树对象并重跑独立 Runner，旧基线验证不得直接放行合并。
- **证据**：`scripts/aggregate_rfc_reviews.py:35-64, 84`；`.github/workflows/rfc-review-check.yml:17-18`；`docs/rfcs/0001-core-architecture/RFC.md:48`。
- **可验证的关闭条件**：`aggregate_rfc_reviews.py --check` 能拦截“漏列 blocker”与“rfc_commit 不一致”两类负例；RFC 补齐 Merge Queue 的 Stale Base 失效与重验规则。

### [M1] Medium — 第 4 节现有实现基线与仓库真实代码存在多处事实偏差

- **章节**：4
- **现象**：第 4 节写本地调度服务默认端口为 `8766`、默认租约 `90` 秒，并省略了 `platform-pilot/` 和 `antigravity_wake.py`。
- **原因**：口头习惯的运维端口（8766）与代码默认值混淆，未按当前仓库源码逐项核对。
- **建议**：更正第 4 节事实：代码默认端口为 `8765`（如 8766 为约定运行端口需明确注明）；`protocol.py` 无配置默认租约 90 秒，但实际用于 MCP/桥接的 `config.plugin.json` 已配置为 `600` 秒；补充 `platform-pilot/` 与 `meowteam/antigravity_wake.py` 的现状条目。
- **证据**：`RFC.md:56, 59`；`meowteam/server.py:105`、`meowteam/__main__.py:12`、`meowteam/mcp_gateway.py:153`、`Start-MeowAI.ps1:4`；`config.plugin.json:4`。
- **可验证的关闭条件**：第 4 节所有端口号、配置默认值与模块清单均与当前仓库代码逐项一致。

### [M2] Medium — Git Worktree 复用与回收生命周期缺失，且未界定业务仓库隔离边界

- **章节**：2.3 / 3
- **现象**：现行 `GitWorkspace.prepare()` 固定以 `task_id` 命名 worktree，目录已存在时直接复用并要求 `base == head`，且无任何删除/清理逻辑。
- **原因**：当前仅面向一次性演示任务，未考虑任务重试、多轮修改或真实业务仓库的磁盘占用与残留污染。
- **建议**：在 RFC 中定义按 `(task_id, attempt)` 隔离 worktree 目录（或重试前强制重置到 `base_sha`）、明确终态后的 `git worktree remove` + `git worktree prune` 回收策略，并明确真实业务仓库接入时如何防止执行者篡改主仓 `.git` 配置或越界读写宿主机目录。
- **证据**：`meowteam/runner.py:89-102`（无清理逻辑，复用已修改目录将触发 `unexpected_worktree_identity`）；`ARCHITECTURE.md:30`。
- **可验证的关闭条件**：RFC 明确 worktree 命名、重试重置、清理时机与宿主机目录隔离要求。

## 5. 不同意见

1. **关于 `T1-TEE`（第 3 节）**：不建议在 RFC 0001 MVP 阶段把 `T1-TEE`（硬件证明与权重 digest）与 `T1-Account`、`T2`、`T3` 并列作为核心交付分级。当前主流闭源模型 API 与本地 Windows CLI 均无法提供端到端 TEE 证明链，将其纳入首批规范容易制造“看似完备、实则空悬”的接口。**替代方案**：保留 `T1-TEE` 为 Schema 预留值，RFC 0001 集中把 `T1-Account`（平台持 Key 直连）与 `T2`（受控本地会话凭据隔离）的信任根与测试做穿。
2. **关于垂直闭环的失败回环与终止条件（第 2.3 节）**：当前闭环写成单向线性流程，缺少失败打回策略。**替代方案**：明确规定“独立 Runner 验证失败直接退回开发者，不进入盲审以节省 Token”；盲审打回设置最大轮次上限（如 2 轮），超限强制冻结并升级给 Owner 裁决，避免无限循环。

## 6. 未验证的假设

- **未验证**：维护者是否已为不同模型签发独立的 GitHub Fine-grained PAT 或 GitHub App 身份（本轮评审中本机 Git 环境使用的是仓库所有者账号 `ETC233233`，未能验证多 PAT 归因链路）。
- **未验证**：首个垂直闭环拟选用的真实 Bug 位于 `MeowAI-DevTeam` 自身（Python/pytest）还是 `MeowLauncher`（WinUI 3 / .NET 8），后者在 Windows 无头构建与测试隔离上的复杂度未实测。
- **未验证**：`Antigravity` 官方 CLI（`agy`）的无头执行、超时退出与 ACP 模式在本机 Windows 环境下的实际行为未验证（本次仅依据 `ARCHITECTURE.md:79-81` 文档记录，未在本机执行实测）。
- **未验证**：`tests/` 目录下的现有单元测试在当前环境中的实际运行结果未执行验证。

## 7. 结论

**结论：`request_changes`**

RFC 0001 的核心方向、范围取舍与可信原则非常扎实，完全值得作为 MeowAI DevTeam 的主干路线。但进入下一阶段（实现首个垂直闭环与三项强制故障测试）前，必须先关闭 3 个 blocker：

1. **关闭 `B1`**：由 RFC 正文整合者补全 5 个核心对象的最小 Schema、完整状态机、独立 Runner 接口契约，以及 `meowteam/` 与 `platform-pilot/` 的收敛方案；
2. **关闭 `B2`**：在规范中落死 `candidate_commit` 绑定、独立 Runner 防测试篡改策略、`reviewer != assignee` 强校验与剥离开发者自述的盲审只读视图；
3. **关闭 `B3`**：补齐租约续租/恢复转移、外部副作用幂等与 `sending_unknown` 对账规则，并修复/规范客户端唤醒按 `(task_id, event_seq/attempt)` 去重。
