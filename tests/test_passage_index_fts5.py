"""Comprehensive tests for SQLite FTS5 2-gram passage_index, short-shell downweighting, and fallback safety."""
from __future__ import annotations

import json
import os
import sqlite3
import tempfile
import time
import types
import unittest
from pathlib import Path
from unittest.mock import patch

from knowledge_bridge import bridge_settings, passage_index, passage_search, watcher
from knowledge_bridge.retrieval import RetrievalService
from knowledge_bridge.search_scopes import evidence_selection_status, rebuild_scope_stable, search_scope
from knowledge_bridge.workspace import initialize_workspace


def _write_archive_session(
    context,
    folder_name: str,
    session_id: str,
    messages: list[tuple[str, str]],
) -> Path:
    archive = context.raw_archive / "ChatGPT" / folder_name
    conv_dir = archive / "01_对话"
    meta_dir = archive / "03_元数据"
    conv_dir.mkdir(parents=True, exist_ok=True)
    meta_dir.mkdir(parents=True, exist_ok=True)

    lines = [f"# {folder_name}\n"]
    jsonl_rows = []
    for idx, (role, text) in enumerate(messages, 1):
        role_upper = role.upper()
        lines.append(f"\n## MESSAGE m{idx}｜{role_upper}\n\n{text}\n")
        jsonl_rows.append(
            json.dumps(
                {
                    "message_id": f"m{idx}",
                    "role": role.lower(),
                    "content": text,
                    "original_text": text,
                    "provenance": {"knowledge_eligible": True},
                },
                ensure_ascii=False,
            )
        )
    conv_path = conv_dir / "conversation.md"
    conv_path.write_text("".join(lines), encoding="utf-8")
    (meta_dir / "messages.jsonl").write_text("\n".join(jsonl_rows) + "\n", encoding="utf-8")
    (meta_dir / "manifest.json").write_text(
        json.dumps(
            {
                "session_id": session_id,
                "session_key": f"chatgpt:{session_id}",
                "message_count": len(messages),
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    return conv_path


class PassageIndexFTS5Tests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)
        self.context = initialize_workspace(self.root / "vault")

    def test_1000_plus_files_tail_target_hits_across_formal_and_workspace(self):
        # Formal scope: 1005 files, target strictly at lexicographical tail (past MAX_FILES=256).
        formal_dir = self.context.knowledge / "bulk"
        formal_dir.mkdir(parents=True, exist_ok=True)
        for idx in range(1004):
            (formal_dir / f"note_{idx:04d}.md").write_text(
                f"# 常规笔记 {idx}\n\n这是普通业务背景资料编号 {idx}。\n",
                encoding="utf-8",
            )
        tail_formal = formal_dir / "zzz_1004_target.md"
        tail_formal.write_text(
            "# 末尾目标\n\n星海热切回滚令牌为 ALPHA-9942。\n",
            encoding="utf-8",
        )

        # Workspace scope: 1005 ordinary notes, target strictly at tail.
        ws_dir = self.context.root / "OrdinaryNotes"
        ws_dir.mkdir(parents=True, exist_ok=True)
        for idx in range(1004):
            (ws_dir / f"doc_{idx:04d}.md").write_text(
                f"# 随笔 {idx}\n\n普通阅读摘录 {idx}。\n",
                encoding="utf-8",
            )
        tail_ws = ws_dir / "zzz_1004_ws.md"
        tail_ws.write_text(
            "# 远航备忘\n\n南十字星校准参数为 BETA-7718。\n",
            encoding="utf-8",
        )

        # Without FTS5 index, formal tail is blocked by MAX_FILES=256 wall.
        before = search_scope("ALPHA-9942", scope="formal", context=self.context, limit=5)
        self.assertEqual([], before["results"])
        self.assertFalse(before["scan"]["complete"])
        self.assertEqual("index_missing", before["scan"]["index"]["fallback_reason"])

        # Reconcile FTS5 index; both formal and workspace tail targets must hit with scan.complete=True.
        rep_formal = passage_index.reconcile_scope(self.context, "formal")
        self.assertEqual("ready", rep_formal["status"])
        self.assertEqual(1005, rep_formal["indexed"])

        after_formal = search_scope("ALPHA-9942", scope="formal", context=self.context, limit=5)
        self.assertEqual(1, len(after_formal["results"]))
        self.assertEqual("03_知识/bulk/zzz_1004_target.md", after_formal["results"][0]["source_path"])
        self.assertTrue(after_formal["scan"]["complete"])
        self.assertEqual("ready", after_formal["scan"]["index"]["state"])
        self.assertEqual(1005, after_formal["scan"]["index"]["covered"])
        self.assertEqual(0, after_formal["scan"]["index"]["dirty_skipped"])

        # Folder-filtered query on a 1000+ file corpus must not starve target recall.
        sub_dir = self.context.knowledge / "sub_tail"
        sub_dir.mkdir(parents=True, exist_ok=True)
        (sub_dir / "target.md").write_text("# 子目录\n\n这是普通业务背景资料子目录专有项。\n", encoding="utf-8")
        passage_index.reconcile_scope(self.context, "formal")
        filtered = search_scope("普通业务背景资料", scope="formal", context=self.context, folder="03_知识/sub_tail", limit=5)
        self.assertEqual(["03_知识/sub_tail/target.md"], [r["source_path"] for r in filtered["results"]])

        rep_ws = passage_index.reconcile_scope(self.context, "workspace")
        self.assertEqual("ready", rep_ws["status"])
        self.assertEqual(1005, rep_ws["indexed"])
        after_ws = search_scope("BETA-7718", scope="workspace", context=self.context, limit=5)
        self.assertEqual(1, len(after_ws["results"]))
        self.assertEqual("OrdinaryNotes/zzz_1004_ws.md", after_ws["results"][0]["source_path"])
        self.assertTrue(after_ws["scan"]["complete"])
        self.assertEqual(1005, after_ws["scan"]["index"]["covered"])

    def test_2gram_truth_table_1_to_6_chars_version_and_stopword_downgrade(self):
        docs = {
            "03_知识/d1.md": "# 切库\n\n切库回滚演练已经通过，支持实现在线同步与冷备切换，索引重建完成。\n",
            "03_知识/d2.md": "# 版本\n\n内核升级到 v1.3.0 并兼容 gpt-5.2 与 foo_bar+1 协议，开启只读校验机制。\n",
            "03_知识/d3.md": "# 旧版\n\n旧文档提到 v1 草案以及参数 3 和 0，但不含完整版本号，保留迁移记录清单。\n",
            "03_知识/d4.md": "# 导航\n\n星舟北极星定位系统采用增量快照还是全量快照均可，保障高并发低延迟查询。\n",
            "03_知识/d5.md": "# 尾字\n\n最终提交切库回滚了，全部句柄释放且原始档案无损留证。\n",
        }
        for rel, text in docs.items():
            target = self.context.root / rel
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(text, encoding="utf-8")
        passage_index.reconcile_scope(self.context, "formal")

        # Verify 210+ 1-to-6 char CJK substring queries match ground-truth substring presence with 0 mismatches.
        cjk_corpus = [
            "切库回滚演练已经通过",
            "支持实现在线同步与冷备切换",
            "索引重建完成",
            "开启只读校验机制",
            "保留迁移记录清单",
            "星舟北极星定位系统",
            "保障高并发低延迟查询",
            "增量快照",
            "全量快照",
            "最终提交切库回滚了",
            "全部句柄释放",
            "原始档案无损留证",
        ]
        probes: list[str] = []
        for phrase in cjk_corpus:
            for n in range(1, 7):
                for i in range(0, len(phrase) - n + 1):
                    probes.append(phrase[i : i + n])
        # Add negative probes (swapped / nonexistent 1..6 char CJK strings).
        probes.extend([
            "滚回", "库切", "步同", "现实现", "冷热切换", "量子卫星", "火星", "冥王星",
            "回切", "在线实现", "同步在线", "星北", "位定", "照快", "滚切", "演滚",
        ])
        probes = list(dict.fromkeys(probes))
        self.assertGreaterEqual(len(probes), 210)

        allowed = [self.context.root / rel for rel in docs]
        mismatches = []
        for probe in probes:
            truth = {rel for rel, text in docs.items() if probe in text}
            recalled = set(passage_index.recall_candidates(self.context, "formal", probe, allowed)["fts_paths"])
            if truth != recalled:
                mismatches.append((probe, sorted(truth), sorted(recalled)))
        self.assertEqual([], mismatches, f"2-gram ground-truth mismatches: {mismatches[:5]}")

        # Query-side MUST NOT emit split subtokens for versions: "v1.3.0" must match only d2, not d3.
        v_hits = passage_index.recall_candidates(self.context, "formal", "v1.3.0", allowed)["fts_paths"]
        self.assertEqual(["03_知识/d2.md"], v_hits)
        # Index-side split subtokens allow querying "v1" or "3" to hit both d2 and d3.
        v1_hits = set(passage_index.recall_candidates(self.context, "formal", "v1", allowed)["fts_paths"])
        self.assertEqual({"03_知识/d2.md", "03_知识/d3.md"}, v1_hits)

        # Internal stopword "现在" inside "实现在线" must NOT break the phrase.
        res_phrase = search_scope("实现在线", scope="formal", context=self.context, limit=5)
        self.assertEqual(["03_知识/d1.md"], [r["source_path"] for r in res_phrase["results"]])

        # Pure stopword queries ("采用", "还是") still recall via soft fallback.
        for stop_q in ("采用", "还是"):
            res_stop = search_scope(stop_q, scope="formal", context=self.context, limit=5)
            self.assertEqual(["03_知识/d4.md"], [r["source_path"] for r in res_stop["results"]])

    def test_fts5_injection_hardening_and_long_query_clause_cap(self):
        (self.context.knowledge / "syntax.md").write_text(
            "# FTS 安全\n\n包含 NOT OR AND NEAR title:foo -bar +baz \"quoted\" 关键词以及句尾秘密印记紫微星。\n",
            encoding="utf-8",
        )
        passage_index.reconcile_scope(self.context, "formal")
        adversarial_queries = [
            '"unclosed quote',
            '""***^():-+',
            'title:foo OR NOT NEAR(a, b)',
            '-bar +baz (test)* ^prefix',
            'NOT',
            'OR',
            'AND',
            'NEAR',
            'a:b:c "d" * (e) -f +g',
            '***',
        ]
        for q in adversarial_queries:
            res = search_scope(q, scope="formal", context=self.context, limit=5)
            self.assertEqual("ready", res["scan"]["index"]["state"], f"Failed on query {q!r}: {res['scan']}")
            self.assertNotIn("fallback_reason", res["scan"]["index"])

        # Long query (450+ chars) with target word at the very end.
        long_q = ("这是一段很长的自然语言背景描述用于测试超长问句截断防护" * 16) + "紫微星"
        self.assertLessEqual(len(long_q), 500)
        compiled = passage_index.build_fts_query(long_q)
        self.assertLessEqual(len(compiled["clauses"]), passage_index.MAX_FTS_QUERY_CLAUSES)
        res_long = search_scope(long_q, scope="formal", context=self.context, limit=5)
        self.assertEqual(["03_知识/syntax.md"], [r["source_path"] for r in res_long["results"]])

    def test_update_delete_rename_zero_ghost_and_stat_only_skip(self):
        note = self.context.knowledge / "lifecycle.md"
        note.write_text("# 生命周期\n\n初始暗语青龙一号。\n", encoding="utf-8")
        passage_index.reconcile_scope(self.context, "formal")
        self.assertEqual(
            ["03_知识/lifecycle.md"],
            [r["source_path"] for r in search_scope("青龙一号", scope="formal", context=self.context)["results"]],
        )

        # Touch mtime without changing content -> stat_updated only (no FTS rewrite).
        st = note.stat()
        os.utime(note, ns=(st.st_atime_ns, st.st_mtime_ns + 2_000_000_000))
        rep_touch = passage_index.reconcile_scope(self.context, "formal")
        self.assertEqual(1, rep_touch["stat_updated"])
        self.assertEqual(0, rep_touch["indexed"])

        # Update content -> old term must have zero ghost hits in FTS5.
        note.write_text("# 生命周期\n\n修订暗语白虎二号。\n", encoding="utf-8")
        passage_index.reconcile_scope(self.context, "formal")
        allowed = [note]
        self.assertEqual([], passage_index.recall_candidates(self.context, "formal", "青龙一号", allowed)["fts_paths"])
        self.assertEqual(
            ["03_知识/lifecycle.md"],
            passage_index.recall_candidates(self.context, "formal", "白虎二号", allowed)["fts_paths"],
        )

        # Rename file -> old path removed, new path indexed, zero ghost hits for old path.
        renamed = self.context.knowledge / "lifecycle_renamed.md"
        note.rename(renamed)
        passage_index.reconcile_scope(self.context, "formal")
        self.assertEqual(
            ["03_知识/lifecycle_renamed.md"],
            [r["source_path"] for r in search_scope("白虎二号", scope="formal", context=self.context)["results"]],
        )

        # Delete file -> zero ghost hits in raw FTS table.
        renamed.unlink()
        passage_index.reconcile_scope(self.context, "formal")
        conn = sqlite3.connect(str(passage_index.index_db_path(self.context)))
        try:
            ghost = conn.execute("SELECT rowid FROM fts_formal WHERE fts_formal MATCH '\"白虎\"'").fetchall()
            self.assertEqual([], ghost)
            self.assertEqual(0, conn.execute("SELECT COUNT(*) FROM files WHERE scope='formal'").fetchone()[0])
        finally:
            conn.close()

    def test_file_version_change_during_read_aborts_and_four_fts_tables_stay_isolated(self):
        # Concurrent edit between pre-read and post-read file_version check must abort commit.
        note = self.context.knowledge / "race.md"
        note.write_text("# 竞态\n\n初始正文。\n", encoding="utf-8")
        versions = iter(["ver-before", "ver-after"])
        with patch.object(passage_index, "file_version", side_effect=lambda _st: next(versions)):
            conn = passage_index._open_write(self.context)
            try:
                outcome = passage_index._index_single_file(conn, self.context, "formal", note)
            finally:
                conn.close()
        self.assertEqual("changed_during_read", outcome)

        # Inbox scope uses fts_inbox independently from formal/workspace/evidence.
        (self.context.inbox / "draft.md").write_text("# 收集\n\n收件箱专有词北斗七星。\n", encoding="utf-8")
        passage_index.reconcile_all(self.context)
        res_inbox = search_scope("北斗七星", scope="inbox", context=self.context, limit=5)
        self.assertEqual(["99_收件箱/draft.md"], [r["source_path"] for r in res_inbox["results"]])
        self.assertEqual([], search_scope("北斗七星", scope="formal", context=self.context, limit=5)["results"])

    def test_dirty_files_bounded_scan_and_complete_semantics(self):
        for i in range(10):
            (self.context.knowledge / f"base_{i:02d}.md").write_text(f"# 基础 {i}\n\n普通内容 {i}。\n", encoding="utf-8")
        passage_index.reconcile_scope(self.context, "formal")

        # Add 2 unindexed dirty files -> both scanned -> scan.complete=True.
        for i in range(2):
            (self.context.knowledge / f"dirty_{i:02d}.md").write_text(f"# 新增 {i}\n\n即时变更朱雀标记 {i}。\n", encoding="utf-8")
        res_ok = search_scope("朱雀标记", scope="formal", context=self.context, limit=5)
        self.assertEqual(2, len(res_ok["results"]))
        self.assertTrue(res_ok["scan"]["complete"])
        self.assertEqual(2, res_ok["scan"]["index"]["dirty_scanned"])
        self.assertEqual(0, res_ok["scan"]["index"]["dirty_skipped"])

        # Add 8 more dirty files and shrink MAX_FILES=4 -> dirty_skipped > 0 -> scan.complete=False.
        for i in range(2, 10):
            (self.context.knowledge / f"dirty_{i:02d}.md").write_text(f"# 新增 {i}\n\n普通变更 {i}。\n", encoding="utf-8")
        with patch.object(passage_search, "MAX_FILES", 4):
            res_cut = search_scope("普通变更", scope="formal", context=self.context, limit=5)
        self.assertFalse(res_cut["scan"]["complete"])
        self.assertGreater(res_cut["scan"]["index"]["dirty_skipped"], 0)
        self.assertGreaterEqual(res_cut["scan"]["omitted"].get("scan_budget", 0), 1)

    def test_delete_journal_mode_handle_release_crash_recovery_timeout_and_engine_off(self):
        (self.context.knowledge / "crash.md").write_text("# 强杀\n\n故障恢复验证关键词玄武。\n", encoding="utf-8")
        passage_index.reconcile_scope(self.context, "formal")
        db_path = passage_index.index_db_path(self.context)
        self.assertTrue(db_path.is_file())
        self.assertFalse(db_path.with_name(db_path.name + "-wal").exists())
        self.assertFalse(db_path.with_name(db_path.name + "-shm").exists())

        conn = sqlite3.connect(str(db_path))
        try:
            mode = conn.execute("PRAGMA journal_mode").fetchone()[0]
            self.assertEqual("delete", str(mode).casefold())
        finally:
            conn.close()

        # Run a read query, then immediately delete DB file (proves read connection closes promptly on Windows).
        hit = search_scope("玄武", scope="formal", context=self.context, limit=3)
        self.assertEqual(1, len(hit["results"]))

        # Simulate orphan -journal after main DB file is deleted.
        db_path.unlink()
        orphan_journal = db_path.with_name(db_path.name + "-journal")
        orphan_journal.write_bytes(b"corrupt-orphan-journal-bytes")
        degraded_orphan = search_scope("玄武", scope="formal", context=self.context, limit=3)
        self.assertEqual(1, len(degraded_orphan["results"]))
        self.assertEqual("index_missing", degraded_orphan["scan"]["index"]["fallback_reason"])

        # Reconcile cleans orphan journal and rebuilds cleanly.
        rebuilt = passage_index.reconcile_scope(self.context, "formal")
        self.assertEqual("ready", rebuilt["status"])
        self.assertTrue(db_path.is_file())

        # Simulate corrupted main DB -> read degrades cleanly, writer recovers.
        db_path.write_bytes(b"not-a-valid-sqlite-database-file")
        degraded_corrupt = search_scope("玄武", scope="formal", context=self.context, limit=3)
        self.assertEqual(1, len(degraded_corrupt["results"]))
        self.assertEqual("sqlite_error", degraded_corrupt["scan"]["index"]["fallback_reason"])
        rebuilt2 = passage_index.reconcile_scope(self.context, "formal")
        self.assertEqual("ready", rebuilt2["status"])

        # Simulate exclusive writer lock -> read times out within ~200ms and degrades cleanly.
        locker = sqlite3.connect(str(db_path), isolation_level=None)
        try:
            locker.execute("BEGIN EXCLUSIVE")
            t0 = time.perf_counter()
            degraded_lock = search_scope("玄武", scope="formal", context=self.context, limit=3)
            elapsed = time.perf_counter() - t0
            self.assertEqual(1, len(degraded_lock["results"]))
            self.assertEqual("read_timeout", degraded_lock["scan"]["index"]["fallback_reason"])
            self.assertLess(elapsed, 2.0)
        finally:
            locker.execute("ROLLBACK")
            locker.close()

        # search.index_engine=off via bridge_settings disables FTS5 cleanly.
        settings_file = self.root / "bridge-settings.json"
        bridge_settings.save_settings({"search": {"index_engine": "off"}}, path=settings_file)
        with patch.object(bridge_settings, "SETTINGS_PATH", settings_file), patch.dict(os.environ, {}, clear=False):
            os.environ.pop("KNOWLEDGE_BRIDGE_SEARCH_INDEX_ENGINE", None)
            off_res = search_scope("玄武", scope="formal", context=self.context, limit=3)
            self.assertEqual("disabled", off_res["scan"]["index"]["state"])
            self.assertEqual("index_engine_off", off_res["scan"]["index"]["fallback_reason"])
            self.assertEqual(1, len(off_res["results"]))
        with self.assertRaises(ValueError):
            bridge_settings.save_settings({"search": {"index_engine": "invalid"}}, path=settings_file)

    def test_directory_retrieval_context_never_creates_db_and_preserves_vector_fallback_reason(self):
        (self.context.knowledge / "ro.md").write_text("# 只读\n\n只读目录验证词麒麟。\n", encoding="utf-8")
        db_path = passage_index.index_db_path(self.context)
        self.assertFalse(db_path.exists())

        svc = RetrievalService.for_root(self.context.root)
        res = svc.search("麒麟", scope="formal", mode="hybrid", limit=3)
        self.assertFalse(db_path.exists())
        self.assertEqual(1, len(res["results"]))
        # Vector fallback_reason must stay intact, while FTS5 fallback lives under scan.index.
        self.assertEqual("该目录调用未连接向量索引", res["fallback_reason"])
        self.assertEqual("index_missing", res["scan"]["index"]["fallback_reason"])

    def test_protected_paths_never_indexed_and_watcher_only_enqueues(self):
        protected_md = self.context.protected_root / "objects" / "ab" / "cd" / "secret.md"
        protected_md.parent.mkdir(parents=True, exist_ok=True)
        protected_md.write_text("# 绝密\n\nTOPSECRET_PROTECTED_TOKEN\n", encoding="utf-8")
        passage_index.reconcile_all(self.context)
        db_path = passage_index.index_db_path(self.context)
        conn = sqlite3.connect(str(db_path))
        try:
            paths = [row[0] for row in conn.execute("SELECT path FROM files").fetchall()]
            self.assertFalse(any("protected" in p or ".jiedu" in p for p in paths))
        finally:
            conn.close()
        db_path.unlink()

        # Watcher must only enqueue to queue/passage-updates.json and never create passages-v1.sqlite3.
        note = self.context.knowledge / "watched.md"
        note.write_text("# 监听\n\n监听入队标记凤凰。\n", encoding="utf-8")
        handler = watcher.Handler()
        fake_event = types.SimpleNamespace(
            event_type="created",
            is_directory=False,
            src_path=str(note),
            dest_path=None,
        )
        with patch.object(watcher, "VAULT", self.context.root), patch.object(
            watcher, "active_workspace", return_value=self.context
        ):
            handler.on_any_event(fake_event)
        self.assertFalse(db_path.exists())
        self.assertTrue(passage_index.queue_path(self.context).is_file())
        drained = passage_index.drain_queue(self.context, force=True)
        self.assertEqual("drained", drained["status"])
        self.assertTrue(db_path.is_file())
        hit = search_scope("凤凰", scope="formal", context=self.context, limit=3)
        self.assertEqual(["03_知识/watched.md"], [r["source_path"] for r in hit["results"]])

    def test_short_shell_035x_downweight_hybrid_rrf_exemption_and_selection_invariance(self):
        # Short shell: 1 user message, < 80 chars.
        shell_conv = _write_archive_session(
            self.context,
            "001_shell",
            "s-shell",
            [("user", "切库，冷启动诊断码")],
        )
        # Normal conversation: user + assistant, >= 80 chars.
        normal_conv = _write_archive_session(
            self.context,
            "002_normal",
            "s-normal",
            [
                ("user", "我们需要完整评审一次切库流程，确认回滚窗口、索引清理与连接关闭策略。"),
                ("assistant", "收到。切库前先暂停后台写入并校验版本，切库后验证全部只读连接已释放且状态一致，确保业务零中断。"),
            ],
        )
        sel_before = evidence_selection_status(self.context)
        self.assertEqual(2, sel_before["selected"])

        passage_index.reconcile_scope(self.context, "evidence")
        sel_after = evidence_selection_status(self.context)
        self.assertEqual(sel_before, sel_after)

        # Short query (2 chars: "切库") -> short shell is downweighted by 0.35x and ranks strictly below normal.
        kw = search_scope("切库", scope="evidence", context=self.context, limit=5)
        self.assertGreaterEqual(len(kw["results"]), 2)
        self.assertEqual("normal", kw["results"][0]["session_shape"])
        self.assertEqual("short_shell", kw["results"][-1]["session_shape"])
        self.assertGreater(kw["results"][0]["score"], kw["results"][-1]["score"])

        # Hybrid RRF: even if vector ranks short shell #1 and normal #2, 0.35x downweighting puts normal #1.
        shell_rel = self.context.relative(shell_conv)
        normal_rel = self.context.relative(normal_conv)
        vec_hits = [
            {"source_path": shell_rel, "content": "切库，冷启动诊断码"},
            {"source_path": normal_rel, "content": "我们需要完整评审一次切库流程，确认回滚窗口、索引清理与连接关闭策略。"},
        ]
        hyb = search_scope("切库", scope="evidence", context=self.context, vector_hits=vec_hits, requested_mode="hybrid", limit=5)
        self.assertEqual(normal_rel, hyb["results"][0]["source_path"])
        self.assertEqual("normal", hyb["results"][0]["session_shape"])
        shell_row = next(r for r in hyb["results"] if r["source_path"] == shell_rel)
        self.assertEqual("short_shell", shell_row["session_shape"])
        self.assertGreater(hyb["results"][0]["score"], shell_row["score"])

        # Exact >=4-char phrase match ("冷启动诊断码") exempts short shell from 0.35x downweighting.
        exact_vec = [
            {"source_path": shell_rel, "content": "切库，冷启动诊断码"},
            {"source_path": normal_rel, "content": "我们需要完整评审一次切库流程，确认回滚窗口、索引清理与连接关闭策略。"},
        ]
        exempt_res = search_scope(
            "冷启动诊断码", scope="evidence", context=self.context, vector_hits=exact_vec, requested_mode="hybrid", limit=5
        )
        self.assertEqual(shell_rel, exempt_res["results"][0]["source_path"])
        self.assertEqual("short_shell", exempt_res["results"][0]["session_shape"])
        # Exact unpenalized RRF for rank #1 lexical + rank #1 vector is ~ 2 / 61 = 0.03278689.
        self.assertGreater(exempt_res["results"][0]["score"], 0.025)

    def test_600_evidence_sessions_performance_under_500ms_and_exact_selection(self):
        for i in range(599):
            if i % 10 == 0:
                _write_archive_session(self.context, f"sess_{i:04d}", f"sid-{i:04d}", [("user", f"空壳对话 {i}")])
            else:
                _write_archive_session(
                    self.context,
                    f"sess_{i:04d}",
                    f"sid-{i:04d}",
                    [
                        ("user", f"这是第 {i} 轮正常技术讨论，探讨知识库分区架构与同步策略。"),
                        ("assistant", f"第 {i} 轮回复：确认按照四范围隔离执行，保持原始留证完整可回溯。"),
                    ],
                )
        target_conv = _write_archive_session(
            self.context,
            "sess_0599_zzz",
            "sid-0599",
            [
                ("user", "请问终极核验口令天枢九号在哪里记录？"),
                ("assistant", "终极核验口令天枢九号已经登记在第六百号会话中，可供全范围索引毫秒级召回。"),
            ],
        )
        sel = evidence_selection_status(self.context)
        self.assertEqual(600, sel["selected"])

        rep = passage_index.reconcile_scope(self.context, "evidence")
        self.assertEqual("ready", rep["status"])
        self.assertEqual(600, rep["indexed"])

        # Warm one query, then time steady-state search across 600 sessions.
        _ = search_scope("天枢九号", scope="evidence", context=self.context, limit=5)
        t0 = time.perf_counter()
        res = search_scope("天枢九号", scope="evidence", context=self.context, limit=5)
        elapsed_ms = (time.perf_counter() - t0) * 1000.0
        self.assertEqual({self.context.relative(target_conv)}, {r["source_path"] for r in res["results"]})
        self.assertTrue(res["scan"]["complete"])
        self.assertEqual(600, res["scan"]["index"]["covered"])
        budget_ms = 1500.0 if os.environ.get("GITHUB_ACTIONS") else 500.0
        self.assertLess(elapsed_ms, budget_ms, f"600-session evidence search took {elapsed_ms:.1f}ms (budget {budget_ms:.0f}ms)")

    def test_uri_special_chars_hash_and_percent_read_only_no_stray_file(self):
        # P0-1 regression: paths with '#' (vault#1) and '%20' (foo%20bar) must open RO cleanly
        # without truncating URI fragment or creating stray files in the parent directory.
        parent = self.root / "special_parent"
        parent.mkdir(parents=True, exist_ok=True)
        for dirname, token in (("vault#1", "哈希路径标记一"), ("foo%20bar", "百分路径标记二")):
            ctx = initialize_workspace(parent / dirname)
            (ctx.knowledge / "doc.md").write_text(f"# 特殊路径\n\n验证词：{token}。\n", encoding="utf-8")
            rep = passage_index.reconcile_scope(ctx, "formal")
            self.assertEqual("ready", rep["status"])
            res = search_scope(token, scope="formal", context=ctx, limit=3)
            self.assertEqual("ready", res["scan"]["index"]["state"])
            self.assertEqual(["03_知识/doc.md"], [r["source_path"] for r in res["results"]])
            # Ensure no stray file like 'vault' was created in parent directory.
            stray_files = [p.name for p in parent.iterdir() if p.is_file()]
            self.assertEqual([], stray_files, f"Stray files created in parent for {dirname}: {stray_files}")
            # Ensure handle is closed on non-sqlite3 BaseException during _open_read.
            db_path = passage_index.index_db_path(ctx)
            with patch.object(passage_index, "_meta_matches", side_effect=RuntimeError("boom")):
                with self.assertRaises(RuntimeError):
                    passage_index._open_read(ctx)
            # If the handle leaked on Windows, unlink() would raise PermissionError.
            db_path.unlink()
            self.assertFalse(db_path.exists())

    def test_open_write_under_exclusive_lock_never_deletes_healthy_db(self):
        # P0-2 regression: transient 'database is locked' must NOT trigger _remove_db_files().
        (self.context.knowledge / "healthy.md").write_text("# 健康库\n\n并发锁保护词磐石。\n", encoding="utf-8")
        rep = passage_index.reconcile_scope(self.context, "formal")
        self.assertEqual("ready", rep["status"])
        db_path = passage_index.index_db_path(self.context)
        size_before = db_path.stat().st_size

        locker = sqlite3.connect(str(db_path), isolation_level=None)
        try:
            locker.execute("BEGIN EXCLUSIVE")
            # Genuine SQLite lock contention (no _init_schema mock): _open_write must raise
            # OperationalError("database is locked") and leave the healthy DB completely untouched.
            with self.assertRaises(sqlite3.OperationalError):
                passage_index._open_write(self.context)

            # Healthy DB file MUST still exist and keep intact size.
            self.assertTrue(db_path.is_file())
            self.assertEqual(size_before, db_path.stat().st_size)
        finally:
            locker.execute("ROLLBACK")
            locker.close()

        # After releasing the exclusive lock, existing healthy index still serves queries.
        hit = search_scope("磐石", scope="formal", context=self.context, limit=3)
        self.assertEqual("ready", hit["scan"]["index"]["state"])
        self.assertEqual(["03_知识/healthy.md"], [r["source_path"] for r in hit["results"]])

    def test_long_cjk_natural_queries_with_fts5_enabled_no_zero_recall_or_noise_flood(self):
        # P1-1 regression A: exact reproduction of test_passage_retrieval.py:96 with FTS5 active.
        current = self.context.projects / "航灯" / "进度记录.md"
        current.parent.mkdir(parents=True, exist_ok=True)
        current.write_text(
            "---\nproject: 航灯\ndocument_role: current_snapshot\nvalid_from: 2026-09-21\n---\n"
            "# 进度\n\n导出方案现在采用 JSONL。\n",
            encoding="utf-8",
        )
        old = self.context.projects / "航灯" / "方案记录.md"
        old.write_text(
            "---\nproject: 航灯\ndocument_role: historical_record\nvalid_until: 2026-09-20\n"
            "superseded_by: 02_项目/航灯/进度记录.md\n---\n"
            "# 方案\n\n导出方案采用 XML。\n",
            encoding="utf-8",
        )
        passage_index.reconcile_scope(self.context, "formal")
        allowed_hd = [current, old]
        recalled_hd = passage_index.recall_candidates(self.context, "formal", "航灯导出方案采用什么", allowed_hd)["fts_paths"]
        self.assertEqual({"02_项目/航灯/进度记录.md", "02_项目/航灯/方案记录.md"}, set(recalled_hd))

        svc = RetrievalService(self.context, vector_backend=False)
        latest = svc.search("航灯导出方案采用什么", mode="keyword", limit=2, as_of="2026-09-25")
        self.assertEqual("ready", latest["scan"]["index"]["state"])
        self.assertEqual("current_snapshot", latest["results"][0]["document_role"])
        self.assertIn("JSONL", latest["results"][0]["content"])

        # P1-1 regression B: "如何实现在线同步机制" amidst 90 noisy "实际/实验/实施" docs must not emit '"实"*'
        # and must reliably recall the tail target document.
        compiled = passage_index.build_fts_query("如何实现在线同步机制")
        self.assertNotIn('"实"*', compiled["clauses"])
        noise_dir = self.context.knowledge / "noise"
        noise_dir.mkdir(parents=True, exist_ok=True)
        for i in range(90):
            (noise_dir / f"a_noise_{i:03d}.md").write_text(
                f"# 实际实验实施 {i}\n\n实际情况需要多次实验并分批实施验证，实验记录编号 {i}。\n",
                encoding="utf-8",
            )
        target = noise_dir / "zzz_target.md"
        target.write_text("# 同步架构\n\n本模块负责实现在线同步机制，保障多端一致性。\n", encoding="utf-8")
        passage_index.reconcile_scope(self.context, "formal")

        res_sync = search_scope("如何实现在线同步机制", scope="formal", context=self.context, limit=5)
        self.assertEqual("ready", res_sync["scan"]["index"]["state"])
        self.assertTrue(res_sync["results"])
        self.assertEqual("03_知识/noise/zzz_target.md", res_sync["results"][0]["source_path"])

        # Long >=34-char unique CJK queries must preserve BOTH head and tail 2-grams (no double _spread_order drop).
        for long_q, head_g, tail_g in (
            ("航灯导出模块在多工作区并发只读访问场景下的回滚事务保护与连接句柄释放", '"航灯"', '"释放"'),
            ("紫微星关于本地知识库检索引擎在多端同步场景下的容错回退策略与性能评估核", '"紫微"', '"估核"'),
        ):
            compiled_long = passage_index.build_fts_query(long_q)
            self.assertLessEqual(len(compiled_long["clauses"]), passage_index.MAX_FTS_QUERY_CLAUSES)
            self.assertIn(head_g, compiled_long["clauses"])
            self.assertIn(tail_g, compiled_long["clauses"])

    def test_short_shell_template_words_never_bypass_downweight(self):
        # P1-2 regression: template words ("user", "message", "conversation", "assistant") from
        # conversation.md / MESSAGE m1｜USER headings must NOT exempt short shells from 0.35x downweighting.
        shell_conv = _write_archive_session(
            self.context,
            "001_shell_tpl",
            "s-shell-tpl",
            [("user", "切库，冷启动诊断码")],
        )
        normal_conv = _write_archive_session(
            self.context,
            "002_normal_tpl",
            "s-normal-tpl",
            [
                ("user", "我们需要完整评审一次切库流程，确认回滚窗口、索引清理与连接关闭策略。"),
                ("assistant", "收到。切库前先暂停后台写入并校验版本，切库后验证全部只读连接已释放且状态一致，确保业务零中断。"),
            ],
        )
        passage_index.reconcile_scope(self.context, "evidence")
        shell_rel = self.context.relative(shell_conv)
        normal_rel = self.context.relative(normal_conv)
        vec_hits = [
            {"source_path": shell_rel, "content": "切库，冷启动诊断码"},
            {"source_path": normal_rel, "content": "我们需要完整评审一次切库流程，确认回滚窗口、索引清理与连接关闭策略。"},
        ]

        for template_query in ("切库 user", "切库 message", "切库 conversation", "切库 assistant"):
            with self.subTest(query=template_query):
                res = search_scope(
                    template_query,
                    scope="evidence",
                    context=self.context,
                    vector_hits=vec_hits,
                    requested_mode="hybrid",
                    limit=5,
                )
                self.assertEqual(normal_rel, res["results"][0]["source_path"])
                self.assertEqual("normal", res["results"][0]["session_shape"])
                shell_row = next(r for r in res["results"] if r["source_path"] == shell_rel)
                self.assertEqual("short_shell", shell_row["session_shape"])
                self.assertGreater(res["results"][0]["score"], shell_row["score"])

        # True >=4-char body phrase still exempts short shell cleanly.
        res_exempt = search_scope(
            "冷启动诊断码",
            scope="evidence",
            context=self.context,
            vector_hits=vec_hits,
            requested_mode="hybrid",
            limit=5,
        )
        self.assertEqual(shell_rel, res_exempt["results"][0]["source_path"])
        self.assertGreater(res_exempt["results"][0]["score"], 0.025)

    def test_p2_hardening_settings_path_validation_query_len_source_type_and_off_queue(self):
        # P2-1: non-dict falsy values for "search" must raise ValueError in bridge_settings.
        settings_file = self.root / "p2-settings.json"
        for bad_val in ([], "", 0, False, None):
            with self.subTest(bad_search=bad_val):
                with self.assertRaises(ValueError):
                    bridge_settings.save_settings({"search": bad_val}, path=settings_file)

        # P2-2: _scope_for_relative rejects drive paths, leading slashes, traversal, and '//' empty segments.
        for bad_rel in ("C:/Windows/win.ini", "C:\\Windows\\win.ini", "/etc/passwd", "03_知识//a.md", "03_知识/../x.md", "./a.md", "03_知识/a.md/"):
            with self.subTest(bad_rel=bad_rel):
                self.assertIsNone(passage_index._scope_for_relative(bad_rel))
        self.assertEqual("formal", passage_index._scope_for_relative("03_知识/a.md"))

        # P2-3: >500-char query raises ValueError without invoking recall_candidates.
        with patch.object(passage_index, "recall_candidates", side_effect=AssertionError("should not call FTS")):
            with self.assertRaises(ValueError):
                search_scope("超" * 501, scope="formal", context=self.context)

        # P2-4: source_type pushdown prevents Top-64 starvation for derived_document and formal_core.
        bulk_dir = self.context.knowledge / "st_bulk"
        bulk_dir.mkdir(parents=True, exist_ok=True)
        for i in range(90):
            (bulk_dir / f"v_{i:03d}.md").write_text(f"# 普通 {i}\n\n共同召回暗号赤霄剑 {i}。\n", encoding="utf-8")
        derived = bulk_dir / "zzz_derived.md"
        derived.write_text("---\njiedu_derived: true\n---\n# 派生\n\n共同召回暗号赤霄剑 派生正文。\n", encoding="utf-8")
        core_doc = self.context.system / "zzz_core.md"
        core_doc.write_text("# 核心规则\n\n共同召回暗号赤霄剑 系统规则。\n", encoding="utf-8")
        passage_index.reconcile_scope(self.context, "formal")

        res_derived = search_scope("赤霄剑", scope="formal", context=self.context, source_type="derived_document", limit=5)
        self.assertEqual(["03_知识/st_bulk/zzz_derived.md"], [r["source_path"] for r in res_derived["results"]])
        res_core = search_scope("赤霄剑", scope="formal", context=self.context, source_type="formal_core", limit=5)
        self.assertEqual(["00_系统/zzz_core.md"], [r["source_path"] for r in res_core["results"]])

        # P2-6: when search.index_engine=off, enqueue coalesces to single '*' entry and reconciles once re-enabled.
        ctx_off = initialize_workspace(self.root / "vault_off_queue")
        (ctx_off.knowledge / "new_doc.md").write_text("# 关停队列\n\n队列收敛词玉衡。\n", encoding="utf-8")
        with patch.dict(os.environ, {"KNOWLEDGE_BRIDGE_SEARCH_INDEX_ENGINE": "off"}):
            for i in range(25):
                passage_index.enqueue([f"03_知识/f_{i}.md"], context=ctx_off)
            qdata = json.loads(passage_index.queue_path(ctx_off).read_text("utf-8"))
            self.assertEqual(["*"], list(qdata["pending"].keys()))
        with patch.dict(os.environ, {"KNOWLEDGE_BRIDGE_SEARCH_INDEX_ENGINE": "auto"}):
            drained = passage_index.drain_queue(ctx_off, force=True)
            self.assertEqual("reconciled", drained["status"])
            hit_off = search_scope("玉衡", scope="formal", context=ctx_off, limit=3)
            self.assertEqual(["03_知识/new_doc.md"], [r["source_path"] for r in hit_off["results"]])

    def test_folder_project_pushdown_scan_cap_truncation_and_dirty_file_priority(self):
        # 1. High-frequency term saturating MAX_FTS_PASSAGE_SCAN in unrelated directories must NEVER
        #    starve folder / project / formal_core filtered recall.
        noise_dir = self.context.knowledge / "noise_flood"
        noise_dir.mkdir(parents=True, exist_ok=True)
        for i in range(40):
            paras = "\n\n".join(f"第 {j} 段：通用架构高频干扰内容编号 {i}-{j}。" for j in range(6))
            (noise_dir / f"a_noise_{i:03d}.md").write_text(f"# 干扰 {i}\n\n{paras}\n", encoding="utf-8")

        target_dir = self.context.knowledge / "target_sub"
        target_dir.mkdir(parents=True, exist_ok=True)
        (target_dir / "zzz_hit.md").write_text("# 目标目录\n\n通用架构目标子目录核心记录。\n", encoding="utf-8")

        proj_dir = self.context.projects / "星桥"
        proj_dir.mkdir(parents=True, exist_ok=True)
        (proj_dir / "plan.md").write_text("# 星桥计划\n\n通用架构星桥项目落地规范。\n", encoding="utf-8")

        (self.context.system / "core_rule.md").write_text("# 核心规则\n\n通用架构系统级红线。\n", encoding="utf-8")

        passage_index.reconcile_scope(self.context, "formal")
        with patch.object(passage_index, "MAX_FTS_PASSAGE_SCAN", 30):
            res_folder = search_scope("通用架构", scope="formal", context=self.context, folder="03_知识/target_sub", limit=5)
            self.assertEqual(["03_知识/target_sub/zzz_hit.md"], [r["source_path"] for r in res_folder["results"]])
            self.assertEqual("ready", res_folder["scan"]["index"]["state"])
            self.assertTrue(res_folder["scan"]["complete"])

            res_proj = search_scope("通用架构", scope="formal", context=self.context, project="星桥", limit=5)
            self.assertEqual(["02_项目/星桥/plan.md"], [r["source_path"] for r in res_proj["results"]])
            self.assertEqual("ready", res_proj["scan"]["index"]["state"])

            res_core = search_scope("通用架构", scope="formal", context=self.context, source_type="formal_core", limit=5)
            self.assertEqual(["00_系统/core_rule.md"], [r["source_path"] for r in res_core["results"]])
            self.assertEqual("ready", res_core["scan"]["index"]["state"])

        # 2. Genuine MAX_FTS_PASSAGE_SCAN truncation inside a filtered folder MUST NOT silently return
        #    0 hits or falsely report complete=True; it degrades to scoped disk scan and recalls tail file.
        capped_dir = self.context.knowledge / "capped_dir"
        capped_dir.mkdir(parents=True, exist_ok=True)
        giant_paras = "\n\n".join(f"重复段 {k}：云台截断专有词 云台截断专有词。" for k in range(25))
        (capped_dir / "aaa_giant.md").write_text(f"# 巨文\n\n{giant_paras}\n", encoding="utf-8")
        (capped_dir / "zzz_tail.md").write_text(
            "# 尾文\n\n" + ("普通无关背景填充内容。\n\n" * 10) + "末尾包含一次云台截断专有词。\n",
            encoding="utf-8",
        )
        passage_index.reconcile_scope(self.context, "formal")
        with patch.object(passage_index, "MAX_FTS_PASSAGE_SCAN", 10):
            rec = passage_index.recall_candidates(
                self.context,
                "formal",
                "云台截断专有词",
                [capped_dir / "aaa_giant.md", capped_dir / "zzz_tail.md"],
                folder="03_知识/capped_dir",
            )
            self.assertFalse(rec["used"])
            self.assertEqual("truncated", rec["state"])
            self.assertEqual("fts_scan_cap_truncated", rec["fallback_reason"])
            res_cap = search_scope("云台截断专有词", scope="formal", context=self.context, folder="03_知识/capped_dir", limit=5)
            self.assertEqual(
                {"03_知识/capped_dir/aaa_giant.md", "03_知识/capped_dir/zzz_tail.md"},
                {r["source_path"] for r in res_cap["results"]},
            )
            self.assertEqual("fts_scan_cap_truncated", res_cap["scan"]["index"]["fallback_reason"])

        # 3. Newly written dirty_files MUST be prioritized ahead of fts_files under MAX_FILES & MAX_SCAN_BYTES.
        prio_dir = self.context.knowledge / "dirty_prio"
        prio_dir.mkdir(parents=True, exist_ok=True)
        for i in range(15):
            (prio_dir / f"a_indexed_{i:02d}.md").write_text(
                f"# 已索引 {i}\n\n" + ("星海优先暗号。\n" * 40),
                encoding="utf-8",
            )
        passage_index.reconcile_scope(self.context, "formal")
        dirty_doc = prio_dir / "zzz_brand_new_dirty.md"
        dirty_doc.write_text("# 新写脏文件\n\n星海优先暗号 与 专属新词北斗九星。\n", encoding="utf-8")

        with patch.object(passage_search, "MAX_FILES", 3):
            res_dirty = search_scope("星海优先暗号", scope="formal", context=self.context, folder="03_知识/dirty_prio", limit=5)
        self.assertEqual(1, res_dirty["scan"]["index"]["dirty_scanned"])
        self.assertEqual(0, res_dirty["scan"]["index"]["dirty_skipped"])
        self.assertIn("03_知识/dirty_prio/zzz_brand_new_dirty.md", [r["source_path"] for r in res_dirty["results"]])

        with patch.object(passage_search, "MAX_SCAN_BYTES", 2048):
            res_bytes = search_scope("星海优先暗号", scope="formal", context=self.context, folder="03_知识/dirty_prio", limit=5)
        self.assertEqual(1, res_bytes["scan"]["index"]["dirty_scanned"])
        self.assertEqual(0, res_bytes["scan"]["index"]["dirty_skipped"])
        self.assertIn("03_知识/dirty_prio/zzz_brand_new_dirty.md", [r["source_path"] for r in res_bytes["results"]])

    def test_unfiltered_scan_cap_over_128_files_reports_truncated_never_complete(self):
        # P1 audit regression: unfiltered query hitting MAX_FTS_PASSAGE_SCAN across >128 distinct files
        # MUST still report truncated=True and scan.complete=False even after early break at target_keep.
        wide_ctx = initialize_workspace(self.root / "vault_wide_cap")
        wide_dir = wide_ctx.knowledge / "wide"
        wide_dir.mkdir(parents=True, exist_ok=True)
        for i in range(160):
            (wide_dir / f"doc_{i:03d}.md").write_text(
                f"# 宽表文档 {i}\n\n全局宽表撞限词 第 {i} 号记录。\n",
                encoding="utf-8",
            )
        rep = passage_index.reconcile_scope(wide_ctx, "formal")
        self.assertEqual("ready", rep["status"])
        self.assertEqual(160, rep["indexed"])

        # Cap=140 (< 160 total matches, > 128 first-batch size): early break MUST NOT hide truncation.
        with patch.object(passage_index, "MAX_FTS_PASSAGE_SCAN", 140):
            res_trunc = search_scope("全局宽表撞限词", scope="formal", context=wide_ctx, limit=5)
        self.assertEqual(5, len(res_trunc["results"]))
        self.assertFalse(res_trunc["scan"]["complete"])
        self.assertTrue(res_trunc["scan"]["index"].get("truncated"))
        self.assertGreaterEqual(res_trunc["scan"]["omitted"].get("fts_scan_cap", 0), 1)

        # Cap=160 (exact match count, no row dropped): MUST report complete=True without false truncation.
        with patch.object(passage_index, "MAX_FTS_PASSAGE_SCAN", 160):
            res_exact = search_scope("全局宽表撞限词", scope="formal", context=wide_ctx, limit=5)
        self.assertEqual(5, len(res_exact["results"]))
        self.assertTrue(res_exact["scan"]["complete"])
        self.assertNotIn("truncated", res_exact["scan"]["index"])
        self.assertNotIn("fts_scan_cap", res_exact["scan"]["omitted"])


if __name__ == "__main__":
    unittest.main()
