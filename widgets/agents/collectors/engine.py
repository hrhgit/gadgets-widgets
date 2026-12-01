"""Unified session merging, reconciliation, filtering, and normalization engine."""
from .core import (
    DONE_WINDOW_S,
    AgentBundle,
    NativeObservation,
    clean_line,
    clean_model,
    extract_cli_model,
    find_terminal_app,
    project_name,
    reconcile_hook_with_native,
)


def build_session_dict(
    *,
    session_id: str,
    agent: str,
    status: str,
    title: str,
    action: str,
    project: str,
    cwd: str = "",
    model: str = "",
    effort: str = "",
    subagent: bool = False,
    is_cli: bool = False,
    source_label: str = "",
    started_at: float = 0.0,
    status_since: float = 0.0,
    updated_at: float = 0.0,
    silent_s: int = 0,
    app_name: str = "",
    tty: str = "",
    deep_link: str = "",
    jump_session_id: str = "",
    result_file: str = "",
    meta: str = "",
) -> dict:
    """Return the canonical 22-field session payload consumed by app.js."""
    return {
        "id": session_id,
        "agent": agent,
        "status": status,
        "title": title,
        "action": action,
        "project": project,
        "cwd": cwd,
        "model": model,
        "effort": effort,
        "subagent": subagent,
        "is_cli": is_cli,
        "source_label": source_label,
        "started_at": started_at,
        "status_since": status_since,
        "updated_at": updated_at,
        "silent_s": silent_s,
        "app_name": app_name,
        "tty": tty,
        "deep_link": deep_link,
        "jump_session_id": jump_session_id,
        "result_file": result_file,
        "meta": meta,
    }


def collect_agent_sessions(
    bundle: AgentBundle,
    now: float,
    hooks: list[dict],
    cli_procs: list[dict],
    live_pids: set[int],
    procs: dict[int, dict] | None = None,
    app_running: bool = False,
) -> list[dict]:
    """Merge hook + native observations for one agent through a single pipeline."""
    procs_map = procs or {}
    hook_map = {
        h["session_id"]: h
        for h in hooks
        if h.get("agent") == bundle.agent and h.get("session_id") and h["session_id"] not in bundle.excluded_ids
    }
    agent_procs = [p for p in cli_procs if p["agent"] == bundle.agent]
    cli_pids = {p["pid"] for p in agent_procs}
    hook_pids: set[int] = set()
    hook_fallback_cwds: set[str] = set()
    sessions: list[dict] = []

    ordered_sids: list[str] = list(hook_map.keys())
    for sid in bundle.native_by_id:
        if sid not in hook_map and sid not in bundle.excluded_ids:
            ordered_sids.append(sid)

    for sid in ordered_sids:
        h = hook_map.get(sid)
        obs = bundle.native_by_id.get(sid)
        if h is not None and obs is None and bundle.lazy_native_for_hook is not None:
            obs = bundle.lazy_native_for_hook(sid, h)

        pre_cwd = (h.get("cwd") if h else "") or (obs.cwd if obs else "")
        if h is not None and bundle.exclude_session and bundle.exclude_session(sid, pre_cwd, str(h.get("status") or ""), False):
            continue

        use_hook = h is not None
        if use_hook and obs is not None and bundle.hook_max_age_s is not None:
            if now - h["updated_at"] > bundle.hook_max_age_s:
                use_hook = False
            elif h["status"] == "done" and now - h["updated_at"] > DONE_WINDOW_S:
                use_hook = False

        if use_hook and h is not None:
            status = str(h.get("status") or "")
            action = str(h.get("action") or "")
            updated_at = float(h["updated_at"])
            status_since = float(h.get("status_since") or updated_at)
            if obs is not None and obs.status:
                status, action, status_since, updated_at = reconcile_hook_with_native(
                    status,
                    action,
                    status_since,
                    updated_at,
                    obs.status,
                    obs.action,
                    obs.status_since or obs.updated_at,
                    obs.updated_at,
                    now,
                    native_authoritative_active=obs.authoritative_active,
                    native_authoritative_terminal=obs.authoritative_terminal,
                )
            if obs is not None and bundle.keep_native_mtime_floor:
                updated_at = max(obs.updated_at, updated_at)
        else:
            if obs is None:
                continue
            if bundle.use_hook_fallback_cwd_dedupe and obs.cwd and obs.cwd in hook_fallback_cwds:
                continue
            status = obs.status
            action = obs.action
            updated_at = obs.updated_at
            status_since = obs.status_since or updated_at
            if not status:
                agent_alive = bool(agent_procs) or (app_running and not obs.is_cli)
                if obs.allow_recent_alive_running and updated_at and now - updated_at <= 12 and agent_alive:
                    status = "running"
                    action = "正在运行"
                    status_since = updated_at
                elif obs.default_done_if_recent and updated_at and now - updated_at <= DONE_WINDOW_S:
                    status = "done"
                    action = obs.default_done_action
                    status_since = updated_at
                elif obs.is_open and (obs.allow_idle_when_closed or app_running or bool(agent_procs)):
                    status = "idle"
                    action = "会话已打开，空闲中"
                    status_since = updated_at

        cwd = ((h.get("cwd") if use_hook and h else "") or (obs.cwd if obs else "") or "")
        if bundle.exclude_session and bundle.exclude_session(sid, cwd, status, obs.is_open if obs else False):
            continue

        if not status:
            continue
        if status == "done":
            if now - updated_at > DONE_WINDOW_S:
                continue
            if bundle.is_done_read and bundle.is_done_read(sid, updated_at, obs, h if use_hook else None):
                continue
        elif status == "error":
            if not use_hook and now - updated_at > DONE_WINDOW_S:
                continue
        elif status == "idle":
            if use_hook and h is not None:
                pid = h.get("pid")
                if isinstance(pid, int) and pid not in live_pids and now - updated_at > 60:
                    continue
                if obs is None and bundle.hook_max_age_s is not None and now - updated_at > bundle.hook_max_age_s:
                    continue
                if obs is not None and not obs.is_open and not obs.allow_idle_when_closed and bundle.keep_native_mtime_floor:
                    continue
            elif obs is not None and not obs.is_open and not obs.allow_idle_when_closed:
                continue

        if status == "running" and bundle.refine_running is not None:
            is_waiting, wait_action, wait_since = bundle.refine_running(sid, obs, h if use_hook else None)
            if is_waiting:
                status = "waiting"
                action = wait_action
                status_since = wait_since or updated_at

        if use_hook and h is not None:
            if isinstance(h.get("pid"), int):
                hook_pids.add(h["pid"])
            if bundle.use_hook_fallback_cwd_dedupe and cwd and sid.startswith("pid-"):
                hook_fallback_cwds.add(cwd)

        tty = (h.get("tty") if use_hook and h else "") or ""
        if use_hook and h is not None:
            is_cli = bool(tty) or (isinstance(h.get("pid"), int) and h["pid"] in cli_pids) or (obs.is_cli if obs else False)
        else:
            is_cli = obs.is_cli if obs else False

        if tty or (is_cli and (obs is None or not obs.is_cli)):
            app_name = find_terminal_app(procs_map, h.get("pid") if h else None, tty) or "Terminal"
        elif obs is not None and obs.app_name:
            app_name = obs.app_name
        elif is_cli:
            app_name = find_terminal_app(procs_map, h.get("pid") if h else None, tty) or "Terminal"
        else:
            app_name = bundle.default_app

        if not use_hook and obs is not None and obs.source_label:
            source_label = obs.source_label
        else:
            source_label = bundle.cli_label if is_cli else bundle.desktop_label

        if obs is not None and obs.prefer_native_title:
            raw_title = obs.title or (h.get("title") if use_hook and h else "") or project_name(cwd)
        else:
            raw_title = (h.get("title") if use_hook and h else "") or (obs.title if obs else "") or project_name(cwd)
        title = clean_line(raw_title, 72)

        if not action or (obs is not None and obs.prefer_native_title and action == title):
            action = "正在思考与执行" if status == "running" else ("已完成" if status == "done" else "空闲中")

        model = clean_model(h.get("model") if use_hook and h else "")
        if not model and obs is not None:
            model = clean_model(obs.model)
        if not model and bundle.resolve_model is not None:
            model = clean_model(bundle.resolve_model(sid, obs, h if use_hook else None, is_cli))

        effort = str((h.get("effort") if use_hook and h else "") or (obs.effort if obs else "") or "").strip()
        started_at = float((h.get("started_at") if use_hook and h else 0.0) or (obs.started_at if obs else 0.0) or updated_at)
        deep_link = (obs.deep_link if obs else "") if not is_cli else ""
        jump_sid = (obs.jump_session_id if obs else "") if not is_cli else ""

        sessions.append(
            build_session_dict(
                session_id=f"{bundle.agent}:{sid}",
                agent=bundle.agent,
                status=status,
                title=title,
                action=action,
                project=project_name(cwd),
                cwd=cwd,
                model=model,
                effort=effort,
                subagent=obs.subagent if obs else False,
                is_cli=is_cli,
                source_label=source_label,
                started_at=started_at,
                status_since=status_since,
                updated_at=updated_at,
                silent_s=max(0, int(now - updated_at)) if status in ("running", "waiting") else 0,
                app_name=app_name,
                tty=tty,
                deep_link=deep_link,
                jump_session_id=jump_sid,
                meta=obs.meta if obs else "",
            )
        )

    if bundle.emit_orphan_cli_mode == "if_empty":
        if not sessions:
            for proc in agent_procs:
                sessions.append(_orphan_cli_session(bundle, proc))
    elif bundle.emit_orphan_cli_mode == "unmatched":
        for proc in agent_procs:
            if proc["pid"] in hook_pids:
                continue
            if any(s["tty"] and s["tty"] == proc["tty"] for s in sessions):
                continue
            sessions.append(_orphan_cli_session(bundle, proc))

    return sessions


def _orphan_cli_session(bundle: AgentBundle, proc: dict) -> dict:
    return build_session_dict(
        session_id=f"{bundle.agent}-proc:{proc['pid']}",
        agent=bundle.agent,
        status="idle",
        title=f"{bundle.cli_label} ({proc['tty'] or proc['pid']})",
        action="运行中 / 等待输入",
        project=proc["tty"] or "终端",
        cwd="",
        model=extract_cli_model(proc["args"]),
        effort="",
        subagent=False,
        is_cli=True,
        source_label=bundle.cli_label,
        started_at=proc["started_at"],
        status_since=proc["started_at"],
        updated_at=proc["started_at"],
        silent_s=0,
        app_name=proc["terminal_app"] or "Terminal",
        tty=proc["tty"],
        meta=f"PID {proc['pid']}",
    )
