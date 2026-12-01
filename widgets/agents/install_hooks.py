#!/usr/bin/env python3
"""Idempotent passive hook & plugin installer for Claude, Codex, AGY, and DSH.

Safely backs up and merges entries without overwriting existing user hooks or configs.
Does NOT touch ~/.codex/config.toml or ~/.dsh/profiles/desktop/cordis.patch.yml.
"""
import json
import os
import shutil
import stat
import time
from pathlib import Path

REPORTER = Path(__file__).resolve().parent / "hook_report.py"
MARKER = "widgets/agents/hook_report.py"
DSH_PLUGIN_NAME = "@local/gadgets-dsh-bridge"
DSH_PLUGIN_DIR = Path(__file__).resolve().parent / "dsh-plugin"
DSH_DESKTOP_PROFILE = Path.home() / ".dsh" / "profiles" / "desktop"


def backup_file(path: Path) -> None:
    if not path.exists():
        return
    stamp = time.strftime("%Y%m%d-%H%M%S")
    bak = path.with_name(f"{path.name}.bak.{stamp}")
    if not bak.exists():
        shutil.copy2(path, bak)


def load_json(path: Path) -> dict:
    if not path.exists():
        return {}
    data = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(data, dict):
        raise ValueError(f"{path} must contain a JSON object")
    return data


def save_json(path: Path, data: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    mode = None
    try:
        mode = stat.S_IMODE(path.stat().st_mode)
    except OSError:
        mode = None
    tmp = path.with_name(f".{path.name}.tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    if mode is not None:
        os.chmod(tmp, mode)
    tmp.replace(path)


def has_our_command(group: object) -> bool:
    if not isinstance(group, dict):
        return False
    hooks = group.get("hooks")
    if not isinstance(hooks, list):
        return False
    return any(isinstance(h, dict) and MARKER in str(h.get("command", "")) for h in hooks)


def merge_matcher_hooks(events_map: dict, events: dict[str, str | None], cmd: str, timeout: int = 5) -> None:
    for event, matcher in events.items():
        groups = events_map.get(event)
        if not isinstance(groups, list):
            groups = []
        # Remove any stale entry from our own marker so command path stays current
        groups = [g for g in groups if not has_our_command(g)]
        entry: dict = {
            "hooks": [{"type": "command", "command": cmd, "timeout": timeout}],
        }
        if matcher is not None:
            entry["matcher"] = matcher
        groups.append(entry)
        events_map[event] = groups


def remove_matcher_hooks(events_map: dict) -> None:
    for event, groups in list(events_map.items()):
        if not isinstance(groups, list):
            continue
        kept = [g for g in groups if not has_our_command(g)]
        if kept:
            events_map[event] = kept
        else:
            events_map.pop(event, None)


def install_claude(path: Path | None = None) -> Path:
    path = path or (Path.home() / ".claude" / "settings.json")
    backup_file(path)
    data = load_json(path)
    hooks = data.get("hooks")
    if not isinstance(hooks, dict):
        hooks = {}
    cmd = f"python3 {REPORTER} claude"
    merge_matcher_hooks(
        hooks,
        {
            "SessionStart": None,
            "UserPromptSubmit": None,
            "PreToolUse": "",
            "PostToolUse": "",
            "PermissionRequest": "",
            "Notification": "",
            "Stop": None,
            "SessionEnd": None,
        },
        cmd,
        timeout=5,
    )
    data["hooks"] = hooks
    save_json(path, data)
    return path


def uninstall_claude(path: Path | None = None) -> Path:
    path = path or (Path.home() / ".claude" / "settings.json")
    if not path.exists():
        return path
    backup_file(path)
    data = load_json(path)
    hooks = data.get("hooks")
    if isinstance(hooks, dict):
        remove_matcher_hooks(hooks)
        if not hooks:
            data.pop("hooks", None)
        save_json(path, data)
    return path


def install_codex(path: Path | None = None) -> Path:
    path = path or (Path.home() / ".codex" / "hooks.json")
    backup_file(path)
    data = load_json(path)
    hooks = data.get("hooks")
    if not isinstance(hooks, dict):
        hooks = {}
    cmd = f"python3 {REPORTER} codex"
    merge_matcher_hooks(
        hooks,
        {
            "SessionStart": None,
            "UserPromptSubmit": None,
            "PreToolUse": ".*",
            "PostToolUse": ".*",
            "PermissionRequest": ".*",
            "Stop": None,
        },
        cmd,
        timeout=5,
    )
    data["hooks"] = hooks
    save_json(path, data)
    return path


def uninstall_codex(path: Path | None = None) -> Path:
    path = path or (Path.home() / ".codex" / "hooks.json")
    if not path.exists():
        return path
    backup_file(path)
    data = load_json(path)
    hooks = data.get("hooks")
    if isinstance(hooks, dict):
        remove_matcher_hooks(hooks)
        if not hooks:
            data.pop("hooks", None)
        save_json(path, data)
    return path


def install_agy(path: Path | None = None) -> Path:
    path = path or (Path.home() / ".gemini" / "config" / "hooks.json")
    backup_file(path)
    data = load_json(path)
    cmd = f"python3 {REPORTER} agy"
    # Never register PreToolUse in AGY (it would override permission decisions).
    data["gadgets-agent-status"] = {
        "enabled": True,
        "SessionStart": [{"type": "command", "command": cmd, "timeout": 5}],
        "PreInvocation": [{"type": "command", "command": cmd, "timeout": 5}],
        "PostToolUse": [
            {
                "matcher": "*",
                "hooks": [{"type": "command", "command": cmd, "timeout": 5}],
            }
        ],
        "PostInvocation": [{"type": "command", "command": cmd, "timeout": 5}],
        "Stop": [{"type": "command", "command": cmd, "timeout": 5}],
    }
    save_json(path, data)
    return path


def uninstall_agy(path: Path | None = None) -> Path:
    path = path or (Path.home() / ".gemini" / "config" / "hooks.json")
    if not path.exists():
        return path
    backup_file(path)
    data = load_json(path)
    if "gadgets-agent-status" in data:
        data.pop("gadgets-agent-status", None)
        save_json(path, data)
    return path


def install_dsh(profile_dir: Path | None = None, plugin_dir: Path | None = None) -> Path:
    profile_dir = profile_dir or DSH_DESKTOP_PROFILE
    plugin_dir = (plugin_dir or DSH_PLUGIN_DIR).resolve()
    pkg_path = profile_dir / "package.json"
    if not pkg_path.exists():
        raise FileNotFoundError(f"DSH profile manifest not found: {pkg_path}")
    if not (plugin_dir / "package.json").exists():
        raise FileNotFoundError(f"DSH plugin package not found: {plugin_dir}")

    link_path = profile_dir / "node_modules" / "@local" / "gadgets-dsh-bridge"
    if link_path.exists() and not link_path.is_symlink():
        raise FileExistsError(f"Refusing to overwrite non-symlink directory: {link_path}")

    backup_file(pkg_path)
    data = load_json(pkg_path)

    link_path.parent.mkdir(parents=True, exist_ok=True)
    if link_path.is_symlink():
        if link_path.resolve() != plugin_dir:
            link_path.unlink()
            link_path.symlink_to(plugin_dir)
    else:
        link_path.symlink_to(plugin_dir)

    deps = data.get("dependencies")
    if not isinstance(deps, dict):
        deps = {}
    deps[DSH_PLUGIN_NAME] = f"link:{plugin_dir}"
    data["dependencies"] = deps

    dsh_cfg = data.get("dsh")
    if not isinstance(dsh_cfg, dict):
        dsh_cfg = {}
    profile_cfg = dsh_cfg.get("profile")
    if not isinstance(profile_cfg, dict):
        profile_cfg = {}
    bundles = profile_cfg.get("bundles")
    if not isinstance(bundles, list):
        bundles = []
    if DSH_PLUGIN_NAME not in bundles:
        bundles.append(DSH_PLUGIN_NAME)
    profile_cfg["bundles"] = bundles
    dsh_cfg["profile"] = profile_cfg
    data["dsh"] = dsh_cfg

    save_json(pkg_path, data)
    return pkg_path


def uninstall_dsh(profile_dir: Path | None = None) -> Path:
    profile_dir = profile_dir or DSH_DESKTOP_PROFILE
    pkg_path = profile_dir / "package.json"
    if pkg_path.exists():
        backup_file(pkg_path)
        data = load_json(pkg_path)
        changed = False

        deps = data.get("dependencies")
        if isinstance(deps, dict) and DSH_PLUGIN_NAME in deps:
            deps.pop(DSH_PLUGIN_NAME, None)
            changed = True

        bundles = data.get("dsh", {}).get("profile", {}).get("bundles") if isinstance(data.get("dsh"), dict) else None
        if isinstance(bundles, list) and DSH_PLUGIN_NAME in bundles:
            data["dsh"]["profile"]["bundles"] = [b for b in bundles if b != DSH_PLUGIN_NAME]
            changed = True

        if changed:
            save_json(pkg_path, data)

    link_path = profile_dir / "node_modules" / "@local" / "gadgets-dsh-bridge"
    if link_path.is_symlink():
        link_path.unlink()
    return pkg_path


def main() -> None:
    p1 = install_claude()
    p2 = install_codex()
    p3 = install_agy()
    msg = f"Installed passive hooks:\n  claude -> {p1}\n  codex  -> {p2}\n  agy    -> {p3}"
    if (DSH_DESKTOP_PROFILE / "package.json").exists():
        p4 = install_dsh()
        msg += f"\n  dsh    -> {p4}"
    print(msg)


if __name__ == "__main__":
    main()
