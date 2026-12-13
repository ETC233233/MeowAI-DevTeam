# 套餐与额度直读

工作台、Gemini Leader、预算检查与派单门禁共用同一次本机采集。登录后打开「客户端与模型」，或由已登记的 Leader 调用 `v1_get_subscriptions`。按 `advice.models` 中的 pool 对照 `readings`、`quota_states` 和 `advice.pools`。查看时每个来源独立缓存最多 60 秒，失败 15 秒后可重试。派发、独立 QA、自动返工和恢复交接前强制重读目标客户端。

| 来源 | 直读入口 | 返回内容 |
| --- | --- | --- |
| Antigravity | 本机 GetUserStatus 和 RetrieveUserQuotaSummary | 套餐、Gemini 与 Claude/GPT 两组的剩余比例与重置时间 |
| Codex | App Server 的 account/read 与 account/rateLimits/read | 登录套餐、Codex 各实际窗口。读取前后核对账号一致性 |
| DeepSeek Harness | 自带账号服务 getProfile 和 getBalance | 当前登录账号人民币普通钱包余额。该接口未提供今日用量 |

## 派单校验

Windows 正式服务直接读取客户端，不依赖挂件。采集器核对读取前后的登录身份，按本机绑定、套餐和额度窗口生成内存签名记录。预算和引擎分别验签，记录最长 120 秒有效且不跨重置点。失败立即清除对应记录，禁止回退到历史文件。工作台和 Leader 只收到展示字段和状态，不能提交读数。额度可用仍须满足模型启用、预算、并发限制和审批要求。

## 本机账号绑定

首次绑定由 Owner 在仓库根目录执行 `python -B -m scripts.bind_direct_quota --state-dir "$env:LOCALAPPDATA/MeowAI/live-1.0" antigravity harness` 并重启工作台。仅写入本机账号指纹，已有绑定不一致时停止。换号时需 Owner 核对预算归属。

Codex 沿用 App Server 绑定。新环境由 Owner 在本机执行 `python -B -m scripts.collect_codex_quota --identify --secret-file "$env:LOCALAPPDATA/MeowAI/live-1.0/collector_secret.local.txt"`，将返回的指纹写入本机 `launcher.env.json` 的 `MEOW_QUOTA_WORK_CODEX_ACCOUNT_REF` 字段，再重启工作台。请勿将本机配置、密钥或指纹提交到仓库。

## 重置时间与用量建议

Claude/GPT 共享池缺少 5 小时重置时间时，核对采集前后 GetUserStatus 中 Opus 和 Sonnet 5.5 的六个档位。仅在剩余比例与共享池一致、各档位时间相同且在未来 5 小时内时补充，并标注来源。周窗口不补推，缺少有效时间时仅展示。

初始建议策略为任一有效窗口低于 10% 暂缓，低于 30% 限短时攻关。周及更长窗口的剩余比例低于到重置时的剩余时间比例时，也建议短时攻关。套餐、长期周期或时间不明时不推荐长期运行。旗舰攻关角色即使额度充足也保留给难题。以上是使用建议，不是实测单任务成本。模型启用和独立审批另行判断。
