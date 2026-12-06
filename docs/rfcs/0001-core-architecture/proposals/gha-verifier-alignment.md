# GHA 验证器接口对齐（DeepSeek × Gemini Neon）

| 项 | 值 |
| --- | --- |
| 契约基线 | contracts/gha-verifier-v1/（PR #9，schema_version=gha-verifier/v1） |
| 对照方 | PR #10 proposals/gemini-neon-gha-verifier.md @ c223193 |
| 结论 | 以 DeepSeek 契约作为唯一数据接口；Neon 按第 8 节修订工作流；签名改为控制面单侧，工作流降为单 job |
| 状态 | 仅设计文档与 Schema；未修改生产代码、未改 RFC 正文、未改他人提案、未合并 |

## 1. 本轮五个结论

1. **接口只留一套**：dispatch 四个输入、run-name `meow-verify-<correlation_id>`、artifact `meow-verify-result`、`result.json` 按 result.schema.json、`envelope.json` 由控制面生成。
2. **签名权收回控制面**：GHA 不接触任何签名密钥，不需要 environment secret，也不需要 attest job；原 A5（environment 审批）阻塞项消失。工作流因此收敛为单 job `verify`。
3. **run SHA 语义纠正**：`run.head_sha` 是 dispatch ref（受信任 ref）的 SHA，既不是候选 SHA，也不是工作流文件摘要；工作流内 `${{\ github.sha }}` 同样只是 ref SHA。候选只从 inputs/request 进入。工作流内容摘要由控制面按 trusted_sha 读文件自算。
4. **工作流不判分**：v1 只负责在「候选 + 可信测试叠加树」上按 command_ids 执行并如实记录 exit_code/计数/日志摘要；pass/fail 判定与 base 复现判定都在控制面。Neon 的 `expect_base` 与 `workflow 侧 conclusion` 逻辑移出 v1。
5. **契约不新增字段**：Neon 提案里 `github_provenance`、`isolation_level`、`gate_eligible`、`protected_path_changes`、`candidate_self_runs` 都不进 result.json；前三项由控制面从 provider API 与策略计算，后两项不属权威证据。

## 2. 冲突矩阵与裁决

| # | 维度 | DeepSeek（PR #9） | Neon（PR #10） | 裁决 |
| --- | --- | --- | --- | --- |
| T1 | dispatch 输入 | 4 个：correlation_id / candidate_sha / trusted_test_sha / request_json | 10 个平铺字段 | **4 个**。其余字段全在 request_json 内；10 个输入已顶到 GitHub 上限，且每个输入都是注入面 |
| T2 | workflow 文件 | `.github/workflows/meow-verify.yml`（result schema const） | `independent-verifier.yml` | **meow-verify.yml**；Neon 改名，schema 不动 |
| T3 | run-name | `meow-verify-${correlation_id}` | `verify:<vid>:g<gen>` | **meow-verify-<correlation_id>**；correlation_id 一次性，重试换新值，天然唯一 |
| T4 | artifact | 固定 `meow-verify-result`（result.json + logs/） | `verify-raw-<vid>` → `verify-evidence-<vid>` 两段 | 单一 job，直接产出固定名 artifact；两段式随 attest job 一起取消 |
| T5 | envelope | result.json 与 envelope.json 分离，envelope 是签名封装 | 把业务字段、provenance、签名合成一个 envelope.json | **分离**。result.json 是证据载荷；envelope 是控制面签名封装 |
| T6 | 签名位置 | attest job（environment secret） | Job 2（Ed25519 + environment secret） | **控制面 Verifier 服务**，GHA 零密钥；见第 5 节 |
| T7 | run/workflow SHA | C4 写成 head_sha==candidate_sha、C6 用 run.head_commit.tree_id 比候选 | 把 `github.sha` 当 workflow_sha | 两边都错，按第 6 节改正：head_sha==trusted_sha；候选树用 git commits API 取 |
| T8 | 哈希格式 | 裸 64 hex | `sha256:<64 hex>` 前缀 | **裸 64 hex**（schema pattern 已固定），Neon 去掉前缀 |
| T9 | 评分职责 | 控制面 gate | 工作流判 passed/failed/inconclusive | **控制面判断**；工作流只记录 exit_code/计数与 infra 失败的 inconclusive |
| T10 | verification_id | 无（用 request_id/correlation_id） | 独立字段，并进 envelope | v1 线上只用 correlation_id + request_id；verification_id 是控制面库内键，由 request_id 派生，不上线 |
| T11 | 受保护测试 | test_overlay{source_path,target_path} + trusted_test_ref | spec_ref + spec.protected_paths 覆盖 | **按契约**：只做路径覆盖；受保护路径的完整性判定放控制面（compare API），工作流不读候选侧 spec |
| T12 | 隔离级别 | L0/L1/L2 | L2（hosted VM） | 统一 `L2-hosted-ci`；由控制面写入，工作流不声明 |

## 3. 统一后的线上契约

| 项 | 唯一值 |
| --- | --- |
| workflow 路径 | `.github/workflows/meow-verify.yml`，只存在于受信任 ref |
| dispatch ref | 受信任 ref；其 commit SHA 记为 trusted_sha |
| inputs | correlation_id、candidate_sha、trusted_test_sha、request_json |
| run-name | `meow-verify-${correlation_id}` |
| job | 单 job `verify`；`permissions: contents: read`；无 secrets |
| artifact | `meow-verify-result`：result.json、logs/、SHA256SUMS |
| result.json | schema_version=gha-verifier/v1，字段以 result.schema.json 为准 |
| envelope.json | 控制面生成；alg=hmac-sha256（阶段二 ed25519） |
| 证据落库 | 控制面写 verification_runs + evidence（append-only） |
| 判定 | 控制面 C1–C13 + spec criteria |

字段映射（Neon 原输入 → 契约）：

| Neon 原输入 | 契约位置 |
| --- | --- |
| task_id / attempt_id / candidate_id | request_json 同名字段 |
| verification_id | 不传；控制面用 request_id 派生 |
| verification_generation | request_json 内 |
| base_sha / candidate_sha / spec_hash / registry_hash | request_json 内（schema 为裸 hex） |
| spec_ref | 删除；v1 工作流不需要读 spec 文件 |

## 4. 可照此实现的工作流设计（蓝图，未写入仓库）

~~~yaml
name: meow-verify
run-name: meow-verify-${{ inputs.correlation_id }}

on:
  workflow_dispatch:
    inputs:
      correlation_id: { required: true, type: string }
      candidate_sha: { required: true, type: string }
      trusted_test_sha: { required: true, type: string }
      request_json: { required: true, type: string }

permissions:
  contents: read

concurrency:
  group: meow-verify-${{ inputs.candidate_sha }}
  cancel-in-progress: false

jobs:
  verify:
    runs-on: ubuntu-latest
    timeout-minutes: 15
    permissions:
      contents: read
    steps:
      - uses: actions/checkout@v4
        with:
          ref: ${{ github.sha }}
          fetch-depth: 0
          persist-credentials: false
          submodules: false
          lfs: false

      - name: Validate inputs and write request.json
        env:
          IN_CORRELATION: ${{ inputs.correlation_id }}
          IN_CANDIDATE: ${{ inputs.candidate_sha }}
          IN_TRUSTED_TEST: ${{ inputs.trusted_test_sha }}
          IN_REQUEST: ${{ inputs.request_json }}
        run: python3 verifier/check_inputs.py --out request.json

      - name: Fetch candidate and base objects (creds never persisted)
        env:
          GH_TOKEN: ${{ github.token }}
          CANDIDATE_SHA: ${{ inputs.candidate_sha }}
        run: |
          set -euo pipefail
          AUTH="AUTHORIZATION: basic $(printf 'x-access-token:%s' "$GH_TOKEN" | base64 -w0)"
          git -c http.https://github.com/.extraheader="$AUTH" fetch --no-tags --depth=1 origin "$CANDIDATE_SHA"
          git cat-file -e "$CANDIDATE_SHA^{commit}"
          # 之后不再持有凭据：检查本地配置与凭据文件
          test -z "$(git config --local --get-regexp '^(http\.|credential\.)' || true)"
          test ! -e "$HOME/.git-credentials"

      - name: Build work trees and trusted overlay
        env:
          CANDIDATE_SHA: ${{ inputs.candidate_sha }}
          BASE_SHA: ${{ inputs.base_sha }}   # 由 request.json 解析后导出
          TRUSTED_TEST_SHA: ${{ inputs.trusted_test_sha }}
        run: python3 verifier/prepare_trees.py

      - name: Execute commands in sandbox user (network isolated when available)
        run: sudo python3 verifier/run_sandboxed.py --request request.json --out /home/runner/verifier-out

      - name: Upload evidence artifact
        if: always()
        uses: actions/upload-artifact@v4
        with:
          name: meow-verify-result
          path: /home/runner/verifier-out
          if-no-files-found: warn
          retention-days: 30
~~~

实现约束（Neon 必须遵守）：

1. `base_sha` 来自 request.json 解析结果，不设独立 input；YAML 中的 `inputs.base_sha` 仅示意，实际由脚本读取 request.json。
2. 所有 `inputs.*` 一律经 `env:` 传入，再由 Python 侧按 schema 正则逐项校验；禁止直接拼进 bash。
3. 凭据只在 fetch 那一条 `git -c http.extraheader=...` 命令内有效，不写 `~/.git-credentials`、不写 local config；fetch 完成后先做断言再执行候选代码。
4. 候选执行以无特权用户 `sandbox` 进行，输出目录 `/home/runner/verifier-out` 属 `runner` 且 `chmod 700`。
5. 网络隔离：`sudo unshare -n` 成功才允许 `gate_eligible`；失败则 result 里 `summary.result=inconclusive`、`summary.notes` 加 `network_isolation_unavailable`。
6. 组装 result.json 由受信任脚本完成，禁止候选代码参与；日志先脱敏再算 digest。
7. 工作流不读候选侧的 spec 或 registry；registry 从受信任 ref 读取并核对 `registry_hash`。
8. job 失败（非零退出）与 result.summary.result=failed 必须一致；控制面 C13 校验该一致性。

## 5. 签名算法最终建议

**结论：签名只在控制面 Verifier 服务内完成，GHA 侧零密钥。**

| 项 | MVP（阶段一） | 阶段二 |
| --- | --- | --- |
| 算法 | HMAC-SHA256（Python `hmac`，无新依赖） | Ed25519（需 Owner 批准 `cryptography` 并锁版本，D10） |
| 签名对象 | 控制面校验通过的 canonical result 字节 | 同上 |
| 密钥位置 | Verifier 服务父进程内存 + 受保护配置文件 | 私钥只在该进程；公钥随报告发布 |
| GHA 接触密钥 | 否 | 否 |
| envelope.alg | `hmac-sha256`，signature_hex 64 hex | `ed25519`，128 hex |
| 轮换 | key_id 并存，旧 key 保留验证窗口 | 同左，公钥轮换需公告 |

为什么不放在 GHA：

- GitHub 侧任何密钥都要落到 environment/repo secret，私有仓库下还需审批或放宽自动化，A5 变成长期阻塞；
- attest job 虽不执行候选代码，但它运行的是同一仓库的工作流，密钥暴露面比单进程服务大；
- 控制面本来就独立拉取 run、job、artifact 并做 C1–C13，「谁签名」不影响它采信什么，它只需要为自己的观测结果留一份可验证封装；
- 需要外部可验证时，增加 GitHub OIDC/Sigstore 产物证明作为佐证，不共享我们的密钥。

验证方式：控制面重算 `payload_sha256`，按 `alg` 用对应 key 复验 `signature_hex`，再核对 `key_id` 未吊销、`signed_at` 在可接受窗口内；任何一步失败即 `EVIDENCE_SIGNATURE_INVALID`，该证据不得进入 gate。

## 6. run SHA 与 candidate SHA 的语义修正

| 名称 | 正确来源 | 常见错误 |
| --- | --- | --- |
| trusted_sha | dispatch 请求里的 `ref` 解析出的 commit SHA；等于 run.head_sha | 误当成工作流文件 SHA |
| candidate_sha | 只来自 inputs/request_json；由工作流检出后写入 result.candidate.sha | 误以为 run.head_sha 是候选 |
| workflow 内容摘要 | 控制面用 contents API 以 trusted_sha 读取 meow-verify.yml 字节，自算 sha256 | 读 run.workflow_sha（不存在）；把 `github.sha` 当文件摘要 |
| candidate tree_sha | `GET /repos/{o}/{r}/git/commits/{candidate_sha}` 的 `tree.sha`，或工作流 result 自报后交叉核对 | 用 `run.head_commit.tree_id`（那是受信任 ref 的树） |

对应修正：

- C4 改为 `run.head_sha == request.trusted_sha`；
- C5 保持「控制面自算工作流文件 sha256」；
- C6 改为「result.candidate.tree_sha == git commits API 中 candidate_sha 的 tree.sha」；
- 新增 C13：`run.conclusion` 与 `result.summary.result` 不得矛盾（failed↔failure、passed↔success、inconclusive 允许 job failure 仅当 notes 说明 infra 原因）。

## 7. 私有仓库凭据、网络隔离与 Runner 权限

- **凭据**：只用自动注入的 `github.token`（contents:read，一次性），通过 `git -c http.extraheader` 单命令传入；不写 config、不落 `.git-credentials`、不在 `env` 常驻。fetch 后断言 `git config --local` 中无 http/credential 项，再进入候选执行阶段。
- **工作流权限**：顶层与 job 都是 `permissions: contents: read`；不申请 `actions: write`、`id-token`、`packages`。dispatch 由控制面的 App 令牌发起，工作流自身不能触发别的 run。
- **fork 与跨仓**：v1 只支持同仓库候选 ref；fork PR 直接拒绝（A8）。
- **网络**：hosted runner 默认有出网；候选执行要求 `unshare -n` 成功，否则判 inconclusive 且 `gate_eligible=false`。这不是「已实现」，是待实测门禁（U1）。
- **并发**：concurrency 以 candidate_sha 分组，防止同一候选并行跑；不同候选可并行，但控制面每任务只允许一个 open request。
- **日志**：先脱敏（Bearer/ghp_/github_pat_/sk-/AIza 等模式）再算 digest；单文件 ≤5 MiB，整包 ≤20 MiB。
- **保留期**：artifact 30 天，控制面落库后不依赖 artifact 长期存在。

## 8. Neon 对照修订清单

- [ ] 工作流文件改名为 `.github/workflows/meow-verify.yml`
- [ ] 输入裁剪为 4 个，其余字段从 request_json 读取
- [ ] run-name 改为 `meow-verify-${correlation_id}`
- [ ] 删除 attest job；签名改由控制面完成
- [ ] artifact 名固定 `meow-verify-result`；删除 verify-raw/verify-evidence 两段命名
- [ ] result.json 只保留 result.schema.json 的字段；删除 github_provenance、isolation_level、gate_eligible、protected_path_changes、candidate_self_runs
- [ ] 删除 envelope.json 生成逻辑；工作流不再接触密钥
- [ ] 哈希统一为裸 64 hex（去掉 `sha256:` 前缀）
- [ ] 删除 spec_ref 与「工作流读 spec 判分」；判定交控制面
- [ ] 把 `${{\ github.sha }}` 语义改为 dispatch ref SHA，不再当 workflow_sha
- [ ] 受保护测试只做 trusted 覆盖；受保护路径完整性由控制面 compare API 校验
- [ ] 凭据按第 7 节单命令传入并断言清理
- [ ] 网络隔离失败时输出 inconclusive + notes，不得输出 passed

## 9. 未解决问题清单

| ID | 问题 | 影响 | 归属 |
| --- | --- | --- | --- |
| U1 | `sudo unshare -n` 在 ubuntu-latest 上是否可用 | 不可用则无网络隔离，只能 inconclusive | Neon 实测 |
| U2 | 私有仓库 Actions 配额/计费 | 闭环能否长期运行 | Owner |
| U3 | request_json 输入长度上限（未实测） | 超大 spec 时可能截断 | Neon 实测 |
| U4 | run-name 引用 inputs 并在 display_title 可见 | 对账匹配方式 | Neon 实测 |
| U5 | `github.token` + contents:read 能否按 SHA fetch 同仓库对象 | 私有仓库检出路径 | Neon 实测 |
| U6 | 控制面 HMAC key 的本机保管方式（文件权限/DPAPI） | 密钥泄漏面 | DeepSeek |
| U7 | 阶段二 Ed25519 依赖批准 | 长期签名强度 | Owner |
| U8 | base 复现（bug 必须先在 base 失败）不在 v1 | 无法检出「测试无区分度」 | 契约 v2 讨论 |
| U9 | 受保护路径完整性依赖 compare API 分页上限 | 超大 diff 可能漏检 | DeepSeek |
| U10 | result.run.workflow_id 是字符串、GitHub 给整数 | 需工作流侧转换 | Neon |

## 10. 声明

- 本文档与 Schema 改动均未在真实仓库运行；L1/L2 闭环仍未执行。
- 未修改 Neon 的提案文件；第 8 节是她需要执行的修订清单。
- 未修改 RFC 正文，未合并任何 PR。
