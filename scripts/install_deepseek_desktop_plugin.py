"""Safe installer & legacy-entry cleaner for MeowAI DeepSeek Harness Desktop Native Fusion Plugin.

Security guarantees:
  1. Dry-run by default! Never touches `~/.dsh/profiles/desktop/cordis.patch.yml` unless `--apply`.
  2. Strict loopback-only `--hub-url` validation (`http://127.0.0.1:<port>` or `http://localhost:<port>`).
  3. Never embeds raw tokens in YAML — writes ONLY `tokenFile` path with safe YAML quoting.
  4. Removes ONLY the targeted plugin item (preserves sibling entries inside shared `- insert:` lists).
  5. Writes timestamped backup first, then atomically replaces `cordis.patch.yml` via temp file.
"""
from __future__ import annotations

import argparse
from datetime import datetime, timezone
import os
from pathlib import Path
import re
import shutil
import sys
import tempfile
from urllib.parse import urlparse

LEGACY_PLUGIN_IDS = ("meowai-team", "dot-meowai-desktop-inbox", "dsh-claude-bridge-wake")
PLUGIN_ID = "meowai-desktop-fusion"


def validate_loopback_hub_url(raw_url: str) -> str:
    cleaned = str(raw_url or "").strip().rstrip("/")
    parsed = urlparse(cleaned)
    if parsed.scheme != "http":
        raise ValueError(f"--hub-url must use http:// on loopback, got: {raw_url!r}")
    if parsed.hostname not in ("127.0.0.1", "localhost"):
        raise ValueError(f"--hub-url must target 127.0.0.1 or localhost, got: {raw_url!r}")
    if parsed.username or parsed.password or (parsed.path not in ("", "/")) or parsed.query or parsed.fragment:
        raise ValueError(f"--hub-url must be a bare loopback origin without credentials or path: {raw_url!r}")
    port = parsed.port or 80
    if not (1 <= port <= 65535):
        raise ValueError(f"invalid port in --hub-url: {raw_url!r}")
    return f"http://{parsed.hostname}:{port}"


def _yaml_single_quote(value: str) -> str:
    return "'" + str(value).replace("'", "''") + "'"


def default_cordis_patch_path() -> Path:
    return Path.home() / ".dsh" / "profiles" / "desktop" / "cordis.patch.yml"


def default_token_file() -> Path:
    local_app = Path(os.environ.get("LOCALAPPDATA") or (Path.home() / "AppData" / "Local"))
    preferred = local_app / "MeowAI" / "live-1.0" / "tokens" / "deepseek-dev.token"
    if preferred.is_file():
        return preferred
    return local_app / "MeowAI" / "live-1.0" / "mcp_deepseek_harness.token.local.txt"


def default_plugin_module(repo_root: Path) -> Path:
    return (repo_root / "integrations" / "deepseek-desktop-plugin" / "meowai-desktop-fusion.mjs").resolve()


def _strip_item_by_id(text: str, plugin_id: str) -> tuple[str, bool]:
    """Remove ONLY the single YAML item matching `id: <plugin_id>`, preserving sibling entries in shared `- insert:` blocks."""
    lines = text.splitlines(keepends=True)
    item_pat = re.compile(rf"^(\s*)-\s+id:\s*['\"]?{re.escape(plugin_id)}['\"]?\s*$")
    out: list[str] = []
    i = 0
    removed = False
    while i < len(lines):
        m = item_pat.match(lines[i])
        if m:
            removed = True
            item_indent = len(m.group(1))
            i += 1
            while i < len(lines):
                ln = lines[i]
                stripped = ln.strip()
                if not stripped:
                    i += 1
                    continue
                cur_indent = len(ln) - len(ln.lstrip(" "))
                if cur_indent <= item_indent:
                    break
                i += 1
            # If the preceding non-blank line was a bare `- insert:` with no remaining children, drop that empty wrapper too
            while out and not out[-1].strip():
                out.pop()
            if out and out[-1].strip() == "- insert:":
                next_is_child = False
                if i < len(lines):
                    nxt = lines[i]
                    if nxt.strip() and (len(nxt) - len(nxt.lstrip(" "))) > 0:
                        next_is_child = True
                if not next_is_child:
                    out.pop()
                    # Drop immediately preceding MeowAI comment line if orphaned
                    if out and out[-1].lstrip().startswith("# MeowAI"):
                        out.pop()
            continue
        out.append(lines[i])
        i += 1
    return "".join(out), removed


def build_plugin_yaml_block(*, plugin_path: Path, token_file: Path, hub_url: str) -> str:
    safe_url = validate_loopback_hub_url(hub_url)
    mod_q = _yaml_single_quote(plugin_path.as_posix())
    tok_q = _yaml_single_quote(token_file.as_posix())
    url_q = _yaml_single_quote(safe_url)
    return (
        "\n# MeowAI DevTeam native desktop fusion plugin (reuses desktop account & sidebar)\n"
        "- insert:\n"
        f"    - id: {PLUGIN_ID}\n"
        f"      name: {mod_q}\n"
        "      config:\n"
        f"        hubUrl: {url_q}\n"
        f"        tokenFile: {tok_q}\n"
        "        heartbeatIntervalMs: 15000\n"
        "        pollWaitSeconds: 20\n"
    )


def plan_cordis_patch(
    original_text: str,
    *,
    plugin_path: Path,
    token_file: Path,
    hub_url: str = "http://127.0.0.1:8770",
    archive_legacy: bool = False,
) -> tuple[str, list[str]]:
    safe_url = validate_loopback_hub_url(hub_url)
    updated, replaced = _strip_item_by_id(original_text, PLUGIN_ID)
    actions: list[str] = []
    if replaced:
        actions.append(f"replace existing `{PLUGIN_ID}` item")
    else:
        actions.append(f"append `{PLUGIN_ID}` item -> {plugin_path.as_posix()}")

    if archive_legacy:
        for lid in LEGACY_PLUGIN_IDS:
            updated, hit = _strip_item_by_id(updated, lid)
            if hit:
                actions.append(f"remove legacy experimental item `{lid}`")

    if updated and not updated.endswith("\n"):
        updated += "\n"
    updated += build_plugin_yaml_block(plugin_path=plugin_path, token_file=token_file, hub_url=safe_url)
    return updated, actions


def _atomic_write_text(path: Path, content: str) -> None:
    fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=str(path.parent))
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as fh:
            fh.write(content)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp_path, path)
    except Exception:
        tmp_path.unlink(missing_ok=True)
        raise


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Install MeowAI DeepSeek Harness Desktop Native Fusion plugin.")
    parser.add_argument("--cordis-patch", type=Path, default=default_cordis_patch_path())
    parser.add_argument("--token-file", type=Path, default=default_token_file())
    parser.add_argument("--hub-url", default="http://127.0.0.1:8770")
    parser.add_argument("--archive-legacy", action="store_true", help="Remove stale experimental MeowAI items after backup")
    parser.add_argument("--apply", action="store_true", help="Actually write cordis.patch.yml (default is dry-run)")
    args = parser.parse_args(argv)

    try:
        safe_url = validate_loopback_hub_url(args.hub_url)
    except ValueError as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 2

    repo_root = Path(__file__).resolve().parents[1]
    plugin_path = default_plugin_module(repo_root)
    if not plugin_path.is_file():
        print(f"ERROR: plugin file not found: {plugin_path}", file=sys.stderr)
        return 2
    if not args.cordis_patch.is_file():
        print(f"ERROR: cordis.patch.yml not found: {args.cordis_patch}", file=sys.stderr)
        return 2

    original = args.cordis_patch.read_text(encoding="utf-8")
    updated, actions = plan_cordis_patch(
        original,
        plugin_path=plugin_path,
        token_file=args.token_file,
        hub_url=safe_url,
        archive_legacy=args.archive_legacy,
    )
    print(f"Target: {args.cordis_patch}")
    print(f"TokenFile exists: {args.token_file.is_file()} ({args.token_file})")
    for act in actions:
        print(f"  - {act}")

    if not args.apply:
        print("DRY-RUN ONLY: pass --apply to write backup and update cordis.patch.yml.")
        return 0

    ts = datetime.now(timezone.utc).strftime("%Y%m%d-%H%M%S")
    backup = args.cordis_patch.with_name(f"{args.cordis_patch.name}.bak-meowai-fusion-{ts}")
    shutil.copy2(args.cordis_patch, backup)
    _atomic_write_text(args.cordis_patch, updated)
    print(f"Backup written: {backup}")
    print("Updated cordis.patch.yml successfully. Restart DeepSeek Harness Desktop to activate native fusion.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
