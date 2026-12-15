"""Public fixtures use only synthetic SQLite/protobuf records."""
from contextlib import closing
import json
import sqlite3
import tempfile
import unittest
import uuid
from pathlib import Path

from knowledge_bridge.antigravity_source import _media
from knowledge_bridge.four_local_collectors import LocalCompletedCollector
from knowledge_bridge.workspace import initialize_workspace


def var(n):
    data = bytearray()
    while n > 127:
        data.append(128 | (n & 127))
        n >>= 7
    return bytes(data) + bytes([n])


def field(k, val):
    if isinstance(val, int):
        return var(k*8) + var(val)
    if isinstance(val, str):
        val = val.encode()
    return var(k*8+2) + var(len(val)) + val


def step(kind, text, mid, hidden=False, tool_call=False):
    user = kind == 14
    md = field(3, 4 if user else 2)
    body = field(2 if user else 1, text) + field(19 if user else 6, mid)
    if not user:
        body += field(4, "private thinking") + field(5, "tool arguments")
        if tool_call:
            body += field(7, b"tool-call-envelope")
    return (kind, 3, 0, field(1, kind) + field(4, 3) + field(5, md) + field(19 if user else 20, body),
            field(4, 1) if hidden else b"")


class AntigravityCollectorTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.context = initialize_workspace(self.root / "workspace")
        self.base = self.root / ".gemini/antigravity"
        self.directory = self.base / "conversations"
        self.directory.mkdir(parents=True)
        self.index = self.base / "conversation_summaries.db"
        with closing(sqlite3.connect(self.index)) as db, db:
            db.execute("create table conversation_summaries(conversation_id,title,last_modified_time)")
        self.ad = LocalCompletedCollector("antigravity", self.context, source_root=self.root)

    def fixture(self, rows):
        sid = str(uuid.uuid4())
        path = self.directory / (sid + ".db")
        with closing(sqlite3.connect(self.index)) as db, db:
            db.execute("insert into conversation_summaries values (?,?,?)", (sid, "test", 1))
        with closing(sqlite3.connect(path)) as db, db:
            db.execute("create table trajectory_meta(cascade_id)")
            db.execute("insert into trajectory_meta values (?)", (sid,))
            db.execute("create table steps(idx integer primary key,step_type,status,step_format,step_payload,render_info)")
            db.executemany("insert into steps values (?,?,?,?,?,?)", [(i, *r) for i, r in enumerate(rows)])
        db.close()
        return sid, path

    def enable(self, policy="all", ids=()):
        self.ad.configure(policy, ids, owner_confirmed=True)

    def test_visible_steps_preserve_code_and_divert_intermediate_progress_but_not_tools(self):
        from knowledge_bridge.visible_conversations import conversation, list_conversations

        sid, path = self.fixture([step(14, "保留 `<tool>` 和代码", "u"), step(15, "Checking.", "a1"),
                           (132, 3, 0, b"command output", b""), step(15, "hidden", "x", True),
                           step(15, "\n```py\nprint(1)\n```\n", "a2"), step(14, "unanswered", "u2")])
        self.assertEqual(0, self.ad.sync()["saved_this_sync"])
        before = path.read_bytes()
        self.enable()
        status = self.ad.sync()
        self.assertEqual(3, status["saved_this_sync"], status["sessions"])
        self.assertEqual(0, self.ad.sync()["saved_this_sync"])
        rows = [json.loads(line) for p in self.context.raw_message_store.glob("*.jsonl")
                for line in p.read_text("utf8").splitlines()]
        self.assertEqual(["保留 `<tool>` 和代码", "\n```py\nprint(1)\n```\n", "unanswered"],
                         [r["original_text"] for r in rows])
        self.assertEqual(before, path.read_bytes())

        listed = list_conversations("antigravity", self.context)["sessions"]
        self.assertEqual([(sid, 3, 1)], [(r["session_id"], r["saved_messages"], r["visible_progress"]) for r in listed])
        detail = conversation("antigravity", sid, self.context)
        self.assertEqual(
            [("user", "保留 `<tool>` 和代码"), ("assistant_progress", "Checking."),
             ("assistant", "\n```py\nprint(1)\n```\n"), ("user", "unanswered")],
            [(m["role"], m["text"]) for m in detail["messages"]],
        )

        with closing(sqlite3.connect(path)) as db, db:
            db.execute("update steps set step_payload=? where idx=0", (step(14, "edited", "u")[3],))
        db.close()
        self.assertIsNotNone(self.ad.sync()["sessions"][sid]["last_error"])
        self.assertEqual(3, self.ad.status()["history"]["archived_messages"])
        with closing(sqlite3.connect(path)) as db, db:
            db.execute("delete from steps where idx=1")
            db.execute("insert into steps values (?,?,?,?,?,?)", (6, *step(15, "new answer", "a3")))
        update = self.ad.sync()
        self.assertEqual(1, update["saved_this_sync"])
        self.assertIsNotNone(update["sessions"][sid]["last_error"])
        self.assertEqual(0, self.ad.sync()["saved_this_sync"])
        self.assertEqual(4, self.ad.status()["history"]["archived_messages"])

    def test_wal_blocks_only_affected_session_and_retries_without_touching_source(self):
        sid, path = self.fixture([step(14, "one", "u")])
        self.fixture([step(14, "two", "v")])
        self.enable()
        wal = Path(str(path) + "-wal")
        wal.write_bytes(b"uncommitted")
        first = self.ad.sync()
        self.assertEqual(1, first["saved_this_sync"])
        self.assertIsNotNone(first["sessions"][sid]["last_error"])
        self.assertIsNone(first["last_sync_at"])
        self.assertEqual(b"uncommitted", wal.read_bytes())
        wal.unlink()
        self.assertEqual(1, self.ad.sync()["saved_this_sync"])
        self.assertEqual(2, self.ad.status()["history"]["archived_messages"])

    def test_live_hot_wal_reads_via_workspace_cache_without_touching_source(self):
        from unittest.mock import patch
        from knowledge_bridge import antigravity_source

        sid = str(uuid.uuid4())
        path = self.directory / (sid + ".db")
        idx_writer = sqlite3.connect(self.index)
        self.addCleanup(idx_writer.close)
        idx_writer.execute("PRAGMA journal_mode=WAL")
        idx_writer.execute("PRAGMA wal_autocheckpoint=0")
        idx_writer.execute("insert into conversation_summaries values (?,?,?)", (sid, "hot-wal-chat", 2))
        idx_writer.commit()

        conv_writer = sqlite3.connect(path)
        self.addCleanup(conv_writer.close)
        conv_writer.execute("PRAGMA journal_mode=WAL")
        conv_writer.execute("PRAGMA wal_autocheckpoint=0")
        conv_writer.execute("create table trajectory_meta(cascade_id)")
        conv_writer.execute("insert into trajectory_meta values (?)", (sid,))
        conv_writer.execute("create table steps(idx integer primary key,step_type,status,step_format,step_payload,render_info)")
        conv_writer.executemany(
            "insert into steps values (?,?,?,?,?,?)",
            [(0, *step(14, "hot wal question", "hw-u")), (1, *step(15, "hot wal answer", "hw-a"))],
        )
        conv_writer.commit()

        def snap_dir(folder):
            return {p.name: p.read_bytes() for p in sorted(folder.iterdir()) if p.is_file()}

        before_base = snap_dir(self.base)
        before_convs = snap_dir(self.directory)
        self.assertTrue(Path(str(path) + "-wal").stat().st_size > 0)
        self.assertTrue(Path(str(self.index) + "-wal").stat().st_size > 0)

        seen_temp_dirs = []
        copied_sources = []
        real_mkdtemp = antigravity_source.tempfile.mkdtemp
        real_copyfile = antigravity_source.shutil.copyfile

        def spy_mkdtemp(*args, **kwargs):
            seen_temp_dirs.append(Path(kwargs["dir"]).resolve())
            return real_mkdtemp(*args, **kwargs)

        def spy_copyfile(src, dst, *args, **kwargs):
            copied_sources.append(Path(src).name)
            return real_copyfile(src, dst, *args, **kwargs)

        with patch.object(antigravity_source.tempfile, "mkdtemp", side_effect=spy_mkdtemp), \
             patch.object(antigravity_source.shutil, "copyfile", side_effect=spy_copyfile):
            self.enable()
            res = self.ad.sync()

        self.assertEqual(2, res["saved_this_sync"], res)
        self.assertIsNone(res["last_error"])
        self.assertTrue(seen_temp_dirs)
        self.assertIn(path.name, copied_sources)
        expected_parent = (self.context.cache / "antigravity-wal").resolve()
        self.assertTrue(all(d == expected_parent for d in seen_temp_dirs))
        self.assertEqual([], list(expected_parent.iterdir()))
        self.assertEqual(before_base, snap_dir(self.base))
        self.assertEqual(before_convs, snap_dir(self.directory))

        # Second sync on unchanged hot WAL must not re-copy the conversation .db.
        copied_sources.clear()
        with patch.object(antigravity_source.tempfile, "mkdtemp", side_effect=spy_mkdtemp), \
             patch.object(antigravity_source.shutil, "copyfile", side_effect=spy_copyfile):
            res2 = self.ad.sync()
        self.assertEqual(0, res2["saved_this_sync"])
        self.assertNotIn(path.name, copied_sources)
        self.assertNotIn(path.name + "-wal", copied_sources)
        self.assertEqual([], list(expected_parent.iterdir()))

    def test_subagent_unregistered_db_and_invalid_filename_are_filtered_safely(self):
        self.index.unlink()
        main_sid = str(uuid.uuid4())
        sub_sid = str(uuid.uuid4())
        unreg_sid = str(uuid.uuid4())
        with closing(sqlite3.connect(self.index)) as db, db:
            db.execute(
                "create table conversation_summaries("
                "conversation_id,title,last_modified_time,"
                "parent_conversation_id,nesting_depth,agent_name,status,not_fully_idle)"
            )
            db.execute(
                "insert into conversation_summaries values (?,?,?,?,?,?,?,?)",
                (main_sid, "真实主对话", 10, "", 0, "", "CASCADE_RUN_STATUS_IDLE", 0),
            )
            db.execute(
                "insert into conversation_summaries values (?,?,?,?,?,?,?,?)",
                (sub_sid, "", 11, main_sid, 1, "research", "CASCADE_RUN_STATUS_IDLE", 0),
            )
            db.execute(
                "insert into conversation_summaries values (?,?,?,?,?,?,?,?)",
                ("not-a-uuid-row", "bad", 12, "", 0, "", "CASCADE_RUN_STATUS_IDLE", 0),
            )
        for sid, text in ((main_sid, "main hello"), (sub_sid, "subagent internal"), (unreg_sid, "unregistered")):
            p = self.directory / (sid + ".db")
            with closing(sqlite3.connect(p)) as db, db:
                db.execute("create table trajectory_meta(cascade_id)")
                db.execute("insert into trajectory_meta values (?)", (sid,))
                db.execute("create table steps(idx integer primary key,step_type,status,step_format,step_payload,render_info)")
                db.execute("insert into steps values (?,?,?,?,?,?)", (0, *step(14, text, "m-" + sid[:8])))
        (self.directory / "not-a-uuid-file.db").write_bytes(b"noise")

        discovered = self.ad.discover()
        self.assertEqual([main_sid], [item["session_id"] for item in discovered])
        self.assertEqual("真实主对话", discovered[0]["title"])
        kinds = {d["kind"] for d in self.ad.status()["discovery_diagnostics"]}
        self.assertTrue({"subagent_excluded", "invalid_session_id", "unregistered_db_skipped", "invalid_filename"} <= kinds)

    def test_running_turn_holds_progress_then_promotes_on_idle_without_next_user_turn(self):
        from knowledge_bridge.visible_conversations import conversation, list_conversations

        self.index.unlink()
        sid = str(uuid.uuid4())
        path = self.directory / (sid + ".db")
        with closing(sqlite3.connect(self.index)) as db, db:
            db.execute(
                "create table conversation_summaries("
                "conversation_id,title,last_modified_time,"
                "parent_conversation_id,nesting_depth,agent_name,status,not_fully_idle)"
            )
            db.execute(
                "insert into conversation_summaries values (?,?,?,?,?,?,?,?)",
                (sid, "运行中会话", 10, "", 0, "", "CASCADE_RUN_STATUS_RUNNING", 1),
            )
        with closing(sqlite3.connect(path)) as db, db:
            db.execute("create table trajectory_meta(cascade_id)")
            db.execute("insert into trajectory_meta values (?)", (sid,))
            db.execute("create table steps(idx integer primary key,step_type,status,step_format,step_payload,render_info)")
            db.executemany(
                "insert into steps values (?,?,?,?,?,?)",
                [
                    (0, *step(14, "请帮我查一下", "u1")),
                    (1, *step(15, "正在调用工具...", "a1", tool_call=True)),
                    (2, *step(15, "暂定答复正文", "a2")),
                ],
            )
        self.enable()
        first = self.ad.sync()
        # Only user message enters main archive while running; both assistant bubbles stay in visible-progress.
        self.assertEqual(1, first["saved_this_sync"])
        self.assertEqual(1, first["sessions"][sid]["pending_turns"])
        listed = list_conversations("antigravity", self.context)["sessions"]
        self.assertEqual([(sid, 1, 2)], [(r["session_id"], r["saved_messages"], r["visible_progress"]) for r in listed])

        # Once status switches to IDLE, final bubble promotes immediately without waiting for another user turn.
        with closing(sqlite3.connect(self.index)) as db, db:
            db.execute(
                "update conversation_summaries set status='CASCADE_RUN_STATUS_IDLE', not_fully_idle=0 where conversation_id=?",
                (sid,),
            )
        second = self.ad.sync()
        self.assertEqual(1, second["saved_this_sync"])
        self.assertEqual(0, second["sessions"][sid]["pending_turns"])
        rows = [json.loads(line) for p in self.context.raw_message_store.glob("*.jsonl")
                for line in p.read_text("utf8").splitlines()]
        self.assertEqual(["请帮我查一下", "暂定答复正文"], [r["original_text"] for r in rows])
        # Promoted bubble is deduplicated in visible_conversations; only the tool-calling bubble remains progress.
        detail = conversation("antigravity", sid, self.context)
        self.assertEqual(1, detail["visible_progress"])
        self.assertEqual(
            [("user", "请帮我查一下"), ("assistant_progress", "正在调用工具..."), ("assistant", "暂定答复正文")],
            [(m["role"], m["text"]) for m in detail["messages"]],
        )

    def test_failed_tool_step_before_final_answer_in_idle_session_promotes_and_short_circuits(self):
        from unittest.mock import patch
        from knowledge_bridge import antigravity_source

        self.index.unlink()
        sid = str(uuid.uuid4())
        path = self.directory / (sid + ".db")
        with closing(sqlite3.connect(self.index)) as db, db:
            db.execute(
                "create table conversation_summaries("
                "conversation_id,title,last_modified_time,"
                "parent_conversation_id,nesting_depth,agent_name,status,not_fully_idle)"
            )
            db.execute(
                "insert into conversation_summaries values (?,?,?,?,?,?,?,?)",
                (sid, "含失败工具步会话", 10, "", 0, "", "CASCADE_RUN_STATUS_IDLE", 0),
            )
        with closing(sqlite3.connect(path)) as db, db:
            db.execute("create table trajectory_meta(cascade_id)")
            db.execute("insert into trajectory_meta values (?)", (sid,))
            db.execute("create table steps(idx integer primary key,step_type,status,step_format,step_payload,render_info)")
            db.executemany(
                "insert into steps values (?,?,?,?,?,?)",
                [
                    (0, *step(14, "帮我跑个命令", "u1")),
                    (1, *step(15, "准备执行命令", "a1", tool_call=True)),
                    (2, 132, 4, 0, b"failed tool", b""),  # status=4 failed/cancelled tool step
                    (3, *step(15, "命令执行失败，建议改用方案 B。", "a2")),
                ],
            )
        self.enable()
        first = self.ad.sync()
        self.assertEqual(2, first["saved_this_sync"], first)
        self.assertIsNone(first["last_error"])
        self.assertEqual(0, first["sessions"][sid]["pending_turns"])
        rows = [json.loads(line) for p in self.context.raw_message_store.glob("*.jsonl")
                for line in p.read_text("utf8").splitlines()]
        self.assertEqual(["帮我跑个命令", "命令执行失败，建议改用方案 B。"], [r["original_text"] for r in rows])

        # Subsequent sync must short-circuit without re-opening the conversation DB.
        with patch.object(antigravity_source, "messages_with_progress", wraps=antigravity_source.messages_with_progress) as spy_msg:
            second = self.ad.sync()
            self.assertEqual(0, second["saved_this_sync"])
            self.assertEqual(0, spy_msg.call_count)

    def test_legacy_1228_upgrade_and_idle_to_running_transition_produce_zero_false_fork_or_missing_errors(self):
        import hashlib
        from knowledge_bridge.durable_state import write_object

        self.index.unlink()
        main_sid = str(uuid.uuid4())
        sub_sid = str(uuid.uuid4())
        main_path = self.directory / (main_sid + ".db")
        sub_path = self.directory / (sub_sid + ".db")
        with closing(sqlite3.connect(self.index)) as db, db:
            db.execute(
                "create table conversation_summaries("
                "conversation_id,title,last_modified_time,"
                "parent_conversation_id,nesting_depth,agent_name,status,not_fully_idle)"
            )
            db.execute(
                "insert into conversation_summaries values (?,?,?,?,?,?,?,?)",
                (main_sid, "升级主会话", 10, "", 0, "", "CASCADE_RUN_STATUS_IDLE", 0),
            )
            db.execute(
                "insert into conversation_summaries values (?,?,?,?,?,?,?,?)",
                (sub_sid, "", 11, main_sid, 1, "research", "CASCADE_RUN_STATUS_IDLE", 0),
            )
        with closing(sqlite3.connect(main_path)) as db, db:
            db.execute("create table trajectory_meta(cascade_id)")
            db.execute("insert into trajectory_meta values (?)", (main_sid,))
            db.execute("create table steps(idx integer primary key,step_type,status,step_format,step_payload,render_info)")
            db.executemany(
                "insert into steps values (?,?,?,?,?,?)",
                [
                    (0, *step(14, "旧问题", "u-old")),
                    (1, *step(15, "旧中间气泡", "a-mid")),
                    (2, 132, 3, 0, b"tool", b""),
                    (3, *step(15, "旧终答", "a-final")),
                ],
            )
        with closing(sqlite3.connect(sub_path)) as db, db:
            db.execute("create table trajectory_meta(cascade_id)")
            db.execute("insert into trajectory_meta values (?)", (sub_sid,))
            db.execute("create table steps(idx integer primary key,step_type,status,step_format,step_payload,render_info)")
            db.execute("insert into steps values (?,?,?,?,?,?)", (0, *step(14, "sub prompt", "u-sub")))

        # Simulate a 1.2.28 state file where both the intermediate bubble AND the subagent session were archived.
        u_id = "user:" + hashlib.sha256(b"u-old").hexdigest()
        mid_id = "assistant:" + hashlib.sha256(b"a-mid").hexdigest()
        fin_id = "assistant:" + hashlib.sha256(b"a-final").hexdigest()
        write_object(self.ad.state_path, {
            "policy": "all",
            "resume_policy": "all",
            "selected_session_ids": [],
            "selected_sources": {},
            "sessions": {
                main_sid: {
                    "message_hashes": {
                        u_id: hashlib.sha256("旧问题".encode()).hexdigest(),
                        mid_id: hashlib.sha256("旧中间气泡".encode()).hexdigest(),
                        fin_id: hashlib.sha256("旧终答".encode()).hexdigest(),
                    },
                    "saved_messages": 3,
                },
                sub_sid: {
                    "message_hashes": {},
                    "saved_messages": 1,
                },
            },
            "last_sync_at": "2026-12-01T00:00:00+00:00",
            "last_error": None,
        })

        upgraded = self.ad.sync()
        self.assertIsNone(upgraded["last_error"], upgraded)
        self.assertIsNone(upgraded["sessions"][main_sid]["last_error"])

        # Now simulate live IDLE -> RUNNING flip BEFORE the next user step hits the .db file:
        # old final answer temporarily moves into progress with identical digest -> zero false fork error!
        with closing(sqlite3.connect(self.index)) as db, db:
            db.execute(
                "update conversation_summaries set status='CASCADE_RUN_STATUS_RUNNING', not_fully_idle=1 where conversation_id=?",
                (main_sid,),
            )
        transition = self.ad.sync()
        self.assertIsNone(transition["last_error"], transition)
        self.assertIsNone(transition["sessions"][main_sid]["last_error"])

    def test_external_media_is_reference_only(self):
        outside = self.root / "other.jpg"
        outside.write_bytes(b"outside")
        a = _media(field(5, str(outside)), self.directory, 0)
        self.assertIsNone(a.local_path)
        self.assertIsNone(a.inline_data)
