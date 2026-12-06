import asyncio
import logging
import os
import shutil
import subprocess
from pathlib import Path
from threading import Lock
from typing import Protocol

from .protocol import Ask, DecisionRequest, Finding, Outcome, Report
from .store import Problem


class AgentAdapter(Protocol):
    async def run(self, task: dict) -> Outcome: ...


class MockAdapter:
    descriptions = {
        "codex": "模拟开发与验证：逐项整理实现步骤、测试覆盖和验收证据。",
        "deepseek": "模拟协调建议：按验收标准拆解工作，明确依赖、建议负责人和验证顺序。",
        "gemini-neon": "模拟技术探索：列出可验证的技术路径和视觉检查项。",
        "gemini-hydrogen": "模拟 QA：列出正常路径、边界条件和回归检查项。",
        "claude": "模拟高级工程评审：梳理重构影响范围、验证顺序和回滚边界。",
    }

    async def run(self, task):
        await asyncio.sleep(0.15)
        if task["mock_request_decision"] and not task["decisions"]:
            return Ask(kind="decision_request", request=DecisionRequest(
                question="本次应优先给出验证清单，还是优先梳理实现方案？",
                options=["验证清单", "实现方案"],
            ))
        agent = task["assignee"]
        choices = task["decisions"]
        evidence = ["mock：使用本地模拟适配器"]
        if choices:
            evidence.append(f"已收到 Leader 决策 {choices[-1]['request_id']}")
        return Report(
            kind="report", summary=self.descriptions[agent],
            findings=[Finding(criterion=item, result="proposed", detail="等待真实实现和验证")
                      for item in task["acceptance_criteria"]],
            agent_evidence=evidence, limitations=["模拟输出不代表验收标准通过"],
            suggested_assignee="gemini-hydrogen" if agent == "deepseek" else None,
        )


class GitWorkspace:
    def __init__(self, root: Path):
        self.root = root.resolve()
        self.seed = self.root / "demo-repo"
        self.hooks = self.root / "empty-hooks"
        self.worktrees = self.root / "worktrees"
        self.lock = Lock()

    def git(self, directory, *args, check=True):
        binary = shutil.which("git")
        if not binary:
            raise RuntimeError("git_unavailable")
        keys = {"path", "systemroot", "windir", "comspec", "temp", "tmp"}
        env = {key: value for key, value in os.environ.items() if key.lower() in keys}
        env.update(
            GIT_CONFIG_NOSYSTEM="1", GIT_CONFIG_GLOBAL=os.devnull, GIT_TERMINAL_PROMPT="0",
            GIT_AUTHOR_NAME="MeowAI Demo", GIT_AUTHOR_EMAIL="meowai-demo@example.invalid",
            GIT_COMMITTER_NAME="MeowAI Demo", GIT_COMMITTER_EMAIL="meowai-demo@example.invalid",
        )
        return subprocess.run(
            [binary, "-c", f"core.hooksPath={self.hooks}", "-C", str(directory), *args],
            env=env, check=check, capture_output=True, encoding="utf-8", errors="replace",
            timeout=5, shell=False, stdin=subprocess.DEVNULL,
        )

    def prepare(self, task_id):
        with self.lock:
            for directory in (self.seed, self.hooks, self.worktrees):
                if directory.resolve() != directory:
                    raise RuntimeError("unexpected_workspace_path")
                directory.mkdir(exist_ok=True)
            if not (self.seed / ".git").exists():
                self.git(self.seed, "init", "--initial-branch=demo-base")
            if self.git(self.seed, "rev-parse", "--verify", "refs/heads/demo-base", check=False).returncode:
                (self.seed / "README.md").write_text(
                    "# MeowAI DevTeam demo repository\n\nGenerated locally for worktree verification.\n",
                    encoding="utf-8",
                )
                self.git(self.seed, "add", "--", "README.md")
                self.git(self.seed, "commit", "--no-gpg-sign", "-m", "Initialize demo workspace")
            base = self.git(self.seed, "rev-parse", "refs/heads/demo-base").stdout.strip()
            workspace = self.worktrees / task_id
            if workspace.resolve() != workspace:
                raise RuntimeError("unexpected_worktree_path")
            if not workspace.exists():
                self.git(self.seed, "worktree", "add", "--detach", str(workspace), base)
            common = self.git(workspace, "rev-parse", "--path-format=absolute",
                              "--git-common-dir").stdout.strip()
            head = self.git(workspace, "rev-parse", "HEAD").stdout.strip()
            detached = self.git(workspace, "symbolic-ref", "-q", "HEAD", check=False).returncode == 1
            if Path(common).resolve() != (self.seed / ".git").resolve() or base != head or not detached:
                raise RuntimeError("unexpected_worktree_identity")
            clean = not self.git(workspace, "status", "--porcelain").stdout.strip()
            return {"type": "git.worktree", "commit": head, "path": str(workspace),
                    "detached": detached, "clean": clean}


class Runner:
    def __init__(self, store, workspace, config, adapter: AgentAdapter):
        self.store = store
        self.workspace = workspace
        self.config = config
        self.adapter = adapter

    async def prepare(self, task, run_id):
        if task["operation"] == "demo_worktree":
            proof = await asyncio.to_thread(self.workspace.prepare, task["task_id"])
        else:
            proof = {"type": "dispatch", "mode": self.config.mode}
        return await asyncio.to_thread(
            self.store.evidence, task["task_id"], task["assignee"], run_id, proof,
        )

    async def fail(self, task, run_id, error):
        logging.getLogger(__name__).warning("Task %s failed: %s", task["task_id"], error)
        try:
            await asyncio.to_thread(
                self.store.fail, task["task_id"], task["assignee"], run_id, error,
            )
        except Problem as exc:
            if exc.status != 409:
                raise

    async def worker(self):
        while True:
            try:
                await asyncio.to_thread(self.store.expire)
                if self.config.mode == "mock":
                    try:
                        claim = await asyncio.to_thread(
                            self.store.claim, None, self.config.agent_timeout_seconds + 60, runner="mock",
                        )
                    except Problem as exc:
                        # Mock-only worker obeys the same server-side BudgetGate; backoff on denial.
                        logging.getLogger(__name__).info("Mock worker claim denied: %s", exc.detail)
                        await asyncio.sleep(0.5)
                        continue
                    if claim:
                        task, run_id = claim
                        try:
                            prepared = await self.prepare(task, run_id)
                            outcome = await asyncio.wait_for(
                                self.adapter.run(prepared), timeout=self.config.agent_timeout_seconds,
                            )
                            await asyncio.to_thread(
                                self.store.complete, task["task_id"], task["assignee"], run_id, outcome,
                            )
                        except TimeoutError:
                            await self.fail(task, run_id, "agent_timeout")
                        except Exception as exc:
                            await self.fail(task, run_id, type(exc).__name__)
                        continue
            except Exception:
                logging.getLogger(__name__).exception("Scheduler iteration failed")
            await asyncio.sleep(0.2)
