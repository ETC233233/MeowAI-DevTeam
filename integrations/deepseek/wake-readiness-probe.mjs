export const name = "meowai-local-wake-probe";
export const inject = [];
const validHexId = id => /^[a-f0-9]{32}$/.test(id);
const validSafeId = id => /^[A-Za-z0-9._-]{3,128}$/.test(id);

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

export function apply() {
  // A local trigger file carries no verified execution or billing authorization.
  // Keep this historical plugin loadable without registering or invoking a webhook.
}
