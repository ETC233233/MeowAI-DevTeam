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

本次云端验证加强了独立复核：审批依赖当前候选的完整 SHA、执行尝试和原生模型/会话证据。不同应用标签、同一线程的不同会话名称、请求中的模型字段、旧批准或被退回的 SHA 均不能替代独立复核。历史复核若缺少原生证据，新版会拒绝合并，须重新取得合法执行和复核证据。共享账户池本身不等于同一模型；实际厂商远端调度身份仍需实机核实。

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
2. Hub 与 `integrations/deepseek-desktop-plugin/meowai-desktop-fusion.mjs`（1.4.0）须同时升级。核对现有 Cordis overlay 中 `meowai-desktop-fusion` 的模块绝对路径；若需要重指向本次升级检出，先用 `scripts/install_deepseek_desktop_plugin.py` 指定实际 `--cordis-patch` 与已有作用域令牌的 `--token-file`，进行默认 dry-run。确认路径、备份与修改范围后，才由部署者加入 `--apply` 写入；保留其他插件，不默认清理实验条目。
3. 重启 Hub 与 DeepSeek Harness Desktop 后，通过获准的 `GET /api/v1/engine/desktop/status` 核对正确绑定、最新心跳、在线状态及 `clients.deepseek_harness.plugin_version`。仅看到在线不代表任务执行成功；确认协议版本和无遗漏待对账项后才恢复派单。如果旧版本仍在线，先修复配置，不提交伪造的完成回执。

### 会话绑定与接收回执

`POST /api/v1/engine/desktop/ack` 绑定派单、原生会话、provider、model、effort。只有首次明确返回 `status: OK` 且 `launch_allowed: true` 才允许提交提示。重复 ACK、过期或取消的执行返回 409（`ACK_REPLAY_ONLY` 或对应错误），不得再次启动。恢复时只能用完全相同的 ACK 加 `recovery_only: true`；若原绑定存在则返回 `IDEMPOTENT` 与 `launch_allowed: false`，未绑定返回 `ACK_NOT_BOUND`，绑定参数改变拒绝。旧版客户端不会遵守这一启动契约，必须同步升级。

原生 `prompt` 明确返回 `accepted: true` 后，插件向 `POST /api/v1/engine/desktop/accepted` 发送派单 ID 和原生会话 ID。绑定或接收请求产生独立审计事件，**不等于原生模型已开始推理**，不能因为这两类回执把派单显示成运行中。接收回执丢失时只允许补报，不能重新 prompt。旧的绑定在允许的范围内仍可对原执行完成对账，但不再获得新的启动权限。

### 完成协议

`POST /api/v1/engine/desktop/complete` 使用原有派单及会话标识，并新增布尔字段 `native_stop_confirmed`。已 ACK 的 `COMPLETED`、`FAILED`、`CANCELLED` 必须在该原生会话的 wait 明确返回 idle 等实际停止证据后发送 `native_stop_confirmed: true`。本地观察超时、中断、取消请求或取消 RPC 返回均不等于停机；`FAILED_NOT_STARTED` 只允许尚未 ACK 的派单。缺少停止证明时 Hub 返回 409 `STOP_CONFIRMATION_REQUIRED`，保留相关执行占用，不能据此重派。

原生停止后，若费用证据迟到或结算仍在处理中，Hub 返回 409 `COST_EVIDENCE_MISSING`、`BUDGET_SETTLEMENT_PENDING` 或 `COMPLETION_IN_FLIGHT`。插件按退避重试同一份完成回执；如果已观察并提交停止证据，但 Hub 暂未能记录，该回执也可以原样重试 `STOP_CONFIRMATION_REQUIRED`。未确认停止的回执不能借此补造证明。重试不再次发送模型提示或替换结果；已结算的相同回执应收到 `ALREADY_COMPLETED`。取消后只允许停止及费用结算，不得再提交候选代码或 QA 结果。缺少证据时不能将未知费用当成零。

插件无需额外配置，在现有 tokenFile 邻近创建 `<tokenFile>.desktop-journal`，保存同一派单的原 ACK、提示提交意图、必要的未送达公开最终回执与防重标记；不保存任务提示、原始推理、凭据或完整运行日志。保留该目录，升级或 token 轮换前先处理未完成对账记录；不可通过删除日志让未知任务重新执行。在 POSIX 上检查目录与收据的所有者权限。Windows 需要 tokenFile 的私有继承 ACL 以及支持原子硬链接的 NTFS 目录；本轮未验证实际 Windows ACL，不能据此宣布实机放行。

Hub 将原绑定、必要的预扣引用、取消和完成回执摘要持久化；进程退出后恢复原状态和同一回执，未 ACK 的派单在重启后冻结，不重新发送。收到经原预扣释放证明的未启动回包且 Owner 已请求停后释放时，才可将原执行撤回。插件恢复也不得再次发送同一派单的提示；不以心跳消失、待执行列表为空、冷历史显示 idle 或未读 ACK 代替停机证明。保留不确定执行及预扣，直到对账。真实设备上的跨进程恢复、权限和费用证据仍待实机验收。

### 离线回归

在仓库根目录使用 Python 3.11 与 Node.js 24，无需真实客户端、厂商账户或模型请求：

```sh
python -m pip install -r requirements-dev.txt
python -m unittest discover -s tests -v
node --test tests/test_deepseek_desktop_plugin.mjs
```

`unit-tests` GitHub Actions 同时执行这两类测试。Node 测试通过真实插件 `apply()` 入口和临时回环 HTTP 服务模拟 Harness 原生调用及 Hub 回执，覆盖等待超时、结果错误或缺失、取消及丢包、费用证据迟到和不可重试的错误。Python 回归另核对 Hub 停止、完成回执、结算及取消并发等真实路由。测试使用合成证据，不能替代实际 DSH 桌面会话、真实费用记录及跨进程重启验收；上述实机验证需单独授权和证据。
