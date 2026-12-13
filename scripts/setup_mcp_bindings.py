"""One-click Owner bootstrap for MeowAI 1.0 V1 8770 MCP bindings (--token-file mode).

Run locally by the Owner against a running 8770 hub:
    python -B scripts/setup_mcp_bindings.py --state-dir %LOCALAPPDATA%\\MeowAI\\live-1.0

Never prints raw tokens to stdout. Writes private .token files under <state-dir>/tokens/
and ready-to-use client config snippets under <state-dir>/mcp-configs/.
"""
from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import sys
import tempfile
from typing import Any
from urllib.error import HTTPError, URLError
from urllib.request import HTTPRedirectHandler, Request, build_opener


DEFAULT_ROSTER: list[dict[str, str]] = [
    {
        "member_id": "gemini-leader",
        "name": "Gemini 主会话（协调负责人）",
        "provider": "antigravity",
        "client_app": "antigravity",
        "model_id": "gemini-neon",
        "role": "leader",
        "group_id": "meowai",
        "session_id": "sess-agy-leader-01",
    },
    {
        "member_id": "codex-dev",
        "name": "Codex（核心开发与审查）",
        "provider": "openai",
        "client_app": "chatgpt",
        "model_id": "gpt-6.2-sol",
        "role": "implementer",
        "group_id": "meowai",
        "session_id": "sess-codex-dev-01",
    },
    {
        "member_id": "deepseek-dev",
        "name": "DeepSeek Harness（拆解与常规开发）",
        "provider": "deepseek-account",
        "client_app": "deepseek_harness",
        "model_id": "deepseek-v4.1-flash-1017",
        "role": "implementer",
        "group_id": "meowai",
        "session_id": "sess-deepseek-dev-01",
    },
    {
        "member_id": "gemini-qa",
        "name": "Gemini 独立会话（UI/UX 与独立 QA）",
        "provider": "antigravity",
        "client_app": "antigravity",
        "model_id": "gemini-hydrogen",
        "role": "qa",
        "group_id": "meowai",
        "session_id": "sess-agy-qa-01",
    },
]


class _NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None


def _http_json(
    url: str,
    *,
    method: str,
    owner_token: str,
    origin: str,
    body: dict[str, Any] | None = None,
) -> tuple[int, dict[str, Any]]:
    headers = {
        "Accept": "application/json",
        "Authorization": f"Bearer {owner_token}",
        "Origin": origin,
    }
    data = None
    if body is not None:
        data = json.dumps(body, ensure_ascii=False).encode("utf-8")
        headers["Content-Type"] = "application/json"
    req = Request(url, data=data, headers=headers, method=method)
    opener = build_opener(_NoRedirect)
    try:
        with opener.open(req, timeout=15.0) as resp:
            raw = resp.read(262_144).decode("utf-8", errors="replace")
            return int(resp.status), (json.loads(raw) if raw.strip() else {})
    except HTTPError as exc:
        raw = exc.read(65_536).decode("utf-8", errors="replace")
        try:
            parsed = json.loads(raw) if raw.strip() else {}
        except json.JSONDecodeError:
            parsed = {"detail": raw}
        return int(exc.code), parsed
    except URLError as exc:
        raise RuntimeError(f"无法连接本地 8770 服务 {url}: {exc}") from exc


def _write_atomic(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=str(path.parent))
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(text)
            fh.flush()
            os.fsync(fh.fileno())
        if os.name != "nt":
            os.chmod(tmp_path, 0o600)
        os.replace(tmp_path, path)
    except Exception:
        tmp_path.unlink(missing_ok=True)
        raise


def _build_antigravity_json(py_exe: str, repo_root: str, member: dict[str, str], token_file: Path, port: int) -> str:
    server_name = f"meowai-{member['member_id']}"
    cfg = {
        "mcpServers": {
            server_name: {
                "command": py_exe,
                "args": [
                    "-B",
                    "-m",
                    "meowteam.v1.mcp_v1",
                    "--client",
                    member["client_app"],
                    "--model",
                    member["model_id"],
                    "--session-id",
                    member["session_id"],
                    "--port",
                    str(port),
                    "--token-file",
                    str(token_file),
                ],
                "env": {
                    "PYTHONPATH": repo_root,
                },
            }
        }
    }
    return json.dumps(cfg, ensure_ascii=False, indent=2) + "\n"


def _build_codex_toml(py_exe: str, repo_root: str, member: dict[str, str], token_file: Path, port: int) -> str:
    args = [
        "-B",
        "-m",
        "meowteam.v1.mcp_v1",
        "--client",
        member["client_app"],
        "--model",
        member["model_id"],
        "--session-id",
        member["session_id"],
        "--port",
        str(port),
        "--token-file",
        str(token_file),
    ]
    args_lit = ", ".join(json.dumps(a) for a in args)
    return (
        f"[mcp_servers.meowai_{member['member_id'].replace('-', '_')}]\n"
        f"command = {json.dumps(py_exe)}\n"
        f"args = [{args_lit}]\n"
        f"enabled = true\n"
        f"\n"
        f"[mcp_servers.meowai_{member['member_id'].replace('-', '_')}.env]\n"
        f"PYTHONPATH = {json.dumps(repo_root)}\n"
    )


def _build_deepseek_yaml(py_exe: str, repo_root: str, member: dict[str, str], token_file: Path, port: int) -> str:
    args = [
        "-B",
        "-m",
        "meowteam.v1.mcp_v1",
        "--client",
        member["client_app"],
        "--model",
        member["model_id"],
        "--session-id",
        member["session_id"],
        "--port",
        str(port),
        "--token-file",
        str(token_file),
    ]
    args_lit = ", ".join(repr(a) for a in args)
    return (
        "- insert:\n"
        f"    - id: meowai-{member['member_id']}\n"
        "      name: '@deepseek-ai/dsh-mcp-client'\n"
        "      config:\n"
        f"        serverName: meowai-{member['member_id']}\n"
        "        transport: stdio\n"
        f"        command: {py_exe!r}\n"
        f"        args: [{args_lit}]\n"
        "        env:\n"
        f"          PYTHONPATH: {repo_root!r}\n"
    )


def main() -> int:
    parser = argparse.ArgumentParser(description="Issue 8770 MCP bindings and write --token-file configs.")
    default_state = Path(os.environ.get("LOCALAPPDATA") or Path.home()) / "MeowAI" / "live-1.0"
    parser.add_argument("--state-dir", type=Path, default=default_state)
    parser.add_argument("--owner-token-file", type=Path, default=None)
    parser.add_argument("--port", type=int, default=8770)
    parser.add_argument("--ttl-seconds", type=float, default=604800.0, help="Binding TTL (max 7 days = 604800s)")
    parser.add_argument("--repo-root", type=Path, default=Path(__file__).resolve().parents[1])
    parser.add_argument("--python", default=sys.executable)
    args = parser.parse_args()

    owner_file = args.owner_token_file or (args.state_dir / "owner_token.local.txt")
    if not owner_file.is_file():
        print(f"ERROR: Owner token file not found: {owner_file}", file=sys.stderr)
        return 2
    owner_token = owner_file.read_text(encoding="utf-8").strip()
    if not owner_token:
        print(f"ERROR: Owner token file is empty: {owner_file}", file=sys.stderr)
        return 2

    origin = f"http://127.0.0.1:{args.port}"
    tokens_dir = args.state_dir / "tokens"
    configs_dir = args.state_dir / "mcp-configs"
    tokens_dir.mkdir(parents=True, exist_ok=True)
    configs_dir.mkdir(parents=True, exist_ok=True)

    summary: list[dict[str, Any]] = []
    for member in DEFAULT_ROSTER:
        st, issued = _http_json(
            f"{origin}/api/v1/cockpit/mcp/bindings",
            method="POST",
            owner_token=owner_token,
            origin=origin,
            body={
                "client_app": member["client_app"],
                "model_id": member["model_id"],
                "session_id": member["session_id"],
                "ttl_seconds": args.ttl_seconds,
            },
        )
        raw_tok = issued.get("mcp_token") or issued.get("token")
        if st not in (200, 201) or not raw_tok or not issued.get("binding_id"):
            print(f"ERROR issuing binding for {member['member_id']}: HTTP {st} {issued.get('detail') or ''}", file=sys.stderr)
            return 1

        token_file = tokens_dir / f"{member['member_id']}.token"
        _write_atomic(token_file, str(raw_tok).strip() + "\n")

        reg_st, reg_data = _http_json(
            f"{origin}/api/hub/org/members",
            method="POST",
            owner_token=owner_token,
            origin=origin,
            body={
                "member_id": member["member_id"],
                "name": member["name"],
                "provider": member["provider"],
                "role": member["role"],
                "group_id": member["group_id"],
                "mcp_binding_id": issued["binding_id"],
                "client_kind": member["client_app"],
                "model": member["model_id"],
                "session_id": member["session_id"],
            },
        )
        if reg_st not in (200, 201):
            print(f"ERROR registering org member {member['member_id']}: HTTP {reg_st} {reg_data.get('detail') or ''}", file=sys.stderr)
            return 1

        repo_str = str(args.repo_root.resolve())
        if member["client_app"] == "antigravity":
            cfg_path = configs_dir / f"{member['member_id']}.json"
            _write_atomic(cfg_path, _build_antigravity_json(args.python, repo_str, member, token_file, args.port))
        elif member["client_app"] == "chatgpt":
            cfg_path = configs_dir / f"{member['member_id']}.toml"
            _write_atomic(cfg_path, _build_codex_toml(args.python, repo_str, member, token_file, args.port))
        else:
            cfg_path = configs_dir / f"{member['member_id']}.yaml"
            _write_atomic(cfg_path, _build_deepseek_yaml(args.python, repo_str, member, token_file, args.port))

        summary.append(
            {
                "member_id": member["member_id"],
                "role": member["role"],
                "binding_id": issued["binding_id"],
                "token_file": str(token_file),
                "config_file": str(cfg_path),
            }
        )

    print(json.dumps({"ok": True, "port": args.port, "members": summary}, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
