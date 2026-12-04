const byId = id => document.getElementById(id);
const names = {owner: "Owner / CEO", leader: "协调员", codex: "Codex", deepseek: "DeepSeek",
  "gemini-neon": "Gemini Neon", "gemini-hydrogen": "Gemini Hydrogen", claude: "Claude Sonnet"};
const statuses = {pending_owner: "待 Owner 批准", queued: "已排队", running: "执行中",
  waiting_leader: "待 Leader 决策", review: "待 Leader 验收", accepted: "已验收",
  merge_authorized: "已记录合并授权", merge_denied: "合并授权被驳回", rejected: "已驳回", failed: "运行失败"};
let session;
let active;
let lastDetail;
let before;
let nextBefore;
let eventsBefore = 0;
let updateInProgress = false;

function node(tag, value, className) {
  const element = document.createElement(tag);
  if (value !== undefined) element.textContent = value;
  if (className) element.className = className;
  return element;
}

async function api(path, body) {
  const options = {headers: {Authorization: "Bearer " + session.token}};
  if (body !== undefined) {
    options.method = "POST";
    options.headers["Content-Type"] = "application/json";
    options.body = JSON.stringify(body);
  }
  const response = await fetch("/api/v1" + path, options);
  const data = await response.json();
  if (!response.ok) throw new Error(typeof data.detail === "string" ? data.detail : JSON.stringify(data.detail));
  return data;
}

function notice(message = "") { byId("notice").textContent = message; }

function statusLabel(task) { return statuses[task.status] || task.status; }

function showMode(mode) {
  byId("mode").textContent = mode === "mock" ? "模拟模式" : "本地桥接模式";
  byId("mock-option").hidden = mode !== "mock";
}

function control(task, parent) {
  const role = session.role;
  const decision = role === "leader" && task.status === "waiting_leader";
  const stages = {
    pending_owner: ["owner", "execution", "批准执行"],
    review: ["leader", "review", "通过验收"],
    accepted: ["owner", "merge", "记录合并授权"],
  };
  const stage = stages[task.status];
  if (!decision && stage?.[0] !== role) return;
  const form = node("form", undefined, "action");
  const label = node("label", decision ? "Leader 决策" : "理由");
  const input = node("textarea");
  input.required = true;
  input.rows = 2;
  input.maxLength = decision ? 12000 : 600;
  label.append(input);
  form.append(label);
  const actions = node("div", undefined, "row");
  const approve = node("button", decision ? "发送决策" : stage[2]);
  approve.value = "approve";
  actions.append(approve);
  if (!decision) {
    const reject = node("button", "驳回", "secondary");
    reject.value = "reject";
    actions.append(reject);
  }
  form.append(actions);
  form.addEventListener("submit", async event => {
    event.preventDefault();
    const suffix = decision ? "/decision" : "/verdict/" + stage[1];
    const body = decision ? {request_id: task.pending_decision.request_id, answer: input.value}
      : {approve: event.submitter?.value === "approve", reason: input.value};
    for (const button of actions.children) button.disabled = true;
    try {
      await api("/tasks/" + task.task_id + suffix, body);
      notice("已记录。");
      await update();
    } catch (error) { notice(error.message); }
    finally { for (const button of actions.children) button.disabled = false; }
  });
  parent.append(form);
}

function renderDetail(task, log) {
  const detail = byId("detail");
  detail.replaceChildren(node("p", statusLabel(task), "pill"), node("h2", task.objective),
    node("p", names[task.assignee] + " · " + task.risk + " · " + task.operation, "meta"),
    node("p", task.task_id, "identifier"), node("h3", "上下文"), node("p", task.context, "preserve"),
    node("h3", "验收标准"));
  const criteria = node("ul");
  for (const criterion of task.acceptance_criteria) criteria.append(node("li", criterion));
  detail.append(criteria);
  if (task.pending_decision) {
    detail.append(node("h3", "待决策"), node("p", task.pending_decision.question));
    for (const option of task.pending_decision.options) detail.append(node("p", option, "meta"));
  }
  control(task, detail);
  if (task.report) detail.append(node("h3", "Agent 报告"), node("p", task.report.summary),
    node("pre", JSON.stringify(task.report, null, 2)));
  if (task.run_evidence.length) detail.append(node("h3", "调度证据"),
    node("pre", JSON.stringify(task.run_evidence, null, 2)));
  detail.append(node("h3", "事件记录"));
  if (eventsBefore) {
    const first = node("button", "返回开头", "secondary");
    first.onclick = () => { eventsBefore = 0; update(); };
    detail.append(first);
  }
  for (const item of log.events) {
    const event = node("details");
    event.append(node("summary", "#" + item.seq + " · " + item.type + " · " + item.sender + " → " + item.recipient),
      node("pre", JSON.stringify(item, null, 2)));
    detail.append(event);
  }
  if (log.events.length === 40) {
    const more = node("button", "后续事件", "secondary");
    more.onclick = () => { eventsBefore = log.next_after; update(); };
    detail.append(more);
  }
}

async function update() {
  if (!session || updateInProgress) return;
  updateInProgress = true;
  const current = session;
  const selected = active;
  const page = before;
  const after = eventsBefore;
  try {
    const data = await api("/tasks?limit=40" + (page ? "&before=" + page : ""));
    if (session !== current) return;
    const list = byId("tasks");
    const entries = data.tasks.map(task => {
      const button = node("button", undefined, "task");
      button.setAttribute("aria-pressed", String(active === task.task_id));
      button.append(node("strong", task.objective), node("span", statusLabel(task) + " · " + names[task.assignee]));
      button.onclick = () => { active = task.task_id; eventsBefore = 0; update(); };
      return button;
    });
    list.replaceChildren(...(entries.length ? entries : [node("p", "暂无任务。", "meta")]));
    nextBefore = data.next_before;
    byId("older").hidden = !nextBefore;
    if (!selected) return;
    const [task, log] = await Promise.all([api("/tasks/" + selected),
      api("/tasks/" + selected + "/events?limit=40&after=" + after)]);
    if (session !== current || active !== selected || eventsBefore !== after) return;
    const snapshot = JSON.stringify([task, log, after]);
    if (snapshot !== lastDetail) {
      renderDetail(task, log);
      lastDetail = snapshot;
    }
  } catch (error) { if (session === current) notice(error.message); }
  finally {
    updateInProgress = false;
    if (session && (session !== current || active !== selected || before !== page || eventsBefore !== after)) update();
  }
}

byId("login").onsubmit = async event => {
  event.preventDefault();
  const token = byId("token").value.trim();
  byId("token").value = "";
  session = {token};
  try {
    const identity = await api("/me");
    session.role = identity.role;
    showMode(identity.mode);
    byId("role").textContent = names[session.role];
    byId("session").hidden = false;
    byId("login").hidden = true;
    byId("workspace").hidden = false;
    byId("create-panel").hidden = session.role !== "leader";
    notice();
    await update();
  } catch (error) { session = undefined; notice(error.message); }
};
byId("logout").onclick = () => {
  session = active = lastDetail = before = nextBefore = undefined;
  eventsBefore = 0;
  byId("session").hidden = byId("workspace").hidden = true;
  byId("login").hidden = false;
  byId("detail").replaceChildren(node("p", "选择任务查看详情。"));
  byId("token").focus();
  notice();
};
byId("fill").onclick = () => {
  const form = byId("create").elements;
  form.objective.value = "为独立演示仓库拟定 README 验收清单";
  form.context.value = "只使用调度器生成的演示仓库。先请 Leader 决定验证顺序，再提交结构化报告。";
  form.criteria.value = "列出 README 应包含的内容\n提供可执行的人工核对步骤";
  form.operation.value = "demo_worktree";
  form.ask.checked = !byId("mock-option").hidden;
};
byId("create").onsubmit = async event => {
  event.preventDefault();
  const form = event.currentTarget;
  const fields = form.elements;
  const button = event.submitter;
  button.disabled = true;
  try {
    const task = await api("/tasks", {objective: fields.objective.value, context: fields.context.value,
      acceptance_criteria: fields.criteria.value.split("\n").map(line => line.trim()).filter(Boolean),
      assignee: fields.assignee.value, risk: fields.risk.value, operation: fields.operation.value,
      complex_engineering: fields.complex.checked, mock_request_decision: fields.ask.checked});
    form.reset();
    active = task.task_id;
    before = undefined;
    eventsBefore = 0;
    notice("任务已创建。");
    await update();
  } catch (error) { notice(error.message); }
  finally { button.disabled = false; }
};
byId("refresh").onclick = () => { before = undefined; update(); };
byId("older").onclick = () => { before = nextBefore; update(); };
fetch("/health").then(response => response.json()).then(data => showMode(data.mode))
  .catch(() => { byId("mode").textContent = "服务未连接"; });
setInterval(() => { if (session?.role) update(); }, 2500);
