"use strict";

const $ = id => document.getElementById(id);
const engine = "/api/v1/engine";
const session = "/api/hub/session";
const taskPath = id => `${engine}/tasks/${encodeURIComponent(id)}`;
const field = (form, name) => form.elements.namedItem(name);
const value = (form, key) => field(form, key).value.trim();
const profile = id => overview.profiles.models.find(m => m.model_id === id);
const nameOf = id => profile(id)?.display_name || id || "未派发";
const stamp = date => date ? new Date(typeof date === "number" ? date * 1000 : date)
  .toLocaleString("zh-CN", { month:"2-digit", day:"2-digit", hour:"2-digit", minute:"2-digit" }) : "暂无";
const short = id => id?.slice(0, 8) || "—";
const canEdit = t => t.status === "OPEN" && !t.active_attempt_id && !t.dispatch_frozen;
const idle = t => ["OPEN", "VERIFIED"].includes(t.status) && !t.active_attempt_id;

let csrf = "", view = "board", overview, selected = "", detail, draft, dirty = false;
let refreshId = 0, detailId = 0, writing = false, polling = false, noticeTimer;
let configured, candidate, chatId = 0;

function el(tag, text, cls) {
  const node = document.createElement(tag);
  if (text != null) node.textContent = text;
  if (cls) node.className = cls;
  return node;
}

function button(label, click, cls) {
  const node = el("button", label, cls);
  node.type = "button";
  node.onclick = click;
  return node;
}

function notify(text, error = false) {
  clearTimeout(noticeTimer);
  $("notice").textContent = text;
  $("notice").className = error ? "bad" : "good";
  $("notice").hidden = !text;
  if (text && !error) noticeTimer = setTimeout(() => notify(""), 6000);
}

async function api(path, {method = "GET", body, headers = {}, token, login = false} = {}) {
  if (!login && !csrf) throw new Error("请先登录");
  if (method !== "GET" && csrf) headers["X-CSRF-Token"] = csrf;
  if (token) headers.Authorization = `Bearer ${token}`;
  if (body) headers["Content-Type"] = "application/json";
  const response = await fetch(path, {
    method, headers, credentials:"same-origin", redirect:"error", body:JSON.stringify(body)
  }).catch(() => { throw new Error("服务不可达，请刷新并核对操作结果，避免重复提交"); });
  const data = await response.json();
  if (!response.ok) {
    if (response.status === 401 && !login && !token) {
      csrf = "";
      $("app").hidden = true;
      location.reload();
    }
    throw Object.assign(new Error([data.code, typeof data.detail === "string" && data.detail]
      .filter(Boolean).join(" · ") || `HTTP ${response.status}`), {code:data.code});
  }
  return data;
}
const post = (path, body = {}, headers) => api(path, {method:"POST", body, headers});

function ownerPost(form, path, body) {
  const token = value(form, "token");
  if (!token) throw new Error("需要有效的 Owner 令牌");
  field(form, "token").value = "";
  return api(path, {method:"POST", body, token});
}

async function run(action) {
  if (writing || !csrf) return;
  writing = true;
  ++refreshId;
  ++detailId;
  $("app").inert = true;
  notify("");
  try {
    await action();
  } catch (err) {
    notify(err.message, true);
  } finally {
    $("app").inert = false;
    writing = false;
    await refresh();
  }
}

function submit(id, action) {
  $(id).onsubmit = event => {
    event.preventDefault();
    run(() => action($(id), event.submitter?.value));
  };
}

function theme(name) {
  document.documentElement.dataset.theme = name;
  $("appearance").value = name;
  try { localStorage.setItem("meow.theme", name); } catch {}
}
let dark = matchMedia("(prefers-color-scheme: dark)").matches;
try { dark = (localStorage.getItem("meow.theme") || (dark ? "obsidian" : "porcelain")) === "obsidian"; } catch {}
theme(dark ? "obsidian" : "porcelain");
$("theme").onclick = () => theme($("appearance").value === "porcelain" ? "obsidian" : "porcelain");
$("appearance").onchange = e => theme(e.target.value);

async function ready(info) {
  if (!info.authenticated || !info.csrf_token) throw new Error("登录已失效");
  csrf = info.csrf_token;
  $("lock").hidden = true;
  document.querySelector("nav").hidden = $("app").hidden = $("logout").hidden = false;
  await refresh();
}

async function boot() {
  const params = new URLSearchParams(location.hash.slice(1));
  const code = params.get("bootstrap") || params.get("code");
  if (code) history.replaceState(null, "", location.pathname + location.search);
  try {
    const info = code
      ? await api(`${session}/exchange`, {method:"POST", body:{code}, login:true})
      : await api(session, {login:true});
    return await ready(info);
  } catch (err) {
    if (err.code !== "NO_BROWSER_SESSION") $("login-error").textContent =
      err.code === "BOOTSTRAP_EXPIRED_OR_USED" ? "登录链接已过期或已使用" : err.message;
  }
  try {
    configured = (await api(`${session}/password-status`, {login:true})).configured;
    $("password-login-btn").textContent = configured ? "密码登录" : "设置密码并登录";
    $("workbench-password").autocomplete = configured ? "current-password" : "new-password";
    $("password-login-btn").disabled = false;
  } catch (err) {
    $("login-error").textContent = err.message;
  }
}

$("login").onsubmit = async event => {
  event.preventDefault();
  const password = $("workbench-password").value;
  $("login").reset();
  $("password-login-btn").disabled = true;
  try {
    await ready(await api(`${session}/password-${configured ? "login" : "setup"}`,
      {method:"POST", body:{password}, login:true}));
  } catch (err) {
    $("login-error").textContent = err.message;
  } finally {
    $("password-login-btn").disabled = false;
  }
};
$("logout").onclick = async () => {
  try {
    await post(`${session}/logout`);
    location.reload();
  } catch (err) { notify(err.message, true); }
};

function navigate(tab) {
  view = tab.dataset.view;
  document.querySelectorAll("[data-view]").forEach(n => n.removeAttribute("aria-current"));
  tab.setAttribute("aria-current", "page");
  document.querySelectorAll(".view").forEach(n => n.hidden = n.id !== view);
  $("title").textContent = tab.textContent;
  document.querySelectorAll('#app input[type="password"]').forEach(n => n.value = "");
  notify("");
  refresh();
}
document.querySelectorAll("[data-view]").forEach(n => n.onclick = () => navigate(n));

async function refresh() {
  if (!csrf || writing) return;
  const id = ++refreshId;
  $("sync").textContent = "同步中…";
  try {
    const data = await api(`${engine}/overview`);
    if (id !== refreshId) return;
    overview = data;
    if (view === "board") {
      updateRoute($("composer"));
      if (!selected && data.tasks.length && !dismissed && !matchMedia("(max-width:800px)").matches) {
        selected = (data.tasks.find(t => t.active_attempt_id) || data.tasks[0]).task_id;
      }
      renderTasks();
      if (selected) await loadTask(selected);
    } else if (view === "clients") {
      await loadClients(id);
    } else if (view === "approval") {
      approvals();
    } else {
      timeline($("audit"), data.events, true);
      await loadDeepSeekSettings(id);
    }
    if (id === refreshId) $("sync").textContent = "已同步 · " + new Date().toLocaleTimeString("zh-CN", {hour12:false});
  } catch (err) {
    if (id === refreshId) $("sync").textContent = "同步失败 · " + err.message;
  }
}
$("refresh").onclick = refresh;
setInterval(async () => {
  if (document.hidden || polling || writing || !csrf) return;
  polling = true;
  try { await refresh(); } finally { polling = false; }
}, 8000);

const states = {
  RUNNING:["运行中","good"], DISPATCHING:["派发中","good"], QUEUED:["排队中","good"],
  RECONCILING:["待核对","warn"], SUBMITTED:["待验证","warn"], FAILED:["失败","bad"],
  CANCELLED:["已取消","quiet"], READONLY:["只读完成","good"], OPEN:["待派发",""],
  VERIFIED:["已验证",""], MERGED:["已合并","good"], CLOSED:["已关闭","quiet"], FROZEN:["已冻结","warn"]
};
function status(t) {
  if (t.active_attempt_id) return t.last_attempt_status || "DISPATCHING";
  if (t.status !== "OPEN") return t.status;
  if (t.dispatch_frozen) return "FROZEN";
  if (t.last_failure_reason === "readonly_completed_slot_released") return "READONLY";
  return t.last_attempt_status === "VERIFIED" ? "OPEN" : t.last_attempt_status || "OPEN";
}
function badge(key) {
  const [label, tone] = states[key] || [key, "quiet"];
  return el("span", label, `tag ${tone}`);
}

function renderTasks() {
  const query = $("search").value.trim().toLowerCase();
  const items = overview.tasks.filter(t =>
    [t.objective, t.task_id, t.repo_ref, nameOf(t.last_model_id)].join(" ").toLowerCase().includes(query));
  $("count").textContent = items.length + (overview.tasks.length === 50 ? " · 最近 50 项" : "");
  const nodes = [];
  for (const key of Object.keys(states)) {
    const group = items.filter(t => status(t) === key);
    if (!group.length) continue;
    nodes.push(el("h3", `${states[key][0]}  ·  ${group.length}`, "group"));
    for (const t of group) {
      const row = button("", () => selectTask(t.task_id), "task");
      row.setAttribute("aria-pressed", String(selected === t.task_id));
      const meta = el("div", null, "task-meta");
      meta.append(badge(key), el("span", nameOf(t.last_model_id)), el("time", stamp(t.last_attempt_at || t.updated_at)));
      row.append(el("strong", t.objective), meta);
      nodes.push(row);
    }
  }
  $("tasks").replaceChildren(...(nodes.length ? nodes : [el("p", query ? "未找到匹配的任务" : "在上方创建第一项任务", "empty")]));
}
$("search").oninput = () => overview && renderTasks();

let dismissed = false;
async function selectTask(id, force = false) {
  if (dirty && !force && !confirm("离开后将放弃未保存的修改，继续吗？")) return;
  ++detailId;
  selected = id;
  dismissed = !id;
  detail = draft = null;
  dirty = false;
  $("detail").hidden = true;
  $("empty").hidden = false;
  $("empty").textContent = id ? "正在读取任务…" : "选择左侧任务，查看执行进度和 AI 回复。";
  $("edit").open = $("owner-actions").open = false;
  $("close-task").reset();
  $("dispatch").reset();
  renderTasks();
  if (id) {
    await loadTask(id);
    if (selected === id && matchMedia("(max-width:800px)").matches) $("drawer").scrollIntoView();
  }
}
$("dismiss").onclick = () => selectTask("");

async function loadTask(id) {
  const version = ++detailId;
  try {
    const data = await api(taskPath(id));
    if (version !== detailId || id !== selected) return;
    // Detail contains the first 100 events. Continue strictly within this task.
    const events = data.events;
    if (events.length === 100) {
      let cursor = events.at(-1).seq;
      while (true) {
        const query = new URLSearchParams({task_id:id, after_seq:cursor, limit:500});
        const page = await api(`${engine}/events?${query}`);
        if (version !== detailId || id !== selected) return;
        events.push(...page.events);
        if (page.events.length < 500) break;
        cursor = events.at(-1).seq;
      }
    }
    if (data.task.task_id !== selected) throw new Error("任务标识不匹配");
    detail = data;
    renderDetail(data);
  } catch (err) {
    if (version !== detailId) return;
    $("empty").textContent = `任务详情同步失败 · ${err.message}`;
    $("empty").hidden = false;
  }
}

function timeline(container, events, audit = false) {
  const open = new Set(Array.from(container.querySelectorAll("details[open]"), n => n.dataset.seq));
  const nodes = [...events].reverse().map(e => {
    const node = el("details", null, "event");
    node.dataset.seq = e.seq;
    node.open = open.has(String(e.seq));
    const summary = el("summary", `${e.event_type} · ${e.source}`);
    summary.append(el("small", [stamp(e.created_at), audit && e.task_id, e.attempt_id && `执行 ${short(e.attempt_id)}`]
      .filter(Boolean).join(" · ")));
    node.append(summary, el("pre", JSON.stringify(e.payload_summary, null, 2)));
    if (e.evidence_ref) node.append(el("code", e.evidence_ref));
    return node;
  });
  container.replaceChildren(...nodes);
}

function renderDetail({task:t, attempts, events}) {
  const a = attempts.find(item => item.attempt_id === t.active_attempt_id) || attempts[0];
  const key = status({...t, last_attempt_status:a?.status, last_failure_reason:a?.failure_reason});
  $("empty").hidden = true;
  $("detail").hidden = false;
  $("summary").replaceChildren(badge(key), el("h2", t.objective),
    el("p", [nameOf(a?.model_id), t.repo_ref, t.base_sha, t.verify_cmd_id].filter(Boolean).join(" · ")),
    el("code", t.task_id));
  if (t.close_reason || t.freeze_reason) $("summary").append(el("p", t.close_reason || t.freeze_reason));
  if (!dirty && draft?.updated_at !== t.updated_at) fillEditor(t);
  for (const input of $("editor").querySelectorAll("input,textarea")) input.readOnly = !canEdit(t);
  $("save").disabled = !canEdit(t);
  $("edit-state").textContent = !canEdit(t) ? "当前状态只读" :
    dirty && draft.updated_at !== t.updated_at ? "任务已更新，请重新载入" : dirty ? "尚未保存" : "";
  $("owner-actions").hidden = !idle(t);
  $("owner-actions").querySelector("summary").textContent = t.status === "VERIFIED" ? "关闭或退回任务" : "关闭任务";
  $("reopen").hidden = t.status !== "VERIFIED";
  $("dispatch").hidden = !idle(t) || t.dispatch_frozen;
  $("send").textContent = t.status === "VERIFIED" ? "派发复核" : a ? "重派" : "派发";
  $("send").disabled = dirty;
  updateRoute($("dispatch"), t.status === "VERIFIED");

  const reports = [el("h3", "AI 回复与报告")];
  for (const event of [...events].reverse()) {
    const p = event.payload_summary;
    const content = p.final_message || p.report || p.summary || p.message || p.progress_summary;
    if (!content) continue;
    const box = el("div", null, "report");
    const model = attempts.find(item => item.attempt_id === event.attempt_id)?.model_id;
    box.append(el("small", `${model ? nameOf(model) : event.source} · ${stamp(event.created_at)} · ${short(event.attempt_id)}`),
      el("article", typeof content === "string" ? content : JSON.stringify(content, null, 2)));
    reports.push(box);
  }
  if (reports.length === 1) reports.push(el("p", "尚未收到执行报告。"));
  $("reports").replaceChildren(...reports);
  $("attempts").replaceChildren(...attempts.map(item => {
    const row = el("div", null, "attempt");
    const completed = item.failure_reason === "readonly_completed_slot_released";
    row.append(badge(completed ? "READONLY" : item.status), `  ${nameOf(item.model_id)} · ${short(item.attempt_id)}`,
      el("small", [stamp(item.updated_at), item.client_entrypoint, item.commit_sha, !completed && item.failure_reason,
        item.evidence_ref].filter(Boolean).join(" · ")));
    return row;
  }));
  timeline($("timeline"), events);
}

function fillEditor(task) {
  draft = task;
  dirty = false;
  for (const key of ["objective","context","repo_ref","acceptance_criteria"]) {
    field($("editor"), key).value = key === "acceptance_criteria" ? task[key].join("\n") : task[key];
  }
}
$("editor").oninput = () => {
  dirty = true;
  $("edit-state").textContent = "尚未保存";
  $("send").disabled = true;
};
$("discard").onclick = () => selectTask(selected);

function fields(form) {
  const objective = value(form, "objective");
  if (!objective) throw new Error("请填写目标");
  const acceptance_criteria = value(form, "acceptance_criteria").split("\n").map(s => s.trim()).filter(Boolean);
  if (acceptance_criteria.length > 12 || acceptance_criteria.some(c => c.length > 600)) {
    throw new Error("验收标准最多 12 条，每条不超过 600 字");
  }
  return {objective, acceptance_criteria, context:value(form,"context"), repo_ref:value(form,"repo_ref")};
}

submit("editor", async form => {
  const patch = fields(form);
  if (!patch.acceptance_criteria.length) throw new Error("请至少填写一条验收标准");
  const updated = await api(taskPath(selected), {
    method:"PATCH", body:patch, headers:{"X-Task-Revision":draft.updated_at}
  });
  fillEditor(updated);
  $("edit").open = false;
  notify("已保存修改并写入审计日志");
});

function options(select, models, placeholder) {
  const ids = models.map(m => m.model_id);
  const signature = JSON.stringify([placeholder, ids]);
  if (select.dataset.options === signature) return;
  const previous = select.value;
  select.replaceChildren(new Option(placeholder, ""), ...models.map(m => new Option(m.display_name, m.model_id)));
  if (ids.includes(previous)) select.value = previous;
  select.dataset.options = signature;
}

function updateRoute(form, qa = false) {
  const create = form === $("composer"), profiles = overview.profiles;
  const active = profiles.models.filter(m => m.status === "ACTIVE");
  const reviewers = active.filter(m => profiles.qa_route_models.includes(m.model_id));
  const model = field(form, "model");
  options(model, qa ? reviewers : active.filter(m => profiles.active_route_models.includes(m.model_id)),
    create ? "仅建单 · 选择模型派发" : qa ? "选择复核模型" : "选择执行模型");
  model.required = !create;
  const reviewer = field(form, "reviewer");
  options(reviewer, reviewers.filter(m => m.model_id !== model.value), "自动匹配");
  reviewer.parentElement.hidden = qa;
  const target = field(form, "conversation_id");
  target.parentElement.hidden = profile(model.value)?.pool === "work_codex";
  if (create) {
    $("new-route").hidden = !model.value;
    $("create").textContent = model.value ? "建单并派发" : "＋ 建单";
  }
}
for (const [id, container] of [["composer","new-route"],["dispatch","task-route"]]) {
  $(container).append($("route").content.cloneNode(true));
  field($(id), "model").onchange = () => updateRoute($(id), id === "dispatch" && detail?.task.status === "VERIFIED");
}
$("expand").onclick = () => {
  $("options").hidden = !$("options").hidden;
  $("expand").setAttribute("aria-expanded", String(!$("options").hidden));
};
function route(form, qa = false) {
  const model = value(form, "model");
  return {model, conversation:value(form,"conversation_id"), plan:{
    mode:"manual", kind:value(form,"kind"), model:qa ? "" : model, reviewer:qa ? model : value(form,"reviewer")
  }};
}

async function dispatch(t, {model, conversation, plan}) {
  if (dirty) throw new Error("请先保存任务修改");
  const input = {...plan, task_id:t.task_id};
  const preview = await post(`${engine}/team/preview`, input);
  const qa = t.status === "VERIFIED";
  const blockers = [...preview.blockers, ...preview.runtime];
  if (blockers.length) throw new Error(blockers.join("；"));
  if (preview.revision !== t.updated_at || preview.stage !== (qa ? "qa" : "execute") ||
      (qa ? preview.reviewer : preview.model) !== model || !preview.reviewer ||
      (input.reviewer && input.reviewer !== preview.reviewer)) {
    throw new Error("任务或人选已变化，请核对后再派发");
  }
  if (preview.needs_conversation && !conversation) throw new Error("请填写目标会话 ID");
  if (profile(model)?.pool === "claude" && !confirm(`本次调用 ${nameOf(model)} 已获得 Owner 逐单授权？`)) return;
  const body = {
    task_id:t.task_id, model,
    selection:{...input, revision:preview.revision, selected_model:preview.model, selected_reviewer:preview.reviewer},
    ...(preview.needs_conversation ? {conversation_id:conversation} : {client_entrypoint:"codex_cli_exec"}),
    ...(qa ? {target_commit_sha:preview.sha} : {})
  };
  const result = await post(`${engine}/${qa ? "qa/" : ""}dispatch`, body, {"Idempotency-Key":`ui-${crypto.randomUUID()}`});
  if (result.codex_dispatch?.outcome === "ACCEPTED_ASYNC") notify("Codex 已接受后台执行");
  else if (result.deepseek_dispatch?.outcome === "COMPLETED") notify("DeepSeek 已回报，请查看验证状态");
  else if (result.bridge_dispatch?.dispatch?.status === "ACCEPTED") notify("执行桥已接收");
  else notify("派发请求已记录，客户端接收情况请核对执行进度，避免重复提交", true);
}

submit("composer", async form => {
  if (dirty && !confirm("新建任务会放弃当前任务未保存的编辑，继续吗？")) return;
  const data = fields(form);
  if (!data.acceptance_criteria.length) delete data.acceptance_criteria;
  if (!data.context) delete data.context;
  const target = route(form);
  const t = await post(`${engine}/tasks`, {...data, base_sha:value(form,"base_sha"), verify_cmd_id:value(form,"verify_cmd_id")});
  form.reset();
  updateRoute(form);
  await selectTask(t.task_id, true);
  notify(`已建单 · ${short(t.task_id)}`);
  if (target.model) {
    const form = $("dispatch");
    field(form, "model").value = target.model;
    updateRoute(form);
    field(form, "reviewer").value = target.plan.reviewer;
    field(form, "kind").value = target.plan.kind;
    field(form, "conversation_id").value = target.conversation;
    try { await dispatch(t, target); }
    catch (err) { throw new Error(`任务 ${short(t.task_id)} 已创建，请在详情核对派发 · ${err.message}`); }
  }
});
submit("dispatch", form => dispatch(detail.task, route(form, detail.task.status === "VERIFIED")));
submit("close-task", async (form, action) => {
  if (dirty) throw new Error("请先保存任务修改");
  const t = detail.task, reason = value(form,"reason");
  await ownerPost(form, `${taskPath(t.task_id)}/${action}`, action === "reopen"
    ? {reason, attempt_id:t.verified_attempt_id, commit_sha:t.verified_commit_sha} : {close_reason:reason});
  form.reset();
  $("owner-actions").open = false;
  notify(action === "close" ? "已关闭任务" : "已退回，可重新编辑和派发");
});

const clients = [
  ["antigravity","Antigravity","AG",["gemini","antigravity_claude_gpt"]],
  ["chatgpt","Codex / ChatGPT",">_",["work_codex"]],
  ["deepseek_harness","DeepSeek Harness","DS",["deepseek"]]
];
function members(groups = []) {
  return groups.flatMap(group => [...group.members, ...members(group.children)]);
}
function metric(box, label, amount, unit, max) {
  const row = el("div", null, "row spread");
  const known = Number.isFinite(amount);
  row.append(el("span", label), el("strong", known ? `${amount} ${unit}` : "未知"));
  box.append(row);
  if (max > 0) {
    const bar = el("progress");
    bar.max = max;
    bar.value = known ? amount : 0;
    bar.setAttribute("aria-label", label);
    if (!known) bar.setAttribute("aria-hidden","true");
    box.append(bar);
  }
}
function quota(id, data) {
  const group = data?.groups.find(g => g.id === id);
  const pool = overview.pools.find(p => p.pool_id === (id === "antigravity_claude_gpt" ? "claude" : id));
  const box = el("div", null, "quota");
  const current = group?.status === "snapshot" && (!group.expires_at || Date.parse(group.expires_at) > Date.now());
  const hint = current ? `更新于 ${stamp(group.checked_at)}` :
    group?.status === "historical" || group?.status === "snapshot" ? "已过期" : "未核验";
  box.append(el("strong", group?.title || id), el("small", `${hint} · 门禁 ${pool?.effective_availability || "UNKNOWN"}`));
  for (const m of group?.metrics || []) {
    metric(box, m.label, current ? m.value : null, m.unit, m.unit === "%" ? 100 : null);
    if (current && m.reset_at) box.append(el("small", `重置于 ${stamp(m.reset_at)}`));
  }
  if (id === "deepseek") {
    const budget = data?.budget?.pools?.deepseek;
    if (budget?.daily_cap > 0) metric(box, "每日预算剩余", budget.remaining, "CNY", budget.daily_cap);
  }
  return box;
}

async function loadClients(version) {
  const [quotas, org, cockpit] = await Promise.allSettled(
    ["/api/hub/quotas","/api/hub/org","/api/v1/cockpit/overview"].map(path => api(path)));
  if (version !== refreshId) return;
  const roster = members(org.value?.groups);
  const models = overview.profiles.models;
  options($("chat-model"), models, "选择模型");
  const cards = clients.map(([app, name, symbol, pools]) => {
    const card = el("div", null, "card stack client");
    const heading = el("div", null, "row");
    heading.append(el("span", symbol, "mark"), el("h2", name));
    const clients = roster.filter(m => m.client_kind === app && m.status_source === "mcp_heartbeat");
    const live = cockpit.value?.models.filter(m => m.client_app === app && m.mcp_online) || [];
    const online = live.length || clients.some(m => m.mcp_binding_active && ["ONLINE","IDLE","BUSY","NEEDS_APPROVAL"].includes(m.status));
    const times = clients.map(m => m.status_at).filter(Number.isFinite);
    const state = el("div", null, "row wrap");
    state.append(el("span", online ? "在线" : clients.length ? "离线" : "未核验", online ? "tag good" : "tag quiet"),
      el("small", `最近心跳 · ${stamp(Math.max(0,...times))}`));
    card.append(heading, state, ...pools.map(id => quota(id, quotas.value)));
    const list = el("div");
    for (const model of models.filter(m => m.client_app === app)) {
      const enabled = model.status === "ACTIVE";
      const row = el("div", null, "row spread model");
      const label = el("div", model.display_name.replace(" (Antigravity)", ""));
      const metaText = el("small", `${model.status} · 档位 ${model.default_effort}`);
      label.append(metaText);
      const controls = el("div", null, "row wrap");
      const efforts = Array.isArray(model.supported_efforts) && model.supported_efforts.length
        ? model.supported_efforts
        : [model.default_effort];
      const effortSel = document.createElement("select");
      effortSel.setAttribute("aria-label", `${model.display_name} 档位`);
      effortSel.style.width = "auto";
      effortSel.style.minWidth = "86px";
      for (const eff of efforts) {
        const opt = document.createElement("option");
        opt.value = eff;
        opt.textContent = eff;
        if (eff === model.default_effort) opt.selected = true;
        effortSel.append(opt);
      }
      effortSel.disabled = efforts.length <= 1;
      effortSel.onchange = () => run(async () => {
        const chosen = effortSel.value;
        const result = await post(`${engine}/profiles/${encodeURIComponent(model.model_id)}/toggle`, {effort: chosen});
        overview.profiles = result.profiles;
        metaText.textContent = `${result.status} · 档位 ${result.default_effort}`;
        notify(`${model.display_name} 默认档位已切换为 ${result.default_effort}`);
      });
      const toggle = button(enabled ? "暂停" : "启用", () => run(async () => {
        const currentEnabled = toggle.getAttribute("aria-checked") === "true";
        const result = await post(`${engine}/profiles/${encodeURIComponent(model.model_id)}/toggle`, {enabled: !currentEnabled});
        overview.profiles = result.profiles;
        toggle.setAttribute("aria-checked", String(result.enabled));
        toggle.textContent = result.enabled ? "暂停" : "启用";
        metaText.textContent = `${result.status} · 档位 ${result.default_effort}`;
        notify(`${model.display_name} 已${result.enabled ? "启用" : "暂停"}`);
      }));
      toggle.setAttribute("role","switch");
      toggle.setAttribute("aria-label", model.display_name);
      toggle.setAttribute("aria-checked", String(enabled));
      controls.append(effortSel, toggle);
      row.append(label, controls);
      list.append(row);
    }
    card.append(list);
    return card;
  });
  $("client-cards").replaceChildren(...cards);
  if ([quotas,org,cockpit].some(x => x.status === "rejected")) throw new Error("部分额度或心跳数据不可用");
}

const delivery = {
  MIRRORED:"本地会话镜像", QUEUED:"已写入本地（待对方领取）", LEASED:"待对方确认",
  SENT:"已发往目标会话（无对方回执）", DELIVERED:"对方已确认", FAILED:"发送失败"
};
$("chat-model").onchange = () => {
  ++chatId;
  $("feed").replaceChildren();
};
$("read-chat").onclick = async () => {
  const model = $("chat-model").value;
  if (!model) return notify("请先选择模型", true);
  const version = ++chatId;
  try {
    const data = await api(`/api/v1/cockpit/messages?model_id=${encodeURIComponent(model)}`);
    if (version !== chatId) return;
    const nodes = data.messages.map(msg => {
      const record = el("div", null, "record");
      record.append(el("small", [msg.sender, stamp(msg.created_at), delivery[msg.delivery_status]].filter(Boolean).join(" · ")),
        el("pre", msg.content || msg.progress_summary));
      const target = msg.reply_target;
      if (target?.verified && !target.paused) {
        const form = el("form", null, "row cockpit-recipient-bar");
        const input = el("input");
        input.required = true;
        input.placeholder = `回复 ${target.display_name} · ${target.conversation_id || "原会话"}`;
        form.append(input, el("button","回复原会话"));
        form.onsubmit = e => {
          e.preventDefault();
          run(async () => {
            const result = await post("/api/v1/cockpit/reply-to-source",
              {reply_to_message_id:msg.message_id, content:input.value});
            input.value = "";
            notify(result.delivery_label || delivery[result.delivery_status] || "回执待核对");
          });
        };
        record.append(form);
      }
      return record;
    });
    if (data.decompression_missing) nodes.unshift(el("p", data.decompression_notice || "缺少解压支持"));
    $("feed").replaceChildren(...(nodes.length ? nodes : [el("p","暂无会话记录")]));
  } catch (err) { notify(err.message, true); }
};

function approvals() {
  const tasks = overview.tasks.filter(t => t.status === "VERIFIED");
  if (candidate && !tasks.some(t => t.task_id === candidate.task_id && t.updated_at === candidate.updated_at && idle(t))) {
    candidate = null;
    $("merge").reset();
    notify("候选状态已改变，请重新选择", true);
  }
  $("merge").hidden = !candidate;
  const nodes = tasks.map(t => {
    const node = button(`${t.objective} · ${short(t.verified_commit_sha)}${idle(t) ? "" : " · 复核中"}`, () => {
      candidate = t;
      $("merge").reset();
      $("binding").textContent = `任务 ${t.task_id}\n执行 ${t.verified_attempt_id}\n提交 ${t.verified_commit_sha}\n证据 ${t.verified_evidence_ref}`;
      approvals();
    }, candidate?.task_id === t.task_id ? "selected" : "");
    node.disabled = !idle(t);
    return node;
  });
  $("candidates").replaceChildren(...(nodes.length ? nodes : [el("p","暂无已验证候选","empty")]));
  const records = overview.overrides.map(item => {
    const row = el("div", null, "record");
    const status = item.consumed_at ? "已使用" : item.expires_at * 1000 > Date.now() ? "未使用" : "已过期";
    row.append(el("strong", `${item.pool_id} · ${status}`), el("p",item.reason),
      el("small", `任务 ${item.task_id} · 到期 ${stamp(item.expires_at)}`));
    return row;
  });
  $("overrides").replaceChildren(...(records.length ? records : [el("p","暂无放行记录","empty")]));
}

submit("merge", async form => {
  const t = candidate;
  await ownerPost(form, `${taskPath(t.task_id)}/approve-merge`, {
    attempt_id:t.verified_attempt_id, commit_sha:t.verified_commit_sha, evidence_ref:t.verified_evidence_ref,
    reason:value(form,"reason"), merged_sha:value(form,"merged_sha")
  });
  candidate = null;
  form.reset();
  notify("已记录合并审批");
});
submit("override", async form => {
  await ownerPost(form, `${engine}/overrides`, {
    reason:value(form,"reason"), account_ref:value(form,"account_ref"), pool_id:value(form,"pool_id"), task_id:value(form,"task_id")
  });
  form.reset();
  notify("已签发一次性放行");
});

const wallet = "/api/v1/engine/settings/deepseek-quota";
async function loadDeepSeekSettings(version) {
  const data = await api(wallet);
  if (version !== refreshId) return;
  const query = data.wallet_query;
  const current = query?.code === "CURRENT" && query.expires_at * 1000 > Date.now() && Number.isFinite(query.balance_cny);
  $("v2-ds-key-status").textContent = [
    data.configured ? `${data.source === "env" ? "环境变量" : "本机密钥"} · ${data.masked_key}` : "未配置密钥",
    current ? `当前查询余额 ¥${query.balance_cny.toFixed(2)}` : "当前余额未核验",
    data.wake_blockers.length ? `唤醒受限 ${data.wake_blockers.join("、")}` : "执行仍需核验账户、授权与预算"
  ].join(" · ");
}

submit("wallet", async (form, action) => {
  const key = $("v2-ds-api-key-input");
  if (action === "clear" && !confirm("确认清除本机 DeepSeek 查询密钥并撤销对应额度快照？")) return;
  if (action === "save" && !key.value.trim()) throw new Error("请填写查询密钥");
  const api_key = key.value.trim();
  key.value = "";
  $("v2-ds-key-feedback").textContent = "";
  const result = action === "clear" ? await api(wallet, {method:"DELETE"}) :
    action === "save" ? await post(wallet,{api_key}) : await post(`${wallet}/refresh`);
  $("v2-ds-key-feedback").textContent = result.collect?.ok === false ? "余额采集未成功，请核对密钥与服务状态" :
    action === "clear" ? "本机密钥已清除" : "已更新钱包查询";
});
$("reconcile").onclick = () => run(async () => {
  if (!confirm("确认检查超时卡住任务并移入待核对状态？")) return;
  const result = await post(`${engine}/reconcile-timeouts`);
  notify(`已移入待核对状态 ${result.reconciling.length} 项`);
});

boot();
