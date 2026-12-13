# MeowAI 1.0 文档导航

| 想解决的问题 | 首选文档 | 维护范围 |
| --- | --- | --- |
| 我第一次打开工作台 | [使用手册](../MEOWAI-1.0-使用手册.md) | 启动、登录、建单与查看结果 |
| 我希望 Gemini 带队 | [接手与派单](GEMINI.md) · [协作约定](../AGENTS.md) | 第一张单、角色与审批 |
| 现在离可用还差什么 | [验收清单](RELEASE.md) | 证据、阻碍和下一张单 |
| 系统如何工作 | [架构](../ARCHITECTURE.md) · [产品与交互设计](DESIGN.md) | 服务边界、用户流程与异常反馈 |
| 如何接入真实成员 | [插件](../PLUGINS.md) · [Antigravity](../integrations/antigravity/README.md) | 区分 V1 与旧桥 |
| 如何选人和看额度 | [任务编制](team-planning.md) · [额度来源](quota-widget-readings.md) | 偏好、实际派发与采样范围 |
| DeepSeek 为什么没有启动 | [启动前检查](core-006-readiness.md) · [一次性授权](core-005-launch.md) | 仅在使用对应通道时查阅 |

## 历史和实验资料

- [早期架构与调研](history/MVP.md)、[阶段一冻结契约](v1/V1-CONTRACT.md)、[旧数据处置记录](v1/S0-HISTORY-DISPOSITION.md)用来复盘设计。契约中的固定人选和测试仓库只适用于原阶段。
- [唤醒探针](../integrations/deepseek/README-wake-probe.md)、[试点说明](../platform-pilot/README.md)和[试点使用说明](../platform-pilot/使用说明.md)用于研究，不作为正式启动入口。

## 更新规则

权限变更先核对 Owner 授权和实际接口。行为变更同步更新对应主文档与验收证据，其他页面只链接。每份实测记录写日期、版本、环境和未验证项。发现文档与运行情况冲突时，保留差异并在验收清单登记。不要把机器路径、令牌、登录链接或原始会话日志提交到仓库。
