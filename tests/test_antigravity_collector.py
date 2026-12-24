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


def step(kind, text, mid, hidden=False, tool_call=False, media=(), scope_items=()):
    user = kind == 14
    md = field(3, 4 if user else 2)
    body = field(2 if user else 1, text) + field(19 if user else 6, mid)
    if user:
        for sc in scope_items:
            body += field(3, sc)
        for item in media:
            body += field(9, item)
    else:
        body += field(4, "private thinking") + field(5, "tool arguments")
        if tool_call:
            body += field(7, b"tool-call-envelope")
    return (kind, 3, 0, field(1, kind) + field(4, 3) + field(5, md) + field(19 if user else 20, body),
            field(4, 1) if hidden else b"")


def scope_file_item(uri: str) -> bytes:
    """Synthetic CortexStepUserInput field 3 (TextOrScopeItem -> 3.2.1.5 file URI)."""
    return field(2, field(1, field(5, uri)))


def scope_dir_item(uri: str) -> bytes:
    """Synthetic CortexStepUserInput field 3 (TextOrScopeItem -> 3.2.2.5 dir URI)."""
    return field(2, field(2, field(5, uri)))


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

    def test_external_media_allows_regular_file_fixes_types_and_blocks_unc_or_malformed_uri(self):
        import os
        from unittest.mock import patch
        from urllib.parse import quote

        # 1. WO-004b new contract: regular external local file resolves un-dereferenced local_path for ArchiveStore guardrails.
        outside = self.root / "other.jpg"
        outside.write_bytes(b"\xff\xd8\xff\xe0synthetic-jpg")
        # Include field 4 (.png display name) and field 6 (thumbnail bytes): must preserve .jpg suffix & NEVER read field 6 as inline_data!
        raw_img = field(1, "image/png") + field(2, b"") + field(4, "uploaded.png") + field(5, str(outside)) + field(6, b"\xff\xd8\xffTHUMB")
        a = _media(raw_img, self.directory, 0)
        self.assertEqual(outside, a.local_path)
        self.assertIsNone(a.inline_data)
        self.assertEqual("other.jpg", a.original_name)
        self.assertEqual("image", a.media_type)
        self.assertIsNone(a.policy_status)

        # 2. Non-image Media (PDF / DOCX / inline PDF) must NOT be hardcoded as media_type="image" or ".png"
        pdf_path = self.root / "中文 报告.pdf"
        pdf_path.write_bytes(b"%PDF-1.7 synthetic")
        pdf_uri = "FILE://localhost/" + quote(str(pdf_path.resolve()).replace("\\", "/"), safe="/:")
        m_pdf = _media(field(1, "application/pdf") + field(2, b"") + field(4, "中文 报告.pdf") + field(5, pdf_uri) + field(9, "中文 报告.pdf"), self.directory, 1)
        self.assertEqual(pdf_path.resolve(), m_pdf.local_path)
        self.assertEqual("document", m_pdf.media_type)
        self.assertEqual("application/pdf", m_pdf.mime_type)
        self.assertEqual("中文 报告.pdf", m_pdf.original_name)

        inline_pdf = _media(field(1, "application/pdf") + field(2, b"%PDF-inline"), self.directory, 2)
        self.assertEqual("document", inline_pdf.media_type)
        self.assertEqual("document.pdf", inline_pdf.original_name)
        self.assertEqual(b"%PDF-inline", inline_pdf.inline_data)

        # 3. UNC / mixed-slash / encoded file:// / NT device / malformed IPv6 file:// blocked BEFORE any syscalls & without crashing
        evil_uris = (
            r"\\evil-host\share\leak.pdf",
            "//evil-host/share/leak.pdf",
            r"\/evil-host\share\leak.pdf",
            r"/\evil-host\share\leak.pdf",
            r"\\?\UNC\evil-host\share\leak.pdf",
            r"\\.\PhysicalDrive0",
            "file://evil-host/share/leak.pdf",
            "file:///%5c%5cevil-host/share/leak.pdf",
            "FILE://localhost/%5cevil/share/leak.pdf",
            "file://[invalid/share/a.txt",
            "file://[invalid/share/a.txt]",
        )
        with patch.object(os, "lstat", side_effect=AssertionError("blocked URI must not call lstat")), \
             patch.object(os.path, "realpath", side_effect=AssertionError("blocked URI must not call realpath")), \
             patch.object(Path, "resolve", side_effect=AssertionError("blocked URI must not call resolve")):
            for sample in evil_uris:
                att = _media(field(5, sample), self.directory, 0)
                self.assertIsNone(att.local_path, sample)
                self.assertEqual("skipped_policy", att.policy_status, sample)
                self.assertEqual("unc_network_path_blocked", att.policy_reason, sample)

    def test_deterministic_conflict_pending_legacy_heartbeat_attachment_skip_and_rmtree_retry(self):
        from datetime import datetime, timedelta, timezone
        from unittest.mock import patch
        from knowledge_bridge import antigravity_source
        from knowledge_bridge.archive_store import ArchiveStore
        from knowledge_bridge.durable_state import read_object, write_object

        # 1. Session with image attachment + running pending turn (status=RUNNING, not_fully_idle=1)
        media_blob = field(1, "image/png") + field(2, b"\x89PNG\r\n\x1a\nfictional-png") + field(9, "shot.png")
        s_img = step(14, "看图", "u-img", media=[media_blob])
        sid, path = self.fixture([
            s_img,
            step(15, "收到图片", "a-img"),
            step(14, "等待回复中", "u-pending"),
            step(15, "正在调用工具...", "a-prog", tool_call=True),
        ])
        with closing(sqlite3.connect(self.index)) as db, db:
            db.execute("alter table conversation_summaries add column status text default 'CASCADE_RUN_STATUS_IDLE'")
            db.execute("alter table conversation_summaries add column not_fully_idle int default 0")
            db.execute(
                "update conversation_summaries set status='CASCADE_RUN_STATUS_RUNNING', not_fully_idle=1 where conversation_id=?",
                (sid,),
            )
        self.enable()
        first = self.ad.sync()
        self.assertEqual(3, first["saved_this_sync"])
        self.assertEqual(1, first["sessions"][sid]["pending_turns"])
        self.assertEqual(1, first["sessions"][sid]["attachment_available"])
        self.assertEqual(0, first["sessions"][sid]["attachment_missing"])

        # 2. Pending turn with unchanged disk/summary MUST short-circuit (0 messages_with_progress calls)
        with patch.object(antigravity_source, "messages_with_progress", wraps=antigravity_source.messages_with_progress) as spy_mwp:
            res_pending_sc = self.ad.sync()
            self.assertEqual(0, res_pending_sc["saved_this_sync"])
            self.assertEqual(0, spy_mwp.call_count)

        # 3. Finish turn & append a new message: already-archived image message MUST NOT be re-passed to append_normalized_message
        with closing(sqlite3.connect(self.index)) as db, db:
            db.execute(
                "update conversation_summaries set status='CASCADE_RUN_STATUS_IDLE', not_fully_idle=0 where conversation_id=?",
                (sid,),
            )
        with closing(sqlite3.connect(path)) as db, db:
            db.execute("insert into steps values (?,?,?,?,?,?)", (4, *step(15, "新回复内容", "a-new")))
        orig_append = ArchiveStore.append_normalized_message
        seen_mids = []
        def _spy_append(store_self, session_key, message, *args, **kwargs):
            seen_mids.append(message.message_id)
            return orig_append(store_self, session_key, message, *args, **kwargs)
        with patch.object(ArchiveStore, "append_normalized_message", _spy_append):
            res_new = self.ad.sync()
        self.assertEqual(1, res_new["saved_this_sync"])
        self.assertEqual(1, len(seen_mids))
        self.assertEqual(1, res_new["sessions"][sid]["attachment_available"])
        self.assertEqual(0, res_new["sessions"][sid]["attachment_missing"])

        # 4. Edit old step -> deterministic_conflict: next unchanged polls short-circuit AND refresh 30s heartbeat
        with closing(sqlite3.connect(path)) as db, db:
            db.execute("update steps set step_payload=? where idx=1", (step(15, "被改写的回复", "a-img")[3],))
        conflict_res = self.ad.sync()
        self.assertEqual("deterministic_conflict", read_object(self.ad.state_path)["sessions"][sid]["last_error_kind"])
        self.assertIsNotNone(conflict_res["sessions"][sid]["last_error"])
        self.assertIsNotNone(conflict_res["last_error"])
        self.assertIsNotNone(conflict_res["last_sync_at"])

        # Backdate last_sync_at > 30s -> unchanged sync must STILL do 0 reads AND refresh heartbeat so live != stale
        stale_ts = (datetime.now(timezone.utc) - timedelta(seconds=95)).isoformat()
        st = read_object(self.ad.state_path)
        st["last_sync_at"] = stale_ts
        write_object(self.ad.state_path, st)

        with patch.object(antigravity_source, "messages_with_progress", wraps=antigravity_source.messages_with_progress) as spy_sc:
            hb_res = self.ad.sync()
            self.assertEqual(0, spy_sc.call_count)
            self.assertIsNotNone(hb_res["last_error"])
            self.assertNotEqual(stale_ts, hb_res["last_sync_at"])
            refreshed = datetime.fromisoformat(hb_res["last_sync_at"].replace("Z", "+00:00"))
            self.assertLess((datetime.now(timezone.utc) - refreshed).total_seconds(), 15)

        # 5. Legacy state (last_error present, last_error_kind missing) MUST rescan once to classify
        st_legacy = read_object(self.ad.state_path)
        st_legacy["sessions"][sid].pop("last_error_kind", None)
        write_object(self.ad.state_path, st_legacy)
        with patch.object(antigravity_source, "messages_with_progress", wraps=antigravity_source.messages_with_progress) as spy_legacy:
            self.ad.sync()
            self.assertEqual(1, spy_legacy.call_count)
            self.assertEqual("deterministic_conflict", read_object(self.ad.state_path)["sessions"][sid]["last_error_kind"])

        # 6. Hot-WAL snapshot temp cleanup AV PermissionError MUST retry and NOT clobber read results
        wal_sid = str(uuid.uuid4())
        wal_path = self.directory / (wal_sid + ".db")
        writer = sqlite3.connect(wal_path)
        self.addCleanup(writer.close)
        writer.execute("PRAGMA journal_mode=WAL")
        writer.execute("PRAGMA wal_autocheckpoint=0")
        writer.execute("create table steps (idx int, step_type int, status int, step_format int, step_payload blob, created_at text)")
        writer.execute("insert into steps values (?,?,?,?,?,?)", (0, *step(14, "热WAL成功读出", "u-wal")))
        writer.commit()
        rmtree_calls = []
        def _flaky_rmtree(target, *args, **kwargs):
            rmtree_calls.append(target)
            raise PermissionError("simulated AV lock")
        with patch.object(antigravity_source.shutil, "rmtree", side_effect=_flaky_rmtree), \
             patch.object(antigravity_source.time, "sleep"):
            with antigravity_source.snapshot(wal_path, cache_root=self.context.cache) as snap_db:
                cnt = snap_db.execute("select count(*) from steps").fetchone()[0]
        self.assertEqual(1, cnt)
        self.assertEqual(3, len(rmtree_calls))

    def test_cleanup_tmpdir_safe_when_stderr_none_or_closed_and_attachment_skip_matches_ref(self):
        import io
        import sys
        from unittest.mock import patch
        from knowledge_bridge import antigravity_source
        from knowledge_bridge.archive_store import ArchiveStore
        from knowledge_bridge.durable_state import read_object

        # P1 #2a: sys.stderr is None MUST NOT fall back to sys.stdout
        dummy_dir = self.root / "locked_tmp"
        dummy_dir.mkdir()
        stdout_buf = io.StringIO()
        with patch.object(sys, "stderr", None), \
             patch.object(sys, "stdout", stdout_buf), \
             patch.object(antigravity_source.shutil, "rmtree", side_effect=PermissionError("locked")), \
             patch.object(antigravity_source.time, "sleep"):
            ok = antigravity_source._cleanup_tmpdir(dummy_dir, delays=(0.01,))
        self.assertFalse(ok)
        self.assertEqual("", stdout_buf.getvalue())

        # P1 #2b: closed sys.stderr inside snapshot() finally MUST NOT raise or clobber read results
        wal_sid = str(uuid.uuid4())
        wal_path = self.directory / (wal_sid + ".db")
        writer = sqlite3.connect(wal_path)
        self.addCleanup(writer.close)
        writer.execute("PRAGMA journal_mode=WAL")
        writer.execute("PRAGMA wal_autocheckpoint=0")
        writer.execute("create table steps (idx int, step_type int, status int, step_format int, step_payload blob, created_at text)")
        writer.execute("insert into steps values (?,?,?,?,?,?)", (0, *step(14, "关闭stderr仍成功读出", "u-closed-stderr")))
        writer.commit()
        closed_stderr = io.StringIO()
        closed_stderr.close()
        with patch.object(sys, "stderr", closed_stderr), \
             patch.object(antigravity_source.shutil, "rmtree", side_effect=PermissionError("av-lock")), \
             patch.object(antigravity_source.time, "sleep"):
            with antigravity_source.snapshot(wal_path, cache_root=self.context.cache) as snap_db:
                cnt = snap_db.execute("select count(*) from steps").fetchone()[0]
        self.assertEqual(1, cnt)

        # P2 #5: Pure-image / same-text attachment replacement MUST NOT be skipped by count equality
        media_a = field(1, "image/png") + field(2, b"\x89PNG\r\n\x1a\nimage-alpha") + field(9, "a.png")
        media_b = field(1, "image/png") + field(2, b"\x89PNG\r\n\x1a\nimage-beta-replaced") + field(9, "b.png")
        sid, path = self.fixture([
            step(14, "", "u-pure-img", media=[media_a]),
            step(15, "已收到图A", "a-1"),
        ])
        self.enable()
        first = self.ad.sync()
        self.assertEqual(2, first["saved_this_sync"])
        skey = read_object(self.ad.state_path)["sessions"][sid]["session_key"]
        store = ArchiveStore(self.context, recover=False)
        refs_before = {row["source_reference"] for row in store.attachment_status(skey)}
        self.assertEqual(1, len(refs_before))

        # Replace attachment in the same pure-image message (same message_id, same empty text, count still 1)
        with closing(sqlite3.connect(path)) as db, db:
            db.execute("update steps set step_payload=? where idx=0", (step(14, "", "u-pure-img", media=[media_b])[3],))
        orig_append = ArchiveStore.append_normalized_message
        appended_mids = []
        def _spy_append(store_self, session_key, message, *args, **kwargs):
            appended_mids.append(message.message_id)
            return orig_append(store_self, session_key, message, *args, **kwargs)
        with patch.object(ArchiveStore, "append_normalized_message", _spy_append):
            second = self.ad.sync()
        self.assertEqual(1, len(appended_mids))
        self.assertEqual(1, second["sessions"][sid]["attachment_available"])
        refs_after = {row["source_reference"] for row in store.attachment_status(skey)}
        self.assertEqual(2, len(refs_after))
        self.assertTrue(refs_after - refs_before)

        # If ledger row has missing=True (even without status='missing'), MUST NOT skip
        with closing(sqlite3.connect(path)) as db, db:
            db.execute("insert into steps values (?,?,?,?,?,?)", (2, *step(15, "追加一条触发重扫", "a-2")))
        fake_missing = [
            {**row, "missing": True, "status": "available"}
            for row in store.attachment_status(skey)
        ]
        appended_mids.clear()
        with patch.object(ArchiveStore, "attachment_status", return_value=fake_missing), \
             patch.object(ArchiveStore, "append_normalized_message", _spy_append):
            self.ad.sync()
        self.assertEqual(2, len(appended_mids))

    def test_wo004b_at_file_dir_pdf_dedup_guardrails_cold_queue_and_source_deletion(self):
        import hashlib
        import os
        from unittest.mock import patch
        from urllib.parse import quote
        from knowledge_bridge import antigravity_source, attachment_policy
        from knowledge_bridge.archive_store import ArchiveStore

        ext_dir = self.root / "中文 外部目录"
        ext_dir.mkdir(parents=True)
        pdf_file = ext_dir / "设计 文档.pdf"
        pdf_bytes = b"%PDF-1.7-synthetic-external-pdf-body"
        pdf_file.write_bytes(pdf_bytes)
        pdf_sha = hashlib.sha256(pdf_bytes).hexdigest()

        md_file = ext_dir / "notes.md"
        md_bytes = b"# Synthetic Notes\nhello"
        md_file.write_bytes(md_bytes)

        docx_file = ext_dir / "spec.docx"
        docx_bytes = b"PK\x03\x04synthetic-docx-bytes"
        docx_file.write_bytes(docx_bytes)

        folder_ref_1 = ext_dir / "sub_folder_scope"
        folder_ref_1.mkdir()
        folder_ref_2 = ext_dir / "sub_folder_text"
        folder_ref_2.mkdir()

        env_file = ext_dir / ".env"
        env_file.write_text("API_KEY=synthetic-secret", encoding="utf-8")
        protected_file = self.context.root / ".jiedu" / "protected" / "vault.dat"
        protected_file.parent.mkdir(parents=True, exist_ok=True)
        protected_file.write_bytes(b"PROTECTED_SECRET_BYTES")

        big_file = ext_dir / "large_clip.mp4"
        big_file.write_bytes(b"BIG-MP4-" * 400)

        def to_file_uri(p: Path, *, trailing_slash: bool = False) -> str:
            raw = str(p.resolve()).replace("\\", "/")
            if trailing_slash and not raw.endswith("/"):
                raw += "/"
            return "file:///" + quote(raw, safe="/:")

        # Message 1:
        # - PDF referenced in BOTH f19.3.2.1.5 (percent-encoded Chinese file:// URI) AND f19.2 @[raw path] -> MUST dedup to 1!
        # - Directory referenced in BOTH f19.3.2.2.5 (trailing slash) AND f19.2 @[raw path] -> MUST dedup to 1 skipped_directory!
        # - Blocked UNC referenced in BOTH f19.3.2.1.5 (encoded file://) AND f19.2 @[\\...] -> MUST dedup to 1 skipped_policy!
        # - Non-file scope item 3.2.27 -> MUST be ignored!
        # - Text-only @[...] for .md, directory2, .env, .jiedu/protected, oversize .mp4, and malformed IPv6 file://
        # - Media(f19.9) external .docx (document, not image)
        # - Code fence / inline backtick / quote / prose @[文件] / placeholders -> 0 false positives!
        unc_uri = "file://evil-host/share/" + quote("测试.pdf")
        unc_raw = r"\\evil-host\share\测试.pdf"
        non_file_scope = field(2, field(27, field(1, field(1, "rule-tag"))))
        user_text = (
            f"请看 @[{pdf_file}] 与目录 @[{folder_ref_1}] 和 @[{folder_ref_2}]，"
            f"还有纯文本 @[{md_file}]、敏感 @[{env_file}]、受保护 @[{protected_file}]、"
            f"大文件 @[{big_file}]、外联 @[{unc_raw}]、畸形 @[file://[invalid/share/a.txt]。\n"
            "讨论 @[文件] 与 @[目录] 以及占位符 @[C:\\<user>\\...\\*.pdf] 都不应提取。\n"
            f"行内代码 `@[{ext_dir / 'ignored_tick.txt'}]` 不应提取。\n"
            f"> 引用行 @[{ext_dir / 'ignored_quote.txt'}] 不应提取。\n"
            "```text\n"
            f"@[{ext_dir / 'ignored_fence.txt'}]\n"
            "```\n"
        )
        docx_media = (
            field(1, "application/vnd.openxmlformats-officedocument.wordprocessingml.document")
            + field(2, b"")
            + field(4, "spec.docx")
            + field(5, str(docx_file))
            + field(9, "spec.docx")
        )
        sid, _path = self.fixture([
            step(
                14,
                user_text,
                "u-wo004b-full",
                media=[docx_media],
                scope_items=[
                    scope_file_item(to_file_uri(pdf_file)),
                    scope_dir_item(to_file_uri(folder_ref_1, trailing_slash=True)),
                    scope_file_item(unc_uri),
                    non_file_scope,
                ],
            ),
            step(15, "已收到全部附件说明", "a-wo004b-full"),
        ])

        self.enable()
        with patch.object(attachment_policy, "DEFAULT_MAX_AUTO_ARCHIVE_BYTES", 1024):
            first = self.ad.sync()

        self.assertEqual(2, first["saved_this_sync"], first)
        self.assertIsNone(first["last_error"])
        # Exact counts: 3 available (docx, pdf, md), 7 skipped (dir1, dir2, .env, vault.dat, big_file, unc, malformed_ipv6), 0 missing!
        self.assertEqual(3, first["sessions"][sid]["attachment_available"])
        self.assertEqual(7, first["sessions"][sid]["attachment_skipped"])
        self.assertEqual(0, first["sessions"][sid]["attachment_missing"])
        self.assertEqual(3, first["attachments"]["available"])
        self.assertEqual(7, first["attachments"]["skipped"])
        self.assertEqual(0, first["attachments"]["missing"])

        skey = json.loads(self.ad.state_path.read_text("utf-8"))["sessions"][sid]["session_key"]
        store = ArchiveStore(self.context, recover=False)
        rows = store.attachment_status(skey)
        self.assertEqual(10, len(rows), [(r["original_name"], r["status"]) for r in rows])
        by_name = {r["original_name"]: r for r in rows}

        self.assertEqual("available", by_name["设计 文档.pdf"]["status"])
        self.assertEqual("document", by_name["设计 文档.pdf"]["media_type"])
        self.assertEqual("available", by_name["spec.docx"]["status"])
        self.assertEqual("document", by_name["spec.docx"]["media_type"])
        self.assertEqual("available", by_name["notes.md"]["status"])
        self.assertEqual("text", by_name["notes.md"]["media_type"])

        self.assertEqual("skipped_directory", by_name["sub_folder_scope"]["status"])
        self.assertEqual("skipped_directory", by_name["sub_folder_text"]["status"])
        self.assertEqual("skipped_sensitive", by_name[".env"]["status"])
        self.assertEqual("skipped_sensitive", by_name["vault.dat"]["status"])
        self.assertEqual("skipped_oversize", by_name["large_clip.mp4"]["status"])
        self.assertEqual("skipped_policy", by_name["测试.pdf"]["status"])
        self.assertEqual("skipped_policy", by_name["a.txt"]["status"])

        # Anti-false-positive verification: none of the code/quote/placeholder names appeared!
        for forbidden in ("ignored_tick.txt", "ignored_quote.txt", "ignored_fence.txt", "文件", "目录", "*.pdf"):
            self.assertNotIn(forbidden, by_name)

        # Zero secret bytes written to blobs or 02_附件!
        all_blobs = b"".join(p.read_bytes() for p in self.context.blobs.rglob("*") if p.is_file())
        self.assertNotIn(b"API_KEY=synthetic-secret", all_blobs)
        self.assertNotIn(b"PROTECTED_SECRET_BYTES", all_blobs)

        # Oversize file entered WO-004a large-attachment pending queue with zero bare local path leak!
        queued = attachment_policy.list_large_attachments(self.context, status="pending")
        self.assertTrue(any(it["original_name"] == "large_clip.mp4" for it in queued["items"]))
        public_queue_raw = (self.context.queues / "large-attachments.json").read_text("utf-8")
        self.assertNotIn(str(self.root), public_queue_raw)

        # Delete original external PDF -> archived copy in workspace MUST survive 100% independently!
        stored_pdf = self.context.root / by_name["设计 文档.pdf"]["stored_path"]
        pdf_file.unlink()
        self.assertTrue(stored_pdf.is_file())
        self.assertEqual(pdf_sha, hashlib.sha256(stored_pdf.read_bytes()).hexdigest())

        # Unchanged poll with 7 skipped_* MUST still short-circuit (0 messages_with_progress calls)!
        with patch.object(antigravity_source, "messages_with_progress", wraps=antigravity_source.messages_with_progress) as spy_mwp:
            second = self.ad.sync()
        self.assertEqual(0, second["saved_this_sync"])
        self.assertEqual(0, spy_mwp.call_count)

        # Symlink / Windows reparse point passed through Antigravity MUST NOT be dereferenced early -> skipped_policy!
        sym_like = ext_dir / "junction_target.txt"
        sym_like.write_text("should-never-be-archived-via-reparse", encoding="utf-8")
        sym_sid, _ = self.fixture([
            step(14, f"检查软链 @[{sym_like}]", "u-sym-check"),
            step(15, "好的", "a-sym-check"),
        ])
        orig_lstat = os.lstat
        class _ReparseStat:
            st_mode = 0o100644
            st_size = 36
            st_mtime_ns = 1
            st_file_attributes = 0x0400  # FILE_ATTRIBUTE_REPARSE_POINT
        def _fake_lstat(p, *args, **kwargs):
            if os.path.normcase(os.path.normpath(os.fspath(p))) == os.path.normcase(os.path.normpath(str(sym_like))):
                return _ReparseStat()
            return orig_lstat(p, *args, **kwargs)
        with patch.object(attachment_policy.os, "lstat", side_effect=_fake_lstat):
            sym_res = self.ad.sync()
        self.assertEqual(0, sym_res["sessions"][sym_sid]["attachment_available"])
        self.assertEqual(1, sym_res["sessions"][sym_sid]["attachment_skipped"])
        self.assertEqual(0, sym_res["sessions"][sym_sid]["attachment_missing"])
        sym_skey = json.loads(self.ad.state_path.read_text("utf-8"))["sessions"][sym_sid]["session_key"]
        sym_rows = store.attachment_status(sym_skey)
        self.assertEqual(1, len(sym_rows))
        self.assertEqual("skipped_policy", sym_rows[0]["status"])

    def test_wo004b_external_missing_converges_zero_wal_copies_brain_backfill_and_manual_retry(self):
        from unittest.mock import patch
        from urllib.parse import quote
        from knowledge_bridge import antigravity_source, web
        from knowledge_bridge.archive_store import ArchiveStore
        from knowledge_bridge.durable_state import read_object
        from knowledge_bridge.routes import archives_sources

        # Part A: Hot-WAL conversation with deleted external file -> converges after sync #1,
        # survives fresh collector instance (restart), achieves 0 WAL copies across 5 unchanged polls,
        # skips old converged message on new turn, and recovers + clears state on manual=True!
        sid = str(uuid.uuid4())
        path = self.directory / (sid + ".db")
        deleted_ext = self.root / "external_docs" / "gone_report.pdf"
        deleted_uri = "file:///" + quote(str(deleted_ext.resolve()).replace("\\", "/"), safe="/:")

        idx_writer = sqlite3.connect(self.index)
        self.addCleanup(idx_writer.close)
        idx_writer.execute("PRAGMA journal_mode=WAL")
        idx_writer.execute("PRAGMA wal_autocheckpoint=0")
        idx_writer.execute("insert into conversation_summaries values (?,?,?)", (sid, "hot-wal-ext-missing", 10))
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
            [
                (0, *step(14, f"看看 @[{deleted_ext}]", "u-ext-miss", scope_items=[scope_file_item(deleted_uri)])),
                (1, *step(15, "收到", "a-ext-miss")),
            ],
        )
        conv_writer.commit()
        self.assertTrue(Path(str(path) + "-wal").stat().st_size > 0)

        self.enable()
        first = self.ad.sync()
        self.assertEqual(2, first["saved_this_sync"], first)
        self.assertIsNone(first["last_error"])
        self.assertEqual(0, first["sessions"][sid]["attachment_available"])
        self.assertEqual(0, first["sessions"][sid]["attachment_skipped"])
        self.assertEqual(1, first["sessions"][sid]["attachment_missing"])

        # Persisted state MUST converge retryable_attachment_missing=0 and leak ZERO local paths/names!
        persisted = read_object(self.ad.state_path)
        sess_state = persisted["sessions"][sid]
        self.assertEqual(0, sess_state["retryable_attachment_missing"])
        self.assertEqual(1, len(sess_state["terminal_missing_refs"]))
        self.assertEqual({}, sess_state["brain_missing_retries"])
        serialized_missing_meta = json.dumps(
            {"t": sess_state["terminal_missing_refs"], "b": sess_state["brain_missing_retries"]},
            ensure_ascii=False,
        )
        self.assertNotIn("gone_report.pdf", serialized_missing_meta)
        self.assertNotIn("external_docs", serialized_missing_meta)

        # Simulate process restart with fresh collector instance -> 5 consecutive unchanged polls MUST do 0 WAL copies!
        fresh_ad = LocalCompletedCollector("antigravity", self.context, source_root=self.root)
        copied_files = []
        real_copyfile = antigravity_source.shutil.copyfile
        def _spy_copyfile(src, dst, *args, **kwargs):
            copied_files.append(Path(src).name)
            return real_copyfile(src, dst, *args, **kwargs)

        with patch.object(antigravity_source, "messages_with_progress", wraps=antigravity_source.messages_with_progress) as spy_mwp, \
             patch.object(antigravity_source.shutil, "copyfile", side_effect=_spy_copyfile):
            for _ in range(5):
                poll = fresh_ad.sync()
                self.assertEqual(0, poll["saved_this_sync"])
                self.assertEqual(1, poll["sessions"][sid]["attachment_missing"])
        self.assertEqual(0, spy_mwp.call_count)
        self.assertNotIn(path.name, copied_files)
        self.assertNotIn(path.name + "-wal", copied_files)

        # New message in same conversation: old message with converged terminal_missing_refs skips append_normalized_message!
        conv_writer.execute("insert into steps values (?,?,?,?,?,?)", (2, *step(15, "后续补充", "a-ext-follow")))
        conv_writer.commit()
        orig_append = ArchiveStore.append_normalized_message
        seen_mids = []
        def _spy_append(store_self, session_key, message, *args, **kwargs):
            seen_mids.append(message.message_id)
            return orig_append(store_self, session_key, message, *args, **kwargs)
        with patch.object(ArchiveStore, "append_normalized_message", _spy_append):
            after_follow = fresh_ad.sync()
        self.assertEqual(1, after_follow["saved_this_sync"])
        self.assertEqual(1, len(seen_mids))
        self.assertEqual(1, after_follow["sessions"][sid]["attachment_missing"])
        self.assertEqual(0, read_object(self.ad.state_path)["sessions"][sid]["retryable_attachment_missing"])

        # Restore file & trigger explicit manual retry (manual=True) -> recovers to available AND clears terminal_missing_refs!
        deleted_ext.parent.mkdir(parents=True, exist_ok=True)
        deleted_ext.write_bytes(b"%PDF-1.7-restored-on-manual-retry")
        recovered = fresh_ad.sync(manual=True)
        self.assertEqual(1, recovered["sessions"][sid]["attachment_available"])
        self.assertEqual(0, recovered["sessions"][sid]["attachment_missing"])
        recovered_state = read_object(self.ad.state_path)["sessions"][sid]
        self.assertEqual([], recovered_state["terminal_missing_refs"])
        self.assertEqual({}, recovered_state["brain_missing_retries"])
        self.assertEqual(0, recovered_state["retryable_attachment_missing"])

        # Part B: brain/<sid>/ short-lived missing image MUST retry & backfill automatically,
        # while a permanently absent brain/<sid>/ file converges after 6 misses (bounded)!
        brain_sid = str(uuid.uuid4())
        brain_path = self.directory / (brain_sid + ".db")
        brain_dir = self.base / "brain" / brain_sid
        delayed_img = brain_dir / "delayed_shot.png"
        never_img = brain_dir / "never_written.png"
        idx_writer.execute("insert into conversation_summaries values (?,?,?)", (brain_sid, "brain-backfill", 11))
        idx_writer.commit()
        with closing(sqlite3.connect(brain_path)) as db, db:
            db.execute("create table trajectory_meta(cascade_id)")
            db.execute("insert into trajectory_meta values (?)", (brain_sid,))
            db.execute("create table steps(idx integer primary key,step_type,status,step_format,step_payload,render_info)")
            db.executemany(
                "insert into steps values (?,?,?,?,?,?)",
                [
                    (0, *step(14, "等待落盘图片", "u-brain-delay", media=[
                        field(1, "image/png") + field(5, str(delayed_img)),
                        field(1, "image/png") + field(5, str(never_img)),
                    ])),
                    (1, *step(15, "好的", "a-brain-delay")),
                ],
            )
        b1 = fresh_ad.sync()
        self.assertEqual(2, b1["sessions"][brain_sid]["attachment_missing"])
        self.assertEqual(2, read_object(self.ad.state_path)["sessions"][brain_sid]["retryable_attachment_missing"])

        # Delayed brain image finishes flushing to disk -> automatic next tick backfills it without DB changing!
        brain_dir.mkdir(parents=True, exist_ok=True)
        delayed_img.write_bytes(b"\x89PNG\r\n\x1a\nbrain-flushed")
        b2 = fresh_ad.sync()
        self.assertEqual(1, b2["sessions"][brain_sid]["attachment_available"])
        self.assertEqual(1, b2["sessions"][brain_sid]["attachment_missing"])
        b2_state = read_object(self.ad.state_path)["sessions"][brain_sid]
        self.assertEqual(1, b2_state["retryable_attachment_missing"])
        self.assertEqual(1, len(b2_state["brain_missing_retries"]))

        # Remaining never_written.png hits bounded cap (6 misses total) -> converges to terminal_missing_refs!
        for _ in range(4):
            fresh_ad.sync()
        b_cap = read_object(self.ad.state_path)["sessions"][brain_sid]
        self.assertEqual(0, b_cap["retryable_attachment_missing"])
        self.assertEqual(1, len(b_cap["terminal_missing_refs"]))
        self.assertEqual({}, b_cap["brain_missing_retries"])

        with patch.object(antigravity_source, "messages_with_progress", wraps=antigravity_source.messages_with_progress) as spy_cap:
            fresh_ad.sync()
        self.assertEqual(0, spy_cap.call_count)

        # Part C: Manual sync route passes manual=True for Antigravity
        sync_kwargs = []
        class _DummyCollector:
            def sync(self, **kwargs):
                sync_kwargs.append(kwargs)
                return {"ok": True}
        with patch.object(web, "_same_origin", return_value=None), \
             patch.object(web, "_owner", return_value=None), \
             patch.object(web, "_local_chat_collector", return_value=_DummyCollector()):
            archives_sources.api_local_chat_collector_sync(
                "antigravity",
                archives_sources.OwnerConfirmRequest(owner_confirmed=True),
                object(),
            )
        self.assertEqual([{"manual": True}], sync_kwargs)

    def test_wo004b_crlf_fences_multitick_line_numbers_bracket_filenames_and_legacy_migration(self):
        from unittest.mock import patch
        from urllib.parse import quote
        from knowledge_bridge import antigravity_source
        from knowledge_bridge.archive_store import ArchiveStore
        from knowledge_bridge.durable_state import read_object, write_object

        ext_dir = self.root / "audit_fix_dir"
        ext_dir.mkdir(parents=True)
        after_crlf_bt = ext_dir / "after_crlf_backtick.txt"
        after_crlf_bt.write_bytes(b"after-crlf-backtick-fence")
        after_crlf_tilde = ext_dir / "after_crlf_tilde.txt"
        after_crlf_tilde.write_bytes(b"after-crlf-tilde-fence")
        after_inline3 = ext_dir / "after_line_start_inline3.txt"
        after_inline3.write_bytes(b"after-line-start-inline3")
        after_long_close = ext_dir / "after_long_close.txt"
        after_long_close.write_bytes(b"after-long-close-fence")
        after_multitick = ext_dir / "after_multitick.txt"
        after_multitick.write_bytes(b"after-multitick-span")
        bracket_pdf = ext_dir / "报告[1].pdf"
        bracket_pdf.write_bytes(b"%PDF-1.7-bracket-filename-body")
        bracket_txt = ext_dir / "备忘[2].txt"
        bracket_txt.write_bytes(b"bracket-text-only-body")

        bracket_pdf_uri = "file:///" + quote(str(bracket_pdf.resolve()).replace("\\", "/"), safe="/:")

        # P1 #1 + P2 #2 + P2 #3 + P2 #4 combined end-to-end message with Windows CRLF (\r\n):
        crlf_text = (
            "```text\r\n"
            f"@[{ext_dir / 'inside_crlf_bt.txt'}]\r\n"
            "```\r\n"
            f"CRLF 反引号围栏后：@[{after_crlf_bt}]\r\n"
            "~~~python\r\n"
            f"@[{ext_dir / 'inside_crlf_tilde.txt'}]\r\n"
            "~~~~\r\n"
            f"CRLF 波浪线长闭合围栏后：@[{after_crlf_tilde}]\r\n"
            f"```inline @[{ext_dir / 'inside_inline3.txt'}]``` 同行外链 @[{after_inline3}]\r\n"
            "```\r\n"
            f"@[{ext_dir / 'inside_long_close.txt'}]\r\n"
            "````\r\n"
            f"长闭合反引号围栏后：@[{after_long_close}]\r\n"
            f"多反引号含单反引号：``code ` tick @[{ext_dir / 'inside_multitick.txt'}]`` 后面 @[{after_multitick}]\r\n"
            f"报错行号不应误提：@[{ext_dir / 'app.py'}:42] 与 @[{ext_dir / 'app.py'}:42:10] 与 @[\\\\?\\{ext_dir / 'app.py'}:99]\r\n"
            f"括号文件名镜像与纯文本：@[{bracket_pdf}] 以及 @[{bracket_txt}]\r\n"
        )
        sid, _path = self.fixture([
            step(14, crlf_text, "u-audit-sec6", scope_items=[scope_file_item(bracket_pdf_uri)]),
            step(15, "已处理全部边界样本", "a-audit-sec6"),
        ])

        self.enable()
        res = self.ad.sync()
        self.assertEqual(2, res["saved_this_sync"], res)
        self.assertIsNone(res["last_error"])
        self.assertEqual(7, res["sessions"][sid]["attachment_available"])
        self.assertEqual(0, res["sessions"][sid]["attachment_skipped"])
        self.assertEqual(0, res["sessions"][sid]["attachment_missing"])

        skey = read_object(self.ad.state_path)["sessions"][sid]["session_key"]
        rows = ArchiveStore(self.context, recover=False).attachment_status(skey)
        names = sorted(r["original_name"] for r in rows)
        self.assertEqual(
            sorted([
                "after_crlf_backtick.txt",
                "after_crlf_tilde.txt",
                "after_line_start_inline3.txt",
                "after_long_close.txt",
                "after_multitick.txt",
                "报告[1].pdf",
                "备忘[2].txt",
            ]),
            names,
        )
        self.assertTrue(all(r["status"] == "available" and not r["missing"] for r in rows))
        # Direct unit checks for unpaired brackets & drive-letter colon rejection
        self.assertFalse(antigravity_source._is_explicit_text_at_locator(r"C:\dir\报告[1.pdf"))
        self.assertFalse(antigravity_source._is_explicit_text_at_locator(r"C:\dir\报告1].pdf"))
        self.assertFalse(antigravity_source._is_explicit_text_at_locator(r"C:\dir\报告[[1]].pdf"))
        self.assertFalse(antigravity_source._is_explicit_text_at_locator(r"C:\proj\app.py:42"))
        self.assertTrue(antigravity_source._is_explicit_text_at_locator(r"C:\dir\报告[1].pdf"))

        # Legacy state migration assertion: pre-WO-004b state lacking 'retryable_attachment_missing'
        # with attachment_missing=1 MUST rescan once to converge, then short-circuit on next poll!
        mig_missing_ext = ext_dir / "legacy_absent.pdf"
        mig_uri = "file:///" + quote(str(mig_missing_ext.resolve()).replace("\\", "/"), safe="/:")
        mig_sid, _mig_path = self.fixture([
            step(14, f"老状态迁移 @[{mig_missing_ext}]", "u-legacy-mig", scope_items=[scope_file_item(mig_uri)]),
            step(15, "收到", "a-legacy-mig"),
        ])
        self.ad.sync()
        st = read_object(self.ad.state_path)
        mig_row = st["sessions"][mig_sid]
        self.assertEqual(1, mig_row["attachment_missing"])
        # Strip new WO-004b fields to emulate a legacy pre-WO-004b state file
        mig_row.pop("retryable_attachment_missing", None)
        mig_row.pop("terminal_missing_refs", None)
        mig_row.pop("brain_missing_retries", None)
        write_object(self.ad.state_path, st)

        with patch.object(antigravity_source, "messages_with_progress", wraps=antigravity_source.messages_with_progress) as spy_mig:
            self.ad.sync()
        self.assertEqual(1, spy_mig.call_count)
        migrated_row = read_object(self.ad.state_path)["sessions"][mig_sid]
        self.assertEqual(1, migrated_row["attachment_missing"])
        self.assertEqual(0, migrated_row["retryable_attachment_missing"])
        self.assertEqual(1, len(migrated_row["terminal_missing_refs"]))

        with patch.object(antigravity_source, "messages_with_progress", wraps=antigravity_source.messages_with_progress) as spy_after_mig:
            self.ad.sync()
        self.assertEqual(0, spy_after_mig.call_count)

    def test_wo131b_pure_assistant_blocked_subagent_persisted_and_legacy_shells_losslessly_hidden(self):
        import hashlib
        from unittest.mock import patch
        from knowledge_bridge import conversation_visibility as cv, session_archive as sa
        from knowledge_bridge.archive_store import ArchiveStore, NormalizedMessage
        from knowledge_bridge.durable_state import read_object, write_object
        from knowledge_bridge.knowledge_wiki import KnowledgeWiki
        from knowledge_bridge.search_scopes import files_for_scope
        from knowledge_bridge.visible_conversations import conversation as visible_conv, list_conversations as visible_list

        self.index.unlink()
        main_sid = str(uuid.uuid4())
        pure_asst_sid = str(uuid.uuid4())
        leading_asst_sid = str(uuid.uuid4())
        sub_sid = str(uuid.uuid4())
        legacy_shell_sid = str(uuid.uuid4())
        pure_img_sid = str(uuid.uuid4())

        with closing(sqlite3.connect(self.index)) as db, db:
            db.execute(
                "create table conversation_summaries("
                "conversation_id,title,last_modified_time,"
                "parent_conversation_id,nesting_depth,agent_name,status,not_fully_idle)"
            )
            db.executemany(
                "insert into conversation_summaries values (?,?,?,?,?,?,?,?)",
                [
                    (main_sid, "正常主对话", 10, "", 0, "", "CASCADE_RUN_STATUS_IDLE", 0),
                    (pure_asst_sid, "纯助手回执", 11, "", 0, "", "CASCADE_RUN_STATUS_IDLE", 0),
                    (leading_asst_sid, "前置孤立后正常", 12, "", 0, "", "CASCADE_RUN_STATUS_IDLE", 0),
                    (sub_sid, "历史已入档子代理", 13, main_sid, 1, "research", "CASCADE_RUN_STATUS_IDLE", 0),
                    (legacy_shell_sid, "历史空壳", 14, "", 0, "", "CASCADE_RUN_STATUS_IDLE", 0),
                    (pure_img_sid, "纯图片提问", 15, "", 0, "", "CASCADE_RUN_STATUS_IDLE", 0),
                ],
            )

        def _write_conv(sid, rows):
            p = self.directory / (sid + ".db")
            with closing(sqlite3.connect(p)) as db, db:
                db.execute("create table trajectory_meta(cascade_id)")
                db.execute("insert into trajectory_meta values (?)", (sid,))
                db.execute("create table steps(idx integer primary key,step_type,status,step_format,step_payload,render_info)")
                db.executemany("insert into steps values (?,?,?,?,?,?)", [(i, *r) for i, r in enumerate(rows)])
            return p

        _write_conv(main_sid, [step(14, "真实用户提问", "u-main"), step(15, "真实最终回复", "a-main")])
        # Pure assistant trajectory (including an incomplete step 15) must emit 0 visible/progress/pending & never create archive.
        _write_conv(pure_asst_sid, [step(15, "只有助手回执", "a-only-1"), (15, 2, 0, b"", b"")])
        # Leading orphan assistant turn followed by genuine user/assistant turn keeps only genuine turn.
        _write_conv(leading_asst_sid, [
            step(15, "孤立前置回执", "a-lead-orphan"),
            step(14, "后续真实提问", "u-lead-real"),
            step(15, "后续真实答复", "a-lead-real"),
        ])
        _write_conv(sub_sid, [step(14, "子代理内部提示词", "u-sub"), step(15, "子代理结论", "a-sub")])
        _write_conv(legacy_shell_sid, [step(15, "升级前留下的纯助手空壳", "a-legacy-shell")])
        media_img = field(1, "image/png") + field(2, b"\x89PNG\r\n\x1a\nimg-user-turn") + field(9, "pic.png")
        _write_conv(pure_img_sid, [step(14, "", "u-img-only", media=[media_img]), step(15, "看到图片了", "a-img-only")])

        # Pre-seed TWO legacy archived sessions BEFORE upgrade:
        # 1) sub_sid (even containing a user prompt, previously archived as subagent)
        # 2) legacy_shell_sid (assistant-only shell, user_count == 0)
        store = ArchiveStore(self.context, recover=False)
        sub_archive = store.ensure_session(
            source_key="antigravity", source_session_id=sub_sid,
            source_instance="antigravity:legacy", title="历史已入档子代理",
            acquisition_method="antigravity_local_readonly",
        )
        store.append_normalized_message(sub_archive["session_key"], NormalizedMessage("user:sub-1", "user", "子代理内部提示词"))
        store.append_normalized_message(sub_archive["session_key"], NormalizedMessage("assistant:sub-2", "assistant", "子代理结论"))

        shell_archive = store.ensure_session(
            source_key="antigravity", source_session_id=legacy_shell_sid,
            source_instance="antigravity:legacy", title="历史空壳",
            acquisition_method="antigravity_local_readonly",
        )
        a_legacy_mid = "assistant:" + hashlib.sha256(b"a-legacy-shell").hexdigest()
        store.append_normalized_message(shell_archive["session_key"], NormalizedMessage(a_legacy_mid, "assistant", "升级前留下的纯助手空壳"))

        # Snapshot original archive bytes to prove 100% lossless hiding (0 deletes, 0 byte edits).
        sub_raw_path = self.context.raw_message_store / f"{sub_archive['session_key']}.jsonl"
        shell_raw_path = self.context.raw_message_store / f"{shell_archive['session_key']}.jsonl"
        sub_raw_before = sub_raw_path.read_bytes()
        shell_raw_before = shell_raw_path.read_bytes()

        # Pre-seed legacy state containing assistant-only hash for legacy_shell_sid (must not trigger false deterministic_conflict).
        write_object(self.ad.state_path, {
            "policy": "all",
            "resume_policy": "all",
            "selected_session_ids": [],
            "selected_sources": {},
            "sessions": {
                legacy_shell_sid: {
                    "session_key": shell_archive["session_key"],
                    "message_hashes": {a_legacy_mid: hashlib.sha256("升级前留下的纯助手空壳".encode()).hexdigest()},
                    "saved_messages": 1,
                },
            },
            "last_sync_at": None,
            "last_error": None,
        })

        res = self.ad.sync()
        self.assertIsNone(res["last_error"], res)
        self.assertIsNone(res["sessions"][legacy_shell_sid].get("last_error"))

        # Verify persisted excluded_sessions contains both subagent and assistant-only shell IDs.
        persisted = read_object(self.ad.state_path)
        self.assertIn(sub_sid, persisted["excluded_sessions"])
        self.assertEqual("antigravity_subagent", persisted["excluded_sessions"][sub_sid]["reason"])
        self.assertIn(pure_asst_sid, persisted["excluded_sessions"])
        self.assertEqual("antigravity_no_user_turn", persisted["excluded_sessions"][pure_asst_sid]["reason"])
        self.assertIn(legacy_shell_sid, persisted["excluded_sessions"])
        self.assertEqual("antigravity_no_user_turn", persisted["excluded_sessions"][legacy_shell_sid]["reason"])

        # Pure assistant trajectory NEVER created a session in ArchiveStore; leading orphan assistant was dropped.
        reg_source_ids = {row["source_session_id"] for row in store._registry()["sessions"].values()}
        self.assertNotIn(pure_asst_sid, reg_source_ids)
        self.assertIn(main_sid, reg_source_ids)
        self.assertIn(leading_asst_sid, reg_source_ids)
        self.assertIn(pure_img_sid, reg_source_ids)

        lead_key = persisted["sessions"][leading_asst_sid]["session_key"]
        lead_texts = [r["original_text"] for r in store._message_rows(self.context.raw_message_store / f"{lead_key}.jsonl")]
        self.assertEqual(["后续真实提问", "后续真实答复"], lead_texts)

        # Silent no-write check: immediate unchanged sync MUST NOT rewrite state_path.
        from knowledge_bridge import four_local_collectors as flc
        with patch.object(flc, "write_object", wraps=flc.write_object) as spy_write:
            res_idle = self.ad.sync()
        self.assertEqual(0, res_idle["saved_this_sync"])
        self.assertEqual(0, spy_write.call_count)

        # Visibility verification across session_archive, files_for_scope, KnowledgeWiki, and visible_conversations.
        sa._clear_caches()
        with patch.object(sa, "active_workspace", return_value=self.context), \
             patch.object(sa, "CANONICAL_ROOT", self.context.raw_archive), \
             patch.object(sa, "SESSIONS_PATH", self.context.sessions_state), \
             patch("knowledge_bridge.original_archive_import.session_records", return_value=[]):
            visible_sids = {row["source_session_id"] for row in sa.list_archive_summaries(0, 50)["items"]}
            all_internal_sids = {row.get("source_session_id") for row in sa.list_archives(read_only=True, include_conversation=False, include_internal=True)}
        self.assertEqual({main_sid, leading_asst_sid, pure_img_sid}, visible_sids)
        self.assertIn(sub_sid, all_internal_sids)
        self.assertIn(legacy_shell_sid, all_internal_sids)

        evidence_paths = {p.as_posix() for p in files_for_scope(self.context, "evidence")}
        self.assertFalse(any("历史已入档子代理" in p or "历史空壳" in p for p in evidence_paths))
        self.assertTrue(any("正常主对话" in p for p in evidence_paths))
        self.assertTrue(any("纯图片提问" in p for p in evidence_paths))

        wiki_admission = KnowledgeWiki(self.context)._scan_evidence_admission({"cooldown_hours": 0, "filter_short_shells": False})
        admitted_paths = [rel for _, rel in wiki_admission["admitted"]]
        self.assertFalse(any("历史已入档子代理" in rel or "历史空壳" in rel for rel in admitted_paths))

        vc_sids = {row["session_id"] for row in visible_list("antigravity", self.context)["sessions"]}
        self.assertEqual({main_sid, leading_asst_sid, pure_img_sid}, vc_sids)
        with self.assertRaises(ValueError):
            visible_conv("antigravity", sub_sid, self.context)
        with self.assertRaises(ValueError):
            visible_conv("antigravity", legacy_shell_sid, self.context)

        # Raw evidence bytes untouched (100% lossless).
        self.assertEqual(sub_raw_before, sub_raw_path.read_bytes())
        self.assertEqual(shell_raw_before, shell_raw_path.read_bytes())

        # Even if antigravity-source-adapter.json is removed (paused / pre-sync upgrade), legacy user_count==0 shell stays hidden!
        self.ad.state_path.unlink()
        sa._clear_caches()
        with patch.object(sa, "active_workspace", return_value=self.context), \
             patch.object(sa, "CANONICAL_ROOT", self.context.raw_archive), \
             patch.object(sa, "SESSIONS_PATH", self.context.sessions_state), \
             patch("knowledge_bridge.original_archive_import.session_records", return_value=[]):
            post_unlink_sids = {row["source_session_id"] for row in sa.list_archive_summaries(0, 50)["items"]}
        self.assertNotIn(legacy_shell_sid, post_unlink_sids)
        self.assertIn(main_sid, post_unlink_sids)
        self.assertIn(pure_img_sid, post_unlink_sids)

        # _file_has_user early-stop on first user line & fail-open on corrupt JSONL without user.
        early_stop_file = self.root / "early_stop.jsonl"
        early_stop_file.write_text('{"role":"user","original_text":"hi"}\n{corrupt_trailing_line\n', encoding="utf-8")
        self.assertIs(True, cv.has_user_file(early_stop_file))

        corrupt_no_user = self.root / "corrupt_no_user.jsonl"
        corrupt_no_user.write_text('{"role":"assistant","original_text":"only"}\n{corrupt_line\n', encoding="utf-8")
        self.assertIsNone(cv.has_user_file(corrupt_no_user))
        self.assertIsNone(cv.exclusion_reason({"source_key": "antigravity", "archive_path": str(corrupt_no_user)}))
