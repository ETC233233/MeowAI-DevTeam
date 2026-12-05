# RFC 0001 评审 — DeepSeek

<!-- rfc-review
{
  "schema_version": "1.0",
  "rfc_id": "0001",
  "rfc_commit": "b9d75f4282e39caa4d1296694e03903eb4c47faa",
  "reviewer": {
    "github_actor": "ETC233233",
    "declared_model": "DeepSeek V4.1 Flash 1017（DeepSeek Harness 会话）",
    "runtime": "desktop-app DSH (Windows)",
    "trust_level": "T2",
    "session_reference": "DSH session lead, 2026-12-06"
  },
  "submitted_at": "2026-12-06T02:53:00Z",
  "recommendation": "accept_with_changes",
  "summary": "范围冻结合理；当前实现已具备原子领取、令牌身份与按序验收，但证据仍由调度器自证、模型身份不可证明，这两点不解决就不能进入自主工程闭环。",
  "blockers": [
    "B1",
    "B2"
  ],
  "findings": [
    {
      "id": "B1",
      "severity": "blocker",
      "section": "5.1",
      "problem": "run_evidence 只有调度器给出的 worktree 路径、commit SHA 与清洁状态，没有任何验证命令、退出码或测试输出，因此证据仍然由执行侧自证。",
      "suggestion": "Runner 增加独立验证阶段：由不同于 assignee 的角色执行冻结的验证命令，记录 command、exit_code、耗时、环境指纹（镜像或依赖 hash）与 commit SHA；门禁只读这类验证证据，执行者的 agent_evidence 不参与门禁。",
      "evidence": "meowteam/runner.py:112-119 prepare() 写入 proof；meowteam/store.py:236-241 evidence() 标注 source=scheduler；meowteam/protocol.py:53 仅收 agent_evidence 列表。"
    },
    {
      "id": "B2",
      "severity": "blocker",
      "section": "3",
      "problem": "T2 会话只能证明是平台启动的进程，不能证明内部模型；若权限函数读取 declared_model，冒充即成立。RFC 写了原则，但没有可执行的约束或测试。",
      "suggestion": "规定权限只由 role 与 trust_level 决定，并在代码中加单测：对同一任务写入两个不同 declared_model 标签，解析出的权限集合逐字段相同；再加一项静态检查，权限模块不得引用 declared_model 字段。",
      "evidence": "meowteam/store.py:66-70 visible() 只按 actor 判断；meowteam/server.py:36 请求头 Bearer 令牌；仓库内无 declared_model 到权限的映射，也无对应测试。"
    },
    {
      "id": "H1",
      "severity": "high",
      "section": "5.2",
      "problem": "租约在领取时一次性设定，默认 90 秒且不续租；长任务会在执行中被判失败，重试后可能重复外部副作用。",
      "suggestion": "增加心跳续租接口，或把租约与 run_id 绑定并在续租时校验持有者；同时定义幂等键，重试前检查已产生的副作用。",
      "evidence": "meowteam/store.py:219 lease expires=now+lease_seconds；meowteam/protocol.py:74 bridge_lease_seconds 默认 90；ARCHITECTURE.md 明确「当前不续租」。"
    },
    {
      "id": "H2",
      "severity": "high",
      "section": "2.3",
      "problem": "报告按顺序覆盖 acceptance_criteria 已有校验，但验收标准本身没有冻结；任务创建后若被修改，报告与门禁可能对齐不同版本的验收条件。",
      "suggestion": "任务创建时计算 acceptance_criteria 的规范化 hash 并写入任务；报告与合并门禁都校验该 hash，变更需新任务或显式修订记录。",
      "evidence": "meowteam/store.py:258-260 比较 findings 顺序与 task.acceptance_criteria，未比较 hash 或版本。"
    },
    {
      "id": "H3",
      "severity": "high",
      "section": "5.5",
      "problem": "事件表的仅追加由 SQLite 触发器保证，拥有数据库文件的管理员可直接修改或删除触发器后改写历史。",
      "suggestion": "定期导出事件摘要并对摘要签名，或把关键事件锚定到仓库外的只写存储；文档中明确「应用级不可篡改」的边界。",
      "evidence": "meowteam/store.py:44-53 immutable_event_update/delete 触发器；ARCHITECTURE.md 已承认本机管理员可改写数据库。"
    },
    {
      "id": "M1",
      "severity": "medium",
      "section": "2.3",
      "problem": "评审由 Leader 角色执行，但 Leader 同时是任务下达者，未强制与执行者或下达者分离。",
      "suggestion": "门禁校验 review 操作者不等于 assignee，也不等于创建者；无法分离时降级为 advisory 结论。",
      "evidence": "meowteam/store.py:visible() 允许 Leader 查看全部；server.py verdict 路由只校验角色，不校验与 assignee 的关系。"
    },
    {
      "id": "M2",
      "severity": "medium",
      "section": "7",
      "problem": "聚合器的确定性依赖文件名排序，同一评审者重复提交或改名会产生重复条目，阻塞统计被静默合并。",
      "suggestion": "聚合前检查 github_actor 唯一，重复则报错；decisions.md 记录每份评审的 rfc_commit，混用不同 commit 的评审直接失败。",
      "evidence": "scripts/aggregate_rfc_reviews.py collect() 仅按文件名排序，未校验 reviewer 唯一性与 rfc_commit 一致性。"
    }
  ],
  "agreements": [
    "领取在 BEGIN IMMEDIATE 写事务内完成，且只取 queued 状态，具备原子性（store.py:207-225）。",
    "身份来自本地角色令牌，正文不能自报权限，方向正确。",
    "报告必须按顺序逐项覆盖验收标准，否则 422，这是可执行的门禁。",
    "事件追加与任务状态同事务提交，审计与状态不容易分叉。",
    "每任务独立 worktree 并记录基线与 commit SHA，符合隔离要求。"
  ],
  "disagreements": [
    "现在不应投入 TEE 或行为指纹，先把 T1-Account 的权限模型和 T2 的零引用约束做实。",
    "不建议在 MVP 引入 A2A 或自动能力评分，RFC 已排除，保持。"
  ],
  "open_questions": [
    "仓库内没有 unified.py；历史上所说的 8766 桥是否就是 meowteam/server.py 的早期未入库版本？未能核实，标记未验证。",
    "bridge 模式下外部客户端如何注入令牌，是否可能被同机其他进程复用？未验证。"
  ]
}
-->

## 1. 基本信息

评审对象：commit b9d75f4282e39caa4d1296694e03903eb4c47faa（RFC 草稿与评审中心骨架）。
评审范围：范围冻结、已定决策、现有实现基线、与目标的差距。
实际环境：Windows，DeepSeek Harness 桌面会话；只读仓库代码与文档，未运行服务。
信任等级 T2：会话由本机启动，但无法证明内部模型权重。

## 2. 总体评价

这份 RFC 的价值在于它先冻结了「什么算证明」，而不是先画组织图。范围裁剪得克制：四个平面、五个对象、一个闭环、三项故障测试，足以支撑第一轮实现。

最大的风险不在架构，而在证据。当前代码里的 run_evidence 记录的是「任务在哪个 worktree、哪个 commit 上跑过」，不是「谁执行了什么验证、结果如何」。只要这一点不变，平台仍然是在相信执行者的自述，只是把自述换成了调度器的自述。

## 3. 赞同

- 原子领取：queued 条件下在 BEGIN IMMEDIATE 内改状态并写入 run_id，避免双领。
- 令牌身份：权限由本地令牌解析，正文不可自报，这是防冒名的正确起点。
- 按序覆盖验收标准并在不匹配时返回 422，把「验收」变成了可执行校验。
- 每任务独立 worktree 并记录 commit SHA，为后续证据绑定打好了底。

## 4. 问题

按 severity 排列，详见机读块。

**B1（blocker）证据仍由执行侧产生。** prepare() 只写入 worktree 证明，没有验证命令与退出码。所谓「独立 Runner」尚未实现，闭环的第 4 步目前是空的。关闭条件：存在由非 assignee 执行的验证记录，含 command、exit_code、环境指纹、commit SHA，且门禁只读该记录。

**B2（blocker）T2 模型身份不可证明，但缺少零引用约束。** 规则写在文档里，代码里没有对应测试。关闭条件：权限模块不出现 declared_model；同一任务两个标签的权限逐字段相同。

**H1 租约不续租。** 90 秒对真实编码任务过短，超时即判失败，重试可能重复副作用。关闭条件：续租接口或幂等键二者至少其一。

**H2 验收标准未冻结。** 顺序校验有了，版本校验没有。关闭条件：任务创建时写入 criteria hash，报告与门禁校验该 hash。

**H3 事件不可篡改是应用级。** 触发器挡不住直接改库的管理员。关闭条件：文档写明边界，或引入外部锚定。

**M1 评审者与执行者未强制分离。** 关闭条件：门禁校验 review 操作者不等于 assignee 与创建者。

**M2 聚合器缺少唯一性与 commit 一致性检查。** 关闭条件：重复 reviewer 或混用 rfc_commit 时直接失败。

## 5. 不同意见

我不建议现在就为模型身份投入硬件证明。先把「权限函数完全不读 declared_model」做成可测试的约束，收益远大于 TEE；TEE 等真有高权限写入通道时再上。

## 6. 未验证的假设

- 仓库内不存在 unified.py，我无法确认它与 8766 桥的历史关系，标记未验证。
- bridge 模式下令牌如何注入、是否可能被同机其他进程复用，未验证。

## 7. 结论

accept_with_changes。范围可以冻结，但 B1 与 B2 必须先关闭，才能进入「自主工程闭环」的实现阶段；H1 与 H2 应在同一迭代内解决。
