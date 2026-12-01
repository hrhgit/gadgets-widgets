"""Codex App / CLI native SQLite, rollout transcript, and read-state adapter."""
import json
from pathlib import Path
import re
import sqlite3

from .core import (
    DONE_WINDOW_S,
    HOME,
    AgentBundle,
    NativeObservation,
    clean_model,
    parse_iso_ts,
    read_jsonl_tail_with_offset,
)

CODEX_DIR = HOME / ".codex"
CODEX_DB = CODEX_DIR / "state_5.sqlite"
CODEX_GLOBAL_STATE_DB = CODEX_DIR / ".codex-global-state.sqlite"
SAFE_CODEX_TID_RE = re.compile(r"^[A-Za-z0-9_-]{4,128}$")
CODEX_MARKER_NEEDLES = (b'"task_started"', b'"task_complete"', b'"turn_aborted"')


def read_codex_read_state() -> tuple[set[str], float]:
    """Return (unread_thread_ids, state_db_mtime) from Codex Electron global state."""
    if not CODEX_GLOBAL_STATE_DB.exists():
        return set(), 0.0
    try:
        state_mtime = CODEX_GLOBAL_STATE_DB.stat().st_mtime
        wal = Path(f"{CODEX_GLOBAL_STATE_DB}-wal")
        if wal.exists():
            state_mtime = max(state_mtime, wal.stat().st_mtime)
    except OSError:
        return set(), 0.0

    unread: set[str] = set()
    try:
        conn = sqlite3.connect(f"file:{CODEX_GLOBAL_STATE_DB}?mode=ro", uri=True, timeout=0.4)
        row = conn.execute(
            "SELECT value FROM settings WHERE scope = 'global' AND key = 'electron-thread-read-state-v1'"
        ).fetchone()
        conn.close()
        if not row or not row[0]:
            return unread, state_mtime
        data = json.loads(row[0])
        by_ident = data.get("unreadByIdentity") if isinstance(data, dict) else None
        if isinstance(by_ident, dict):
            for buckets in by_ident.values():
                if not isinstance(buckets, dict):
                    continue
                for ids in buckets.values():
                    if isinstance(ids, list):
                        for tid in ids:
                            if isinstance(tid, str) and tid:
                                unread.add(tid)
        return unread, state_mtime
    except Exception:
        return set(), 0.0


def _find_codex_turn_marker_before(
    path: Path, end_offset: int, max_scan_bytes: int = 16 * 1024 * 1024
) -> tuple[str, float, bool]:
    """Scan backwards from end_offset for the latest Codex turn lifecycle marker."""
    if end_offset <= 0:
        return "", 0.0, True
    min_offset = max(0, end_offset - max_scan_bytes)
    chunk_size = 65536
    max_carry = 4 * 1024 * 1024
    pos = end_offset
    carry = b""
    try:
        with open(path, "rb") as f:
            while pos > min_offset:
                read_start = max(min_offset, pos - chunk_size)
                f.seek(read_start)
                chunk = f.read(pos - read_start)
                pos = read_start
                buf = chunk + carry
                if pos > 0:
                    nl = buf.find(b"\n")
                    if nl == -1:
                        carry = buf[-max_carry:] if len(buf) > max_carry else buf
                        continue
                    carry = buf[:nl]
                    if len(carry) > max_carry:
                        carry = carry[-max_carry:]
                    region = buf[nl + 1 :]
                else:
                    carry = b""
                    region = buf

                if not any(n in region for n in CODEX_MARKER_NEEDLES):
                    continue
                for raw_ln in reversed(region.splitlines()):
                    if not any(n in raw_ln for n in CODEX_MARKER_NEEDLES):
                        continue
                    try:
                        d = json.loads(raw_ln.decode("utf-8", "ignore"))
                    except json.JSONDecodeError:
                        continue
                    if not isinstance(d, dict) or d.get("type") != "event_msg":
                        continue
                    pl = d.get("payload")
                    pt = pl.get("type") if isinstance(pl, dict) else None
                    if pt in ("task_started", "task_complete", "turn_aborted"):
                        return str(pt), parse_iso_ts(d.get("timestamp")), pos == 0
    except OSError:
        return "", 0.0, False
    return "", 0.0, pos == 0


def inspect_codex_rollout(rollout_path: str, now: float) -> tuple[str, str, float, str, str]:
    """Inspect Codex rollout tail for waiting/running/aborted/done state and latest model/effort."""
    if not rollout_path:
        return "", "", 0.0, "", ""
    path = Path(rollout_path)
    try:
        st = path.stat()
    except OSError:
        return "", "", 0.0, "", ""

    lines, scan_end = read_jsonl_tail_with_offset(path, initial_bytes=65536, max_bytes=262144, min_lines=4)
    if not lines and scan_end == 0:
        return "", "", 0.0, "", ""

    pending: dict[str, tuple[str, float]] = {}
    last_marker = ""
    last_marker_ts = 0.0
    last_event_ts = st.st_mtime
    model = ""
    effort = ""

    for ln in lines:
        try:
            d = json.loads(ln)
        except json.JSONDecodeError:
            continue
        if not isinstance(d, dict):
            continue
        ts = parse_iso_ts(d.get("timestamp"))
        if ts:
            last_event_ts = max(last_event_ts, ts)
        rec_type = d.get("type")
        pl = d.get("payload") if isinstance(d.get("payload"), dict) else {}
        ptype = pl.get("type")
        if rec_type == "event_msg":
            if ptype in ("task_started", "task_complete", "turn_aborted"):
                last_marker = str(ptype)
                last_marker_ts = ts or last_event_ts
                pending.clear()
        elif rec_type == "response_item":
            if ptype in ("function_call", "custom_tool_call"):
                cid = str(pl.get("call_id") or "")
                name = str(pl.get("name") or "")
                if cid and name:
                    pending[cid] = (name, ts or last_event_ts)
            elif ptype in ("function_call_output", "custom_tool_call_output"):
                cid = str(pl.get("call_id") or "")
                if cid:
                    pending.pop(cid, None)
        elif rec_type == "turn_context":
            if pl.get("model"):
                model = str(pl["model"]).strip()
            eff = pl.get("effort")
            if not eff and isinstance(pl.get("collaboration_mode"), dict):
                eff = (pl["collaboration_mode"].get("settings") or {}).get("reasoning_effort")
            if eff:
                effort = str(eff).strip()

    if not last_marker and scan_end > 0:
        marker, marker_ts, reached_start = _find_codex_turn_marker_before(path, scan_end)
        if marker:
            last_marker = marker
            last_marker_ts = marker_ts or last_event_ts
        elif not reached_start and now - st.st_mtime < 120:
            last_marker = "task_started"
            last_marker_ts = last_event_ts

    if last_marker == "task_started":
        for name, wts in reversed(list(pending.values())):
            if name in ("request_user_input", "ask_user_question"):
                return "waiting", "等待你回答问题", wts, model, effort
        if now - st.st_mtime < 600:
            if pending:
                tname, _ = next(reversed(list(pending.values())))
                return "running", f"执行 {tname}", last_marker_ts or last_event_ts, model, effort
            return "running", "正在思考与执行", last_marker_ts or last_event_ts, model, effort
        return "", "", 0.0, model, effort

    if last_marker == "turn_aborted":
        return "idle", "已取消", last_marker_ts or last_event_ts, model, effort

    if last_marker == "task_complete":
        return "done", "近期已完成", last_marker_ts or last_event_ts, model, effort

    return "", "", 0.0, model, effort


def is_codex_cli(th: dict, tty: str = "") -> bool:
    if tty:
        return True
    originator = str(th.get("originator") or "")
    if originator in {"Codex Desktop", "codex_work_desktop", "codex-chrome-extension-sidepanel"}:
        return False
    source = str(th.get("source") or "")
    if originator in {"codex_exec", "codex_cli_rs", "codex-tui", "use-ai"} or source in {"cli", "exec"}:
        return True
    return False


def load_codex_bundle(
    now: float,
    cli_procs: list[dict],
    matched_conv_ids: set[str],
    app_running: bool,
) -> AgentBundle:
    """Collect Codex SQLite thread rows and rollout observations into an AgentBundle."""
    codex_procs = [p for p in cli_procs if p["agent"] == "codex"]
    codex_unread, codex_state_mtime = read_codex_read_state()

    threads_by_id: dict[str, dict] = {}
    if CODEX_DB.exists():
        try:
            conn = sqlite3.connect(f"file:{CODEX_DB}?mode=ro", uri=True, timeout=0.4)
            conn.row_factory = sqlite3.Row
            cur = conn.execute(
                """
                SELECT id, rollout_path, created_at, updated_at, source, originator, model_provider, cwd, title,
                       git_branch, model, reasoning_effort
                FROM threads
                WHERE archived = 0
                ORDER BY updated_at DESC
                LIMIT 15
                """
            )
            for row in cur.fetchall():
                threads_by_id[row["id"]] = dict(row)
            conn.close()
        except Exception:
            pass

    def _build_obs(tid: str, th: dict, *, check_rollout: bool, tty: str = "") -> NativeObservation:
        upd = float(th.get("updated_at") or 0)
        rp = str(th.get("rollout_path") or "")
        rollout_mtime = 0.0
        if rp:
            try:
                rollout_mtime = Path(rp).stat().st_mtime
            except OSError:
                rollout_mtime = 0.0
        eff_upd = max(upd, rollout_mtime)
        r_st, r_act, r_ts, r_model, r_effort = inspect_codex_rollout(rp, now) if (check_rollout and rp) else ("", "", 0.0, "", "")
        is_cli = is_codex_cli(th, tty)
        fb_app = ((codex_procs[0].get("terminal_app") if codex_procs else "") or "Terminal") if is_cli else "ChatGPT"
        fb_source = "Codex CLI" if is_cli else ("Codex App" if th.get("source") == "vscode" else "Codex")
        deep_link = "" if is_cli else (f"codex://threads/{tid}" if SAFE_CODEX_TID_RE.match(tid) else "")
        return NativeObservation(
            sid=tid,
            agent="codex",
            status=r_st,
            action=r_act,
            title=str(th.get("title") or ""),
            cwd=str(th.get("cwd") or ""),
            model=clean_model(th.get("model")) or clean_model(r_model),
            effort=str(th.get("reasoning_effort") or r_effort or "").strip(),
            started_at=float(th.get("created_at") or eff_upd),
            status_since=r_ts or eff_upd,
            updated_at=eff_upd,
            is_cli=is_cli,
            source_label=fb_source,
            app_name=fb_app,
            deep_link=deep_link,
            meta=f"分支 {th['git_branch']}" if th.get("git_branch") else "",
            is_open=(bool(codex_procs) or (app_running and not is_cli)),
            authoritative_terminal=(r_st in ("done", "idle")),
            allow_idle_when_closed=(bool(codex_procs) or th.get("originator") == "Codex Desktop"),
            allow_recent_alive_running=True,
            default_done_if_recent=True,
            default_done_action="近期已完成",
        )

    native_by_id: dict[str, NativeObservation] = {}
    for tid, th in threads_by_id.items():
        if tid in matched_conv_ids:
            continue
        upd = float(th.get("updated_at") or 0)
        rp = str(th.get("rollout_path") or "")
        rollout_mtime = 0.0
        if rp:
            try:
                rollout_mtime = Path(rp).stat().st_mtime
            except OSError:
                rollout_mtime = 0.0
        eff_upd = max(upd, rollout_mtime)
        if not eff_upd or now - eff_upd > DONE_WINDOW_S:
            continue
        native_by_id[tid] = _build_obs(tid, th, check_rollout=True)

    def _lazy_native(sid: str, h: dict) -> NativeObservation | None:
        th = threads_by_id.get(sid)
        tty = str(h.get("tty") or "")
        if not th:
            if not tty and SAFE_CODEX_TID_RE.match(sid):
                return NativeObservation(
                    sid=sid,
                    agent="codex",
                    status="",
                    deep_link=f"codex://threads/{sid}",
                )
            return None
        rp = str(th.get("rollout_path") or "")
        rollout_mtime = 0.0
        if rp:
            try:
                rollout_mtime = Path(rp).stat().st_mtime
            except OSError:
                rollout_mtime = 0.0
        need_rollout = bool(rp) and (
            h.get("status") == "running"
            or rollout_mtime > float(h.get("updated_at") or 0) + 2
            or (not h.get("model") and not th.get("model"))
            or (not h.get("effort") and not th.get("reasoning_effort"))
        )
        return _build_obs(sid, th, check_rollout=need_rollout, tty=tty)

    def _is_done_read(sid: str, updated_at: float, _obs: NativeObservation | None, _h: dict | None) -> bool:
        th = threads_by_id.get(sid) or {}
        return (
            th.get("originator") == "Codex Desktop"
            and codex_state_mtime > 0
            and codex_state_mtime >= updated_at
            and sid not in codex_unread
        )

    return AgentBundle(
        agent="codex",
        default_app="ChatGPT",
        cli_label="Codex CLI",
        desktop_label="Codex",
        native_by_id=native_by_id,
        excluded_ids=set(matched_conv_ids),
        lazy_native_for_hook=_lazy_native,
        is_done_read=_is_done_read,
        emit_orphan_cli_mode="unmatched",
    )
