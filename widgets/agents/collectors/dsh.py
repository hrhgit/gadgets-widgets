"""DeepSeek Harness (DSH) native compressed session log and read-state adapter."""
import json
from pathlib import Path
import re
import subprocess

from .core import (
    DONE_WINDOW_S,
    HOME,
    HOOK_SESSIONS_DIR,
    AgentBundle,
    NativeObservation,
    clean_line,
    is_flock_held,
    parse_iso_ts,
)

DSH_SESSIONS = HOME / ".dsh" / "sessions"
DSH_VIEWED_FILE = HOOK_SESSIONS_DIR.parent / "dsh-viewed.json"
DSH_DESKTOP_PKG = HOME / ".dsh" / "profiles" / "desktop" / "package.json"
DSH_PLUGIN_LINK_PKG = HOME / ".dsh" / "profiles" / "desktop" / "node_modules" / "@local" / "gadgets-dsh-bridge" / "package.json"
DSH_PLUGIN_NAME = "@local/gadgets-dsh-bridge"
SAFE_DSH_SID_RE = re.compile(r"^[A-Za-z0-9_-]{4,128}$")

DSH_TURN_NEEDLES = (b'"turn/start"', b'"turn/end"')
DSH_META_NEEDLES = (b'"session/title"', b'"request/header"', b'"request/context"')
DSH_ACTIVE_NEEDLES = (b'"approval/asked"', b'"approval/decided"', b'"tool/call"', b'"tool/result"')


def read_dsh_viewed_times() -> dict[str, float]:
    """Read DSH viewed timestamps written by the Gadgets DSH bridge plugin."""
    if not DSH_VIEWED_FILE.exists():
        return {}
    try:
        data = json.loads(DSH_VIEWED_FILE.read_text(encoding="utf-8", errors="ignore"))
    except Exception:
        return {}
    if not isinstance(data, dict):
        return {}
    out: dict[str, float] = {}
    for k, v in data.items():
        if isinstance(k, str) and SAFE_DSH_SID_RE.match(k) and isinstance(v, (int, float)):
            ts = float(v)
            out[k] = ts / 1000.0 if ts > 1e12 else ts
    return out


def inspect_dsh_zstd(zpath: Path, now: float, locked: bool) -> dict | None:
    """Inspect compressed DSH v4 session log quickly without parsing unrelated lines."""
    try:
        mt = zpath.stat().st_mtime
        raw = subprocess.check_output(["zstd", "-dc", str(zpath)], stderr=subprocess.DEVNULL, timeout=1.5)
    except Exception:
        return None

    blines = raw.splitlines()
    sid = zpath.parent.name
    cwd = ""
    title = ""
    model = ""
    effort = ""
    created_at = mt
    last_event_ts = mt

    for bln in blines[:25]:
        try:
            d = json.loads(bln.decode("utf-8", "ignore"))
        except json.JSONDecodeError:
            continue
        if not isinstance(d, dict):
            continue
        t = d.get("type")
        ts = parse_iso_ts(d.get("time"))
        if ts:
            last_event_ts = max(last_event_ts, ts)
        data = d.get("data") if isinstance(d.get("data"), dict) else {}
        if t == "session":
            sid = str(d.get("id") or sid)
            cwd = str(d.get("cwd") or cwd)
            if d.get("createdAt"):
                created_at = parse_iso_ts(d["createdAt"]) or created_at
        elif t == "session/title" and data.get("title"):
            title = clean_line(data["title"], 72)
        elif t == "user/message" and not title:
            for blk in data.get("content") or []:
                if isinstance(blk, dict) and blk.get("type") == "text":
                    title = clean_line(blk.get("text"), 72)
                    break
        elif t == "request/context" and data.get("model"):
            model = str(data["model"])
        elif t == "request/header":
            hdr = data.get("header") if isinstance(data.get("header"), dict) else {}
            cfg = hdr.get("config") if isinstance(hdr.get("config"), dict) else {}
            if cfg.get("model"):
                model = str(cfg["model"])
            if cfg.get("reasoningEffort"):
                effort = str(cfg["reasoningEffort"])

    start_idx = -1
    end_idx = -1
    last_turn_start = 0.0
    last_turn_end = 0.0
    end_reason = ""
    latest_title = ""
    latest_model = ""
    latest_effort = ""

    for bln in blines[-10:]:
        if b'"time"' in bln:
            try:
                d = json.loads(bln.decode("utf-8", "ignore"))
                ts = parse_iso_ts(d.get("time")) if isinstance(d, dict) else 0.0
                if ts:
                    last_event_ts = max(last_event_ts, ts)
            except json.JSONDecodeError:
                pass

    for idx in range(len(blines) - 1, -1, -1):
        bln = blines[idx]
        has_turn = start_idx < 0 and end_idx < 0 and any(n in bln for n in DSH_TURN_NEEDLES)
        has_meta = (not latest_title or not latest_model or not latest_effort) and any(n in bln for n in DSH_META_NEEDLES)
        if not has_turn and not has_meta:
            continue
        try:
            d = json.loads(bln.decode("utf-8", "ignore"))
        except json.JSONDecodeError:
            continue
        if not isinstance(d, dict):
            continue
        t = d.get("type")
        ts = parse_iso_ts(d.get("time"))
        if ts:
            last_event_ts = max(last_event_ts, ts)
        data = d.get("data") if isinstance(d.get("data"), dict) else {}
        if t == "session/title" and not latest_title and data.get("title"):
            latest_title = clean_line(data["title"], 72)
        elif t == "request/context" and not latest_model and data.get("model"):
            latest_model = str(data["model"])
        elif t == "request/header":
            hdr = data.get("header") if isinstance(data.get("header"), dict) else {}
            cfg = hdr.get("config") if isinstance(hdr.get("config"), dict) else {}
            if not latest_model and cfg.get("model"):
                latest_model = str(cfg["model"])
            if not latest_effort and cfg.get("reasoningEffort"):
                latest_effort = str(cfg["reasoningEffort"])
        elif start_idx < 0 and end_idx < 0:
            if t == "turn/start":
                start_idx = idx
                last_turn_start = ts or last_event_ts
            elif t == "turn/end":
                end_idx = idx
                last_turn_end = ts or last_event_ts
                reason = data.get("reason")
                end_reason = str(reason.get("kind") if isinstance(reason, dict) else reason or "completed")
        if (start_idx >= 0 or end_idx >= 0) and latest_title and latest_model and latest_effort:
            break

    if latest_title:
        title = latest_title
    if latest_model:
        model = latest_model
    if latest_effort:
        effort = latest_effort

    active_tool = ""
    pending_approvals: dict[str, tuple[str, float]] = {}
    pending_calls: dict[str, tuple[str, float]] = {}
    turn_active = start_idx >= 0 and start_idx > end_idx

    if turn_active:
        for bln in blines[start_idx + 1 :]:
            if not any(n in bln for n in DSH_ACTIVE_NEEDLES):
                continue
            try:
                d = json.loads(bln.decode("utf-8", "ignore"))
            except json.JSONDecodeError:
                continue
            if not isinstance(d, dict):
                continue
            t = d.get("type")
            ts = parse_iso_ts(d.get("time"))
            if ts:
                last_event_ts = max(last_event_ts, ts)
            data = d.get("data") if isinstance(d.get("data"), dict) else {}
            if t == "approval/asked":
                aid = str(data.get("id") or data.get("callId") or len(pending_approvals))
                tname = str(data.get("toolName") or "")
                pending_approvals[aid] = (tname, ts or last_event_ts)
            elif t == "approval/decided":
                aid = str(data.get("id") or data.get("callId") or "")
                if aid:
                    pending_approvals.pop(aid, None)
            elif t == "tool/call":
                active_tool = str(data.get("name") or "tool")
                cid_call = str(data.get("callId") or "")
                if cid_call:
                    pending_calls[cid_call] = (active_tool, ts or last_event_ts)
            elif t == "tool/result":
                active_tool = ""
                cid_res = str(data.get("callId") or "")
                if not cid_res and isinstance(data.get("message"), dict):
                    msg_d = data["message"]
                    cid_res = str(msg_d.get("toolCallId") or "")
                    if not cid_res and isinstance(msg_d.get("source"), dict):
                        cid_res = str(msg_d["source"].get("callId") or "")
                if cid_res:
                    pending_calls.pop(cid_res, None)

        if locked or now - last_event_ts < 600:
            if pending_approvals:
                tool_name, wait_ts = next(reversed(list(pending_approvals.values())))
                status = "waiting"
                action = f"等待审批: {tool_name}" if tool_name else "等待审批"
                since = wait_ts or last_event_ts
            else:
                wait_call = next(
                    (
                        (cn, ct)
                        for cn, ct in reversed(list(pending_calls.values()))
                        if cn in ("ask_user_question", "request_user_input", "exit_plan_mode")
                    ),
                    None,
                )
                if wait_call:
                    status = "waiting"
                    action = "等待审批方案" if wait_call[0] == "exit_plan_mode" else "等待你回答问题"
                    since = wait_call[1] or last_event_ts
                else:
                    status = "running"
                    action = f"执行 {active_tool}" if active_tool else "正在思考与执行"
                    since = last_turn_start
        else:
            status = ""
            action = ""
            since = last_event_ts
    elif end_idx >= 0:
        reason_low = end_reason.lower()
        if reason_low in ("error", "failed"):
            status = "error"
            action = "执行出错"
        elif reason_low in ("cancelled", "canceled", "aborted"):
            status = "idle"
            action = "已取消"
        else:
            status = "done"
            action = "已完成"
        since = last_turn_end
    elif locked:
        status = "idle"
        action = "会话已打开，空闲中"
        since = last_event_ts
    else:
        status = ""
        action = ""
        since = last_event_ts

    return {
        "sid": sid,
        "cwd": cwd,
        "title": title,
        "model": model,
        "effort": effort,
        "created_at": created_at,
        "status": status,
        "action": action,
        "since": since,
        "last_event_ts": last_event_ts,
        "authoritative_active": bool(locked and turn_active),
        "authoritative_terminal": bool(end_idx >= 0 and end_idx > start_idx),
    }


def load_dsh_bundle(
    now: float,
    subagent_sessions: list[dict],
    cli_procs: list[dict],
    app_running: bool,
    hooks: list[dict] | None = None,
) -> AgentBundle:
    """Collect DSH .jsonl.zstd sessions and read times into an AgentBundle."""
    dsh_subagent_cwds = {s["cwd"] for s in subagent_sessions if s["agent"] == "dsh" and s["status"] == "running" and s["cwd"]}
    dsh_procs = [p for p in cli_procs if p["agent"] == "dsh"]
    dsh_hook_map = {h["session_id"]: h for h in (hooks or []) if h.get("agent") == "dsh" and h.get("session_id")}
    viewed_map = read_dsh_viewed_times()

    zstd_by_sid: dict[str, tuple[float, Path]] = {}
    candidates: list[tuple[float, Path]] = []
    if DSH_SESSIONS.exists():
        for zpath in DSH_SESSIONS.glob("*/*/session.v4.jsonl.zstd"):
            try:
                mt = zpath.stat().st_mtime
                if now - mt <= 24 * 3600:
                    zstd_by_sid[zpath.parent.name] = (mt, zpath)
                    candidates.append((mt, zpath))
            except OSError:
                pass
        candidates.sort(reverse=True)

    desktop_available = app_running or (not dsh_procs and Path("/Applications/DeepSeek Harness.app").exists())

    def _to_obs(zinfo: dict, locked: bool, tty: str = "") -> NativeObservation:
        if tty:
            app_name = ""
            is_cli = True
            jump_sid = ""
        elif desktop_available:
            app_name = "DeepSeek Harness"
            is_cli = False
            jump_sid = zinfo["sid"] if SAFE_DSH_SID_RE.match(zinfo["sid"]) else ""
        else:
            app_name = (dsh_procs[0].get("terminal_app") if dsh_procs else "") or "Terminal"
            is_cli = True
            jump_sid = ""
        return NativeObservation(
            sid=zinfo["sid"],
            agent="dsh",
            status=zinfo["status"],
            action=zinfo["action"],
            title=zinfo["title"],
            cwd=zinfo["cwd"],
            model=zinfo["model"],
            effort=zinfo["effort"],
            started_at=zinfo["created_at"],
            status_since=zinfo["since"],
            updated_at=zinfo["last_event_ts"],
            is_cli=is_cli,
            source_label="DSH CLI" if is_cli else "DSH",
            app_name=app_name,
            jump_session_id=jump_sid,
            is_open=locked,
            authoritative_active=zinfo["authoritative_active"],
            authoritative_terminal=zinfo["authoritative_terminal"],
            allow_idle_when_closed=False,
        )

    native_by_id: dict[str, NativeObservation] = {}
    for mt, zpath in candidates[:6]:
        sid_dir = zpath.parent.name
        h_existing = dsh_hook_map.get(sid_dir)
        if h_existing and h_existing.get("status") != "running" and mt <= float(h_existing.get("updated_at") or 0) + 2:
            continue
        locked = is_flock_held(zpath.parent / "session.lock")
        if not locked and now - mt > DONE_WINDOW_S:
            continue
        zinfo = inspect_dsh_zstd(zpath, now, locked)
        if not zinfo or not zinfo["status"]:
            continue
        native_by_id[zinfo["sid"]] = _to_obs(zinfo, locked)

    def _lazy_native(sid: str, h: dict) -> NativeObservation | None:
        tty = str(h.get("tty") or "")
        z_entry = zstd_by_sid.get(sid)
        if z_entry:
            z_mt, zpath = z_entry
            if z_mt > float(h.get("updated_at") or 0) + 2 or (
                h.get("status") == "running" and now - float(h.get("updated_at") or 0) > 15
            ):
                locked = is_flock_held(zpath.parent / "session.lock")
                zinfo = inspect_dsh_zstd(zpath, now, locked)
                if zinfo:
                    return _to_obs(zinfo, locked, tty=tty)
        if not tty and SAFE_DSH_SID_RE.match(sid):
            return NativeObservation(
                sid=sid,
                agent="dsh",
                status="",
                jump_session_id=sid,
            )
        return None

    def _exclude_session(_sid: str, cwd: str, status: str, is_open: bool) -> bool:
        return bool(cwd and cwd in dsh_subagent_cwds and (status in ("running", "waiting") or is_open))

    def _is_done_read(sid: str, updated_at: float, _obs: NativeObservation | None, _h: dict | None) -> bool:
        viewed_ts = viewed_map.get(sid, 0.0)
        return viewed_ts > 0 and viewed_ts >= updated_at

    return AgentBundle(
        agent="dsh",
        default_app="DeepSeek Harness",
        cli_label="DSH CLI",
        desktop_label="DSH",
        native_by_id=native_by_id,
        exclude_session=_exclude_session,
        lazy_native_for_hook=_lazy_native,
        is_done_read=_is_done_read,
        emit_orphan_cli_mode="if_empty",
    )
