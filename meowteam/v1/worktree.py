"""Isolated Git Worktree manager for MeowAI V1 (S1-03).

Guarantees:
- Never modifies the target repository's user working tree or checked-out branch.
- Never pushes to remotes or executes repository git hooks.
- Validates candidate commit SHA existence, ancestry from base_sha, and commit ownership.
"""
from __future__ import annotations

from dataclasses import dataclass
import hashlib
import os
from pathlib import Path
import re
import shutil
import subprocess
from threading import Lock

_SAFE_SEGMENT = re.compile(r"^[A-Za-z0-9._-]{1,80}$")
_SHA_PATTERN = re.compile(r"^[0-9a-fA-F]{7,40}$")


class WorktreeError(RuntimeError):
    def __init__(self, code: str, detail: str) -> None:
        super().__init__(detail)
        self.code = code
        self.detail = detail


@dataclass(frozen=True)
class PreparedWorktree:
    task_id: str
    attempt_id: str
    repo_path: Path
    worktree_path: Path
    base_sha: str
    detached: bool
    clean: bool


@dataclass(frozen=True)
class CandidateCommitCheck:
    commit_sha: str
    base_sha: str
    is_ancestor_of_head: bool
    has_commits_after_base: bool
    worktree_clean: bool
    changed_files: tuple[str, ...]


def _safe_segment(value: str, field: str) -> str:
    cleaned = value.strip()
    if not _SAFE_SEGMENT.fullmatch(cleaned) or cleaned in (".", ".."):
        raise WorktreeError("INVALID_PATH_SEGMENT", f"invalid {field}: {value!r}")
    return cleaned


def _validate_sha(sha: str, field: str) -> str:
    cleaned = sha.strip()
    if not _SHA_PATTERN.fullmatch(cleaned):
        raise WorktreeError("INVALID_SHA", f"invalid {field}: {sha!r}")
    return cleaned


class WorktreeManager:
    """Manages detached per-attempt Git worktrees under an isolated workspace root."""

    def __init__(self, workspaces_root: Path | str, *, git_timeout: float = 30.0) -> None:
        self.root = Path(workspaces_root).resolve()
        self.hooks_dir = self.root / ".empty-hooks"
        self.git_timeout = float(git_timeout)
        self._lock = Lock()

    def _run_git(self, directory: Path, *args: str, check: bool = True) -> subprocess.CompletedProcess[str]:
        binary = shutil.which("git")
        if not binary:
            raise WorktreeError("GIT_UNAVAILABLE", "git executable not found in PATH")
        self.hooks_dir.mkdir(parents=True, exist_ok=True)
        allowed_keys = {"path", "systemroot", "windir", "comspec", "temp", "tmp", "home", "userprofile"}
        env = {k: v for k, v in os.environ.items() if k.lower() in allowed_keys}
        env.update(
            GIT_CONFIG_NOSYSTEM="1",
            GIT_CONFIG_GLOBAL=os.devnull,
            GIT_TERMINAL_PROMPT="0",
        )
        proc = subprocess.run(
            [binary, "-c", f"core.hooksPath={self.hooks_dir}", "-C", str(directory), *args],
            env=env,
            check=False,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=self.git_timeout,
            shell=False,
            stdin=subprocess.DEVNULL,
        )
        if check and proc.returncode != 0:
            err = (proc.stderr or proc.stdout or "").strip()
            raise WorktreeError("GIT_COMMAND_FAILED", f"git {' '.join(args)} failed (rc={proc.returncode}): {err}")
        return proc

    def resolve_commit(self, repo_path: Path | str, sha: str) -> str:
        repo = Path(repo_path).resolve()
        if not repo.is_dir():
            raise WorktreeError("REPO_NOT_FOUND", f"repository path not found: {repo}")
        cleaned = _validate_sha(sha, "commit_sha")
        proc = self._run_git(repo, "rev-parse", "--verify", f"{cleaned}^{{commit}}", check=False)
        if proc.returncode != 0:
            raise WorktreeError("COMMIT_NOT_FOUND", f"commit {cleaned} does not exist in {repo}")
        return proc.stdout.strip().lower()

    def prepare_attempt_worktree(
        self,
        *,
        repo_path: Path | str,
        base_sha: str,
        task_id: str,
        attempt_id: str,
    ) -> PreparedWorktree:
        repo = Path(repo_path).resolve()
        tid = _safe_segment(task_id, "task_id")
        aid = _safe_segment(attempt_id, "attempt_id")
        resolved_base = self.resolve_commit(repo, base_sha)

        with self._lock:
            self.root.mkdir(parents=True, exist_ok=True)
            target = (self.root / tid / aid).resolve()
            # Git for Windows derives its administrative directory from the leaf.
            # Keep both paths short while retaining the full IDs in PreparedWorktree.
            if os.name == "nt" and (len(str(target)) > 180 or len(str(repo)) + len(aid) > 180):
                key = hashlib.sha256(f"{tid}/{aid}".encode("ascii")).hexdigest()[:24]
                target = (self.root / ("w-" + key)).resolve()
            if self.root not in target.parents:
                raise WorktreeError("UNSAFE_WORKTREE_PATH", "worktree escaped workspaces_root")
            if target.exists():
                raise WorktreeError("WORKTREE_EXISTS", f"attempt worktree already exists: {target}")
            target.parent.mkdir(parents=True, exist_ok=True)

            self._run_git(repo, "worktree", "add", "--detach", str(target), resolved_base)

            head = self._run_git(target, "rev-parse", "HEAD").stdout.strip().lower()
            detached = self._run_git(target, "symbolic-ref", "-q", "HEAD", check=False).returncode == 1
            clean = not self._run_git(target, "status", "--porcelain").stdout.strip()
            if head != resolved_base or not detached or not clean:
                raise WorktreeError(
                    "WORKTREE_IDENTITY_MISMATCH",
                    f"prepared worktree mismatch: head={head} expected={resolved_base} detached={detached} clean={clean}",
                )
            return PreparedWorktree(
                task_id=tid,
                attempt_id=aid,
                repo_path=repo,
                worktree_path=target,
                base_sha=resolved_base,
                detached=detached,
                clean=clean,
            )

    @staticmethod
    def _linked_admin_dir(path: Path, *, common: Path | None = None) -> Path:
        """Read both sides of the linked checkout's Git registration."""
        git_file = path / ".git"
        if git_file.resolve(strict=True) != git_file or not git_file.is_file():
            raise WorktreeError("WORKTREE_IDENTITY_MISMATCH", "expected a linked worktree gitfile")
        prefix, _, location = git_file.read_text(encoding="utf-8").strip().partition(": ")
        if prefix != "gitdir" or not location:
            raise WorktreeError("WORKTREE_IDENTITY_MISMATCH", "invalid worktree gitfile")
        admin = (path / location).resolve(strict=True)
        if admin.parent.name != "worktrees" or (common is not None and admin.parent != common / "worktrees"):
            raise WorktreeError("WORKTREE_IDENTITY_MISMATCH", "Git registration is outside the expected repository")
        gitdir = admin / "gitdir"
        if not gitdir.is_file() or gitdir.resolve(strict=True) != gitdir:
            raise WorktreeError("WORKTREE_IDENTITY_MISMATCH", "invalid Git registration backlink")
        backlink = gitdir.read_text(encoding="utf-8").rstrip("\r\n")
        if (not backlink or Path(os.path.abspath(admin / backlink)) != git_file
                or (admin / backlink).resolve(strict=True) != git_file):
            raise WorktreeError("WORKTREE_IDENTITY_MISMATCH", "Git registration points to another checkout")
        return admin

    @classmethod
    def prepared_repository(cls, worktree_path: str) -> str | None:
        """Capture the common Git directory at checkout allocation, before the runner starts."""
        try:
            return str(cls._linked_admin_dir(Path(worktree_path)).parent.parent)
        except (OSError, ValueError, RuntimeError):
            return None

    def review_matches(self, worktree_path: str | None, sha: str, *, repo_git_dir: str) -> bool:
        """Confirm the assigned QA checkout has not drifted since preparation."""
        if not worktree_path:
            return False
        try:
            path = Path(worktree_path).resolve(strict=True)
            return (path == Path(worktree_path) and self.root in path.parents
                    and self._is_detached_checkout(Path(repo_git_dir), path)
                    and self._run_git(path, "rev-parse", "HEAD").stdout.strip() == sha
                    and not self._run_git(path, "--no-optional-locks", "status", "--porcelain").stdout.strip())
        except (OSError, ValueError, RuntimeError, subprocess.TimeoutExpired):
            return False

    def submit_attempt_worktree(
        self,
        *,
        repo_path: Path | str,
        worktree_path: Path | str,
        base_sha: str,
    ) -> str:
        """Commit changes in a host-prepared detached checkout and return its full SHA."""
        repo = Path(repo_path).resolve()
        assigned = Path(worktree_path)
        with self._lock:
            wt = assigned.resolve(strict=True)
            common = Path(self._run_git(repo, "rev-parse", "--path-format=absolute", "--git-common-dir").stdout.strip()).resolve()
            if (wt != assigned or wt == repo or self.root not in wt.parents
                    or not self._is_detached_checkout(common, wt)):
                raise WorktreeError("WORKTREE_IDENTITY_MISMATCH", "expected a managed detached worktree")

            base = self.resolve_commit(repo, base_sha)
            head = self.resolve_commit(wt, self._run_git(wt, "rev-parse", "HEAD").stdout.strip())
            candidate = self.inspect_candidate_commit(
                repo_path=repo, worktree_path=wt, base_sha=base, candidate_sha=head,
            )
            if not candidate.worktree_clean:
                self._run_git(wt, "add", "--all", "--", ".")
                staged = self._run_git(wt, "diff", "--cached", "--quiet", "--exit-code", "--", check=False)
                net = self._run_git(wt, "diff", "--cached", "--quiet", "--exit-code", base, "--", check=False)
                if staged.returncode == 1 and net.returncode == 1:
                    self._run_git(
                        wt, "-c", "user.name=MeowAI Codex Runner",
                        "-c", "user.email=codex-runner@meowai.local",
                        "commit", "--no-gpg-sign", "-m", "Submit Codex attempt",
                    )
                    head = self._run_git(wt, "rev-parse", "HEAD").stdout.strip()
                    candidate = self.inspect_candidate_commit(
                        repo_path=repo, worktree_path=wt, base_sha=base, candidate_sha=head,
                    )
                elif staged.returncode not in (0, 1) or net.returncode not in (0, 1):
                    raise WorktreeError("GIT_COMMAND_FAILED", "could not inspect staged changes")
                elif net.returncode == 0:
                    raise WorktreeError("NO_CANDIDATE_CHANGES", "Codex produced no changes relative to the base")
            if not candidate.has_commits_after_base or not candidate.changed_files:
                raise WorktreeError("NO_CANDIDATE_CHANGES", "Codex produced no changes relative to the base")
            if not candidate.worktree_clean:
                raise WorktreeError("DIRTY_WORKTREE", "candidate checkout still has uncommitted changes")
            return candidate.commit_sha

    def _is_detached_checkout(self, common: Path, wt: Path) -> bool:
        try:
            admin = self._linked_admin_dir(wt, common=common)
        except (OSError, ValueError, RuntimeError):
            return False
        wt_git = self._run_git(wt, "rev-parse", "--path-format=absolute", "--git-common-dir").stdout.strip()
        top = self._run_git(wt, "rev-parse", "--show-toplevel").stdout.strip()
        git_dir = Path(self._run_git(wt, "rev-parse", "--absolute-git-dir").stdout.strip()).resolve()
        return (Path(wt_git).resolve() == common and Path(top).resolve() == wt
                and git_dir == admin
                and self._run_git(wt, "symbolic-ref", "-q", "HEAD", check=False).returncode == 1)

    def inspect_candidate_commit(
        self,
        *,
        repo_path: Path | str,
        worktree_path: Path | str,
        base_sha: str,
        candidate_sha: str,
    ) -> CandidateCommitCheck:
        """Verify candidate commit exists, descends from base_sha, and matches the attempt worktree HEAD."""
        repo = Path(repo_path).resolve()
        wt = Path(worktree_path).resolve()
        if not wt.is_dir():
            raise WorktreeError("WORKTREE_NOT_FOUND", f"worktree not found: {wt}")
        resolved_base = self.resolve_commit(repo, base_sha)
        resolved_candidate = self.resolve_commit(repo, candidate_sha)

        wt_head = self._run_git(wt, "rev-parse", "HEAD").stdout.strip().lower()
        if wt_head != resolved_candidate:
            raise WorktreeError(
                "COMMIT_OWNERSHIP_MISMATCH",
                f"candidate SHA {resolved_candidate} does not match worktree HEAD {wt_head}",
            )

        anc = self._run_git(repo, "merge-base", "--is-ancestor", resolved_base, resolved_candidate, check=False)
        if anc.returncode != 0:
            raise WorktreeError(
                "COMMIT_NOT_DESCENDANT",
                f"candidate SHA {resolved_candidate} is not a descendant of base SHA {resolved_base}",
            )

        clean = not self._run_git(wt, "status", "--porcelain").stdout.strip()
        diff_out = self._run_git(repo, "diff", "--name-only", f"{resolved_base}..{resolved_candidate}").stdout.splitlines()
        changed = tuple(line.strip() for line in diff_out if line.strip())
        return CandidateCommitCheck(
            commit_sha=resolved_candidate,
            base_sha=resolved_base,
            is_ancestor_of_head=True,
            has_commits_after_base=(resolved_candidate != resolved_base),
            worktree_clean=clean,
            changed_files=changed,
        )

    def cleanup_worktree(self, *, repo_path: Path | str, worktree_path: Path | str) -> None:
        repo = Path(repo_path).resolve()
        wt = Path(worktree_path).resolve()
        if self.root not in wt.parents:
            raise WorktreeError("UNSAFE_WORKTREE_PATH", "refusing to remove directory outside workspaces_root")
        with self._lock:
            if wt.exists():
                self._run_git(repo, "worktree", "remove", "--force", str(wt), check=False)
                if wt.exists():
                    shutil.rmtree(wt, ignore_errors=True)
            self._run_git(repo, "worktree", "prune", check=False)
