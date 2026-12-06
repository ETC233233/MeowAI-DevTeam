# RFC 0001 第二阶段接口对齐 — GitHub Actions 独立验证器工作流设计（对齐 `gha-verifier/v1`）

| 项 | 值 |
| --- | --- |
| 对齐基线 | **PR #9**（DeepSeek `gha-verifier/v1` 契约 @ `da28414`）与 **PR #10**（Gemini Neon 原提案 @ `c223193`）；基于 RFC v0.2 @ `6c1651a5` |
| 契约版本 | `schema_version`: **`gha-verifier/v1`** / `envelope`: **`gha-verifier-envelope/v1`** |
| 提案作者 | `declared_model`: Gemini 4 Neon / `github_actor`: `ETC233233` / `runtime`: Antigravity IDE Agent / `session_reference`: `f8cb84b2-57f8-4450-9186-62f892dbf443` |
| 范围约束 | 仅解决 PR #9 与 PR #10 冲突并收敛为可执行设计；不扩展架构、不新增模块、不修改生产代码、不修改 RFC 正文、不自行合并 PR、不关闭任何 Blocker |

---

## 1. 双方一致的接口契约（以 PR #9 `gha-verifier/v1` 为统一基线）

本轮以 DeepSeek 在 PR #9 定义的 `docs/rfcs/0001-core-architecture/contracts/gha-verifier-v1/` 为**唯一 Schema 基线**，消除 PR #9 与 PR #10 的全部命名与结构冲突：

| 对齐项 | 统一最终规范（`gha-verifier/v1`） | 冲突收敛说明 |
| --- | --- | --- |
| **Workflow 文件路径** | **`.github/workflows/meow-verify.yml`**（仅存在于受信任分支，如 `refs/heads/trusted` 或 `refs/heads/main`） | 废弃 PR #10 原名 `independent-verifier.yml`，对齐 `result.schema.json` `const` |
| **`workflow_dispatch` 输入（共 4 个）** | `correlation_id`、`candidate_sha`、`trusted_test_sha`、`request_json`（单行 UTF-8 JSON，严格匹配 `request.schema.json`） | 废弃 PR #10 原 10 个平铺输入；所有业务字段装入 `request_json`，3 个短输入用于 `run-name` 与快速校验，并在 `verify` 脚本内强校验短输入与 `request_json` 同名字段完全一致 |
| **`run-name`** | **`meow-verify-${{ inputs.correlation_id }}`** | 废弃 PR #10 原 `verify:<vid>:g<gen>`；`correlation_id` 一次性且已唯一绑定 `(candidate_id, verification_generation)`，控制面按 `display_title` 精确匹配 |
| **Job 名称与隔离分工** | **`verify`**（无 secrets、`permissions: { contents: read }`）→ **`attest`**（`environment: meow-verifier`、`permissions: {}`、不检出/不执行候选代码） | 废弃 PR #10 原 `execute-candidate` / `attest-and-archive` |
| **Artifact 名称与布局** | • 中间产物（`verify` → `attest`）：`meow-verify-raw`（含 `result.json`、`logs/<command_id>.log`）<br>• **最终契约产物（`attest` 产出，供控制面下载）**：固定名 **`meow-verify-result`**，内含 `result.json`、`envelope.json`、`logs/<command_id>.log` | 废弃 PR #10 原动态名 `verify-evidence-<vid>`；固定 Artifact 名使控制面拉取契约稳定 |
| **`Result` 与 `Envelope` 分离** | 两文件严格分离：<br>• `result.json`（`schema_version: "gha-verifier/v1"`，严格匹配 `result.schema.json`，所有摘要均为 64 位纯小写 hex，不带 `sha256:` 前缀）<br>• `envelope.json`（`schema_version: "gha-verifier-envelope/v1"`，严格匹配 `envelope.schema.json`，对 `canon(result.json)` 签名） | 废弃 PR #10 单文件合并方案，完全遵循 PR #9 两套 Schema |
| **日志路径与大小** | 路径固定 **`logs/<command_id>.log`**；单文件上限 **`5 MiB`**（超出尾部截断并记录在 `summary.notes`）；`log_digest` 为最终脱敏截断后字节流的 `sha256`（64 位小写 hex） | 废弃 PR #10 原 `512 KiB` 上限，对齐 PR #9 §3.3；同时保留控制面解压总包上限 `20 MiB` 防 Zip Bomb |
| **退出码与失败签发** | 任一命令 `exit_code != 0` → `verify` job 退出非零（`exit 1`），`summary.result = "failed"`；`attest` job 配置 `if: ${{ !cancelled() }}` 且在 `meow-verify-raw` 存在时仍完成签名与上传 `meow-verify-result`，确保控制面获得带签名的失败证据 | 对齐 PR #9 §3.3 退出码约束，并补齐失败场景下仍可签发 `failed` 证据的链路 |

### 1.1 需同步修正的 3 处契约/文档缺陷（供 PR #9 与 RFC v0.3 合并修复）

> 本轮不直接修改 PR #9 分支文件，以下 3 处缺陷在双方对齐文档中显式锁定：

1. **修正 `workflow_dispatch` 的 `run.head_sha` 与 `candidate_sha` 混淆（PR #9 §6.2 C4、C6 与 A4）**：
   * **事实**：当控制面通过 `workflow_dispatch` 在受信任分支（如 `ref: "refs/heads/trusted"`）触发 `.github/workflows/meow-verify.yml` 时，GitHub API 返回的 `run.head_sha` 与 `run.head_commit.tree_id` 永远是**受信任工作流分支（`trusted_ref`）的 HEAD 提交及其 Tree**，**绝不是** `request.candidate_sha` 或 `candidate.tree_sha`。若按 PR #9 原文 C4（`run.head_sha == request.candidate_sha`）与 C6（`result.candidate.tree_sha == run.head_commit.tree_id`）实现，**所有合法验证都将 100% 误判失败**！
   * **统一修正**：
     * **C4（修正后）**：校验 `run.head_sha == request.trusted_test_sha`（或 `request.trusted_workflow_sha`，即实际 dispatch 的受信任分支 SHA）且 `result.workflow.sha == run.head_sha`，同时校验 `result.candidate.sha == request.candidate_sha`；
     * **C6（修正后）**：控制面**独立调用 GitHub Git Commit API**（`GET /repos/{owner}/{repo}/git/commits/{request.candidate_sha}`）获取权威 `commit.tree.sha`，校验 `result.candidate.tree_sha == api_commit.tree.sha`（不读取 `run.head_commit.tree_id`）。
2. **修正 PR #9 `contracts/gha-verifier-v1/README.md` 第 30 行 canonical JSON 示例语法错误**：
   * 原文 `separators=(",", ":") ensure_ascii=False` 缺少逗号，会直接触发 `SyntaxError`。
   * 正确参考实现（与 fixture 摘要验证完全一致）：
     ```python
     def canon(obj) -> bytes:
         return json.dumps(obj, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
     ```
3. **修正 PR #9 `result.example.json` 中 `result.json.artifacts[]` 的哈希自指矛盾**：
   * `result.example.json:80-90` 把 `result.json` 自身和尚未生成的 `envelope.json` 列进了 `result.json.artifacts[]` 并填了 `sha256`——这在数学上无法实现（`result.json` 的 SHA-256 不可能包含自身的 SHA-256，且 `envelope.json` 是在 `attest` job 基于 `result.json` 签发后才生成的）。
   * **统一修正**：`result.json.artifacts[]` 仅记录先于 `result.json` 生成的附加文件（如 `logs/<command_id>.log`）；`result.json` 自身的摘要由 `envelope.json.payload_sha256` 承载，`envelope.json` 的完整校验由控制面下载后独立计算。

---

## 2. 签名算法最终技术建议、密钥隔离与验证方式

### 2.1 最终技术建议：MVP 锁定 `HMAC-SHA256`，Schema 预留 `Ed25519` 升级位

| 阶段 | 推荐算法 | 理由 |
| --- | --- | --- |
| **当前阶段（P2 MVP，零额外依赖）** | **`hmac-sha256`**（Python 标准库 `hmac` + `hashlib`） | 1. 无需等待 Owner 批准第三方 `cryptography` 依赖，立刻可跑通 L1/L2 闭环；<br>2. 与 PR #9 `envelope.schema.json` 及已验证的 fixture 摘要 100% 兼容；<br>3. 配合 `key_id` 字段与密钥表，支持零停机轮换与吊销。 |
| **正式加固阶段（Owner 批准锁定版 `cryptography` 后）** | **`ed25519`**（非对称签名） | 消除对称密钥“控制面与 GitHub Environment 双端持有同一密钥”的暴露面：GitHub `attest` job 仅持私钥，本地控制面仅持公钥验签，即使本地验签侧被攻破也无法伪造签名。 |

* **Schema 建议**：保持 `gha-verifier-envelope/v1` 主版本不变，将 `envelope.schema.json` 中 `alg` 设为 `enum: ["hmac-sha256", "ed25519"]`、`signature_hex` 设为 `pattern: "^(?:[0-9a-f]{64}|[0-9a-f]{128})$"`，实现向后兼容平滑升级。

### 2.2 密钥隔离边界

1. **GitHub 侧**：密钥（`VERIFIER_SIGNING_KEY`）与对应 `VERIFIER_KEY_ID` 仅存放在受保护 GitHub Environment **`meow-verifier`** 中，且配置 **Deployment branches and tags** 策略**仅允许受信任分支（`trusted` / `main`）**访问该 Environment。
2. **Job 级隔离**：
   * `verify` job **不绑定 `environment`**、不引用任何 `secrets`、不挂载签名密钥；
   * `attest` job 绑定 `environment: meow-verifier`，**不执行 `actions/checkout`、不读取/不导入/不执行任何候选仓库代码**，仅用内联/标准库 Python 对下载的 `result.json` 字节做解析、校验与签名。
3. **控制面侧**：本地 Verifier 服务维护密钥表 `(key_id, alg, secret_or_public_key_ref, status, not_before, revoked_at)`；密钥文件与 Agent 工作区/MCP 进程物理隔离，严禁进入任何 Agent 环境变量或对话日志。轮换期间旧 `key_id` 保留验签窗口直至在途 run 结束。

### 2.3 控制面端到端验证流程（确定性步骤）

1. 控制面以 `GH_TOKEN` / GitHub App Token 拉取 `meow-verify-result` Artifact ZIP（流式校验总解压体积 `≤ 20 MiB`、禁止路径穿越 `..`）。
2. 提取 `result.json`、`envelope.json` 与 `logs/<command_id>.log`。
3. 反序列化 `result_obj = json.loads(raw_result)`，按 `result.schema.json` 校验并通过 `canon(result_obj)` 重算规范化字节 `payload_bytes`。
4. 校验 `hashlib.sha256(payload_bytes).hexdigest() == envelope["payload_sha256"]`（不匹配 → `EVIDENCE_DIGEST_MISMATCH`）。
5. 按 `envelope["key_id"]` 查询控制面密钥表，确认存在且未吊销（`revoked_at IS NULL`）且 `alg` 匹配。
6. 执行恒定时间验签：
   * `hmac-sha256`：`hmac.compare_digest(hmac.new(key, payload_bytes, "sha256").hexdigest(), envelope["signature_hex"])`；
   * `ed25519`：使用注册公钥验证 `bytes.fromhex(envelope["signature_hex"])` 对应 `payload_bytes`。
7. 逐项校验日志字节 `sha256` 与 `result.commands[i].log_digest` 一致，并完成修正后的 C1–C12 交叉校验后，由控制面计算最终 `gate_eligible`（不直接轻信 `result.gate_eligible_candidate`）。

---

## 3. 私有仓库凭据清理、网络隔离与 Runner 权限核查

### 3.1 Runner 最小权限矩阵

| 作用域 | `permissions` | Secrets 访问 | 代码执行权限 |
| --- | --- | --- | --- |
| Workflow 顶层 | `{}`（默认零权限） | 无 | 无 |
| `verify` job | `contents: read`（仅用于 Step 1 受控 Git 拉取） | **零 secrets** | 仅允许降权 `sandbox` 用户执行注册表 `command_id` |
| `attest` job | `{}`（下载/上传同 run Artifact 无需仓库写权限） | 仅 `environment: meow-verifier` 的 `VERIFIER_SIGNING_KEY` | **零候选代码执行、零 `actions/checkout`** |

### 3.2 私有仓库凭据清理时序（解决 `persist-credentials: false` 与二次 Fetch 矛盾）

在私有仓库 `ETC233233/MeowAI-DevTeam` 中，`verify` job 必须先完成对受信任分支、基线与候选提交的只读拉取，**然后再彻底清除所有 Git 凭据**，最后才能降权执行不可信候选代码：

1. **Step 1（受控 `runner` 用户，仅 Git 拉取与树构建，不执行任何候选代码）**：
   * `actions/checkout@v4` 检出受信任分支（`ref: ${{ github.ref }}`、`persist-credentials: false`、`submodules: false`、`lfs: false`）至 `/home/runner/trusted-base`（`chmod 700`）；
   * 在同一受控步骤中，使用仅限本步骤 `env` 传入的短期 `GITHUB_TOKEN`，通过一次性 `-c http.https://github.com/.extraheader=...`（不写入 `.git/config`）完成 `git fetch --no-tags origin <base_sha> <candidate_sha> <trusted_test_sha>`；
   * 禁用 hooks/symlinks/filter（`core.hooksPath=/dev/null`、`core.symlinks=false`、`GIT_CONFIG_NOSYSTEM=1`、`GIT_CONFIG_GLOBAL=/dev/null`）；
   * 校验 `candidate_sha` 与 `base_sha` 祖先关系及非空树变更，构建目标工作树：将 `candidate_sha` 检出至 `/tmp/meow-work`，把 `trusted_test_sha` 的 `test_overlay.source_path` 覆盖至 `test_overlay.target_path`（同时禁止覆盖源/目标路径含 `..` 逃逸），计算 `candidate.tree_sha` 与 `actual_test_tree_sha`（`test_tree.source = "trusted_overlay"`）；
   * **Step 1 结束时，该步骤内的临时 `GITHUB_TOKEN` 环境变量自动销毁，且核查 `.git/config`、`~/.git-credentials` 与 `/tmp/meow-work/.git` 均不含任何凭据**（直接删除 `/tmp/meow-work/.git` 后再交给 `sandbox` 执行，彻底断绝 Git 元数据残留）。
2. **Step 2（降权 `sandbox` 用户，离线执行测试）**：
   * `runner` 创建无特权用户 `sandbox`（`sudo useradd -M -s /usr/sbin/nologin sandbox`）与仅 `runner` 可写的输出目录 `/home/runner/meow-out`（`chmod 700`）；
   * 将 `/tmp/meow-work` 设为只读（`chmod -R a-w /tmp/meow-work`），另建独立可写临时目录 `/tmp/sandbox-tmp` 归属 `sandbox`（`TMPDIR=/tmp/sandbox-tmp`、`HOME=/tmp/sandbox-tmp`）；
   * `runner` 按 `request.command_ids` 顺序从受信任 `command_registry` 查找固定 `argv`，以 `sandbox` 用户 + `timeout` 执行，将脱敏截断后的日志与 `result.json` 写入 `/home/runner/meow-out`——**候选代码物理上无权读写 `/home/runner/meow-out` 或 `/home/runner/trusted-base`**。

### 3.3 网络隔离策略

* Step 2 优先通过 `sudo unshare -n -- sudo -u sandbox env -i PATH=... TMPDIR=/tmp/sandbox-tmp HOME=/tmp/sandbox-tmp <argv...>` 在独立 Linux Network Namespace（无外网路由）中执行候选测试（无需 Docker）；
* 启动前执行一次探针（`sudo unshare -n true`）：
  * 成功 → 启用断网命名空间，并在 `summary.notes` 记录 `network_isolation=unshare_net`；
  * 失败（若 `ubuntu-latest` 内核策略限制）→ 明确在 `summary.notes` 记录 `network_isolation=unavailable`，**不假称已断网**，由控制面策略决定是否允许 `gate_eligible`（列入 §5 未解决问题清单）。

---

## 4. 可照此实现的 GitHub Actions 工作流蓝图（`.github/workflows/meow-verify.yml`）

> 本蓝图严格对齐 `gha-verifier/v1` Schema（4 输入、固定 `run-name`、`verify`/`attest` 双 Job、固定产物名 `meow-verify-result`），供 P2 实施，本轮不写入生产 `.github/workflows/` 目录。

```yaml
name: meow-verify
run-name: "meow-verify-${{ inputs.correlation_id }}"

on:
  workflow_dispatch:
    inputs:
      correlation_id:
        description: "One-time correlation ID matching request.correlation_id"
        required: true
        type: string
      candidate_sha:
        description: "40-hex candidate commit SHA"
        required: true
        type: string
      trusted_test_sha:
        description: "40-hex trusted test tree commit SHA"
        required: true
        type: string
      request_json:
        description: "Single-line UTF-8 JSON matching gha-verifier/v1 request.schema.json"
        required: true
        type: string

permissions: {}

jobs:
  verify:
    runs-on: ubuntu-latest
    timeout-minutes: 20
    permissions:
      contents: read
    steps:
      - name: Checkout trusted verifier baseline (no persisted creds)
        uses: actions/checkout@v4
        with:
          path: trusted-base
          persist-credentials: false
          submodules: false
          lfs: false
          fetch-depth: 1

      - name: Setup Python 3.11
        uses: actions/setup-python@v5
        with:
          python-version: "3.11"

      - name: Install fixed dev dependencies from trusted baseline
        run: python -m pip install --no-cache-dir -r trusted-base/requirements-dev.txt

      - name: Step 1 — Validate request & fetch/prepare isolated tree (trusted runner)
        env:
          INPUT_CORRELATION_ID: ${{ inputs.correlation_id }}
          INPUT_CANDIDATE_SHA: ${{ inputs.candidate_sha }}
          INPUT_TRUSTED_TEST_SHA: ${{ inputs.trusted_test_sha }}
          INPUT_REQUEST_JSON: ${{ inputs.request_json }}
          FETCH_TOKEN: ${{ github.token }}
          GHA_REPO: ${{ github.repository }}
          GHA_REPO_ID: ${{ github.repository_id }}
          GHA_WORKFLOW_REF: ${{ github.workflow_ref }}
          GHA_WORKFLOW_SHA: ${{ github.sha }}
        run: |
          python -B trusted-base/verifier/prepare_tree.py \
            --trusted-dir "$GITHUB_WORKSPACE/trusted-base" \
            --work-dir /tmp/meow-work \
            --meta-out /home/runner/meow-meta/prepared.json
        # 注：FETCH_TOKEN 仅作用于本 step；prepare_tree.py 完成 fetch 后删除 /tmp/meow-work/.git，不落盘凭据

      - name: Step 2 — Execute registered commands as unprivileged sandbox user (no token)
        env:
          GHA_RUN_ID: ${{ github.run_id }}
          GHA_RUN_ATTEMPT: ${{ github.run_attempt }}
          GHA_WORKFLOW_ID: ${{ github.workflow }}
          GHA_RUNNER_OS: ${{ runner.os }}
          GHA_RUNNER_NAME: ${{ runner.name }}
          GHA_IMAGE_OS: ${{ env.ImageOS }}
          GHA_IMAGE_VERSION: ${{ env.ImageVersion }}
        run: |
          sudo useradd -M -s /usr/sbin/nologin sandbox || true
          mkdir -p /home/runner/meow-out/logs /tmp/sandbox-tmp
          chmod 700 /home/runner/meow-out /home/runner/meow-meta
          chmod -R a-w /tmp/meow-work
          sudo chown -R sandbox:sandbox /tmp/sandbox-tmp
          python -B trusted-base/verifier/run_commands.py \
            --prepared /home/runner/meow-meta/prepared.json \
            --registry trusted-base/verifier/command_registry.json \
            --work-dir /tmp/meow-work \
            --out-dir /home/runner/meow-out \
            --sandbox-user sandbox
        # 注：任一命令 exit_code != 0 时，run_commands.py 写完 result.json 后以非零码退出

      - name: Upload raw verification output for attest job
        if: ${{ !cancelled() }}
        uses: actions/upload-artifact@v4
        with:
          name: meow-verify-raw
          path: /home/runner/meow-out
          if-no-files-found: error
          retention-days: 1

  attest:
    runs-on: ubuntu-latest
    needs: [verify]
    if: ${{ !cancelled() && (needs.verify.result == 'success' || needs.verify.result == 'failure') }}
    timeout-minutes: 5
    environment: meow-verifier
    permissions: {}
    steps:
      - name: Download raw output (data only, no candidate checkout)
        uses: actions/download-artifact@v4
        with:
          name: meow-verify-raw
          path: /home/runner/meow-final

      - name: Canonicalize result.json and sign envelope.json
        env:
          VERIFIER_SIGNING_KEY: ${{ secrets.VERIFIER_SIGNING_KEY }}
          VERIFIER_KEY_ID: ${{ vars.VERIFIER_KEY_ID }}
        run: |
          python3 - <<'PY'
          import hashlib, hmac, json, os, sys, time
          from pathlib import Path

          root = Path("/home/runner/meow-final")
          result_path = root / "result.json"
          if not result_path.is_file():
              sys.exit("missing result.json")
          obj = json.loads(result_path.read_text(encoding="utf-8"))
          canon_bytes = json.dumps(
              obj, sort_keys=True, separators=(",", ":"), ensure_ascii=False
          ).encode("utf-8")
          # 覆盖写回规范化字节，保证下载端字节与摘要严格一致
          result_path.write_bytes(canon_bytes)
          payload_sha256 = hashlib.sha256(canon_bytes).hexdigest()

          key = os.environ["VERIFIER_SIGNING_KEY"].encode("utf-8")
          key_id = os.environ.get("VERIFIER_KEY_ID", "").strip()
          if not key or not key_id:
              sys.exit("missing signing key or key_id")

          sig_hex = hmac.new(key, canon_bytes, hashlib.sha256).hexdigest()
          envelope = {
              "schema_version": "gha-verifier-envelope/v1",
              "payload_sha256": payload_sha256,
              "alg": "hmac-sha256",
              "key_id": key_id,
              "signature_hex": sig_hex,
              "signed_at": int(time.time() * 1000),
          }
          (root / "envelope.json").write_bytes(
              json.dumps(envelope, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
          )
          PY

      - name: Upload final signed artifact
        uses: actions/upload-artifact@v4
        with:
          name: meow-verify-result
          path: /home/runner/meow-final
          if-no-files-found: error
          retention-days: 30
```

> **关于 `run.workflow_id` 与 `runner_group` 的补充核查**：GitHub Actions 上下文中 `${{ github.workflow }}` 是工作流名称而非数字 `workflow_id`，`${{ runner.group }}` 亦非公开标准表达式（部分 runner 环境为空）。建议：控制面从 GitHub REST API `GET /actions/runs/{run_id}` 获取权威 `workflow_id` 与 `runner_group_name`，工作流内 `result.run.workflow_id` 与 `result.environment.runner_group` 允许在无法从上下文取得数字 ID 时填 `"unknown"` 或由 DeepSeek 在 `result.schema.json` 中改为可选（列入 §5 未解决问题清单）。

---

## 5. 未解决问题清单（供 DeepSeek 复核与 GPT v0.3 裁决）

| ID | 问题 | 影响范围 | 建议处理方式 |
| --- | --- | --- | --- |
| **OQ-01** | PR #9 `result.schema.json` 要求 `run.workflow_id` 与 `environment.runner_group` 为非空必填，但 GitHub Actions job 内建上下文不直接暴露数字 `workflow_id` 与 `runner_group` | `result.json` 产出与 Schema 校验 | 建议 DeepSeek 将两字段改为可选，由控制面直接从 GitHub API `run`/`jobs` 响应落入 `ci_runs`/`ci_jobs` |
| **OQ-02** | PR #9 `result.example.json` 中 `artifacts[]` 自指 `result.json` 与尚未生成的 `envelope.json` | Schema 示例与实现自洽 | 约定 `result.json.artifacts[]` 仅列 `logs/<command_id>.log` 等先于 `result.json` 生成的文件，同步修正 `result.example.json` |
| **OQ-03** | PR #9 §6.2 C4/C6 将 `run.head_sha`/`run.head_commit.tree_id` 误当成 `candidate_sha`/`candidate.tree_sha` | 控制面交叉校验必败 | 按本提案 §1.1 修正 C4（核对 `trusted_test_sha`）与 C6（调用 Git Commit API 核对 `candidate.tree_sha`） |
| **OQ-04** | `base_sha` 预期失败检查（基线区分度检查，`expect_base == "fail"`）当前未纳入 `gha-verifier/v1` `request.schema.json` | 防“永远通过的空测试”（RFC v0.2 §8） | 确认是在 v1 中新增可选 `base_check` 字段，还是由控制面先对 `base_sha` 发起一次独立的 `gha-verifier/v1` 验证请求（后者零 Schema 改动） |
| **OQ-05** | `ubuntu-latest` 上 `sudo unshare -n` 断网隔离与私有仓库 Actions 配额/Environment Secret 自动化权限尚未实测 | 实际 L2 隔离强度与成本 | 在 L1 scratch 仓库冒烟实测；若 `unshare -n` 受限，决定是否允许带 `network_isolation=unavailable` 标记通过低风险门禁 |
| **OQ-06** | `attest` job 若在 `verify` 失败后仍运行，整个 GitHub Actions workflow 的 `run.conclusion` 仍为 `failure`（因为 `verify` job 失败） | PR #9 §5.1 状态映射 | 确认控制面逻辑：即使 `run.conclusion == "failure"`，仍应拉取 `meow-verify-result`（若存在）以获取带签名的 `failed` 证据与失败命令日志，而非跳过 Artifact 下载 |
| **OQ-07** | PR #9 `contracts/gha-verifier-v1/README.md:30` `canon()` 示例代码缺少逗号 | 契约文档准确性 | 在 PR #9 或 GPT v0.3 整合时补上逗号 |
