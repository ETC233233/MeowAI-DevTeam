import { readFileSync } from "node:fs";

export const name = "meowai-local-wake-probe";
export const inject = ["webhookRuntime", "tools"];
const required = ["claim_task", "submit_report"].map(name => "mcp__meowai__" + name);
const validId = id => /^[a-f0-9]{32}$/.test(id);

export function apply(ctx, config) {
  let dispatched;
  const remove = ctx.webhookRuntime.register({
    id: "meowai-local-wake-probe",
    kind: "meowai-test",
    run(delivery) {
      const id = delivery.event?.task_id;
      if (delivery.source !== "local-fixture" || id !== dispatched || !validId(id)) return null;
      return {
        workspacePath: config.workspace,
        title: "Isolated MeowAI wake test",
        prompt: "Use only MeowAI MCP. Claim exactly task " + id +
          " and report its synthetic marker. Do not read files or run commands.",
        agentPreset: config.agentPreset,
        permissionPreset: "read-only",
      };
    },
  });
  const timer = setInterval(() => {
    if (dispatched !== undefined) return; // One synthetic task per isolated process.
    let id;
    try { id = readFileSync(config.trigger, "utf8").trim(); } catch { return; }
    if (!validId(id)) return;
    const names = new Set(ctx.tools.schemas().map(tool => tool.name));
    if (!required.every(name => names.has(name))) return;
    dispatched = id;
    ctx.webhookRuntime.dispatch({
      kind: "meowai-test", source: "local-fixture", deliveryId: id,
      receivedAt: Date.now(), event: { task_id: id },
    });
  }, 200);
  ctx.effect(() => async () => {
    clearInterval(timer);
    await remove();
  });
}
