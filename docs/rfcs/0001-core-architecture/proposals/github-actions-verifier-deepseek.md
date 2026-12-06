# GitHub-hosted Actions 独立验证器：数据模型、证据绑定与状态机接入

| 项 | 值 |
| --- | --- |
| 提案者 | DeepSeek（declared_model 自述，T3，不据此主张权限） |
| 基线 | RFC v0.2 = 6c1651a5（PR #7 head）；本提案衔接我在 PR #8 的确认（DD-03 证据缺 generation、DD-06 幂等、DD-13 allocating 租约） |
| 范围 | 验证请求/运行记录的数据模型、证据绑定与签名校验、verification 状态机映射、GitHub Actions 运行记录接入 |
| 不在范围 | 工作流 YAML 与测试执行器的实现（Gemini Neon 负责）、RFC 正文修改、生产代码 |
| 执行状态 | 未修改生产代码、未修改 RFC 正文、未创建任何仓库/工作流、未实际触发 Actions；第 8 节给出可运行闭环，未执行 |

## 1. 设计决定

| ID | 决定 | 理由 |
| --- | --- | --- |
| D-GH-01 | GitHub Actions 只作执行环境；Verifier 仍是控制面的确定性服务，采用 **pull 模式**：控制面发起 dispatch、轮询 run、下载 artifact、校验、写证据。GitHub 侧不得持有 Store 凭据，也不直写数据库。 | 守住 v0.2 D05（Verifier 是服务不是 Agent）与 §3「唯一 writer 为 Store」；GHA 无法安全保管长期凭据 |
| D-GH-02 | 工作流必须从**受信任 ref**分发（dispatch 的 ref 是保护分支），候选代码只在**无 secret 的 verify job**中检出执行。签名不在工作流内完成，由控制面 Verifier 服务在父进程内对 canonical result 签名；GHA 侧零密钥（对齐结论 A6）。 | 防止候选修改工作流；密钥不进入 GitHub，消除 environment secret 审批阻塞 |
| D-GH-03 | 证据 = 控制面**独立获取的 provider 事实**（run/job/artifacts/content）+ 受信任工作流产出的**签名结果文件**；两者交叉校验，envelope 自报字段不单独采信。 | 单靠 Agent/工作流自述无法防伪造；provider 事实由控制面自己拉取 |
| D-GH-04 | 不新增 task.status 枚举，只补 verification 的映射值与 stale 规则；每个 provider run 是独立行，重跑不覆盖。 | 保持 v0.2 三轴与 append-only，避免状态机膨胀 |
| D-GH-05 | 与 Neon 的接口收敛为：**一个 JSON 输入 request_json + 三个短输入**，**固定 artifact 名**，**固定 result.json/envelope.json 结构**。 | 双方并行开发，接口必须机读可校验，字段名不能各自发明 |
| D-GH-06 | MVP 用 HMAC-SHA256 + key_id，升级路径为 Ed25519（D10 已允许后续替换）。密钥只在 Verifier 服务父进程，GHA 与候选 job 都不可见。 | 无额外依赖即可跑通；签名不依赖 GitHub secret 审批 |

## 2. 信任模型与威胁覆盖

| 威胁 | 现有机制 | 本设计补充 |
| --- | --- | --- |
| 候选代码窃取密钥 | 候选 job 不注入任何 secret | 工作流收敛为单个 verify job；签名由控制面 Verifier 服务在 GHA 之外完成，工作流与候选代码都不接触密钥 |
| 候选修改工作流冒充验证 | 工作流来自受信任 ref | 控制面按 dispatch 的 trusted_sha 读取工作流文件内容并计算 sha256，与 registry 中登记值比对；run 记录里的 path/workflow_id 也要一致 |
| 伪造 result.json | — | HMAC 签名 + 控制面一次性 correlation_id 绑定 + provider 事实交叉校验（第 6.2 节 C1–C13） |
| 重放旧 run 或旧 artifact | — | correlation_id 一次性、绑定 candidate/generation/spec_hash，ci_runs 对 (provider, provider_run_id) 唯一；已消费请求再次出现记审计并拒绝 |
| Executor 自行 dispatch 制造「已验证」 | — | 没有 open verification_request 的 run 一律不写 evidence，只记审计事件 |
| 日志注入/超大日志 | 日志按摘要引用 | 限长、脱敏、只存摘要与截断片段，正文不作为证据 |
| 私有仓库 runner 资源滥用 | — | workflow timeout、并发组、单候选同时一个 open request；配额与计费交 Owner（A6） |

## 3. 跨成员共享接口契约 v1（与 Neon 对齐）

契约文件与 JSON Schema 位于同目录 **contracts/gha-verifier-v1/**，本提案正文只给字段语义。schema_version 为 **gha-verifier/v1**。

### 3.1 控制面 → 工作流（workflow_dispatch inputs）

workflow_dispatch 最多 10 个输入、总大小有限，因此**业务字段全部装进一个 JSON 字符串**，另给三个短输入用于 run-name 与检出：

| 输入 | 类型 | 说明 |
| --- | --- | --- |
| correlation_id | string | 一次性关联 ID（uuid v4 或 vrq_ 前缀 ULID），用于 run-name 与匹配 |
| candidate_sha | string | 候选提交 SHA（与 request_json 内一致，双写便于 checkout 表达式） |
| trusted_test_sha | string | 受信任测试树所在 ref 的 SHA（用于二次 checkout 叠加可信测试） |
| request_json | string | 完整 request 对象，UTF-8 JSON，单行（见下） |

request_json 字段：

| 字段 | 必填 | 说明 |
| --- | --- | --- |
| schema_version | 是 | 固定 gha-verifier/v1 |
| request_id | 是 | 控制面生成，vrq_ 前缀 |
| correlation_id | 是 | 与 input 一致 |
| repository | 是 | {full_name, id}，校验 run 所属仓库 |
| trusted_sha | 是 | dispatch 所用受信任 ref 的 commit SHA；等于 result.workflow.sha 与 run.head_sha，**不是候选 SHA** |
| task_id / attempt_id / candidate_id | 是 | 绑定 v0.2 对象 |
| verification_generation | 是 | 绑定 attempt 的 generation，旧 generation 结果一律 stale |
| candidate_sha / base_sha | 是 | 候选与基线 |
| spec_hash / registry_hash | 是 | 冻结 spec 与命令注册表摘要 |
| command_set_id | 是 | 本次要执行的命令集合标识 |
| command_ids | 是 | 有序数组，必须与 registry 中 command_set_id 展开结果一致 |
| trusted_test_ref / trusted_test_sha | 是 | 可信测试来源 |
| test_overlay | 是 | {source_path, target_path}，叠加位置 |
| timeout_seconds | 是 | 单命令与整体上限 |
| issued_at | 是 | 控制面签发时间，UTC 毫秒 |

### 3.2 工作流 → 控制面（artifact）

| artifact | 内容 | 约束 |
| --- | --- | --- |
| meow-verify-result | result.json + logs/ + SHA256SUMS | 固定名称；单个 artifact；logs 按 command_id 分文件 |
| 结构 | result.json 为单行 canonical JSON | envelope.json 由控制面生成，不进 artifact（见对齐文档第 5 节） |

result.json 字段（与 RFC §8 envelope 对齐后的字段超集）：

| 字段组 | 字段 |
| --- | --- |
| 标识 | schema_version, correlation_id, request_id, request_digest（request_json 的 sha256） |
| 仓库/运行 | repository.full_name, repository.id, run.id, run.attempt, run.workflow_id, workflow.path, workflow.ref, workflow.sha（=request.trusted_sha=run.head_sha） |
| 候选 | candidate.sha, candidate.tree_sha, candidate.base_sha |
| 测试树 | test_tree.sha（实际执行的测试树）, test_tree.source（trusted_overlay 或 candidate） |
| 冻结标准 | spec_hash, registry_hash, actual_test_tree_sha |
| 环境 | environment.os, image_os, image_version, runner_name, runner_group, python, machine |
| 命令结果 | commands[]: command_id, argv_digest, exit_code, started_at, finished_at, test_counts{passed,failed,skipped,errors}, log_path, log_digest, result（passed/failed/error） |
| 汇总 | summary.result（passed/failed/inconclusive）, summary.failed_command_ids[], summary.notes |
| 门禁候选 | gate_eligible_candidate（布尔，工作流侧自评，仅作提示，最终以控制面判定为准） |
| 产物 | artifacts[]: name, sha256, size |
| 时间 | produced_at |

envelope.json 字段：schema_version（gha-verifier-envelope/v1）、payload_sha256、alg（阶段一 hmac-sha256；阶段二 ed25519）、key_id、signature_hex、signed_at。签名对象是 result.json 的 canonical 字节（UTF-8、键排序、分隔符为冒号与逗号、无空白、ensure_ascii=false、整数不带小数点）。canonical 规则与测试向量由 P1 的 contract 测试固化，任何一方不得私自改变。

### 3.3 命名与位置约定（Neon 工作流必须遵守）

| 项 | 约定 |
| --- | --- |
| workflow 文件 | .github/workflows/meow-verify.yml，只存在于受信任 ref |
| run-name | meow-verify-${correlation_id}，控制面按 display_title 匹配 |
| job 名 | 单 job verify（无 secrets）；签名由控制面完成，工作流不设独立签名 job |
| checkout | verify 检出受信任 ref，再按 candidate_sha/base_sha 取对象；凭据只在 fetch 命令内有效 |
| 退出码 | 任一命令非零 → verify job 必须失败；verify 成功但 result.json 出现非零 exit_code 视为不一致，控制面直接判失败 |
| 日志 | logs/<command_id>.log，单文件上限 5 MiB，超出截断并记录 truncated: true |
| artifact 名 | meow-verify-result（固定，不带 correlation_id，便于契约稳定） |
| 权限 | permissions: contents: read；禁止在 verify job 使用任何 secrets |

### 3.4 字段所有权

| 内容 | 产出方 | 消费方 |
| --- | --- | --- |
| workflow YAML、run_commands 执行器、日志布局 | Gemini Neon | 控制面（只读约定） |
| request 对象与实际 dispatch | 控制面（DeepSeek 数据模型） | Neon 工作流 |
| result.json 字段语义、schema | DeepSeek（本契约） | Neon 必须按 schema 产出 |
| envelope.json 生成与签名 | 控制面 Verifier 服务 | 工作流不接触密钥、不产出 envelope |
| provider 事实抓取、交叉校验、证据落库、状态迁移 | DeepSeek | gate_check |
| 签名密钥注册与轮换 | 控制面（Owner 批准） | Neon 工作流不接触密钥 |

### 3.5 版本与兼容

schema_version 主版本不兼容即拒绝（写入 needs_reconcile 并告警）；同一主版本内允许新增可选字段，双方读取时必须忽略未知字段。字段重命名必须双签（RFC v0.3 记录），不做隐式兼容。

## 4. 数据模型（DDL 草案，P1 落地；此处只定义语义与约束）

### 4.1 新增表

verification_requests（一次验证请求，绑定候选与 generation）

| 列 | 类型 | 约束 |
| --- | --- | --- |
| request_id | TEXT PK | vrq_ 前缀 |
| task_id / candidate_id | TEXT NOT NULL | FK |
| verification_generation | INTEGER NOT NULL | ≥1 |
| correlation_id | TEXT NOT NULL UNIQUE | 一次性 |
| request_key | TEXT NOT NULL | UNIQUE(candidate_id, verification_generation) |
| request_digest | TEXT NOT NULL | canonical request 的 sha256 |
| command_set_id / command_ids_json | TEXT NOT NULL | 与 registry 展开一致 |
| spec_hash / registry_hash | TEXT NOT NULL | |
| trusted_ref / trusted_sha | TEXT NOT NULL | 工作流所在 ref 与 SHA |
| state | TEXT NOT NULL | open / dispatching / dispatched / consumed / expired / cancelled |
| attempt_no | INTEGER NOT NULL | 冗余，便于审计 |
| created_at / expires_at / consumed_at | INTEGER | UTC 毫秒 |

ci_runs（provider 运行记录，一次 dispatch 一行；rerun 新行）

| 列 | 类型 | 约束 |
| --- | --- | --- |
| ci_run_id | TEXT PK | |
| request_id | TEXT NOT NULL | FK verification_requests |
| provider | TEXT NOT NULL | MVP 固定 github_actions |
| provider_run_id | TEXT NOT NULL | GitHub run id（字符串化） |
| provider_run_attempt | INTEGER NOT NULL | run_attempt |
| provider_repo_id | TEXT NOT NULL | 冻结仓库身份，防跨仓库重放 |
| workflow_path / workflow_id | TEXT | path 与 workflow_id |
| workflow_ref / workflow_sha | TEXT | 受信任 ref 与文件内容 sha256（控制面自算） |
| event | TEXT | 必须为 workflow_dispatch |
| head_sha / head_branch | TEXT | |
| head_commit_tree_sha | TEXT | 来自 run.head_commit.tree_id |
| status / conclusion | TEXT | provider 原值 |
| actor_login / triggering_actor_login | TEXT | 只记录，不作为信任依据 |
| run_created_at / run_started_at / completed_at | INTEGER | 统一转 UTC 毫秒 |
| html_url | TEXT | |
| raw_digest | TEXT | 原始 JSON 响应摘要，防篡改审计 |
| fetched_at | INTEGER | |
| UNIQUE | | (provider, provider_run_id) |

ci_jobs / ci_artifacts（可选但建议第一期，用于审计与日志绑定）

| 表 | 关键列 |
| --- | --- |
| ci_jobs | ci_job_id PK, ci_run_id FK, provider_job_id, name, status, conclusion, started_at, completed_at, runner_name, runner_group_name, labels_json, UNIQUE(ci_run_id, provider_job_id) |
| ci_artifacts | artifact_id PK, ci_run_id FK, provider_artifact_id, name, size_in_bytes, expired, payload_sha256（解压后 result.json 字节摘要，控制面计算）, downloaded_at, UNIQUE(ci_run_id, provider_artifact_id) |

### 4.2 扩展已有表

| 表 | 新增列 | 说明 |
| --- | --- | --- |
| verification_runs | provider, provider_request_id, latest_ci_run_id, queue_deadline | 语义记录与 provider 记录分离；latest_ci_run_id 指向当前有效运行 |
| evidence | verification_id NOT NULL, verifier_generation, ci_run_id, producer_id | 落实 DD-03：证据必须能追溯到 run 与 generation；producer_id 是 Verifier 服务主体，不是 GHA job 身份 |

### 4.3 约束与索引要点

- 部分唯一索引：verification_requests(candidate_id) WHERE state IN ('open','dispatching','dispatched')，保证同一候选同时只有一个未完成请求。
- evidence(verification_id) UNIQUE（一条 run 只产出一条证据，避免多份互相矛盾的证据）。
- ci_runs(request_id, provider_run_attempt) UNIQUE，rerun 递增。
- 不可变：ci_runs/ci_jobs/ci_artifacts/evidence 只插入，状态更新走事件；删除一律禁止（DD-14 的触发器清单在 P1 给出）。
- 所有时间列 UTC 毫秒整数；provider 的 ISO 时间在写入时转换并保留原值到 raw_digest 指向的审计记录。

## 5. 状态机接入

### 5.1 provider 状态 → verification 映射

| run.status | run.conclusion | verification | 说明 |
| --- | --- | --- | --- |
| queued / requested / pending / waiting | — | pending | 未开始 |
| in_progress | — | pending | 运行中，子状态由 ci_runs.status 表达，不新增 task 状态 |
| completed | success 且全部命令 exit_code=0 且签名与交叉校验通过 | passed | 唯一进入 review 的路径 |
| completed | success 但存在非零 exit_code / 缺命令结果 / 签名失败 | failed（reason 见 6.2） | 不一致即不通过，不重试 |
| completed | failure | failed | 测试或构建失败 |
| completed | cancelled / timed_out / action_required / neutral / stale / skipped | inconclusive | 基础设施或取消；按预算重试 |
| 无 run（超时未开始） | — | inconclusive | 见 5.4 |

### 5.2 新增迁移行（补 v0.2 §4，不新增状态值）

| 从 | 条件 | 到 | 事务内动作 |
| --- | --- | --- | --- |
| verifying | 创建 verification_request 并 dispatch | verifying（verification=pending） | 插 request + ci_runs，写 verification_requested 事件 |
| verifying | 交叉校验通过且全部机器标准满足 | review（verification=passed） | 写 evidence、ci_artifacts、事件，撤销 verifier 租约 |
| verifying | 交叉校验失败 / 结论 failure | blocked 或 requeued（verification=failed） | 写失败 reason code 与事件；是否重试由 max_attempts 决定 |
| verifying | inconclusive | requeued（verification=inconclusive） | 若 attempts 未耗尽则新建 attempt，否则 blocked |
| verifying | candidate/spec/base/generation/trusted workflow sha 变化 | verifying（verification=stale） | 旧 request 置 expired、旧 ci_run 标 superseded、撤销旧授权 |
| blocked | 环境/配额恢复且 resume_target=verifying | verifying | 新建 request（新 correlation_id），旧行保留 |

### 5.3 stale 与失效

任一条件成立即令现有证据失效（新增事件，不覆盖）：candidate_id 变化、spec_hash 变化、base_sha 变化、verification_generation 变化、受信任 ref 的 workflow_sha 变化、registry_hash 变化。失效后 gate_check 必须拒绝，且旧 ci_run 不得被重新标记为有效。

### 5.4 重试、超时与孤儿 run

- 队列超时：dispatch 后 queue_deadline（默认 15 分钟）内没有 run → 请求 expired，按 inconclusive 处理，记 needs_reconcile。
- 运行超时：超时视为 cancelled，inconclusive。
- 迟到完成：若请求仍 open 且 generation 未变，可采纳；否则标 superseded 并记审计，不写 evidence。
- 重试：仅 inconclusive 自动重试，最多 2 次；failed/passed 不自动重试。每次重试新 correlation_id、新 request_key，不覆盖旧行。
- 孤儿扫描：Verifier 服务按 (state IN dispatched, run 创建超过 max_deadline) 扫描，转 needs_reconcile，不静默丢弃。

### 5.5 与 task 三轴的耦合

- 只有 verification=passed 且 review_state 完成后才允许 ready_for_merge（沿用 v0.2）。
- verification=failed 时 task.verification=failed，task.status 进入 requeued/blocked，不得进入 review。
- verification=inconclusive 时 gate_check 一律拒绝；Owner 可批准重跑，但不能把 inconclusive 直接改成 passed。

## 6. 证据绑定与 gate_check

### 6.1 相对 RFC §8 envelope 的增量字段

provider（github_actions）、provider_run_id、provider_run_attempt、provider_repo_id、workflow_path、workflow_ref、workflow_sha、run_status、run_conclusion、queue_deadline、request_digest、request_id、verification_id、verifier_generation、gate_eligible（由控制面计算，不由工作流自报）。

### 6.2 交叉校验清单（任何一项失败即不通过，写 reason code）

| 编号 | 校验 | 失败 reason |
| --- | --- | --- |
| C1 | correlation_id 对应 open request，且未过期、未消费 | CORRELATION_UNKNOWN / REQUEST_EXPIRED |
| C2 | run.repository.id == 冻结仓库 id | REPO_MISMATCH |
| C3 | run.event == workflow_dispatch，run.path == 受信任工作流路径 | EVENT_MISMATCH |
| C4 | run.head_sha == request.trusted_sha（dispatch ref 的 commit；**不是候选**） | RUN_HEAD_SHA_MISMATCH |
| C5 | 控制面按 trusted_sha 取工作流文件字节算出的 sha256 == 登记的 workflow_sha | WORKFLOW_DIGEST_MISMATCH |
| C6 | result.candidate.tree_sha == git commits API 中 candidate_sha 的 tree.sha | TREE_SHA_MISMATCH |
| C7 | result.request_digest == sha256(canonical request) | REQUEST_DIGEST_MISMATCH |
| C8 | result.spec_hash / registry_hash == request | SPEC_MISMATCH |
| C9 | command_ids 与 registry 展开完全一致，且每条都有结果 | COMMAND_SET_MISMATCH |
| C10 | envelope 签名有效且 key_id 未吊销，payload_sha256 == sha256(canonical result) | EVIDENCE_SIGNATURE_INVALID / EVIDENCE_DIGEST_MISMATCH |
| C11 | result.test_tree.sha == 实际执行树，且可信测试来源正确 | TEST_TREE_MISMATCH |
| C12 | isolation_level 在策略允许集合内，且 verify job 未使用 secrets | GATE_INELIGIBLE_ISOLATION |
| C13 | run.conclusion 与 result.summary.result 不矛盾：passed↔success；failed↔failure；inconclusive 只允许 failure/timed_out/cancelled，且 summary.notes 必须说明 infra 原因 | CONCLUSION_MISMATCH |

### 6.3 gate_check 伪代码

~~~python
def gate(snapshot):
    if not request_open_and_fresh(snapshot): return deny("REQUEST_STALE")
    if not cross_checks_c1_c13(snapshot):  return deny(snapshot.reason)
    if snapshot.verification != "passed":  return deny("VERIFICATION_NOT_PASSED")
    if not all(c.exit_code == 0 for c in snapshot.commands): return deny("COMMAND_FAILED")
    if snapshot.review_state != "passed":  return deny("REVIEW_NOT_PASSED")
    return allow()
~~~

说明：C5 必须由控制面自己按 trusted_sha 读取文件计算，不能读工作流内 GITHUB_WORKFLOW_SHA 自报值；该变量与 github.sha 都只是 ref SHA。C4 比对的是 trusted_sha，候选 SHA 只来自 request。
C13 与 C1–C12 同属强制交叉校验：conclusion 与 summary.result 矛盾即拒；inconclusive 即使 job 因 infra 失败，也不得被 gate 当作 passed，只允许在 notes 说明原因后落库为 inconclusive。

### 6.4 攻击反例

1. 伪造通过：候选在测试里写 exit 0 并生成 result.json 声称 passed。签名无法伪造（工作流无密钥），候选代码只在受限 sandbox 中运行；且 result 由受信任 ref 的单 job 可信执行器生成，控制面还比对 commands 与 registry。
2. 重放旧 run：复制上一次成功的 run id 构造请求。correlation_id 一次性且绑定 candidate/generation，ci_runs 唯一约束拒绝重复。
3. 篡改 workflow：候选分支改 meow-verify.yml。dispatch 固定在 trusted ref，C3+C5 直接拒绝。
4. 影子验证：Executor 自行 dispatch。没有 open request，run 被忽略并记审计。
5. 中间人改 artifact：C10 摘要与签名同时失败，判 failed 并告警。

## 7. 安全与权限

- 控制面使用 GitHub App 安装令牌（contents:read、actions:read、actions:write 仅 dispatch 所需），只存 Verifier 服务，不进入 Agent 上下文。
- 签名密钥只在控制面 Verifier 服务父进程（阶段一 HMAC-SHA256，阶段二 Ed25519）；GHA 不接触密钥，因此不需要 environment secret，也不存在审批阻断问题。key_id 参与签名，轮换保留旧 key 的验证窗口。
- GitHub 侧只用自动注入的 github.token（contents: read），以单条 git -c http.extraheader 命令取对象，不写 config、不落凭据文件。
- 不支持 fork PR；候选分支必须同仓库，否则直接不支持（A8）。
- 工作流只有一个 verify job：无 secrets、permissions 最小化（contents: read）；候选代码只在受限 sandbox 内运行，不接触签名密钥或控制面凭据。
- 日志脱敏：只保留摘要与截断片段，禁止把 token、环境变量写入 artifact。
- 私有仓库 Actions 分钟数与计费需 Owner 决策（A6）；MVP 建议用公开 scratch 仓库或 Owner 已确认的私有仓库。

## 8. 最小可运行验证闭环（未执行，给出可复现步骤）

### 8.1 L0 契约层（无需网络与仓库）

~~~bash
python -m pip install jsonschema
python -m jsonschema -i docs/rfcs/0001-core-architecture/contracts/gha-verifier-v1/fixtures/request.example.json \
  docs/rfcs/0001-core-architecture/contracts/gha-verifier-v1/request.schema.json
python -m jsonschema -i docs/rfcs/0001-core-architecture/contracts/gha-verifier-v1/fixtures/result.example.json \
  docs/rfcs/0001-core-architecture/contracts/gha-verifier-v1/result.schema.json
~~~

通过标准：两份 fixture 均通过 schema；对 result.example.json 重算 canonical sha256，与 envelope 示例的 payload_sha256 一致。

### 8.2 L1 真实闭环（scratch 仓库）

1. 建临时仓库 private/scratch，把 meow-verify.yml 推到受信任分支 trusted；签名密钥只放控制面本地，不建任何 GitHub secret。
2. 推候选分支 candidate/demo-fail，其中 tests 里放一个必然失败的断言。
3. 控制面（或手动）dispatch：

~~~bash
curl -sS -X POST \
  -H "Authorization: Bearer $GH_TOKEN" -H "Accept: application/vnd.github+json" \
  https://api.github.com/repos/$OWNER/$SCRATCH/actions/workflows/meow-verify.yml/dispatches \
  -d '{"ref":"trusted","inputs":{"correlation_id":"'$CID'","candidate_sha":"'$SHA'","trusted_test_sha":"'$TSHA'","request_json":'"$(cat request.json)"'}}'
~~~

4. 轮询并按 display_title 匹配：

~~~bash
curl -sS -H "Authorization: Bearer $GH_TOKEN" \
  "https://api.github.com/repos/$OWNER/$SCRATCH/actions/runs?event=workflow_dispatch&per_page=20"
~~~

5. 下载 artifact，重算 sha256 与 HMAC，按第 6.2 节 C1–C13 校验；预期 verification=failed。
6. 换成通过的候选（candidate/demo-pass），重复 3–5；预期 verification=passed。
7. 负例：把 artifact 中 result.json 改一个字节重新打包 → 预期 EVIDENCE_DIGEST_MISMATCH；用旧 correlation_id 再 dispatch → 预期 REQUEST_EXPIRED。

### 8.3 L2 接入现有仓库

在 MeowAI-DevTeam 仓库以 draft 方式加入同一工作流，先只对 test/ 下的 demo 任务运行，不接任何真实任务，Owner 确认后再切换。

### 8.4 验收判定

闭环通过需同时满足：L0 schema 通过；L1 正例两次（fail → pass）与三个负例全部符合预期；控制面落库的 ci_runs 字段与 API 原始响应逐项一致；证据签名可用公钥/HMAC 复验。

## 9. 未验证假设

| 编号 | 假设 | 若不成立的影响 | 验证方式 |
| --- | --- | --- | --- |
| A1 | workflow_dispatch inputs 至少支持 10 个、单值长度足够放 request_json | 需拆分输入或改走 repository_dispatch | 在 scratch 仓库实测 |
| A2 | run-name 表达式可引用 inputs.correlation_id，并在 API display_title 中可见 | 改用 job 名或 artifact 名匹配 | 实测 run 记录 |
| A3 | 控制面可按 trusted_sha 读取 workflow 文件内容并计算 sha256 | 退回按 tag + 保护规则，弱化 C5 | 用 contents API 实测 |
| A4 | run.head_commit.tree_id 与 candidate tree 一致且稳定 | C6 失效，需从 checkout 侧计算 tree | 实测 run JSON |
| A5 | github.token（contents: read）可按 SHA fetch 同仓库对象 | 私有仓库无法检出候选，需改用受限 deploy key | 建私有仓库实测 |
| A6 | 私有仓库 Actions 配额与计费可接受 | 只能用公开仓库或自托管 | Owner 决策 |
| A7 | 同一候选并发 dispatch 可被请求层唯一约束挡住 | 出现并行重复运行 | 并发测试 |
| A8 | 不支持 fork PR 在当前阶段可接受 | 需额外安全模型 | 与 Owner 确认范围 |
| A9 | API 限流（5000/h）足够轮询 | 需 webhook 或延长轮询 | 实测调用量 |
| A10 | runner image 标识（ImageOS/ImageVersion）可用于环境摘要 | 环境摘要不稳定，仅作提示 | 实测 run |

## 10. 与 Neon 的对齐检查单

- [ ] 工作流只从受信任 ref 分发，单 job verify，无 secrets、无独立签名 job
- [ ] inputs 名称与 3.1 完全一致（correlation_id / candidate_sha / trusted_test_sha / request_json）
- [ ] artifact 名固定为 meow-verify-result，内部为 result.json、logs/、SHA256SUMS
- [ ] result.json 字段名与 3.2 完全一致，schema_version=gha-verifier/v1，不含 github_provenance 等自造字段
- [ ] 命令结果包含 command_id/argv_digest/exit_code/test_counts/log_digest/result
- [ ] 可信测试叠加后记录 test_tree.sha 与 source
- [ ] 任一命令失败时 verify job 退出非零，且与 result.summary.result 一致（C13）
- [ ] 工作流不接触签名密钥、不生成 envelope.json
- [ ] 日志单文件 ≤5 MiB，脱敏后上传
- [ ] run-name 与第 3.3 节一致（meow-verify-<correlation_id>）

## 11. 请 GPT 在 v0.3 采纳的条款

1. §3 增加 4.1 的 verification_requests、ci_runs、ci_jobs、ci_artifacts 与 4.2 的扩展列（可与我的 P1 DDL 对齐）。
2. §4 增加 5.1 映射与 5.2 迁移行；明确 inconclusive 不得进入 review。
3. §8 明确 envelope 由控制面 Verifier 服务生成与签名（GHA 零密钥），并增加 provider/* 与 request_digest 字段；C5 由控制面按 trusted_sha 自算，run.head_sha 只对 trusted_sha。
4. §11 增加上表 C1–C13 的对抗测试与 L1 闭环验收。
5. 明确 GitHub-hosted Actions 的 isolation_level 命名（建议 L2-hosted-ci），与 L2 容器区分。

## 12. 不做什么

- 不修改 RFC 正文、不修改他人评审、不合并任何 PR。
- 不实现 Neon 的工作流与执行器，只定义其输入输出契约。
- 不在本期实现 Ed25519、webhook 回调、自托管 runner、fork PR 支持。
- 不声称任何测试或闭环已经通过。
