// Offline plugin entry-point tests: real loopback HTTP and the actual Cordis
// apply() entry, but no Harness account, native desktop, model or paid request.
import test from "node:test";
import assert from "node:assert/strict";
import { createServer } from "node:http";
import { mkdtemp, writeFile, rm, readFile, readdir, stat } from "node:fs/promises";
import { fork } from "node:child_process";
import { existsSync, readFileSync, readdirSync } from "node:fs";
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
    if (req.url.endsWith("/ack")) {
      if (options.ack) { options.ack(res, send, body); return; }
      send(res, 200, {ok:true, status:body.recovery_only ? "IDEMPOTENT" : "OK", launch_allowed: !body.recovery_only,
        dispatch_id:body.dispatch_id, external_session_id:body.external_session_id});
      return;
    }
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
  const config = { tokenFile, hubUrl: "http://127.0.0.1:" + server.address().port };
  apply(ctx, config);
  const restart = async () => {
    dispose();
    await until(() => readdirSync(tokenFile + ".desktop-journal").some(n => n.endsWith(".released")));
    apply(ctx, config);
  };
  t.after(async () => {
    dispose();
    const closed = once(server, "close");
    server.close();
    server.closeAllConnections();
    await closed;
    await rm(dir, { recursive: true, force: true });
  });
  return { posts, prompts, cancels, waits, enqueue, dispose, restart,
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
  const f = await setup(t, { ack: (r, send, body) => send(r, 409, body.recovery_only ? {code:"ACK_NOT_BOUND"} : {detail:"expired"}) });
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
    ack: (r, send, body) => send(r, 409, body.recovery_only ? {code:"ACK_NOT_BOUND"} : {detail:"expired"}),
    complete: (r, send) => send(r, 409, {code:"STOP_CONFIRMATION_REQUIRED"}),
  });
  await until(() => f.posts.length === 1);
  await delay(650); // Exceeds first retry interval (500 ms).
  assert.equal(f.posts.length, 1);
  assert.equal(f.posts[0].outcome, "FAILED_NOT_STARTED");
  assert.equal(f.posts[0].native_stop_confirmed, undefined);
  assert.equal(f.prompts.length, 0);
});

test("duplicate ACK is binding evidence only, never a new native launch permission", async t => {
  const calls = [];
  const f = await setup(t, { ack: (r, send, body) => {
    calls.push(body);
    if (!body.recovery_only) return send(r, 409, {code:"ACK_REPLAY_ONLY", launch_allowed:false});
    send(r, 200, {ok:true, status:"IDEMPOTENT", launch_allowed:false,
      dispatch_id:body.dispatch_id, external_session_id:body.external_session_id});
  } });
  await until(() => f.posts.length === 1);
  assert.equal(f.prompts.length, 0);
  assert.equal(calls.length, 2);
  assert.equal(calls[1].recovery_only, true);
  assert.equal(f.posts[0].outcome, "FAILED");
});

async function crashFixture(t, options = {}) {
  const dir = await mkdtemp(join(tmpdir(), "meow-plugin-crash-"));
  const tokenFile = join(dir, "fixture-token");
  const secret = "fixture-scope-token-omit";
  await writeFile(tokenFile, secret);
  const journalDir = tokenFile + ".desktop-journal";
  const job = {
    dispatch_id: "dispatch-crash", worktree_path: dir, permission_preset: "read-only",
    prompt: "request-prompt-must-not-be-retained", title: "unpersisted-title",
  };
  const acks = [], acceptances = [], completions = [], children = [];
  const queue = [];
  const send = (res, status, data) => {
    res.writeHead(status, {"Content-Type":"application/json"}); res.end(JSON.stringify(data));
  };
  const server = createServer(async (req, res) => {
    if (req.headers.authorization !== "Bearer " + secret) return send(res, 403, {});
    if (req.url.includes("/queue?")) {
      // Deliberately replay the same dispatch after each process restart.
      if (queue.length) return send(res, 200, {jobs:[queue.shift()]});
      return;
    }
    let raw = "";
    for await (const chunk of req) raw += chunk;
    const body = JSON.parse(raw);
    if (req.url.endsWith("/ack")) {
      acks.push(body);
      if (options.ack) return options.ack(res, send, acks.length, body);
      return send(res, 200, {ok:true, status:body.recovery_only ? "IDEMPOTENT" : "OK", launch_allowed:!body.recovery_only,
        dispatch_id:body.dispatch_id, external_session_id:body.external_session_id});
    }
    if (req.url.endsWith("/accepted")) acceptances.push(body);
    if (req.url.endsWith("/complete")) {
      completions.push(body);
      if (options.complete) return options.complete(res, send, completions.length, body);
    }
    return send(res, 200, {ok:true});
  });
  server.listen(0, "127.0.0.1");
  await once(server, "listening");
  const launch = mode => {
    queue.push(job);
    const child = fork(new URL("./fixtures/deepseek_desktop_recovery_child.mjs", import.meta.url),
      [tokenFile, "http://127.0.0.1:" + server.address().port, mode], { stdio:["ignore","ignore","ignore","ipc"] });
    const events = [];
    child.on("message", e => events.push(e));
    children.push(child);
    return { child, events, seen: event => events.some(e => e.event === event) };
  };
  const kill = async target => {
    const child = target.child;
    if (child.exitCode !== null || child.signalCode !== null) return;
    const exiting = once(child, "exit");
    child.kill("SIGKILL");
    await exiting;
  };
  const readRecord = () => {
    if (!existsSync(journalDir)) return null;
    const name = readdirSync(journalDir).find(n => n.startsWith("dispatch-") && n.endsWith(".json"));
    return name ? JSON.parse(readFileSync(join(journalDir,name),"utf8")).data : null;
  };
  t.after(async () => {
    for (const child of children) await kill({child});
    const closed = once(server, "close"); server.close(); server.closeAllConnections(); await closed;
    await rm(dir,{recursive:true,force:true});
  });
  return { launch, kill, readRecord, acks, acceptances, completions, journalDir, tokenFile, secret, job };
}

test("killed process replays sealed receipt after response loss; tombstone prevents a third launch", async t => {
  const f = await crashFixture(t, { complete: (r, send, n) => {
    if (n === 1) return; // Hub response lost after receiving the sealed body.
    send(r, 200, {ok:true,outcome:"ALREADY_COMPLETED"});
  } });
  const p1 = f.launch("normal");
  await until(() => f.completions.length === 1);
  assert.equal(f.readRecord().phase,"RECEIPT");
  assert.equal(p1.events.filter(e => e.event === "prompt").length,1);
  assert.equal(f.readRecord().receipt.final_message,"public-final-answer");
  const raw = (await Promise.all((await readdir(f.journalDir)).map(name => readFile(join(f.journalDir,name),"utf8")))).join("\n");
  if (process.platform !== "win32") {
    assert.equal((await stat(f.journalDir)).mode & 0o777,0o700);
    for(const name of await readdir(f.journalDir)) assert.equal((await stat(join(f.journalDir,name))).mode & 0o777,0o600);
  }
  for (const banned of [f.job.prompt, f.job.title, f.secret, "raw-reasoning-must-not-be-retained"]) {
    assert.equal(raw.includes(banned),false);
  }
  await f.kill(p1);
  const p2 = f.launch("normal");
  await until(() => f.completions.length === 2 && f.readRecord().phase === "DONE");
  assert.deepEqual(f.completions[1],f.completions[0]);
  assert.deepEqual(f.acceptances[1],f.acceptances[0]);
  assert.equal(p2.seen("create"),false);
  assert.equal(p2.seen("prompt"),false);
  assert.equal(p2.seen("wait"),false);
  assert.equal("receipt" in f.readRecord(),false);
  await f.kill(p2);
  const p3 = f.launch("normal");
  await until(() => p3.seen("ready"));
  await delay(100);
  assert.equal(f.completions.length,2);
  assert.equal(p3.seen("create"),false);
  assert.equal(p3.seen("prompt"),false);
});

test("killed process with lost ACK only recovers original tuple, never prompts", async t => {
  const f = await crashFixture(t,{ack: (r,send,n,body) => {
    if (n === 1) return;
    send(r,200,{ok:true,status:"IDEMPOTENT",launch_allowed:false,dispatch_id:body.dispatch_id,external_session_id:body.external_session_id});
  }});
  const p1=f.launch("normal");
  await until(() => f.acks.length===1);
  assert.equal(f.readRecord().phase,"ACK_PENDING");
  assert.equal(p1.seen("prompt"),false);
  await f.kill(p1);
  const p2=f.launch("normal");
  await until(() => f.completions.length===1);
  assert.deepEqual(f.acks[1],{...f.acks[0],recovery_only:true});
  assert.equal(p2.seen("create"),false);
  assert.equal(p2.seen("prompt"),false);
  assert.equal(f.acceptances.length,0);
  assert.equal(f.completions[0].outcome,"FAILED");
  assert.equal(f.completions[0].native_stop_confirmed,true);
});

test("native prompt reply lost at process death does not permit replay or cold-history completion", async t => {
  const f=await crashFixture(t);
  const p1=f.launch("prompt-hang");
  await until(() => p1.seen("prompt"));
  assert.equal(f.readRecord().phase,"PROMPT_INTENT");
  await f.kill(p1);
  const p2=f.launch("cold-then-live");
  await until(() => p2.events.filter(e=>e.event==="wait").length===2);
  assert.equal(f.completions.length,0);
  assert.equal(f.acceptances.length,0);
  assert.equal(p2.seen("create"),false);
  assert.equal(p2.seen("prompt"),false);
  assert.deepEqual(p2.events.find(e=>e.event==="cancel")?.data,{sessionId:"native-session-a"});
  p2.child.send("live-idle");
  await until(() => f.completions.length===1);
  assert.equal(f.completions[0].outcome,"FAILED");
  assert.equal(f.completions[0].native_stop_confirmed,true);
});

test("accepted reply persisted before crash; restarting replays only acceptance and safe stop", async t => {
  const f=await crashFixture(t);
  const p1=f.launch("wait-hang");
  await until(() => p1.seen("wait"));
  assert.equal(f.readRecord().phase,"ACCEPTED");
  assert.equal(f.acceptances.length,1);
  await f.kill(p1);
  const p2=f.launch("normal");
  await until(() => f.completions.length===1);
  assert.deepEqual(f.acceptances[1],f.acceptances[0]);
  assert.equal(p2.seen("prompt"),false);
  assert.equal(p2.seen("create"),false);
  assert.equal(f.completions[0].outcome,"FAILED");
});

test("a second process cannot take over the live journal even with the same token", async t => {
  const f=await crashFixture(t);
  const p1=f.launch("wait-hang");
  await until(() => p1.seen("wait"));
  const p2=f.launch("normal");
  await until(() => p2.seen("startup_error"));
  assert.equal(p2.seen("create"),false);
  assert.equal(p2.seen("prompt"),false);
  assert.equal(f.completions.length,0);
});

test("interrupted ACK without a hub binding can only release as not-started", async t => {
  const f=await crashFixture(t,{ack:(r,send,n,body)=>{
    if(n===1)return;
    assert.equal(body.recovery_only,true);
    send(r,409,{code:"ACK_NOT_BOUND"});
  }});
  const p1=f.launch("normal");
  await until(()=>f.acks.length===1);
  await f.kill(p1);
  const p2=f.launch("normal");
  await until(()=>f.completions.length===1);
  assert.equal(p2.seen("create"),false);
  assert.equal(p2.seen("prompt"),false);
  assert.equal(p2.seen("wait"),false);
  assert.equal(f.completions[0].outcome,"FAILED_NOT_STARTED");
  assert.equal(f.completions[0].native_stop_confirmed,undefined);
});

test("unload and reload within one process recovers the same accepted native session", async t => {
  const f=await setup(t,{wait:(n,sig)=> n===1 ?
    new Promise((_,reject)=>sig.addEventListener("abort",()=>reject(sig.reason),{once:true})) :
    {...okIdle,state:{active:true,running:false}} });
  await until(()=>f.waits.length===1);
  await f.restart();
  await until(()=>f.posts.length===1);
  assert.equal(f.prompts.length,1);
  assert.equal(f.posts[0].outcome,"FAILED");
  assert.equal(f.posts[0].native_stop_confirmed,true);
});

test("token rotation cannot silently abandon or replay the original dispatch journal", async t => {
  const f=await crashFixture(t);
  const p1=f.launch("wait-hang");
  await until(()=>p1.seen("wait"));
  const before=f.readRecord();
  await f.kill(p1);
  await writeFile(f.tokenFile,"rotated-fixture-scope-token");
  const p2=f.launch("normal");
  await until(()=>p2.seen("startup_error"));
  assert.deepEqual(f.readRecord(),before);
  assert.equal(p2.seen("create"),false);
  assert.equal(p2.seen("prompt"),false);
  assert.equal(f.acks.length,1);
  assert.equal(f.completions.length,0);
});
