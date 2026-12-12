"""Local display only. Never feed these unsigned values into budget decisions."""
import json
import math
from datetime import datetime, timezone, timedelta
from pathlib import Path

LIMIT = 8 * 1024 * 1024
CST = timezone(timedelta(hours=8))
GROUPS = {"gemini models": "gemini", "gemini": "gemini",
          "claude and gpt models": "antigravity_claude_gpt",
          "claude/gpt": "antigravity_claude_gpt"}


def number(x, maximum=2**53-1):
    if type(x) not in (float, int) or not 0 <= x <= maximum or not math.isfinite(x):
        raise ValueError("invalid number")
    return x


def stamp(ms, now):
    at = datetime.fromtimestamp(number(ms) / 1000, timezone.utc)
    if not 0 < ms or at > now:
        raise ValueError("invalid observation time")
    return at


def windows(doc, now, gemini):
    at = stamp(doc["observedAt"], now)
    if doc.get("ok") is not True or not isinstance(doc["windows"], list):
        return {}
    result = {}
    seen = set()
    for item in doc["windows"]:
        pool = GROUPS.get(item["group"].strip().casefold()) if gemini else "work_codex"
        if not pool:
            continue
        minutes = item["minutes"]
        if type(minutes) is not int or not 0 < minutes <= 525600:
            continue
        if (pool, minutes) in seen:
            raise ValueError("ambiguous window")
        seen.add((pool, minutes))
        remaining = number(item["remaining"], 100)
        reset = item.get("resetsAt")
        if reset is not None:
            reset = datetime.fromtimestamp(number(reset), timezone.utc)
        historical = (doc.get("queryOk") is not True or (now-at).total_seconds() >= 120
                      or (reset is not None and reset <= now))
        row = result.setdefault(pool, {"source": "Gemini 娘" if gemini else "GPT 娘 · Codex",
                                       "at": at.isoformat(), "metrics": []})
        label = {300: "5 小时", 10080: "每周", 43200: "30 天"}.get(minutes, f"{minutes} 分钟")
        row["metrics"].append({"minutes": minutes, "label": label, "value": remaining, "unit": "%",
                               "historical": historical, "reset": reset.isoformat() if reset else None})
    for row in result.values():
        row["metrics"].sort(key=lambda metric: metric["minutes"])
    return result


def wallet(doc, now):
    ledger = doc["accounting"]
    book = ledger["books"][ledger["active"]]
    if book["currency"] != "CNY":
        return {}
    at = stamp(book["lastAt"], now)
    date = at.astimezone(CST).date()
    day = book["days"][date.isoformat()]
    if day["lastAt"] != book["lastAt"]:
        return {}

    def units(value):
        if type(value) is not int:
            raise ValueError("invalid ledger units")
        return number(value)

    balance = units(day["lastUnits"])
    debit = units(day["debitUnits"])
    credit = units(day["creditUnits"])
    fix = day.get("correction")
    if fix is not None:
        debit = units(debit - units(fix["debitUnits"])) + units(fix["amountUnits"])
        credit = units(credit - units(fix["creditUnits"]))
    items = [("余额", balance)]
    if date == now.astimezone(CST).date():
        items.append(("今日已用估算" + ("（入账待核对）" if credit else ""), debit))
    return {"deepseek": {"source": "小鲸鱼 · 当前账本", "at": at.isoformat(),
                         "metrics": [{"label": k, "value": v / 100000000, "unit": "CNY",
                                      "historical": (now-at).total_seconds() >= 120} for k, v in items]}}


def read_widgets(home: Path, now=None):
    now = now or datetime.now(timezone.utc)
    local = home / "AppData/Local"
    out = {}
    for path, parse in (
        (local / "GeminiNiangWidget/status.json", lambda d: windows(d, now, True)),
        (local / "GPTNiangUsage/state/status.json", lambda d: windows(d, now, False)),
        (home / ".dsh/.dshw-usage.json", lambda d: wallet(d, now)),
    ):
        try:
            if not path.resolve(strict=True).is_relative_to(home.resolve()) or not path.is_file():
                continue
            with path.open("rb") as stream:
                raw = stream.read(LIMIT+1)
            if len(raw) <= LIMIT:
                out.update(parse(json.loads(raw.decode("utf-8-sig"))))
        except (OSError, ValueError, TypeError, KeyError, AttributeError, OverflowError, RuntimeError):
            continue
    return out
