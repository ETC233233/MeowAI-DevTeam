"""One-click Owner bootstrap for MeowAI 1.0 V1 8770 MCP bindings (--token-file mode).

Run locally by the Owner against a running 8770 hub:
    python -B scripts/setup_mcp_bindings.py --state-dir %LOCALAPPDATA%\\MeowAI\\live-1.0

Never prints raw tokens or raw server error details to stdout/stderr.
Writes ACL-protected private .token files under <state-dir>/tokens/
and validated zero-secret client configs under <state-dir>/mcp-configs/.
"""
from __future__ import annotations

import argparse
import getpass
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import tomllib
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
            try:
                parsed = json.loads(raw) if raw.strip() else {}
            except json.JSONDecodeError:
                raise RuntimeError("invalid_json_response") from None
            if not isinstance(parsed, dict):
                raise RuntimeError("invalid_json_response")
            return int(resp.status), parsed
    except HTTPError as exc:
        raw = exc.read(65_536).decode("utf-8", errors="replace")
        try:
            parsed = json.loads(raw) if raw.strip() else {}
        except json.JSONDecodeError:
            parsed = {}
        return int(exc.code), {"code": str(parsed.get("code") or f"HTTP_{exc.code}")}
    except URLError:
        raise RuntimeError(f"无法连接本地 8770 服务（端口不可达或连接被拒绝）") from None


def _protect_windows_acl(path: Path, *, is_dir: bool) -> None:
    if os.name != "nt":
        return
    user = os.environ.get("USERDOMAIN")
    acct = f"{user}\\{getpass.getuser()}" if user else getpass.getuser()
    perm = f"{acct}:(OI)(CI)F" if is_dir else f"{acct}:F"
    try:
        subprocess.run(
            ["icacls", str(path), "/inheritance:r", "/grant:r", perm],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            check=True,
            shell=False,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        raise PermissionError("Windows ACL 加固失败，已中止写入敏感文件") from exc


def _write_atomic(path: Path, text: str, *, secret: bool = False) -> None:
    resolved = path.resolve()
    resolved.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=f".{resolved.name}.", suffix=".tmp", dir=str(resolved.parent))
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(text)
            fh.flush()
            os.fsync(fh.fileno())
        if os.name != "nt":
            os.chmod(tmp_path, 0o600 if secret else 0o644)
        elif secret:
            # Harden ACL on the staging file BEFORE replacing destination so no unprotected secret ever lands.
            _protect_windows_acl(tmp_path, is_dir=False)
        os.replace(tmp_path, resolved)
    except Exception:
        tmp_path.unlink(missing_ok=True)
        raise


def _toml_literal(val: str) -> str:
    if "'" in val or "\n" in val or "\r" in val:
        raise ValueError("invalid_toml_literal_character")
    return f"'{val}'"


def _yaml_double_quoted(val: str) -> str:
    # JSON double-quoted strings with ensure_ascii=False are valid YAML 1.2 scalars and escape backslashes cleanly.
    return json.dumps(val, ensure_ascii=False)


def _mcp_args(repo_root: Path, member: dict[str, str], token_file: Path, port: int) -> list[str]:
    script_path = str((repo_root.resolve() / "meowteam" / "v1" / "mcp_v1.py").resolve())
    return [
        "-B",
        script_path,
        "--client",
        member["client_app"],
        "--model",
        member["model_id"],
        "--session-id",
        member["session_id"],
        "--port",
        str(port),
        "--token-file",
        str(token_file.resolve()),
    ]


def _build_antigravity_json(py_exe: str, repo_root: Path, member: dict[str, str], token_file: Path, port: int) -> str:
    server_name = f"meowai-{member['member_id']}"
    cfg = {
        "mcpServers": {
            server_name: {
                "command": py_exe,
                "args": _mcp_args(repo_root, member, token_file, port),
                "env": {
                    "PYTHONPATH": str(repo_root.resolve()),
                },
            }
        }
    }
    return json.dumps(cfg, ensure_ascii=False, indent=2) + "\n"


def _build_codex_toml(py_exe: str, repo_root: Path, member: dict[str, str], token_file: Path, port: int) -> str:
    args = _mcp_args(repo_root, member, token_file, port)
    args_lit = ", ".join(_toml_literal(a) for a in args)
    section = f"meowai_{member['member_id'].replace('-', '_')}"
    content = (
        f"[mcp_servers.{section}]\n"
        f"command = {_toml_literal(py_exe)}\n"
        f"args = [{args_lit}]\n"
        f"startup_timeout_sec = 30\n"
        f"enabled = true\n"
        f"\n"
        f"[mcp_servers.{section}.env]\n"
        f"PYTHONPATH = {_toml_literal(str(repo_root.resolve()))}\n"
    )
    # Validate generated TOML before returning
    tomllib.loads(content)
    return content


def _build_deepseek_yaml(py_exe: str, repo_root: Path, member: dict[str, str], token_file: Path, port: int) -> str:
    args = _mcp_args(repo_root, member, token_file, port)
    args_lit = ", ".join(_yaml_double_quoted(a) for a in args)
    return (
        "- insert:\n"
        f"    - id: {_yaml_double_quoted('meowai-' + member['member_id'])}\n"
        '      name: "@deepseek-ai/dsh-mcp-client"\n'
        "      config:\n"
        f"        serverName: {_yaml_double_quoted('meowai-' + member['member_id'])}\n"
        '        transport: "stdio"\n'
        f"        command: {_yaml_double_quoted(py_exe)}\n"
        f"        args: [{args_lit}]\n"
        "        env:\n"
        f"          PYTHONPATH: {_yaml_double_quoted(str(repo_root.resolve()))}\n"
    )


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Issue 8770 MCP bindings and write --token-file configs.")
    default_state = Path(os.environ.get("LOCALAPPDATA") or Path.home()) / "MeowAI" / "live-1.0"
    parser.add_argument("--state-dir", type=Path, default=default_state)
    parser.add_argument("--owner-token-file", type=Path, default=None)
    parser.add_argument("--port", type=int, default=8770)
    parser.add_argument("--ttl-seconds", type=float, default=604800.0, help="Binding TTL (max 7 days = 604800s)")
    parser.add_argument("--repo-root", type=Path, default=Path(__file__).resolve().parents[1])
    parser.add_argument("--python", default=sys.executable)
    args = parser.parse_args(argv)

    state_dir = args.state_dir.resolve()
    repo_root = args.repo_root.resolve()
    py_exe = str(Path(args.python).resolve())
    owner_file = (args.owner_token_file or (state_dir / "owner_token.local.txt")).resolve()
    if not owner_file.is_file():
        print("ERROR: Owner token file not found.", file=sys.stderr)
        return 2
    try:
        owner_token = owner_file.read_text(encoding="utf-8").strip()
    except OSError:
        print("ERROR: Owner token file unreadable.", file=sys.stderr)
        return 2
    if not owner_token:
        print("ERROR: Owner token file is empty.", file=sys.stderr)
        return 2

    origin = f"http://127.0.0.1:{args.port}"
    tokens_dir = (state_dir / "tokens").resolve()
    configs_dir = (state_dir / "mcp-configs").resolve()
    tokens_dir.mkdir(parents=True, exist_ok=True)
    try:
        _protect_windows_acl(tokens_dir, is_dir=True)
    except PermissionError:
        print("ERROR: Failed to protect tokens directory ACL (fail-closed).", file=sys.stderr)
        return 1
    configs_dir.mkdir(parents=True, exist_ok=True)

    summary: list[dict[str, Any]] = []
    for member in DEFAULT_ROSTER:
        try:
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
        except RuntimeError:
            print(f"ERROR issuing binding for {member['member_id']}: hub_unreachable", file=sys.stderr)
            return 1
        raw_tok = issued.get("mcp_token") or issued.get("token")
        if st not in (200, 201) or not raw_tok or not issued.get("binding_id"):
            print(f"ERROR issuing binding for {member['member_id']}: status={st}", file=sys.stderr)
            return 1

        token_file = (tokens_dir / f"{member['member_id']}.token").resolve()
        try:
            _write_atomic(token_file, str(raw_tok).strip() + "\n", secret=True)
        except PermissionError:
            print(f"ERROR writing protected token file for {member['member_id']}: acl_failed", file=sys.stderr)
            return 1

        try:
            reg_st, _ = _http_json(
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
        except RuntimeError:
            print(f"ERROR registering org member {member['member_id']}: hub_unreachable", file=sys.stderr)
            return 1
        if reg_st not in (200, 201):
            print(f"ERROR registering org member {member['member_id']}: status={reg_st}", file=sys.stderr)
            return 1

        if member["client_app"] == "antigravity":
            cfg_path = configs_dir / f"{member['member_id']}.json"
            _write_atomic(cfg_path, _build_antigravity_json(py_exe, repo_root, member, token_file, args.port))
        elif member["client_app"] == "chatgpt":
            cfg_path = configs_dir / f"{member['member_id']}.toml"
            _write_atomic(cfg_path, _build_codex_toml(py_exe, repo_root, member, token_file, args.port))
        else:
            cfg_path = configs_dir / f"{member['member_id']}.yaml"
            _write_atomic(cfg_path, _build_deepseek_yaml(py_exe, repo_root, member, token_file, args.port))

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


def _run_cli(argv: list[str] | None = None) -> int:
    try:
        return main(argv)
    except SystemExit as exc:
        return int(exc.code) if isinstance(exc.code, int) else 1
    except Exception as exc:
        print(f"ERROR: setup_mcp_bindings failed ({type(exc).__name__}).", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(_run_cli())
