# MeowAI DevTeam

运行在 Windows 本机的多 AI 协作开发工作台。

平时同时用 Gemini、Codex、DeepSeek 写代码时，最麻烦的是在几个窗口间来回复制需求、对不上进度、也不知道谁改坏了什么。MeowAI 把这些客户端统一接到一个本机 Web 面板（`http://127.0.0.1:8770`）和 MCP 服务上：

- **统一任务单**：记录目标、项目目录、提交 SHA、执行记录和测试结果；
- **多端 MCP 接入**：Antigravity（Gemini）、Codex、DeepSeek Harness 通过 MCP 接入并自动报活；
- **额度门禁**：派单前先检查额度池与并发槽位，额度未知或不足时直接拦住；
- **隔离与复核**：代码修改走独立 Git Worktree，执行者和复核者强制分离，最终合并由人拍板。

## 快速开始

### 环境要求

- Windows 10 / 11
- Python 3.11+
- Git

### 安装与启动

```powershell
git clone https://github.com/ETC233233/MeowAI-DevTeam.git
cd MeowAI-DevTeam
python -m pip install -r requirements.txt -r requirements-mcp.txt
.\Start-MeowAI-1.0.cmd
```

启动后浏览器会自动打开 `http://127.0.0.1:8770/`。  
首次进入设置一个本机访问密码即可（默认 8 小时内无需重复登录）。

### 接入 AI 客户端（MCP）

工作台启动后，可以运行配置脚本自动生成并绑定本机 MCP：

```powershell
python scripts/setup_mcp_bindings.py --state-dir "$env:LOCALAPPDATA\MeowAI\live-1.0"
```

重启对应客户端（Antigravity / Codex / DeepSeek Harness）后，成员会自动每 60 秒上报心跳，工作台即可看到实时在线状态。

## 当前进度

| 模块 | 状态 | 说明 |
| --- | --- | --- |
| 8770 本机工作台 & 密码登录 | ✅ 可用 | 8 视图面板、任务流、事件时间线、审批与额度展示 |
| MCP 接入与在线心跳 | ✅ 可用 | Gemini 主会话、Codex、DeepSeek Harness 均已实测连通 |
| Codex 自动派单 & 独立复核 | ✅ 可用 | 支持 `gpt-6.2-sol` / `gpt-6.3-astra` 异步执行、完整回报与 60 秒额度自动刷新 |
| Git Worktree 隔离 & 自动测试 | ✅ 可用 | 按任务切隔离目录并针对指定 SHA 跑测试 |
| DeepSeek 自动唤醒 | ⚠️ 部分可用 | MCP 协同正常；无人值守自动唤醒仍受账号/预算门禁限制 |
| Gemini 额度自动采集 | ⚠️ 视本机策略 | 受 Windows PowerShell `Restricted` 执行策略限制 |
| Claude | ⏸️ 暂停 | 默认禁用，仅在明确批准的复杂任务中手动启用 |
| 自动合并 / 自动发布 | ❌ 不支持 | 合并、删除、发布等高风险操作保留人工确认 |

## 目录结构

```text
MeowAI-DevTeam/
├── Start-MeowAI-1.0.cmd   # Windows 一键启动入口
├── Start-MeowAI-1.0.ps1   # 8770 服务启动脚本（读取 live-1.0 环境配置）
├── meowteam/              # Web 工作台服务端、静态前端、权限与额度模块
│   ├── v1/                # 核心控制引擎、MCP 服务、Codex/DeepSeek 适配器
│   └── static/            # 工作台前端（HTML / JS / CSS）
├── scripts/               # MCP 绑定配置与额度采集脚本
├── integrations/          # 各 AI 客户端配置模板
├── tests/                 # 自动化单元测试
└── docs/                  # 设计文档、协作规范与历史记录
```

## 运行测试

```powershell
python -m unittest discover -s tests -p "test_*.py"
```

> 运行 `tests/test_startup_and_recovery.py` 时请先停掉正在占用 `8770` 端口的本地服务。

## 相关文档

- [MeowAI 1.0 使用手册](MEOWAI-1.0-使用手册.md)
- [文档导航](docs/README.md)
- [架构说明](ARCHITECTURE.md)
- [MCP 插件接入](PLUGINS.md)
- [团队协作约定](AGENTS.md)
