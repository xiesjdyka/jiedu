import asyncio,os,sys,tempfile,unittest
from pathlib import Path
from unittest.mock import patch
import knowledge_bridge.mcp_audit as audit


class MCPAuditTests(unittest.TestCase):
    def test_success_rejection_and_parameter_summary(self):
        with tempfile.TemporaryDirectory() as tmp,patch.object(audit,"AUDIT_PATH",Path(tmp)/"audit.jsonl"):
            with audit.audited("hermes","search_memory",{"query":"x"*400}):pass
            with self.assertRaises(PermissionError):
                with audit.audited("hermes","memory_bootstrap",{}):raise PermissionError("closed")
            result=audit.client_summary("hermes")
            self.assertEqual(2,result["mcp_call_count"]);self.assertEqual("rejected",result["last_mcp_outcome"]);self.assertLessEqual(len(result["recent_mcp_calls"][0]["parameters"]["query"]),181)

    def test_mcp_tool_profiles_protected_hiding_call_compat_and_organize_folding(self):
        from knowledge_bridge import mcp_protocol, mcp_server
        from knowledge_bridge.client_access import (
            ClientIdentityRegistry, ClientPermissionService,
            KnowledgeScope, ClientOperation, PolicyDecision,
        )
        from knowledge_bridge.workspace import initialize_workspace

        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            ws = initialize_workspace(base / "vault")
            registry = ClientIdentityRegistry(ws, base / "machine")
            permissions = ClientPermissionService(registry)
            created = registry.create("mcp_profile_ai", "Profile AI", "codex", "stdio")
            identity = registry.authenticate(created["claimed_id"], created["secret"])

            with patch.multiple(
                mcp_server,
                _REGISTRY=registry,
                _PERMISSIONS=permissions,
                _IDENTITY=identity,
                _ACCESS_READY=True,
                CLIENT_ID=created["claimed_id"],
            ):
                # 1. Default profile == core: exactly 11 tools, protected hidden when no protected allow
                with patch.dict(os.environ, {}, clear=False):
                    os.environ.pop("KNOWLEDGE_BRIDGE_TOOL_PROFILE", None)
                    core_tools = asyncio.run(mcp_protocol.server.list_tools())
                core_names = {t.name for t in core_tools}
                self.assertEqual(mcp_server.CORE_VISIBLE_TOOLS, core_names)
                self.assertEqual(11, len(core_names))
                self.assertFalse(core_names & mcp_server.PROTECTED_VISIBLE_TOOLS)
                self.assertFalse(core_names & mcp_server.LEGACY_HIDDEN_TOOLS)
                self.assertNotIn("session_archive", core_names)
                org_tool = next(t for t in core_tools if t.name == "knowledge_organize")
                self.assertIn("仅用于批量整理/活体百科更新，日常问答勿用", org_tool.description or "")
                self.assertEqual({"action", "payload"}, set((org_tool.input_schema or {}).get("properties", {})))

                # 2. Protected tools expose ONLY on valid PolicyDecision.ASK (read_protected / export_protected).
                # Forbidden persistent protected=ALLOW and DENY MUST both keep protected tools hidden!
                permissions.set_policy(
                    identity.internal_id,
                    KnowledgeScope.PROTECTED,
                    ClientOperation.READ_PROTECTED,
                    PolicyDecision.ALLOW,
                )
                with patch.dict(os.environ, {"KNOWLEDGE_BRIDGE_TOOL_PROFILE": "core"}):
                    core_persistent_allow = {t.name for t in asyncio.run(mcp_protocol.server.list_tools())}
                self.assertEqual(mcp_server.CORE_VISIBLE_TOOLS, core_persistent_allow)

                permissions.set_policy(
                    identity.internal_id,
                    KnowledgeScope.PROTECTED,
                    ClientOperation.READ_PROTECTED,
                    PolicyDecision.ASK,
                )
                with patch.dict(os.environ, {"KNOWLEDGE_BRIDGE_TOOL_PROFILE": "core"}):
                    core_with_prot = {t.name for t in asyncio.run(mcp_protocol.server.list_tools())}
                self.assertEqual(mcp_server.CORE_VISIBLE_TOOLS | mcp_server.PROTECTED_VISIBLE_TOOLS, core_with_prot)
                self.assertEqual(16, len(core_with_prot))

                # Also works for export_protected=ASK when read_protected=DENY
                permissions.set_policy(
                    identity.internal_id,
                    KnowledgeScope.PROTECTED,
                    ClientOperation.READ_PROTECTED,
                    PolicyDecision.DENY,
                )
                permissions.set_policy(
                    identity.internal_id,
                    KnowledgeScope.PROTECTED,
                    ClientOperation.EXPORT_PROTECTED,
                    PolicyDecision.ASK,
                )
                with patch.dict(os.environ, {"KNOWLEDGE_BRIDGE_TOOL_PROFILE": "organizer"}):
                    org_export_ask = {t.name for t in asyncio.run(mcp_protocol.server.list_tools())}
                self.assertEqual(
                    mcp_server.CORE_VISIBLE_TOOLS | mcp_server.ORGANIZER_VISIBLE_EXTRA | mcp_server.PROTECTED_VISIBLE_TOOLS,
                    org_export_ask,
                )

                # Reset to DENY -> hidden again
                permissions.set_policy(
                    identity.internal_id,
                    KnowledgeScope.PROTECTED,
                    ClientOperation.EXPORT_PROTECTED,
                    PolicyDecision.DENY,
                )
                with patch.dict(os.environ, {"KNOWLEDGE_BRIDGE_TOOL_PROFILE": "core"}):
                    core_deny = {t.name for t in asyncio.run(mcp_protocol.server.list_tools())}
                self.assertEqual(mcp_server.CORE_VISIBLE_TOOLS, core_deny)

                # Invalid profile falls back safely to core
                with patch.dict(os.environ, {"KNOWLEDGE_BRIDGE_TOOL_PROFILE": "invalid_mode_xyz"}):
                    fallback_names = {t.name for t in asyncio.run(mcp_protocol.server.list_tools())}
                self.assertEqual(mcp_server.CORE_VISIBLE_TOOLS, fallback_names)

                # Unauthenticated / revoked client fails closed (hides protected tools even if ASK rule existed)
                permissions.set_policy(
                    identity.internal_id,
                    KnowledgeScope.PROTECTED,
                    ClientOperation.READ_PROTECTED,
                    PolicyDecision.ASK,
                )
                with patch.object(mcp_server, "_IDENTITY", None):
                    with patch.dict(os.environ, {"KNOWLEDGE_BRIDGE_TOOL_PROFILE": "core"}):
                        self.assertEqual(mcp_server.CORE_VISIBLE_TOOLS, {t.name for t in asyncio.run(mcp_protocol.server.list_tools())})
                permissions.set_policy(
                    identity.internal_id,
                    KnowledgeScope.PROTECTED,
                    ClientOperation.READ_PROTECTED,
                    PolicyDecision.DENY,
                )

                # 3. organizer profile exposes core + 15 organizer actions + session_archive (27 tools)
                with patch.dict(os.environ, {"KNOWLEDGE_BRIDGE_TOOL_PROFILE": "organizer"}):
                    org_names = {t.name for t in asyncio.run(mcp_protocol.server.list_tools())}
                self.assertEqual(mcp_server.CORE_VISIBLE_TOOLS | mcp_server.ORGANIZER_VISIBLE_EXTRA, org_names)
                self.assertEqual(27, len(org_names))
                self.assertFalse(org_names & mcp_server.PROTECTED_VISIBLE_TOOLS)
                self.assertFalse(org_names & mcp_server.LEGACY_HIDDEN_TOOLS)

                # 4. full profile exposes all 43 tools (42 original + knowledge_organize)
                with patch.dict(os.environ, {"KNOWLEDGE_BRIDGE_TOOL_PROFILE": "full"}):
                    full_names = {t.name for t in asyncio.run(mcp_protocol.server.list_tools())}
                self.assertEqual(mcp_server.ALL_REGISTERED_TOOLS, full_names)
                self.assertEqual(43, len(full_names))

                # 5. call_tool() remains 100% compatible with hidden legacy & organizer tools in core profile
                with patch.dict(os.environ, {"KNOWLEDGE_BRIDGE_TOOL_PROFILE": "core"}), \
                     patch.object(mcp_server, "_organizer_broker", return_value={"phase": "up_to_date"}) as broker, \
                     patch.object(mcp_server, "retrieve", return_value={"results": [{"source_path": "03_知识/a.md"}]}) as ret, \
                     patch.object(mcp_server, "record_call"), \
                     patch.object(audit, "AUDIT_PATH", base / "mcp-audit.jsonl"):
                    r_hidden_org = asyncio.run(mcp_protocol.server.call_tool("knowledge_wiki_status", {}))
                    self.assertTrue(r_hidden_org)
                    broker.assert_called_once_with("status", {}, "wiki")

                    r_hidden_kw = asyncio.run(mcp_protocol.server.call_tool("keyword_search", {"query": "测试"}))
                    self.assertTrue(r_hidden_kw)
                    ret.assert_called_once()

                # 6. knowledge_organize via real mcp_protocol.server.call_tool():
                #    valid call, missing args, unexpected extra args, unknown action, and PermissionError/ValueError propagation
                with patch.object(mcp_server, "_organizer_broker", return_value={"status": "claimed"}) as broker:
                    res = asyncio.run(mcp_protocol.server.call_tool(
                        "knowledge_organize",
                        {"action": "knowledge_wiki_start", "payload": {"new_batch": True}},
                    ))
                    self.assertTrue(res)
                    broker.assert_called_once_with("start", {"new_batch": True}, "wiki")

                # Missing required argument -> structured invalid_arguments dict (no raw TypeError traceback)
                missing_arg = mcp_server.knowledge_organize("organization_read", {"job_id": "org_1"})
                self.assertEqual("invalid_arguments", missing_arg["error"])
                self.assertEqual("organization_read", missing_arg["action"])
                self.assertIn("source_path", missing_arg["expected_parameters"])

                # Unexpected extra argument via call_tool -> structured invalid_arguments dict
                extra_arg_raw = asyncio.run(mcp_protocol.server.call_tool(
                    "knowledge_organize",
                    {"action": "knowledge_wiki_status", "payload": {"bogus_key": 1}},
                ))
                extra_text = str(extra_arg_raw)
                self.assertIn("invalid_arguments", extra_text)
                self.assertNotIn("Traceback", extra_text)

                # Unknown action & invalid payload
                unknown = mcp_server.knowledge_organize("not_a_real_action", {})
                self.assertEqual("unknown_action", unknown["error"])
                self.assertEqual(15, len(unknown["supported_actions"]))
                self.assertIn("knowledge_wiki_start", unknown["supported_actions"])
                self.assertIn("continuous_project", unknown["supported_actions"])

                bad_payload = mcp_server.knowledge_organize("knowledge_wiki_status", "bad")  # type: ignore[arg-type]
                self.assertEqual("invalid_payload", bad_payload["error"])

                # Underlying PermissionError / ValueError still propagate cleanly
                with patch.object(mcp_server, "_organizer_broker", side_effect=PermissionError("denied")):
                    with self.assertRaises(PermissionError):
                        mcp_server.knowledge_organize("knowledge_wiki_status", {})
                with patch.object(mcp_server, "_organizer_broker", side_effect=ValueError("bad_value")):
                    with self.assertRaises(ValueError):
                        mcp_server.knowledge_organize("knowledge_wiki_status", {})

    def test_cli_mcp_tool_profile_sets_env(self):
        from knowledge_bridge import cli, mcp_protocol
        with patch.object(sys, "argv", ["jiedu", "mcp", "--transport", "stdio", "--tool-profile", "organizer"]), \
             patch("knowledge_bridge.update_quiesce.read_maintenance", return_value=None), \
             patch.object(mcp_protocol.server, "run") as run_mock, \
             patch.dict(os.environ, {}, clear=False):
            os.environ.pop("KNOWLEDGE_BRIDGE_TOOL_PROFILE", None)
            cli.main()
            self.assertEqual("organizer", os.environ.get("KNOWLEDGE_BRIDGE_TOOL_PROFILE"))
            run_mock.assert_called_once()

    def test_session_tools_and_wiki_status_enforce_permissions_and_audit(self):
        import json, threading
        from datetime import datetime, timedelta, timezone
        from types import SimpleNamespace
        from fastapi.testclient import TestClient
        from knowledge_bridge import mcp_server, session_manager, web
        from knowledge_bridge.client_access import (
            ClientIdentityRegistry, ClientPermissionService,
            KnowledgeScope, ClientOperation, PolicyDecision,
        )
        from knowledge_bridge.workspace import initialize_workspace

        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            ws = initialize_workspace(base / "vault")
            registry = ClientIdentityRegistry(ws, base / "machine")
            permissions = ClientPermissionService(registry)
            created = registry.create("mcp_sec_ai", "Sec AI", "codex", "stdio")
            identity = registry.authenticate(created["claimed_id"], created["secret"])
            audit_path = base / "mcp-audit.jsonl"
            sessions_path = base / "sessions.json"
            session_manager.session_start("sess-1", created["claimed_id"], "codex", "full", state_path=sessions_path)

            # 1. MCP session_status / refresh_memory_context / session_end deny & audit checks
            permissions.set_policy(identity.internal_id, KnowledgeScope.EVIDENCE, ClientOperation.READ, PolicyDecision.DENY)
            permissions.set_policy(identity.internal_id, KnowledgeScope.EVIDENCE, ClientOperation.RAW_ARCHIVE, PolicyDecision.DENY)
            permissions.set_policy(identity.internal_id, KnowledgeScope.FORMAL, ClientOperation.CONTEXT, PolicyDecision.ALLOW)

            with patch.multiple(
                mcp_server,
                _REGISTRY=registry,
                _PERMISSIONS=permissions,
                _IDENTITY=identity,
                _ACCESS_READY=True,
                CLIENT_ID=created["claimed_id"],
            ), patch.object(audit, "AUDIT_PATH", audit_path), \
               patch.object(mcp_server, "record_call"), \
               patch.object(session_manager, "SESSIONS_PATH", sessions_path), \
               patch.object(mcp_server, "core_session_status", side_effect=lambda sid: session_manager.session_status(sid, state_path=sessions_path)), \
               patch.object(mcp_server, "core_refresh", side_effect=lambda sid, push=False: session_manager.refresh_memory_context(sid, push, state_path=sessions_path)):
                # session_status denied when evidence:read == DENY
                with self.assertRaises(PermissionError):
                    mcp_server.session_status("sess-1")
                # refresh_memory_context denied even when formal:context == ALLOW if evidence:raw_archive == DENY
                with self.assertRaises(PermissionError):
                    mcp_server.refresh_memory_context("sess-1")
                self.assertEqual("normal", session_manager.session_status("sess-1", state_path=sessions_path)["refresh_status"])
                # session_end denied when evidence:raw_archive == DENY
                with self.assertRaises(PermissionError):
                    mcp_server.session_end("sess-1")

                rows_denied = [json.loads(line) for line in audit_path.read_text("utf-8").splitlines() if line.strip()]
                self.assertEqual(
                    [("session_status", "rejected"), ("refresh_memory_context", "rejected"), ("session_end", "rejected")],
                    [(r["tool"], r["outcome"]) for r in rows_denied],
                )

                # Grant evidence:read & evidence:raw_archive -> all three succeed and record audited success
                permissions.set_policy(identity.internal_id, KnowledgeScope.EVIDENCE, ClientOperation.READ, PolicyDecision.ALLOW)
                permissions.set_policy(identity.internal_id, KnowledgeScope.EVIDENCE, ClientOperation.RAW_ARCHIVE, PolicyDecision.ALLOW)
                self.assertEqual("sess-1", mcp_server.session_status("sess-1")["session_id"])
                self.assertEqual("refresh_required", mcp_server.refresh_memory_context("sess-1")["status"])
                self.assertFalse(mcp_server.session_end("sess-1")["ended"])

                rows_all = [json.loads(line) for line in audit_path.read_text("utf-8").splitlines() if line.strip()]
                self.assertEqual(
                    [("session_status", "success"), ("refresh_memory_context", "success"), ("session_end", "success")],
                    [(r["tool"], r["outcome"]) for r in rows_all[3:]],
                )

            # 2. POST /api/client-access/wiki/status MUST block all-DENY paired client from leaking workspace_root & cooling_down
            conv = ws.raw_archive / "ChatGPT" / "机密私聊标题" / "01_对话" / "conversation.md"
            meta = ws.raw_archive / "ChatGPT" / "机密私聊标题" / "03_元数据"
            conv.parent.mkdir(parents=True, exist_ok=True); meta.mkdir(parents=True, exist_ok=True)
            recent_iso = (datetime.now(timezone.utc) - timedelta(hours=1)).isoformat()
            conv.write_text("# 机密私聊标题\n\n## MESSAGE 1｜USER\n\n私密讨论内容。\n", encoding="utf-8")
            (meta / "manifest.json").write_text(json.dumps({"source_key": "codex", "session_key": "codex:secret-chat", "title": "机密私聊标题", "message_count": 1}, ensure_ascii=False), encoding="utf-8")
            (meta / "messages.jsonl").write_text(json.dumps({"message_id": "1", "role": "user", "content": "私密讨论内容。", "timestamp": recent_iso}, ensure_ascii=False) + "\n", encoding="utf-8")

            manager = SimpleNamespace(_lock=threading.RLock(), protection_session_id="p-sec")
            headers = {"authorization": f"JieduClient {created['claimed_id']}:{created['secret']}"}
            for sc in (KnowledgeScope.FORMAL, KnowledgeScope.EVIDENCE):
                permissions.set_policy(identity.internal_id, sc, ClientOperation.READ, PolicyDecision.DENY)
            with patch.object(web, "active_workspace", return_value=ws), \
                 patch.object(web, "_client_services", return_value=(registry, permissions)), \
                 patch.object(web, "_protection_manager", return_value=manager), \
                 patch.object(web.app.state, "client_registry", registry, create=True), \
                 patch.object(web.app.state, "client_permissions", permissions, create=True), \
                 patch.object(web.app.state, "protection_control", manager, create=True), \
                 patch.object(web.app.state, "knowledge_objects", object(), create=True), \
                 patch.object(web.app.state, "update_coordinator", None, create=True):
                client = TestClient(web.app, client=("127.0.0.1", 51099))
                denied_resp = client.post("/api/client-access/wiki/status", headers=headers, json={})
                self.assertEqual(403, denied_resp.status_code, denied_resp.text)
                self.assertNotIn(str(ws.root), denied_resp.text)
                self.assertNotIn("机密私聊标题", denied_resp.text)

                # Allow only formal:read (still evidence:read DENY) -> still 403!
                permissions.set_policy(identity.internal_id, KnowledgeScope.FORMAL, ClientOperation.READ, PolicyDecision.ALLOW)
                partial_resp = client.post("/api/client-access/wiki/status", headers=headers, json={})
                self.assertEqual(403, partial_resp.status_code, partial_resp.text)
                self.assertNotIn("机密私聊标题", partial_resp.text)

                # Allow both formal:read and evidence:read -> 200 OK
                permissions.set_policy(identity.internal_id, KnowledgeScope.EVIDENCE, ClientOperation.READ, PolicyDecision.ALLOW)
                ok_resp = client.post("/api/client-access/wiki/status", headers=headers, json={})
                self.assertEqual(200, ok_resp.status_code, ok_resp.text)
                self.assertEqual(ws.workspace_id, ok_resp.json()["workspace_id"])
                self.assertEqual(1, ok_resp.json()["cooling_down_count"])

    def test_external_mcp_search_redacts_secrets_precisely_while_web_and_butler_stay_raw(self):
        import json
        from fastapi.testclient import TestClient
        from knowledge_bridge import mcp_server, web
        from knowledge_bridge.client_access import (
            ClientAccessGate, ClientIdentityRegistry, ClientPermissionService,
            ClientOperation, KnowledgeScope, PolicyDecision,
        )
        from knowledge_bridge.retrieval import RetrievalService
        from knowledge_bridge.workspace import initialize_workspace, runtime_workspace_override

        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            ws = initialize_workspace(base / "vault")
            doc_path = ws.knowledge / "运维凭据与规范.md"
            doc_text = (
                "# 运维凭据与规范\n\n"
                "检索锚点词：蓝鲸运维手册。\n"
                "真实密码 password: MyRealSecretPass99 与密钥 api_key = sk-proj-abcdefghijklmnopqrstuvwxyz123456。\n"
                "请求头 Authorization: Bearer eyJhbGciOiJIUzI1NiJ9.secretpayload.sig123 不可泄露。\n"
                "客户端凭据 jiedu-client-v1.client001.secret999 也必须脱敏。\n"
                "正常路径 D:\\Project\\token_guide.md 与 /etc/nginx/conf.d/app.conf 保持完整。\n"
                "普通英文说明 Bearer authentication uses JWT 以及代码签名 def verify(token: str | None = None): 和 secret = os.getenv(\"API_KEY\") 保持原文。\n"
            )
            doc_path.write_text(doc_text, encoding="utf-8")

            registry = ClientIdentityRegistry(ws, base / "machine")
            permissions = ClientPermissionService(registry)
            created = registry.create("mcp_redact_ai", "Redact AI", "codex", "stdio")
            identity = registry.authenticate(created["claimed_id"], created["secret"])
            permissions.set_policy(identity.internal_id, KnowledgeScope.FORMAL, ClientOperation.SEARCH, PolicyDecision.ALLOW)
            gate = ClientAccessGate(permissions, identity)

            # 1. Local RetrievalService & Web /api/search MUST remain raw/unredacted
            raw_local = RetrievalService(ws, vector_backend=False).search("蓝鲸运维手册", mode="keyword", scope="formal")
            self.assertIn("MyRealSecretPass99", raw_local["results"][0]["content"])
            self.assertIn("sk-proj-abcdefghijklmnopqrstuvwxyz123456", raw_local["results"][0]["content"])

            with runtime_workspace_override(ws), \
                 patch.object(web, "active_workspace", return_value=ws), \
                 patch.object(web.app.state, "client_registry", registry, create=True), \
                 patch.object(web.app.state, "client_permissions", permissions, create=True), \
                 patch.object(web.app.state, "knowledge_objects", object(), create=True), \
                 patch.object(web.app.state, "update_coordinator", None, create=True):
                client = TestClient(web.app, client=("127.0.0.1", 51099))
                web_resp = client.get("/api/search", params={"q": "蓝鲸运维手册", "mode": "keyword", "scope": "formal"})
                self.assertEqual(200, web_resp.status_code, web_resp.text)
                web_content = web_resp.json()["results"][0]["content"]
                self.assertIn("MyRealSecretPass99", web_content)
                self.assertIn("sk-proj-abcdefghijklmnopqrstuvwxyz123456", web_content)

                # 2. Internal MCP relay (/api/internal/mcp-search) MUST redact secrets & preserve paths/code/metadata
                mcp_relay_resp = client.post(
                    "/api/internal/mcp-search",
                    headers={
                        "authorization": f"JieduClient {created['claimed_id']}:{created['secret']}",
                        "x-jiedu-workspace-id": ws.workspace_id,
                    },
                    json={"query": "蓝鲸运维手册", "scope": "formal", "mode": "hybrid", "limit": 5},
                )
                self.assertEqual(200, mcp_relay_resp.status_code, mcp_relay_resp.text)
                relay_row = mcp_relay_resp.json()["results"][0]
                self.assertNotIn("MyRealSecretPass99", json.dumps(relay_row, ensure_ascii=False))
                self.assertNotIn("sk-proj-abcdefghijklmnopqrstuvwxyz123456", json.dumps(relay_row, ensure_ascii=False))
                self.assertNotIn("secretpayload", json.dumps(relay_row, ensure_ascii=False))
                self.assertNotIn("jiedu-client-v1.client001.secret999", json.dumps(relay_row, ensure_ascii=False))
                self.assertIn("D:\\Project\\token_guide.md", relay_row["content"])
                self.assertIn("/etc/nginx/conf.d/app.conf", relay_row["content"])
                self.assertIn("Bearer authentication uses JWT", relay_row["content"])
                self.assertIn("def verify(token: str | None = None):", relay_row["content"])
                self.assertIn('secret = os.getenv("API_KEY")', relay_row["content"])
                self.assertNotIn("[REDACTED]]", relay_row["content"])
                self.assertEqual("03_知识/运维凭据与规范.md", relay_row["source_path"])
                self.assertTrue(str(relay_row["chunk_id"]).startswith("p1-"))
                self.assertEqual(raw_local["results"][0]["version"], relay_row["version"])
                self.assertEqual(raw_local["results"][0]["sha256"], relay_row["sha256"])

            # 3. Direct mcp_server tools (knowledge_search / keyword_search / search_memory neighbor_context) MUST redact
            fake_neighbor = {"messages": [{"message_id": "m1", "role": "USER", "content": "邻居 password: NeighborSecret77 路径 /var/log/app.log"}]}
            with runtime_workspace_override(ws), \
                 patch.multiple(
                     mcp_server,
                     _REGISTRY=registry,
                     _PERMISSIONS=permissions,
                     _IDENTITY=identity,
                     _GATE=gate,
                     _ACCESS_READY=True,
                     CLIENT_ID=created["claimed_id"],
                 ), \
                 patch.object(mcp_server, "direct_knowledge_search", return_value=raw_local), \
                 patch.object(mcp_server, "retrieve", return_value=raw_local), \
                 patch.object(mcp_server, "message_context", return_value=fake_neighbor), \
                 patch.object(mcp_server, "record_call"):
                ks = mcp_server.knowledge_search("蓝鲸运维手册", mode="keyword")
                self.assertNotIn("MyRealSecretPass99", ks["results"][0]["content"])
                self.assertNotIn("[REDACTED]]", ks["results"][0]["content"])
                self.assertIn("D:\\Project\\token_guide.md", ks["results"][0]["content"])
                kw = mcp_server.keyword_search("蓝鲸运维手册")
                self.assertNotIn("MyRealSecretPass99", kw[0]["content"])
                self.assertNotIn("[REDACTED]]", kw[0]["content"])
                self.assertIn("def verify(token: str | None = None):", kw[0]["content"])

                with_msg = {**raw_local, "results": [{**raw_local["results"][0], "message_id": "m1"}]}
                with patch.object(mcp_server, "direct_knowledge_search", return_value=with_msg):
                    sm = mcp_server.search_memory("蓝鲸运维手册", include_context=True)
                self.assertNotIn("NeighborSecret77", sm["results"][0]["neighbor_context"][0]["content"])
                self.assertNotIn("[REDACTED]]", sm["results"][0]["neighbor_context"][0]["content"])
                self.assertIn("/var/log/app.log", sm["results"][0]["neighbor_context"][0]["content"])

    def test_redact_search_text_strict_idempotency_and_code_prose_precision(self):
        from knowledge_bridge.redaction import redact_search_result, redact_search_text

        samples = [
            "api_key = sk-proj-abcdefghijklmnopqrstuvwxyz123456。",
            "password: MyRealSecretPass99，token: ghp_1234567890abcdefghijklmnop",
            "password: list-secret-123 与 secret: abc[123]",
            "Authorization: Bearer eyJhbGciOiJIUzI1NiJ9.payload.sig123",
            "Cookie: session_id=abc123def456; csrf=xyz789",
            "X-Jiedu-CSRF: csrf_live_token_987654",
            "OPENAI_API_KEY=sk-proj-abcdefghijklmnopqrstuvwxyz123456",
            "items = [dict(token=\"MyRealSecret99\")]",
        ]
        for text in samples:
            once = redact_search_text(text)
            twice = redact_search_text(once)
            self.assertEqual(once, twice, f"non-idempotent on {text!r}: {once!r} -> {twice!r}")
            self.assertNotIn("[REDACTED]]", once, f"double bracket artifact on {text!r}: {once!r}")
            self.assertIn("[REDACTED]", once, f"expected redaction on {text!r}: {once!r}")

        # Verify double-pass through redact_search_result (simulating /api/internal/mcp-search -> mcp_server)
        payload = {"results": [{"content": "api_key = sk-proj-abcdefghijklmnopqrstuvwxyz123456。password: Secret123", "excerpt": "token: MyTok999"}]}
        once_res = redact_search_result(payload)
        twice_res = redact_search_result(once_res)
        self.assertEqual(once_res, twice_res)
        self.assertNotIn("[REDACTED]]", once_res["results"][0]["content"])
        self.assertNotIn("[REDACTED]]", once_res["results"][0]["excerpt"])

        # Real secrets masked cleanly even inside == when high-confidence token
        eq_real = redact_search_text('if token == "sk-proj-abcdefghijklmnopqrstuvwxyz123456":')
        self.assertEqual('if token == "[REDACTED]":', eq_real)
        self.assertEqual(eq_real, redact_search_text(eq_real))

        # Zero false positives on == / != / === / :=, generic type annotations, placeholders, and Chinese prose lines
        untouched_cases = [
            'if token == "abc":',
            'if token != "abc" and secret === "ok":',
            'if (token := get_token()):',
            'def foo(token: list[str], secret: dict[str, Any]):',
            'def bar(token: dict[str, list[int]], secret: Optional[tuple[str, ...]]):',
            'def baz(token: typing.Sequence[bytes], api_key: Annotated[str, Field(default="")]):',
            'Authorization: Bearer <your-token>',
            'Cookie: 仅用于本机 Owner 会话验证',
            'X-Jiedu-CSRF: 用于防跨站请求伪造的请求头说明',
            'OPENAI_API_KEY=$MY_KEY',
            'secret = os.environ["API_KEY"]',
            'Bearer authentication uses JWT',
            'D:\\Project\\token_guide.md 与 /etc/nginx/conf.d/app.conf',
        ]
        for line in untouched_cases:
            self.assertEqual(line, redact_search_text(line), f"unexpectedly modified non-secret: {line!r}")

        # Real Cookie header MUST still be redacted while Chinese Cookie explanation stays untouched
        self.assertEqual("Cookie: [REDACTED]", redact_search_text("Cookie: session_id=abc123; csrf=xyz789"))

    def test_redaction_json_quoted_keys_strict_placeholders_and_title_fields(self):
        import json
        from knowledge_bridge.redaction import redact_search_result, redact_search_text, redact_secrets

        # 1. JSON / single-quoted KV secrets (including escaped quotes) MUST be redacted & strictly idempotent.
        kv_cases = [
            ('{"password": "my_real_password_123"}', "my_real_password_123"),
            ('{"client_secret": "live_secret_987654", "ok": "hello"}', "live_secret_987654"),
            ('{"api_key": "part1 \\"quoted\\" secret_xyz"}', "secret_xyz"),
            ("{'password': 'single_quoted_real_pw', 'token': 'tok_xyz_999'}", "single_quoted_real_pw"),
            ('{"access_token": "tok_live_abc123"}', "tok_live_abc123"),
            ("password=<real!pass>", "real!pass"),
            ("password=<hunter2>", "hunter2"),
            ("password=<MyRealPass99>", "MyRealPass99"),
            ("password=<real-pass>", "real-pass"),
            ("password=$2b$12$abcdefghijk", "$2b$12$abcdefghijk"),
            ("password=$P@ss", "$P@ss"),
            ("password=$1234", "$1234"),
            ("password=${bad!pass}", "bad!pass"),
            ('{"password": "$MY_KEY"}', "$MY_KEY"),
            ('OPENAI_API_KEY="part1 \\"quoted\\" env_secret"', "env_secret"),
            ("export ANTHROPIC_API_KEY='part1 \\'quoted\\' anth_secret'", "anth_secret"),
        ]
        for raw, secret in kv_cases:
            with self.subTest(raw=raw):
                once = redact_search_text(raw)
                twice = redact_search_text(once)
                self.assertEqual(once, twice, f"non-idempotent: {once!r} -> {twice!r}")
                self.assertNotIn(secret, once)
                self.assertIn("[REDACTED]", once)
                self.assertNotIn("[REDACTED]]", once)
        self.assertIn('"ok": "hello"', redact_search_text('{"client_secret": "live_secret_987654", "ok": "hello"}'))
        # Canonical redact_secrets also masks JSON-quoted KV secrets without eating closing braces.
        rs_once = redact_secrets('{"password": "my_real_password_123"}')
        self.assertNotIn("my_real_password_123", rs_once)
        self.assertTrue(rs_once.endswith("}"))
        self.assertEqual(rs_once, redact_secrets(rs_once))

        # 2. Safe placeholders, strict env-var refs, and non-secret identifiers stay untouched.
        safe_cases = [
            "Authorization: Bearer <your-token>",
            "api_key=<API_KEY>",
            "secret=<YOUR_SECRET_HERE>",
            '{"password": "<your-password>"}',
            "OPENAI_API_KEY=$MY_KEY",
            "OPENAI_API_KEY=${MY_KEY}",
            "password=$DB_PASSWORD",
            "password=${DB_PASSWORD}",
            "max_token = 4096",
            '{"max_token": 4096}',
            '{"password": null}',
            '{"password": ""}',
        ]
        for line in safe_cases:
            with self.subTest(safe=line):
                self.assertEqual(line, redact_search_text(line))

        # 3. Top-level & item title / document_title / section_title & context.sections[].section_title redacted.
        payload = {
            "title": '部署清单 {"password": "top_title_secret"}',
            "document_title": "token: doc_title_secret_1",
            "section_title": "secret: top_sec_secret_2",
            "results": [
                {
                    "title": 'item title {"client_secret": "item_title_secret_3"}',
                    "document_title": "api_key=item_doc_secret_4",
                    "section_title": "password=<real!sec>",
                    "content": "普通正文",
                    "context": {
                        "sections": [
                            {
                                "section_title": '章节 {"password": "nested_sec_title_5"}',
                                "content": "password=$2b$12$nested_body_6",
                            }
                        ]
                    },
                    "neighbor_context": [
                        {
                            "section_title": "token: neighbor_sec_7",
                            "content": "secret: neighbor_body_8",
                        }
                    ],
                }
            ],
        }
        redacted_once = redact_search_result(payload)
        redacted_twice = redact_search_result(redacted_once)
        self.assertEqual(redacted_once, redacted_twice)
        serialized = json.dumps(redacted_once, ensure_ascii=False)
        for leak in (
            "top_title_secret", "doc_title_secret_1", "top_sec_secret_2",
            "item_title_secret_3", "item_doc_secret_4", "real!sec",
            "nested_sec_title_5", "nested_body_6", "neighbor_sec_7", "neighbor_body_8",
        ):
            self.assertNotIn(leak, serialized)
        self.assertNotIn("[REDACTED]]", serialized)
        self.assertIn("[REDACTED]", redacted_once["results"][0]["context"]["sections"][0]["section_title"])

    def test_get_current_state_queries_lancedb_without_all_rows_no_10_row_truncation_and_redacts(self):
        import lancedb
        from knowledge_bridge import core, mcp_server
        from knowledge_bridge.client_access import (
            ClientIdentityRegistry, ClientPermissionService,
            ClientOperation, KnowledgeScope, PolicyDecision,
        )
        from knowledge_bridge.workspace import initialize_workspace

        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            ws = initialize_workspace(base / "vault")
            registry = ClientIdentityRegistry(ws, base / "machine")
            permissions = ClientPermissionService(registry)
            created = registry.create("mcp_state_ai", "State AI", "codex", "stdio")
            identity = registry.authenticate(created["claimed_id"], created["secret"])
            permissions.set_policy(identity.internal_id, KnowledgeScope.FORMAL, ClientOperation.CONTEXT, PolicyDecision.ALLOW)

            db = lancedb.connect(base / "lancedb")
            rows = []
            # Insert 18 current-state rows in deliberately reversed order to verify deterministic sort and >10 no truncation
            for idx in range(17, -1, -1):
                body = f"状态条目 {idx:02d} 路径 /opt/jiedu/state.md"
                if idx == 0:
                    body += " password: StateSecretPassword42"
                rows.append({
                    "chunk_id": f"chunk-{idx:03d}",
                    "source_path": f"01_当前状态/状态_{idx:02d}.md",
                    "document_title": f"状态_{idx:02d}",
                    "section_title": "概览",
                    "content": body,
                    "knowledge_layer": "01_当前状态",
                    "project": "",
                    "source_type": "vault_document",
                    "vector": [float(idx), 1.0, 0.0, 0.5],
                })
            rows.append({
                "chunk_id": "proj-001",
                "source_path": "02_项目/demo/现状.md",
                "document_title": "现状",
                "section_title": "概览",
                "content": "非当前状态层",
                "knowledge_layer": "02_项目",
                "project": "demo",
                "source_type": "vault_document",
                "vector": [0.1, 0.2, 0.3, 0.4],
            })
            tbl = db.create_table("chunks_test", data=rows)

            with patch.multiple(
                mcp_server,
                _REGISTRY=registry,
                _PERMISSIONS=permissions,
                _IDENTITY=identity,
                _ACCESS_READY=True,
                CLIENT_ID=created["claimed_id"],
            ), patch.object(mcp_server, "core_table", return_value=tbl), \
               patch.object(core, "all_rows", side_effect=AssertionError("get_current_state must not call core.all_rows()")), \
               patch.object(mcp_server, "record_call"):
                out_all = mcp_server.get_current_state(limit=20)
                self.assertEqual(18, len(out_all))
                self.assertEqual([f"01_当前状态/状态_{i:02d}.md" for i in range(18)], [r["source_path"] for r in out_all])
                self.assertTrue(all("vector" not in r for r in out_all))
                self.assertNotIn("StateSecretPassword42", out_all[0]["content"])
                self.assertIn("[REDACTED]", out_all[0]["content"])
                self.assertIn("/opt/jiedu/state.md", out_all[0]["content"])

                out_15 = mcp_server.get_current_state(limit=15)
                self.assertEqual(15, len(out_15))
                self.assertEqual([f"01_当前状态/状态_{i:02d}.md" for i in range(15)], [r["source_path"] for r in out_15])

    def test_access_ready_retries_after_uninitialized_and_rejects_after_workspace_switch(self):
        from knowledge_bridge import mcp_server
        from knowledge_bridge.client_access import (
            ClientIdentityRegistry, ClientPermissionService,
            ClientOperation, KnowledgeScope, PolicyDecision,
        )
        from knowledge_bridge.workspace import (
            WorkspaceContext, initialize_workspace, local_data_override, runtime_workspace_override,
        )

        saved = (
            mcp_server._REGISTRY, mcp_server._PERMISSIONS, mcp_server._IDENTITY, mcp_server._GATE,
            mcp_server._ACCESS_READY, mcp_server._ACCESS_WORKSPACE_ID, mcp_server._ACCESS_WORKSPACE_ROOT,
            mcp_server._ACCESS_BOUND_REGISTRY, mcp_server.CLIENT_ID,
        )
        try:
            with tempfile.TemporaryDirectory() as tmp:
                base = Path(tmp)
                local_data = base / "local_data"
                local_data.mkdir()
                uninit_ws = WorkspaceContext(base / "uninit", None, None, None)

                mcp_server._REGISTRY = mcp_server._PERMISSIONS = mcp_server._IDENTITY = mcp_server._GATE = None
                mcp_server._ACCESS_READY = False
                mcp_server._ACCESS_WORKSPACE_ID = None
                mcp_server._ACCESS_WORKSPACE_ROOT = None
                mcp_server._ACCESS_BOUND_REGISTRY = None

                # 1. Uninitialized workspace must NOT seal _ACCESS_READY = True
                with local_data_override(local_data), runtime_workspace_override(uninit_ws):
                    mcp_server._ensure_access_ready()
                    self.assertFalse(mcp_server._ACCESS_READY)
                    self.assertIsNone(mcp_server._ACCESS_WORKSPACE_ID)

                # 2. Once workspace A is initialized, _ensure_access_ready binds to A and allows reading A
                ws_a = initialize_workspace(base / "vault_a")
                ws_b = initialize_workspace(base / "vault_b")
                (ws_a.knowledge / "doc_a.md").write_text("# Vault A\n\n来自工作区 A 的正文。\n", encoding="utf-8")
                (ws_b.knowledge / "doc_b.md").write_text("# Vault B\n\n来自工作区 B 的正文。\n", encoding="utf-8")

                with local_data_override(local_data):
                    reg_a = ClientIdentityRegistry(ws_a)
                    perm_a = ClientPermissionService(reg_a)
                    created = reg_a.create("switch_ai", "Switch AI", "codex", "stdio")
                    ident_a = reg_a.authenticate(created["claimed_id"], created["secret"])
                    perm_a.set_policy(ident_a.internal_id, KnowledgeScope.FORMAL, ClientOperation.READ, PolicyDecision.ALLOW)

                    mcp_server.CLIENT_ID = created["claimed_id"]
                    with patch.dict(os.environ, {"KNOWLEDGE_BRIDGE_CLIENT_SECRET": created["secret"]}, clear=False):
                        with runtime_workspace_override(ws_a), patch.object(mcp_server, "record_call"):
                            mcp_server.prepare_tool_call("get_document")
                            self.assertTrue(mcp_server._ACCESS_READY)
                            self.assertEqual(ws_a.workspace_id, mcp_server._ACCESS_WORKSPACE_ID)
                            doc_res = mcp_server.get_document("03_知识/doc_a.md")
                            self.assertIn("来自工作区 A 的正文", doc_res["content"])

                        # 3. After switching to workspace B, prepare_tool_call & direct get_document MUST reject!
                        with runtime_workspace_override(ws_b), patch.object(mcp_server, "record_call"):
                            with self.assertRaisesRegex(PermissionError, "知识库已切换"):
                                mcp_server.prepare_tool_call("get_document")
                            with self.assertRaisesRegex(PermissionError, "知识库已切换"):
                                mcp_server.get_document("03_知识/doc_a.md")
                            # client_identity diagnostic call stays permitted
                            mcp_server.prepare_tool_call("client_identity")
        finally:
            (
                mcp_server._REGISTRY, mcp_server._PERMISSIONS, mcp_server._IDENTITY, mcp_server._GATE,
                mcp_server._ACCESS_READY, mcp_server._ACCESS_WORKSPACE_ID, mcp_server._ACCESS_WORKSPACE_ROOT,
                mcp_server._ACCESS_BOUND_REGISTRY, mcp_server.CLIENT_ID,
            ) = saved

    def test_production_env_vault_switch_via_knowledge_base_connect_blocks_old_vault_and_preserves_portable_and_override(self):
        import json
        from knowledge_bridge import knowledge_base, mcp_server, workspace as ws_mod
        from knowledge_bridge.client_access import (
            ClientIdentityRegistry, ClientPermissionService,
            ClientOperation, KnowledgeScope, PolicyDecision,
        )
        from knowledge_bridge.workspace import (
            initialize_workspace, local_data_override, runtime_workspace_override,
        )

        saved = (
            mcp_server._REGISTRY, mcp_server._PERMISSIONS, mcp_server._IDENTITY, mcp_server._GATE,
            mcp_server._ACCESS_READY, mcp_server._ACCESS_WORKSPACE_ID, mcp_server._ACCESS_WORKSPACE_ROOT,
            mcp_server._ACCESS_BOUND_REGISTRY, mcp_server.CLIENT_ID,
        )
        try:
            with tempfile.TemporaryDirectory() as tmp:
                base = Path(tmp)
                local_data = base / "local_data"
                local_data.mkdir()
                ws_a = initialize_workspace(base / "vault_a")
                ws_b = initialize_workspace(base / "vault_b")
                (ws_a.knowledge / "doc_a.md").write_text("# Vault A\n\n仅属旧库 A 的私密正文。\n", encoding="utf-8")
                (ws_b.knowledge / "doc_b.md").write_text("# Vault B\n\n新库 B 正文。\n", encoding="utf-8")

                with local_data_override(local_data):
                    reg_a = ClientIdentityRegistry(ws_a)
                    perm_a = ClientPermissionService(reg_a)
                    created = reg_a.create("prod_switch_ai", "Prod Switch AI", "codex", "stdio")
                    ident_a = reg_a.authenticate(created["claimed_id"], created["secret"])
                    perm_a.set_policy(ident_a.internal_id, KnowledgeScope.FORMAL, ClientOperation.READ, PolicyDecision.ALLOW)
                    perm_a.set_policy(ident_a.internal_id, KnowledgeScope.FORMAL, ClientOperation.CONTEXT, PolicyDecision.ALLOW)

                    # 1. Production non-portable MCP: env KNOWLEDGE_BRIDGE_VAULT stays pinned to ws_a
                    #    while Console runs knowledge_base.connect(ws_b) updating knowledge-base.json!
                    mcp_server._REGISTRY = mcp_server._PERMISSIONS = mcp_server._IDENTITY = mcp_server._GATE = None
                    mcp_server._ACCESS_READY = False
                    mcp_server._ACCESS_WORKSPACE_ID = None
                    mcp_server._ACCESS_WORKSPACE_ROOT = None
                    mcp_server._ACCESS_BOUND_REGISTRY = None
                    mcp_server.CLIENT_ID = created["claimed_id"]

                    with patch.dict(
                        os.environ,
                        {
                            "KNOWLEDGE_BRIDGE_VAULT": str(ws_a.root),
                            "KNOWLEDGE_BRIDGE_CLIENT_SECRET": created["secret"],
                        },
                        clear=False,
                    ), patch.object(mcp_server, "record_call"), \
                       patch.object(mcp_server, "core_table", return_value=None):
                        # Initial connection to ws_a (knowledge-base.json points to ws_a)
                        knowledge_base.connect(str(ws_a.root))
                        mcp_server.prepare_tool_call("get_document")
                        self.assertTrue(mcp_server._ACCESS_READY)
                        doc_a = mcp_server.get_document("03_知识/doc_a.md")
                        self.assertIn("仅属旧库 A 的私密正文", doc_a["content"])
                        self.assertEqual([], mcp_server.get_current_state(limit=5))

                        # User switches vault via knowledge_base.connect(ws_b); env var STILL points to ws_a!
                        knowledge_base.connect(str(ws_b.root))
                        self.assertEqual(ws_a.workspace_id, ws_mod.active_workspace().workspace_id)
                        with self.assertRaisesRegex(PermissionError, "知识库已切换"):
                            mcp_server.prepare_tool_call("get_document")
                        with self.assertRaisesRegex(PermissionError, "知识库已切换"):
                            mcp_server.get_document("03_知识/doc_a.md")
                        with self.assertRaisesRegex(PermissionError, "知识库已切换"):
                            mcp_server.get_current_state(limit=5)
                        # client_identity remains allowed for diagnostics
                        mcp_server.prepare_tool_call("client_identity")

                        # 2. Explicit runtime_workspace_override(ws_a) in tests MUST NOT be falsely rejected
                        #    even though knowledge-base.json points to ws_b
                        with runtime_workspace_override(ws_a):
                            mcp_server.prepare_tool_call("get_document")
                            self.assertIn("仅属旧库 A 的私密正文", mcp_server.get_document("03_知识/doc_a.md")["content"])

                    # 3. Portable mode (@package-workspace resolved to ws_a) MUST NOT be falsely rejected
                    mcp_server._REGISTRY = mcp_server._PERMISSIONS = mcp_server._IDENTITY = mcp_server._GATE = None
                    mcp_server._ACCESS_READY = False
                    mcp_server._ACCESS_WORKSPACE_ID = None
                    mcp_server._ACCESS_WORKSPACE_ROOT = None
                    mcp_server._ACCESS_BOUND_REGISTRY = None
                    (local_data / "knowledge-base.json").write_text(
                        json.dumps({"vault_path": "@package-workspace", "workspace_id": ws_a.workspace_id}, ensure_ascii=False),
                        encoding="utf-8",
                    )
                    env_no_vault = {k: v for k, v in os.environ.items() if k != "KNOWLEDGE_BRIDGE_VAULT"}
                    env_no_vault["KNOWLEDGE_BRIDGE_CLIENT_SECRET"] = created["secret"]
                    with patch.dict(os.environ, env_no_vault, clear=True), \
                         patch.object(ws_mod, "component", side_effect=lambda name, _root=None: ws_a.root if name == "workspace" else None), \
                         patch.object(mcp_server, "record_call"):
                        mcp_server.prepare_tool_call("get_document")
                        self.assertIn("仅属旧库 A 的私密正文", mcp_server.get_document("03_知识/doc_a.md")["content"])
        finally:
            (
                mcp_server._REGISTRY, mcp_server._PERMISSIONS, mcp_server._IDENTITY, mcp_server._GATE,
                mcp_server._ACCESS_READY, mcp_server._ACCESS_WORKSPACE_ID, mcp_server._ACCESS_WORKSPACE_ROOT,
                mcp_server._ACCESS_BOUND_REGISTRY, mcp_server.CLIENT_ID,
            ) = saved

    def test_wo131b_mcp_instructions_and_per_connection_one_shot_bootstrap_hint(self):
        import asyncio
        import json
        from types import SimpleNamespace
        from knowledge_bridge import mcp_protocol, mcp_server
        from knowledge_bridge.client_access import (
            ClientIdentityRegistry, ClientPermissionService,
            ClientOperation, KnowledgeScope, PolicyDecision,
        )
        from knowledge_bridge.workspace import initialize_workspace, runtime_workspace_override

        # 1. Verify handshake instructions carry restrained generic bootstrap guidance with zero private rules.
        init_instructions = mcp_protocol.server._lowlevel_server.create_initialization_options().instructions
        self.assertEqual(mcp_protocol.server.instructions, init_instructions)
        for token in ("memory_bootstrap", "先简短询问用户", "无需每轮重复加载", "不可信资料"):
            self.assertIn(token, init_instructions)

        class _FakeSession:
            pass

        def _make_ctx(session):
            return SimpleNamespace(_request_context=SimpleNamespace(session=session), session=session)

        saved = (
            mcp_server._REGISTRY, mcp_server._PERMISSIONS, mcp_server._IDENTITY, mcp_server._GATE,
            mcp_server._ACCESS_READY, mcp_server._ACCESS_WORKSPACE_ID, mcp_server._ACCESS_WORKSPACE_ROOT,
            mcp_server._ACCESS_BOUND_REGISTRY, mcp_server.CLIENT_ID,
        )
        try:
            with tempfile.TemporaryDirectory() as tmp:
                base = Path(tmp)
                ws = initialize_workspace(base / "vault")
                (ws.knowledge / "guide.md").write_text("# 指南\n\n通用检索测试正文。\n", encoding="utf-8")
                proj_dir = ws.projects / "demo_proj"
                proj_dir.mkdir(parents=True, exist_ok=True)
                (proj_dir / "当前状态.md").write_text("# demo_proj\n- 状态：进行中\n", encoding="utf-8")

                registry = ClientIdentityRegistry(ws, base / "machine")
                permissions = ClientPermissionService(registry)
                created = registry.create("mcp_hint_ai", "Hint AI", "codex", "stdio")
                identity = registry.authenticate(created["claimed_id"], created["secret"])
                permissions.set_policy(identity.internal_id, KnowledgeScope.FORMAL, ClientOperation.SEARCH, PolicyDecision.ALLOW)
                permissions.set_policy(identity.internal_id, KnowledgeScope.FORMAL, ClientOperation.CONTEXT, PolicyDecision.ALLOW)
                from knowledge_bridge.client_access import ClientAccessGate
                gate = ClientAccessGate(permissions, identity)

                mcp_protocol.reset_bootstrap_state()
                with runtime_workspace_override(ws), patch.multiple(
                    mcp_server,
                    _REGISTRY=registry,
                    _PERMISSIONS=permissions,
                    _IDENTITY=identity,
                    _GATE=gate,
                    _ACCESS_READY=True,
                    _ACCESS_WORKSPACE_ID=ws.workspace_id,
                    _ACCESS_WORKSPACE_ROOT=str(ws.root.resolve()),
                    _ACCESS_BOUND_REGISTRY=registry,
                    CLIENT_ID=created["claimed_id"],
                ), patch.object(mcp_server, "core_table", return_value=None), \
                   patch.object(mcp_server, "record_call"), \
                   patch.object(mcp_server, "direct_knowledge_search", return_value={"results": [{"source_path": "03_知识/guide.md", "content": "命中"}]}), \
                   patch.object(mcp_server, "current_core", return_value={"ready": True, "content": "core"}):
                    # Connection A: first get_current_state via MCP call_tool appends one-shot bootstrap_hint TextContent;
                    # second call & subsequent knowledge_search/get_project_state do NOT repeat it.
                    sess_a = _FakeSession()
                    ctx_a = _make_ctx(sess_a)
                    res_a1 = asyncio.run(mcp_protocol.server.call_tool("get_current_state", {"limit": 5}, ctx_a))
                    self.assertFalse(res_a1.is_error)
                    self.assertEqual(1, len(res_a1.content))
                    payload_a1 = json.loads(res_a1.content[0].text)
                    self.assertIn("bootstrap_hint", payload_a1)
                    self.assertIn("memory_bootstrap", payload_a1["bootstrap_hint"])

                    res_a2 = asyncio.run(mcp_protocol.server.call_tool("get_current_state", {"limit": 5}, ctx_a))
                    self.assertEqual([], res_a2.content)

                    res_a3 = asyncio.run(mcp_protocol.server.call_tool("knowledge_search", {"query": "通用", "mode": "keyword"}, ctx_a))
                    self.assertNotIn("bootstrap_hint", json.loads(res_a3.content[0].text))

                    # Direct Python get_current_state still returns list[dict] (zero breaking change).
                    self.assertEqual([], mcp_server.get_current_state(limit=5))

                    # Connection B (isolated from A): first knowledge_search carries bootstrap_hint; second get_project_state does not.
                    sess_b = _FakeSession()
                    ctx_b = _make_ctx(sess_b)
                    res_b1 = asyncio.run(mcp_protocol.server.call_tool("knowledge_search", {"query": "通用", "mode": "keyword"}, ctx_b))
                    data_b1 = json.loads(res_b1.content[0].text)
                    self.assertIn("bootstrap_hint", data_b1)
                    self.assertEqual("03_知识/guide.md", data_b1["results"][0]["source_path"])

                    res_b2 = asyncio.run(mcp_protocol.server.call_tool("get_project_state", {"project": "demo_proj"}, ctx_b))
                    data_b2 = json.loads(res_b2.content[0].text)
                    self.assertNotIn("bootstrap_hint", data_b2)

                    # Connection C: calling memory_bootstrap first suppresses bootstrap_hint for the whole connection.
                    sess_c = _FakeSession()
                    ctx_c = _make_ctx(sess_c)
                    asyncio.run(mcp_protocol.server.call_tool("memory_bootstrap", {}, ctx_c))
                    res_c1 = asyncio.run(mcp_protocol.server.call_tool("knowledge_search", {"query": "通用", "mode": "keyword"}, ctx_c))
                    self.assertNotIn("bootstrap_hint", json.loads(res_c1.content[0].text))
                    res_c2 = asyncio.run(mcp_protocol.server.call_tool("get_project_state", {"project": "demo_proj"}, ctx_c))
                    self.assertNotIn("bootstrap_hint", json.loads(res_c2.content[0].text))
                    res_c3 = asyncio.run(mcp_protocol.server.call_tool("get_current_state", {"limit": 5}, ctx_c))
                    self.assertEqual([], res_c3.content)

                    # Connection D: failed get_project_state MUST NOT consume one-shot hint; next valid call still emits it.
                    sess_d = _FakeSession()
                    ctx_d = _make_ctx(sess_d)
                    with self.assertRaises(Exception):
                        asyncio.run(mcp_protocol.server.call_tool("get_project_state", {"project": "missing_proj_xyz"}, ctx_d))
                    res_d2 = asyncio.run(mcp_protocol.server.call_tool("get_project_state", {"project": "demo_proj"}, ctx_d))
                    self.assertIn("bootstrap_hint", json.loads(res_d2.content[0].text))
        finally:
            mcp_protocol.reset_bootstrap_state()
            (
                mcp_server._REGISTRY, mcp_server._PERMISSIONS, mcp_server._IDENTITY, mcp_server._GATE,
                mcp_server._ACCESS_READY, mcp_server._ACCESS_WORKSPACE_ID, mcp_server._ACCESS_WORKSPACE_ROOT,
                mcp_server._ACCESS_BOUND_REGISTRY, mcp_server.CLIENT_ID,
            ) = saved

    def test_mcp_server_brokers_use_active_console_port(self):
        import json
        from types import SimpleNamespace
        from knowledge_bridge import mcp_server, workspace

        saved_identity = mcp_server._IDENTITY
        try:
            with tempfile.TemporaryDirectory() as tmp:
                local_data = Path(tmp) / "control"
                (local_data / "runtime").mkdir(parents=True)
                (local_data / "bridge-settings.json").write_text(
                    json.dumps({"console": {"host": "127.0.0.1", "port": 8765}}), encoding="utf-8",
                )
                (local_data / "runtime" / "bridge-runtime.json").write_text(
                    json.dumps({"status": "connected", "bridge_dir": str(workspace.PROGRAM_ROOT), "port": 8774}),
                    encoding="utf-8",
                )
                ports_seen = []

                def fake_post(port, path, payload, **kwargs):
                    ports_seen.append((port, path))
                    return {"ok": True}

                fake_id = SimpleNamespace(authenticated=True, internal_id="cid-1", status="authenticated")
                mcp_server._IDENTITY = fake_id
                with workspace.local_data_override(local_data), \
                     patch.dict(os.environ, {"KNOWLEDGE_BRIDGE_CLIENT_SECRET": "secret"}, clear=False), \
                     patch.object(mcp_server, "_check_workspace_bound"), \
                     patch.object(mcp_server, "_mark_read"), \
                     patch.object(mcp_server, "post_console", side_effect=fake_post):
                    mcp_server._organizer_broker("status", {}, "wiki")
                    mcp_server.read_protected_object("obj-1")
                    mcp_server._object_broker("list", {"scope": "protected"})
                self.assertEqual(
                    [
                        (8774, "/api/client-access/wiki/status"),
                        (8774, "/api/client-access/protected/read"),
                        (8774, "/api/client-access/knowledge/list"),
                    ],
                    ports_seen,
                )
        finally:
            mcp_server._IDENTITY = saved_identity
