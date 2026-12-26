// Offline plugin entry-point tests: real loopback HTTP and the actual Cordis
// apply() entry, but no Harness account, native desktop, model or paid request.
import test from "node:test";
import assert from "node:assert/strict";
import { createServer } from "node:http";
import { mkdtemp, writeFile, rm } from "node:fs/promises";
import { once } from "node:events";
import { tmpdir } from "node:os";
import { join } from "node:path";
import { setTimeout as delay } from "node:timers/promises";
import { apply } from "../integrations/deepseek-desktop-plugin/meowai-desktop-fusion.mjs";

const okIdle = { reason: "idle", state: { running: false }, output: {
  records: [{ message: { content: [{ type: "text", text: "done" }] } }],
} };
function deferred() {
  let resolve, reject;
  const promise = new Promise((res, rej) => { resolve = res; reject = rej; });
  return { promise, resolve, reject };
}
async function until(condition) {
  for (let i = 0; i < 450; i++) {
    if (condition()) return;
    await delay(10);
  }
  assert.fail("timed out waiting for fixture event");
}

async function setup(t, options = {}) {
  const dir = await mkdtemp(join(tmpdir(), "meow-plugin-test-"));
  const tokenFile = join(dir, "fixture-token");
  await writeFile(tokenFile, "offline-fixture");
  const job = { dispatch_id: "d1", worktree_path: dir, permission_preset: "read-only", prompt: "offline fixture" };
  const posts = [], prompts = [], cancels = [], waits = [];
  const queue = [{ jobs: [job] }];
  let pending, dispose;
  const send = (res, status, data) => { res.writeHead(status, { "Content-Type": "application/json" }); res.end(JSON.stringify(data)); };
  const enqueue = value => {
    if (pending) { const p = pending; pending = undefined; send(p, 200, value); }
    else queue.push(value);
  };
  const server = createServer(async (req, res) => {
    if (req.headers.authorization !== "Bearer offline-fixture") { send(res, 403, {}); return; }
    if (req.url.includes("/queue?")) {
      if (queue.length) { send(res, 200, queue.shift()); return; }
      pending = res;
      res.on("close", () => { if (pending === res) pending = undefined; });
      return;
    }
    let raw = "";
    for await (const chunk of req) raw += chunk;
    const body = JSON.parse(raw);
    if (req.url.endsWith("/ack") && options.ack) { options.ack(res, send, body); return; }
    if (req.url.endsWith("/complete")) {
      posts.push(body);
      if (options.complete) { options.complete(res, send, posts.length, body); return; }
    }
    send(res, 200, { ok: true });
  });
  server.listen(0, "127.0.0.1");
  await once(server, "listening");
  const ctx = {
    effect: fn => { dispose = fn(); }, logger: { warn() {}, debug() {} },
    permissionPresets: { names: ["read-only"], set() {}, current: () => "read-only" },
    sessionController: {
      create: async () => ({ sessionId: "s1" }), selectModel: async () => ({}), resolveAgent: async () => ({ agent: {session: {}} }),
      prompt: async req => { prompts.push(req); return options.prompt ? options.prompt(req) : { accepted: true }; },
      wait: async (req, signal) => {
        waits.push(req);
        assert.equal(req.sessionId, "s1");
        return options.wait ? options.wait(waits.length, signal) : okIdle;
      },
      cancel: async req => { cancels.push(req); return options.cancel?.(req); },
    },
  };
  apply(ctx, { tokenFile, hubUrl: "http://127.0.0.1:" + server.address().port });
  t.after(async () => {
    dispose();
    const closed = once(server, "close");
    server.close();
    server.closeAllConnections();
    await closed;
    await rm(dir, { recursive: true, force: true });
  });
  return { posts, prompts, cancels, waits, enqueue, dispose,
    cancelFrame: { cancels: [{ dispatch_id: "d1", session_id: "s1" }] } };
}

test("timeout never reports stop before an independent native idle observation", async t => {
  const later = deferred();
  const f = await setup(t, { wait: n => n === 1 ? { reason: "timeout" } : later.promise });
  await until(() => f.waits.length === 2 && f.cancels.length === 1);
  assert.equal(f.posts.length, 0);
  later.resolve(okIdle);
  await until(() => f.posts.length);
  assert.equal(f.posts[0].outcome, "FAILED");
  assert.equal(f.posts[0].native_stop_confirmed, true);
  assert.equal(f.prompts.length, 1);
});
test("malformed/cross-session observations cannot complete a dispatch", async t => {
  const later = deferred();
  const f = await setup(t, { wait: n => n === 1 ? {} : n === 2 ? {...okIdle, sessionId: "other"} : later.promise });
  await until(() => f.waits.length === 3);
  assert.equal(f.posts.length, 0);
  later.resolve(okIdle);
  await until(() => f.posts.length);
  assert.equal(f.posts[0].outcome, "FAILED");
});
test("duplicate cancellation or a lost native cancel reply does not prove cancellation", async t => {
  const later = deferred();
  const f = await setup(t, { wait: (n, sig) => {
    if (n !== 1) return later.promise;
    return new Promise((_, reject) => sig.addEventListener("abort", () => reject(sig.reason), { once: true }));
  }, cancel: () => new Promise(() => {}) });
  await until(() => f.waits.length === 1);
  f.enqueue({ cancels: [{dispatch_id: "d1", session_id: "other"}] });
  f.enqueue(f.cancelFrame); f.enqueue(f.cancelFrame);
  await until(() => f.waits.length === 2);
  assert.equal(f.posts.length, 0);
  assert.deepEqual(f.cancels, [{sessionId: "s1"}]);
  later.resolve(okIdle);
  await until(() => f.posts.length);
  assert.equal(f.posts[0].outcome, "CANCELLED");
  assert.equal(f.posts[0].native_stop_confirmed, true);
  assert.equal(f.prompts.length, 1);
});
test("unloading while native execution may still be live cannot forge a stop", async t => {
  const f = await setup(t, { wait: (_, sig) => new Promise((_, reject) =>
    sig.addEventListener("abort", () => reject(new Error("observation ended")), { once: true })) });
  await until(() => f.waits.length);
  f.dispose();
  await delay(40);
  assert.equal(f.posts.length, 0);
  assert.equal(f.cancels.length, 1);
});
test("late cost evidence, in-flight completion and lost POST response retry the SAME terminal payload", async t => {
  const accepted = [];
  const f = await setup(t, { complete: (res, send, n, body) => {
    if (n === 1) return send(res, 409, { code: "COST_EVIDENCE_MISSING" });
    if (n === 2) return send(res, 409, { code: "COMPLETION_IN_FLIGHT" });
    if (n === 3) { accepted.push(body); return res.destroy(); } // accepted by Hub; ACK lost
    return send(res, 200, {ok:true, outcome:"ALREADY_COMPLETED"});
  } });
  await until(() => f.posts.length === 4);
  assert.equal(f.prompts.length, 1);
  assert.equal(f.waits.length, 1);
  assert.equal(accepted.length, 1);
  for (const body of f.posts) assert.deepEqual(body, accepted[0]);
  assert.equal(f.posts[0].outcome, "COMPLETED");
  assert.equal(f.posts[0].native_stop_confirmed, true);
  assert.equal(f.posts[0].final_message, "done");
});
test("permanent completion rejection never falls back to a false FAILED receipt", async t => {
  const f = await setup(t, { complete: (r, send) => send(r, 409, {code:"SESSION_MISMATCH"}) });
  await until(() => f.posts.length);
  await delay(70);
  assert.equal(f.posts.length, 1);
  assert.equal(f.posts[0].outcome, "COMPLETED");
});
test("a lost prompt acceptance is not proof of failure to start", async t => {
  const later = deferred();
  const f = await setup(t, { prompt: () => { throw new Error("acceptance reply lost"); }, wait: () => later.promise });
  await until(() => f.waits.length === 1);
  assert.equal(f.posts.length, 0);
  later.resolve(okIdle);
  await until(() => f.posts.length);
  assert.equal(f.posts[0].outcome, "FAILED");
  assert.equal(f.posts[0].native_stop_confirmed, true);
});
test("an ACK refusal cannot send a prompt or assert a native stop", async t => {
  const f = await setup(t, { ack: (r, send) => send(r, 409, {detail:"expired"}) });
  await until(() => f.posts.length);
  assert.equal(f.prompts.length, 0);
  assert.equal(f.waits.length, 0);
  assert.equal(f.posts[0].outcome, "FAILED_NOT_STARTED");
  assert.equal(f.posts[0].native_stop_confirmed, undefined);
});


test("confirmed native idle receipt retries if the hub cannot yet record stop evidence", async t => {
  const f = await setup(t, { complete: (r, send, n) => {
    if (n === 1) return send(r, 409, {code:"STOP_CONFIRMATION_REQUIRED"});
    return send(r, 200, {ok:true});
  } });
  await until(() => f.posts.length === 2);
  assert.equal(f.posts[0].outcome, "COMPLETED");
  assert.equal(f.posts[0].native_stop_confirmed, true);
  assert.deepEqual(f.posts[1], f.posts[0]);
  assert.equal(f.prompts.length, 1);
  assert.equal(f.waits.length, 1);
});
test("an unconfirmed not-started receipt cannot retry STOP_CONFIRMATION_REQUIRED", async t => {
  const f = await setup(t, {
    ack: (r, send) => send(r, 409, {detail:"expired"}),
    complete: (r, send) => send(r, 409, {code:"STOP_CONFIRMATION_REQUIRED"}),
  });
  await until(() => f.posts.length === 1);
  await delay(650); // Exceeds first retry interval (500 ms).
  assert.equal(f.posts.length, 1);
  assert.equal(f.posts[0].outcome, "FAILED_NOT_STARTED");
  assert.equal(f.posts[0].native_stop_confirmed, undefined);
  assert.equal(f.prompts.length, 0);
});
