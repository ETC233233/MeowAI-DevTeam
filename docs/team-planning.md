# 任务编制与验证

在工作台任务页选择任务，打开「任务编制」。保存只记录当前任务的偏好，不预占名额、不启动模型。工作台本次派发以确认框内的人员、会话和任务版本为准。现有其他 API 调用方仍可使用原派发接口，保存偏好不构成全局强制策略。

## 选人方式

- 按能力推荐。先看任务类型、执行通道和独立复核资格，再优先选额度可用且有并发余量的成员。全部被额度或并发阻塞时只显示预选。当前只有 Hydrogen 可独立复核，因此这条链只能由 Neon 执行。增加候选需要实际适配器和配置支持。
- 手动指定。选择执行者和复核者。不能让同一模型自审，亦不能复用执行会话做复核。
- AI Leader 提名。Owner 在组织中绑定 Leader 的客户端、模型和会话。该会话可通过 MCP 调用 v1_propose_team，传入 task_id、kind、model、reviewer 和公开理由 reason。提名有效期 15 分钟，任务变更或绑定失效后需重新提名。工作台不主动唤醒模型。

## 数据依据

同仓库取最近 200 次有提交、证据和验证事件的已结束执行。全部候选各有至少 5 次样本时优先用通过率，同分及样本不足时参考 Terminal-Bench 4.1。样本跨任务类型，未做难度校正。公开成绩为静态快照，仅辅助判断终端开发能力，不代表协调和评审质量。

- [Gemini 4 Neon](https://deepmind.google/models/model-cards/gemini-4-neon/) 与 [Gemini 4 Hydrogen](https://deepmind.google/models/model-cards/gemini-4-hydrogen/) 模型卡使用作弊校正后的 4.1 成绩。
- [DeepSeek 更新记录](https://api-docs.deepseek.com/updates/) 的 Flash 1017 使用 4.0，仅作展示。

## 派单边界

执行前填写目标会话 ID，经确认后重新校验。验证完成后，选择独立复核会话并核对提交 SHA。客户端桥接收仅代表接单，验证和复核结果需分别检查。内置真实 Antigravity 发送端仍拒绝缺少受控授权和可验证额度上限的请求。真实上线前须打通授权、额度预留与结算，确认可信账户、仓库映射与两个独立会话，再做真实验收。不得使用模拟额度替代。

离线验证覆盖 tests/test_team_plan.py、tests/test_org_mcp.py、tests/test_v1_e2e_wiring.py 和 tests/test_m1_hydrogen_qa.py。端到端测试使用临时 Git 仓库和模拟客户端。
