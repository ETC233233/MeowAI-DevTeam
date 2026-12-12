# Agent 插件接入

MeowAI 的 Windows 服务保存任务、请示、审计和结构化报告。Dot 是团队协调入口，Codex、DeepSeek Harness、Antigravity 的 Gemini 和 Claude 是任务执行成员。各 Agent 通过 MCP 工具直接与平台交换结果，平台通过现有的角色、状态机和审批规则验证每项操作。

## 8770 会话舱 MCP

工作台的「MCP 接入」生成 stdio 配置，入口是 `python -m meowteam.v1.mcp_v1`。MCP 工具依赖 `requirements-mcp.txt`。用 Owner 凭据通过 `POST /api/v1/cockpit/mcp/bindings` 为每个客户端、模型、会话签发独立短期凭据，替换配置中的示例会话与 `MEOW_COCKPIT_TOKEN`。也可通过 `--token-file` 让 MCP 进程从本机私有文件读取凭据。服务只保存凭据哈希。先用 MCP `initialize` 和 `tools/list` 验证连接，心跳、消息租约和 ACK 可独立于模型调用执行。

恢复现有工作台时，从同一个仓库运行：

```powershell
python -B -m meowteam.unified --state-dir <state-dir> --bootstrap-dir <bootstrap-dir> --v1-db <existing-db> --owner-token-file <owner-token-file>
```

传入现有的绝对路径，沿用部署的 `MEOW_HUB_NEON_DATA_DIR` 和 `MEOW_HUB_DEEPSEEK_DATA_DIR`。升级前用 SQLite 一致性备份保存原库。schema 7 添加可空的回执关联列，已有消息保留原样。只有后续新建的回复具备确定的接收记录关联。

## 启动旧版任务桥

在本项目目录运行：

```powershell
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements-mcp.txt
.\Start-MeowAI.ps1 -DevServer -Config config.plugin.json
```

已经有 `.venv` 时可复用。任务服务默认监听 `127.0.0.1:8765`。第一次启动在 `.meowteam/roles.local.json` 生成平台角色令牌。每个 MCP 进程只注入自己的令牌，环境变量名为 `MEOWTEAM_MCP_TOKEN`。令牌由部署者保存在本机的凭据管理器或受保护的私有配置中，公开模板里保持空白。平台令牌只用于 MeowAI，厂商模型凭据仍由原应用管理。旧数据目录的令牌不变，首次升级会补发一个独立的 `codex` 令牌。

任一支持 MCP stdio 的客户端都可以使用同一入口，配置时把 Python 和启动文件替换为本项目的实际绝对路径：

```text
python.exe -B C:/path/to/MeowAI-DevTeam/Mcp-MeowAI.py --role codex
```

将 `--role` 分别设置为 `codex`、`deepseek`、`gemini-neon`、`gemini-hydrogen`、`claude` 或 `leader`。非默认端口用 `--port`。启动工具进程时注入相应角色的令牌。协调角色 `leader` 供 Dot 的专用接入使用，Owner 继续通过受控的本地入口执行关键审批。MCP 不提供 Owner 工具，也不会把报告内容解释成系统命令。

## 原生客户端配置

### Codex

在独立 Codex 工作项目的 MCP 配置中加入 stdio 服务器。以下 TOML 使用角色专用令牌环境变量，由运行这个 Codex 客户端的环境提供：

```toml
[mcp_servers.meowai_codex]
command = "C:/path/to/MeowAI-DevTeam/.venv/Scripts/python.exe"
args = ["-B", "C:/path/to/MeowAI-DevTeam/Mcp-MeowAI.py", "--role", "codex"]
env_vars = ["MEOWTEAM_MCP_TOKEN"]
```

[Codex MCP 配置](https://learn.chatgpt.com/docs/extend/mcp?surface=cli)

### DeepSeek Harness

向选定 Harness profile 的 Cordis overlay 加入以下条目。配置引用的是 Harness 内部保存的**平台成员令牌**，请使用自己创建的凭据条目名。保持现在能正常使用的桌面模型配置。

```yaml
- insert:
    - id: meowai-team
      name: '@deepseek-ai/dsh-mcp-client'
      config:
        serverName: meowai-team
        transport: stdio
        command: 'C:/path/to/MeowAI-DevTeam/.venv/Scripts/python.exe'
        args: ['-B', 'C:/path/to/MeowAI-DevTeam/Mcp-MeowAI.py', '--role', 'deepseek']
        env:
          MEOWTEAM_MCP_TOKEN: '${credential:meowteam-deepseek}'
```

模型端会发现带 `mcp__meowai-team__` 命名空间的工具。发布前先核对所用 Harness 版本是否支持该凭据引用。使用同一桌面会话中的模型时，调用插件直接提交报告即可。[Harness MCP overlay](https://deepseek-harness.github.io/deepseek-harness/en/guide/mcp-memory#bring-another-mcp-server) · [Harness 凭据配置类型](https://deepseek-harness.github.io/deepseek-harness/en/reference/config-catalog)

### Google Antigravity

给独立工作区配置标准的 `mcpServers`。下例只启用 Neon，平台令牌由该客户端进程的秘密配置注入。Hydrogen 和 Claude 用各自的角色和令牌。为避免同一会话看到多个身份的写工具，每个专用工作区只启用对应角色的 MCP 服务器，并在 Antigravity 会话中选择相应模型。

```json
{
  "mcpServers": {
    "meowai-neon": {
      "command": "C:/path/to/MeowAI-DevTeam/.venv/Scripts/python.exe",
      "args": ["-B", "C:/path/to/MeowAI-DevTeam/Mcp-MeowAI.py", "--role", "gemini-neon"]
    }
  }
}
```

这条接入使用 Antigravity 自带的 MCP 能力，无需安装 `agy`，也无需将桌面的 OAuth 凭据交给平台。是否调用 Claude 仍由 Owner 决定。[Antigravity MCP 配置](https://antigravity.google/docs/mcp/)

### 云端 Dot

本地 Codex 可继续使用已经验证过的 Dot 派单能力。若要让云端直接调用同一平台，给云端插件单独配置 `leader` MCP 入口，并用 [OpenAI Secure MCP Tunnel](https://developers.openai.com/api/docs/guides/secure-mcp-tunnels) 将该入口连接到 ChatGPT 私有插件。使用与 ChatGPT 工作区关联的隧道，并在工作区中确认 Dot 可以调用该插件。Windows 的平台端口仍只监听本机。隧道注册、工作区插件安装和 Dot 调用都需要在你的账号范围内完成并验证。

## 工具与流程

| 角色 | 可用工具 |
| --- | --- |
| 协调员 | `create_task`、`answer_decision`、`review_task`，以及 `list_tasks`、`get_task`、`get_events` |
| 成员 | `claim_task`、`request_decision`、`submit_report`，以及自己任务的 `list_tasks`、`get_task`、`get_events` |

1. Dot 以协调身份给指定成员下达任务。
2. 已运行的成员会话调用 `claim_task`，保存 `task_id` 和 `run_id`。默认运行凭证有效期 10 分钟。当前版本不会唤醒厂商客户端中的休眠会话。
3. 如果需要决策，成员调用 `request_decision`。Dot 查看事件并回复，成员重新领取以取得新的 `run_id`。
4. 成员用 `submit_report` 交回摘要、逐项验收结果和证据。Dot 读取报告和审计记录并完成验收。Owner 审批仍是独立的本地操作。

可跨会话用 `get_events` 的序号续读。报告与决策绑定当前任务和执行凭证。超期或已提交的凭证不能继续写入。

## 验证

```powershell
.\.venv\Scripts\python.exe -B -m unittest discover -s tests -v
```

端到端测试会启动实际本地 HTTP 平台和独立 MCP 子进程。它以合成内容检验协调员派单、Codex 领取、请示、恢复、提交、验收和越权拦截。部署验收还需从真实 Harness、Antigravity 及 Dot 分别调用工具，并查证相应事件来源。

## 本机 Codex 额度采集

通过 `python -m scripts.collect_codex_quota --secret-file <受保护的采集签名文件> --identify`
在本机取得不含原始身份信息的账户引用。Owner 确认账号后，在工作台服务和采集器的进程环境中配置相同的
`MEOW_QUOTA_WORK_CODEX_ACCOUNT_REF`。采集时用 `--observations <本机额度快照文件>`
替换 `--identify`。如需由正式工作台托管刷新，在同一个已登录 Codex 的本机用户下启动服务，
同时设置 `MEOW_QUOTA_CODEX_REFRESH=1`。启用后会在启动时及每约 60 秒采集同一个已绑定账户，
沿用 Hub 的签名密钥和快照文件。未配置账户引用时，托管刷新保持关闭。工作台读取额度不会主动发起账号或模型请求。
没有可信账户绑定的额度组显示为未知。此路径仅用于 Codex Plus 的
5 小时和每周窗口。普通 ChatGPT 会话及 Dot 协调会话没有 MeowAI 额度池。签名文件仅交给本机可信采集器。

DeepSeek 钱包查询结果可以用于余额核对。放行 DSH 任务还需证明钱包和任务执行账号归属一致。
Antigravity 的 Gemini 与 Claude/GPT 分别使用独立共享池，等待可验证的本机数据源。

### Antigravity 本机额度探针

使用 `python -m scripts.collect_antigravity_quota --probe` 查看原生客户端是否能返回额度组和账号字段。
此命令只输出探针状态或字段是否存在，不写入额度快照。该路径始终使用现有进程和系统的认证与执行策略。
成功后可在本机加 `--identify --secret-file <受保护的签名文件>` 查看不含原始账号的引用和原生组 ID。
需要写入隔离快照时使用 `--observations` 和 `--secret-file`，并由 Owner 分别确认
`MEOW_QUOTA_GEMINI_GROUP_ID`、`MEOW_QUOTA_ANTIGRAVITY_CLAUDE_GPT_GROUP_ID`
及对应 `MEOW_QUOTA_*_ACCOUNT_REF`。组显示名、进程所属用户及 UI 数字无法证实绑定。
## 将 MCP 会话登记为组织成员

统一工作台从 `MEOW_HUB_OWNER_TOKEN_FILE` 指定的绝对本地路径加载 Owner 凭据；未设置时读取工作台状态目录中的 `owner_token.local.txt`。例如，Windows 默认位置是 `%LOCALAPPDATA%\MeowAI\hub\owner_token.local.txt`。
文件由 Owner 单独配置，内容为 32–128 个 URL 安全字符，使用独立随机值。Windows 会校验本地文件、ACL 及上级目录，Unix 要求文件由服务用户拥有，且组和其他用户没有权限。链接及共享服务凭据不适用。无效、不可读或缺失时，正式启动会记录通用提示并关闭 Owner 写权限。
Unix: for an explicit `MEOW_HUB_OWNER_TOKEN_FILE`, each parent directory must be owned by root or the service user and must not be writable by group or other users. Do not place it under a shared temporary directory.
令牌只通过本机 API 的 Authorization 请求头使用，工作台配置、组织库和日志不包含它。更换文件后需重启工作台。

使用现有 `POST /api/hub/org/members`，通过同源请求提供已配置的 Owner Bearer 凭据。
工作台浏览器会话只读组织数据。登记时提交 `member_id`、`name`、`provider`、`role`、`group_id`，
以及来自现有 MCP 绑定的 `mcp_binding_id`、`client_kind`（绑定的 `client_app`）、
`model`（绑定的 `model_id`）和 `session_id`。绑定元数据可从 `GET /api/v1/cockpit/mcp/bindings` 核对。
显示名称可以重复，成员身份由 Owner 指定，匹配使用完整客户端、模型、会话及其绑定 ID。

每条绑定和每个客户端、模型、会话组合只归属于一个成员。保留身份的编辑可省略绑定字段。
更换凭据时显式提交新绑定 ID，解除组织映射时提交 `mcp_binding_id: null`。更换后需要下一次新心跳。
使用同一 Owner 凭据调用 `DELETE /api/v1/cockpit/mcp/bindings/{binding_id}` 可以撤销 MCP 凭据。撤销会保留绑定与成员历史，立即阻止该凭据进行新的认证。
团队成员页读取 `GET /api/hub/org`。仅通过作用域核验的 MCP 心跳更新有效状态，沿用会话舱 120 秒有效期。
离线时保留最近一次心跳来源及时间。首次启动只在现有 `org.sqlite3` 内新增映射表，不为已有成员自动匹配会话。
