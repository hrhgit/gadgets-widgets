"""Subagent collector for `use-ai` background runs and completed calls."""
import datetime as dt
import json
import os
from pathlib import Path

from .core import DONE_WINDOW_S, HOME, clean_line, parse_iso_ts, project_name, read_tail_lines
from .engine import build_session_dict

USE_AI_DATA = Path(os.environ.get("USE_AI_DATA") or (HOME / ".claude" / "skills" / "use-ai" / "data"))
USE_AI_CALLS = USE_AI_DATA / "calls.jsonl"
USE_AI_RUNS = USE_AI_DATA / "runs"


def inspect_use_ai_runs(now: float, ai_runs: list[dict], live_pids: set[int]) -> tuple[list[dict], set[str]]:
    """Return (subagent_sessions, matched_conv_ids)."""
    sessions: list[dict] = []
    matched_conv_ids: set[str] = set()

    active_controls: dict[int, dict] = {}
    recent_evs: list[tuple[float, Path]] = []
    if ai_runs and USE_AI_RUNS.exists():
        try:
            with os.scandir(USE_AI_RUNS) as entries:
                for entry in entries:
                    name = entry.name
                    if name.endswith(".control") and entry.is_dir():
                        try:
                            if now - entry.stat().st_mtime > 24 * 3600:
                                continue
                            st = json.loads((Path(entry.path) / "state.json").read_text(encoding="utf-8"))
                            if st.get("pid") in live_pids and st.get("status") == "running":
                                st["_call_id"] = name[:-8]
                                active_controls[int(st["pid"])] = st
                        except Exception:
                            pass
                    elif name.endswith(".events.jsonl") and entry.is_file():
                        try:
                            mt = entry.stat().st_mtime
                            if now - mt <= 3600:
                                recent_evs.append((mt, Path(entry.path)))
                        except OSError:
                            pass
        except OSError:
            pass
        recent_evs.sort(reverse=True)

    used_ev_files: set[Path] = set()

    for run in ai_runs:
        cli = run.get("cli", "")
        if cli not in ("claude", "agy", "codex", "dsh"):
            continue
        pid = run["pid"]
        started_at = run["started_at"]
        cwd = run.get("cd") or ""
        title = clean_line(run.get("title") or project_name(cwd), 72)
        ctrl = active_controls.get(pid)

        ev_path: Path | None = None
        if ctrl:
            cand = USE_AI_RUNS / f"{ctrl['_call_id']}.events.jsonl"
            if cand.exists():
                ev_path = cand
        if not ev_path:
            for _, p in recent_evs:
                if p in used_ev_files:
                    continue
                cid = p.name[: -len(".events.jsonl")]
                if (USE_AI_RUNS / f"{cid}.last.md").exists():
                    continue
                try:
                    c_ts = dt.datetime.strptime(cid[:15], "%Y%m%d-%H%M%S").timestamp()
                    if abs(c_ts - started_at) <= 20:
                        ev_path = p
                        break
                except ValueError:
                    pass

        action = "后台执行中"
        last_activity = started_at
        conv_id = ""
        run_model = run.get("model") or ""
        run_effort = run.get("effort") or ""
        if ev_path:
            used_ev_files.add(ev_path)
            try:
                last_activity = max(last_activity, ev_path.stat().st_mtime)
            except OSError:
                pass
            if not run_model or not run_effort:
                try:
                    with open(ev_path, "rb") as f:
                        head_lines = f.read(4096).decode("utf-8", "ignore").splitlines()
                    for ln in head_lines:
                        try:
                            d = json.loads(ln)
                        except json.JSONDecodeError:
                            continue
                        if not isinstance(d, dict):
                            continue
                        if d.get("event") == "init" and isinstance(d.get("init"), dict):
                            if not run_model and d["init"].get("model"):
                                run_model = str(d["init"]["model"])
                        params = d.get("params")
                        if isinstance(params, dict):
                            if not run_model and params.get("model"):
                                run_model = str(params["model"])
                            eff = params.get("effort") or params.get("reasoningEffort")
                            if not run_effort and eff:
                                run_effort = str(eff)
                        if run_model and run_effort:
                            break
                except OSError:
                    pass
            for ln in reversed(read_tail_lines(ev_path, 8192)):
                try:
                    d = json.loads(ln)
                except json.JSONDecodeError:
                    continue
                su = d.get("step_update")
                if isinstance(su, dict):
                    if not conv_id and su.get("conversation_id"):
                        conv_id = str(su["conversation_id"])
                    tname = su.get("tool_name") or su.get("step_type")
                    state = su.get("state")
                    if tname and action == "后台执行中":
                        action = f"{'正在执行' if state == 'ACTIVE' else '已执行'} {tname}"
                    if conv_id:
                        break
                item = d.get("item") if isinstance(d.get("item"), dict) else None
                if item and action == "后台执行中":
                    itype = item.get("type") or ""
                    if itype == "command_execution":
                        action = f"运行命令: {clean_line(item.get('command'), 40)}"
                    elif itype == "file_change":
                        action = "修改文件"
                    elif itype == "reasoning":
                        action = "推理思考中"
                if d.get("thread_id") and not conv_id:
                    conv_id = str(d["thread_id"])

        if conv_id:
            matched_conv_ids.add(conv_id)

        sessions.append(
            build_session_dict(
                session_id=f"useai:{pid}",
                agent=cli,
                status="running",
                title=title,
                action=action,
                project=project_name(cwd),
                cwd=cwd,
                model=run_model,
                effort=run_effort,
                subagent=True,
                is_cli=True,
                source_label="use-ai 子代理",
                started_at=started_at,
                status_since=started_at,
                updated_at=last_activity,
                silent_s=max(0, int(now - last_activity)),
                app_name=run.get("terminal_app") or "Terminal",
                tty=run.get("tty") or "",
                result_file=str(ev_path) if ev_path else "",
                meta=f"{run.get('type', 'task')} · PID {pid}",
            )
        )

    if USE_AI_CALLS.exists():
        calls_by_id: dict[str, dict] = {}
        for ln in read_tail_lines(USE_AI_CALLS, 32768):
            try:
                e = json.loads(ln)
            except json.JSONDecodeError:
                continue
            k, cid = e.get("kind"), e.get("id")
            if k == "call" and cid:
                calls_by_id[cid] = e
            elif k == "rating" and cid in calls_by_id:
                calls_by_id[cid]["_rated"] = True

        default_apps = {
            "claude": "Claude",
            "agy": "Antigravity",
            "codex": "ChatGPT",
            "dsh": "DeepSeek Harness",
        }
        for cid, rec in calls_by_id.items():
            cli = rec.get("cli")
            if cli not in ("claude", "agy", "codex", "dsh"):
                continue
            ts = parse_iso_ts(rec.get("ts"))
            if not ts or now - ts > DONE_WINDOW_S:
                continue
            sid = str(rec.get("session_id") or "")
            if sid:
                matched_conv_ids.add(sid)
            if rec.get("_rated"):
                continue
            status_raw = str(rec.get("status") or "ok")
            st_norm = "done" if status_raw == "ok" else "error"
            dur = rec.get("duration_s")
            n_cmd = rec.get("n_commands")
            n_edit = rec.get("n_file_changes")
            parts = ["已完成" if st_norm == "done" else f"异常 ({status_raw})"]
            if n_edit:
                parts.append(f"改 {n_edit} 处")
            if n_cmd:
                parts.append(f"{n_cmd} 条命令")
            if dur:
                parts.append(f"耗时 {int(dur)}s")
            cwd = str(rec.get("cwd") or "")
            sessions.append(
                build_session_dict(
                    session_id=f"useai-done:{cid}",
                    agent=cli,
                    status=st_norm,
                    title=clean_line(rec.get("title") or project_name(cwd), 72),
                    action=" · ".join(parts),
                    project=project_name(cwd),
                    cwd=cwd,
                    model=str(rec.get("model") or ""),
                    effort=str(rec.get("effort") or ""),
                    subagent=True,
                    is_cli=True,
                    source_label="use-ai 子代理",
                    started_at=ts - float(dur or 0),
                    status_since=ts,
                    updated_at=ts,
                    silent_s=0,
                    app_name=default_apps.get(cli, "Terminal"),
                    tty="",
                    result_file=str(rec.get("result_file") or ""),
                    meta=clean_line(rec.get("summary"), 140),
                )
            )

    return sessions, matched_conv_ids
