#!/usr/bin/env python3
"""校验并聚合 RFC 评审文件。用法：
    python scripts/aggregate_rfc_reviews.py --check <rfc_dir>
    python scripts/aggregate_rfc_reviews.py <rfc_dir>
"""
from __future__ import annotations

import argparse
import json
import re
import sys
from pathlib import Path

BLOCK = re.compile(r"<!--\s*rfc-review\s*(\{.*?\})\s*-->", re.S)
SEVERITIES = {"blocker", "high", "medium", "low"}
RECOMMENDATIONS = {"accept", "accept_with_changes", "request_changes"}
REQUIRED = ["schema_version", "rfc_id", "rfc_commit", "reviewer",
            "submitted_at", "recommendation", "findings"]
REVIEWER_REQUIRED = ["github_actor", "declared_model", "runtime",
                     "trust_level", "session_reference"]
FINDING_REQUIRED = ["id", "severity", "section", "problem", "suggestion", "evidence"]


def load_review(path: Path):
    text = path.read_text(encoding="utf-8")
    match = BLOCK.search(text)
    if not match:
        return None, f"{path.name}: 缺少 <!-- rfc-review ... --> 机读块"
    try:
        return json.loads(match.group(1)), None
    except json.JSONDecodeError as exc:
        return None, f"{path.name}: 机读块不是合法 JSON（{exc}）"


def validate(name: str, data: dict) -> list[str]:
    errors: list[str] = []
    for key in REQUIRED:
        if key not in data:
            errors.append(f"{name}: 缺少字段 {key}")
    if data.get("recommendation") not in RECOMMENDATIONS:
        errors.append(f"{name}: recommendation 不在允许值内")
    if not re.fullmatch(r"[0-9a-f]{40}", str(data.get("rfc_commit", ""))):
        errors.append(f"{name}: rfc_commit 必须是 40 位小写十六进制")
    reviewer = data.get("reviewer") or {}
    for key in REVIEWER_REQUIRED:
        if key not in reviewer:
            errors.append(f"{name}: reviewer 缺少 {key}")
    if reviewer.get("trust_level") not in {"T1-Account", "T1-TEE", "T2", "T3"}:
        errors.append(f"{name}: trust_level 不在允许值内")
    ids: set[str] = set()
    findings = data.get("findings")
    if not findings:
        errors.append(f"{name}: findings 不能为空")
    for finding in findings or []:
        for key in FINDING_REQUIRED:
            if key not in finding:
                errors.append(f"{name}: finding 缺少 {key}")
        if finding.get("severity") not in SEVERITIES:
            errors.append(f"{name}: severity 不在允许值内")
        ids.add(finding.get("id"))
    for blocker in data.get("blockers") or []:
        if blocker not in ids:
            errors.append(f"{name}: blocker {blocker} 不在 findings 中")
    return errors


def collect(rfc_dir: Path):
    reviews = sorted((rfc_dir / "reviews").glob("*.md"))
    reviews = [p for p in reviews if not p.name.startswith("_")]
    loaded, errors = [], []
    for path in reviews:
        data, message = load_review(path)
        if message:
            errors.append(message)
            continue
        errors.extend(validate(path.name, data))
        loaded.append((path.stem, data))
    return loaded, errors


def render(rfc_dir: Path, loaded) -> str:
    lines = ["# RFC %04d 评审汇总（自动生成，请勿手写）" % int(loaded[0][1]["rfc_id"]) if loaded else "# 评审汇总",
             "",
             "评审对象 commit：" + (loaded[0][1]["rfc_commit"] if loaded else "无"),
             "",
             "| 评审者 | 声明模型 | 信任等级 | 结论 | blocker |",
             "| --- | --- | --- | --- | --- |"]
    blocked = []
    for stem, data in loaded:
        reviewer = data["reviewer"]
        blockers = data.get("blockers") or []
        blocked.extend(f"{stem}:{item}" for item in blockers)
        lines.append("| {stem} | {model} | {trust} | {rec} | {blockers} |".format(
            stem=stem,
            model=reviewer.get("declared_model", ""),
            trust=reviewer.get("trust_level", ""),
            rec=data.get("recommendation", ""),
            blockers=", ".join(blockers) or "-",
        ))
    lines += ["", "## 未关闭的 blocker", ""]
    lines += [f"- {item}" for item in blocked] or ["- 无"]
    lines += ["", "## 分歧与未决问题", ""]
    for stem, data in loaded:
        for item in data.get("disagreements") or []:
            lines.append(f"- [{stem}] 分歧：{item}")
        for item in data.get("open_questions") or []:
            lines.append(f"- [{stem}] 未决：{item}")
    if not any((data.get("disagreements") or data.get("open_questions")) for _, data in loaded):
        lines.append("- 无")
    lines.append("")
    return "\n".join(lines)


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("rfc_dir", type=Path)
    parser.add_argument("--check", action="store_true", help="只校验，不写 decisions.md")
    args = parser.parse_args()
    if not (args.rfc_dir / "reviews").is_dir():
        print(f"找不到 {args.rfc_dir / 'reviews'}", file=sys.stderr)
        return 2
    loaded, errors = collect(args.rfc_dir)
    if errors:
        for item in errors:
            print("ERROR " + item, file=sys.stderr)
        return 1
    if not loaded:
        print("没有可聚合的评审", file=sys.stderr)
        return 1
    if not args.check:
        (args.rfc_dir / "decisions.md").write_text(render(args.rfc_dir, loaded), encoding="utf-8")
        print(f"已生成 {args.rfc_dir / 'decisions.md'}")
    else:
        print(f"校验通过：{len(loaded)} 份评审")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
