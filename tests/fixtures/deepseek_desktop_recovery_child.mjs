// A real subprocess for crash tests. All native operations are inert fixtures.
import { apply } from "../../integrations/deepseek-desktop-plugin/meowai-desktop-fusion.mjs";

const [tokenFile, hubUrl, mode] = process.argv.slice(2);
const notify = (event, data = null) => process.send?.({ event, data });
const idle = { reason: "idle", state: { active: true, running: false }, output: {
  records: [{ message: { role: "user", content: "request-prompt-must-not-be-retained" } },
    { type: "reasoning", text: "raw-reasoning-must-not-be-retained" },
    { message: { role: "assistant", content: [
    { type: "text", text: "public-final-answer" }, { type: "thinking", text: "raw-reasoning-must-not-be-retained" },
  ] } }],
} };
let waits = 0;
let dispose;
try {
  apply({
    effect: fn => { dispose = fn(); },
    logger: { warn() {}, debug() {} },
    permissionPresets: { names: ["read-only"], set() {}, current: () => "read-only" },
    sessionController: {
      create: async () => { notify("create"); return { sessionId: "native-session-a" }; },
      selectModel: async () => ({ selected: { provider: "deepseek-account", model: "deepseek-flash", reasoningEffort: "low" } }),
      resolveAgent: async () => ({ agent: { session: {} } }),
      prompt: async req => {
        notify("prompt", { requestId: req.requestId, sessionId: req.sessionId });
        if (mode === "prompt-hang") return new Promise(() => {});
        return { accepted: true };
      },
      wait: async (req, signal) => {
        ++waits;
        notify("wait", { sessionId: req.sessionId, n: waits });
        if (mode === "wait-hang") return new Promise((_, reject) =>
          signal.addEventListener("abort", () => reject(signal.reason), { once: true }));
        if (mode === "cold-then-live" && waits === 1) return { ...idle, state: { active: false, running: false } };
        if (mode === "cold-then-live") return new Promise(resolve => {
          const onMessage = message => {
            if (message === "live-idle") { process.off("message", onMessage); resolve(idle); }
          };
          process.on("message", onMessage);
        });
        return idle;
      },
      cancel: async req => { notify("cancel", req); },
    },
  }, { tokenFile, hubUrl });
  notify("ready");
} catch {
  notify("startup_error");
  setTimeout(() => process.exit(2), 50);
}
process.on("message", message => {
  if (message === "dispose") { dispose?.(); notify("disposed"); }
});
