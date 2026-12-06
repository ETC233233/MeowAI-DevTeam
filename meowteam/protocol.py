from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, StringConstraints


ShortText = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=600)]
LongText = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=12000)]
Identifier = Annotated[str, StringConstraints(pattern=r"^[0-9a-f]{32}$")]
Agent = Literal["codex", "deepseek", "gemini-neon", "gemini-hydrogen", "claude"]
AGENTS = ("codex", "deepseek", "gemini-neon", "gemini-hydrogen", "claude")
ROLES = ("owner", "leader", *AGENTS)


class StrictModel(BaseModel):
    model_config = ConfigDict(extra="forbid")


class ClaimRequest(StrictModel):
    task_id: Identifier | None = None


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
