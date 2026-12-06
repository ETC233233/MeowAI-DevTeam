import asyncio
import json
import os
import secrets
from contextlib import asynccontextmanager, contextmanager, suppress
from pathlib import Path
from tempfile import mkstemp

from pydantic import ValidationError
from starlette.applications import Starlette
from starlette.middleware.base import BaseHTTPMiddleware
from starlette.requests import Request
from starlette.responses import FileResponse, JSONResponse, Response
from starlette.routing import Route

from .protocol import (
    AGENTS, ROLES, AccountBindingInput, AlertInput, ApprovalInput, Config, Decision,
    PreflightInput, RevokeAccountBindingInput, Submission, TaskInput, Verdict,
)
from .runner import GitWorkspace, MockAdapter, Runner
from .store import Problem, Store, require_role


STATIC = Path(__file__).parent / "static"
MAX_BODY = 180_000


@contextmanager
def instance_lock(path):
    with path.open("a+b") as lock:
        lock.seek(0)
        if os.name == "nt":
            import msvcrt
            msvcrt.locking(lock.fileno(), msvcrt.LK_NBLCK, 1)
        else:
            import fcntl
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        yield


def credentials(path):
    existing = {}
    if path.exists():
        existing = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(existing, dict):
            raise RuntimeError("Invalid local role tokens")
        is_current = set(existing) == set(ROLES)
        is_previous = set(existing) == set(ROLES) - {"codex"}
        if (not (is_current or is_previous)
                or not all(isinstance(token, str) and len(token) >= 32 and token.isascii()
                           for token in existing.values())
                or len(set(existing.values())) != len(existing)):
            raise RuntimeError("Invalid local role tokens")
        if is_current:
            return existing
    tokens = dict(existing or {})
    for role in ROLES:
        if role not in tokens:
            tokens[role] = secrets.token_urlsafe(32)
    handle, name = mkstemp(prefix=".roles-", suffix=".tmp", dir=path.parent)
    temporary = Path(name)
    try:
        with os.fdopen(handle, "w", encoding="utf-8") as stream:
            json.dump(tokens, stream, indent=2)
        temporary.replace(path)
    finally:
        temporary.unlink(missing_ok=True)
    return tokens


def actor(request):
    scheme, _, token = request.headers.get("authorization", "").partition(" ")
    if scheme.lower() != "bearer" or not token or not token.isascii():
        raise Problem(401, "需要本地角色访问令牌")
    for role, expected in request.app.state.tokens.items():
        if secrets.compare_digest(token, expected):
            return role
    raise Problem(401, "本地角色访问令牌无效")


async def payload(request, model):
    if request.headers.get("content-type", "").partition(";")[0].strip().lower() != "application/json":
        raise Problem(415, "请求正文需要 application/json")
    data = bytearray()
    async for chunk in request.stream():
        if len(data) + len(chunk) > MAX_BODY:
            raise Problem(413, "请求正文过大")
        data.extend(chunk)
    try:
        return model.model_validate_json(data)
    except ValidationError as exc:
        details = [{"field": ".".join(map(str, entry["loc"])), "type": entry["type"]}
                   for entry in exc.errors(include_input=False)]
        raise Problem(422, details) from exc


def integer(request, name, default, lower, upper):
    raw = request.query_params.get(name, str(default))
    try:
        value = int(raw)
    except ValueError as exc:
        raise Problem(422, f"无效的 {name}") from exc
    if not lower <= value <= upper:
        raise Problem(422, f"无效的 {name}")
    return value


def build_app(data_dir: Path, config: Config, *, port=8765,
              budget_config: dict | None = None, collector_secret: bytes | None = None,
              collector_keys: dict[str, bytes] | None = None):
    data_dir = data_dir.resolve()

    @asynccontextmanager
    async def lifespan(app):
        data_dir.mkdir(parents=True, exist_ok=True)
        with instance_lock(data_dir / ".instance.lock"):
            app.state.tokens = credentials(data_dir / "roles.local.json")
            from .budget import BudgetGate
            effective_budget_config = dict(budget_config or {})
            effective_budget_config.setdefault("deepseek_currency", config.deepseek_currency)
            gate = BudgetGate(
                data_dir / "budget.sqlite3",
                data_dir / "quota_observations.json",
                config=effective_budget_config,
                collector_secret=collector_secret,
                collector_keys=collector_keys,
            )
            app.state.store = Store(data_dir / "meowteam.sqlite3", budget_gate=gate)
            app.state.store.reconcile_orphan_reservations()
            app.state.runner = Runner(app.state.store, GitWorkspace(data_dir), config, MockAdapter())
            worker = asyncio.create_task(app.state.runner.worker())
            try:
                yield
            finally:
                worker.cancel()
                with suppress(asyncio.CancelledError):
                    await worker
                app.state.store.close()

    async def problem_handler(request, exc):
        return JSONResponse({"detail": exc.detail}, status_code=exc.status)

    async def health(request):
        return JSONResponse({"status": "ok", "mode": config.mode, "protocol_version": "1"})

    async def whoami(request):
        return JSONResponse({"role": actor(request), "mode": config.mode})

    async def tasks(request):
        role = actor(request)
        store = request.app.state.store
        if request.method == "POST":
            spec = await payload(request, TaskInput)
            return JSONResponse(await asyncio.to_thread(store.create, role, spec), status_code=201)
        limit = integer(request, "limit", 50, 1, 100)
        before = integer(request, "before", 2**63 - 1, 1, 2**63 - 1)
        return JSONResponse(await asyncio.to_thread(store.list, role, limit, before))

    async def task(request):
        return JSONResponse(await asyncio.to_thread(
            request.app.state.store.get, actor(request), request.path_params["task_id"],
        ))

    async def events(request):
        role = actor(request)
        after = integer(request, "after", 0, 0, 2**63 - 1)
        limit = integer(request, "limit", 100, 1, 200)
        return JSONResponse(await asyncio.to_thread(
            request.app.state.store.events, role, after, limit, request.path_params.get("task_id"),
        ))

    async def verdict(request):
        role = actor(request)
        stage = request.path_params["stage"]
        if stage not in {"execution", "review", "merge"}:
            raise Problem(404, "审批阶段不存在")
        body = await payload(request, Verdict)
        return JSONResponse(await asyncio.to_thread(
            request.app.state.store.verdict, role, request.path_params["task_id"], stage, body,
        ))

    async def decide(request):
        role = actor(request)
        body = await payload(request, Decision)
        return JSONResponse(await asyncio.to_thread(
            request.app.state.store.decide, role, request.path_params["task_id"], body,
        ))

    def bridge_actor(request):
        role = actor(request)
        if role not in AGENTS:
            raise Problem(403, "此操作仅由被分配的 Agent 执行")
        if config.mode != "bridge":
            raise Problem(409, "当前使用模拟调度模式")
        return role

    async def claim(request):
        role = bridge_actor(request)
        work = await asyncio.to_thread(
            request.app.state.store.claim, role, config.bridge_lease_seconds, runner="bridge",
        )
        if work is None:
            return Response(status_code=204)
        selected, run_id = work
        runner = request.app.state.runner
        try:
            prepared = await runner.prepare(selected, run_id)
        except Exception as exc:
            await runner.fail(selected, run_id, type(exc).__name__)
            raise Problem(503, "准备执行环境失败") from exc
        return JSONResponse({"run_id": run_id, "task": prepared})

    async def outcome(request):
        role = bridge_actor(request)
        body = await payload(request, Submission)
        return JSONResponse(await asyncio.to_thread(
            request.app.state.store.complete, request.path_params["task_id"],
            role, body.run_id, body.outcome,
        ))

    async def budget_view(request):
        role = actor(request)
        if role not in {"owner", "leader"}:
            raise Problem(403, "此操作仅由 owner 或 leader 执行")
        return JSONResponse(await asyncio.to_thread(request.app.state.store.budget.budget_view))

    async def budget_preflight(request):
        role = actor(request)
        if role not in {"owner", "leader"}:
            raise Problem(403, "此操作仅由 owner 或 leader 执行")
        body = await payload(request, PreflightInput)
        return JSONResponse(await asyncio.to_thread(
            request.app.state.store.budget.preflight,
            assignee=body.assignee,
            estimated_cost=body.estimated_cost,
            require_approval=body.require_approval,
            target_enabled=body.target_enabled,
        ))

    async def budget_approval(request):
        role = actor(request)
        require_role(role, "owner")
        body = await payload(request, ApprovalInput)
        return JSONResponse(
            await asyncio.to_thread(
                request.app.state.store.budget.register_approval,
                assignee=body.assignee,
                approver="owner",
                scope=body.scope,
                ttl_seconds=body.ttl_seconds,
                note=body.note,
            ),
            status_code=201,
        )

    async def budget_alert(request):
        role = actor(request)
        if role not in {"deepseek", "leader", "owner"}:
            raise Problem(403, "此操作仅由协调员或 Owner 创建充值提醒")
        body = await payload(request, AlertInput)
        return JSONResponse(
            await asyncio.to_thread(
                request.app.state.store.budget.create_recharge_alert,
                actor=role,
                pool=body.pool,
                message=body.message,
                assignee=body.assignee,
            ),
            status_code=201,
        )

    async def budget_account_binding(request):
        role = actor(request)
        require_role(role, "owner")
        body = await payload(request, AccountBindingInput)
        return JSONResponse(
            await asyncio.to_thread(
                request.app.state.store.budget.register_account_binding,
                assignee=body.assignee,
                pool=body.pool,
                account_id=body.account_id,
                confirmed_by="owner",
                note=body.note,
            ),
            status_code=201,
        )

    async def budget_account_binding_revoke(request):
        role = actor(request)
        require_role(role, "owner")
        body = await payload(request, RevokeAccountBindingInput)
        return JSONResponse(
            await asyncio.to_thread(
                request.app.state.store.budget.revoke_account_binding,
                assignee=body.assignee,
                revoked_by="owner",
            ),
            status_code=200,
        )

    async def index(request):
        return FileResponse(STATIC / "index.html")

    async def script(request):
        return FileResponse(STATIC / "app.js", media_type="text/javascript")

    async def stylesheet(request):
        return FileResponse(STATIC / "style.css", media_type="text/css")

    app = Starlette(lifespan=lifespan, exception_handlers={Problem: problem_handler}, routes=[
        Route("/", index), Route("/app.js", script), Route("/style.css", stylesheet),
        Route("/health", health), Route("/api/v1/me", whoami),
        Route("/api/v1/tasks", tasks, methods=["GET", "POST"]),
        Route("/api/v1/tasks/{task_id}", task),
        Route("/api/v1/events", events), Route("/api/v1/tasks/{task_id}/events", events),
        Route("/api/v1/tasks/{task_id}/verdict/{stage}", verdict, methods=["POST"]),
        Route("/api/v1/tasks/{task_id}/decision", decide, methods=["POST"]),
        Route("/api/v1/agent/claim", claim, methods=["POST"]),
        Route("/api/v1/agent/tasks/{task_id}/outcome", outcome, methods=["POST"]),
        Route("/api/v1/budget", budget_view),
        Route("/api/v1/budget/preflight", budget_preflight, methods=["POST"]),
        Route("/api/v1/budget/approvals", budget_approval, methods=["POST"]),
        Route("/api/v1/budget/alerts", budget_alert, methods=["POST"]),
        Route("/api/v1/budget/account-bindings", budget_account_binding, methods=["POST"]),
        Route("/api/v1/budget/account-bindings/revoke", budget_account_binding_revoke, methods=["POST"]),
    ])
    local = {f"127.0.0.1:{port}", f"localhost:{port}"}

    async def localhost_only(request: Request, call_next):
        host = request.headers.get("host")
        origin = request.headers.get("origin")
        if host not in local or (origin is not None and origin != f"http://{host}"):
            return JSONResponse({"detail": "仅允许来自本地控制台的请求"}, status_code=403)
        result = await call_next(request)
        result.headers["Cache-Control"] = "no-store"
        result.headers["X-Content-Type-Options"] = "nosniff"
        result.headers["Content-Security-Policy"] = (
            "default-src 'self'; object-src 'none'; base-uri 'none'; frame-ancestors 'none'; "
            "form-action 'none'"
        )
        return result

    app.add_middleware(BaseHTTPMiddleware, dispatch=localhost_only)
    return app
