"""Pure dispatch preview. Does not open sessions, assign jobs or access accounts."""
from dataclasses import dataclass
from datetime import datetime
from typing import Literal, Mapping

Mode = Literal["auto", "new", "reuse"]

@dataclass(frozen=True)
class Model:
    efforts: frozenset[str]
    can_new: bool
    can_reuse: bool
    owner_approval_required: bool = False

@dataclass(frozen=True)
class Session:
    id: str
    project: str
    task: str
    model: str
    effort: str
    resumable: bool = True

@dataclass(frozen=True)
class Quota:
    remaining: float | None
    source: str
    resets_at: datetime | None = None
    stale: bool = False

@dataclass(frozen=True)
class Request:
    role: str
    project: str
    task: str
    mode: Mode = "auto"
    model: str | None = None
    effort: str | None = None
    session_id: str | None = None

@dataclass(frozen=True)
class Decision:
    kind: Literal["new", "reuse", "blocked"]
    reason: str
    model: str | None = None
    effort: str | None = None
    session_id: str | None = None

def preview(request: Request, *, defaults: Mapping[str, tuple[str, str]],
            catalog: Mapping[str, Model], quotas: Mapping[str, Quota],
            sessions: tuple[Session, ...], owner_approved: bool = False) -> Decision:
    # The caller must source approvals and capabilities from the server, never browser input.
    if not all((request.project, request.task, request.role)) or request.mode not in (
        "auto", "new", "reuse"
    ):
        return Decision("blocked", "INVALID_REQUEST")
    role_default = defaults.get(request.role)
    if role_default is None:
        return Decision("blocked", "ROLE_DEFAULT_MISSING")
    model = request.model if request.model is not None else role_default[0]
    effort = (request.effort if request.effort is not None else
              role_default[1] if model == role_default[0] else None)
    def blocked(reason: str) -> Decision:
        return Decision("blocked", reason, model, effort)
    entry = catalog.get(model)
    if entry is None:
        return blocked("MODEL_UNKNOWN")
    if effort is None or effort not in entry.efforts:
        return blocked("EFFORT_UNSUPPORTED")
    if entry.owner_approval_required and not owner_approved:
        return blocked("APPROVAL_PENDING")
    quota = quotas.get(model)
    if (quota is None or quota.remaining is None or quota.stale or not quota.source
            or not 0 <= quota.remaining <= 100 or
            (quota.resets_at is not None and quota.resets_at <= datetime.now(quota.resets_at.tzinfo))):
        return blocked("QUOTA_UNKNOWN")
    if quota.remaining == 0:
        return blocked("QUOTA_EXHAUSTED")

    compatible = sorted(
        (s for s in sessions if s.resumable and (s.project, s.task, s.model, s.effort)
         == (request.project, request.task, model, effort)),
        key=lambda s: s.id
    )
    if request.mode == "new":
        if request.session_id is not None:
            return blocked("UNEXPECTED_SESSION")
    else:
        if request.mode == "reuse" and not request.session_id:
            return blocked("SESSION_REQUIRED")
        if request.session_id:
            candidate = next((s for s in compatible if s.id == request.session_id), None)
            if candidate is None:
                return blocked("SESSION_NOT_COMPATIBLE")
        else:
            candidate = compatible[0] if compatible else None
        if candidate and entry.can_reuse:
            return Decision("reuse", "COMPATIBLE_BINDING", model, effort, candidate.id)
        if request.mode == "reuse" or (candidate and request.session_id):
            return blocked("REUSE_UNSUPPORTED")
    if not entry.can_new:
        return blocked("NEW_UNSUPPORTED")
    return Decision("new", "EXPLICIT_NEW" if request.mode == "new" else "NO_REUSABLE_SESSION",
                    model, effort)

def quota_alert(before: Quota | None, after: Quota, threshold: float = 15) -> str | None:
    """Transition only; callers persist snapshots and deliver/deduplicate notifications."""
    if not 0 <= threshold <= 100:
        raise ValueError("threshold out of range")
    def known(q: Quota | None) -> bool:
        return bool(q and q.source and not q.stale and q.remaining is not None
                    and 0 <= q.remaining <= 100)
    if not known(after):
        return None
    was_known = known(before) and before.source == after.source
    if after.remaining <= threshold and (not was_known or before.remaining > threshold):
        return "QUOTA_LOW"
    if was_known and before.remaining <= threshold < after.remaining:
        return "QUOTA_RECOVERED"
    return None
