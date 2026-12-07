"""Exercise private MCPB generation, renewal and its real Windows stdio entry."""
from io import BytesIO
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import queue
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest.mock import patch
import zipfile

from knowledge_bridge import claude_extension as extension
from knowledge_bridge import client_config
from knowledge_bridge.client_access import ClientIdentityRegistry, ClientPermissionService
from knowledge_bridge.client_pairing import PairingTransactionManager
from knowledge_bridge.workspace import initialize_workspace


class ClaudeBundleTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory(prefix="claude-mcpb-")
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.workspace = self.root / "synthetic-workspace"
        self.control = self.root / "synthetic-control"
        self.bundle = self.control / "client-config/jiedu-claude.mcpb"
        self.profile = self.root / "Claude"
        self.profile.mkdir()
        self.sentinel = self.profile / "claude_desktop_config.json"
        self.sentinel.write_bytes(b'{"synthetic":"preserve"}')
        database = self.profile / "IndexedDB/https_claude.ai_0.indexeddb.leveldb"
        patches = (
            patch.object(extension, "BUNDLE", self.bundle),
            patch.object(client_config, "VAULT", self.workspace),
            patch.object(client_config, "local_path", lambda *parts: self.control.joinpath(*parts)),
            patch("knowledge_bridge.claude_source_adapter.profile_paths",
                  return_value={"fixture": ("测试", database, database.with_suffix(".blob"))}),
        )
        for item in patches:
            item.start()
            self.addCleanup(item.stop)
        self.registry = ClientIdentityRegistry(initialize_workspace(self.workspace), self.control)
        self.permissions = ClientPermissionService(self.registry)
        self.manager = PairingTransactionManager(self.registry, self.permissions)
        self.identity = self.registry.create("synthetic_claude", "Fixture", "claude", "stdio")
        self.claimed_id = self.identity["claimed_id"]
        self.internal_id = self.identity["internal_id"]
        self.secret = self.identity["secret"]
        self.permissions.set_policy(self.internal_id, "formal", "read", "deny")

    def test_verified_search_survives_recency_but_requires_matching_identity_bundle(self):
        from datetime import timedelta, timezone
        from knowledge_bridge import web
        scoped = extension.identity_bundle_path(self.internal_id)
        extension.prepare_bundle(self.claimed_id, self.secret, scoped)
        self.bundle.write_bytes(b"unrelated shared package")
        self.permissions.set_policy(self.internal_id, "evidence", "search", "allow")
        identity = self.registry.authenticate(self.claimed_id, self.secret)
        self.registry.mark_read_success(identity, "evidence", "knowledge_search")
        row = next(r for r in self.registry.list_clients() if r["internal_id"] == self.internal_id)
        def verified(recent):
            current = web._client_configuration_evidence(row, self.registry)["current"]
            return web._client_read_verification_current(
                row, self.permissions.policies(self.internal_id), self.permissions, current, recent=recent)
        self.assertTrue(verified(True))
        later = web.datetime.now(timezone.utc) + timedelta(days=1)
        with patch.object(web, "datetime", wraps=web.datetime) as clock:
            clock.now.return_value = later
            self.assertFalse(verified(True))
            self.assertTrue(verified(False))
        self.bundle.write_bytes(scoped.read_bytes())
        scoped.write_bytes(extension.build_bundle("foreign_fixture", self.secret))
        self.assertFalse(verified(False))
        self.assertFalse(verified(True))

    def test_permissions_replace_refused_then_retry(self):
        self.registry.rollback_new(self.internal_id)
        original = os.replace
        failures = 0

        def busy(source, destination):
            nonlocal failures
            if Path(destination) == self.permissions.path and failures < 7:
                failures += 1
                err = PermissionError("synthetic lock")
                err.winerror = 5
                raise err
            return original(source, destination)

        before = self.permissions.path.read_bytes()
        with patch("knowledge_bridge.client_access.os.replace", side_effect=busy), patch("knowledge_bridge.client_access.time.sleep"):
            with self.assertRaisesRegex(ValueError, "配对文件"):
                self.manager.quick_connect("claude")
            self.assertEqual(self.permissions.path.read_bytes(), before)
            self.assertFalse(self.registry.list_clients())
            self.assertFalse(list(self.control.rglob("*.mcpb")))
            self.assertFalse(list(self.permissions.path.parent.glob(".permissions.json.*.tmp")))
            self.assertTrue(self.manager.quick_connect("claude")["extension_ready"])
        self.assertEqual(failures, 7)

    def write_fixture(self, manifest, script=None):
        self.bundle.parent.mkdir(parents=True, exist_ok=True)
        with zipfile.ZipFile(self.bundle, "w") as archive:
            archive.writestr("manifest.json", json.dumps(manifest))
            if script is not None:
                archive.writestr(extension.ENTRY_POINT, script)

    def prepare(self):
        return extension.prepare_bundle(self.claimed_id, self.secret)

    def test_corrupt_launch_is_not_a_valid_download(self):
        for defect in ("missing", "empty", "entry-point", "argv", "crc"):
            with self.subTest(defect=defect):
                manifest = extension._manifest(self.claimed_id, self.secret)
                script = extension._SHIM
                if defect == "missing":
                    script = None
                elif defect == "empty":
                    script = ""
                elif defect == "entry-point":
                    manifest["server"]["entry_point"] = "server/missing.js"
                elif defect == "argv":
                    manifest["server"]["mcp_config"]["args"] = ["server/missing.js"]
                self.write_fixture(manifest, script)
                if defect == "crc":
                    self.bundle.write_bytes(self.bundle.read_bytes().replace(b'"use strict";', b'"bad strict";', 1))
                self.assertIsNone(extension.inspect_bundle())
                self.assertEqual(self.claimed_id, extension.inspect_bundle(identity_only=True)["client_id"])

    def test_refresh_recovers_old_bundle_with_original_identity_and_permissions(self):
        manifest = extension._manifest(self.claimed_id, self.secret)
        manifest["version"] = "1.1.8"
        self.write_fixture(manifest)
        before = self.permissions.policies(self.internal_id)
        result = self.manager.quick_connect("claude")
        self.assertEqual("reused", result["outcome"])
        self.assertEqual(self.internal_id, result["client"]["internal_id"])
        self.assertTrue(self.registry.configured_secret_matches(self.internal_id, self.secret))
        self.assertEqual(before, self.permissions.policies(self.internal_id))
        current = self.bundle.read_bytes()
        with zipfile.ZipFile(BytesIO(current)) as archive:
            self.assertEqual(extension.VERSION, json.loads(archive.read("manifest.json"))["version"])
            self.assertIsNone(archive.testzip())
        self.manager.quick_connect("claude")
        self.assertEqual(current, self.bundle.read_bytes())
        self.assertEqual(b'{"synthetic":"preserve"}', self.sentinel.read_bytes())

    def test_stale_package_recovery_is_explicit_and_preserves_original(self):
        foreign=extension.build_bundle(self.claimed_id,"unmatched-fixture")
        self.bundle.parent.mkdir(parents=True,exist_ok=True)
        self.bundle.write_bytes(foreign)
        result=self.manager.quick_connect("claude",internal_id=self.internal_id)
        self.assertEqual(result["outcome"],"rotation_required")
        self.assertTrue(self.registry.configured_secret_matches(self.internal_id,self.secret))
        before=self.permissions.policies(self.internal_id)
        plan=self.manager.begin_rotation(self.internal_id)
        self.manager.cancel(plan["rotation_id"])
        self.assertTrue(self.registry.configured_secret_matches(self.internal_id,self.secret))
        plan=self.manager.begin_rotation(self.internal_id)
        self.manager.commit_rotation(plan["rotation_id"])
        self.assertFalse(self.registry.configured_secret_matches(self.internal_id,self.secret))
        self.assertEqual(self.manager.quick_connect("claude")["outcome"],"reused")
        self.assertEqual(before,self.permissions.policies(self.internal_id))
        self.assertTrue(self.bundle.read_bytes()==foreign)

    def test_orphan_package_survives_new_pairing_and_redownload(self):
        self.registry.delete(self.internal_id)
        self.bundle.parent.mkdir(parents=True,exist_ok=True)
        self.bundle.write_bytes(b"unrecognized old fixture")
        with patch.object(self.manager,"_ensure_existing_collection",return_value="waiting_for_source"):
            created=self.manager.quick_connect("claude")
            internal=created["client"]["internal_id"]
            self.assertNotEqual(internal,self.internal_id)
            self.assertEqual(self.manager.quick_connect("claude",internal_id=internal)["outcome"],"reused")
        self.assertEqual(self.bundle.read_bytes(),b"unrecognized old fixture")
        self.assertTrue(extension.identity_bundle_path(internal).is_file())
        from knowledge_bridge import web
        from types import SimpleNamespace
        with patch.object(web,'_owner'),patch.object(web,'_same_origin'),patch.object(web,'_pairing_service',return_value=self.manager):
            delivered=web.api_claude_extension_download(SimpleNamespace(),internal)
            self.assertTrue(delivered.body==extension.identity_bundle_path(internal).read_bytes())
            with self.assertRaises(web.HTTPException) as denied:
                web.api_claude_extension_download(SimpleNamespace(),self.internal_id)
            self.assertEqual(404,denied.exception.status_code)


    def test_rotation_replaces_package_only_after_confirmation(self):
        old = self.prepare().read_bytes()
        policies = self.permissions.policies(self.internal_id)
        with patch("knowledge_bridge.client_pairing.config_preview") as preview, \
             patch("knowledge_bridge.client_pairing.config_apply") as apply:
            plan = self.manager.begin_rotation(self.internal_id)
            self.assertTrue(plan["extension_replacement"])
            self.assertIn("会替换之前的扩展包", plan["config"]["diff"])
            self.assertNotIn("secret", plan)
            self.assertEqual(old, self.bundle.read_bytes())
            self.manager.cancel(plan["rotation_id"])
            self.assertEqual(old, self.bundle.read_bytes())
            plan = self.manager.begin_rotation(self.internal_id)
            result = self.manager.commit_rotation(plan["rotation_id"])
            preview.assert_not_called()
            apply.assert_not_called()
        self.assertEqual(self.internal_id, result["client"]["internal_id"])
        self.assertTrue(result["extension_ready"])
        self.assertNotIn("secret", result)
        self.assertNotEqual(old, self.bundle.read_bytes())
        self.assertFalse(self.registry.configured_secret_matches(self.internal_id, self.secret))
        self.assertTrue(self.registry.configured_secret_matches(self.internal_id, extension.inspect_bundle()["secret"]))
        self.assertEqual(policies, self.permissions.policies(self.internal_id))
        self.assertEqual(b'{"synthetic":"preserve"}', self.sentinel.read_bytes())

    def test_rotation_failure_restores_original_package_and_credential(self):
        old = self.prepare().read_bytes()
        plan = self.manager.begin_rotation(self.internal_id)
        with patch.object(self.registry, "commit_rotation", side_effect=ValueError("fixture failure")):
            with self.assertRaisesRegex(ValueError, "fixture failure"):
                self.manager.commit_rotation(plan["rotation_id"])
        self.assertEqual(old, self.bundle.read_bytes())
        self.assertTrue(self.registry.configured_secret_matches(self.internal_id, self.secret))

    def test_audit_failure_after_persistence_keeps_new_package_and_reports_state(self):
        old = self.prepare().read_bytes()
        plan = self.manager.begin_rotation(self.internal_id)
        with patch.object(self.registry, "audit", side_effect=OSError("fixture audit failure")):
            with self.assertRaisesRegex(ValueError, "新扩展包已保存"):
                self.manager.commit_rotation(plan["rotation_id"])
        self.assertNotEqual(old, self.bundle.read_bytes())
        self.assertFalse(self.registry.configured_secret_matches(self.internal_id, self.secret))
        self.assertTrue(self.registry.configured_secret_matches(self.internal_id, extension.inspect_bundle()["secret"]))

    def test_rotation_refuses_changed_package_and_keeps_other_identity(self):
        self.prepare()
        plan = self.manager.begin_rotation(self.internal_id)
        foreign = extension.build_bundle("different_fixture", "different_synthetic_secret")
        self.bundle.write_bytes(foreign)
        with self.assertRaisesRegex(ValueError, "已变化"):
            self.manager.commit_rotation(plan["rotation_id"])
        self.assertEqual(foreign, self.bundle.read_bytes())
        self.assertTrue(self.registry.configured_secret_matches(self.internal_id, self.secret))
        plan=self.manager.begin_rotation(self.internal_id)
        self.manager.commit_rotation(plan['rotation_id'])
        self.assertTrue(extension.identity_bundle_path(self.internal_id).is_file())
        self.assertTrue(self.bundle.read_bytes()==foreign)

    def extract_launch(self):
        extracted = self.root / "含空格 Node 入口"
        with zipfile.ZipFile(self.bundle) as archive:
            self.assertIsNone(archive.testzip())
            manifest = json.loads(archive.read("manifest.json"))
            archive.extractall(extracted)
        server = manifest["server"]
        config = server["mcp_config"]
        entry = extracted / server["entry_point"]
        self.assertTrue(entry.is_file())
        self.assertEqual("node", config["command"])
        args = [value.replace("${__dirname}", str(extracted)) for value in config["args"]]
        self.assertEqual(entry, Path(args[0]))
        return [shutil.which("node"), *args], {**os.environ, **config["env"]}

    @unittest.skipUnless(shutil.which("node"), "Node is required for the MCPB entry test")
    def test_extracted_entry_runs_real_mcp_and_only_protocol_reaches_stdout(self):
        self.prepare()
        command, env = self.extract_launch()
        args = json.loads(env["JIEDU_ARGS_JSON"])
        self.assertEqual(["-m", "knowledge_bridge.cli", "mcp", "--transport", "stdio"], args[-5:])
        output = queue.Queue()
        with tempfile.TemporaryFile() as stderr, subprocess.Popen(
            command, env=env, cwd=self.root, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=stderr
        ) as process:
            def read_stdout():
                for line in process.stdout:
                    output.put(line)
                output.put(None)
            reader = threading.Thread(target=read_stdout, daemon=True)
            reader.start()
            def send(method, params, request_id=None):
                message = {"jsonrpc": "2.0", "method": method, "params": params}
                if request_id is not None:
                    message["id"] = request_id
                process.stdin.write(json.dumps(message).encode() + b"\n")
                process.stdin.flush()
            try:
                send("server/discover", {"_meta": {
                    "io.modelcontextprotocol/protocolVersion": "2026-07-28",
                    "io.modelcontextprotocol/clientCapabilities": {},
                }}, 0)
                discovery = json.loads(output.get(timeout=35))
                self.assertEqual(0, discovery["id"])
                self.assertIn("2026-07-28", discovery["result"]["supportedVersions"])
                self.assertIn("tools", discovery["result"]["capabilities"])
                send("initialize", {"protocolVersion":"2024-11-05", "capabilities":{},
                                    "clientInfo":{"name":"synthetic-node-test","version":"1.0.0"}}, 1)
                initial = json.loads(output.get(timeout=35))
                self.assertEqual(1, initial["id"])
                self.assertIn("serverInfo", initial["result"])
                send("notifications/initialized", {})
                send("tools/list", {}, 2)
                tools = json.loads(output.get(timeout=20))
                self.assertEqual(2, tools["id"])
                self.assertTrue(tools["result"]["tools"])
            finally:
                process.stdin.close()
                try:
                    process.wait(timeout=15)
                except subprocess.TimeoutExpired:
                    process.kill()
                    process.wait(timeout=5)
                reader.join(timeout=5)
            self.assertEqual(0, process.returncode)
            self.assertIsNone(output.get(timeout=5), "Unexpected stdout after discovery, initialize and tools/list")
            stderr.seek(0)
            self.assertNotIn(self.secret.encode(), stderr.read())

    @unittest.skipUnless(shutil.which("node"), "Node is required for the MCPB entry test")
    def test_failures_are_on_stderr_without_launch_data(self):
        self.prepare()
        command, env = self.extract_launch()
        cases = [
            ({"JIEDU_COMMAND": ""}, b"JIEDU_COMMAND"),
            ({"JIEDU_ARGS_JSON": "[1]"}, b"JIEDU_ARGS_JSON"),
            ({"JIEDU_ENV_JSON": "[]"}, b"JIEDU_ENV_JSON"),
            ({"JIEDU_COMMAND": str(self.root / "missing-python.exe")}, b"ENOENT"),
            ({"JIEDU_CWD": str(self.root / "missing-directory")}, b"ENOENT"),
            ({"JIEDU_COMMAND": sys.executable, "JIEDU_ARGS_JSON": '["-B","-c","raise SystemExit(7)"]'}, b"code 7"),
        ]
        for changes, expected in cases:
            with self.subTest(expected=expected):
                result = subprocess.run(command, env=env | changes, cwd=self.root, input=b"",
                                        capture_output=True, timeout=15)
                self.assertNotEqual(0, result.returncode)
                self.assertEqual(b"", result.stdout)
                self.assertIn(expected, result.stderr)
                self.assertNotIn(self.secret.encode(), result.stderr)

    @unittest.skipUnless(shutil.which("node"), "Node is required for the MCPB entry test")
    def test_extracted_entry_reads_virtual_stdin_instead_of_the_os_handle(self):
        self.prepare()
        command, env = self.extract_launch()
        host = r"""
const { PassThrough } = require("node:stream");
const input = new PassThrough();
const output = process.stdout.write.bind(process.stdout);
Object.defineProperty(process, "stdin", { value: input });
let pending = "";
process.stdout.write = (chunk, ...args) => {
  const sent = output(chunk, ...args);
  pending += chunk.toString();
  if (pending.includes("\n")) input.end();
  return sent;
};
require(process.argv[1]);
input.write(JSON.stringify({
  jsonrpc: "2.0", id: 0, method: "initialize", params: {
    protocolVersion: "2025-11-25", capabilities: {},
    clientInfo: { name: "virtual-stdio-fixture", version: "1" },
  },
}) + "\n");
"""
        with tempfile.TemporaryFile() as stderr, subprocess.Popen(
            [command[0], "-e", host, command[1]], env=env, cwd=self.root,
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=stderr,
        ) as process:
            # Leave the OS stdin handle open and empty until after the reply.
            try:
                process.wait(timeout=15)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait(timeout=5)
                self.fail("The extracted MCPB did not respond over virtual stdin")
            lines = process.stdout.read().splitlines()
            self.assertEqual(0, process.returncode)
            self.assertEqual(1, len(lines))
            message = json.loads(lines[0])
            self.assertEqual(0, message["id"])
            self.assertEqual("2025-11-25", message["result"]["protocolVersion"])
            stderr.seek(0)
            diagnostics = stderr.read()
            self.assertIn(b"initialize received", diagnostics)
            self.assertIn(b"initialize response written", diagnostics)
            self.assertNotIn(self.secret.encode(), diagnostics)

    def test_console_deadline_expires_even_if_the_peer_keeps_sending_bytes(self):
        from knowledge_bridge.mcp_console import post_console

        stopped = threading.Event()

        class SlowConsole(BaseHTTPRequestHandler):
            def log_message(self, format, *args):
                pass

            def do_POST(self):
                self.rfile.read(int(self.headers["Content-Length"]))
                self.send_response(200)
                self.end_headers()
                try:
                    self.wfile.write(b"{")
                    while not stopped.wait(0.04):
                        self.wfile.write(b" ")
                        self.wfile.flush()
                except OSError:
                    pass

        with ThreadingHTTPServer(("127.0.0.1", 0), SlowConsole) as console:
            thread = threading.Thread(target=console.serve_forever, daemon=True)
            thread.start()
            try:
                started = time.monotonic()
                with self.assertRaisesRegex(TimeoutError, "请求超时"):
                    post_console(console.server_port, "/fixture", {}, authorization="synthetic", timeout=0.5)
                self.assertLess(time.monotonic() - started, 2)
            finally:
                stopped.set()
                console.shutdown()
                thread.join(timeout=2)


if __name__ == "__main__":
    unittest.main()
