"""Shared primitives, process scanning, tail readers, and state reconciliation."""
from dataclasses import dataclass, field
import datetime as dt
import fcntl
import json
import os
from pathlib import Path
import re
import shlex
import subprocess
import time
from typing import Callable
from urllib.parse import unquote, urlparse

HOME = Path.home()
HOOK_SESSIONS_DIR = HOME / ".local" / "state" / "gadgets-agents" / "sessions"

DONE_WINDOW_S = 15 * 60
RECENT_FILE_S = 2 * 3600
STALE_HOOK_S = 24 * 3600

TERMINAL_APPS = {
    "ghostty": "Ghostty",
    "iterm2": "iTerm",
    "iterm": "iTerm",
    "terminal": "Terminal",
    "warp": "Warp",
    "alacritty": "Alacritty",
    "kitty": "kitty",
    "cursor": "Cursor",
    "code": "Visual Studio Code",
    "antigravity": "Antigravity",
}


@dataclass
class NativeObservation:
    """Normalized state snapshot from an agent's native DB or transcript."""

    sid: str
    agent: str
    status: str = ""
    action: str = ""
    title: str = ""
    cwd: str = ""
    model: str = ""
    effort: str = ""
    started_at: float = 0.0
    status_since: float = 0.0
    updated_at: float = 0.0
    is_cli: bool = False
    subagent: bool = False
    source_label: str = ""
    app_name: str = ""
    deep_link: str = ""
    jump_session_id: str = ""
    meta: str = ""
    is_open: bool = False
    authoritative_active: bool = False
    authoritative_terminal: bool = True
    allow_idle_when_closed: bool = False
    allow_recent_alive_running: bool = False
    default_done_if_recent: bool = False
    default_done_action: str = "已完成"
    prefer_native_title: bool = False


@dataclass
class AgentBundle:
    """Per-agent configuration and native observations consumed by engine."""

    agent: str
    default_app: str
    cli_label: str
    desktop_label: str
    native_by_id: dict[str, NativeObservation]
    excluded_ids: set[str] = field(default_factory=set)
    exclude_session: Callable[[str, str, str, bool], bool] | None = None
    lazy_native_for_hook: Callable[[str, dict], NativeObservation | None] | None = None
    refine_running: Callable[[str, NativeObservation | None, dict | None], tuple[bool, str, float]] | None = None
    is_done_read: Callable[[str, float, NativeObservation | None, dict | None], bool] | None = None
    resolve_model: Callable[[str, NativeObservation | None, dict | None, bool], str] | None = None
    hook_max_age_s: float | None = None
    keep_native_mtime_floor: bool = False
    use_hook_fallback_cwd_dedupe: bool = False
    emit_orphan_cli_mode: str = "unmatched"


def clean_line(text: object, limit: int = 80) -> str:
    if not isinstance(text, str):
        return ""
    for line in text.splitlines():
        s = " ".join(line.strip().split())
        if s:
            return s[: limit - 1] + "…" if len(s) > limit else s
    return ""


def clean_model(raw: object) -> str:
    m = str(raw or "").strip()
    if not m or m == "auto" or m.startswith("<"):
        return ""
    return m


def parse_iso_ts(raw: object) -> float:
    if isinstance(raw, (int, float)):
        val = float(raw)
        return val / 1000.0 if val > 1e12 else val
    if not isinstance(raw, str) or not raw.strip():
        return 0.0
    s = raw.strip()
    if s.endswith("Z"):
        s = s[:-1] + "+00:00"
    try:
        d = dt.datetime.fromisoformat(s)
        if d.tzinfo is None:
            d = d.replace(tzinfo=dt.timezone.utc)
        return d.timestamp()
    except ValueError:
        return 0.0


def project_name(cwd: str, fallback: str = "") -> str:
    if cwd:
        p = Path(cwd.rstrip("/"))
        if p.name:
            return p.name
    return fallback or "默认目录"


def uri_to_path(raw_uris: str) -> str:
    if not raw_uris:
        return ""
    try:
        arr = json.loads(raw_uris)
        if isinstance(arr, list) and arr:
            u = str(arr[0])
            if u.startswith("file://"):
                return unquote(urlparse(u).path)
            return u
    except Exception:
        pass
    return ""


def is_flock_held(path: Path) -> bool:
    if not path.exists():
        return False
    try:
        fd = os.open(path, os.O_RDONLY)
    except OSError:
        return False
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            fcntl.flock(fd, fcntl.LOCK_UN)
            return False
        except OSError:
            return True
    finally:
        os.close(fd)


def find_terminal_app(procs: dict[int, dict], pid: int | None = None, tty: str = "") -> str:
    """Resolve host terminal app name from process ancestry or tty attachment."""

    def walk_up(start_pid: int) -> str:
        cur = start_pid
        for _ in range(8):
            info = procs.get(cur)
            if not info:
                break
            a_low = info["args"].lower()
            for needle, app in TERMINAL_APPS.items():
                if f"/{needle}.app/" in a_low or a_low.endswith(f"/{needle}") or a_low.startswith(f"{needle} "):
                    return app
            if info["ppid"] <= 1 or info["ppid"] == cur:
                break
            cur = info["ppid"]
        return ""

    if isinstance(pid, int) and pid > 1 and pid in procs:
        res = walk_up(pid)
        if res:
            return res

    norm_tty = tty.removeprefix("/dev/").strip() if tty else ""
    if norm_tty:
        for p_pid, p_info in procs.items():
            if p_info.get("tty") == norm_tty:
                res = walk_up(p_pid)
                if res:
                    return res
    return ""


def extract_cli_model(args: str) -> str:
    """Extract -m / --model value from a CLI command line, or return ''."""
    if not args:
        return ""
    try:
        tokens = shlex.split(args)
    except ValueError:
        tokens = args.split()
    for i, tok in enumerate(tokens):
        if tok in ("-m", "--model") and i + 1 < len(tokens):
            val = tokens[i + 1].strip()
            return "" if val.startswith("<") else val
        if tok.startswith("--model="):
            val = tok.split("=", 1)[1].strip()
            return "" if val.startswith("<") else val
        if tok.startswith("-m="):
            val = tok.split("=", 1)[1].strip()
            return "" if val.startswith("<") else val
    return ""


def parse_ai_run_args(args: str) -> dict:
    try:
        tokens = shlex.split(args)
    except ValueError:
        tokens = args.split()
    out: dict[str, str] = {}
    flags = ("--cli", "--model", "--effort", "--type", "--title", "--cd", "--resume")
    i = 0
    while i < len(tokens):
        t = tokens[i]
        for f in flags:
            if t == f and i + 1 < len(tokens):
                out[f[2:]] = tokens[i + 1]
                i += 1
                break
            if t.startswith(f + "="):
                out[f[2:]] = t.split("=", 1)[1]
                break
        i += 1
    return out


def scan_processes() -> dict:
    """Single fast `ps` scan returning live PIDs, app flags, CLI procs, and ai_run jobs."""
    procs: dict[int, dict] = {}
    app_running = {"claude": False, "agy": False, "codex": False, "dsh": False}
    ai_runs: list[dict] = []
    cli_procs: list[dict] = []

    try:
        out = subprocess.check_output(
            ["ps", "-eo", "pid=,ppid=,tty=,stat=,lstart=,args="],
            text=True,
            stderr=subprocess.DEVNULL,
            timeout=1.5,
        )
    except Exception:
        return {"procs": procs, "app_running": app_running, "ai_runs": ai_runs, "cli_procs": cli_procs}

    line_re = re.compile(
        r"^\s*(\d+)\s+(\d+)\s+(\S+)\s+(\S+)\s+([A-Z][a-z]{2}\s+[A-Z][a-z]{2}\s+\d+\s+\d{2}:\d{2}:\d{2}\s+\d{4})\s+(.*)$"
    )
    for line in out.splitlines():
        m = line_re.match(line)
        if not m:
            continue
        pid = int(m.group(1))
        ppid = int(m.group(2))
        tty = "" if m.group(3) == "??" else m.group(3)
        stat = m.group(4)
        lstart_str = " ".join(m.group(5).split())
        args = m.group(6).strip()
        try:
            started_at = dt.datetime.strptime(lstart_str, "%a %b %d %H:%M:%S %Y").timestamp()
        except ValueError:
            started_at = time.time()

        procs[pid] = {"pid": pid, "ppid": ppid, "tty": tty, "stat": stat, "started_at": started_at, "args": args}

        low = args.lower()
        if "/applications/claude.app/" in low:
            app_running["claude"] = True
        elif "/applications/antigravity.app/" in low:
            app_running["agy"] = True
        elif "/applications/chatgpt.app/" in low or "codex.app" in low:
            app_running["codex"] = True
        elif "/applications/deepseek harness.app/" in low:
            app_running["dsh"] = True

    ai_run_pids: set[int] = set()
    for pid, info in procs.items():
        args = info["args"]
        if "use-ai/scripts/ai_run.py" in args:
            ai_run_pids.add(pid)
            parsed = parse_ai_run_args(args)
            parsed.update(
                {
                    "pid": pid,
                    "tty": info["tty"],
                    "started_at": info["started_at"],
                    "terminal_app": find_terminal_app(procs, pid, info["tty"]),
                }
            )
            ai_runs.append(parsed)

    for pid, info in procs.items():
        if pid in ai_run_pids or info["ppid"] in ai_run_pids:
            continue
        args = info["args"]
        low = args.lower()
        if any(
            skip in low
            for skip in (
                "crashpad",
                "helper",
                "mcp-server",
                "language_server",
                "grep",
                "collect.py",
                "hook_report.py",
                "codex-work-pull",
                "skycomputeruseclient",
            )
        ):
            continue
        toks = args.split()
        exe = os.path.basename(toks[0]) if toks else ""
        agent = None
        if exe in ("claude", "claude.exe") or "/@anthropic-ai/claude-code/" in low:
            agent = "claude"
        elif (exe == "codex" or "/caskroom/codex/" in low) and not any(
            h in low for h in ("/applications/chatgpt.app/", "codexcli.app", "code_mode_host", "forced_login_method")
        ):
            agent = "codex"
        elif exe == "agy" or "/.local/bin/agy" in low:
            agent = "agy"
        elif exe == "dsh" or "/dsh-cli/bin/dsh" in low or ("/deepseek-harness/" in low and "bin.js" in low):
            agent = "dsh"
        if agent:
            cli_procs.append(
                {
                    "agent": agent,
                    "pid": pid,
                    "tty": info["tty"],
                    "started_at": info["started_at"],
                    "terminal_app": find_terminal_app(procs, pid, info["tty"]),
                    "args": args,
                }
            )

    return {"procs": procs, "app_running": app_running, "ai_runs": ai_runs, "cli_procs": cli_procs}


def read_hook_sessions(now: float, live_pids: set[int]) -> list[dict]:
    results: list[dict] = []
    if not HOOK_SESSIONS_DIR.exists():
        return results
    for path in HOOK_SESSIONS_DIR.glob("*.json"):
        try:
            st = path.stat()
            if now - st.st_mtime > STALE_HOOK_S:
                path.unlink(missing_ok=True)
                continue
            data = json.loads(path.read_text(encoding="utf-8"))
            if not isinstance(data, dict):
                continue
        except Exception:
            continue

        pid = data.get("pid")
        updated_at = float(data.get("updated_at") or st.st_mtime)
        status = str(data.get("status") or "idle")
        if isinstance(pid, int) and pid > 1 and pid not in live_pids:
            if status in ("running", "waiting") and now - updated_at > 20:
                status = "done"
                data["action"] = "会话已结束"
                data["status_since"] = updated_at
        data["status"] = status
        data["updated_at"] = updated_at
        results.append(data)
    return results


def read_jsonl_tail_with_offset(
    path: Path, initial_bytes: int = 65536, max_bytes: int = 524288, min_lines: int = 8
) -> tuple[list[str], int]:
    """Read tail lines with adaptive window expansion and exact boundary offset."""
    try:
        size = path.stat().st_size
    except OSError:
        return [], 0
    if size <= 0:
        return [], 0

    win = max(1024, initial_bytes)
    cap = max(win, max_bytes)
    try:
        with open(path, "rb") as f:
            while True:
                if size <= win:
                    f.seek(0)
                    return f.read().decode("utf-8", "ignore").splitlines(), 0
                tail_start = size - win
                f.seek(tail_start)
                raw = f.read()
                nl = raw.find(b"\n")
                if nl != -1:
                    scan_end = tail_start + nl + 1
                    lines = raw[nl + 1 :].decode("utf-8", "ignore").splitlines()
                    if len(lines) >= min_lines or win >= cap:
                        return lines, scan_end
                elif win >= cap:
                    return [], size
                win = min(cap, win * 2)
    except OSError:
        return [], 0


def read_tail_lines(path: Path, max_bytes: int = 12288) -> list[str]:
    return read_jsonl_tail_with_offset(path, initial_bytes=max_bytes, max_bytes=max_bytes, min_lines=1)[0]


def reconcile_hook_with_native(
    hook_status: str,
    hook_action: str,
    hook_since: float,
    hook_ts: float,
    native_status: str,
    native_action: str,
    native_since: float,
    native_ts: float,
    now: float,
    *,
    native_authoritative_active: bool = False,
    native_authoritative_terminal: bool = True,
) -> tuple[str, str, float, float]:
    """Reconcile a hook/plugin record with native DB or transcript state."""
    since = hook_since or hook_ts
    if not native_status:
        return hook_status, hook_action, since, hook_ts
    ts_max = max(hook_ts, native_ts)
    if hook_status == "running" and native_status == "waiting":
        return "waiting", native_action or hook_action, native_since or hook_ts, ts_max
    if hook_status in ("idle", "done") and native_status in ("running", "waiting"):
        if native_ts >= hook_ts - 2 or (native_authoritative_active and now - hook_ts > 5):
            fallback_act = "正在执行" if native_status == "running" else "等待你确认"
            return native_status, native_action or fallback_act, native_since or native_ts or hook_ts, ts_max
    if hook_status == "running" and native_authoritative_terminal and native_status in ("done", "error", "idle"):
        terminal_ts = native_since or native_ts
        if terminal_ts > hook_ts + 2:
            default_lbl = "执行出错" if native_status == "error" else ("已取消" if native_status == "idle" else "已完成")
            return native_status, native_action or default_lbl, terminal_ts, max(hook_ts, terminal_ts)
    if hook_status == native_status and hook_status in ("running", "waiting"):
        return hook_status, hook_action, since, ts_max
    return hook_status, hook_action, since, hook_ts
