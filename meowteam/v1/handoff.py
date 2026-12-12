"""Shared session handoff packet builder, sanitizer, and parameter audit helpers.

Guarantees:
1. Handoff packets reference ONLY public task state, verified progress, public
   events/evidence references, repo/workspace/SHA anchors, todos, constraints,
   and explicit next steps.
2. Raw chain-of-thought keys (`thinking`, `reasoning`, `thought`,
   `encrypted_content`, `chain_of_thought`) are strictly rejected if supplied.
3. Parameter verification strictly distinguishes `MATCHED`, `DEVIATED`,
   `MISMATCH`, and `UNKNOWN` (never copies requested values as observed!).
"""
from __future__ import annotations

import hashlib
import json
from typing import Any

from .profiles import ASTRA_ID

HANDOFF_TRIGGER_REASONS = (
    "PHASE_COMPLETED",
    "CONTEXT_LIMIT",
    "CONSECUTIVE_FAILURES",
    "REPO_EVIDENCE_CONFLICT",
    "MODEL_OR_EFFORT_SWITCH",
)

FORBIDDEN_PRIVATE_KEYS = frozenset(
    {
        "thinking",
        "reasoning",
        "thought",
        "raw_thinking",
        "raw_reasoning",
        "encrypted_content",
        "chain_of_thought",
        "cot",
    }
)


def canonical_packet_hash(packet: dict[str, Any]) -> str:
    raw = json.dumps(packet, sort_keys=True, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(raw).hexdigest()


def assert_no_private_thought_fields(obj: Any, path: str = "root") -> None:
    """Recursively reject any forbidden private reasoning/thinking keys."""
    if isinstance(obj, dict):
        for k, v in obj.items():
            low = str(k).strip().lower()
            if low in FORBIDDEN_PRIVATE_KEYS:
                raise ValueError(f"FORBIDDEN_PRIVATE_EVIDENCE:交接包禁止包含原始思考字段 {path}.{k}")
            assert_no_private_thought_fields(v, f"{path}.{k}")
    elif isinstance(obj, list):
        for idx, item in enumerate(obj):
            assert_no_private_thought_fields(item, f"{path}[{idx}]")


def _clean_str_list(items: list[str] | None, *, max_items: int = 20, max_len: int = 400) -> list[str]:
    if not items:
        return []
    out: list[str] = []
    for raw in items[:max_items]:
        if not isinstance(raw, str):
            raise ValueError("INVALID_REQUEST:列表字段仅接受字符串")
        cleaned = raw.strip()
        if cleaned:
            out.append(cleaned[:max_len])
    return out


def build_handoff_packet(
    *,
    task: dict[str, Any],
    from_attempt: dict[str, Any],
    from_external_session_ref: str,
    trigger_reason: str,
    trigger_detail: str = "",
    workspace_path: str = "",
    candidate_commit_sha: str = "",
    verified_progress: list[str] | None = None,
    evidence_refs: list[str] | None = None,
    public_event_refs: list[dict[str, Any]] | None = None,
    todos: list[str] | None = None,
    constraints: list[str] | None = None,
    next_step: str = "",
) -> tuple[dict[str, Any], str]:
    """Construct a minimal, verifiable, public-only handoff packet and its canonical SHA-256."""
    reason = (trigger_reason or "").strip().upper()
    if reason not in HANDOFF_TRIGGER_REASONS:
        raise ValueError(f"INVALID_HANDOFF_REASON:不支持的交接原因 {trigger_reason}")

    clean_next = (next_step or "").strip()
    if not clean_next:
        raise ValueError("INVALID_REQUEST:交接包必须包含明确的 next_step")

    eff_workspace = (workspace_path or str(from_attempt.get("workspace_path") or "")).strip()
    eff_candidate = (
        candidate_commit_sha
        or str(from_attempt.get("commit_sha") or "")
        or str(task.get("verified_commit_sha") or "")
    ).strip()

    task_constraints = list(task.get("acceptance_criteria") or [])
    merged_constraints = _clean_str_list(constraints, max_items=20, max_len=400)
    for c in task_constraints:
        c_str = str(c).strip()
        if c_str and c_str not in merged_constraints:
            merged_constraints.append(c_str[:400])
    single_writer_rule = "单写约束：恢复执行前须先确认工作区路径与实际 Git HEAD/SHA 与交接包一致，禁止与原会话并发写同一任务。"
    if single_writer_rule not in merged_constraints:
        merged_constraints.append(single_writer_rule)

    clean_evidence_refs = _clean_str_list(evidence_refs, max_items=30, max_len=500)
    if from_attempt.get("evidence_ref"):
        ref = str(from_attempt["evidence_ref"]).strip()
        if ref and ref not in clean_evidence_refs:
            clean_evidence_refs.append(ref)

    safe_public_events: list[dict[str, Any]] = []
    for ev in (public_event_refs or [])[-20:]:
        if not isinstance(ev, dict):
            continue
        safe_public_events.append(
            {
                "seq": int(ev.get("seq") or 0),
                "event_id": str(ev.get("event_id") or ""),
                "event_type": str(ev.get("event_type") or ""),
                "created_at": str(ev.get("created_at") or ""),
                "evidence_ref": str(ev.get("evidence_ref") or ""),
            }
        )

    packet: dict[str, Any] = {
        "schema_version": "1",
        "task_id": str(task["task_id"]),
        "objective": str(task.get("objective") or ""),
        "repo_ref": str(task.get("repo_ref") or ""),
        "base_sha": str(task.get("base_sha") or ""),
        "verify_cmd_id": str(task.get("verify_cmd_id") or ""),
        "workspace_path": eff_workspace,
        "candidate_commit_sha": eff_candidate,
        "from_attempt_id": str(from_attempt["attempt_id"]),
        "from_session_id": str(from_attempt.get("session_id") or ""),
        "from_external_session_ref": (from_external_session_ref or "").strip(),
        "from_requested_model": str(from_attempt.get("model_id") or ""),
        "from_requested_effort": str(from_attempt.get("effort") or ""),
        "from_observed_model": str(from_attempt.get("observed_model") or "UNKNOWN"),
        "from_observed_effort": str(from_attempt.get("observed_effort") or "UNKNOWN"),
        "trigger_reason": reason,
        "trigger_detail": (trigger_detail or "").strip()[:500],
        "verified_progress": _clean_str_list(verified_progress, max_items=20, max_len=400),
        "evidence_refs": clean_evidence_refs,
        "public_events": safe_public_events,
        "todos": _clean_str_list(todos, max_items=20, max_len=400),
        "constraints": merged_constraints,
        "next_step": clean_next[:500],
        "require_repo_confirmation_before_continue": True,
    }
    assert_no_private_thought_fields(packet)
    return packet, canonical_packet_hash(packet)


def normalize_observed_model_family(raw_model: str | None) -> str:
    """Normalize client-reported model names into canonical family IDs for honest comparison."""
    raw = (raw_model or "").strip().lower()
    if not raw or raw == "unknown":
        return "UNKNOWN"
    prefixes = (
        ("gemini-4-neon", "gemini-neon"),
        ("gemini-neon", "gemini-neon"),
        ("gemini-4-hydrogen", "gemini-hydrogen"),
        ("gemini-hydrogen", "gemini-hydrogen"),
        ("gemini-4-carbon", "gemini-carbon"),
        ("claude-sonnet-5-5", "claude-sonnet-5.5"),
        ("claude-sonnet-5.5", "claude-sonnet-5.5"),
        ("claude-opus-5-5", "claude-opus-5.5"),
        ("claude-opus-5.5", "claude-opus-5.5"),
        ("deepseek-flash", "deepseek-v4.1-flash-1017"),
        ("deepseek-v4.1-flash", "deepseek-v4.1-flash-1017"),
        ("gpt-6.2-sol", "gpt-6.2-sol"),
        (ASTRA_ID, ASTRA_ID),
        ("gpt-6-luna", "gpt-6-luna"),
    )
    for pref, canon in prefixes:
        if raw == pref or raw.startswith(pref + "-"):
            return canon
    return raw


def evaluate_param_verification(
    *,
    requested_model: str,
    requested_effort: str,
    observed_model: str | None,
    observed_effort: str | None,
) -> dict[str, Any]:
    """Compare requested vs observed model/effort honestly; unverifiable fields become UNKNOWN."""
    req_m = (requested_model or "").strip().lower()
    req_e = (requested_effort or "").strip().lower()
    obs_m_raw = (observed_model or "").strip()
    obs_e_raw = (observed_effort or "").strip()

    obs_m = obs_m_raw if obs_m_raw and obs_m_raw.upper() != "UNKNOWN" else "UNKNOWN"
    obs_e = obs_e_raw.lower() if obs_e_raw and obs_e_raw.upper() != "UNKNOWN" else "UNKNOWN"

    if obs_m == "UNKNOWN":
        return {
            "requested_model": req_m,
            "requested_effort": req_e,
            "observed_model": "UNKNOWN",
            "observed_family": "UNKNOWN",
            "observed_effort": obs_e,
            "status": "UNKNOWN",
            "model_matched": None,
            "effort_matched": None if obs_e == "UNKNOWN" else (obs_e == req_e),
        }

    obs_fam = normalize_observed_model_family(obs_m)
    model_matched = obs_fam == req_m
    if not model_matched:
        return {
            "requested_model": req_m,
            "requested_effort": req_e,
            "observed_model": obs_m,
            "observed_family": obs_fam,
            "observed_effort": obs_e,
            "status": "MISMATCH",
            "model_matched": False,
            "effort_matched": None if obs_e == "UNKNOWN" else (obs_e == req_e),
        }

    if obs_e == "UNKNOWN":
        return {
            "requested_model": req_m,
            "requested_effort": req_e,
            "observed_model": obs_m,
            "observed_family": obs_fam,
            "observed_effort": "UNKNOWN",
            "status": "UNKNOWN",
            "model_matched": True,
            "effort_matched": None,
        }

    effort_matched = obs_e == req_e
    return {
        "requested_model": req_m,
        "requested_effort": req_e,
        "observed_model": obs_m,
        "observed_family": obs_fam,
        "observed_effort": obs_e,
        "status": "MATCHED" if effort_matched else "DEVIATED",
        "model_matched": True,
        "effort_matched": effort_matched,
    }
