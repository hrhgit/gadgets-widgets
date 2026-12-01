"""Regression tests for widgets/agents modular collectors and unified engine."""
import datetime as dt
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
import time
import unittest

sys.dont_write_bytecode = True

AGENTS_DIR = Path(__file__).resolve().parent.parent / "widgets" / "agents"
if str(AGENTS_DIR) not in sys.path:
    sys.path.insert(0, str(AGENTS_DIR))

from collectors import agy, claude, codex, core, dsh, engine  # noqa: E402


def iso(ts: float) -> str:
    return dt.datetime.fromtimestamp(ts, tz=dt.timezone.utc).isoformat().replace("+00:00", "Z")


def mk_codex_line(ts: float, rtype: str, ptype: str | None = None, **extra: object) -> str:
    pl = dict(extra)
    if ptype is not None:
        pl["type"] = ptype
    return json.dumps({"timestamp": iso(ts), "type": rtype, "payload": pl})


def mk_claude_user(ts: float, content: object, cwd: str = "/tmp/proj") -> str:
    return json.dumps(
        {"timestamp": iso(ts), "type": "user", "cwd": cwd, "message": {"role": "user", "content": content}}
    )


def mk_claude_asst(
    ts: float,
    content: object,
    stop_reason: str | None = None,
    model: str = "claude-opus-4-6",
    cwd: str = "/tmp/proj",
) -> str:
    msg: dict = {"role": "assistant", "model": model, "content": content}
    if stop_reason is not None:
        msg["stop_reason"] = stop_reason
    return json.dumps({"timestamp": iso(ts), "type": "assistant", "cwd": cwd, "message": msg})


def write_zstd(path: Path, lines_list: list[dict]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    raw = ("\n".join(json.dumps(x) for x in lines_list) + "\n").encode("utf-8")
    comp = subprocess.check_output(["zstd", "-c"], input=raw)
    path.write_bytes(comp)


class TestCorePrimitives(unittest.TestCase):
    def test_adaptive_tail_reader_expands_for_large_lines(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            td_p = Path(td)
            f_small = td_p / "small.jsonl"
            f_small.write_text('{"a":1}\n{"b":2}\n', encoding="utf-8")
            lines, off = core.read_jsonl_tail_with_offset(f_small)
            self.assertEqual(off, 0)
            self.assertEqual(len(lines), 2)

            f_big = td_p / "bigline.jsonl"
            big_lines = [json.dumps({"i": i}) for i in range(20)] + [json.dumps({"big": "z" * 100000})]
            f_big.write_text("\n".join(big_lines) + "\n", encoding="utf-8")
            lines, _ = core.read_jsonl_tail_with_offset(f_big, initial_bytes=65536, max_bytes=524288, min_lines=8)
            self.assertGreaterEqual(len(lines), 8)
            self.assertIn('"big"', lines[-1])

    def test_reconcile_hook_with_native_rules(self) -> None:
        now = time.time()
        st, act, _, _ = core.reconcile_hook_with_native(
            "running", "正在思考", now - 10, now - 5, "waiting", "等待你回答问题", now - 2, now - 2, now
        )
        self.assertEqual((st, act), ("waiting", "等待你回答问题"))

        st, act, _, _ = core.reconcile_hook_with_native(
            "done",
            "已完成",
            now - 10,
            now - 10,
            "running",
            "后台子任务运行中",
            now - 30,
            now - 20,
            now,
            native_authoritative_active=True,
            native_authoritative_terminal=False,
        )
        self.assertEqual((st, act), ("running", "后台子任务运行中"))

        st, _, _, _ = core.reconcile_hook_with_native(
            "done",
            "已完成",
            now - 2,
            now - 2,
            "running",
            "正在执行",
            now - 20,
            now - 10,
            now,
            native_authoritative_active=True,
            native_authoritative_terminal=False,
        )
        self.assertEqual(st, "done")

        st, _, _, _ = core.reconcile_hook_with_native(
            "running",
            "正在执行",
            now - 60,
            now - 30,
            "done",
            "已完成",
            now - 5,
            now - 5,
            now,
            native_authoritative_terminal=True,
        )
        self.assertEqual(st, "done")

        st, _, _, _ = core.reconcile_hook_with_native(
            "running",
            "正在执行",
            now - 10,
            now - 10,
            "done",
            "DB IDLE",
            now - 1,
            now - 1,
            now,
            native_authoritative_terminal=False,
        )
        self.assertEqual(st, "running")

        # Turn 2 fresh running hook must NOT be killed by Turn 1 done even if file mtime bumped
        st, _, _, _ = core.reconcile_hook_with_native(
            "running",
            "正在执行",
            now - 10,
            now - 10,
            "done",
            "已完成",
            now - 60,
            now - 2,
            now,
            native_authoritative_terminal=True,
        )
        self.assertEqual(st, "running")

    def test_cli_hook_without_tty_prefers_terminal_app_over_desktop_obs(self) -> None:
        now = time.time()
        procs = {
            100: {"pid": 100, "ppid": 1, "tty": "", "stat": "S", "started_at": now - 500, "args": "/Applications/Ghostty.app/Contents/MacOS/ghostty"},
            200: {"pid": 200, "ppid": 100, "tty": "ttys001", "stat": "S", "started_at": now - 100, "args": "claude"},
        }
        cli_procs = [{"agent": "claude", "pid": 200, "tty": "ttys001", "started_at": now - 100, "terminal_app": "Ghostty", "args": "claude"}]
        obs = core.NativeObservation(
            sid="s-cli",
            agent="claude",
            status="running",
            action="执行 Bash",
            cwd="/tmp/p",
            updated_at=now - 2,
            is_cli=False,
            app_name="Claude",
        )
        bundle = core.AgentBundle(
            agent="claude",
            default_app="Claude",
            cli_label="Claude CLI",
            desktop_label="Claude Code",
            native_by_id={"s-cli": obs},
        )
        hooks = [{
            "agent": "claude",
            "session_id": "s-cli",
            "status": "running",
            "action": "执行 Bash",
            "cwd": "/tmp/p",
            "tty": "",
            "pid": 200,
            "updated_at": now - 2,
            "started_at": now - 10,
            "status_since": now - 10,
        }]
        res = engine.collect_agent_sessions(bundle, now, hooks, cli_procs, {100, 200}, procs, app_running=True)
        self.assertEqual(len(res), 1)
        self.assertTrue(res[0]["is_cli"])
        self.assertEqual(res[0]["app_name"], "Ghostty")


class TestAgyAdapter(unittest.TestCase):
    def test_agy_reconciliation_and_read_filtering(self) -> None:
        now = time.time()
        orig_db, orig_pres, orig_ann, orig_conv = agy.AGY_DB, agy.AGY_PRESENCE, agy.AGY_ANNOTATIONS, agy.AGY_CONVERSATIONS
        try:
            with tempfile.TemporaryDirectory() as td:
                td_p = Path(td)
                adb = td_p / "agy.db"
                conn = sqlite3.connect(adb)
                conn.execute(
                    """
                    CREATE TABLE conversation_summaries (
                        conversation_id TEXT PRIMARY KEY, title TEXT, preview TEXT, step_count INTEGER,
                        last_modified_time TEXT, workspace_uris TEXT, status TEXT, source TEXT,
                        parent_conversation_id TEXT, not_fully_idle INTEGER, last_user_input_time TEXT, killed INTEGER
                    )
                    """
                )
                conn.execute(
                    "INSERT INTO conversation_summaries VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 0)",
                    ("agy-bg", "BG Task", "preview", 5, iso(now - 20), json.dumps(["file:///tmp/p1"]), "CASCADE_RUN_STATUS_IDLE", "LOCAL", None, 1, iso(now - 60)),
                )
                conn.execute(
                    "INSERT INTO conversation_summaries VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 0)",
                    ("agy-run", "Run Task", "thinking", 3, iso(now - 20), json.dumps(["file:///tmp/p2"]), "CASCADE_RUN_STATUS_RUNNING", "LOCAL", None, 0, iso(now - 60)),
                )
                conn.execute(
                    "INSERT INTO conversation_summaries VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 0)",
                    ("agy-fresh-stop", "Fresh", "done", 2, iso(now - 10), json.dumps(["file:///tmp/p3"]), "CASCADE_RUN_STATUS_RUNNING", "LOCAL", None, 0, iso(now - 30)),
                )
                conn.execute(
                    "INSERT INTO conversation_summaries VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 0)",
                    ("agy-viewed", "Viewed", "done", 2, iso(now - 20), json.dumps(["file:///tmp/p4"]), "CASCADE_RUN_STATUS_IDLE", "LOCAL", None, 0, iso(now - 30)),
                )
                conn.commit()
                conn.close()

                ann_dir = td_p / "ann"
                ann_dir.mkdir()
                (ann_dir / "agy-viewed.pbtxt").write_text(
                    f"last_user_view_time: {{\n  seconds: {int(now) + 5}\n  nanos: 0\n}}\n",
                    encoding="utf-8",
                )

                agy.AGY_DB = adb
                agy.AGY_PRESENCE = td_p / "no_pres"
                agy.AGY_ANNOTATIONS = ann_dir
                agy.AGY_CONVERSATIONS = td_p / "no_conv"

                hooks = [
                    {"agent": "agy", "session_id": "agy-bg", "status": "done", "action": "已完成", "updated_at": now - 10, "started_at": now - 60, "status_since": now - 10},
                    {"agent": "agy", "session_id": "agy-run", "status": "done", "action": "已完成", "updated_at": now - 10, "started_at": now - 60, "status_since": now - 10},
                    {"agent": "agy", "session_id": "agy-fresh-stop", "status": "done", "action": "已完成", "updated_at": now - 2, "started_at": now - 30, "status_since": now - 2},
                ]
                bundle = agy.load_agy_bundle(now, [], set(), app_running=True)
                res = engine.collect_agent_sessions(bundle, now, hooks, [], set(), {}, app_running=True)
                by_id = {s["id"]: s for s in res}

                self.assertEqual(by_id["agy:agy-bg"]["status"], "running")
                self.assertEqual(by_id["agy:agy-bg"]["action"], "后台子任务运行中")
                self.assertEqual(by_id["agy:agy-run"]["status"], "running")
                self.assertEqual(by_id["agy:agy-fresh-stop"]["status"], "done")
                self.assertNotIn("agy:agy-viewed", by_id)
        finally:
            agy.AGY_DB, agy.AGY_PRESENCE, agy.AGY_ANNOTATIONS, agy.AGY_CONVERSATIONS = orig_db, orig_pres, orig_ann, orig_conv


class TestClaudeAdapter(unittest.TestCase):
    def test_claude_transcript_states(self) -> None:
        now = time.time()
        with tempfile.TemporaryDirectory() as td:
            td_p = Path(td)

            c1 = td_p / "tool.jsonl"
            c1.write_text(
                "\n".join([
                    mk_claude_user(now - 50, "run tests"),
                    mk_claude_asst(now - 10, [{"type": "tool_use", "id": "tu1", "name": "Bash"}], stop_reason="tool_use"),
                ]) + "\n",
                encoding="utf-8",
            )
            self.assertEqual(claude.inspect_claude_jsonl(c1, now, True)[:2], ("running", "执行 Bash"))

            c2 = td_p / "silent.jsonl"
            c2.write_text(mk_claude_user(now - 90, "deep question") + "\n", encoding="utf-8")
            os.utime(c2, (now - 90, now - 90))
            self.assertEqual(claude.inspect_claude_jsonl(c2, now, True)[0], "running")

            c3 = td_p / "big_tr.jsonl"
            c3.write_text(
                "\n".join([
                    mk_claude_user(now - 100, "big output"),
                    mk_claude_asst(now - 80, [{"type": "tool_use", "id": "tu0", "name": "Read"}], stop_reason="tool_use"),
                    mk_claude_user(now - 20, [{"type": "tool_result", "tool_use_id": "tu0", "content": "x" * 25000}]),
                    mk_claude_asst(now - 5, [{"type": "tool_use", "id": "tu2", "name": "Edit"}], stop_reason="tool_use"),
                ]) + "\n",
                encoding="utf-8",
            )
            self.assertEqual(claude.inspect_claude_jsonl(c3, now, True)[:2], ("running", "执行 Edit"))

            c4 = td_p / "done.jsonl"
            c4.write_text(
                "\n".join([
                    mk_claude_user(now - 40, "hi"),
                    mk_claude_asst(now - 10, [{"type": "text", "text": "All fixed."}], stop_reason="end_turn"),
                ]) + "\n",
                encoding="utf-8",
            )
            self.assertEqual(claude.inspect_claude_jsonl(c4, now, True)[0], "done")

            c5 = td_p / "summary.jsonl"
            c5.write_text(
                "\n".join([
                    mk_claude_user(now - 40, "hi"),
                    mk_claude_asst(now - 20, [{"type": "text", "text": "Done."}], stop_reason="end_turn"),
                    json.dumps({"timestamp": iso(now - 10), "type": "system", "subtype": "stop_hook_summary"}),
                    json.dumps({"timestamp": iso(now - 9), "type": "cost-state"}),
                ]) + "\n",
                encoding="utf-8",
            )
            self.assertEqual(claude.inspect_claude_jsonl(c5, now, True)[0], "done")

            c6 = td_p / "int.jsonl"
            c6.write_text(
                "\n".join([
                    mk_claude_user(now - 40, "hi"),
                    mk_claude_user(now - 10, "[Request interrupted by user for tool use]"),
                ]) + "\n",
                encoding="utf-8",
            )
            self.assertEqual(claude.inspect_claude_jsonl(c6, now, True)[:2], ("idle", "已取消"))

    def test_claude_same_cwd_and_hook_only_deeplink(self) -> None:
        now = time.time()
        orig_cp, orig_cds = claude.CLAUDE_PROJECTS, claude.CLAUDE_DESKTOP_SESSIONS
        try:
            with tempfile.TemporaryDirectory() as td:
                td_p = Path(td)
                proj_dir = td_p / "projects" / "-tmp-proj"
                proj_dir.mkdir(parents=True)
                uuid1 = "11111111-1111-1111-1111-111111111111"
                uuid2 = "22222222-2222-2222-2222-222222222222"
                uuid3 = "33333333-3333-3333-3333-333333333333"
                tp1 = proj_dir / f"{uuid1}.jsonl"
                tp2 = proj_dir / f"{uuid2}.jsonl"
                tp1.write_text(
                    "\n".join([
                        mk_claude_user(now - 100, "task 1"),
                        mk_claude_asst(now - 2, [{"type": "tool_use", "id": "t99", "name": "Write"}], stop_reason="tool_use"),
                    ]) + "\n",
                    encoding="utf-8",
                )
                tp2.write_text(
                    "\n".join([
                        mk_claude_user(now - 50, "task 2"),
                        mk_claude_asst(now - 3, [{"type": "tool_use", "id": "t88", "name": "Read"}], stop_reason="tool_use"),
                    ]) + "\n",
                    encoding="utf-8",
                )

                desk = td_p / "desktop" / "org" / "acc"
                desk.mkdir(parents=True)
                (desk / "local_abc-123.json").write_text(
                    json.dumps({"sessionId": "local_abc-123", "cliSessionId": uuid3, "model": "claude-sonnet-4-6", "effort": "high"}),
                    encoding="utf-8",
                )

                claude.CLAUDE_PROJECTS = td_p / "projects"
                claude.CLAUDE_DESKTOP_SESSIONS = td_p / "desktop"

                hooks = [
                    {
                        "agent": "claude",
                        "session_id": uuid1,
                        "status": "done",
                        "action": "已完成",
                        "title": "task 1",
                        "cwd": "/tmp/proj",
                        "transcript_path": str(tp1),
                        "updated_at": now - 30,
                        "started_at": now - 100,
                        "status_since": now - 30,
                        "pid": 12345,
                    },
                    {
                        "agent": "claude",
                        "session_id": uuid3,
                        "status": "running",
                        "action": "正在思考",
                        "title": "desktop task",
                        "cwd": "/tmp/proj2",
                        "updated_at": now - 2,
                        "started_at": now - 20,
                        "status_since": now - 20,
                        "pid": 12345,
                    },
                ]
                bundle = claude.load_claude_bundle(now, [], app_running=True)
                res = engine.collect_agent_sessions(bundle, now, hooks, [], {12345}, {}, app_running=True)
                by_id = {s["id"]: s for s in res}

                self.assertEqual(by_id[f"claude:{uuid1}"]["status"], "running")
                self.assertEqual(by_id[f"claude:{uuid2}"]["status"], "running")
                self.assertEqual(by_id[f"claude:{uuid3}"]["deep_link"], "claude://claude.ai/epitaxy/local_abc-123")
                self.assertEqual(by_id[f"claude:{uuid3}"]["model"], "claude-sonnet-4-6")
        finally:
            claude.CLAUDE_PROJECTS, claude.CLAUDE_DESKTOP_SESSIONS = orig_cp, orig_cds

    def test_claude_desktop_frontmost_marks_active_session_read_and_persists(self) -> None:
        now = time.time()
        orig_cp = claude.CLAUDE_PROJECTS
        orig_cds = claude.CLAUDE_DESKTOP_SESSIONS
        orig_vf = claude.CLAUDE_VIEWED_FILE
        orig_front = claude.is_claude_frontmost
        try:
            with tempfile.TemporaryDirectory() as td:
                td_p = Path(td)
                desk = td_p / "desktop" / "org" / "acc"
                desk.mkdir(parents=True)
                sid_active = "aaaa1111-1111-1111-1111-111111111111"
                sid_prior = "aaaa0000-0000-0000-0000-000000000000"
                sid_bg = "bbbb2222-2222-2222-2222-222222222222"

                # Active tab: lastFocusedAt is stale (30m ago), newer than bg tab's lastFocusedAt (60m ago)
                (desk / "local_active-1.json").write_text(
                    json.dumps(
                        {
                            "sessionId": "local_active-1",
                            "cliSessionId": sid_active,
                            "priorCliSessionIds": [sid_prior],
                            "lastFocusedAt": int((now - 1800) * 1000),
                            "lastActivityAt": int((now - 60) * 1000),
                            "isArchived": False,
                        }
                    ),
                    encoding="utf-8",
                )
                # Background tab: finished more recently, but was focused earlier than active tab
                (desk / "local_bg-2.json").write_text(
                    json.dumps(
                        {
                            "sessionId": "local_bg-2",
                            "cliSessionId": sid_bg,
                            "lastFocusedAt": int((now - 3600) * 1000),
                            "lastActivityAt": int((now - 30) * 1000),
                            "isArchived": False,
                        }
                    ),
                    encoding="utf-8",
                )

                claude.CLAUDE_PROJECTS = td_p / "projects"
                claude.CLAUDE_DESKTOP_SESSIONS = td_p / "desktop"
                claude.CLAUDE_VIEWED_FILE = td_p / "claude-viewed.json"

                hooks = [
                    {
                        "agent": "claude",
                        "session_id": sid_active,
                        "status": "done",
                        "action": "已完成",
                        "cwd": "/tmp/a",
                        "updated_at": now - 60,
                        "started_at": now - 300,
                        "status_since": now - 60,
                        "pid": 12345,
                    },
                    {
                        "agent": "claude",
                        "session_id": sid_prior,
                        "status": "done",
                        "action": "旧ID已完成",
                        "cwd": "/tmp/a",
                        "updated_at": now - 90,
                        "started_at": now - 400,
                        "status_since": now - 90,
                        "pid": 12345,
                    },
                    {
                        "agent": "claude",
                        "session_id": sid_bg,
                        "status": "done",
                        "action": "后台已完成",
                        "cwd": "/tmp/b",
                        "updated_at": now - 30,
                        "started_at": now - 200,
                        "status_since": now - 30,
                        "pid": 12345,
                    },
                ]

                # 1) Claude is NOT frontmost yet: all three stay visible as done
                claude.is_claude_frontmost = lambda: False
                b1 = claude.load_claude_bundle(now, [], app_running=True, hooks=hooks)
                r1 = {s["id"] for s in engine.collect_agent_sessions(b1, now, hooks, [], {12345}, {}, app_running=True)}
                self.assertIn(f"claude:{sid_active}", r1)
                self.assertIn(f"claude:{sid_prior}", r1)
                self.assertIn(f"claude:{sid_bg}", r1)

                # 2) User switches to Claude Desktop: active tab (and its priorCliSessionId) marked read; bg tab stays unread
                claude.is_claude_frontmost = lambda: True
                b2 = claude.load_claude_bundle(now + 1, [], app_running=True, hooks=hooks)
                r2 = {s["id"] for s in engine.collect_agent_sessions(b2, now + 1, hooks, [], {12345}, {}, app_running=True)}
                self.assertNotIn(f"claude:{sid_active}", r2)
                self.assertNotIn(f"claude:{sid_prior}", r2)
                self.assertIn(f"claude:{sid_bg}", r2)

                # 3) User switches away from Claude Desktop: active tab stays read via persisted claude-viewed.json
                claude.is_claude_frontmost = lambda: False
                b3 = claude.load_claude_bundle(now + 5, [], app_running=True, hooks=hooks)
                r3 = {s["id"] for s in engine.collect_agent_sessions(b3, now + 5, hooks, [], {12345}, {}, app_running=True)}
                self.assertNotIn(f"claude:{sid_active}", r3)
                self.assertIn(f"claude:{sid_bg}", r3)

                # 4) Active tab finishes a NEW turn later (now + 20): becomes unread again
                hooks_new = [dict(h) for h in hooks]
                hooks_new[0]["updated_at"] = now + 20
                hooks_new[0]["status_since"] = now + 20
                b4 = claude.load_claude_bundle(now + 25, [], app_running=True, hooks=hooks_new)
                r4 = {s["id"] for s in engine.collect_agent_sessions(b4, now + 25, hooks_new, [], {12345}, {}, app_running=True)}
                self.assertIn(f"claude:{sid_active}", r4)
        finally:
            claude.CLAUDE_PROJECTS = orig_cp
            claude.CLAUDE_DESKTOP_SESSIONS = orig_cds
            claude.CLAUDE_VIEWED_FILE = orig_vf
            claude.is_claude_frontmost = orig_front

    def test_claude_subprocess_jsonl_marked_as_cli_subagent(self) -> None:
        now = time.time()
        orig_cp = claude.CLAUDE_PROJECTS
        orig_cds = claude.CLAUDE_DESKTOP_SESSIONS
        orig_vf = claude.CLAUDE_VIEWED_FILE
        orig_front = claude.is_claude_frontmost
        try:
            with tempfile.TemporaryDirectory() as td:
                td_p = Path(td)
                proj_dir = td_p / "projects" / "-tmp-sub"
                proj_dir.mkdir(parents=True)
                sub_sid = "cccc3333-3333-3333-3333-333333333333"
                tp = proj_dir / f"{sub_sid}.jsonl"
                tp.write_text(
                    "\n".join([
                        json.dumps({
                            "type": "derived-from",
                            "v": 1,
                            "sessionId": sub_sid,
                            "sessions": [{"type": "claude_code_session", "id": "parent-1", "via": "subprocess"}],
                        }),
                        mk_claude_user(now - 40, "subtask", cwd="/tmp/sub"),
                        mk_claude_asst(now - 5, [{"type": "text", "text": "done"}], stop_reason="end_turn", cwd="/tmp/sub"),
                    ]) + "\n",
                    encoding="utf-8",
                )
                claude.CLAUDE_PROJECTS = td_p / "projects"
                claude.CLAUDE_DESKTOP_SESSIONS = td_p / "desktop"
                claude.CLAUDE_VIEWED_FILE = td_p / "claude-viewed.json"
                claude.is_claude_frontmost = lambda: False

                bundle = claude.load_claude_bundle(now, [], app_running=True)
                res = engine.collect_agent_sessions(bundle, now, [], [], set(), {}, app_running=True)
                by_id = {s["id"]: s for s in res}
                self.assertIn(f"claude:{sub_sid}", by_id)
                self.assertTrue(by_id[f"claude:{sub_sid}"]["is_cli"])
                self.assertTrue(by_id[f"claude:{sub_sid}"]["subagent"])
        finally:
            claude.CLAUDE_PROJECTS = orig_cp
            claude.CLAUDE_DESKTOP_SESSIONS = orig_cds
            claude.CLAUDE_VIEWED_FILE = orig_vf
            claude.is_claude_frontmost = orig_front


class TestCodexAdapter(unittest.TestCase):
    def test_codex_rollout_and_bundle(self) -> None:
        now = time.time()
        orig_cdb, orig_cgs = codex.CODEX_DB, codex.CODEX_GLOBAL_STATE_DB
        try:
            with tempfile.TemporaryDirectory() as td:
                td_p = Path(td)
                lines = [mk_codex_line(now - 300, "session_meta"), mk_codex_line(now - 299, "event_msg", "task_started")]
                for i in range(60):
                    lines.append(mk_codex_line(now - 200 + i, "response_item", "reasoning", text="x" * 4000))

                p1 = td_p / "active_large.jsonl"
                p1.write_text("\n".join(lines) + "\n", encoding="utf-8")
                self.assertEqual(codex.inspect_codex_rollout(str(p1), now)[0], "running")

                p2 = td_p / "active_exec.jsonl"
                p2.write_text("\n".join(lines + [mk_codex_line(now - 5, "response_item", "custom_tool_call", call_id="c1", name="exec")]) + "\n", encoding="utf-8")
                self.assertEqual(codex.inspect_codex_rollout(str(p2), now)[:2], ("running", "执行 exec"))

                p3 = td_p / "waiting_old.jsonl"
                p3.write_text("\n".join(lines + [mk_codex_line(now - 900, "response_item", "function_call", call_id="q1", name="request_user_input")]) + "\n", encoding="utf-8")
                os.utime(p3, (now - 900, now - 900))
                self.assertEqual(codex.inspect_codex_rollout(str(p3), now)[:2], ("waiting", "等待你回答问题"))

                p4 = td_p / "done_large.jsonl"
                p4.write_text("\n".join(lines + [mk_codex_line(now - 1, "event_msg", "task_complete")]) + "\n", encoding="utf-8")
                os.utime(p4, (now - 1, now - 1))
                self.assertEqual(codex.inspect_codex_rollout(str(p4), now)[0], "done")

                p5 = td_p / "aborted.jsonl"
                p5.write_text("\n".join(lines + [mk_codex_line(now - 10, "event_msg", "turn_aborted")]) + "\n", encoding="utf-8")
                self.assertEqual(codex.inspect_codex_rollout(str(p5), now)[:2], ("idle", "已取消"))

                p6 = td_p / "brand_new.jsonl"
                p6.write_text(mk_codex_line(now - 2, "session_meta") + "\n", encoding="utf-8")
                os.utime(p6, (now - 2, now - 2))

                p7 = td_p / "stale_active.jsonl"
                p7.write_text("\n".join(lines) + "\n", encoding="utf-8")
                os.utime(p7, (now - 900, now - 900))
                self.assertEqual(codex.inspect_codex_rollout(str(p7), now)[0], "")

                p8 = td_p / "boundary.jsonl"
                head = (mk_codex_line(now - 300, "session_meta") + "\n").encode("utf-8")
                marker_line = (mk_codex_line(now - 250, "event_msg", "task_started", pad="a" * 500) + "\n").encode("utf-8")
                tail_pad = (mk_codex_line(now - 10, "response_item", "reasoning", text="z" * 100) + "\n").encode("utf-8")
                p8.write_bytes(head * 10 + marker_line + tail_pad * ((65536 - 300) // len(tail_pad)))
                self.assertEqual(codex.inspect_codex_rollout(str(p8), now)[0], "running")

                mock_db = td_p / "state.sqlite"
                conn = sqlite3.connect(mock_db)
                conn.execute(
                    """
                    CREATE TABLE threads (
                        id TEXT PRIMARY KEY, rollout_path TEXT, created_at REAL, updated_at REAL,
                        source TEXT, originator TEXT, model_provider TEXT, cwd TEXT, title TEXT,
                        git_branch TEXT, model TEXT, reasoning_effort TEXT, archived INTEGER
                    )
                    """
                )
                conn.execute(
                    "INSERT INTO threads VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 0)",
                    ("tid_done_1", str(p4), now - 300, now - 1, "vscode", "Codex Desktop", "openai", "/tmp/p", "Done", "main", "gpt-6.2-sol", "high"),
                )
                conn.execute(
                    "INSERT INTO threads VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 0)",
                    ("tid_new_1", str(p6), now - 2, now - 2, "vscode", "Codex Desktop", "openai", "/tmp/p", "New", "main", "gpt-6.2-sol", "high"),
                )
                conn.execute(
                    "INSERT INTO threads VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 0)",
                    ("tid_hook_1", str(p1), now - 300, now - 1, "vscode", "Codex Desktop", "openai", "/tmp/p", "Hook", "main", "gpt-6.2-sol", "high"),
                )
                conn.commit()
                conn.close()

                codex.CODEX_DB = mock_db
                codex.CODEX_GLOBAL_STATE_DB = td_p / "no_gs.sqlite"
                hooks = [
                    {
                        "agent": "codex",
                        "session_id": "tid_hook_1",
                        "status": "done",
                        "action": "已完成",
                        "cwd": "/tmp/p",
                        "updated_at": now - 20,
                        "started_at": now - 300,
                        "status_since": now - 20,
                        "pid": 999999,
                    }
                ]
                bundle = codex.load_codex_bundle(now, [], set(), app_running=True)
                res = engine.collect_agent_sessions(bundle, now, hooks, [], set(), {}, app_running=True)
                by_id = {s["id"]: s for s in res}
                self.assertEqual(by_id["codex:tid_done_1"]["status"], "done")
                self.assertEqual(by_id["codex:tid_new_1"]["status"], "running")
                self.assertEqual(by_id["codex:tid_hook_1"]["status"], "running")
                self.assertEqual(by_id["codex:tid_done_1"]["deep_link"], "codex://threads/tid_done_1")
        finally:
            codex.CODEX_DB, codex.CODEX_GLOBAL_STATE_DB = orig_cdb, orig_cgs


class TestDshAdapter(unittest.TestCase):
    def test_dsh_zstd_and_reconciliation(self) -> None:
        now = time.time()
        orig_dsh, orig_dv = dsh.DSH_SESSIONS, dsh.DSH_VIEWED_FILE
        try:
            with tempfile.TemporaryDirectory() as td:
                td_p = Path(td)

                z1 = td_p / "dsh1" / "session.v4.jsonl.zstd"
                write_zstd(z1, [
                    {"type": "session", "id": "dsh1", "cwd": "/tmp/d1", "createdAt": iso(now - 2000)},
                    {"type": "turn/start", "time": iso(now - 1800), "data": {}},
                    {"type": "turn/end", "time": iso(now - 1700), "data": {"reason": {"kind": "completed"}}},
                    {"type": "turn/start", "time": iso(now - 700), "data": {}},
                ])
                os.utime(z1, (now - 700, now - 700))
                zi1 = dsh.inspect_dsh_zstd(z1, now, locked=False)
                self.assertIsNotNone(zi1)
                self.assertEqual(zi1["status"], "")

                z2 = td_p / "dsh2" / "session.v4.jsonl.zstd"
                write_zstd(z2, [
                    {"type": "session", "id": "dsh2", "cwd": "/tmp/d2", "createdAt": iso(now - 100)},
                    {"type": "turn/start", "time": iso(now - 50), "data": {}},
                    {"type": "turn/end", "time": iso(now - 10), "data": {"reason": {"kind": "cancelled"}}},
                ])
                zi2 = dsh.inspect_dsh_zstd(z2, now, locked=True)
                self.assertEqual((zi2["status"], zi2["action"]), ("idle", "已取消"))

                z3 = td_p / "dsh3" / "session.v4.jsonl.zstd"
                write_zstd(z3, [
                    {"type": "session", "id": "dsh3", "cwd": "/tmp/d3", "createdAt": iso(now - 100)},
                    {"type": "turn/start", "time": iso(now - 30), "data": {}},
                    {"type": "approval/asked", "time": iso(now - 5), "data": {"id": "a1", "toolName": "bash"}},
                ])
                zi3 = dsh.inspect_dsh_zstd(z3, now, locked=True)
                self.assertEqual(zi3["status"], "waiting")
                self.assertIn("bash", zi3["action"])

                z4 = td_p / "dsh4" / "session.v4.jsonl.zstd"
                big_dsh = [
                    {"type": "session", "id": "dsh4", "cwd": "/tmp/d4", "createdAt": iso(now - 500)},
                    {"type": "turn/start", "time": iso(now - 400), "data": {}},
                ]
                for _ in range(3000):
                    big_dsh.append({"type": "assistant/message", "time": iso(now - 300), "data": {"text": "abc" * 50}})
                big_dsh.append({"type": "turn/end", "time": iso(now - 5), "data": {"reason": {"kind": "completed"}}})
                write_zstd(z4, big_dsh)
                zi4 = dsh.inspect_dsh_zstd(z4, now, locked=False)
                self.assertEqual(zi4["status"], "done")

                z5 = td_p / "sessions" / "proj" / "dsh-session-5" / "session.v4.jsonl.zstd"
                write_zstd(z5, [
                    {"type": "session", "id": "dsh-session-5", "cwd": "/tmp/d5", "createdAt": iso(now - 200)},
                    {"type": "turn/start", "time": iso(now - 150), "data": {}},
                    {"type": "turn/end", "time": iso(now - 50), "data": {"reason": {"kind": "completed"}}},
                    {"type": "turn/start", "time": iso(now - 3), "data": {}},
                    {"type": "tool/call", "time": iso(now - 2), "data": {"callId": "k1", "name": "read_file"}},
                ])
                dsh.DSH_SESSIONS = td_p / "sessions"
                dsh.DSH_VIEWED_FILE = td_p / "no_viewed.json"
                hooks = [
                    {
                        "agent": "dsh",
                        "session_id": "dsh-session-5",
                        "status": "done",
                        "action": "已完成",
                        "cwd": "/tmp/d5",
                        "updated_at": now - 40,
                        "started_at": now - 200,
                        "status_since": now - 40,
                        "pid": 999999,
                    }
                ]
                bundle = dsh.load_dsh_bundle(now, [], [], app_running=True)
                res = engine.collect_agent_sessions(bundle, now, hooks, [], set(), {}, app_running=True)
                by_id = {s["id"]: s for s in res}
                self.assertEqual(by_id["dsh:dsh-session-5"]["status"], "running")
                self.assertIn("read_file", by_id["dsh:dsh-session-5"]["action"])
                self.assertEqual(by_id["dsh:dsh-session-5"]["jump_session_id"], "dsh-session-5")

                z6 = td_p / "dsh6" / "session.v4.jsonl.zstd"
                write_zstd(z6, [
                    {"type": "session", "id": "dsh6", "cwd": "/tmp/d6", "createdAt": iso(now - 300)},
                    {"type": "request/header", "time": iso(now - 290), "data": {"header": {"config": {"model": "old-m", "reasoningEffort": "low"}}}},
                    {"type": "turn/start", "time": iso(now - 280), "data": {}},
                    {"type": "turn/end", "time": iso(now - 200), "data": {"reason": {"kind": "completed"}}},
                    {"type": "request/header", "time": iso(now - 30), "data": {"header": {"config": {"model": "new-m", "reasoningEffort": "xhigh"}}}},
                    {"type": "request/context", "time": iso(now - 29), "data": {"model": "new-m"}},
                    {"type": "turn/start", "time": iso(now - 28), "data": {}},
                    {"type": "approval/asked", "time": iso(now - 10), "data": {"callId": "call_xyz", "toolName": "bash"}},
                    {"type": "approval/decided", "time": iso(now - 5), "data": {"callId": "call_xyz", "approved": True}},
                ])
                zi6 = dsh.inspect_dsh_zstd(z6, now, locked=True)
                self.assertIsNotNone(zi6)
                self.assertEqual(zi6["model"], "new-m")
                self.assertEqual(zi6["effort"], "xhigh")
                self.assertEqual(zi6["status"], "running")
        finally:
            dsh.DSH_SESSIONS, dsh.DSH_VIEWED_FILE = orig_dsh, orig_dv


class TestEntrypointContract(unittest.TestCase):
    def test_collect_py_subprocess_schema(self) -> None:
        out = subprocess.check_output(["python3", "-B", str(AGENTS_DIR / "collect.py")], text=True, timeout=5)
        data = json.loads(out)
        self.assertIn("collected_at", data)
        self.assertIn("elapsed_ms", data)
        self.assertEqual(set(data["agents"].keys()), {"claude", "agy", "codex", "dsh"})
        required_keys = {
            "id",
            "agent",
            "status",
            "title",
            "action",
            "project",
            "cwd",
            "model",
            "effort",
            "subagent",
            "is_cli",
            "source_label",
            "started_at",
            "status_since",
            "updated_at",
            "silent_s",
            "app_name",
            "tty",
            "deep_link",
            "jump_session_id",
            "result_file",
            "meta",
        }
        for s in data["sessions"]:
            self.assertTrue(required_keys.issubset(s.keys()), f"Missing keys in {s}")


if __name__ == "__main__":
    unittest.main()
