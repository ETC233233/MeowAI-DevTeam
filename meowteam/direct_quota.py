"""Project one native sample into display metrics and independently signed gate evidence."""
import asyncio
from datetime import datetime, timezone, timedelta
import hashlib
import hmac
import re

from .quota_center import sign_observation, IDENTITY_BASES, matches_quota_binding
from .v1.antigravity_quota import _normalize_group
from .v1.codex_quota import normalize_codex_windows
from .v1.quota_collector import POOL_IDENTITY_EXPECTATIONS
import json
import math
import os
from pathlib import Path
import subprocess
import time

from .v1.antigravity_quota import read_native_quota
from .v1.codex_quota import read_codex_quota

AG_POOLS = ("gemini", "antigravity_claude_gpt")
PERIODS = {"5h": 300, "5 hour": 300, "5 hours": 300, "weekly": 10080, "1w": 10080, "7d": 10080}
LABELS = {300: "5 小时", 10080: "每周", 43200: "30 天"}
CODEX_TIERS = {t.lower(): t for t in ("Free", "Go", "Plus", "Pro", "Team", "Business", "Enterprise", "Edu")}


def window(minutes, remaining, reset, now):
    if type(minutes) is not int or not 0 < minutes <= 525600:
        raise ValueError("invalid duration")
    if type(remaining) not in (float, int) or not 0 <= remaining <= 100:
        raise ValueError("invalid percentage")
    if reset and reset.tzinfo is None:
        raise ValueError("missing timezone")
    return {"minutes": minutes, "label": LABELS.get(minutes, f"{minutes} 分钟"),
            "value": round(remaining, 4), "unit": "%", "historical": bool(reset and reset <= now),
            "reset": reset.isoformat() if reset else None}


def summary(source, plan, metrics, now):
    if len({m["minutes"] for m in metrics}) != len(metrics):
        raise ValueError("ambiguous windows")
    return {"source": source, "plan": plan, "at": now.isoformat(),
            "metrics": sorted(metrics, key=lambda m: m["minutes"])}


CLAUDE_TIERS = {f"Claude {name} 5.5 ({level})" for name in ("Opus", "Sonnet")
                for level in ("Low", "Medium", "High")}


def _claude_reset(data, now):
    """Fill only a missing short reset from two matching GetUserStatus samples."""
    short = [w for w in data["windows"] if w["pool"] == "antigravity_claude_gpt"
             and w["window"] == "5h"]
    if len(short) != 1 or short[0].get("reset") is not None or not data.get("identity"):
        return data
    try:
        before, after = data["details"]
        resets = set()
        for snapshot in (before, after):
            models = snapshot["models"]
            if len(models) != len(CLAUDE_TIERS) or {m["label"] for m in models} != CLAUDE_TIERS:
                return data
            for model in models:
                if type(model["fraction"]) not in (float, int) or model["fraction"] != short[0]["fraction"]:
                    return data
                reset = datetime.fromisoformat(model["reset"].replace("Z", "+00:00"))
                if reset.tzinfo is None or not now < reset <= now + timedelta(hours=5):
                    return data
                resets.add(reset)
    except (ValueError, KeyError, TypeError, AttributeError, OverflowError):
        return data
    if len(resets) != 1:
        return data
    filled = dict(short[0], reset=resets.pop().isoformat(), from_status=True)
    return dict(data, windows=[filled if w is short[0] else w for w in data["windows"]])


def antigravity(data=None):
    if data is None:
        data = read_native_quota(display_only=True)
    now = datetime.now(timezone.utc)
    result = {}
    for pool in AG_POOLS:
        metrics = []
        for item in data["windows"]:
            if item["pool"] != pool:
                continue
            minutes = PERIODS.get(item["window"].strip().lower())
            if not minutes:
                continue
            reset = datetime.fromisoformat(item["reset"].replace("Z", "+00:00")) if item.get("reset") else None
            fraction = item["fraction"]
            if type(fraction) not in (int, float):
                raise ValueError("invalid quota")
            metrics.append(window(minutes, fraction * 100, reset, now))
            if item.get("from_status"):
                metrics[-1]["reset_source"] = "Antigravity · GetUserStatus"
        result[pool] = summary("Antigravity · RetrieveUserQuotaSummary", data.get("plan"), metrics, now)
        if data.get("plan"):
            result[pool]["plan_source"] = "Antigravity · GetUserStatus"
    return result


def codex(data=None):
    if data is None:
        data = read_codex_quota(os.urandom(32), display_only=True, timeout=10)
    now = datetime.now(timezone.utc)
    metrics = []
    for item in data["windows"]:
        if not item:
            continue
        used = item["usedPercent"]
        if type(used) not in (int, float):
            raise ValueError("invalid usage")
        reset = datetime.fromtimestamp(item["resetsAt"], timezone.utc) if item.get("resetsAt") else None
        metrics.append(window(item["windowDurationMins"], 100 - used, reset, now))
    plan = CODEX_TIERS.get(str(data.get("plan")).lower())
    return {"work_codex": summary("Codex App Server", plan, metrics, now)}


def read_wallet():
    exe = Path(os.environ["LOCALAPPDATA"]) / "Programs/DeepSeek Harness/DeepSeek Harness.exe"
    script = Path(__file__).resolve().parents[1] / "scripts/read_harness_balance.cjs"
    env = {k: v for k, v in os.environ.items() if not k.upper().startswith(
        ("MEOW_", "MEOWTEAM_", "DEEPSEEK_API_KEY", "NODE_OPTIONS", "NODE_PATH"))}
    env["ELECTRON_RUN_AS_NODE"] = "1"
    run = subprocess.run([str(exe), "--expose-internals", str(script)], env=env,
                         stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                         creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0), timeout=12, check=True)
    return json.loads(run.stdout)


def harness(data=None):
    if data is None:
        data = read_wallet()
    if type(data["balance"]) not in (int, float, str):
        raise ValueError("invalid balance")
    amount = float(data["balance"])
    if not math.isfinite(amount):
        raise ValueError("invalid balance")
    return {"deepseek": {"source": "DeepSeek Harness · 账号余额", "at": datetime.now(timezone.utc).isoformat(),
                         "metrics": [{"label": "可用余额", "value": amount, "unit": "CNY", "historical": False}]}}


def client_ref(provider, data, secret):
    identity = data.get("identity")
    if not isinstance(identity, str) or not re.fullmatch(r"[A-Za-z0-9+/]{43}=", identity):
        raise ValueError("unverified account")
    prefix = provider + ":"
    return prefix + hmac.new(secret, (prefix + identity).encode(), hashlib.sha256).hexdigest()


NATIVE = {antigravity: AG_POOLS, codex: ("work_codex",), harness: ("deepseek",)}


def native_sample(provider, secret, bindings):
    if provider is antigravity:
        data = _claude_reset(read_native_quota(display_only=True), datetime.now(timezone.utc))
    elif provider is codex:
        data = read_codex_quota(secret, display_only=True, timeout=10)
    else:
        data = read_wallet()
    view = provider(data)
    signed = {}
    for pool, display in view.items():
        now = datetime.fromisoformat(display["at"])
        vendor, app = POOL_IDENTITY_EXPECTATIONS[pool]
        row = dict(pool_id=pool, provider=vendor, client_app=app, checked_at=now.isoformat(),
                   ttl_seconds=120, identity_basis=IDENTITY_BASES[pool])
        try:
            if provider is codex:
                if data["account_plan"] != "plus" or data["plan"] != "plus":
                    raise ValueError()
                first, second = data["windows"]
                row = normalize_codex_windows({"rateLimits": {"limitId": "codex", "primary": first,
                                              "secondary": second}}, data["account_ref"], now)
            elif provider is antigravity:
                if data["plan"] != "Google AI Pro":
                    raise ValueError()
                row.update(source="collector:antigravity_usage",
                           account_ref=client_ref("antigravity", data, secret))
                buckets = [dict(window=w["window"], remainingFraction=w["fraction"], resetTime=w.get("reset"))
                           for w in data["windows"] if w["pool"] == pool]
                if any(not b["resetTime"] for b in buckets):
                    display["gate_note"] = "客户端未提供重置时间"
                    continue
                row.update(_normalize_group({"buckets": buckets}, now))
            else:
                row.update(source="collector:deepseek_wallet", account_ref=client_ref("harness", data, secret),
                           balance_cny=float(data["balance"]), expires_at=(now + timedelta(seconds=120)).isoformat())
        except (TypeError, KeyError, ValueError, OverflowError):
            display["gate_note"] = "账号、套餐或额度窗口未核实"
            continue
        if not matches_quota_binding(pool, row, bindings.get(pool)):
            display["gate_note"] = "账号不匹配" if bindings.get(pool) else "账号未绑定"
            continue
        signed[pool] = {**row, "signature": sign_observation(pool, row, secret)}
    return view, signed


class DirectReadings:
    """Coalesce concurrent requests from the dashboard and Leader, per provider."""
    def __init__(self, providers=(antigravity, codex, harness)):
        self.providers = providers
        self.locks = {p: asyncio.Lock() for p in providers}
        self.cache = {}
        self.signed = {}
        self.secret = None
        self.on_sample = None

    def connect(self, secret, bindings):
        self.secret, self.bindings = secret, dict(bindings)
        self.cache.clear()
        self.signed.clear()

    async def refresh_loop(self):
        while True:
            await self.read()
            await asyncio.sleep(5)

    async def refresh_pool(self, pool):
        for provider in self.providers:
            if pool in NATIVE.get(provider, ()):
                await self._get(provider, force=True)
                return

    async def _get(self, provider, *, force=False):
        async with self.locks[provider]:
            until, data = self.cache.get(provider, (0, {}))
            if not force and time.monotonic() < until:
                return data
            try:
                if self.secret and provider in NATIVE:
                    data, evidence = await asyncio.to_thread(native_sample, provider, self.secret, self.bindings)
                else:
                    data, evidence = await asyncio.to_thread(provider), {}
                ttl = 60
                for row in data.values():
                    for m in row["metrics"]:
                        if m.get("reset") and not m["historical"]:
                            left = datetime.fromisoformat(m["reset"]).timestamp() - time.time()
                            ttl = min(ttl, max(0, left))
            except Exception:
                # Never propagate private client diagnostics or reuse an older successful sample.
                data, evidence, ttl = {}, {}, 15
            for pool in NATIVE.get(provider, ()):
                if pool in evidence:
                    self.signed[pool] = evidence[pool]
                else:
                    self.signed.pop(pool, None)
            self.cache[provider] = time.monotonic() + ttl, data
            if self.on_sample:
                for pool in NATIVE.get(provider, ()):
                    self.on_sample("claude" if pool == "antigravity_claude_gpt" else pool)
            return data

    async def read(self):
        rows = await asyncio.gather(*(self._get(p) for p in self.providers))
        return {key: value for group in rows for key, value in group.items()}
