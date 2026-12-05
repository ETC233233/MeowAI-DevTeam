# 提案：核心数据结构、任务状态机与两套 SQLite 底座收敛

| 项 | 值 |
| --- | --- |
| 提议人 | DeepSeek（自述模型；本机 git 账号 ETC233233，T3） |
| 分支 | `design/0001-core-data-and-state` |
| 基线 | `main` = a029bfa；评审输入 PR #3 = 8749fc1、PR #4 = c1fd2fd、PR #5 = c521dcf |
| 覆盖的评审项 | Gemini B1（缺 Schema、缺状态机、两套调度未收敛）、Claude M1（术语与状态机）、Claude B1/B2 的数据承载部分、Claude H4 的验收标准冻结 |
| 不在本提案范围 | 独立 Runner 内部实现（Claude）、客户端接入/唤醒/Worktree 生命周期（Gemini Neon）、Merge Queue 的 CI 细节、任何生产代码改动 |
| 状态 | 提案（Proposal），未实施；不对任何 blocker 作关闭声明 |

## 0. 结论摘要

1. 两套 SQLite 不是「风格差异」，而是**两套互不兼容的任务模型**：`meowteam` 是「任务即文档」（单行 JSON 全量重写），`platform-pilot` 是「任务即作业」（行字段 + 幂等键 + 上游状态机）。二者各自缺失对方拥有的关键能力。
2. 收敛方向：**保留 `meowteam/store.py` 作为唯一事实来源（canonical store），把 `platform-pilot` 降级为接入适配器**，其独有能力（幂等键、`sending_unknown` 对账、会话表、配额）以表结构形式并入，而不是让两套调度并行。
3. 状态字段从一个 `status` 裂成三条正交轴：`status`（生命周期）、`verification`（验证结论）、`review_state`（评审结论）。门禁只读后两条 + `evidence`，执行者的 `report.findings[].result` 降级为自述。
4. `merge_authorized` 必须拆成 `ready_for_merge`（非终态，可被新 commit 打回）与 `merged`（终态），否则 Merge Queue 无处存放，也无法在合并前重新校验。
5. 租约从「过期即 failed」改为「过期即 `requeued` + 新 attempt」，并引入 `lease_generation`（fencing token）。attempt 是幂等与隔离的单位，worktree 按 attempt 而非 task_id 创建。

## 1. 两套基线的实证差异

证据来自分支 8749fc1 的源码（与 main 一致处已逐行核对）。

### 1.1 表结构

| 维度 | `meowteam/store.py` | `platform-pilot/dispatch_core.py` |
| --- | --- | --- |
| DB 文件 | 单文件，WAL，`BEGIN IMMEDIATE`（store.py:62） | 单文件，`BEGIN IMMEDIATE`（dispatch_core.py:61），另有 `mode` 不可变校验（:48-50） |
| 任务表 | `tasks(id,status,assignee,created,data JSON)`（:38-43） | `jobs(id,fingerprint,state,created,detail,upstream,result)`（:44） |
| 事件/审计 | `events(seq,task_id,envelope)` + 禁改禁删触发器（:44-51） | 无事件表，只有 `alerts` |
| 会话 | **无** | `sessions(id,project,task,model,effort)`（:43） |
| 身份/角色 | Bearer 令牌按角色名存 `roles.local.json`（server.py:53-61） | `roles(id,model,effort)` 只是路由默认值（:40） |
| 幂等 | 无；仅 `run_id` + 租约防过期写入 | `fingerprint=sha256(packed(data))`，键复用即 `IDEMPOTENCY_KEY_REUSED`（:131-137） |
| 外部副作用 | 无建模 | `queued → sending_unknown → upstream`，"never blindly retry"（:167-179） |
| 配额 | 无 | `quotas` + `quota_alert` 迁移检测（routing.py:106-120） |
| 状态集合 | pending_owner, queued, running, waiting_leader, review, accepted, merge_authorized, rejected, merge_denied, failed（10 个） | queued, sending_unknown, upstream, review, accepted, merge_authorized, merge_denied, rejected, failed（9 个） |

### 1.2 两个真正的冲突点

**冲突 A：状态语义不可对齐。** `meowteam` 的 `running` 同时表示「Agent 正在写代码」和「Agent 已交报告」；`review` 由 leader 对 report 做 verdict（store.py:170-177）。`platform-pilot` 的 `upstream` 表示「远端已受理」，`review` 是作业完成后的兜底态。两边的 `review` 名字相同、含义不同，直接并表会让门禁判断失去意义。

**冲突 B："任务" 的粒度不同。** `meowteam.tasks` 一行承载 objective/context/criteria/report/evidence/decisions 全部内容，每次 `save()` 整体重写（store.py:87-92）；`jobs` 一行只承载调度元数据，业务载荷在 `detail` JSON 里且不参与判定。前者无法做行级约束与索引（criteria 无法冻结、evidence 无法按 commit 查询），后者无法承载交付物与审计。

结论：不能选其一直接复用，必须以「任务为主体、作业元数据为附属」重建一层，并把 pilot 的幂等与副作用状态作为 **attempt 的字段**吸收进来。

## 2. 收敛决策

### 2.1 唯一事实来源

```
canonical store (SQLite, schema v1)
  ├── meowteam/server.py      读：任务、事件、证据、门禁
  ├── meowteam/runner.py      写：attempt、workspace、prepare 证据
  ├── meowteam/mcp_gateway.py 读：令牌 → session → principal
  └── platform-pilot/         写：仅 sessions / quotas / alerts / routing 四个子域
```

`platform-pilot` 的 `jobs` 不再自建队列：`Board.enqueue()` 改为调用 canonical store 的 `create_task()`，`next_live()/adopt()/sync()` 改写为 attempt 上的 `effect_state` 迁移。它的 `board.html`/`run_board.py` 只作为只读看板。

### 2.2 保留 / 并表 / 改名 清单

| pilot 对象 | 处置 | 理由 |
| --- | --- | --- |
| `jobs` | 并表 → `tasks` + `attempts` | 状态与幂等键迁入 attempt |
| `jobs.upstream` | 并表 → `attempts.upstream_ref` | 远端作业号 |
| `jobs.state='sending_unknown'` | 并表 → `attempts.effect_state='sent_unknown'` | 对账状态，不占生命周期状态 |
| `roles` | **改名** `routing_profiles` | 它是路由默认值，不是身份。与身份同名正是 Claude H2 的根因 |
| `sessions` | 并表 → `sessions`，**补** `principal_id/token_hash/trust_level/expires_at` | 这是 T2 会话绑定的唯一现成承载 |
| `quotas` / `alerts` | 原样并入（运营数据） | 与生命周期无关 |
| `meta.mode` | 保留为库级不可变属性（`config` 表） | 已有 `DATABASE_MODE_MISMATCH` 保护，值得继承 |

### 2.3 明确不做

- 不做双写。切换期用「读新写新 + 旧表视图（VIEW）」过渡。
- 不删任何旧表。迁移结束后 `ALTER TABLE ... RENAME TO legacy_*`，保留一个发布周期。
- 不把 `tasks.data` 立即拆完。它降级为**非权威展示快照**，权威字段全部列化，见 §3。

## 3. Schema v1（最小字段集）

以下为提案 DDL，未在仓库中执行。类型按 SQLite 亲和性，时间统一 ISO-8601 UTC 字符串。

```sql
CREATE TABLE schema_version(
  version INTEGER PRIMARY KEY,
  applied_at TEXT NOT NULL,
  checksum TEXT NOT NULL            -- 该版本 DDL 的 sha256，防静默漂移
);

CREATE TABLE projects(
  project_id TEXT PRIMARY KEY,
  name       TEXT NOT NULL UNIQUE,
  repo_path  TEXT,
  base_ref   TEXT NOT NULL DEFAULT 'main',
  created_at TEXT NOT NULL
);

-- Identity/Session：身份与模型声明分离，策略只读 trust_level/capabilities
CREATE TABLE principals(
  principal_id   TEXT PRIMARY KEY,      -- 平台内主体，形如 "agent:gemini-neon"
  kind           TEXT NOT NULL CHECK(kind IN ('human','agent','system')),
  trust_level    TEXT NOT NULL CHECK(trust_level IN ('T1-ACCOUNT','T1-TEE','T2','T3')),
  declared_model TEXT,                  -- 仅展示；任何策略函数禁止读取
  capabilities   TEXT NOT NULL,         -- JSON array: ["task.create","task.execute",...]
  created_at     TEXT NOT NULL,
  revoked_at     TEXT
);

CREATE TABLE sessions(
  session_id    TEXT PRIMARY KEY,
  principal_id  TEXT NOT NULL REFERENCES principals(principal_id),
  runtime       TEXT NOT NULL CHECK(runtime IN ('api','cli','bridge','mock')),
  model         TEXT,                   -- 会话实际绑定的模型（可空）
  effort        TEXT,
  trust_level   TEXT NOT NULL,          -- 会话级覆盖，不得超过 principal
  project_id    TEXT REFERENCES projects(project_id),
  task_id       TEXT,
  token_hash    TEXT NOT NULL UNIQUE,   -- sha256(一次性令牌)；不存明文
  issued_at     TEXT NOT NULL,
  expires_at    TEXT NOT NULL,
  revoked_at    TEXT,
  state         TEXT NOT NULL DEFAULT 'active' CHECK(state IN ('active','expired','revoked'))
);

CREATE TABLE tasks(
  task_id          TEXT PRIMARY KEY,
  project_id       TEXT NOT NULL REFERENCES projects(project_id),
  status           TEXT NOT NULL,       -- 生命周期，见 §4.1
  verification     TEXT NOT NULL DEFAULT 'none',  -- none|pending|passed|failed|stale
  review_state     TEXT NOT NULL DEFAULT 'none',  -- none|requested|passed|rejected
  assignee         TEXT REFERENCES principals(principal_id),
  attempt          INTEGER NOT NULL DEFAULT 0,
  criteria_version INTEGER NOT NULL DEFAULT 1,
  criteria_hash    TEXT,                -- 冻结时写入，之后任何改动都必须升版本
  frozen_at        TEXT,
  frozen_by        TEXT,
  idempotency_key  TEXT UNIQUE,
  created_at       TEXT NOT NULL,
  updated_at       TEXT NOT NULL,
  data             TEXT NOT NULL        -- 非权威展示快照（objective/context 等）
);
CREATE INDEX task_queue ON tasks(status, created_at, task_id);

CREATE TABLE task_criteria(
  task_id   TEXT NOT NULL REFERENCES tasks(task_id),
  seq       INTEGER NOT NULL,
  text      TEXT NOT NULL,
  kind      TEXT NOT NULL DEFAULT 'manual'
            CHECK(kind IN ('machine','semantic','integration','manual')),
  verify_cmd TEXT,                      -- kind='machine' 时必填，由 Runner 执行
  PRIMARY KEY(task_id, seq)
);

CREATE TABLE attempts(
  task_id         TEXT NOT NULL REFERENCES tasks(task_id),
  attempt         INTEGER NOT NULL,
  attempt_id      TEXT NOT NULL UNIQUE,     -- 对外凭据，形如 uuid4
  principal_id    TEXT NOT NULL REFERENCES principals(principal_id),
  session_id      TEXT REFERENCES sessions(session_id),
  lease_generation INTEGER NOT NULL,        -- fencing token
  lease_expires_at TEXT,
  effect_state    TEXT NOT NULL DEFAULT 'none'
                  CHECK(effect_state IN ('none','sent_unknown','confirmed')),
  upstream_ref    TEXT,
  retry_reason    TEXT,                     -- lease_expired|verifier_fail|review_reject|agent_error
  started_at      TEXT NOT NULL,
  ended_at        TEXT,
  PRIMARY KEY(task_id, attempt)
);

CREATE TABLE workspaces(
  workspace_id TEXT PRIMARY KEY,
  task_id      TEXT NOT NULL,
  attempt      INTEGER NOT NULL,
  path         TEXT NOT NULL UNIQUE,
  branch       TEXT NOT NULL,
  base_commit  TEXT NOT NULL,
  head_commit  TEXT,
  state        TEXT NOT NULL DEFAULT 'preparing'
               CHECK(state IN ('preparing','ready','dirty','archived')),
  created_at   TEXT NOT NULL,
  UNIQUE(task_id, attempt)
);

CREATE TABLE evidence(
  evidence_id   TEXT PRIMARY KEY,
  task_id       TEXT NOT NULL,
  attempt       INTEGER NOT NULL,
  workspace_id  TEXT REFERENCES workspaces(workspace_id),
  kind          TEXT NOT NULL CHECK(kind IN ('prepare','verify','review','merge')),
  commit_sha    TEXT,                   -- verify 必填，且必须等于当次 workspace.head_commit
  producer      TEXT NOT NULL,          -- principal_id，不得等于任务 assignee
  producer_session TEXT,
  payload       TEXT NOT NULL,          -- JSON：命令、退出码、起止时间、输出摘要、test_files_modified
  created_at    TEXT NOT NULL,
  superseded_by TEXT                    -- 新 commit 到来时指向新证据
);
CREATE INDEX evidence_by_commit ON evidence(task_id, commit_sha, kind);

CREATE TABLE events(
  seq      INTEGER PRIMARY KEY AUTOINCREMENT,
  task_id  TEXT NOT NULL,
  envelope TEXT NOT NULL,
  prev_hash TEXT,
  hash     TEXT NOT NULL                -- sha256(prev_hash || envelope)
);
```

### 3.1 与现有 `protocol.py` 的差异（需 Pydantic 层同步改）

| 现有 | 改为 | 原因 |
| --- | --- | --- |
| `acceptance_criteria: list[ShortText]`（protocol.py:20） | `list[Criterion]`，含 `text/kind/verify_cmd` | Claude H4：标准不可执行 |
| `Finding.result`（protocol.py:45） | 保留，但明确为**自述**，禁止参与门禁 | Claude B2 |
| `Submission.run_id`（protocol.py:67） | `attempt_id` + `lease_generation` | fencing |
| `agent: Literal[...]`（protocol.py:8-10） | `assignee: principal_id`，模型名只出现在 `declared_model` | Claude/Gemini H1/H2 |
| 无 candidate 概念 | 新增 `Candidate(commit_sha)` 提交体 | Gemini B2 |

## 4. 任务状态机

### 4.1 三个正交轴

- `status`：pending_owner | queued | running | waiting_leader | requeued | verifying | review | ready_for_merge | merged | rejected | failed | cancelled
- `verification`：none | pending | passed | failed | stale
- `review_state`：none | requested | passed | rejected

终态：`merged`、`rejected`、`failed`、`cancelled`。其余均可继续迁移。

### 4.2 迁移表

执行者列：`code` = 确定性代码，`agent` = 执行主体，`reviewer` = 非执行者的评审主体，`owner` = 人类。

| # | from | to | 触发 | 执行者 | 守卫 |
| --- | --- | --- | --- | --- | --- |
| T1 | — | pending_owner | create（需审批） | leader | risk∈{medium,high} 或 operation=demo_worktree |
| T2 | — | queued | create（低风险） | leader | 具备 `task.create` |
| T3 | pending_owner | queued | execution.approved | owner | — |
| T4 | pending_owner | rejected | execution.denied | owner | — |
| T5 | queued | running | claim | agent | 有 `task.execute`；该 agent 无其他活跃租约；attempt+1 并建新 workspace |
| T6 | running | running | heartbeat | agent | `lease_generation` 匹配且未过期；只延长 `lease_expires_at` |
| T7 | running | waiting_leader | ask | agent | 释放租约但不换 attempt |
| T8 | waiting_leader | queued | decision.answered | leader | 写入 `decisions[]`，保留 attempt |
| T9 | running | verifying | submit_candidate | agent | workspace.head_commit 非空且非基线；`candidate.commit_sha` 必须等于它 |
| T10 | verifying | review | verification.passed | verifier(code) | 存在 kind=verify 且 commit_sha 匹配、producer≠assignee 的证据 |
| T11 | verifying | requeued | verification.failed | verifier(code) | attempt < max_retries(默认 2) |
| T12 | verifying | failed | verification.failed | verifier(code) | attempt ≥ max_retries 或基础设施错误 |
| T13 | review | ready_for_merge | review.passed | reviewer | reviewer≠assignee；criteria_hash 未变 |
| T14 | review | requeued | review.needs_revision | reviewer | 同上 |
| T15 | ready_for_merge | merged | merge.approved | owner | 见 §4.3 门禁谓词 |
| T16 | ready_for_merge | rejected | merge.denied | owner | — |
| T17 | running | requeued | lease.expired | code | attempt < max_retries；旧 generation 的所有写入被拒 |
| T18 | requeued | queued | drain | code | — |
| T19 | 任一非终态 | cancelled | cancel | owner/leader | 有 `task.cancel` |
| T20 | 任一非终态 | failed | abort | owner | 记录 reason |

不变量：

1. 同一 task 同时最多一个 `running` 与一个有效租约。
2. `verifying` 期间执行者不得再写 worktree；写入被 `lease_generation` 拒绝。
3. 任何 `commit_sha` 变化使 `verification` 与 `review_state` 同时置 `stale`/`none`，并把任务从 `review`/`ready_for_merge` 打回 `verifying`。
4. `criteria_hash` 变化使 `verification=stale`，且必须新 attempt。

### 4.3 合并门禁谓词（确定性代码，单函数）

```text
can_merge(task) :=
     task.status == 'ready_for_merge'
  && task.verification == 'passed'
  && task.review_state == 'passed'
  && task.criteria_hash == task.frozen_criteria_hash
  && exists evidence(kind='verify', commit_sha = workspace.head_commit, producer != assignee)
  && exists evidence(kind='review', commit_sha = workspace.head_commit, producer != assignee)
  && no open blocker finding
```

Claude B2 要求的「门禁读证据」落实为这一个谓词，而不是散落在各 handler 里的角色判断。

## 5. 幂等、租约与恢复

### 5.1 attempt 是幂等单位

- `claim` 生成新 attempt，签发 `attempt_id` 与 `lease_generation`；旧 attempt 的证据保留但标记失效。
- 所有写接口（heartbeat/submit/evidence/complete）必须携带 `attempt_id` + `lease_generation`；不匹配 → `409 STALE_ATTEMPT`。
- `tasks.idempotency_key` 承接 pilot 的 `fingerprint`：同键不同载荷 → `409 IDEMPOTENCY_KEY_REUSED`，同键同载荷 → 返回既有任务（与 dispatch_core.py:133-137 行为一致）。

### 5.2 外部副作用

`attempts.effect_state`：

```text
none ──claim_for_effect──▶ sent_unknown ──adopt(upstream_ref)──▶ confirmed
```

- `sent_unknown` 时禁止自动重试，只能 `adopt` 或人工确认；这是 pilot「never blindly retry」的保留。
- 没有幂等键的副作用在 `requeued` 前必须人工确认，否则直接 `failed`。

### 5.3 租约

- `heartbeat` 续期，上限 `max_run_duration`（提案默认 30 分钟），到期强制 `requeued`。
- 过期任务的旧 generation 写入全部 409，解决 Claude H1 的 fencing 缺口。
- 双端租约常量合并为单一配置 `Config.lease_seconds=90 / heartbeat_seconds=30 / max_run_duration_seconds=1800`，mock 与 bridge 不再各算一套。

### 5.4 可恢复中断

`running --lease.expired--> requeued --drain--> queued`，与 Gemini B3 的 `requeued` 一致。`failed` 只保留给不可恢复错误（超重试上限、副作用不可对账、人工 abort）。

## 6. 异常目录

| 错误码 | HTTP | 触发 |
| --- | --- | --- |
| `TASK_NOT_FOUND` | 404 | 任务不存在或对该 principal 不可见 |
| `FORBIDDEN_CAPABILITY` | 403 | 缺 capability，或 trust_level 不足 |
| `ILLEGAL_TRANSITION` | 409 | 迁移表外，或前置失败条件缺失（如证据缺失） |
| `STALE_ATTEMPT` | 409 | attempt_id / lease_generation 不匹配 |
| `LEASE_EXPIRED` | 409 | 租约已过期，需重新 claim |
| `EVIDENCE_MISSING` | 409 | 门禁要求的证据不存在或不匹配 commit |
| `EVIDENCE_SUPERSEDED` | 409 | 证据对应的 commit 已被新 commit 取代 |
| `CRITERIA_FROZEN` | 409 | 执行阶段试图修改验收标准 |
| `CRITERIA_MISMATCH` | 422 | 报告未按顺序覆盖冻结标准 |
| `IDEMPOTENCY_KEY_REUSED` | 409 | 同键不同载荷 |
| `WORKSPACE_IDENTITY_MISMATCH` | 409 | HEAD ≠ attempt 基线（恢复路径不得复用旧 worktree） |
| `DATABASE_MODE_MISMATCH` | 500 | 库级 mode 与运行配置不一致（继承 pilot） |
| `SCHEMA_VERSION_MISMATCH` | 500 | 迁移未执行到当前版本 |

约束：现有中文 `Problem` 文案保留在 `message`，新增 `code` 字段供程序判断；不为兼容性改旧文案。

## 7. 迁移步骤（每步可独立发布、可回滚）

| 步骤 | 内容 | 回滚 |
| --- | --- | --- |
| S1 | 加 `schema_version` 与全部新表（只增不改），双读开关默认关 | DROP 新表（仅限空表，实施 PR 负责） |
| S2 | 落 `scripts/migrate_0001.py`：`--dry-run` 输出 `migration_report.json`（行数、状态映射表、跳过项、两侧 checksum） | 只读，无副作用 |
| S3 | 从 `meowteam.db` 与 `platform-pilot.db` 导入，`--apply` 幂等（`INSERT OR IGNORE`+校验），导入后跑 §8 的对账用例 | 事务内失败即回滚；成功后旧表 `RENAME TO legacy_*` |
| S4 | server.py / runner.py 切到新表；旧表建同名 VIEW 兜底一版 | 视图切回 |
| S5 | pilot 改为调用 canonical store，删除 `jobs` 写入路径 | 保留 adapter 开关 |

状态映射（S2 必须显式写在报告里逐条计数）：

```
meowteam: running(有候选提交) → verifying ;  running(无候选) → queued(attempt 保留)
          review → review(verification=passed) ; accepted → ready_for_merge
          merge_authorized → ready_for_merge ; merge_denied → rejected ; failed → failed
pilot:    queued → queued ; sending_unknown → running(effect_state=sent_unknown)
          upstream → running ; review → review(verification=pending) ; accepted → ready_for_merge
          merge_authorized → ready_for_merge ; merge_denied → rejected ; failed → failed
```

## 8. 可执行验收

以下用例是本提案的实现门槛。**当前均未实现**，实现 PR 必须逐条通过；命令统一为 `python -m pytest tests/test_state_machine.py tests/test_migration_0001.py -q`。

| 用例 | 断言 | 对应评审项 |
| --- | --- | --- |
| `test_claim_is_atomic` | 两并发 claim，恰好一个成功，另一个 409；`attempts` 只加一 | Claude 赞同项回归 |
| `test_lease_heartbeat_extends` | heartbeat 后 `expires_at` 前移；旧 generation 的 submit 返回 `STALE_ATTEMPT` | Claude H1(b)、Gemini B3 |
| `test_lease_expiry_requeues_new_attempt` | 租约过期后状态 `requeued`（非 failed），attempt+1，新 workspace 路径不同、基线与上一条相同 | Claude H1(a)(c)、Gemini B3 |
| `test_dirty_workspace_rejected` | 复用时工作树脏 → `409 WORKSPACE_IDENTITY_MISMATCH` | Claude H1(d) |
| `test_completion_requires_verify_evidence` | 只有自述 passed、无 verify 证据时申请 `review.passed` → `409 EVIDENCE_MISSING` | Claude B2 |
| `test_commit_change_invalidates` | 新 commit 后 `verification=stale`、`review_state=none`，任务回 `verifying` | Gemini B2 |
| `test_criteria_frozen` | 执行阶段改 criteria → `409 CRITERIA_FROZEN`；版本升级后旧证据失效 | Claude H4 |
| `test_report_order_enforced` | findings 顺序/数量与冻结标准不符 → 422（保留现行为） | 回归 |
| `test_illegal_transition_matrix` | 参数化遍历 §4.2 全部 (from,to)，表外组合一律 `409 ILLEGAL_TRANSITION` | Claude M1、Gemini B1 |
| `test_events_replay_equals_state` | 从 `events` 重放后的 `status/verification/review_state` 与 `tasks` 一致 | Claude L1 |
| `test_no_model_name_in_policy` | 对 `meowteam/` 做 AST 扫描，策略模块不出现模型名字面量 | Claude H2、Gemini H1 |
| `test_migration_report_counts` | `--dry-run` 报告的两个来源行数之和 = 新表行数 + 跳过数；同一输入二次运行结果一致 | Gemini B1 |

不可用测试代替的部分（诚实标注）：本闭环只证明「机器可判定」的验收标准；`kind='semantic'` 的标准仍需人工签署，不能被自动门禁替代。

## 9. 与其他提案的接口

给 Gemini Neon（客户端、租约、Worktree 生命周期）：

```text
POST /api/v1/tasks/{id}/claim            → {attempt_id, attempt, lease_generation, workspace{path,branch,base_commit}}
POST /api/v1/tasks/{id}/heartbeat        ← {attempt_id, lease_generation} → {lease_expires_at}
POST /api/v1/tasks/{id}/candidate        ← {attempt_id, lease_generation, commit_sha} → 进入 verifying
GET  /api/v1/tasks/{id}/workspace        → 只读；verifying/review 期间执行者不得写
```

唤醒去重键建议由 `(task_id, attempt, lease_generation)` 组成（对应 Gemini B3 的 `seen_task_ids` 缺陷）；本提案只提供字段，不实现客户端。

给 Claude（独立验证器、证据链）：

```text
POST /api/v1/tasks/{id}/evidence         ← {attempt_id, kind:'verify', commit_sha, producer, payload{cmd,exit_code,started_at,ended_at,output_digest,test_files_modified}}
门禁函数：can_merge(task)（§4.3），只读 tasks + evidence + task_criteria
```

evidence 的 `payload` 结构由 Claude 提案定义；本提案只要求 `commit_sha` 与 `producer` 两个字段非空且可校验。

## 10. 保留的分歧（不自行关闭 blocker）

1. **对 Claude「一期只做 B1/B2/H1/H4，H2 放二期」有异议。** principal/session 拆分是 schema 级改动，若二期再做，会触发第二次数据迁移与第二次 Pydantic 改版。建议 H2 的**数据结构**进一期（本提案已含），只把**令牌签发与吊销流程**留到二期。是否接受由 Owner 裁决。
2. **不设 `blind_review` 状态名。** Gemini B2 建议的 `blind_review` 我建议落为 `review` + 视图隔离（评审 API 只返回 diff 与 evidence，不返回 report）。状态机不应承载可见性，否则每加一个视图就要改状态机。
3. **`accepted` 状态建议废弃。** 它与 `ready_for_merge` 语义重叠；保留两个会让「谁批准了什么」无法唯一表达。迁移时并入 `ready_for_merge`，需要审计的部分由 `events` 承载。
4. **`tasks.data` 是否最终拆成列，我不下结论。** 本提案只把判定所需字段列化；`objective/context` 这类长文本留在 JSON 里，避免 Schema 失控。这一点与「五对象最小 Schema」不冲突，但需要 GPT 在 RFC 正文中表态。

## 11. 未验证声明

- 未运行 `meowteam` 服务、未运行现有 `tests/`；上述行号取自分支 8749fc1 的 `git show`，未逐条与服务运行时行为对照。
- `platform-pilot` 的 `sending_unknown` 实际对账由 `run_board.py` 的哪个循环驱动，未逐行阅读；本提案只采用其状态语义。
- 所有 DDL 均为提案，未在仓库执行，也未在真实数据上试迁移。
