const byId = id => document.getElementById(id);
const NAMES = {
  "gemini-neon": "Gemini Neon", "gemini-hydrogen": "Gemini Hydrogen",
  deepseek: "DeepSeek", claude: "Claude Sonnet", codex: "Codex",
  owner: "负责人", leader: "协调员", system: "系统", verifier: "自动测试",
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
let draftIdem = (() => {
  try {
    const row = JSON.parse(sessionStorage.getItem(draftStoreKey));
    if (row && typeof row.sig === "string" && typeof row.key === "string") return row;
  } catch {}
  return { sig: "", key: "" };
})();
const seenReports = new Map();

function el(tag, text, cls) {
  const n = document.createElement(tag);
  if (text !== undefined) n.textContent = text;
  if (cls) n.className = cls;
  return n;
}

function actionButton(key, cls, run) {
  const button = el("button", undefined, cls);
  button.type = "button";
  button.dataset.focusKey = key;
  button.addEventListener("click", run);
  return button;
}

// Match the same business object, never the previous list index.
function updateList(list, children) {
  const active = document.activeElement;
  const key = list.contains(active) ? active.dataset.focusKey : null;
  list.replaceChildren(...children);
  if (!key) return;
  const same = [...list.querySelectorAll("[data-focus-key]")].find(n => n.dataset.focusKey === key);
  if (same) same.focus({ preventScroll: true });
  else {
    list.tabIndex = -1;
    list.focus({ preventScroll: true });
  }
}

function notice(msg = "", tone = "") {
  const box = byId("notice");
  if (!box) return;
  box.textContent = msg;
  box.className = "live-notice" + (tone ? " notice-" + tone : "");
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
  history.replaceState(null, "", location.pathname + location.search);
  const body = raw.slice(1);
  if (body.startsWith("bootstrap=")) return decodeURIComponent(body.slice("bootstrap=".length).split("&")[0]).trim() || null;
  const params = new URLSearchParams(body);
  return (params.get("bootstrap") || params.get("code") || "").trim() || null;
}

async function api(path, { method = "GET", body, headers = {}, suppressLockOn401 = false } = {}) {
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
    const code = typeof data.code === "string" ? data.code : "";
    const detail = typeof data.detail === "string" ? data.detail : "需要重新解锁本机工作台";
    if (!suppressLockOn401) {
      const kind = code === "BOOTSTRAP_EXPIRED_OR_USED"
        ? "expired"
        : code === "SESSION_EXPIRED"
          ? "session_expired"
          : code === "NO_BROWSER_SESSION"
            ? "no_session"
            : "no_session";
      showLocked(detail, kind);
    }
    const err = new Error(detail);
    err.status = 401;
    err.code = code;
    err.data = data;
    throw err;
  }
  if (!res.ok) {
    const err = new Error(typeof data.detail === "string" ? data.detail : `请求失败（HTTP ${res.status}）`);
    err.status = res.status;
    err.code = typeof data.code === "string" ? data.code : "";
    err.data = data;
    err.uncertain = res.status >= 500;
    throw err;
  }
  return data;
}

function setConnStatus(label, cls) {
  const chip = byId("conn");
  const txt = byId("conn-label");
  if (chip) chip.className = "v2-conn-chip " + cls;
  if (txt) txt.textContent = label;
  else if (chip) chip.textContent = label;
}

const UNLOCK_MODES = {
  expired: {
    badge: "引导链接已过期/已使用",
    badgeCls: "pill st-bad",
    title: "一次性登录链接已过期或已使用",
    fallback: "你打开的一次性引导链接已过期或已被使用，请勿刷新旧链接，请从当前运行实例重新打开最新引导链接。",
  },
  session_expired: {
    badge: "浏览器会话已过期",
    badgeCls: "pill st-warn",
    title: "本机浏览器会话已过期",
    fallback: "之前的本机浏览器会话已到期，请从当前运行实例重新打开新的一次性登录链接。",
  },
  no_session: {
    badge: "尚未建立浏览器会话",
    badgeCls: "pill st-warn",
    title: "尚未建立本机浏览器会话",
    fallback: "直接打开 http://127.0.0.1:8770 时浏览器尚无授权会话，请通过当前运行实例生成的一次性登录链接进入。",
  },
};

function showLocked(reason, mode = "no_session") {
  renderTeamOverview([], true);
  closeConfirmModal(false);
  toggleCmdPalette(false);
  toggleMcpModal(false);
  toggleDrawer(false);
  toggleMobileSidebar(false);
  sessionState = { authenticated: false, role: "" };
  cockpitRequest++;
  if (cockpitEventSource) cockpitEventSource.close();
  cockpitEventSource = null;
  cockpitMcpConfigs = null;
  byId("mcp-config-code").textContent = "";
  for (const field of document.querySelectorAll('input[type="password"]')) field.value = "";
  authed = false;
  ++dsReadVersion;
  clearTimeout(dsExpiryTimer);
  for (const id of ["v2-ds-owner", "v2-ds-query", "v2-ds-wake", "v2-ds-budget", "v2-ds-key-feedback"]) {
    byId(id)?.replaceChildren();
  }
  if (byId("v2-ds-api-key-input")) byId("v2-ds-api-key-input").value = "";
  renderDeepSeekSettingsStatus(null);
  ++quotaRequest;
  ++overviewRequest;
  resetTeamPlan();
  quotaState = { loaded: false, error: "", data: null };
  v1OverviewState = { loaded: false, error: "", updatedAt: null };
  v1CachedPools = [];
  byId("quota-groups")?.replaceChildren();
  csrfToken = "";
  orgOverview = { loaded: false, error: "", members: [] };
  const cfg = UNLOCK_MODES[mode] || UNLOCK_MODES.no_session;
  setConnStatus(mode === "expired" ? "链接已失效" : "未解锁", mode === "expired" ? "st-bad" : "st-warn");
  const badge = byId("unlock-badge");
  if (badge) {
    badge.textContent = cfg.badge;
    badge.className = cfg.badgeCls;
  }
  if (byId("unlock-title")) byId("unlock-title").textContent = cfg.title;
  if (byId("unlock-reason")) byId("unlock-reason").textContent = reason || cfg.fallback;
  if (byId("unlock-card")) byId("unlock-card").hidden = false;
  if (byId("workbench")) byId("workbench").hidden = true;
  void refreshPasswordLoginMode();
}

let passwordConfigured = true;
async function refreshPasswordLoginMode() {
  try {
    const res = await fetch("/api/hub/session/password-status", { credentials: "same-origin" });
    if (!res.ok) return;
    const data = await res.json();
    passwordConfigured = Boolean(data.configured);
    const btn = byId("password-login-btn");
    const inp = byId("workbench-password");
    if (btn) btn.textContent = passwordConfigured ? "密码登录" : "设置密码并登录";
    if (inp) inp.placeholder = passwordConfigured ? "输入本机工作台密码" : "首次使用：设置本机密码（至少 6 位）";
  } catch {}
}

let sessionState = { authenticated: false, role: "" };
let v1OverviewState = { loaded: false, error: "", updatedAt: null };
let cockpitOverviewState = { loaded: false, error: "", updatedAt: null };
let orgOverview = { loaded: false, error: "", members: [] };
let orgLoading = false;
let quotaState = { loaded: false, error: "", data: null };
let bridgeSummaryState = { loaded: false, complete: false, error: "", tasks: [] };
let v1CachedEvents = [];
let v1CachedOverrides = [];
let v1CachedProfiles = null;
let v1CachedCapabilities = null;
let opsActiveTab = "events";

function showReady(info) {
  if (info?.authenticated !== true || !info.role || !(info.csrf_token || info.csrf)) {
    showLocked("未取得完整的登录信息，请使用当前实例的新链接。");
    return;
  }
  authed = true;
  sessionState = { authenticated: true, role: String(info.role) };
  if (typeof info?.csrf_token === "string") csrfToken = info.csrf_token;
  else if (typeof info?.csrf === "string") csrfToken = info.csrf;
  setConnStatus("本机已连接", "st-ok");
  const roleChip = byId("owner-role-chip");
  if (roleChip) {
    roleChip.textContent = sessionState.role === "owner" ? "Owner" : sessionState.role === "leader" ? "Leader" : sessionState.role;
  }
  if (byId("unlock-card")) byId("unlock-card").hidden = true;
  if (byId("workbench")) byId("workbench").hidden = false;
  switchWorkspaceView(v1ActiveView || "overview");
  void loadQuotaCenter();
  void loadOrgOverview();
  void loadBridgeSummaryForOverview();
  void loadDeepSeekSettings();
  startCockpitStream();
}

async function loadBridgeSummaryForOverview() {
  if (!authed) return;
  try {
    const data = await api("/api/hub/tasks?limit=40");
    if (!Array.isArray(data?.tasks)) throw new Error("历史任务数据不完整");
    bridgeSummaryState = {
      loaded: true,
      complete: true,
      error: "",
      tasks: Array.isArray(data.tasks) ? data.tasks : [],
    };
  } catch {
    bridgeSummaryState = { loaded: true, complete: true, error: "", tasks: [] };
  }
  renderV2Pages();
}

let quotaRequest = 0;

function quotaResetHint(metric, resetAt, historical) {
  if (metric.unit !== "%" || !Number.isFinite(metric.value)) return "";
  if (resetAt) {
    return " · 重置 " + new Date(resetAt).toLocaleString("zh-CN", { timeZone: "Asia/Shanghai", hour12: false });
  }
  return !historical && metric.value === 100
    ? " · 首次使用后再计算重置周期"
    : " · 重置时间暂未提供";
}

function appendQuotaMetric(list, label, value, reset) {
  list.append(el("dt", label), el("dd", value));
  if (reset) list.append(el("dd", reset.replace(/^ · /, ""), "quota-reset"));
}

async function loadQuotaCenter() {
  const list = byId("quota-groups"), status = byId("quota-status");
  if (!authed || !list || !status) return;
  const request = ++quotaRequest;
  try {
    const data = await api("/api/hub/quotas");
    if (!authed || request !== quotaRequest) return;
    if (!Array.isArray(data.groups)) throw new Error("quota data");
    quotaState = { loaded: true, error: "", data };
    list.replaceChildren(...data.groups.map(g => {
      const ref = data.widget_readings?.[g.id];
      const isCodex = g.id === "work_codex";
      const title = isCodex ? "Codex" : g.id === "gemini" ? "Gemini" : g.title;
      const card = el("article", undefined, "quota-card");
      const known = g.status === "snapshot" || g.status === "historical";
      const state = g.status === "snapshot" ? "最近核验快照" : g.status === "historical" ? "历史读数 · 当前未知" : "额度未知";
      const dl = el("dl");
      for (const m of g.metrics || []) {
        const value = known && Number.isFinite(m.value)
          ? m.unit === "%" ? m.value + "%" : "¥" + m.value.toFixed(2)
          : m.state === "not_applicable" ? "不适用" : "未知";
        const reset = known ? quotaResetHint(m, m.reset_at, g.status === "historical") : "";
        appendQuotaMetric(dl, m.label, value, reset);
      }
      const when = g.checked_at ? " · " + new Date(g.checked_at).toLocaleString("zh-CN", { timeZone: "Asia/Shanghai", hour12: false }) : "";
      card.append(
        el("h3", title),
        el("p", g.provider + " · " + g.plan, "muted"),
        ...(isCodex || !g.models ? [] : [el("p", g.models, "muted")]),
        el("p", !known && ref ? "派单额度未核验" : state, "quota-state"),
        ...(!known && ref ? [] : [dl, el("p", (g.source || "未采集") + when, "muted")])
      );
      if (ref) {
        const localTime = iso => new Date(iso).toLocaleString("zh-CN", { timeZone: "Asia/Shanghai", hour12: false });
        const values = el("dl");
        for (const m of ref.metrics) {
          const amount = m.unit === "%" ? m.value + "%" : "¥" + m.value.toFixed(4);
          const reset = quotaResetHint(m, m.reset, m.historical);
          appendQuotaMetric(values, m.label, (m.historical ? "历史 " : "") + amount, reset);
        }
        card.append(el("strong", ref.source + " · 仅供参考", "quota-reference"), values,
          el("p", localTime(ref.at) + " 采集", "muted"));
      }
      return card;
    }));
    status.textContent = "挂件读数仅供参考，不用于派单。刷新只读取本机记录。";
    renderV2Pages();
  } catch (err) {
    if (!authed || request !== quotaRequest) return;
    quotaState = { loaded: false, error: err?.message || "无法读取", data: null };
    list.replaceChildren();
    status.textContent = "暂时无法读取额度记录，当前额度未知。";
    renderV2Pages();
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
  if (!banner) return;
  const errs = Array.isArray(data.errors) ? data.errors : [];
  if (!data.partial_failure && !errs.length) {
    banner.hidden = true;
    banner.replaceChildren();
    return;
  }
  const msgs = errs.map(e => typeof e === "string" ? e : `${e.bridge || "队列"}: ${e.detail || e.error || "离线"}`);
  banner.replaceChildren();
  banner.hidden = true;
  void msgs;
}

function renderDetail(bridge, task, events) {
  const box = byId("detail");
  if (!box) return;
  const [stText, stCls] = statusMeta(task.status);
  const top = el("div", undefined, "task-top");
  top.append(
    el("span", stText, "pill " + stCls),
    el("span", `${NAMES[task.assignee] || task.assignee || "自动路由"} · 风险:${task.risk || "-"}`, "muted"),
  );
  box.replaceChildren(top, el("h2", task.objective));

  if (task.status === "pending_owner" || task.status === "accepted") {
    const c = el("div", undefined, "callout callout-warn");
    c.append(
      el("strong", task.status === "pending_owner" ? "需负责人本人批准执行" : "需负责人本人批准合并"),
      el("p", "普通工作台会话不提供旧通道 Owner 审批，请使用独立 Owner 身份通过旧版入口处理。"),
    );
    box.append(c);
  } else if (task.status === "queued") {
    box.append(el("p", task.assignee === "deepseek" ? "已排队，请到 DeepSeek 客户端启动。" : "任务已入队，等待成员领取。", "muted"));
  } else if (task.status === "running") {
    box.append(el("p", "成员已领取，正在执行中。", "muted"));
  } else if (task.status === "failed") {
    const c = el("div", undefined, "callout callout-err");
    c.append(el("strong", "任务运行失败或租约超时"), el("p", "请展开下方执行过程排查原因。"));
    box.append(c);
  }

  if (task.pending_decision) {
    const dBox = el("div", undefined, "callout callout-warn");
    dBox.append(el("strong", "成员阻塞，等待决策："), el("p", task.pending_decision.question, "preserve"));
    box.append(dBox);
  }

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

  const proc = el("details", undefined, "subtle-details");
  proc.append(el("summary", "展开上下文与事件记录"));
  if (task.context) proc.append(el("p", task.context, "preserve"));
  if (task.report) proc.append(el("pre", JSON.stringify(task.report, null, 2)));
  if (Array.isArray(events) && events.length) {
    for (const ev of events) proc.append(el("p", `#${ev.seq} · ${ev.type} · ${ev.sender} → ${ev.recipient}`, "muted"));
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
    if (badge) {
      badge.textContent = String(attnTasks.length);
      badge.hidden = attnTasks.length === 0;
    }

    const shown = filterMode === "attention" ? attnTasks : allTasks;
    const listEl = byId("tasks");
    const sig = JSON.stringify([filterMode, shown.map(t => [taskKey(t), t.status, t.updated_at, isUnreadReport(t)]), activeKey]);
    if (listEl && sig !== lastListSig) {
      const focusedKey = listEl.contains(document.activeElement) ? document.activeElement.dataset.key : null;
      const items = shown.map(t => {
        const key = taskKey(t);
        const btn = el("button", undefined, "task");
        btn.type = "button";
        btn.dataset.key = key;
        btn.setAttribute("aria-pressed", String(activeKey === key));
        const top = el("div", undefined, "task-top");
        const pills = el("div", undefined, "task-pills");
        const [stText, stCls] = statusMeta(t.status);
        pills.append(el("span", stText, "pill " + stCls));
        if (isUnreadReport(t)) pills.append(el("span", "待查看", "pill st-run"));
        top.append(pills, el("span", NAMES[t.assignee] || t.assignee || "", "muted"));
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
      const emptyMsg = filterMode === "attention" ? "当前没有需要处理的旧通道任务。" : "旧通道暂无任务。";
      listEl.replaceChildren(...(items.length ? items : [el("p", emptyMsg, "muted")]));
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
    if (v1ActiveView === "settings") {
      void loadDeepSeekSettings();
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
      const ex = await api("/api/hub/session/exchange", { method: "POST", body: { code }, suppressLockOn401: true });
      showReady(ex);
      await refresh();
      return;
    }
    const info = await api("/api/hub/session", { suppressLockOn401: true });
    if (!info || info.authenticated === false) {
      showLocked(UNLOCK_MODES.no_session.fallback, "no_session");
      return;
    }
    showReady(info);
    await refresh();
  } catch (err) {
    if (err.status === 401) {
      const mode = err.code === "BOOTSTRAP_EXPIRED_OR_USED"
        ? "expired"
        : err.code === "SESSION_EXPIRED"
          ? "session_expired"
          : "no_session";
      showLocked(err.message || UNLOCK_MODES[mode].fallback, mode);
    } else {
      showLocked(`无法建立工作台会话（${err.message}）。请确认本机服务正在运行并从当前实例打开引导链接。`, "no_session");
    }
  }
}

byId("model-select")?.addEventListener("change", e => {
  const isManual = MANUAL_MODELS.has(e.target.value);
  if (byId("manual-wrap")) byId("manual-wrap").hidden = !isManual;
  if (!isManual && byId("quick-form")?.elements.explicitManual) byId("quick-form").elements.explicitManual.checked = false;
});

byId("quick-objective")?.addEventListener("keydown", e => {
  if ((e.ctrlKey || e.metaKey) && e.key === "Enter") {
    e.preventDefault();
    byId("quick-form")?.requestSubmit();
  }
});

byId("quick-form")?.addEventListener("submit", async e => {
  e.preventDefault();
  const form = e.currentTarget;
  const fields = form.elements;
  const payload = buildDispatchPayload(fields);
  if (!payload.objective) return;

  const confirmed = await requestActionConfirm({
    title: "确认向历史双桥发送任务",
    badge: "旧通道派单",
    okLabel: "确认发送到旧通道",
    rows: [
      ["目标成员", payload.model || "自动选择"],
      ["任务说明", payload.objective],
      ["验收标准", (payload.acceptance_criteria || []).join("；") || "默认验收标准"],
    ],
    warning: "此操作将向历史双桥队列写入真实任务，请确认目标与内容无误。",
  });
  if (!confirmed) return;

  const sig = JSON.stringify(payload);
  if (draftIdem.key && draftIdem.sig !== sig) { notice("上一张任务提交结果待确认，请先核对任务列表。"); return; }
  if (!draftIdem.key) {
    draftIdem = { sig, key: newUuid() };
    try { sessionStorage.setItem(draftStoreKey, JSON.stringify(draftIdem)); } catch {
      draftIdem = { sig: "", key: "" };
      throw new Error("无法安全保存提交凭据，请恢复浏览器会话后重试。");
    }
  }

  const btn = byId("quick-submit");
  btn.disabled = true;
  notice("正在提交到后端队列…");
  try {
    const res = await api("/api/hub/dispatch", {
      method: "POST",
      body: payload,
      headers: { "Idempotency-Key": draftIdem.key },
    });
    const t = res.task || res;
    form.reset();
    if (byId("manual-wrap")) byId("manual-wrap").hidden = true;
    draftIdem = { sig: "", key: "" };
    try { sessionStorage.removeItem(draftStoreKey); } catch {}
    if (t.bridge && t.task_id) {
      activeBridge = t.bridge;
      activeId = t.task_id;
      activeKey = taskKey(t);
      lastDetailSig = "";
    }
    const shortId = (t.task_id || "").slice(0, 8);
    notice(`已提交（${shortId}）：当前状态「${statusMeta(t.status)[0]}」。`);
    await refresh();
  } catch (err) {
    notice(err.uncertain ? `提交结果未明（${err.message}），请刷新核对。` : `提交未成功（${err.message}）`, err.uncertain ? "warn" : "err");
  } finally {
    btn.disabled = false;
  }
});

function setFilter(mode) {
  filterMode = mode;
  byId("tab-all")?.setAttribute("aria-selected", String(mode === "all"));
  byId("tab-attention")?.setAttribute("aria-selected", String(mode === "attention"));
  lastListSig = "";
  refresh();
}

byId("tab-all")?.addEventListener("click", () => setFilter("all"));
byId("tab-attention")?.addEventListener("click", () => setFilter("attention"));
byId("retry-auth")?.addEventListener("click", boot);
byId("password-login-form")?.addEventListener("submit", async (e) => {
  e.preventDefault();
  const inp = byId("workbench-password");
  const errEl = byId("password-login-error");
  const pw = inp ? inp.value : "";
  if (!pw || pw.length < 6) {
    if (errEl) { errEl.textContent = "密码至少需要 6 位字符"; errEl.hidden = false; }
    return;
  }
  if (errEl) errEl.hidden = true;
  const endpoint = passwordConfigured ? "/api/hub/session/password-login" : "/api/hub/session/password-setup";
  try {
    const res = await fetch(endpoint, {
      method: "POST",
      credentials: "same-origin",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ password: pw }),
    });
    const data = await res.json().catch(() => ({}));
    if (!res.ok) {
      if (errEl) { errEl.textContent = data.detail || `登录失败 (HTTP ${res.status})`; errEl.hidden = false; }
      return;
    }
    if (inp) inp.value = "";
    await boot();
  } catch (err) {
    if (errEl) { errEl.textContent = "无法连接本地 8770 服务"; errEl.hidden = false; }
  }
});
byId("refresh")?.addEventListener("click", refresh);
setInterval(() => {
  if (authed && !document.hidden && v1ActiveView === "quota") void loadQuotaCenter();
}, 60000);
byId("quota-refresh")?.addEventListener("click", loadQuotaCenter);
boot();
setInterval(() => { if (authed) refresh(); }, 4000);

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
    deepseek: "需手动唤醒",
    claude: "本周暂停",
    codex: "暂未开放",
  };
  note.textContent = available ? `已同步旧通道数据（${new Date().toLocaleTimeString()}）。` : "旧通道数据尚未完整读取。";
  const sig = JSON.stringify([available, Array.from(counts.entries()).sort()]);
  if (list.dataset.summary === sig) return;
  list.dataset.summary = sig;
  list.replaceChildren(...Object.entries(modes).map(([id, mode]) => {
    const x = counts.get(id) || { queued: 0, running: 0, attention: 0 };
    const stats = available ? ` · 排队 ${x.queued} · 执行 ${x.running} · 待处理 ${x.attention}` : "";
    const item = el("li");
    item.append(el("span", NAMES[id], "member-name"), el("span", mode + stats, "member-role"));
    return item;
  }));
}

// ==========================================================================
// S1-04 Studio: High-Craft Human-Friendly & Fully Customizable V1 Workbench
// ==========================================================================
const PREF_KEY = "meowai.studio.prefs.v2";

const THEME_LABELS = {
  porcelain: "瓷白",
  obsidian: "暗夜",
};
const THEME_CYCLE = ["porcelain", "obsidian"];

const DEFAULT_PREFS = {
  brandName: "MeowAI DevTeam",
  greeting: "团队运营总览",
  theme: "porcelain",
  accent: "violet",
  layout: "balanced",
  density: "comfortable",
  font: "normal",
  showTech: false,
  showKpi: true,
  showTemplates: true,
  showLeft: true,
  showRight: true,
  showOps: true,
  activeProjectId: "meowlauncher",
  projects: [
    {
      id: "meowlauncher",
      name: "MeowLauncher",
      repo_ref: "meowlauncher",
      base_sha: "",
      verify_cmd_id: "test_resource_filters",
    },
    {
      id: "meowai-platform",
      name: "MeowAI DevTeam",
      repo_ref: "meowai-devteam",
      base_sha: "",
      verify_cmd_id: "platform_unit_tests",
    },
  ],
  templates: [
    { id: "tpl-test", label: "补离线回归测试", text: "给资源筛选功能增加 2 条纯离线边界回归测试，并确保全部测试通过" },
    { id: "tpl-bug", label: "排查并修复 Bug", text: "定位并修复当前模块的异常行为，补充复现用例并验证通过" },
    { id: "tpl-review", label: "安全与边界审查", text: "检查核心权限校验、并发竞态与错误兜底逻辑，输出可验证清单" },
  ],
};

function loadPrefs() {
  try {
    const raw = JSON.parse(localStorage.getItem(PREF_KEY) || "null");
    if (!raw || typeof raw !== "object") return structuredClone(DEFAULT_PREFS);
    const merged = {
      ...structuredClone(DEFAULT_PREFS),
      ...raw,
      projects: Array.isArray(raw.projects) && raw.projects.length ? raw.projects : structuredClone(DEFAULT_PREFS.projects),
      templates: Array.isArray(raw.templates) ? raw.templates : structuredClone(DEFAULT_PREFS.templates),
    };
    if (!THEME_LABELS[merged.theme]) merged.theme = "porcelain";
    return merged;
  } catch {
    return structuredClone(DEFAULT_PREFS);
  }
}

let prefs = loadPrefs();
let v1SelectedTaskId = null;
let v1CachedTasks = [];
let v1CachedPools = [];
let v1ActiveView = "overview";
let v1StatusFilter = "ALL";
let v1SearchQuery = "";

function savePrefs() {
  try { localStorage.setItem(PREF_KEY, JSON.stringify(prefs)); } catch {}
}

const HUMAN_TASK_STATUS = {
  OPEN: ["待开始", "st-warn", "dot-warn"],
  VERIFIED: ["已通过自动测试", "st-ok", "dot-ok"],
  MERGED: ["已完成合并", "st-ok", "dot-ok"],
  CLOSED: ["已关闭", "", "dot-idle"],
};

const HUMAN_POOL_NAMES = {
  gemini: "Gemini 订阅",
  work_codex: "Codex",
  deepseek: "DeepSeek 按量钱包",
  claude: "Claude 订阅池",
};

const HUMAN_POOL_STATUS = {
  AVAILABLE: ["额度充足", "st-ok"],
  LOW: ["额度偏低", "st-warn"],
  COOLDOWN: ["限流冷却中", "st-bad"],
  EXHAUSTED: ["额度已用完", "st-bad"],
  STALE: ["已过期", "st-warn"],
  UNKNOWN: ["未同步额度", "st-warn"],
};

const HUMAN_EVENT_LABELS = {
  "task.verified": "验证通过",
  "task.created": "发布了新任务",
  "task.merged": "负责人批准并完成合并",
  "task.closed": "负责人关闭了任务",
  "task.unfrozen": "负责人解冻了历史任务",
  "task.reopened": "负责人重开任务等待新测试",
  "attempt.dispatched": "已派发给 AI 助手",
  "attempt.reconciling": "任务超时，已转入核对状态",
  "attempt.cancel_requested": "已请求停止任务，等待确认",
  "gate.override_granted": "负责人批准了临时放行一次",
  "audit.rejected": "安全门禁拦截了一次操作",
  "verification.passed": "自动测试全部通过",
  "verification.failed": "自动测试未通过",
  "client.submitted": "AI 助手提交了代码结果",
  "client.progress": "AI 助手汇报了最新进度",
  "pool.state_updated": "更新了资源池额度状态",
};

function barWidthClass(pct) {
  if (pct <= 0) return "bar-w-0";
  if (pct <= 35) return "bar-w-25";
  if (pct <= 60) return "bar-w-50";
  if (pct <= 85) return "bar-w-75";
  return "bar-w-100";
}

function applyPrefs() {
  const html = document.documentElement;
  html.setAttribute("data-theme", prefs.theme);
  html.setAttribute("data-accent", prefs.accent);
  html.setAttribute("data-layout", prefs.layout);
  html.setAttribute("data-density", prefs.density);
  html.setAttribute("data-font", prefs.font);
  html.setAttribute("data-tech", prefs.showTech ? "on" : "off");

  const brand = prefs.brandName?.trim() || DEFAULT_PREFS.brandName;
  const greeting = prefs.greeting?.trim() || DEFAULT_PREFS.greeting;
  document.title = brand;
  if (byId("brand-name-display")) byId("brand-name-display").textContent = brand;
  if (byId("workspace-greeting")) byId("workspace-greeting").textContent = greeting;
  if (byId("cust-brand-input") && document.activeElement !== byId("cust-brand-input")) byId("cust-brand-input").value = brand;
  if (byId("cust-greeting-input") && document.activeElement !== byId("cust-greeting-input")) byId("cust-greeting-input").value = greeting;

  if (byId("theme-quick-label")) byId("theme-quick-label").textContent = THEME_LABELS[prefs.theme] || "瓷白";

  if (byId("v1-kpi-wrap")) byId("v1-kpi-wrap").hidden = !prefs.showKpi;
  if (byId("v1-template-row")) byId("v1-template-row").hidden = !prefs.showTemplates;
  if (byId("right-rail")) byId("right-rail").hidden = !prefs.showRight;


  document.querySelectorAll("[data-set-theme]").forEach(b => b.setAttribute("aria-pressed", String(b.dataset.setTheme === prefs.theme)));
  document.querySelectorAll("[data-set-accent]").forEach(b => b.setAttribute("aria-pressed", String(b.dataset.setAccent === prefs.accent)));
  document.querySelectorAll("[data-set-layout]").forEach(b => b.setAttribute("aria-pressed", String(b.dataset.setLayout === prefs.layout)));
  document.querySelectorAll("[data-set-density]").forEach(b => b.setAttribute("aria-pressed", String(b.dataset.setDensity === prefs.density)));
  document.querySelectorAll("[data-set-font]").forEach(b => b.setAttribute("aria-pressed", String(b.dataset.setFont === prefs.font)));

  const setChk = (id, v) => { const n = byId(id); if (n) n.checked = Boolean(v); };
  setChk("opt-show-tech", prefs.showTech);
  setChk("opt-show-kpi", prefs.showKpi);
  setChk("opt-show-templates", prefs.showTemplates);
  setChk("opt-show-left", prefs.showLeft);
  setChk("opt-show-right", prefs.showRight);
  setChk("opt-show-ops", prefs.showOps);

  renderProjectsUI();
  renderTemplatesUI();
}

function getActiveProject() {
  return prefs.projects.find(p => p.id === prefs.activeProjectId) || prefs.projects[0];
}

function syncProjectToComposer(proj) {
  if (!proj) return;
  if (byId("v1-repo-ref")) byId("v1-repo-ref").value = proj.repo_ref || "";
  if (byId("v1-base-sha")) byId("v1-base-sha").value = proj.base_sha || "";
  if (byId("v1-verify-cmd")) byId("v1-verify-cmd").value = proj.verify_cmd_id || "";
}

function renderProjectsUI() {
  const picker = byId("v1-project-picker");
  const active = getActiveProject();
  if (picker) {
    picker.replaceChildren(...prefs.projects.map(p => {
      const opt = el("option", p.name);
      opt.value = p.id;
      if (active && p.id === active.id) opt.selected = true;
      return opt;
    }));
  }
  syncProjectToComposer(active);

  const summary = byId("active-project-summary");
  if (summary && active) {
    const meta = el("div", "", "project-pill-meta");
    meta.append(el("span", active.verify_cmd_id ? "已绑定自动测试" : "未绑定测试"));
    if (prefs.showTech && active.base_sha) {
      meta.append(el("span", "·"), el("code", active.base_sha.slice(0, 8)));
    }
    summary.replaceChildren(el("div", active.name, "project-pill-title"), meta);
  }

  const list = byId("cust-project-list");
  if (list) {
    list.replaceChildren(...prefs.projects.map(p => {
      const item = el("div", "", "preset-item");
      const info = el("div");
      info.append(el("strong", p.name), el("div", `${p.repo_ref || "-"} · ${p.verify_cmd_id || "无测试命令"}`, "muted"));
      const del = el("button", "删除", "btn-danger-ghost");
      del.type = "button";
      del.disabled = prefs.projects.length <= 1;
      del.addEventListener("click", () => {
        prefs.projects = prefs.projects.filter(x => x.id !== p.id);
        if (prefs.activeProjectId === p.id) prefs.activeProjectId = prefs.projects[0]?.id || "";
        savePrefs();
        applyPrefs();
      });
      item.append(info, del);
      return item;
    }));
  }
}

function renderTemplatesUI() {
  const bar = byId("v1-template-chips");
  if (bar) {
    bar.replaceChildren(...prefs.templates.map(tpl => {
      const btn = el("button", `✦ ${tpl.label}`, "chip-btn");
      btn.type = "button";
      btn.addEventListener("click", () => {
        const input = byId("v1-objective");
        if (input) {
          input.value = tpl.text;
          input.focus();
        }
      });
      return btn;
    }));
  }

  const list = byId("cust-template-list");
  if (list) {
    if (!prefs.templates.length) {
      list.replaceChildren(el("p", "暂无快捷模板，可在下方添加。", "muted"));
      return;
    }
    list.replaceChildren(...prefs.templates.map(tpl => {
      const item = el("div", "", "preset-item");
      const info = el("div");
      info.append(el("strong", tpl.label), el("div", tpl.text, "muted"));
      const del = el("button", "删除", "btn-danger-ghost");
      del.type = "button";
      del.addEventListener("click", () => {
        prefs.templates = prefs.templates.filter(x => x.id !== tpl.id);
        savePrefs();
        renderTemplatesUI();
      });
      item.append(info, del);
      return item;
    }));
  }
}

// Drawer & Command Palette Controls
let dialogTrigger = null;
function setDialogFocus(open, target) {
  const shell = byId("workbench");
  if (open) {
    dialogTrigger = document.activeElement;
    shell.inert = true;
    byId(target)?.focus();
  } else if (!document.querySelector('[aria-modal="true"]:not([hidden])')) {
    shell.inert = false;
    dialogTrigger?.focus({ preventScroll: true });
    dialogTrigger = null;
  }
}

function toggleDrawer(open) {
  if (byId("customize-drawer")) byId("customize-drawer").hidden = !open;
  if (byId("customizer-backdrop")) byId("customizer-backdrop").hidden = !open;
  setDialogFocus(open, "close-customizer-btn");
}

function toggleCmdPalette(open) {
  const dlg = byId("cmd-dialog");
  const bg = byId("cmd-backdrop");
  if (!dlg || !bg) return;
  dlg.hidden = !open;
  bg.hidden = !open;
  setDialogFocus(open, "cmd-input");
  if (open) {
    const inp = byId("cmd-input");
    if (inp) { inp.value = ""; inp.focus(); }
    renderCmdResults("");
  }
}

function buildCmdItems() {
  const items = [
    { cat: "主题", label: "切换主题：瓷白浅色", run: () => { prefs.theme = "porcelain"; savePrefs(); applyPrefs(); } },
    { cat: "主题", label: "切换主题：暗夜深色", run: () => { prefs.theme = "obsidian"; savePrefs(); applyPrefs(); } },
    { cat: "导航", label: "01 工作台 · 团队运营总览", run: () => switchWorkspaceView("overview") },
    { cat: "导航", label: "02 项目中心", run: () => switchWorkspaceView("projects") },
    { cat: "导航", label: "03 任务中心", run: () => switchWorkspaceView("v1") },
    { cat: "导航", label: "04 团队成员", run: () => switchWorkspaceView("team") },
    { cat: "导航", label: "05 额度中心", run: () => switchWorkspaceView("quota") },
    { cat: "导航", label: "06 审批中心", run: () => switchWorkspaceView("approvals") },
    { cat: "导航", label: "07 运行与审计（含会话舱与历史双桥）", run: () => switchWorkspaceView("ops") },
    { cat: "导航", label: "08 设置", run: () => switchWorkspaceView("settings") },
    { cat: "工具", label: "打开 MCP / 插件接入配置向导", run: () => openMcpModal("chatgpt") },
  ];
  for (const p of prefs.projects) {
    items.push({ cat: "项目", label: `切换项目：${p.name}`, run: () => { prefs.activeProjectId = p.id; savePrefs(); applyPrefs(); } });
  }
  for (const tpl of prefs.templates) {
    items.push({
      cat: "模板",
      label: `套用模板：${tpl.label}`,
      run: () => {
        switchWorkspaceView("v1");
        const input = byId("v1-objective");
        if (input) { input.value = tpl.text; input.focus(); }
      },
    });
  }
  return items;
}

function renderCmdResults(query) {
  const box = byId("cmd-results");
  if (!box) return;
  const q = query.trim().toLowerCase();
  const matched = buildCmdItems().filter(it => !q || it.label.toLowerCase().includes(q) || it.cat.toLowerCase().includes(q));
  if (!matched.length) {
    box.replaceChildren(el("p", "没有找到匹配的快捷指令。", "muted empty-state"));
    return;
  }
  box.replaceChildren(...matched.slice(0, 12).map(it => {
    const btn = el("button", undefined, "cmd-item");
    btn.type = "button";
    btn.append(el("span", it.label), el("span", it.cat, "cmd-item-cat"));
    btn.addEventListener("click", () => {
      toggleCmdPalette(false);
      it.run();
    });
    return btn;
  }));
}

byId("open-cmd-btn")?.addEventListener("click", () => toggleCmdPalette(true));
byId("cmd-backdrop")?.addEventListener("click", () => toggleCmdPalette(false));
byId("cmd-input")?.addEventListener("input", e => renderCmdResults(e.target.value));

document.addEventListener("keydown", e => {
  if (!authed) return;
  const modal = document.querySelector('[aria-modal="true"]:not([hidden])');
  const drawer = byId("left-rail").classList.contains("drawer-open");
  const layer = modal || (drawer && byId("left-rail"));
  if (e.key === "Tab" && layer) {
    const nodes = [...layer.querySelectorAll("button, input, select, textarea, a[href], summary")]
      .filter(n => !n.disabled && n.tabIndex >= 0 && n.getClientRects().length);
    const first = nodes[0], last = nodes.at(-1);
    if (first && (e.shiftKey ? document.activeElement === first : document.activeElement === last)) {
      e.preventDefault();
      (e.shiftKey ? last : first).focus();
    }
  } else if ((e.ctrlKey || e.metaKey) && e.key.toLowerCase() === "k") {
    e.preventDefault();
    if (!layer || layer.id === "cmd-dialog") toggleCmdPalette(!modal);
  } else if (e.key === "Escape") {
    if (modal?.id === "cmd-dialog") toggleCmdPalette(false);
    else if (modal?.id === "customize-drawer") toggleDrawer(false);
    else if (modal?.id === "mcp-modal") toggleMcpModal(false);
    else if (drawer) toggleMobileSidebar(false);
  } else if (modal?.id === "cmd-dialog" && !e.isComposing) {
    const results = [...byId("cmd-results").querySelectorAll("button")];
    const i = results.indexOf(document.activeElement);
    if (e.key === "Enter" && e.target === byId("cmd-input")) results[0]?.click();
    if (e.key === "ArrowDown" || e.key === "ArrowUp") {
      e.preventDefault();
      const next = e.key === "ArrowDown" ? i + 1 : i < 0 ? results.length - 1 : i - 1;
      (results[next] || byId("cmd-input")).focus();
    }
  }
});

byId("open-customizer-btn")?.addEventListener("click", () => toggleDrawer(true));
byId("sidebar-customize-btn")?.addEventListener("click", () => toggleDrawer(true));
byId("sidebar-manage-projects")?.addEventListener("click", () => toggleDrawer(true));
byId("quick-add-tpl-btn")?.addEventListener("click", () => {
  toggleDrawer(true);
  setTimeout(() => byId("new-tpl-label")?.focus(), 80);
});
byId("close-customizer-btn")?.addEventListener("click", () => toggleDrawer(false));
byId("customizer-backdrop")?.addEventListener("click", () => toggleDrawer(false));

byId("theme-quick-btn")?.addEventListener("click", () => {
  const idx = THEME_CYCLE.indexOf(prefs.theme);
  prefs.theme = THEME_CYCLE[(idx + 1) % THEME_CYCLE.length];
  savePrefs();
  applyPrefs();
});

byId("cust-brand-input")?.addEventListener("input", e => {
  prefs.brandName = e.target.value;
  savePrefs();
  applyPrefs();
});
byId("cust-greeting-input")?.addEventListener("input", e => {
  prefs.greeting = e.target.value;
  savePrefs();
  applyPrefs();
});

document.querySelectorAll("[data-set-theme]").forEach(btn => {
  btn.addEventListener("click", () => { prefs.theme = btn.dataset.setTheme; savePrefs(); applyPrefs(); });
});
document.querySelectorAll("[data-set-accent]").forEach(btn => {
  btn.addEventListener("click", () => { prefs.accent = btn.dataset.setAccent; savePrefs(); applyPrefs(); });
});
document.querySelectorAll("[data-set-layout]").forEach(btn => {
  btn.addEventListener("click", () => { prefs.layout = btn.dataset.setLayout; savePrefs(); applyPrefs(); });
});
document.querySelectorAll("[data-set-density]").forEach(btn => {
  btn.addEventListener("click", () => { prefs.density = btn.dataset.setDensity; savePrefs(); applyPrefs(); });
});
document.querySelectorAll("[data-set-font]").forEach(btn => {
  btn.addEventListener("click", () => { prefs.font = btn.dataset.setFont; savePrefs(); applyPrefs(); });
});

[
  ["opt-show-tech", "showTech"],
  ["opt-show-kpi", "showKpi"],
  ["opt-show-templates", "showTemplates"],
  ["opt-show-left", "showLeft"],
  ["opt-show-right", "showRight"],
  ["opt-show-ops", "showOps"],
].forEach(([id, key]) => {
  byId(id)?.addEventListener("change", e => {
    prefs[key] = Boolean(e.target.checked);
    savePrefs();
    applyPrefs();
    renderV1Tasks(v1CachedTasks);
    if (v1SelectedTaskId) {
      const found = v1CachedTasks.find(t => t.task_id === v1SelectedTaskId);
      if (found) renderV1Selected(found);
    }
  });
});

byId("v1-project-picker")?.addEventListener("change", e => {
  prefs.activeProjectId = e.target.value;
  savePrefs();
  applyPrefs();
});

byId("cust-add-project-form")?.addEventListener("submit", e => {
  e.preventDefault();
  const name = byId("new-proj-name").value.trim();
  const repo = byId("new-proj-repo").value.trim();
  if (!name || !repo) return;
  const id = `proj-${Date.now().toString(36)}`;
  prefs.projects.push({
    id,
    name,
    repo_ref: repo,
    base_sha: byId("new-proj-sha").value.trim(),
    verify_cmd_id: byId("new-proj-cmd").value.trim(),
  });
  prefs.activeProjectId = id;
  byId("cust-add-project-form").reset();
  savePrefs();
  applyPrefs();
});

byId("cust-add-template-form")?.addEventListener("submit", e => {
  e.preventDefault();
  const label = byId("new-tpl-label").value.trim();
  const textVal = byId("new-tpl-text").value.trim();
  if (!label || !textVal) return;
  prefs.templates.push({ id: `tpl-${Date.now().toString(36)}`, label, text: textVal });
  byId("cust-add-template-form").reset();
  savePrefs();
  renderTemplatesUI();
});

byId("cust-reset-btn")?.addEventListener("click", () => {
  prefs = structuredClone(DEFAULT_PREFS);
  savePrefs();
  applyPrefs();
  v1Notice("已恢复默认界面与自定义预设。");
});

// Status Filter & Search on V1 Tasks
document.querySelectorAll("[data-v1-filter]").forEach(btn => {
  btn.addEventListener("click", () => {
    v1StatusFilter = btn.dataset.v1Filter;
    document.querySelectorAll("[data-v1-filter]").forEach(b => b.setAttribute("aria-pressed", String(b === btn)));
    renderV1Tasks(v1CachedTasks);
  });
});
byId("v1-task-search")?.addEventListener("input", e => {
  v1SearchQuery = e.target.value.trim().toLowerCase();
  renderV1Tasks(v1CachedTasks);
});

const V2_PAGE_TITLES = {
  overview: "工作台",
  projects: "项目中心",
  v1: "任务中心",
  team: "团队成员",
  quota: "额度中心",
  approvals: "审批中心",
  ops: "运行与审计",
  settings: "设置",
};

function toggleMobileSidebar(open) {
  const rail = byId("left-rail");
  const bg = byId("sidebar-backdrop");
  if (!rail || !bg) return;
  const wasOpen = rail.classList.contains("drawer-open");
  rail.classList.toggle("drawer-open", Boolean(open));
  bg.hidden = !open;
  const toggle = byId("sidebar-mobile-toggle");
  toggle.setAttribute("aria-expanded", String(open));
  document.querySelector(".v2-content-col").inert = open;
  if (open) rail.querySelector('[aria-selected="true"]')?.focus();
  else if (wasOpen) toggle.focus({ preventScroll: true });
}

const compactNav = matchMedia("(max-width: 900px)");
compactNav.addEventListener("change", () => toggleMobileSidebar(false));
byId("sidebar-close").addEventListener("click", () => toggleMobileSidebar(false));
byId("left-rail").addEventListener("keydown", e => {
  if (!e.target.matches("[data-view]")) return;
  const tabs = [...document.querySelectorAll("[data-view]")];
  const i = tabs.indexOf(e.target);
  const next = { ArrowDown: i + 1, ArrowUp: i - 1, Home: 0, End: tabs.length - 1 }[e.key];
  if (next === undefined) return;
  e.preventDefault();
  tabs[(next + tabs.length) % tabs.length].focus();
});

function switchOpsSubTab(tab) {
  opsActiveTab = tab || "events";
  const panels = {
    events: byId("v1-ops-panel"),
    cockpit: byId("view-cockpit"),
    bridge: byId("view-bridge"),
  };
  Object.entries(panels).forEach(([k, node]) => {
    if (node) node.hidden = k !== opsActiveTab;
  });
  document.querySelectorAll("[data-ops-tab]").forEach(btn => {
    btn.setAttribute("aria-pressed", String(btn.dataset.opsTab === opsActiveTab));
  });
  if (opsActiveTab === "cockpit") {
    void loadCockpitOverview();
    void loadCockpitMessages();
  }
  if (opsActiveTab === "bridge") refresh();
}

function switchWorkspaceView(view) {
  let target = view || "overview";
  if (target === "cockpit") {
    target = "ops";
    opsActiveTab = "cockpit";
  } else if (target === "bridge") {
    target = "ops";
    opsActiveTab = "bridge";
  }
  if (v1ActiveView !== target) byId("result-notice").textContent = "";
  v1ActiveView = target;
  const views = {
    overview: byId("view-overview"),
    projects: byId("view-projects"),
    v1: byId("v1-tasks-panel"),
    team: byId("view-team"),
    quota: byId("view-quota"),
    approvals: byId("view-approvals"),
    ops: byId("view-ops"),
    settings: byId("view-settings"),
  };
  Object.entries(views).forEach(([k, node]) => {
    if (node) node.hidden = k !== target;
  });
  document.querySelectorAll("[data-view]").forEach(btn => {
    const selected = btn.dataset.view === target;
    btn.setAttribute("aria-selected", String(selected));
    btn.tabIndex = selected ? 0 : -1;
    const panel = views[btn.dataset.view];
    btn.setAttribute("aria-controls", panel.id);
    panel.setAttribute("role", "tabpanel");
    panel.setAttribute("aria-labelledby", btn.id);
  });
  const crumb = byId("topbar-page-title");
  if (crumb) crumb.textContent = V2_PAGE_TITLES[target] || target;
  const fromSidebar = byId("left-rail").contains(document.activeElement);
  toggleMobileSidebar(false);
  if (authed && (!fromSidebar || compactNav.matches)) byId("main-content").focus({ preventScroll: true });
  window.scrollTo({ top: 0, behavior: "instant" });

  if (target === "ops") switchOpsSubTab(opsActiveTab);
  if (target === "quota") void loadQuotaCenter();
  if (target === "settings") void loadDeepSeekSettings();
  if (target === "overview" || target === "projects" || target === "v1" || target === "team" || target === "approvals" || target === "settings") {
    void loadV1Overview();
  }
  if (target === "approvals") void loadBridgeSummaryForOverview();
  if (target === "overview" || target === "team") {
    void loadCockpitOverview();
  }
  renderV2Pages();
}

document.querySelectorAll("[data-view]").forEach(btn => {
  btn.addEventListener("click", () => switchWorkspaceView(btn.dataset.view));
});
document.querySelectorAll("[data-ops-tab]").forEach(btn => {
  btn.addEventListener("click", () => switchOpsSubTab(btn.dataset.opsTab));
});
document.querySelectorAll("[data-goto-view]").forEach(node => {
  node.addEventListener("click", () => switchWorkspaceView(node.dataset.gotoView));
  if (node.tagName === "BUTTON") return;
  node.addEventListener("keydown", e => {
    if (e.key === "Enter" || e.key === " ") {
      e.preventDefault();
      switchWorkspaceView(node.dataset.gotoView);
    }
  });
});
byId("sidebar-mobile-toggle")?.addEventListener("click", () => {
  const rail = byId("left-rail");
  toggleMobileSidebar(!rail?.classList.contains("drawer-open"));
});
byId("sidebar-backdrop")?.addEventListener("click", () => toggleMobileSidebar(false));
byId("team-open-mcp-btn")?.addEventListener("click", () => void openMcpModal());
byId("ops-open-mcp-btn")?.addEventListener("click", () => void openMcpModal());
byId("settings-mcp-btn")?.addEventListener("click", () => void openMcpModal());

function v1Notice(msg, tone = "") {
  const node = byId(v1ActiveView === "v1" ? "v1-notice" : "result-notice");
  if (!node) return;
  node.textContent = msg || "";
  node.className = "live-notice" + (tone ? ` notice-${tone}` : "");
}

let teamTarget = "", teamEpoch = 0, teamTask = "", teamSubmitting = false;
let teamPreview = null, teamContext = "", restoreTeam = false;

function populateDispatchModelPicker(profiles) {
  // Never fall back to the full catalog when an active route is missing.
  for (const [id, ids] of [["v1-dispatch-model", profiles?.active_route_models], ["team-qa", profiles?.qa_route_models]]) {
    const field = byId(id);
    const routes = Array.isArray(ids) ? ids : [];
    const old = field.value;
    const opts = routes.map(mid => new Option(NAMES[mid] || mid, mid));
    field.replaceChildren(new Option(opts.length ? "待定" : "暂无可用成员", ""), ...opts);
    field.value = routes.includes(old) ? old : "";
  }
}

let teamWeights = {};
function teamInput() {
  const mode = byId("team-mode").value;
  return { task_id: teamTask, mode, weights:structuredClone(teamWeights), kind: byId("team-kind").value,
    model: mode === "manual" ? byId("v1-dispatch-model").value : "",
    reviewer: mode === "manual" ? byId("team-qa").value : "" };
}

function applyTeamInput(saved) {
  teamWeights = saved?.weights || {};
  byId("team-weights").replaceChildren();
  byId("team-weighted").hidden = true;
  byId("team-mode").value = saved?.mode || "ability";
  byId("team-kind").value = saved?.kind || "bugfix";
  for (const [id, key] of [["v1-dispatch-model","model"],["team-qa","reviewer"]]) {
    const field = byId(id);
    field.value = saved?.[key] || "";
    field.disabled = byId("team-mode").value !== "manual";
  }
}

function showWeights(result, who) {
  byId("team-weighted").hidden = result.mode !== "weighted";
  if (result.mode !== "weighted") return;
  const roles = {leader:"值班 Leader", execute:"执行", qa:"复核"};
  const {queues} = result.roster;
  byId("team-roster").textContent = Object.entries(roles).map(([role, label]) => {
    const names = queues[role].filter(r => !r.skip.length).map(r => who(r.id));
    if (role === "execute" && result.stage === "qa") return "已执行 " + who(result.model);
    return label + " · " + (names.join(" → ") || "空缺");
  }).join("　");
  const grid = byId("team-weights");
  result.candidates.forEach((c, i) => {
    let row = grid.children[i];
    if (!row || row.dataset.mid !== c.id) {
      const prev = row;
      row = el("div", "", "weight-row");
      row.dataset.mid = c.id;
      row.append(el("strong", c.name));
      for (const [key, label] of Object.entries(roles)) {
        const cell = el("label", label);
        const field = document.createElement("input");
        Object.assign(field, {type:"number", min:"0", max:"100", step:"1", value:c.weights[key]});
        field.setAttribute("aria-label", c.name + " " + label);
        field.addEventListener("change", () => {
          const current = teamWeights[c.id] || c.weights;
          if (!field.value || !field.validity.valid) { field.value = current[key]; return; }
          teamWeights[c.id] = {...current, [key]:Number(field.value)};
          invalidateTeamPreview("权重已修改，请重新预览。");
        });
        cell.append(field, el("small", ""));
        row.append(cell);
      }
      if (prev) prev.replaceWith(row); else grid.append(row);
    }
    Object.keys(roles).forEach((key, j) => {
      const item = queues[key].find(r => r.id === c.id);
      row.children[j+1].querySelector("small").textContent = item.skip.join(" · ") || "可候选";
    });
  });
}

function showTeam(result) {
  const manual = result.mode === "manual";
  const target = [result.task_id, result.stage, result.model, result.reviewer].join("/");
  if (target !== teamTarget) byId("team-conversation").value = "";
  teamTarget = target;
  for (const [id, key] of [["v1-dispatch-model","model"], ["team-qa","reviewer"]]) {
    const field = byId(id);
    field.disabled = !manual || (key === "model" && result.stage === "qa");
    if (!result[key] && !field.querySelector('option[value=""]')) {
      field.prepend(new Option("待定", ""));
    }
    field.value = result[key];
  }
  const who = mid => NAMES[mid] || mid || "待定";
  showWeights(result, who);
  byId("team-explain").textContent = who(result.model) + " → " + who(result.reviewer) + " · " + result.reason;
  const blocks = [...result.blockers, ...result.runtime];
  byId("team-blocks").textContent = blocks.length ? "暂不可派发 · " + blocks.join("；") : "";
  const button = byId("v1-sel-dispatch-btn");
  button.textContent = result.stage === "qa" ? "预览独立复核" : "预览并派发执行";
  button.disabled = teamSubmitting || blocks.length > 0;
  const matrix = byId("team-matrix");
  matrix.replaceChildren();
  const row = (...cells) => {
    const wrap = el("div", "", "plan-row");
    wrap.append(...cells.map(c => typeof c === "string" ? el("span", c) : c));
    matrix.append(wrap);
  };
  row("成员", "基准版本 / 成绩", "本仓通过 / 总数", "执行条件");
  for (const c of result.candidates) {
    let bench = "无同版数据";
    if (c.benchmark) {
      bench = el("a", c.benchmark.version + " · " + c.benchmark.score + "%");
      bench.href = c.benchmark.url;
      bench.target = "_blank";
      bench.rel = "noopener noreferrer";
    }
    row(c.name, bench, c.samples ? c.passed + " / " + c.samples : "暂无样本",
        c.blockers.join(" · ") || (c.id === result.reviewer ? "拟独立复核" : "通过初筛"));
  }
}

// Task selection and polling are GET-only. A plan is valid only for the exact
// task revision, route lists and capacity state the user explicitly previewed.
function teamContextFor(task) {
  return JSON.stringify([
    task.task_id, task.updated_at, task.status, task.dispatch_frozen, task.active_attempt_id,
    task.verified_attempt_id, task.verified_commit_sha, task.objective, task.base_sha,
    v1CachedProfiles?.active_route_models, v1CachedProfiles?.qa_route_models,
    v1CachedPools.map(p => [p.pool_id, p.effective_availability, p.expired, p.effective_max_slots, p.in_use_slots]),
  ]);
}

function invalidateTeamPreview(message) {
  ++teamEpoch;
  teamPreview = null;
  teamTarget = "";
  restoreTeam = false;
  byId("team-conversation").value = "";
  byId("team-explain").textContent = message;
  byId("team-blocks").textContent = "";
  byId("team-matrix").replaceChildren();
  byId("team-roster").textContent = "";
  byId("team-save").disabled = true;
  byId("team-preview").disabled = teamSubmitting || !teamTask;
  byId("v1-sel-dispatch-btn").disabled = true;
  if (byId("team-mode").value !== "weighted") byId("team-weighted").hidden = true;
}

function resetTeamPlan(task = null) {
  teamTask = task?.task_id || "";
  teamContext = task ? teamContextFor(task) : "";
  applyTeamInput(null);
  invalidateTeamPreview("点击预览可读取已有编制。浏览任务不会保存或派发。");
  restoreTeam = Boolean(task);
}

async function previewTeam() {
  if (!authed || !teamTask || !v1OverviewState.loaded || teamSubmitting) return;
  const restore = restoreTeam;
  const epoch = ++teamEpoch;
  teamPreview = null;
  byId("team-preview").disabled = true;
  byId("team-save").disabled = true;
  byId("v1-sel-dispatch-btn").disabled = true;
  byId("team-explain").textContent = "正在核对候选成员与派发条件…";
  try {
    const request = () => {
      const input = teamInput();
      const task = v1CachedTasks.find(t => t.task_id === input.task_id);
      if (input.mode === "manual" && ((!task?.verified_attempt_id && !input.model) || !input.reviewer)) {
        throw new Error("手动模式请明确选择执行与复核成员，不会自动替换。");
      }
      return api("/api/v1/engine/team/preview", { method: "POST", body: input });
    };
    let result = await request();
    if (epoch !== teamEpoch || !authed) return;
    if (restore && result.saved && result.saved.task_id === teamTask) {
      applyTeamInput(result.saved);
      result = await request();
    }
    if (epoch !== teamEpoch || !authed || !v1OverviewState.loaded) return;
    const task = v1CachedTasks.find(t => t.task_id === teamTask);
    if (!task || result.task_id !== teamTask || result.revision !== task.updated_at ||
        result.mode !== byId("team-mode").value || result.kind !== byId("team-kind").value) {
      throw new Error("任务或编制已变化，请刷新后重新预览");
    }
    const requested = teamInput();
    if (requested.mode === "manual" &&
        ((result.stage !== "qa" && result.model !== requested.model) || result.reviewer !== requested.reviewer)) {
      throw new Error("候选成员与手动选择不一致，请重新核对。");
    }
    showTeam(result);
    restoreTeam = false;
    teamPreview = { result, input: teamInput(), epoch };
    byId("team-save").disabled = false;
  } catch (err) {
    if (epoch !== teamEpoch) return;
    invalidateTeamPreview("未能获取编制 · " + err.message);
    byId("team-weighted").hidden = true;
  } finally {
    if (epoch === teamEpoch) byId("team-preview").disabled = false;
  }
}

byId("team-preview").addEventListener("click", previewTeam);
for (const id of ["team-mode", "team-kind", "v1-dispatch-model", "team-qa"]) {
  byId(id).addEventListener("change", () => {
    if (id === "team-mode") {
      const manual = byId(id).value === "manual";
      for (const key of ["v1-dispatch-model", "team-qa"]) {
        byId(key).disabled = !manual;
        byId(key).value = "";
      }
    }
    invalidateTeamPreview("编制已调整，请重新预览。");
  });
}

function currentPreview(preview) {
  return Boolean(preview && preview === teamPreview && preview.epoch === teamEpoch &&
    authed && v1OverviewState.loaded && teamTask === v1SelectedTaskId &&
    JSON.stringify(preview.input) === JSON.stringify(teamInput()));
}

byId("team-save").addEventListener("click", async () => {
  const preview = teamPreview;
  if (!currentPreview(preview) || teamSubmitting) return;
  try {
    await api("/api/v1/engine/team/save", { method: "POST", body: preview.input });
    if (currentPreview(preview)) v1Notice("已保存本任务编制，未派单。");
  } catch (err) { v1Notice(err.message, "warn"); }
});

let overviewRequest = 0;
async function loadV1Overview() {
  if (!authed) return;
  const request = ++overviewRequest;
  try {
    const data = await api("/api/v1/engine/overview");
    if (!authed || request !== overviewRequest) return;
    if (![data?.tasks, data?.pools, data?.events].every(Array.isArray)) throw new Error("任务数据不完整");
    v1CachedTasks = data.tasks || [];
    v1CachedPools = data.pools || [];
    v1CachedEvents = data.events || [];
    v1CachedOverrides = data.overrides || [];
    v1CachedProfiles = data.profiles || null;
    v1CachedCapabilities = data.client_capabilities || null;
    v1OverviewState = { loaded: true, error: "", updatedAt: new Date() };
    populateDispatchModelPicker(v1CachedProfiles);
    renderV1Kpis(v1CachedTasks, v1CachedPools);
    renderV1Tasks(v1CachedTasks);
    renderV1Pools(v1CachedPools, v1CachedOverrides);
    renderV1Events(v1CachedEvents);
    if (v1SelectedTaskId) {
      const found = v1CachedTasks.find(t => t.task_id === v1SelectedTaskId);
      if (found) renderV1Selected(found);
      else {
        v1SelectedTaskId = null;
        resetTeamPlan();
        byId("v1-selected-detail").hidden = true;
      }
    } else if (v1CachedTasks.length) {
      selectV1Task(v1CachedTasks[0]);
    }
    renderV2Pages();
  } catch (err) {
    if (!authed || request !== overviewRequest) return;
    resetTeamPlan();
    v1CachedOverrides = [];
    v1OverviewState = { loaded: false, error: err?.message || "读取失败", updatedAt: null };
    v1CachedTasks = [];
    v1CachedPools = [];
    v1CachedEvents = [];
    v1CachedProfiles = v1CachedCapabilities = null;
    populateDispatchModelPicker(null);
    renderV1Kpis([], []);
    byId("v1-selected-detail").hidden = true;
    byId("proj-detail-panel").hidden = true;
    updateList(byId("v1-task-list"), [el("p", "无法读取任务列表。", "empty-state")]);
    for (const id of ["v1-pool-list", "v1-event-list"]) {
      byId(id).replaceChildren(el("li", "当前状态未知。", "muted"));
    }
    renderV2Pages();
  }
}

function renderV1Kpis(tasks, pools) {
  const setTxt = (id, v) => { const n = byId(id); if (n) n.textContent = String(v); };
  if (!v1OverviewState.loaded) {
    setTxt("kpi-total", "未知");
    setTxt("nav-v1-count", "?");
    setTxt("kpi-open", "未知");
    setTxt("kpi-verified", "未知");
    setTxt("kpi-slot", "未知");
    return;
  }
  setTxt("kpi-total", tasks.length);
  setTxt("nav-v1-count", tasks.length);
  setTxt("kpi-open", tasks.filter(t => t.status === "OPEN").length);
  setTxt("kpi-verified", tasks.filter(t => t.status === "VERIFIED" || t.status === "MERGED").length);
  const gem = pools.find(p => p.pool_id === "gemini" && Number.isFinite(p.max_slots) && Number.isFinite(p.in_use_slots));
  setTxt("kpi-slot", gem ? `${Math.max(0, gem.max_slots - gem.in_use_slots)}/${gem.max_slots}` : "未知");
}

function selectV1Task(task) {
  v1SelectedTaskId = task.task_id;
  if (byId("v1-ov-task-id")) byId("v1-ov-task-id").value = task.task_id;
  const verified = task.status === "VERIFIED";
  if (byId("v1-merge-task-id").value !== task.task_id) {
    byId("v1-merge-sha").value = "";
    byId("v1-owner-token").value = "";
  }
  byId("v1-merge-task-id").value = verified ? task.task_id : "";
  if (byId("v1-merge-attempt-id")) byId("v1-merge-attempt-id").value = verified ? task.verified_attempt_id || "" : "";
  if (byId("v1-merge-commit-sha")) byId("v1-merge-commit-sha").value = verified ? task.verified_commit_sha || "" : "";
  if (byId("v1-merge-evidence-ref")) byId("v1-merge-evidence-ref").value = verified ? task.verified_evidence_ref || "" : "";
  renderV1Tasks(v1CachedTasks);
  renderV1Selected(task);
}

function renderV1Selected(task) {
  const box = byId("v1-selected-detail");
  if (!box) return;
  box.hidden = false;
  if (byId("v1-sel-title")) byId("v1-sel-title").textContent = task.objective;
  const [stLabel, stCls] = task.status === "OPEN" && task.active_attempt_id
    ? ["已有执行记录", "st-rev"]
    : HUMAN_TASK_STATUS[task.status] || [task.status, "", "dot-idle"];
  const pill = byId("v1-sel-status");
  if (pill) {
    pill.textContent = task.dispatch_frozen ? `${stLabel} · 已冻结` : stLabel;
    pill.className = `pill ${stCls}`;
  }

  const order = ["OPEN", "SUBMITTED", "VERIFIED", "MERGED"];
  const currentIdx = task.status === "MERGED" ? 3 : task.status === "VERIFIED" ? 2 : task.status === "SUBMITTED" ? 1 : 0;
  document.querySelectorAll("#v1-sel-stepper .step-node").forEach(node => {
    const idx = order.indexOf(node.dataset.step);
    node.className = "step-node" + (idx < currentIdx ? " done" : idx === currentIdx ? " active" : "");
  });

  const hint = byId("v1-next-step-hint");
  const gem = v1CachedPools.find(p => p.pool_id === "gemini");
  const gemUnknown = gem?.effective_availability !== "AVAILABLE";
  if (hint) {
    if (task.dispatch_frozen) {
      hint.className = "guide-banner warn";
      hint.replaceChildren(el("span", "这是一条已冻结的历史任务，系统已自动锁住，不会误派给 AI。"));
    } else if (task.status === "MERGED") {
      hint.className = "guide-banner ok";
      hint.replaceChildren(el("span", "自动测试与负责人合并均已完成，这张任务已经收尾。"));
    } else if (task.status === "VERIFIED") {
      hint.className = "guide-banner ok";
      const openBtn = el("button", "查看合并审批", "btn-subtle btn-sm");
      openBtn.dataset.focusKey = task.task_id;
      openBtn.type = "button";
      openBtn.addEventListener("click", () => {
        if (prefs.layout === "focus") { prefs.layout = "balanced"; savePrefs(); applyPrefs(); }
        switchWorkspaceView("approvals");
        const boxAppr = byId("v1-owner-approval-box");
        if (boxAppr) { boxAppr.open = true; boxAppr.scrollIntoView({ block: "center" }); }
        byId("v1-owner-token")?.focus();
      });
      updateList(hint, [el("span", "平台验证通过，等待负责人审批。"), openBtn]);
    } else if (task.active_attempt_id) {
      hint.className = "guide-banner";
      hint.replaceChildren(el("span", "已有执行记录，请核对最新回报与验证结果。"));
    } else if (gemUnknown) {
      hint.className = "guide-banner warn";
      const btn = actionButton(task.task_id, "btn-subtle btn-sm", () => switchWorkspaceView("quota"));
      btn.textContent = "查看额度";
      updateList(hint, [el("span", "Gemini 额度未就绪。派发前请核对目标成员的额度与工位。"), btn]);
    } else {
      hint.className = "guide-banner";
      hint.replaceChildren(el("span", "派发前请核对目标成员和额度，实际准入以服务端检查为准。"));
    }
  }

  const meta = byId("v1-sel-meta");
  if (meta) {
    const rows = [
      ["所属项目", task.repo_ref || "未指定"],
      ["自动测试项", task.verify_cmd_id || "未指定"],
      ["当前进度", task.verified_commit_sha ? "已拿到测试通过证据" : (task.active_attempt_id ? "已有执行记录" : "等待启动")],
    ];
    if (prefs.showTech) {
      rows.push(["Task ID", task.task_id]);
      rows.push(["基准 SHA", task.base_sha || "-"]);
      rows.push(["在途 Attempt", task.active_attempt_id || "无"]);
      rows.push(["验证 SHA", task.verified_commit_sha || "-"]);
      rows.push(["证据路径", task.verified_evidence_ref || "-"]);
    }
    meta.replaceChildren(...rows.map(([k, v]) => {
      const cell = el("div", "", "meta-cell");
      cell.append(el("span", k), prefs.showTech ? el("code", String(v)) : el("strong", String(v)));
      return cell;
    }));
  }

  if (teamTask !== task.task_id) {
    resetTeamPlan(task);
  } else if (teamContext !== teamContextFor(task)) {
    teamContext = teamContextFor(task);
    invalidateTeamPreview("任务、额度或执行条件已变化，请重新预览。");
  }
}

function renderV1Tasks(tasks) {
  const box = byId("v1-task-list");
  if (!box) return;
  const filtered = tasks.filter(t => {
    if (v1StatusFilter !== "ALL" && t.status !== v1StatusFilter) return false;
    if (v1SearchQuery && !`${t.objective} ${t.repo_ref || ""} ${t.verify_cmd_id || ""}`.toLowerCase().includes(v1SearchQuery)) return false;
    return true;
  });

  if (!filtered.length) {
    const empty = el("div", "", "empty-state");
    empty.append(
      el("strong", tasks.length ? "没有符合筛选条件的任务" : "还没有任务"),
      el("span", tasks.length ? "换个关键词或点「全部」查看所有任务。" : "在上方输入框写一句你想让 AI 做的事，或点一个快捷模板试试吧。"),
    );
    box.replaceChildren(empty);
    return;
  }

  updateList(box, filtered.slice(0, 25).map(t => {
    const [stLabel, stCls, dotCls] = t.status === "OPEN" && t.active_attempt_id
      ? ["已有执行记录", "st-rev", "dot-accent"]
      : HUMAN_TASK_STATUS[t.status] || [t.status, "", "dot-idle"];
    const selected = t.task_id === v1SelectedTaskId;
    const row = actionButton(t.task_id, "task-row" + (selected ? " selected" : ""), () => selectV1Task(t));
    row.setAttribute("aria-pressed", String(selected));

    const left = el("div", "", "task-row-left");
    left.append(el("span", "", `dot ${t.dispatch_frozen ? "dot-bad" : dotCls} task-status-dot`));

    const textCol = el("div", "", "task-row-text");
    textCol.append(el("div", t.objective, "task-row-title"));
    const sub = el("div", "", "task-row-sub");
    sub.append(el("span", t.repo_ref || "默认项目"));
    if (t.verify_cmd_id) sub.append(el("span", "·"), el("span", `验证：${t.verify_cmd_id}`));
    if (prefs.showTech) sub.append(el("span", "·"), el("code", t.task_id.slice(0, 8)));
    textCol.append(sub);
    left.append(textCol);

    const right = el("div", "", "task-row-right");
    if (t.dispatch_frozen) right.append(el("span", "已冻结", "pill st-bad"));
    right.append(el("span", stLabel, `pill ${stCls}`));

    row.append(left, right);
    return row;
  }));
}

function renderV1Pools(pools, overrides) {
  const list = byId("v1-pool-list");
  if (!list) return;
  list.replaceChildren(...pools.map(p => {
    const li = el("li", "", "pool-item");
    const top = el("div", "", "pool-top");
    const st = p.effective_availability || "UNKNOWN";
    const [stLabel, stCls] = HUMAN_POOL_STATUS[st] || [st, ""];
    const dotCls = st === "AVAILABLE" ? "dot-ok" : st === "EXHAUSTED" || st === "COOLDOWN" ? "dot-bad" : "dot-warn";
    const nameWrap = el("span", "", "pool-name");
    nameWrap.append(el("span", "", `dot ${dotCls}`), el("span", HUMAN_POOL_NAMES[p.pool_id] || p.pool_id));
    top.append(nameWrap, el("span", p.expired ? `${stLabel}（已过期）` : stLabel, `pill ${stCls}`));

    const pct = p.max_slots > 0 ? Math.min(100, Math.round((p.in_use_slots / p.max_slots) * 100)) : 100;
    const track = el("div", "", "slot-track");
    const fillCls = "slot-fill " + barWidthClass(pct) + (p.max_slots === 0 ? " disabled" : pct >= 100 ? " full" : "");
    track.append(el("div", "", fillCls));

    const slotText = !Number.isFinite(p.max_slots) || !Number.isFinite(p.in_use_slots)
      ? "工位状态未知" : p.max_slots === 0
      ? "当前阶段未开放自动派单"
      : `占用工位 ${p.in_use_slots} / ${p.max_slots}`;
    li.append(top, track, el("div", slotText, "muted"));
    return li;
  }));
  if (overrides.length) {
    list.append(el("li", `累计临时放行记录：${overrides.length} 条`, "muted"));
  }
}

function renderV1Events(events) {
  const list = byId("v1-event-list");
  if (!list) return;
  if (!events.length) {
    list.replaceChildren(el("li", "还没有操作动态。", "muted"));
    return;
  }
  list.replaceChildren(...events.slice(-20).reverse().map(ev => {
    const tone = ev.event_type.includes("reject") || ev.event_type.includes("fail")
      ? "ev-bad"
      : ev.event_type.includes("passed") || ev.event_type.includes("merged")
        ? "ev-ok"
        : ev.event_type.includes("reconcil") || ev.event_type.includes("override")
          ? "ev-warn"
          : "";
    const li = el("li", "", `timeline-item ${tone}`);
    const top = el("div", "", "timeline-top");
    const label = HUMAN_EVENT_LABELS[ev.event_type] || ev.event_type;
    top.append(el("strong", label), el("span", NAMES[ev.source] || ev.source, "pill"));
    const sub = prefs.showTech
      ? `#${ev.seq} ${ev.event_type} · task=${(ev.task_id || "-").slice(0, 8)}`
      : (ev.created_at ? new Date(ev.created_at).toLocaleTimeString() : "");
    li.append(top, el("div", sub, "timeline-sub"));
    const ps = ev.payload_summary && typeof ev.payload_summary === "object" ? ev.payload_summary : null;
    const bodyText = ps ? (ps.final_message || ps.summary || "") : "";
    if (bodyText) {
      const pre = el("pre", String(bodyText), "muted");
      pre.style.whiteSpace = "pre-wrap";
      pre.style.wordBreak = "break-word";
      pre.style.margin = "8px 0 4px";
      pre.style.padding = "10px 12px";
      pre.style.borderRadius = "8px";
      pre.style.background = "var(--surface-2, rgba(148,163,184,0.12))";
      pre.style.fontFamily = "inherit";
      pre.style.fontSize = "13px";
      pre.style.lineHeight = "1.55";
      li.append(pre);
    }
    if (ps && Array.isArray(ps.findings) && ps.findings.length) {
      const ul = el("ul", "", "muted");
      ul.style.margin = "4px 0 4px 18px";
      ul.style.fontSize = "12.5px";
      ps.findings.forEach(item => ul.append(el("li", String(item))));
      li.append(ul);
    }
    return li;
  }));
}

async function v1OwnerPost(path, body) {
  const token = (byId("v1-owner-token")?.value || "").trim();
  if (!token) throw new Error("请先在「负责人批准合并」中填入负责人密钥（Owner Token）");
  byId("v1-owner-token").value = "";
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

byId("v1-objective")?.addEventListener("keydown", e => {
  if ((e.ctrlKey || e.metaKey) && e.key === "Enter") {
    e.preventDefault();
    byId("v1-create-form")?.requestSubmit();
  }
});

byId("v1-refresh")?.addEventListener("click", () => {
  loadV1Overview();
  void loadQuotaCenter();
  void loadBridgeSummaryForOverview();
  void loadOrgOverview();
  void loadCockpitOverview();
  if (v1ActiveView === "ops" && opsActiveTab === "bridge") void refresh();
});

byId("v1-create-form")?.addEventListener("submit", async e => {
  e.preventDefault();
  const objective = byId("v1-objective").value.trim();
  if (!objective) return;
  const repoRef = byId("v1-repo-ref").value.trim();
  const baseSha = byId("v1-base-sha").value.trim();
  const verifyCmd = byId("v1-verify-cmd").value.trim();
  const ok = await requestActionConfirm({
    title: "确认创建任务（仅入库，不自动派发）",
    badge: "创建任务预览",
    okLabel: "确认创建任务",
    rows: [
      ["任务目标", objective],
      ["目标项目", repoRef || "未填写"],
      ["基准 SHA", baseSha || "未填写"],
      ["自动测试命令", verifyCmd || "未绑定"],
    ],
    warning: "创建后任务处于 OPEN 待开始状态，需额外预览确认后才会派发给 AI 成员执行。",
  });
  if (!ok) return;
  try {
    const created = await api("/api/v1/engine/tasks", {
      method: "POST",
      body: {
        objective,
        repo_ref: repoRef,
        base_sha: baseSha,
        verify_cmd_id: verifyCmd,
      },
    });
    byId("v1-objective").value = "";
    v1SelectedTaskId = created.task_id;
    v1Notice(`已创建任务：${created.objective}`);
    await loadV1Overview();
  } catch (err) {
    v1Notice(`发布失败：${err.message}`, "err");
  }
});

byId("v1-sel-dispatch-btn")?.addEventListener("click", async () => {
  const preview = teamPreview;
  if (!currentPreview(preview) || teamSubmitting) return;
  const task = v1CachedTasks.find(t => t.task_id === teamTask);
  const { result } = preview;
  if (!task || result.blockers.length || result.runtime.length) return;
  const conversation = byId("team-conversation").value.trim();
  if (!conversation) return v1Notice("请填写本次执行或复核的目标会话 ID。", "warn");
  teamSubmitting = true;
  byId("team-preview").disabled = true;
  byId("v1-sel-dispatch-btn").disabled = true;
  try {
    const qa = result.stage === "qa";
    const model = qa ? result.reviewer : result.model;
    const selection = { ...preview.input, revision:result.revision,
      selected_model:result.model, selected_reviewer:result.reviewer };
    const confirmedTarget = teamTarget;
    const ok = await requestActionConfirm({
      title: qa ? "确认派发独立复核" : "确认派发任务给 AI 成员",
      badge:"真实派单确认", okLabel:"确认派发",
      rows:[["任务目标", task.objective], ["执行", NAMES[result.model] || result.model],
            ["独立复核", NAMES[result.reviewer] || result.reviewer], ["选择依据", result.reason],
            ["目标会话", conversation], ["提交", qa ? result.sha : task.base_sha]],
      warning:"只派发本次操作，服务端将再次核验额度和权限。",
    });
    if (!ok) return;
    if (!currentPreview(preview) || teamTarget !== confirmedTarget ||
        byId("team-conversation").value.trim() !== conversation) {
      return v1Notice("任务、人选或目标会话已变化，请重新预览。", "warn");
    }
    // Selection is pinned; check_selection rechecks revision, member, QA SHA,
    // runtime and budget on the server. Never retry with a different member.
    invalidateTeamPreview("请在下一次派发前重新预览。");
    const res = await api(qa ? "/api/v1/engine/qa/dispatch" : "/api/v1/engine/dispatch", {
      method:"POST", headers:{"Idempotency-Key":"ui-"+newUuid().replace(/-/g,"").slice(0,20)},
      body:{task_id:task.task_id, model, conversation_id:conversation, selection,
            ...(qa ? {target_commit_sha:result.sha} : {})}
    });
    const resultCode = res.deepseek_dispatch?.outcome;
    if (resultCode && resultCode !== "COMPLETED") {
      const failed = resultCode === "FAILED_NOT_STARTED";
      v1Notice(failed ? "派发未启动，请核对派发记录。" : "派发结果待核对，请勿重复提交。", "warn");
    } else if (resultCode === "COMPLETED") {
      v1Notice("执行端已回报，验证状态请查看任务详情。");
    } else {
      v1Notice(res.bridge_dispatch?.dispatch?.status === "ACCEPTED" ? "客户端桥已接收" : "尚未确认客户端接收，请核对派单记录。");
    }
    byId("team-conversation").value = "";
  } catch (err) {
    const prefix = err.uncertain ? "派发结果待核对，请勿重复提交" : "派发被拒绝";
    v1Notice(prefix + " · " + err.message, "warn");
  }
  finally {
    teamSubmitting = false;
    byId("team-preview").disabled = !teamTask;
    if (currentPreview(preview)) byId("v1-sel-dispatch-btn").disabled = false;
    await loadV1Overview();
  }
});

byId("v1-override-form")?.addEventListener("submit", async e => {
  e.preventDefault();
  const tid = byId("v1-ov-task-id").value.trim();
  const pid = byId("v1-ov-pool-id").value.trim();
  const acct = byId("v1-ov-account").value.trim();
  const reason = byId("v1-ov-reason").value.trim();
  const ok = await requestActionConfirm({
    title: "确认签发 Owner 短期审计放行",
    badge: "额度审计放行",
    okLabel: "确认签发放行",
    rows: [
      ["目标任务", tid],
      ["资源池", pid],
      ["对应账户", acct],
      ["放行说明", reason],
    ],
    warning: "该放行将写入不可变审计日志，仅限本次短期使用。",
  });
  if (!ok) return;
  try {
    const rec = await v1OwnerPost("/api/v1/engine/overrides", {
      task_id: tid,
      pool_id: pid,
      account_ref: acct,
      reason,
    });
    v1Notice(`临时放行已生效（编号 ${rec.override_id.slice(0, 8)}）。`);
    await loadV1Overview();
  } catch (err) {
    v1Notice(`临时放行未通过：${err.message}`, "err");
  }
});

byId("v1-merge-form")?.addEventListener("submit", async e => {
  e.preventDefault();
  const tid = byId("v1-merge-task-id").value.trim();
  const attId = byId("v1-merge-attempt-id").value.trim();
  const commitSha = byId("v1-merge-commit-sha").value.trim();
  const evRef = byId("v1-merge-evidence-ref").value.trim();
  const mergedSha = byId("v1-merge-sha").value.trim();
  const reason = byId("v1-merge-reason").value.trim();
  const ok = await requestActionConfirm({
    title: "确认 Owner 批准合并",
    badge: "最终合并审批",
    okLabel: "确认批准合并",
    rows: [
      ["任务编号", tid],
      ["执行编号", attId],
      ["验证 Commit SHA", commitSha],
      ["合并后 SHA", mergedSha],
      ["证据引用", evRef],
      ["批准备注", reason],
    ],
    warning: "批准后任务将标记为已合并并写入审计记录。",
  });
  if (!ok) return;
  try {
    await v1OwnerPost(`/api/v1/engine/tasks/${encodeURIComponent(tid)}/approve-merge`, {
      attempt_id: attId,
      commit_sha: commitSha,
      evidence_ref: evRef,
      merged_sha: mergedSha,
      reason,
    });
    v1Notice("已批准合并，任务状态更新为「已完成合并」。");
    await loadV1Overview();
  } catch (err) {
    v1Notice(`无法批准合并：${err.message}`, "err");
  }
});

byId("v1-reconcile-btn")?.addEventListener("click", async () => {
  const ok = await requestActionConfirm({
    title: "确认检查超时卡住任务",
    badge: "超时核对确认",
    okLabel: "确认开始核对",
    rows: [
      ["执行操作", "POST /api/v1/engine/reconcile-timeouts"],
      ["影响说明", "扫描超期未汇报的运行中任务，并将其状态转入 RECONCILING（核对状态），不会自动重派或释放写租约"],
      ["取消行为", "点击取消不会产生任何写入请求"],
    ],
    warning: "确认后将提交一次服务端状态核对请求，超时任务会被转入核对状态（RECONCILING）。",
  });
  if (!ok) return;
  const btn = byId("v1-reconcile-btn");
  const opsNotice = byId("ops-reconcile-notice");
  if (btn) btn.disabled = true;
  try {
    const res = await api("/api/v1/engine/reconcile-timeouts", { method: "POST", body: {} });
    const cnt = (res.reconciling || []).length;
    const msg = cnt ? `发现 ${cnt} 个超时任务，已转入核对状态。` : "检查完成，没有卡住的任务。";
    v1Notice(msg);
    if (opsNotice) {
      opsNotice.textContent = msg;
      opsNotice.className = "live-notice";
    }
    await loadV1Overview();
  } catch (err) {
    const errMsg = `检查失败：${err.message}`;
    v1Notice(errMsg, "err");
    if (opsNotice) {
      opsNotice.textContent = errMsg;
      opsNotice.className = "live-notice notice-err";
    }
  } finally {
    if (btn) btn.disabled = false;
  }
});

applyPrefs();
setInterval(() => {
  if (!authed) return;
  void loadV1Overview();
  void loadOrgOverview();
}, 5000);

// ==========================================================================
// Phase 2A: Live Multi-Model Cockpit & MCP Setup Modal
// ==========================================================================
const CLIENT_GROUP_TITLES = {
  antigravity: "Antigravity（Gemini + 内置 Claude）",
  chatgpt: "ChatGPT（MCP 插件）",
  deepseek_harness: "DeepSeek Harness（MCP 插件）",
};

const COCKPIT_STATUS_META = {
  THINKING: ["处理中", "st-run", "dot-ok"],
  RUNNING_TOOL: ["执行工具中", "st-run", "dot-ok"],
  ACTIVE: ["实时在线", "st-ok", "dot-ok"],
  IDLE: ["在线待命", "st-ok", "dot-accent"],
  STANDBY: ["直连就绪", "st-wait", "dot-accent"],
  WAITING_APPROVAL: ["等待客户端授权", "st-warn", "dot-warn"],
  WAITING_USER: ["等你回复", "st-warn", "dot-warn"],
  PAUSED: ["本周暂停", "st-bad", "dot-bad"],
  OFFLINE: ["待接入 MCP", "", "dot-idle"],
};

const MCP_ONLINE_STATES = new Set(["ACTIVE", "IDLE", "THINKING", "RUNNING_TOOL", "WAITING_APPROVAL", "WAITING_USER"]);

function isCockpitOnline(model) {
  return model.mcp_online === true && MCP_ONLINE_STATES.has(model.live_status);
}

function cockpitStatusMeta(model) {
  if (!model.mcp_online && MCP_ONLINE_STATES.has(model.live_status)) {
    return ["会话镜像", "", "dot-idle"];
  }
  return COCKPIT_STATUS_META[model.live_status] || [model.live_status || "未知", "", "dot-idle"];
}

const DELIVERY_LABELS = {
  MIRRORED: "本地会话镜像",
  QUEUED: "已写入本地（待对方领取）",
  LEASED: "已发往目标会话（待对方确认）",
  SENT: "已发往目标会话（无对方回执）",
  DELIVERED: "对方已确认",
  FAILED: "发送失败",
};

const DELIVERY_PILL_CLASSES = {
  DELIVERED: "st-ok",
  SENT: "st-run",
  LEASED: "st-run",
  QUEUED: "st-wait",
  FAILED: "st-bad",
  MIRRORED: "",
};

let cockpitModels = [];
let cockpitSelectedSessions = [];
let cockpitActiveModelId = "gemini-neon";
let cockpitActiveConvId = "";
let cockpitReplyContext = null; // { message_id, sender, preview, reply_target }
let cockpitMcpConfigs = null;
let cockpitMcpTab = "antigravity";
let cockpitEventSource = null;

function cockpitNotice(msg = "", tone = "") {
  const n = byId("cockpit-notice");
  if (!n) return;
  n.textContent = msg;
  n.className = "live-notice" + (tone ? ` notice-${tone}` : "");
}

function getActiveCockpitModel() {
  return cockpitModels.find(m => m.model_id === cockpitActiveModelId) || cockpitModels[0] || null;
}

let cockpitRequest = 0;
async function loadCockpitOverview() {
  if (!authed) return;
  const request = ++cockpitRequest;
  try {
    const data = await api("/api/v1/cockpit/overview");
    if (!authed || request !== cockpitRequest) return;
    if (!Array.isArray(data?.models)) throw new Error("缺少成员数据");
    cockpitModels = data.models || [];
    cockpitSelectedSessions = data.selected_sessions || [];
    cockpitOverviewState = { loaded: true, error: "", updatedAt: new Date() };
    const onlineCount = cockpitModels.filter(isCockpitOnline).length;
    if (byId("nav-cockpit-online")) byId("nav-cockpit-online").textContent = String(onlineCount);
    if (!cockpitModels.some(m => m.model_id === cockpitActiveModelId) && cockpitModels.length) {
      cockpitActiveModelId = cockpitModels[0].model_id;
    }
    const active = getActiveCockpitModel();
    if (active && !cockpitActiveConvId && active.active_conversation_id) {
      cockpitActiveConvId = active.active_conversation_id;
    }
    renderCockpitRoster();
    renderCockpitHeader();
    renderV2Pages();
  } catch (err) {
    if (!authed || request !== cockpitRequest) return;
    cockpitModels = [];
    cockpitSelectedSessions = [];
    renderCockpitRoster();
    byId("cockpit-active-name").textContent = "成员状态未知";
    byId("cockpit-active-status").textContent = "未知";
    byId("cockpit-send-btn").disabled = true;
    cockpitOverviewState = { loaded: false, error: err?.message || "读取失败", updatedAt: null };
    if (byId("nav-cockpit-online")) byId("nav-cockpit-online").textContent = "?";
    cockpitNotice(`读取会话舱状态失败：${err.message}`, "err");
    renderV2Pages();
  }
}

function renderCockpitRoster() {
  const box = byId("cockpit-model-groups");
  if (!box) return;
  const order = ["antigravity", "chatgpt", "deepseek_harness"];
  const sections = [];
  for (const app of order) {
    const groupModels = cockpitModels.filter(m => m.client_app === app);
    if (!groupModels.length) continue;
    const wrap = el("div");
    wrap.append(el("div", CLIENT_GROUP_TITLES[app] || app, "cockpit-group-label"));
    for (const m of groupModels) {
      const [stText, stCls, dotCls] = cockpitStatusMeta(m);
      const btn = el("button", undefined, "cockpit-model-item" + (m.model_id === cockpitActiveModelId ? " active" : ""));
      btn.type = "button";
      btn.dataset.focusKey = m.model_id;
      const top = el("div", "", "cockpit-model-top");
      const nameWrap = el("span", "", "cockpit-model-name");
      nameWrap.append(el("span", "", `dot ${dotCls}`), el("span", m.display_name));
      top.append(nameWrap, el("span", stText, `pill ${stCls}`));
      const preview = el("div", m.activity || m.channel_label, "cockpit-model-preview");
      btn.append(top, preview);
      btn.addEventListener("click", () => {
        cockpitActiveModelId = m.model_id;
        cockpitActiveConvId = m.active_conversation_id || "";
        cockpitReplyContext = null;
        cockpitLastEventSource = "";
        cockpitLastUpdated = "";
        cockpitDecompressionMissing = false;
        cockpitDecompressionNotice = "";
        if (byId("cockpit-select-form")) byId("cockpit-select-form").hidden = true;
        renderCockpitRoster();
        renderCockpitHeader();
        void loadCockpitMessages();
      });
      wrap.append(btn);
    }
    sections.push(wrap);
  }
  updateList(box, sections);
}

let cockpitLastEventSource = "";
let cockpitLastUpdated = "";
let cockpitDecompressionMissing = false;
let cockpitDecompressionNotice = "";

function renderCockpitHeader() {
  const m = getActiveCockpitModel();
  if (!m) return;
  const [stText, stCls] = cockpitStatusMeta(m);
  if (byId("cockpit-active-name")) byId("cockpit-active-name").textContent = m.display_name;
  if (byId("cockpit-active-channel")) byId("cockpit-active-channel").textContent = m.channel_label;
  const stEl = byId("cockpit-active-status");
  if (stEl) {
    stEl.textContent = stText;
    stEl.className = `pill ${stCls}`;
  }

  const metaParts = [];
  if (m.observed_model) metaParts.push(`实测模型：${m.observed_model}`);
  if (m.input_tokens || m.output_tokens) metaParts.push(`Token：入 ${m.input_tokens} / 出 ${m.output_tokens}`);
  metaParts.push(`事件来源：${cockpitLastEventSource || m.channel_label}`);
  const effectiveUpdated = cockpitLastUpdated || m.updated_at;
  metaParts.push(`最后更新：${effectiveUpdated ? new Date(effectiveUpdated).toLocaleTimeString() : "等待客户端写盘"}`);
  metaParts.push(`额度池：${HUMAN_POOL_STATUS[m.pool_availability]?.[0] || m.pool_availability}`);
  if (byId("cockpit-active-meta")) byId("cockpit-active-meta").textContent = metaParts.join(" · ");

  const convSel = byId("cockpit-conv-select");
  const bindBtn = byId("cockpit-bind-session-toggle");
  const newBtn = byId("cockpit-new-session-btn");
  const isAgy = m.client_app === "antigravity";
  const supportsLocalSelect = isAgy || m.client_app === "chatgpt" || m.client_app === "deepseek_harness";
  const isPaused = Boolean(m.read_only || m.profile_status === "PAUSED");
  if (convSel) {
    const modelSessions = cockpitSelectedSessions.filter(s => s.model_id === m.model_id);
    convSel.hidden = !supportsLocalSelect || !modelSessions.length;
    if (supportsLocalSelect && modelSessions.length) {
      const opts = modelSessions.map(c => {
        const label = `${c.title || c.conversation_id.slice(0, 8)} (${c.observed_model || c.conversation_id.slice(0, 6)})`;
        const opt = el("option", label);
        opt.value = c.conversation_id;
        if (c.conversation_id === cockpitActiveConvId) opt.selected = true;
        return opt;
      });
      convSel.replaceChildren(...opts);
    }
  }
  if (bindBtn) bindBtn.hidden = !supportsLocalSelect;
  if (newBtn) {
    newBtn.hidden = !isAgy;
    newBtn.disabled = isPaused;
  }

  const guard = byId("cockpit-guard-banner");
  const guardText = byId("cockpit-guard-text");
  if (guard && guardText) {
    if (isPaused) {
      guard.hidden = false;
      guardText.textContent = `${m.display_name} 本周处于 PAUSED 状态：服务端禁止新建、发送或唤醒；选定的历史会话仅可只读查看。`;
    } else if (cockpitDecompressionMissing) {
      guard.hidden = false;
      guardText.textContent = cockpitDecompressionNotice || "缺少解压支持：当前 Python 环境缺少 zstd 解压器，请升级至 Python 3.14+ 或安装 zstandard。";
    } else if (m.live_status === "WAITING_APPROVAL") {
      guard.hidden = false;
      const leaseCnt = Number(m.active_lease_count || 0);
      guardText.textContent = leaseCnt > 0
        ? `${m.display_name} 等待客户端授权（后端已证实仍有 ${leaseCnt} 条有效在途租约未过期）。`
        : `${m.display_name} 等待客户端授权。`;
    } else if (m.live_status === "OFFLINE" && !isAgy) {
      guard.hidden = false;
      guardText.textContent = m.bound_session_id
        ? `已绑定会话 ${m.bound_session_id}，等待对应 MCP 客户端心跳上线（发出的消息将按租约排队待确认）。`
        : `尚未签发 ${CLIENT_GROUP_TITLES[m.client_app] || m.client_app} 的客户端+会话绑定凭据，请先点「接入 MCP」查看配置。`;
    } else {
      guard.hidden = true;
    }
  }

  const input = byId("cockpit-input");
  const sendBtn = byId("cockpit-send-btn");
  if (input) {
    input.disabled = isPaused;
    input.placeholder = isPaused
      ? `${m.display_name} 本周暂停中（仅支持历史选定会话只读）`
      : cockpitReplyContext
        ? `输入回复内容，将回复 ${cockpitReplyContext.reply_target.display_name} 原会话（Ctrl+Enter 预览）…`
        : `向 ${m.display_name} 发送消息或追问，Ctrl+Enter 预览…`;
  }
  if (sendBtn) sendBtn.disabled = isPaused;
  renderCockpitRecipientBar();
}

async function bindSuggestedTargetSession(rt) {
  if (!rt || !rt.model_id || !rt.conversation_id) return;
  if (rt.client_app === "antigravity" && rt.can_bind_local) {
    try {
      cockpitNotice(`正在绑定 ${rt.display_name} 会话（${rt.conversation_id.slice(0, 8)}）…`);
      await api("/api/v1/cockpit/sessions/select", {
        method: "POST",
        body: { model_id: rt.model_id, conversation_id: rt.conversation_id },
      });
      if (cockpitReplyContext && cockpitReplyContext.reply_target?.conversation_id === rt.conversation_id) {
        cockpitReplyContext.reply_target.bound = true;
      }
      cockpitNotice(`已直接绑定原会话 ${rt.display_name}（${rt.conversation_id.slice(0, 8)}），现在可直接回复原会话。`);
      await loadCockpitOverview();
      await loadCockpitMessages();
      renderCockpitRecipientBar();
    } catch (err) {
      cockpitNotice(`绑定原会话失败：${err.message}`, "err");
    }
    return;
  }
  void openMcpModal(rt.client_app || "chatgpt");
}

function renderCockpitRecipientBar() {
  const bar = byId("cockpit-recipient-bar");
  const badge = byId("cockpit-recipient-badge");
  const textEl = byId("cockpit-recipient-text");
  const actions = byId("cockpit-recipient-actions");
  if (!bar || !badge || !textEl || !actions) return;

  const m = getActiveCockpitModel();
  actions.replaceChildren();
  bar.classList.remove("is-reply", "is-unbound");

  if (cockpitReplyContext && cockpitReplyContext.reply_target) {
    const rt = cockpitReplyContext.reply_target;
    bar.classList.add("is-reply");
    if (!rt.bound) bar.classList.add("is-unbound");
    badge.textContent = rt.bound ? "回复原会话" : "原会话未绑定";
    badge.className = `pill ${rt.bound ? "st-run" : "st-warn"}`;
    const shortCid = rt.conversation_id ? rt.conversation_id.slice(0, 12) : "";
    textEl.textContent = `收件人：${rt.display_name}（会话 ${shortCid}）` + (rt.bound ? "" : " · 请先绑定后再发送");

    if (!rt.bound) {
      const bindBtn = el("button", rt.can_bind_local ? "一键绑定原会话" : "去绑定目标会话", "btn-primary btn-xs");
      bindBtn.type = "button";
      bindBtn.addEventListener("click", () => void bindSuggestedTargetSession(rt));
      actions.append(bindBtn);
    }
    const cancelBtn = el("button", "取消回复原会话", "btn-subtle btn-xs");
    cancelBtn.type = "button";
    cancelBtn.addEventListener("click", () => {
      cockpitReplyContext = null;
      renderCockpitHeader();
    });
    actions.append(cancelBtn);
    return;
  }

  badge.textContent = "收件人";
  badge.className = "pill";
  if (!m) {
    textEl.textContent = "未选择模型";
    return;
  }
  const convLabel = cockpitActiveConvId
    ? `会话 ${cockpitActiveConvId.slice(0, 12)}`
    : m.client_app === "antigravity"
      ? "将新建 Antigravity 会话"
      : m.bound_session_id
        ? `绑定会话 ${m.bound_session_id.slice(0, 12)}`
        : "尚未绑定 MCP 会话";
  textEl.textContent = `${m.display_name}（${convLabel}）`;
}

async function loadCockpitMessages() {
  if (!authed || !cockpitActiveModelId) return;
  const source = { model: cockpitActiveModelId, conversation: cockpitActiveConvId };
  try {
    const qs = new URLSearchParams({ model_id: cockpitActiveModelId });
    if (cockpitActiveConvId) qs.set("conversation_id", cockpitActiveConvId);
    const data = await api(`/api/v1/cockpit/messages?${qs.toString()}`);
    if (!authed || source.model !== cockpitActiveModelId || source.conversation !== cockpitActiveConvId) return;
    if (data.conversation_id && !cockpitActiveConvId) {
      cockpitActiveConvId = data.conversation_id;
    }
    const progToggle = byId("cockpit-progress-toggle");
    if (progToggle) {
      progToggle.checked = Boolean(data.show_progress_summary);
      progToggle.disabled = !cockpitActiveConvId;
    }
    cockpitLastEventSource = data.event_source || "";
    cockpitLastUpdated = data.last_updated || "";
    cockpitDecompressionMissing = Boolean(data.decompression_missing);
    cockpitDecompressionNotice = data.decompression_notice || "";
    renderCockpitHeader();
    renderCockpitFeed(data.messages || []);
  } catch (err) {
    cockpitNotice(`加载会话消息失败：${err.message}`, "err");
  }
}

function renderCockpitFeed(messages) {
  const feed = byId("cockpit-feed");
  if (!feed) return;
  if (!messages.length) {
    const empty = el("div", "", "empty-state");
    const m = getActiveCockpitModel();
    if (cockpitDecompressionMissing) {
      empty.append(
        el("strong", `${m ? m.display_name : "该模型"} 缺少解压支持`),
        el("span", cockpitDecompressionNotice || "当前 Python 环境未提供 zstd 解压器，请使用 Python 3.14+ 或安装可选依赖 zstandard。"),
      );
    } else {
      empty.append(
        el("strong", `${m ? m.display_name : "该模型"} 暂无展示中的会话记录`),
        el("span", "在下方直接输入一句话开始对话；若使用 ChatGPT / DeepSeek Harness，可点右上角「接入 MCP」完成一键绑定。"),
      );
    }
    feed.replaceChildren(empty);
    return;
  }
  const nodes = messages.map(msg => {
    const wrap = el("div", "", `chat-msg role-${msg.role || "assistant"}`);
    const meta = el("div", "", "chat-meta");
    const when = msg.created_at ? new Date(msg.created_at).toLocaleTimeString() : "";
    const dLabel = msg.delivery_label || DELIVERY_LABELS[msg.delivery_status] || msg.delivery_status || "";
    const dCls = DELIVERY_PILL_CLASSES[msg.delivery_status] || "";
    meta.append(
      el("strong", msg.sender || (msg.role === "user" ? "你" : cockpitActiveModelId)),
      el("span", dLabel, `pill ${dCls}`.trim()),
    );
    if (msg.target_recipient && msg.target_recipient.display_name) {
      const tr = msg.target_recipient;
      meta.append(el("span", `→ 发往 ${tr.display_name}（${(tr.conversation_id || "").slice(0, 8)}）`, "pill st-run"));
    }
    if (msg.reply_target && msg.reply_target.verified) {
      const rt = msg.reply_target;
      meta.append(el("span", `来源：${rt.display_name}（${(rt.conversation_id || "").slice(0, 8)}）`, "pill"));
      const actWrap = el("span", "", "chat-meta-actions");
      if (!rt.paused) {
        const replyBtn = el("button", "回复原会话", "btn-subtle btn-xs");
        replyBtn.type = "button";
        replyBtn.addEventListener("click", () => {
          cockpitReplyContext = {
            message_id: msg.message_id,
            sender: msg.sender || rt.display_name,
            preview: (msg.content || "").slice(0, 48),
            reply_target: { ...rt },
          };
          renderCockpitHeader();
          byId("cockpit-input")?.focus();
        });
        actWrap.append(replyBtn);
      }
      if (!rt.bound && !rt.paused) {
        const bindBtn = el("button", rt.can_bind_local ? "绑定目标会话" : "去绑定 MCP", "btn-subtle btn-xs");
        bindBtn.type = "button";
        bindBtn.addEventListener("click", () => void bindSuggestedTargetSession(rt));
        actWrap.append(bindBtn);
      }
      meta.append(actWrap);
    }
    if (when) meta.append(el("span", when));
    wrap.append(meta);

    if (msg.progress_summary) {
      const ps = el("div", "", "chat-progress-summary");
      ps.append(el("strong", msg.summary_source || "进展摘要"), el("span", msg.progress_summary));
      wrap.append(ps);
    }

    if (Array.isArray(msg.tool_calls) && msg.tool_calls.length) {
      const tools = el("div", "", "chat-tools");
      for (const tc of msg.tool_calls) {
        const label = tc.summary ? `⚙ ${tc.name} · ${tc.summary}` : `⚙ ${tc.name}`;
        tools.append(el("span", label, "tool-chip"));
      }
      wrap.append(tools);
    }

    if (msg.content) {
      wrap.append(el("div", msg.content, "chat-bubble"));
    }
    return wrap;
  });
  feed.replaceChildren(...nodes);
  feed.scrollTop = feed.scrollHeight;
}

function startCockpitStream() {
  if (cockpitEventSource || typeof EventSource === "undefined") return;
  try {
    cockpitEventSource = new EventSource("/api/v1/cockpit/stream");
    cockpitEventSource.addEventListener("update", () => {
      if (!authed) return;
      void loadCockpitOverview();
      if (v1ActiveView === "ops" && opsActiveTab === "cockpit") void loadCockpitMessages();
    });
    cockpitEventSource.onerror = () => {
      if (cockpitEventSource) {
        cockpitEventSource.close();
        cockpitEventSource = null;
      }
      setTimeout(() => { if (authed) startCockpitStream(); }, 6000);
    };
  } catch {}
}

byId("cockpit-conv-select")?.addEventListener("change", e => {
  cockpitActiveConvId = e.target.value;
  void loadCockpitMessages();
});

byId("cockpit-progress-toggle")?.addEventListener("change", async e => {
  const m = getActiveCockpitModel();
  if (!m || !cockpitActiveConvId) return;
  try {
    await api(`/api/v1/cockpit/sessions/${encodeURIComponent(cockpitActiveConvId)}/progress-summary`, {
      method: "POST",
      body: { model_id: m.model_id, enabled: Boolean(e.target.checked) },
    });
    cockpitNotice(e.target.checked ? "已为当前会话开启可见进展摘要（不采集原始 thinking）。" : "已关闭当前会话进展摘要。");
    await loadCockpitMessages();
  } catch (err) {
    e.target.checked = !e.target.checked;
    cockpitNotice(`切换进展摘要失败：${err.message}`, "err");
  }
});

byId("cockpit-bind-session-toggle")?.addEventListener("click", () => {
  const f = byId("cockpit-select-form");
  if (f) {
    f.hidden = !f.hidden;
    if (!f.hidden) byId("cockpit-select-id")?.focus();
  }
});

byId("cockpit-select-form")?.addEventListener("submit", async e => {
  e.preventDefault();
  const m = getActiveCockpitModel();
  const cid = (byId("cockpit-select-id")?.value || "").trim();
  if (!m || !cid) return;
  try {
    const res = await api("/api/v1/cockpit/sessions/select", {
      method: "POST",
      body: { model_id: m.model_id, conversation_id: cid },
    });
    byId("cockpit-select-id").value = "";
    byId("cockpit-select-form").hidden = true;
    cockpitActiveConvId = res.conversation_id;
    cockpitNotice(`已绑定并镜像选定会话（${res.conversation_id.slice(0, 8)}）`);
    await loadCockpitOverview();
    await loadCockpitMessages();
  } catch (err) {
    cockpitNotice(`绑定会话失败：${err.message}`, "err");
  }
});

byId("cockpit-new-session-btn")?.addEventListener("click", async () => {
  const m = getActiveCockpitModel();
  if (!m) return;
  const input = byId("cockpit-input");
  const promptText = (input?.value || "").trim() || `你好 ${m.display_name}，已通过 MeowAI 工作台开启新会话，请回复就绪。`;
  const ok = await requestActionConfirm({
    title: "确认新建模型会话",
    badge: "新建真实会话",
    okLabel: "确认新建会话",
    rows: [
      ["目标成员", m.display_name],
      ["真实客户端", m.channel_label || m.client_app || "未知"],
      ["首条消息预览", promptText],
    ],
    warning: "确认后将在本机客户端发起新的真实会话并消耗对应额度。",
  });
  if (!ok) return;
  try {
    cockpitNotice("正在通过 Antigravity 创建新会话…");
    const res = await api("/api/v1/cockpit/sessions/new", {
      method: "POST",
      body: {
        model_id: m.model_id,
        prompt: promptText,
      },
    });
    if (input) input.value = "";
    cockpitActiveConvId = res.conversation_id;
    cockpitNotice(`已新建 Antigravity 会话（${res.conversation_id.slice(0, 8)}）`);
    await loadCockpitOverview();
    await loadCockpitMessages();
  } catch (err) {
    cockpitNotice(`新建会话失败：${err.message}`, "err");
  }
});

byId("cockpit-input")?.addEventListener("keydown", e => {
  if ((e.ctrlKey || e.metaKey) && e.key === "Enter") {
    e.preventDefault();
    byId("cockpit-send-form")?.requestSubmit();
  }
});

byId("cockpit-send-form")?.addEventListener("submit", async e => {
  e.preventDefault();
  const m = getActiveCockpitModel();
  const input = byId("cockpit-input");
  if (!m || !input || input.disabled) return;
  const text = input.value.trim();
  if (!text) return;

  const recipient = { model: m.model_id, conversation: cockpitActiveConvId, reply: cockpitReplyContext?.message_id };
  const isReply = Boolean(recipient.reply);
  const rcptPreview = isReply && cockpitReplyContext.reply_target
    ? `${cockpitReplyContext.reply_target.display_name}（${cockpitReplyContext.reply_target.conversation_id || "原会话"}）`
    : `${m.display_name}（${cockpitActiveConvId || m.active_conversation_id || "未绑定会话"}）`;
  const ok = await requestActionConfirm({
    title: isReply ? "确认回复原会话" : "确认发送消息到目标模型会话",
    badge: "真实消息确认",
    okLabel: "确认发送",
    rows: [
      ["目标成员/会话", rcptPreview],
      ["真实客户端", m.channel_label || m.client_app || "未知"],
      ["发送内容预览", text.length > 260 ? text.slice(0, 260) + "…" : text],
    ],
    warning: "确认后将向真实客户端/MCP 收件箱发送消息，普通浏览绝不触发此操作。",
  });
  if (!ok) return;
  if (!authed || recipient.model !== getActiveCockpitModel()?.model_id ||
      recipient.conversation !== cockpitActiveConvId || recipient.reply !== cockpitReplyContext?.message_id ||
      byId("cockpit-send-btn").disabled) {
    cockpitNotice("会话状态已改变，请重新核对收件人。", "warn");
    return;
  }

  const btn = byId("cockpit-send-btn");
  if (btn) btn.disabled = true;
  cockpitNotice("正在发送…");
  try {
    if (cockpitReplyContext && cockpitReplyContext.message_id) {
      const res = await api("/api/v1/cockpit/reply-to-source", {
        method: "POST",
        body: {
          reply_to_message_id: cockpitReplyContext.message_id,
          content: text,
        },
      });
      input.value = "";
      cockpitReplyContext = null;
      const rcpt = res.recipient ? `${res.recipient.display_name}（${(res.recipient.conversation_id || "").slice(0, 8)}）` : "原会话";
      const statusText = res.delivery_label || DELIVERY_LABELS[res.delivery_status] || res.delivery_status;
      cockpitNotice(`已回复原会话 ${rcpt} · ${statusText}`);
      await loadCockpitOverview();
      await loadCockpitMessages();
      renderCockpitHeader();
      return;
    }
    const res = await api("/api/v1/cockpit/send", {
      method: "POST",
      body: {
        model_id: m.model_id,
        content: text,
        conversation_id: cockpitActiveConvId,
      },
    });
    input.value = "";
    if (res.conversation_id) cockpitActiveConvId = res.conversation_id;
    cockpitNotice(
      res.delivery_status === "QUEUED"
        ? "已写入本地收件箱（待对方领取并确认）。"
        : res.delivery_status === "SENT"
          ? "已发往目标会话（无对方回执）。"
          : (res.delivery_label || DELIVERY_LABELS[res.delivery_status] || "已发送。")
    );
    await loadCockpitOverview();
    await loadCockpitMessages();
  } catch (err) {
    if (err.code === "TARGET_SESSION_NOT_BOUND" && err.data?.suggested_bind && cockpitReplyContext) {
      cockpitReplyContext.reply_target = { ...cockpitReplyContext.reply_target, ...err.data.suggested_bind, bound: false };
      renderCockpitRecipientBar();
    }
    cockpitNotice(`发送未完成：${err.message}`, "err");
  } finally {
    if (btn && !m.read_only) btn.disabled = false;
  }
});

byId("cockpit-promote-btn")?.addEventListener("click", () => {
  const m = getActiveCockpitModel();
  switchWorkspaceView("v1");
  const obj = byId("v1-objective");
  if (obj && !obj.value.trim()) {
    obj.value = `跟进 ${m ? m.display_name : "AI"} 会话中的实现方案，并在隔离 Worktree 中通过自动测试`;
    obj.focus();
  }
});

// MCP Setup Modal
function toggleMcpModal(open) {
  if (byId("mcp-modal")) byId("mcp-modal").hidden = !open;
  if (byId("mcp-backdrop")) byId("mcp-backdrop").hidden = !open;
  setDialogFocus(open, "close-mcp-modal-btn");
}

function renderMcpModalTab(tab) {
  cockpitMcpTab = tab;
  document.querySelectorAll("[data-mcp-tab]").forEach(b => b.setAttribute("aria-selected", String(b.dataset.mcpTab === tab)));
  if (!authed || !cockpitMcpConfigs || !cockpitMcpConfigs[tab]) return;
  const cfg = cockpitMcpConfigs[tab];
  if (byId("mcp-tab-note")) byId("mcp-tab-note").textContent = `${cfg.title}：${cfg.note}`;
  const payloadOut = cfg.recommended_permissions
    ? { mcpServers: cfg.mcpServers, recommended_permissions: cfg.recommended_permissions }
    : { mcpServers: cfg.mcpServers };
  if (byId("mcp-config-code")) byId("mcp-config-code").textContent = JSON.stringify(payloadOut, null, 2);
  if (byId("mcp-copy-status")) byId("mcp-copy-status").textContent = "";
}

async function openMcpModal(defaultTab) {
  toggleMcpModal(true);
  if (!cockpitMcpConfigs) {
    try {
      const config = await api("/api/v1/cockpit/mcp-config");
      if (!authed) return;
      cockpitMcpConfigs = config;
    } catch (err) {
      if (byId("mcp-tab-note")) byId("mcp-tab-note").textContent = `加载配置失败：${err.message}`;
      return;
    }
  }
  const active = getActiveCockpitModel();
  renderMcpModalTab(defaultTab || active?.client_app || "antigravity");
}

byId("open-mcp-setup-btn")?.addEventListener("click", () => void openMcpModal());
byId("cockpit-mcp-btn")?.addEventListener("click", () => void openMcpModal());
byId("close-mcp-modal-btn")?.addEventListener("click", () => toggleMcpModal(false));
byId("mcp-backdrop")?.addEventListener("click", () => toggleMcpModal(false));
document.querySelectorAll("[data-mcp-tab]").forEach(b => {
  b.addEventListener("click", () => renderMcpModalTab(b.dataset.mcpTab));
});
byId("mcp-copy-btn")?.addEventListener("click", async () => {
  const code = byId("mcp-config-code")?.textContent || "";
  const status = byId("mcp-copy-status");
  try {
    await navigator.clipboard.writeText(code);
    if (status) { status.textContent = "已复制到剪贴板！请替换 MEOW_COCKPIT_TOKEN 为本机令牌。"; status.className = "live-notice"; }
  } catch {
    if (status) { status.textContent = "浏览器限制自动复制，请手动全选上方 JSON 复制。"; status.className = "live-notice notice-warn"; }
  }
});


// ==========================================================================
// V2 Operations Overview, Projects, Team, Approvals, Settings & Confirm Guard
// ==========================================================================
let activeConfirmResolve = null;

function closeConfirmModal(accepted) {
  const modal = byId("confirm-action-modal");
  const bg = byId("confirm-action-backdrop");
  if (modal) modal.hidden = true;
  if (bg) bg.hidden = true;
  setDialogFocus(false);
  const fn = activeConfirmResolve;
  activeConfirmResolve = null;
  if (fn) fn(Boolean(accepted));
}

function requestActionConfirm({ title, badge = "需确认", okLabel = "确认执行", rows = [], warning = "" }) {
  const modal = byId("confirm-action-modal");
  const bg = byId("confirm-action-backdrop");
  if (!authed || !modal || !bg) return Promise.resolve(false);
  if (activeConfirmResolve) closeConfirmModal(false);
  if (byId("confirm-action-title")) byId("confirm-action-title").textContent = title || "确认执行操作";
  if (byId("confirm-action-badge")) byId("confirm-action-badge").textContent = badge;
  if (byId("confirm-action-ok")) byId("confirm-action-ok").textContent = okLabel;
  const dl = byId("confirm-action-details");
  if (dl) {
    const frag = [];
    for (const [k, v] of rows) {
      frag.push(el("dt", k), el("dd", String(v ?? "未知")));
    }
    dl.replaceChildren(...frag);
  }
  const warnBox = byId("confirm-action-warning");
  if (warnBox) {
    if (warning) {
      warnBox.textContent = warning;
      warnBox.hidden = false;
    } else {
      warnBox.textContent = "";
      warnBox.hidden = true;
    }
  }
  modal.hidden = false;
  bg.hidden = false;
  setDialogFocus(true, "confirm-action-cancel");
  return new Promise(resolve => {
    activeConfirmResolve = resolve;
  });
}

byId("confirm-action-ok")?.addEventListener("click", () => closeConfirmModal(true));
byId("confirm-action-cancel")?.addEventListener("click", () => closeConfirmModal(false));
byId("confirm-action-close")?.addEventListener("click", () => closeConfirmModal(false));
byId("confirm-action-backdrop")?.addEventListener("click", () => closeConfirmModal(false));
document.addEventListener("keydown", e => {
  if (e.key === "Escape" && activeConfirmResolve) closeConfirmModal(false);
});

const ORG_STATUS_META = {
  ONLINE: ["在线", "st-ok"],
  IDLE: ["在线待命", "st-ok"],
  BUSY: ["忙碌", "st-run"],
  SLEEPING: ["休眠", ""],
  OFFLINE: ["离线", ""],
  NEEDS_APPROVAL: ["等待授权", "st-warn"],
  ERROR: ["异常", "st-bad"],
};
const ORG_ONLINE_STATES = new Set(["ONLINE", "IDLE", "BUSY", "NEEDS_APPROVAL"]);

function collectOrgMembers(groups) {
  return groups.flatMap(group => [...group.members, ...collectOrgMembers(group.children)]);
}

async function loadOrgOverview() {
  if (!authed || orgLoading) return;
  orgLoading = true;
  try {
    const data = await api("/api/hub/org");
    if (authed) orgOverview = { loaded: true, error: "", members: collectOrgMembers(data.groups) };
  } catch (err) {
    if (authed) orgOverview = { loaded: false, error: err?.message || "读取组织成员失败", members: [] };
  } finally {
    orgLoading = false;
    if (authed) renderV2Pages();
  }
}

function resolveMemberSnapshot(member) {
  const active = member.mcp_binding_active === true && member.status_source === "mcp_heartbeat";
  const online = ORG_ONLINE_STATES.has(member.status);
  const [statusText, statusCls] = online && !active ? ["未核验", "st-warn"]
    : ORG_STATUS_META[member.status] || ["未知", "st-warn"];
  const pool = v1CachedPools.find(p => p.pool_id === member.pool_id);
  const poolStatus = pool && (HUMAN_POOL_STATUS[pool.effective_availability]?.[0] || pool.effective_availability);
  return {
    ...member,
    duty: [member.role, member.duties].filter(Boolean).join(" · "),
    clientLabel: CLIENT_GROUP_TITLES[member.client_kind] || member.client_kind || "未绑定",
    statusText,
    statusCls,
    isOnline: active && online,
    sessionText: member.mcp_binding_active ? member.session_id
      : member.mcp_binding_id ? `${member.session_id}（绑定已失效）` : "未绑定",
    poolText: [member.pool_id, poolStatus].filter(Boolean).join(" · ") || "未知",
    statusSource: member.status_source === "mcp_heartbeat" ? "MCP 心跳" : "暂无心跳",
    observedAt: Number.isFinite(member.status_at) ? new Date(member.status_at * 1000).toLocaleString() : "暂无",
  };
}

function buildRealProjectGroups() {
  const groups = new Map();
  const add = (key, label) => {
    const norm = (key || "未归类项目").trim() || "未归类项目";
    if (!groups.has(norm)) {
      groups.set(norm, { repoRef: norm, label: label || norm, tasks: [] });
    }
    return groups.get(norm);
  };
  for (const p of prefs.projects || []) {
    if (p.repo_ref) add(p.repo_ref, p.name);
  }
  for (const t of v1CachedTasks) {
    const key = (t.repo_ref || "").trim() || "未归类项目";
    const preset = (prefs.projects || []).find(p => p.repo_ref && p.repo_ref.toLowerCase() === key.toLowerCase());
    add(key, preset ? preset.name : key).tasks.push(t);
  }
  return Array.from(groups.values());
}

function renderOverviewDashboard() {
  byId("scope-note").hidden = v1CachedTasks.length < 50 && v1CachedEvents.length < 60;
  const status = byId("sync-status");
  const missing = [
    v1OverviewState.error && "任务与资源池",
    orgOverview.error && "组织成员",
    cockpitOverviewState.error && "客户端会话",
    bridgeSummaryState.error && "历史审批",
    quotaState.error && "订阅与钱包",
  ].filter(Boolean);
  status.hidden = !missing.length;
  const message = missing.length ? "部分数据不可用：" + missing.join("、") + "。请刷新重试。" : "";
  if (status.textContent !== message) status.textContent = message;
  const stamp = byId("ov-updated-at");
  if (stamp) {
    const ts = v1OverviewState.updatedAt;
    stamp.textContent = ts
      ? "任务更新于 " + ts.toLocaleTimeString("zh-CN", { hour12: false })
      : (v1OverviewState.error ? "任务状态未知" : "正在读取任务…");
  }

  // 1. Core KPIs — NEVER coerce unknown/unfetched to 0!
  const setKpi = (id, subId, val, sub) => {
    if (byId(id)) byId(id).textContent = String(val);
    if (byId(subId)) byId(subId).textContent = String(sub);
  };

  if (!v1OverviewState.loaded) {
    setKpi("ov-kpi-running", "ov-kpi-running-sub", "未知", v1OverviewState.error ? "暂时无法读取任务" : "尚未获取任务数据");
  } else {
    const runningCount = v1CachedTasks.filter(t => t.status === "OPEN" && !t.dispatch_frozen && t.active_attempt_id).length;
    const openCount = v1CachedTasks.filter(t => t.status === "OPEN" && !t.active_attempt_id && !t.dispatch_frozen).length;
    const verifiedCount = v1CachedTasks.filter(t => t.status === "VERIFIED").length;
    setKpi(
      "ov-kpi-running",
      "ov-kpi-running-sub",
      runningCount,
      `总计 ${v1CachedTasks.length} · 待处理 ${openCount} · 已过测 ${verifiedCount}`
    );
  }

  const v1Ok = v1OverviewState.loaded;
  const bridgeOk = bridgeSummaryState.loaded;
  const bridgeComplete = bridgeOk && bridgeSummaryState.complete;
  const v1PendingMerge = v1Ok ? v1CachedTasks.filter(t => t.status === "VERIFIED") : [];
  const bridgePending = bridgeOk
    ? bridgeSummaryState.tasks.filter(t => ["pending_owner", "waiting_leader", "review", "accepted"].includes(t.status))
    : [];
  if (!v1Ok && !bridgeOk) {
    setKpi("ov-kpi-approvals", "ov-kpi-approvals-sub", "未知", "V1 与旧桥审批来源均未就绪");
    if (byId("nav-approvals-count")) byId("nav-approvals-count").textContent = "?";
  } else if (v1Ok && bridgeComplete) {
    const totalPending = v1PendingMerge.length + bridgePending.length;
    setKpi(
      "ov-kpi-approvals",
      "ov-kpi-approvals-sub",
      totalPending,
      `待合并 ${v1PendingMerge.length} · 历史待决 ${bridgePending.length}`
    );
    if (byId("nav-approvals-count")) byId("nav-approvals-count").textContent = String(totalPending);
  } else {
    // At least one approval source failed or returned partial_failure -> NEVER show full 0!
    const knownSubtotal = (v1Ok ? v1PendingMerge.length : 0) + (bridgeOk ? bridgePending.length : 0);
    const v1Part = v1Ok ? `待合并 ${v1PendingMerge.length}` : "合并状态未知";
    const bridgePart = bridgeComplete
      ? `历史待决 ${bridgePending.length}`
      : (bridgeOk ? `旧桥部分待决 ${bridgePending.length}（数据不完整）` : "旧桥不可用（数据不完整）");
    setKpi("ov-kpi-approvals", "ov-kpi-approvals-sub", "总量未知", `${v1Part} · ${bridgePart}`);
    if (byId("nav-approvals-count")) {
      byId("nav-approvals-count").textContent = knownSubtotal > 0 ? `${knownSubtotal}+` : "?";
    }
  }

  const members = orgOverview.members.map(resolveMemberSnapshot);
  if (!orgOverview.loaded) {
    setKpi("ov-kpi-online", "ov-kpi-online-sub", "未知", orgOverview.error || "尚未读取组织成员");
    if (byId("nav-team-online")) byId("nav-team-online").textContent = "?";
  } else {
    const online = members.filter(m => m.isOnline).length;
    if (byId("nav-team-online")) byId("nav-team-online").textContent = `${online}/${members.length}`;
    const subText = online ? "基于有效绑定与 MCP 心跳" : "暂无成员在线";
    setKpi("ov-kpi-online", "ov-kpi-online-sub", `${online} / ${members.length}`, subText);
  }

  if (!v1OverviewState.loaded || !v1CachedPools.length) {
    setKpi("ov-kpi-quota", "ov-kpi-quota-sub", "未知", "未取得资源池状态");
  } else {
    const avail = v1CachedPools.filter(p => p.effective_availability === "AVAILABLE").length;
    const unknownOrBlocked = v1CachedPools.filter(p => p.effective_availability !== "AVAILABLE").length;
    const label = avail > 0 && unknownOrBlocked === 0 ? "全部可用" : avail > 0 ? "部分可用" : "暂无可用池";
    setKpi(
      "ov-kpi-quota",
      "ov-kpi-quota-sub",
      label,
      v1CachedPools.length ? `${avail} 池可用 · ${unknownOrBlocked} 池未知或受阻` : "未配置池状态"
    );
  }

  renderProjectList(byId("ov-projects-grid"), true);
  const memBox = byId("ov-members-grid");
  if (!members.length) {
    const label = orgOverview.loaded ? "暂无已注册成员" : (orgOverview.error || "正在读取组织成员");
    memBox.replaceChildren(el("p", label, "muted"));
  } else memBox.replaceChildren(...members.map(m => {
    const row = el("div", undefined, "member-row");
    const copy = el("div");
    copy.append(el("strong", m.name, "v2-member-name"), el("div", m.duty, "v2-member-duty"));
    row.append(memberMark(m), copy, el("span", m.statusText, "pill " + m.statusCls));
    return row;
  }));

  const items = [];
  function addTodo(id, title, context, badge, tone, action) {
    const li = el("li");
    const btn = actionButton(id, "v2-list-item", action);
    const left = el("span");
    left.append(el("strong", title), el("span", context, "muted"));
    btn.append(left, el("span", badge, "pill " + tone));
    li.append(btn);
    items.push(li);
  }
  const blocked = v1CachedPools.filter(p => p.effective_availability !== "AVAILABLE");
  if (blocked.length) {
    addTodo("quota", blocked.length + " 个资源池需核对",
      blocked.map(p => HUMAN_POOL_NAMES[p.pool_id] || p.pool_id).join("、"),
      "查看额度", "st-warn", () => switchWorkspaceView("quota"));
  }
  for (const t of v1PendingMerge) {
    addTodo(t.task_id, t.objective, "验证通过 · " + (t.verified_commit_sha?.slice(0, 8) || "版本未知"),
      "待批准合并", "st-rev", () => {
        selectV1Task(t);
        switchWorkspaceView("approvals");
      });
  }
  for (const t of bridgePending) {
    const [label, cls] = statusMeta(t.status);
    addTodo([t.bridge, t.task_id].join(":"), t.objective || t.task_id, t.bridge_label || "历史通道",
      label, cls, () => switchWorkspaceView("bridge"));
  }
  if (!items.length) {
    const empty = v1Ok && bridgeComplete ? "暂无待处理事项" : "数据不完整，待办总数未知";
    items.push(el("li", empty, "muted empty-state"));
  }
  updateList(byId("ov-todo-list"), items.slice(0, 5));

  const evBox = byId("ov-recent-events");
  if (evBox) {
    if (!v1OverviewState.loaded) {
      evBox.replaceChildren(el("li", "等待同步近期关键事件…", "muted"));
    } else if (!v1CachedEvents.length) {
      evBox.replaceChildren(el("li", "暂无平台任务事件记录。", "muted"));
    } else {
      evBox.replaceChildren(...v1CachedEvents.slice(-5).reverse().map(ev => {
        const li = el("li");
        const label = HUMAN_EVENT_LABELS[ev.event_type] || ev.event_type;
        const when = ev.created_at ? new Date(ev.created_at).toLocaleString("zh-CN", {
          month: "2-digit", day: "2-digit", hour: "2-digit", minute: "2-digit", hour12: false,
        }) : "时间未知";
        li.append(
          el("div", `${label}${ev.source ? ` · ${NAMES[ev.source] || ev.source}` : ""}`),
          el("div", `${when}${ev.task_id ? ` · 任务 ${ev.task_id.slice(0, 8)}` : ""}`, "muted")
        );
        return li;
      }));
    }
  }
}

function memberMark(member) {
  const mark = el("span", undefined, "member-mark");
  mark.dataset.provider = member.provider;
  const name = (member.name || "").trim();
  mark.textContent = (member.provider === "Google" ? name.split(" ").at(-1)[0] : name[0]) || "?";
  mark.setAttribute("aria-hidden", "true");
  return mark;
}

// Each segment denotes a task state, not a guessed percentage of roadmap completion.
function projectBreakdown(tasks) {
  const track = document.createElementNS("http://www.w3.org/2000/svg", "svg");
  track.setAttribute("viewBox", "0 0 " + (tasks.length || 1) + " 1");
  track.setAttribute("preserveAspectRatio", "none");
  track.setAttribute("aria-hidden", "true");
  track.classList.add("project-track");
  const labels = el("span", undefined, "project-states");
  let offset = 0;
  for (const [state, label] of [["MERGED", "已合并"], ["VERIFIED", "已验证"], ["OPEN", "待处理"], ["OTHER", "其他"]]) {
    const count = state === "OTHER" ? tasks.length - offset : tasks.filter(t => t.status === state).length;
    if (!count) continue;
    const part = document.createElementNS(track.namespaceURI, "rect");
    part.setAttribute("class", "state-" + state);
    part.setAttribute("width", String(count));
    part.setAttribute("x", String(offset));
    part.setAttribute("height", "1");
    track.append(part);
    offset += count;
    labels.append(el("span", label + " " + count, "state-" + state));
  }
  return [track, labels];
}

function renderProjectList(box, compact) {
  if (!v1OverviewState.loaded) {
    updateList(box, [el("p", "项目进展未知", "muted")]);
    return;
  }
  const groups = buildRealProjectGroups();
  const visible = compact ? groups.slice(0, 4) : groups;
  updateList(box, visible.map(group => {
    const card = actionButton(group.repoRef, "v2-proj-card", () => {
      if (compact) switchWorkspaceView("projects");
      showProjectDetail(group);
      byId("proj-detail-close")?.focus();
    });
    const top = el("span", undefined, "v2-proj-top");
    const total = group.tasks.length;
    const frozen = group.tasks.filter(t => t.dispatch_frozen).length;
    top.append(el("strong", group.label, "v2-proj-name"),
      el("span", total ? total + " 项任务" : "暂无任务", "muted"));
    card.append(top);
    if (!compact) card.append(el("span", group.repoRef, "muted"));
    if (total) card.append(...projectBreakdown(group.tasks));
    if (frozen) card.append(el("span", frozen + " 项任务已冻结", "pill st-warn"));
    return card;
  }));
}

let detailRepo = "";
function showProjectDetail(group) {
  detailRepo = group.repoRef;
  const panel = byId("proj-detail-panel");
  if (!panel) return;
  panel.hidden = false;
  if (byId("proj-detail-title")) byId("proj-detail-title").textContent = `${group.label}（${group.repoRef}）`;
  if (byId("proj-detail-meta")) byId("proj-detail-meta").textContent = `关联任务 ${group.tasks.length} 项`;
  const box = byId("proj-detail-tasks");
  if (box) {
    if (!group.tasks.length) {
      box.replaceChildren(el("p", "该项目下暂无真实任务记录。", "muted"));
    } else {
      updateList(box, group.tasks.map(t => {
        const row = actionButton(t.task_id, "task-row", () => {
          selectV1Task(t);
          switchWorkspaceView("v1");
          byId("v1-selected-detail").scrollIntoView({ block: "center" });
        });
        const [stLabel, stCls] = HUMAN_TASK_STATUS[t.status] || [t.status, ""];
        row.append(el("strong", t.objective), el("span", stLabel, "pill " + stCls));
        return row;
      }));
    }
  }
}
byId("proj-detail-close")?.addEventListener("click", () => {
  byId("proj-detail-panel").hidden = true;
  const items = byId("proj-cards-grid").querySelectorAll("button");
  [...items].find(item => item.dataset.focusKey === detailRepo)?.focus();
  detailRepo = "";
});

function renderProjectsPage() {
  renderProjectList(byId("proj-cards-grid"), false);
  if (detailRepo && v1OverviewState.loaded) {
    const group = buildRealProjectGroups().find(g => g.repoRef === detailRepo);
    if (group) showProjectDetail(group);
    else byId("proj-detail-panel").hidden = true;
  }
}

function renderTeamPage() {
  const box = byId("team-members-grid");
  if (box) {
    const members = orgOverview.members.map(resolveMemberSnapshot);
    box.replaceChildren(...(members.length ? [] : [
      el("p", orgOverview.error || (orgOverview.loaded ? "暂无已注册成员" : "正在读取组织成员"), "muted"),
    ]), ...members.map(m => {
      const card = el("article", undefined, "v2-member-card");
      const head = el("div", "", "v2-member-head");
      const tw = el("div");
      tw.append(el("div", m.name, "v2-member-name"), el("div", m.duty, "v2-member-duty"));
      head.append(memberMark(m), tw, el("span", m.statusText, `pill ${m.statusCls}`));
      const kv = el("div", "", "v2-member-kv");
      for (const [k, v] of [
        ["模型标识", m.model],
        ["服务商", m.provider],
        ["真实客户端", m.clientLabel],
        ["会话绑定", m.sessionText],
        ["额度池", m.poolText],
        ["状态来源", m.statusSource],
        ["观测时间", m.observedAt],
      ]) {
        const row = el("div");
        row.append(el("span", k), el("strong", v));
        kv.append(row);
      }
      card.append(head, kv);
      return card;
    }));
  }

  const capBox = byId("team-capabilities-grid");
  if (capBox) {
    const eps = v1CachedCapabilities?.entrypoints || {};
    const caps = [
      {
        title: "Codex CLI（codex_cli_exec）",
        badge: eps.codex_cli_exec ? "已支持" : "未知",
        desc: "本地工程执行能力（非独立 AI 成员、不建独立模型额度池）；与 ChatGPT 桌面会话严格隔离。",
      },
      {
        title: "ChatGPT 桌面会话（chatgpt_desktop_session）",
        badge: "主动唤醒待验",
        desc: "当前桌面主会话仅经 MCP 收件箱协作，不支持静默回退到 codex_cli_exec。",
      },
      {
        title: "DeepSeek Harness（headless / webhook）",
        badge: eps.deepseek_harness_headless ? "门禁受控" : "未知",
        desc: "强制接入现金池 BudgetGate，余额未知（QUOTA_UNKNOWN）时默认阻断真实派单。",
      },
      {
        title: "Antigravity + Git Worktree / MCP",
        badge: eps.antigravity_agentapi ? "已接入" : "未知",
        desc: "提供隔离工作树修改、本地确定性 Verifier 与作用域令牌通信。",
      },
    ];
    capBox.replaceChildren(...caps.map(c => {
      const card = el("article", undefined, "v2-cap-card");
      const top = el("div", "", "v2-proj-top");
      top.append(el("strong", c.title), el("span", c.badge, "pill"));
      card.append(top, el("p", c.desc, "v2-card-desc"));
      return card;
    }));
  }
}

function renderApprovalsPage() {
  const box = byId("approvals-pending-list");
  if (!box) return;
  const v1Ok = v1OverviewState.loaded;
  const bridgeComplete = bridgeSummaryState.loaded && bridgeSummaryState.complete;
  if (!v1Ok && !bridgeSummaryState.loaded) {
    box.replaceChildren(el("p", "等待同步待审批队列（当前状态未知）…", "muted"));
    return;
  }
  const cards = [];
  if (!v1Ok || !bridgeComplete) {
    const missing = [];
    if (!v1Ok) missing.push("V1 引擎");
    if (!bridgeComplete) missing.push("旧桥审批队列");
    const warn = el("div", `数据不完整：${missing.join("、")}暂不可用或部分离线，当前仅展示可用来源小计，不代表全量为 0。`, "guide-banner warn");
    cards.push(warn);
  }
  for (const t of (v1Ok ? v1CachedTasks.filter(x => x.status === "VERIFIED") : [])) {
    const card = el("article", undefined, "v2-approval-card");
    const info = el("div");
    info.append(
      el("strong", `待批准合并：${t.objective}`),
      el("div", `任务 ${t.task_id.slice(0, 8)} · Commit ${(t.verified_commit_sha || "未知").slice(0, 10)} · 证据 ${t.verified_evidence_ref || "未知"}`, "muted")
    );
    const btn = el("button", "查看合并审批", "btn-subtle btn-sm");
    btn.dataset.focusKey = t.task_id;
    btn.type = "button";
    btn.addEventListener("click", () => {
      selectV1Task(t);
      const formBox = byId("v1-owner-approval-box");
      if (formBox) { formBox.open = true; formBox.scrollIntoView({ block: "center" }); }
      byId("v1-owner-token").focus({ preventScroll: true });
    });
    card.append(info, btn);
    cards.push(card);
  }
  for (const bt of bridgeSummaryState.tasks.filter(x => ["pending_owner", "waiting_leader", "review", "accepted"].includes(x.status))) {
    const card = el("article", undefined, "v2-approval-card");
    const info = el("div");
    info.append(
      el("strong", `历史桥待决：${bt.objective || bt.task_id}`),
      el("div", `${bt.bridge_label || bt.bridge || "桥队列"} · 状态：${statusMeta(bt.status)[0]}`, "muted")
    );
    const btn = el("button", "查看历史任务", "btn-subtle btn-sm");
    btn.dataset.focusKey = [bt.bridge, bt.task_id].join(":");
    btn.type = "button";
    btn.addEventListener("click", () => switchWorkspaceView("bridge"));
    card.append(info, btn);
    cards.push(card);
  }
  if (!cards.length) {
    box.replaceChildren(el("p", "当前暂无待 Owner 审批事项。", "muted"));
  } else {
    updateList(box, cards);
  }
}

function renderSettingsPage() {
  const sessList = byId("settings-session-summary");
  if (sessList) {
    const rows = [
      ["认证状态", sessionState.authenticated ? "已建立本机同源会话" : "未登录"],
      ["当前角色", sessionState.role || "未知"],
      ["当前主题", THEME_LABELS[prefs.theme] || prefs.theme],
      ["安全策略", "普通点击仅只读浏览；派单/发消息需预览确认"],
    ];
    const frag = [];
    for (const [k, v] of rows) frag.push(el("dt", k), el("dd", v));
    sessList.replaceChildren(...frag);
  }
  const polBox = byId("settings-policy-list");
  if (polBox) {
    const activeRoute = (v1CachedProfiles?.active_route_models || []).join(", ") || "未知";
    const qaRoute = (v1CachedProfiles?.qa_route_models || []).join(", ") || "未知";
    const items = [
      ["执行路由模型", activeRoute],
      ["独立 QA 路由", qaRoute],
      ["客户端能力矩阵", v1CachedCapabilities ? `${Object.keys(v1CachedCapabilities.entrypoints || {}).length} 个已声明入口` : "未知"],
      ["自动化与通知配置", "待接入（暂未开放写入接口）"],
    ];
    polBox.replaceChildren(...items.map(([k, v]) => {
      const box = el("div", "", "v2-kv-box");
      box.append(el("span", k), el("strong", v));
      return box;
    }));
  }
}

function renderV2Pages() {
  if (!authed) return;
  renderOverviewDashboard();
  renderProjectsPage();
  renderTeamPage();
  renderApprovalsPage();
  renderSettingsPage();
}

byId("settings-logout-btn")?.addEventListener("click", async () => {
  const ok = await requestActionConfirm({
    title: "确认退出当前本机会话",
    badge: "安全退出",
    okLabel: "确认退出登录",
    rows: [["当前角色", sessionState.role || "未知"]],
    warning: "退出后需重新通过一次性引导链接解锁工作台。",
  });
  if (!ok) return;
  try {
    await api("/api/hub/session/logout", { method: "POST", body: {} });
  } catch {}
  showLocked("已主动退出本机授权会话。", "no_session");
});

let deepseekSettingsState = { configured: false, masked_key: null, source: null, pool: null };

function setDeepSeekFeedback(msg, tone = "") {
  const node = byId("v2-ds-key-feedback");
  if (!node) return;
  node.textContent = msg || "";
  node.className = "live-notice" + (tone ? ` notice-${tone}` : "");
}

function renderDeepSeekSettingsStatus(data) {
  deepseekSettingsState = {
    configured: Boolean(data?.configured),
    masked_key: data?.masked_key || null,
    source: data?.source || null,
    pool: data?.pool || null,
  };
  const badge = byId("v2-ds-key-status");
  if (badge) {
    if (deepseekSettingsState.configured) {
      const srcLabel = deepseekSettingsState.source === "env" ? "环境变量" : "本机设置";
      badge.textContent = `已配置 · ${deepseekSettingsState.masked_key || "••••"} (${srcLabel})`;
      badge.className = "pill st-ok";
    } else {
      badge.textContent = "未配置";
      badge.className = "pill st-wait";
    }
  }
}

let dsReadVersion = 0, dsExpiryTimer;
async function loadDeepSeekSettings() {
  if (!authed) return;
  const version = ++dsReadVersion;
  clearTimeout(dsExpiryTimer);
  const query = byId("v2-ds-query"), wake = byId("v2-ds-wake");
  const statement = byId("v2-ds-owner");
  statement.textContent = "";
  query.textContent = "钱包来源待核验";
  wake.textContent = "自动唤醒待检查";
  const budget = byId("v2-ds-budget");
  if (budget) budget.textContent = "钱包预算待核验";
  try {
    const data = await api("/api/v1/engine/settings/deepseek-quota");
    if (!authed || version !== dsReadVersion) return;
    const evidence = data.wallet_query || {};
    const remaining = evidence.expires_at * 1000 - Date.now();
    if (evidence.code === "CURRENT" && remaining > 0 && Number.isFinite(evidence.balance_cny)) {
      query.textContent = "当前查询密钥已核验 · 钱包余额 ¥" + evidence.balance_cny.toFixed(2) +
        (evidence.availability === "EXHAUSTED" ? " · 暂不可用" : "");
      statement.textContent = data.owner_confirmed
        ? "Owner 已声明本次钱包与登录账户一致 · 换号请手动撤销，执行身份仍待核验"
        : "Owner 尚未确认本次钱包 · 可在本机运行 scripts/deepseek_wallet.py";
      dsExpiryTimer = setTimeout(() => {
        if (version === dsReadVersion) statement.textContent = "";
        if (version === dsReadVersion) query.textContent = "余额已过期，请刷新";
      }, remaining);
    } else {
      query.textContent = ({KEY_MISSING:"尚未配置余额查询密钥", KEY_CHANGED:"密钥已变更，请重新查询余额",
        REFRESH_REQUIRED:"旧记录未绑定查询密钥，请刷新", QUOTA_EXPIRED:"余额已过期，请刷新",
        CURRENT:"余额已过期，请刷新"})[evidence.code] || "当前密钥的余额未核验，请刷新";
    }
    const reasons = {ADAPTER_MISSING:"未接入执行器", ROUTE_DISABLED:"派单开关未开启",
      CLIENT_MISSING:"未找到 Harness", BUDGET_GATE_REQUIRED:"缺少预算门禁",
      ACCOUNT_UNVERIFIED:"Harness 登录账户与查询钱包尚未核验为同一账户",
      EXECUTION_ADMISSION_REQUIRED:"受控执行器未接入"};
    wake.textContent = data.wake_blockers?.length
      ? "自动唤醒已暂停 · " + data.wake_blockers.map(code => reasons[code] || code).join("；")
      : "自动唤醒仍需派单时核验额度和授权";
    const wallet = data.wallet_budget;
    if (budget && wallet && wallet.task_cap === null && Number.isFinite(wallet.daily_cap)) {
      budget.textContent = "不设单次上限 · 每日派单预算 ¥" + wallet.daily_cap.toFixed(2) +
        "（UTC） · 按预估费用准入，实际扣费可能超过预算";
    }
    renderDeepSeekSettingsStatus(data);
  } catch (err) {
    if (authed && version === dsReadVersion) {
      renderDeepSeekSettingsStatus(null);
      query.textContent = "暂时无法核验余额来源";
      wake.textContent = "自动唤醒状态未知";
      setDeepSeekFeedback(err?.message || "读取 DeepSeek 配置失败", "err");
    }
  }
}

async function saveDeepSeekKey() {
  const input = byId("v2-ds-api-key-input");
  const rawKey = input ? input.value.trim() : "";
  if (!rawKey) {
    setDeepSeekFeedback("请先填写有效的 DEEPSEEK_API_KEY。", "warn");
    return;
  }
  setDeepSeekFeedback("正在保存并查询官方余额…");
  try {
    const res = await api("/api/v1/engine/settings/deepseek-quota", {
      method: "POST",
      body: { api_key: rawKey },
    });
    if (input) input.value = "";
    renderDeepSeekSettingsStatus(res);
    void loadDeepSeekSettings();
    const col = res?.collect || {};
    if (col.ok) {
      setDeepSeekFeedback(`已保存并同步余额：¥${col.target_total ?? "未知"} (${col.target_currency || "CNY"})`, "ok");
    } else {
      setDeepSeekFeedback(`Key 已保存，但余额采集未就绪：${col.error || col.code || "未知原因"}`, "warn");
    }
    void loadQuotaCenter();
    void loadV1Overview();
    void refresh();
  } catch (err) {
    setDeepSeekFeedback(err?.message || "保存 DeepSeek Key 失败", "err");
  }
}

byId("v2-ds-key-form")?.addEventListener("submit", async e => {
  e.preventDefault();
  await saveDeepSeekKey();
});

byId("v2-ds-key-save-btn")?.addEventListener("click", async () => {
  await saveDeepSeekKey();
});

byId("v2-ds-key-refresh-btn")?.addEventListener("click", async () => {
  setDeepSeekFeedback("正在刷新 DeepSeek 官方余额…");
  try {
    const res = await api("/api/v1/engine/settings/deepseek-quota/refresh", {
      method: "POST",
      body: {},
    });
    renderDeepSeekSettingsStatus(res);
    void loadDeepSeekSettings();
    const col = res?.collect || {};
    if (col.ok) {
      setDeepSeekFeedback(`已刷新余额：¥${col.target_total ?? "未知"} (${col.target_currency || "CNY"})`, "ok");
    } else {
      setDeepSeekFeedback(`刷新失败：${col.error || col.code || "未知原因"}`, "warn");
    }
    void loadQuotaCenter();
    void loadV1Overview();
    void refresh();
  } catch (err) {
    setDeepSeekFeedback(err?.message || "刷新 DeepSeek 余额失败", "err");
  }
});

byId("v2-ds-key-clear-btn")?.addEventListener("click", async () => {
  const ok = await requestActionConfirm({
    title: "确认清除本机已保存的 DeepSeek API Key",
    badge: "安全清理",
    okLabel: "确认清除",
    rows: [
      ["当前状态", deepseekSettingsState.configured ? `${deepseekSettingsState.masked_key} (${deepseekSettingsState.source || "settings_file"})` : "未配置"],
    ],
    warning: "清除后将删除本机设置文件中的密钥（若存在系统环境变量 DEEPSEEK_API_KEY 则会回退使用环境变量）。",
  });
  if (!ok) return;
  try {
    const res = await api("/api/v1/engine/settings/deepseek-quota", { method: "DELETE" });
    const input = byId("v2-ds-api-key-input");
    if (input) input.value = "";
    renderDeepSeekSettingsStatus(res);
    void loadDeepSeekSettings();
    setDeepSeekFeedback(res.configured ? `已清除本机保存的 Key；当前回退环境变量 ${res.masked_key}` : "已清除本机保存的 DeepSeek Key。", "ok");
    void loadQuotaCenter();
    void loadV1Overview();
    void refresh();
  } catch (err) {
    setDeepSeekFeedback(err?.message || "清除 DeepSeek Key 失败", "err");
  }
});
