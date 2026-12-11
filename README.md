# MeowAI DevTeam

**运行在 Windows 本机的 AI 开发团队工作台，让不同客户端接力完成同一项开发任务。**

一次资源筛选回归，在 MeowAI 里从一张任务单开始。工作台把接单、执行和回报连到一起。任务交回时，同一张单上已经有候选提交和测试日志，维护者可以直接复核。

这条流程已经在 [MeowLauncher 的离线回归](https://github.com/ETC233233/MeowAI-DevTeam/pull/22)中跑过。Antigravity 里的 Neon 在独立 Git Worktree 补了两条用例并提交，平台拿着回报的 SHA 重新检出代码，跑完了 **11 项离线测试**。原工作区里的改动仍留在原处。测试结果回到工作台，等待项目维护者审批。

## 工作台里的三个环节

- **派单。** 一张任务单记录改动目标、起始版本和验收命令，随后交给绑定的真实 AI 客户端。
- **跟进。** 同一张任务单关联会话、工作区和事件。客户端超时后，平台会先查原派单。
- **验收。** 工作台把提交 SHA、测试退出码和日志交给维护者复核，审批绑定到本次提交。

MeowAI 是本地优先的。任务、会话绑定、额度门禁和审计在 Windows 本机运行，GitHub 用于提交代码和评审 PR。项目由 MeowLauncher 的协作需求起步，执行仓库可按任务配置。

## 现在跑到了哪里

| 能力 | 进展 |
| --- | --- |
| **任务工作台与真实派单** | 已合入主干。Neon 通道跑通了隔离执行、自动回报和独立验证。 |
| **AI 会话舱** | [评审中](https://github.com/ETC233233/MeowAI-DevTeam/pull/21)。把选定会话的状态和可见事件放到同一处查看，包含 Codex 只读事件和统一 MCP 网关。 |
| **更多执行通道** | DeepSeek 原生日志适配、现金额度门禁和多成员自动调度仍在推进。 |

## Claude 官方客户端适配政策

> 由于多种巨大的不可抗力因素，Claude 官方客户端的适配在可预见的未来内无限期推迟。
>
> 原作者不处理也不接受关于官方 Claude 客户端适配相关的任何 issue 与 pr，如有需求请自行 fork。

Antigravity Claude 和 Antigravity GPT 仍是正常支持的 Antigravity 客户端通道，两者共用同一个 Antigravity Claude/GPT 额度池。上述政策只适用于 Claude 官方客户端，不影响 Antigravity Claude。客户端支持不等于已经通过本机额度验收或允许自动派单，实际执行仍须通过额度与审批门禁。

## 打开工作台

Windows 上需要 Python 3.11+。以下命令在仓库目录运行。

```powershell
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
.\Start-MeowAI.cmd
```

脚本会打开 [本机工作台](http://127.0.0.1:8770/)。开始真实派单前，配置 Git 仓库、Antigravity Bridge 和目标 Neon 会话。

[任务与验收契约](docs/v1/V1-CONTRACT.md) · [既有 MCP 插件接入](PLUGINS.md) · [团队协作约定](AGENTS.md)

