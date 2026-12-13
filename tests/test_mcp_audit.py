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
