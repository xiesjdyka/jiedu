import json
import tempfile
import threading
import unittest
from contextlib import ExitStack
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from fastapi import HTTPException

from knowledge_bridge import core, memory_pipeline as memory, production_writer, session_archive, web
from knowledge_bridge.client_access import ClientIdentityRegistry, ClientPermissionService
from knowledge_bridge.knowledge_wiki import KnowledgeWiki
from knowledge_bridge.organizer import Organizer
from knowledge_bridge.wiki_snapshots import WikiSnapshots
from knowledge_bridge.workspace import initialize_workspace
from knowledge_bridge.writer_core import Writer, extract_section, replace_section, section_hash, section_hash_matches, sha


class SectionBoundaryTests(unittest.TestCase):
    def test_preserve_adjacent_headings_and_both_section_hashes(self):
        prefix = "# 项目\r\n\r\n## 进度\r\n"
        raw = "旧进度\r\n\r\n"
        for heading in ("  ## 人工备注", "   # 附录", "##\t备注", "##"):
            with self.subTest(heading=heading):
                tail = heading + "\r\n保留这段。\r\n"
                original = prefix + raw + tail
                self.assertEqual("旧进度", extract_section(original, "进度"))
                for body in (raw, raw.strip()):
                    self.assertTrue(section_hash_matches(original, "进度", sha(body.encode())))
                self.assertEqual(prefix + "完成\r\n\r\n" + tail, replace_section(original, "进度", "完成"))
        self.assertEqual("旧进度", extract_section("## 进度\n旧进度\r## 备注\r保留。", "进度"))

    def test_headings_in_fenced_examples_are_not_boundaries(self):
        for fence in ("~~~~", "````"):
            with self.subTest(fence=fence):
                example = f"  {fence}python\n# 注释\n{fence[:3]}\n## 进度\n{fence}\n"
                original = "## 进度\n" + example + "\n## 备注\n保留。"
                self.assertEqual(example.strip(), extract_section(original, "进度"))
                self.assertEqual("## 进度\n完成\n\n## 备注\n保留。", replace_section(original, "进度", "完成"))
                self.assertEqual(example.strip(), extract_section(replace_section(original, "进度", example), "进度"))

    def test_ambiguous_or_unclosed_sections_are_rejected(self):
        original = "## 进度\n旧进度\n## 备注\n保留。"
        for body in ("内容\n  ## 另一节", "    # 标题", "内容\n~~~python\nprint(1)"):
            with self.subTest(body=body), self.assertRaises(ValueError):
                replace_section(original, "进度", body)
        with self.assertRaises(ValueError):
            replace_section(original + "\n  ## 进度\n重复", "进度", "完成")
        with self.assertRaises(ValueError):
            replace_section(original, " 备注", "完成")


class Phase1BLineTests(unittest.TestCase):
    def setUp(self):
        self.stack = ExitStack()
        self.addCleanup(self.stack.close)
        self.base = Path(self.stack.enter_context(tempfile.TemporaryDirectory()))
        self.context = initialize_workspace(self.base / "vault")
        self.registry = ClientIdentityRegistry(self.context, self.base / "machine")
        self.permissions = ClientPermissionService(self.registry)
        created = self.registry.create("bline_fixture", "B-Line fixture", "test", "stdio")
        self.client = created["internal_id"]
        self.identity = self.registry.authenticate("bline_fixture", created["secret"])
        self.manager = SimpleNamespace(_lock=threading.RLock(), protection_session_id="fixture", storage_enabled=False)
        for scope in ["formal", "evidence"]:
            for op in ["search", "read"]:
                self.permissions.set_policy(self.client, scope, op, "allow")
        self.permissions.set_policy(self.client, "formal", "submit_candidate", "allow")
        for key, value in [
            ("client_registry", self.registry),
            ("client_permissions", self.permissions),
            ("protection_control", self.manager),
        ]:
            self.stack.enter_context(patch.object(web.app.state, key, value, create=True))
        for name in ["CANDIDATE_EVENTS", "STAGING_EVENTS", "AUDIT_EVENTS"]:
            self.stack.enter_context(patch.object(memory, name, self.base / (name + ".jsonl")))
        self.stack.enter_context(patch.object(web, "active_workspace", return_value=self.context))
        self.stack.enter_context(patch.object(web, "_client_services", return_value=(self.registry, self.permissions)))
        self.stack.enter_context(patch.object(web, "_protection_manager", return_value=self.manager))
        self.stack.enter_context(patch.object(web, "_http_client_identity", side_effect=lambda _: self.identity))
        self.stack.enter_context(patch.object(web, "_owner_read"))
        self.stack.enter_context(patch.object(web, "_owner"))
        self.stack.enter_context(
            patch.multiple(
                production_writer,
                VAULT=self.context.root,
                REAL_VERSIONS=self.context.versions / "formal-memory",
            )
        )
        self.source = "90_原始档案/测试/讨论.md"
        src_path = self.context.root / self.source
        src_path.parent.mkdir(parents=True, exist_ok=True)
        src_path.write_text("第一条讨论：决定采用分章节补丁。\n第二条讨论：新增演进历史沉淀。\n", "utf-8")

    def call_org(self, action, payload):
        return web.api_external_organizer(action, None, payload)

    def read_source_ev(self, path, request_id, byte_start=0, byte_end=None):
        scope = "evidence" if path.startswith("90_") else "formal"
        job = self.call_org("start", {"scope": scope, "folder": str(Path(path).parent).replace("\\", "/"), "request_id": request_id})
        page = self.call_org("read", {"job_id": job["job_id"], "source_path": path})
        raw = page["content"].encode("utf-8")
        end = byte_end if byte_end is not None else len(raw)
        quote = raw[byte_start:end].decode("utf-8")
        return {"source_path": path, "version": page["version"], "byte_start": byte_start, "byte_end": end, "quote": quote}

    # --- Task 1: patch_section over >128 KiB file + dual-target archive atomicity ---
    def test_patch_section_over_128kib_and_dual_target_archive_and_rollback(self):
        target_rel = "02_项目/示例项目/当前状态.md"
        archive_rel = "02_项目/示例项目/演进历史.md"
        target_path = self.context.root / target_rel
        target_path.parent.mkdir(parents=True, exist_ok=True)
        filler = ("这是超过128KiB的既有历史背景说明，用于验证局部补丁不受整文件大小限制。\n" * 1600)
        initial_md = f"# 示例项目\n\n## 当前进展\n\n旧进展：初版已完成。\n\n## 历史背景\n\n{filler}"
        target_path.write_text(initial_md, "utf-8")
        self.assertGreater(target_path.stat().st_size, 131072)

        sec_hash = section_hash(initial_md, "当前进展")
        ev = self.read_source_ev(self.source, "read-src-1")

        # H2 injection must be rejected
        with self.assertRaises(HTTPException):
            self.call_org("submit", {
                "target_path": target_rel,
                "proposed_content": "合法正文\n## 注入标题\n非法内容",
                "reason": "注入测试",
                "evidence": [ev],
                "action": "patch_section",
                "section": "当前进展",
                "expected_section_hash": sec_hash,
                "request_id": "inject-h2",
            })

        # Valid patch_section with archive_previous_to on >128 KiB file
        res = self.call_org("submit", {
            "target_path": target_rel,
            "proposed_content": "新进展：已支持章节补丁与演进历史联动。",
            "reason": "更新当前进展",
            "evidence": [ev],
            "action": "patch_section",
            "section": "当前进展",
            "expected_section_hash": sec_hash,
            "archive_previous_to": archive_rel,
            "request_id": "patch-1",
        })
        self.assertTrue(res["candidate_created"])
        cid = res["candidate_id"]

        # Modifying an UNRELATED section must NOT invalidate the pending patch_section candidate
        modified_unrelated = initial_md.replace("初版已完成", "初版已完成") + "\n追加一条无关背景。\n"
        target_path.write_text(modified_unrelated, "utf-8")
        cand = memory.candidate_source(cid)
        self.assertEqual("reviewable", web._candidate_readiness(cand)["state"])

        preview = web._candidate_preview(cand)
        self.assertIn("secondary", preview)
        self.assertEqual(archive_rel, preview["secondary"]["relative_target"])
        self.assertIn("旧进展：初版已完成。", preview["secondary"]["proposed"])
        self.assertIn(self.source, preview["secondary"]["proposed"])

        # Atomicity check: if secondary write fails, primary must be rolled back
        writer = production_writer.writer("production")
        before_bytes = target_path.read_bytes()
        real_atomic = __import__("knowledge_bridge.writer_core", fromlist=["atomic"]).atomic
        call_count = {"n": 0}

        def failing_secondary(path_arg, raw_arg):
            if Path(path_arg).resolve() == (self.context.root / archive_rel).resolve():
                call_count["n"] += 1
                raise OSError("simulated secondary disk failure")
            return real_atomic(path_arg, raw_arg)

        with patch("knowledge_bridge.writer_core.atomic", side_effect=failing_secondary):
            with self.assertRaises(OSError):
                writer.apply(preview, owner_confirmed=True)
        self.assertEqual(1, call_count["n"])
        self.assertEqual(before_bytes, target_path.read_bytes())
        self.assertFalse((self.context.root / archive_rel).exists())

        # Now apply cleanly via candidate apply flow
        preview2 = web._candidate_preview(cand)
        apply_req = web.CandidateWriteApplyRequest(preview=preview2, owner_confirmed=True, review_uncertainties=False)
        applied = web.api_candidate_writer_apply.__wrapped__(cid, apply_req, http_request=None)
        self.assertTrue(applied["written"])

        updated_text = target_path.read_text("utf-8")
        self.assertEqual("新进展：已支持章节补丁与演进历史联动。", extract_section(updated_text, "当前进展"))
        self.assertIn("追加一条无关背景。", updated_text)
        archive_text = (self.context.root / archive_rel).read_text("utf-8")
        self.assertIn("旧进展：初版已完成。", archive_text)
        self.assertIn(target_rel, archive_text)

        # Undo restores both primary and secondary
        undo_res = writer.undo(applied["version"], owner_confirmed=True)
        self.assertTrue(undo_res["undone"])
        self.assertEqual(before_bytes, target_path.read_bytes())
        self.assertFalse((self.context.root / archive_rel).exists())

    # --- Task 2: merge_key in-place merge & no avalanche on unrelated permission change ---
    def test_merge_key_in_place_and_unrelated_permission_does_not_expire(self):
        target_rel = "02_项目/示例项目/当前状态.md"
        target_path = self.context.root / target_rel
        target_path.parent.mkdir(parents=True, exist_ok=True)
        md = "# 示例项目\n\n## 当前进展\n\n初始内容。\n"
        target_path.write_text(md, "utf-8")
        sec_hash = section_hash(md, "当前进展")

        raw_src = (self.context.root / self.source).read_bytes()
        split_at = raw_src.index(b"\n") + 1
        ev1 = self.read_source_ev(self.source, "merge-read-1", 0, split_at)
        ev2 = self.read_source_ev(self.source, "merge-read-2", split_at, len(raw_src))

        first = self.call_org("submit", {
            "target_path": target_rel,
            "proposed_content": "第一次进展：已确认分章节补丁。",
            "reason": "记录第一次讨论",
            "evidence": [ev1],
            "action": "patch_section",
            "section": "当前进展",
            "expected_section_hash": sec_hash,
            "merge_key": "phase1-progress",
            "request_id": "merge-req-1",
        })
        self.assertTrue(first["candidate_created"])

        second = self.call_org("submit", {
            "target_path": target_rel,
            "proposed_content": "第二次进展：已确认分章节补丁与演进沉淀。",
            "reason": "续并第二次讨论",
            "evidence": [ev2],
            "action": "patch_section",
            "section": "当前进展",
            "expected_section_hash": sec_hash,
            "merge_key": "phase1-progress",
            "request_id": "merge-req-2",
        })
        self.assertFalse(second["candidate_created"])
        self.assertTrue(second.get("candidate_merged"))
        self.assertEqual(first["candidate_id"], second["candidate_id"])
        self.assertEqual(1, len(memory.list_candidates(status="pending")))

        merged_cand = memory.candidate_source(first["candidate_id"])
        self.assertEqual(2, len(merged_cand["evidence"]))
        self.assertIn("演进沉淀", merged_cand["content"])

        # Idempotent retry of merge-req-2
        retry = self.call_org("submit", {
            "target_path": target_rel,
            "proposed_content": "第二次进展：已确认分章节补丁与演进沉淀。",
            "reason": "续并第二次讨论",
            "evidence": [ev2],
            "action": "patch_section",
            "section": "当前进展",
            "expected_section_hash": sec_hash,
            "merge_key": "phase1-progress",
            "request_id": "merge-req-2",
        })
        self.assertEqual(first["candidate_id"], retry["candidate_id"])

        # Unrelated permission change (protected/read_protected) must NOT expire candidate
        self.permissions.set_policy(self.client, "protected", "read_protected", "deny")
        self.assertEqual("reviewable", web._candidate_readiness(merged_cand)["state"])
        self.assertIn("diff", web._candidate_preview(merged_cand))

        # Revoking formal/submit_candidate MUST block
        self.permissions.set_policy(self.client, "formal", "submit_candidate", "deny")
        self.assertEqual("needs_reorganization", web._candidate_readiness(merged_cand)["state"])
        with self.assertRaises(web.CandidateAuthorizationError):
            web._candidate_preview(merged_cand)

    def test_snapshot_append_window_survives_tail_append_and_unrelated_permission(self):
        target_rel = "02_项目/示例项目/当前状态.md"
        target_path = self.context.root / target_rel
        target_path.parent.mkdir(parents=True, exist_ok=True)
        target_path.write_text("# 示例项目\n\n旧内容。\n", "utf-8")

        frozen = WikiSnapshots(self.context).capture([self.source])
        job = Organizer(self.context).start(self.client, "evidence", "90_原始档案/测试", "snap-append-job", snapshots=frozen)
        page = self.call_org("read", {"job_id": job["job_id"], "source_path": self.source})
        ev = {k: page[k] for k in ("source_path", "version", "snapshot_id", "snapshot_job_id")} | {
            "byte_start": 0,
            "byte_end": page["returned_bytes"],
            "quote": page["content"],
        }

        # Tail append + unrelated permission change BEFORE submit
        src_file = self.context.root / self.source
        src_file.write_bytes(src_file.read_bytes() + "尾部追加的新消息。\n".encode("utf-8"))
        self.permissions.set_policy(self.client, "protected", "read_protected", "deny")

        res = self.call_org("submit", {
            "target_path": target_rel,
            "proposed_content": "# 示例项目\n\n新内容。\n",
            "reason": "快照尾部追加放行测试",
            "evidence": [ev],
            "action": "update",
            "expected_target_hash": sha(target_path.read_bytes()),
            "job_id": job["job_id"],
            "request_id": "snap-tail-ok",
        })
        cand = memory.candidate_source(res["candidate_id"])
        self.assertTrue(cand["provenance"].get("append_stable_window"))
        self.assertEqual("reviewable", web._candidate_readiness(cand)["state"])
        self.assertIn("diff", web._candidate_preview(cand))

    # --- Task 3: formal-memory version APIs & wiki/status page_role + version_count ---
    def test_writer_versions_api_and_wiki_page_roles(self):
        live_rel = "02_项目/示例项目/当前状态.md"
        evo_rel = "02_项目/示例项目/演进历史.md"
        hist_rel = "03_知识/历史归档.md"
        know_rel = "03_知识/普通知识.md"
        for rel_p, body in [
            (live_rel, "# 示例项目\n\n## 当前进展\n\n版本1。\n"),
            (hist_rel, "---\ndocument_role: historical_record\ndate: 2026-01-01\n---\n# 历史归档\n\n历史正文。\n"),
            (know_rel, "# 普通知识\n\n通用知识正文。\n"),
        ]:
            p = self.context.root / rel_p
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_text(body, "utf-8")

        writer = production_writer.writer("production")
        ev = self.read_source_ev(self.source, "ver-src")

        # Apply version 1 (update)
        p1 = writer.preview(
            live_rel, "更新v1", "# 示例项目\n\n## 当前进展\n\n版本2。\n", [ev],
            action="update", expected_hash=sha((self.context.root / live_rel).read_bytes()),
            context={"candidate_id": "mem_test_1", "reason": "首次更新"},
        )
        m1 = writer.apply(p1, owner_confirmed=True)

        # Apply version 2 (patch_section + archive_previous_to)
        live_text = (self.context.root / live_rel).read_text("utf-8")
        p2 = writer.preview(
            live_rel, "补丁v2", "版本3。", [ev],
            action="patch_section", section="当前进展",
            expected_section_hash=section_hash(live_text, "当前进展"),
            archive_previous_to=evo_rel,
            context={"candidate_id": "mem_test_2", "reason": "章节补丁更新"},
        )
        m2 = writer.apply(p2, owner_confirmed=True)

        listing = web.api_writer_versions(None, target_path=live_rel, limit=50)
        self.assertEqual(live_rel, listing["target_path"])
        self.assertEqual(2, listing["total"])
        self.assertEqual(2, len(listing["versions"]))
        self.assertEqual(m2["version"], listing["versions"][0]["version"])
        self.assertTrue(listing["versions"][0]["can_undo"])
        self.assertEqual("patch_section", listing["versions"][0]["action"])
        self.assertEqual("当前进展", listing["versions"][0]["section"])
        self.assertEqual("mem_test_2", listing["versions"][0]["candidate_id"])
        self.assertEqual(1, listing["versions"][0]["evidence_count"])
        self.assertFalse(listing["versions"][1]["can_undo"])

        detail = web.api_writer_version_detail(m2["version"], None)
        self.assertEqual(m2["version"], detail["version"])
        self.assertIn("diff", detail)
        self.assertEqual(1, len(detail["evidence"]))

        # Security: invalid version & path traversal rejected
        with self.assertRaises(HTTPException) as bad_ver:
            web.api_writer_version_detail("v_invalid", None)
        self.assertEqual(400, bad_ver.exception.status_code)
        with self.assertRaises(HTTPException) as bad_path:
            web.api_writer_versions(None, target_path="../outside.md", limit=50)
        self.assertEqual(400, bad_path.exception.status_code)

        # Wiki pages() includes page_role and version_count
        wiki = KnowledgeWiki(self.context)
        pages = {row["path"]: row for row in wiki.pages([])}
        self.assertEqual("live_state", pages[live_rel]["page_role"])
        self.assertEqual(2, pages[live_rel]["version_count"])
        self.assertEqual("evolution_log", pages[evo_rel]["page_role"])
        self.assertEqual(1, pages[evo_rel]["version_count"])
        self.assertEqual("historical_record", pages[hist_rel]["page_role"])
        self.assertEqual(0, pages[hist_rel]["version_count"])
        self.assertEqual("knowledge", pages[know_rel]["page_role"])

    # --- Task 4: High-latency optimizations consistency ---
    def test_index_freshness_metadata_cache_avoids_reread_until_changed(self):
        doc = self.context.root / "03_知识/缓存测试.md"
        doc.parent.mkdir(parents=True, exist_ok=True)
        doc.write_text("# 缓存测试\n\n初始正文。\n", "utf-8")

        with patch.object(core, "VAULT", self.context.root), \
             patch.object(core, "_WORKSPACE", self.context), \
             patch.object(core, "active_workspace", return_value=self.context), \
             patch.object(core, "scan_files", return_value=[doc]), \
             patch.object(core, "state", return_value={"files": {}}):
            core.invalidate_index_freshness()
            with patch.object(core, "parse_markdown", wraps=core.parse_markdown) as spy:
                first = core.index_freshness(max_age_seconds=1.0)
                self.assertEqual(1, spy.call_count)
                self.assertEqual(["03_知识/缓存测试.md"], first["stale_or_unindexed"])

                # Simulate TTL expiry (>1s) without file metadata change -> fingerprint hit, 0 reads
                core._freshness_cache["at"] -= 100.0
                second = core.index_freshness(max_age_seconds=1.0)
                self.assertEqual(1, spy.call_count)
                self.assertEqual(first["stale_or_unindexed"], second["stale_or_unindexed"])

                # Modify file -> mtime/size changes -> re-hashes the changed file
                doc.write_text("# 缓存测试\n\n更新后的正文内容变长。\n", "utf-8")
                core._freshness_cache["at"] -= 100.0
                third = core.index_freshness(max_age_seconds=1.0)
                self.assertEqual(2, spy.call_count)
                self.assertEqual(["03_知识/缓存测试.md"], third["stale_or_unindexed"])

    def test_wiki_status_and_pages_cache_invalidate_on_change(self):
        wiki = KnowledgeWiki(self.context)
        wiki.claim(self.client, lambda _: None)
        with patch("knowledge_bridge.knowledge_wiki._fingerprint", wraps=__import__("knowledge_bridge.organization_review", fromlist=["_fingerprint"])._fingerprint) as fp_spy:
            s1 = wiki.status()
            calls_after_first = fp_spy.call_count
            s2 = wiki.status()
            self.assertEqual(calls_after_first, fp_spy.call_count)
            self.assertEqual(s1["counts"], s2["counts"])

            # Mutate source file -> cache invalidates and detects next_round_changed_sources
            src = self.context.root / self.source
            src.write_text(src.read_text("utf-8") + "新增内容。\n", "utf-8")
            s3 = wiki.status()
            self.assertGreater(s3["next_round_changed_sources"], 0)

    def test_session_archive_paged_jsonl_matches_full_read_without_full_parse(self):
        session_dir = self.context.raw_archive / "chatgpt" / "分页测试" / "03_元数据"
        session_dir.mkdir(parents=True, exist_ok=True)
        manifest = {
            "session_key": "chatgpt:paged-test",
            "source_session_id": "paged-test",
            "source_key": "chatgpt",
            "title": "分页测试会话",
            "message_count": 200,
            "completeness": "已归档",
            "updated_at": "2026-12-09T00:00:00Z",
        }
        (session_dir / "manifest.json").write_text(json.dumps(manifest, ensure_ascii=False), "utf-8")
        messages_file = session_dir / "messages.jsonl"
        lines = [
            json.dumps({"message_id": f"m_{i:04d}", "role": "user" if i % 2 == 0 else "assistant", "content": f"消息正文 {i}", "message_order": i}, ensure_ascii=False)
            for i in range(200)
        ]
        messages_file.write_text("\n".join(lines) + "\n", "utf-8")

        with patch.object(session_archive, "CANONICAL_ROOT", self.context.raw_archive), \
             patch.object(session_archive, "DISPLAY_CACHE", self.context.cache / "archive-display.json"), \
             patch.object(session_archive, "active_workspace", return_value=self.context):
            real_loads = json.loads
            parse_calls = {"n": 0}

            def counting_loads(s, *args, **kwargs):
                parse_calls["n"] += 1
                return real_loads(s, *args, **kwargs)

            # Warm offset index and test multiple pages
            p1 = session_archive.materialize_page("chatgpt:paged-test", before=None, limit=20)
            self.assertEqual({"start": 180, "end": 200, "total": 200, "limit": 20, "has_earlier": True, "next_before": 180}, p1["page"])
            self.assertEqual([f"m_{i:04d}" for i in range(180, 200)], [m["message_id"] for m in p1["messages"]])

            with patch.object(session_archive.json, "loads", side_effect=counting_loads):
                p2 = session_archive.materialize_page("chatgpt:paged-test", before=180, limit=20)
            self.assertEqual({"start": 160, "end": 180, "total": 200, "limit": 20, "has_earlier": True, "next_before": 160}, p2["page"])
            self.assertEqual([f"m_{i:04d}" for i in range(160, 180)], [m["message_id"] for m in p2["messages"]])
            # Only the 20 page rows (plus manifest/display json reads) were parsed, NOT all 200 lines!
            self.assertLess(parse_calls["n"], 30)

            p_first = session_archive.materialize_page("chatgpt:paged-test", before=15, limit=20)
            self.assertEqual({"start": 0, "end": 15, "total": 200, "limit": 20, "has_earlier": False, "next_before": None}, p_first["page"])
            self.assertEqual([f"m_{i:04d}" for i in range(0, 15)], [m["message_id"] for m in p_first["messages"]])

    # --- Rework Blocker 1: rotation invalidates renewal job, legacy candidate & merged retry; formal:read enforced ---
    def test_rotation_invalidates_renewal_job_legacy_candidate_and_formal_read(self):
        from knowledge_bridge.candidate_reorganization import CandidateReorganization

        target_rel = "02_项目/示例项目/当前状态.md"
        target_path = self.context.root / target_rel
        target_path.parent.mkdir(parents=True, exist_ok=True)
        md = "# 示例项目\n\n## 当前进展\n\n初始进展。\n"
        target_path.write_text(md, "utf-8")
        ev = self.read_source_ev(self.source, "rot-src")

        # 1. Submit update candidate and verify revoking formal:read blocks reviewable & preview
        res = self.call_org("submit", {
            "target_path": target_rel,
            "proposed_content": "# 示例项目\n\n## 当前进展\n\n更新进展。\n",
            "reason": "更新测试",
            "evidence": [ev],
            "action": "update",
            "expected_target_hash": sha(target_path.read_bytes()),
            "merge_key": "rot-merge",
            "request_id": "rot-req-1",
        })
        cid = res["candidate_id"]
        cand = memory.candidate_source(cid)
        self.permissions.set_policy(self.client, "formal", "read", "deny")
        self.assertEqual("source_read_not_allowed", web._candidate_readiness(cand)["code"])
        with self.assertRaises(web.CandidateAuthorizationError) as exc:
            web._candidate_preview(cand)
        self.assertEqual("source_read_not_allowed", exc.exception.code)
        self.permissions.set_policy(self.client, "formal", "read", "allow")
        self.assertEqual("reviewable", web._candidate_readiness(cand)["state"])

        # 2. Legacy candidate without rotated_at in provenance.authorization must expire after key rotation
        legacy_cand = dict(cand)
        legacy_prov = dict(cand["provenance"])
        legacy_auth = {k: v for k, v in (legacy_prov.get("authorization") or {}).items() if k != "rotated_at"}
        legacy_prov["authorization"] = legacy_auth
        legacy_cand["provenance"] = legacy_prov

        # Create a reorganization job before rotation
        KnowledgeWiki(self.context).claim(self.client, lambda _: None)
        (self.context.root / self.source).write_text("修改来源触发重整。\n", "utf-8")
        renewal = CandidateReorganization(self.context)
        rev1 = web._organization_auth_revision(self.client, [])
        batch = renewal.attach({"status": "up_to_date"}, self.client, lambda _: None, web._candidate_readiness, rev1)
        old_job_id = batch["reorganization"]["items"][0]["job_id"]
        stored_job = Organizer(self.context).load(old_job_id, self.client)
        self.assertIn("captured_rotated_at", stored_job)
        self.assertIsNone(stored_job["captured_rotated_at"])
        # Read all rows of old_job_id before rotation
        s_page = self.call_org("read", {"job_id": old_job_id, "source_path": self.source})
        self.call_org("read", {"job_id": old_job_id, "source_path": target_rel})
        s_ev = {k: s_page[k] for k in ("source_path", "version", "snapshot_id", "snapshot_job_id")} | {
            "byte_start": 0, "byte_end": s_page["returned_bytes"], "quote": s_page["content"]
        }

        # Rotate client key
        rotated = self.registry.rotate(self.client)
        self.identity = self.registry.authenticate("bline_fixture", rotated["secret"])

        # Legacy candidate without rotated_at must now be expired
        self.assertEqual("authorization_revision_expired", web._candidate_readiness(legacy_cand)["code"])

        # Submitting against pre-rotation renewal job must fail (captured_rotated_at mismatch)
        with self.assertRaises(HTTPException) as blocked:
            self.call_org("submit", {
                "target_path": target_rel,
                "proposed_content": "# 示例项目\n\n## 当前进展\n\n重整进展。\n",
                "reason": "轮换后旧任务提交",
                "evidence": [s_ev],
                "action": "update",
                "expected_target_hash": sha(target_path.read_bytes()),
                "job_id": old_job_id,
                "request_id": "rot-old-job-submit",
            })
        self.assertEqual(409, blocked.exception.status_code)

        # Re-attaching after rotation must create a fresh job_id with new captured_rotated_at
        rev2 = web._organization_auth_revision(self.client, [])
        batch2 = renewal.attach({"status": "up_to_date"}, self.client, lambda _: None, web._candidate_readiness, rev2)
        new_job_id = batch2["reorganization"]["items"][0]["job_id"]
        self.assertNotEqual(old_job_id, new_job_id)
        self.assertEqual(rotated["rotated_at"], Organizer(self.context).load(new_job_id, self.client)["captured_rotated_at"])

    # --- Rework Blocker 2: cross-section patch_section dedup & merge_key refreshes expected_target_hash ---
    def test_cross_section_dedup_and_merge_key_refreshes_expected_target_hash(self):
        target_rel = "02_项目/示例项目/双章节.md"
        target_path = self.context.root / target_rel
        target_path.parent.mkdir(parents=True, exist_ok=True)
        md = "# 双章节\n\n## 章节A\n\n旧A。\n\n## 章节B\n\n旧B。\n"
        target_path.write_text(md, "utf-8")
        ev = self.read_source_ev(self.source, "cross-sec-src")

        # Identical proposed_content targeting two different sections must NOT dedup-swallow
        c_a = self.call_org("submit", {
            "target_path": target_rel,
            "proposed_content": "统一待确认结论。",
            "reason": "更新章节A",
            "evidence": [ev],
            "action": "patch_section",
            "section": "章节A",
            "expected_section_hash": section_hash(md, "章节A"),
            "request_id": "cross-a",
        })
        c_b = self.call_org("submit", {
            "target_path": target_rel,
            "proposed_content": "统一待确认结论。",
            "reason": "更新章节B",
            "evidence": [ev],
            "action": "patch_section",
            "section": "章节B",
            "expected_section_hash": section_hash(md, "章节B"),
            "request_id": "cross-b",
        })
        self.assertTrue(c_a["candidate_created"])
        self.assertTrue(c_b["candidate_created"])
        self.assertNotEqual(c_a["candidate_id"], c_b["candidate_id"])

        # merge_key on update refreshes expected_target_hash when target changes on disk
        upd_rel = "02_项目/示例项目/续并基线.md"
        upd_path = self.context.root / upd_rel
        upd_path.write_text("# 续并基线\n\n版本1。\n", "utf-8")
        h1 = sha(upd_path.read_bytes())
        m1 = self.call_org("submit", {
            "target_path": upd_rel,
            "proposed_content": "# 续并基线\n\n版本1-草案。\n",
            "reason": "第一次更新",
            "evidence": [ev],
            "action": "update",
            "expected_target_hash": h1,
            "merge_key": "baseline-topic",
            "request_id": "base-1",
        })
        # Target changes externally on disk; caller re-reads and merges with new h2
        upd_path.write_text("# 续并基线\n\n版本2外部修改。\n", "utf-8")
        h2 = sha(upd_path.read_bytes())
        m2 = self.call_org("submit", {
            "target_path": upd_rel,
            "proposed_content": "# 续并基线\n\n版本2-合并草案。\n",
            "reason": "第二次合并更新",
            "evidence": [ev],
            "action": "update",
            "expected_target_hash": h2,
            "merge_key": "baseline-topic",
            "request_id": "base-2",
        })
        self.assertEqual(m1["candidate_id"], m2["candidate_id"])
        merged = memory.candidate_source(m1["candidate_id"])
        self.assertEqual(h2, merged["provenance"]["expected_target_hash"])
        # Preview succeeds because expected_target_hash was refreshed to h2
        self.assertIn("版本2-合并草案", web._candidate_preview(merged)["diff"])

    # --- Rework Blockers 3 & 4 + Edges 1 & 3: secondary list_versions, undo_prepared recovery, diff prose, TestClient routes ---
    def test_secondary_versions_undo_recovery_diff_prose_and_http_routes(self):
        from fastapi.testclient import TestClient

        live_rel = "02_项目/示例项目/当前状态.md"
        evo_rel = "02_项目/示例项目/演进历史.md"
        live_path = self.context.root / live_rel
        evo_path = self.context.root / evo_rel
        live_path.parent.mkdir(parents=True, exist_ok=True)
        # Body legitimately mentions `.jiedu/protected` as documentation prose
        live_md = "# 示例项目\n\n## 当前进展\n\n文档说明：不要直接读写 `.jiedu/protected` 目录。\n"
        live_path.write_text(live_md, "utf-8")
        evo_path.write_text("# 演进历史\n\n早期记录。\n", "utf-8")
        evo_before = evo_path.read_bytes()
        live_before = live_path.read_bytes()

        ev = self.read_source_ev(self.source, "http-route-src")
        sub = self.call_org("submit", {
            "target_path": live_rel,
            "proposed_content": "新进展：保留 `.jiedu/protected` 安全说明。",
            "reason": "更新进展并沉淀演进历史",
            "evidence": [ev],
            "action": "patch_section",
            "section": "当前进展",
            "expected_section_hash": section_hash(live_md, "当前进展"),
            "archive_previous_to": evo_rel,
            "request_id": "http-route-patch",
        })
        cid = sub["candidate_id"]
        cand = memory.candidate_source(cid)
        preview = web._candidate_preview(cand)
        apply_req = web.CandidateWriteApplyRequest(preview=preview, owner_confirmed=True, review_uncertainties=False)
        applied = web.api_candidate_writer_apply.__wrapped__(cid, apply_req, http_request=None)
        version = applied["version"]

        # Edge 1: Simulate secondary write failure during undo -> retry recovers cleanly from undo_prepared
        writer = production_writer.writer("production")
        real_atomic = __import__("knowledge_bridge.writer_core", fromlist=["atomic"]).atomic
        fail_once = {"done": False}

        def fail_sec_once(path_arg, raw_arg):
            if not fail_once["done"] and Path(path_arg).resolve() == evo_path.resolve():
                fail_once["done"] = True
                raise OSError("simulated secondary undo write error")
            return real_atomic(path_arg, raw_arg)

        with patch("knowledge_bridge.writer_core.atomic", side_effect=fail_sec_once):
            with self.assertRaises(OSError):
                writer.undo(version, owner_confirmed=True)
        # Primary was restored, secondary not yet restored, state is undo_prepared
        self.assertEqual(live_before, live_path.read_bytes())
        self.assertNotEqual(evo_before, evo_path.read_bytes())
        # Retry undo finishes secondary recovery and reaches undone
        recovered = writer.undo(version, owner_confirmed=True)
        self.assertTrue(recovered["undone"])
        self.assertEqual(evo_before, evo_path.read_bytes())

        # Re-apply a fresh version to test Blocker 3, Edge 3, and Blocker 4 over real FastAPI TestClient
        memory.revert_candidate_written(cid, version)
        cand2 = memory.candidate_source(cid)
        preview2 = web._candidate_preview(cand2)
        apply_req2 = web.CandidateWriteApplyRequest(preview=preview2, owner_confirmed=True, review_uncertainties=False)
        applied2 = web.api_candidate_writer_apply.__wrapped__(cid, apply_req2, http_request=None)
        v2 = applied2["version"]

        # Blocker 3 & Edge 3: list_versions on secondary target matches version_count & diff prose doesn't 403
        evo_versions = writer.list_versions(target_path=evo_rel, limit=50)
        self.assertEqual(evo_rel, evo_versions["target_path"])
        applied_evo = [r for r in evo_versions["versions"] if r["state"] == "applied"]
        self.assertEqual(1, len(applied_evo))
        self.assertEqual(v2, applied_evo[0]["version"])
        self.assertEqual(evo_rel, applied_evo[0]["target"])
        self.assertTrue(applied_evo[0]["can_undo"])
        self.assertIn("不要直接读写 `.jiedu/protected`", applied_evo[0]["diff_preview"])

        # FastAPI TestClient real HTTP route tests for GET versions, GET version detail, POST version undo
        with patch.object(web, "_same_origin"), \
             patch.object(web.app.state, "knowledge_objects", object(), create=True), \
             patch.object(web.app.state, "update_coordinator", None, create=True):
            client = TestClient(web.app)
            r_list = client.get("/api/memory/writer/versions", params={"target_path": evo_rel, "limit": 20})
            self.assertEqual(200, r_list.status_code)
            self.assertEqual(evo_rel, r_list.json()["target_path"])
            self.assertEqual(v2, r_list.json()["versions"][0]["version"])

            r_detail = client.get(f"/api/memory/writer/versions/{v2}")
            self.assertEqual(200, r_detail.status_code)
            self.assertEqual(v2, r_detail.json()["version"])
            self.assertIn("diff", r_detail.json())
            self.assertIn("evidence", r_detail.json())

            r_404 = client.post("/api/memory/writer/versions/v_0000000000000000/undo")
            self.assertEqual(404, r_404.status_code)

            # Mutate file -> POST undo must return 409 (never 500)
            saved_after = live_path.read_bytes()
            live_path.write_text("# 人工编辑覆盖\n", "utf-8")
            r_409 = client.post(f"/api/memory/writer/versions/{v2}/undo")
            self.assertEqual(409, r_409.status_code)
            self.assertIn("拒绝覆盖", r_409.json()["detail"])

            # Restore file -> POST undo returns 200 and reverts candidate status to approved_staging
            live_path.write_bytes(saved_after)
            r_undo = client.post(f"/api/memory/writer/versions/{v2}/undo")
            self.assertEqual(200, r_undo.status_code)
            self.assertTrue(r_undo.json()["undone"])
            self.assertEqual(cid, r_undo.json()["candidate_id"])
            self.assertEqual("approved_staging", memory.candidate_source(cid)["status"])
            self.assertEqual(live_before, live_path.read_bytes())
            self.assertEqual(evo_before, evo_path.read_bytes())

    # --- Rework Edge 2 & 3: wiki status schedule config invalidation + core max_age_seconds<=0 ---
    def test_wiki_status_schedule_invalidation_and_core_zero_ttl(self):
        wiki = KnowledgeWiki(self.context)
        s1 = wiki.status()
        self.assertEqual("not_arranged", s1["schedule"]["arrangement"])
        # Write organization-runner.json with scheduler config -> must invalidate status cache immediately
        sched_cfg = self.base / "sched.toml"
        sched_cfg.write_text('id = "s1"\nstatus = "ACTIVE"\ntarget_thread_id = "t1"\n', "utf-8")
        (self.context.state / "organization-runner.json").write_text(
            json.dumps({"scheduler": {"id": "s1", "config_path": str(sched_cfg)}}, ensure_ascii=False),
            "utf-8",
        )
        s2 = wiki.status()
        self.assertNotEqual("not_arranged", s2["schedule"]["arrangement"])

        # Explicit integer version_count: 0 for page with no formal versions
        know = self.context.root / "03_知识/无版本页.md"
        know.parent.mkdir(parents=True, exist_ok=True)
        know.write_text("# 无版本页\n\n正文。\n", "utf-8")
        page = next(p for p in wiki.pages([]) if p["path"] == "03_知识/无版本页.md")
        self.assertIs(type(page["version_count"]), int)
        self.assertEqual(0, page["version_count"])

        # core.index_freshness(max_age_seconds=0) skips all caches and re-reads disk
        with patch.object(core, "VAULT", self.context.root), \
             patch.object(core, "_WORKSPACE", self.context), \
             patch.object(core, "active_workspace", return_value=self.context), \
             patch.object(core, "scan_files", return_value=[know]), \
             patch.object(core, "state", return_value={"files": {}}):
            core.invalidate_index_freshness()
            with patch.object(core, "parse_markdown", wraps=core.parse_markdown) as spy:
                core.index_freshness(max_age_seconds=60.0)
                self.assertEqual(1, spy.call_count)
                core.index_freshness(max_age_seconds=0)
                self.assertEqual(2, spy.call_count)


if __name__ == "__main__":
    unittest.main()
