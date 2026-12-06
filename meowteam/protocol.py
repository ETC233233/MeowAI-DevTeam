from decimal import Decimal
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, StringConstraints


ShortText = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=600)]
LongText = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=12000)]
Agent = Literal["codex", "deepseek", "gemini-neon", "gemini-hydrogen", "claude"]
AGENTS = ("codex", "deepseek", "gemini-neon", "gemini-hydrogen", "claude")
ROLES = ("owner", "leader", *AGENTS)


class StrictModel(BaseModel):
    model_config = ConfigDict(extra="forbid")


class TaskInput(StrictModel):
    objective: ShortText
    context: LongText
    acceptance_criteria: list[ShortText] = Field(min_length=1, max_length=12)
    assignee: Agent
    risk: Literal["low", "medium", "high"] = "low"
    operation: Literal["analysis", "demo_worktree"] = "analysis"
    complex_engineering: bool = False
    mock_request_decision: bool = False


class Verdict(StrictModel):
    approve: bool
    reason: ShortText


class Decision(StrictModel):
    request_id: str = Field(pattern=r"^[0-9a-f]{32}$")
    answer: LongText


class DecisionRequest(StrictModel):
    question: ShortText
    options: list[ShortText] = Field(default_factory=list, max_length=8)


class Finding(StrictModel):
    criterion: ShortText
    result: Literal["proposed", "passed", "failed", "unverified"]
    detail: ShortText


class Report(StrictModel):
    kind: Literal["report"]
    summary: LongText
    findings: list[Finding] = Field(min_length=1, max_length=12)
    agent_evidence: list[ShortText] = Field(default_factory=list, max_length=16)
    limitations: list[ShortText] = Field(default_factory=list, max_length=12)
    suggested_assignee: Agent | None = None


class Ask(StrictModel):
    kind: Literal["decision_request"]
    request: DecisionRequest


Outcome = Annotated[Report | Ask, Field(discriminator="kind")]


class Submission(StrictModel):
    run_id: str = Field(pattern=r"^[0-9a-f]{32}$")
    outcome: Outcome


class Config(StrictModel):
    mode: Literal["mock", "bridge"] = "mock"
    agent_timeout_seconds: int = Field(default=20, ge=2, le=180)
    bridge_lease_seconds: int = Field(default=90, ge=30, le=600)
    deepseek_currency: Literal["CNY", "USD"] = "CNY"


class ApprovalInput(StrictModel):
    assignee: Agent
    scope: ShortText = "claude"
    ttl_seconds: int = Field(default=86400, ge=1, le=604800)
    note: ShortText = "Owner one-time approval"


class AlertInput(StrictModel):
    pool: Literal["gemini", "antigravity_claude_gpt", "deepseek", "work_codex", "dot"]
    message: ShortText
    assignee: ShortText = ""


class PreflightInput(StrictModel):
    assignee: Literal["codex", "deepseek", "gemini-neon", "gemini-hydrogen", "claude", "gpt"]
    estimated_cost: Decimal | str | int | float | None = None
    require_approval: bool = False
    target_enabled: bool = True


class AccountBindingInput(StrictModel):
    assignee: Literal["codex", "deepseek", "gemini-neon", "gemini-hydrogen", "claude", "gpt"]
    pool: Literal["gemini", "antigravity_claude_gpt", "deepseek", "work_codex", "dot"]
    account_id: ShortText
    note: ShortText = "Owner confirmed shared account"


class RevokeAccountBindingInput(StrictModel):
    assignee: Literal["codex", "deepseek", "gemini-neon", "gemini-hydrogen", "claude", "gpt"]
