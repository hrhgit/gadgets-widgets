"""Claude Code / CLI native transcript and desktop metadata adapter."""
import json
import os
from pathlib import Path
import re
import subprocess

from .core import (
    DONE_WINDOW_S,
    HOME,
    HOOK_SESSIONS_DIR,
    RECENT_FILE_S,
    AgentBundle,
    NativeObservation,
    clean_line,
    clean_model,
    parse_iso_ts,
    read_jsonl_tail_with_offset,
    read_tail_lines,
)

CLAUDE_PROJECTS = HOME / ".claude" / "projects"
CLAUDE_DESKTOP_SESSIONS = HOME / "Library" / "Application Support" / "Claude" / "claude-code-sessions"
CLAUDE_VIEWED_FILE = HOOK_SESSIONS_DIR.parent / "claude-viewed.json"
CLAUDE_BUNDLE_ID = "com.anthropic.claudefordesktop"
SAFE_CLAUDE_LOCAL_RE = re.compile(r"^local_[A-Za-z0-9-]{1,64}$")
FRONT_APP_RE = re.compile(r'^\s*(ASN:[^-\s]+)-"([^"]+)"')
CLAUDE_VIEWED_TTL_S = 7 * 24 * 3600


def is_claude_frontmost() -> bool:
    """Return True if Claude Desktop is currently the frontmost macOS application."""
    try:
        out = subprocess.check_output(
            ["lsappinfo", "visibleProcessList"],
            text=True,
            stderr=subprocess.DEVNULL,
            timeout=0.5,
        )
    except Exception:
        return False
    m = FRONT_APP_RE.match(out)
    if not m or m.group(2) != "Claude":
        return False
    asn = m.group(1)
    try:
        info = subprocess.check_output(
            ["lsappinfo", "info", "-only", "bundleid", asn],
            text=True,
            stderr=subprocess.DEVNULL,
            timeout=0.5,
        )
    except Exception:
        return False
    return f'bundleID="{CLAUDE_BUNDLE_ID}"' in info


def read_claude_viewed_times(now: float | None = None) -> dict[str, float]:
    """Read persisted Claude Desktop viewed timestamps keyed by local session ID."""
    if not CLAUDE_VIEWED_FILE.exists():
        return {}
    try:
        data = json.loads(CLAUDE_VIEWED_FILE.read_text(encoding="utf-8", errors="ignore"))
    except Exception:
        return {}
    if not isinstance(data, dict):
        return {}
    out: dict[str, float] = {}
    for k, v in data.items():
        if isinstance(k, str) and k and isinstance(v, (int, float)):
            ts = float(v)
            ts = ts / 1000.0 if ts > 1e12 else ts
            if now is None or now - ts <= CLAUDE_VIEWED_TTL_S:
                out[k] = ts
    return out


def save_claude_viewed_times(viewed: dict[str, float], now: float) -> None:
    """Atomically persist pruned Claude Desktop viewed timestamps."""
    pruned = sorted(
        ((k, float(v)) for k, v in viewed.items() if isinstance(k, str) and k and now - float(v) <= CLAUDE_VIEWED_TTL_S),
        key=lambda item: item[1],
        reverse=True,
    )[:100]
    payload = dict(pruned)
    try:
        CLAUDE_VIEWED_FILE.parent.mkdir(parents=True, exist_ok=True)
        tmp = CLAUDE_VIEWED_FILE.with_name(f".{CLAUDE_VIEWED_FILE.name}.{os.getpid()}.tmp")
        tmp.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
        os.replace(tmp, CLAUDE_VIEWED_FILE)
    except OSError:
        pass


def read_claude_desktop_sessions(
    now: float,
) -> tuple[dict[str, float], dict[str, str], dict[str, tuple[str, str]], str]:
    """Return (focus_map, local_id_map, meta_map, active_local_id) from Claude Desktop session metadata."""
    focus_map: dict[str, float] = {}
    local_id_map: dict[str, str] = {}
    meta_map: dict[str, tuple[str, str]] = {}
    meta_mtime: dict[str, float] = {}
    active_local_id = ""
    active_rank: tuple[float, float, float] = (0.0, 0.0, 0.0)
    if not CLAUDE_DESKTOP_SESSIONS.exists():
        return focus_map, local_id_map, meta_map, active_local_id
    for path in CLAUDE_DESKTOP_SESSIONS.glob("*/*/local_*.json"):
        if path.name.startswith("deleted_"):
            continue
        try:
            st = path.stat()
            age_s = now - st.st_mtime
            if age_s > 7 * 24 * 3600:
                continue
            data = json.loads(path.read_text(encoding="utf-8", errors="ignore"))
        except Exception:
            continue
        if not isinstance(data, dict):
            continue
        local_id = str(data.get("sessionId") or "")
        cli_sid = str(data.get("cliSessionId") or "")
        last_asst_sid = str(data.get("lastAssistantCliSessionId") or "")
        raw_prior = data.get("priorCliSessionIds")
        prior_sids = [str(x) for x in raw_prior if isinstance(x, str) and x] if isinstance(raw_prior, list) else []
        all_keys = {k for k in (local_id, cli_sid, last_asst_sid, *prior_sids) if k}
        valid_local = bool(SAFE_CLAUDE_LOCAL_RE.match(local_id))
        if valid_local:
            for key in all_keys:
                local_id_map[key] = local_id
        d_model = clean_model(data.get("model"))
        d_effort = str(data.get("effort") or "").strip()
        if d_model or d_effort:
            for key in all_keys:
                if st.st_mtime >= meta_mtime.get(key, 0.0):
                    meta_map[key] = (d_model, d_effort)
                    meta_mtime[key] = st.st_mtime
        focused_ts = parse_iso_ts(data.get("lastFocusedAt"))
        if focused_ts:
            for key in all_keys:
                focus_map[key] = max(focus_map.get(key, 0.0), focused_ts)
            if valid_local and not data.get("isArchived"):
                activity_ts = parse_iso_ts(data.get("lastActivityAt"))
                rank = (focused_ts, activity_ts, st.st_mtime)
                if rank > active_rank:
                    active_rank = rank
                    active_local_id = local_id
    return focus_map, local_id_map, meta_map, active_local_id


def read_claude_model_fast(path: Path) -> str:
    """Read tail of a Claude JSONL transcript and return latest non-synthetic model."""
    for max_bytes in (16384, 196608):
        for ln in reversed(read_tail_lines(path, max_bytes)):
            if '"model"' not in ln:
                continue
            try:
                d = json.loads(ln)
            except json.JSONDecodeError:
                continue
            if not isinstance(d, dict):
                continue
            msg = d.get("message")
            if isinstance(msg, dict) and msg.get("model"):
                m = clean_model(msg["model"])
                if m:
                    return m
        try:
            if path.stat().st_size <= max_bytes:
                break
        except OSError:
            break
    return ""


def _update_pending_tools(content: object, ts: float, pending: dict[str, tuple[str, float]]) -> None:
    if not isinstance(content, list):
        return
    for blk in content:
        if not isinstance(blk, dict):
            continue
        if blk.get("type") == "tool_use":
            tid = str(blk.get("id") or "")
            name = str(blk.get("name") or "")
            if tid and name:
                pending[tid] = (name, ts)
        elif blk.get("type") == "tool_result":
            tid = str(blk.get("tool_use_id") or "")
            if tid:
                pending.pop(tid, None)


def parse_claude_jsonl_fast(path: Path) -> dict:
    """Read first 4KB and adaptive tail of a Claude session JSONL."""
    info = {
        "cwd": "",
        "title": "",
        "model": "",
        "last_type": "",
        "last_ts": 0.0,
        "action": "",
        "waiting_tool": "",
        "waiting_ts": 0.0,
        "pending_tool": "",
        "pending_tool_ts": 0.0,
        "last_stop_reason": "",
        "saw_stop_summary": False,
        "interrupted": False,
        "is_subprocess": False,
    }
    try:
        size = path.stat().st_size
        with open(path, "rb") as f:
            head_bytes = f.read(4096)
    except OSError:
        return info

    for ln in head_bytes.decode("utf-8", "ignore").splitlines():
        try:
            d = json.loads(ln)
        except json.JSONDecodeError:
            continue
        if not isinstance(d, dict):
            continue
        if d.get("type") == "derived-from":
            derived = d.get("sessions")
            if isinstance(derived, list) and any(
                isinstance(item, dict) and item.get("via") == "subprocess" for item in derived
            ):
                info["is_subprocess"] = True
        if d.get("cwd") and not info["cwd"]:
            info["cwd"] = str(d["cwd"])
        if d.get("type") == "user" and not info["title"]:
            msg = d.get("message")
            if isinstance(msg, dict):
                c = msg.get("content")
                if isinstance(c, str):
                    info["title"] = clean_line(c, 72)
                elif isinstance(c, list):
                    for blk in c:
                        if isinstance(blk, dict) and blk.get("type") == "text":
                            info["title"] = clean_line(blk.get("text"), 72)
                            break
        if info["cwd"] and info["title"]:
            break

    tail_lines, _ = read_jsonl_tail_with_offset(path, initial_bytes=65536, max_bytes=524288, min_lines=8)
    pending_tools: dict[str, tuple[str, float]] = {}
    parsed_tail: list[dict] = []
    last_conv_type = ""
    last_conv_ts = 0.0
    any_last_ts = 0.0
    last_stop_reason = ""
    saw_stop_summary = False
    interrupted = False

    for ln in tail_lines:
        try:
            d = json.loads(ln)
        except json.JSONDecodeError:
            continue
        if not isinstance(d, dict):
            continue
        parsed_tail.append(d)
        ts = parse_iso_ts(d.get("timestamp"))
        if ts:
            any_last_ts = max(any_last_ts, ts)
        t = str(d.get("type") or "")
        msg = d.get("message")
        content = msg.get("content") if isinstance(msg, dict) else None
        if t == "user":
            saw_stop_summary = False
            interrupted = False
            last_conv_type = "user"
            if ts:
                last_conv_ts = ts
            last_stop_reason = ""
            if isinstance(content, list):
                has_non_result = False
                for blk in content:
                    if not isinstance(blk, dict):
                        continue
                    if blk.get("type") == "tool_result":
                        tid = str(blk.get("tool_use_id") or "")
                        if tid:
                            pending_tools.pop(tid, None)
                    else:
                        has_non_result = True
                        if blk.get("type") == "text" and "[Request interrupted by user" in str(blk.get("text") or ""):
                            interrupted = True
                if has_non_result:
                    pending_tools.clear()
            elif isinstance(content, str) and content:
                if "[Request interrupted by user" in content:
                    interrupted = True
                pending_tools.clear()
        elif t == "assistant":
            last_conv_type = "assistant"
            if ts:
                last_conv_ts = ts
            sr = msg.get("stop_reason") if isinstance(msg, dict) else None
            last_stop_reason = str(sr).strip() if sr else ""
            interrupted = False
            _update_pending_tools(content, ts, pending_tools)
        elif t == "system" and d.get("subtype") == "stop_hook_summary":
            saw_stop_summary = True
            pending_tools.clear()
        else:
            _update_pending_tools(content, ts, pending_tools)

    info["last_type"] = last_conv_type
    info["last_ts"] = last_conv_ts or any_last_ts
    info["last_stop_reason"] = last_stop_reason
    info["saw_stop_summary"] = saw_stop_summary
    info["interrupted"] = interrupted

    for name, wts in reversed(list(pending_tools.values())):
        if not info["pending_tool"]:
            info["pending_tool"] = name
            info["pending_tool_ts"] = wts
        if not info["waiting_tool"] and name in ("AskUserQuestion", "ExitPlanMode"):
            info["waiting_tool"] = name
            info["waiting_ts"] = wts
            break

    for d in reversed(parsed_tail):
        if not info["cwd"] and d.get("cwd"):
            info["cwd"] = str(d["cwd"])
        msg = d.get("message")
        if isinstance(msg, dict):
            if not info["model"] and msg.get("model"):
                m = clean_model(msg["model"])
                if m:
                    info["model"] = m
            if not info["action"] and isinstance(msg.get("content"), list):
                for blk in reversed(msg["content"]):
                    if not isinstance(blk, dict):
                        continue
                    if blk.get("type") == "tool_use":
                        info["action"] = f"执行 {blk.get('name', 'tool')}"
                        break
                    if blk.get("type") == "text" and blk.get("text"):
                        info["action"] = clean_line(blk["text"], 64)
                        break
        if info["model"] and info["action"] and info["cwd"]:
            break
    if not info["model"] and size > 65536:
        info["model"] = read_claude_model_fast(path)
    return info


def inspect_claude_jsonl(path: Path, now: float, agent_alive: bool) -> tuple[str, str, float, dict]:
    """Classify a Claude JSONL transcript into explicit 5-state + info dict."""
    try:
        mt = path.stat().st_mtime
    except OSError:
        return "", "", 0.0, {}
    info = parse_claude_jsonl_fast(path)
    if info["waiting_tool"] and (agent_alive or now - mt <= 1800):
        act = "等待审批方案" if info["waiting_tool"] == "ExitPlanMode" else "等待你回答问题"
        return "waiting", act, info["waiting_ts"] or mt, info
    if info["pending_tool"] and ((agent_alive and now - mt < 600) or now - mt < 120):
        return "running", f"执行 {info['pending_tool']}", info["pending_tool_ts"] or mt, info
    if info["interrupted"] and info["last_type"] == "user" and not info["saw_stop_summary"]:
        return "idle", "已取消", info["last_ts"] or mt, info
    if info["last_type"] == "user" and not info["saw_stop_summary"] and ((agent_alive and now - mt < 600) or now - mt <= 60):
        return "running", info["action"] or "正在思考", info["last_ts"] or mt, info
    if (
        info["last_type"] == "assistant"
        and info["last_stop_reason"] in ("tool_use", "")
        and not info["saw_stop_summary"]
        and ((agent_alive and now - mt < 600) or now - mt <= 60)
    ):
        return "running", info["action"] or "正在思考与执行", info["last_ts"] or mt, info
    if (
        info["last_type"] == "assistant" and info["last_stop_reason"] in ("end_turn", "stop_sequence", "max_tokens")
    ) or info["saw_stop_summary"]:
        return "done", info["action"] or "已完成", info["last_ts"] or mt, info
    return "", "", 0.0, info


def load_claude_bundle(
    now: float,
    cli_procs: list[dict],
    app_running: bool,
    hooks: list[dict] | None = None,
) -> AgentBundle:
    """Collect Claude JSONL transcripts and Desktop session metadata into an AgentBundle."""
    claude_procs = [p for p in cli_procs if p["agent"] == "claude"]
    claude_cli_pids = {p["pid"] for p in claude_procs}
    claude_hook_map = {h["session_id"]: h for h in (hooks or []) if h.get("agent") == "claude" and h.get("session_id")}
    focus_map, local_id_map, meta_map, active_local_id = read_claude_desktop_sessions(now)
    viewed_map = read_claude_viewed_times(now)
    if app_running and active_local_id and is_claude_frontmost():
        if now > viewed_map.get(active_local_id, 0.0):
            viewed_map[active_local_id] = now
            save_claude_viewed_times(viewed_map, now)

    native_by_id: dict[str, NativeObservation] = {}
    if CLAUDE_PROJECTS.exists():
        recent_files: list[tuple[float, Path]] = []
        for p in CLAUDE_PROJECTS.glob("*/*.jsonl"):
            try:
                mt = p.stat().st_mtime
                if now - mt <= RECENT_FILE_S:
                    recent_files.append((mt, p))
            except OSError:
                pass
        recent_files.sort(reverse=True)
        for mt, p in recent_files[:6]:
            if now - mt > DONE_WINDOW_S and not claude_procs and not app_running:
                continue
            sid = p.stem
            h_existing = claude_hook_map.get(sid)
            if h_existing and h_existing.get("status") != "running" and mt <= float(h_existing.get("updated_at") or 0) + 2:
                continue
            local_id = local_id_map.get(sid, "")
            has_live_proc = bool(claude_procs) and (now - mt < 1800)
            agent_alive = has_live_proc or (app_running and (bool(local_id) or now - mt < 1800))
            c_st, c_act, c_ts, info = inspect_claude_jsonl(p, now, agent_alive)
            desk_model, desk_effort = meta_map.get(sid, ("", ""))
            is_subprocess = bool(info.get("is_subprocess"))
            is_cli = is_subprocess or ((not local_id) and has_live_proc and (not app_running))
            fb_app = ((claude_procs[0].get("terminal_app") if claude_procs else "") or "Terminal") if is_cli else "Claude"
            native_by_id[sid] = NativeObservation(
                sid=sid,
                agent="claude",
                status=c_st,
                action=c_act,
                title=info.get("title") or "",
                cwd=info.get("cwd") or "",
                model=clean_model(info.get("model")) or desk_model,
                effort=desk_effort,
                started_at=mt,
                status_since=c_ts or mt,
                updated_at=mt,
                is_cli=is_cli,
                subagent=is_subprocess,
                app_name=fb_app,
                deep_link=f"claude://claude.ai/epitaxy/{local_id}" if (local_id and not is_cli) else "",
                is_open=has_live_proc,
                allow_idle_when_closed=agent_alive,
                default_done_if_recent=True,
                default_done_action=info.get("action") or "已完成",
                authoritative_terminal=(c_st in ("done", "idle")),
            )

    def _lazy_native(sid: str, h: dict) -> NativeObservation | None:
        local_id = local_id_map.get(sid, "")
        desk_model, desk_effort = meta_map.get(sid, ("", ""))
        is_cli_h = bool(h.get("tty")) or (isinstance(h.get("pid"), int) and h["pid"] in claude_cli_pids)
        deep_link = f"claude://claude.ai/epitaxy/{local_id}" if (local_id and not is_cli_h) else ""
        tp_str = str(h.get("transcript_path") or "")
        if tp_str:
            tp = Path(tp_str)
            try:
                tp_mtime = tp.stat().st_mtime
            except OSError:
                tp_mtime = 0.0
            if tp_mtime > 0 and (h["status"] == "running" or tp_mtime > h["updated_at"] + 2):
                agent_alive_h = bool(claude_procs) if is_cli_h else (app_running or bool(claude_procs))
                c_st, c_act, c_ts, c_info = inspect_claude_jsonl(tp, now, agent_alive_h)
                return NativeObservation(
                    sid=sid,
                    agent="claude",
                    status=c_st,
                    action=c_act,
                    title=c_info.get("title") or "",
                    cwd=c_info.get("cwd") or "",
                    model=clean_model(c_info.get("model")) or desk_model,
                    effort=desk_effort,
                    status_since=c_ts or tp_mtime,
                    updated_at=tp_mtime,
                    deep_link=deep_link,
                    authoritative_terminal=(c_st in ("done", "idle")),
                )
        if deep_link or desk_model or desk_effort:
            return NativeObservation(
                sid=sid,
                agent="claude",
                status="",
                model=desk_model,
                effort=desk_effort,
                deep_link=deep_link,
            )
        return None

    def _is_done_read(sid: str, updated_at: float, _obs: NativeObservation | None, _h: dict | None) -> bool:
        focused_ts = focus_map.get(sid, 0.0)
        if focused_ts > 0 and focused_ts >= updated_at:
            return True
        local_id = local_id_map.get(sid, "")
        viewed_ts = max(viewed_map.get(sid, 0.0), viewed_map.get(local_id, 0.0) if local_id else 0.0)
        return viewed_ts > 0 and viewed_ts >= updated_at

    def _resolve_model(_sid: str, _obs: NativeObservation | None, h: dict | None, _is_cli: bool) -> str:
        if h and h.get("transcript_path"):
            return read_claude_model_fast(Path(str(h["transcript_path"])))
        return ""

    return AgentBundle(
        agent="claude",
        default_app="Claude",
        cli_label="Claude CLI",
        desktop_label="Claude Code",
        native_by_id=native_by_id,
        lazy_native_for_hook=_lazy_native,
        is_done_read=_is_done_read,
        resolve_model=_resolve_model,
        use_hook_fallback_cwd_dedupe=True,
        emit_orphan_cli_mode="unmatched",
    )
