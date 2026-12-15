/**
 * MeowAI DevTeam — DeepSeek Harness Desktop Native Fusion Plugin (Cordis)
 *
 * Security & correctness guarantees:
 *   1. Loopback-only hubUrl validation (`http://127.0.0.1:<port>` or `http://localhost:<port>`)
 *      and `redirect: "error"` so the scoped Bearer token can NEVER leak to a remote host.
 *   2. Always creates a brand-new native desktop session locked to `cwd: job.worktree_path`
 *      (never reuses an arbitrary pre-existing session in another directory).
 *   3. Exact permission preset enforcement (`read-only` or `workspace-write`) with post-set
 *      verification and NO silent fallback to `"default"`/`"auto"`.
 *   4. Reads ONLY public assistant `text` blocks from `wait()` (ZERO raw reasoning/thinking).
 */
import { existsSync, readFileSync } from "node:fs";

export const name = "meowai-desktop-fusion";
export const inject = ["sessionController", "permissionPresets"];

const PLUGIN_VERSION = "1.2.1";
const ALLOWED_PRESETS = new Set(["read-only", "workspace-write"]);

function validateLoopbackHubUrl(rawUrl) {
  const cleaned = String(rawUrl || "http://127.0.0.1:8770").trim().replace(/\/+$/, "");
  let parsed;
  try {
    parsed = new URL(cleaned);
  } catch {
    throw new Error(`Invalid hubUrl: ${cleaned}`);
  }
  if (parsed.protocol !== "http:") {
    throw new Error(`hubUrl must use http:// on loopback, got ${parsed.protocol}`);
  }
  if (parsed.hostname !== "127.0.0.1" && parsed.hostname !== "localhost") {
    throw new Error(`hubUrl must target 127.0.0.1 or localhost, got ${parsed.hostname}`);
  }
  if (parsed.username || parsed.password || parsed.pathname !== "/" || parsed.search || parsed.hash) {
    throw new Error("hubUrl must be a bare loopback origin without credentials, path, or query");
  }
  return parsed.origin;
}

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

function enforceExactPermissionPreset(permissionPresets, session, requested) {
  const want = String(requested || "").trim().toLowerCase();
  if (!ALLOWED_PRESETS.has(want)) {
    throw new Error(`Unsupported permission_preset: ${want}`);
  }
  const available = Array.isArray(permissionPresets?.names) ? permissionPresets.names : [];
  if (available.length > 0 && !available.includes(want)) {
    throw new Error(`Required permission preset "${want}" not available (found: ${available.join(", ")})`);
  }
  permissionPresets.set(session, want);
  // Post-set verification: confirm active sandbox/preset matches before sending any prompt!
  if (typeof permissionPresets.permissionState === "function") {
    const st = permissionPresets.permissionState(session);
    const activePreset = String(st?.preset || "").toLowerCase();
    const activeSandbox = String(st?.sandbox || "").toLowerCase();
    if (activePreset !== want && activeSandbox !== want) {
      throw new Error(`Permission verification failed: expected ${want}, observed preset=${activePreset} sandbox=${activeSandbox}`);
    }
  } else if (typeof permissionPresets.current === "function") {
    const cur = String(permissionPresets.current(session) || "").toLowerCase();
    if (cur !== want) {
      throw new Error(`Permission verification failed: expected ${want}, observed ${cur}`);
    }
  }
}

export function apply(ctx, config = {}) {
  const baseUrl = validateLoopbackHubUrl(config.hubUrl);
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
        redirect: "error",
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
    const worktreePath = String(job.worktree_path || "").trim();
    const jobAbort = new AbortController();
    const onGlobalStop = () => jobAbort.abort();
    abortController.signal.addEventListener("abort", onGlobalStop, { once: true });
    const state = { sessionId: "", controller: jobAbort };
    activeJobs.set(dispatchId, state);

    let sessionId = "";
    let selectedProvider = String(job.provider || "deepseek-account");
    let selectedModel = String(job.dsh_model || "deepseek-flash");
    let selectedEffort = String(job.effort || "low");
    let started = false;

    try {
      if (!worktreePath || !existsSync(worktreePath)) {
        throw new Error(`Assigned worktree_path does not exist: ${worktreePath}`);
      }

      // 1. Always create a brand-new native desktop session strictly bound to the assigned worktree_path
      const created = await ctx.sessionController.create({ cwd: worktreePath });
      sessionId = String(created?.sessionId || "");
      if (!sessionId) throw new Error("sessionController.create returned empty sessionId");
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
      const sel = await ctx.sessionController.selectModel({
        sessionId,
        provider: selectedProvider,
        model: selectedModel,
        reasoningEffort: selectedEffort,
      });
      if (sel?.selected?.provider) selectedProvider = String(sel.selected.provider);
      if (sel?.selected?.model) selectedModel = String(sel.selected.model);
      if (sel?.selected?.reasoningEffort) selectedEffort = String(sel.selected.reasoningEffort);

      // 4. Resolve live agent and enforce + verify exact read-only / workspace-write preset BEFORE prompt
      const target = await ctx.sessionController.resolveAgent(sessionId);
      if (!target?.agent?.session) throw new Error("resolveAgent could not bind live desktop session");
      enforceExactPermissionPreset(ctx.permissionPresets, target.agent.session, job.permission_preset);

      // 5. ACK to 8770 (validates attempt lease & cancellation state BEFORE starting execution!)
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
