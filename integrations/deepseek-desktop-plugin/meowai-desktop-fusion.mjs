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
import { setTimeout as delay } from "node:timers/promises";
import { ReceiptJournal } from "./receipt-journal.mjs";

export const name = "meowai-desktop-fusion";
export const inject = ["sessionController", "permissionPresets"];

const PLUGIN_VERSION = "1.4.0";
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
    // wait() is the public assistant-output API; defend against any
    // accidentally included role/type metadata before retaining text.
    if (msg?.role && msg.role !== "assistant") continue;
    if (typeof rec?.type === "string" && /reasoning|thinking|user|system|tool/i.test(rec.type)) continue;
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
  const journal = new ReceiptJournal(String(config.tokenFile || "").trim(), origin, loadBearerToken(config));
  let hbTimer;
  function releaseWhenStopped() {
    if (stopped && activeJobs.size === 0) {
      try { journal.close(); } catch { /* fail closed; a process restart may recover */ }
    }
  }
  function stopPlugin() {
    if (stopped) return;
    stopped = true;
    clearInterval(hbTimer);
    for (const state of activeJobs.values()) requestNativeCancel(state);
    abortController.abort();
    releaseWhenStopped();
  }
  function persist(state, fields) {
    if (stopped) throw new Error("Plugin stopped");
    const next = { ...state.record, ...fields };
    try { journal.save(next); }
    catch (error) { stopPlugin(); throw error; }
    state.record = next;
  }
  function done(state) {
    // Drop public output from the journal only after the Hub's terminal
    // acknowledgement. The retained tombstone forbids stale re-delivery.
    const next = { dispatch_id: state.record.dispatch_id, phase: "DONE" };
    try { journal.save(next); }
    catch (error) { stopPlugin(); throw error; }
    state.record = next;
  }

  const log = (level, msg) => {
    try {
      ctx.logger?.[level]?.(`[meowai-desktop-fusion] ${msg}`);
    } catch {
      // ignore logger errors
    }
  };

  async function hubFetch(path, { method = "GET", body = undefined, timeoutMs = 30000 } = {}) {
    const token = loadBearerToken(config);
    if (!journal.matches(token)) {
      stopPlugin();
      throw new Error("Desktop journal scope changed; operator reconciliation required");
    }
    if (stopped) throw new Error("Plugin stopped");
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
        err.code = data?.code;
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
            "durable_receipts",
            "prompt_acceptance",
          ],
          active_sessions: [...activeJobs.values()].map((j) => j.sessionId).filter(Boolean),
        },
        timeoutMs: 8000,
      });
    } catch (err) {
      log("debug", `heartbeat skipped: ${err?.message || err}`);
    }
  }

  // A result is immutable once observed. Network failures must not turn a lost
  // acknowledgement into a second, contradictory terminal outcome.
  async function deliverReceipt(state) {
    const body = state.record.receipt;
    let backoff = 500;
    while (!stopped) {
      try {
        const reply = await hubFetch("/api/v1/engine/desktop/complete", { method: "POST", body, timeoutMs: 20000 });
        // HTTP 200 with ok:false is a valid terminal task failure in this
        // API; malformed HTTP responses are not acknowledgement.
        if (typeof reply?.ok !== "boolean") throw new Error("Missing completion acknowledgement");
        if (!stopped) done(state);
        return;
      } catch (err) {
        if (stopped) return;
        const retry = !err.status || err.status === 429 || err.status >= 500 ||
          (err.status === 409 && (["COST_EVIDENCE_MISSING", "BUDGET_SETTLEMENT_PENDING",
            "COMPLETION_IN_FLIGHT"].includes(err.code) ||
            // The server may fail to record genuine stop evidence transiently.
            // Never retry an unconfirmed (legacy / not-started) stop as proof.
            (body.native_stop_confirmed === true && err.code === "STOP_CONFIRMATION_REQUIRED")));
        log("warn", `completion ${retry ? "pending" : "rejected"} for ${body.dispatch_id}: ${err.message}`);
        if (!retry) return;
        await delay(backoff, undefined, { signal: abortController.signal }).catch(() => {});
        backoff = Math.min(backoff * 2, 30000);
      }
    }
  }

  // The return from native cancel acknowledges delivery, not quiescence.
  // Do not block observation if the cancellation RPC itself loses its reply.
  function requestNativeCancel(state) {
    if (!state.sessionId || !state.promptAttempted || state.finalized || state.cancelling) return;
    state.cancelling = true;
    void Promise.resolve().then(() => ctx.sessionController.cancel({ sessionId: state.sessionId }))
      .catch(err => log("warn", `native cancel unconfirmed for ${state.sessionId}: ${err?.message || err}`))
      .finally(() => { state.cancelling = false; });
  }

  function observedIdle(result, sid) {
    // sessionController.wait is scoped by its request's sessionId. Never
    // infer quiescence from an absent reason, a timeout or an aborted observer.
    return result?.reason === "idle" && result.state?.running !== true &&
      (result.sessionId === undefined || result.sessionId === sid) &&
      (result.state?.sessionId === undefined || result.state.sessionId === sid) && result.state?.active !== false;
  }

  async function observeAfterStop(state, recovered = false) {
    let backoff = 500;
    while (!stopped) {
      requestNativeCancel(state);
      try {
        const evidence = await ctx.sessionController.wait(
          { sessionId: state.sessionId, timeoutMs: 10000, maxMessages: 1 }, abortController.signal,
        );
        // Harness wait may report idle from detached/cold history. That
        // cannot prove that an interrupted native execution actually stopped.
        if (!stopped && observedIdle(evidence, state.sessionId) &&
            (!recovered || (evidence.state?.active === true && evidence.state?.running === false))) return true;
      } catch (err) {
        if (!stopped) log("debug", `awaiting native stop for ${state.sessionId}: ${err?.message || err}`);
      }
      await delay(backoff, undefined, { signal: abortController.signal }).catch(() => {});
      backoff = Math.min(backoff * 2, 10000);
    }
    return false;
  }

  function newState(record) {
    const state = { record, sessionId: record.ack?.external_session_id || "", controller: new AbortController(),
      promptAttempted: ["PROMPT_INTENT", "ACCEPTED"].includes(record.phase),
      cancelling: false, finalized: record.phase === "RECEIPT" };
    state.onGlobalStop = () => state.controller.abort();
    abortController.signal.addEventListener("abort", state.onGlobalStop, { once: true });
    if (record.cancelled) state.controller.abort();
    activeJobs.set(record.dispatch_id, state);
    return state;
  }
  function finishState(state) {
    abortController.signal.removeEventListener("abort", state.onGlobalStop);
    activeJobs.delete(state.record.dispatch_id);
    releaseWhenStopped();
  }
  async function reportAccepted(state) {
    if (!state.record.accepted || stopped) return;
    try {
      await hubFetch("/api/v1/engine/desktop/accepted", { method: "POST", timeoutMs: 8000,
        body: { dispatch_id: state.record.dispatch_id, external_session_id: state.sessionId } });
    } catch {
      // Best effort: the durable accepted bit remains available on restart.
      // Neither this endpoint nor any recovery ACK can authorize a prompt.
      log("warn", `acceptance report pending for ${state.record.dispatch_id}`);
    }
  }
  async function sealAndDeliver(state, result) {
    if (stopped) return;
    const ack = state.record.ack || {
      dispatch_id: state.record.dispatch_id, external_session_id: "",
      selected_provider: "", selected_model: "", selected_effort: "",
    };
    // Never retain raw exception strings or request data. The only result
    // text is the provider's existing public assistant output. Do not
    // persist the bearer token even if an assistant happens to echo it.
    if (typeof result.final_message === "string") {
      result = { ...result, final_message: result.final_message.split(journal.token).join("[redacted]") };
    }
    persist(state, { phase: "RECEIPT", receipt: { ...ack, ...result } });
    state.finalized = true;
    await deliverReceipt(state);
  }

  async function recoverAck(state) {
    let backoff = 500;
    while (!stopped) {
      try {
        const reply = await hubFetch("/api/v1/engine/desktop/ack", { method: "POST",
          body: { ...state.record.ack, recovery_only: true }, timeoutMs: 10000 });
        if (reply?.status !== "IDEMPOTENT" || reply?.launch_allowed !== false ||
            reply?.external_session_id !== state.sessionId || reply?.dispatch_id !== state.record.dispatch_id) {
          log("warn", "ACK recovery response did not confirm the original binding");
          return "unknown";
        }
        persist(state, { phase: "ACKED" });
        return "bound";
      } catch (err) {
        if (stopped) return "unknown";
        if (err?.status === 409 && err.code === "ACK_NOT_BOUND") return "unbound";
        if (err?.status && err.status !== 429 && err.status < 500) {
          log("warn", "ACK recovery rejected; retain execution for reconciliation");
          return "unknown";
        }
      }
      await delay(backoff, undefined, { signal: abortController.signal }).catch(() => {});
      backoff = Math.min(backoff * 2, 30000);
    }
    return "unknown";
  }

  async function recoverExecution(state, recovered) {
    if (stopped || state.record.phase === "DONE") return;
    if (state.record.phase === "RECEIPT") {
      await reportAccepted(state);
      await deliverReceipt(state);
      return;
    }
    if (state.record.phase === "CLAIMED") {
      await sealAndDeliver(state, { outcome: "FAILED_NOT_STARTED", error_detail: "Desktop launch interrupted before ACK" });
      return;
    }
    if (state.record.phase === "ACK_PENDING") {
      const ack = await recoverAck(state);
      if (ack === "unknown") return;
      if (ack === "unbound") {
        await sealAndDeliver(state, { outcome: "FAILED_NOT_STARTED", error_detail: "Hub confirmed desktop ACK was not bound" });
        return;
      }
    }
    await reportAccepted(state);
    if (!stopped && await observeAfterStop(state, recovered)) {
      await sealAndDeliver(state, {
        outcome: state.controller.signal.aborted ? "CANCELLED" : "FAILED",
        native_stop_confirmed: true,
        error_detail: recovered ? "Native session quiescent after interrupted plugin execution" :
          "Native session quiescent after interrupted launch or wait",
      });
    }
  }

  async function runDesktopJob(job) {
    const dispatchId = String(job.dispatch_id || "");
    if (stopped || !dispatchId || dispatchId.length > 128 || journal.records.has(dispatchId) || activeJobs.has(dispatchId)) return;
    const state = newState({ dispatch_id: dispatchId, phase: "CLAIMED" });
    const worktreePath = String(job.worktree_path || "").trim();
    try {
      // Commit a tombstone before even allocating a session. A crash before
      // any ACK has no execution side effect and may only report not-started.
      persist(state, {});
      if (!worktreePath || !existsSync(worktreePath)) throw new Error("Assigned worktree unavailable");
      const created = await ctx.sessionController.create({ cwd: worktreePath });
      if (stopped) return;
      const sessionId = state.sessionId = String(created?.sessionId || "");
      if (!sessionId) throw new Error("Native session identity missing");
      if (job.title) {
        try { await ctx.sessionController.rename({ sessionId, title: String(job.title).slice(0, 120) }); }
        catch { log("warn", "Desktop session rename failed"); }
      }
      if (stopped) return;
      let provider = String(job.provider || "deepseek-account");
      let model = String(job.dsh_model || "deepseek-flash");
      let effort = String(job.effort || "low");
      const sel = await ctx.sessionController.selectModel({ sessionId, provider, model, reasoningEffort: effort });
      if (sel?.selected?.provider) provider = String(sel.selected.provider);
      if (sel?.selected?.model) model = String(sel.selected.model);
      if (sel?.selected?.reasoningEffort) effort = String(sel.selected.reasoningEffort);
      if (stopped) return;
      const target = await ctx.sessionController.resolveAgent(sessionId);
      if (stopped) return;
      if (!target?.agent?.session) throw new Error("Native session identity unresolved");
      enforceExactPermissionPreset(ctx.permissionPresets, target.agent.session, job.permission_preset);
      state.controller.signal.throwIfAborted();
      const ack = { dispatch_id: dispatchId, external_session_id: sessionId,
        selected_provider: provider, selected_model: model, selected_effort: effort };
      persist(state, { phase: "ACK_PENDING", ack });
      const reply = await hubFetch("/api/v1/engine/desktop/ack", { method: "POST", body: ack, timeoutMs: 10000 });
      if (stopped) return;
      if (reply?.status !== "OK" || reply?.launch_allowed !== true ||
          reply.dispatch_id !== dispatchId || reply.external_session_id !== sessionId) {
        throw new Error("Hub did not authorize the first native launch");
      }
      persist(state, { phase: "ACKED" });
      state.controller.signal.throwIfAborted();
      // Durable intent BEFORE the only call to prompt. Recovery never
      // repeats this call, including when the native reply was lost.
      persist(state, { phase: "PROMPT_INTENT" });
      state.promptAttempted = true;
      const receipt = await ctx.sessionController.prompt({
        sessionId, requestId: dispatchId, mode: "queue",
        content: [{ type: "text", text: String(job.prompt || "") }],
      }, abortController.signal);
      if (stopped) return;
      if (receipt?.accepted !== true) throw new Error("Native prompt acceptance unconfirmed");
      persist(state, { phase: "ACCEPTED", accepted: true });
      await reportAccepted(state);
      if (stopped) return;
      state.controller.signal.throwIfAborted();
      const timeoutMs = Math.max(30_000, Math.min(3_600_000, Number(job.timeout_ms) || 600_000));
      const waitRes = await ctx.sessionController.wait({ sessionId, timeoutMs, maxMessages: 30 }, state.controller.signal);
      if (!observedIdle(waitRes, sessionId)) throw new Error("Native wait unconfirmed");
      await sealAndDeliver(state, {
        outcome: state.controller.signal.aborted ? "CANCELLED" : "COMPLETED",
        native_stop_confirmed: true,
        final_message: state.controller.signal.aborted ? "" : extractPublicAssistantText(waitRes),
      });
    } catch {
      if (!stopped) {
        try { await recoverExecution(state, false); }
        catch { stopPlugin(); }
      }
    } finally { finishState(state); }
  }

  async function resumeJob(record) {
    const state = newState(record);
    try { await recoverExecution(state, true); }
    catch { stopPlugin(); }
    finally { finishState(state); }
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
          if (active && !active.finalized && sid && active.sessionId === sid) {
            if (!active.controller.signal.aborted) {
              persist(active, { cancelled: true });
              active.controller.abort();
            }
            requestNativeCancel(active);
          }
        }
        const jobs = Array.isArray(data?.jobs) ? data.jobs : [];
        for (const job of jobs) {
          void runDesktopJob(job);
        }
      } catch (err) {
        if (stopped) break;
        log("debug", `queue poll retry: ${err?.message || err}`);
        await delay(3000, undefined, { signal: abortController.signal }).catch(() => {});
      }
    }
  }

  for (const record of journal.records.values()) {
    if (record.phase !== "DONE") void resumeJob(record);
  }
  void sendHeartbeat();
  hbTimer = setInterval(() => void sendHeartbeat(), heartbeatIntervalMs);
  void pollLoop();
  ctx.effect(() => stopPlugin);
}
