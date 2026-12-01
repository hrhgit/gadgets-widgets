#!/usr/bin/env python3
"""Fast local state collector for Claude, AGY, Codex, and DSH agents.

Combines passive hook state, process snapshot, use-ai subagent runs, and
read-only native DB/session metadata via modular adapters and a unified engine.
"""
import json
from pathlib import Path
import sys
import time

sys.dont_write_bytecode = True

_HERE = str(Path(__file__).resolve().parent)
if _HERE not in sys.path:
    sys.path.insert(0, _HERE)

from collectors.agy import AGY_DB, load_agy_bundle
from collectors.claude import CLAUDE_PROJECTS, load_claude_bundle
from collectors.codex import CODEX_DB, load_codex_bundle
from collectors.core import HOME, read_hook_sessions, scan_processes
from collectors.dsh import (
    DSH_DESKTOP_PKG,
    DSH_PLUGIN_LINK_PKG,
    DSH_PLUGIN_NAME,
    DSH_SESSIONS,
    load_dsh_bundle,
)
from collectors.engine import collect_agent_sessions
from collectors.use_ai import inspect_use_ai_runs


def hook_configured() -> dict[str, bool]:
    claude_ok = False
    codex_ok = False
    agy_ok = False
    dsh_ok = False
    try:
        claude_ok = "hook_report.py" in (HOME / ".claude" / "settings.json").read_text(encoding="utf-8", errors="ignore")
    except OSError:
        pass
    try:
        codex_ok = "hook_report.py" in (HOME / ".codex" / "hooks.json").read_text(encoding="utf-8", errors="ignore")
    except OSError:
        pass
    try:
        agy_data = json.loads((HOME / ".gemini" / "config" / "hooks.json").read_text(encoding="utf-8", errors="ignore"))
        entry = agy_data.get("gadgets-agent-status") if isinstance(agy_data, dict) else None
        if isinstance(entry, dict) and entry.get("enabled", True) is not False:
            agy_ok = "hook_report.py" in json.dumps(entry)
    except (OSError, ValueError, TypeError):
        pass
    try:
        dsh_pkg = json.loads(DSH_DESKTOP_PKG.read_text(encoding="utf-8", errors="ignore"))
        deps = dsh_pkg.get("dependencies") if isinstance(dsh_pkg, dict) else None
        bundles = dsh_pkg.get("dsh", {}).get("profile", {}).get("bundles") if isinstance(dsh_pkg, dict) else None
        dsh_ok = (
            isinstance(deps, dict)
            and DSH_PLUGIN_NAME in deps
            and isinstance(bundles, list)
            and DSH_PLUGIN_NAME in bundles
            and DSH_PLUGIN_LINK_PKG.exists()
        )
    except (OSError, ValueError, TypeError):
        pass
    return {"claude": claude_ok, "agy": agy_ok, "codex": codex_ok, "dsh": dsh_ok}


def main() -> int:
    t0 = time.monotonic()
    now = time.time()

    snap = scan_processes()
    live_pids = set(snap["procs"].keys())
    hooks = read_hook_sessions(now, live_pids)
    subagent_sessions, matched_conv_ids = inspect_use_ai_runs(now, snap["ai_runs"], live_pids)

    bundles = [
        load_claude_bundle(now, snap["cli_procs"], snap["app_running"]["claude"], hooks=hooks),
        load_agy_bundle(now, subagent_sessions, matched_conv_ids, snap["app_running"]["agy"]),
        load_codex_bundle(now, snap["cli_procs"], matched_conv_ids, snap["app_running"]["codex"]),
        load_dsh_bundle(now, subagent_sessions, snap["cli_procs"], snap["app_running"]["dsh"], hooks=hooks),
    ]

    all_sessions: list[dict] = list(subagent_sessions)
    for bundle in bundles:
        all_sessions.extend(
            collect_agent_sessions(
                bundle,
                now,
                hooks,
                snap["cli_procs"],
                live_pids,
                snap["procs"],
                snap["app_running"][bundle.agent],
            )
        )

    def agent_cli_running(agent: str) -> bool:
        return any(p["agent"] == agent for p in snap["cli_procs"]) or any(
            s["agent"] == agent and s.get("is_cli") and s["status"] in ("running", "waiting")
            for s in all_sessions
        )

    hooks_ready = hook_configured()
    agents_meta = {
        "claude": {
            "name": "Claude",
            "installed": Path("/Applications/Claude.app").exists() or Path("/opt/homebrew/bin/claude").exists(),
            "app_running": snap["app_running"]["claude"],
            "cli_running": agent_cli_running("claude"),
            "hook_ready": hooks_ready["claude"],
            "hook_supported": True,
            "hook_path": "~/.claude/settings.json",
            "source_ready": CLAUDE_PROJECTS.exists(),
        },
        "agy": {
            "name": "AGY",
            "installed": Path("/Applications/Antigravity.app").exists() or (HOME / ".local/bin/agy").exists(),
            "app_running": snap["app_running"]["agy"],
            "cli_running": agent_cli_running("agy"),
            "hook_ready": hooks_ready["agy"],
            "hook_supported": True,
            "hook_path": "~/.gemini/config/hooks.json",
            "source_ready": AGY_DB.exists(),
        },
        "codex": {
            "name": "Codex",
            "installed": Path("/opt/homebrew/bin/codex").exists() or Path("/Applications/ChatGPT.app").exists(),
            "app_running": snap["app_running"]["codex"],
            "cli_running": agent_cli_running("codex"),
            "hook_ready": hooks_ready["codex"],
            "hook_supported": True,
            "hook_path": "~/.codex/hooks.json",
            "source_ready": CODEX_DB.exists(),
        },
        "dsh": {
            "name": "DSH",
            "installed": Path("/Applications/DeepSeek Harness.app").exists() or (HOME / ".local/bin/dsh").exists(),
            "app_running": snap["app_running"]["dsh"],
            "cli_running": agent_cli_running("dsh"),
            "hook_ready": hooks_ready["dsh"],
            "hook_supported": True,
            "hook_path": "~/.dsh/profiles/desktop/package.json",
            "source_ready": DSH_SESSIONS.exists(),
        },
    }

    payload = {
        "collected_at": now,
        "elapsed_ms": int((time.monotonic() - t0) * 1000),
        "agents": agents_meta,
        "sessions": all_sessions,
    }
    sys.stdout.write(json.dumps(payload, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
