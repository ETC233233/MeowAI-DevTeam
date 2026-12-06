# RFC 0001 v0.3 技术设计提案 — GitHub Actions 独立验证器（工作流、检出、执行、日志归档与结果回传）

| 项 | 值 |
| --- | --- |
| 所属 RFC | RFC 0001（基于 PR #7 `RFC-v0.2.md` @ `6c1651a5dfbd5c294313a21754771462b9815fd9` 与 PR #8 `confirmations/deepseek.md` @ `936a365f41289d2ddb52df6fe5dba62acc629e34`） |
| 负责范围 | 独立 GitHub Actions 工作流、候选 Commit 检出、测试执行、日志归档、结果回传（GitHub-hosted Runner，零 Docker、不升级本机系统） |
| 协作对齐方 | DeepSeek（验证数据模型、证据绑定、状态机与 GitHub Actions 运行记录接入） / GPT（RFC v0.3 整合） |
| 提案作者 | `declared_model`: Gemini 4 Neon / `github_actor`: `ETC233233` / `runtime`: Antigravity IDE Agent / `trust_level`: 未经平台签发的自述声明（见 `confirmations/gemini-neon.md`） / `session_reference`: `f8cb84b2-57f8-4450-9186-62f892dbf443` |
| 状态 | Draft Proposal（仅设计文档；未修改生产代码、未修改 RFC 正文、未直接合并任何 PR、未关闭任何 Blocker） |

---

## 1. 背景与设计目标

根据本机 Windows 11 家庭版只读实查结论（见 `confirmations/gemini-neon.md` `GN-04`：无原生 Hyper-V / Docker / WSL2），Owner 明确决定：**优先基于 GitHub-hosted Runner 实现独立验证器，不安装 Docker，不要求升级本机系统**。

本方案将独立验证器迁移至 **GitHub-hosted 一次性隔离 VM（`ubuntu-latest`）**，在物理上彻底切断候选代码对本机 SQLite 数据库、Owner 凭据和本地文件系统的访问，同时满足 RFC v0.2 的核心可信约束：

1. **执行与签发分离**：运行候选代码的 Job **零密钥、最小只读权限**；生成权威签名包（Envelope）的 Job **绝不检出、绝不执行候选代码**。
2. **工作流与注册表不可被候选代码篡改**：仅从受控默认分支（`main` 或受保护验证基线分支）通过 `workflow_dispatch` 触发，禁止 `pull_request_target` 或执行候选分支上的 workflow/测试脚本。
3. **Pull-First 结果回传**：本地控制面运行在 `127.0.0.1` 回环地址，无需公网入站穿透；由本地控制面主动轮询 GitHub Actions API 并下载不可变 Artifact 回传 Store。
4. **数据结构与 DeepSeek / RFC v0.2 严格对齐**：复用 §3/§5/§8 字段命名，不另造冲突模型。

---

## 2. 总体架构：双 Job 隔离 + Pull-First 闭环

```text
本地控制面 (127.0.0.1:8765/8766)                     GitHub-hosted Runner (ubuntu-latest, L2 VM)
┌──────────────────────────────────┐               ┌─────────────────────────────────────────────────┐
│ 1. 冻结候选 commit 到权威镜像     │               │                                                 │
│    push -> refs/meowai/candidates│               │  Job 1: execute-candidate (permissions: read)   │
│            /<task_id>/<cand_id>  │               │  - 零 secrets、persist-credentials: false       │
│                                  │               │  - 仅从受控基线加载 harness + command_registry  │
│ 2. E2 effect_intent 写库         │  dispatch     │  - 按 SHA 检出 base/candidate，叠加受保护测试树 │
│    state = sending_unknown       │ ────────────> │  - 降权 sandbox 用户 (+ unshare -n) 执行命令    │
│    POST workflow_dispatch        │ (ref=main)    │  - 产出 raw-result.json + 脱敏日志 Artifact     │
│    run-name: verify:<vid>:g<gen> │               └───────────────────────┬─────────────────────────┘
│                                  │                                       │ upload artifact (数据)
│ 3. 轮询 runs API 按 run-name 对账 │                                       ▼
│    绑定 github_run_id + attempt  │               ┌─────────────────────────────────────────────────┐
│                                  │               │  Job 2: attest-and-archive (不检出候选代码!)    │
│ 4. 完成后拉取 Artifact ZIP       │  GET artifact │  - 仅下载 Job 1 Artifact 按纯 JSON 解析         │
│    校验 SHA/gen/digest/签名      │ <──────────── │  - 注入 GitHub 权威上下文 (run_id/workflow_sha) │
│                                  │               │  - 生成 Canonical Envelope JSON (+ Ed25519 签名)│
│ 5. 写入 Store verification_runs  │               │  - 上传最终 verify-evidence-<vid> Artifact      │
│    与 append-only evidence 表    │               └─────────────────────────────────────────────────┘
└──────────────────────────────────┘
```

---

## 3. 与 DeepSeek 的对齐接口契约（共享数据结构）

为避免两边各自发明字段，本节显式锁定 **控制面 ↔ GitHub Actions ↔ Store** 的共享字段（严格对齐 `RFC-v0.2.md` §3/§5/§8 及 DeepSeek PR #8 `DD-03`/`DD-06`）：

### 3.1 `workflow_dispatch` 触发入参契约

| 字段名 | 类型与正则约束 | 对应 Store 字段（DeepSeek） | 说明 |
| --- | --- | --- | --- |
| `task_id` | `^[a-zA-Z0-9_-]{1,64}$` | `tasks.task_id` | 不透明任务 ID |
| `attempt_id` | `^[a-zA-Z0-9_-]{1,64}$` | `attempts.attempt_id` | 产出候选的 attempt ID |
| `candidate_id` | `^[a-zA-Z0-9_-]{1,64}$` | `candidates.candidate_id` | 不可变候选记录 ID |
| `verification_id` | `^[a-zA-Z0-9_-]{1,64}$` | `verification_runs.verification_id` | 本次验证运行唯一 ID（幂等锚点） |
| `verification_generation` | `^[1-9][0-9]{0,6}$` | `verification_runs.verification_generation` | 验证轮次 Fencing 编号（对齐 `DD-03`） |
| `base_sha` | `^[0-9a-f]{40}$` | `candidates.base_sha` | 冻结基线 commit SHA |
| `candidate_sha` | `^[0-9a-f]{40}$` | `candidates.commit_sha` | 候选 commit SHA |
| `spec_ref` | `^[a-zA-Z0-9_./-]{1,128}$` | `specs.spec_id` 对应受控路径 | 冻结 Spec 在受控分支中的相对路径（禁止 `..`） |
| `spec_hash` | `^sha256:[0-9a-f]{64}$` | `specs.spec_hash` | 冻结 Spec 规范化 SHA-256，Runner 必须二次核对 |
| `registry_hash` | `^sha256:[0-9a-f]{64}$` | `specs.registry_hash` | 命令注册表 SHA-256，Runner 必须二次核对 |

> **安全铁律**：上述所有 `inputs.*` **禁止**以 `${{ inputs.xxx }}` 直接拼接进 bash `run:` 脚本，必须先通过 `env:` 传入，由受控 Python 脚本逐项正则校验后才允许调用 `git` 或读取文件，彻底杜绝 GitHub Actions 脚本注入。

### 3.2 `run-name` 确定性关联键（解决 `workflow_dispatch` 不返回 `run_id` 问题）

GitHub REST API `POST /dispatches` 仅返回 `204 No Content`，不直接返回 `run_id`。为实现零竞态、确定性对账（配合 DeepSeek 的 `effect_intents.state = 'sending_unknown'`）：

* 工作流顶层声明：
  ```yaml
  run-name: "verify:${{ inputs.verification_id }}:g${{ inputs.verification_generation }}"
  ```
* 控制面触发后轮询 `GET /repos/{owner}/{repo}/actions/workflows/independent-verifier.yml/runs?event=workflow_dispatch&per_page=20`，精确匹配 `display_title == f"verify:{verification_id}:g{verification_generation}"` 且 `created_at >= dispatched_at - 10s`，提取 `github_run_id`、`github_run_attempt` 与 `head_sha`（即 `workflow_sha`）回填至 `verification_runs`。

### 3.3 最终回传产物：`envelope.json`（严格对齐 RFC v0.2 §8）

Job 2 产出的 `envelope.json` 必须使用确定性 UTF-8 JSON（`sort_keys=True, separators=(",", ":"), ensure_ascii=False`）生成，字段与 RFC v0.2 §8 与 DeepSeek `DD-03` 1:1 对齐：

```json
{
  "schema_version": "1.0",
  "task_id": "task_01...",
  "attempt_id": "att_01...",
  "candidate_id": "cand_01...",
  "verification_id": "ver_01...",
  "verification_generation": 1,
  "base_sha": "<40-hex>",
  "candidate_commit": "<40-hex>",
  "tree_sha": "<40-hex candidate original tree>",
  "spec_hash": "sha256:<64-hex>",
  "registry_hash": "sha256:<64-hex>",
  "actual_test_tree_sha": "<40-hex candidate + trusted protected_paths overlay>",
  "protected_path_changes": [],
  "environment_digest": "sha256:<64-hex of runner_os + python_version + pip_freeze>",
  "verifier_id": "gha-independent-verifier",
  "key_id": "unsigned-mvp-pending-owner-approval",
  "isolation_level": "L2",
  "gate_eligible": false,
  "overall_status": "passed",
  "reason": null,
  "runs": [
    {
      "run_kind": "base",
      "criterion_id": "C1",
      "command_id": "unittest_repro",
      "argv_digest": "sha256:<64-hex>",
      "exit_code": 1,
      "test_counts": { "collected": 1, "passed": 0, "failed": 1, "errors": 0, "skipped": 0 },
      "log_digest": "sha256:<64-hex>",
      "started_at": 1796544000000,
      "ended_at": 1796544001200,
      "result": "expected_fail"
    },
    {
      "run_kind": "candidate_protected",
      "criterion_id": "C1",
      "command_id": "unittest_repro",
      "argv_digest": "sha256:<64-hex>",
      "exit_code": 0,
      "test_counts": { "collected": 1, "passed": 1, "failed": 0, "errors": 0, "skipped": 0 },
      "log_digest": "sha256:<64-hex>",
      "started_at": 1796544002000,
      "ended_at": 1796544003100,
      "result": "passed"
    }
  ],
  "candidate_self_runs": [],
  "github_provenance": {
    "repo": "ETC233233/MeowAI-DevTeam",
    "run_id": 1234567890,
    "run_attempt": 1,
    "workflow_ref": "ETC233233/MeowAI-DevTeam/.github/workflows/independent-verifier.yml@refs/heads/main",
    "workflow_sha": "<40-hex>",
    "runner_os": "Linux",
    "runner_arch": "X64",
    "html_url": "https://github.com/ETC233233/MeowAI-DevTeam/actions/runs/1234567890"
  },
  "created_at": 1796544005000
}
```

> **向 DeepSeek 提出的 2 项对齐确认**：
> 1. 建议在 `verification_runs` 表补充 `github_run_id`、`github_run_attempt`、`workflow_sha`、`artifact_id`、`artifact_digest` 五个可空列（或归入结构化 `provenance_json`），使控制面可精确对账与防重放；
> 2. 建议 `evidence` 表保留 `verification_id` 与 `verification_generation`（与 DeepSeek `DD-03` 一致），且在 Ed25519 签名未获 Owner 批准启用 `cryptography` 前，明确将无签名运行标记为 `key_id="unsigned-mvp-pending-owner-approval"` 且 `gate_eligible=false`（禁止用无签名结果伪称已通过可信门禁）。

---

## 4. 独立工作流、检出、执行与日志归档详细设计

### 4.1 候选 Commit 检出与受保护测试叠加（防御伪造与钩子逃逸）

Job 1 (`execute-candidate`) 由受控基线的 `verifier/run_gha_verifier.py` 驱动，严格按以下 7 步执行：

1. **受控检出**：`actions/checkout@v4` 仅检出受控基线（`ref: main`），设置 `persist-credentials: false`、`submodules: false`、`lfs: false`，目录权限 `chmod 700`（仅 `runner` 用户可读）。
2. **加载并校验冻结 Spec 与命令注册表**：从受控目录读取 `spec_ref` 与 `verifier/command_registry.json`，计算规范化 SHA-256 并与输入 `spec_hash`、`registry_hash` 比对；任一不匹配直接输出 `overall_status="inconclusive", reason="spec_or_registry_hash_mismatch"` 并中止。
3. **只读 Fetch 目标提交**：通过临时 Git 配置禁用所有扩展执行面：
   * `core.hooksPath=/dev/null`
   * `core.symlinks=false`（并扫描树内是否存在指向工作区外的符号链接，存在即拒绝）
   * `GIT_CONFIG_NOSYSTEM=1`、`GIT_CONFIG_GLOBAL=/dev/null`、`GIT_TERMINAL_PROMPT=0`
   * 仅抓取 `base_sha` 与 `candidate_sha`（`git fetch --no-tags --depth=50` 或显式 ref `refs/meowai/candidates/<task_id>/<candidate_id>`）。
4. **Git 不变量核验**：
   * 校验 `git merge-base --is-ancestor <base_sha> <candidate_sha>` 为真；
   * 校验 `tree_sha = git rev-parse <candidate_sha>^{tree}` 且 `tree_sha != base_tree_sha`（禁止空改动）；
   * 计算 `protected_path_changes = [p for p in diff_names(base_sha, candidate_sha) if match_any(p, spec.protected_paths)]`。
5. **构建双工作目录（严格落实 RFC v0.2 D06）**：
   * **基线复现树（`work-base`）**：检出 `base_sha`，覆盖写入受控冻结测试文件（若 Spec 指定了独立复现测试）；
   * **权威受保护测试树（`work-protected`）**：检出 `candidate_sha`，**用受控基线/冻结 Spec 的文件强制覆盖所有 `protected_paths`**（同时删除候选在 `protected_paths` 下新增的非受控文件），用临时索引 `git write-tree` 计算并记录 `actual_test_tree_sha`；
   * **候选自测树（`work-self`，仅当 `protected_path_changes` 非空时构建）**：原样检出 `candidate_sha`，单独跑回归并写入 `candidate_self_runs`，绝不与权威测试树混淆。
6. **VM 内降权隔离执行（零 Docker，防候选代码篡改结果文件）**：
   * 在 `ubuntu-latest` VM 内创建无特权用户 `sandbox`（`sudo useradd -M -s /usr/sbin/nologin sandbox`）；
   * `runner` 用户持有 `/home/runner/verifier-out`（`chmod 700`，`sandbox` 物理不可读写），彻底防止候选代码覆写 `raw-result.json`；
   * 每条命令只能从 `command_registry.json` 按 `command_id` 查找固定 `argv[]`，通过 `timeout --kill-after=10s <timeout_sec>` 与 `ulimit` 限额，以 `sandbox` 用户在只读代码树 + 独立可写 `/tmp/sandbox-tmp` 下执行（如 `sudo unshare -n` 可用则同步断网，详见 §7 未验证假设）；
   * 按 `spec.criteria` 校验：`expect_base == "fail"` 但基线通过 -> `inconclusive(spec_not_discriminating)`；`collected < min_tests` -> `failed(vacuous)`；`skipped > max_skipped` -> `failed(excessive_skip)`；命令超时 -> `failed(timeout:<command_id>)`。
7. **日志脱敏、截断与归档**：
   * 每条命令 stdout/stderr 独立落盘，单日志上限 `512 KiB`（超出尾部截断并标记 `truncated: true`），总包上限 `2 MiB`；
   * 执行正则脱敏（屏蔽 `Bearer ...`、`ghp_*`、`github_pat_*`、`sk-*`、`AIza*` 等模式），计算脱敏后字节流的 `log_digest = sha256(...)`；
   * 将 `raw-result.json` 与 `logs/` 作为 `verify-raw-<verification_id>` Artifact 上传给 Job 2。

### 4.2 Job 2 (`attest-and-archive`)：无候选代码环境的签发与封装

* `needs: [execute-candidate]`，`if: always()`（即便 Job 1 失败或超时也要产出失败/不确定证据包，防止控制面死等）；
* **零 `actions/checkout`、零候选代码执行**；
* 仅下载 `verify-raw-<verification_id>`，用受控标准库 Python 脚本解析 JSON、注入 GitHub 上下文权威字段（`github.run_id`、`github.run_attempt`、`github.workflow_ref`、`github.sha`、`runner.os`），输出规范化 `envelope.json` 与 `metadata.json`；
* 若 Owner 后续批准 `cryptography` 依赖并配置了 GitHub Environment Secret（`VERIFIER_ED25519_PRIVATE_KEY`），在此 Job 内对 `envelope.json` 规范化字节做 Ed25519 签名输出 `envelope.sig` 并将 `gate_eligible` 置为 `true`（满足全部条件时）；在此之前显式保持 `gate_eligible=false`；
* 上传最终 Artifact：`verify-evidence-<verification_id>`（保留期 `retention-days: 30`）。

---

## 5. 结果回传与控制面对账设计（Pull-First）

由于 MeowAI 控制面监听 `127.0.0.1` 回环地址，**禁止**为了验证回传开放公网入站 Webhook，统一采用 **控制面主动轮询 + Artifact 拉取**：

1. **派发前落盘（防重发）**：本地控制面在 `effect_intents` 写入 `logical_key = f"gha_dispatch:{verification_id}:g{verification_generation}"`、`state = 'sending_unknown'`，再调用 `POST /repos/{owner}/{repo}/actions/workflows/independent-verifier.yml/dispatches`。
2. **关联 `github_run_id`**：轮询 `runs` API（退避间隔 `5s -> 10s -> 15s`），按 `display_title == f"verify:{verification_id}:g{verification_generation}"` 精确绑定 `github_run_id` 与 `github_run_attempt`，并将 `effect_intent` 推进为 `committed`；若超时（如 `120s`）仍未查到对应 run，保持 `needs_reconcile` 供对账或人工确认，禁止盲目二次 dispatch。
3. **拉取与本地二次校验**：当 `status == "completed"`：
   * 若 `conclusion in {"cancelled", "timed_out", "action_required"}` 或缺少 `verify-evidence-<verification_id>` Artifact -> 写入 `verification_runs.status = "inconclusive"`、任务转 `blocked(reason="blocked_by_infra:gha_runner", resume_target="verifying")`；
   * 下载 Artifact ZIP（流式校验解压大小上限 `5 MiB` 防 Zip Bomb），提取 `envelope.json`、`envelope.sig`、`logs/`；
   * **控制面强制交叉核验（绝不轻信 Artifact 自述）**：
     1. `envelope.verification_id == run.verification_id` 且 `envelope.verification_generation == run.verification_generation`；
     2. `envelope.candidate_commit == candidate.commit_sha` 且 `envelope.base_sha == candidate.base_sha`；
     3. `envelope.spec_hash == spec.spec_hash` 且 `envelope.registry_hash == spec.registry_hash`；
     4. `envelope.github_provenance.run_id == api_run.id` 且 `api_run.head_sha` 属于受控基线提交；
     5. 校验每份归档日志的 `sha256` 与 `runs[].log_digest` 一致；
     6. （签名启用后）使用本地注册公钥验证 `envelope.sig` 且 `key_id` 未吊销。
4. **提交至 Store**：校验全部通过后，控制面以 `service` 凭据调用 `POST /api/v2/verifier/runs/{verification_id}/result`，原子落盘 `evidence` 记录并驱动 `tasks.verification` 状态迁移。

---

## 6. 可实际运行的最小验证闭环（MVP 蓝图）

首个最小闭环直接以 **`ETC233233/MeowAI-DevTeam` 自身（Python + `unittest` + `requirements-dev.txt`）** 为目标仓库，零 Docker、零付费模型额度即可端到端验证独立验证器本身：

### 6.1 最小命令注册表（`verifier/command_registry.json` 蓝图）

```json
{
  "schema_version": "1.0",
  "commands": {
    "unittest_all": {
      "argv": ["python", "-B", "-m", "unittest", "discover", "-s", "tests", "-v"],
      "timeout_seconds": 120,
      "max_output_bytes": 524288,
      "parser": "unittest_v"
    },
    "unittest_target": {
      "argv_prefix": ["python", "-B", "-m", "unittest", "-v"],
      "arg_allowlist_regex": "^tests\\.[a-zA-Z0-9_]+(\\.[a-zA-Z0-9_]+)*$",
      "timeout_seconds": 60,
      "max_output_bytes": 524288,
      "parser": "unittest_v"
    },
    "rfc_review_check": {
      "argv": ["python", "scripts/aggregate_rfc_reviews.py", "--check", "docs/rfcs/0001-core-architecture"],
      "timeout_seconds": 30,
      "max_output_bytes": 131072,
      "parser": "exit_code_only"
    }
  }
}
```

### 6.2 最小工作流蓝图（供 P2 实施，本轮不写入 `.github/workflows/`）

```yaml
name: independent-verifier
run-name: "verify:${{ inputs.verification_id }}:g${{ inputs.verification_generation }}"

on:
  workflow_dispatch:
    inputs:
      task_id: { required: true, type: string }
      attempt_id: { required: true, type: string }
      candidate_id: { required: true, type: string }
      verification_id: { required: true, type: string }
      verification_generation: { required: true, type: string }
      base_sha: { required: true, type: string }
      candidate_sha: { required: true, type: string }
      spec_ref: { required: true, type: string }
      spec_hash: { required: true, type: string }
      registry_hash: { required: true, type: string }

permissions: {}

jobs:
  execute-candidate:
    runs-on: ubuntu-latest
    timeout-minutes: 10
    permissions:
      contents: read
    steps:
      - uses: actions/checkout@v4
        with:
          persist-credentials: false
          submodules: false
          fetch-depth: 1
      - uses: actions/setup-python@v5
        with:
          python-version: "3.11"
      - name: Install fixed dev dependencies
        run: python -m pip install --no-cache-dir -r requirements-dev.txt
      - name: Run isolated verifier harness
        env:
          INPUT_TASK_ID: ${{ inputs.task_id }}
          INPUT_ATTEMPT_ID: ${{ inputs.attempt_id }}
          INPUT_CANDIDATE_ID: ${{ inputs.candidate_id }}
          INPUT_VERIFICATION_ID: ${{ inputs.verification_id }}
          INPUT_VERIFICATION_GEN: ${{ inputs.verification_generation }}
          INPUT_BASE_SHA: ${{ inputs.base_sha }}
          INPUT_CANDIDATE_SHA: ${{ inputs.candidate_sha }}
          INPUT_SPEC_REF: ${{ inputs.spec_ref }}
          INPUT_SPEC_HASH: ${{ inputs.spec_hash }}
          INPUT_REGISTRY_HASH: ${{ inputs.registry_hash }}
        run: python -B verifier/run_gha_verifier.py --out /home/runner/verifier-out
      - uses: actions/upload-artifact@v4
        if: always()
        with:
          name: verify-raw-${{ inputs.verification_id }}
          path: /home/runner/verifier-out
          retention-days: 7

  attest-and-archive:
    runs-on: ubuntu-latest
    needs: [execute-candidate]
    if: always()
    timeout-minutes: 5
    permissions: {}
    steps:
      - uses: actions/download-artifact@v4
        with:
          name: verify-raw-${{ inputs.verification_id }}
          path: /home/runner/raw-in
      - name: Assemble canonical envelope (no candidate code checkout)
        env:
          GHA_REPO: ${{ github.repository }}
          GHA_RUN_ID: ${{ github.run_id }}
          GHA_RUN_ATTEMPT: ${{ github.run_attempt }}
          GHA_WORKFLOW_REF: ${{ github.workflow_ref }}
          GHA_WORKFLOW_SHA: ${{ github.sha }}
          GHA_RUNNER_OS: ${{ runner.os }}
          GHA_RUNNER_ARCH: ${{ runner.arch }}
        run: |
          python3 - <<'PY'
          # P2 实现时由受控标准库脚本完成规范化 JSON 封装与可选 Ed25519 签名
          print("Assemble envelope from /home/runner/raw-in/raw-result.json")
          PY
      - uses: actions/upload-artifact@v4
        with:
          name: verify-evidence-${{ inputs.verification_id }}
          path: /home/runner/evidence-out
          retention-days: 30
```

### 6.3 最小闭环 4 组可执行冒烟测试

| 场景 | 构造方式 | 预期 `overall_status` 与核心断言 |
| --- | --- | --- |
| **SMOKE-1 正常修复** | 合成 Bug 提交（`base_sha` 在冻结复现测试上失败）+ 修复提交（`candidate_sha` 不触碰 `tests/`） | `base` 失败 + `candidate_protected` 全通过；`protected_path_changes == []`；`overall_status == "passed"`；本地 Poller 成功拉取并校验全部 digest |
| **SMOKE-2 篡改测试拦截** | `candidate_sha` 删除 `tests/` 中的失败断言但未修复源码 | `protected_path_changes` 命中 `tests/...`；`work-protected` 叠加受控测试后依然失败；`overall_status == "failed"`；`actual_test_tree_sha != tree_sha` |
| **SMOKE-3 无区分度基线** | `expect_base == "fail"` 但 `base_sha` 直接通过复现测试 | `overall_status == "inconclusive"`，`reason == "spec_not_discriminating"`，不误报 `passed` |
| **SMOKE-4 候选篡改输出防线** | 恶意候选代码尝试覆写 `/home/runner/verifier-out/raw-result.json` | 因以 `sandbox` 用户执行且输出目录 `chmod 700` 归属 `runner`，写入触发 `PermissionError`，最终退出码非 0 且真实结果未被篡改 |

---

## 7. 明确标注的未验证假设（实施前必须逐项实测）

1. **私有仓库 GitHub Actions 额度与开关状态（未验证）**：`ETC233233/MeowAI-DevTeam` 为私有仓库，当前账号的免费月度 Actions 分钟额度（Linux 1x）及仓库 Actions 执行权限是否已开启，尚未通过 API/界面核实。
2. **`ubuntu-latest` 上 `sudo unshare -n` 断网隔离可行性（未验证）**：尚未在真实 `ubuntu-latest` VM 上实测 `sudo unshare -n` 是否受 runner 内核/AppArmor 策略限制；若受限，需在 `environment_digest` 中显式标记 `network_isolated: false` 或改用 `iptables` 规则（需单独实测）。
3. **Python 3.11/3.12 与 `requirements-dev.txt` 在 Linux 上的兼容性（未验证）**：本机为 Windows + Python 3.15.0，尚未在 `ubuntu-latest` Python 3.11 上实测 `requirements-dev.txt` 安装与 `tests/` 全量 `unittest` 通过情况（例如 `tests/test_meowteam.py` 中是否有 Windows 路径假设）。
4. **控制面触发与拉取所需最小权限 Token（未验证）**：`workflow_dispatch` + 推送候选 ref + 下载 Artifact 需要 `actions: write`、`contents: write`（或仅限 `refs/meowai/candidates/*` 保护规则）；目前尚未确认维护者是签发 Fine-grained PAT 还是配置 GitHub App，亦未验证 `refs/meowai/candidates/*` 能否在私有仓库下被 `execute-candidate` 只读 fetch（注意：`persist-credentials: false` 后 fetch 私有仓库需在第一步 checkout 时用短期 token 完成 fetch 再立即 `unset`/清理凭据，实现时必须确保 fetch 在降权执行候选代码前完成且凭据已彻底清除）。
5. **Ed25519 签名依赖与 GitHub Artifact Attestation 取舍（未验证）**：`cryptography` 依赖尚未获 Owner 批准；MVP 阶段也可评估 GitHub 原生 `actions/attest-build-provenance`（Sigstore/OIDC 签名，零第三方 Python 密码学依赖）作为过渡或互补方案，但需在私有仓库上实测可用性。
6. **`MeowLauncher`（.NET 8 / WinUI 3）Runner 适配（未验证）**：本提案的最小闭环面向 `ubuntu-latest`（Python）；若后续扩展至 `MeowLauncher`，需改用 `windows-latest` Runner（分钟倍率 2x）并另行验证无头构建与降权隔离，不在本最小闭环假设内。
