/**
 * MeowAI DevTeam — DeepSeek Harness Desktop Native Fusion Plugin (Cordis)
 *
 * Runs INSIDE the user's running DeepSeek Harness Desktop process so tasks
 * dispatched by MeowAI 8770 execute directly in native desktop sessions:
 *   - 100% reuses the desktop app's existing logged-in DeepSeek account (zero separate CLI login)
 *   - Every dispatched task/rework/QA appears live in the DeepSeek Desktop sidebar (`[MeowAI] ...`)
 *   - Locked to the task's isolated Git Worktree (`cwd`) and sandbox preset (`read-only` / `workspace-write`)
 *   - Model & reasoningEffort set explicitly via `sessionController.selectModel`
 *   - Streams public assistant text back to 8770 on turn completion (ZERO raw reasoning/thinking extracted)
 *   - Authenticates strictly with the Owner-issued scoped MCP binding token read from `config.tokenFile`
 */
import { existsSync, readFileSync } from "node:fs";

export const name = "meowai-desktop-fusion";
export const inject = ["sessionController", "permissionPresets"];

const PLUGIN_VERSION = "1.2.0";

function loadBearerToken(config) {
  const tokenFile = String(config?.tokenFile || "").trim();
  if (!tokenFile || !existsSync(tokenFile)) return "";
  try {
    return readFileSync(tokenFile, "utf8").trim();
  } catch {
    return "";
  }
}

function extractPublicAssistantText(waitResult) {
  const records = waitResult?.output?.records;
  if (!Array.isArray(records) || records.length === 0) return "";
  // records are returned newest-first by SessionController.assistantOutput; collect text parts ONLY (never reasoning/thinking)
  const ordered = [...records].reverse();
  const chunks = [];
  for (const rec of ordered) {
    const msg = rec?.message || rec?.data || rec;
    const content = msg?.content;
    if (typeof content === "string" && content.trim()) {
      chunks.push(content.trim());
    } else if (Array.isArray(content)) {
      for (const part of content) {
        if (part && part.type === "text" && typeof part.text === "string" && part.text.trim()) {
          chunks.push(part.text.trim());
        }
      }
    } else if (typeof rec?.text === "string" && rec.text.trim()) {
      chunks.push(rec.text.trim());
    }
  }
  return chunks.join("\n\n").slice(0, 58000);
}

function pickPermissionPreset(permissionPresets, requested) {
  const available = Array.isArray(permissionPresets?.names) ? permissionPresets.names : [];
  const want = String(requested || "read-only").trim().toLowerCase();
  if (available.includes(want)) return want;
  if (want === "read-only") {
    for (const cand of ["read-only", "readonly", "plan"]) {
      if (available.includes(cand)) return cand;
    }
  } else {
    for (const cand of ["workspace-write", "edit", "default", "auto"]) {
      if (available.includes(cand)) return cand;
    }
  }
  return want;
}

export function apply(ctx, config = {}) {
  const baseUrl = String(config.hubUrl || "http://127.0.0.1:8770").replace(/\/+$/, "");
  const origin = baseUrl;
  const heartbeatIntervalMs = Math.max(5000, Number(config.heartbeatIntervalMs) || 15000);
  const pollWaitSeconds = Math.max(5, Math.min(25, Number(config.pollWaitSeconds) || 20));
  const abortController = new AbortController();
  const activeJobs = new Map(); // dispatch_id -> { sessionId, controller }
  let stopped = false;

  const log = (level, msg) => {
    try {
      ctx.logger?.[level]?.(`[meowai-desktop-fusion] ${msg}`);
    } catch {
      // ignore logger errors
    }
  };

  async function hubFetch(path, { method = "GET", body = undefined, timeoutMs = 30000 } = {}) {
    const token = loadBearerToken(config);
    if (!token) throw new Error("MeowAI scoped tokenFile missing or empty");
    const reqAbort = new AbortController();
    const timer = setTimeout(() => reqAbort.abort(), timeoutMs);
    const onStop = () => reqAbort.abort();
    abortController.signal.addEventListener("abort", onStop, { once: true });
    try {
      const headers = {
        Origin: origin,
        Authorization: `Bearer ${token}`,
      };
      if (body !== undefined) headers["Content-Type"] = "application/json";
      const res = await fetch(`${baseUrl}${path}`, {
        method,
        headers,
        body: body !== undefined ? JSON.stringify(body) : undefined,
        signal: reqAbort.signal,
      });
      const text = await res.text();
      let data = {};
      try {
        data = text ? JSON.parse(text) : {};
      } catch {
        data = { raw: text };
      }
      if (!res.ok) {
        const err = new Error(`HTTP ${res.status}: ${data?.detail || text.slice(0, 200)}`);
        err.status = res.status;
        throw err;
      }
      return data;
    } finally {
      clearTimeout(timer);
      abortController.signal.removeEventListener("abort", onStop);
    }
  }

  async function sendHeartbeat() {
    if (stopped) return;
    try {
      await hubFetch("/api/v1/engine/desktop/heartbeat", {
        method: "POST",
        body: {
          plugin_version: PLUGIN_VERSION,
          capabilities: [
            "create_session",
            "rename",
            "select_model",
            "permission_presets",
            "prompt",
            "wait",
            "cancel",
          ],
          active_sessions: [...activeJobs.values()].map((j) => j.sessionId).filter(Boolean),
        },
        timeoutMs: 8000,
      });
    } catch (err) {
      log("debug", `heartbeat skipped: ${err?.message || err}`);
    }
  }

  async function runDesktopJob(job) {
    const dispatchId = String(job.dispatch_id || "");
    if (!dispatchId || activeJobs.has(dispatchId)) return;
    const jobAbort = new AbortController();
    const onGlobalStop = () => jobAbort.abort();
    abortController.signal.addEventListener("abort", onGlobalStop, { once: true });
    const state = { sessionId: "", controller: jobAbort };
    activeJobs.set(dispatchId, state);

    let sessionId = String(job.resume_session_id || "").trim();
    let selectedProvider = String(job.provider || "deepseek-account");
    let selectedModel = String(job.dsh_model || "deepseek-flash");
    let selectedEffort = String(job.effort || "low");
    let started = false;

    try {
      // 1. Create (or reuse) a native session inside the running DeepSeek Harness Desktop UI
      if (!sessionId) {
        const created = await ctx.sessionController.create({
          cwd: String(job.worktree_path || ""),
        });
        sessionId = String(created?.sessionId || "");
        if (!sessionId) throw new Error("sessionController.create returned empty sessionId");
      }
      state.sessionId = sessionId;

      // 2. Give it a crisp visible title in the DeepSeek Desktop sidebar
      if (job.title) {
        try {
          await ctx.sessionController.rename({ sessionId, title: String(job.title).slice(0, 120) });
        } catch (err) {
          log("warn", `rename failed for ${sessionId}: ${err?.message || err}`);
        }
      }

      // 3. Explicitly select model & reasoningEffort for this session
      try {
        const sel = await ctx.sessionController.selectModel({
          sessionId,
          provider: selectedProvider,
          model: selectedModel,
          reasoningEffort: selectedEffort,
        });
        if (sel?.selected?.provider) selectedProvider = String(sel.selected.provider);
        if (sel?.selected?.model) selectedModel = String(sel.selected.model);
        if (sel?.selected?.reasoningEffort) selectedEffort = String(sel.selected.reasoningEffort);
      } catch (err) {
        throw new Error(`selectModel failed (${selectedProvider}/${selectedModel}/${selectedEffort}): ${err?.message || err}`);
      }

      // 4. Enforce read-only / workspace-write sandbox preset on the live desktop session
      const target = await ctx.sessionController.resolveAgent(sessionId);
      if (!target?.agent?.session) throw new Error("resolveAgent could not bind live desktop session");
      const preset = pickPermissionPreset(ctx.permissionPresets, job.permission_preset);
      ctx.permissionPresets.set(target.agent.session, preset);

      // 5. ACK to 8770 so the workbench immediately binds & displays this native desktop session ID
      await hubFetch("/api/v1/engine/desktop/ack", {
        method: "POST",
        body: {
          dispatch_id: dispatchId,
          external_session_id: sessionId,
          selected_provider: selectedProvider,
          selected_model: selectedModel,
          selected_effort: selectedEffort,
        },
        timeoutMs: 10000,
      });

      // 6. Send prompt into the live desktop session (streams visibly inside DeepSeek Desktop!)
      const receipt = await ctx.sessionController.prompt(
        {
          sessionId,
          requestId: dispatchId,
          mode: "queue",
          content: [{ type: "text", text: String(job.prompt || "") }],
        },
        jobAbort.signal,
      );
      if (receipt?.accepted !== true) {
        throw new Error("sessionController.prompt was not accepted");
      }
      started = true;

      // 7. Await turn completion natively via sessionController.wait
      const timeoutMs = Math.max(30_000, Math.min(3_600_000, Number(job.timeout_ms) || 600_000));
      const waitRes = await ctx.sessionController.wait(
        { sessionId, timeoutMs, maxMessages: 30 },
        jobAbort.signal,
      );
      const finalMessage = extractPublicAssistantText(waitRes);
      const reason = String(waitRes?.reason || "idle");
      const outcome = reason === "idle" ? "COMPLETED" : "FAILED";
      const errorDetail =
        reason === "idle"
          ? ""
          : `desktop session stopped with reason=${reason} (requires user attention or timed out)`;

      await hubFetch("/api/v1/engine/desktop/complete", {
        method: "POST",
        body: {
          dispatch_id: dispatchId,
          external_session_id: sessionId,
          outcome,
          final_message: finalMessage,
          error_detail: errorDetail,
          selected_provider: selectedProvider,
          selected_model: selectedModel,
          selected_effort: selectedEffort,
        },
        timeoutMs: 20000,
      });
    } catch (err) {
      const outcome = jobAbort.signal.aborted
        ? "CANCELLED"
        : started
          ? "FAILED"
          : "FAILED_NOT_STARTED";
      const detail = String(err?.message || err || "unknown desktop fusion error").slice(0, 800);
      log("warn", `job ${dispatchId} ended (${outcome}): ${detail}`);
      try {
        await hubFetch("/api/v1/engine/desktop/complete", {
          method: "POST",
          body: {
            dispatch_id: dispatchId,
            external_session_id: sessionId,
            outcome,
            final_message: "",
            error_detail: detail,
            selected_provider: selectedProvider,
            selected_model: selectedModel,
            selected_effort: selectedEffort,
          },
          timeoutMs: 15000,
        });
      } catch (reportErr) {
        log("warn", `failed to report completion for ${dispatchId}: ${reportErr?.message || reportErr}`);
      }
    } finally {
      abortController.signal.removeEventListener("abort", onGlobalStop);
      activeJobs.delete(dispatchId);
    }
  }

  async function pollLoop() {
    while (!stopped) {
      try {
        const data = await hubFetch(`/api/v1/engine/desktop/queue?wait_seconds=${pollWaitSeconds}`, {
          method: "GET",
          timeoutMs: (pollWaitSeconds + 10) * 1000,
        });
        const cancels = Array.isArray(data?.cancels) ? data.cancels : [];
        for (const c of cancels) {
          const sid = String(c?.session_id || "").trim();
          const did = String(c?.dispatch_id || "").trim();
          const active = activeJobs.get(did);
          if (active) active.controller.abort();
          if (sid) {
            ctx.sessionController.cancel({ sessionId: sid }).catch(() => {});
          }
        }
        const jobs = Array.isArray(data?.jobs) ? data.jobs : [];
        for (const job of jobs) {
          void runDesktopJob(job);
        }
      } catch (err) {
        if (stopped) break;
        log("debug", `queue poll retry: ${err?.message || err}`);
        await new Promise((r) => setTimeout(r, 3000));
      }
    }
  }

  void sendHeartbeat();
  const hbTimer = setInterval(() => void sendHeartbeat(), heartbeatIntervalMs);
  void pollLoop();

  ctx.effect(() => () => {
    stopped = true;
    clearInterval(hbTimer);
    abortController.abort();
  });
}
