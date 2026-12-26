// Offline readiness checks only. Loading the probe never starts a supplier.
export function apply() {}

const invalid = () => ({ rejected: true, code: "INVALID_REQUEST" });
const taskPattern = /^[a-f0-9]{32}$/i;

export function parseTriggerPayload(raw) {
  if (typeof raw !== "string") return invalid();
  const text = raw.trim();
  if (taskPattern.test(text)) return { taskId: text, dedupKey: text };

  let data;
  try {
    data = JSON.parse(text);
  } catch {
    return invalid();
  }
  if (!data || typeof data !== "object" || Array.isArray(data)) return invalid();
  const { task_id: taskId, attempt_id: attemptId, provider, model } = data;
  if (typeof taskId !== "string" || !taskPattern.test(taskId) ||
      typeof attemptId !== "string" || !/^[A-Za-z0-9._-]{3,128}$/.test(attemptId)) return invalid();
  const allowed = ["task_id", "attempt_id", "dispatch_id", "workspace", "title", "prompt", "provider", "model"];
  if (Object.keys(data).some(key => !allowed.includes(key)) ||
      provider !== "deepseek-account" || model !== "deepseek-flash") {
    return { rejected: true, code: "CAPABILITY_UNSUPPORTED" };
  }
  return { taskId, attemptId, provider, model, dedupKey: taskId + ":" + attemptId };
}
