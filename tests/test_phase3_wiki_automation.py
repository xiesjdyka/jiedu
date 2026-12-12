import json
import os
import tempfile
import threading
import unittest
from contextlib import ExitStack
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from fastapi.testclient import TestClient

from knowledge_bridge import (
    conversation_visibility,
    knowledge_wiki,
    memory_pipeline as memory,
    production_writer,
    session_archive,
    web,
)
from knowledge_bridge.client_access import (
    ClientIdentityRegistry,
    ClientOperation,
    ClientPermissionService,
    KnowledgeScope,
    PolicyDecision,
)
from knowledge_bridge.knowledge_wiki import KnowledgeWiki, evaluate_auto_merge_risk
from knowledge_bridge.organizer import Organizer
from knowledge_bridge.passage_search import file_version
from knowledge_bridge.retrieval import RetrievalService
from knowledge_bridge.workspace import initialize_workspace
from knowledge_bridge.writer_core import Writer, WriterCommitError, section_hash, sha


def _iso(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).isoformat()


class Phase3WikiAutomationTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="jiedu_phase3_")
        self.base = Path(self.tmp.name)
        self.vault = self.base / "vault"
        self.vault.mkdir(parents=True, exist_ok=True)
        self.context = initialize_workspace(self.vault)

        self.registry = ClientIdentityRegistry(self.context, self.base / "machine")
        self.permissions = ClientPermissionService(self.registry)
        created = self.registry.create("phase3_ai", "Phase3 AI", "codex", "stdio")
        self.client_id = created["internal_id"]
        self.claimed_id = created["claimed_id"]
        self.secret = created["secret"]
        for scope, op in (
            (KnowledgeScope.EVIDENCE, ClientOperation.READ),
            (KnowledgeScope.EVIDENCE, ClientOperation.SEARCH),
            (KnowledgeScope.FORMAL, ClientOperation.READ),
            (KnowledgeScope.FORMAL, ClientOperation.SEARCH),
            (KnowledgeScope.FORMAL, ClientOperation.SUBMIT_CANDIDATE),
        ):
            self.permissions.set_policy(self.client_id, scope, op, PolicyDecision.ALLOW)

        self.manager = SimpleNamespace(
            _lock=threading.RLock(),
            protection_session_id="p-phase3",
            storage_enabled=False,
            expire_if_needed=lambda: None,
            note_protected_activity=lambda: None,
        )

        # Clear module-level caches for clean isolation
        web._STATUS_CACHE.invalidate()
        web._WIKI_SNAPSHOT.invalidate()
        with knowledge_wiki._WIKI_CACHE_LOCK:
            knowledge_wiki._STATUS_CACHE.clear()
            knowledge_wiki._PAGES_CACHE.clear()
            knowledge_wiki._TAIL_TS_CACHE.clear()
            knowledge_wiki._SHORT_SHELL_CACHE.clear()
            knowledge_wiki._VERSION_COUNT_CACHE.clear()
            knowledge_wiki._AUTO_MERGE_COUNT_CACHE.clear()
        session_archive._SESSION_INDEX_CACHE.clear()
        session_archive._MANIFEST_ENTRY_CACHE.clear()

        self.stack = ExitStack()
        self.stack.enter_context(patch.object(web, "active_workspace", return_value=self.context))
        self.stack.enter_context(patch.object(web, "_owner_read"))
        self.stack.enter_context(patch.object(web, "_owner"))
        self.stack.enter_context(patch.object(web, "_same_origin"))
        self.stack.enter_context(patch.object(web, "_client_services", return_value=(self.registry, self.permissions)))
        self.stack.enter_context(patch.object(web, "_protection_manager", return_value=self.manager))
        self.stack.enter_context(patch.object(web.app.state, "client_registry", self.registry, create=True))
        self.stack.enter_context(patch.object(web.app.state, "client_permissions", self.permissions, create=True))
        self.stack.enter_context(patch.object(web.app.state, "protection_control", self.manager, create=True))
        self.stack.enter_context(patch.object(web.app.state, "knowledge_objects", object(), create=True))
        self.stack.enter_context(patch.object(web.app.state, "update_coordinator", None, create=True))
        self.stack.enter_context(
            patch.multiple(
                production_writer,
                VAULT=self.context.root,
                REAL_VERSIONS=self.context.versions / "formal-memory",
            )
        )
        self.stack.enter_context(
            patch.multiple(
                memory,
                CANDIDATE_EVENTS=self.context.state / "memory-control" / "candidate-events.jsonl",
                STAGING_EVENTS=self.context.state / "memory-control" / "staging-events.jsonl",
                AUDIT_EVENTS=self.context.audit / "memory-events.jsonl",
            )
        )
        self.http = TestClient(web.app, client=("127.0.0.1", 51024))

    def tearDown(self):
        web._STATUS_CACHE.close()
        web._WIKI_SNAPSHOT.close()
        self.stack.close()
        self.tmp.cleanup()

    def _auth_headers(self) -> dict:
        return {"authorization": f"JieduClient {self.claimed_id}:{self.secret}"}

    def _write_md(self, rel: str, content: str) -> Path:
        p = self.context.root / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(content, encoding="utf-8")
        return p

    def _create_session(
        self,
        folder_rel: str,
        *,
        title: str,
        source_key: str,
        session_key: str,
        messages: list[dict],
        manifest_extra: dict | None = None,
        conv_body: str | None = None,
    ) -> Path:
        base = self.context.raw_archive / folder_rel
        conv = base / "01_对话" / "conversation.md"
        meta = base / "03_元数据"
        conv.parent.mkdir(parents=True, exist_ok=True)
        meta.mkdir(parents=True, exist_ok=True)
        if conv_body is None:
            conv_body = f"# {title}\n\n" + "\n\n".join(
                f"## {m.get('role', 'user').upper()}\n\n{m.get('content', '')}" for m in messages
            ) + "\n"
        conv.write_text(conv_body, encoding="utf-8")
        manifest = {
            "source_key": source_key,
            "session_key": session_key,
            "source_session_id": session_key,
            "title": title,
            "message_count": len(messages),
            "completeness": "已归档",
            **(manifest_extra or {}),
        }
        (meta / "manifest.json").write_text(json.dumps(manifest, ensure_ascii=False), encoding="utf-8")
        (meta / "messages.jsonl").write_text(
            "".join(json.dumps(m, ensure_ascii=False) + "\n" for m in messages),
            encoding="utf-8",
        )
        return conv

    def _evidence_for(self, path: Path) -> dict:
        rel = path.relative_to(self.context.root).as_posix()
        raw = path.read_bytes()
        text = raw.decode("utf-8")
        return {
            "source_path": rel,
            "version": file_version(path.stat()),
            "byte_start": 0,
            "byte_end": len(raw),
            "quote": text,
        }

    # =========================================================================
    # 1. Cooldown reads messages.jsonl tail timestamp & preserves search/archive visibility
    # =========================================================================

    def test_cooldown_reads_a_single_long_final_message_across_blocks_and_respects_2mib_cap(self):
        now = datetime.now(timezone.utc)
        old = _iso(now - timedelta(days=30))
        recent = _iso(now - timedelta(hours=1))
        for stamp, fallback, cooling in ((old, recent, False), (recent, old, True)):
            with self.subTest(cooling=cooling):
                doc = self._create_session(
                    f"ChatGPT/长消息{cooling}", title="历史补档", source_key="codex",
                    session_key=f"long-{cooling}", manifest_extra={"updated_at": fallback},
                    messages=[
                        {"role": "user", "content": "请总结讨论。", "timestamp": old},
                        {"role": "assistant", "content": "这是多字节回复。" * 4000,
                         "source_position": {"event_timestamp": stamp}},
                    ],
                )
                path = doc.parent.parent / "03_元数据" / "messages.jsonl"
                path.write_bytes(path.read_bytes().rstrip() + b'\r\n{"unfinished":')
                wiki = KnowledgeWiki(self.context)
                rel = self.context.relative(doc)
                result = wiki._scan_evidence_admission(wiki.policy(), evidence_files=[(doc, rel)])
                self.assertEqual(int(cooling), result["cooling_down_count"])
                self.assertEqual(not cooling, bool(result["admitted"]))

        # Oversized corrupt single line exceeding 2 MiB hard cap stops safely & falls back to manifest
        huge_doc = self._create_session(
            "ChatGPT/超长损坏行", title="超长损坏行", source_key="codex",
            session_key="huge-corrupt", manifest_extra={"updated_at": recent},
            messages=[{"role": "user", "content": "短消息", "timestamp": old}],
        )
        huge_path = huge_doc.parent.parent / "03_元数据" / "messages.jsonl"
        huge_path.write_bytes(b'{"role":"assistant","content":"' + (b"x" * (2 * 1024 * 1024 + 65536)))
        rows = list(knowledge_wiki._tail_message_rows(huge_path))
        self.assertEqual([], rows)
        self.assertIsNone(knowledge_wiki._tail_message_timestamp(huge_path))

    def test_cooldown_uses_messages_tail_timestamp_ignores_backfill_mtime_and_keeps_visibility(self):
        now_dt = datetime.now(timezone.utc)
        old_90d = _iso(now_dt - timedelta(days=90))
        active_1h = _iso(now_dt - timedelta(hours=1))
        active_2h = _iso(now_dt - timedelta(hours=2))
        now_iso = _iso(now_dt)

        # A: 90-day-old conversation JUST backfilled today (manifest updated_at = now, mtime = now),
        # padded >40 KiB so SEEK_END 32 KiB tail read is genuinely exercised.
        padding_msgs = [
            {
                "message_id": f"old-pad-{i}",
                "role": "user" if i % 2 == 0 else "assistant",
                "content": f"历史补档填充内容第 {i} 条，" + ("讨论架构细节与数据库迁移方案。" * 8),
                "timestamp": old_90d,
            }
            for i in range(180)
        ]
        old_conv = self._create_session(
            "ChatGPT/旧对话补档",
            title="三个月前的架构评审",
            source_key="codex",
            session_key="codex:old-90d",
            messages=padding_msgs,
            manifest_extra={"updated_at": now_iso, "ended_at": now_iso},
        )
        self.assertGreater((old_conv.parent.parent / "03_元数据" / "messages.jsonl").stat().st_size, 40000)

        # B: Active session 1 hour ago -> MUST be cooled down (24h default)
        active_conv = self._create_session(
            "ChatGPT/刚聊完的活跃会话",
            title="一小时前活跃讨论",
            source_key="codex",
            session_key="codex:active-1h",
            messages=[
                {"message_id": "a1", "role": "user", "content": "我们正在敲定界渡 Phase 3 的实时冷却窗口与低风险自动合流策略，请列出完整边界。", "timestamp": active_1h},
                {"message_id": "a2", "role": "assistant", "content": "活跃会话默认冷却 24 小时，期间仍可在搜索和聊天记录里正常查看，唯一标记词 COOLDOWN_NEEDLE_991。", "timestamp": active_1h},
            ],
        )

        # C: Active session 2 hours ago using source_position.event_timestamp when timestamp is None
        event_ts_conv = self._create_session(
            "Claude/事件时间戳会话",
            title="两小时前事件时间戳会话",
            source_key="claude",
            session_key="claude:active-2h",
            messages=[
                {"message_id": "e1", "role": "user", "content": "请总结今天关于本地索引优化、增量同步以及轻量元数据指纹缓存方案的讨论要点，确保细节完整。", "timestamp": None, "source_position": {"event_timestamp": active_2h}},
                {"message_id": "e2", "role": "assistant", "content": "好的，已经完整整理了增量同步、元数据指纹缓存与按需读取机制的实施方案，彻底避免每次轮询全盘重算哈希。", "timestamp": None, "source_position": {"event_timestamp": active_2h}},
            ],
        )

        # D: Independent owner-placed loose evidence .md (NO manifest.json) created right now -> MUST NOT be cooled down
        loose_md = self._write_md("90_原始档案/手工整理笔记.md", "# 手工笔记\n\n用户刚刚放进来的独立证据文档。\n")

        wiki = KnowledgeWiki(self.context)
        claimed = wiki.claim(self.client_id, lambda _: None)
        self.assertEqual("claimed", claimed["status"])
        claimed_paths = {item["source_path"] for item in claimed["items"]}

        old_rel = old_conv.relative_to(self.context.root).as_posix()
        active_rel = active_conv.relative_to(self.context.root).as_posix()
        event_ts_rel = event_ts_conv.relative_to(self.context.root).as_posix()
        loose_rel = loose_md.relative_to(self.context.root).as_posix()

        # 90-day old backfilled chat & loose .md are admitted; 1h & 2h active chats are cooled down
        self.assertIn(old_rel, claimed_paths)
        self.assertIn(loose_rel, claimed_paths)
        self.assertNotIn(active_rel, claimed_paths)
        self.assertNotIn(event_ts_rel, claimed_paths)

        self.assertEqual(2, claimed["cooling_down_count"])
        self.assertEqual(24, claimed["cooldown_hours"])
        cd_paths = {row["source_path"] for row in claimed["cooling_down"]}
        self.assertEqual({active_rel, event_ts_rel}, cd_paths)
        for row in claimed["cooling_down"]:
            self.assertGreater(row["remaining_seconds"], 0)
            self.assertTrue(row["last_active_at"])
            self.assertTrue(row["cooldown_until"])

        # Organizer.status() transparently exposes cooling_down metadata stored on job
        org_status = Organizer(self.context).status(self.client_id, claimed["job_id"])
        self.assertEqual(2, org_status["cooling_down_count"])
        self.assertEqual(24, org_status["cooldown_hours"])

        # KnowledgeWiki.status() & GET /api/wiki/status expose policy + cooling_down fields
        st_resp = self.http.get("/api/wiki/status", params={"refresh": 1})
        self.assertEqual(200, st_resp.status_code, st_resp.text)
        st = st_resp.json()
        self.assertEqual({"auto_merge_low_risk": False, "cooldown_hours": 24, "filter_short_shells": True}, st["policy"])
        self.assertEqual(2, st["cooling_down_count"])
        self.assertEqual(2, len(st["cooling_down"]))
        self.assertEqual(0, st["recent_auto_merges_count"])

        # Cooling-down session MUST remain visible in conversation_visibility, search, and session_archive!
        self.assertIsNone(conversation_visibility.source_exclusion_reason(self.context, active_rel))
        search_res = RetrievalService(self.context, vector_backend=False).search("COOLDOWN_NEEDLE_991", mode="keyword", scope="evidence")
        self.assertTrue(any(r["source_path"] == active_rel for r in search_res["results"]))
        with patch.object(session_archive, "CANONICAL_ROOT", self.context.raw_archive), \
             patch.object(session_archive, "SESSIONS_PATH", self.context.sessions_state), \
             patch.object(session_archive, "DISPLAY_CACHE", self.context.cache / "archive-display.json"), \
             patch.object(session_archive, "active_workspace", return_value=self.context), \
             patch("knowledge_bridge.original_archive_import.session_records", return_value=[]):
            listed = session_archive.list_archive_summaries()
            self.assertTrue(any(item["session_id"] == "codex:active-1h" for item in listed["items"]))

    # =========================================================================
    # 2. Short-shell filter skips subagent/empty shells and keeps real short Q&A
    # =========================================================================

    def test_short_shell_filter_skips_empty_shells_and_preserves_substantive_qa(self):
        old_ts = _iso(datetime.now(timezone.utc) - timedelta(days=5))

        # Shell 1: system/developer/analysis noise + tiny user ping ("你好") -> skipped
        shell_subagent = self._create_session(
            "Codex/极短空壳1",
            title="子代理空壳",
            source_key="codex",
            session_key="codex:shell-1",
            messages=[
                {"message_id": "s1", "role": "system", "content": "x" * 200, "timestamp": old_ts},
                {"message_id": "s2", "role": "user", "content": "开发提示词", "timestamp": old_ts, "provenance": {"source_role": "developer"}},
                {"message_id": "s3", "role": "assistant", "content": "内部思考" * 40, "timestamp": old_ts, "provenance": {"assistant_phase": "analysis"}},
                {"message_id": "s4", "role": "user", "content": "好的", "timestamp": old_ts},
            ],
            manifest_extra={"message_count": 2},
        )

        # Shell 2: paired user+assistant but < 80 valid chars -> skipped
        shell_tiny = self._create_session(
            "Codex/极短寒暄",
            title="寒暄两句",
            source_key="codex",
            session_key="codex:shell-2",
            messages=[
                {"message_id": "t1", "role": "user", "content": "在吗？", "timestamp": old_ts},
                {"message_id": "t2", "role": "assistant", "content": "在的，有什么可以帮你？", "timestamp": old_ts},
            ],
        )

        # Valid short Q&A: only 2 messages & < 4096 bytes, paired user+assistant with >= 80 valid chars -> KEPT
        valid_short_qa = self._create_session(
            "Codex/正常短问答",
            title="正常短问答",
            source_key="codex",
            session_key="codex:valid-short",
            messages=[
                {"message_id": "q1", "role": "user", "content": "请问界渡的正式知识区采用什么格式存储，以及为什么不用私有数据库？", "timestamp": old_ts},
                {"message_id": "q2", "role": "assistant", "content": "界渡的正式知识区全部使用普通可读的 Markdown 文件保存，向量与实体索引均为可删可重建的派生侧车，保证用户完全掌握数据主权。", "timestamp": old_ts},
            ],
        )

        wiki = KnowledgeWiki(self.context)
        claimed = wiki.claim(self.client_id, lambda _: None)
        self.assertEqual("claimed", claimed["status"])
        admitted = {item["source_path"] for item in claimed["items"]}

        self.assertIn(valid_short_qa.relative_to(self.context.root).as_posix(), admitted)
        self.assertNotIn(shell_subagent.relative_to(self.context.root).as_posix(), admitted)
        self.assertNotIn(shell_tiny.relative_to(self.context.root).as_posix(), admitted)
        self.assertEqual(2, claimed["skipped_short_shells_count"])

        # Disabling filter_short_shells via API updates status immediately
        pol_resp = self.http.post("/api/wiki/policy", json={"filter_short_shells": False})
        self.assertEqual(200, pol_resp.status_code, pol_resp.text)
        self.assertFalse(pol_resp.json()["policy"]["filter_short_shells"])
        st = self.http.get("/api/wiki/status").json()
        self.assertEqual(0, st["skipped_short_shells_count"])

    # =========================================================================
    # 3. POST /api/wiki/policy boundary validation, persistence & cooldown_hours=0
    # =========================================================================

    def test_wiki_policy_api_boundaries_persistence_and_cooldown_zero(self):
        active_1h = _iso(datetime.now(timezone.utc) - timedelta(hours=1))
        active_conv = self._create_session(
            "Codex/冷却开关验证",
            title="一小时前会话",
            source_key="codex",
            session_key="codex:cd-toggle",
            messages=[
                {"message_id": "m1", "role": "user", "content": "请帮我确认这次关于冷却参数设置为零时能够立即放行活跃会话的完整逻辑。", "timestamp": active_1h},
                {"message_id": "m2", "role": "assistant", "content": "当 cooldown_hours 设为 0 时，冷却检查会被关闭，刚刚活跃的会话也会立即纳入本轮待整理清单。", "timestamp": active_1h},
            ],
        )

        # Invalid boundary inputs MUST be rejected with 422
        for bad_body in (
            {"cooldown_hours": -1},
            {"cooldown_hours": 169},
            {"cooldown_hours": True},
            {"cooldown_hours": False},
            {"auto_merge_low_risk": 1},
            {"filter_short_shells": "true"},
        ):
            with self.subTest(bad_body=bad_body):
                r = self.http.post("/api/wiki/policy", json=bad_body)
                self.assertEqual(422, r.status_code, r.text)

        # Default cooldown_hours=24 keeps active_conv in cooling_down
        wiki = KnowledgeWiki(self.context)
        up = wiki.claim(self.client_id, lambda _: None)
        self.assertEqual("up_to_date", up["status"])
        self.assertEqual(1, up["cooling_down_count"])

        # Set cooldown_hours=0 & persist to knowledge-wiki.json
        ok = self.http.post("/api/wiki/policy", json={"cooldown_hours": 0, "auto_merge_low_risk": True})
        self.assertEqual(200, ok.status_code, ok.text)
        self.assertEqual({"ok": True, "policy": {"auto_merge_low_risk": True, "cooldown_hours": 0, "filter_short_shells": True}}, ok.json())

        disk_state = json.loads((self.context.state / "knowledge-wiki.json").read_text("utf-8"))
        self.assertEqual(0, disk_state["cooldown_hours"])
        self.assertTrue(disk_state["auto_merge_low_risk"])

        # With cooldown_hours=0, active_conv is now admitted immediately
        claimed = wiki.claim(self.client_id, lambda _: None, new_batch=True)
        self.assertEqual("claimed", claimed["status"])
        self.assertEqual(0, claimed["cooling_down_count"])
        self.assertEqual([active_conv.relative_to(self.context.root).as_posix()], [i["source_path"] for i in claimed["items"]])

    # =========================================================================
    # 4 & 5. Auto-merge default-off, valid low-risk auto-merge, and ALL hard gates
    # =========================================================================

    def test_auto_merge_default_off_and_deterministic_hard_gates(self):
        ev_file = self._write_md("90_原始档案/证据源.md", "经过实测确认：界渡 Phase 3 完成了冷却窗口与低风险自动合流门禁。\n")
        ev = self._evidence_for(ev_file)

        live_proj = self._write_md(
            "02_项目/界渡/当前状态.md",
            "---\ndocument_role: current_snapshot\n---\n# 界渡\n\n## 当前进展\n\n旧进展记录。\n\n## 核心规则\n\n核心受保护规则内容。\n\n## 人工备注\n\n主人手写备注。\n",
        )
        know_doc = self._write_md("03_知识/工具方法.md", "# 工具方法\n\n## 常用做法\n\n旧做法内容。\n")
        sys_doc = self._write_md("00_系统/系统说明.md", "# 系统说明\n\n## 当前进展\n\n系统区内容。\n")
        cur_doc = self._write_md("01_当前状态/优先事项.md", "# 优先事项\n\n## 当前进展\n\n当前状态层内容。\n")
        old_sup = self._write_md(
            "03_知识/旧策略.md",
            "---\nsuperseded_by: 03_知识/工具方法.md\nsuperseded_reason: 已被替代\n---\n# 旧策略\n\n## 当前进展\n\n旧策略章节。\n",
        )
        hist_doc = self._write_md(
            "03_知识/历史归档.md",
            "---\ndocument_role: historical_record\n---\n# 历史归档\n\n## 当前进展\n\n历史记录章节。\n",
        )

        def submit_org(payload: dict):
            return self.http.post("/api/client-access/organizer/submit", headers=self._auth_headers(), json=payload)

        # (A) auto_merge_low_risk=False (default): valid low-risk patch_section MUST stay pending!
        proj_before = live_proj.read_text("utf-8")
        r_off = submit_org({
            "target_path": "02_项目/界渡/当前状态.md",
            "action": "patch_section",
            "section": "当前进展",
            "expected_section_hash": section_hash(proj_before, "当前进展"),
            "proposed_content": "默认关闭自动合流时的提案内容。",
            "reason": "更新项目进展",
            "evidence": [ev],
            "request_id": "req-default-off",
        })
        self.assertEqual(200, r_off.status_code, r_off.text)
        self.assertEqual("pending", r_off.json()["status"])
        self.assertFalse(r_off.json().get("auto_merged", False))
        self.assertFalse(r_off.json()["formal_write_performed"])
        self.assertEqual(proj_before, live_proj.read_text("utf-8"))

        # Enable auto_merge_low_risk=True
        self.assertEqual(200, self.http.post("/api/wiki/policy", json={"auto_merge_low_risk": True}).status_code)

        # (B) Valid low-risk patch_section on 02_项目/ -> auto-merges cleanly & writes Writer snapshot!
        r_ok = submit_org({
            "target_path": "02_项目/界渡/当前状态.md",
            "action": "patch_section",
            "section": "当前进展",
            "expected_section_hash": section_hash(proj_before, "当前进展"),
            "proposed_content": "Phase 3 冷却窗口与低风险自动合流已完成验证。",
            "reason": "自动合流进展更新",
            "evidence": [ev],
            "request_id": "req-auto-ok",
        })
        self.assertEqual(200, r_ok.status_code, r_ok.text)
        body_ok = r_ok.json()
        self.assertTrue(body_ok["auto_merged"])
        self.assertTrue(body_ok["formal_write_performed"])
        self.assertEqual("written", body_ok["status"])
        v_id = body_ok["writer_version"]
        self.assertRegex(v_id, r"^v_[a-f0-9]{32}$")
        self.assertIn("Phase 3 冷却窗口与低风险自动合流已完成验证。", live_proj.read_text("utf-8"))

        # Check Writer version detail & filtered list APIs & wiki status count
        v_detail = self.http.get(f"/api/memory/writer/versions/{v_id}").json()
        self.assertTrue(v_detail["auto_merged"])
        self.assertEqual("low_risk_auto_merge", v_detail["authorization_kind"])
        self.assertFalse(v_detail["undone"])
        self.assertTrue(v_detail["can_undo"])
        self.assertEqual("当前进展", v_detail["section"])

        am_true = self.http.get("/api/memory/writer/versions", params={"auto_merged": "true"}).json()
        am_false = self.http.get("/api/memory/writer/versions", params={"auto_merged": "false"}).json()
        self.assertEqual(1, am_true["total"])
        self.assertEqual(v_id, am_true["versions"][0]["version"])
        self.assertEqual(0, am_false["total"])

        st_after = self.http.get("/api/wiki/status", params={"refresh": 1}).json()
        self.assertEqual(1, st_after["recent_auto_merges_count"])

        # (C) Every unsafe / non-low-risk case MUST be hard-gated and stay pending with disk untouched!
        blocked_cases = [
            (
                "system_layer",
                sys_doc,
                {
                    "target_path": "00_系统/系统说明.md",
                    "action": "patch_section",
                    "section": "当前进展",
                    "expected_section_hash": section_hash(sys_doc.read_text("utf-8"), "当前进展"),
                    "proposed_content": "试图自动改系统区。",
                    "reason": "改系统区",
                    "evidence": [ev],
                    "request_id": "req-blk-sys",
                },
            ),
            (
                "current_state_layer",
                cur_doc,
                {
                    "target_path": "01_当前状态/优先事项.md",
                    "action": "patch_section",
                    "section": "当前进展",
                    "expected_section_hash": section_hash(cur_doc.read_text("utf-8"), "当前进展"),
                    "proposed_content": "试图自动改当前状态层。",
                    "reason": "改当前状态层",
                    "evidence": [ev],
                    "request_id": "req-blk-cur",
                },
            ),
            (
                "create_action",
                self.context.root / "03_知识/新建页面.md",
                {
                    "target_path": "03_知识/新建页面.md",
                    "action": "create",
                    "expected_target_hash": "missing",
                    "proposed_content": "# 新建页面\n\n新建内容。\n",
                    "reason": "尝试自动新建",
                    "evidence": [ev],
                    "request_id": "req-blk-create",
                },
            ),
            (
                "update_action",
                know_doc,
                {
                    "target_path": "03_知识/工具方法.md",
                    "action": "update",
                    "expected_target_hash": sha(know_doc.read_bytes()),
                    "proposed_content": "# 工具方法\n\n## 常用做法\n\n整文件覆写。\n",
                    "reason": "尝试自动整文件更新",
                    "evidence": [ev],
                    "request_id": "req-blk-update",
                },
            ),
            (
                "supersede_action",
                know_doc,
                {
                    "target_path": "03_知识/工具方法.md",
                    "action": "supersede",
                    "expected_target_hash": sha(know_doc.read_bytes()),
                    "proposed_content": "# 工具方法\n\n## 常用做法\n\n取代重写。\n",
                    "reason": "尝试自动取代",
                    "evidence": [ev],
                    "request_id": "req-blk-supersede",
                },
            ),
            (
                "protected_section_core_rule",
                live_proj,
                {
                    "target_path": "02_项目/界渡/当前状态.md",
                    "action": "patch_section",
                    "section": "核心规则",
                    "expected_section_hash": section_hash(live_proj.read_text("utf-8"), "核心规则"),
                    "proposed_content": "试图改核心规则章节。",
                    "reason": "改核心规则",
                    "evidence": [ev],
                    "request_id": "req-blk-sec-rule",
                },
            ),
            (
                "protected_section_manual_note",
                live_proj,
                {
                    "target_path": "02_项目/界渡/当前状态.md",
                    "action": "patch_section",
                    "section": "人工备注",
                    "expected_section_hash": section_hash(live_proj.read_text("utf-8"), "人工备注"),
                    "proposed_content": "试图改人工备注章节。",
                    "reason": "改人工备注",
                    "evidence": [ev],
                    "request_id": "req-blk-sec-note",
                },
            ),
            (
                "has_uncertainties",
                know_doc,
                {
                    "target_path": "03_知识/工具方法.md",
                    "action": "patch_section",
                    "section": "常用做法",
                    "expected_section_hash": section_hash(know_doc.read_text("utf-8"), "常用做法"),
                    "proposed_content": "含不确定项的新做法。",
                    "reason": "含不确定项",
                    "uncertainties": ["尚不确定是否适用旧环境"],
                    "evidence": [ev],
                    "request_id": "req-blk-unc",
                },
            ),
            (
                "has_conflict_status",
                know_doc,
                {
                    "target_path": "03_知识/工具方法.md",
                    "action": "patch_section",
                    "section": "常用做法",
                    "expected_section_hash": section_hash(know_doc.read_text("utf-8"), "常用做法"),
                    "proposed_content": "含冲突的新做法。",
                    "reason": "含冲突",
                    "conflict_status": "possible",
                    "evidence": [ev],
                    "request_id": "req-blk-conflict",
                },
            ),
            (
                "superseded_page",
                old_sup,
                {
                    "target_path": "03_知识/旧策略.md",
                    "action": "patch_section",
                    "section": "当前进展",
                    "expected_section_hash": section_hash(old_sup.read_text("utf-8"), "当前进展"),
                    "proposed_content": "试图改已被替代的旧页。",
                    "reason": "改旧页",
                    "evidence": [ev],
                    "request_id": "req-blk-superseded",
                },
            ),
            (
                "historical_record_page",
                hist_doc,
                {
                    "target_path": "03_知识/历史归档.md",
                    "action": "patch_section",
                    "section": "当前进展",
                    "expected_section_hash": section_hash(hist_doc.read_text("utf-8"), "当前进展"),
                    "proposed_content": "试图改历史记录页。",
                    "reason": "改历史页",
                    "evidence": [ev],
                    "request_id": "req-blk-hist",
                },
            ),
            (
                "archive_previous_to_system_layer",
                know_doc,
                {
                    "target_path": "03_知识/工具方法.md",
                    "action": "patch_section",
                    "section": "常用做法",
                    "expected_section_hash": section_hash(know_doc.read_text("utf-8"), "常用做法"),
                    "archive_previous_to": "00_系统/非法沉淀.md",
                    "proposed_content": "试图沉淀到系统层。",
                    "reason": "非法演进目标",
                    "evidence": [ev],
                    "request_id": "req-blk-arch-sys",
                },
            ),
            (
                "archive_previous_to_project_evolution_log",
                know_doc,
                {
                    "target_path": "03_知识/工具方法.md",
                    "action": "patch_section",
                    "section": "常用做法",
                    "expected_section_hash": section_hash(know_doc.read_text("utf-8"), "常用做法"),
                    "archive_previous_to": "02_项目/界渡/演进历史.md",
                    "proposed_content": "试图借道演进历史自动合流。",
                    "reason": "演进历史需人工确认",
                    "evidence": [ev],
                    "request_id": "req-blk-arch-evo",
                },
            ),
        ]

        evo_target = self.context.root / "02_项目/界渡/演进历史.md"
        for label, target_file, payload in blocked_cases:
            with self.subTest(case=label):
                existed_before = target_file.exists()
                bytes_before = target_file.read_bytes() if existed_before else None
                resp = submit_org(payload)
                self.assertEqual(200, resp.status_code, f"{label}: {resp.text}")
                data = resp.json()
                self.assertEqual("pending", data["status"], f"{label} must stay pending")
                self.assertFalse(data.get("auto_merged", False), f"{label} must not auto-merge")
                self.assertFalse(data["formal_write_performed"], f"{label} must not write formally")
                self.assertEqual(existed_before, target_file.exists(), f"{label} existence changed")
                if existed_before:
                    self.assertEqual(bytes_before, target_file.read_bytes(), f"{label} disk content changed")
        self.assertFalse(evo_target.exists())

        # Direct unit check: archive_previous_to returns exact hard-gate reason
        c_arch = {
            "status": "pending",
            "conflicts": [],
            "supersedes": [],
            "evidence": [ev],
            "provenance": {
                "interface": "external_organizer",
                "target_path": "03_知识/工具方法.md",
                "proposed_action": "patch_section",
                "section": "常用做法",
                "archive_previous_to": "02_项目/界渡/演进历史.md",
                "evidence_verified": True,
                "conflict_status": "none",
                "uncertainties": [],
            },
        }
        allowed_arch, reason_arch = evaluate_auto_merge_risk(self.context, c_arch)
        self.assertFalse(allowed_arch)
        self.assertEqual("archive_previous_to_requires_review", reason_arch)

        # Direct unit check: candidate with supersedes list is rejected by evaluate_auto_merge_risk
        c_sup = {
            "status": "pending",
            "conflicts": [],
            "supersedes": ["03_知识/旧策略.md"],
            "evidence": [ev],
            "provenance": {
                "interface": "external_organizer",
                "target_path": "03_知识/工具方法.md",
                "proposed_action": "patch_section",
                "section": "常用做法",
                "evidence_verified": True,
                "conflict_status": "none",
                "uncertainties": [],
            },
        }
        allowed, reason = evaluate_auto_merge_risk(self.context, c_sup)
        self.assertFalse(allowed)
        self.assertEqual("has_supersedes", reason)

        # (D) Concurrent apply failure leaves candidate strictly in pending (never approved_staging or lost)
        know_before = know_doc.read_text("utf-8")
        with patch.object(web, "production_apply", side_effect=ValueError("模拟并发哈希变化")):
            r_fail = submit_org({
                "target_path": "03_知识/工具方法.md",
                "action": "patch_section",
                "section": "常用做法",
                "expected_section_hash": section_hash(know_before, "常用做法"),
                "proposed_content": "并发失败回退测试内容。",
                "reason": "并发测试",
                "evidence": [ev],
                "request_id": "req-concurrent-fail",
            })
        self.assertEqual(200, r_fail.status_code, r_fail.text)
        self.assertEqual("pending", r_fail.json()["status"])
        self.assertFalse(r_fail.json().get("auto_merged", False))
        self.assertEqual("pending", memory.candidate_source(r_fail.json()["candidate_id"])["status"])
        self.assertEqual(know_before, know_doc.read_text("utf-8"))

        # (E) Post-apply bookkeeping failure MUST NOT be swallowed into 200 status="pending"/formal_write_performed=False
        with patch.object(web, "mark_candidate_written", side_effect=RuntimeError("模拟写盘后记账异常")):
            r_post_fail = submit_org({
                "target_path": "03_知识/工具方法.md",
                "action": "patch_section",
                "section": "常用做法",
                "expected_section_hash": section_hash(know_before, "常用做法"),
                "proposed_content": "写盘后记账失败绝不静默伪报未写入。",
                "reason": "写盘后记账异常测试",
                "evidence": [ev],
                "request_id": "req-post-apply-fail",
            })
        self.assertEqual(500, r_post_fail.status_code, r_post_fail.text)
        self.assertIn("已写入版本 v_", r_post_fail.json()["detail"])
        self.assertIn("写盘后记账失败绝不静默伪报未写入。", know_doc.read_text("utf-8"))

    def test_direct_patch_of_evolution_log_requires_review(self):
        ev = self._evidence_for(self._write_md("90_原始档案/进度.md", "本轮验收已完成。"))
        self.assertEqual(200, self.http.post("/api/wiki/policy", json={"auto_merge_low_risk": True}).status_code)
        for index, (path, header) in enumerate([
            ("02_项目/演示/演进历史.md", ""),
            ("03_知识/更新记录.md", "---\ndocument_role: evolution_log\n---\n"),
            ("02_项目/副本/演进历史.md", "---\ndocument_role: current_snapshot\n---\n"),
            # Oversized pages are omitted from the ontology's document index.
            ("03_知识/长期记录.md", "---\ndocument_role: evolution_log\n---\n" + "x" * (1024 * 1024) + "\n"),
        ]):
            with self.subTest(path=path):
                doc = self._write_md(path, header + "# 记录\n\n## 当前进展\n\n等待验收。\n")
                before = doc.read_bytes()
                response = self.http.post("/api/client-access/organizer/submit", headers=self._auth_headers(), json={
                    "target_path": path, "action": "patch_section", "section": "当前进展",
                    "expected_target_hash": sha(before), "proposed_content": "本轮验收已完成。",
                    "reason": "补充进度", "evidence": [ev], "request_id": f"direct-evolution-{index}",
                })
                self.assertEqual(200, response.status_code, response.text)
                self.assertEqual("pending", response.json()["status"])
                self.assertFalse(response.json()["formal_write_performed"])
                self.assertEqual(before, doc.read_bytes())

    # =========================================================================
    # 6. GET /api/wiki/auto-merges & one-click undo (with manual-edit protection)
    # =========================================================================

    def test_auto_merge_list_one_click_undo_and_manual_edit_protection(self):
        ev_file = self._write_md("90_原始档案/工具证据.md", "工具命令已更新为新版参数。\n")
        ev = self._evidence_for(ev_file)
        doc = self._write_md("03_知识/工具记录.md", "# 工具记录\n\n## 常用命令\n\n旧命令 v1。\n")
        original_bytes = doc.read_bytes()

        self.assertEqual(200, self.http.post("/api/wiki/policy", json={"auto_merge_low_risk": True}).status_code)

        # 1. Auto-merge v1
        r1 = self.http.post(
            "/api/client-access/organizer/submit",
            headers=self._auth_headers(),
            json={
                "target_path": "03_知识/工具记录.md",
                "action": "patch_section",
                "section": "常用命令",
                "expected_section_hash": section_hash(doc.read_text("utf-8"), "常用命令"),
                "proposed_content": "新命令 v2（自动合流）。",
                "reason": "更新工具命令",
                "evidence": [ev],
                "request_id": "req-undo-v1",
            },
        )
        self.assertEqual(200, r1.status_code, r1.text)
        v1 = r1.json()["writer_version"]
        cid1 = r1.json()["candidate_id"]
        self.assertIn("新命令 v2（自动合流）。", doc.read_text("utf-8"))

        # GET /api/wiki/auto-merges lists v1 with can_undo=True, undone=False
        am_list = self.http.get("/api/wiki/auto-merges", params={"limit": 20})
        self.assertEqual(200, am_list.status_code, am_list.text)
        am_data = am_list.json()
        self.assertEqual(1, am_data["count"])
        self.assertTrue(am_data["policy"]["auto_merge_low_risk"])
        self.assertEqual(v1, am_data["versions"][0]["version"])
        self.assertEqual("03_知识/工具记录.md", am_data["versions"][0]["target"])
        self.assertEqual(am_data["versions"][0]["target"], am_data["versions"][0]["target_path"])
        self.assertTrue(am_data["versions"][0]["at"])
        self.assertEqual(am_data["versions"][0]["at"], am_data["versions"][0]["applied_at"])
        self.assertTrue(am_data["versions"][0]["auto_merged"])
        self.assertTrue(am_data["versions"][0]["can_undo"])
        self.assertFalse(am_data["versions"][0]["undone"])

        # 2. One-click undo restores exact original file bytes & updates audit/status/candidate
        r_undo = self.http.post(f"/api/memory/writer/versions/{v1}/undo")
        self.assertEqual(200, r_undo.status_code, r_undo.text)
        self.assertTrue(r_undo.json()["undone"])
        self.assertEqual(original_bytes, doc.read_bytes())
        self.assertNotEqual("written", memory.candidate_source(cid1)["status"])

        v1_after = self.http.get(f"/api/memory/writer/versions/{v1}").json()
        self.assertTrue(v1_after["undone"])
        self.assertFalse(v1_after["can_undo"])
        self.assertEqual(0, self.http.get("/api/wiki/status").json()["recent_auto_merges_count"])

        # 3. Auto-merge v2, then user manually edits the file -> undo MUST refuse with 409 & preserve user's edit!
        r2 = self.http.post(
            "/api/client-access/organizer/submit",
            headers=self._auth_headers(),
            json={
                "target_path": "03_知识/工具记录.md",
                "action": "patch_section",
                "section": "常用命令",
                "expected_section_hash": section_hash(doc.read_text("utf-8"), "常用命令"),
                "proposed_content": "新命令 v3（自动合流）。",
                "reason": "再次更新工具命令",
                "evidence": [ev],
                "request_id": "req-undo-v2",
            },
        )
        self.assertEqual(200, r2.status_code, r2.text)
        v2 = r2.json()["writer_version"]

        manual_text = doc.read_text("utf-8") + "\n主人手动补充的重要内容。\n"
        doc.write_text(manual_text, encoding="utf-8")

        v2_detail = self.http.get(f"/api/memory/writer/versions/{v2}").json()
        self.assertFalse(v2_detail["can_undo"])
        self.assertFalse(v2_detail["undone"])

        r_undo_blocked = self.http.post(f"/api/memory/writer/versions/{v2}/undo")
        self.assertEqual(409, r_undo_blocked.status_code, r_undo_blocked.text)
        self.assertEqual(manual_text, doc.read_text("utf-8"))

    def test_writer_commit_error_propagates_500_on_auto_merge_and_undo_and_recovers_prepared_audit(self):
        ev = self._evidence_for(self._write_md("90_原始档案/提交审计证据.md", "验证 WriterCommitError 与恢复审计。\n"))
        rel = "03_知识/提交审计.md"
        doc = self._write_md(rel, "## 当前进展\n\n旧内容。\n")
        self.assertEqual(200, self.http.post("/api/wiki/policy", json={"auto_merge_low_risk": True}).status_code)

        # 1. Post-write audit failure during auto-merge MUST propagate HTTP 500 (never silently report pending)
        with patch.object(Writer, "_audit", side_effect=OSError("disk audit full")):
            r_err = self.http.post(
                "/api/client-access/organizer/submit",
                headers=self._auth_headers(),
                json={
                    "target_path": rel, "action": "patch_section", "section": "当前进展",
                    "expected_section_hash": section_hash(doc.read_text("utf-8"), "当前进展"),
                    "proposed_content": "已落盘但审计失败。", "reason": "审计异常测试",
                    "evidence": [ev], "request_id": "req-writer-commit-err",
                },
            )
        self.assertEqual(500, r_err.status_code, r_err.text)
        self.assertIn("已写入版本 v_", r_err.json()["detail"])
        self.assertIn("已落盘但审计失败。", doc.read_text("utf-8"))

        # 2. Prepared recovery in apply() & undo_prepared recovery in undo() both complete audit,
        #    and torn audit.jsonl trailing line is preserved cleanly with a newline separator.
        w = production_writer.writer("production")
        audit_path = w.versions / "audit.jsonl"
        audit_path.parent.mkdir(parents=True, exist_ok=True)
        audit_path.write_bytes(b'{"partial_torn":')
        rel2 = "03_知识/恢复审计.md"
        preview = w.preview(rel2, "恢复", "恢复正文。", action="create")
        with patch.object(w, "_finish_apply", side_effect=WriterCommitError("模拟 prepared 阶段中断")):
            with self.assertRaises(WriterCommitError):
                w.apply(preview, True)
        manifest_path = w.versions / ("v_" + preview["preview_id"]) / "manifest.json"
        self.assertEqual("prepared", json.loads(manifest_path.read_text("utf-8"))["state"])
        recovered = w.apply(preview, True)
        self.assertEqual("applied", recovered["state"])

        # 3. Post-restore audit failure during undo() raises WriterCommitError -> HTTP 500 on route
        with patch.object(Writer, "_audit", side_effect=OSError("undo audit failed")):
            r_undo_err = self.http.post(f"/api/memory/writer/versions/{recovered['version']}/undo")
        self.assertEqual(500, r_undo_err.status_code, r_undo_err.text)
        self.assertIn("已撤销版本", r_undo_err.json()["detail"])

        # Verify torn line preserved and recovered apply audit written on its own valid JSON line
        audit_lines = audit_path.read_text("utf-8").splitlines()
        self.assertEqual('{"partial_torn":', audit_lines[0])
        self.assertEqual(recovered["version"], json.loads(audit_lines[1])["version"])
        self.assertEqual("apply", json.loads(audit_lines[1])["action"])


if __name__ == "__main__":
    unittest.main()
