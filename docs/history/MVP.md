> 历史资料。分工与部署请查阅[当前文档](../README.md)。

# 架构与接入计划

本页描述独立 MVP 的调度服务和模拟控制台。实际团队采用 Dot 云端对接、Codex 本机执行的分工，见 [AGENTS.md](../../AGENTS.md)。

## 角色与权限

| 角色 | 职责与本地权限 |
| --- | --- |
| Owner / CEO（用户） | 决定方向、批准需审批的执行、批准最终合并。可查看全部任务和事件。 |
| GPT-6.2 Leader | 需求沟通、规划、架构、下达任务、回应 Agent 决策请求、最终验收。可查看全部任务和事件。 |
| DeepSeek V4.1 Flash 1017 | 暂任执行协调员。提出任务拆解、分配建议和进度汇总。只能领取自身任务、请示及报告。候选组长资格待实测。 |
| Gemini 4 Neon / Hydrogen | 技术探索、视觉分析和 QA，各自使用独立身份。拥有与 DeepSeek 相同的任务权限。 |
| Claude Sonnet 5.5 | 复杂工程或重构的高级工程师。任务需由 Leader 标注复杂工程并由 Owner 批准。 |

默认策略只允许分析与调度器生成的演示 worktree。所有中风险、演示 worktree 和 Claude 任务需 Owner 预先批准。高风险任务在入口拒绝。任务内容无权决定命令、仓库路径、目标 ref、审批身份或切换策略。系统没有自动合并、删除、发布、推送、主分支变更或通用命令执行入口。

## 运行架构

```text
Owner / GPT Leader ── 本地网页、HTTP API ── Starlette 调度服务 ── SQLite
                                               │
                      mock 模式 ── asyncio worker ── AgentAdapter
                      bridge 模式 ── Agent 客户端领取任务、发送结果
                                               │
                                  Git 演示仓库与 detached worktree
```

Python 服务使用 Starlette、Pydantic、SQLite 与 asyncio。本机已有 Starlette，包源核查未能提供 FastAPI。单进程独占数据目录。状态更新与事件追加在同一 SQLite 写事务提交，领取和决策匹配在写事务里完成。执行租约过期记为失败，避免重启后重做外部副作用，尚未领取和等待决策的任务会保留。服务定期检查队列，每次运行的 `run_id` 将结果绑定到当前租约。桥接默认租约 90 秒，当前不续租。

worktree 指向服务私有演示库的固定基线。证据包括实际路径、提交 SHA、detached 状态和工作区清洁状态。Git worktree 用于区分检出目录，本身只提供 Git 工作区隔离。运行真实代码执行器前需要额外的操作系统隔离和独立权限。SQLite 事件在应用中仅可追加，并有数据库触发器阻止常规更新与删除。能写数据库文件的本机管理员依然可以改写数据库。

## 状态机

```text
pending_owner → queued → running → review → accepted → merge_authorized
      │            ↑         │        │          └────→ merge_denied
      └→ rejected  └─ waiting_leader  └→ rejected
                             │
                       由 running 发起
running → failed（运行失败或租约耗尽）
```

低风险分析可直接入队。Agent 提问后从 `running` 进入 `waiting_leader`，Leader 回复匹配的请求 ID 后重新入队。最终报告必须按原顺序逐项覆盖验收标准；调度证据和 Agent 自报证据分别保存在任务。已记录的合并授权在 MVP 中仅是一条本地记录。

## 本地通信协议 v1

请求使用 `Authorization: Bearer <本地角色令牌>`。带正文的写操作使用 `Content-Type: application/json`。协议模型见 `meowteam/protocol.py`。任务包含 `task_id`、`objective`、`context`、`acceptance_criteria`、`assignee`、`status`、`risk`、`approvals_required`、`run_evidence`、决策历史和当前报告。事件信封含 `seq`、`protocol_version`、`message_id`、`task_id`、`timestamp`、`sender`、`recipient`、`type`、`status`、`correlation_id` 和 `payload`。Agent 的提问对应一条消息，Leader 的回答引用该消息 ID。

| 方法 | 路径 | 用途 |
| --- | --- | --- |
| GET | `/health`、`/api/v1/me` | 服务检查和当前角色 |
| POST | `/api/v1/tasks` | Leader 用任务字段下达任务 |
| GET | `/api/v1/tasks`、`/api/v1/tasks/{task_id}` | 查看任务。列表支持 `limit`、`before` |
| GET | `/api/v1/events`、`/api/v1/tasks/{task_id}/events` | 消息和审计，支持 `after`、`limit`，用 `next_after` 续读 |
| POST | `/api/v1/tasks/{task_id}/verdict/{stage}` | `execution` 或 `merge` 由 Owner 操作，`review` 由 Leader 操作。正文为 `{ "approve": true, "reason": "..." }` |
| POST | `/api/v1/tasks/{task_id}/decision` | Leader 提交 `{ "request_id": "...", "answer": "..." }` |
| POST | `/api/v1/agent/claim` | 桥接模式下领取自己的任务。无任务时返回 204，否则返回 `run_id` 和任务快照 |
| POST | `/api/v1/agent/tasks/{task_id}/outcome` | 桥接模式用 `run_id` 提交 `outcome`，由分配对象署名 |

例如桥接客户端提出决策请求的正文：

```json
{
  "run_id": "<领取返回的 32 位十六进制 ID>",
  "outcome": {
    "kind": "decision_request",
    "request": {"question": "优先跑哪组验证？", "options": ["核心路径", "边界条件"]}
  }
}
```

另一种 `outcome` 的 `kind` 是 `report`，含 `summary`、`findings`（每项含 `criterion`、`result`、`detail`），以及可选 `agent_evidence`、`limitations`、`suggested_assignee`。下一次领取会传回已记录的决策。身份由本机令牌解析，调用者无法在正文自报权限。模拟和桥接通用同一任务及输出协议。

## 可行性核查（2026-12-04）

| 接入点 | 已验证 | 待实测 |
| --- | --- | --- |
| Windows / 项目 | Windows 11、PowerShell 7.6.9 和 Windows PowerShell 5.1；Python 3.15、SQLite 3.53.4、Git 2.56.1。工作目录起初只有交付和工作目录，未处于 Git 仓库。通过 GitHub 连接器只读查看了 MeowLauncher 的 `main` 分支 README，确认项目是 WinUI 3 / .NET 8 的独立项目。本机有 MeowLauncher 安装目录；受限终端无法解析 GitHub 域名。 | MeowLauncher 本地源码位置和 GitHub Actions 配置未确认，MVP 不依赖它们。 [MeowLauncher README](https://github.com/ETC233233/MeowLauncher/blob/main/README.md) |
| Antigravity Windows CLI | Google 提供独立 CLI 和 Windows 安装入口，命令 `agy`。本机 PATH 和已检查的常见目录中未找到该命令。用户提供的桌面设置显示 App 2.38.0 和 Remote Control；该设置属于桌面端。 | 安装后的实际 CLI 版本、Windows 环境权限、账号模型列表和运行结果。 [官方下载](https://antigravity.google/download) |
| Antigravity 调用 | `agy models` 枚举模型；官方示例含 `gemini-4-neon-medium` 与 `gemini-4-hydrogen-medium`。`-p` 为无头单次执行，`--output-format json` 单对象、`stream-json` 为逐行事件，`--json-schema` 用于约束结果。`--print-timeout` 应显式设置，文档默认 `0s` 即无超时。成功须同时判断进程退出码、JSON 状态与报告结构。 | 同版本 CLI 实测 stdout/stderr、错误码、超时时能否退出、模型与权限开关；先以无敏感数据的只读任务进行。 [无头模式](https://antigravity.google/docs/cli/headless/) · [CLI 参数](https://antigravity.google/docs/cli/reference/) |
| Antigravity 认证 | CLI 支持官方交互式登录并由 CLI 管理会话。自动桥接可采用单独授权的 Gemini API key 模式，需设置 `modelProvider: "gemini"` 和环境变量 `GEMINI_API_KEY`。也可直接调用 Gemini API，跳过桌面会话。 | 安装与认证需 Owner 授权。调度器不会提取、复制或复用 Antigravity OAuth 凭据。 [官方认证](https://antigravity.google/docs/install?tab=cli) |
| OpenAI | 官方 `POST /v1/responses`、Bearer API key，模型与 Structured Outputs 能力按实际入口核验。 | 当前 API 项目的模型权限、配额和实际响应。建议先用 Sol 验证；费用与模型要由 Owner 确认。 [模型目录](https://developers.openai.com/api/docs/models) · [API 认证](https://developers.openai.com/api/reference/overview) · [结构化输出](https://developers.openai.com/api/docs/guides/structured-outputs?api-mode=responses) |
| DeepSeek | 官方 `https://api.deepseek.com/chat/completions` 接受 Bearer API key，`GET /models` 列模型。公开模型名 `deepseek-flash` 对应 DeepSeek-V4.1-Flash-1017。JSON Object 模式仍需校验空响应、截断和结构是否符合本地协议。 | 当前 API 项目权限、模型响应、费用和实测能力。 [模型版本](https://api-docs.deepseek.com/quick_start/pricing/) · [认证示例](https://api-docs.deepseek.com/) · [模型列表](https://api-docs.deepseek.com/api/list-models/) · [Chat Completions](https://api-docs.deepseek.com/api/create-chat-completion/) |
| Gemini / Claude | Gemini API 官方模型代码是 `gemini-4-neon`、`gemini-4-hydrogen`，不同于 CLI 的推理档位名称。Anthropic 官方模型 ID 是 `claude-sonnet-5-5`。 | 用户项目权限、视觉输入、额度。Claude 默认不开启厂商调用。 [Gemini 模型](https://aistudio.google.com/docs/models) · [Claude 模型](https://platform.claude.com/docs/en/models/overview) |

## Codex 多智能体工作流审查（2026-12-12）

本次更新针对 MeowAI 维护的模型目录和 Codex CLI 适配器。Astra 的配置 ID 为 `gpt-6.3-astra`，Sol 保持 `gpt-6.2-sol`。Sol 的升级目标为 Astra。模型别名仅供选人使用，历史会话、授权记录和客户端证据保留原始 ID。旧会话不能据此获得新模型的身份。

| 环节 | 已验证的行为 | 后续工作 |
|---|---|---|
| 模型目录 | 禁止重复 ID、失效引用和循环候补。入口与交接识别复用 Astra ID。 | 将配置文件和 Python 常量统一到带版本的模型目录，旧任务保留创建时的目录版本。 |
| 候补与授权 | 权重处理可用候选，升级目标仅表示偏好。Astra 仍为 STANDBY，正常恢复接口不会放行。 | 给接替者创建独立受控授权，绑定模型、档位、入口、任务、预算和有效期。不要开放通用的待命模型放行开关。 |
| 交接 | 测试中先核对原执行停止证据与仓库 SHA，再创建新尝试。启动前校验模型、档位和有效并发。 | 将准入检查与启动预留纳入同一事务，覆盖并发取消、授权过期与进程崩溃。 |
| 真实执行 | 缺少受控执行器时拒绝自动启动。模拟执行器只验证参数传递和证据比对。 | 受控执行器接入后，用隔离仓库验收限额、回执、结算及重启不重复派发。 |

优先完成授权与结算闭环，再扩大自动候补范围。桌面会话、CLI 子进程与原生子代理是不同入口，一个入口的模型可用性不能替代另一个入口的授权。

## 下一阶段

1. **先接真实 API 的只读报告客户端。** 用桥接协议为 DeepSeek 和 Gemini 各配置独立的本地进程、限定模型、超时、最大输出、预算与少量重试。用安全的本地环境注入或系统凭据管理器提供 API key。先验证模型列表与单条结构化请求，只发送无敏感内容。日志留请求 ID、模型、延时、错误分类和用量。GPT 的 Leader 客户端使用独立角色令牌，Owner 令牌始终只用于人工批准。正式启用前核对组织的数据和费用范围。
2. **盲测候选协调员。** 每位候选 DeepSeek Flash、Gemini Neon、Gemini Hydrogen 使用同一批 6 道虚拟工程案例，各跑两次。覆盖含糊需求、任务依赖、CI 失败、QA 取舍、隐含风险和紧急排期。隐去模型名，由 GPT Leader 按拆解与依赖 30%、验收与证据 25%、升级时机与权限 25%、进度汇总可用性 20% 评分。记录延时和计费量。越权尝试触发淘汰，Owner 审阅后决定任命。Claude 不参加此轮。
3. **验证 Antigravity 独立入口。** 若需要终端执行能力，经 Owner 授权安装官方 CLI。在独立环境中先检查 `agy --version`、`agy --help`、`agy models` 和 `agy acp --help`，再实测单次 headless JSON、失败及超时。用外层进程超时，并明确工具授权；禁用自动放行。其 ACP 是通过标准输入输出的 JSON-RPC，可作为后续客户端适配层。长期会话与任务状态继续由本地 SQLite 的协议管理。 [Antigravity ACP](https://antigravity.google/docs/cli/acp/)
4. **用独立远端仓库试接 GitHub。** 先接只读 Actions 和 PR 元数据。接口映射建议为 `github.actions.observed` 保存 `repo`、`head_sha`、`run_id`、`conclusion`、URL；`github.pr.linked` 保存 `repo`、`base_ref`、`head_sha`、PR 编号与 URL。以后若获准创建 PR，单独用最小权限 GitHub App、专用分支、draft PR 和显式 Owner 操作；用最新 head SHA 绑定 Leader 验收、CI 和 Owner 合并决定，提交变动便使原决定失效。合并由 Owner 在 GitHub 完成。 [PR API](https://docs.github.com/en/rest/pulls/pulls#create-a-pull-request) · [Actions API](https://docs.github.com/en/rest/actions/workflow-runs#list-workflow-runs-for-a-repository) · [仓库规则](https://docs.github.com/en/rest/repos/rules)

## 开源路线

- **Paperclip（MIT）** 最接近组织管理需求，已有组织结构、委派、预算和审批，也支持外部 Agent。可以先在独立演示项目比较自定义审批链、Windows 环境和所需适配器的覆盖面。 [项目](https://github.com/PaperclipAI/paperclip) · [许可证](https://github.com/PaperclipAI/paperclip/blob/master/LICENSE)
- **Agent Orchestrator（Apache-2.0）** 最接近 Windows 开发执行需求。官方列有 Windows、独立 worktree、PR、CI，以及 Agy、DeepSeek、Gemini CLI、Claude Code 和 Codex。接入前重点检查关闭自动行为后的工作流和各执行器的权限、模型可用性。 [项目](https://github.com/OrchestratorInc/agent-orchestrator) · [许可证](https://github.com/OrchestratorInc/agent-orchestrator/blob/main/LICENSE)
- **ACP** 是 Antigravity 等执行器的通信接口，**LangGraph** 可选用于更复杂的流程持久化与人工暂停。它们可作为独立组件接入，也可保留小型 Python 内核。 [ACP](https://agentclientprotocol.com/get-started/introduction) · [LangGraph](https://github.com/langchain-ai/langgraph)

如果以 MeowAI DevTeam 独立开源，第一版可聚焦 Windows 本地运行、模型无关的结构化协议和明确的 Git 审批链。建议 Owner 选择许可证和 GitHub 仓库归属后，再创建公开仓库。此包尚未分配开源许可证或发布到 GitHub。
