const byId = id => document.getElementById(id);
const NAMES = {
  "gemini-neon": "Gemini Neon", "gemini-hydrogen": "Gemini Hydrogen",
  deepseek: "DeepSeek", claude: "Claude Sonnet", codex: "Codex",
  owner: "Owner", leader: "协调员",
};
const STATUSES = {
  pending_owner: ["需本人审批", "st-warn"],
  queued: ["已入队·待领取", "st-wait"],
  running: ["正在执行", "st-run"],
  waiting_leader: ["待决策", "st-warn"],
  review: ["待验收", "st-rev"],
  accepted: ["已验收·待合并授权", "st-ok"],
  merge_authorized: ["已批准合并", "st-ok"],
  merge_denied: ["合并已驳回", "st-bad"],
  rejected: ["已驳回", "st-bad"],
  failed: ["运行失败", "st-bad"],
};
const ATTENTION_STATES = new Set(["pending_owner", "waiting_leader", "review", "accepted", "failed"]);
const MANUAL_MODELS = new Set(["deepseek"]);

let authed = false;
let csrfToken = ""; // 仅存内存，绝不写入 storage/DOM/console
let filterMode = "all"; // "all" | "attention"
let activeKey = null;
let activeBridge = null;
let activeId = null;
let lastListSig = "";
let lastDetailSig = "";
let polling = false;
const draftStoreKey = "meowai.wb.preview.pending";
let draftIdem = (() => { try { const row = JSON.parse(sessionStorage.getItem(draftStoreKey)); if (row && typeof row.sig === "string" && typeof row.key === "string") return row; } catch {} return { sig: "", key: "" }; })(); // 同一草稿/重试复用同一 Idempotency-Key
const seenReports = new Map(); // key -> updated_at

function el(tag, text, cls) {
  const n = document.createElement(tag);
  if (text !== undefined) n.textContent = text;
  if (cls) n.className = cls;
  return n;
}

function notice(msg = "", tone = "") {
  const box = byId("notice");
  box.textContent = msg;
  box.className = tone ? "notice-" + tone : "";
}

function statusMeta(st) { return STATUSES[st] || [st || "未知", ""]; }
function taskKey(t) { return `${t.bridge || ""}:${t.task_id}`; }

function isUnreadReport(t) {
  const hasRep = Boolean(t.has_report || t.report || t.status === "review");
  if (!hasRep) return false;
  return seenReports.get(taskKey(t)) !== (t.updated_at || t.status);
}

function newUuid() {
  if (crypto?.randomUUID) return crypto.randomUUID();
  return "xxxxxxxx-xxxx-4xxx-yxxx-xxxxxxxxxxxx".replace(/[xy]/g, c => {
    const r = (Math.random() * 16) | 0;
    return (c === "x" ? r : (r & 3) | 8).toString(16);
  });
}

function takeBootstrapCode() {
  const raw = location.hash || "";
  if (!raw.startsWith("#bootstrap")) return null;
  // 先从地址栏清除一次性码，避免历史记录/截图残留
  history.replaceState(null, "", location.pathname + location.search);
  const body = raw.slice(1);
  if (body.startsWith("bootstrap=")) return decodeURIComponent(body.slice("bootstrap=".length).split("&")[0]).trim() || null;
  const params = new URLSearchParams(body);
  return (params.get("bootstrap") || params.get("code") || "").trim() || null;
}

async function api(path, { method = "GET", body, headers = {} } = {}) {
  const hdrs = { ...headers };
  if (method !== "GET" && csrfToken) hdrs["X-CSRF-Token"] = csrfToken;
  const opts = { method, credentials: "same-origin", headers: hdrs };
  if (body !== undefined) {
    hdrs["Content-Type"] = "application/json";
    opts.body = JSON.stringify(body);
  }
  let res;
  try {
    res = await fetch(path, opts);
  } catch (_) {
    const err = new Error("网络异常或服务不可达");
    err.uncertain = true;
    throw err;
  }
  let data = {};
  try { data = await res.json(); } catch (_) {}
  if (res.status === 401) {
    showLocked("本机授权会话已失效或尚未建立，请通过 Start-MeowAI.cmd 重新打开工作台。");
    const err = new Error(typeof data.detail === "string" ? data.detail : "需要重新解锁本机工作台");
    err.status = 401;
    throw err;
  }
  if (!res.ok) {
    const err = new Error(typeof data.detail === "string" ? data.detail : `请求失败（HTTP ${res.status}）`);
    err.status = res.status;
    err.uncertain = res.status >= 500;
    throw err;
  }
  return data;
}

function showLocked(reason) {
  renderTeamOverview([], true);
  authed = false;
  csrfToken = "";
  byId("conn").textContent = "未解锁";
  byId("conn").className = "pill st-warn";
  byId("unlock-reason").textContent = reason;
  byId("unlock-card").hidden = false;
  byId("workbench").hidden = true;
}

function showReady(info) {
  authed = true;
  if (typeof info?.csrf_token === "string") csrfToken = info.csrf_token;
  else if (typeof info?.csrf === "string") csrfToken = info.csrf;
  byId("conn").textContent = "已连接 · 真实队列";
  byId("conn").className = "pill st-ok";
  byId("unlock-card").hidden = true;
  byId("workbench").hidden = false;
  void loadQuotaCenter();
}

let quotaRequest = 0;

async function loadQuotaCenter() {
  const list = byId("quota-groups"), status = byId("quota-status");
  if (!authed || !list || !status) return;
  const request = ++quotaRequest;
  try {
    const data = await api("/api/hub/quotas");
    if (!authed || request !== quotaRequest) return;
    if (!Array.isArray(data.groups)) throw new Error("quota data");
    list.replaceChildren(...data.groups.map(g => {
      const card = el("article", undefined, "quota-card");
      const known = g.status === "snapshot" || g.status === "historical";
      const state = g.status === "snapshot" ? "最近核验快照" : g.status === "historical" ? "历史读数 · 当前未知" : "额度未知";
      const dl = el("dl");
      for (const m of g.metrics || []) {
        const value = known && Number.isFinite(m.value)
          ? m.unit === "%" ? m.value + "%" : "¥" + m.value.toFixed(2)
          : "未知";
        dl.append(el("dt", m.label), el("dd", value));
      }
      const when = g.checked_at ? " · " + new Date(g.checked_at).toLocaleString("zh-CN", { timeZone: "Asia/Shanghai", hour12: false }) + "（北京时间）" : "";
      card.append(el("h3", g.title), el("p", g.provider + " · " + g.plan, "meta"),
        el("p", g.models, "meta"), el("p", state, "quota-state"), dl,
        el("p", g.source + when, "meta"));
      return card;
    }));
    status.textContent = "已读取本机记录。刷新按钮不会登录厂商或调用模型。";
  } catch {
    if (!authed || request !== quotaRequest) return;
    list.replaceChildren();
    status.textContent = "暂时无法读取额度记录，当前额度未知。";
  }
}

function buildDispatchPayload(fields) {
  const objective = fields.objective.value.trim();
  const payload = { objective, model: fields.model.value || "default" };
  const ctx = fields.context.value.trim();
  if (ctx) payload.context = ctx;
  const criteria = fields.criteria.value.split("\n").map(s => s.trim()).filter(Boolean);
  if (criteria.length) payload.acceptance_criteria = criteria;
  if (MANUAL_MODELS.has(payload.model) && fields.explicitManual.checked) payload.explicit_manual = true;
  if (fields.complex.checked) payload.complex_engineering = true;
  return payload;
}

function renderPartialErrors(data) {
  const banner = byId("partial-banner");
  const errs = Array.isArray(data.errors) ? data.errors : [];
  if (!data.partial_failure && !errs.length) {
    banner.hidden = true;
    banner.replaceChildren();
    return;
  }
  const msgs = errs.map(e => typeof e === "string" ? e : `${e.bridge || "队列"}: ${e.detail || e.error || "离线"}`);
  banner.replaceChildren(
    el("strong", "部分队列当前离线或不可达（其余队列任务仍如实显示）："),
    el("p", msgs.join(" · ") || "请检查本机对应桥服务状态。"),
  );
  banner.hidden = false;
}

function renderDetail(bridge, task, events) {
  const box = byId("detail");
  const [stText, stCls] = statusMeta(task.status);
  const top = el("div", undefined, "task-top");
  top.append(
    el("span", stText, "pill " + stCls),
    el("span", `${NAMES[task.assignee] || task.assignee || "自动路由"} · 风险:${task.risk || "-"}`, "meta"),
  );
  box.replaceChildren(top, el("h2", task.objective));

  // 普通会话绝不出现 Owner 审批可点击按钮，只给明确指引
  if (task.status === "pending_owner" || task.status === "accepted") {
    const c = el("div", undefined, "callout callout-warn");
    c.append(
      el("strong", task.status === "pending_owner" ? "需 Owner 本人批准执行" : "需 Owner 本人批准合并"),
      el("p", "普通工作台会话不提供 Owner 审批操作，请使用独立 Owner 身份通过下方“高级 / 旧版入口（8766）”处理。"),
    );
    box.append(c);
  } else if (task.status === "queued") {
    box.append(el("p", task.assignee === "deepseek" ? "已排队，尚未执行。请到原 DeepSeek Harness 会话启动这张任务。" : "任务已入队，等待成员领取，尚未开始执行。", "meta"));
  } else if (task.status === "running") {
    box.append(el("p", "成员已领取，正在执行中。", "meta"));
  } else if (task.status === "failed") {
    const c = el("div", undefined, "callout callout-err");
    c.append(el("strong", "任务运行失败或租约超时"), el("p", "请展开下方执行过程与事件记录排查原因。"));
    box.append(c);
  }

  if (task.pending_decision) {
    const dBox = el("div", undefined, "callout callout-warn");
    dBox.append(
      el("strong", "成员阻塞，等待 Leader 决策："),
      el("p", task.pending_decision.question, "preserve"),
    );
    box.append(dBox);
  }

  // OpenHands 风格：结果报告优先展示在折叠过程之前
  if (task.report) {
    const rBox = el("div", undefined, "report-box");
    rBox.append(el("p", task.report.summary, "preserve"));
    if (Array.isArray(task.report.findings) && task.report.findings.length) {
      const ul = el("ul");
      for (const f of task.report.findings) ul.append(el("li", `[${f.result}] ${f.criterion}：${f.detail}`));
      rBox.append(ul);
    }
    box.append(el("h3", "结果报告"), rBox);
  }

  const proc = el("details");
  proc.append(el("summary", "展开任务上下文、原始报告 JSON 与执行过程"));
  if (task.context) proc.append(el("h3", "任务上下文"), el("p", task.context, "preserve"));
  if (task.report) proc.append(el("h3", "原始报告 JSON"), el("pre", JSON.stringify(task.report, null, 2)));
  if (Array.isArray(events) && events.length) {
    proc.append(el("h3", "事件记录"));
    for (const ev of events) {
      proc.append(el("p", `#${ev.seq} · ${ev.type} · ${ev.sender} → ${ev.recipient}`, "meta"));
    }
  }
  box.append(proc);
}

async function refresh() {
  if (!authed || polling) return;
  polling = true;
  try {
    const data = await api("/api/hub/tasks");
    renderPartialErrors(data);
    const allTasks = Array.isArray(data.tasks) ? data.tasks : [];
    renderTeamOverview(allTasks, !Array.isArray(data.tasks) || Boolean(data.partial_failure));
    const attnTasks = allTasks.filter(t => ATTENTION_STATES.has(t.status) || isUnreadReport(t));
    const badge = byId("attn-count");
    badge.textContent = String(attnTasks.length);
    badge.hidden = attnTasks.length === 0;

    const shown = filterMode === "attention" ? attnTasks : allTasks;
    const listEl = byId("tasks");
    const sig = JSON.stringify([filterMode, shown.map(t => [taskKey(t), t.status, t.updated_at, isUnreadReport(t)]), activeKey]);
    if (sig !== lastListSig) {
      const focusedKey = listEl.contains(document.activeElement) ? document.activeElement.dataset.key : null;
      const items = shown.map(t => {
        const key = taskKey(t);
        const btn = el("button", undefined, "task");
        btn.type = "button";
        btn.dataset.key = key;
        // Keep the native button role for keyboard and screen-reader users.
        btn.setAttribute("aria-pressed", String(activeKey === key));
        const top = el("div", undefined, "task-top");
        const pills = el("div", undefined, "task-pills");
        const [stText, stCls] = statusMeta(t.status);
        pills.append(el("span", stText, "pill " + stCls));
        if (isUnreadReport(t)) pills.append(el("span", "待查看", "pill badge-unread"));
        top.append(pills, el("span", NAMES[t.assignee] || t.assignee || "", "meta"));
        btn.append(top, el("strong", t.objective));
        btn.addEventListener("click", () => {
          activeKey = key;
          activeBridge = t.bridge;
          activeId = t.task_id;
          if (t.has_report || t.report || t.status === "review") seenReports.set(key, t.updated_at || t.status);
          lastDetailSig = "";
          refresh();
        });
        return btn;
      });
      const emptyMsg = filterMode === "attention" ? "当前没有需要你处理的任务。" : "暂无任务，在上方输入一句话即可派单。";
      listEl.replaceChildren(...(items.length ? items : [el("p", emptyMsg, "meta")]));
      if (focusedKey) items.find(b => b.dataset.key === focusedKey)?.focus({ preventScroll: true });
      lastListSig = sig;
    }

    if (activeBridge && activeId) {
      const res = await api(`/api/hub/${encodeURIComponent(activeBridge)}/tasks/${encodeURIComponent(activeId)}`);
      const task = res.task || res;
      if (task.report || task.status === "review") seenReports.set(activeKey, task.updated_at || task.status);
      const dSig = JSON.stringify([task, res.events || []]);
      if (dSig !== lastDetailSig) {
        renderDetail(activeBridge, task, res.events || []);
        lastDetailSig = dSig;
      }
    }
  } catch (err) {
    renderTeamOverview([], true);
    if (authed) notice(err.message, "err");
  } finally {
    polling = false;
  }
}

async function boot() {
  try {
    const code = takeBootstrapCode();
    if (code) {
      const ex = await api("/api/hub/session/exchange", { method: "POST", body: { code } });
      showReady(ex);
      await refresh();
      return;
    }
    const info = await api("/api/hub/session");
    if (!info || info.authenticated === false) {
      showLocked("尚未建立本机授权会话，请通过 Start-MeowAI.cmd 重新打开工作台。");
      return;
    }
    showReady(info);
    await refresh();
  } catch (err) {
    if (err.status !== 401) {
      showLocked(`无法建立工作台会话（${err.message}）。请确认服务已启动并通过 Start-MeowAI.cmd 打开。`);
    }
  }
}

byId("model-select").addEventListener("change", e => {
  const isManual = MANUAL_MODELS.has(e.target.value);
  byId("manual-wrap").hidden = !isManual;
  if (!isManual) byId("quick-form").elements.explicitManual.checked = false;
});

byId("quick-objective").addEventListener("keydown", e => {
  if ((e.ctrlKey || e.metaKey) && e.key === "Enter") {
    e.preventDefault();
    byId("quick-form").requestSubmit();
  }
});

byId("quick-form").addEventListener("submit", async e => {
  e.preventDefault();
  const form = e.currentTarget;
  const fields = form.elements;
  const payload = buildDispatchPayload(fields);
  if (!payload.objective) return;

  // 同一草稿持久保留同一 Idempotency-Key，网络未明或重试绝不自动生成新键
  const sig = JSON.stringify(payload);
  if (draftIdem.key && draftIdem.sig !== sig) { notice("上一张任务提交结果待确认，请先核对任务列表。"); return; }
  if (!draftIdem.key) {
    draftIdem = { sig, key: newUuid() };
    try { sessionStorage.setItem(draftStoreKey, JSON.stringify(draftIdem)); } catch { draftIdem = {sig:"",key:""}; throw new Error("无法安全保存提交凭据，请恢复浏览器会话后重试。"); }
  }

  const btn = byId("quick-submit");
  btn.disabled = true;
  notice("正在提交到后端真实队列…");
  try {
    const res = await api("/api/hub/dispatch", {
      method: "POST",
      body: payload,
      headers: { "Idempotency-Key": draftIdem.key },
    });
    const t = res.task || res;
    // 仅在明确收到成功回执后清空草稿并释放当前 Idempotency-Key
    form.reset();
    byId("manual-wrap").hidden = true;
    draftIdem = { sig: "", key: "" };
    try { sessionStorage.removeItem(draftStoreKey); } catch {}
    if (t.bridge && t.task_id) {
      activeBridge = t.bridge;
      activeId = t.task_id;
      activeKey = taskKey(t);
      lastDetailSig = "";
    }
    const shortId = (t.task_id || "").slice(0, 8);
    notice(
      t.status === "pending_owner"
        ? `已提交（${shortId}）：需 Owner 本人审批后才会入队（请通过旧版 8766 入口处理）。`
        : t.status === "queued"
          ? (t.assignee === "deepseek" ? `已入队（${shortId}），尚未执行。请到原 DeepSeek Harness 会话启动。` : `已入队（${shortId}）：正在等待 ${NAMES[t.assignee] || t.assignee || "成员"} 领取，尚未开跑。`)
          : `已提交（${shortId}）：当前状态「${statusMeta(t.status)[0]}」。`
    );
    await refresh();
  } catch (err) {
    // 保留草稿与同一 Idempotency-Key；网络未明绝不显示成功
    notice(
      err.uncertain
        ? `提交结果未明（${err.message}）：已保留草稿与原 Idempotency-Key，请先点击刷新核对列表，确认未入队后再重试。`
        : `提交未成功（${err.message}）：已保留草稿，修正后可重试。`,
      err.uncertain ? "warn" : "err"
    );
  } finally {
    btn.disabled = false;
  }
});

function setFilter(mode) {
  filterMode = mode;
  byId("tab-all").setAttribute("aria-selected", String(mode === "all"));
  byId("tab-attention").setAttribute("aria-selected", String(mode === "attention"));
  lastListSig = "";
  refresh();
}

byId("tab-all").addEventListener("click", () => setFilter("all"));
byId("tab-attention").addEventListener("click", () => setFilter("attention"));
byId("retry-auth").addEventListener("click", boot);
byId("refresh").addEventListener("click", refresh);
byId("quota-refresh")?.addEventListener("click", loadQuotaCenter);
boot();
setInterval(() => { if (authed) refresh(); }, 3000);
function summarizeRecentTeamTasks(allTasks) {
  const counts = new Map();
  const seen = new Set();
  for (const t of allTasks) {
    if (!t || !t.task_id || !t.assignee || !t.bridge) continue;
    const key = taskKey(t);
    if (seen.has(key)) continue;
    seen.add(key);
    const row = counts.get(t.assignee) || { queued: 0, running: 0, attention: 0 };
    if (t.status === "queued") row.queued++;
    else if (t.status === "running") row.running++;
    else if (ATTENTION_STATES.has(t.status)) row.attention++;
    counts.set(t.assignee, row);
  }
  return counts;
}

function renderTeamOverview(allTasks, incomplete) {
  const list = byId("team-members"), note = byId("team-note");
  if (!list || !note) return;
  const available = !incomplete && authed;
  const counts = available ? summarizeRecentTeamTasks(allTasks) : new Map();
  const modes = {
    "gemini-neon": "自动接单",
    "gemini-hydrogen": "自动接单",
    deepseek: "需要手动唤醒",
    claude: "按需，逐单审批",
    codex: "暂停派单",
  };
  note.textContent = available
    ? "已读取当前工作台最近任务（" + new Date().toLocaleTimeString() + "）。"
    : "任务数据尚未完整读取，暂不显示统计。";
  const sig = JSON.stringify([available, Array.from(counts.entries()).sort()]);
  if (list.dataset.summary === sig) return;
  list.dataset.summary = sig;
  list.replaceChildren(...Object.entries(modes).map(([id, mode]) => {
    const x = counts.get(id) || {queued: 0, running: 0, attention: 0};
    const stats = available ? " · 排队 " + x.queued + " · 执行 " + x.running + " · 待处理 " + x.attention : "";
    const item = el("li");
    item.append(el("strong", NAMES[id]), el("span", " · " + mode + stats));
    return item;
  }));
}
// --- S1-04: Modern 3-Column V1 Control Plane Bindings (server-authoritative) ---
let v1SelectedTaskId = null;
let v1CachedTasks = [];
let v1ActiveView = "v1";

function switchWorkspaceView(view) {
  v1ActiveView = view;
  const views = {
    v1: byId("v1-tasks-panel"),
    bridge: byId("view-bridge"),
    quota: byId("view-quota"),
  };
  Object.entries(views).forEach(([k, node]) => {
    if (node) node.hidden = k !== view;
  });
  document.querySelectorAll("[data-view]").forEach((btn) => {
    btn.setAttribute("aria-selected", String(btn.dataset.view === view));
  });
  if (view === "quota") loadQuotaCenter();
  if (view === "bridge") refresh();
  if (view === "v1") loadV1Overview();
}

document.querySelectorAll("[data-view]").forEach((btn) => {
  btn.addEventListener("click", () => switchWorkspaceView(btn.dataset.view));
});

function v1Notice(msg, tone = "") {
  const node = byId("v1-notice");
  if (!node) return;
  node.textContent = msg || "";
  node.className = tone ? `notice-${tone}` : "";
}

function v1StatusClass(st) {
  if (st === "VERIFIED" || st === "MERGED" || st === "AVAILABLE") return "st-ok";
  if (st === "RUNNING" || st === "DISPATCHING" || st === "ACTIVE") return "st-run";
  if (st === "OPEN" || st === "LOW" || st === "RECONCILING" || st === "UNKNOWN") return "st-warn";
  if (st === "SUBMITTED") return "st-rev";
  if (st === "FAILED" || st === "EXHAUSTED" || st === "COOLDOWN" || st === "PAUSED") return "st-bad";
  return "";
}

async function loadV1Overview() {
  if (!authed) return;
  try {
    const data = await api("/api/v1/engine/overview");
    v1CachedTasks = data.tasks || [];
    renderV1Kpis(v1CachedTasks, data.pools || []);
    renderV1Tasks(v1CachedTasks);
    renderV1Pools(data.pools || [], data.overrides || []);
    renderV1Events(data.events || []);
    if (v1SelectedTaskId) {
      const found = v1CachedTasks.find((t) => t.task_id === v1SelectedTaskId);
      if (found) renderV1Selected(found);
    } else if (v1CachedTasks.length) {
      selectV1Task(v1CachedTasks[0]);
    }
  } catch (err) {
    v1Notice(`V1 状态读取失败：${err.message}`, "err");
  }
}

function renderV1Kpis(tasks, pools) {
  const setTxt = (id, v) => { const n = byId(id); if (n) n.textContent = String(v); };
  setTxt("kpi-total", tasks.length);
  setTxt("nav-v1-count", tasks.length);
  setTxt("kpi-open", tasks.filter((t) => t.status === "OPEN").length);
  setTxt("kpi-verified", tasks.filter((t) => t.status === "VERIFIED" || t.status === "MERGED").length);
  const gem = pools.find((p) => p.pool_id === "gemini");
  setTxt("kpi-slot", gem ? `${gem.in_use_slots}/${gem.max_slots}` : "0/1");
}

function selectV1Task(task) {
  v1SelectedTaskId = task.task_id;
  if (byId("v1-ov-task-id")) byId("v1-ov-task-id").value = task.task_id;
  if (byId("v1-merge-task-id")) byId("v1-merge-task-id").value = task.task_id;
  if (byId("v1-merge-attempt-id")) byId("v1-merge-attempt-id").value = task.verified_attempt_id || task.active_attempt_id || "";
  if (byId("v1-merge-commit-sha")) byId("v1-merge-commit-sha").value = task.verified_commit_sha || "";
  if (byId("v1-merge-evidence-ref")) byId("v1-merge-evidence-ref").value = task.verified_evidence_ref || "";
  renderV1Tasks(v1CachedTasks);
  renderV1Selected(task);
}

function renderV1Selected(task) {
  const box = byId("v1-selected-detail");
  if (!box) return;
  box.hidden = false;
  byId("v1-sel-title").textContent = `${task.task_id.slice(0, 8)} · ${task.objective}`;
  const pill = byId("v1-sel-status");
  pill.textContent = task.dispatch_frozen ? `${task.status} · FROZEN` : task.status;
  pill.className = `pill ${v1StatusClass(task.status)}`;

  const order = ["OPEN", "SUBMITTED", "VERIFIED", "MERGED"];
  const currentIdx = task.status === "MERGED" ? 3 : task.status === "VERIFIED" ? 2 : task.active_attempt_id ? 1 : 0;
  document.querySelectorAll("#v1-sel-stepper .step-node").forEach((node) => {
    const idx = order.indexOf(node.dataset.step);
    node.className = "step-node" + (idx < currentIdx ? " done" : idx === currentIdx ? " active" : "");
  });

  const meta = byId("v1-sel-meta");
  const rows = [
    ["完整 Task ID", task.task_id],
    ["目标仓库 / 基准 SHA", `${task.repo_ref || "未指定"} @ ${(task.base_sha || "-").slice(0, 12)}`],
    ["白名单验证命令", task.verify_cmd_id || "未指定"],
    ["在途 Attempt", task.active_attempt_id || "无"],
    ["已验证 SHA", task.verified_commit_sha || "尚未通过确定性验证"],
    ["验证证据引用", task.verified_evidence_ref || "无"],
  ];
  if (task.dispatch_frozen) rows.push(["冻结原因", task.freeze_reason || "历史任务默认冻结"]);
  meta.replaceChildren(...rows.map(([k, v]) => {
    const r = el("div", "", "kv-row");
    r.append(el("span", k), el("code", String(v)));
    return r;
  }));

  const dispBtn = byId("v1-sel-dispatch-btn");
  if (dispBtn) {
    dispBtn.disabled = task.status !== "OPEN" || Boolean(task.dispatch_frozen) || Boolean(task.active_attempt_id);
  }
}

function renderV1Tasks(tasks) {
  const box = byId("v1-task-list");
  if (!box) return;
  if (!tasks.length) {
    box.replaceChildren(el("p", "暂无 V1 任务，在上方输入框创建第一条任务。", "meta"));
    return;
  }
  box.replaceChildren(...tasks.slice(0, 20).map((t) => {
    const card = el("div", "", "v1-task-card" + (t.task_id === v1SelectedTaskId ? " selected" : ""));
    const head = el("div", "", "v1-task-head");
    const pills = el("div", "", "row");
    pills.append(el("span", t.status, `pill ${v1StatusClass(t.status)}`));
    if (t.dispatch_frozen) pills.append(el("span", "冻结派单", "pill st-bad"));
    if (t.verify_cmd_id) pills.append(el("code", t.verify_cmd_id));
    head.append(el("code", t.task_id.slice(0, 8)), pills);

    const obj = el("div", t.objective, "v1-task-obj");
    const foot = el("div", "", "v1-task-foot");
    const leftMeta = `${t.repo_ref || "local"} · base=${(t.base_sha || "-").slice(0, 7)}`;
    const rightMeta = t.verified_commit_sha
      ? `VERIFIED ${t.verified_commit_sha.slice(0, 10)}`
      : (t.active_attempt_id ? `Attempt ${t.active_attempt_id.slice(0, 8)}` : "待派发");
    foot.append(el("span", leftMeta), el("span", rightMeta, "mono"));

    card.append(head, obj, foot);
    card.addEventListener("click", () => selectV1Task(t));
    return card;
  }));
}

function renderV1Pools(pools, overrides) {
  const list = byId("v1-pool-list");
  if (!list) return;
  list.replaceChildren(...pools.map((p) => {
    const li = el("li", "", "pool-card");
    const top = el("div", "", "pool-top");
    const st = p.effective_availability || "UNKNOWN";
    const dotCls = st === "AVAILABLE" ? "dot-ok" : st === "EXHAUSTED" || st === "COOLDOWN" ? "dot-bad" : "dot-warn";
    const nameWrap = el("span", "", "pool-name");
    nameWrap.append(el("span", "", `dot ${dotCls}`), el("span", ` ${p.pool_id}`));
    top.append(nameWrap, el("span", p.expired ? `${st} (过期)` : st, `pill ${v1StatusClass(st)}`));

    const pct = p.max_slots > 0 ? Math.min(100, Math.round((p.in_use_slots / p.max_slots) * 100)) : 0;
    const track = el("div", "", "slot-bar-track");
    const fill = el("div", "", "slot-bar-fill" + (p.max_slots === 0 ? " disabled" : pct >= 100 ? " full" : ""));
    fill.style.width = `${p.max_slots === 0 ? 100 : pct}%`;
    track.append(fill);

    const sub = el("div", `并发槽位 ${p.in_use_slots}/${p.max_slots} · 来源 ${p.source || "default"}`, "meta");
    li.append(top, track, sub);
    return li;
  }));
  if (overrides.length) {
    const note = el("li", `最近一次性审计放行：${overrides.length} 条`, "meta");
    list.append(note);
  }
}

function renderV1Events(events) {
  const list = byId("v1-event-list");
  if (!list) return;
  if (!events.length) {
    list.replaceChildren(el("li", "暂无审计事件。", "meta"));
    return;
  }
  list.replaceChildren(...events.slice(-25).reverse().map((ev) => {
    const tone = ev.event_type.includes("reject") || ev.event_type.includes("fail")
      ? "ev-bad"
      : ev.event_type.includes("passed") || ev.event_type.includes("merged")
        ? "ev-ok"
        : ev.event_type.includes("reconcil") || ev.event_type.includes("override")
          ? "ev-warn"
          : "";
    const li = el("li", "", `event-row ${tone}`);
    const top = el("div", "", "event-top");
    top.append(el("strong", `#${ev.seq} ${ev.event_type}`, "mono"), el("span", ev.source, "pill"));
    const sub = el("span", `task=${(ev.task_id || "-").slice(0, 8)} · ${ev.created_at || ""}`, "meta mono");
    li.append(top, sub);
    return li;
  }));
}

async function v1OwnerPost(path, body) {
  const token = (byId("v1-owner-token")?.value || "").trim();
  if (!token) throw new Error("请先在右侧审批区输入 Owner Bearer 令牌");
  const res = await fetch(path, {
    method: "POST",
    headers: {
      "Content-Type": "application/json",
      "Authorization": `Bearer ${token}`,
    },
    body: JSON.stringify(body),
  });
  const data = await res.json().catch(() => ({}));
  if (!res.ok) throw new Error(data.detail || data.code || `HTTP ${res.status}`);
  return data;
}

byId("v1-refresh")?.addEventListener("click", () => {
  loadV1Overview();
  if (v1ActiveView === "bridge") refresh();
  if (v1ActiveView === "quota") loadQuotaCenter();
});

byId("v1-create-form")?.addEventListener("submit", async (e) => {
  e.preventDefault();
  try {
    const created = await api("/api/v1/engine/tasks", {
      method: "POST",
      body: {
        objective: byId("v1-objective").value.trim(),
        repo_ref: byId("v1-repo-ref").value.trim(),
        base_sha: byId("v1-base-sha").value.trim(),
        verify_cmd_id: byId("v1-verify-cmd").value.trim(),
      },
    });
    byId("v1-create-form").reset();
    v1SelectedTaskId = created.task_id;
    v1Notice(`已创建 V1 任务：${created.task_id.slice(0, 8)}`);
    await loadV1Overview();
  } catch (err) {
    v1Notice(`创建任务失败：${err.message}`, "err");
  }
});

byId("v1-sel-dispatch-btn")?.addEventListener("click", async () => {
  if (!v1SelectedTaskId) return;
  try {
    const res = await api("/api/v1/engine/dispatch", {
      method: "POST",
      headers: { "Idempotency-Key": `ui-${newUuid().replace(/-/g, "").slice(0, 20)}` },
      body: { task_id: v1SelectedTaskId, model: "gemini-neon", effort: "high" },
    });
    v1Notice(`派单结果：${res.outcome}（Attempt ${res.attempt?.attempt_id?.slice(0, 8) || "-"}）`);
    await loadV1Overview();
  } catch (err) {
    v1Notice(`派单被门禁拦截：${err.message}`, "warn");
    await loadV1Overview();
  }
});

byId("v1-override-form")?.addEventListener("submit", async (e) => {
  e.preventDefault();
  try {
    const rec = await v1OwnerPost("/api/v1/engine/overrides", {
      task_id: byId("v1-ov-task-id").value.trim(),
      pool_id: byId("v1-ov-pool-id").value.trim(),
      account_ref: byId("v1-ov-account").value.trim(),
      reason: byId("v1-ov-reason").value.trim(),
    });
    v1Notice(`已签发一次性审计放行：${rec.override_id.slice(0, 12)}`);
    await loadV1Overview();
  } catch (err) {
    v1Notice(`放行失败：${err.message}`, "err");
  }
});

byId("v1-merge-form")?.addEventListener("submit", async (e) => {
  e.preventDefault();
  try {
    const tid = byId("v1-merge-task-id").value.trim();
    const res = await v1OwnerPost(`/api/v1/engine/tasks/${encodeURIComponent(tid)}/approve-merge`, {
      attempt_id: byId("v1-merge-attempt-id").value.trim(),
      commit_sha: byId("v1-merge-commit-sha").value.trim(),
      evidence_ref: byId("v1-merge-evidence-ref").value.trim(),
      merged_sha: byId("v1-merge-sha").value.trim(),
      reason: byId("v1-merge-reason").value.trim(),
    });
    v1Notice(`任务 ${res.task_id.slice(0, 8)} 已审批合并（${res.status}）`);
    await loadV1Overview();
  } catch (err) {
    v1Notice(`合并审批被服务端拒绝：${err.message}`, "err");
  }
});

byId("v1-reconcile-btn")?.addEventListener("click", async () => {
  try {
    const res = await api("/api/v1/engine/reconcile-timeouts", { method: "POST", body: {} });
    v1Notice(`对账扫描完成：转入 RECONCILING 的 Attempt 数 = ${(res.reconciling || []).length}`);
    await loadV1Overview();
  } catch (err) {
    v1Notice(`对账扫描失败：${err.message}`, "err");
  }
});

// Trigger initial V1 load right after bootstrap login finishes
setTimeout(() => { if (authed) loadV1Overview(); }, 350);
setInterval(() => { if (authed) loadV1Overview(); }, 5000);
