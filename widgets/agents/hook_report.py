#!/usr/bin/env python3
"""Passive lifecycle hook reporter for Claude Code, Codex, and Antigravity (AGY).

Reads hook JSON payload from stdin, updates per-session state under
~/.local/state/gadgets-agents/sessions/, and touches hook-ping.json so the
Gadgets widget refreshes immediately via gadget.watch.

Output contract:
- agy: prints `{}` on stdout (required by AGY hooks contract).
- claude / codex: prints nothing on stdout (pure passive observation).
Always exits 0 so hooks never block or break any agent.
"""
import json
import os
import re
import subprocess
import sys
import time
from pathlib import Path

STATE_DIR = Path.home() / ".local" / "state" / "gadgets-agents" / "sessions"
PING_FILE = Path(__file__).resolve().parent / "hook-ping.json"

VALID_AGENTS = {"claude", "codex", "agy"}


def safe_id(raw: str) -> str:
    cleaned = re.sub(r"[^A-Za-z0-9._-]+", "_", raw.strip())
    return cleaned[:96] or "unknown"


def clean_line(text: str | None, limit: int = 80) -> str:
    if not isinstance(text, str):
        return ""
    for line in text.splitlines():
        s = " ".join(line.strip().split())
        if s:
            return s[: limit - 1] + "…" if len(s) > limit else s
    return ""


def describe_tool(name: str, args: object) -> str:
    if not name:
        return "执行工具"
    d = args if isinstance(args, dict) else {}
    target = ""
    for key in (
        "CommandLine",
        "command",
        "cmd",
        "Path",
        "file_path",
        "path",
        "pattern",
        "query",
        "url",
        "Description",
    ):
        val = d.get(key)
        if isinstance(val, str) and val.strip():
            target = clean_line(val, 44)
            break
    if not target and isinstance(d.get("queries"), list) and d["queries"]:
        first = d["queries"][0]
        if isinstance(first, dict) and isinstance(first.get("pattern"), str):
            target = clean_line(first["pattern"], 44)
    if target:
        return f"{name}: {target}"
    return f"执行 {name}"


TRANSIENT_SHELLS = {"sh", "bash", "zsh", "dash", "fish"}


def get_process_info(ppid: int) -> tuple[int, str | None]:
    """Return (persistent_owner_pid, tty) by skipping transient wrapper shells."""
    cur = ppid
    owner_pid: int | None = None
    found_tty: str | None = None
    for _ in range(6):
        if cur <= 1:
            break
        try:
            out = subprocess.check_output(
                ["ps", "-o", "ppid=,tty=,comm=", "-p", str(cur)],
                text=True,
                stderr=subprocess.DEVNULL,
                timeout=0.4,
            ).strip()
        except Exception:
            break
        if not out:
            break
        parts = out.split(None, 2)
        if len(parts) < 2:
            break
        try:
            parent = int(parts[0])
        except ValueError:
            break
        tty = parts[1]
        comm = os.path.basename(parts[2]).lstrip("-") if len(parts) >= 3 else ""
        if owner_pid is None and comm and comm not in TRANSIENT_SHELLS:
            owner_pid = cur
        if tty and tty != "??" and not found_tty:
            found_tty = tty
        if owner_pid is not None and found_tty is not None:
            break
        if parent <= 1 or parent == cur:
            break
        cur = parent
    return (owner_pid if owner_pid is not None else ppid), found_tty


def atomic_write_json(path: Path, data: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
    os.replace(tmp, path)


def map_claude(event: str, payload: dict) -> tuple[str | None, str, dict]:
    extra: dict = {}
    tool = payload.get("tool_name") or ""
    t_input = payload.get("tool_input")
    if event == "SessionEnd":
        return "DELETE", "", extra
    if event == "SessionStart":
        return "idle", "等待输入", extra
    if event == "UserPromptSubmit":
        prompt = clean_line(payload.get("prompt"), 72)
        if prompt:
            extra["title_hint"] = prompt
        return "running", "正在思考", extra
    if event == "PreToolUse":
        if tool == "AskUserQuestion":
            return "waiting", "等待你回答问题", extra
        if tool == "ExitPlanMode":
            return "waiting", "等待审批方案", extra
        return "running", describe_tool(tool, t_input), extra
    if event == "PostToolUse":
        return "running", f"完成 {tool}" if tool else "处理工具结果", extra
    if event == "PermissionRequest":
        return "waiting", f"等待审批: {tool}" if tool else "等待审批", extra
    if event == "Notification":
        ntype = str(payload.get("notification_type") or "")
        msg = clean_line(payload.get("message"), 60)
        if ntype in ("permission_prompt", "elicitation_dialog"):
            return "waiting", msg or "等待确认", extra
        if ntype == "idle_prompt":
            return "idle", msg or "等待输入", extra
        return None, msg, extra
    if event == "Stop":
        summary = clean_line(payload.get("last_assistant_message"), 72)
        return "done", summary or "已完成", extra
    return None, "", extra


def map_codex(event: str, payload: dict) -> tuple[str | None, str, dict]:
    extra: dict = {}
    tool = payload.get("tool_name") or ""
    t_input = payload.get("tool_input")
    if event == "SessionEnd":
        return "DELETE", "", extra
    if event == "SessionStart":
        return "idle", "等待输入", extra
    if event == "UserPromptSubmit":
        prompt = clean_line(payload.get("prompt"), 72)
        if prompt:
            extra["title_hint"] = prompt
        return "running", "正在思考", extra
    if event == "PreToolUse":
        if tool in ("request_user_input", "ask_user_question"):
            return "waiting", "等待你回答问题", extra
        return "running", describe_tool(tool, t_input), extra
    if event == "PostToolUse":
        return "running", f"完成 {tool}" if tool else "处理工具结果", extra
    if event == "PermissionRequest":
        return "waiting", f"等待审批: {tool}" if tool else "等待审批", extra
    if event == "Stop":
        summary = clean_line(payload.get("last_assistant_message"), 72)
        return "done", summary or "已完成", extra
    return None, "", extra


def map_agy(event: str, payload: dict) -> tuple[str | None, str, dict]:
    extra: dict = {}
    if event == "SessionStart":
        return "idle", "等待输入", extra
    if event == "PreInvocation":
        prompt = clean_line(payload.get("lastUserInput"), 72)
        if prompt:
            extra["title_hint"] = prompt
        return "running", "正在思考", extra
    if event == "PostToolUse":
        tc = payload.get("toolCall") if isinstance(payload.get("toolCall"), dict) else {}
        tname = str(tc.get("name") or "")
        args = tc.get("args")
        if tname == "ask_question":
            return "running", "已收到回答，继续处理", extra
        if payload.get("error"):
            return "running", f"{tname or '工具'} 返回异常，继续处理", extra
        return "running", describe_tool(tname, args), extra
    if event == "PostInvocation":
        return "running", "整理输出中", extra
    if event == "Stop":
        reason = str(payload.get("terminationReason") or "")
        if reason == "ERROR":
            err = clean_line(payload.get("error"), 72)
            return "error", err or "执行出错", extra
        if reason == "USER_CANCELED":
            return "idle", "已取消", extra
        return "done", "已完成", extra
    return None, "", extra


def process(agent: str) -> None:
    raw = sys.stdin.read()
    if not raw.strip():
        return
    try:
        payload = json.loads(raw)
    except json.JSONDecodeError:
        return
    if not isinstance(payload, dict):
        return

    event = str(payload.get("hook_event_name") or payload.get("hookEventName") or "")
    if not event:
        return

    sid = str(
        payload.get("session_id")
        or payload.get("conversationId")
        or payload.get("thread_id")
        or f"pid-{os.getppid()}"
    )
    session_file = STATE_DIR / f"{agent}__{safe_id(sid)}.json"

    if agent == "claude":
        new_status, action, extra = map_claude(event, payload)
    elif agent == "codex":
        new_status, action, extra = map_codex(event, payload)
    else:
        new_status, action, extra = map_agy(event, payload)

    now = time.time()
    if new_status == "DELETE":
        try:
            session_file.unlink(missing_ok=True)
        except OSError:
            pass
        atomic_write_json(PING_FILE, {"ts": int(now * 1000), "agent": agent, "event": event})
        return

    if new_status is None:
        return

    prev: dict = {}
    if session_file.exists():
        try:
            prev = json.loads(session_file.read_text(encoding="utf-8"))
        except Exception:
            prev = {}

    cwd = payload.get("cwd")
    if not cwd and isinstance(payload.get("workspacePaths"), list) and payload["workspacePaths"]:
        cwd = payload["workspacePaths"][0]
    model = payload.get("model") or payload.get("modelName")
    if model == "auto":
        model = prev.get("model") or "auto"
    effort = payload.get("effort") or payload.get("reasoning_effort") or ""
    effort = effort.strip() if isinstance(effort, str) else ""
    transcript = payload.get("transcript_path") or payload.get("transcriptPath")

    pid, tty = get_process_info(os.getppid())
    prev_status = prev.get("status")
    status_since = prev.get("status_since") if prev_status == new_status and prev.get("status_since") else now

    title = prev.get("title") or ""
    if extra.get("title_hint") and (not title or event in ("UserPromptSubmit", "PreInvocation")):
        title = extra["title_hint"]

    record = {
        "agent": agent,
        "session_id": sid,
        "status": new_status,
        "action": action or prev.get("action") or "",
        "title": title,
        "cwd": cwd or prev.get("cwd") or "",
        "model": model or prev.get("model") or "",
        "effort": effort or prev.get("effort") or "",
        "transcript_path": transcript or prev.get("transcript_path") or "",
        "pid": pid,
        "tty": tty or prev.get("tty") or "",
        "event": event,
        "started_at": prev.get("started_at") or now,
        "status_since": status_since,
        "updated_at": now,
    }
    atomic_write_json(session_file, record)
    atomic_write_json(PING_FILE, {"ts": int(now * 1000), "agent": agent, "event": event})


def main() -> int:
    agent = sys.argv[1] if len(sys.argv) > 1 else ""
    if agent not in VALID_AGENTS:
        return 0
    try:
        process(agent)
    except Exception:
        pass
    if agent == "agy":
        sys.stdout.write("{}")
        sys.stdout.flush()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
