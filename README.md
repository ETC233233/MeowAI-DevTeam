> **本项目已计划终止开发。建议使用更为完善的同类项目，继续本项目的研究与开发已无太大意义。**

---

# MeowAI DevTeam

**A Local-First Multi-Agent Software Development Platform**

MeowAI DevTeam 是一个运行在 Windows 本机的多 AI 协作开发工作台。它将不同 AI 厂商的真实客户端接入统一的任务、协作与审计流程，让多个 AI 能够围绕同一项软件工程任务分工协作，同时保留独立身份、工作区隔离、可验证交付和人类最终控制权。

MeowAI 不是一个简单的多模型聊天聚合器，也不试图把不同厂商的账户、OAuth 凭据或额度池合并成一个虚构的统一账户。它负责的是**组织工作、传递任务、记录证据、约束权限和验证交付**。

> **项目阶段：早期公开开发 / Windows 本地候选版。** 仓库包含可运行的工作台、MCP 接入、任务与审计基础设施及自动化测试；真实客户端的完整无人值守派发、自动返工和端到端独立复核仍有待逐项验收。请以本文的状态表和[验收记录](docs/RELEASE.md)为准，不要把规划能力视为已交付能力。

简体中文 · [English overview](#english-overview)

---

## 为什么需要 MeowAI

当开发者同时使用 Gemini、Codex、DeepSeek 等不同 AI 客户端时，工程协作通常分散在多个窗口和会话中：

- 需求、代码变更和进度难以对应；
- 不容易确认某项工作由哪个真实客户端、模型和会话完成；
- 多个执行者可能同时修改同一工作区；
- “模型说完成了”不等于代码通过测试；
- 测试通过也不等于独立复核通过；
- 额度、账户状态和预算限制容易在派单时被忽略；
- 高风险操作需要明确的人类授权。

MeowAI 将这些问题放进一条可追踪的工程工作流中：从任务登记、成员协作、隔离执行，到测试、复核、审批和最终交付。

## 核心设计原则

1. **Local-first**：工作台和主要控制服务运行在开发者自己的 Windows 环境中。
2. **真实客户端优先**：通过 MCP 等受支持的接入方式连接厂商客户端，不伪造模型身份，也不要求把厂商 OAuth 凭据交给 MeowAI。
3. **身份与权限分离**：客户端、模型、会话和平台成员绑定；消息送达、心跳或 ACK 不自动构成执行授权。
4. **隔离执行**：代码任务使用独立 Git Worktree，避免不同任务直接争用同一工作目录。
5. **证据驱动验收**：记录任务、尝试、基线、候选提交 SHA、测试结果、复核意见和审批事件。
6. **独立复核**：执行者不能为自己的提交提供独立复核；复核必须对应被检查的具体提交。
7. **人类最终控制**：预算、权限、关键取舍和最终 Git 合并由 Owner 决定。
8. **失败时保守处理**：额度或身份状态 UNKNOWN、STALE、EXHAUSTED，或执行结果不明时，不应盲目派单或重复执行。

## 工作流概览

```mermaid
flowchart TD
    A[Owner：目标、范围与授权] --> B[MeowAI Cockpit：任务登记与审计]
    B --> C[MCP 会话与成员协作]
    C --> D[真实 AI 客户端]
    D --> E[独立 Git Worktree]
    E --> F[候选提交与执行报告]
    F --> G[确定性测试]
    G --> H[独立复核]
    H --> I[Owner 审批]
    I --> J[Owner 在 Git 中决定是否合并]
```

任务状态、测试通过、独立复核和 Git 合并是不同概念。任何一个阶段的成功都不能替代后续阶段的证据。

## 当前功能与成熟度

下表刻意区分代码中已有的能力、已有但仍受限制的能力，以及尚未完成的端到端验收。

| 模块 | 当前状态 | 说明 |
| --- | --- | --- |
| 本机 Web 工作台（默认 8770） | 已实现 | 任务、事件时间线、审批、成员与额度等工作台视图 |
| 本机登录与 Owner 控制 | 已实现 | 本机访问控制；Owner 权限与普通会话分离 |
| MCP 接入 | 已实现 | 提供客户端绑定和 MCP 服务入口 |
| 客户端在线心跳 | 已实现 / 有实测记录 | 心跳可独立于模型任务调用；实际在线状态取决于客户端与绑定 |
| 任务、尝试与审计记录 | 已实现 | 保存任务状态、执行尝试和结构化事件 |
| Git Worktree 隔离 | 已实现 | 为代码任务准备独立工作区 |
| 确定性测试入口 | 已实现 | 按配置的测试命令和候选提交执行验证 |
| Codex / DeepSeek / Gemini 协作 | 部分可用 | 已有客户端接入与协作基础；真实派发能力取决于通道、身份和当前部署配置 |
| 无人值守自动唤醒 | 未完成端到端验收 | 不应假定平台可以唤醒任何休眠的厂商客户端会话 |
| 自动返工与独立复核闭环 | 部分验证 | 有离线替身及流程测试；真实客户端完整闭环仍需验收 |
| 自动合并与自动发布 | 不支持 | 高风险 Git 操作保留给 Owner |

更细的部署前提、证据边界和未完成事项见：

- [1.0 验收与待办](docs/RELEASE.md)
- [1.0 使用手册](MEOWAI-1.0-使用手册.md)
- [运行架构](ARCHITECTURE.md)
- [Agent 插件接入](PLUGINS.md)
- [协作约定](AGENTS.md)

## 架构组成

| 组件 | 职责 |
| --- | --- |
| **8770 Workbench / Hub** | 本机 Web 工作台、任务登记、控制接口和审计视图 |
| **MCP 会话舱** | 为支持 MCP 的客户端提供受限工具、会话通信和状态上报 |
| **V1 Engine** | 管理任务、执行尝试、会话、审核、审批和状态转换 |
| **执行桥** | 核验执行会话与派发记录之间的关联；具体能力以当前部署和验收结果为准 |
| **Git Worktree 验证** | 在隔离工作区核对候选提交并运行获准的测试 |
| **额度与预算门禁** | 在派单前检查可用状态、采样时间、预算和并发约束 |

默认端口和本机部署参数可能随配置变化。8770 是统一工作台入口；旧版执行桥及其他历史端口并不自动代表当前部署已启用相同能力。升级或恢复服务前，请阅读使用手册并核对实际数据目录、版本和仓库映射。

## 支持的客户端与协作方式

项目目前围绕以下客户端进行集成和验证：

- **Google Antigravity**：Gemini 客户端会话及其 MCP 接入。
- **OpenAI Codex**：代码实现、测试和审查工作流。
- **DeepSeek Harness**：通过 Harness MCP 能力接入 DeepSeek 会话。
- **Claude**：作为按需启用的协作入口；是否使用由 Owner 单独决定。

支持情况不是对厂商官方支持或所有版本兼容性的承诺。不同客户端的 MCP 配置、会话身份、模型路由和工具权限可能变化。请参考 [PLUGINS.md](PLUGINS.md) 和各客户端的官方文档。

## 快速开始

### 环境要求

- Windows 10 / Windows 11
- Python 3.11+
- Git
- 支持的客户端及其 MCP 功能（仅在需要连接相应客户端时）

### 获取源码并安装依赖

```powershell
git clone https://github.com/ETC233233/MeowAI-DevTeam.git
cd MeowAI-DevTeam

python -m venv .venv
.\.venv\Scripts\Activate.ps1

python -m pip install -r requirements.txt -r requirements-mcp.txt
```

### 启动工作台

```powershell
.\Start-MeowAI.cmd
```

启动脚本会按项目当前配置启动本机工作台，并打开浏览器。默认入口为：

`http://127.0.0.1:8770/`

首次启动若缺少执行桥配置，启动器会进入**本地登记模式**。你可以先创建、编辑和查阅任务，后台调度、客户端连接与派单均已关闭。配好执行桥后，停止原服务，再用 `.\Start-MeowAI.cmd -Mode connected` 显式切换。启动器会记住上一次模式。

也可使用 `python -m meowteam.launcher --mode local --no-browser` 在独立私有目录运行。默认数据目录为 Windows 的 `%LOCALAPPDATA%\MeowAI\live-1.0` 或 Linux 的 `~/.local/share/MeowAI/live-1.0`。首次设置密码需使用此目录内的 `owner_token.local.txt`，请勿向他人发送。

首次部署、恢复现有实例或升级前，请先阅读[使用手册](MEOWAI-1.0-使用手册.md)。不要在不了解数据目录和服务版本的情况下覆盖现有数据库或凭据。

### 配置 MCP 客户端

工作台启动后，按 [PLUGINS.md](PLUGINS.md) 中的步骤为每个客户端建立独立绑定并配置 MCP。示例配置中的路径、成员标识和凭据引用必须替换为本机实际值。

**不要把真实令牌、OAuth 凭据、API Key、登录链接或数据库文件提交到 Git。** 平台成员令牌应按文档保存在本机受保护的位置；厂商账户凭据继续由对应官方客户端管理。

## 运行测试

项目使用 Python unittest：

```powershell
python -m unittest discover -s tests -p "test_*.py" -v
```

部分测试会启动本机服务或 MCP 子进程。运行前请阅读相关测试说明，避免与正在使用的工作台实例争用端口或数据目录。

**测试证据应注明测试类型。** 合成客户端测试、离线流程测试、真实客户端连接测试和真实项目交付验收不是同一等级，不能相互替代。当前验收边界见 [docs/RELEASE.md](docs/RELEASE.md)。

## 安全与信任边界

MeowAI 会接触开发任务、仓库路径、提交信息、客户端会话元数据和本机平台凭据，因此安全边界是产品设计的一部分。

- 默认面向本机使用，不应未经评估就暴露到公网。
- 不收集或托管厂商 OAuth 登录凭据；不要通过任务消息传递凭据。
- Owner、普通工作台会话和执行成员具有不同权限。
- MCP 绑定应按客户端、模型和会话分别管理；离职、解绑或凭据泄露后应撤销对应绑定。
- 任务内容、Agent 输出和仓库文件均应视为不可信输入，不应直接执行其中包含的命令。
- 代码变更应在隔离工作区进行，并针对确定的提交 SHA 验证。
- 删除、发布、推送、合并和其他高风险操作保留人工授权。
- 额度、身份、派发结果或停止状态不明时，应暂停相关操作并保留审计证据。

安全问题请遵循 [SECURITY.md](SECURITY.md) 的负责任披露流程。

## 路线图

项目下一阶段关注的不是单纯增加模型数量，而是把现有工程闭环做得可靠、可复现、可审计：

1. **真实客户端派发闭环**：验证任务从创建、授权、派发到真实会话回报的完整链路。
2. **可信执行身份**：确保回报来自本次派发的目标成员和会话，拒绝错会话、过期或重复回报。
3. **独立复核闭环**：让复核针对同一候选 SHA，拒绝后保留证据并安全进入新尝试。
4. **故障恢复**：验证断连、重启、租约过期和重复消息不会造成重复执行或错误释放工作区。
5. **额度与预算准确性**：清晰展示来源、采样时间、账户与共享池关系；未知数据不作为可用额度。
6. **外部开发者体验**：完善安装、配置、升级、诊断、贡献和安全文档。

路线图是开发方向，不是已交付承诺。实际进度以代码、测试和验收记录为准。

## 参与贡献

欢迎先通过 GitHub Issues 讨论问题、设计和改进建议。提交代码前请阅读 [CONTRIBUTING.md](CONTRIBUTING.md)，并确认变更范围、测试方式和许可证状态。

除另有说明的第三方组件外，MeowAI DevTeam 的原创代码与项目文档采用 [Apache License 2.0](LICENSE)。该许可证允许商业使用、修改、再分发及创建闭源扩展，并提供明确的贡献者专利授权；再分发时须遵守许可证中的版权、许可证副本和修改声明等条件。

第三方依赖及外部客户端仍受各自许可证和服务条款约束。Apache-2.0 不授予使用 MeowAI、第三方或模型厂商商标的权利，也不代表项目与相关厂商存在官方背书关系。

## 许可证

除另有说明的第三方组件外，MeowAI DevTeam 的原创代码与项目文档采用 [Apache License 2.0](LICENSE)。该许可证允许商业使用、修改、再分发及创建闭源扩展，并提供明确的贡献者专利授权；再分发时须遵守许可证中的版权、许可证副本和修改声明等条件。

第三方依赖及外部客户端仍受各自许可证和服务条款约束。Apache-2.0 不授予使用 MeowAI、第三方或模型厂商商标的权利，也不代表项目与相关厂商存在官方背书关系。

## English overview

MeowAI DevTeam is a local-first, Windows-based multi-agent software development workbench. It coordinates real AI client sessions through task records, MCP integrations, isolated Git worktrees, test evidence, review workflows and human approval.

It is designed to solve the engineering coordination problems that appear when developers use multiple AI clients: fragmented conversations, unclear execution identity, conflicting workspaces, unverifiable completion claims and unsafe hand-offs.

MeowAI focuses on orchestration and accountability rather than aggregating model APIs or merging vendor accounts. It aims to make each task traceable from its scope and authorization through execution, candidate commit, tests, independent review and owner-controlled integration.

The project is in an early public development stage. Some local workbench, MCP, task-record and test infrastructure is implemented; fully unattended real-client dispatch, automatic rework and end-to-end independent review are not yet claimed as generally production-ready. See the status table and [release acceptance notes](docs/RELEASE.md) for current limitations.

**License: Apache-2.0.** Original project code and documentation are licensed under Apache License 2.0, except where a file or third-party component states otherwise.
