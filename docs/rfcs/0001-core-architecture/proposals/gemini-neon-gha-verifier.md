# RFC 0001 第二阶段 — GitHub Actions 独立验证器工作流设计（单 Job / 零密钥，严格对齐 `gha-verifier/v1`）

| 项 | 值 |
| --- | --- |
| 对齐基线 | **PR #9 最终契约** `contracts/gha-verifier-v1/` 与 `proposals/gha-verifier-alignment.md` @ `e2d5916`（`schema_version`: **`gha-verifier/v1`**） |
| 提案作者 | `declared_model`: Gemini 4 Neon / `github_actor`: `ETC233233` / `runtime`: Antigravity IDE Agent / `session_reference`: `f8cb84b2-57f8-4450-9186-62f892dbf443` |
| 核心变更 | 彻底重写为**单 Job (`verify`)、零 Secrets、无 `attest` Job、无 `envelope.json` 生成**；签名与 `envelope.json` 封装完全收回本地控制面 Verifier 服务 |
| 范围约束 | 仅限设计文档；未修改生产代码、未修改 RFC 正文、未修改 PR #9 文件、未自行合并、未关闭任何 Blocker |

---

## 1. 严格对齐的唯一接口契约（`gha-verifier/v1` @ `e2d5916`）

| 契约项 | 唯一规范值 |
| --- | --- |
| Workflow 文件路径 | **`.github/workflows/meow-verify.yml`**（仅存在于受信任 ref，如 `refs/heads/trusted`） |
| Dispatch `ref` | 受信任 ref，其 commit SHA 记为 `trusted_sha`（即 `run.head_sha` 与 `${{ github.sha }}`；**不是**候选 SHA，也**不是**工作流文件摘要） |
| `workflow_dispatch` 输入（4 个） | `correlation_id`、`candidate_sha`、`trusted_test_sha`、`request_json`（单行 UTF-8 JSON，严格匹配 `request.schema.json`） |
| `run-name` | **`meow-verify-${{ inputs.correlation_id }}`**（控制面按 API `display_title` 精确匹配 `run.id`） |
| `concurrency` | 按 `candidate_sha` 分组（`group: meow-verify-${{ inputs.candidate_sha }}`，`cancel-in-progress: false`） |
| Job 结构 | **单 Job `verify`**；无 `attest` Job、无 `environment`、**零 Secrets** |
| 权限 | 顶层与 `verify` Job 均为 `permissions: { contents: read }`；不申请 `actions: write`、`id-token`、`packages` |
| Artifact | 固定名称 **`meow-verify-result`**（保留 30 天），内部仅含：`result.json`、`logs/<command_id>.log`、`SHA256SUMS`（**不含 `envelope.json`**） |
| `result.json` 规范 | 严格遵守 `result.schema.json`（`schema_version: "gha-verifier/v1"`，全部摘要为**裸 64 位小写 hex**，不带 `sha256:` 前缀；不新增 `github_provenance`、`isolation_level`、`gate_eligible`、`protected_path_changes`、`candidate_self_runs` 等自造字段） |
| 签名与 `envelope.json` | **GHA 侧完全不接触签名密钥、不生成 `envelope.json`**；由本地控制面 Verifier 服务拉取 `meow-verify-result`、执行 C1–C13 交叉校验后，在父进程对 `canon(result_obj)` 签名生成 `envelope.json`（阶段一 `hmac-sha256`，阶段二 Owner 批准 `cryptography` 后升级 `ed25519`） |
| 日志与大小限制 | 路径 `logs/<command_id>.log`，先脱敏（屏蔽 `Bearer`/`ghp_`/`github_pat_`/`sk-`/`AIza` 等模式）再算 `log_digest`；单文件 `≤ 5 MiB`，整包 `≤ 20 MiB`，超限截断并在 `summary.notes` 标记 |
| 退出码一致性（C13） | 全部命令 `exit_code == 0` 且网络隔离生效 → `summary.result = "passed"`，Job 退出 `0`；任一命令非零 → `summary.result = "failed"`，Job 退出非零（`1`）；基础设施或网络隔离失败 → `summary.result = "inconclusive"` 并在 `summary.notes` 说明原因，Job 退出非零（`1`），**绝不输出 `passed`** |

---

## 2. 单 Job 执行流：凭据清理、测试叠加与隔离边界

`verify` Job 运行在 `ubuntu-latest`（GitHub-hosted 一次性 VM），严格划分为 **受控准备阶段（`runner` 用户）** 与 **降权执行阶段（`sandbox` 用户）**，两阶段物理隔离：

### 2.1 Step 1：受控准备与凭据清理（`runner` 用户，零候选代码执行）

1. **受控检出**：`actions/checkout@v4` 检出受信任 ref 至 `trusted-base/`，设置 `persist-credentials: false`、`submodules: false`、`lfs: false`、`fetch-depth: 1`。
2. **输入强校验**：`trusted-base/verifier/prepare_tree.py` 通过 `env:` 读取 4 个输入（禁止 `${{ inputs.* }}` 直接插值进 shell）：
   * 严格按 `request.schema.json` 校验 `request_json`，计算 `request_digest = sha256(canon(request_obj)).hexdigest()`（裸 64 hex）；
   * 强校验短输入 `correlation_id`、`candidate_sha`、`trusted_test_sha` 与 `request_json` 内同名字段完全一致，校验 `repository.full_name` 与 `repository.id` 匹配当前仓库；
   * 校验受信任基线的 `command_registry.json` 规范化 `sha256 == request.registry_hash`，校验 `request.command_ids` 与 `command_set_id` 展开结果及顺序完全一致。
3. **单命令一次性 Fetch 与凭据零残留**：
   * 在临时裸仓/工作仓内通过单条命令 `git -c http.https://github.com/.extraheader="AUTHORIZATION: basic <base64(x-access-token:github.token)>" -c core.hooksPath=/dev/null -c core.symlinks=false fetch --no-tags origin <base_sha> <candidate_sha> <trusted_test_sha>` 拉取同仓库对象；
   * 凭据**不写入 `.git/config`、不落 `.git-credentials`、不常驻全局 `env`**；拉取完毕后强制执行断言：`git config --local --list` 中不含任何 `http.` 或 `credential.` 配置项；
   * 校验 `candidate_sha` 合法（祖先关系检查）并计算 `candidate.tree_sha = git rev-parse <candidate_sha>^{tree}`。
4. **构建叠加测试树（按 `request.test_overlay`）**：
   * 将 `candidate_sha` 树导出至 `/tmp/meow-work`（直接删除 `/tmp/meow-work/.git`，不留 Git 元数据给候选进程）；
   * 校验 `test_overlay.source_path` 与 `test_overlay.target_path` 为合法相对路径（无 `..` 逃逸、非绝对路径）；
   * 用 `trusted_test_sha` 中 `test_overlay.source_path` 的受控文件强制覆盖 `/tmp/meow-work/<target_path>`，通过独立临时 Git 索引 `git write-tree` 计算并记录 `test_tree.sha = actual_test_tree_sha`、`test_tree.source = "trusted_overlay"`；
   * 受保护路径的完整性判定交由控制面通过 GitHub Compare API 独立完成，工作流不读取候选侧 spec，也不在工作流内做门禁判分。

### 2.2 Step 2：降权离线执行与产物打包（`sandbox` 用户，零凭据）

1. **权限与目录隔离**：
   * 创建无特权用户 `sandbox`（`sudo useradd -M -s /usr/sbin/nologin sandbox`）；
   * `/home/runner/meow-out` 与 `/home/runner/meow-meta` 归属 `runner` 且 `chmod 700`（`sandbox` 物理不可读写，防止恶意候选代码覆写 `result.json`）；
   * `/tmp/meow-work` 设为只读（`chmod -R a-w /tmp/meow-work`），仅向 `sandbox` 提供独立可写 `/tmp/sandbox-tmp`（`TMPDIR` / `HOME`）。
2. **网络隔离门禁（`unshare -n`）**：
   * 执行前探针检查 `sudo unshare -n true`：
     * 若失败 → **立即中止候选命令执行**，输出 `summary.result = "inconclusive"`、`summary.notes = ["network_isolation_unavailable: unshare -n failed"]`、`gate_eligible_candidate = false`，写完 `result.json` 与 `SHA256SUMS` 后以退出码 `1` 结束（绝不输出 `passed`）；
     * 若成功 → 每条命令按 `request.command_ids` 顺序通过 `sudo unshare -n -- sudo -u sandbox env -i PATH=... TMPDIR=/tmp/sandbox-tmp HOME=/tmp/sandbox-tmp timeout --kill-after=10s <timeout> <argv...>` 执行。
3. **产物生成（严格匹配 `result.schema.json`）**：
   * 逐条命令脱敏并截断日志（`≤ 5 MiB`）写入 `/home/runner/meow-out/logs/<command_id>.log`，计算裸 64 hex `log_digest` 与 `argv_digest`，解析 `test_counts {passed, failed, skipped, errors}`；
   * 生成 canonical 单行 UTF-8 `result.json`（严格只包含 `result.schema.json` 定义的字段；`artifacts[]` 仅列先于 `result.json` 生成的 `logs/<command_id>.log`）；
   * 生成 `SHA256SUMS`（覆盖 `result.json` 与全部 `logs/<command_id>.log`）；
   * 无论 `verify` 结果是 `passed`、`failed` 还是 `inconclusive`，只要未取消（`if: ${{ !cancelled() }}`），Step 3 均上传固定名称 Artifact **`meow-verify-result`**；Step 2 按 C13 语义返回对应退出码（`passed` 返回 `0`，`failed`/`inconclusive` 返回 `1`）。

---

## 3. 可照此实现的单 Job 工作流蓝图（`.github/workflows/meow-verify.yml`）

> 本蓝图严格遵循 `gha-verifier/v1`（单 Job `verify`、零 Secrets、无 `attest`、无 `envelope.json`、固定 Artifact `meow-verify-result`），供 P2 实施，本轮不写入生产 `.github/workflows/`。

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

permissions:
  contents: read

concurrency:
  group: "meow-verify-${{ inputs.candidate_sha }}"
  cancel-in-progress: false

jobs:
  verify:
    runs-on: ubuntu-latest
    timeout-minutes: 20
    permissions:
      contents: read
    steps:
      - name: Checkout trusted verifier baseline (no persisted credentials)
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

      - name: Step 1 — Validate request, fetch by SHA, overlay trusted tests & scrub credentials
        env:
          INPUT_CORRELATION_ID: ${{ inputs.correlation_id }}
          INPUT_CANDIDATE_SHA: ${{ inputs.candidate_sha }}
          INPUT_TRUSTED_TEST_SHA: ${{ inputs.trusted_test_sha }}
          INPUT_REQUEST_JSON: ${{ inputs.request_json }}
          FETCH_TOKEN: ${{ github.token }}
          GHA_REPO: ${{ github.repository }}
          GHA_REPO_ID: ${{ github.repository_id }}
          GHA_DISPATCH_REF: ${{ github.ref }}
          GHA_DISPATCH_SHA: ${{ github.sha }}
        run: |
          mkdir -p /home/runner/meow-meta
          chmod 700 /home/runner/meow-meta
          python -B trusted-base/verifier/prepare_tree.py \
            --trusted-dir "$GITHUB_WORKSPACE/trusted-base" \
            --work-dir /tmp/meow-work \
            --meta-out /home/runner/meow-meta/prepared.json
        # 注：FETCH_TOKEN 仅存在于本 step；prepare_tree.py 单命令 git -c http.extraheader 拉取后
        # 断言 git config --local 无 http/credential 项，并删除 /tmp/meow-work/.git。

      - name: Step 2 — Run registered commands in unprivileged offline sandbox & write result.json
        env:
          GHA_RUN_ID: ${{ github.run_id }}
          GHA_RUN_ATTEMPT: ${{ github.run_attempt }}
          GHA_WORKFLOW_NAME: ${{ github.workflow }}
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
        # 注：run_commands.py 无论 passed/failed/inconclusive 均先落盘 canonical result.json、
        # logs/<command_id>.log 与 SHA256SUMS，再按 C13 返回退出码（passed=0，其余=1）。

      - name: Step 3 — Upload fixed artifact meow-verify-result
        if: ${{ !cancelled() }}
        uses: actions/upload-artifact@v4
        with:
          name: meow-verify-result
          path: /home/runner/meow-out
          if-no-files-found: error
          retention-days: 30
```

---

## 4. 控制面 Pull-First 回传与签名衔接（简要边界）

* 本地控制面（`127.0.0.1`）发起 `workflow_dispatch`（`ref: trusted`）→ 轮询 `GET /actions/workflows/meow-verify.yml/runs?event=workflow_dispatch` 按 `display_title == meow-verify-<correlation_id>` 绑定 `ci_runs` → 完成后下载 `meow-verify-result`（解压校验总包 `≤ 20 MiB` 与 `SHA256SUMS`）→ 独立执行 C1–C13 交叉校验（含 C4 `run.head_sha == trusted_sha`、C5 自算工作流文件 sha256、C6 Git Commits API 核对 `candidate.tree_sha`、C13 退出码一致性）→ 校验通过后由控制面 Verifier 服务父进程对 `canon(result_obj)` 签名生成 `envelope.json` 并落库。

---

## 5. 剩余未解决问题清单（已删除所有已解决项）

> 已解决并移除的旧项：`run.head_sha` 与 `candidate_sha` 混淆（C4/C6 已修正）、`attest` Job 失败链路与 Environment Secret 审批阻塞（已随取消 `attest` 与零密钥架构彻底消除）、`README.md:30` `canon()` 缺逗号语法错误（PR #9 `e2d5916` 已修复）、`envelope.schema.json` `alg` 扩展（PR #9 `e2d5916` 已支持 `hmac-sha256` / `ed25519`）。

以下仅列**当前仍未解决**的 6 项问题：

| ID | 对应 DeepSeek ID | 剩余问题 | 影响 | 归属 |
| --- | --- | --- | --- | --- |
| **R-01** | `U1` | `sudo unshare -n` 在 `ubuntu-latest` 上是否可用尚未实测 | 不可用时按契约只能输出 `inconclusive`，无法满足离线门禁 | Neon（scratch 仓库实测） |
| **R-02** | `U2` | 私有仓库 GitHub Actions 免费额度与计费策略未确认 | 决定闭环能否长期运行在私有仓库 | Owner |
| **R-03** | `U3 / U4 / U5` | 3 项 GitHub 平台边界尚未在私有 scratch 仓库实测：`request_json` 长度上限、`run-name` 在 `display_title` 的可见性、`github.token`（`contents: read`）能否按裸 SHA fetch 同仓库候选提交 | 决定是否需改走临时候选分支 ref 或 `repository_dispatch` | Neon（scratch 仓库实测） |
| **R-04** | `U10` | `result.schema.json` 将 `run.workflow_id` 与 `environment.runner_group` 设为非空必填，但 GitHub Actions job 内建上下文不直接暴露数字 `workflow_id`（`${{ github.workflow }}` 是名称）与 `runner_group` | 工作流按 Schema 产出时两字段无法直接从内建上下文取得真实值 | DeepSeek（建议改为可选，由控制面从 API 落库）或 Neon 按约定转字符串 |
| **R-05** | — | `contracts/gha-verifier-v1/fixtures/result.example.json:80-90` 仍将 `result.json` 与 `envelope.json` 列入 `result.json.artifacts[]`（在 `envelope.json` 已移出 Artifact 且 `result.json` 不可自指自身 SHA-256 的前提下存在矛盾） | Fixture 与实际单 Job 产出不一致 | DeepSeek（同步更新 `result.example.json` 仅列 `logs/`） |
| **R-06** | `U6 / U7 / U8 / U9` | 控制面本机 HMAC 密钥保管方案（`U6`）、阶段二 `cryptography`/Ed25519 审批（`U7`）、`base_sha` 复现区分度检查延后至 v2 或二次独立请求（`U8`）、Compare API 分页上限对受保护路径检查的影响（`U9`） | 控制面安全加固与 v2 演进 | DeepSeek / Owner / GPT v0.3 |
