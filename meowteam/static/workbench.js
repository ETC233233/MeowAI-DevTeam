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
let configured, candidate, candidateReady = false, releaseTarget, chatId = 0;
const releasable = ["DISPATCHING", "RUNNING", "RECONCILING", "SUBMITTED"];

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

const releaseDialog = el("dialog");
releaseDialog.id = "release-dialog";
releaseDialog.setAttribute("aria-labelledby", "release-title");
releaseDialog.append($("release-confirmation").content.cloneNode(true));
document.body.append(releaseDialog);

for (const container of document.querySelectorAll(".owner-credentials")) {
  container.replaceChildren($("owner-confirmation").content.cloneNode(true));
  const fallback = container.querySelector("details");
  const password = container.querySelector("[name=owner_password]");
  const token = container.querySelector("[name=token]");
  fallback.ontoggle = () => {
    password.disabled = container.querySelector(".owner-password").hidden = fallback.open;
    token.disabled = !fallback.open;
    token.required = fallback.open;
    if (fallback.open) password.value = "";
    else token.value = "";
  };
}

function ownerPost(form, path, body) {
  const useToken = form.querySelector(".owner-fallback").open;
  const input = field(form, useToken ? "token" : "owner_password");
  const credential = useToken ? input.value.trim() : input.value;
  input.value = "";
  if (!credential) throw new Error(useToken ? "请输入 Owner 令牌" : "请输入工作台密码");
  return api(path, useToken ? {method:"POST", body, token:credential} : {
    method:"POST", body, headers:{"X-Owner-Password":encodeURIComponent(credential),
      "X-Owner-Password-Encoding":"percent-utf8"}
  });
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
    const status = await api(`${session}/password-status`, {login:true});
    configured = status.setup_requires_owner ? status.owner_ready : status.configured;
    $("setup-owner").hidden = configured || !status.setup_requires_owner;
    $("setup-token").disabled = $("setup-owner").hidden;
    $("setup-token").required = !$("setup-owner").hidden;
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
  const token = $("setup-token").value.trim();
  $("login").reset();
  $("password-login-btn").disabled = true;
  try {
    await ready(await api(`${session}/password-${configured ? "login" : "setup"}`,
      {method:"POST", body:{password}, token, login:true}));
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
    showOperatingMode(data);
    if (view === "board") {
      updateComposerLists();
      updateRoute($("composer"));
      if (!selected && data.tasks.length && !dismissed && !matchMedia("(max-width:800px)").matches) {
        selected = (data.tasks.find(t => t.active_attempt_id) || data.tasks[0]).task_id;
      }
      renderTasks();
      if (selected) await loadTask(selected);
    } else if (view === "clients") {
      if (!data.local_only) await loadClients(id);
    } else if (view === "approval") {
      await approvals(id);
    } else {
      timeline($("audit"), data.events, true);
    }
    if (id === refreshId) $("sync").textContent = "已同步 · " + new Date().toLocaleTimeString("zh-CN", {hour12:false});
  } catch (err) {
    if (id === refreshId) $("sync").textContent = "同步失败 · " + err.message;
  }
}
$("refresh").onclick = refresh;
$("local-help").onclick = () => navigate(document.querySelector('[data-view="clients"]'));

function showOperatingMode(data) {
  const local = data.local_only;
  $("local-mode").hidden = $("connection-guide").hidden = !local;
  $("local-help").hidden = view === "clients";
  for (const id of ["client-cards", "client-note", "messages", "issue-override", "reconcile", "reconcile-note"]) {
    $(id).hidden = local;
  }
  $("runtime").textContent = `${local ? "本地登记" : "协作模式"} · 数据库版本 ${data.schema_version} · 每 8 秒自动更新`;
}
setInterval(async () => {
  if (document.hidden || polling || writing || !csrf) return;
  polling = true;
  try { await refresh(); } finally { polling = false; }
}, 8000);

const states = {
  RUNNING:["运行中","good"], DISPATCHING:["派发中","good"], QUEUED:["排队中","good"],
  WAITING_STOP:["等待停止确认","warn"], RECONCILING:["待核对","warn"], SUBMITTED:["待验证","warn"], FAILED:["失败","bad"],
  CANCELLED:["已取消","quiet"], READONLY:["只读完成","good"], OPEN:["待派发",""],
  VERIFIED:["已验证",""], MERGED:["已合并","good"], CLOSED:["已关闭","quiet"], FROZEN:["已冻结","warn"]
};
function stopPending(a) {
  if (!a || !releasable.includes(a.status)) return false;
  // Current task details carry the authoritative cancellation flag.
  // Older overview responses can still expose a recent owner/engine cancel event.
  return Boolean(a.cancel_requested ?? overview?.events.some(event =>
    event.attempt_id === a.attempt_id && event.event_type === "attempt.cancel_requested"));
}
function attemptStatus(a) {
  return stopPending(a) ? "WAITING_STOP" : a.status;
}
function status(t) {
  if (t.active_attempt_id) return attemptStatus({attempt_id:t.active_attempt_id,
    status:t.last_attempt_status || "DISPATCHING", cancel_requested:t.last_cancel_requested});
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
  $("empty").textContent = id ? "正在读取任务…" : "选择任务，查看执行进度和 AI 回复。";
  $("edit").open = $("owner-actions").open = $("task-audit").open = false;
  $("close-task").reset();
  $("dispatch").reset();
  renderTasks();
  if (id) {
    // A manual selection participates in the same sync/error status as polling.
    // During registration run() suspends polling and refresh; load it directly.
    if (writing) await loadTask(id);
    else await refresh();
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
    if (!detail) {
      field($("dispatch"), "kind").value = data.task.task_kind || (data.task.verify_cmd_id ? "bugfix" : "repo_scan");
    }
    detail = data;
    renderDetail(data);
  } catch (err) {
    if (version !== detailId) return;
    // Preserve the form/draft in place, but never expose stale task actions.
    $("detail").hidden = true;
    $("empty").textContent = `任务详情同步失败 · ${err.message}`;
    $("empty").hidden = false;
    throw err;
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

function renderPipeline(task, attempt, key, review, events) {
  let step = 0, hint = "选择模型并派单后，工作台会跟踪执行进度。";
  if (key === "WAITING_STOP") {
    step = task.status === "VERIFIED" ? 3 : 1;
    hint = "已进入取消或待核对流程，槽位仍被占用。确认执行端停止并完成释放前，不可重新派发。";
  } else if (task.status === "MERGED") {
    step = 5;
    hint = "已完成合并审批。";
  } else if (task.status === "VERIFIED") {
    step = review.passed && !task.active_attempt_id ? 4 : 3;
    hint = review.rejected ? "独立复核未通过，请查看报告。" :
      step === 4 ? "独立复核已通过，等待 Owner 审批。" :
      task.active_attempt_id ? "正在独立复核候选提交。" : "自动测试已通过，等待独立复核。";
  } else if (key === "SUBMITTED") {
    step = 2;
    hint = "已收到提交，正在等待自动测试结果。";
  } else if (key === "READONLY") {
    step = 1;
    hint = "只读调查已完成，请查看 AI 回复与报告。";
  } else if (["RUNNING", "RECONCILING", "FAILED", "CANCELLED"].includes(key)) {
    step = 1;
    hint = key === "RECONCILING" ? "执行结果待核对，槽位仍被占用。" :
      key === "RUNNING" ? "AI 正在执行任务。" : "本次执行已结束，请查看执行记录。";
  } else if (attempt && task.active_attempt_id) {
    hint = "正在向选定模型派发。";
  }
  if (key === "DISPATCHING" && attempt && task.active_attempt_id) {
    const desktopReceipt = [...events].reverse().find(event => event.attempt_id === attempt.attempt_id &&
      event.dispatch_id === attempt.dispatch_id &&
      ["attempt.desktop_session_bound", "attempt.desktop_prompt_accepted"].includes(event.event_type));
    if (desktopReceipt?.event_type === "attempt.desktop_prompt_accepted") {
      hint = "原生客户端已接收任务提示，尚未确认执行进度。";
    } else if (desktopReceipt?.event_type === "attempt.desktop_session_bound") {
      hint = "已绑定原生会话，等待客户端接收任务提示。";
    }
  }
  if (overview.local_only && task.status === "OPEN") {
    hint = task.active_attempt_id ? "这里仅显示上次记录，请回到执行实例核对进度。" : "任务已保存在本机。连接客户端后可在这里选择执行者。";
  }
  if (task.status === "CLOSED") hint = "任务已关闭。";
  Array.from($("pipeline").children).forEach((node, index) => {
    node.classList.toggle("complete", index < step);
    if (index === step) node.setAttribute("aria-current", "step");
    else node.removeAttribute("aria-current");
  });
  $("pipeline-hint").textContent = hint;
}

function releaseButton(attempt, label) {
  return button(label, () => {
    releaseTarget = attempt;
    $("release-form").reset();
    $("release-form").querySelector(".owner-fallback").open = false;
    $("release-task").textContent = attempt.objective;
    $("release-error").hidden = true;
    releaseDialog.showModal();
  }, "danger release");
}

$("release-back").onclick = () => releaseDialog.close();
releaseDialog.onclose = () => $("release-form").reset();
submit("release-form", async form => {
  const attempt = releaseTarget;
  $("release-confirm").disabled = true;
  $("release-error").hidden = true;
  try {
    const result = await ownerPost(form, `${engine}/attempts/${encodeURIComponent(attempt.attempt_id)}/cancel`, {
      task_id:attempt.task_id, dispatch_id:attempt.dispatch_id, reason:"Owner 从工作台请求停止并释放槽位",
      force_release:true
    });
    releaseDialog.close();
    notify(result.attempt.status === "CANCELLED" ? "已取消执行并释放槽位" :
      result.outcome === "CANCEL_REQUESTED" ? "已请求停止，等待执行端确认后释放槽位" : "执行状态已改变，请核对任务详情");
  } catch (err) {
    $("release-error").textContent = err.message;
    $("release-error").hidden = false;
  } finally {
    $("release-confirm").disabled = false;
  }
});

function renderDetail({task:t, attempts, events, review}) {
  const a = attempts.find(item => item.attempt_id === t.active_attempt_id) || attempts[0];
  const key = status({...t, last_attempt_status:a?.status, last_failure_reason:a?.failure_reason, last_cancel_requested:a?.cancel_requested});
  $("empty").hidden = true;
  $("detail").hidden = false;
  $("summary").replaceChildren(badge(key), el("h2", t.objective),
    el("p", [nameOf(a?.model_id), t.repo_ref, t.base_sha, t.verify_cmd_id].filter(Boolean).join(" · ")),
    el("code", t.task_id));
  renderPipeline(t, a, key, review, events);
  $("release-attempt").replaceChildren(...attempts.filter(item => !overview.local_only && releasable.includes(item.status))
    .map(item => releaseButton({...item, objective:t.objective}, stopPending(item) ? "核对并请求释放" : "请求停止并释放槽位")));
  if (t.close_reason || t.freeze_reason) $("summary").append(el("p", t.close_reason || t.freeze_reason));
  if (!dirty && draft?.updated_at !== t.updated_at) fillEditor(t);
  for (const input of $("editor").querySelectorAll("input,textarea")) input.readOnly = !canEdit(t);
  $("save").disabled = !canEdit(t);
  $("edit-state").textContent = !canEdit(t) ? "当前状态只读" :
    dirty && draft.updated_at !== t.updated_at ? "任务已更新，请重新载入" : dirty ? "尚未保存" : "";
  $("owner-actions").hidden = !idle(t);
  $("owner-actions").querySelector("summary").textContent = t.status === "VERIFIED" ? "关闭或退回任务" : "关闭任务";
  $("reopen").hidden = overview.local_only || t.status !== "VERIFIED";
  $("dispatch").hidden = overview.local_only || !idle(t) || t.dispatch_frozen;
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
    row.append(badge(completed ? "READONLY" : attemptStatus(item)), `  ${nameOf(item.model_id)} · ${short(item.attempt_id)}`,
      el("small", [stamp(item.updated_at), item.client_entrypoint, item.commit_sha, !completed && item.failure_reason,
        item.evidence_ref].filter(Boolean).join(" · ")));
    return row;
  }));
  $("task-audit").querySelector("summary").textContent = `查看底层审计事件（${events.length} 条）`;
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
  model.hidden = model.disabled = overview.local_only;
  if (overview.local_only) model.value = "";
  const reviewer = field(form, "reviewer");
  options(reviewer, reviewers.filter(m => m.model_id !== model.value), "自动匹配");
  reviewer.parentElement.hidden = qa || overview.local_only;
  if (create && overview.local_only) field(form, "kind").parentElement.hidden = true;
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
const composer = $("composer");
const composerRepo = () => overview?.registered_repos.find(repo =>
  repo.repo_ref === value(composer, "repo_ref").toLowerCase());
function fillComposerDefaults() {
  const code = field(composer, "mode").value === "code";
  for (const key of ["base_sha","verify_cmd_id"]) field(composer, key).parentElement.hidden = !code;
  field(composer, "base_sha").value = code ? composerRepo()?.head_sha || "" : "";
  field(composer, "verify_cmd_id").value = code ? overview?.verify_commands[0] || "" : "";
}
function updateComposerLists() {
  $("registered-repos").replaceChildren(...overview.registered_repos.map(repo => new Option(repo.repo_ref)));
  $("verify-commands").replaceChildren(...overview.verify_commands.map(id => new Option(id)));
}
for (const key of ["kind","reviewer"]) {
  $("options").querySelector(".grid").append(field(composer, key).parentElement);
}
field(composer, "repo_ref").oninput = fillComposerDefaults;
function resetComposerMode() {
  field(composer, "kind").value = value(composer, "mode") === "code" ? "bugfix" : "repo_scan";
  fillComposerDefaults();
}
field(composer, "mode").onchange = resetComposerMode;
resetComposerMode();
function route(form, qa = false) {
  const model = value(form, "model");
  return {model, conversation:value(form,"conversation_id"), plan:{
    mode:"manual", kind:value(form,"kind"), model:qa ? "" : model, reviewer:qa ? model : value(form,"reviewer")
  }};
}

function leaderEpochHeader() {
  const ep = overview?.leader_lease?.epoch;
  return ep > 0 ? {"X-Leader-Epoch": String(ep)} : {};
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
  const result = await post(`${engine}/${qa ? "qa/" : ""}dispatch`, body, {"Idempotency-Key":`ui-${crypto.randomUUID()}`, ...leaderEpochHeader()});
  if (result.codex_dispatch?.outcome === "ACCEPTED_ASYNC") notify("Codex 已接受后台执行");
  else if (result.deepseek_dispatch?.outcome === "COMPLETED") notify("DeepSeek 已回报，请查看验证状态");
  else if (result.bridge_dispatch?.dispatch?.status === "ACCEPTED") notify("执行桥已接收");
  else notify("派发请求已记录，客户端接收情况请核对执行进度，避免重复提交", true);
}

// Keep only a random key and a digest across reloads. Never persist form contents.
let pendingRegistration;
async function registerTask(body) {
  const digest = await crypto.subtle.digest("SHA-256", new TextEncoder().encode(JSON.stringify(body)));
  const fingerprint = Array.from(new Uint8Array(digest), byte => byte.toString(16).padStart(2, "0")).join("");
  if (!pendingRegistration) {
    try { pendingRegistration = JSON.parse(sessionStorage.getItem("meow.registration")); } catch {}
  }
  if (pendingRegistration?.fingerprint !== fingerprint || !pendingRegistration.key) {
    pendingRegistration = {fingerprint, key:"new-" + crypto.randomUUID()};
    try { sessionStorage.setItem("meow.registration", JSON.stringify(pendingRegistration)); } catch {}
  }
  const task = await post(`${engine}/tasks`, body, {
    "Idempotency-Key":pendingRegistration.key, ...leaderEpochHeader()
  });
  pendingRegistration = null;
  try { sessionStorage.removeItem("meow.registration"); } catch {}
  return task;
}

submit("composer", async form => {
  if (dirty && !confirm("新建任务会放弃当前任务未保存的编辑，继续吗？")) return;
  const data = fields(form);
  if (!data.acceptance_criteria.length) delete data.acceptance_criteria;
  if (!data.context) delete data.context;
  const target = route(form);
  const code = value(form, "mode") === "code";
  if (code && !composerRepo()) throw new Error("改代码需要选择已登记的仓库");
  const base_sha = code ? value(form, "base_sha") : composerRepo()?.head_sha || "";
  const verify_cmd_id = code ? value(form, "verify_cmd_id") : "";
  if (code && (!base_sha || !overview.verify_commands.includes(verify_cmd_id))) {
    throw new Error("请在高级选项中核对基准 SHA 和验证命令");
  }
  const t = await registerTask({...data, base_sha, verify_cmd_id, task_kind:target.plan.kind,
    lane:code ? "L1_STANDARD" : "L0_READONLY"});
  form.reset();
  resetComposerMode();
  updateRoute(form);
  try {
    await selectTask(t.task_id, true);
  } catch (err) {
    throw new Error(`任务 ${short(t.task_id)} 已登记，详情未同步，本次未派发 · ${err.message}`);
  }
  if (t.creation_replayed) {
    notify(`已找回原任务 · ${short(t.task_id)}。未重复建单或派发，请核对任务详情。`);
    return;
  }
  notify(`已建单 · ${short(t.task_id)}`);
  if (target.model) {
    const form = $("dispatch");
    field(form, "model").value = target.model;
    updateRoute(form);
    field(form, "reviewer").value = target.plan.reviewer;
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
  const formatted = !known ? "未知" : unit === "CNY" ? "¥" + amount.toFixed(2) : `${amount}${unit}`;
  row.append(el("span", label), el("strong", formatted));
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
  const titles = {gemini:"Gemini · 共享额度", antigravity_claude_gpt:"Claude 与 GPT · 共享额度",
    work_codex:"Codex · 账户用量", deepseek:"DeepSeek · 钱包"};
  const reading = data?.readings?.[id];
  const advice = data?.advice?.pools?.[id];
  const pool = overview.pools.find(p => p.pool_id === (id === "antigravity_claude_gpt" ? "claude" : id));
  const box = el("div", null, "quota");
  const hint = reading ? `${reading.source} · ${stamp(reading.at)}` : "无法读取，请检查客户端登录状态";
  box.append(el("strong", titles[id]), el("small", hint));
  if (advice) {
    const plan = id === "deepseek" ? "按量计费" : advice.plan || "套餐未知";
    box.append(el("small", `${plan} · ${advice.usage} · ${advice.reason}`));
  }
  for (const m of reading?.metrics || []) {
    const percent = m.unit === "%";
    const label = (m.historical ? "历史 · " : "") + m.label + (percent ? "剩余" : "");
    metric(box, label, m.value, m.unit, percent && !m.historical ? 100 : null);
    if (percent && !m.historical) {
      box.append(el("small", m.reset ? `重置于 ${stamp(m.reset)}${m.reset_source ? " · 模型详情" : ""}` :
        m.value === 100 ? "首次使用后再确认重置时间" : "重置时间暂未提供"));
    }
  }
  const availability = data?.quota_states?.[id] || pool?.effective_availability || "UNKNOWN";
  box.append(el("small", `派单门禁 · ${availability}${reading?.gate_note ? " · " + reading.gate_note : ""}`));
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
    card.append(heading, state, ...pools.map(id => {
      const box = quota(id, quotas.value);
      const pool = overview.pools.find(item => item.pool_id === (id === "antigravity_claude_gpt" ? "claude" : id));
      if (!pool) return box;
      box.append(el("strong", `槽位 ${pool.in_use_slots}/${pool.max_slots}`));
      for (const attempt of overview.occupied_slots.filter(item =>
        item.pool_id === pool.pool_id || (pool.pool_id === "claude" && item.pool_id === id))) {
        const slot = el("div", null, "row spread");
        const label = attemptStatus(attempt) === "RUNNING" ? "正在执行" : (states[attemptStatus(attempt)]?.[0] || attempt.status);
        slot.append(el("span", `${label} · ${attempt.objective}`));
        if (releasable.includes(attempt.status)) slot.append(releaseButton(attempt, stopPending(attempt) ? "核对并请求释放" : "请求停止"));
        box.append(slot);
      }
      return box;
    }));
    const list = el("div");
    for (const model of models.filter(m => m.client_app === app)) {
      const enabled = model.status === "ACTIVE";
      const row = el("div", null, "row spread model");
      const label = el("div", model.display_name.replace(" (Antigravity)", ""));
      const advice = quotas.value?.advice?.models?.[model.model_id];
      const usage = advice ? advice.usage + (advice.owner_approval ? " · 逐单批准" : "") : model.status;
      const metaText = el("small", `${usage} · 档位 ${model.default_effort}`);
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
const progressToggle = $("cockpit-progress-toggle");
function resetProgressToggle() {
  progressToggle.disabled = true;
  progressToggle.checked = false;
  progressToggle.onchange = null;
}
$("chat-model").onchange = () => {
  resetProgressToggle();
  ++chatId;
  $("feed").replaceChildren();
};
$("read-chat").onclick = async () => {
  const model = $("chat-model").value;
  if (!model) return notify("请先选择模型", true);
  progressToggle.disabled = true;
  const version = ++chatId;
  try {
    const data = await api(`/api/v1/cockpit/messages?model_id=${encodeURIComponent(model)}`);
    if (version !== chatId) return;
    const conversation = data.conversation_id;
    progressToggle.checked = Boolean(data.show_progress_summary);
    if (conversation && !data.read_only) {
      progressToggle.disabled = false;
      progressToggle.onchange = async () => {
        progressToggle.disabled = true;
        try {
          await post(`/api/v1/cockpit/sessions/${encodeURIComponent(conversation)}/progress-summary`,
            {model_id:model, enabled:progressToggle.checked});
          if (version === chatId) $("read-chat").click();
        } catch (err) {
          if (version !== chatId) return;
          progressToggle.checked = Boolean(data.show_progress_summary);
          progressToggle.disabled = false;
          notify(err.message, true);
        }
      };
    }
    const nodes = data.messages.map(msg => {
      const record = el("div", null, "record");
      record.append(el("small", [msg.sender, stamp(msg.created_at), delivery[msg.delivery_status]].filter(Boolean).join(" · ")),
        el("pre", msg.content || msg.progress_summary));
      if (msg.content && msg.progress_summary && msg.content !== msg.progress_summary) {
        record.append(el("small", "进度摘要"), el("pre", msg.progress_summary));
      }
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

function sameCandidate(t, prior) {
  return prior && t?.status === "VERIFIED" && idle(t) &&
    ["task_id", "updated_at", "verified_attempt_id", "verified_commit_sha", "verified_evidence_ref"]
      .every(key => t[key] === prior[key]);
}

function hideMerge(message, clear = false) {
  candidateReady = false;
  $("merge").hidden = true;
  $("merge-review").textContent = message;
  $("merge").querySelector("button.primary").disabled = true;
  for (const input of $("merge").querySelectorAll('input[type="password"]')) input.value = "";
  if (clear) {
    candidate = null;
    $("merge").reset();
  }
}

function reviewMessage(data, t) {
  if (!sameCandidate(data.task, t)) return "候选状态或证据已改变，请重新选择";
  if (data.review?.rejected === true) return "独立复核未通过，不能批准合并。";
  if (data.review?.passed !== true) return "自动测试已通过，等待独立复核。";
  return "";
}

async function approvals(version) {
  const tasks = overview.tasks.filter(t => t.status === "VERIFIED");
  if (candidate && !tasks.some(t => sameCandidate(t, candidate))) {
    hideMerge("候选状态已改变，请重新选择", true);
    notify("候选状态已改变，请重新选择", true);
  }
  $("merge").hidden = !candidate || !candidateReady;
  const nodes = tasks.map(t => {
    const node = button(`${t.objective} · ${short(t.verified_commit_sha)}${idle(t) ? "" : " · 复核中"}`, () => {
      candidate = t;
      hideMerge("正在核对独立复核与证据…");
      $("merge").reset();
      field($("merge"), "merged_sha").value = t.verified_commit_sha;
      $("binding").textContent = `任务 ${t.task_id}\n执行 ${t.verified_attempt_id}\n提交 ${t.verified_commit_sha}\n证据 ${t.verified_evidence_ref}`;
      refresh();
    }, candidate?.task_id === t.task_id ? "selected" : "");
    node.disabled = overview.local_only || !idle(t);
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
  if (!candidate) return;
  const target = candidate;
  $("merge").querySelector("button.primary").disabled = true;
  try {
    const data = await api(taskPath(target.task_id));
    if (version !== refreshId || candidate !== target || view !== "approval") return;
    const reason = reviewMessage(data, target);
    if (reason) {
      hideMerge(reason, !sameCandidate(data.task, target));
      return;
    }
    candidateReady = true;
    $("merge-review").textContent = "独立复核已通过，请 Owner 核对提交和证据。";
    $("merge").hidden = false;
    $("merge").querySelector("button.primary").disabled = false;
  } catch (err) {
    if (version !== refreshId || candidate !== target || view !== "approval") return;
    hideMerge("候选详情同步失败，暂不可审批");
    throw err;
  }
}

submit("merge", async form => {
  const t = candidate;
  // Independently re-read the exact candidate before sending Owner credentials.
  // The server still enforces live review, commit and evidence binding.
  try {
    if (!t || !candidateReady) throw new Error("尚未确认候选的独立复核");
    const reason = reviewMessage(await api(taskPath(t.task_id)), t);
    if (reason) throw new Error(reason);
  } catch (err) {
    hideMerge(err.message);
    throw err;
  }
  await ownerPost(form, `${taskPath(t.task_id)}/approve-merge`, {
    attempt_id:t.verified_attempt_id, commit_sha:t.verified_commit_sha, evidence_ref:t.verified_evidence_ref,
    reason:value(form,"reason"), merged_sha:value(form,"merged_sha"),
    execute_git_merge:field(form,"execute_git_merge").checked
  });
  const executed = field(form,"execute_git_merge").checked;
  hideMerge("已记录审批", true);
  form.reset();
  notify(executed ? "已在本地快进合并并记录审批" : "已记录合并审批");
});
submit("override", async form => {
  await ownerPost(form, `${engine}/overrides`, {
    reason:value(form,"reason"), account_ref:value(form,"account_ref"), pool_id:value(form,"pool_id"), task_id:value(form,"task_id")
  });
  form.reset();
  notify("已签发一次性放行");
});

$("reconcile").onclick = () => run(async () => {
  if (!confirm("确认检查超时卡住任务并移入待核对状态？")) return;
  const result = await post(`${engine}/reconcile-timeouts`);
  notify(`已移入待核对状态 ${result.reconciling.length} 项`);
});

boot();
