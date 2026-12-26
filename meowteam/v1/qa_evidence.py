"""Strict dispatch-scoped Antigravity model evidence inspection for independent QA verification.

Guarantees:
- Reads ONLY the bound conversation's `transcript.jsonl` (`model` metadata fields; NEVER raw `thinking`).
- Strictly requires an explicit `dispatch_id=<dispatch_id>` prompt marker (`USER_INPUT` or `SYSTEM_MESSAGE`)
  followed by model step(s) for THAT dispatch before any subsequent different `dispatch_id`.
- NEVER falls back to a timestamp window when the current `dispatch_id` marker is absent.
"""
from __future__ import annotations

import json
import os
from pathlib import Path
import re
from typing import Any

_SAFE_CONV_ID = re.compile(r"^[A-Za-z0-9._-]{3,128}$")
_DISPATCH_ID_MARKER_RE = re.compile(r"(?<![A-Za-z0-9_])dispatch_id=([A-Za-z0-9._-]+)")


def default_agy_brain_dir() -> Path:
    env = os.environ.get("MEOW_AGY_BRAIN_DIR", "").strip()
    if env:
        return Path(env)
    return Path.home() / ".gemini" / "antigravity" / "brain"


def parse_observed_antigravity_model(raw_model: str | None) -> tuple[str | None, str | None]:
    """Parse an observed Antigravity model string into `(canonical_family, observed_effort)`."""
    raw = (raw_model or "").strip().lower()
    if not raw:
        return None, None
    prefixes = (
        ("gemini-4-neon-", "gemini-neon"),
        ("gemini-neon-", "gemini-neon"),
        ("gemini-4-hydrogen-", "gemini-hydrogen"),
        ("gemini-hydrogen-", "gemini-hydrogen"),
        ("gemini-4-carbon-", "gemini-carbon"),
        ("claude-sonnet-5-5-", "claude-sonnet-5.5"),
        ("claude-sonnet-5.5-", "claude-sonnet-5.5"),
        ("claude-opus-5-5-", "claude-opus-5.5"),
        ("claude-opus-5.5-", "claude-opus-5.5"),
    )
    for pref, family in prefixes:
        if raw.startswith(pref):
            eff = raw[len(pref) :].strip() or None
            return family, eff
    exact = {
        "gemini-neon": "gemini-neon",
        "gemini-4-neon": "gemini-neon",
        "gemini-hydrogen": "gemini-hydrogen",
        "gemini-4-hydrogen": "gemini-hydrogen",
        "claude-sonnet-5.5": "claude-sonnet-5.5",
        "claude-opus-5.5": "claude-opus-5.5",
    }
    if raw in exact:
        return exact[raw], None
    return None, None


def inspect_dispatch_execution_model(
    *,
    brain_dir: Path,
    conversation_id: str,
    dispatch_id: str,
) -> dict[str, Any]:
    """Inspect ONLY execution records explicitly anchored to `dispatch_id` (zero time-window fallback)."""
    cid = (conversation_id or "").strip()
    did = (dispatch_id or "").strip()
    empty: dict[str, Any] = {
        "evidence_found": False,
        "marker_found": False,
        "step_count": 0,
        "observed_models": [],
        "observed_families": [],
        "observed_efforts": [],
        "primary_model": None,
        "primary_family": None,
        "primary_effort": None,
    }
    if not did or not _SAFE_CONV_ID.fullmatch(cid) or cid in (".", "..") or not brain_dir.is_dir():
        return empty
    root = brain_dir.resolve()
    tpath = (root / cid / ".system_generated" / "logs" / "transcript.jsonl").resolve()
    if root not in tpath.parents or not tpath.is_file():
        return empty

    try:
        raw_lines = tpath.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return empty

    records: list[dict[str, Any]] = []
    for ln in raw_lines:
        ln = ln.strip()
        if not ln:
            continue
        try:
            obj = json.loads(ln)
        except json.JSONDecodeError:
            continue
        if isinstance(obj, dict):
            records.append(obj)

    # Strictly require an exact `dispatch_id=<dispatch_id>` token match (`USER_INPUT` or `SYSTEM_MESSAGE`).
    # Extract the complete ID before comparing so prefix collisions (e.g. `qa-1` vs `qa-10`) never match,
    # and NEVER fall back to timestamp windows when the marker is missing.
    start_idx = -1
    end_idx = len(records)
    for i, rec in enumerate(records):
        if rec.get("type") not in ("USER_INPUT", "SYSTEM_MESSAGE"):
            continue
        extracted = _DISPATCH_ID_MARKER_RE.findall(str(rec.get("content") or ""))
        if not extracted:
            continue
        if did in extracted:
            if any(found != did for found in extracted) or i >= end_idx:
                # Multiple incompatible turn scopes are not proof of a single dispatch.
                return empty
            if start_idx < 0:
                start_idx = i
        elif start_idx >= 0 and end_idx == len(records):
            end_idx = i

    if start_idx < 0:
        return empty

    scoped_models: list[str] = []
    for rec in records[start_idx + 1 : end_idx]:
        # A USER_INPUT model field or a system label is a *selection*, not execution.
        if rec.get("type") != "PLANNER_RESPONSE":
            continue
        mod = rec.get("model")
        if isinstance(mod, str) and mod.strip():
            scoped_models.append(mod.strip())

    if not scoped_models:
        return {**empty, "marker_found": True}

    unique_models: list[str] = []
    families: list[str] = []
    efforts: list[str] = []
    for mod in scoped_models:
        if mod not in unique_models:
            unique_models.append(mod)
        fam, eff = parse_observed_antigravity_model(mod)
        if fam and fam not in families:
            families.append(fam)
        if eff and eff not in efforts:
            efforts.append(eff)

    return {
        "evidence_found": True,
        "marker_found": True,
        "scope_matched_by": "dispatch_id_marker",
        "step_count": len(scoped_models),
        "observed_models": unique_models,
        "observed_families": families,
        "observed_efforts": efforts,
        "primary_model": unique_models[-1],
        "primary_family": families[-1] if families else None,
        "primary_effort": efforts[-1] if efforts else None,
    }
