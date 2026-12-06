# MeowAI DevTeam

实际团队采用 **Dot 云端对接与协调，Codex 和其他 Agent 在本机执行** 的分工。你是 Owner / CEO，当前协作约定见 [AGENTS.md](AGENTS.md)。

平台模式下，成员可通过 MCP 直接领取任务、请示和提交报告。见 [插件接入与启动](PLUGINS.md)。

本地模拟调度器适用于 Windows，会保存任务、报告、决策、审批和运行证据。它可在无需模型 API 密钥的情况下演练流程。下文的 GPT Leader 入口是模拟控制台的角色设置。

## Windows 快速体验

需要 Python 3.11 或更新版本。演示工作区还需要 Git。进入本目录，在 PowerShell 里运行：

```powershell
.\Start-MeowAI.ps1
```

如果缺少 Python 依赖，联网后执行 `.Start-MeowAI.ps1 -InstallDependencies`，它会在项目里的 `.venv` 安装依赖。也可运行 `python -m pip install -r requirements.txt` 后用 `python -m meowteam` 启动。配置样例默认是 `mock`。用 `-Config .\config.example.json` 显式指定配置，用 `-Port 8766` 更换端口。

如当前 PowerShell 执行策略阻止 `.ps1`，可以从同一目录运行 `.Start-MeowAI.cmd`。此入口使用 Python 参数，例如 `.Start-MeowAI.cmd --config config.example.json --port 8766`，依赖请先按上文安装。

1. 打开 [本地控制台](http://127.0.0.1:8765/)。首次启动后，服务会在 `.meowteam/roles.local.json` 生成独立的本地角色令牌。只在本机使用，别把文件提交到 Git 或把令牌发到聊天。
2. 用 `leader` 令牌登录，点击“填入演示任务”，再创建任务。演示选择 DeepSeek，使用独立 Git 工作区，并要求模拟 Agent 主动请求决策。
3. 切换到 `owner` 角色，选择刚创建的任务并批准执行。调度器创建独立工作区，随后 Agent 发出决策请求。
4. 切回 `leader` 回答请求，等待结构化报告，再对照验收条件记录验收决定。模拟报告会标记验证结果为提议，验收按钮演示的是审批链路。
5. Owner 可在 Leader 验收后记录合并授权。本地演示没有远端 PR，授权记录不会执行合并。

角色令牌标识调用者的权限。模拟阶段用 Leader 令牌手动扮演 GPT Leader，程序还未连接到当前 Codex 聊天或 GPT API。Owner 与 Leader 都能通过控制台查看审计记录；每个 Agent 只看到分配给自己的任务和相关事件。服务默认仅监听 `127.0.0.1`，关闭用 Ctrl+C。启动时可用 `-DataDir` 指定独立的数据目录。Windows 文件访问权限由该目录的 ACL 管理；请使用仅当前用户可访问的目录。

## 模式

| 模式 | 使用方式 |
| --- | --- |
| `mock` | 默认。调度器从 SQLite 队列自动领取任务，角色化模拟适配器生成报告或请求决策。无外部网络调用。 |
| `bridge` | 将样例复制成 `config.local.json`，把 `mode` 设为 `bridge`，通过 `-Config` 启动。外部本地客户端用自己的 Agent 令牌领取任务、提交报告或发起决策。服务不会自行运行外部客户端或调用厂商 API。 |

用 `-DataDir` 给两种模式使用不同的数据目录，可独立演练。协议、端点、权限、GitHub 接口设计和候选组长对比载于[架构与接入计划](ARCHITECTURE.md)。

## 服务端 Budget Gate（Issue #11）

* **门禁代码已接入，真实采集器尚未接入**：正式队列领取路径（`POST /api/v1/agent/claim` / `Store.claim`）已接入 fail-closed 服务端 Budget Gate，但**真实外部额度采集器与真实模型 Provider 均尚未接入（`NOT_CONNECTED`）**，不得将门禁代码接入视为真实额度已接通。
* **签名密钥注入（`MEOWTEAM_COLLECTOR_SECRET`）**：启动入口 `python -m meowteam` 从环境变量 `MEOWTEAM_COLLECTOR_SECRET` 读取受控采集器 HMAC 验签密钥（要求至少 16 字节纯 ASCII、无首尾空白；绝不写入仓库、样例配置或日志）。环境变量缺失、为空或无效时保持 fail-closed（`QUOTA_UNVERIFIED`），绝不降级为无签名放行。
* **默认策略**：`gemini-hydrogen` 服务端暂停、`codex` 默认禁用、`claude` 需 Owner 逐单一次性审批、`gpt` 无 Owner 确认的 `account_bindings` 证据时 fail-closed 拒绝、`deepseek` 仅可创建充值提醒。
* **计账口径说明**：当前 `Store.complete()` 不接收真实厂商 token/费用回报，真实模型 Provider 仍为 **`NOT_CONNECTED`**；因此 `budget.sqlite3` 与 `GET /api/v1/budget` 中的 `committed` 均为**按预留估算值记账（`estimated_reservation_units`）**，不可视作真实 token 或金额消耗。

## 运行测试

```powershell
python -m pip install -r requirements-dev.txt
python -B -m unittest discover -s tests -v
```

测试覆盖审批顺序、角色越权、工作区创建、消息相关性、桥接决策往返、并发领取、运行租约、审计保护和重启持久性。Git 不可用时会跳过 worktree 流程测试。


## 本机派单台试点

见 [`platform-pilot/使用说明.md`](platform-pilot/使用说明.md)。仓库不含运行数据、账户凭据、实际会话绑定或报告。默认是本机演练；真实 Neon 仅通过独立配置的隔离桥，尚不代表全厂商实时额度或任意真实会话接入。
