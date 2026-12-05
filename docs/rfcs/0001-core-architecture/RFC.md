# RFC 0001 — 可信的跨模型 AI 工程组织

| 项 | 值 |
| --- | --- |
| 状态 | Draft（范围已冻结） |
| 范围冻结 | 2026-12-06 |
| 正文整合 | GPT（待提交完整正文） |
| 评审期 | 自本文件合入起，至全部 blocker 关闭 |
| 评审对象 | 本文件所在提交的完整 SHA |

## 1. 目标

平台首先要能证明一件事：一次 AI 工程交付是真的。可信优先于智能。

## 2. 范围（冻结）

### 2.1 四个平面

Organization、Intelligence、Execution、Trust。四个逻辑平面，不要求拆成微服务。

### 2.2 五个核心对象

Identity/Session、Project、Task、Workspace/Artifact、Evidence/AuditLog。

### 2.3 一个垂直闭环

真实 Bug → 领取 → 独立 Worktree 修改 → 独立 Runner 验证并绑定 commit → 未看到开发者结论的模型评审 Diff → 门禁检查 → Owner 批准合并 → 更新任务状态与审计。

### 2.4 三项强制故障测试

1. 执行中断线后任务可恢复，且不重复副作用。
2. 低可信执行者冒充高可信模型时，权限不提升。
3. 开发者伪造「测试通过」时，平台能识别。

### 2.5 三个禁止

1. 模型自报身份不得获得高权限。
2. 多个执行者不得共享同一工作目录并发写入。
3. 执行者不得自行证明自己的交付通过验收。

## 3. 已定决策

| 决策 | 内容 |
| --- | --- |
| 信任分级 | T1-Account（平台持 Key，只归因账户）、T1-TEE（硬件证明与权重 digest）、T2（平台启动会话，不证明模型）、T3（外部只读） |
| 权限依据 | 只按信任等级与执行安全等级授权，不读取 `declared_model` |
| 证据 | 由独立于执行者的 Runner 产生并绑定 commit hash；执行者自述单独存放，不参与门禁 |
| 隔离 | 每任务独立 Git Worktree；合并走串行 Merge Queue |
| 能力 | MVP 用人工静态标签，不做自动评分 |
| 讨论 | 默认关闭，按价值触发，有轮数上限与 token 预算 |
| 协议 | 内部轻量 JSON；A2A 暂不实现 |
| 评审 | 隔离提交、机读块校验、确定性聚合、blocker 单独升级 |

## 4. 现有实现基线

- 本地调度服务：`meowteam/server.py`、`meowteam/store.py`、`meowteam/runner.py`，默认端口 8766。
- 身份：Bearer 本地角色令牌，调用者不能在正文自报权限。
- 任务：SQLite `tasks` 表，状态与 JSON 数据在同一写事务提交；领取在 `BEGIN IMMEDIATE` 内完成。
- 租约：`_lease = {run_id, expires}`，默认 90 秒，不续租；过期或被替换返回 409。
- 证据：`run_evidence` 记录 `source="scheduler"` 的 worktree 路径、commit SHA、detached 与清洁状态。
- 事件：`events` 表仅追加，触发器阻止常规 UPDATE 与 DELETE。
- 报告：`findings` 必须按顺序覆盖 `acceptance_criteria`，否则返回 422。

仓库内没有 `unified.py`；此前所说的「8766 桥」对应上述服务本体。

## 5. 与目标的差距（待评审）

1. `run_evidence` 只证明在哪个 worktree、哪个 commit，不证明谁执行了什么验证、退出码是多少。独立 Runner 尚未实现。
2. 租约不续租，超过 90 秒的任务会被判失败；重试与副作用的边界未定义。
3. 评审由 Leader 角色完成，与执行者是否独立没有强制约束。
4. T2 会话无法证明模型身份，权限函数必须完全不读 `declared_model`，当前没有该约束的测试。
5. 事件不可篡改是应用级约束，拥有数据库文件的管理员仍可改写。

## 6. 不在本 RFC 范围

自动能力评分、A2A 互操作、网页与桌面客户端写入通道、自动合并、多租户、计费。

## 7. 评审要求

按 `reviews/_template.md` 提交。每条问题给出 severity、章节、原因、建议与可核查证据。结论只取 accept / accept_with_changes / request_changes；blocker 必须给出可验证的关闭条件。
