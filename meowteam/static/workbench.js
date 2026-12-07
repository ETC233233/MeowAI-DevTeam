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
  if (chip) chip.className = `status-chip ${cls}`;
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
  authed = false;
  csrfToken = "";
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
}

function showReady(info) {
  authed = true;
  if (typeof info?.csrf_token === "string") csrfToken = info.csrf_token;
  else if (typeof info?.csrf === "string") csrfToken = info.csrf;
  setConnStatus("本机已连接", "st-ok");
  if (byId("unlock-card")) byId("unlock-card").hidden = true;
  if (byId("workbench")) byId("workbench").hidden = false;
  void loadQuotaCenter();
  void loadV1Overview();
  void loadCockpitOverview();
  startCockpitStream();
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
      const when = g.checked_at ? " · " + new Date(g.checked_at).toLocaleString("zh-CN", { timeZone: "Asia/Shanghai", hour12: false }) : "";
      card.append(
        el("h3", g.title),
        el("p", g.provider + " · " + g.plan, "muted"),
        el("p", g.models, "muted"),
        el("p", state, "quota-state"),
        dl,
        el("p", g.source + when, "muted")
      );
      return card;
    }));
    status.textContent = "已读取本机记录。刷新按钮不会登录厂商或消耗模型额度。";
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
  if (!banner) return;
  const errs = Array.isArray(data.errors) ? data.errors : [];
  if (!data.partial_failure && !errs.length) {
    banner.hidden = true;
    banner.replaceChildren();
    return;
  }
  const msgs = errs.map(e => typeof e === "string" ? e : `${e.bridge || "队列"}: ${e.detail || e.error || "离线"}`);
  banner.replaceChildren(
    el("strong", "提示：部分旧桥通道当前离线（V1 主任务中心不受影响）："),
    el("p", msgs.join(" · ") || "请检查本机对应桥服务状态。", "muted"),
  );
  banner.hidden = false;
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
byId("refresh")?.addEventListener("click", refresh);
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
  paper: "暖纸",
  obsidian: "暗夜",
  midnight: "午夜",
};
const THEME_CYCLE = ["porcelain", "paper", "obsidian", "midnight"];

const DEFAULT_PREFS = {
  brandName: "MeowAI 工作室",
  greeting: "今天想让 AI 帮你完成什么？",
  theme: "porcelain",
  accent: "indigo",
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
      name: "MeowLauncher 启动器",
      repo_ref: "meowlauncher",
      base_sha: "f67848a32570bacb8d6dc8549d58ae4ce5ed3a84",
      verify_cmd_id: "test_resource_filters",
    },
    {
      id: "meowai-platform",
      name: "MeowAI 团队平台",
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
let v1ActiveView = "v1";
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
  gemini: "Gemini 订阅池（Neon / Hydrogen）",
  work_codex: "OpenAI 订阅池（Sol / Astra）",
  deepseek: "DeepSeek 按量钱包",
  claude: "Claude 订阅池（本周暂停）",
};

const HUMAN_POOL_STATUS = {
  AVAILABLE: ["额度充足", "st-ok"],
  LOW: ["额度偏低", "st-warn"],
  COOLDOWN: ["限流冷却中", "st-bad"],
  EXHAUSTED: ["额度已用完", "st-bad"],
  UNKNOWN: ["未同步额度", "st-warn"],
};

const HUMAN_EVENT_LABELS = {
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
  if (byId("left-rail")) byId("left-rail").hidden = !prefs.showLeft;
  if (byId("right-rail")) byId("right-rail").hidden = !prefs.showRight;
  if (byId("v1-ops-panel")) byId("v1-ops-panel").hidden = !prefs.showOps;

  const shell = byId("workbench");
  if (shell) shell.classList.toggle("hide-left", !prefs.showLeft);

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
function toggleDrawer(open) {
  if (byId("customize-drawer")) byId("customize-drawer").hidden = !open;
  if (byId("customizer-backdrop")) byId("customizer-backdrop").hidden = !open;
}

function toggleCmdPalette(open) {
  const dlg = byId("cmd-dialog");
  const bg = byId("cmd-backdrop");
  if (!dlg || !bg) return;
  dlg.hidden = !open;
  bg.hidden = !open;
  if (open) {
    const inp = byId("cmd-input");
    if (inp) { inp.value = ""; inp.focus(); }
    renderCmdResults("");
  }
}

function buildCmdItems() {
  const items = [
    { cat: "主题", label: "切换主题：瓷白极简", run: () => { prefs.theme = "porcelain"; savePrefs(); applyPrefs(); } },
    { cat: "主题", label: "切换主题：暖纸阅读", run: () => { prefs.theme = "paper"; savePrefs(); applyPrefs(); } },
    { cat: "主题", label: "切换主题：深邃暗夜", run: () => { prefs.theme = "obsidian"; savePrefs(); applyPrefs(); } },
    { cat: "主题", label: "切换主题：星海午夜", run: () => { prefs.theme = "midnight"; savePrefs(); applyPrefs(); } },
    { cat: "布局", label: "布局模式：专注极简（隐藏侧栏）", run: () => { prefs.layout = "focus"; savePrefs(); applyPrefs(); } },
    { cat: "布局", label: "布局模式：标准双栏（默认推荐）", run: () => { prefs.layout = "balanced"; savePrefs(); applyPrefs(); } },
    { cat: "布局", label: "布局模式：全景三栏（监控视角）", run: () => { prefs.layout = "studio"; savePrefs(); applyPrefs(); } },
    { cat: "界面", label: "打开界面工坊（自定义配色、模块、项目）", run: () => toggleDrawer(true) },
    { cat: "导航", label: "前往：AI 会话舱（多模型原生交互）", run: () => switchWorkspaceView("cockpit") },
    { cat: "导航", label: "前往：任务中心", run: () => switchWorkspaceView("v1") },
    { cat: "导航", label: "前往：套餐与额度总览", run: () => switchWorkspaceView("quota") },
    { cat: "导航", label: "前往：历史双桥队列", run: () => switchWorkspaceView("bridge") },
    { cat: "MCP", label: "打开 MCP / 插件接入配置向导", run: () => openMcpModal("chatgpt") },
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
  if ((e.ctrlKey || e.metaKey) && e.key.toLowerCase() === "k") {
    e.preventDefault();
    const isOpen = !byId("cmd-dialog")?.hidden;
    toggleCmdPalette(!isOpen);
  } else if (e.key === "Escape") {
    toggleCmdPalette(false);
    toggleDrawer(false);
    toggleMcpModal(false);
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

function switchWorkspaceView(view) {
  v1ActiveView = view;
  const views = {
    cockpit: byId("view-cockpit"),
    v1: byId("v1-tasks-panel"),
    bridge: byId("view-bridge"),
    quota: byId("view-quota"),
  };
  Object.entries(views).forEach(([k, node]) => {
    if (node) node.hidden = k !== view;
  });
  document.querySelectorAll("[data-view]").forEach(btn => {
    btn.setAttribute("aria-selected", String(btn.dataset.view === view));
  });
  if (view === "cockpit") {
    void loadCockpitOverview();
    void loadCockpitMessages();
  }
  if (view === "quota") loadQuotaCenter();
  if (view === "bridge") refresh();
  if (view === "v1") loadV1Overview();
}

document.querySelectorAll("[data-view]").forEach(btn => {
  btn.addEventListener("click", () => switchWorkspaceView(btn.dataset.view));
});

function v1Notice(msg, tone = "") {
  const node = byId("v1-notice");
  if (!node) return;
  node.textContent = msg || "";
  node.className = "live-notice" + (tone ? ` notice-${tone}` : "");
}

async function loadV1Overview() {
  if (!authed) return;
  try {
    const data = await api("/api/v1/engine/overview");
    v1CachedTasks = data.tasks || [];
    v1CachedPools = data.pools || [];
    renderV1Kpis(v1CachedTasks, v1CachedPools);
    renderV1Tasks(v1CachedTasks);
    renderV1Pools(v1CachedPools, data.overrides || []);
    renderV1Events(data.events || []);
    if (v1SelectedTaskId) {
      const found = v1CachedTasks.find(t => t.task_id === v1SelectedTaskId);
      if (found) renderV1Selected(found);
    } else if (v1CachedTasks.length) {
      selectV1Task(v1CachedTasks[0]);
    }
  } catch (err) {
    v1Notice(`读取任务状态失败：${err.message}`, "err");
  }
}

function renderV1Kpis(tasks, pools) {
  const setTxt = (id, v) => { const n = byId(id); if (n) n.textContent = String(v); };
  setTxt("kpi-total", tasks.length);
  setTxt("nav-v1-count", tasks.length);
  setTxt("kpi-open", tasks.filter(t => t.status === "OPEN").length);
  setTxt("kpi-verified", tasks.filter(t => t.status === "VERIFIED" || t.status === "MERGED").length);
  const gem = pools.find(p => p.pool_id === "gemini");
  setTxt("kpi-slot", gem ? `${Math.max(0, gem.max_slots - gem.in_use_slots)}/${gem.max_slots}` : "1/1");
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
  if (byId("v1-sel-title")) byId("v1-sel-title").textContent = task.objective;
  const [stLabel, stCls] = HUMAN_TASK_STATUS[task.status] || [task.status, "", "dot-idle"];
  const pill = byId("v1-sel-status");
  if (pill) {
    pill.textContent = task.dispatch_frozen ? `${stLabel} · 已冻结` : stLabel;
    pill.className = `pill ${stCls}`;
  }

  const order = ["OPEN", "SUBMITTED", "VERIFIED", "MERGED"];
  const currentIdx = task.status === "MERGED" ? 3 : task.status === "VERIFIED" ? 2 : task.active_attempt_id ? 1 : 0;
  document.querySelectorAll("#v1-sel-stepper .step-node").forEach(node => {
    const idx = order.indexOf(node.dataset.step);
    node.className = "step-node" + (idx < currentIdx ? " done" : idx === currentIdx ? " active" : "");
  });

  const hint = byId("v1-next-step-hint");
  const gem = v1CachedPools.find(p => p.pool_id === "gemini");
  const gemUnknown = !gem || gem.effective_availability === "UNKNOWN";
  if (hint) {
    if (task.dispatch_frozen) {
      hint.className = "guide-banner warn";
      hint.replaceChildren(el("span", "这是一条已冻结的历史任务，系统已自动锁住，不会误派给 AI。"));
    } else if (task.status === "MERGED") {
      hint.className = "guide-banner ok";
      hint.replaceChildren(el("span", "自动测试与负责人合并均已完成，这张任务已经收尾。"));
    } else if (task.status === "VERIFIED") {
      hint.className = "guide-banner ok";
      const openBtn = el("button", "展开批准合并", "btn-subtle btn-sm");
      openBtn.type = "button";
      openBtn.addEventListener("click", () => {
        if (prefs.layout === "focus") { prefs.layout = "balanced"; savePrefs(); applyPrefs(); }
        const boxAppr = byId("v1-owner-approval-box");
        if (boxAppr) { boxAppr.open = true; boxAppr.scrollIntoView({ behavior: "smooth", block: "center" }); }
        byId("v1-owner-token")?.focus();
      });
      hint.replaceChildren(el("span", "自动测试已经全部通过！你可以展开「负责人批准合并」完成最终确认。"), openBtn);
    } else if (task.active_attempt_id) {
      hint.className = "guide-banner";
      hint.replaceChildren(el("span", "AI 助手正在隔离工位中处理这张任务，完成后会自动运行测试。"));
    } else if (gemUnknown) {
      hint.className = "guide-banner warn";
      const ovBtn = el("button", "去临时放行一次", "btn-subtle btn-sm");
      ovBtn.type = "button";
      ovBtn.addEventListener("click", () => {
        if (prefs.layout === "focus") { prefs.layout = "balanced"; savePrefs(); applyPrefs(); }
        const ovBox = byId("v1-override-box");
        if (ovBox) { ovBox.open = true; ovBox.scrollIntoView({ behavior: "smooth", block: "center" }); }
        byId("v1-ov-reason")?.focus();
      });
      hint.replaceChildren(el("span", "当前 Gemini 额度尚未同步，系统出于安全已拦下自动派单。若你确认有额度，可点右侧临时放行一次。"), ovBtn);
    } else {
      hint.className = "guide-banner";
      hint.replaceChildren(el("span", "额度正常、工位空闲，点击右上角「让 AI 开始做」即可立即启动。"));
    }
  }

  const meta = byId("v1-sel-meta");
  if (meta) {
    const rows = [
      ["所属项目", task.repo_ref || "未指定"],
      ["自动测试项", task.verify_cmd_id || "未指定"],
      ["当前进度", task.verified_commit_sha ? "已拿到测试通过证据" : (task.active_attempt_id ? "AI 执行中" : "等待启动")],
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

  const dispBtn = byId("v1-sel-dispatch-btn");
  if (dispBtn) {
    dispBtn.disabled = task.status !== "OPEN" || Boolean(task.dispatch_frozen) || Boolean(task.active_attempt_id);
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

  box.replaceChildren(...filtered.slice(0, 25).map(t => {
    const [stLabel, stCls, dotCls] = HUMAN_TASK_STATUS[t.status] || [t.status, "", "dot-idle"];
    const row = el("div", "", "task-row" + (t.task_id === v1SelectedTaskId ? " selected" : ""));
    row.setAttribute("role", "listitem");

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
    row.addEventListener("click", () => selectV1Task(t));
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

    const slotText = p.max_slots === 0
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
    return li;
  }));
}

async function v1OwnerPost(path, body) {
  const token = (byId("v1-owner-token")?.value || "").trim();
  if (!token) throw new Error("请先在「负责人批准合并」中填入负责人密钥（Owner Token）");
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
  if (v1ActiveView === "bridge") refresh();
  if (v1ActiveView === "quota") loadQuotaCenter();
});

byId("v1-create-form")?.addEventListener("submit", async e => {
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
    byId("v1-objective").value = "";
    v1SelectedTaskId = created.task_id;
    v1Notice(`已发布任务：${created.objective}`);
    await loadV1Overview();
  } catch (err) {
    v1Notice(`发布失败：${err.message}`, "err");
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
    v1Notice(`已派发给 Gemini Neon 执行（${res.outcome}）。`);
    await loadV1Overview();
  } catch (err) {
    v1Notice(`暂未启动：${err.message}`, "warn");
    await loadV1Overview();
  }
});

byId("v1-override-form")?.addEventListener("submit", async e => {
  e.preventDefault();
  try {
    const rec = await v1OwnerPost("/api/v1/engine/overrides", {
      task_id: byId("v1-ov-task-id").value.trim(),
      pool_id: byId("v1-ov-pool-id").value.trim(),
      account_ref: byId("v1-ov-account").value.trim(),
      reason: byId("v1-ov-reason").value.trim(),
    });
    v1Notice(`临时放行已生效（编号 ${rec.override_id.slice(0, 8)}），现在可点击「让 AI 开始做」。`);
    await loadV1Overview();
  } catch (err) {
    v1Notice(`临时放行未通过：${err.message}`, "err");
  }
});

byId("v1-merge-form")?.addEventListener("submit", async e => {
  e.preventDefault();
  try {
    const tid = byId("v1-merge-task-id").value.trim();
    await v1OwnerPost(`/api/v1/engine/tasks/${encodeURIComponent(tid)}/approve-merge`, {
      attempt_id: byId("v1-merge-attempt-id").value.trim(),
      commit_sha: byId("v1-merge-commit-sha").value.trim(),
      evidence_ref: byId("v1-merge-evidence-ref").value.trim(),
      merged_sha: byId("v1-merge-sha").value.trim(),
      reason: byId("v1-merge-reason").value.trim(),
    });
    v1Notice("已批准合并，任务状态更新为「已完成合并」。");
    await loadV1Overview();
  } catch (err) {
    v1Notice(`无法批准合并：${err.message}`, "err");
  }
});

byId("v1-reconcile-btn")?.addEventListener("click", async () => {
  try {
    const res = await api("/api/v1/engine/reconcile-timeouts", { method: "POST", body: {} });
    const cnt = (res.reconciling || []).length;
    v1Notice(cnt ? `发现 ${cnt} 个超时任务，已转入核对状态。` : "检查完成，没有卡住的任务。");
    await loadV1Overview();
  } catch (err) {
    v1Notice(`检查失败：${err.message}`, "err");
  }
});

applyPrefs();
setTimeout(() => { if (authed) loadV1Overview(); }, 350);
setInterval(() => { if (authed) loadV1Overview(); }, 5000);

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

async function loadCockpitOverview() {
  if (!authed) return;
  try {
    const data = await api("/api/v1/cockpit/overview");
    cockpitModels = data.models || [];
    cockpitSelectedSessions = data.selected_sessions || [];
    const onlineCount = cockpitModels.filter(m => !["OFFLINE", "PAUSED"].includes(m.live_status)).length;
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
  } catch (err) {
    cockpitNotice(`读取会话舱状态失败：${err.message}`, "err");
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
      const [stText, stCls, dotCls] = COCKPIT_STATUS_META[m.live_status] || [m.live_status, "", "dot-idle"];
      const btn = el("button", undefined, "cockpit-model-item" + (m.model_id === cockpitActiveModelId ? " active" : ""));
      btn.type = "button";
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
  box.replaceChildren(...sections);
}

let cockpitLastEventSource = "";
let cockpitLastUpdated = "";
let cockpitDecompressionMissing = false;
let cockpitDecompressionNotice = "";

function renderCockpitHeader() {
  const m = getActiveCockpitModel();
  if (!m) return;
  const [stText, stCls] = COCKPIT_STATUS_META[m.live_status] || [m.live_status, ""];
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
        ? `输入回复内容，将直接发回 ${cockpitReplyContext.reply_target.display_name} 原会话（Ctrl+Enter 发送）…`
        : `向 ${m.display_name} 发送消息或追问，Ctrl+Enter 立即发送…`;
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
  try {
    const qs = new URLSearchParams({ model_id: cockpitActiveModelId });
    if (cockpitActiveConvId) qs.set("conversation_id", cockpitActiveConvId);
    const data = await api(`/api/v1/cockpit/messages?${qs.toString()}`);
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
      if (v1ActiveView === "cockpit") void loadCockpitMessages();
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
  if (!m || !input) return;
  const text = input.value.trim();
  if (!text) return;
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
}

function renderMcpModalTab(tab) {
  cockpitMcpTab = tab;
  document.querySelectorAll("[data-mcp-tab]").forEach(b => b.setAttribute("aria-selected", String(b.dataset.mcpTab === tab)));
  if (!cockpitMcpConfigs || !cockpitMcpConfigs[tab]) return;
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
      cockpitMcpConfigs = await api("/api/v1/cockpit/mcp-config");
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
