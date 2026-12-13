"use strict";
const path = require("node:path");
const { createRequire } = require("node:module");
const app = path.join(path.dirname(process.execPath), "resources", "app.asar");
const vendor = createRequire(path.join(app, "dsh", "index.js"));
setTimeout(() => process.exit(2), 10000).unref();

async function main() {
  const { Context } = vendor("@deepseek-ai/cordis");
  const ctx = new Context();
  for (const name of ["dsh-credentials-local", "dsh-authorization", "dsh-deepseek-account"]) {
    await ctx.plugin(vendor("@deepseek-ai/" + name).default, {});
  }

  try {
    const client = {
      version: require(path.join(app, "package.json")).version,
      locale: "zh_CN", timezoneOffsetSeconds: -new Date().getTimezoneOffset() * 60
    };
    const profile = async () => {
      const p = await ctx.deepseekAccount.getProfile(client);
      return p?.status === "ready" && typeof p.value.id === "string" ? p.value.id : null;
    };
    const before = await profile();
    const balance = await ctx.deepseekAccount.getBalance(client);
    const after = await profile();
    const identity = before && before === after
      ? require("node:crypto").createHash("sha256").update(before).digest("base64") : null;
    const rows = balance?.value?.filter(w => w.currency === "CNY");
    if (balance?.status !== "ready" || rows?.length !== 1 || rows[0].balance == null || !Number.isFinite(Number(rows[0].balance))) {
      throw Error();
    }
    require("node:fs").writeSync(1, JSON.stringify({balance: rows[0].balance, identity}) + "\n");
  } finally {
    await ctx.fiber.dispose();
  }
}
main().then(() => process.exit(0), () => process.exit(1));
