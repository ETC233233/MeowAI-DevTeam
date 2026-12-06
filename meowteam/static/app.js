const byId = id => document.getElementById(id);
const names = {owner: "Owner / CEO", leader: "协调员", codex: "Codex", deepseek: "DeepSeek",
  "gemini-neon": "Gemini Neon", "gemini-hydrogen": "Gemini Hydrogen", claude: "Claude Sonnet"};
const statuses = {pending_owner: "待 Owner 批准", queued: "已入队·待领取", running: "执行中",
  waiting_leader: "待 Leader 决策", review: "待 Leader 验收", accepted: "已验收",
  merge_authorized: "已记录合并授权", merge_denied: "合并授权被驳回", rejected: "已驳回", failed: "运行失败"};
const statusTone = s => ({queued:"st-wait",running:"st-run",pending_owner:"st-warn",waiting_leader:"st-warn",
  review:"st-rev",accepted:"st-ok",merge_authorized:"st-ok",rejected:"st-bad",merge_denied:"st-bad",failed:"st-bad"}[s]||"");
let session;
let queueMode = "unknown";
let mounts = null;
let selectedBridge = "";
const signedIn = new Map();
const ready = initialize();
let active;
let lastDetail;
let lastList;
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
  const prefix = mounts ? "/api/hub/" + encodeURIComponent(session.bridge) : "/api/v1";
  const response = await fetch(prefix + path, options);
  const data = await response.json();
  if (!response.ok) throw new Error(typeof data.detail === "string" ? data.detail : JSON.stringify(data.detail));
  return data;
}

function notice(message = "") { byId("notice").textContent = message; }

function statusLabel(task) {
  const label = statuses[task.status] || task.status;
  return queueMode === "mock" ? "演练记录 · " + label : label;
}

function availableRoles() {
  if (queueMode !== "bridge") return [];
  if (mounts) return mounts.get(selectedBridge)?.allowed_assignees || [];
  if (location.port === "8766") return ["gemini-neon", "gemini-hydrogen", "claude"];
  if (location.port === "18765") return ["deepseek"];
  return [];
}
function renderMembers(roles) {
  const strip = byId("member-strip");
  const items = [
    ["Gemini Neon", roles.includes("gemini-neon") ? "可派单" : "在 8766 桥", roles.includes("gemini-neon") ? "st-wait" : ""],
    ["Claude Sonnet", roles.includes("claude") ? "待 Owner 逐单审批" : "在 8766 桥", roles.includes("claude") ? "st-warn" : ""],
    ["DeepSeek", roles.includes("deepseek") ? "可派单·唤醒未验证" : "在 18765 桥", roles.includes("deepseek") ? "st-wait" : ""],
    ["Gemini Hydrogen", roles.includes("gemini-hydrogen") ? "可派单·自动唤醒" : "在 8766 桥", roles.includes("gemini-hydrogen") ? "st-wait" : ""],
    ["Codex", "领单回报已验收·暂不开派单", ""],
  ];
  strip.replaceChildren(...items.map(([l, s, c]) => { const el = node("span", undefined, "chip " + c); el.append(node("strong", l), node("span", s)); return el; }));
  strip.hidden = queueMode !== "bridge";
}
function showMode(mode) {
  queueMode = mode;
  const banner = byId("queue-info");
  const roles = availableRoles();
  byId("mode").textContent = mode === "mock" ? "旧演练归档" : roles.length ? "真实派单" : "未配置的入口";
  banner.replaceChildren(node("p", mounts
    ? "真实队列：" + (mounts.get(selectedBridge)?.label || "未连接") + "。Claude 仍需逐单审批。"
    : mode === "mock"
    ? "这里只保留旧演练记录。即使显示已验收，也不是模型交付；这里不能发布任务。"
    : location.port === "18765" && roles.length
      ? "DeepSeek 独立队列：已验证领单和回报；常驻自动唤醒尚未验证。"
      : roles.length
        ? "真实派单：Neon、Hydrogen 可自动唤醒。Claude 每单由 Owner 批准。未接入模型不会被代跑。"
        : "此入口尚未验证，禁止从页面发单。"));
  if (!mounts) for (const [port, label] of [["8766", "真实入口：Gemini / Claude"], ["18765", "DeepSeek 独立入口"]]) {
    if (location.port === port) continue;
    const link = node("a", label);
    link.href = "http://127.0.0.1:" + port + "/";
    const row = node("p");
    row.append(link);
    banner.append(row);
  }
  banner.hidden = false;
  const select = byId("create").elements.assignee;
  for (const option of select.options) option.disabled = !roles.includes(option.value);
  if (!roles.includes(select.value)) select.value = roles[0] || "";
  byId("create-panel").hidden = session?.role !== "leader" || !roles.length;
  renderMembers(roles);
}

function control(task, parent) {
  if (queueMode !== "bridge") return;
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
  detail.replaceChildren(node("p", statusLabel(task), "pill " + statusTone(task.status)), node("h2", task.objective),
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
  if (task.report) {
    const box = node("div", undefined, "report-box"); box.append(node("p", task.report.summary, "preserve"));
    const raw = node("details"); raw.append(node("summary", "查看结构化报告原文 JSON"), node("pre", JSON.stringify(task.report, null, 2)));
    detail.append(node("h3", "成员回报"), box, raw);
  }
  if (task.run_evidence.length) {
    const ev = node("details"); ev.append(node("summary", "查看调度证据（" + task.run_evidence.length + "）"), node("pre", JSON.stringify(task.run_evidence, null, 2)));
    detail.append(ev);
  }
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
    const listKey = JSON.stringify([data.tasks.map(t => [t.task_id,t.objective,t.status,t.assignee]),active]);
    if (listKey !== lastList) {
    const focused = list.contains(document.activeElement) ? document.activeElement.dataset.taskId : null;
    const entries = data.tasks.map(task => {
      const button = node("button", undefined, "task");
      button.dataset.taskId = task.task_id;
      button.setAttribute("aria-pressed", String(active === task.task_id));
      const head = node("div", undefined, "task-head");
      head.append(node("span", statusLabel(task), "pill " + statusTone(task.status)), node("span", names[task.assignee], "meta"));
      button.append(head, node("strong", task.objective), node("span", task.task_id.slice(0, 8), "identifier"));
      button.onclick = () => { active = task.task_id; eventsBefore = 0; update(); };
      return button;
    });
    list.replaceChildren(...(entries.length ? entries : [node("p", "暂无任务。", "meta")]));
    if (focused) entries.find(button=>button.dataset.taskId===focused)?.focus({preventScroll:true});
    lastList=listKey;
    }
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

function resetView() {
  active = lastDetail = lastList = before = nextBefore = undefined;
  eventsBefore = 0;
  byId("tasks").replaceChildren();
  byId("detail").replaceChildren(node("p", "选择任务查看详情。"));
  byId("session").hidden = byId("workspace").hidden = !session?.role;
  byId("login").hidden = !!session?.role;
  if (session?.role) byId("role").textContent = names[session.role];
  if (mounts) showMode("bridge");
  notice();
}
async function initialize() {
  try {
    if (location.port === "8770") {
      const res = await fetch("/api/hub/bridges", {cache:"no-store"});
      const data = res.ok && await res.json();
      if (data?.mode !== "unified_bridge" || !data.bridges?.length) throw Error("unified");
      mounts = new Map(data.bridges.map(b => [b.id,b]));
      selectedBridge = data.bridges[0].id;
      const picker = byId("bridge-select");
      picker.replaceChildren(...data.bridges.map(b => {
        const option = node("option", b.label);
        option.value = b.id;
        return option;
      }));
      picker.onchange = () => {
        selectedBridge = picker.value;
        byId("token").value = "";
        session = signedIn.get(selectedBridge);
        resetView();
        if (session) update();
      };
      byId("choose-bridge").hidden = false;
      showMode("bridge");
      return;
    }
    const res = await fetch("/health", {cache:"no-store"});
    if (!res.ok) throw Error("offline");
    showMode((await res.json()).mode);
  } catch (_) {
    byId("mode").textContent = "服务未连接";
    return false;
  }
}
byId("login").onsubmit = async event => {
  event.preventDefault();
  if ((await ready) === false) { notice("入口未就绪，请刷新后重试。"); return; }
  const token = byId("token").value.trim();
  byId("token").value = "";
  const current = {token, bridge:selectedBridge};
  session = current;
  try {
    const identity = await api("/me");
    if (session !== current) return;
    current.role = identity.role;
    if (mounts) signedIn.set(current.bridge,current);
    showMode(identity.mode);
    resetView();
    await update();
  } catch (error) { if (session === current) {session = undefined; resetView(); notice(error.message);} }
};
byId("logout").onclick = () => {
  if (mounts) signedIn.delete(selectedBridge);
  session = active = lastDetail = lastList = before = nextBefore = undefined;
  eventsBefore = 0;
  byId("session").hidden = byId("workspace").hidden = true;
  byId("login").hidden = false;
  byId("detail").replaceChildren(node("p", "选择任务查看详情。"));
  byId("token").focus();
  notice();
};
byId("create").onsubmit = async event => {
  event.preventDefault();
  const form = event.currentTarget;
  const fields = form.elements;
  if (!availableRoles().includes(fields.assignee.value)) {
    notice("当前入口不能派给该模型。");
    return;
  }
  const sendingSession = session;
  const button = event.submitter;
  button.disabled = true;
  try {
    const task = await api("/tasks", {objective: fields.objective.value, context: fields.context.value,
      acceptance_criteria: fields.criteria.value.split("\n").map(line => line.trim()).filter(Boolean),
      assignee: fields.assignee.value, risk: fields.risk.value, operation: "analysis",
      complex_engineering: fields.complex.checked, mock_request_decision: false});
    if (sendingSession !== session) return;
    form.reset();
    fields.assignee.value = availableRoles()[0];
    active = task.task_id;
    before = undefined;
    eventsBefore = 0;
    const id = task.task_id.slice(0, 8);
    notice(task.status === "pending_owner" ? `已提交（${id}）：待 Owner 批准后才会入队。`
      : task.status === "queued" ? `已入队（${id}）：已进入真实队列等待 ${names[task.assignee]} 领取，尚未开跑。`
      : `已提交（${id}）：当前状态「${statusLabel(task)}」。`);
    await update();
  } catch (error) { notice(error.message); }
  finally { button.disabled = false; }
};
byId("refresh").onclick = () => { before = undefined; update(); };
byId("older").onclick = () => { before = nextBefore; update(); };
setInterval(() => { if (session?.role) update(); }, 2500);
