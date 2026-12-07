import { existsSync, readFileSync, renameSync, writeFileSync } from "node:fs";

export const name = "meowai-local-wake-probe";
export const inject = ["webhookRuntime", "tools"];
const required = ["claim_task", "submit_report"].map(n => "mcp__meowai__" + n);
const validHexId = id => /^[a-f0-9]{32}$/.test(id);
const validSafeId = id => /^[A-Za-z0-9._-]{3,128}$/.test(id);

function loadState(stateFile) {
  if (!stateFile || !existsSync(stateFile)) return { dispatched: {} };
  try {
    const parsed = JSON.parse(readFileSync(stateFile, "utf8"));
    if (parsed && typeof parsed === "object" && parsed.dispatched && typeof parsed.dispatched === "object") {
      return parsed;
    }
  } catch {
    // Corrupt state file fails closed by starting fresh only in-memory; caller reconciles via platform DB.
  }
  return { dispatched: {} };
}

function saveState(stateFile, state) {
  if (!stateFile) return;
  const tmp = `${stateFile}.tmp.${process.pid}`;
  writeFileSync(tmp, JSON.stringify(state, null, 2), "utf8");
  renameSync(tmp, stateFile);
}

/**
 * Parse either a legacy plain 32-hex task_id trigger file or a structured JSON trigger payload:
 *   { task_id, attempt_id?, dispatch_id?, workspace?, title?, prompt?, provider?, model?, effort?, maxTokens? }
 * Rejects any explicit `effort` because `@deepseek-ai/dsh-webhook` WebhookModelSelection does NOT support
 * per-request `reasoningEffort` (never silently drop effort!).
 */
export function parseTriggerPayload(rawText) {
  const trimmed = String(rawText || "").trim();
  if (!trimmed) return null;
  if (validHexId(trimmed)) {
    return {
      dedupKey: trimmed,
      taskId: trimmed,
      attemptId: "",
      dispatchId: trimmed,
      workspace: "",
      title: "",
      prompt: "",
      provider: "",
      model: "",
      effort: "",
      maxTokens: undefined,
    };
  }
  let obj;
  try {
    obj = JSON.parse(trimmed);
  } catch {
    return null;
  }
  if (!obj || typeof obj !== "object" || Array.isArray(obj)) return null;
  const taskId = String(obj.task_id || "").trim();
  if (!validHexId(taskId)) return null;
  const attemptId = String(obj.attempt_id || "").trim();
  const dispatchId = String(obj.dispatch_id || "").trim();
  if (attemptId && !validSafeId(attemptId)) return null;
  if (dispatchId && !validSafeId(dispatchId)) return null;
  const effort = String(obj.effort || "").trim();
  if (effort) {
    return {
      rejected: true,
      code: "CAPABILITY_UNSUPPORTED",
      reason: "deepseek_harness_webhook does not support per-request reasoningEffort; use deepseek_harness_headless",
      taskId,
      attemptId,
      dispatchId,
    };
  }
  const dedupKey = attemptId ? `${taskId}:${attemptId}` : (dispatchId || taskId);
  return {
    dedupKey,
    taskId,
    attemptId,
    dispatchId: dispatchId || taskId,
    workspace: String(obj.workspace || "").trim(),
    title: String(obj.title || "").trim(),
    prompt: String(obj.prompt || "").trim(),
    provider: String(obj.provider || "").trim(),
    model: String(obj.model || "").trim(),
    effort: "",
    maxTokens: Number.isSafeInteger(obj.maxTokens) && obj.maxTokens > 0 ? obj.maxTokens : undefined,
  };
}

export function apply(ctx, config) {
  const state = loadState(config.stateFile);
  const inFlight = new Map();

  const remove = ctx.webhookRuntime.register({
    id: "meowai-local-wake-probe",
    kind: "meowai-test",
    run(delivery) {
      const ev = delivery.event || {};
      const dedupKey = String(ev.dedup_key || ev.task_id || "");
      const pending = inFlight.get(dedupKey);
      if (delivery.source !== "local-fixture" || !pending || ev.task_id !== pending.taskId) return null;
      inFlight.delete(dedupKey);
      const req = {
        workspacePath: pending.workspace || config.workspace,
        title: pending.title || `MeowAI task ${pending.taskId.slice(0, 8)}`,
        prompt: pending.prompt || (
          "Use only MeowAI MCP. Claim exactly task " + pending.taskId +
          " and report its synthetic marker. Do not read files or run commands."
        ),
        agentPreset: config.agentPreset,
        permissionPreset: config.permissionPreset || "read-only",
      };
      if (pending.provider && pending.model) {
        req.model = {
          provider: pending.provider,
          model: pending.model,
          ...(pending.maxTokens ? { maxTokens: pending.maxTokens } : {}),
        };
      }
      return req;
    },
  });

  const timer = setInterval(() => {
    let raw;
    try {
      raw = readFileSync(config.trigger, "utf8");
    } catch {
      return;
    }
    const parsed = parseTriggerPayload(raw);
    if (!parsed || parsed.rejected) return;
    if (state.dispatched[parsed.dedupKey]) return; // Persistent cross-restart at-most-once guard!
    const names = new Set(ctx.tools.schemas().map(tool => tool.name));
    if (!required.every(n => names.has(n))) return;

    // Persist BEFORE dispatching so crash/restart never re-executes the same (task_id, attempt_id).
    state.dispatched[parsed.dedupKey] = {
      task_id: parsed.taskId,
      attempt_id: parsed.attemptId,
      dispatch_id: parsed.dispatchId,
      dispatched_at: new Date().toISOString(),
    };
    saveState(config.stateFile, state);
    inFlight.set(parsed.dedupKey, parsed);

    ctx.webhookRuntime.dispatch({
      kind: "meowai-test",
      source: "local-fixture",
      deliveryId: parsed.dedupKey,
      receivedAt: Date.now(),
      event: {
        task_id: parsed.taskId,
        attempt_id: parsed.attemptId,
        dispatch_id: parsed.dispatchId,
        dedup_key: parsed.dedupKey,
      },
    });
  }, 200);

  ctx.effect(() => async () => {
    clearInterval(timer);
    await remove();
  });
}
