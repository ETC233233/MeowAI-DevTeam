"""Safe installer & legacy-entry cleaner for MeowAI DeepSeek Harness Desktop Native Fusion Plugin.

Dry-run by default! Never touches `~/.dsh/profiles/desktop/cordis.patch.yml` unless `--apply`
is passed explicitly. When `--apply` is used:
  1. Writes a timestamped backup of `cordis.patch.yml` first.
  2. Never embeds raw tokens in YAML — passes ONLY `tokenFile` pointing at the scoped
     `mcp_deepseek_harness.token.local.txt` secret file.
  3. Optionally removes the 3 stale experimental entries (`meowai-team`,
     `dot-meowai-desktop-inbox`, `dsh-claude-bridge-wake`) when `--archive-legacy` is passed.
"""
from __future__ import annotations

import argparse
from datetime import datetime, timezone
import os
from pathlib import Path
import re
import shutil
import sys

LEGACY_PLUGIN_IDS = ("meowai-team", "dot-meowai-desktop-inbox", "dsh-claude-bridge-wake")
PLUGIN_ID = "meowai-desktop-fusion"


def default_cordis_patch_path() -> Path:
    return Path.home() / ".dsh" / "profiles" / "desktop" / "cordis.patch.yml"


def default_token_file() -> Path:
    local_app = Path(os.environ.get("LOCALAPPDATA") or (Path.home() / "AppData" / "Local"))
    return local_app / "MeowAI" / "live-1.0" / "mcp_deepseek_harness.token.local.txt"


def default_plugin_module(repo_root: Path) -> Path:
    return (repo_root / "integrations" / "deepseek-desktop-plugin" / "meowai-desktop-fusion.mjs").resolve()


def _strip_block_by_id(text: str, plugin_id: str) -> tuple[str, bool]:
    """Remove a top-level `- insert:` or `- id:` YAML block containing `id: <plugin_id>`."""
    lines = text.splitlines(keepends=True)
    # Split into top-level blocks starting at column 0 (`- ` or comment preceding `- `)
    blocks: list[list[str]] = []
    cur: list[str] = []
    for ln in lines:
        if ln.startswith("- ") and cur:
            blocks.append(cur)
            cur = [ln]
        else:
            cur.append(ln)
    if cur:
        blocks.append(cur)

    pattern = re.compile(rf"^\s*-?\s*id:\s*['\"]?{re.escape(plugin_id)}['\"]?\s*$", re.MULTILINE)
    kept: list[str] = []
    removed = False
    for blk in blocks:
        joined = "".join(blk)
        if pattern.search(joined):
            removed = True
            continue
        kept.append(joined)
    return "".join(kept), removed


def build_plugin_yaml_block(*, plugin_path: Path, token_file: Path, hub_url: str) -> str:
    mod_posix = plugin_path.as_posix()
    tok_posix = token_file.as_posix()
    return (
        "\n# MeowAI DevTeam native desktop fusion plugin (reuses desktop account & sidebar)\n"
        "- insert:\n"
        f"    - id: {PLUGIN_ID}\n"
        f"      name: '{mod_posix}'\n"
        "      config:\n"
        f"        hubUrl: '{hub_url.rstrip('/')}'\n"
        f"        tokenFile: '{tok_posix}'\n"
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
    updated, replaced = _strip_block_by_id(original_text, PLUGIN_ID)
    actions: list[str] = []
    if replaced:
        actions.append(f"replace existing `{PLUGIN_ID}` block")
    else:
        actions.append(f"append `{PLUGIN_ID}` block -> {plugin_path.as_posix()}")

    if archive_legacy:
        for lid in LEGACY_PLUGIN_IDS:
            updated, hit = _strip_block_by_id(updated, lid)
            if hit:
                actions.append(f"remove legacy experimental block `{lid}`")

    if not updated.endswith("\n"):
        updated += "\n"
    updated += build_plugin_yaml_block(plugin_path=plugin_path, token_file=token_file, hub_url=hub_url)
    return updated, actions


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Install MeowAI DeepSeek Harness Desktop Native Fusion plugin.")
    parser.add_argument("--cordis-patch", type=Path, default=default_cordis_patch_path())
    parser.add_argument("--token-file", type=Path, default=default_token_file())
    parser.add_argument("--hub-url", default="http://127.0.0.1:8770")
    parser.add_argument("--archive-legacy", action="store_true", help="Remove stale experimental MeowAI blocks after backup")
    parser.add_argument("--apply", action="store_true", help="Actually write cordis.patch.yml (default is dry-run)")
    args = parser.parse_args(argv)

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
        hub_url=args.hub_url,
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
    args.cordis_patch.write_text(updated, encoding="utf-8")
    print(f"Backup written: {backup}")
    print("Updated cordis.patch.yml successfully. Restart DeepSeek Harness Desktop to activate native fusion.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
