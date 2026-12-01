#!/usr/bin/env python3
"""Safe action handler for the agents widget (reads JSON from stdin, no shell injection)."""
import json
import os
import re
import subprocess
import sys
import time
from pathlib import Path

sys.dont_write_bytecode = True

TERMINAL_MATCHERS = (
    ("ghostty", "Ghostty"),
    ("iterm2", "iTerm"),
    ("iterm", "iTerm"),
    ("cursor", "Cursor"),
    ("visual studio code", "Visual Studio Code"),
    ("antigravity", "Antigravity"),
    ("warp", "Warp"),
    ("alacritty", "Alacritty"),
    ("kitty", "kitty"),
    ("terminal", "Terminal"),
)

ALLOWED_APPS = {
    "Antigravity",
    "Claude",
    "ChatGPT",
    "DeepSeek Harness",
    "Ghostty",
    "Terminal",
    "iTerm",
    "iTerm2",
    "Warp",
    "Alacritty",
    "kitty",
    "Cursor",
    "Visual Studio Code",
}

USE_AI_RUNS = (Path.home() / ".claude" / "skills" / "use-ai" / "data" / "runs").resolve()
DSH_COMMAND_FILE = Path.home() / ".local" / "state" / "gadgets-agents" / "dsh-command.json"

ALLOWED_DEEP_LINK_PATTERNS = (
    re.compile(r"^codex://threads/[A-Za-z0-9_-]{4,128}$"),
    re.compile(r"^claude://claude\.ai/epitaxy/local_[A-Za-z0-9-]{1,64}$"),
)
SAFE_DSH_SID_RE = re.compile(r"^[A-Za-z0-9_-]{4,128}$")
SAFE_TTY_RE = re.compile(r"^/dev/ttys[0-9]{1,5}$")

TERMINAL_APPLESCRIPTS = {
    "Ghostty": """
on run argv
  set targetTty to item 1 of argv
  tell application "Ghostty"
    repeat with w in windows
      repeat with tb in tabs of w
        repeat with t in terminals of tb
          try
            if (tty of t) is targetTty then
              select tab tb
              focus t
              activate window w
              activate
              return "ok"
            end if
          end try
        end repeat
      end repeat
    end repeat
  end tell
  return ""
end run
""",
    "Terminal": """
on run argv
  set targetTty to item 1 of argv
  tell application "Terminal"
    repeat with w in windows
      repeat with tb in tabs of w
        try
          if (tty of tb) is targetTty then
            set selected of tb to true
            set index of w to 1
            activate
            return "ok"
          end if
        end try
      end repeat
    end repeat
  end tell
  return ""
end run
""",
    "iTerm": """
on run argv
  set targetTty to item 1 of argv
  tell application "iTerm"
    repeat with w in windows
      repeat with tb in tabs of w
        repeat with s in sessions of tb
          try
            if (tty of s) is targetTty then
              select tb
              select s
              select w
              activate
              return "ok"
            end if
          end try
        end repeat
      end repeat
    end repeat
  end tell
  return ""
end run
""",
}
TERMINAL_APPLESCRIPTS["iTerm2"] = TERMINAL_APPLESCRIPTS["iTerm"]


def resolve_terminal_from_tty(tty: str) -> str:
    """Walk parent-process chain of processes attached to `tty` to find the host terminal app."""
    norm = tty.removeprefix("/dev/").strip()
    if not norm:
        return ""
    try:
        out = subprocess.check_output(
            ["ps", "-eo", "pid=,ppid=,tty=,args="],
            text=True,
            stderr=subprocess.DEVNULL,
            timeout=0.6,
        )
    except Exception:
        return ""

    procs: dict[int, tuple[int, str, str]] = {}
    tty_pids: list[int] = []
    line_re = re.compile(r"^\s*(\d+)\s+(\d+)\s+(\S+)\s+(.*)$")
    for line in out.splitlines():
        m = line_re.match(line)
        if not m:
            continue
        pid = int(m.group(1))
        ppid = int(m.group(2))
        ptty = "" if m.group(3) == "??" else m.group(3)
        args = m.group(4).strip()
        procs[pid] = (ppid, ptty, args)
        if ptty == norm:
            tty_pids.append(pid)

    for start_pid in tty_pids:
        cur = start_pid
        for _ in range(8):
            info = procs.get(cur)
            if not info:
                break
            ppid, _, args = info
            low = args.lower()
            for needle, app in TERMINAL_MATCHERS:
                if f"/{needle}.app/" in low or low.endswith(f"/{needle}") or low.startswith(f"{needle} "):
                    return app
            if ppid <= 1 or ppid == cur:
                break
            cur = ppid
    return ""


def write_dsh_open_command(session_id: str, command_file: Path | None = None) -> bool:
    """Atomically write a short-lived open_session command for the DSH bridge plugin."""
    if not SAFE_DSH_SID_RE.match(session_id):
        return False
    target = command_file or DSH_COMMAND_FILE
    payload = {
        "id": f"{int(time.time() * 1000)}-{os.getpid()}",
        "action": "open_session",
        "session_id": session_id,
        "ts": time.time(),
    }
    try:
        target.parent.mkdir(parents=True, exist_ok=True)
        tmp = target.with_name(f".{target.name}.{os.getpid()}.tmp")
        tmp.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
        tmp.replace(target)
        return True
    except OSError:
        return False


def is_allowed_deep_link(url: str) -> bool:
    return any(pat.match(url) for pat in ALLOWED_DEEP_LINK_PATTERNS)


def focus_terminal_tty(app: str, tty: str) -> bool:
    """Focus the exact terminal window/tab/pane matching `tty` via AppleScript."""
    script = TERMINAL_APPLESCRIPTS.get(app)
    if not script:
        return False
    norm = tty.strip()
    if not norm:
        return False
    if not norm.startswith("/dev/"):
        norm = f"/dev/{norm}"
    if not SAFE_TTY_RE.match(norm):
        return False
    try:
        res = subprocess.run(
            ["osascript", "-", norm],
            input=script,
            text=True,
            capture_output=True,
            timeout=2.5,
            check=False,
        )
        return res.returncode == 0 and res.stdout.strip() == "ok"
    except Exception:
        return False


def focus_app(payload: dict) -> int:
    app = str(payload.get("app") or "").strip()
    tty = str(payload.get("tty") or "").strip()
    agent = str(payload.get("agent") or "").strip().lower()
    deep_link = str(payload.get("deep_link") or "").strip()
    session_id = str(payload.get("session_id") or "").strip()

    # If a tty is given, walk parent-process chain to find the real terminal app (e.g. Ghostty)
    if tty and app in ("", "Terminal"):
        resolved = resolve_terminal_from_tty(tty)
        if resolved:
            app = resolved

    if agent == "dsh" and app == "DeepSeek Harness" and session_id:
        write_dsh_open_command(session_id)
        subprocess.run(
            ["open", "-a", "DeepSeek Harness"],
            check=False,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        return 0

    if deep_link and is_allowed_deep_link(deep_link):
        res = subprocess.run(
            ["open", deep_link],
            check=False,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        if res.returncode == 0:
            return 0

    if tty and app in TERMINAL_APPLESCRIPTS:
        if focus_terminal_tty(app, tty):
            return 0

    if app not in ALLOWED_APPS:
        return 1
    subprocess.run(["open", "-a", app], check=False, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    return 0


def open_dir(payload: dict) -> int:
    raw = str(payload.get("path") or "").strip()
    if not raw:
        return 1
    p = Path(raw).expanduser()
    if not p.is_dir():
        return 1
    subprocess.run(["open", str(p)], check=False, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    return 0


def open_log(payload: dict) -> int:
    raw = str(payload.get("path") or "").strip()
    if not raw:
        return 1
    try:
        p = Path(raw).expanduser().resolve()
    except OSError:
        return 1
    if not p.is_file():
        return 1
    if USE_AI_RUNS not in p.parents:
        return 1
    subprocess.run(["open", "-t", str(p)], check=False, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    return 0


def manage_hook(payload: dict) -> int:
    agent = str(payload.get("agent") or "").strip().lower()
    action = str(payload.get("action") or "").strip().lower()
    if agent not in {"claude", "agy", "codex", "dsh"} or action not in {"install", "uninstall"}:
        sys.stdout.write(json.dumps({"ok": False, "error": "invalid agent or action"}, ensure_ascii=False))
        return 1

    here = str(Path(__file__).resolve().parent)
    if here not in sys.path:
        sys.path.insert(0, here)
    import install_hooks

    handlers = {
        ("claude", "install"): install_hooks.install_claude,
        ("claude", "uninstall"): install_hooks.uninstall_claude,
        ("agy", "install"): install_hooks.install_agy,
        ("agy", "uninstall"): install_hooks.uninstall_agy,
        ("codex", "install"): install_hooks.install_codex,
        ("codex", "uninstall"): install_hooks.uninstall_codex,
        ("dsh", "install"): install_hooks.install_dsh,
        ("dsh", "uninstall"): install_hooks.uninstall_dsh,
    }
    try:
        path = handlers[(agent, action)]()
    except Exception as exc:
        sys.stdout.write(json.dumps({"ok": False, "error": str(exc)}, ensure_ascii=False))
        return 1

    sys.stdout.write(
        json.dumps(
            {"ok": True, "agent": agent, "hook_ready": action == "install", "path": str(path)},
            ensure_ascii=False,
        )
    )
    return 0


def main() -> int:
    op = sys.argv[1] if len(sys.argv) > 1 else ""
    raw = sys.stdin.read().strip()
    payload = json.loads(raw) if raw else {}
    if not isinstance(payload, dict):
        return 1
    if op == "focus":
        return focus_app(payload)
    if op == "open_dir":
        return open_dir(payload)
    if op == "open_log":
        return open_log(payload)
    if op == "hook":
        return manage_hook(payload)
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
