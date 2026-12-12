# 额度中心的本机参考读数

Windows 版 unified Hub 在已授权的 Owner 或 Leader 请求额度时，从当前用户目录读取以下挂件缓存。工作台停留在额度页且页面可见时每分钟重读一次。刷新不会唤醒客户端，也不会向供应商发送请求。

| 来源 | 用户目录下的路径 | 读取范围 |
|---|---|---|
| [Gemini 娘](https://github.com/CosmicShinosawa/agy-gemini-niang-widget) | AppData/Local/GeminiNiangWidget/status.json | Gemini 与 Claude/GPT 分组的窗口、剩余百分比、重置时刻 |
| [GPT 娘](https://github.com/T7moris/GPT-Niang) | AppData/Local/GPTNiangUsage/state/status.json | Codex 实际返回的分钟窗口，不代表 Dot 或普通对话 |
| [小鲸鱼](https://github.com/MeteorNOX/DeepSeek-Balance-Whale-Widget) | .dsh/.dshw-usage.json | 当前人民币账本的余额及北京时间当天的扣减估算 |

账本使用一亿分之一元为单位。校正后的用量等于校正金额加校正后新增扣减。新入账单独提示核对。账户切换时只使用当前账本，不推断执行账户。余额变化不能证明某个任务的成本。

## 信任边界

接口只在 widget_readings 中附加参考值。两分钟及以上、重置已到或最近查询未成功的已有数据标记为历史。当前剩余 100% 且缺少重置时间时提示首次使用后再计算重置周期。此提示不代表已验证首次使用状态，具体时间以客户端后续读数为准。其他缺失情况显示重置时间暂未提供。缺失、损坏、超过 8 MiB 的文件会跳过。挂件停止后不会自动查询厂商。未安装挂件时仍保留原生采集和原有门禁。

禁止将参考读数写入签名快照或作为派单依据。原有账户绑定、必需窗口和预算策略保持不变。回归覆盖见 tests/test_widget_quota.py。
