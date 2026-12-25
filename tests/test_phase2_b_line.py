import asyncio
import json
import sys
import tempfile
import threading
import unittest
from contextlib import ExitStack
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from knowledge_bridge import (
    cli,
    core,
    memory_control,
    memory_pipeline as memory,
    session_archive,
    source_adapters,
    web,
)
from knowledge_bridge.client_access import ClientIdentityRegistry, ClientPermissionService
from knowledge_bridge.knowledge_entities import KnowledgeEntities, parse_frontmatter
from knowledge_bridge.knowledge_wiki import KnowledgeWiki
from knowledge_bridge.retrieval import RetrievalService
from knowledge_bridge.workspace import initialize_workspace


class Phase2BLineTests(unittest.TestCase):
    def setUp(self):
        self.stack = ExitStack()
        self.addCleanup(self.stack.close)
        self.base = Path(self.stack.enter_context(tempfile.TemporaryDirectory()))
        self.context = initialize_workspace(self.base / "vault")
        web._STATUS_CACHE.invalidate()
        web._WIKI_SNAPSHOT.invalidate()

    def _write_md(self, rel: str, content: str) -> Path:
        p = self.context.root / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(content, "utf-8")
        return p

    # --- 1. Markdown-driven Ontology compiler ---
    def test_ontology_frontmatter_wikilink_v1_owner_priority_and_path_safety(self):
        # Manual v1 knowledge-entities.json with owner_confirmed status
        v1 = {
            "schema_version": 1,
            "workspace_id": self.context.workspace_id,
            "entities": [
                {
                    "entity_id": "ent-douyin",
                    "name": "抖音获客智能体",
                    "kind": "project",
                    "aliases": ["抖音获客"],
                    "paths": ["02_项目/抖音获客智能体"],
                    "phases": [],
                    "relationship_note": "人工维护的获客项目说明",
                    "current_state": {
                        "basis": "owner_instruction",
                        "text": "人工确认：已进入试运行阶段",
                        "confirmed_at": "2026-12-01T10:00:00Z",
                        "source_reference": "02_项目/抖音获客智能体/当前状态.md",
                    },
                }
            ],
        }
        v1_path = self.context.root / ".jiedu/state/knowledge-entities.json"
        v1_path.parent.mkdir(parents=True, exist_ok=True)
        v1_path.write_text(json.dumps(v1, ensure_ascii=False), "utf-8")

        self._write_md(
            "03_知识/采集工具.md",
            "---\nentity_id: ent-tool\nentity_name: Playwright采集器\nkind: tool\naliases: [PW采集]\n---\n# Playwright采集器\n\n用于网页自动化。\n",
        )
        self._write_md(
            "03_知识/旧架构方案.md",
            "---\ndocument_role: historical_record\nsuperseded_by: 03_知识/新架构方案.md\nsuperseded_reason: 已升级为轻量 Markdown 本体\nrelated:\n  - target: ../越界路径.md\n    relation: uses\n  - target: 90_原始档案/私密.md\n    relation: uses\n---\n# 旧架构方案\n\n早期图数据库设想。\n",
        )
        self._write_md(
            "03_知识/新架构方案.md",
            "---\ndocument_role: knowledge\nsupersedes: 03_知识/旧架构方案.md\n---\n# 新架构方案\n\n采用普通 Markdown 与可重建 JSON 侧车。\n",
        )
        self._write_md(
            "02_项目/抖音获客智能体/当前状态.md",
            "---\n"
            "entity_name: 抖音获客智能体\n"
            "document_role: current_snapshot\n"
            "aliases:\n"
            "  - 获客机器人\n"
            "related:\n"
            "  - target: 03_知识/采集工具.md\n"
            "    relation: uses\n"
            "    note: 负责自动抓取\n"
            "---\n"
            "# 抖音获客智能体\n\n"
            "- 状态：测试中\n"
            "- 当前已实现：采集与回复闭环\n"
            "- 当前未完成：多账号调度\n"
            "- 当前阻塞：无\n"
            "- 下一步：灰度发布\n\n"
            "参考 [[03_知识/新架构方案.md]] 与 [[03_知识/采集工具.md]]。\n",
        )

        entities = KnowledgeEntities(self.context)
        rebuilt = entities.rebuild(write_cache=True)
        self.assertGreaterEqual(rebuilt["entity_count"], 2)
        self.assertTrue((self.context.root / ".jiedu/state/knowledge-ontology.json").is_file())

        ent = entities.resolve(name="抖音获客")
        self.assertIsNotNone(ent)
        pub = entities.public(ent)
        # owner_confirmed status must NOT be overwritten by markdown
        self.assertEqual("owner_confirmed", pub["status_basis"])
        self.assertEqual("人工确认：已进入试运行阶段", pub["status"])
        self.assertIn("获客机器人", pub["aliases"])
        self.assertEqual("02_项目/抖音获客智能体/当前状态.md", pub["canonical_state"])

        rel_by_path = {r["path"]: r for r in pub["related"]}
        # declared_frontmatter must NOT be downgraded by wikilink to same target
        self.assertEqual("declared_frontmatter", rel_by_path["03_知识/采集工具.md"]["basis"])
        self.assertEqual("uses", rel_by_path["03_知识/采集工具.md"]["relation"])
        self.assertEqual("使用工具", rel_by_path["03_知识/采集工具.md"]["relation_label"])
        # wikilink edge resolved cleanly
        self.assertEqual("wikilink", rel_by_path["03_知识/新架构方案.md"]["basis"])
        self.assertEqual("相关", rel_by_path["03_知识/新架构方案.md"]["relation_label"])

        # Path traversal & non-formal targets silently ignored
        old_doc = entities.document_info("03_知识/旧架构方案.md")
        self.assertEqual([], old_doc["related"])
        self.assertEqual(
            {"path": "03_知识/新架构方案.md", "title": "新架构方案", "reason": "已升级为轻量 Markdown 本体"},
            old_doc["superseded_by"],
        )

    # --- 2. project_detail non-shell, RAG alias routing, superseded top-pinning & wiki pages ---
    def test_project_detail_rag_alias_routing_and_superseded_redirect(self):
        v1 = {
            "schema_version": 1,
            "workspace_id": self.context.workspace_id,
            "entities": [
                {
                    "entity_id": "ent-dy",
                    "name": "抖音获客智能体",
                    "kind": "project",
                    "aliases": ["抖音获客"],
                    "paths": ["02_项目/抖音获客智能体"],
                    "phases": [],
                }
            ],
        }
        v1_path = self.context.root / ".jiedu/state/knowledge-entities.json"
        v1_path.parent.mkdir(parents=True, exist_ok=True)
        v1_path.write_text(json.dumps(v1, ensure_ascii=False), "utf-8")

        self._write_md(
            "02_项目/抖音获客智能体/当前状态.md",
            "---\nstatus: 进行中\nsummary: 获客核心链路已跑通\n---\n# 抖音获客智能体\n\n"
            "- 当前已实现：自动线索采集\n"
            "- 当前未完成：批量私信模板\n"
            "- 当前阻塞：暂无\n"
            "- 下一步：接入实机测试\n",
        )
        self._write_md(
            "03_知识/旧版检索.md",
            "---\ndocument_role: historical_record\nsuperseded_by: 03_知识/新版检索.md\nsuperseded_reason: 已切换为混合检索与本体路由\n---\n# 旧版检索\n\n旧方案仅用纯正则扫描。\n",
        )
        self._write_md(
            "03_知识/新版检索.md",
            "---\ndocument_role: knowledge\nsupersedes: 03_知识/旧版检索.md\n---\n# 新版检索\n\n新方案支持向量、关键词与本体前置路由。\n",
        )

        # project_detail must NOT return None shell
        with patch.object(memory_control, "VAULT", self.context.root), \
             patch.object(memory_control, "PROJECT_ROOT", self.context.root / "02_项目"), \
             patch("knowledge_bridge.workspace.active_workspace", return_value=self.context):
            detail = memory_control.project_detail("抖音获客")
        self.assertEqual("抖音获客智能体", detail["project"])
        self.assertEqual("自动线索采集", detail["implemented"])
        self.assertEqual("批量私信模板", detail["unfinished"])
        self.assertEqual("接入实机测试", detail["next_step"])
        self.assertEqual("02_项目/抖音获客智能体/当前状态.md", detail["canonical_state"])
        self.assertEqual("ent-dy", detail["entity_id"])
        self.assertFalse(detail["entity_projection"])

        # RAG project filter with alias "抖音获客" finds 02_项目/抖音获客智能体/当前状态.md
        svc = RetrievalService(self.context, vector_backend=False)
        res_alias = svc.search("自动线索采集", mode="keyword", scope="formal", project="抖音获客")
        self.assertGreaterEqual(len(res_alias["results"]), 1)
        self.assertEqual("02_项目/抖音获客智能体/当前状态.md", res_alias["results"][0]["source_path"])
        self.assertEqual("ent-dy", res_alias["ontology_routing"]["matched_entity"]["entity_id"])
        self.assertIn("抖音获客", res_alias["ontology_routing"]["expanded_aliases"])

        # RAG hitting superseded doc top-pins new doc with canonical_redirect=True AND keeps old doc
        res_sup = svc.search("旧方案仅用纯正则扫描", mode="keyword", scope="formal")
        self.assertGreaterEqual(len(res_sup["results"]), 2)
        self.assertEqual("03_知识/新版检索.md", res_sup["results"][0]["source_path"])
        self.assertTrue(res_sup["results"][0]["canonical_redirect"])
        old_hit = next(r for r in res_sup["results"] if r["source_path"] == "03_知识/旧版检索.md")
        self.assertFalse(old_hit["canonical_redirect"])
        self.assertEqual("03_知识/新版检索.md", old_hit["superseded_by"]["path"])
        self.assertEqual(1, len(res_sup["ontology_routing"]["superseded_redirects"]))

        # Wiki pages() exposes entity_id, superseded_by, supersedes, related
        wiki = KnowledgeWiki(self.context)
        pages = {p["path"]: p for p in wiki.pages([])}
        self.assertEqual("ent-dy", pages["02_项目/抖音获客智能体/当前状态.md"]["entity_id"])
        self.assertEqual("03_知识/新版检索.md", pages["03_知识/旧版检索.md"]["superseded_by"]["path"])
        self.assertIn("03_知识/旧版检索.md", pages["03_知识/新版检索.md"]["supersedes"])

    # --- 3. High-latency optimizations: session_archive O(1), _codex_probe status_only, wiki single-flight ---
    def test_session_archive_o1_cache_and_invalidation(self):
        meta_dir = self.context.raw_archive / "chatgpt" / "会话A" / "03_元数据"
        meta_dir.mkdir(parents=True, exist_ok=True)
        manifest = {
            "session_key": "chatgpt:sess-a",
            "source_session_id": "sess-a",
            "source_key": "chatgpt",
            "title": "原始标题",
            "message_count": 2,
            "completeness": "已归档",
            "updated_at": "2026-12-09T10:00:00Z",
        }
        (meta_dir / "manifest.json").write_text(json.dumps(manifest, ensure_ascii=False), "utf-8")
        (meta_dir / "messages.jsonl").write_text(
            json.dumps({"message_id": "m1", "role": "user", "content": "你好"}, ensure_ascii=False) + "\n"
            + json.dumps({"message_id": "m2", "role": "assistant", "content": "在的"}, ensure_ascii=False) + "\n",
            "utf-8",
        )
        session_archive._SESSION_INDEX_CACHE.clear()
        session_archive._MANIFEST_ENTRY_CACHE.clear()
        with patch.object(session_archive, "CANONICAL_ROOT", self.context.raw_archive), \
             patch.object(session_archive, "SESSIONS_PATH", self.context.sessions_state), \
             patch.object(session_archive, "DISPLAY_CACHE", self.context.cache / "archive-display.json"), \
             patch.object(session_archive, "active_workspace", return_value=self.context), \
             patch("knowledge_bridge.original_archive_import.session_records", return_value=[]):
            # Populate index via list_archive_summaries
            listed = session_archive.list_archive_summaries()
            self.assertEqual(1, listed["total"])
            self.assertEqual("原始标题", listed["items"][0]["session_title"])

            # materialize_page should locate in O(1) without calling _manifest_paths() or _attachment_ledger()
            with patch.object(session_archive, "_manifest_paths", side_effect=AssertionError("should not full-scan")), \
                 patch.object(session_archive, "_attachment_ledger", side_effect=AssertionError("should skip attachments.jsonl")):
                page = session_archive.materialize_page("chatgpt:sess-a", limit=20, include_attachments=False)
            self.assertEqual(2, len(page["messages"]))
            self.assertEqual("原始标题", page["session_title"])

            # Mutating manifest.json invalidates entry cache immediately
            manifest["title"] = "更新后的标题"
            (meta_dir / "manifest.json").write_text(json.dumps(manifest, ensure_ascii=False), "utf-8")
            listed2 = session_archive.list_archive_summaries()
            self.assertEqual("更新后的标题", listed2["items"][0]["session_title"])

    def test_codex_probe_uses_status_only_true(self):
        captured = {}

        class FakeAdapter:
            def __init__(self, *args, **kwargs):
                captured.update(kwargs)

            def status(self):
                return {"enabled": False, "discovered_session_count": 0, "sqlite": {"detected": False, "sources": []}}

        with patch("knowledge_bridge.codex_source_adapter.CodexSourceAdapter", FakeAdapter):
            result = source_adapters._codex_probe()
        self.assertTrue(captured.get("status_only"))
        self.assertEqual("paused", result["state"])

    def test_wiki_status_single_candidate_load_and_cache_invalidation(self):
        self._write_md("03_知识/测试页.md", "# 测试页\n\n内容。\n")
        registry = ClientIdentityRegistry(self.context, self.base / "machine")
        with patch.object(web, "active_workspace", return_value=self.context), \
             patch.object(web, "_owner_read"), \
             patch.object(web, "_same_origin"), \
             patch.object(web, "_owner"), \
             patch.object(web.app.state, "client_registry", registry, create=True), \
             patch.object(memory, "CANDIDATE_EVENTS", self.base / "cand.jsonl"), \
             patch.object(web, "list_candidates", return_value=[]) as lc_spy:
            r1 = web.api_wiki_status(None)
            self.assertEqual(1, lc_spy.call_count)
            r2 = web.api_wiki_status(None)
            # Second poll hits snapshot cache -> still 1 call
            self.assertEqual(1, lc_spy.call_count)
            self.assertEqual(r1["phase"], r2["phase"])
            # Explicit refresh=1 forces fresh computation
            web.api_wiki_status(None, refresh=1)
            self.assertEqual(2, lc_spy.call_count)
            # Write op (pause) invalidates snapshot
            web.api_wiki_pause(None)
            r3 = web.api_wiki_status(None)
            self.assertEqual(3, lc_spy.call_count)
            self.assertEqual("paused", r3["phase"])

    # --- 4. Unified three-state connection status consistency ---
    def test_unified_three_state_connection_status_across_tools(self):
        # Unconfigured / never connected -> disconnected (never attention)
        unconfigured_cursor = {
            "id": "cursor", "installed": False, "detected": False, "configured": False,
            "participating": False, "paused": False, "last_error": None,
            "history": {"status": "not_started"}, "live": {"status": "not_connected"},
        }
        u_disc = source_adapters.compute_unified_status(local_source=unconfigured_cursor)
        self.assertEqual("disconnected", u_disc["unified_status"])
        self.assertEqual("未连接", u_disc["unified_label"])

        # Configured & syncing (even if live is stale without error) -> connected
        connected_codex = {
            "id": "codex", "installed": True, "detected": True, "configured": True,
            "participating": True, "paused": False, "last_error": None,
            "history": {"status": "complete"},
            "live": {"status": "stale", "last_message_at": "2026-12-09T12:42:00+00:00"},
        }
        codex_client = {"client_type": "codex", "status": "read_verified", "configuration_current": True}
        u_codex_local = source_adapters.compute_unified_status(local_source=connected_codex, client_row=codex_client)
        u_codex_client = source_adapters.compute_unified_status(local_source=connected_codex, client_row=codex_client)
        self.assertEqual("connected", u_codex_local["unified_status"])
        self.assertEqual("已连接", u_codex_local["unified_label"])
        self.assertIn("已同步", u_codex_local["unified_hint"])
        self.assertEqual(u_codex_local, u_codex_client)

        # Explicitly connected with real error -> attention
        errored_dsh = {
            "id": "dsh", "installed": True, "detected": True, "configured": True,
            "participating": True, "paused": False, "last_error": "permission denied",
            "history": {"status": "error"}, "live": {"status": "stale"},
        }
        u_err = source_adapters.compute_unified_status(local_source=errored_dsh)
        self.assertEqual("attention", u_err["unified_status"])
        self.assertEqual("需处理", u_err["unified_label"])

        # Revoked client -> attention
        revoked_claude = {"client_type": "claude", "status": "revoked"}
        u_rev = source_adapters.compute_unified_status(client_row=revoked_claude)
        self.assertEqual("attention", u_rev["unified_status"])
        self.assertEqual("需处理", u_rev["unified_label"])

    # --- 5. Windows event loop policy & desktop main.rs title/bg ---
    def test_windows_event_loop_policy_and_desktop_shell_config(self):
        if sys.platform == "win32":
            loop_mode = cli.configure_console_event_loop()
            self.assertEqual("asyncio:SelectorEventLoop", loop_mode)
            self.assertIsInstance(asyncio.get_event_loop_policy(), asyncio.WindowsSelectorEventLoopPolicy)
            cfg = cli.build_console_uvicorn_config(web.app, "127.0.0.1", 8765)
            factory = cfg.get_loop_factory()
            self.assertIsNotNone(factory)
            self.assertTrue(issubclass(factory, asyncio.SelectorEventLoop))
            self.assertFalse(issubclass(factory, asyncio.ProactorEventLoop))

        main_rs = (Path(__file__).resolve().parent.parent / "desktop" / "src" / "main.rs").read_text("utf-8")
        self.assertIn('.title("界渡")', main_rs)
        self.assertIn("tauri::window::Color(12,13,16,255)", main_rs)
        self.assertIn("fn resolve_console_port_from_local(", main_rs)
        self.assertIn("fn console_capability_json(", main_rs)
        self.assertIn("fn ensure_console_capability(", main_rs)
        self.assertIn("fn is_current_console_url(", main_rs)
        self.assertIn("struct RegisteredConsolePorts", main_rs)
        self.assertIn("isLoopbackConsole", main_rs)

    # --- 6. Real legacy LanceDB table incremental sync without new columns ---
    def test_legacy_lancedb_table_incremental_sync_does_not_crash(self):
        import lancedb
        import numpy as np

        doc = self._write_md(
            "03_知识/旧表增量测试.md",
            "---\ndocument_role: knowledge\nentity_id: ent-legacy\n---\n# 旧表增量测试\n\n增量写入验证正文。\n",
        )
        db_dir = self.context.index_root("formal") / "lancedb"
        db_dir.mkdir(parents=True, exist_ok=True)
        conn = lancedb.connect(db_dir)
        # Create a legacy schema table WITHOUT document_role / entity_id / superseded_by
        legacy_row = {
            "source_path": "03_知识/既有文档.md",
            "document_title": "既有文档",
            "section_title": "正文",
            "chunk_id": "legacy-0001",
            "content": "旧表既有内容",
            "modified_at": "2026-01-01T00:00:00+00:00",
            "content_hash": "abc",
            "knowledge_layer": "03_知识",
            "project": "",
            "source_type": "vault_document",
            "raw_source": "",
            "standardized_file": "",
            "message_id": "",
            "role": "",
            "image_refs": [],
            "message_order": -1,
            "chunk_index_in_message": -1,
            "vector": [0.1, 0.2, 0.3, 0.4],
        }
        tbl = conn.create_table("chunks", data=[legacy_row])
        self.assertNotIn("document_role", tbl.schema.names)

        with patch.object(core, "VAULT", self.context.root), \
             patch.object(core, "_WORKSPACE", self.context), \
             patch.object(core, "DB_PATH", db_dir), \
             patch.object(core, "STATE_PATH", self.context.index_root("formal") / "state.json"), \
             patch.object(core, "ACTIVE_INDEX_PATH", self.context.index_root("formal") / "active-index.json"), \
             patch.object(core, "active_workspace", return_value=self.context), \
             patch.object(core, "scan_files", return_value=[doc]), \
             patch.object(core, "embed", side_effect=lambda texts, **kw: np.array([[0.1, 0.2, 0.3, 0.4]] * len(texts), dtype="float32")):
            res = core._sync_locked(operation="test_legacy_schema")
        self.assertEqual("incremental_synced", res["status"])
        self.assertEqual(1, res["added_or_modified"])
        rows = conn.open_table("chunks").to_arrow().to_pylist()
        self.assertTrue(any(r["source_path"] == "03_知识/旧表增量测试.md" for r in rows))

    # --- 7. Non-substring alias recall, one-hop tool recall, & /api/document 200 on canonical_redirect ---
    def test_non_substring_alias_one_hop_recall_and_redirect_opens_in_api_document(self):
        from fastapi.testclient import TestClient

        self._write_md(
            "03_知识/采集工具.md",
            "---\nentity_id: ent-pw\nentity_name: Playwright采集器\nkind: tool\n---\n# Playwright采集器\n\n基于 Playwright 的无头浏览器自动化工具。\n",
        )
        self._write_md(
            "02_项目/抖音获客智能体/当前状态.md",
            "---\nentity_id: ent-dy2\nentity_name: 抖音获客智能体\naliases: [获客机器人, 线索助手]\nrelated:\n  - target: 03_知识/采集工具.md\n    relation: uses\n---\n# 抖音获客智能体\n\n抖音获客智能体当前负责自动化线索跟进。\n",
        )
        self._write_md(
            "03_知识/旧版策略.md",
            "---\ndocument_role: historical_record\nsuperseded_by: 03_知识/新版策略.md\nsuperseded_reason: 已切换至新策略\n---\n# 旧版策略\n\n旧版策略采用手动导出表格。\n",
        )
        self._write_md(
            "03_知识/新版策略.md",
            "---\ndocument_role: knowledge\nsupersedes: 03_知识/旧版策略.md\n---\n# 新版策略\n\n新版策略实现全自动实时同步。\n",
        )

        svc = RetrievalService(self.context, vector_backend=False)
        # 1. Search canonical project name (even though entity has non-substring aliases!)
        r_canon = svc.search("抖音获客智能体", mode="keyword", scope="formal")
        self.assertTrue(any(r["source_path"] == "02_项目/抖音获客智能体/当前状态.md" for r in r_canon["results"]))

        # 2. Search non-substring alias
        r_alias = svc.search("获客机器人", mode="keyword", scope="formal")
        self.assertTrue(any(r["source_path"] == "02_项目/抖音获客智能体/当前状态.md" for r in r_alias["results"]))

        # 3. Search one-hop related tool under project filter
        r_hop = svc.search("Playwright", mode="keyword", scope="formal", project="抖音获客智能体")
        self.assertTrue(any(r["source_path"] == "03_知识/采集工具.md" for r in r_hop["results"]))

        # 4. canonical_redirect respects limit AND opens via real GET /api/document with 200
        r_sup = svc.search("手动导出表格", mode="keyword", scope="formal", limit=2)
        self.assertLessEqual(len(r_sup["results"]), 2)
        top = r_sup["results"][0]
        self.assertTrue(top["canonical_redirect"])
        self.assertEqual("03_知识/新版策略.md", top["source_path"])
        self.assertRegex(top["chunk_id"], r"^p1-[0-9a-f]{64}-\d+$")
        self.assertIn("support", top)
        self.assertIn("read", top)

        with patch.object(web, "active_workspace", return_value=self.context), \
             patch.object(web, "_owner_read"), \
             patch.object(web.app.state, "knowledge_objects", object(), create=True), \
             patch.object(web.app.state, "update_coordinator", None, create=True):
            client = TestClient(web.app)
            resp = client.get("/api/document", params={"path": top["source_path"], "chunk_id": top["chunk_id"]})
            self.assertEqual(200, resp.status_code)
            self.assertIn("新版策略", resp.json()["content"])

    # --- 8. No self-superseding pollution & no directory path in related[].path ---
    def test_no_self_superseding_and_no_directory_in_related_path(self):
        v1 = {
            "schema_version": 1,
            "workspace_id": self.context.workspace_id,
            "entities": [
                {
                    "entity_id": "ent-empty-proj",
                    "name": "空壳项目",
                    "kind": "project",
                    "aliases": [],
                    "paths": ["02_项目/空壳项目"],
                    "phases": [],
                }
            ],
        }
        v1_path = self.context.root / ".jiedu/state/knowledge-entities.json"
        v1_path.parent.mkdir(parents=True, exist_ok=True)
        v1_path.write_text(json.dumps(v1, ensure_ascii=False), "utf-8")

        self._write_md(
            "02_项目/某项目/历史旧版.md",
            "---\ndocument_role: historical_record\nsuperseded_by: 02_项目/某项目/当前状态.md\nsuperseded_reason: 已合并至活体状态页\nrelated:\n  - target: 空壳项目\n    relation: related_to\n---\n# 历史旧版\n\n旧内容。\n",
        )
        self._write_md(
            "02_项目/某项目/当前状态.md",
            "---\ndocument_role: current_snapshot\nrelated:\n  - target: 02_项目/空壳项目\n    relation: depends_on\n---\n# 某项目\n\n最新内容。\n",
        )

        wiki = KnowledgeWiki(self.context)
        pages = {p["path"]: p for p in wiki.pages([])}
        # New page MUST NOT show superseded_by itself
        self.assertIsNone(pages["02_项目/某项目/当前状态.md"]["superseded_by"])
        # Old page keeps its superseded_by pointing to new page
        self.assertEqual("02_项目/某项目/当前状态.md", pages["02_项目/某项目/历史旧版.md"]["superseded_by"]["path"])
        # Related entity with no existing .md file MUST have path=None (never a directory)
        for edge in pages["02_项目/某项目/当前状态.md"]["related"]:
            if edge["name"] == "空壳项目":
                self.assertIsNone(edge["path"])
                self.assertEqual("空壳项目", edge.get("group"))

    # --- 9. HTTP route parity between /api/client-access/status and /api/local-sources/status ---
    def test_http_unified_status_parity_across_both_endpoints(self):
        from fastapi.testclient import TestClient

        registry = ClientIdentityRegistry(self.context, self.base / "machine_parity")
        permissions = ClientPermissionService(registry)
        # Multiple registrations for codex: one pending/unverified + one authenticated!
        c_pending = registry.create("codex_old", "Codex Pending", "codex", "stdio")
        c_auth = registry.create("codex_live", "Codex Live", "codex", "stdio")
        # Force c_pending to pending status to test priority ordering
        c_claude = registry.create("claude_live", "Claude", "claude", "stdio")
        c_cursor = registry.create("cursor_live", "Cursor", "cursor", "stdio")
        manager = SimpleNamespace(_lock=threading.RLock(), protection_session_id="p-test", storage_enabled=False)

        fake_clients = [
            {"internal_id": c_pending["internal_id"], "claimed_id": "codex_old", "display_name": "Codex Pending", "client_type": "codex", "status": "pending", "created_at": "2026-12-01T00:00:00Z"},
            {"internal_id": c_auth["internal_id"], "claimed_id": "codex_live", "display_name": "Codex Live", "client_type": "codex", "status": "authenticated", "created_at": "2026-12-02T00:00:00Z"},
            {"internal_id": c_claude["internal_id"], "claimed_id": "claude_live", "display_name": "Claude", "client_type": "claude", "status": "authenticated", "created_at": "2026-12-02T00:00:00Z"},
            {"internal_id": c_cursor["internal_id"], "claimed_id": "cursor_live", "display_name": "Cursor", "client_type": "cursor", "status": "revoked", "created_at": "2026-12-02T00:00:00Z"},
        ]
        fake_local = {
            "sources": [
                {"id": "codex", "installed": True, "detected": True, "readable": True, "configured": True, "participating": True, "paused": False, "last_error": None, "history": {"status": "complete"}, "live": {"status": "watching", "last_message_at": "2026-12-09T12:00:00Z"}},
                {"id": "claude", "installed": True, "detected": True, "readable": True, "configured": False, "participating": False, "paused": False, "last_error": None, "history": {"status": "not_started"}, "live": {"status": "not_connected"}},
                {"id": "dsh", "installed": False, "detected": False, "readable": False, "configured": False, "participating": False, "paused": False, "last_error": None, "history": {"status": "not_started"}, "live": {"status": "not_connected"}},
                {"id": "cursor", "installed": True, "detected": True, "readable": True, "configured": False, "participating": False, "paused": False, "last_error": None, "history": {"status": "not_started"}, "live": {"status": "not_connected"}},
            ],
            "detected_source_ids": ["codex", "claude", "cursor"],
            "generated_at": "2026-12-09T12:00:00Z",
        }

        def fake_cfg_ev(row, _reg):
            if row["client_type"] == "claude":
                return {"present": True, "current": False, "state": "outdated"}
            return {"present": True, "current": True, "state": "current"}

        with patch.object(web, "active_workspace", return_value=self.context), \
             patch.object(web, "_owner_read"), \
             patch.object(web, "_client_services", return_value=(registry, permissions)), \
             patch.object(web, "_protection_manager", return_value=manager), \
             patch.object(registry, "list_clients", return_value=fake_clients), \
             patch.object(web, "_client_configuration_evidence", side_effect=fake_cfg_ev), \
             patch.object(web, "_client_read_verification_current", return_value=False), \
             patch.object(web, "_cursor_configuration_detail", return_value={"present": False, "modified_at": None}), \
             patch.object(web, "client_status", return_value={"clients": []}), \
             patch("knowledge_bridge.local_source_status.status", return_value=fake_local), \
             patch("knowledge_bridge.source_adapters.matrix", return_value=[{"adapter_id": "generic_mcp_push", "runtime": {}}]), \
             patch("knowledge_bridge.source_adapters.for_client", return_value={"adapter_id": "generic_mcp_push", "runtime": {}}), \
             patch("knowledge_bridge.doubao_session_adapter.status", return_value={"source_found": False}), \
             patch.object(web.app.state, "knowledge_objects", object(), create=True), \
             patch.object(web.app.state, "update_coordinator", None, create=True), \
             patch.object(web.app.state, "client_pairings", SimpleNamespace(presets=lambda: []), create=True):
            client = TestClient(web.app)
            r_clients = client.get("/api/client-access/status", params={"refresh": 1})
            r_local = client.get("/api/local-sources/status", params={"refresh": 1})
            self.assertEqual(200, r_clients.status_code)
            self.assertEqual(200, r_local.status_code)
            by_local = {s["id"]: s for s in r_local.json()["sources"]}
            by_reg = {}
            for r in r_clients.json()["registered"]:
                by_reg.setdefault(r["client_type"], []).append(r)

            # Codex (pending + authenticated) -> connected on BOTH
            self.assertEqual("connected", by_local["codex"]["unified_status"])
            self.assertEqual(by_local["codex"]["unified_status"], by_reg["codex"][0]["unified_status"])
            # Claude (config outdated & not verified) -> attention on BOTH
            self.assertEqual("attention", by_local["claude"]["unified_status"])
            self.assertEqual(by_local["claude"]["unified_status"], by_reg["claude"][0]["unified_status"])
            # Cursor (revoked) -> attention on BOTH
            self.assertEqual("attention", by_local["cursor"]["unified_status"])
            self.assertEqual(by_local["cursor"]["unified_status"], by_reg["cursor"][0]["unified_status"])
            # DSH (unconfigured) -> disconnected
            self.assertEqual("disconnected", by_local["dsh"]["unified_status"])

    # --- 10. memory_control edit protection boundary ---
    def test_memory_control_blocks_direct_edit_of_knowledge_and_system_layers(self):
        v1 = {
            "schema_version": 1,
            "workspace_id": self.context.workspace_id,
            "entities": [
                {
                    "entity_id": "ent-sys-doc",
                    "name": "系统规则实体",
                    "kind": "system",
                    "aliases": [],
                    "paths": ["00_系统/规则.md"],
                    "phases": [],
                },
                {
                    "entity_id": "ent-know-doc",
                    "name": "知识主题实体",
                    "kind": "topic",
                    "aliases": [],
                    "paths": ["03_知识/方法论.md"],
                    "phases": [],
                },
            ],
        }
        v1_path = self.context.root / ".jiedu/state/knowledge-entities.json"
        v1_path.parent.mkdir(parents=True, exist_ok=True)
        v1_path.write_text(json.dumps(v1, ensure_ascii=False), "utf-8")
        self._write_md("00_系统/规则.md", "# 规则\n\n核心规则。\n")
        self._write_md("03_知识/方法论.md", "# 方法论\n\n通用知识。\n")

        with patch.object(memory_control, "VAULT", self.context.root), \
             patch.object(memory_control, "PROJECT_ROOT", self.context.root / "02_项目"), \
             patch("knowledge_bridge.workspace.active_workspace", return_value=self.context):
            for name in ("系统规则实体", "知识主题实体"):
                detail = memory_control.project_detail(name)
                self.assertTrue(detail["entity_projection"])
                with self.assertRaises(ValueError):
                    memory_control.preview_project_update(name, "# 试图直接覆写\n")

    # --- 11. session_archive deep dir + legacy-layouts invalidation & non-canonical O(1) miss ---
    def test_session_archive_deep_dir_legacy_layouts_and_non_canonical_o1(self):
        meta_dir = self.context.raw_archive / "chatgpt" / "深层组" / "会话1" / "03_元数据"
        meta_dir.mkdir(parents=True, exist_ok=True)
        (meta_dir / "manifest.json").write_text(
            json.dumps({"session_key": "chatgpt:deep-1", "title": "深层1", "message_count": 1, "completeness": "已归档"}, ensure_ascii=False),
            "utf-8",
        )
        (meta_dir / "messages.jsonl").write_text(json.dumps({"message_id": "m1", "role": "user", "content": "hi"}) + "\n", "utf-8")
        session_archive._SESSION_INDEX_CACHE.clear()
        session_archive._MANIFEST_ENTRY_CACHE.clear()

        with patch.object(session_archive, "CANONICAL_ROOT", self.context.raw_archive), \
             patch.object(session_archive, "SESSIONS_PATH", self.context.sessions_state), \
             patch.object(session_archive, "ARCHIVE_ROOT", self.context.raw_message_store), \
             patch.object(session_archive, "DISPLAY_CACHE", self.context.cache / "archive-display.json"), \
             patch.object(session_archive, "active_workspace", return_value=self.context), \
             patch("knowledge_bridge.original_archive_import.session_records", return_value=[]), \
             patch("knowledge_bridge.original_archive_import.get_session", return_value=None):
            listed = session_archive.list_archive_summaries()
            self.assertEqual(1, listed["total"])

            # Non-canonical session miss must NOT trigger _manifest_paths() full scan
            with patch.object(session_archive, "_manifest_paths", side_effect=AssertionError("non-canonical must not rescan")):
                with self.assertRaises(ValueError):
                    session_archive.materialize_page("non-canonical-missing-id")

            # Adding a new deeply nested session auto-invalidates cache
            meta2 = self.context.raw_archive / "chatgpt" / "深层组" / "会话2" / "03_元数据"
            meta2.mkdir(parents=True, exist_ok=True)
            (meta2 / "manifest.json").write_text(
                json.dumps({"session_key": "chatgpt:deep-2", "title": "深层2", "message_count": 1, "completeness": "已归档"}, ensure_ascii=False),
                "utf-8",
            )
            (meta2 / "messages.jsonl").write_text(json.dumps({"message_id": "m2", "role": "user", "content": "hi2"}) + "\n", "utf-8")
            listed2 = session_archive.list_archive_summaries()
            self.assertEqual(2, listed2["total"])

            # Modifying legacy-layouts.json invalidates dir signature
            sig_before = session_archive._canonical_dir_sig(self.context.raw_archive)
            (self.context.state / "legacy-layouts.json").write_text('{"version":1}', "utf-8")
            sig_after = session_archive._canonical_dir_sig(self.context.raw_archive)
            self.assertNotEqual(sig_before, sig_after)


if __name__ == "__main__":
    unittest.main()
