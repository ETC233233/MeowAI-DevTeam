// Private, local write-ahead journal. No prompt, raw session history or bearer
// token is written. The only model text retained is the existing public final
// answer in an unacknowledged immutable receipt. Once accepted, keep just the
// dispatch tombstone so a stale poll can never launch the same job twice.
import {
  closeSync, existsSync, fsyncSync, linkSync, lstatSync, mkdirSync, openSync,
  readFileSync, readdirSync, renameSync, unlinkSync, writeFileSync,
} from "node:fs";
import { createHash, createHmac, randomUUID } from "node:crypto";
import { dirname, join, resolve } from "node:path";

const PHASES = new Set(["CLAIMED", "ACK_PENDING", "ACKED", "PROMPT_INTENT", "ACCEPTED", "RECEIPT", "DONE"]);
const hash = text => createHash("sha256").update(text).digest("hex");

function checkPrivate(path, directory = false) {
  const info = lstatSync(path);
  if (directory ? !info.isDirectory() : !info.isFile()) throw new Error("Unexpected desktop journal path type");
  // Windows mode bits do not validate NTFS DACLs. The deployment must
  // place tokenFile in a private directory with inheritable owner-only ACLs.
  if (process.platform !== "win32" && ((info.mode & 0o077) !== 0 || info.uid !== process.getuid())) {
    throw new Error("Desktop journal must be private to the current user");
  }
}
function flushDir(path) {
  // POSIX directory metadata must also be committed. Windows does not
  // expose directory fsync through Node; the file itself is flushed.
  if (process.platform === "win32") return;
  const fd = openSync(path, "r");
  try { fsyncSync(fd); } finally { closeSync(fd); }
}
function livePid(pid) {
  try { process.kill(pid, 0); return true; }
  catch (err) { if (err.code === "ESRCH") return false; throw err; }
}

export class ReceiptJournal {
  constructor(tokenFile, origin, token) {
    if (!tokenFile || !token) throw new Error("Desktop journal requires a scoped token file");
    this.dir = resolve(tokenFile) + ".desktop-journal";
    this.scope = token => createHmac("sha256", token).update("MeowAI desktop journal v1:" + origin).digest("hex");
    this.token = token; // held in memory only, never serialized
    if (process.platform !== "win32") {
      const parent = lstatSync(dirname(this.dir));
      if (!parent.isDirectory() || (parent.mode & 0o022) ||
          (parent.uid !== process.getuid() && parent.uid !== 0)) {
        throw new Error("Desktop journal parent is not trusted");
      }
    }
    try { mkdirSync(this.dir, { mode: 0o700 }); flushDir(dirname(this.dir)); }
    catch (err) { if (err.code !== "EEXIST") throw err; }
    checkPrivate(this.dir, true);
    // Immutable ownership generations avoid an unlink/recreate race after
    // process death. Only one contender can create the next generation.
    const owners = readdirSync(this.dir).filter(n => /^owner-\d{12}\.json$/.test(n)).sort();
    if (owners.length) {
      const last = owners.at(-1);
      const owner = this.read(last);
      if (!Number.isSafeInteger(owner.pid) || owner.pid <= 0) throw new Error("Invalid desktop journal owner");
      const released = last + ".released";
      if (existsSync(join(this.dir, released))) {
        if (this.read(released).owner !== owner.owner) throw new Error("Invalid desktop journal release");
      } else if (livePid(owner.pid)) {
        throw new Error("Desktop journal already has a live host");
      }
    }
    const next = (owners.length ? Number(owners.at(-1).slice(6, 18)) + 1 : 1);
    this.ownerFile = "owner-" + String(next).padStart(12, "0") + ".json";
    this.owner = randomUUID();
    this.write(this.ownerFile, { pid: process.pid, owner: this.owner }, true);
    this.closed = false;
    this.records = new Map();
    try {
      // A process killed between publication and temporary-file cleanup
      // cannot leave a second receipt or an incomplete visible record.
      for (const name of readdirSync(this.dir).filter(n => /^\.pending-[a-f0-9-]{36}$/.test(n))) {
        try { unlinkSync(join(this.dir, name)); }
        catch (err) { if (!["ENOENT", "EBUSY", "EPERM"].includes(err.code)) throw err; }
      }
      for (const name of readdirSync(this.dir).filter(n => /^dispatch-[a-f0-9]{64}\.json$/.test(n))) {
        const record = this.read(name);
        if (!record || typeof record.dispatch_id !== "string" || !record.dispatch_id ||
            this.filename(record.dispatch_id) !== name || !PHASES.has(record.phase) ||
            (record.ack !== undefined && record.ack.dispatch_id !== record.dispatch_id) ||
            (["ACK_PENDING","ACKED","PROMPT_INTENT","ACCEPTED"].includes(record.phase) && !record.ack) ||
            (record.phase === "RECEIPT" && record.receipt?.dispatch_id !== record.dispatch_id)) {
          throw new Error("Malformed desktop dispatch journal");
        }
        this.records.set(record.dispatch_id, record);
      }
    } catch (err) { this.close(); throw err; }
  }
  matches(token) { return !!token && this.scope(token) === this.scope(this.token); }
  filename(id) { return "dispatch-" + hash(id) + ".json"; }
  mac(value) {
    return createHmac("sha256", this.token).update(this.scope(this.token)).update("\0").update(JSON.stringify(value)).digest("hex");
  }
  read(name) {
    const path = join(this.dir, name);
    checkPrivate(path);
    const wrapper = JSON.parse(readFileSync(path, "utf8"));
    if (!wrapper || wrapper.mac !== this.mac(wrapper.data)) throw new Error("Desktop journal scope or integrity mismatch");
    return wrapper.data;
  }
  write(name, data, exclusive = false) {
    const target = join(this.dir, name);
    const tmp = join(this.dir, ".pending-" + randomUUID());
    const fd = openSync(tmp, "wx", 0o600);
    try {
      writeFileSync(fd, JSON.stringify({ data, mac: this.mac(data) }), "utf8");
      fsyncSync(fd);
    } finally { closeSync(fd); }
    // A hard link publishes a complete new file without overwriting a
    // concurrent exclusive owner claim; rename atomically replaces an
    // existing record while the process owns the journal.
    if (exclusive) {
      try { linkSync(tmp, target); }
      finally {
        try { unlinkSync(tmp); } catch (err) { if (err.code !== "ENOENT") throw err; }
      }
    } else renameSync(tmp, target);
    flushDir(this.dir);
  }
  save(record) {
    if (this.closed) throw new Error("Desktop journal closed");
    const id = record.dispatch_id;
    const prior = this.records.get(id);
    // A sealed terminal body must be re-sent byte-for-byte; only the success
    // tombstone may replace it. Disallow resurrecting a settled dispatch.
    if (prior?.phase === "DONE" ||
        (prior?.phase === "RECEIPT" && record.phase !== "DONE")) throw new Error("Desktop journal receipt already sealed");
    this.write(this.filename(id), record, !prior);
    this.records.set(id, record);
  }
  close() {
    if (this.closed) return;
    this.write(this.ownerFile + ".released", { owner: this.owner }, true);
    this.closed = true;
  }
}
