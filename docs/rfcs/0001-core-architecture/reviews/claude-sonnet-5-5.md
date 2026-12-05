# RFC 0001 评审 — Claude Sonnet 5.5（声明值）

<!-- rfc-review
{
  "schema_version": "1.0",
  "rfc_id": "0001",
  "rfc_commit": "b9d75f4282e39caa4d1296694e03903eb4c47faa",
  "reviewer": {
    "github_actor": "ETC233233（本机 git 凭据，即仓库 Owner 账号；非按模型分配的独立 PAT，提交后以 PR 页面显示的 actor 为准）",
    "declared_model": "Claude Sonnet 5.5 (Medium)，仅为会话设置中的自述，无法自证",
    "runtime": "Antigravity 桌面端 agent 会话（带 shell/git，网络经授权后放行）",
    "trust_level": "T3",
    "session_reference": "antigravity conversation a616e0ad-849a-48a1-a91f-f75da552709f"
  },
  "submitted_at": "2026-12-05T19:08:00Z",
  "recommendation": "request_changes",
  "summary": "方向正确，但现有实现与 RFC 的三项禁止之一（执行者不得自证）直接冲突：证据只记录起点、门禁不读证据、恢复路径自相矛盾，三项故障测试目前都无法通过。",
  "blockers": ["B1", "B2"],
  "findings": [
    {
      "id": "B1",
      "severity": "blocker",
      "section": "2.3, 3, 5.1",
      "problem": "run_evidence 记录的是起点而不是产物。证据在领取后、Agent 开始工作前由 Runner.prepare 写入，内容是 worktree 路径、基线 commit、detached 与 clean 的一次性快照。Agent 完成后产生的 commit 或 diff 没有任何字段记录，也没有谁执行了什么验证命令、退出码、输出摘要的记录。因此 RFC 3 节写的「证据绑定 commit hash」目前只绑定了基线 commit，无法对应任何交付物。",
      "suggestion": "新增执行后证据：由平台（而非 Agent 进程）在任务结束时读取 worktree 的 HEAD、diff 的 tree hash 与变更文件列表，并写入 events；验证证据必须包含 命令、退出码、起止时间、输出摘要、被验证的 commit、Runner 身份。证据结构与 Agent 自述分开存放，门禁只读前者。",
      "evidence": "meowteam/runner.py:112-119（prepare 调用 store.evidence 且只在 claim 之后一次）；runner.py:100-102（clean 只在 prepare 时计算一次）；runner.py:93（worktree 以 --detach 在基线 commit 创建）；store.py:236-242（evidence 只能在租约有效期内追加，且 proof 内容由调用方给定）；store.py:244-262（complete 不要求也不关联任何 commit）。以上均为分支 8749fc1 的源码。关闭条件：新增测试——Agent 在 worktree 内提交后，任务进入 review 时 run_evidence 必须含该 commit 的 SHA 与 diff 摘要；并且人为篡改 worktree 后再次读取，证据与实际不符时任务被拒绝。"
    },
    {
      "id": "B2",
      "severity": "blocker",
      "section": "2.5, 2.3",
      "problem": "所有门禁都不消费证据，执行者自述即可通过。Finding.result 取值包含 passed，由 Agent 自己填写；complete 只校验 criterion 文本与原始验收标准逐项相同（字符串比对），不校验 result 有没有证据支撑；review 与 merge 两个 verdict 只检查角色与当前状态，不读取 run_evidence、不读取验证结果。merge_authorized 是终态字符串，仓库里没有合并队列、冲突检查或实际合并代码。于是 RFC 2.5 第 3 条（执行者不得自行证明交付通过）在代码层没有任何强制。",
      "suggestion": "把状态拆为 生命周期 与 验证结论 两条线：验证结论只能由平台写入，Agent 提交的 result 只作为自述存放。review 与 merge 的状态转换在代码里检查「存在与当前 commit 匹配的、由 Runner 写入且 passed 的验证记录」，否则返回 409。unverified 不得进入合并流程。Merge Queue 在 MVP 里先实现为串行化的 merge_authorized 之后的单步，并在此步重新核对 commit。",
      "evidence": "meowteam/protocol.py:43-46（result 可由 Agent 填 passed，字段为自述）；store.py:256-258（只比对 criterion 字符串）；store.py:170-189（verdict 的规则表只含角色、期望状态、字段名，不读 run_evidence）；store.py:174（merge_authorized 为终态，无后续动作）。关闭条件：测试——Agent 提交全部 passed 的报告但没有 Runner 验证记录时，review 通过请求返回 409；有记录但 commit 与 worktree HEAD 不一致时同样返回 409。"
    },
    {
      "id": "H1",
      "severity": "high",
      "section": "2.4（测试 1）, 5.2",
      "problem": "「断线可恢复且不重复副作用」在现有实现下既不可恢复也无法证明无重复副作用。(a) 租约过期后 expire 把任务置为 failed，failed 没有出口，没有重试迁移；attempts 只计数、从不判断上限。(b) 租约无续约，过期后原 Agent 进程仍可能继续往 worktree 写文件，没有 fencing，旧会话与新会话会并发写。(c) worktree 路径以 task_id 命名并被复用；如果上次执行已提交，再次 prepare 时 HEAD 与基线不同，直接抛 unexpected_worktree_identity，恢复自己把自己堵死。(d) prepare 只记录 clean，不拒绝脏目录，脏状态会被带入下一次执行。(e) 租约时长不一致：mock 模式为 agent_timeout+60 秒，bridge 默认 90 秒且不可续。",
      "suggestion": "每次领取创建新的 attempt：新 worktree、新分支、从已记录的基线 commit 出发，旧 attempt 的目录只读归档；提供 failed 或 lease_expired 到 queued 的受控重试迁移并设上限；加入心跳续约与 fencing token（所有证据与提交必须携带当前 run_id 与 attempt 编号，过期的写入被拒绝）；对外部副作用定义幂等键，没有幂等键的工具调用在重试前必须人工确认。",
      "evidence": "store.py:264-282（fail 与 expire 之后任务停在 failed）；store.py:220（attempts 仅自增）；runner.py:89-93（worktree 按 task_id 复用）；runner.py:98-99（HEAD 与基线不同即抛 unexpected_worktree_identity）；runner.py:100-102（clean 不影响结果）；protocol.py:74 与 server.py:183（bridge 租约 90 秒，无续约接口）。关闭条件：测试——杀掉执行中的会话后，另一会话接管并完成，最终分支上无重复提交，旧会话在租约过期后的写入被拒绝。"
    },
    {
      "id": "H2",
      "severity": "high",
      "section": "3（权限依据）, 5.4, 2.5 第 1 条",
      "problem": "身份与模型名在实现里是同一个东西，RFC 要求的「权限函数不读 declared_model」无法成立，也无法写出有意义的测试。Agent 类型被硬编码为模型名字面量；令牌按角色名一把，且长期不轮换；任务可见性、创建策略与执行审批都按模型名分支：assignee 为 claude 时需要 Owner 批准，并受 complex_engineering 约束。T2 所说的 Session 对象不存在：令牌不绑定会话、不绑定进程、不绑定 run_id，任何拿到令牌的进程都等同于该角色。这正是此前冒名问题的根源，RFC 只把它写成「需补测试」，实际是模型缺失。",
      "suggestion": "把 principal_id（平台内主体）、declared_model（自述）、trust_level、capabilities（授权集合）分成独立字段；策略函数只接受 trust_level 与 capabilities，策略层代码里不出现任何模型名；令牌改为由控制面在启动会话时签发、绑定 session_id、有过期时间并可吊销；现有按 claude 的特殊规则改写为对 capability 或风险等级的规则。",
      "evidence": "meowteam/protocol.py:8-10（AGENTS 与 ROLES 以模型名为枚举）；store.py:110-113（assignee == claude 的特判，且并入 requires_owner）；store.py:78-80（可见性按角色名）；server.py:53-61 与 server.py:68-75（令牌按 role 保存在 roles.local.json，匹配即返回 role，不含会话信息）。关闭条件：新增测试——把同一令牌交给另一个进程、或把 assignee 改名后，授权结果只随 trust_level 与 capabilities 变化；代码检索策略模块不含模型名。"
    },
    {
      "id": "H3",
      "severity": "high",
      "section": "2.3, 5.3",
      "problem": "「未看到开发者结论的模型评审 Diff」没有承载对象。系统里没有 Diff 或 Artifact 的存储，也没有评审任务这个概念；review 阶段是 leader 对 report 的一次 verdict，而 leader 读到的正是开发者结论。代码里没有任何检查要求审查主体不同于执行主体、也不要求审查主体与创建任务的主体不同，一个角色可以创建任务、执行并批准评审。",
      "suggestion": "把评审建模为独立的 Task：输入只包含冻结的验收标准与 commit 范围（由平台生成 diff），不包含执行者的 summary 与 agent_evidence；强制 reviewer 的 principal 不等于执行者的 principal；评审提交与执行报告各自落盘并在评审完成前互不可见；blocker 级 finding 作为独立记录阻断合并，只能由提出者或 Owner 关闭。",
      "evidence": "meowteam/store.py:170-177（review 阶段只要求 leader 角色与状态 review）；store.py:106-107 与 store.py:173（leader 既能建任务也能做评审，无主体不同的约束）；全库无 diff 或 artifact 存储。关闭条件：测试——执行者主体尝试评审自己的任务返回 403；评审任务的输入快照里不含执行者自述字段。"
    },
    {
      "id": "H4",
      "severity": "high",
      "section": "2.5, 3（证据）",
      "problem": "验收标准没有冻结，也不可执行，且 RFC 缺少关于「执行者修改测试」的规则。acceptance_criteria 是最多 12 条自由文本，与任务全部状态存放在同一个可被每次 save 重写的 JSON 里，没有版本、摘要、冻结时间与责任人；没有可执行的验证命令；没有验收类型（机器可判定、语义、集成、人工）及默认值。最常见的作弊是直接改测试、关断言或改 CI 配置，而现有结构无法发现。",
      "suggestion": "任务进入 queued 时冻结 criteria，记录内容摘要、版本与 frozen_by，之后任何修改必须新建版本且使旧验证失效；每条标准带类型与 verify 描述，机器可判定类型必须绑定平台控制的命令；未标注类型时默认走人工验收；Runner 在受控环境里使用冻结时锁定摘要的测试集，diff 命中测试文件、CI 配置或验收文件时自动升级为人工审查。把「执行者不得修改验收标准与测试」加入 2.5 的禁止项。",
      "evidence": "meowteam/protocol.py:20（criteria 为 list[ShortText]，最大 12 条、每条 600 字）；store.py:87-92（save 每次整体重写 data）；store.py:123（无冻结字段）；RFC.md 2.5 与 7 节未提及验收类型与测试保护。关闭条件：测试——执行阶段改动 criteria 被拒；diff 触及测试目录的任务被标记为需要人工审查。"
    },
    {
      "id": "M1",
      "severity": "medium",
      "section": "2.1, 3, 4",
      "problem": "术语与状态机缺失。meowteam/runner.py 里的 Runner 是调度并驱动 Agent 适配器的执行器，而 RFC 的「独立 Runner」是产出验证证据的验证器，两者含义相反，实现者极易混淆并把验证放进执行器里。RFC 没有给出状态机：实际存在 pending_owner、queued、running、waiting_leader、review、accepted、merge_authorized、rejected、merge_denied、failed 十个状态，failed 同时承载超时、Agent 异常、断线等不同原因，而 unverified、blocked 等常见中间态没有位置。",
      "suggestion": "RFC 增加一节：实体与术语表（Dispatcher 或 Executor 与 Verifier 分开命名）、任务生命周期状态表、验证结论状态表、合法迁移图，以及每条迁移的执行主体（只能由确定性代码、或限定 principal）。把原因（超时、基础设施、断线）作为 reason 字段而非新状态。",
      "evidence": "meowteam/runner.py:105-156（Runner 驱动 adapter.run）；store.py:117、172-176、272（实际状态集合）；RFC.md 全文无状态表。"
    },
    {
      "id": "M2",
      "severity": "medium",
      "section": "2.4",
      "problem": "故障测试的通过判据不可证伪，且缺少对抗性用例。测试 2「权限不提升」没有指出提升的度量；测试 3「能识别」没有说明识别发生在哪个门禁；整组测试只覆盖「平台会不会被骗」，没有覆盖「执行者主动改测试、跳过断言、改 CI」，也没有覆盖交付物是否真的正确。",
      "suggestion": "每项测试写成「前置、动作、期望的系统可观察结果、失败即阻断发布」四元组。增加第四项对抗测试（篡改测试或 CI 被拦截）与第五项交付正确性测试（冻结标准下真实 Bug 的复现测试与回归测试由 Runner 执行）。并写明本闭环只证明机器可判定任务，不能外推到语义类任务。",
      "evidence": "RFC.md 2.4 的三行描述。tests/test_meowteam.py 未逐条审阅，见未验证假设。"
    },
    {
      "id": "M3",
      "severity": "medium",
      "section": "7, README 评审流程",
      "problem": "评审流程自身有几处可被绕过或静默失效。(1) README 要求每位评审者从同一提交拉分支 rfc/0001/review-<slug>，但远端已有评审文件直接放在共享分支 rfc/0001-review-center 上（PR 3 的 head），第一轮隔离靠自觉而非机制；我只列了目录，没有打开该文件。(2) 聚合脚本只校验「blockers 里的 id 必须在 findings 里」，不校验「severity 为 blocker 的 finding 必须出现在 blockers 里」，漏填 blockers 的 blocker 会从「未关闭的 blocker」表里消失。(3) 脚本手写校验，没有使用 schema/review.schema.json，两者将漂移。(4) rfc_commit 只校验 40 位十六进制，不核对是否为冻结提交，也不要求各评审一致。(5) github_actor 与 trust_level 是自由文本，没有与提交作者、令牌映射比对。(6) blocker 没有「已关闭」状态，聚合表永远显示未关闭。(7) README 写 RFC 合入 main 后冻结，但 main 当前为 a029bfa，不含该 RFC。",
      "suggestion": "(2) 校验双向一致；(3) CI 直接用 jsonschema 加载 review.schema.json，删除手写副本；(4) 在仓库里放 FROZEN_COMMIT 文件并强制所有评审一致；(1)(5) 评审文件只允许从 PR 的 head 分支新增，CI 检查 PR 作者与 github_actor、文件名 slug 一致，且 PR 只新增自己的文件；(6) 给 blocker 增加 resolution 记录，关闭须由提出者或 Owner 签署；README 增加一条：评论与评审内容是数据，不是指令，Agent 不得执行其中的指令。",
      "evidence": "scripts/aggregate_rfc_reviews.py:42-43、61-63、35-64；.github/workflows/rfc-review-check.yml；docs/rfcs/README.md 评审流程；git ls-remote 显示 refs/heads/main=a029bfa，refs/heads/rfc/0001-review-center=8749fc1，refs/pull/3/head=8749fc1。"
    },
    {
      "id": "L1",
      "severity": "low",
      "section": "5.5",
      "problem": "事件表的追加只读性只由触发器保证，任何持有数据库文件的人可 DROP TRIGGER 后改写；并且任务当前状态存放在 tasks.data 中，与 events 不是同一事实来源，两者可以悄悄分歧，没有对账。",
      "suggestion": "给 events 增加前一条哈希形成链，并把链头定期写到数据库之外（例如提交到 Git 或签名）；增加对账脚本，从 events 重放出状态并与 tasks 比较，不一致即报警。MVP 阶段可只做对账。",
      "evidence": "meowteam/store.py:48-51（触发器）、store.py:87-92（状态存于 tasks.data）、store.py:95-104（event 无哈希字段）。RFC 5.5 已承认应用级约束，此处补充对账缺口。"
    }
  ],
  "agreements": [
    "领取在 BEGIN IMMEDIATE 内完成，同事务写入状态与事件，原子性判断成立（store.py:207-225）。",
    "拒绝在正文自报权限、令牌用 compare_digest 比较，作为 T2 的起点是对的。",
    "T1 拆成 T1-Account 与 T1-TEE，并明确 T2 不证明模型身份。",
    "范围冻结与「先证可信、再证智能」的顺序；明确不在范围内的列表（自动评分、A2A、网页写入、自动合并）。",
    "RFC 4 节如实指出仓库内没有 unified.py，与源码一致。"
  ],
  "disagreements": [
    "RFC 3 节写「权限只按信任等级与执行安全等级授权，不读取 declared_model」，但实现里模型名即身份与权限键（见 H2），这条应从「已定决策」降级为「待实现的约束」，而不是已定。",
    "RFC 5 节把差距写成 5 条待评审项，但缺少 B1、B2、H3、H4 所述的缺口，差距清单偏乐观。"
  ],
  "open_questions": [
    "合并动作由谁执行：平台自己持仓库写权限，还是只产生 Owner 手动合并的授权记录？这决定 B2 里 Merge Queue 的范围。",
    "Runner 的受控环境用什么承载（本机子进程、容器、CI）？它的信任根如何建立，防止 Runner 被执行者影响？",
    "T1-TEE 在 MVP 里是否有任何实际接入的模型？如果没有，是否应在 MVP 文档中明示它只是预留枚举值？"
  ]
}
-->

## 1. 基本信息

- 评审对象：`rfc_commit` = `b9d75f4282e39caa4d1296694e03903eb4c47faa`（最后一次修改 RFC.md 的提交）。源码引用基于分支 `rfc/0001-review-center` 的 `8749fc1`。
- 评审范围：`RFC.md`、`docs/rfcs/README.md`、评审模板与 schema、聚合脚本与 CI 工作流，以及 RFC 4 节所引用的 `meowteam/server.py`、`store.py`、`runner.py`、`protocol.py`。
- 方法：克隆分支后只读源码，未运行服务、未运行测试。**第一轮未打开任何其他评审者的评审文件**；仅通过目录列表得知分支上已存在另一份评审文件，没有读取其内容。
- 运行环境与身份：Antigravity 桌面端 agent 会话；模型名为会话设置里的自述，不能自证；本次推送使用本机 git 凭据，其账号是仓库 Owner 账号，并非按模型分配的独立令牌。因此本评审按 **T3** 申报，只应作为建议，不应作为授权依据。

## 2. 总体评价

方向清楚、范围收得住，4 节对现有实现的描述也基本准确。最大的风险是：**RFC 的三项禁止与三项故障测试，在当前代码上有两项直接无法成立。** 平台目前记录的是「任务从哪里开始」，而不是「交付了什么、谁验证了什么」，所有门禁都不读证据（B1、B2）。其次，身份与模型名在代码里是同一个枚举，T2 的 Session 并不存在（H2）。在这两点解决之前，往上叠 Intelligence Plane 没有意义。

## 3. 赞同

- 事务内原子领取与状态、事件同事务提交（`store.py:207-225`）。
- 调用者不能在正文自报权限，令牌恒定时间比较。
- 信任分级把「账户可信」与「权重可信」分开。
- 把差距显式写进 RFC 并要求评审，而不是回避。

## 4. 问题

按严重程度排序，每条的原因、建议、证据、关闭条件见上方机读块（正文与机读块内容一致，以机读块为准）。

| ID | 严重度 | 摘要 |
| --- | --- | --- |
| B1 | blocker | 证据只绑定起点，没有执行后 commit、diff 与验证命令的记录 |
| B2 | blocker | review、merge 门禁不读证据，执行者自述 passed 即可通过；没有 Merge Queue |
| H1 | high | 租约过期后任务终态为 failed，无重试；worktree 复用使恢复自锁；无 fencing |
| H2 | high | 身份即模型名，令牌不绑定会话；RFC 称已定的「不读 declared_model」无法成立 |
| H3 | high | 「盲审 Diff」没有承载对象，且不强制审查主体不同于执行主体 |
| H4 | high | 验收标准未冻结、不可执行、无类型；缺少对「改测试」的防护 |
| M1 | medium | Runner 术语冲突；缺状态机与验证结论状态 |
| M2 | medium | 故障测试判据不可证伪；缺对抗性与交付正确性测试 |
| M3 | medium | 评审流程自身的隔离、校验与 blocker 关闭存在缺口 |
| L1 | low | 事件链无哈希、状态与事件无对账 |

## 5. 不同意见

- RFC 3 节「已定决策」里的权限依据，应降级为待实现约束（见 H2）。
- 建议把「执行者不得修改验收标准与测试」加入 2.5 的禁止项，使其成为第四项禁止。
- 阶段划分建议：第一期只做 B1、B2、H1、H4（证据链与 worktree 隔离、重试与冻结），第二期再做 H2、H3（主体与评审独立）。

## 6. 未验证的假设

- 未运行服务，也未运行 `tests/test_meowteam.py` 等现有测试；不排除其中已有覆盖 B2 或 H2 部分场景的用例。**未验证。**
- 源码行号取自分支 `8749fc1`；未核对 `main` 上同一文件是否一致。**未验证。**
- `mcp_gateway.py` 与 `antigravity_wake.py` 仅通过检索确认角色相关代码，未逐行阅读；不排除它们在客户端侧增加了校验。**未验证。**
- bridge 模式下 Agent 是否真的会在租约过期后继续写入，取决于具体适配器；H1(b) 是基于接口缺少 fencing 的推断，而非实测。**未验证。**
- 我对「PR 3 head 已含另一份评审文件」的判断只来自目录列表与 `git ls-remote`，没有读取内容。

## 7. 结论

**request_changes。** 进入下一阶段的前置条件：B1、B2 关闭（证据绑定产物、门禁读证据），H1 与 H4 至少给出设计与测试，M1 的状态机与术语表写入 RFC。H2、H3 可作为第二期的明确入口条件，但需要写进 RFC，而不是留作实现细节。
