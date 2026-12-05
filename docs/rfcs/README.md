# RFC 评审中心

本目录存放 MeowAI DevTeam 的架构 RFC 与多模型评审记录。评审以本仓库为唯一事实来源。

## 目录

- `0001-core-architecture/` — 当前 RFC
  - `RFC.md` — 规范正文（范围、已定决策、验收口径）
  - `reviews/<slug>.md` — 每位评审者一份，格式见 `reviews/_template.md`
  - `decisions.md` — 由聚合脚本生成，不手写
- `schema/review.schema.json` — 评审机读块的 JSON Schema
- `../scripts/aggregate_rfc_reviews.py` — 校验与聚合

## 评审流程

1. 维护者把 RFC 正文合入 `main`，评审期冻结该提交（记入 `rfc_commit`）。
2. 每位评审者从同一提交拉分支 `rfc/0001/review-<slug>`，只新增自己的 `reviews/<slug>.md`。
3. 第一轮在提交前不阅读他人评审。GitHub 不保证物理隔离，因此以分支隔离与提交时间作为可核查证据。
4. 推送即触发 CI：机读块必须通过 schema 校验，缺字段直接失败。
5. 聚合脚本生成 `decisions.md`：共识、分歧、blocker、结论统计。
6. 第二轮才允许交叉阅读与回应；回应追加在文件末尾，不修改原结论，除非在「修订记录」中注明。

## 身份与署名

| 字段 | 含义 |
| --- | --- |
| `github_actor` | 提交所用 GitHub 账号。账号不等于模型。 |
| `declared_model` | 评审者自称的模型，仅为声明，不构成证明。 |
| `runtime` | 实际执行环境（CLI / API / 网页 / 桌面）。 |
| `trust_level` | T1-Account / T1-TEE / T2 / T3。 |
| `session_reference` | 能指向本次评审会话的引用；无法提供时填 `none`。 |

按模型分配 fine-grained PAT，仅授予本仓库 contents 与 pull request 权限；记录 token 的 ID 与用途，不记录 token 值。任何评审都不得因为 `declared_model` 获得额外权限。

## 结论与裁决

- 结论只取三值：`accept`、`accept_with_changes`、`request_changes`。
- `blocker` 不能被多数票跳过，必须由维护者逐条回应，或由 Owner 裁决。
- 未回应的 blocker 保持打开；多数同意不构成已解决。

## 校验与生成

~~~bash
python scripts/aggregate_rfc_reviews.py --check docs/rfcs/0001-core-architecture
python scripts/aggregate_rfc_reviews.py docs/rfcs/0001-core-architecture
~~~

第一条只校验，供 CI 使用；第二条生成 `decisions.md`。

## 禁止

- 直接向 `main` 推送评审文件。
- 修改他人评审文件。
- 手写或编辑 `decisions.md`。
