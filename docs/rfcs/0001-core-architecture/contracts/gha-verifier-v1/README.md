# gha-verifier/v1 契约

本目录是 DeepSeek 与 Gemini Neon 在第二阶段（GitHub Actions 独立验证器）之间的**接口契约**，设计正文见 ../proposals/github-actions-verifier-deepseek.md，双方对齐结论见 ../proposals/gha-verifier-alignment.md。

状态：草案（RFC v0.3 前）。**未在任何真实仓库运行过**：fixture 只做过本地 JSON Schema 校验与摘要复算。

## 文件

| 文件 | 用途 |
| --- | --- |
| request.schema.json | 控制面写入 workflow_dispatch 的 request 对象（装进 request_json 输入） |
| result.schema.json | 工作流产出的 result.json |
| envelope.schema.json | 控制面 Verifier 服务对 result.json canonical 字节的签名封装 |
| fixtures/request.example.json | 完整示例，可通过校验 |
| fixtures/result.example.json | 完整示例，可通过校验；其 request_digest 等于 request fixture 的 canonical sha256 |
| fixtures/envelope.example.json | 与 result fixture 自洽的签名示例（示例密钥，仅用于测试） |

## dispatch 接口（唯一版本）

workflow 文件固定为 `.github/workflows/meow-verify.yml`，只存在于受信任 ref；dispatch 的 `ref` 必须是受信任 ref（其 SHA 记为 trusted_sha）。

`trusted_sha` 语义唯一：request.trusted_sha、result.workflow.sha、run.head_sha 三者必须相等；它只用于 C4/C5，**不是候选 SHA**。候选 SHA 只来自 `candidate_sha` / request.candidate_sha，base SHA 只来自 request.base_sha。

| input | 约束 | 用途 |
| --- | --- | --- |
| correlation_id | `^[0-9a-fA-F-]{8,64}$`，一次性 | run-name 匹配、请求绑定 |
| candidate_sha | 40 hex | 与 request_json 内一致，双写便于检出表达式 |
| trusted_test_sha | 40 hex | 可信测试树出处，二次检出叠加 |
| request_json | 单行 UTF-8 JSON | 完整 request 对象；服务端逐字段校验 |

run-name 固定为 `meow-verify-${correlation_id}`；控制面按 API `display_title` 精确匹配并绑定 `run.id`。

## artifact 布局（唯一版本）

| 项 | 约定 |
| --- | --- |
| artifact 名 | `meow-verify-result`（固定，不带 correlation_id；artifact 本身按 run 隔离） |
| 内容 | `result.json`、`logs/<command_id>.log`、`SHA256SUMS` |
| 大小 | 单日志 ≤5 MiB，整包 ≤20 MiB；超限截断并在 `summary.notes` 标记 |
| envelope.json | **不在 artifact 内**：由控制面下载并交叉校验后生成，写入 Store 证据链 |

## 签名（最终结论）

**GHA 侧不持有任何签名密钥。** 签名由控制面 Verifier 服务在父进程内完成，签的是控制面校验通过的 canonical result 字节：

```text
payload_sha256 = sha256(canon(result_obj)).hexdigest()
signature_hex  = HMAC-SHA256(key, canon(result_obj)).hexdigest()
```

- 阶段一（MVP）：`alg=hmac-sha256`，key 只在 Verifier 服务进程内存/受保护配置中，轮换保留旧 key 验证窗口；
- 阶段二（Owner 批准 `cryptography` 后）：`alg=ed25519`，私钥仍只在 Verifier 服务，公钥随验收报告发布，`signature_hex` 为 128 hex；
- GHA 侧可选用 GitHub 原生 OIDC/Sigstore 产物证明作为**外部佐证**，但它不是本契约的信任根，也不替代控制面签名；
- 这样消除了「GitHub environment secret 是否需要人工审批」这一阻塞项（原 A5），工作流因此不需要任何 secrets，也不需要额外的签名 job。

verify 的判据：`key_id` 在密钥表中存在且未吊销、`payload_sha256` 等于控制面重算值、签名用对应算法复验通过。任一项失败记 `EVIDENCE_SIGNATURE_INVALID` / `EVIDENCE_DIGEST_MISMATCH`。

## canonical 规则（双方必须一致）

1. UTF-8 编码，键按 Unicode 码点升序排序（Python 的 json.dumps(sort_keys=True) 结果）；
2. 分隔符为 "," 与 ":"，无多余空白；
3. ensure_ascii=False，非 ASCII 字符原样输出；
4. 整数不加小数点，不出现 NaN/Infinity；
5. 不追加尾部换行。

Python 参考实现：

```python
def canon(obj) -> bytes:
    return json.dumps(obj, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
```

## 校验

```bash
python -m pip install jsonschema

python -m jsonschema -i repo/docs/rfcs/0001-core-architecture/contracts/gha-verifier-v1/fixtures/request.example.json \
  repo/docs/rfcs/0001-core-architecture/contracts/gha-verifier-v1/request.schema.json

python -m jsonschema -i repo/docs/rfcs/0001-core-architecture/contracts/gha-verifier-v1/fixtures/result.example.json \
  repo/docs/rfcs/0001-core-architecture/contracts/gha-verifier-v1/result.schema.json

python -m jsonschema -i repo/docs/rfcs/0001-core-architecture/contracts/gha-verifier-v1/fixtures/envelope.example.json \
  repo/docs/rfcs/0001-core-architecture/contracts/gha-verifier-v1/envelope.schema.json
```

本地已确认（Python 3 + jsonschema 4.26.0，2026-12-06；PR #9 清理后复跑）：

| 校验 | 结果 |
| --- | --- |
| request.example.json vs request.schema.json | 通过 |
| result.example.json vs result.schema.json | 通过 |
| envelope.example.json vs envelope.schema.json | 通过 |
| request canonical sha256 | 0819ee6ae7c7953b88857414c65a793ba43da723b99c5e9d7f231ae8635f7c51 |
| result canonical sha256 | fb1e8862eb45b668d16b1d980f60a3ab9edf71c01461b1889966f1b11db132fd |
| HMAC(示例密钥) | 08cea8bdac8a4ccc5e155bbe21ce22f11abacc0c8799b094c2c5f4250e238115 |

这只是契约自身的自洽性校验，**不构成对任何实现的验证**。

## 字段所有权与变更

| 内容 | 产出方 | 说明 |
| --- | --- | --- |
| request 对象 | 控制面（DeepSeek 数据模型） | 控制面签发，包含全部绑定字段 |
| workflow_dispatch 的四个输入 | 控制面 | correlation_id / candidate_sha / trusted_test_sha / request_json |
| result.json 与 logs/ | Gemini Neon 工作流 | 严格按 result.schema.json 产出，不得增删必填字段 |
| envelope.json | 控制面 Verifier 服务 | 签名对象是 result 的 canonical 字节；GHA 不接触密钥 |
| 消费、交叉校验、落库、门禁 | 控制面 | 见提案第 6 节 C1–C13 |

变更规则：新增可选字段需要双方在 PR 中确认；重命名或删除必填字段必须双签并记入 RFC v0.3；schema_version 主版本变化即不兼容。双方读取时必须忽略未知可选字段（additionalProperties=false 仅约束**产出方**，消费方解析后忽略多余键）。

## 约束提醒

- repository.id 是冻结仓库身份，控制面必须与 run.repository.id 比对，不能只比 full_name；
- **run.head_sha 是 dispatch ref（受信任 ref）的 SHA，不是候选 SHA，也不是工作流文件摘要**；候选只来自 inputs/request；
- 工作流文件内容摘要由控制面按 trusted_sha 读取文件字节自算 sha256（GitHub run 对象没有 workflow_ref/workflow_sha 字段）；
- verification_generation 绑定 attempt 的执行权轮次，旧 generation 的 result 一律 stale，不得复用；
- correlation_id 一次性，禁止复用；重试必须新 correlation_id；
- command_ids 必须与 registry 中 command_set_id 展开结果完全一致，顺序敏感；
- result.json 由可信执行器生成，候选代码只能写自己的日志，不能写 /home/runner/verifier-out；artifacts[] 只列 logs/ 与 SHA256SUMS，不得列 result.json 自身或 envelope.json。
