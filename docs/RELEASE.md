# 1.0 验收与待办

2026-12-13 核对。源码基线 48515bc。[PR #39](https://github.com/ETC233233/MeowAI-DevTeam/pull/39) 记录候选 f7dcf27 在 Windows 离线回归 299 通过、1 跳过。该记录使用合成客户端。此前本机检查未发现 8770、8766 监听，需重新确认。Gemini 协调是本轮目标，真实派发仍待验收。

| 顺序 | 建议负责人和工作 | 通过条件 |
| --- | --- | --- |
| G01 | Gemini 复核部署与权限 | 有实际版本、会话、工具和查询结果。确认两端共享任务库与仓库映射，无法核实的项单列 |
| G01-A | 若接口缺失，由 Codex 设计最小协调接口 | 区分建单与派发。限制授权范围、审批、幂等及审计。证明成员越权被拒，超时不重复派发 |
| G01-B | 若执行桥拒绝，由适配负责人核对真实客户端支持 | 专属回报权仅送达被派会话。错会话、错尝试及过期回报均被拒。不可用时保留阻断 |
| G02 | Gemini 向真实成员派发[只读单](GEMINI.md) | 同一对话拿回平台任务 ID、实际成员、原始证据及核对结论 |
| G03 | 获批后在独立演示仓库执行首次写入 | 有隔离工作树、基线、候选提交、测试结果。独立复核先拒绝再核对返工提交，Owner 最终审批 |
| G04 | 独立 QA 核查恢复和额度 | 受控断连、重复回报、重启后仍可追溯，不重复派发。额度未知或不足时遵守门禁 |

以上均为计划。仅在对应前提满足时派发，G01-A 和 G01-B 需单独明确写入范围。每次验收追加日期、基线、实际环境、任务与尝试、证据位置、结论及未验证项。不要把一次通道成功推广到其他模型。业务项目接入另行授权。

## 可重复的本机浏览器验收

在仓库根目录、隔离的 Python 环境运行。浏览器测试额外依赖 Playwright。若系统已有 Chromium，可省略第二行并使用 `--chromium` 指定可执行文件。

```sh
python -m pip install -r requirements-dev.txt playwright
python -m playwright install chromium
python tests/workbench_browser.py
```

可选参数 `--screenshots <目录>` 保存临时测试数据的页面截图。测试启动真实的本地 Python 服务和浏览器，使用随机回环端口和一次性测试目录。第一组覆盖本地登记、首次设密、建单、编辑、搜索、重载、窄屏和重新登录。第二组使用隔离 Hub 和合成 MCP 消息，覆盖会话摘要、取消选择、断网与恢复。测试不会加载厂商账号或发起模型请求。独立的 `tests/test_launcher.py` 检查端口冲突、重复启动和重启保留数据。以上均不构成 Windows 原生启动器或厂商执行验收。

## DeepSeek 桌面融合的升级与验收

2026-12-26 云端验证分支：Hub 与桌面插件的完成协议已更新，旧版插件不能直接沿用。此处是升级要求与验收方法，不表示新版本已部署或已通过真实客户端验收。

### 升级要求

1. 升级前暂停新派单，核对实际客户端会话、执行记录和预算对账，确认没有尚未结束或尚待结算的执行。保存现有 Hub 数据库一致性备份及桌面配置；不能为升级而强制释放仍可能运行的任务。
2. Hub 与 `integrations/deepseek-desktop-plugin/meowai-desktop-fusion.mjs`（1.3.0）须同时升级。核对现有 Cordis overlay 中 `meowai-desktop-fusion` 的模块绝对路径；若需要重指向本次升级检出，先用 `scripts/install_deepseek_desktop_plugin.py` 指定实际 `--cordis-patch` 与已有作用域令牌的 `--token-file`，进行默认 dry-run。确认路径、备份与修改范围后，才由部署者加入 `--apply` 写入；保留其他插件，不默认清理实验条目。
3. 重启 Hub 与 DeepSeek Harness Desktop 后，通过获准的 `GET /api/v1/engine/desktop/status` 核对正确绑定、最新心跳、在线状态及 `clients.deepseek_harness.plugin_version`。仅看到在线不代表任务执行成功；确认协议版本和无遗漏待对账项后才恢复派单。如果旧版本仍在线，先修复配置，不提交伪造的完成回执。

### 完成协议

`POST /api/v1/engine/desktop/complete` 使用原有派单及会话标识，并新增布尔字段 `native_stop_confirmed`。已 ACK 的 `COMPLETED`、`FAILED`、`CANCELLED` 必须在该原生会话的 wait 明确返回 idle 等实际停止证据后发送 `native_stop_confirmed: true`。本地观察超时、中断、取消请求或取消 RPC 返回均不等于停机；`FAILED_NOT_STARTED` 只允许尚未 ACK 的派单。缺少停止证明时 Hub 返回 409 `STOP_CONFIRMATION_REQUIRED`，保留相关执行占用，不能据此重派。

原生停止后，若费用证据迟到或结算仍在处理中，Hub 返回 409 `COST_EVIDENCE_MISSING`、`BUDGET_SETTLEMENT_PENDING` 或 `COMPLETION_IN_FLIGHT`。插件按退避重试同一份完成回执；如果已观察并提交停止证据，但 Hub 暂未能记录，该回执也可以原样重试 `STOP_CONFIRMATION_REQUIRED`。未确认停止的回执不能借此补造证明。重试不再次发送模型提示或替换结果；已结算的相同回执应收到 `ALREADY_COMPLETED`。取消后只允许停止及费用结算，不得再提交候选代码或 QA 结果。缺少证据时不能将未知费用当成零。

当前取消通知与完成重试涉及进程内状态；Hub 或插件进程重启时的持久化恢复仍需独立验收。不能以心跳消失或待执行列表为空替代该验收，也不能自行清除未确认执行或预扣。

### 离线回归

在仓库根目录使用 Python 3.11 与 Node.js 24，无需真实客户端、厂商账户或模型请求：

```sh
python -m pip install -r requirements-dev.txt
python -m unittest discover -s tests -v
node --test tests/test_deepseek_desktop_plugin.mjs
```

`unit-tests` GitHub Actions 同时执行这两类测试。Node 测试通过真实插件 `apply()` 入口和临时回环 HTTP 服务模拟 Harness 原生调用及 Hub 回执，覆盖等待超时、结果错误或缺失、取消及丢包、费用证据迟到和不可重试的错误。Python 回归另核对 Hub 停止、完成回执、结算及取消并发等真实路由。测试使用合成证据，不能替代实际 DSH 桌面会话、真实费用记录及跨进程重启验收；上述实机验证需单独授权和证据。
