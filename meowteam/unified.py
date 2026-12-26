from dataclasses import dataclass
from contextlib import closing
import asyncio
import hashlib
import json
import logging
import os
import re
import secrets
import sqlite3
import subprocess
import tempfile
import threading
import time
from pathlib import Path
from typing import Any
from urllib.parse import unquote

import httpx
from pydantic import Field
from starlette.applications import Starlette
from starlette.middleware.base import BaseHTTPMiddleware
from starlette.requests import Request
from starlette.responses import FileResponse, JSONResponse
from starlette.routing import Route

from .private_directory import protect_directory, verify_role_file
from .protocol import Agent, Decision, LongText, ShortText, StrictModel, TaskInput, Verdict
from .server import STATIC, Problem, integer, payload

logger = logging.getLogger(__name__)

TID = re.compile(r"^[0-9a-f]{32}$")
IDEMPOTENCY_KEY = re.compile(r"^[A-Za-z0-9_-]{8,64}$")
COOKIE_NAME = "meow_hub_session"
OWNER_TOKEN_FILE_ENV = "MEOW_HUB_OWNER_TOKEN_FILE"
OWNER_TOKEN_FORMAT = re.compile(r"[A-Za-z0-9_-]{32,128}")
SESSION_TTL = 900
IDEMPOTENCY_TTL = 86400
IN_FLIGHT_STALE_SECONDS = 30


def default_state_dir() -> Path:
    base = Path(os.environ.get("LOCALAPPDATA") or (Path.home() / ".local" / "share"))
    return base / "MeowAI" / "hub"


def default_bootstrap_dir() -> Path:
    return default_state_dir() / "bootstrap"


@dataclass(frozen=True)
class BridgeMount:
    id: str
    label: str
    port: int
    allowed: frozenset[Agent]
    data_dir: Path | None = None

    @property
    def url(self) -> str:
        if not 1024 <= self.port <= 65535:
            raise ValueError("port")
        return f"http://127.0.0.1:{self.port}"


@dataclass(frozen=True)
class RouteTarget:
    bridge: str
    assignee: Agent
    requires_explicit_manual: bool = False


MODEL_ROUTES: dict[str, RouteTarget] = {
    "default": RouteTarget("neon", "gemini-neon"),
    "neon": RouteTarget("neon", "gemini-neon"),
    "gemini-neon": RouteTarget("neon", "gemini-neon"),
    "hydrogen": RouteTarget("neon", "gemini-hydrogen"),
    "gemini-hydrogen": RouteTarget("neon", "gemini-hydrogen"),
    "claude": RouteTarget("neon", "claude"),
    "deepseek": RouteTarget("deepseek", "deepseek", requires_explicit_manual=True),
}


@dataclass
class HubSession:
    session_id: str
    role: str
    csrf_token: str
    expires_at: float


class BootstrapExchange(StrictModel):
    code: str = Field(min_length=16, max_length=256)


class PasswordLoginInput(StrictModel):
    password: str = Field(min_length=6, max_length=128)


class DispatchInput(StrictModel):
    objective: ShortText
    context: LongText | None = None
    acceptance_criteria: list[ShortText] = Field(
        default_factory=lambda: ["完成指定分析并提交可核查报告"],
        min_length=1,
        max_length=12,
    )
    model: str = Field(default="default", min_length=1, max_length=64)
    explicit_manual: bool = False
    complex_engineering: bool = False


class OrgMemberInput(StrictModel):
    member_id: ShortText
    name: ShortText
    model: ShortText
    provider: ShortText = "unknown"
    group_id: ShortText = "default"
    role: ShortText = "member"
    duties: LongText | None = None
    capabilities: list[ShortText] = Field(default_factory=list)
    permissions: list[ShortText] = Field(default_factory=list)
    client_kind: str = ""
    client_endpoint: str = ""
    session_id: str = ""
    pool_id: str = ""
    status: str = "OFFLINE"
    mcp_binding_id: str | None = Field(default=None, min_length=1, max_length=64)


class ApprovalInput(StrictModel):
    assignee: ShortText
    scope: ShortText = "claude"
    ttl_seconds: int = Field(default=86400, ge=60, le=604800)
    note: str = ""


MOUNTS = (
    BridgeMount("neon", "Gemini / Claude (8766)", 8766, frozenset({"gemini-neon", "gemini-hydrogen", "claude"})),
    BridgeMount("deepseek", "DeepSeek (18765)", 18765, frozenset({"deepseek"})),
)


class DispatchDedupStore:
    """Persistent idempotency store surviving session changes, restarts, and upstream 5xx."""

    def __init__(self, db_path: Path):
        db_path.parent.mkdir(parents=True, exist_ok=True)
        self._path = db_path
        with closing(self._connect()) as conn:
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS dispatch_dedup (
                    idem_key TEXT PRIMARY KEY,
                    req_hash TEXT NOT NULL,
                    state TEXT NOT NULL,
                    status_code INTEGER,
                    response_json TEXT,
                    updated_at REAL NOT NULL,
                    expires_at REAL NOT NULL
                )
                """
            )

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self._path, timeout=5.0, isolation_level=None)
        conn.execute("PRAGMA busy_timeout = 5000")
        return conn

    def acquire(self, idem_key: str, req_hash: str) -> tuple[str, int, dict | None]:
        now = time.time()
        with closing(self._connect()) as conn:
            conn.execute("BEGIN IMMEDIATE")
            row = conn.execute(
                "SELECT req_hash, state, status_code, response_json, updated_at, expires_at "
                "FROM dispatch_dedup WHERE idem_key = ?",
                (idem_key,),
            ).fetchone()
            if row is not None:
                stored_hash, state, status_code, response_json, updated_at, expires_at = row
                if state == "completed" and expires_at <= now:
                    conn.execute("DELETE FROM dispatch_dedup WHERE idem_key = ?", (idem_key,))
                else:
                    if stored_hash != req_hash:
                        conn.execute("ROLLBACK")
                        return ("conflict", 409, None)
                    if state == "completed":
                        conn.execute("ROLLBACK")
                        body = json.loads(response_json) if response_json else {}
                        return ("completed", int(status_code or 201), body)
                    if state == "ambiguous":
                        conn.execute("ROLLBACK")
                        return ("ambiguous", 409, None)
                    if state == "in_flight":
                        if now - float(updated_at) > IN_FLIGHT_STALE_SECONDS:
                            conn.execute(
                                "UPDATE dispatch_dedup SET state = 'ambiguous', updated_at = ? WHERE idem_key = ?",
                                (now, idem_key),
                            )
                            conn.execute("COMMIT")
                            return ("ambiguous", 409, None)
                        conn.execute("ROLLBACK")
                        return ("in_flight", 409, None)
            unresolved = conn.execute(
                "SELECT 1 FROM dispatch_dedup WHERE req_hash = ? AND state IN ('in_flight', 'ambiguous')",
                (req_hash,),
            ).fetchone()
            if unresolved is not None:
                conn.execute("ROLLBACK")
                return ("ambiguous", 409, None)
            conn.execute(
                "INSERT INTO dispatch_dedup (idem_key, req_hash, state, status_code, response_json, updated_at, expires_at) "
                "VALUES (?, ?, 'in_flight', NULL, NULL, ?, ?)",
                (idem_key, req_hash, now, now + IDEMPOTENCY_TTL),
            )
            conn.execute("COMMIT")
            return ("acquired", 0, None)

    def complete(self, idem_key: str, status_code: int, body: dict) -> None:
        now = time.time()
        with closing(self._connect()) as conn:
            conn.execute("BEGIN IMMEDIATE")
            conn.execute(
                "UPDATE dispatch_dedup SET state = 'completed', status_code = ?, response_json = ?, updated_at = ?, expires_at = ? "
                "WHERE idem_key = ?",
                (status_code, json.dumps(body, ensure_ascii=False), now, now + IDEMPOTENCY_TTL, idem_key),
            )
            conn.execute("COMMIT")

    def mark_ambiguous(self, idem_key: str) -> None:
        now = time.time()
        with closing(self._connect()) as conn:
            conn.execute("BEGIN IMMEDIATE")
            conn.execute(
                "UPDATE dispatch_dedup SET state = 'ambiguous', updated_at = ?, expires_at = ? WHERE idem_key = ?",
                (now, now + IDEMPOTENCY_TTL, idem_key),
            )
            conn.execute("COMMIT")

    def release(self, idem_key: str) -> None:
        with closing(self._connect()) as conn:
            conn.execute("BEGIN IMMEDIATE")
            conn.execute("DELETE FROM dispatch_dedup WHERE idem_key = ?", (idem_key,))
            conn.execute("COMMIT")


def _load_owner_token(explicit: Path | None = None) -> str | None:
    """Load only an independently provisioned credential from a private local file."""
    configured = str(explicit) if explicit is not None else os.environ.get(OWNER_TOKEN_FILE_ENV)
    try:
        path = Path(configured) if configured is not None else default_state_dir() / "owner_token.local.txt"
    except RuntimeError:
        logger.warning("用户目录不可用，Owner 写操作已禁用。")
        return None
    try:
        verify_role_file(path, require_safe_unix_parents=configured is not None)
        with path.open("rb") as stream:
            raw = stream.read(1025)
        if len(raw) <= 1024:
            token = raw.decode("utf-8-sig").strip()
            if OWNER_TOKEN_FORMAT.fullmatch(token) and not token.lower().startswith("mcp-"):
                return token
    except (OSError, ValueError, subprocess.CalledProcessError):
        pass
    logger.warning("Owner 凭据文件缺失、无效或权限不安全，Owner 写操作已禁用。")
    return None


def _load_leader_tokens(
    mounts,
    explicit_tokens: dict[str, str] | None,
    *,
    require_default_leader: bool = True,
    owner_token: str | None = None,
) -> tuple[dict[str, str], bool]:
    owner_conflict = False
    if explicit_tokens is not None:
        loaded = dict(explicit_tokens)
        owner_conflict = bool(owner_token and owner_token in loaded.values())
    else:
        loaded = {}
        for m in mounts:
            if m.data_dir is None:
                continue
            roles_file = m.data_dir / "roles.local.json"
            if not roles_file.exists():
                continue
            verify_role_file(roles_file)
            data = json.loads(roles_file.read_text(encoding="utf-8"))
            if not isinstance(data, dict):
                continue
            owner_conflict = owner_conflict or bool(owner_token and owner_token in data.values())
            tok = data.get("leader")
            if isinstance(tok, str) and tok.isascii() and len(tok) >= 32:
                loaded[m.id] = tok
    if require_default_leader:
        default_bridge = MODEL_ROUTES["default"].bridge
        tok = loaded.get(default_bridge)
        if not isinstance(tok, str) or not tok.isascii() or len(tok) < 32:
            raise RuntimeError(f"默认队列 {default_bridge} 缺少有效的 leader 角色配置，拒绝静默启动")
    return loaded, owner_conflict


def build_hub(
    mounts=MOUNTS,
    *,
    port: int = 8770,
    transport=None,
    bridge_tokens: dict[str, str] | None = None,
    state_dir: Path | None = None,
    bootstrap_dir: Path | None = None,
    require_default_leader: bool = True,
    collector_secret: bytes | None = None,
    v1_db_path: Path | None = None,
    v1_quota_observations_path: Path | None = None,
    v1_expected_pool_accounts: dict[str, str] | None = None,
    require_attested_quota: bool = False,
    quota_reader=None,
    v1_pool_low_policies: dict[str, dict] | None = None,
    owner_token: str | None = None,
    repo_paths: dict[str, Path | str] | None = None,
    worktrees_root: Path | None = None,
    evidence_root: Path | None = None,
    cockpit_brain_dir: Path | None = None,
    cockpit_codex_dir: Path | None = None,
    cockpit_deepseek_dir: Path | None = None,
    cockpit_agy_driver=None,
    deepseek_adapter: Any | None = None,
    codex_adapter: Any | None = None,
    enable_deepseek_dispatch: bool | None = None,
    enable_codex_dispatch: bool | None = None,
    enable_flagship_models: bool | None = None,
    enable_claude_dispatch: bool | None = None,
    local_only: bool = False,
):
    if local_only:
        # No live bridge, supplier probes or background scheduling in registration mode.
        mounts = ()
        bridge_tokens = {}
        require_default_leader = False
        quota_reader = None
        enable_deepseek_dispatch = enable_codex_dispatch = False
        enable_flagship_models = enable_claude_dispatch = False
    by_id = {m.id: m for m in mounts}
    leader_tokens, owner_conflict = _load_leader_tokens(
        mounts, bridge_tokens, require_default_leader=require_default_leader, owner_token=owner_token,
    )
    if owner_token and (
        not OWNER_TOKEN_FORMAT.fullmatch(owner_token) or owner_token.lower().startswith("mcp-") or owner_conflict
    ):
        logger.warning("Owner 凭据无效或与现有客户端凭据重复，Owner 写操作已禁用。")
        owner_token = None
    hub_state_dir = state_dir or default_state_dir()
    otp_dir = bootstrap_dir or (hub_state_dir / "bootstrap")
    protect_directory(hub_state_dir)
    protect_directory(otp_dir)
    dedup = DispatchDedupStore(hub_state_dir / "dispatch_idempotency.sqlite3")
    sessions: dict[str, HubSession] = {}
    effective_collector_secret = collector_secret
    if effective_collector_secret is None:
        raw_secret = os.environ.get("MEOWTEAM_COLLECTOR_SECRET", "").strip()
        if raw_secret:
            effective_collector_secret = raw_secret.encode("utf-8")
        else:
            secret_file = hub_state_dir / "collector_secret.local.txt"
            loaded_hex = ""
            if secret_file.is_file():
                try:
                    loaded_hex = secret_file.read_text(encoding="utf-8").strip()
                except OSError:
                    loaded_hex = ""
            if not loaded_hex:
                loaded_hex = secrets.token_hex(32)
                fd, tmp_name = tempfile.mkstemp(prefix=".collector_secret.", suffix=".tmp", dir=str(hub_state_dir))
                tmp_path = Path(tmp_name)
                try:
                    with os.fdopen(fd, "w", encoding="utf-8") as fh:
                        fh.write(loaded_hex)
                        fh.flush()
                        os.fsync(fh.fileno())
                    if os.name != "nt":
                        os.chmod(tmp_path, 0o600)
                    os.replace(tmp_path, secret_file)
                except Exception:
                    tmp_path.unlink(missing_ok=True)
                    raise
            effective_collector_secret = loaded_hex.encode("utf-8")
    resolved_obs_path = v1_quota_observations_path or (hub_state_dir / "quota-observations.json")
    quota_bindings = (v1_expected_pool_accounts or {}) if require_attested_quota else None
    gate_enabled = os.environ.get("MEOW_HUB_BUDGET_GATE", "1") != "0"
    gate = None
    org = None
    if gate_enabled:
        from .budget import BudgetGate
        from .org import OrgStore

        gate = BudgetGate(
            hub_state_dir / "budget.sqlite3",
            resolved_obs_path,
            collector_secret=effective_collector_secret,
            expected_pool_accounts=quota_bindings,
        )
        org = OrgStore(hub_state_dir / "org.sqlite3")
    from .org import OrgBindingConflict
    from .v1.cockpit import (
        COCKPIT_HEARTBEAT_TTL_SECONDS,
        AntigravityTranscriptReader,
        CockpitService,
        CodexTranscriptReader,
        DeepSeekZstdTranscriptReader,
    )
    from .v1.cockpit_routes import build_cockpit_routes
    from .v1.deepseek_adapter import DeepSeekHarnessAdapter, DeepSeekWakeStore
    from .v1.engine import EngineError as V1EngineError, V1ControlEngine
    from .v1.hub_routes import build_scheduler_dispatchers, build_v1_engine_routes
    from .v1.orchestrator import V1Orchestrator
    from .v1.scheduler import PipelineScheduler

    if enable_deepseek_dispatch is None:
        resolved_enable_dsh = os.environ.get("MEOW_V1_ENABLE_DEEPSEEK_DISPATCH", "0").strip().lower() in ("1", "true", "yes")
    else:
        resolved_enable_dsh = bool(enable_deepseek_dispatch)
    if enable_codex_dispatch is None:
        resolved_enable_codex = os.environ.get("MEOW_V1_ENABLE_CODEX_DISPATCH", "0").strip().lower() in ("1", "true", "yes")
    else:
        resolved_enable_codex = bool(enable_codex_dispatch)
    if enable_flagship_models is None:
        resolved_enable_flagship = os.environ.get("MEOW_V1_ENABLE_FLAGSHIP_MODELS", "0").strip().lower() in ("1", "true", "yes")
    else:
        resolved_enable_flagship = bool(enable_flagship_models)
    if enable_claude_dispatch is None:
        resolved_enable_claude = os.environ.get("MEOW_V1_ENABLE_CLAUDE_DISPATCH", "0").strip().lower() in ("1", "true", "yes")
    else:
        resolved_enable_claude = bool(enable_claude_dispatch)

    env_v1_db = os.environ.get("MEOW_V1_DB_PATH", "").strip()
    resolved_v1_db = v1_db_path or (Path(env_v1_db) if env_v1_db else (hub_state_dir / "meowai_v1.sqlite3"))
    v1_engine = V1ControlEngine(
        resolved_v1_db,
        agy_brain_dir=cockpit_brain_dir,
        quota_observations_path=resolved_obs_path,
        collector_secret=effective_collector_secret,
        expected_pool_accounts=v1_expected_pool_accounts,
        require_attested_quota=require_attested_quota,
        pool_low_policies=v1_pool_low_policies,
        enable_deepseek_dispatch=resolved_enable_dsh,
        enable_codex_dispatch=resolved_enable_codex,
        enable_flagship_models=resolved_enable_flagship,
        enable_claude_dispatch=resolved_enable_claude,
    )
    from .direct_quota import DirectReadings
    if require_attested_quota and isinstance(quota_reader, DirectReadings):
        quota_reader.connect(effective_collector_secret, quota_bindings)
        quota_reader.on_sample = v1_engine.sync_pool_from_observations
        v1_engine.direct_reader = quota_reader
        v1_engine.direct_rows = quota_reader.signed
        if gate is not None:
            gate.direct_rows = quota_reader.signed
    resolved_dsh_adapter = deepseek_adapter
    if not local_only and resolved_dsh_adapter is None:
        import subprocess as _dsh_subproc

        from .direct_quota import read_wallet

        enable_dsh_runner = os.environ.get("MEOW_V1_ENABLE_DEEPSEEK_HEADLESS_RUNNER", "0").strip().lower() in (
            "1",
            "true",
            "yes",
        )
        dsh_pinned_harness = str((v1_expected_pool_accounts or {}).get("deepseek") or "").strip().startswith("harness:")
        use_dsh_runner = bool(
            resolved_enable_dsh and enable_dsh_runner and (not require_attested_quota or dsh_pinned_harness)
        )
        resolved_dsh_adapter = DeepSeekHarnessAdapter(
            engine=v1_engine,
            state_store=DeepSeekWakeStore(hub_state_dir / "deepseek_wake.sqlite3"),
            budget_gate=gate,
            runner=_dsh_subproc.run if use_dsh_runner else None,
            attested_harness_runner=bool(use_dsh_runner and dsh_pinned_harness),
            harness_identity_probe=read_wallet if (use_dsh_runner and dsh_pinned_harness) else None,
        )
    resolved_codex_adapter = codex_adapter
    if not local_only and resolved_codex_adapter is None:
        import subprocess
        from .v1.codex_adapter import CodexCliAdapter, CodexWakeStore

        resolved_codex_adapter = CodexCliAdapter(
            engine=v1_engine,
            state_store=CodexWakeStore(hub_state_dir / "codex_wake.sqlite3"),
            runner=subprocess.run if resolved_enable_codex else None,
        )
    neon_mount = by_id.get("neon")
    v1_orchestrator = V1Orchestrator(
        v1_engine,
        worktrees_root=worktrees_root or (hub_state_dir / "v1-worktrees"),
        evidence_root=evidence_root or (hub_state_dir / "v1-evidence"),
        repo_paths=repo_paths,
        bridge_url=neon_mount.url if neon_mount is not None else None,
        bridge_leader_token=leader_tokens.get("neon"),
        transport=transport,
    )
    cockpit = CockpitService(
        v1_engine,
        transcript_reader=AntigravityTranscriptReader(cockpit_brain_dir) if cockpit_brain_dir is not None else None,
        codex_reader=CodexTranscriptReader(cockpit_codex_dir) if cockpit_codex_dir is not None else None,
        deepseek_reader=DeepSeekZstdTranscriptReader(cockpit_deepseek_dir) if cockpit_deepseek_dir is not None else None,
        agy_driver=cockpit_agy_driver,
    )

    def mount(r: Request) -> BridgeMount:
        m = by_id.get(r.path_params["bridge"])
        if not m:
            raise Problem(404, "目标桥不存在")
        return m

    def resolve_auth(r: Request) -> tuple[str, HubSession | None]:
        auth = r.headers.get("authorization", "")
        if auth:
            s, _, t = auth.partition(" ")
            if s.lower() != "bearer" or not t or not t.isascii():
                raise Problem(401, "需要该桥令牌")
            return auth, None
        sid = r.cookies.get(COOKIE_NAME)
        if sid:
            sess = sessions.get(sid)
            if not sess or sess.expires_at <= time.time():
                sessions.pop(sid, None)
                raise Problem(401, "本机会话已失效或未登录")
            if r.method not in {"GET", "HEAD", "OPTIONS"}:
                csrf = r.headers.get("x-csrf-token", "")
                if not csrf or not secrets.compare_digest(csrf, sess.csrf_token):
                    raise Problem(403, "CSRF 校验失败")
            return "", sess
        raise Problem(401, "需要认证（本机会话或桥令牌）")

    def bridge_auth_for(m: BridgeMount, bearer: str, sess: HubSession | None) -> str:
        if bearer:
            return bearer
        if sess is None:
            raise Problem(401, "未认证")
        tok = leader_tokens.get(m.id)
        if not tok:
            raise Problem(503, f"桥 {m.id} 未配置本机 Leader 会话令牌")
        return f"Bearer {tok}"

    async def fwd_raw(m: BridgeMount, method: str, path: str, auth: str, *, body=None, params=None, check: bool = True) -> tuple[int, dict]:
        try:
            async with httpx.AsyncClient(base_url=m.url, timeout=10, trust_env=False, follow_redirects=False, transport=transport) as c:
                if check:
                    h = await c.get("/health")
                    identity = h.json() if h.status_code == 200 else {}
                    if (
                        not isinstance(identity, dict)
                        or identity.get("mode") != "bridge"
                        or identity.get("read_only")
                        or identity.get("protocol_version") != "1"
                    ):
                        raise Problem(409, f"桥 {m.id} 不是可写 bridge")
                res = await c.request(method, path, headers={"Authorization": auth}, json=body, params=params)
                if res.is_redirect:
                    raise Problem(502, "真实桥返回意外跳转，未跟随")
                data = res.json() if res.content else {}
        except Problem:
            raise
        except (httpx.HTTPError, ValueError) as e:
            raise Problem(502, f"桥 {m.id} 不可达或响应无效；请先查任务列表，不要重复提交") from e
        return res.status_code, data

    async def fwd(m: BridgeMount, method: str, path: str, auth: str, *, body=None, params=None, check: bool = True):
        status_code, data = await fwd_raw(m, method, path, auth, body=body, params=params, check=check)
        return JSONResponse(data, status_code=status_code)

    async def exchange_session(r: Request):
        body = await payload(r, BootstrapExchange)
        code_hash = hashlib.sha256(body.code.encode("utf-8")).hexdigest()
        otp_file = otp_dir / f"{code_hash}.json"
        used_file = otp_dir / f"{code_hash}.used"
        try:
            otp_file.rename(used_file)
        except FileNotFoundError:
            return JSONResponse(
                {
                    "authenticated": False,
                    "code": "BOOTSTRAP_EXPIRED_OR_USED",
                    "detail": "引导码无效或已使用，请从当前运行实例重新打开最新一次性登录链接",
                },
                status_code=401,
            )
        try:
            record = json.loads(used_file.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return JSONResponse(
                {
                    "authenticated": False,
                    "code": "BOOTSTRAP_EXPIRED_OR_USED",
                    "detail": "引导码无效，请从当前运行实例重新打开最新一次性登录链接",
                },
                status_code=401,
            )
        finally:
            used_file.unlink(missing_ok=True)
        if not isinstance(record, dict) or float(record.get("expires_at", 0)) <= time.time():
            return JSONResponse(
                {
                    "authenticated": False,
                    "code": "BOOTSTRAP_EXPIRED_OR_USED",
                    "detail": "引导码已过期，请从当前运行实例重新打开最新一次性登录链接",
                },
                status_code=401,
            )
        if record.get("role") != "leader":
            raise Problem(403, "本机引导仅允许签发 leader 会话")
        return _issue_browser_leader_session()

    pw_file = hub_state_dir / "workbench_password.local.json"
    pw_rate: dict[str, Any] = {"fails": 0, "locked_until": 0.0}

    def _issue_browser_leader_session() -> JSONResponse:
        sid = secrets.token_urlsafe(32)
        csrf = secrets.token_urlsafe(32)
        sess_ttl = SESSION_TTL
        raw_ttl = os.environ.get("MEOW_HUB_SESSION_TTL", "").strip()
        if raw_ttl.isdigit():
            sess_ttl = max(SESSION_TTL, min(43200, int(raw_ttl)))
        sessions[sid] = HubSession(session_id=sid, role="leader", csrf_token=csrf, expires_at=time.time() + sess_ttl)
        res = JSONResponse({"authenticated": True, "role": "leader", "csrf_token": csrf, "expires_in": sess_ttl})
        res.set_cookie(COOKIE_NAME, sid, max_age=sess_ttl, httponly=True, samesite="strict", path="/")
        return res

    def _scrypt_hash(pw: str, salt: bytes) -> str:
        return hashlib.scrypt(pw.encode("utf-8"), salt=salt, n=2**14, r=8, p=1, dklen=32).hex()

    def password_record() -> dict[str, Any]:
        try:
            record = json.loads(pw_file.read_text(encoding="utf-8"))
            if not isinstance(record, dict):
                raise ValueError("password record is not a mapping")
            return record
        except (OSError, ValueError):
            raise Problem(500, "本机密码文件损坏，请重新设置") from None

    async def password_status(r: Request):
        configured = pw_file.is_file()
        owner_ready = configured and password_record().get("owner_confirmation") is True
        return JSONResponse({"configured": configured, "owner_ready": owner_ready,
                             "setup_requires_owner": bool(owner_token)}, headers={"Cache-Control": "no-store"})

    async def password_setup(r: Request):
        body = await payload(r, PasswordLoginInput)
        owner_setup = bool(owner_token and r.headers.get("authorization"))
        if owner_setup:
            owner_only(*resolve_auth(r))
        if pw_file.is_file() and (
            not owner_setup or password_record().get("owner_confirmation") is True
        ):
            raise Problem(409, "本机工作台密码已设置，请直接输入密码登录")
        salt = secrets.token_bytes(16)
        record = {
            "salt_hex": salt.hex(), "hash_hex": _scrypt_hash(body.password, salt),
            "created_at": int(time.time()), "owner_confirmation": owner_setup,
        }
        pw_file.parent.mkdir(parents=True, exist_ok=True)
        tmp = pw_file.with_suffix(".tmp")
        tmp.write_text(json.dumps(record), encoding="utf-8")
        if os.name != "nt":
            os.chmod(tmp, 0o600)
        os.replace(tmp, pw_file)
        pw_rate["fails"] = 0
        pw_rate["locked_until"] = 0.0
        return _issue_browser_leader_session()

    def verify_workbench_password(password: str, *, owner_confirmation: bool = False) -> None:
        now = time.time()
        if pw_rate["locked_until"] > now:
            wait_s = int(pw_rate["locked_until"] - now) + 1
            raise Problem(429, f"密码错误次数过多，请 {wait_s} 秒后再试")
        if not pw_file.is_file():
            raise Problem(404, "尚未设置本机工作台密码，请先设置密码")
        rec = password_record()
        if owner_confirmation and rec.get("owner_confirmation") is not True:
            raise Problem(403, "首次启用 Owner 密码确认需使用 Owner 令牌设置密码")
        try:
            salt = bytes.fromhex(str(rec["salt_hex"]))
            expected = str(rec["hash_hex"])
        except (OSError, ValueError, KeyError):
            raise Problem(500, "本机密码文件损坏，请重新设置") from None
        if not (6 <= len(password) <= 128 and secrets.compare_digest(_scrypt_hash(password, salt), expected)):
            pw_rate["fails"] += 1
            if pw_rate["fails"] >= 5:
                pw_rate["locked_until"] = now + 60.0
                pw_rate["fails"] = 0
                raise Problem(429, "密码连续错误 5 次，已锁定 60 秒")
            raise Problem(403 if owner_confirmation else 401, "密码错误")
        pw_rate["fails"] = 0
        pw_rate["locked_until"] = 0.0

    async def password_login(r: Request):
        body = await payload(r, PasswordLoginInput)
        verify_workbench_password(body.password)
        return _issue_browser_leader_session()

    async def session_info(r: Request):
        sid = r.cookies.get(COOKIE_NAME)
        if not r.headers.get("authorization") and not sid:
            return JSONResponse(
                {
                    "authenticated": False,
                    "code": "NO_BROWSER_SESSION",
                    "detail": "当前浏览器尚未建立本机工作台会话，请从当前运行实例的一次性登录链接进入",
                },
                status_code=401,
            )
        if not r.headers.get("authorization") and sid:
            sess_obj = sessions.get(sid)
            if not sess_obj or sess_obj.expires_at <= time.time():
                sessions.pop(sid, None)
                return JSONResponse(
                    {
                        "authenticated": False,
                        "code": "SESSION_EXPIRED",
                        "detail": "本机浏览器会话已过期，请从当前运行实例重新打开一次性登录链接",
                    },
                    status_code=401,
                )
        _, sess = resolve_auth(r)
        if sess is None:
            return JSONResponse(
                {
                    "authenticated": False,
                    "code": "NO_BROWSER_SESSION",
                    "detail": "当前未使用本机会话",
                },
                status_code=401,
            )
        return JSONResponse(
            {
                "authenticated": True,
                "role": sess.role,
                "csrf_token": sess.csrf_token,
                "expires_in": int(max(0, sess.expires_at - time.time())),
            }
        )

    from .subscriptions import subscription_advice

    async def subscription_view():
        readings = await quota_reader.read() if quota_reader else {}
        states = {}
        if v1_engine.direct_reader is not None:
            for pool in ("gemini", "antigravity_claude_gpt", "work_codex", "deepseek"):
                state = v1_engine.get_pool_state("claude" if pool == "antigravity_claude_gpt" else pool, auto_sync=False)
                states[pool] = state["effective_availability"]
        return {"readings": readings, "advice": subscription_advice(readings, v1_engine.profiles),
                "quota_states": states}

    async def quota_center(r: Request):
        _, sess = resolve_auth(r)
        if sess is None:
            raise Problem(401, "需要本机授权会话")
        data = {"readings": {}}
        if gate is not None:
            data["budget"] = gate.budget_view()
        if sess.role in ("owner", "leader"):
            data.update(await subscription_view())
        return JSONResponse(data, headers={"Cache-Control": "no-store"})

    async def logout(r: Request):
        _, sess = resolve_auth(r)
        if sess is not None:
            sessions.pop(sess.session_id, None)
        res = JSONResponse({"authenticated": False})
        res.delete_cookie(COOKIE_NAME, path="/")
        return res

    async def bridges(_):
        return JSONResponse(
            {
                "mode": "unified_bridge",
                "bridges": [{"id": m.id, "label": m.label, "allowed_assignees": sorted(m.allowed)} for m in mounts],
            }
        )

    async def merged_tasks(r: Request):
        bearer, sess = resolve_auth(r)
        limit = integer(r, "limit", 40, 1, 100)
        before = integer(r, "before", 2**63 - 1, 1, 2**63 - 1)
        all_tasks: list[dict] = []
        errors: list[dict] = []
        for m in mounts:
            try:
                auth = bridge_auth_for(m, bearer, sess)
                status_code, data = await fwd_raw(
                    m, "GET", "/api/v1/tasks", auth, params={"limit": limit, "before": before}, check=True
                )
                if status_code != 200 or not isinstance(data, dict):
                    detail = data.get("detail", "查询失败") if isinstance(data, dict) else "查询失败"
                    errors.append({"bridge": m.id, "label": m.label, "status": status_code, "detail": detail})
                    continue
                for item in data.get("tasks", []):
                    if isinstance(item, dict):
                        all_tasks.append({**item, "bridge": m.id, "bridge_label": m.label})
            except Problem as exc:
                errors.append({"bridge": m.id, "label": m.label, "status": exc.status, "detail": exc.detail})
        all_tasks.sort(key=lambda t: (str(t.get("updated_at", "")), str(t.get("task_id", ""))), reverse=True)
        return JSONResponse({"tasks": all_tasks[:limit], "errors": errors, "partial_failure": bool(errors)})

    async def dispatch(r: Request):
        bearer, sess = resolve_auth(r)
        if sess is None:
            raise Problem(401, "新版派单只接受已授权本机会话")
        if os.environ.get("MEOW_HUB_DISPATCH_PAUSED") == "1":
            raise Problem(503, "派单已暂停（MEOW_HUB_DISPATCH_PAUSED=1），请先恢复")
        idem_key = r.headers.get("idempotency-key")
        if not idem_key or not IDEMPOTENCY_KEY.fullmatch(idem_key):
            raise Problem(422, "dispatch 必须提供有效的 Idempotency-Key")
        body = await payload(r, DispatchInput)
        key = body.model.strip().lower()
        if key == "codex":
            raise Problem(403, "Codex 自动派单尚未验证，暂不开放")
        target = MODEL_ROUTES.get(key)
        if target is None:
            raise Problem(422, f"未知模型路由: {body.model}")
        if target.requires_explicit_manual and not body.explicit_manual:
            raise Problem(403, f"{target.assignee} 必须显式手动选择后才能派发")
        m = by_id.get(target.bridge)
        if m is None:
            raise Problem(404, "目标桥不存在")
        spec = TaskInput(
            objective=body.objective,
            context=body.context or body.objective,
            acceptance_criteria=body.acceptance_criteria,
            assignee=target.assignee,
            risk="low",
            operation="analysis",
            complex_engineering=body.complex_engineering,
            mock_request_decision=False,
        )
        if spec.assignee == "claude" and not spec.complex_engineering:
            raise Problem(403, "派发 Claude 必须开启 complex_engineering 并经 Owner 审批")
        if gate is None:
            raise Problem(503, "派单需要启用 BudgetGate")
        if v1_engine.direct_reader is not None:
            await quota_reader.refresh_pool(gate._resolve_pool(target.assignee, time.time()))
        req_hash = hashlib.sha256(spec.model_dump_json().encode("utf-8")).hexdigest()
        outcome, cached_status, cached_body = dedup.acquire(idem_key, req_hash)
        if outcome == "conflict":
            raise Problem(409, "幂等键冲突，请求内容不一致")
        if outcome == "in_flight":
            raise Problem(409, "同一任务正在派发，请勿重复提交")
        if outcome == "ambiguous":
            raise Problem(409, "上次派发结果未明，禁止重复提交；需先对账原任务和预算")
        if outcome == "completed":
            return JSONResponse(cached_body, status_code=cached_status)
        decision = gate.reserve(assignee=target.assignee, model=key, execution_id=idem_key)
        if not decision.get("allow"):
            dedup.release(idem_key)
            return JSONResponse(
                {"detail": decision.get("reason") or "额度门禁拒绝", "code": decision.get("code"), "gate": decision},
                status_code=403,
            )
        if decision.get("replayed"):
            dedup.mark_ambiguous(idem_key)
            raise Problem(409, "预算账本已有该派单记录，需先对账")
        reservation_id = decision["reservation_id"]
        try:
            auth = bridge_auth_for(m, bearer, sess)
            status_code, data = await fwd_raw(m, "POST", "/api/v1/tasks", auth, body=spec.model_dump(mode="json"), check=True)
        except Problem as exc:
            if exc.status >= 500:
                dedup.mark_ambiguous(idem_key)
            else:
                gate.release(reservation_id, reason=exc.detail)
                dedup.release(idem_key)
            raise
        if status_code >= 500:
            dedup.mark_ambiguous(idem_key)
            raise Problem(502, f"桥 {m.id} 返回上游错误({status_code})；结果未明，请先查任务列表")
        if status_code >= 400:
            if reservation_id:
                gate.release(reservation_id, reason="upstream_4xx")
            dedup.release(idem_key)
            return JSONResponse(data, status_code=status_code)
        if status_code != 201 or not isinstance(data, dict) or not data.get("task_id"):
            dedup.mark_ambiguous(idem_key)
            raise Problem(502, "桥未返回可核对的任务回执，需对账原任务和预算")
        gate.commit(reservation_id)
        dedup.complete(idem_key, status_code, data)
        return JSONResponse(data, status_code=status_code)

    def owner_only(bearer: str, sess: HubSession | None) -> None:
        if sess is not None:
            raise Problem(403, "该操作需要 Owner 二次确认")
        if not bearer:
            raise Problem(401, "需要 Owner 令牌")
        supplied = bearer.partition(" ")[2]
        if not owner_token or not secrets.compare_digest(supplied, owner_token):
            raise Problem(403, "需要已配置的有效 Owner 令牌")

    def confirm_owner(r: Request) -> None:
        password = r.headers.get("x-owner-password")
        if owner_token and password is not None and not r.headers.get("authorization"):
            _, sess = resolve_auth(r)
            if sess is None:
                raise Problem(401, "密码二次确认需要已登录的工作台会话")
            if r.headers.get("x-owner-password-encoding") == "percent-utf8":
                try:
                    password = unquote(password, encoding="utf-8", errors="strict")
                except UnicodeError:
                    password = ""
            verify_workbench_password(password, owner_confirmation=True)
            return
        owner_only(*resolve_auth(r))

    async def budget_preflight(r: Request):
        _, sess = resolve_auth(r)
        if sess is None:
            raise Problem(401, "需要本机授权会话")
        if gate is None:
            raise Problem(503, "额度门禁未启用（MEOW_HUB_BUDGET_GATE=0）")
        assignee = r.query_params.get("assignee", "").strip()
        if not assignee:
            raise Problem(422, "缺少 assignee")
        est_raw = r.query_params.get("estimated_cost")
        try:
            estimated = float(est_raw) if est_raw not in (None, "") else None
        except ValueError as exc:
            raise Problem(422, "estimated_cost 必须是数字") from exc
        model = r.query_params.get("model", "").strip()
        return JSONResponse(gate.preflight(assignee=assignee, model=model, estimated_cost=estimated))

    async def queue_preflight(r: Request):
        _, sess = resolve_auth(r)
        if sess is None:
            raise Problem(401, "需要本机授权会话")
        rows = []
        for m in mounts:
            try:
                status_code, data = await fwd_raw(m, "GET", "/health", bridge_auth_for(m, "", sess), check=False)
                healthy = status_code == 200 and isinstance(data, dict) and data.get("mode") == "bridge"
                rows.append({"id": m.id, "healthy": healthy, "detail": None if healthy else data})
            except Problem as exc:
                rows.append({"id": m.id, "healthy": False, "detail": exc.detail})
        return JSONResponse(
            {
                "read_only": True,
                "gate_enabled": gate is not None,
                "dispatch_paused": os.environ.get("MEOW_HUB_DISPATCH_PAUSED") == "1",
                "bridges": rows,
            }
        )

    async def org_tree(r: Request):
        _, sess = resolve_auth(r)
        if sess is None:
            raise Problem(401, "需要本机授权会话")
        if org is None:
            raise Problem(503, "组织模型未启用")
        now = time.time()
        active_ids = {b["binding_id"] for b in cockpit.active_mcp_bindings(now=now)}
        return JSONResponse(org.tree(active_mcp_ids=active_ids, now=now, heartbeat_ttl=COCKPIT_HEARTBEAT_TTL_SECONDS))

    async def org_member_create(r: Request):
        bearer, sess = resolve_auth(r)
        owner_only(bearer, sess)
        if org is None:
            raise Problem(503, "组织模型未启用")
        body = await payload(r, OrgMemberInput)
        if body.status != "OFFLINE":
            raise Problem(422, "成员状态由 MCP 心跳决定，登记时只允许 OFFLINE")
        if body.mcp_binding_id is not None:
            bindings = cockpit.active_mcp_bindings(now=time.time(), binding_id=body.mcp_binding_id)
            if not bindings:
                raise Problem(422, "MCP 绑定不存在、已过期或已停用")
            binding = bindings[0]
            if (body.client_kind, body.model, body.session_id) != (
                binding["client_app"], binding["model_id"], binding["session_id"]
            ):
                raise Problem(422, "成员的客户端、模型与会话必须与 MCP 绑定一致")
        try:
            member = org.upsert_member(
                body.member_id,
                body.name,
                body.model,
                body.provider,
                body.group_id,
                body.role,
                duties=body.duties or "",
                capabilities=body.capabilities,
                permissions=body.permissions,
                client_kind=body.client_kind,
                client_endpoint=body.client_endpoint,
                session_id=body.session_id,
                pool_id=body.pool_id,
                status=body.status,
                mcp_binding_id=body.mcp_binding_id,
                keep_mcp_binding="mcp_binding_id" not in body.model_fields_set,
            )
        except OrgBindingConflict as exc:
            raise Problem(409, str(exc)) from exc
        except (ValueError, KeyError) as exc:
            raise Problem(422, str(exc)) from exc
        # Registration is not presence evidence. Read the tree for effective status.
        return JSONResponse({**member, "status": "OFFLINE", "status_source": None, "status_at": None}, status_code=201)

    def sync_org_heartbeat(binding: dict, live_status: str, observed_at: float) -> None:
        if org is None:
            return
        status = {
            "ACTIVE": "ONLINE", "ONLINE": "ONLINE", "IDLE": "IDLE",
            "RUNNING_TOOL": "BUSY", "THINKING": "BUSY", "BUSY": "BUSY",
            "WAITING_USER": "IDLE", "WAITING_APPROVAL": "NEEDS_APPROVAL",
            "NEEDS_APPROVAL": "NEEDS_APPROVAL", "SLEEPING": "SLEEPING",
            "OFFLINE": "OFFLINE", "ERROR": "ERROR",
        }.get(live_status.strip().upper())
        if status is not None:
            org.record_mcp_heartbeat(
                binding_id=binding["binding_id"], client_app=binding["client_app"],
                model_id=binding["model_id"], session_id=binding["session_id"],
                status=status, observed_at=observed_at,
            )

    async def approvals_create(r: Request):
        bearer, sess = resolve_auth(r)
        owner_only(bearer, sess)
        if gate is None:
            raise Problem(503, "额度门禁未启用")
        body = await payload(r, ApprovalInput)
        try:
            record = gate.register_approval(
                assignee=body.assignee, approver="owner", scope=body.scope, ttl_seconds=body.ttl_seconds, note=body.note
            )
        except (ValueError, KeyError) as exc:
            raise Problem(422, str(exc)) from exc
        return JSONResponse(record or {"assignee": body.assignee}, status_code=201)

    async def me(r: Request):
        bearer, sess = resolve_auth(r)
        m = mount(r)
        return await fwd(m, "GET", "/api/v1/me", bridge_auth_for(m, bearer, sess), check=True)

    async def tasks(r: Request):
        bearer, sess = resolve_auth(r)
        m = mount(r)
        a = bridge_auth_for(m, bearer, sess)
        if r.method == "POST":
            if sess is not None:
                raise Problem(403, "本机会话禁止直接调用旧桥派单接口，请使用 /api/hub/dispatch")
            sp = await payload(r, TaskInput)
            if sp.mock_request_decision:
                raise Problem(403, "禁止模拟决策")
            if sp.assignee not in m.allowed:
                raise Problem(403, f"桥 {m.id} 不允许派给 {sp.assignee}")
            if sp.operation != "analysis":
                raise Problem(403, "仅允许 analysis")
            return await fwd(m, "POST", "/api/v1/tasks", a, body=sp.model_dump(mode="json"), check=True)
        return await fwd(
            m,
            "GET",
            "/api/v1/tasks",
            a,
            params={"limit": integer(r, "limit", 40, 1, 100), "before": integer(r, "before", 2**63 - 1, 1, 2**63 - 1)},
        )

    async def detail(r: Request):
        bearer, sess = resolve_auth(r)
        m, tid = mount(r), r.path_params["task_id"]
        if not TID.fullmatch(tid):
            raise Problem(422, "无效 task_id")
        return await fwd(m, "GET", f"/api/v1/tasks/{tid}", bridge_auth_for(m, bearer, sess))

    async def events(r: Request):
        bearer, sess = resolve_auth(r)
        m, tid = mount(r), r.path_params["task_id"]
        if not TID.fullmatch(tid):
            raise Problem(422, "无效 task_id")
        return await fwd(
            m,
            "GET",
            f"/api/v1/tasks/{tid}/events",
            bridge_auth_for(m, bearer, sess),
            params={"after": integer(r, "after", 0, 0, 2**63 - 1), "limit": integer(r, "limit", 40, 1, 200)},
        )

    async def verdict(r: Request):
        bearer, sess = resolve_auth(r)
        m, tid, st = mount(r), r.path_params["task_id"], r.path_params["stage"]
        if not TID.fullmatch(tid) or st not in {"execution", "review", "merge"}:
            raise Problem(404, "无效路径")
        if sess is not None and st in {"execution", "merge"}:
            raise Problem(403, "Owner 审批阶段禁止使用本机会话，请使用 Owner 令牌")
        b = await payload(r, Verdict)
        return await fwd(
            m, "POST", f"/api/v1/tasks/{tid}/verdict/{st}", bridge_auth_for(m, bearer, sess), body=b.model_dump(mode="json"), check=True
        )

    async def decide(r: Request):
        bearer, sess = resolve_auth(r)
        m, tid = mount(r), r.path_params["task_id"]
        if not TID.fullmatch(tid):
            raise Problem(422, "无效 task_id")
        b = await payload(r, Decision)
        return await fwd(
            m, "POST", f"/api/v1/tasks/{tid}/decision", bridge_auth_for(m, bearer, sess), body=b.model_dump(mode="json"), check=True
        )

    from contextlib import asynccontextmanager

    app_holder: dict[str, Any] = {}
    auto_qa_cb, auto_rework_cb = build_scheduler_dispatchers(
        app_state_getter=lambda: app_holder["app"].state,
        engine=v1_engine,
        orchestrator=v1_orchestrator,
        codex_adapter=resolved_codex_adapter,
        deepseek_adapter=resolved_dsh_adapter,
    )
    import sys as _sys
    toast_enabled = (
        _sys.platform == "win32"
        and "unittest" not in _sys.modules
        and os.environ.get("MEOW_ENABLE_TOAST", "1").strip().lower() not in ("0", "false", "no")
    )
    v1_scheduler = PipelineScheduler(
        v1_engine,
        orchestrator=v1_orchestrator,
        auto_qa_dispatcher=auto_qa_cb,
        auto_rework_dispatcher=auto_rework_cb,
        enable_toast=toast_enabled,
        hub_port=port,
    )

    from .v1.desktop_fusion import DesktopFusionBroker
    desktop_fusion = DesktopFusionBroker(clock=v1_engine._clock, state_dir=hub_state_dir / "desktop-fusion")

    @asynccontextmanager
    async def lifespan(_app):
        # The engine and desktop journal are separate durability domains.
        # Reconcile pending cancel flags and freeze pre-ACK uncertainty before
        # enabling the scheduler; never create a replacement native session.
        for job in desktop_fusion.recovery_jobs():
            try:
                att = v1_engine.get_attempt(job["attempt_id"])
                if att["dispatch_id"] != job["dispatch_id"] or att["task_id"] != job["task_id"]:
                    raise ValueError("desktop journal attempt scope mismatch")
                # Successful read-only release also stores status=CANCELLED.
                # Only the actual cancellation intent may freeze the receipt as
                # a cancellation; a terminal status alone is not proof.
                if att["cancel_requested"]:
                    desktop_fusion.request_cancel(job["dispatch_id"])
                if job["state"] == "RECOVERING":
                    v1_engine.hold_uncertain_dispatch(attempt_id=job["attempt_id"], dispatch_id=job["dispatch_id"],
                                                     source="deepseek_adapter")
            except Exception:
                # Missing/corrupt records remain held, not silently replayed.
                logger.exception("Could not reconcile interrupted desktop attempt.")

        if not local_only:
            try:
                moved = v1_engine.reconcile_timeouts()
                if moved:
                    logger.info("Startup reconciled %d expired V1 attempt lease(s).", len(moved))
            except Exception:
                logger.exception("Failed to reconcile expired V1 attempt leases on startup.")
        if not local_only and resolved_dsh_adapter is not None:
            try:
                dsh_moved = resolved_dsh_adapter.reconcile_after_restart()
                if dsh_moved:
                    logger.info("Startup reconciled %d interrupted DeepSeek launch(es).", len(dsh_moved))
            except Exception:
                logger.exception("Failed to reconcile interrupted DeepSeek launches on startup.")
        if not local_only:
            v1_scheduler.start(reclaim_on_startup=True)
        worker = asyncio.create_task(quota_reader.refresh_loop()) if v1_engine.direct_reader else None
        try:
            yield
        finally:
            if not local_only:
                await v1_scheduler.stop()
            if worker is not None:
                worker.cancel()
                await asyncio.gather(worker, return_exceptions=True)
            if gate is not None:
                gate.close()
            if org is not None:
                org.close()
            v1_engine.close()
            desktop_fusion.close()

    v1_routes = build_v1_engine_routes(
        v1_engine,
        subscription_view=subscription_view,
        resolve_auth=resolve_auth,
        owner_only=owner_only,
        confirm_owner=confirm_owner,
        idem_regex=IDEMPOTENCY_KEY,
        orchestrator=v1_orchestrator,
        deepseek_adapter=resolved_dsh_adapter,
        codex_adapter=resolved_codex_adapter,
        scheduler=v1_scheduler,
        desktop_fusion=desktop_fusion,
    )
    cockpit_routes = build_cockpit_routes(
        cockpit,
        resolve_auth=resolve_auth,
        owner_only=owner_only,
        port=port,
        on_mcp_heartbeat=sync_org_heartbeat,
    )
    async def health(request: Request):
        response = JSONResponse({"ok": True})
        instance = getattr(request.app.state, "launcher_instance", None)
        if instance:
            response.headers["X-MeowAI-Instance"] = instance
        return response

    app = Starlette(
        exception_handlers={
            Problem: lambda _, e: JSONResponse({"detail": e.detail}, status_code=e.status),
            V1EngineError: lambda _, e: JSONResponse(e.to_dict(), status_code=e.status),
        },
        lifespan=lifespan,
        routes=[
            Route("/health", health, methods=["GET"]),
            Route("/", lambda _: FileResponse(STATIC / "workbench.html")),
            Route("/workbench.js", lambda _: FileResponse(STATIC / "workbench.js", media_type="text/javascript")),
            Route("/workbench.css", lambda _: FileResponse(STATIC / "workbench.css", media_type="text/css")),
            Route("/api/hub/session/exchange", exchange_session, methods=["POST"]),
            Route("/api/hub/session/password-status", password_status, methods=["GET"]),
            Route("/api/hub/session/password-setup", password_setup, methods=["POST"]),
            Route("/api/hub/session/password-login", password_login, methods=["POST"]),
            Route("/api/hub/session", session_info, methods=["GET"]),
            Route("/api/hub/quotas", quota_center, methods=["GET"]),
            Route("/api/hub/session/logout", logout, methods=["POST"]),
            Route("/api/hub/tasks", merged_tasks, methods=["GET"]),
            Route("/api/hub/dispatch", dispatch, methods=["POST"]),
            Route("/api/hub/bridges", bridges),
            Route("/api/hub/budget/preflight", budget_preflight, methods=["GET"]),
            Route("/api/hub/queue/preflight", queue_preflight, methods=["GET"]),
            Route("/api/hub/org", org_tree, methods=["GET"]),
            Route("/api/hub/org/members", org_member_create, methods=["POST"]),
            Route("/api/hub/approvals", approvals_create, methods=["POST"]),
            Route("/api/hub/{bridge}/me", me),
            Route("/api/hub/{bridge}/tasks", tasks, methods=["GET", "POST"]),
            Route("/api/hub/{bridge}/tasks/{task_id}", detail),
            Route("/api/hub/{bridge}/tasks/{task_id}/events", events),
            Route("/api/hub/{bridge}/tasks/{task_id}/verdict/{stage}", verdict, methods=["POST"]),
            Route("/api/hub/{bridge}/tasks/{task_id}/decision", decide, methods=["POST"]),
            *v1_routes,
            *cockpit_routes,
        ],
    )
    if local_only:
        # Select registered routes, not request path prefixes. New write endpoints
        # must be explicitly considered before becoming available in this mode.
        allowed = {
            "/health", "/", "/workbench.js", "/workbench.css",
            "/api/hub/session", "/api/hub/session/exchange", "/api/hub/session/logout",
            "/api/hub/session/password-status", "/api/hub/session/password-setup",
            "/api/hub/session/password-login",
            "/api/v1/engine/overview", "/api/v1/engine/events",
            "/api/v1/engine/tasks", "/api/v1/engine/tasks/{task_id}",
            "/api/v1/engine/tasks/{task_id}/close",
        }

        async def unavailable(_request):
            return JSONResponse(
                {"code": "LOCAL_ONLY", "detail": "本地登记模式仅支持建单、编辑、关闭和查阅记录"},
                status_code=409,
            )

        app.router.routes[:] = [route for route in app.routes if route.path in allowed]
        app.router.routes.append(Route("/api/{path:path}", unavailable, methods=["GET", "POST", "PATCH", "DELETE"]))
    local = {f"127.0.0.1:{port}", f"localhost:{port}"}

    async def guard(req: Request, call_next):
        h, o = req.headers.get("host"), req.headers.get("origin")
        sfs = req.headers.get("sec-fetch-site")
        if (
            h not in local
            or (o is not None and o != f"http://{h}")
            or (req.method not in {"GET", "HEAD", "OPTIONS"} and o != f"http://{h}")
            or (req.url.path.startswith("/api/") and sfs is not None and sfs not in {"same-origin", "none"})
        ):
            return JSONResponse({"detail": "仅限本机同源"}, status_code=403)
        res = await call_next(req)
        res.headers["Cache-Control"] = "no-store"
        res.headers["X-Content-Type-Options"] = "nosniff"
        res.headers["Referrer-Policy"] = "no-referrer"
        res.headers["Content-Security-Policy"] = (
            "default-src 'self'; object-src 'none'; base-uri 'none'; frame-ancestors 'none'; form-action 'none'"
        )
        return res

    app_holder["app"] = app
    app.state.gate = gate
    app.state.org = org
    app.state.v1_engine = v1_engine
    app.state.v1_orchestrator = v1_orchestrator
    app.state.v1_scheduler = v1_scheduler
    app.state.local_only = local_only
    app.state.cockpit = None if local_only else cockpit
    app.state.deepseek_key_file = hub_state_dir / "deepseek_api_key.local.txt"
    app.state.deepseek_balance_url = None
    app.state.deepseek_cred_state = {"lock": threading.Lock(), "generation": 0}
    app.state.deepseek_adapter = resolved_dsh_adapter
    app.state.codex_adapter = resolved_codex_adapter
    app.state.desktop_fusion = desktop_fusion
    app.add_middleware(BaseHTTPMiddleware, dispatch=guard)
    return app


def configured_hub(
    *, port: int, state_dir: Path | None, bootstrap_dir: Path | None,
    v1_db: Path | None, owner_token: str | None, local_only: bool = False,
):
    """Shared production configuration for the CLI and desktop launcher."""
    from dataclasses import replace

    mounts = []
    for mount in MOUNTS:
        configured = os.environ.get(f"MEOW_HUB_{mount.id.upper()}_DATA_DIR")
        if configured:
            directory = Path(configured)
            if not directory.is_absolute() or ".." in directory.parts:
                raise ValueError("An explicit absolute bridge data directory is required")
            mount = replace(mount, data_dir=directory)
        mounts.append(mount)
    from .quota_center import IDENTITY_BASES
    from .direct_quota import DirectReadings

    accounts = {
        pool: ref for pool in IDENTITY_BASES
        if (ref := os.getenv(f"MEOW_QUOTA_{pool.upper()}_ACCOUNT_REF", "").strip())
    }
    return build_hub(
        tuple(mounts), port=port, v1_expected_pool_accounts=accounts, require_attested_quota=True,
        quota_reader=DirectReadings() if os.name == "nt" and not local_only else None,
        state_dir=state_dir,
        bootstrap_dir=bootstrap_dir,
        v1_db_path=v1_db,
        owner_token=owner_token,
        local_only=local_only,
    )


def main(argv=()):
    import argparse

    import uvicorn

    parser = argparse.ArgumentParser(description="Run the local MeowAI 8770 workbench.")
    parser.add_argument("--state-dir", type=Path)
    parser.add_argument("--bootstrap-dir", type=Path)
    parser.add_argument("--v1-db", type=Path)
    parser.add_argument("--owner-token-file", type=Path)
    parser.add_argument("--port", type=int, default=8770)
    parser.add_argument("--local-only", action="store_true", help="Register tasks without starting execution services")
    args = parser.parse_args(argv)
    if not 1024 <= args.port <= 65535:
        parser.error("--port must be between 1024 and 65535")
    if args.v1_db is not None and (not args.v1_db.is_absolute() or not args.v1_db.is_file()):
        parser.error("--v1-db must be an existing absolute file path")

    owner_token = _load_owner_token(args.owner_token_file)
    if args.owner_token_file is not None and not owner_token:
        parser.error("Invalid Owner credential file")
    app = configured_hub(
        port=args.port, state_dir=args.state_dir, bootstrap_dir=args.bootstrap_dir,
        v1_db=args.v1_db, owner_token=owner_token, local_only=args.local_only,
    )
    uvicorn.run(app, host="127.0.0.1", port=args.port, access_log=False)


if __name__ == "__main__":
    main(None)
