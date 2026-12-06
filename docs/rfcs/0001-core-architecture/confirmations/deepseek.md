# DeepSeek 定向确认 — RFC 0001 v0.2（§3–§5、§10）

| 项 | 值 |
| --- | --- |
| reviewed_sha | `6c1651a5dfbd5c294313a21754771462b9815fd9`（PR #7 head） |
| 评审基线分支 | `design/0001-gpt-rfc-v0-2` |
| 实际 GitHub actor | ETC233233 |
| 声明模型 | DeepSeek（按 §6 仅 `declared_model` 自述，T3，不据此授予任何权限） |
| 结论 | **changes_required** |
| 范围 | §3 数据模型与约束、§4 状态机与迁移、§5 API 契约/幂等/错误、§10 数据迁移 |
| 执行状态 | 未运行任何 DDL、服务、迁移或测试；本文件仅为契约层面的可实现性确认 |
| 边界 | 不重复第一轮意见；不关闭 §12 中任何 blocker；本文件不构成对 B1/B2 的验收 |

确认原则：v0.2 把“模型提计划、确定性代码控状态”这条主线落到了可检查的字段与迁移上，方向可直接进入实现。以下只列**会改变 DDL 或接口实现**的差异：每条给条款、严重度、可复现反例、最小修正、可执行验证。若 §3/§4 文本不先收敛，P1 的 DDL 会替规范做决定，这正是本 PR 需要避免的。

## 差异清单

| ID | 严重度 | 条款 | 差异 |
| --- | --- | --- | --- |
| DD-01 | high | §4 | `blocked` 无任何出口迁移，与“带 resume_target”自相矛盾，按“未列迁移拒绝”永久卡死 |
| DD-02 | high | §4 | `needs_reconcile` 出口只有文字描述，未收敛为可枚举的状态集合 |
| DD-03 | high | §3/§8/§11 | `evidence` 缺 verification 绑定与 generation，旧 generation 证据无法被拒 |
| DD-04 | high | §3/§5/§9 | 缺少 owner authorization 实体；`merge-authorize` 无幂等键、无撤销路径 |
| DD-05 | high | §4/§5 | `/agent/claim` 无法定向恢复；`queued` 可被任意能力主体领走，违反“原主体可恢复”前提 |
| DD-06 | high | §3/§5 | `candidate`/`report`/`decision` 无幂等键；`candidates` 无 `(task_id,commit_sha)` 唯一约束 |
| DD-07 | medium | §3/§4 | 同 attempt 新 generation 时 `sessions` 行是新增还是更新未定义；token 轮换与吊销历史冲突 |
| DD-08 | medium | §3/§9 | “每项目串行合并”无落库约束，`merge_intents` 无 `project_id`，Merge Queue 无处表达 |
| DD-09 | medium | §3 | `principals.capabilities` 是授权输入却存 JSON，违反 §3 自定的“授权字段不得只在 JSON” |
| DD-10 | medium | §3/§8/§9 | spec criteria 与保护路径未列表化，`gate_check` 必须解析 `canonical_json`，无法用约束防重复/缺失 |
| DD-11 | medium | §5 | 错误优先级只有一句括号说明，未给完整顺序与判定顺序测试向量 |
| DD-12 | medium | §10 | 缺 legacy → 新三轴的状态映射矩阵、demo/live 隔离落库规则；“标 unverified/blocked”二义 |
| DD-13 | medium | §3/§4 | `allocating` 阶段租约起算点与崩溃恢复路径缺失，可留下无租约的悬挂 attempt |
| DD-14 | low | §3 | append-only/冻结后不可变只作文字声明，未要求触发器清单，SQLite 不会自动阻止 UPDATE |
| DD-15 | low | §3/§7 | `wake_outbox` 缺 `(delivery_state,retry_at)` 索引与终态取值，重启恢复只能全表扫 |

## 详细说明

### DD-01 `blocked` 无出口（high）
- **条款**：§4 “`blocked` 带 `reason` 和 `resume_target`”；迁移表列出 `verifying → blocked`（环境不全/flaky/标准不可区分），但没有任何 `blocked → *` 行；同节又规定“未列迁移拒绝”。
- **反例**：Verifier 环境缺依赖 → 任务 `blocked(reason=env_missing, resume_target=verifying)`。补齐环境后 Owner/控制面无法把它送回 `verifying`：任何迁移都落在“未列”集合，任务永久停在非终态、无法重试也无法取消（`blocked` 不在 §4 终态集合）。
- **修正**：在 §4 补三行并给守卫条件——`blocked → verifying`（`resume_target=verifying` 且证据未失效、candidate 未变，重新签发 verifier 租约）；`blocked → queued`（`resume_target=queued`，工作区可复用或新 attempt）；`blocked → cancelled/failed`（Owner 裁决或 `max_attempts` 耗尽）。同时约束 `resume_target` 取值属于 {`queued`,`verifying`,`review`}。
- **可执行验证**：状态机单元测试遍历每个非终态，断言存在至少一条离开该状态的合法迁移；对 `blocked` 断言 `resume_target ∈ {queued,verifying,review}` 且 `blocked → verifying` 在 candidate 未变时通过、candidate 已变时被拒。

### DD-02 `needs_reconcile` 出口不可枚举（high）
- **条款**：§4 “由确定性对账决定后续阶段；不明则 `blocked`”——目标集合是自然语言。
- **反例**：实现者只能写 `if` 分支猜测；两套实现对同一 `needs_reconcile` 记录给出不同目标，迁移矩阵与测试无法穷举。
- **修正**：写成 `needs_reconcile → {queued | verifying | review | rejected | failed | blocked}`，并给出每个目标的判定条件（上游副作用已确认/未生效、candidate 是否仍为 current、证据是否 stale），与 §7 “sending_unknown”三态一一对应。
- **可执行验证**：对 `needs_reconcile` 的每条出边写一个 fixture（副作用已生效/未生效/不明），断言映射唯一且 `blocked` 仅在前两者都不能判定时出现。

### DD-03 `evidence` 缺 verification 绑定与 generation（high）
- **条款**：§3 `evidence(candidate_id, producer_id, kind, binding_json, signature, key_id)`；§11 要求“旧 verifier generation、旧证据均拒绝”；§8 的签名 envelope 含 `verification_id`、`verification_generation`，但 `evidence` 表没有这两列。
- **反例**：generation 1 的 verifier 对候选 C 产出签名证据；Executor 请求决策 → `waiting_leader` → 恢复后同 attempt 新 generation 2，候选仍为 C。gate 拿到 C 与“签名有效”的证据即可放行，无法区分它来自已被撤销的 generation 1；若把 `verification_generation` 只放在 `verification_runs`，`evidence` 与 run 的关联也只是 `binding_json` 里的字符串，可被构造。
- **修正**：`evidence` 增 `verification_id`（FK `verification_runs`，NOT NULL）与 `verifier_generation`（或由 `verification_runs.verification_generation` 经 FK 派生并加 `CHECK`）；`gate_check` 的 snapshot 只接受 `verifier_generation = tasks.generation` 且 run 状态未吊销的 evidence。
- **可执行验证**：构造 generation 1 证据 + generation 2 当前任务，断言 gate 返回 `stale_evidence` reason code；对 `evidence` 插 NULL `verification_id` 断言 CHECK 失败。

### DD-04 Owner 授权无实体、批准无幂等/撤销（high）
- **条款**：§3 `merge_intents.owner_authorization_id` 引用的实体未在表清单中定义；§5 `merge-authorize` 入参为 `owner, candidate_id, gate_digest, expected_head_sha, expected_target_sha`，未定义幂等键与撤销；§4 又要求“candidate/spec/base/证据失效 → 撤销旧授权”。
- **反例**：Owner 双击或重放同一审批 → 两次 `merge-authorize`：第二次要么因 `expected_target_sha` 已变失败（可接受），要么在目标未变时生成第二个 `merge_intents` 行，触发两次远端合并尝试；更糟的是候选变更后旧授权仍可被 `merge_intents` 引用，因为没有任何字段能标记“该授权已被撤销”。
- **修正**：新增 `owner_authorizations(authorization_id, task_id, candidate_id, gate_digest, expected_head_sha, expected_target_sha, approved_by, approved_at, expires_at, consumed_by_merge_id, revoked_at, request_key, UNIQUE(task_id, request_key))`；`merge-authorize` 必带 `request_key`，重复同键同 payload 返回既有授权；部分唯一索引保证每任务至多一条未消费未撤销授权；撤权在候选/基线失效事务内写 `revoked_at` 并发事件。
- **可执行验证**：同 `request_key` 重放 `merge-authorize` 断言只产生一行授权、返回同一 `authorization_id`；候选变更后断言旧授权 `revoked_at` 非空且 gate 拒绝 `merge_authorized`。

### DD-05 claim 无法定向恢复、跨主体接管无约束（high）
- **条款**：§4 `waiting_leader → queued` 的前提是“工作区安全且原主体可恢复 → 同 attempt 新 generation”；§5 `POST /agent/claim` 只接受 `capability_filter`。
- **反例**：任务 A 进入 `waiting_leader` 后回到 `queued`。主体 B（具备同 capability）调用 claim 先拿到它，平台按正常路径创建新 attempt/新工作区，与“原主体同 attempt 新 generation”直接矛盾；主体 A 也没有任何参数能声明“我要恢复 task A”，只能靠轮询撞运气。
- **修正**：`/agent/claim` 增加可选 `task_id`：给定 `task_id` 时仅当该任务处于 `queued` 且（`assignee_id` 为空或等于调用主体）或策略显式允许接管时成功，否则 `409 NOT_RESUMABLE`；未给 `task_id` 时 `queued` 任务不得被非原主体领走（原主体仍存在且未禁用时）。恢复分支与新建分支在响应里用 `resumed: bool` 区分。
- **可执行验证**：两个主体并发 claim 同一 `queued` 任务，断言最多一个成功且恢复方保持 `attempt_no` 不变、`lease_generation` 加一。

### DD-06 写接口幂等键缺失（high）
- **条款**：§5 只对任务创建给了 `request_key`/`request_hash`（§3 `tasks UNIQUE(project_id,request_key)`）；`/candidate`、`/report`、`/decision-request` 未定义幂等键，`candidates` 无 `(task_id,commit_sha)` 唯一约束。
- **反例**：Executor 网络重试 `POST /candidate` 同一 commit → 两条 `candidates` 行；`current_candidate_id` 指向后者，前者的 verifier run 与 evidence 变为悬挂记录，gate 以“candidate 不一致”拒绝，但资源已经浪费且审计上出现两条等价候选。
- **修正**：`candidates` 加 `UNIQUE(task_id, commit_sha)`，重复提交返回既有 `candidate_id`；`reports` 用 `UNIQUE(attempt_id, generation)`；`decision-request` 用 `UNIQUE(attempt_id, generation, request_key)`；三个接口均接受 `request_key` 并在 body 里回显。
- **可执行验证**：同一 `request_key` 连发两次 candidate 断言只有一行、返回同一 ID；不同 `lease_generation` 的 report 断言被 `409 STALE_ATTEMPT` 拒绝。

### DD-07 generation 与 sessions 行语义（medium）
- **条款**：§3 `sessions(..., scope_generation, token_hash UNIQUE, revoked_at)`；§4 “generation 每授予新执行权加一”；§5 claim 返回 `run_token`。
- **反例**：同 attempt 新 generation 若 UPDATE 原 `sessions` 行，新 token 与旧 token 的 `token_hash` 需要替换，`revoked_at` 语义丢失且无法审计“哪些请求属于哪一代授权”；若新增行，§3 未说明，实现者很可能选前者。
- **修正**：明确“每次签发 run 凭据新增一行 `sessions(kind=run)`，旧行在同一事务写 `revoked_at`”，并规定 `(session_id)` 主键、`(principal_id, scope_attempt_id, scope_generation)` 唯一（避免同代重复签发）。
- **可执行验证**：恢复流程后断言旧 session `revoked_at` 非空、旧 token 请求返回 `401 SESSION_REVOKED`、新 session 行 `scope_generation` 加一。

### DD-08 合并串行性无落库约束（medium）
- **条款**：§9 要求“串行执行准备合并”，§3 `merge_intents` 无 `project_id`，也无“每项目一条活跃合并”的约束。
- **反例**：同项目两个任务同时 `ready_for_merge`，两条 merge_intent 同时存在，两次 `merge-authorize` 都通过 gate；第二个按 `expected_target_sha` 失败，产生一次无谓试合并与一条 `needs_reconcile`，若远端操作非幂等还可能重复推送。
- **修正**：`merge_intents` 增冗余 `project_id`（写入时校验等于 task.project_id），加部分唯一索引 `UNIQUE(project_id) WHERE status IN ('prepared','authorized','merging')`；或 `projects.merge_lock_holder/merge_lock_acquired_at` 加条件更新。二者择一，不能只写在文字里。
- **可执行验证**：并发插入两条同项目活跃 merge_intent，断言第二条因唯一约束失败并返回 `409 MERGE_QUEUE_BUSY`。

### DD-09 `principals.capabilities` 存 JSON（medium）
- **条款**：§3 自定“状态/授权/门禁字段不得只存在展示 JSON”；而 `principals.capabilities` 正是 §6“服务端 capability”的授权输入。
- **反例**：策略层读取 `capabilities` JSON 时字段名不一致或出现未知 capability，DDL 无任何约束可拒绝；两份实现（pilot / meowteam）会各自解释该 JSON。
- **修正**：`principal_capabilities(principal_id, capability, granted_by, granted_at, PRIMARY KEY(principal_id,capability))`，capability 取值受 `CHECK` 或字典表约束；若保留 JSON，则明确它是派生缓存、唯一权威为表，并在启动时做一致性校验。
- **可执行验证**：写入未知 capability 断言 CHECK/字典校验失败；删除表行后断言该 principal 的 claim 被拒。

### DD-10 spec criteria 未列表化（medium）
- **条款**：§8 criteria 在 `specs.canonical_json` 内；§9 gate 需判定“全部必需机器标准 passed”。
- **反例**：`canonical_json` 里两个 criterion 复用同一 `id`，或 `type=machine` 却无 `command_id`，冻结校验只验 hash 仍通过；gate 只能解析 JSON 后自行去重，不同实现结果不同。
- **修正**：`spec_criteria(spec_id, criterion_id, type, required, command_id, expected_exit, PRIMARY KEY(spec_id,criterion_id))` 与 `spec_protected_paths(spec_id, path_pattern)`；`canonical_json` 保留为原文，但冻结事务内从结构化行重建并校验 `spec_hash` 一致。
- **可执行验证**：重复 `criterion_id` 的 spec 在冻结时断言失败；`type=machine` 缺 `command_id` 断言失败；gate 对缺失 criterion 结果返回 `missing_criterion` reason code。

### DD-11 错误优先级（medium）
- **条款**：§5 仅写“若 token 已吊销先 401”。
- **修正**：给出判定顺序并逐条测试：① session 不存在/已吊销 → 401；② scope 与资源不匹配 → 403 `SCOPE_MISMATCH`（资源对调用者不可见时用 404）；③ 资源不存在 → 404；④ attempt 非当前 → 409 `STALE_ATTEMPT`；⑤ 租约过期/已撤 → 409 `LEASE_EXPIRED`；⑥ 请求格式/脏工作区/无改动 → 422；⑦ 状态与证据冲突 → 409；⑧ 环境分配失败 → 503。顺序写入 §5 表，避免实现者按 HTTP 直觉排序。
- **可执行验证**：对每个错误码构造“同时命中两条”的请求（如过期租约 + 已吊销 token），断言返回优先级更高者。

### DD-12 §10 缺 legacy 映射矩阵（medium）
- **条款**：§10 要求“记录映射与冲突”“历史 review/accepted/merge_authorized 不映射 passed/merged，标 unverified/blocked”，但没有逐状态的映射表，也未说明 `unverified`（verification 值）与 `blocked`（status 值）是同时设置还是二选一；demo/live 分离只在文字里。
- **反例**：实现者把旧 `accepted` 映射为 `status=review, verification=unverified`；另一实现映射为 `status=blocked`。两者的 API 可见状态、能否被 claim、能否进入 gate 完全不同，迁移对账无法通过。
- **修正**：§10 增矩阵（旧状态 → status / verification / review_state / 是否需新 attempt / reason code），例如：旧 `accepted` → `queued`+`pending`+新 attempt(reason=`legacy_reverify`)；旧 `merge_authorized` → `blocked`+`unverified`(reason=`legacy_authorization_invalid`)；旧 `merged` 仅当有可核实远端回执才 `merged`，否则 `blocked`+`unverified`；同时新增 `import_runs`/`import_map` 表落库 source_id、行号、摘要、映射结果，并明确 `projects.mode` 区分 demo/live、导入事务禁止跨 mode 合并。
- **可执行验证**：迁移 dry-run 后对每个旧状态断言新三轴取值符合矩阵；重复导入断言 `import_map` 幂等而非新增行；demo 库与 live 库同时导入断言冲突被拒。

### DD-13 `allocating` 租约与崩溃恢复（medium）
- **条款**：§4 `queued → allocating`（原子 claim，分配 attempt/generation），`allocating → running`；§3 `attempts.lease_expires_at`、`workspaces.state`。
- **反例**：claim 事务提交后、workspace 创建前进程崩溃：attempt 处于 `allocating`，若 `lease_expires_at` 尚未写入则没有任何超时机制能回收它，任务永久停在非终态。
- **修正**：明确 claim 事务内同时插入 `attempts(state='allocating', lease_expires_at=now+120s)` 与 `workspaces(state='preparing')` 后才对外返回；watchdog 扫描 `state IN ('allocating','running') AND lease_expires_at < now` → `requeued`；workspace 创建成功转 `ready`，失败则同事务回滚 attempt。
- **可执行验证**：在 workspace 创建处注入崩溃，断言 watchdog 在 120 秒后将该 attempt 置 `requeued` 并释放工作区；不注入时断言 `allocating` 不出现无租约行。

### DD-14 不可变性需触发器清单（low）
- **条款**：§3 对 `candidates`/`evidence`/`events` 标 append-only，对 `specs` 冻结后不可变。
- **反例**：SQLite 不会因为注释而拒绝 `UPDATE evidence SET signature=...`；任意写路径（含迁移脚本）都可改。
- **修正**：DDL 给出 `BEFORE UPDATE/DELETE ... RAISE(ABORT,'append_only')` 触发器清单与例外白名单（如 `specs.frozen_at` 的一次性写入用状态检查而非开放 UPDATE）。
- **可执行验证**：DDL 测试对每张不可变表执行 UPDATE/DELETE 断言 `SQLITE_CONSTRAINT`。

### DD-15 `wake_outbox` 扫描与终态（low）
- **条款**：§3 `wake_outbox(delivery_state, retry_at, delivery_count)`；§7 要求重启后恢复投递。
- **修正**：补 `CREATE INDEX ON wake_outbox(delivery_state, retry_at)`，并定义终态取值（`pending/sending/sent/acked/dead`）与 `dead` 的判定（`delivery_count` 上限或过期）。
- **可执行验证**：写入一万条 `sent` 行后断言到期扫描走索引（`EXPLAIN QUERY PLAN` 不含全表扫）。

## 与 v0.2 一致、无需改动的部分（避免重复第一轮意见）

三轴状态拆分（status / verification / review_state）、`attempt` 与 `generation` 分离（D07）、`ready_for_merge`/`merge_authorized`/`merged` 分离（D08）、受保护测试从可信来源运行并记录实际测试树（D06）、Verifier 为确定性服务（D05）、错误码集合本身、`wake_outbox` 以事件为键（D07）——这些在实现上可直接采用。

## 结论与建议顺序

`changes_required`。DD-01～DD-06 是需要先改 §3/§4/§5 文本（或明确委派给 P1 DDL 并给出约束形式）的阻断差异：它们决定状态机是否可终止、证据是否可失效、审批是否可幂等、恢复是否可定向。DD-07～DD-13 必须在 P1 的 DDL/迁移 PR 中落地为具体 CHECK/索引/触发器与测试，否则“字段表”无法变成可执行 schema。DD-14/DD-15 建议随 P1 一并给出。

建议收敛顺序：GPT 在 v0.3 中回答 DD-01/02/04/05（纯契约），DD-03/06/07/08/09/10/12/13 由我在 P1 DDL PR 中给出具体 DDL 与测试（若 §3/§4 不反对），DD-11/14/15 在 P1 直接补齐。我不修改他人评审，也不关闭 §12 中任何 blocker。
