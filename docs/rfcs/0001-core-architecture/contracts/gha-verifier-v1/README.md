# gha-verifier/v1 契约

本目录是 DeepSeek 与 Gemini Neon 在第二阶段（GitHub Actions 独立验证器）之间的**接口契约**，设计正文见 ../proposals/github-actions-verifier-deepseek.md。

状态：草案（RFC v0.3 前）。**未在任何真实仓库运行过**：fixture 只做过本地 JSON Schema 校验与摘要复算。

## 文件

| 文件 | 用途 |
| --- | --- |
| request.schema.json | 控制面写入 workflow_dispatch 的 request 对象（装进 request_json 输入） |
| result.schema.json | 工作流产出的 result.json |
| envelope.schema.json | 工作流产出的 envelope.json，签名对象是 result.json 的 canonical 字节 |
| fixtures/request.example.json | 完整示例，可通过校验 |
| fixtures/result.example.json | 完整示例，可通过校验；其 request_digest 等于 request fixture 的 canonical sha256 |
| fixtures/envelope.example.json | 与 result fixture 自洽的签名示例（示例密钥，仅用于测试） |

## canonical 规则（双方必须一致）

1. UTF-8 编码，键按 Unicode 码点升序排序（Python 的 json.dumps(sort_keys=True) 结果）；
2. 分隔符为 "," 与 ":"，无多余空白；
3. ensure_ascii=False，非 ASCII 字符原样输出；
4. 整数不加小数点，不出现 NaN/Infinity；
5. 不追加尾部换行。

Python 参考实现：

~~~python
def canon(obj) -> bytes:
    return json.dumps(obj, sort_keys=True, separators=(",", ":") ensure_ascii=False).encode("utf-8")
~~~

## 签名

~~~text
payload_sha256 = sha256(canon(result_obj)).hexdigest()
signature_hex  = HMAC-SHA256(key, canon(result_obj)).hexdigest()
~~~

- 签名在 attest job 内完成，该 job **不检出候选代码、不执行候选代码**；
- key 只来自 environment secret，不出现在日志与 artifact 中；
- key_id 必须能在控制面密钥表里查到且未吊销；轮换期间旧 key 保留验证窗口；
- 示例 fixture 使用示例密钥 b"contract-example-key"、key_id "example-key-1"，**不是真实密钥**，仅用于验证 canonical 实现是否一致。

## 校验

~~~bash
python -m pip install jsonschema

python -m jsonschema -i docs/rfcs/0001-core-architecture/contracts/gha-verifier-v1/fixtures/request.example.json \
  docs/rfcs/0001-core-architecture/contracts/gha-verifier-v1/request.schema.json

python -m jsonschema -i docs/rfcs/0001-core-architecture/contracts/gha-verifier-v1/fixtures/result.example.json \
  docs/rfcs/0001-core-architecture/contracts/gha-verifier-v1/result.schema.json

python -m jsonschema -i docs/rfcs/0001-core-architecture/contracts/gha-verifier-v1/fixtures/envelope.example.json \
  docs/rfcs/0001-core-architecture/contracts/gha-verifier-v1/envelope.schema.json
~~~

本地已确认（Python 3.15 + jsonschema，2026-12-06）：

| 校验 | 结果 |
| --- | --- |
| request.example.json vs request.schema.json | 通过 |
| result.example.json vs result.schema.json | 通过 |
| request canonical sha256 | 845e387bebd5f085602ef5074fac9fab26bfdf36aeda06c70224540cd1af2b70 |
| result canonical sha256 | 58993f7c7998fb7523a85c12bbb3d0ba08eee0e4e7a3903c67ed08dad6760d81 |
| HMAC(示例密钥) | f5055fee3954a8563e5d3855b854ce5d8a70dcfdee2dad0f5165693edc50f4d9 |

这只是契约自身的自洽性校验，**不构成对任何实现的验证**。

## 字段所有权与变更

| 内容 | 产出方 | 说明 |
| --- | --- | --- |
| request 对象 | 控制面（DeepSeek 数据模型） | 控制面签发，包含全部绑定字段 |
| workflow_dispatch 的四个输入 | 控制面 | correlation_id / candidate_sha / trusted_test_sha / request_json |
| result.json 与 envelope.json | Gemini Neon 工作流 | 必须严格按 schema 产出，不得增删必填字段 |
| 消费、交叉校验、落库、门禁 | 控制面 | 见提案第 6 节 C1–C12 |

变更规则：新增可选字段需要双方在 PR 中确认；重命名或删除必填字段必须双签并记入 RFC v0.3；schema_version 主版本变化即不兼容。双方读取时必须忽略未知可选字段（additionalProperties=false 仅约束**产出方**，消费方解析后忽略多余键）。

## 约束提醒

- repository.id 是冻结仓库身份，控制面必须与 run.repository.id 比对，不能只比 full_name；
- verification_generation 绑定 attempt 的执行权轮次，旧 generation 的 result 一律 stale，不得复用；
- correlation_id 一次性，禁止复用；重试必须新 correlation_id；
- command_ids 必须与 registry 中 command_set_id 展开结果完全一致，顺序敏感；
- artifact 名固定为 meow-verify-result，内部固定包含 result.json、envelope.json、logs/。
