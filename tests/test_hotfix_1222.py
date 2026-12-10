import json
import os
import tempfile
import threading
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from fastapi.testclient import TestClient

from knowledge_bridge import original_archive_import, session_archive, source_adapters, web
from knowledge_bridge.client_access import (
    ClientIdentityRegistry,
    ClientOperation,
    ClientPermissionService,
    KnowledgeScope,
    PolicyDecision,
)
from knowledge_bridge.workspace import initialize_workspace


class Hotfix1222Tests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="jiedu_hotfix_1222_")
        self.base = Path(self.tmp.name)
        self.vault = self.base / "vault"
        self.vault.mkdir(parents=True, exist_ok=True)
        self.context = initialize_workspace(self.vault)
        web._STATUS_CACHE.invalidate()
        web._WIKI_SNAPSHOT.invalidate()
        session_archive._SESSION_INDEX_CACHE.clear()
        session_archive._MANIFEST_ENTRY_CACHE.clear()
        session_archive._LEGACY_LAYOUT_CACHE.clear()
        session_archive._SESSIONS_STATE_CACHE.clear()
        original_archive_import._invalidate_caches()

    def tearDown(self):
        web._STATUS_CACHE.close()
        web._WIKI_SNAPSHOT.close()
        web._STATUS_CACHE.invalidate()
        web._WIKI_SNAPSHOT.invalidate()
        self.tmp.cleanup()

    def _write_md(self, rel: str, content: str) -> Path:
        p = self.context.root / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(content, encoding="utf-8")
        return p

    # =========================================================================
    # 1. Three-state unified connection status fixes (Misjudgment A & B)
    # =========================================================================

    def test_uninstalled_and_missing_config_with_stale_read_verified_is_disconnected(self):
        # Misjudgment A: Cursor / WorkBuddy / OpenCode / ZCode not installed, config missing,
        # stale client row still says read_verified, stale local collector says configured/participating/stale.
        stale_local_base = {
            "installed": False,
            "detected": False,
            "readable": False,
            "configured": True,
            "participating": True,
            "paused": False,
            "last_error": None,
            "history": {"status": "complete"},
            "live": {"status": "stale", "last_message_at": "2026-12-01T00:00:00Z"},
        }
        cases = [
            (
                {"id": "cursor", **stale_local_base},
                {
                    "client_type": "cursor",
                    "status": "read_verified",
                    "configuration_current": False,
                    "configuration_present": False,
                    "configuration_state": "missing",
                },
            ),
            (
                {"id": "workbuddy", **stale_local_base},
                {
                    "client_type": "workbuddy",
                    "status": "read_verified",
                    "configuration_current": False,
                    "configuration_present": None,
                    "configuration_state": "unknown",
                    "installation_state": "absent",
                },
            ),
            (
                {"id": "opencode", **stale_local_base},
                {
                    "client_type": "opencode",
                    "status": "read_verified",
                    "configuration_current": None,
                    "configuration_present": None,
                    "configuration_state": "unknown",
                    "installation_state": "absent",
                },
            ),
            (
                {"id": "zcode", **stale_local_base},
                {
                    "client_type": "zcode",
                    "status": "read_verified",
                    "configuration_current": False,
                    "configuration_present": None,
                    "configuration_state": "unknown",
                    "installation_state": "absent",
                },
            ),
        ]
        for local_src, client_row in cases:
            with self.subTest(tool=local_src["id"]):
                res = source_adapters.compute_unified_status(local_source=local_src, client_row=client_row)
                self.assertEqual("disconnected", res["unified_status"])
                self.assertEqual("未连接", res["unified_label"])
                self.assertEqual("尚未连接", res["unified_hint"])

        # Custom MCP client with no local source remains connected
        custom_res = source_adapters.compute_unified_status(
            local_source=None,
            client_row={"client_type": "custom", "status": "read_verified", "configuration_current": None},
        )
        self.assertEqual("connected", custom_res["unified_status"])
        self.assertEqual("已连接", custom_res["unified_label"])

    def test_valid_mcp_stays_connected_despite_non_fatal_local_collector_notices(self):
        # Misjudgment B: Claude & Antigravity have valid MCP (configuration_current=True & read_verified)
        # while local chat collector reports non-fatal skip / waiting for stable snapshot.
        claude_local = {
            "id": "claude",
            "installed": True,
            "detected": True,
            "readable": True,
            "configured": True,
            "participating": True,
            "paused": False,
            "last_error": "Claude 当前缓存有不可读记录；仅已确认可读会话被采集",
            "history": {"status": "partial"},
            "live": {"status": "watching", "last_message_at": "2026-12-10T06:00:00+00:00"},
        }
        claude_client = {
            "client_type": "claude",
            "status": "read_verified",
            "configuration_current": True,
            "configuration_state": "bundle_prepared",
            "connection_read_verified": True,
        }
        res_claude = source_adapters.compute_unified_status(local_source=claude_local, client_row=claude_client)
        self.assertEqual("connected", res_claude["unified_status"])
        self.assertEqual("已连接", res_claude["unified_label"])
        # Collector's own last_error remains intact for collector details UI
        self.assertIn("不可读记录", claude_local["last_error"])

        ag_local = {
            "id": "antigravity",
            "installed": True,
            "detected": True,
            "readable": True,
            "configured": True,
            "participating": True,
            "paused": False,
            "last_error": "无法核验来源索引，等待稳定快照；原归档保留",
            "history": {"status": "error"},
            "live": {"status": "stale", "last_message_at": "2026-12-10T05:30:00+00:00"},
        }
        ag_client = {
            "client_type": "antigravity",
            "status": "read_verified",
            "configuration_current": True,
            "configuration_state": "valid",
            "connection_read_verified": True,
        }
        res_ag = source_adapters.compute_unified_status(local_source=ag_local, client_row=ag_client)
        self.assertEqual("connected", res_ag["unified_status"])
        self.assertEqual("已连接", res_ag["unified_label"])

        # Pure local collector (no valid MCP) with blocking error MUST remain attention
        dsh_local = {
            "id": "dsh",
            "installed": True,
            "detected": True,
            "readable": True,
            "configured": True,
            "participating": True,
            "paused": False,
            "last_error": "读取 DSH 会话目录失败",
            "history": {"status": "error"},
            "live": {"status": "stale"},
        }
        res_dsh = source_adapters.compute_unified_status(local_source=dsh_local, client_row=None)
        self.assertEqual("attention", res_dsh["unified_status"])
        self.assertEqual("需处理", res_dsh["unified_label"])

    def test_http_endpoints_unified_status_parity_for_misjudgment_a_and_b(self):
        registry = ClientIdentityRegistry(self.context, self.base / "machine_parity")
        permissions = ClientPermissionService(registry)
        c_claude = registry.create("claude_main", "Claude", "claude", "stdio")
        c_ag = registry.create("ag_main", "Antigravity", "antigravity", "stdio")
        c_cursor = registry.create("cursor_old", "Cursor", "cursor", "stdio")
        c_wb = registry.create("wb_old", "WorkBuddy", "workbuddy", "stdio")
        c_codex_stale = registry.create("codex_stale", "Codex Stale", "codex", "stdio")
        c_codex_live = registry.create("codex_live", "Codex Live", "codex", "stdio")
        manager = SimpleNamespace(_lock=threading.RLock(), protection_session_id="p-hotfix", storage_enabled=False)

        fake_clients = [
            {"internal_id": c_claude["internal_id"], "claimed_id": "claude_main", "display_name": "Claude", "client_type": "claude", "status": "read_verified", "created_at": "2026-12-01T00:00:00Z"},
            {"internal_id": c_ag["internal_id"], "claimed_id": "ag_main", "display_name": "Antigravity", "client_type": "antigravity", "status": "read_verified", "created_at": "2026-12-01T00:00:00Z"},
            {"internal_id": c_cursor["internal_id"], "claimed_id": "cursor_old", "display_name": "Cursor", "client_type": "cursor", "status": "read_verified", "created_at": "2026-12-01T00:00:00Z"},
            {"internal_id": c_wb["internal_id"], "claimed_id": "wb_old", "display_name": "WorkBuddy", "client_type": "workbuddy", "status": "read_verified", "created_at": "2026-12-01T00:00:00Z"},
            # Stale read_verified vs live authenticated: live valid MCP must win
            {"internal_id": c_codex_stale["internal_id"], "claimed_id": "codex_stale", "display_name": "Codex Stale", "client_type": "codex", "status": "read_verified", "created_at": "2026-11-01T00:00:00Z"},
            {"internal_id": c_codex_live["internal_id"], "claimed_id": "codex_live", "display_name": "Codex Live", "client_type": "codex", "status": "authenticated", "created_at": "2026-12-09T00:00:00Z"},
        ]
        fake_local = {
            "sources": [
                {"id": "claude", "installed": True, "detected": True, "readable": True, "configured": True, "participating": True, "paused": False, "last_error": "Claude 当前缓存有不可读记录；仅已确认可读会话被采集", "history": {"status": "partial"}, "live": {"status": "watching", "last_message_at": "2026-12-10T06:00:00Z"}},
                {"id": "antigravity", "installed": True, "detected": True, "readable": True, "configured": True, "participating": True, "paused": False, "last_error": "无法核验来源索引，等待稳定快照；原归档保留", "history": {"status": "error"}, "live": {"status": "stale", "last_message_at": "2026-12-10T05:00:00Z"}},
                {"id": "cursor", "installed": False, "detected": False, "readable": False, "configured": True, "participating": True, "paused": False, "last_error": None, "history": {"status": "complete"}, "live": {"status": "stale"}},
                {"id": "workbuddy", "installed": False, "detected": False, "readable": False, "configured": True, "participating": True, "paused": False, "last_error": None, "history": {"status": "complete"}, "live": {"status": "stale"}},
                {"id": "codex", "installed": True, "detected": True, "readable": True, "configured": True, "participating": True, "paused": False, "last_error": None, "history": {"status": "complete"}, "live": {"status": "watching", "last_message_at": "2026-12-10T06:10:00Z"}},
            ],
            "detected_source_ids": ["claude", "antigravity", "codex"],
            "generated_at": "2026-12-10T06:10:00Z",
        }

        def fake_cfg_ev(row, _reg):
            cid = row["claimed_id"]
            if cid in {"claude_main", "ag_main", "codex_live"}:
                return {"present": True, "current": True, "state": "valid"}
            if cid == "cursor_old":
                return {"present": False, "current": False, "state": "missing"}
            if cid == "wb_old":
                return {"present": None, "current": False, "state": "unknown"}
            return {"present": True, "current": False, "state": "outdated"}

        def fake_install_state(kind):
            return "absent" if kind == "workbuddy" else "unknown"

        with patch.object(web, "active_workspace", return_value=self.context), \
             patch.object(web, "_owner_read"), \
             patch.object(web, "_client_services", return_value=(registry, permissions)), \
             patch.object(web, "_protection_manager", return_value=manager), \
             patch.object(registry, "list_clients", return_value=fake_clients), \
             patch.object(web, "_client_configuration_evidence", side_effect=fake_cfg_ev), \
             patch.object(web, "_client_read_verification_current", return_value=True), \
             patch.object(web, "_cursor_configuration_detail", return_value={"present": False, "modified_at": None}), \
             patch.object(web, "client_status", return_value={"clients": []}), \
             patch("knowledge_bridge.client_installation.state", side_effect=fake_install_state), \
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

            expected = {
                "claude": "connected",
                "antigravity": "connected",
                "cursor": "disconnected",
                "workbuddy": "disconnected",
                "codex": "connected",
            }
            for tool, exp_status in expected.items():
                self.assertEqual(exp_status, by_local[tool]["unified_status"], f"local_sources mismatch for {tool}")
                for reg_row in by_reg[tool]:
                    self.assertEqual(by_local[tool]["unified_status"], reg_row["unified_status"], f"status parity mismatch for {tool}")
                    self.assertEqual(by_local[tool]["unified_label"], reg_row["unified_label"], f"label parity mismatch for {tool}")
                    self.assertEqual(by_local[tool]["unified_hint"], reg_row["unified_hint"], f"hint parity mismatch for {tool}")

    # =========================================================================
    # 2. SWR Stale-While-Revalidate & Underlying Scan Cache Optimizations
    # =========================================================================

    def test_swr_stale_hit_returns_immediately_and_refreshes_in_background_single_flight(self):
        version = {"n": 0}
        bg_started = threading.Event()
        allow_bg_finish = threading.Event()

        def fake_kb_status():
            version["n"] += 1
            n = version["n"]
            if n == 2:
                bg_started.set()
                allow_bg_finish.wait(timeout=3.0)
            return {
                "configured": True,
                "vault_path": str(self.context.root),
                "markdown_count": n * 10,
                "seq": n,
            }

        ws_key = str(self.context.root.resolve())
        with patch.object(web, "active_workspace", return_value=self.context), \
             patch.object(web, "knowledge_base_status", side_effect=fake_kb_status), \
             patch.object(web.app.state, "knowledge_objects", object(), create=True), \
             patch.object(web.app.state, "update_coordinator", None, create=True):
            client = TestClient(web.app, client=("127.0.0.1", 50000))
            # 1. Cold miss -> synchronous compute (seq=1)
            r1 = client.get("/api/knowledge-base")
            self.assertEqual(200, r1.status_code)
            self.assertEqual(1, r1.json()["seq"])

            # 2. Fresh hit -> cached (still seq=1, no new call)
            r1b = client.get("/api/knowledge-base")
            self.assertEqual(1, r1b.json()["seq"])
            self.assertEqual(1, version["n"])

            # 3. Expire cache entry manually -> MUST return stale seq=1 immediately without waiting on allow_bg_finish!
            with web._STATUS_CACHE._guard:
                old_ts, old_val = web._STATUS_CACHE._entries[(ws_key, "knowledge_base")]
                web._STATUS_CACHE._entries[(ws_key, "knowledge_base")] = (old_ts - 60.0, old_val)

            t0 = time.monotonic()
            r_stale_1 = client.get("/api/knowledge-base")
            elapsed = time.monotonic() - t0
            self.assertEqual(200, r_stale_1.status_code)
            self.assertEqual(1, r_stale_1.json()["seq"])
            self.assertLess(elapsed, 0.5, "expired SWR hit must not block synchronously")
            self.assertTrue(bg_started.wait(timeout=2.0), "background SWR refresh thread did not start")

            # 4. Concurrent stale hit while refresh is in-flight -> single-flight (still n==2, returns stale seq=1)
            r_stale_2 = client.get("/api/knowledge-base")
            self.assertEqual(1, r_stale_2.json()["seq"])
            self.assertEqual(2, version["n"])

            # 5. Let background refresh finish naturally -> subsequent request gets seq=2
            allow_bg_finish.set()
            with web._STATUS_CACHE._guard:
                threads = list(web._STATUS_CACHE._threads)
            for t in threads:
                t.join(timeout=2.0)
            r_fresh = client.get("/api/knowledge-base")
            self.assertEqual(2, r_fresh.json()["seq"])

            # 6. Explicit ?refresh=1 forces synchronous recompute (seq=3)
            r_force = client.get("/api/knowledge-base", params={"refresh": 1})
            self.assertEqual(3, r_force.json()["seq"])

            # 7. Generation guard: invalidation while refresh is in-flight prevents stale write
            bg3_started = threading.Event()
            bg3_release = threading.Event()
            orig_side = fake_kb_status

            def gated_kb():
                res = orig_side()
                if res["seq"] == 4:
                    bg3_started.set()
                    bg3_release.wait(timeout=3.0)
                return res

            with patch.object(web, "knowledge_base_status", side_effect=gated_kb):
                with web._STATUS_CACHE._guard:
                    old_ts, old_val = web._STATUS_CACHE._entries[(ws_key, "knowledge_base")]
                    web._STATUS_CACHE._entries[(ws_key, "knowledge_base")] = (old_ts - 60.0, old_val)
                client.get("/api/knowledge-base")
                self.assertTrue(bg3_started.wait(timeout=2.0))
                web._STATUS_CACHE.invalidate()
                bg3_release.set()
                with web._STATUS_CACHE._guard:
                    threads = list(web._STATUS_CACHE._threads)
                for t in threads:
                    t.join(timeout=2.0)
                # Because generation changed mid-flight, seq=4 must NOT be stored in cache
                with web._STATUS_CACHE._guard:
                    self.assertNotIn((ws_key, "knowledge_base"), web._STATUS_CACHE._entries)

    def test_swr_recent_and_session_archives_reuse_and_background_refresh(self):
        self._write_md("03_知识/笔记A.md", "# 笔记A\n\n这是一条足够长的用于首页最近收录展示的正文内容。\n")
        meta = self.context.raw_archive / "chatgpt" / "会话1" / "03_元数据"
        meta.mkdir(parents=True, exist_ok=True)
        (meta / "manifest.json").write_text(
            json.dumps({"session_key": "chatgpt:s1", "client": "chatgpt", "title": "首个会话", "message_count": 2, "completeness": "已归档", "updated_at": "2026-12-10T01:00:00Z"}, ensure_ascii=False),
            encoding="utf-8",
        )
        (meta / "messages.jsonl").write_text(
            json.dumps({"message_id": "m1", "role": "user", "content": "hello"}) + "\n"
            + json.dumps({"message_id": "m2", "role": "assistant", "content": "world"}) + "\n",
            encoding="utf-8",
        )

        recent_calls = {"n": 0}
        orig_recent = web._build_knowledge_base_recent_snapshot

        def spy_recent(base, limit, days):
            recent_calls["n"] += 1
            return orig_recent(base, limit, days)

        archive_calls = {"n": 0}
        orig_all = session_archive.list_all_archive_summaries

        def spy_all():
            archive_calls["n"] += 1
            return orig_all()

        with patch.object(web, "active_workspace", return_value=self.context), \
             patch.object(web, "_owner_read"), \
             patch("knowledge_bridge.knowledge_base.load", return_value={"vault_path": str(self.context.root)}), \
             patch.object(web, "_build_knowledge_base_recent_snapshot", side_effect=spy_recent), \
             patch.object(web, "list_all_archive_summaries", side_effect=spy_all), \
             patch.object(session_archive, "CANONICAL_ROOT", self.context.raw_archive), \
             patch.object(session_archive, "SESSIONS_PATH", self.context.sessions_state), \
             patch.object(session_archive, "DISPLAY_CACHE", self.context.cache / "archive-display.json"), \
             patch.object(session_archive, "active_workspace", return_value=self.context), \
             patch("knowledge_bridge.original_archive_import.session_records", return_value=[]), \
             patch.object(web.app.state, "knowledge_objects", object(), create=True), \
             patch.object(web.app.state, "update_coordinator", None, create=True):
            client = TestClient(web.app, client=("127.0.0.1", 50000))
            # /api/knowledge-base/recent SWR hit & refresh
            r1 = client.get("/api/knowledge-base/recent")
            self.assertEqual(200, r1.status_code)
            self.assertTrue(r1.json()["available"])
            self.assertEqual(1, recent_calls["n"])
            r2 = client.get("/api/knowledge-base/recent")
            self.assertEqual(1, recent_calls["n"])
            self.assertEqual(r1.json()["total"], r2.json()["total"])
            r3 = client.get("/api/knowledge-base/recent", params={"refresh": 1})
            self.assertEqual(2, recent_calls["n"])

            # /api/session-archives regular list shares single SWR snapshot across filters/pagination
            a1 = client.get("/api/session-archives", params={"offset": 0, "limit": 20})
            self.assertEqual(200, a1.status_code)
            self.assertEqual(1, a1.json()["total"])
            self.assertEqual(1, archive_calls["n"])

            # Switching client / status / offset hits SAME SWR snapshot (no rescan!)
            a2 = client.get("/api/session-archives", params={"client": "chatgpt", "status": "complete", "offset": 0, "limit": 10})
            self.assertEqual(1, a2.json()["total"])
            self.assertEqual(1, archive_calls["n"])

            a3 = client.get("/api/session-archives", params={"client": "claude"})
            self.assertEqual(0, a3.json()["total"])
            self.assertEqual(1, archive_calls["n"])

            # Expire SWR snapshot -> returns stale immediately and refreshes in background
            ws_key = str(self.context.root.resolve())
            with web._STATUS_CACHE._guard:
                old_ts, old_val = web._STATUS_CACHE._entries[(ws_key, "session_archives_all")]
                web._STATUS_CACHE._entries[(ws_key, "session_archives_all")] = (old_ts - 60.0, old_val)
            a_stale = client.get("/api/session-archives")
            self.assertEqual(200, a_stale.status_code)
            with web._STATUS_CACHE._guard:
                threads = list(web._STATUS_CACHE._threads)
            for t in threads:
                t.join(timeout=2.0)
            self.assertEqual(2, archive_calls["n"])

    def test_swr_local_sources_and_client_access_stale_background_refresh(self):
        registry = ClientIdentityRegistry(self.context, self.base / "machine_swr_src")
        permissions = ClientPermissionService(registry)
        manager = SimpleNamespace(_lock=threading.RLock(), protection_session_id="p-swr", storage_enabled=False)
        probe_count = {"n": 0}

        def fake_local_status():
            probe_count["n"] += 1
            return {
                "sources": [
                    {
                        "id": "codex",
                        "installed": True,
                        "detected": True,
                        "readable": True,
                        "configured": True,
                        "participating": True,
                        "paused": False,
                        "last_error": None,
                        "history": {"status": "complete"},
                        "live": {"status": "watching", "last_message_at": "2026-12-10T06:00:00Z"},
                    }
                ],
                "detected_source_ids": ["codex"],
                "generated_at": f"gen-{probe_count['n']}",
            }

        ws_key = str(self.context.root.resolve())
        with patch.object(web, "active_workspace", return_value=self.context), \
             patch.object(web, "_owner_read"), \
             patch.object(web, "_client_services", return_value=(registry, permissions)), \
             patch.object(web, "_protection_manager", return_value=manager), \
             patch.object(registry, "list_clients", return_value=[]), \
             patch.object(web, "client_status", return_value={"clients": []}), \
             patch("knowledge_bridge.local_source_status.status", side_effect=fake_local_status), \
             patch("knowledge_bridge.source_adapters.matrix", return_value=[]), \
             patch("knowledge_bridge.doubao_session_adapter.status", return_value={"source_found": False}), \
             patch.object(web.app.state, "knowledge_objects", object(), create=True), \
             patch.object(web.app.state, "update_coordinator", None, create=True), \
             patch.object(web.app.state, "client_pairings", SimpleNamespace(presets=lambda: []), create=True):
            client = TestClient(web.app)
            r1 = client.get("/api/local-sources/status")
            self.assertEqual(200, r1.status_code)
            self.assertEqual("gen-1", r1.json()["generated_at"])
            self.assertEqual(1, probe_count["n"])

            # /api/client-access/status reuses warm local_sources_raw without double probing
            rc1 = client.get("/api/client-access/status")
            self.assertEqual(200, rc1.status_code)
            self.assertEqual(1, probe_count["n"])

            # Simulate 30 seconds passing -> local_sources_status returns stale gen-1 immediately and refreshes in background
            with web._STATUS_CACHE._guard:
                for k, (ts, val) in list(web._STATUS_CACHE._entries.items()):
                    web._STATUS_CACHE._entries[k] = (ts - 30.0, val)
            r_stale = client.get("/api/local-sources/status")
            self.assertEqual("gen-1", r_stale.json()["generated_at"])
            with web._STATUS_CACHE._guard:
                threads = list(web._STATUS_CACHE._threads)
            for t in threads:
                t.join(timeout=2.0)
            r_refreshed = client.get("/api/local-sources/status")
            self.assertEqual("gen-2", r_refreshed.json()["generated_at"])
            self.assertEqual(2, probe_count["n"])

    def test_original_archive_import_session_records_mtime_cache(self):
        md = self.context.raw_archive / "ChatGPT_缓存测试.md"
        md.parent.mkdir(parents=True, exist_ok=True)
        md.write_text("# 缓存测试\n\n## USER\n第一版问题\n\n## ASSISTANT\n第一版回答\n", encoding="utf-8")
        state_file = self.context.state / "original-archive-imports.json"
        original_archive_import.scan(self.context.raw_archive, state_file)

        # First call populates cache
        rows1 = original_archive_import.session_records(state_file, include_conversation=True)
        self.assertEqual(1, len(rows1))
        self.assertIn("第一版问题", rows1[0]["conversation"])

        # Second call with unchanged files MUST hit cache without re-reading state JSON
        with patch.object(original_archive_import, "_read_state", side_effect=AssertionError("must hit mtime cache")):
            rows2 = original_archive_import.session_records(state_file, include_conversation=True)
            self.assertEqual(1, len(rows2))
            self.assertIn("第一版问题", rows2[0]["conversation"])

        # Modifying source file invalidates cache immediately
        md.write_text("# 缓存测试\n\n## USER\n第二版更新后的问题内容\n\n## ASSISTANT\n第二版回答\n", encoding="utf-8")
        st = md.stat()
        os.utime(md, ns=(st.st_atime_ns, st.st_mtime_ns + 5_000_000_000))
        rows3 = original_archive_import.session_records(state_file, include_conversation=True)
        self.assertIn("第二版更新后的问题内容", rows3[0]["conversation"])

    # =========================================================================
    # 3. /api/search & /api/internal/mcp-search budget clamping consistency
    # =========================================================================

    def test_search_and_internal_mcp_search_clamp_small_excerpt_budget_instead_of_422(self):
        self._write_md("03_知识/检索预算测试.md", "# 检索预算测试\n\n界渡的检索预算参数夹紧一致性验证内容。\n")
        registry = ClientIdentityRegistry(self.context, self.base / "machine_search")
        permissions = ClientPermissionService(registry)
        created = registry.create("claude_search_test", "Claude Search", "claude", "stdio")
        secret = created["secret"]
        permissions.set_policy(
            created["internal_id"],
            KnowledgeScope.FORMAL,
            ClientOperation.SEARCH,
            PolicyDecision.ALLOW,
        )

        captured_calls = []
        from knowledge_bridge.retrieval import RetrievalService as RealRetrievalService
        orig_search = RealRetrievalService.search

        def spy_search(self_svc, *args, **kwargs):
            captured_calls.append({
                "limit": kwargs.get("limit"),
                "candidate_budget": kwargs.get("candidate_budget"),
                "excerpt_budget": kwargs.get("excerpt_budget"),
            })
            return orig_search(self_svc, *args, **kwargs)

        with patch.object(web, "active_workspace", return_value=self.context), \
             patch.object(web, "_owner_read"), \
             patch.object(RealRetrievalService, "search", spy_search), \
             patch.object(web.app.state, "client_registry", registry, create=True), \
             patch.object(web.app.state, "client_permissions", permissions, create=True), \
             patch.object(web.app.state, "knowledge_objects", object(), create=True), \
             patch.object(web.app.state, "update_coordinator", None, create=True):
            client = TestClient(web.app, client=("127.0.0.1", 50000))

            # 1. GET /api/search with excerpt_budget=100 -> 200 (clamped to 256), NOT 422!
            r_get = client.get(
                "/api/search",
                params={"q": "检索预算", "mode": "keyword", "scope": "formal", "excerpt_budget": 100},
            )
            self.assertEqual(200, r_get.status_code, r_get.text)
            self.assertEqual(256, captured_calls[-1]["excerpt_budget"])

            # 2. GET /api/search with oversized limit/excerpt_budget -> 200 (clamped to [1,50], [limit,200], [256,12000])
            r_get_hi = client.get(
                "/api/search",
                params={"q": "检索预算", "mode": "keyword", "scope": "formal", "limit": 999, "candidate_budget": 5, "excerpt_budget": 99999},
            )
            self.assertEqual(200, r_get_hi.status_code, r_get_hi.text)
            self.assertEqual({"limit": 50, "candidate_budget": 50, "excerpt_budget": 12000}, captured_calls[-1])

            # 3. GET /api/search with non-positive excerpt_budget=0 / -10 -> 200 (clamped to 256), NOT 422!
            r_get_zero = client.get(
                "/api/search",
                params={"q": "检索预算", "mode": "keyword", "scope": "formal", "excerpt_budget": 0, "limit": 0},
            )
            self.assertEqual(200, r_get_zero.status_code, r_get_zero.text)
            self.assertEqual({"limit": 1, "candidate_budget": 80, "excerpt_budget": 256}, captured_calls[-1])

            r_get_neg = client.get(
                "/api/search",
                params={"q": "检索预算", "mode": "keyword", "scope": "formal", "excerpt_budget": -50},
            )
            self.assertEqual(200, r_get_neg.status_code, r_get_neg.text)
            self.assertEqual(256, captured_calls[-1]["excerpt_budget"])

            # 4. POST /api/internal/mcp-search with excerpt_budget=100 & 0/None -> 200 (clamped to 256/6000), NOT 422!
            r_mcp = client.post(
                "/api/internal/mcp-search",
                headers={
                    "authorization": f"JieduClient claude_search_test:{secret}",
                    "x-jiedu-workspace-id": self.context.workspace_id,
                },
                json={
                    "query": "检索预算",
                    "mode": "hybrid",
                    "scope": "formal",
                    "limit": 10,
                    "candidate_budget": 2,
                    "excerpt_budget": 100,
                },
            )
            self.assertEqual(200, r_mcp.status_code, r_mcp.text)
            self.assertEqual({"limit": 10, "candidate_budget": 10, "excerpt_budget": 256}, captured_calls[-1])
            self.assertEqual("console_single_instance", r_mcp.json()["retrieval_process"])

            r_mcp_null = client.post(
                "/api/internal/mcp-search",
                headers={
                    "authorization": f"JieduClient claude_search_test:{secret}",
                    "x-jiedu-workspace-id": self.context.workspace_id,
                },
                json={
                    "query": "检索预算",
                    "mode": "hybrid",
                    "scope": "formal",
                    "limit": None,
                    "candidate_budget": 0,
                    "excerpt_budget": -5,
                },
            )
            self.assertEqual(200, r_mcp_null.status_code, r_mcp_null.text)
            self.assertEqual({"limit": 10, "candidate_budget": 10, "excerpt_budget": 256}, captured_calls[-1])

            # 5. POST /api/internal/mcp-search with oversized values -> 200 (clamped safely)
            r_mcp_hi = client.post(
                "/api/internal/mcp-search",
                headers={
                    "authorization": f"JieduClient claude_search_test:{secret}",
                    "x-jiedu-workspace-id": self.context.workspace_id,
                },
                json={
                    "query": "检索预算",
                    "mode": "hybrid",
                    "scope": "formal",
                    "limit": 80,
                    "candidate_budget": 500,
                    "excerpt_budget": 25000,
                },
            )
            self.assertEqual(200, r_mcp_hi.status_code, r_mcp_hi.text)
            self.assertEqual({"limit": 50, "candidate_budget": 200, "excerpt_budget": 12000}, captured_calls[-1])

    def test_p0_p1_audit_regressions_unified_status_custom_isolation_and_swr(self):
        # P0-1: Claude revoked or broken config with no local collector detected MUST stay attention
        no_local = {"id": "claude", "installed": False, "detected": False, "readable": False, "configured": False, "participating": False}
        revoked_res = source_adapters.compute_unified_status(
            local_source=no_local,
            client_row={"client_type": "claude", "status": "revoked", "configuration_current": False, "configuration_present": True},
        )
        self.assertEqual("attention", revoked_res["unified_status"])

        broken_res = source_adapters.compute_unified_status(
            local_source=no_local,
            client_row={"client_type": "claude", "status": "read_verified", "configuration_current": False, "configuration_present": True, "configuration_state": "mismatch"},
        )
        self.assertEqual("attention", broken_res["unified_status"])

        # P1-1: Valid MCP + hard collector error (stopped thread or StateCorruptError) MUST surface attention; soft stays connected
        hermes_valid = {"client_type": "hermes", "status": "read_verified", "configuration_current": True, "configuration_state": "valid"}
        hermes_stopped = {"id": "hermes", "installed": True, "detected": True, "readable": True, "participating": True, "paused": False, "live": {"status": "stopped"}}
        self.assertEqual("attention", source_adapters.compute_unified_status(local_source=hermes_stopped, client_row=hermes_valid)["unified_status"])
        self.assertEqual("hard", source_adapters.classify_collector_issue(hermes_stopped))

        ag_soft = {"id": "antigravity", "installed": True, "detected": True, "readable": True, "participating": True, "paused": False, "history": {"status": "error"}, "live": {"status": "stale"}, "last_error": "无法核验来源索引，等待稳定快照；原归档保留"}
        self.assertEqual("soft", source_adapters.classify_collector_issue(ag_soft))

        # P1-2: Unmanaged-config tool with live read verification on present app stays connected without local DB
        opencode_live = {"client_type": "opencode", "status": "read_verified", "configuration_current": None, "installation_state": "present", "read_verification_current": True}
        opencode_no_db = {"id": "opencode", "installed": False, "detected": False, "readable": False, "participating": False}
        self.assertEqual("connected", source_adapters.compute_unified_status(local_source=opencode_no_db, client_row=opencode_live)["unified_status"])
        opencode_stale = {**opencode_live, "read_verification_current": False}
        self.assertEqual("disconnected", source_adapters.compute_unified_status(local_source=opencode_no_db, client_row=opencode_stale)["unified_status"])

        # P0-2: Multiple custom clients never share status or hint
        registry = ClientIdentityRegistry(self.context, self.base / "machine_custom")
        permissions = ClientPermissionService(registry)
        c_gem = registry.create("local_workbench_gemini", "Gemini", "custom", "stdio")
        c_gpt = registry.create("local_workbench_chatgpt", "ChatGPT", "custom", "stdio")
        c_new = registry.create("local_workbench_new", "New Custom", "custom", "stdio")
        fake_rows = [
            {"internal_id": c_gem["internal_id"], "claimed_id": "local_workbench_gemini", "display_name": "Gemini", "client_type": "custom", "status": "read_verified", "last_used_at": "2026-12-06T08:00:00Z"},
            {"internal_id": c_gpt["internal_id"], "claimed_id": "local_workbench_chatgpt", "display_name": "ChatGPT", "client_type": "custom", "status": "revoked", "last_used_at": "2026-10-18T08:00:00Z"},
            {"internal_id": c_new["internal_id"], "claimed_id": "local_workbench_new", "display_name": "New Custom", "client_type": "custom", "status": "awaiting_configuration"},
        ]
        manager = SimpleNamespace(
            _lock=threading.RLock(),
            protection_session_id="p-custom",
            storage_enabled=False,
            expire_if_needed=lambda: None,
            note_protected_activity=lambda: None,
        )
        pairings = SimpleNamespace(presets=lambda: [])
        with patch.object(registry, "list_clients", return_value=fake_rows), \
             patch.object(web, "_client_configuration_evidence", return_value={"current": None, "present": None, "state": "unknown"}), \
             patch.object(web, "_cursor_configuration_detail", return_value={"present": None, "modified_at": None}), \
             patch.object(web, "_client_read_verification_current", return_value=False), \
             patch.object(web, "client_status", return_value={"clients": []}), \
             patch("knowledge_bridge.local_source_status.status", return_value={"sources": [], "detected_source_ids": [], "generated_at": "2026-12-10T00:00:00Z"}), \
             patch("knowledge_bridge.doubao_session_adapter.status", return_value={"source_found": False}):
            snap = web._build_client_access_status_snapshot(registry, permissions, manager, pairings, str(self.context.root.resolve()), force_refresh=True)
        by_id = {r["claimed_id"]: r for r in snap["registered"]}
        self.assertEqual("connected", by_id["local_workbench_gemini"]["unified_status"])
        self.assertEqual("attention", by_id["local_workbench_chatgpt"]["unified_status"])
        self.assertEqual("disconnected", by_id["local_workbench_new"]["unified_status"])

        # P1-4: Cold-start concurrent get_swr runs builder only once (single-flight)
        cache = web._SnapshotCache(default_fresh_ttl=10.0)
        started = threading.Event()
        release = threading.Event()
        calls = {"n": 0}
        def slow_builder():
            calls["n"] += 1
            started.set()
            release.wait(timeout=2.0)
            return {"count": calls["n"]}
        results = []
        t1 = threading.Thread(target=lambda: results.append(cache.get_swr("ws", "cold_key", slow_builder)))
        t1.start()
        self.assertTrue(started.wait(timeout=2.0))
        t2 = threading.Thread(target=lambda: results.append(cache.get_swr("ws", "cold_key", slow_builder)))
        t2.start()
        time.sleep(0.05)
        release.set()
        t1.join(timeout=2.0)
        t2.join(timeout=2.0)
        cache.close()
        self.assertEqual(1, calls["n"])
        self.assertEqual([{"count": 1}, {"count": 1}], results)

        # P1-3: knowledge_base_recent warmup cache key serves limit=4&days=56 directly
        for idx in range(6):
            self._write_md(f"03_知识/笔记{idx}.md", f"# 笔记 {idx}\n\n内容 {idx}\n")
        ws_key = str(self.context.root.resolve())
        warmed = web._build_knowledge_base_recent_snapshot(self.context.root, 20, 56)
        web._STATUS_CACHE._entries[(ws_key, "knowledge_base_recent:56")] = (time.monotonic(), warmed)
        with patch("knowledge_bridge.knowledge_base.load", return_value={"vault_path": str(self.context.root)}), \
             patch.object(web, "_build_knowledge_base_recent_snapshot", side_effect=AssertionError("must hit warmed 56-day cache")):
            r_rec = web.api_knowledge_base_recent(limit=4, days=56, refresh=0)
        self.assertTrue(r_rec["available"])
        self.assertEqual(4, len(r_rec["items"]))

        # P0-3 inbox search: POST /api/client-access/knowledge/search clamps excerpt_budget=100 instead of 422
        self._write_md("99_收件箱/预算检查.md", "# 收件箱预算\n\n测试收件箱检索预算夹紧。\n")
        permissions.set_policy(c_gem["internal_id"], KnowledgeScope.INBOX, ClientOperation.SEARCH, PolicyDecision.ALLOW)
        captured_inbox = []
        from knowledge_bridge.retrieval import RetrievalService as RealRetrievalService
        orig_search = RealRetrievalService.search
        def spy_inbox(self_svc, *args, **kwargs):
            captured_inbox.append(kwargs.get("excerpt_budget"))
            return orig_search(self_svc, *args, **kwargs)
        fake_reader = SimpleNamespace(slots=threading.Semaphore(2))
        fake_obj_svc = SimpleNamespace(reader=fake_reader)
        with patch.object(web, "active_workspace", return_value=self.context), \
             patch.object(RealRetrievalService, "search", spy_inbox), \
             patch.object(web.app.state, "client_registry", registry, create=True), \
             patch.object(web.app.state, "client_permissions", permissions, create=True), \
             patch.object(web.app.state, "protection_control", manager, create=True), \
             patch.object(web.app.state, "knowledge_objects", fake_obj_svc, create=True), \
             patch.object(web.app.state, "knowledge_object_jobs", object(), create=True), \
             patch.object(web.app.state, "update_coordinator", None, create=True):
            client = TestClient(web.app, client=("127.0.0.1", 50001))
            r_inb = client.post(
                "/api/client-access/knowledge/search",
                headers={"authorization": f"JieduClient local_workbench_gemini:{c_gem['secret']}"},
                json={"query": "收件箱预算", "scope": "inbox", "search_mode": "keyword", "excerpt_budget": 100},
            )
            self.assertEqual(200, r_inb.status_code, r_inb.text)
            self.assertEqual(256, captured_inbox[-1])

        # Collector status endpoint attaches issue_severity='soft' for non-fatal notices
        fake_collector = SimpleNamespace(status=lambda: {"adapter": "claude", "enabled": True, "last_error": "Claude 当前缓存有不可读记录；仅已确认可读会话被采集"})
        with patch.object(web, "active_workspace", return_value=self.context), \
             patch.object(web, "_owner_read"), \
             patch.object(web, "_local_chat_collector", return_value=fake_collector), \
             patch.object(web.app.state, "knowledge_objects", object(), create=True), \
             patch.object(web.app.state, "update_coordinator", None, create=True):
            client = TestClient(web.app, client=("127.0.0.1", 50002))
            r_col = client.get("/api/local-chat-collectors/claude/status")
            self.assertEqual(200, r_col.status_code, r_col.text)
            self.assertEqual("soft", r_col.json()["issue_severity"])

    def test_local_only_connection_mode_and_delete_pause_collector(self):
        # DSH local collector active WITHOUT MCP client_row -> honest 'local_only' ('仅保存聊天'), NOT falsely claiming MCP connected
        dsh_local = {
            "id": "dsh",
            "installed": True,
            "detected": True,
            "readable": True,
            "configured": True,
            "participating": True,
            "paused": False,
            "last_error": None,
            "history": {"status": "complete"},
            "live": {"status": "watching", "last_message_at": "2026-12-10T06:00:00Z"},
        }
        res = source_adapters.compute_unified_status(local_source=dsh_local, client_row=None)
        self.assertEqual("connected", res["unified_status"])
        self.assertEqual("仅保存聊天", res["unified_label"])
        self.assertFalse(res["mcp_connected"])
        self.assertTrue(res["local_collector_active"])
        self.assertEqual("local_only", res["connection_mode"])
        self.assertIn("未连接 AI", res["unified_hint"])

        # Delete client with pause_collector=True pauses local collector while omitting body keeps default behavior
        registry = ClientIdentityRegistry(self.context, self.base / "machine_del")
        permissions = ClientPermissionService(registry)
        c1 = registry.create("dsh_del_1", "DSH 1", "dsh", "stdio")
        c2 = registry.create("dsh_del_2", "DSH 2", "dsh", "stdio")
        paused_calls = []
        with patch.object(web, "active_workspace", return_value=self.context), \
             patch.object(web, "_same_origin"), \
             patch.object(web, "_owner"), \
             patch.object(web, "_pause_local_collector_for_client", side_effect=lambda ct: (paused_calls.append(ct) or True)), \
             patch.object(web.app.state, "client_registry", registry, create=True), \
             patch.object(web.app.state, "client_permissions", permissions, create=True), \
             patch.object(web.app.state, "knowledge_objects", object(), create=True), \
             patch.object(web.app.state, "update_coordinator", None, create=True):
            client = TestClient(web.app, client=("127.0.0.1", 50003))
            r1 = client.post(f"/api/client-access/clients/{c1['internal_id']}/delete")
            self.assertEqual(200, r1.status_code, r1.text)
            self.assertEqual([], paused_calls)
            r2 = client.post(
                f"/api/client-access/clients/{c2['internal_id']}/delete",
                json={"pause_collector": True},
            )
            self.assertEqual(200, r2.status_code, r2.text)
            self.assertTrue(r2.json().get("collector_paused"))
            self.assertEqual(["dsh"], paused_calls)

    def test_delete_pause_collector_idempotent_never_creates_dirty_state_files(self):
        from knowledge_bridge.cursor_source_adapter import CursorSourceAdapter
        from knowledge_bridge.dsh_source_adapter import DSHSourceAdapter
        from knowledge_bridge.four_local_collectors import LocalCompletedCollector

        registry = ClientIdentityRegistry(self.context, self.base / "machine_del_idemp")
        permissions = ClientPermissionService(registry)
        c_cursor = registry.create("cursor_unconf", "Cursor", "cursor", "stdio")
        c_wb = registry.create("wb_unconf", "WorkBuddy", "workbuddy", "stdio")
        c_codex = registry.create("codex_unconf", "Codex", "codex", "stdio")
        c_dsh = registry.create("dsh_active", "DSH", "dsh", "stdio")
        c_doubao = registry.create("doubao_del", "Doubao", "doubao_work", "stdio")

        cursor_state_file = self.context.sync / "cursor-source-adapter.json"
        wb_state_file = self.context.sync / "workbuddy-source-adapter.json"
        codex_state_file = self.context.sync / "codex-source-adapter.json"
        dsh_state_file = self.context.sync / "dsh-source-adapter.json"

        # Enable DSH collector actively so we also verify an active collector IS paused
        with patch("knowledge_bridge.dsh_source_adapter.require_active_workspace", return_value=self.context):
            DSHSourceAdapter(self.context, source_root=self.base / "empty_dsh").configure("all", (), owner_confirmed=True)
        self.assertTrue(dsh_state_file.exists())

        def fake_collector(source, profile_id=None):
            if source == "cursor":
                return CursorSourceAdapter(self.context, database=self.base / "empty_cursor.vscdb", projects=self.base / "empty_cursor_proj")
            if source == "workbuddy":
                return LocalCompletedCollector("workbuddy", self.context)
            if source == "dsh":
                return DSHSourceAdapter(self.context, source_root=self.base / "empty_dsh")
            raise AssertionError(f"unexpected source {source}")

        with patch.object(web, "active_workspace", return_value=self.context), \
             patch("knowledge_bridge.codex_source_adapter.require_active_workspace", return_value=self.context), \
             patch("knowledge_bridge.client_config.remove_identity_configuration", return_value={"removed": [], "skipped": []}), \
             patch.object(web, "_same_origin"), \
             patch.object(web, "_owner"), \
             patch.object(web, "_local_chat_collector", side_effect=fake_collector), \
             patch.object(web.app.state, "client_registry", registry, create=True), \
             patch.object(web.app.state, "client_permissions", permissions, create=True), \
             patch.object(web.app.state, "knowledge_objects", object(), create=True), \
             patch.object(web.app.state, "update_coordinator", None, create=True):
            client = TestClient(web.app, client=("127.0.0.1", 50004))

            # Unconfigured cursor / workbuddy / codex MUST return collector_paused=True WITHOUT creating state files
            for row, state_file in (
                (c_cursor, cursor_state_file),
                (c_wb, wb_state_file),
                (c_codex, codex_state_file),
            ):
                resp = client.post(
                    f"/api/client-access/clients/{row['internal_id']}/delete",
                    json={"pause_collector": True},
                )
                self.assertEqual(200, resp.status_code, resp.text)
                self.assertTrue(resp.json().get("collector_paused"))
                self.assertIsNone(resp.json().get("collector_warning"))
                self.assertFalse(state_file.exists(), f"{state_file.name} must not be created for unconfigured collector")

            self.assertFalse(CursorSourceAdapter(self.context, database=self.base / "empty_cursor.vscdb", projects=self.base / "empty_cursor_proj").status()["ever_configured"])
            self.assertFalse(LocalCompletedCollector("workbuddy", self.context).status()["ever_configured"])

            # Actively enabled DSH collector MUST be paused
            r_dsh = client.post(
                f"/api/client-access/clients/{c_dsh['internal_id']}/delete",
                json={"pause_collector": True},
            )
            self.assertEqual(200, r_dsh.status_code, r_dsh.text)
            self.assertTrue(r_dsh.json().get("collector_paused"))
            dsh_status = DSHSourceAdapter(self.context, source_root=self.base / "empty_dsh").status()
            self.assertFalse(dsh_status["enabled"])
            self.assertEqual("paused", dsh_status["policy"])

            # doubao_work has no standalone pause toggle -> returns collector_paused=False without error
            r_db = client.post(
                f"/api/client-access/clients/{c_doubao['internal_id']}/delete",
                json={"pause_collector": True},
            )
            self.assertEqual(200, r_db.status_code, r_db.text)
            self.assertFalse(r_db.json().get("collector_paused"))

    def test_delete_hermes_pause_collector_without_history_import_pauses_cleanly_and_not_local_only(self):
        import sqlite3
        from knowledge_bridge import hermes_session_adapter as hsa

        # Create a real minimal Hermes SQLite DB and active adapter state with NO history import ever started
        hermes_db = self.base / "hermes_state.db"
        conn = sqlite3.connect(hermes_db)
        conn.execute("create table sessions (id text primary key, source text, title text, started_at real, last_activity_at real)")
        conn.execute("create table messages (id integer primary key, session_id text, role text, content text, timestamp real, token_count integer, platform_message_id text, display_metadata text, active integer)")
        conn.execute("insert into sessions values ('s1', 'hermes', '测试会话', 1700000000.0, 1700000001.0)")
        conn.execute("insert into messages values (1, 's1', 'user', '你好', 1700000001.0, 5, 'm1', null, 1)")
        conn.commit()
        conn.close()

        hermes_state = self.context.sync / "hermes-adapter.json"
        hermes_state.parent.mkdir(parents=True, exist_ok=True)
        hermes_state.write_text(
            json.dumps({
                "cursor": 1,
                "status": "watching",
                "db_path": str(hermes_db),
                "last_error": None,
                "last_sync": "2026-12-10T10:00:00+00:00",
                "synced_messages": 1,
                "history": None,
            }, ensure_ascii=False),
            encoding="utf-8",
        )

        registry = ClientIdentityRegistry(self.context, self.base / "machine_hermes_del")
        permissions = ClientPermissionService(registry)
        c_hermes = registry.create("hermes_main", "Hermes", "hermes", "stdio")

        with patch.object(web, "active_workspace", return_value=self.context), \
             patch.object(hsa, "STATE", hermes_state), \
             patch.object(hsa, "selected_db_path", return_value=hermes_db), \
             patch.object(hsa, "_worker_error", None), \
             patch("knowledge_bridge.client_config.remove_identity_configuration", return_value={"removed": [], "skipped": []}), \
             patch.object(web, "_same_origin"), \
             patch.object(web, "_owner"), \
             patch.object(web.app.state, "client_registry", registry, create=True), \
             patch.object(web.app.state, "client_permissions", permissions, create=True), \
             patch.object(web.app.state, "knowledge_objects", object(), create=True), \
             patch.object(web.app.state, "update_coordinator", None, create=True):
            client = TestClient(web.app, client=("127.0.0.1", 50005))
            resp = client.post(
                f"/api/client-access/clients/{c_hermes['internal_id']}/delete",
                json={"pause_collector": True},
            )
            self.assertEqual(200, resp.status_code, resp.text)
            body = resp.json()
            self.assertTrue(body.get("collector_paused"))
            self.assertIsNone(body.get("collector_warning"))

            # Adapter status & summary_status accurately report paused; sync_once skips collection
            st = hsa.status()
            summ = hsa.summary_status()
            self.assertEqual("paused", st["status"])
            self.assertTrue(st["paused"])
            self.assertFalse(st["archive_enabled"])
            self.assertEqual("paused", summ["status"])
            self.assertTrue(summ["paused"])
            self.assertFalse(summ["archive_enabled"])

            synced = hsa.sync_once(hermes_db)
            self.assertEqual("paused", synced["status"])
            self.assertEqual(1, synced["cursor"])

            # Unified status MUST NOT treat paused Hermes as local_only / local_collector_active
            hermes_local_source = {
                "id": "hermes",
                "installed": True,
                "detected": True,
                "readable": True,
                "configured": bool(summ["status"] in {"watching", "running"} and summ["archive_enabled"]),
                "participating": bool(summ.get("db_path")),
                "paused": summ["status"] == "paused",
                "history": {"status": "not_started"},
                "live": {"status": summ["status"]},
                "last_error": None,
            }
            unified = source_adapters.compute_unified_status(local_source=hermes_local_source, client_row=None)
            self.assertEqual("disconnected", unified["unified_status"])
            self.assertFalse(unified["local_collector_active"])
            self.assertEqual("none", unified["connection_mode"])
            self.assertNotEqual("local_only", unified["connection_mode"])

            # Also verify pausing while a history import IS running pauses that history task safely
            hsa.configure_pause(False, owner_confirmed=True)
            saved_data = json.loads(hermes_state.read_text("utf-8"))
            saved_data["history"] = {"status": "running", "cursor": 0, "upper_id": 1}
            hermes_state.write_text(json.dumps(saved_data, ensure_ascii=False), encoding="utf-8")
            paused_with_hist = hsa.configure_pause(True, owner_confirmed=True)
            self.assertEqual("paused", paused_with_hist["status"])
            self.assertEqual("paused", paused_with_hist["history"]["status"])


if __name__ == "__main__":
    unittest.main()
