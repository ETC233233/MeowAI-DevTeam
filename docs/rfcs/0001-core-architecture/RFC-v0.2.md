# RFC 0001 v0.2 — 可信的跨模型 AI 工程组织

状态：整合草案，待专项作者确认与 Owner 批准；不是已实现规范。作者：GPT（会话声明，GitHub 账户归属不证明模型身份）。保留原 RFC.md 和评审原文。本文经批准后才替代 v0.1 的实施约束。

## 1. 范围与依据
以项目为中心、能力驱动、可信优先。Organization、Intelligence、Execution、Trust 为四个逻辑平面，不拆微服务。五个逻辑对象组为 Identity/Session、Project、Task、Workspace/Artifact、Evidence/AuditLog（不等于五张物理表）。长期项目成员与动态小组共存；模型名不决定权限。MVP 为一个真实低风险 Bug 的冻结验收、受控执行、独立验证、隔离评审、人工合并与审计闭环。能力标签人工维护；普通任务不启动委员会；复杂任务按预算和风险触发，默认最多两轮、超时/预算耗尽交 Owner，不以多数票覆盖阻断项。模型提出计划，确定性代码控制任务状态、权限、预算、租约、证据与门禁。

输入固定版本：[初稿及 DeepSeek 评审](https://github.com/ETC233233/MeowAI-DevTeam/pull/3) @8749fc1；[Claude 评审](https://github.com/ETC233233/MeowAI-DevTeam/pull/4) @c1fd2fd；[Neon 评审](https://github.com/ETC233233/MeowAI-DevTeam/pull/5) @c521dcf；[DeepSeek 提案](https://github.com/ETC233233/MeowAI-DevTeam/pull/6) @ca0ccd6；[Neon 提案](https://github.com/ETC233233/MeowAI-DevTeam/blob/258599fba04d4b3ed6e1ac20198a526bb896df61/docs/rfcs/0001-core-architecture/proposals/gemini-neon-runtime.md)；[Claude 提案](https://github.com/ETC233233/MeowAI-DevTeam/blob/design/0001-claude-verifier-evidence-security/docs/rfcs/0001-core-architecture/proposals/claude-verifier-evidence-security.md)（报告提交 4df2a62，读取分支时 blob 0ed4963e64746c2d0c31112153543bc9378f9520；实施前固定完整 SHA）。

非目标：TEE 实现、A2A、自动能力排名、自动合并、多租户、计费、通用 GUI 自动化。A2A 在出现跨组织能力发现/委派的真实需求时重新评估。原有可用客户端保留，不强制改为付费 API；无法满足隔离的客户端只参与咨询和评审。

## 2. 裁决与统一术语（供确认）
| ID | 决策 | 理由及保留意见 |
|---|---|---|
| D01 | meowteam 为唯一权威 Store，pilot 改为 API adapter | 采纳 DeepSeek；保留幂等与外部对账，不让 adapter 直接写库 |
| D02 | 三轴状态；review 是阶段，隔离是访问策略 | 采纳 DeepSeek；Claude 的无结论状态补回；不新增 blind_review 状态 |
| D03 | principal/session 与短期 run 凭据均进第一期 | DeepSeek 提议延迟签发，Neon/Claude 要求第一期；若延迟则无法验收冒名及过期写入 |
| D04 | runtime_kind（controlled/interactive）与 execution_tier（E0/E1/E2）分离 | 采纳 Neon 接入分类、Claude 能力分级；两者不可互相推导 |
| D05 | Verifier 为确定性服务，不是 Agent | 采纳 Claude；独立账号/容器与密钥隔离是可信门槛 |
| D06 | 受保护测试从可信来源运行；候选自身测试另跑 | 采纳 Claude 强于 Neon 仅标注；不得将替换测试后的树冒称原树，分别记录树摘要与结果 |
| D07 | attempt 按工作区隔离，lease_generation 按授权轮次递增，wake 按事件去重 | 综合 DeepSeek 与 Neon；三者生命周期不同 |
| D08 | ready_for_merge 与 merge_authorized、merged 分离 | Owner 批准不是合并事实；以远端核实为准 |
| D09 | 旧报告不迁移成 passed | 原提案 §7 的 review→passed 不安全；历史仅供展示 |
| D10 | Ed25519 优先，cryptography 依赖需 Owner 批准及版本锁定 | 未授权安装；不以 HMAC 静默降级 |
| D11 | 默认端口 8765，现存显式 8766 部署兼容 | 源码默认值与插件配置不同，不擅自改现有环境 |
| D12 | 唤醒投递至少一次，领取幂等；失败队列持久化 | 不宣称外部发送精确一次；有限重试后继续其他任务，保留对账与恢复入口 |

原提案是设计输入，不是同时生效的接口规范。冲突处以本文待批准契约为准。不得自行关闭 Blocker。

## 3. 数据模型
SQLite 开启 foreign_keys、事务化状态更新与事件追加；唯一 writer 为 Store 服务。时间 UTC 整数毫秒，生产时钟受控、测试可注入。ID 为不透明标识，不含授权语义。JSON 需版本化与严格校验；状态/授权/门禁字段不得只存在展示 JSON。

| 表 | 最小权威字段与约束 |
|---|---|
| projects | project_id PK, repo_ref, target_ref, mode(real/demo), policy_version |
| principals | principal_id PK, kind(human/agent/service), capabilities, max_tier, disabled_at, declared_model(展示) |
| sessions | session_id PK, principal_id FK, token_hash UNIQUE, kind(base/run/review/service/human), runtime_kind, verified_provenance, isolation_level, scope_task_id, scope_attempt_id, scope_generation, expires_at, revoked_at |
| tasks | task_id PK, project_id FK, assignee_id FK, operation, status, verification, review_state, active_attempt_id, current_candidate_id, spec_id, generation, request_key, request_hash, revision; UNIQUE(project_id,request_key) |
| specs | spec_id PK, task_id FK, version, canonical_json, spec_hash, registry_hash, author_id, frozen_by, frozen_at; UNIQUE(task_id,version); 冻结后不可变 |
| attempts | attempt_id PK, task_id FK, attempt_no, executor_id, session_id, generation, state, lease_expires_at, max_deadline, ended_at; UNIQUE(task_id,attempt_no); 每任务至多一个活跃 attempt |
| workspaces | workspace_id PK, attempt_id FK UNIQUE, base_sha, protected_ref, path UNIQUE, state |
| candidates | candidate_id PK, task_id FK, attempt_id FK, base_sha, commit_sha, tree_sha, spec_hash, created_at; append-only |
| effect_intents | effect_id PK, task_id FK, action, logical_key UNIQUE, payload_hash, state, upstream_ref, attempt_id; 不确定意图不随 attempt 删除 |
| verification_runs | verification_id PK, candidate_id FK, verifier_id, verification_generation, status, lease_expires_at, request_key UNIQUE |
| evidence | evidence_id PK, candidate_id FK, producer_id FK, kind, binding_json, payload_digest, signature, key_id, created_at; append-only |
| reviews/findings | review_id PK, candidate_id, reviewer_id, view_hash, recommendation; finding_id PK, review_id, severity, state, resolution_event_id |
| merge_intents | merge_id PK, candidate_id, target_ref, expected_target_sha, expected_head_sha, tested_tree_sha, gate_digest, owner_authorization_id, status, remote_receipt |
| events | seq PK, task_id, type, actor_id, canonical_payload, prev_hash, event_hash; append-only; 外部受控锚点 |
| wake_outbox | wake_id PK, principal_id, task_id, event_seq, delivery_state, retry_at, delivery_count; UNIQUE(principal_id,event_seq) |

schema_version、routing_profiles、quotas、alerts 可按需加入；运营数据不得控制授权。完整 DDL 由 DeepSeek 实现 PR 给出，包含 CHECK/FK/索引/迁移测试；不能将此字段表视为已执行 DDL。候选、规格、证据、授权的绑定关系不可由调用方覆盖。

## 4. 状态机与事务
status: draft, pending_owner, queued, allocating, running, waiting_leader, requeued, needs_reconcile, verifying, review, blocked, ready_for_merge, merge_authorized, merged, done, rejected, failed, cancelled。
verification: not_started, pending, passed, failed, inconclusive, partial, unverified, stale。
review_state: none, requested, passed, rejected, stale。
终态 merged/done/rejected/failed/cancelled。done 仅纯分析等非合并任务按其冻结策略完成；代码任务只有远端确认合并后为 merged。blocked 带 reason 和明确 resume_target；基础设施失败不等于产品失败。

| 当前 | 事件/条件 | 下一状态 |
|---|---|---|
| draft | 非执行者冻结 spec；策略检查 | pending_owner 或 queued |
| pending_owner | Owner 批准/拒绝 | queued/rejected |
| queued | 原子 claim；绑定主体和 session、分配 attempt/generation | allocating |
| allocating | workspace 校验完成并授予受限写权限 | running |
| allocating | 失败且可恢复/耗尽 | requeued/failed |
| running | heartbeat（未过期且 generation 匹配） | running |
| running | 请求决策，吊销 run token，停写 | waiting_leader |
| waiting_leader | 决策确认；工作区安全且原主体可恢复则同 attempt 新 generation，否则归档后新 attempt | queued |
| running | 平台冻结 candidate、吊销执行权限 | verifying |
| running | 分析报告提交，仅作自述 | review（按分析验收策略） |
| running/allocating | 断线、超时、主动中止且可重试 | requeued 或 needs_reconcile |
| requeued | 有限重试、无未知副作用 | queued |
| needs_reconcile | 远端确认已执行/未执行 | 由确定性对账决定后续阶段；不明则 blocked |
| verifying | 有效签名证据满足全部机器标准 | review |
| verifying | 产品验证失败且可修复 | requeued |
| verifying | 环境不全、flaky、标准无法区分 | blocked；verification=inconclusive/partial/unverified |
| verifying | verifier 崩溃 | verifying；独立验证租约重领 |
| review | 结构化评审满足门槛 | ready_for_merge 或 done（非代码） |
| review | 需修改 | requeued |
| ready_for_merge | Owner 批准当前 gate_digest 与 head/base | merge_authorized |
| merge_authorized | 远端核实实际合并及内容 | merged |
| ready_for_merge/merge_authorized | candidate/spec/base/证据失效 | verifying 或 requeued；撤销旧授权 |
| 非终态 | 合规取消/重试耗尽 | cancelled/failed；未知副作用仍保留对账 |

所有迁移校验 actor capability、资源 scope、expected revision、当前状态及证据；状态/事件/凭据撤销同一事务。未列迁移拒绝。终态不可原地复活；新任务关联旧任务。attempt_no 每新工作区加一；generation 每授予新执行权加一。决策暂停不必消耗新 attempt，但必须撤销旧 token，重领时验证工作区未被旧进程写入，无法证明则新 attempt。默认 lease 120 秒、heartbeat 30 秒、代码 max 1800 秒/分析 600 秒、max_attempts=3（总次数），均配置化。过期或撤销不可续租。Verifier 有独立租约，不能使用已经吊销的 Executor token。API fencing 不能阻止宿主文件写入，须进程终止/ACL/隔离环境与不可变检出配合。

## 5. 公共 API 契约（v2）
统一 /api/v2，旧 v1 只在兼容模式存在且不得绕开新门禁。所有写请求具备认证、resource scope、必要的 idempotency key；重复同键同 payload 返回既有结果，不同 payload 返回 409。actor/producer 从认证上下文推导，不接受自报字段。
| 方法与路径 | 请求/响应 |
|---|---|
| POST /agent/claim | capability_filter?；无任务 204；成功 task_id, attempt_id, attempt_no, lease_generation, run_token, lease_expires_at, max_deadline, workspace{path,base_sha}, spec_hash |
| POST /tasks/{id}/heartbeat | attempt_id, lease_generation → lease_expires_at；服务端定 TTL |
| POST /tasks/{id}/decision-request | attempt_id, lease_generation, question → waiting_leader |
| POST /tasks/{id}/candidate | attempt_id, lease_generation, candidate_commit → candidate_id, base_sha, tree_sha, spec_hash；平台读实际 HEAD 与 ref |
| POST /tasks/{id}/report | attempt_id, lease_generation, structured_report；只分析任务可直接进入评审 |
| POST /verifier/claim | service credential → verification_id, candidate binding, verifier lease, frozen spec |
| POST /verifier/runs/{id}/result | verifier generation, signed envelope, key_id → evidence_id；不得接受 Executor/Dispatcher 身份 |
| GET /reviews/{id}/view | reviewer credential → frozen spec, diff, verification summary, view_hash；不含执行者自述及其他评审 |
| POST /reviews/{id}/result | view_hash, recommendation, findings → review_id；主体从认证推导 |
| POST /tasks/{id}/merge-authorize | owner, candidate_id, gate_digest, expected_head_sha, expected_target_sha |
| POST /tasks/{id}/merge-reconcile | 控制面查询远端实际结果，不接受自报 merged |

MCP 映射 claim_task/heartbeat_run/request_decision/submit_candidate/submit_report/get_blind_review_bundle；不向 Agent 暴露签发 Owner token、证据写入或合并授权。凭据缺失/失效 401 SESSION_REVOKED；能力/范围不足 403 FORBIDDEN/SCOPE_MISMATCH；隐藏资源 404；旧有效凭据但 generation 不匹配 409 STALE_ATTEMPT；过期租约 409 LEASE_EXPIRED（若 token 已吊销先 401）；状态/证据/基线冲突 409；格式错误、脏工作区、无有效改动 422；环境分配失败 503。测试必须覆盖错误优先级。

## 6. 权限、隔离、真实客户端
provenance T1-Account（受控账户/调用记录，不证权重）、T1-TEE（预留，未来需验证 attestation）、T2（受控签发会话，不证模型）、T3（未验证外部来源）。与 runtime_kind 和 E0只读/E1隔离代码/E2受控外部副作用正交；不可按字符串排序决定权限。权限=服务端签发 capability ∩ session scope ∩ 项目风险策略 ∩ 可验证隔离能力。declared_model/model 展示字段永不进入 policy。T3 可提交咨询建议，不能形成权威验收或授权。控制面签发 base credential（领任务/读自身任务），每次领取发 run token（绑定 attempt/generation，随租约续期和撤销）。Reviewer 使用独立 scope，Verifier 使用服务凭据；human Owner 单独凭据，不能套用 run token 规则。不得把 Owner token 交给 Agent；不得集中明文共享所有角色 token。DPAPI 同用户仅防误用；同 Windows 用户分目录不构成安全边界。独立 verifier 签名父进程与执行候选代码的 sandbox 也须隔离，候选不可读签名密钥、控制面 DB 或 Owner 凭据。

受控 API/CLI 优先执行；Antigravity/DeepSeek Harness 等已有真实 MCP 通道保留，满足实际隔离方可 E1。网页或 GUI 仅咨询，不新增模拟点击执行通道。弱隔离 L0 可做演示但 gate_eligible=false；OS 账号与受限执行环境 L1、容器/VM L2 须用目标平台实测验证实际权限、网络、进程及资源边界。T2 不自动等于 L1。TEE 不为 MVP 前提。当前本机隔离条件、token 刷新能力尚未核实；Neon 署名 T2 缺少平台签发证明，暂按未证实声明处理，不撤改原文。

## 7. 工作区与唤醒
每 attempt 独立工作区与不可变 base SHA，受控引用保留候选。使用 Git worktree 仅为版本隔离；共享 common-dir 可被有权限进程修改，不是安全沙箱。执行者不得写权威镜像/保护 ref；需要时用独立 clone/bundle 导入受控对象。冻结前校验真实 HEAD、清洁状态、祖先关系、非空 tree diff；校验后在隔离 verifier 中按 immutable SHA 另行检出，禁 hooks/不可信 filter、外部子模块与路径逃逸；资源限额和超时。旧工作区归档，不复用；清理须保留证据所需对象并遵守保留期，路径/引用归属验证后删除，失败 quarantine。

wake_outbox 与状态事务一起落盘，只对进入 queued 的权威事件发通知；key=(principal_id,event_seq)，不依赖尚未生成的 attempt。唤醒仅传 task_id/event_seq，不传任务指令；客户端认证领取。失败有限退避后进入持久待恢复队列，不丢弃；重启从未确认记录恢复，不能用 max seq 跳过未投递。发送成功但 ACK 丢失可能重复通知，原子 claim 防重复执行。外部操作 E2 需事前授权、稳定逻辑幂等键与 payload hash；先持久化 sending_unknown，再调用远端。远端确认成功则 adopt，确认未生效才允许重试，无法判定则 needs_reconcile/blocked，禁止盲重发。Agent 不持有可绕过代理的高权限外部写凭据。

## 8. 独立验收与证据
spec 由非执行者创建/冻结，包含 base_sha、目标、版本、criteria[id,type,checks]、保护路径、registry_hash、预期测试结果及计数；type=machine/semantic/integration/human，缺省 human。机器命令只引用受控 registry command_id，禁止从任务文本取 shell 命令。Bug 复现必须基线预期失败且候选通过，失败必须为预期断言而非环境错误；回归测试有计数、skip 上限，空测试不得通过。受保护测试、CI、测试加载配置不可由 Executor 修改后充当权威验收；可信测试应由冻结 spec 作者维护，在独立检出中叠加，记录候选原 tree 和实际测试 tree；合法测试改动另审并由 Owner 确认，候选自身回归亦须通过。环境缺失/不确定/部分完成不得绿灯。

Verifier 签名 envelope 绑定 task_id, attempt_id, candidate_id, base_sha, candidate_commit, tree_sha, spec_hash, registry_hash, actual_test_tree_sha, environment_digest, verifier_id/key_id, verification_id, 每项 command_id/argv_digest/exit_code/test_counts/log_digest/start/end/result, isolation_level, gate_eligible。规范化 JSON UTF-8 确定性序列化（明确版本与测试向量），签名密钥只在受控父进程；密钥注册、轮换、吊销由控制面管理。原始日志在受控存储中按摘要引用并限制大小、脱敏。事件与证据追加式、哈希链外部锚定；失效通过新增事件而非覆盖原记录。签名不证明测试语义正确，更不证明不存在缺陷。

## 9. 隔离评审和合并门禁
Reviewer 与 Executor、spec 作者主体不同，提供白名单视图（冻结标准、diff、独立证据、必要只读上下文），去掉提交消息、自评、其他评审。记录 view_hash；不能保证模型统计独立，也不能完全排除代码中的提示注入。仓库文字仅为数据，评审权限不能执行命令/外部写入。大 diff 截断时不得假称完整评审。

Finding 用 review_id+finding_id 唯一，原文保留；medium 必须回应，high 必须解决或 Owner 记录风险接受，blocker 仅提出者确认或 Owner 记录裁决；不可用风险接受跳过硬性安全门禁。整合者不得自行关闭他人 finding。意见自由文本不作为自动执行指令。结构化结论仍可能受注入影响，因此独立证据和硬门禁不可省略。

gate_check(snapshot) 是纯函数：冻结 spec/hash、当前 candidate/base/attempt 一致；受信 Verifier 签名有效且未吊销；全部必需机器标准 passed 且 gate_eligible；其他验收具备绑定当前候选的人工确认；保护路径确认齐全；有效隔离评审绑定 view_hash、无未处理 medium/high/blocker；目标 head 与验证基线一致；当前授权及策略版本一致。缺项一律拒绝，记录 reason codes。禁止仅凭 exit_code、报告 passed、producer≠assignee 或存在一条 evidence 放行。新提交/新 spec/基线漂移/密钥撤销/策略变化使对应证据及授权失效。串行每项目准备合并，目标漂移则试合并并生成新不可变候选，重跑验证和必要评审；冲突退回修改。Owner 批准绑定实际待合并 head/base/tree/gate_digest，批准不代表已合并；最终核实远端合并结果。若 GitHub 人工合并无法原子校验 target/head 或分支保护未启用，仅标明人工流程，不能宣称平台强制安全合并；自动合并延后。

## 10. 迁移与实施顺序
先备份两库、检查真实路径、停止旧 writer；用独立新库 dry-run/导入，避免 CREATE TABLE 与原表同名冲突。记录来源 ID、行数、摘要、映射与冲突，demo/live 不能混合；重复导入校验 payload，不静默 INSERT OR IGNORE。历史 review/accepted/merge_authorized 不映射 passed/merged：标 unverified/blocked，重新验证；未知上游副作用进入 needs_reconcile；历史 merged 仅有可核实远端回执才认定。无双写。影子验证阶段禁止将新任务作为已可信交付；切换后旧库只读归档。回滚必须考虑新写入，禁止仅切换 VIEW 导致丢数据；演练备份恢复及新事件导出/重放。

P0 契约冻结：整合作者处理接口分歧，三方确认；修复 RFC 校验器（完整 schema、同 SHA、blocker 双向一致、重复 reviewer、PR 路径约束，受信基线脚本验证），保留原评审。
P1 基座：DeepSeek 主责 Store/迁移/状态/事务/幂等/权限数据；Claude 主责 policy 与凭据边界；Neon 主责 workspace/lease/wake 适配。先统一共享 contract fixtures，禁止并行编辑同一模块。
P2 验证：Claude 主责 verifier/spec/evidence/gate/对抗测试；DeepSeek 接入权威 store；Neon 交接不可变候选与真实客户端。
P3 闭环：先用 MeowAI-DevTeam 的 Python 测试夹具验证，再选真实低风险可复现 Bug（建议自身仓库；MeowLauncher .NET 环境另核实），Owner 最终批准。不得把夹具通过冒称真实项目成功。随后才讨论 UI/智能编排。
执行前必须验证目标机隔离、Git 凭据范围、现有测试基线、模型客户端实际可用工具和 token 传递；失败则记录 blocker，不盲目替换真实模型。

## 11. 发布门槛（测试尚未实现或运行）
1. 身份冒充：改变 declared_model 不改变授权；Agent 无法读取 Owner/Verifier 密钥或 DB；同账号弱隔离拒绝门禁。
2. 虚假证据：执行者 passed、伪造签名、错误 commit/spec/attempt、旧 verifier generation、旧证据均拒绝。
3. 恢复：并发 claim 唯一、续租上限、暂停恢复、旧 token 拒绝、旧工作区不能影响新候选；外部未知结果不盲重试；唤醒重复/重启/失败队列均覆盖。
4. 对抗：冻结测试不可污染、零测试/全 skip/无区分度/恶意仓库/资源超限/flaky/签名密钥隔离/数据库链篡改/评审注入/基线与 head 漂移。
5. 正确性：真实 Bug 基线确实失败、候选通过、冻结回归测试通过、隔离评审无未处理阻断项、Owner 授权与远端结果可对账。
另需状态迁移矩阵、迁移对账与恢复演练、API 契约与历史权限回归。参考三份原提案的测试清单（DeepSeek 12、Neon 7、Claude 19+E2E），合并重复后建立 traceability；跳过关键环境测试=未验证，不可宣称发布通过。

## 12. 第一轮阻断项追踪（全部 OPEN）
| 来源 | 关闭条件 | 主责 |
|---|---|---|
| DeepSeek B1 | 独立签名证据绑定候选与冻结标准，虚假证据拒绝测试 | Claude + DeepSeek |
| DeepSeek B2 | principal/session policy 不读取模型名；凭据隔离实测 | Claude + DeepSeek |
| Claude B1 | candidate 和验证证据贯通、签名/失效测试 | Claude |
| Claude B2 | 门禁拒绝自报、失效证据；批准与实际合并分离 | Claude + DeepSeek |
| Neon B1 | 统一 DDL/API/state，迁移 dry-run/对账与契约测试 | DeepSeek |
| Neon B2 | 独立检出、冻结验收、隔离评审及篡改测试 | Claude + Neon |
| Neon B3 | lease/fencing/workspace/wake/对账故障测试 | Neon + DeepSeek |

设计确认与实现关闭分开；确认规范不等于关闭代码问题。Owner 保留最终裁决，原始反对意见以固定版本链接保存。本文仅依据 GitHub 源码及三方文档整合，未运行服务、测试、DDL 或本机安全验证。
