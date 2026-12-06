# Issue #11 P1 — 官方额度与用量来源只读调查报告

| 项 | 值 |
| --- | --- |
| 调查范围 | Gemini / Antigravity、OpenAI / ChatGPT、Anthropic / Claude、DeepSeek 钱包 |
| 调查约束 | 仅依据官方文档与公开 API；未读取/复用任何浏览器 Cookie 或会话令牌；未逆向未公开接口；未调用任何模型推理 |
| 原则声明 | **无官方可用来源即明确标为 `UNAVAILABLE` / `UNSUPPORTED`，严禁用本地估算值冒充真实余额** |
| 状态 | **仅调查，未接采集器**（只读调研文档；真实采集器均尚未接入，生产门禁保持 fail-closed） |

---

## 1. 总览矩阵

| Provider / 账户形态 | 官方来源 URL / 公开端点 | 认证方式 | 可读字段 | 刷新与有效期特性 | 条款与合规限制 | 结论 |
| --- | --- | --- | --- | --- | --- | --- |
| **DeepSeek API 平台钱包** | https://api-docs.deepseek.com/api/get-user-balance <br>`GET https://api.deepseek.com/user/balance` | `Authorization: Bearer <DEEPSEEK_API_KEY>`（标准 API Key） | `is_available`、`balance_infos[]`（`currency`、`total_balance`、`granted_balance`、`topped_up_balance`） | 实时查询；建议采集器 TTL `60–300s`（不超过门禁 `900s`） | 仅限 DeepSeek API 平台账户余额；需遵守标准 API 速率限制，密钥仅存服务端受控采集器 | **`SUPPORTED`**（唯一可直接读取真实剩余余额的公开 API） |
| **OpenAI Developer Platform（API 组织）** | https://platform.openai.com/docs/api-reference/usage <br>`GET https://api.openai.com/v1/organization/usage/completions`<br>`GET https://api.openai.com/v1/organization/costs` | `Authorization: Bearer <OPENAI_ADMIN_KEY>`（必须为 Organization Admin Key，带 `api.usage.read` 权限；普通项目 Key 返回权限不足） | 分桶时间窗口的 token 用量、按日汇总的账单费用（`bucket_width=1d`） | 历史聚合统计（非实时剩余余额），存在平台聚合延迟 | 仅能读取**历史已用/费用**，**无公开剩余预付余额端点**；若用于门禁必须结合 Owner 显式设置的月/日预算硬上限，不得虚构剩余余额 | **`READ_ONLY_OK`**（仅历史用量/费用，无剩余余额） |
| **ChatGPT Plus / Work / Codex 消费级订阅** | https://help.openai.com/ （消费级订阅无公开剩余额度 REST API，与 Developer Platform 完全隔离） | 无公开 API 凭据 | 无 | 不适用 | 严禁抓取网页、复用浏览器 Cookie/Session Token 或逆向内部接口；违反消费级 ToS | **`UNAVAILABLE` / `UNSUPPORTED`** |
| **Anthropic Platform（API 组织）** | https://docs.anthropic.com/en/api/usage-cost-api <br>新版 Beta：`GET /v1/organizations/analytics/usage`、`/cost`（需 `anthropic-beta: analytics-usage-cost-2026-08-24`）<br>旧版：`GET /v1/organizations/usage_report/messages`、`/cost_report` | Console Admin API Key（`sk-ant-admin...`，`x-api-key` 或 `Bearer`）或 OAuth `org:admin`（Enterprise 可用 `read:analytics`） | 组织级消息/token 消耗与费用报表 | 历史报表聚合，非实时剩余额度 | 仅提供**历史消耗与费用**，**无公开实时剩余额度百分比接口**；Admin Key 权限高，不得下发给 Agent 进程 | **`READ_ONLY_OK`**（仅历史用量/费用，无剩余余额） |
| **Claude.ai 消费级订阅 / Antigravity 内置 Claude** | 无公开官方 REST API | 无公开 API 凭据 | 无 | 不适用 | 严禁复用浏览器会话或逆向未公开接口 | **`UNAVAILABLE` / `UNSUPPORTED`** |
| **Gemini Developer API / Google AI Studio** | https://ai.google.dev/gemini-api/docs/rate-limits <br>https://aistudio.google.com/rate-limit （仅 Web 控制台与被动 `429 RESOURCE_EXHAUSTED`，无剩余额度 REST 端点） | Google Cloud / AI Studio 控制台人工查看（非机器可读剩余额度 API） | 控制台人工可见 RPM / TPM / RPD / 10 分钟消费限额；API 侧无机器可读剩余百分比 | 滚动 60s（RPM/TPM）、每日 PT 午夜重置（RPD） | 无公开程序化剩余额度查询端点；`models.countTokens` 免费但不返回剩余额度 | **`UNAVAILABLE`** |
| **Antigravity / Google AI Pro 消费级额度（Gemini Neon / Hydrogen）** | https://antigravity.google/docs/cli/reference/ （仅交互式 CLI `/usage` 或客户端设置页，无公开 REST/ACP 额度查询 API） | 无公开自动化 API 凭据 | 无程序化可读字段 | 不适用 | 消费级 ToS 与反自动化机制限制第三方轮询/封装消费级额度界面；严禁抓取或复用桌面 OAuth/Cookie | **`UNAVAILABLE` / `UNSUPPORTED`** |

---

## 2. 对 MeowAI Budget Gate 落地的直接工程结论

1. **当前唯一具备官方真实余额自动采集可行性的是 DeepSeek API 钱包（`SUPPORTED`）**：
   * 后续可由独立受控采集进程持只读/专用 API Key 定期调用 `GET https://api.deepseek.com/user/balance`，将 `total_balance` 写入 `balance_cny`，使用 `MEOWTEAM_COLLECTOR_SECRET` 签名写入 `quota_observations.json`（`source="collector:deepseek_wallet"`）。
2. **OpenAI API 与 Anthropic API 仅达到 `READ_ONLY_OK`（历史用量/费用）**：
   * 仅在 Owner 显式启用 API 计费模式并配置 Admin Key + 明确预算硬上限时，方可作为“已用费用观测”；**不可用其冒充 ChatGPT Plus / Claude.ai / Antigravity 消费级订阅的 5 小时/周剩余百分比**。
3. **消费级订阅池（Antigravity Gemini、Antigravity Claude/GPT、ChatGPT Plus/Codex）均无官方可自动化 API（`UNAVAILABLE` / `UNSUPPORTED`）**：
   * 严格维持 fail-closed，**绝不**通过浏览器 Cookie、内部抓包或本地估算值伪造 `status="snapshot"` 放行正式 claim；
   * 若未来 Owner 决定对消费级池采用人工核验快照，必须由 Owner 明确批准独立策略与显式风险接受，不得在代码层静默降级。

---

## 3. 未验证项

* **仅调查，未接采集器**：`GET https://api.deepseek.com/user/balance`、`GET /v1/organization/usage/completions`、`GET /v1/organizations/analytics/usage` 均仅依据公开官方文档核对，**本轮未持真实 API Key 发起任何实网 HTTP 调用**（严格遵守不碰凭据、不联网调用厂商账户的约束）。
