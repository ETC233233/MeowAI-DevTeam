"""Strict frozen loader and validator for V1 model_profiles.json."""
from __future__ import annotations

from dataclasses import dataclass, replace
import json
from pathlib import Path
from typing import Any

DEFAULT_PROFILES_PATH = Path(__file__).with_name("model_profiles.json")

TASK_KINDS = ("core_engine", "bridge", "integration", "bugfix", "regression_test", "unit_test", "repo_scan")

REQUIRED_MODEL_FIELDS = (
    "provider",
    "model_id",
    "pool",
    "role",
    "status",
    "default_effort",
    "escalation",
    "allowed_task_types",
)

# Shared by the desktop, CLI, handoff audit and cockpit.
# Harness account auth is independent of the wallet query and deepseek-official.
DSH_EXECUTION_PROVIDER = "deepseek-account"
ASTRA_ID = "gpt-6.3-astra"
ASTRA_LABEL = ASTRA_ID.replace("gpt-", "GPT-").replace("-astra", " Astra")

EFFORT_ORDER: tuple[str, ...] = ("low", "medium", "high", "xhigh", "max")
VALID_TIERS: tuple[str, ...] = ("daily_driver", "heavy_hitter", "fast_helper", "owner_approval")


def effort_rank(effort: str) -> int:
    clean = str(effort or "medium").strip().lower()
    return EFFORT_ORDER.index(clean) if clean in EFFORT_ORDER else 1


def resolve_stage_effort(
    profile: "ModelProfile",
    *,
    stage: str = "dev",
    lane: str = "L1_STANDARD",
    brownout: bool = False,
) -> str:
    """Resolve stage-appropriate effort clamped by model ceiling and brownout policy."""
    supported = [e.strip().lower() for e in profile.supported_efforts] or [profile.default_effort]
    ceiling = (profile.max_effort_ceiling or supported[-1]).strip().lower()
    ceiling_rank = effort_rank(ceiling)
    allowed = [e for e in supported if effort_rank(e) <= ceiling_rank] or [supported[0]]

    clean_stage = str(stage or "dev").strip().lower()
    clean_lane = str(lane or "L1_STANDARD").strip().upper()
    if clean_stage in ("scan", "readonly", "repo_scan") or clean_lane == "L0_READONLY":
        target = "low"
    elif clean_stage in ("qa", "review", "plan") or clean_lane == "L2_HIGH_RISK":
        target = "high"
    else:
        target = "medium"

    if brownout and clean_stage not in ("qa", "review") and clean_lane != "L2_HIGH_RISK":
        if effort_rank(target) > effort_rank("medium"):
            target = "medium"

    if target in allowed:
        return target
    target_rank = effort_rank(target)
    at_or_below = [e for e in allowed if effort_rank(e) <= target_rank]
    if at_or_below:
        return max(at_or_below, key=effort_rank)
    return min(allowed, key=effort_rank)


MODEL_ALIASES: dict[str, str] = {
    "neon": "gemini-neon",
    "gemini-neon": "gemini-neon",
    "hydrogen": "gemini-hydrogen",
    "gemini-hydrogen": "gemini-hydrogen",
    "carbon": "gemini-carbon",
    "gemini-carbon": "gemini-carbon",
    "sol": "gpt-6.2-sol",
    "gpt-6.2-sol": "gpt-6.2-sol",
    "astra": ASTRA_ID,
    "luna": "gpt-6-luna",
    "gpt-6-luna": "gpt-6-luna",
    "deepseek": "deepseek-v4.1-flash-1017",
    "deepseek-flash": "deepseek-v4.1-flash-1017",
    "deepseek-1214": "deepseek-v4.1-flash-1017",
    "deepseek-v4.1-flash-1214": "deepseek-v4.1-flash-1017",
    "deepseek-v4.1-flash-1017": "deepseek-v4.1-flash-1017",
    "claude": "claude-sonnet-5.5",
    "claude-sonnet-5.5": "claude-sonnet-5.5",
    "claude-opus-5.5": "claude-opus-5.5",
}


@dataclass(frozen=True)
class ModelProfile:
    provider: str
    model_id: str
    pool: str
    role: str
    status: str
    default_effort: str
    supported_efforts: tuple[str, ...]
    escalation: dict[str, Any] | None
    allowed_task_types: tuple[str, ...]
    client_app: str = ""
    display_name: str = ""
    agentapi_model: str = ""
    tier: str = "daily_driver"
    max_effort_ceiling: str = ""
    cua_enabled: bool = False


class ModelProfilesRegistry:
    """Read-only registry validating explicit model/effort requests without silent swapping."""

    def __init__(
        self,
        *,
        schema_version: str,
        phase: str,
        active_route_models: tuple[str, ...],
        profiles: dict[str, ModelProfile],
        qa_route_models: tuple[str, ...] = (),
    ) -> None:
        self.schema_version = schema_version
        self.phase = phase
        self.active_route_models = active_route_models
        self.qa_route_models = qa_route_models
        self._profiles = dict(profiles)

    def get(self, raw_model: str) -> ModelProfile | None:
        if not isinstance(raw_model, str) or not raw_model.strip():
            return None
        key = raw_model.strip().lower()
        canonical = MODEL_ALIASES.get(key, key)
        return self._profiles.get(canonical)

    def resolve_for_dispatch(
        self,
        requested_model: str,
        requested_effort: str | None = None,
    ) -> tuple[ModelProfile, str]:
        """Resolve model and effort strictly; raises ValueError with machine code on any mismatch."""
        profile = self.get(requested_model)
        if profile is None:
            raise ValueError(f"MODEL_UNKNOWN:{requested_model}")
        if profile.status == "PAUSED":
            raise ValueError(f"MODEL_PAUSED:{profile.model_id}")
        if profile.model_id not in self.active_route_models or profile.status != "ACTIVE":
            raise ValueError(f"ROUTE_NOT_ENABLED_IN_STAGE_1:{profile.model_id}")
        effort = (requested_effort or profile.default_effort).strip().lower()
        if effort not in profile.supported_efforts:
            raise ValueError(f"UNSUPPORTED_EFFORT:{profile.model_id}:{effort}")
        ceiling = (profile.max_effort_ceiling or "").strip().lower()
        if ceiling and effort_rank(effort) > effort_rank(ceiling):
            raise ValueError(f"EFFORT_ABOVE_CEILING:{profile.model_id}:{effort}:{ceiling}")
        return profile, effort

    def resolve_for_qa_dispatch(
        self,
        requested_model: str = "gemini-hydrogen",
        requested_effort: str | None = None,
        *,
        executor_model_id: str | None = None,
    ) -> tuple[ModelProfile, str]:
        """Resolve dedicated independent QA reviewer (never falls back to original executor)."""
        profile = self.get(requested_model)
        if profile is None:
            raise ValueError(f"MODEL_UNKNOWN:{requested_model}")
        if profile.status == "PAUSED":
            raise ValueError(f"MODEL_PAUSED:{profile.model_id}")
        if executor_model_id and profile.model_id == executor_model_id.strip().lower():
            raise ValueError(f"SELF_REVIEW_FORBIDDEN:{profile.model_id}")
        if profile.model_id not in self.qa_route_models or "qa_review" not in profile.allowed_task_types:
            raise ValueError(f"QA_ROUTE_ONLY:{profile.model_id}")
        if profile.status != "ACTIVE" or profile.model_id not in self.active_route_models:
            raise ValueError(f"QA_REVIEWER_UNAVAILABLE:{profile.model_id}")
        effort = (requested_effort or profile.default_effort).strip().lower()
        if effort not in profile.supported_efforts:
            raise ValueError(f"UNSUPPORTED_EFFORT:{profile.model_id}:{effort}")
        ceiling = (profile.max_effort_ceiling or "").strip().lower()
        if ceiling and effort_rank(effort) > effort_rank(ceiling):
            raise ValueError(f"EFFORT_ABOVE_CEILING:{profile.model_id}:{effort}:{ceiling}")
        return profile, effort

    def list_profiles(self) -> list[dict[str, Any]]:
        out = []
        for p in self._profiles.values():
            ceiling = p.max_effort_ceiling or (p.supported_efforts[-1] if p.supported_efforts else p.default_effort)
            out.append(
                {
                    "provider": p.provider,
                    "model_id": p.model_id,
                    "pool": p.pool,
                    "role": p.role,
                    "tier": p.tier,
                    "status": p.status,
                    "default_effort": p.default_effort,
                    "max_effort_ceiling": ceiling,
                    "supported_efforts": list(p.supported_efforts),
                    "escalation": p.escalation,
                    "allowed_task_types": list(p.allowed_task_types),
                    "client_app": p.client_app,
                    "display_name": p.display_name or p.model_id,
                    "agentapi_model": p.agentapi_model,
                    "cua_enabled": p.cua_enabled,
                }
            )
        return out

    def with_model_enabled(self, raw_model: str, enabled: bool) -> "ModelProfilesRegistry":
        """Return a new immutable registry with one model enabled (ACTIVE) or paused (PAUSED)."""
        profile = self.get(raw_model)
        if profile is None:
            raise ValueError(f"MODEL_UNKNOWN:{raw_model}")
        mid = profile.model_id
        profiles = dict(self._profiles)
        active = list(self.active_route_models)
        qa = list(self.qa_route_models)
        if enabled:
            pool = profile.pool
            if not pool and mid.startswith("gpt-"):
                pool = "work_codex"
            allowed = tuple(
                dict.fromkeys(
                    (
                        *profile.allowed_task_types,
                        "core_engine",
                        "bridge",
                        "integration",
                        "bugfix",
                        "regression_test",
                        "unit_test",
                        "repo_scan",
                        "qa_review",
                    )
                )
            )
            profiles[mid] = replace(
                profile,
                status="ACTIVE",
                pool=pool,
                allowed_task_types=allowed,
            )
            if mid not in active:
                active.append(mid)
            if mid not in qa:
                qa.append(mid)
        else:
            profiles[mid] = replace(profile, status="PAUSED")
            active = [m for m in active if m != mid]
            qa = [m for m in qa if m != mid]
        return ModelProfilesRegistry(
            schema_version=self.schema_version,
            phase=self.phase,
            active_route_models=tuple(active),
            qa_route_models=tuple(qa),
            profiles=profiles,
        )

    def with_model_effort(self, raw_model: str, effort: str) -> "ModelProfilesRegistry":
        """Return a new immutable registry with one model's default_effort updated."""
        profile = self.get(raw_model)
        if profile is None:
            raise ValueError(f"MODEL_UNKNOWN:{raw_model}")
        clean_effort = str(effort or "").strip().lower()
        if clean_effort not in profile.supported_efforts:
            raise ValueError(f"UNSUPPORTED_EFFORT:{profile.model_id}:{clean_effort}")
        ceiling = (profile.max_effort_ceiling or "").strip().lower()
        if ceiling and effort_rank(clean_effort) > effort_rank(ceiling):
            raise ValueError(f"EFFORT_ABOVE_CEILING:{profile.model_id}:{clean_effort}:{ceiling}")
        profiles = dict(self._profiles)
        profiles[profile.model_id] = replace(profile, default_effort=clean_effort)
        return ModelProfilesRegistry(
            schema_version=self.schema_version,
            phase=self.phase,
            active_route_models=self.active_route_models,
            qa_route_models=self.qa_route_models,
            profiles=profiles,
        )

    def with_model_effort_ceiling(self, raw_model: str, ceiling: str | None) -> "ModelProfilesRegistry":
        """Return a new immutable registry with one model's max_effort_ceiling updated (None/'' clears)."""
        profile = self.get(raw_model)
        if profile is None:
            raise ValueError(f"MODEL_UNKNOWN:{raw_model}")
        clean_ceiling = str(ceiling or "").strip().lower()
        new_default = profile.default_effort
        if clean_ceiling:
            if clean_ceiling not in profile.supported_efforts:
                raise ValueError(f"UNSUPPORTED_EFFORT:{profile.model_id}:{clean_ceiling}")
            if effort_rank(new_default) > effort_rank(clean_ceiling):
                new_default = clean_ceiling
        profiles = dict(self._profiles)
        profiles[profile.model_id] = replace(
            profile, max_effort_ceiling=clean_ceiling, default_effort=new_default
        )
        return ModelProfilesRegistry(
            schema_version=self.schema_version,
            phase=self.phase,
            active_route_models=self.active_route_models,
            qa_route_models=self.qa_route_models,
            profiles=profiles,
        )

    def with_model_tier(self, raw_model: str, tier: str) -> "ModelProfilesRegistry":
        """Return a new immutable registry with one model's role tier updated."""
        profile = self.get(raw_model)
        if profile is None:
            raise ValueError(f"MODEL_UNKNOWN:{raw_model}")
        clean_tier = str(tier or "").strip().lower()
        if clean_tier not in VALID_TIERS:
            raise ValueError(f"INVALID_TIER:{profile.model_id}:{clean_tier}")
        profiles = dict(self._profiles)
        profiles[profile.model_id] = replace(profile, tier=clean_tier)
        return ModelProfilesRegistry(
            schema_version=self.schema_version,
            phase=self.phase,
            active_route_models=self.active_route_models,
            qa_route_models=self.qa_route_models,
            profiles=profiles,
        )


def apply_model_toggles(
    registry: ModelProfilesRegistry,
    toggles: dict[str, Any],
) -> ModelProfilesRegistry:
    """Apply persisted Owner model enable/disable, tier, ceiling, and default_effort overrides."""
    current = registry
    for raw_id, entry in (toggles or {}).items():
        if not isinstance(raw_id, str) or current.get(raw_id) is None:
            continue
        if isinstance(entry, bool):
            current = current.with_model_enabled(raw_id, entry)
        elif isinstance(entry, dict):
            if isinstance(entry.get("enabled"), bool):
                current = current.with_model_enabled(raw_id, entry["enabled"])
            tier = entry.get("tier")
            if isinstance(tier, str) and tier.strip():
                try:
                    current = current.with_model_tier(raw_id, tier)
                except ValueError:
                    pass
            ceil = entry.get("max_effort_ceiling")
            if isinstance(ceil, str) and ceil.strip():
                try:
                    current = current.with_model_effort_ceiling(raw_id, ceil)
                except ValueError:
                    pass
            eff = entry.get("default_effort")
            if isinstance(eff, str) and eff.strip():
                try:
                    current = current.with_model_effort(raw_id, eff)
                except ValueError:
                    pass
    return current


def load_model_profiles(
    path: Path | None = None,
    *,
    enable_deepseek_dispatch: bool = False,
    enable_codex_dispatch: bool = False,
    enable_flagship_models: bool = False,
    enable_claude_dispatch: bool = False,
) -> ModelProfilesRegistry:
    target = path or DEFAULT_PROFILES_PATH
    raw = json.loads(target.read_text(encoding="utf-8"))
    if not isinstance(raw, dict) or str(raw.get("schema_version", "")).strip() != "1":
        raise ValueError("Invalid model_profiles.json schema_version")
    models_raw = raw.get("models")
    if not isinstance(models_raw, list) or not models_raw:
        raise ValueError("model_profiles.json must define non-empty models list")
    profiles: dict[str, ModelProfile] = {}
    for item in models_raw:
        if not isinstance(item, dict):
            raise ValueError("Invalid model entry in model_profiles.json")
        for field in REQUIRED_MODEL_FIELDS:
            if field not in item:
                raise ValueError(f"Missing required model profile field: {field}")
        model_id = str(item["model_id"]).strip().lower()
        if not model_id or model_id in profiles:
            raise ValueError(f"Empty or duplicate model_id: {model_id}")
        default_effort = str(item["default_effort"]).strip().lower()
        supported = tuple(str(e).strip().lower() for e in (item.get("supported_efforts") or [default_effort]))
        if default_effort not in supported:
            raise ValueError(f"default_effort {default_effort} not in supported_efforts for {model_id}")
        tier = str(item.get("tier") or "daily_driver").strip().lower()
        if tier not in VALID_TIERS:
            tier = "daily_driver"
        raw_ceiling = str(item.get("max_effort_ceiling") or "").strip().lower()
        if raw_ceiling and raw_ceiling not in supported:
            raise ValueError(f"max_effort_ceiling {raw_ceiling} not in supported_efforts for {model_id}")
        profiles[model_id] = ModelProfile(
            provider=str(item["provider"]).strip(),
            model_id=model_id,
            pool=str(item["pool"]).strip(),
            role=str(item["role"]).strip(),
            status=str(item["status"]).strip(),
            default_effort=default_effort,
            supported_efforts=supported,
            escalation=item["escalation"],
            allowed_task_types=tuple(str(t).strip() for t in item["allowed_task_types"]),
            client_app=str(item.get("client_app") or "").strip(),
            display_name=str(item.get("display_name") or "").strip(),
            agentapi_model=str(item.get("agentapi_model") or "").strip(),
            tier=tier,
            max_effort_ceiling=raw_ceiling or supported[-1],
            cua_enabled=bool(item.get("cua_enabled", False)),
        )
    # Fallback metadata is advisory, but it must form finite paths to known IDs.
    checked = set()
    for mid in profiles:
        path_ids = set()
        current = mid
        while current not in checked:
            if current in path_ids:
                raise ValueError(f"Fallback cycle at {current}")
            path_ids.add(current)
            escalation = profiles[current].escalation
            if escalation is None:
                break
            if not isinstance(escalation, dict):
                raise ValueError(f"Invalid escalation for {current}")
            target = escalation.get("fallback_model_id")
            if target is None:
                break
            if not isinstance(target, str) or target not in profiles:
                raise ValueError(f"Invalid fallback for {current}: {target}")
            current = target
        checked.update(path_ids)
    active = tuple(str(m).strip().lower() for m in (raw.get("active_route_models") or ()))
    qa_routes = tuple(str(m).strip().lower() for m in (raw.get("qa_route_models") or ()))
    if enable_deepseek_dispatch:
        ds_id = "deepseek-v4.1-flash-1017"
        if ds_id in profiles:
            profiles[ds_id] = replace(
                profiles[ds_id],
                status="ACTIVE",
                provider=DSH_EXECUTION_PROVIDER,
                allowed_task_types=tuple(
                    dict.fromkeys(
                        (
                            *profiles[ds_id].allowed_task_types,
                            "core_engine",
                            "bridge",
                            "integration",
                            "bugfix",
                            "regression_test",
                            "unit_test",
                            "repo_scan",
                            "task_planning",
                            "qa_review",
                        )
                    )
                ),
            )
        if ds_id not in active:
            active = (*active, ds_id)
        if ds_id not in qa_routes:
            qa_routes = (*qa_routes, ds_id)
    if enable_codex_dispatch:
        codex_targets = ["gpt-6.2-sol"]
        if enable_flagship_models:
            codex_targets.append(ASTRA_ID)
        for codex_id in codex_targets:
            if codex_id in profiles:
                profiles[codex_id] = replace(
                    profiles[codex_id],
                    status="ACTIVE",
                    pool=profiles[codex_id].pool or "work_codex",
                    allowed_task_types=tuple(
                        dict.fromkeys(
                            (
                                *profiles[codex_id].allowed_task_types,
                                "core_engine",
                                "bridge",
                                "integration",
                                "bugfix",
                                "regression_test",
                                "unit_test",
                                "repo_scan",
                                "qa_review",
                            )
                        )
                    ),
                )
            if codex_id not in active:
                active = (*active, codex_id)
            if codex_id not in qa_routes:
                qa_routes = (*qa_routes, codex_id)
    if enable_flagship_models:
        carbon_id = "gemini-carbon"
        if carbon_id in profiles:
            profiles[carbon_id] = replace(
                profiles[carbon_id],
                status="ACTIVE",
                allowed_task_types=tuple(
                    dict.fromkeys(
                        (
                            *profiles[carbon_id].allowed_task_types,
                            "core_engine",
                            "bridge",
                            "integration",
                            "bugfix",
                            "regression_test",
                            "repo_scan",
                            "qa_review",
                        )
                    )
                ),
            )
        if carbon_id not in active:
            active = (*active, carbon_id)
        if carbon_id not in qa_routes:
            qa_routes = (*qa_routes, carbon_id)
    if enable_claude_dispatch:
        claude_targets = ["claude-sonnet-5.5"]
        if enable_flagship_models:
            claude_targets.append("claude-opus-5.5")
        for cid in claude_targets:
            if cid in profiles:
                profiles[cid] = replace(
                    profiles[cid],
                    status="ACTIVE",
                    allowed_task_types=tuple(
                        dict.fromkeys(
                            (
                                *profiles[cid].allowed_task_types,
                                "core_engine",
                                "bridge",
                                "integration",
                                "bugfix",
                                "regression_test",
                                "repo_scan",
                                "qa_review",
                            )
                        )
                    ),
                )
            if cid not in active:
                active = (*active, cid)
            if cid not in qa_routes:
                qa_routes = (*qa_routes, cid)
    return ModelProfilesRegistry(
        schema_version=str(raw["schema_version"]).strip(),
        phase=str(raw.get("phase") or "stage_1").strip(),
        active_route_models=active,
        qa_route_models=qa_routes,
        profiles=profiles,
    )


def default_model_profiles(
    *,
    enable_deepseek_dispatch: bool = False,
    enable_codex_dispatch: bool = False,
    enable_flagship_models: bool = False,
    enable_claude_dispatch: bool = False,
) -> ModelProfilesRegistry:
    """Load the frozen default V1 model profiles with optional Owner-enabled routing."""
    return load_model_profiles(
        enable_deepseek_dispatch=enable_deepseek_dispatch,
        enable_codex_dispatch=enable_codex_dispatch,
        enable_flagship_models=enable_flagship_models,
        enable_claude_dispatch=enable_claude_dispatch,
    )
