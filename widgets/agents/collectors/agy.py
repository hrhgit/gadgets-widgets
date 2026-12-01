"""Antigravity (AGY) native state adapter."""
import json
import re
import sqlite3

from .core import (
    DONE_WINDOW_S,
    HOME,
    AgentBundle,
    NativeObservation,
    clean_line,
    clean_model,
    is_flock_held,
    parse_iso_ts,
    read_tail_lines,
    uri_to_path,
)

AGY_DIR = HOME / ".gemini" / "antigravity"
AGY_DB = AGY_DIR / "conversation_summaries.db"
AGY_PRESENCE = AGY_DIR / "presence"
AGY_ANNOTATIONS = AGY_DIR / "annotations"
AGY_CONVERSATIONS = AGY_DIR / "conversations"
AGY_BRAIN = AGY_DIR / "brain"
AGY_CLI_BRAIN = HOME / ".gemini" / "antigravity-cli" / "brain"

AGY_STEP_STATUS_WAITING = 9
AGY_TOOL_URL_RE = re.compile(rb"type\.googleapis\.com/exa\.cortex\.core\.tools\.([A-Za-z0-9_]+)")
AGY_VIEW_BLOCK_RE = re.compile(r"last_user_view_time\s*:\s*\{([^}]*)\}")
AGY_SEC_RE = re.compile(r"\bseconds\s*:\s*(\d+)")
AGY_NANO_RE = re.compile(r"\bnanos\s*:\s*(\d+)")


def read_agy_view_time(cid: str) -> float:
    """Return epoch seconds of last user view from AGY annotation .pbtxt, or 0.0."""
    if not cid or "/" in cid or "\\" in cid or ".." in cid:
        return 0.0
    path = AGY_ANNOTATIONS / f"{cid}.pbtxt"
    try:
        txt = path.read_text(encoding="utf-8", errors="ignore")
    except OSError:
        return 0.0
    blk = AGY_VIEW_BLOCK_RE.search(txt)
    if not blk:
        return 0.0
    sec_m = AGY_SEC_RE.search(blk.group(1))
    if not sec_m:
        return 0.0
    nano_m = AGY_NANO_RE.search(blk.group(1))
    return int(sec_m.group(1)) + (int(nano_m.group(1)) if nano_m else 0) / 1e9


def _decode_pb_fields(buf: bytes) -> list[tuple[int, int, object]]:
    """Minimal safe protobuf wire-format decoder for AGY step metadata."""
    fields: list[tuple[int, int, object]] = []
    pos = 0
    n = len(buf)
    while pos < n:
        tag = 0
        shift = 0
        while pos < n:
            b = buf[pos]
            pos += 1
            tag |= (b & 0x7F) << shift
            if not (b & 0x80):
                break
            shift += 7
            if shift > 35:
                return fields
        fnum, wtype = tag >> 3, tag & 7
        if fnum == 0:
            break
        if wtype == 0:
            val = 0
            shift = 0
            while pos < n:
                b = buf[pos]
                pos += 1
                val |= (b & 0x7F) << shift
                if not (b & 0x80):
                    break
                shift += 7
                if shift > 70:
                    return fields
            fields.append((fnum, 0, val))
        elif wtype == 2:
            ln = 0
            shift = 0
            while pos < n:
                b = buf[pos]
                pos += 1
                ln |= (b & 0x7F) << shift
                if not (b & 0x80):
                    break
                shift += 7
                if shift > 35:
                    return fields
            if ln < 0 or pos + ln > n:
                break
            fields.append((fnum, 2, buf[pos : pos + ln]))
            pos += ln
        elif wtype == 1:
            if pos + 8 > n:
                break
            fields.append((fnum, 1, buf[pos : pos + 8]))
            pos += 8
        elif wtype == 5:
            if pos + 4 > n:
                break
            fields.append((fnum, 5, buf[pos : pos + 4]))
            pos += 4
        else:
            break
    return fields


def _extract_agy_waiting_since(meta: bytes | None) -> float:
    """Extract timestamp (seconds) of the latest transition to WAITING (status=9)."""
    if not meta:
        return 0.0
    latest_ts = 0.0
    for fnum, wtype, val in _decode_pb_fields(meta):
        if fnum != 26 or wtype != 2 or not isinstance(val, (bytes, bytearray)):
            continue
        for sf, sw, sv in _decode_pb_fields(bytes(val)):
            if sf != 1 or sw != 2 or not isinstance(sv, (bytes, bytearray)):
                continue
            st_val = None
            sec_val = None
            for tf, tw, tv in _decode_pb_fields(bytes(sv)):
                if tf == 1 and tw == 0 and isinstance(tv, int):
                    st_val = tv
                elif tf == 2 and tw == 2 and isinstance(tv, (bytes, bytearray)):
                    for tsf, tsw, tsv in _decode_pb_fields(bytes(tv)):
                        if tsf == 1 and tsw == 0 and isinstance(tsv, int):
                            sec_val = tsv
                            break
            if st_val == AGY_STEP_STATUS_WAITING and sec_val:
                latest_ts = max(latest_ts, float(sec_val))
    return latest_ts


def _agy_waiting_action(payload: bytes | None) -> str:
    if not payload:
        return "等待你确认"
    m = AGY_TOOL_URL_RE.search(payload)
    tool_name = m.group(1).decode("ascii", "ignore") if m else ""
    if tool_name == "AskQuestion" or b"ask_question" in payload:
        return "等待你回答问题"
    if tool_name == "RunCommand":
        return "等待审批命令"
    if tool_name in ("WriteFile", "EditFile", "ReplaceFileContent", "MultiReplaceFileContent"):
        return "等待确认修改"
    if "Browser" in tool_name:
        return "等待浏览器确认"
    return "等待你确认"


def read_agy_waiting_step(cid: str) -> tuple[bool, str, float]:
    """Check if an AGY conversation currently has a WAITING (status=9) step."""
    if not cid or "/" in cid or "\\" in cid or ".." in cid:
        return False, "", 0.0
    db_path = AGY_CONVERSATIONS / f"{cid}.db"
    if not db_path.exists():
        return False, "", 0.0
    try:
        conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True, timeout=0.3)
        row = conn.execute(
            """
            SELECT idx, step_type, metadata, step_payload
            FROM steps
            WHERE idx >= COALESCE((SELECT MAX(idx) - 25 FROM steps), 0)
              AND status = ?
            ORDER BY idx DESC
            LIMIT 1
            """,
            (AGY_STEP_STATUS_WAITING,),
        ).fetchone()
        conn.close()
    except Exception:
        return False, "", 0.0

    if not row:
        return False, "", 0.0
    _, _, meta, payload = row
    action = _agy_waiting_action(bytes(payload) if payload else None)
    wait_since = _extract_agy_waiting_since(bytes(meta) if meta else None)
    return True, action, wait_since


def read_agy_transcript_model(cid: str, is_cli: bool = False) -> str:
    """Fallback to AGY transcript.jsonl tail for the latest non-synthetic model."""
    if not cid or "/" in cid or "\\" in cid or ".." in cid:
        return ""
    roots = (AGY_CLI_BRAIN, AGY_BRAIN) if is_cli else (AGY_BRAIN, AGY_CLI_BRAIN)
    for root in roots:
        tp = root / cid / ".system_generated" / "logs" / "transcript.jsonl"
        if not tp.exists():
            continue
        for ln in reversed(read_tail_lines(tp, 32768)):
            if '"model"' not in ln:
                continue
            try:
                d = json.loads(ln)
            except json.JSONDecodeError:
                continue
            if isinstance(d, dict) and d.get("model"):
                m = clean_model(d["model"])
                if m:
                    return m
    return ""


def load_agy_bundle(
    now: float,
    subagent_sessions: list[dict],
    matched_conv_ids: set[str],
    app_running: bool,
) -> AgentBundle:
    """Collect AGY native DB observations into an AgentBundle."""
    subagent_cwds = {s["cwd"] for s in subagent_sessions if s["agent"] == "agy" and s["status"] == "running" and s["cwd"]}

    open_presence: set[str] = set()
    if AGY_PRESENCE.exists():
        for lf in AGY_PRESENCE.glob("*.lock"):
            try:
                if now - lf.stat().st_mtime < 12 * 3600 and is_flock_held(lf):
                    open_presence.add(lf.stem)
            except OSError:
                pass

    db_rows: dict[str, dict] = {}
    if AGY_DB.exists():
        try:
            conn = sqlite3.connect(f"file:{AGY_DB}?mode=ro", uri=True, timeout=0.4)
            conn.row_factory = sqlite3.Row
            cur = conn.execute(
                """
                SELECT conversation_id, title, preview, step_count, last_modified_time,
                       workspace_uris, status, source, parent_conversation_id,
                       not_fully_idle, last_user_input_time
                FROM conversation_summaries
                WHERE killed = 0
                  AND last_modified_time >= datetime('now', '-24 hours')
                ORDER BY last_modified_time DESC
                LIMIT 20
                """
            )
            for row in cur.fetchall():
                db_rows[row["conversation_id"]] = dict(row)
            conn.close()
        except Exception:
            pass

    excluded_ids = set(matched_conv_ids)
    native_by_id: dict[str, NativeObservation] = {}
    for cid, row in db_rows.items():
        if cid in excluded_ids:
            continue
        cwd = uri_to_path(row.get("workspace_uris") or "")
        is_cli_source = "CLI" in str(row.get("source") or "")
        if is_cli_source and cwd in subagent_cwds:
            excluded_ids.add(cid)
            continue

        mtime_ts = parse_iso_ts(row.get("last_modified_time"))
        input_ts = parse_iso_ts(row.get("last_user_input_time")) or mtime_ts
        db_status = str(row.get("status") or "")
        not_fully_idle = bool(row.get("not_fully_idle"))
        is_open = cid in open_presence

        if db_status == "CASCADE_RUN_STATUS_RUNNING":
            n_status = "running"
            n_action = clean_line(row.get("preview"), 64) or "正在思考与执行"
            n_since = input_ts or mtime_ts
            n_auth_active = True
        elif not_fully_idle and now - mtime_ts < 1800:
            n_status = "running"
            n_action = "后台子任务运行中"
            n_since = mtime_ts
            n_auth_active = True
        elif now - mtime_ts <= DONE_WINDOW_S:
            n_status = "done"
            n_action = clean_line(row.get("preview"), 64) or f"已完成 · {row.get('step_count', 0)} 步"
            n_since = mtime_ts
            n_auth_active = False
        elif is_open and app_running:
            n_status = "idle"
            n_action = "窗口已打开，空闲中"
            n_since = mtime_ts
            n_auth_active = False
        else:
            n_status, n_action, n_since, n_auth_active = "", "", 0.0, False

        steps = row.get("step_count")
        native_by_id[cid] = NativeObservation(
            sid=cid,
            agent="agy",
            status=n_status,
            action=n_action,
            title=str(row.get("title") or ""),
            cwd=cwd,
            started_at=input_ts or mtime_ts,
            status_since=n_since,
            updated_at=mtime_ts,
            is_cli=is_cli_source,
            subagent=bool(row.get("parent_conversation_id")),
            source_label="AGY CLI" if is_cli_source else "Antigravity",
            app_name="" if is_cli_source else "Antigravity",
            meta=f"{steps} 步" if steps else "",
            is_open=is_open,
            authoritative_active=n_auth_active,
            authoritative_terminal=False,
            allow_idle_when_closed=is_cli_source,
            prefer_native_title=True,
        )

    def _is_done_read(sid: str, updated_at: float, _obs: NativeObservation | None, _h: dict | None) -> bool:
        view_ts = read_agy_view_time(sid)
        return view_ts > 0 and view_ts >= updated_at

    def _refine_running(sid: str, _obs: NativeObservation | None, _h: dict | None) -> tuple[bool, str, float]:
        return read_agy_waiting_step(sid)

    def _resolve_model(sid: str, _obs: NativeObservation | None, _h: dict | None, is_cli: bool) -> str:
        return read_agy_transcript_model(sid, is_cli)

    return AgentBundle(
        agent="agy",
        default_app="Antigravity",
        cli_label="AGY CLI",
        desktop_label="Antigravity",
        native_by_id=native_by_id,
        excluded_ids=excluded_ids,
        refine_running=_refine_running,
        is_done_read=_is_done_read,
        resolve_model=_resolve_model,
        hook_max_age_s=3600.0,
        keep_native_mtime_floor=True,
        emit_orphan_cli_mode="none",
    )
