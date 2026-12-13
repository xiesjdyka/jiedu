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
