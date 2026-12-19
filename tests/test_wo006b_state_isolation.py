"""WO-006b Batch 1: workspace state factory, isolated switch hooks, (id, root) caches, and mutation mutex."""
from __future__ import annotations

import base64
import hashlib
import json
import os
import shutil
import tempfile
import threading
import time
import unittest
import zipfile
from datetime import datetime, timedelta, timezone
from io import BytesIO
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from filelock import FileLock

from knowledge_bridge import (
    client_config,
    core,
    doubao_session_adapter,
    evidence_index,
    hermes_session_adapter,
    knowledge_wiki,
    local_butler,
    online_update,
    search_scopes,
    source_reading,
    update_quiesce,
    update_web,
    web,
    workspace,
    workspace_vector,
)


def _seed_pending_document(ws: workspace.WorkspaceContext, sid: str = "a" * 32, att_id: str = "b" * 32) -> Path:
    root = ws.state / "local-butler" / "attachments" / sid
    root.mkdir(parents=True, exist_ok=True)
    raw = b"# Batch1 Test Document\n\nPending extraction content.\n"
    (root / f"{att_id}.blob").write_bytes(raw)
    meta = {
        "id": att_id,
        "session": sid,
        "kind": "document",
        "format": "md",
        "filename": "notes.md",
        "mime": "application/octet-stream",
        "bytes": len(raw),
        "sha256": hashlib.sha256(raw).hexdigest(),
        "created_at": datetime.now(timezone.utc).isoformat(),
        "job_ids": [],
        "url": f"/api/butler/sessions/{sid}/attachments/{att_id}",
        "extract": {"state": "pending", "chars": 0, "sha256": None, "text": "", "reason": None},
    }
    meta_path = root / f"{att_id}.json"
    meta_path.write_text(json.dumps(meta, ensure_ascii=False, separators=(",", ":")), encoding="utf-8")
    return meta_path


class CopiedWorkspaceCacheKeyTests(unittest.TestCase):
    def tearDown(self):
        workspace._reset_runtime_for_tests(clear_hooks=False)

    def test_same_workspace_id_different_root_zero_cross_read(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            ws_a = workspace.initialize_workspace(base / "ws-orig")
            (ws_a.knowledge / "only_a.md").write_text("# A\nAlpha content\n", encoding="utf-8")
            copy_root = base / "ws-copy"
            shutil.copytree(ws_a.root, copy_root)
            ws_b = workspace.load_workspace(copy_root)
            # Copied workspace deliberately shares the exact same workspace_id at a different root.
            self.assertEqual(ws_a.workspace_id, ws_b.workspace_id)
            self.assertNotEqual(ws_a.root.resolve(), ws_b.root.resolve())
            (ws_b.knowledge / "extra_b.md").write_text("# B\nBeta content\n", encoding="utf-8")

            # 1. search_scopes._STATUS_CACHE keyed by (workspace_id, root)
            health_a = search_scopes.scope_health(ws_a, max_age_seconds=60.0)
            health_b = search_scopes.scope_health(ws_b, max_age_seconds=60.0)
            self.assertEqual(1, health_a["formal"]["actual_files"])
            self.assertEqual(2, health_b["formal"]["actual_files"])
            self.assertNotEqual(
                health_a["formal"]["filesystem_fingerprint"],
                health_b["formal"]["filesystem_fingerprint"],
            )
            workspace.switch_runtime_workspace_isolated(ws_b, notify=True)
            with search_scopes._STATUS_LOCK:
                self.assertEqual({}, search_scopes._STATUS_CACHE)

            # 2. workspace_vector._ACTIVE and persisted task.json isolated by root
            release = threading.Event()
            started = threading.Event()

            def _fake_rebuild(ctx, *, progress=None):
                started.set()
                release.wait(5.0)
                return {"status": "rebuilt", "file_count": 1, "vector_count": 1}

            with patch.object(workspace_vector, "rebuild", side_effect=_fake_rebuild):
                started_task = workspace_vector.start_rebuild(ws_a)
                self.assertTrue(started.wait(2.0))
                try:
                    self.assertIsNotNone(workspace_vector.active_task(ws_a))
                    self.assertIsNone(workspace_vector.active_task(ws_b))
                    self.assertTrue(workspace_vector.has_active_tasks())
                    # Copy A's task.json onto B: root mismatch must prevent B from reading A's task.
                    (ws_b.index_root("workspace")).mkdir(parents=True, exist_ok=True)
                    shutil.copy2(
                        ws_a.index_root("workspace") / "task.json",
                        ws_b.index_root("workspace") / "task.json",
                    )
                    self.assertIsNone(workspace_vector.latest_task(ws_b))
                    with self.assertRaises(ValueError):
                        workspace_vector.task_status(started_task["task_id"], ws_b)
                    # Switch hook must NEVER evict an alive task thread from _ACTIVE/_TASKS.
                    workspace.switch_runtime_workspace_isolated(ws_b, notify=True)
                    self.assertTrue(workspace_vector.has_active_tasks())
                    self.assertIsNotNone(workspace_vector.active_task(ws_a))
                finally:
                    release.set()
                    with workspace_vector._TASK_LOCK:
                        t = workspace_vector._TASKS.get(started_task["task_id"], {}).get("_thread")
                    if t:
                        t.join(timeout=3.0)
            # Once finished, switch hook prunes stale _TASKS entries.
            workspace.switch_runtime_workspace_isolated(ws_a, notify=True)
            with workspace_vector._TASK_LOCK:
                self.assertNotIn(started_task["task_id"], workspace_vector._TASKS)

            # 3. doubao_session_adapter._DEFAULT distinguishes copied root with identical workspace_id
            with workspace.workspace_override(ws_a):
                adapter_a = doubao_session_adapter._adapter()
                self.assertEqual(ws_a.root.resolve(), adapter_a.context.root.resolve())
            with workspace.workspace_override(ws_b):
                adapter_b = doubao_session_adapter._adapter()
                self.assertIsNot(adapter_a, adapter_b)
                self.assertEqual(ws_b.root.resolve(), adapter_b.context.root.resolve())
            workspace.switch_runtime_workspace_isolated(ws_a, notify=True)
            self.assertIsNone(doubao_session_adapter._DEFAULT)


class SwitchHookIsolationAndCleanupTests(unittest.TestCase):
    def tearDown(self):
        workspace._reset_runtime_for_tests(clear_hooks=False)

    def test_isolated_switch_runs_all_hooks_while_original_propagates(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            ws_a = workspace.initialize_workspace(base / "a")
            ws_b = workspace.initialize_workspace(base / "b")
            order: list[str] = []

            def hook_first(prev, cur, gen):
                order.append(f"first:{cur.workspace_id if cur else None}")

            def hook_boom(prev, cur, gen):
                order.append("boom")
                raise RuntimeError("synthetic hook failure")

            def hook_last(prev, cur, gen):
                order.append(f"last:{cur.workspace_id if cur else None}")

            unreg = [
                workspace.on_workspace_switch(hook_first),
                workspace.on_workspace_switch(hook_boom),
                workspace.on_workspace_switch(hook_last),
            ]
            try:
                gen, errors = workspace.switch_runtime_workspace_isolated(ws_a, notify=True)
                self.assertGreaterEqual(gen, 1)
                self.assertEqual(ws_a, workspace.runtime_workspace())
                self.assertEqual(1, len(errors))
                self.assertIn("hook_boom", errors[0]["hook"])
                self.assertEqual("RuntimeError", errors[0]["error_type"])
                self.assertIn("synthetic hook failure", errors[0]["error"])
                self.assertEqual(
                    [f"first:{ws_a.workspace_id}", "boom", f"last:{ws_a.workspace_id}"],
                    order,
                )

                # Frozen switch_runtime_workspace still propagates hook exceptions.
                order.clear()
                with self.assertRaisesRegex(RuntimeError, "synthetic hook failure"):
                    workspace.switch_runtime_workspace(ws_b, notify=True)
                self.assertEqual([f"first:{ws_b.workspace_id}", "boom"], order)
            finally:
                for fn in unreg:
                    fn()

    def test_four_new_cleanup_hooks_and_wiki_cache_cleanup(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            ws_a = workspace.initialize_workspace(base / "a")
            ws_b = workspace.initialize_workspace(base / "b")

            # Seed client_config._EPHEMERAL_PENDING
            with client_config._EPHEMERAL_LOCK:
                client_config._EPHEMERAL_PENDING["tok-1"] = {"client": "codex"}

            # Seed source_reading._services
            with source_reading._lock:
                source_reading._services[str(ws_a.root.resolve())] = SimpleNamespace(context=ws_a)

            # Seed hermes_session_adapter._worker_error
            saved_hermes_error = hermes_session_adapter._worker_error
            hermes_session_adapter._worker_error = "stale error from ws_a"

            # Seed knowledge_wiki caches (keeping frozen _SHORT_SHELL_CACHE symbol intact)
            self.assertTrue(hasattr(knowledge_wiki, "_SHORT_SHELL_CACHE"))
            with knowledge_wiki._WIKI_CACHE_LOCK:
                knowledge_wiki._STATUS_CACHE["ws_a_key"] = ((), 0.0, {"ok": True})
                knowledge_wiki._PAGES_CACHE["ws_a_key"] = ((), [{"path": "x.md"}])

            # Seed evidence_index._TASKS with one finished task and one alive task
            release = threading.Event()
            alive_thread = threading.Thread(target=release.wait, args=(5.0,), daemon=True)
            alive_thread.start()
            with evidence_index._TASK_LOCK:
                evidence_index._TASKS["done-task"] = {"status": "rebuilt", "_thread": None}
                evidence_index._TASKS["alive-task"] = {"status": "running", "_thread": alive_thread}

            try:
                _, errors = workspace.switch_runtime_workspace_isolated(ws_b, notify=True)
                self.assertEqual([], errors)

                with client_config._EPHEMERAL_LOCK:
                    self.assertNotIn("tok-1", client_config._EPHEMERAL_PENDING)
                with source_reading._lock:
                    self.assertEqual({}, source_reading._services)
                self.assertIsNone(hermes_session_adapter._worker_error)
                with knowledge_wiki._WIKI_CACHE_LOCK:
                    self.assertEqual({}, knowledge_wiki._STATUS_CACHE)
                    self.assertEqual({}, knowledge_wiki._PAGES_CACHE)
                with evidence_index._TASK_LOCK:
                    self.assertNotIn("done-task", evidence_index._TASKS)
                    self.assertIn("alive-task", evidence_index._TASKS)
            finally:
                release.set()
                alive_thread.join(timeout=3.0)
                with evidence_index._TASK_LOCK:
                    evidence_index._TASKS.pop("alive-task", None)
                hermes_session_adapter._worker_error = saved_hermes_error


class WorkspaceStateFactoryAndButlerLifecycleTests(unittest.TestCase):
    def tearDown(self):
        workspace._reset_runtime_for_tests(clear_hooks=False)

    def test_build_without_workers_is_zero_side_effect_and_closures_never_cross_app_state(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            local_dir = base / "local"
            local_dir.mkdir()
            ws_a = workspace.initialize_workspace(base / "ws-a")
            ws_b = workspace.initialize_workspace(base / "ws-b")
            pending_meta_b = _seed_pending_document(ws_b)

            with workspace.local_data_override(local_dir):
                recover_calls: list[Path] = []

                def _spy_recover():
                    recover_calls.append(workspace.active_workspace().root.resolve())
                    return False

                with patch.object(core, "recover_index_writer", side_effect=_spy_recover):
                    bundle_a = web._build_workspace_state(ws_a, test_mode=True, start_workers=False)
                    bundle_b = web._build_workspace_state(ws_b, test_mode=True, start_workers=False)
                    try:
                        # PREPARE (start_workers=False) must NOT call recover_index_writer or spawn threads.
                        self.assertEqual([], recover_calls)
                        for b in (bundle_a, bundle_b):
                            self.assertFalse(b["activated"])
                            self.assertIsNone(b["protection_control"]._worker)
                            self.assertFalse(b["local_butler"].worker.is_alive())
                            self.assertIsNone(b["local_butler"].attachments._extractor)

                        # Apply bundle_b onto a fake app.state; verify bundle_a closures STILL hit bundle_a's butler.
                        fake_app = SimpleNamespace(state=SimpleNamespace())
                        web._apply_workspace_state(fake_app, bundle_b)
                        self.assertIs(fake_app.state.local_butler, bundle_b["local_butler"])

                        a_calls: list[str] = []
                        b_calls: list[str] = []
                        bundle_a["local_butler"]._permissions_changed = lambda scope: a_calls.append(f"perm:{scope}")
                        bundle_b["local_butler"]._permissions_changed = lambda scope: b_calls.append(f"perm:{scope}")
                        bundle_a["local_butler"].snapshot = lambda: {"who": "butler_a"}
                        bundle_b["local_butler"].snapshot = lambda: {"who": "butler_b"}

                        for cb in bundle_a["selected_folders"].on_change:
                            cb("folder-key")
                        self.assertEqual(["perm:*"], a_calls)
                        self.assertEqual([], b_calls)

                        runtime_tool = bundle_a["local_butler"].tool_registry.tools["runtime_status"]
                        self.assertEqual({"who": "butler_a"}, runtime_tool.handler({}, None))

                        # Activate bundle_b -> recover_index_writer runs targeting ws_b and workers start once.
                        web._activate_workspace_state(bundle_b, test_mode=True)
                        self.assertEqual([ws_b.root.resolve()], recover_calls)
                        self.assertTrue(bundle_b["activated"])
                        self.assertTrue(bundle_b["protection_control"]._worker.is_alive())
                        self.assertTrue(bundle_b["local_butler"].worker.is_alive())
                        # Pending doc extraction in ws_b is now requeued and settles cleanly.
                        self.assertIsNotNone(bundle_b["local_butler"].attachments._extractor)
                        self.assertTrue(bundle_b["local_butler"].attachments.wait_for_extractions(timeout=5.0))
                        self.assertEqual("ready", json.loads(pending_meta_b.read_text("utf-8"))["extract"]["state"])

                        # Second activate is idempotent.
                        web._activate_workspace_state(bundle_b, test_mode=True)
                        self.assertEqual([ws_b.root.resolve()], recover_calls)
                    finally:
                        errs_a = web._retire_workspace_state(bundle_a)
                        errs_b = web._retire_workspace_state(bundle_b)
                        self.assertEqual([], errs_a)
                        self.assertEqual([], errs_b)
                        self.assertFalse(bundle_b["local_butler"].worker.is_alive())
                        self.assertFalse(bundle_b["protection_control"]._worker.is_alive())

    def test_local_butler_deferred_background_summary_and_cancel_all(self):
        with tempfile.TemporaryDirectory() as tmp:
            ws = workspace.initialize_workspace(Path(tmp) / "ws")
            meta_path = _seed_pending_document(ws)
            butler = local_butler.LocalButler(ws, start_worker=False)
            try:
                self.assertFalse(butler.worker.is_alive())
                self.assertIsNone(butler.attachments._extractor)
                self.assertEqual("pending", json.loads(meta_path.read_text("utf-8"))["extract"]["state"])
                self.assertIsNone(butler.active_jobs_summary())

                # Start background workers & attachment requeue idempotently.
                self.assertTrue(butler.start_background())
                self.assertFalse(butler.start_background())
                self.assertTrue(butler.worker.is_alive())
                self.assertTrue(butler.attachments.wait_for_extractions(timeout=5.0))
                self.assertEqual("ready", json.loads(meta_path.read_text("utf-8"))["extract"]["state"])

                # Simulate an in-flight running job + queued job across two sessions and verify summary + cancel_all_active.
                sess1 = butler.create_session()["id"]
                sess2 = butler.create_session()["id"]
                entered = threading.Event()
                release = threading.Event()

                def _slow_execute(job):
                    entered.set()
                    while not release.is_set():
                        if butler.cancel_event and butler.cancel_event.is_set():
                            raise InterruptedError("已取消")
                        time.sleep(0.01)

                with patch.object(butler, "_execute", side_effect=_slow_execute):
                    j1 = butler.submit(sess1, "第一个问题")["id"]
                    self.assertTrue(entered.wait(3.0))
                    j2 = butler.submit(sess2, "第二个问题")["id"]
                    summary = butler.active_jobs_summary()
                    self.assertIsNotNone(summary)
                    self.assertEqual(2, summary["active_count"])
                    self.assertEqual(j1, summary["running_job_id"])
                    self.assertEqual(sess1, summary["session_id"])
                    self.assertIn(j2, summary["job_ids"])

                    outcome = butler.cancel_all_active(wait_timeout=5.0)
                    self.assertTrue(outcome["idle"])
                    self.assertIsNone(outcome["remaining"])
                    self.assertEqual({j1, j2}, set(outcome["canceled_ids"]))
                    self.assertIsNone(butler.active_jobs_summary())
            finally:
                butler.close()
                self.assertFalse(butler.worker.is_alive())


class RuntimeMutationTokenAndCoordinatorTests(unittest.TestCase):
    def test_mutation_token_exclusivity_and_holder_redaction(self):
        token_mgr = update_quiesce.RuntimeMutationToken()
        self.assertIsNone(token_mgr.holder())
        lease = token_mgr.acquire("workspace_switch", "switch A->B")
        self.assertIsNotNone(lease)
        self.assertTrue(token_mgr.owns(lease))
        # Second acquisition fails while held.
        self.assertIsNone(token_mgr.acquire("online_update", "update"))
        # holder() exposes owner/reason but NEVER leaks the secret capability token.
        info = token_mgr.holder()
        self.assertEqual("workspace_switch", info["owner"])
        self.assertEqual("switch A->B", info["reason"])
        self.assertNotIn("token", info)
        # Wrong or empty release fails safely without clearing holder.
        self.assertFalse(token_mgr.release("wrong-token"))
        self.assertFalse(token_mgr.release(None))
        self.assertTrue(token_mgr.owns(lease))
        # Valid release frees the token.
        self.assertTrue(token_mgr.release(lease))
        self.assertFalse(token_mgr.owns(lease))
        self.assertIsNone(token_mgr.holder())
        next_lease = token_mgr.acquire("online_update", "software_update")
        self.assertIsNotNone(next_lease)
        self.assertTrue(token_mgr.release(next_lease))

    def test_coordinator_rebind_busy_details_and_token_guard(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            ws_a = workspace.initialize_workspace(base / "a")
            ws_b = workspace.initialize_workspace(base / "b")
            stop = Mock()
            resume = Mock()
            app = SimpleNamespace(state=SimpleNamespace(update_workers=[]))
            # Frozen 4-arg constructor remains fully compatible.
            coord = update_web.WebUpdateCoordinator(app, ws_a, stop, resume)
            self.assertEqual([], coord.busy())

            # Rebind context from A to B: write lock on B is reported, write lock on A is ignored.
            coord.rebind_context(ws_b)
            lock_a = ws_a.index_root("formal") / "write.lock"
            lock_b = ws_b.index_root("formal") / "write.lock"
            lock_a.parent.mkdir(parents=True, exist_ok=True)
            lock_b.parent.mkdir(parents=True, exist_ok=True)
            with FileLock(str(lock_a), timeout=1):
                self.assertEqual([], coord.busy())
            with FileLock(str(lock_b), timeout=1):
                details = coord.busy_details()
                self.assertTrue(details["has_blocking"])
                self.assertTrue(any(item["kind"] == "write_lock" for item in details["blocking"]))

            # workspace_vector._ACTIVE alive thread is detected in busy() and busy_details().
            release = threading.Event()
            t = threading.Thread(target=release.wait, args=(5.0,), daemon=True)
            t.start()
            vec_key = (ws_b.workspace_id, str(ws_b.root.resolve()))
            with workspace_vector._TASK_LOCK:
                workspace_vector._ACTIVE[vec_key] = {"task_id": "vec-1", "_thread": t}
            try:
                details = coord.busy_details()
                self.assertTrue(details["has_blocking"])
                self.assertTrue(any(item["kind"] == "workspace_vector" for item in details["blocking"]))
                self.assertIn("本机资料向量索引尚未完成", coord.busy())
            finally:
                release.set()
                t.join(timeout=3.0)
                with workspace_vector._TASK_LOCK:
                    workspace_vector._ACTIVE.pop(vec_key, None)

            # While workspace_switch holds mutation_token, coordinator.quiesce()/resume() cannot interfere.
            switch_lease = coord.mutation_token.acquire("workspace_switch", "hot-switch")
            try:
                self.assertFalse(coord.quiesce())
                self.assertFalse(coord.admission.closed)
                stop.assert_not_called()
                coord.admission.close()
                self.assertFalse(coord.resume())
                self.assertTrue(coord.admission.closed)
                resume.assert_not_called()
            finally:
                coord.mutation_token.release(switch_lease)
                coord.admission.reopen()

    def test_online_update_respects_mutation_token_and_never_calls_resume_when_held(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            target = root / "app"
            program = target / ".jiedu/program"
            (program / "knowledge_bridge").mkdir(parents=True)
            (program / "VERSION").write_text("1.0.0", "ascii")
            (program / "pyproject.toml").write_text('[project]\nversion="1.0.0"', "utf-8")
            (target / "界渡.exe").write_bytes(b"MZ synthetic native")
            (target / "jiedu-install.txt").write_text("jiedu-consumer-install-v1", "ascii")
            (program.parent / "package.json").write_text(
                json.dumps({"format_version": 1, "layout": "jiedu-application-v1", "program": "program"}),
                "utf-8",
            )
            key = Ed25519PrivateKey.generate()
            (program / "knowledge_bridge/update-public-key.txt").write_bytes(
                base64.b64encode(key.public_key().public_bytes_raw())
            )
            config = {
                "test_only": True,
                "manifest_url": "https://updates.example/channel",
                "asset_hosts": ["updates.example"],
            }
            (program / "knowledge_bridge/update-channel.json").write_text(json.dumps(config), "utf-8")
            files = {"VERSION": b"1.1.0", "pyproject.toml": b'[project]\nversion="1.1.0"'}
            raw_manifest = json.dumps({
                "format": "jiedu-program-update-v1",
                "version": "1.1.0",
                "files": {name: hashlib.sha256(body).hexdigest() for name, body in files.items()},
            }).encode()
            buf = BytesIO()
            with zipfile.ZipFile(buf, "w") as archive:
                archive.writestr("manifest.json", raw_manifest)
                archive.writestr("signature.txt", base64.b64encode(key.sign(raw_manifest)))
                for name, body in files.items():
                    archive.writestr("program/" + name, body)
            package = buf.getvalue()
            record = {
                "format": "jiedu-update-channel-v1",
                "kind": "program-only",
                "test_only": True,
                "version": "1.1.0",
                "url": "https://updates.example/package",
                "size": len(package),
                "sha256": hashlib.sha256(package).hexdigest(),
                "expires_at": (datetime.now(timezone.utc) + timedelta(days=1)).isoformat(),
            }
            payload_raw = json.dumps(record).encode()
            envelope = json.dumps({
                "payload": base64.b64encode(payload_raw).decode(),
                "signature": base64.b64encode(key.sign(payload_raw)).decode(),
            }).encode()

            token_mgr = update_quiesce.RuntimeMutationToken()
            switch_lease = token_mgr.acquire("workspace_switch", "hot-switch")
            quiesce_mock = Mock(return_value=True)
            resume_mock = Mock()
            updater = online_update.OnlineUpdate(
                program,
                root / "state",
                busy=lambda: [],
                quiesce=quiesce_mock,
                resume=resume_mock,
                idle_interval=0.005,
                mutation_token=token_mgr,
            )
            self.addCleanup(updater.close)
            try:
                with patch.object(updater, "fetch", side_effect=[envelope, package]), \
                     patch(
                         "knowledge_bridge.full_installer_update.registrations",
                         lambda: [{"scope": "user", "location": str(target)}],
                     ):
                    updater.start()
                    updater.worker.join(timeout=5.0)
                    self.assertFalse(updater.worker.is_alive())
                st = updater.status()
                self.assertEqual("failed", st["state"])
                self.assertIn("切换知识库", st["message"])
                quiesce_mock.assert_not_called()
                resume_mock.assert_not_called()
                self.assertTrue(token_mgr.owns(switch_lease))

                # Even if an old helper outcome reports failed, status() must NOT call resume() while switch holds token.
                with patch.object(updater, "_read", side_effect=lambda name: {"token": "a" * 32} if name == "helper.json" else {}), \
                     patch.object(updater, "_helper_outcome", return_value={"token": "a" * 32, "state": "failed"}):
                    updater.status()
                    resume_mock.assert_not_called()
            finally:
                token_mgr.release(switch_lease)


class Batch1AuditRegressionTests(unittest.TestCase):
    def tearDown(self):
        workspace._reset_runtime_for_tests(clear_hooks=False)

    def _make_updater_fixture(self, root: Path, token_mgr: update_quiesce.RuntimeMutationToken, *, resume_fn=None):
        target = root / "app"
        program = target / ".jiedu/program"
        (program / "knowledge_bridge").mkdir(parents=True)
        (program / "VERSION").write_text("1.0.0", "ascii")
        (program / "pyproject.toml").write_text('[project]\nversion="1.0.0"', "utf-8")
        (target / "界渡.exe").write_bytes(b"MZ synthetic native")
        (target / "jiedu-install.txt").write_text("jiedu-consumer-install-v1", "ascii")
        (program.parent / "package.json").write_text(
            json.dumps({"format_version": 1, "layout": "jiedu-application-v1", "program": "program"}),
            "utf-8",
        )
        key = Ed25519PrivateKey.generate()
        (program / "knowledge_bridge/update-public-key.txt").write_bytes(
            base64.b64encode(key.public_key().public_bytes_raw())
        )
        config = {
            "test_only": True,
            "manifest_url": "https://updates.example/channel",
            "asset_hosts": ["updates.example"],
        }
        (program / "knowledge_bridge/update-channel.json").write_text(json.dumps(config), "utf-8")
        files = {"VERSION": b"1.1.0", "pyproject.toml": b'[project]\nversion="1.1.0"'}
        raw_manifest = json.dumps({
            "format": "jiedu-program-update-v1",
            "version": "1.1.0",
            "files": {name: hashlib.sha256(body).hexdigest() for name, body in files.items()},
        }).encode()
        buf = BytesIO()
        with zipfile.ZipFile(buf, "w") as archive:
            archive.writestr("manifest.json", raw_manifest)
            archive.writestr("signature.txt", base64.b64encode(key.sign(raw_manifest)))
            for name, body in files.items():
                archive.writestr("program/" + name, body)
        package = buf.getvalue()
        record = {
            "format": "jiedu-update-channel-v1",
            "kind": "program-only",
            "test_only": True,
            "version": "1.1.0",
            "url": "https://updates.example/package",
            "size": len(package),
            "sha256": hashlib.sha256(package).hexdigest(),
            "expires_at": (datetime.now(timezone.utc) + timedelta(days=1)).isoformat(),
        }
        payload_raw = json.dumps(record).encode()
        envelope = json.dumps({
            "payload": base64.b64encode(payload_raw).decode(),
            "signature": base64.b64encode(key.sign(payload_raw)).decode(),
        }).encode()
        handoffs: list[dict] = []
        resume_mock = resume_fn if resume_fn is not None else Mock(return_value=True)
        updater = online_update.OnlineUpdate(
            program,
            root / "state",
            busy=lambda: [],
            quiesce=lambda: True,
            resume=resume_mock,
            handoff=lambda req: handoffs.append(req),
            idle_interval=0.005,
            mutation_token=token_mgr,
        )
        self.addCleanup(updater.close)
        return updater, target, envelope, package, handoffs, resume_mock

    def test_p0_online_update_recovery_takes_over_own_lease_and_failed_clear_has_zero_leak(self):
        # 1. recovery_required -> recover() must take over _handoff_mutation_lease without self-deadlock.
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            token_mgr = update_quiesce.RuntimeMutationToken()
            updater, target, envelope, package, handoffs, resume_mock = self._make_updater_fixture(root, token_mgr)
            with patch.object(updater, "fetch", side_effect=[envelope, package]), \
                 patch(
                     "knowledge_bridge.full_installer_update.registrations",
                     lambda: [{"scope": "user", "location": str(target)}],
                 ):
                updater.start()
                updater.worker.join(timeout=5.0)
            self.assertEqual(1, len(handoffs))
            self.assertEqual("online_update", token_mgr.holder()["owner"])
            tok = handoffs[0]["token"]
            self.addCleanup(update_quiesce.end_maintenance, updater.program, tok)
            # Simulate the external helper having exited after failing in applying stage.
            update_quiesce.end_maintenance(updater.program, tok)
            updater._save("helper.json", {"token": tok, "work": str(root / "work")})

            recovery_started: list[tuple] = []
            with patch.object(
                updater,
                "_helper_outcome",
                return_value={"token": tok, "state": "recovery_required"},
            ), patch(
                "knowledge_bridge.full_installer_update.start_recovery",
                side_effect=lambda prog, state: recovery_started.append((prog, state)),
            ):
                st_before = updater.status()
                self.assertEqual("recovery_required", st_before["state"])
                # Lease remains held until recover() takes it over.
                self.assertEqual("online_update", token_mgr.holder()["owner"])
                updater.recover()
                updater.worker.join(timeout=5.0)
                self.assertFalse(updater.worker.is_alive())
            self.assertEqual(1, len(recovery_started))
            wf = updater._read("workflow.json")
            self.assertEqual("restarting", wf.get("state"))
            self.assertNotIn("切换知识库", wf.get("message", ""))

            # Now simulate failed outcome and verify close() + _clear_finished_for_check() never leak the lease.
            with patch.object(updater, "_helper_outcome", return_value={"token": tok, "state": "failed"}):
                updater._clear_finished_for_check()
            self.assertIsNone(token_mgr.holder())
            self.assertEqual(1, resume_mock.call_count)
            self.assertEqual({}, updater._read("helper.json"))

        # 2. failed -> direct start(recovery=False) before status() clears helper.json AND releases lease.
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            token_mgr = update_quiesce.RuntimeMutationToken()
            updater, target, envelope, package, handoffs, resume_mock = self._make_updater_fixture(root, token_mgr)
            with patch.object(updater, "fetch", side_effect=[envelope, package]), \
                 patch(
                     "knowledge_bridge.full_installer_update.registrations",
                     lambda: [{"scope": "user", "location": str(target)}],
                 ):
                updater.start()
                updater.worker.join(timeout=5.0)
            self.assertEqual("online_update", token_mgr.holder()["owner"])
            tok = handoffs[0]["token"]
            update_quiesce.end_maintenance(updater.program, tok)
            updater._save("helper.json", {"token": tok, "work": str(root / "work")})

            # Directly trigger start() while helper failed; mock check() returning up_to_date so _run exits cleanly.
            with patch.object(updater, "_helper_outcome", return_value={"token": tok, "state": "failed"}), \
                 patch.object(updater, "check", return_value={"state": "up_to_date", "message": "已是最新"}):
                updater.start(recovery=False)
                updater.worker.join(timeout=5.0)
            self.assertIsNone(token_mgr.holder())
            self.assertEqual(1, resume_mock.call_count)
            self.assertEqual({}, updater._read("helper.json"))

        # 3. If resume() returns False, _resumed_helper must NOT be recorded so a later retry still runs.
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            token_mgr = update_quiesce.RuntimeMutationToken()
            resume_returns = [False, True]
            resume_mock = Mock(side_effect=lambda: resume_returns.pop(0))
            updater, _, _, _, _, _ = self._make_updater_fixture(root, token_mgr, resume_fn=resume_mock)
            tok = "c" * 32
            updater._save("helper.json", {"token": tok})
            with patch.object(updater, "_helper_outcome", return_value={"token": tok, "state": "failed"}):
                updater.status()
                self.assertEqual(1, resume_mock.call_count)
                self.assertIsNone(updater._resumed_helper)
                self.assertIsNone(token_mgr.holder())
                updater.status()
                self.assertEqual(2, resume_mock.call_count)
                self.assertEqual(tok, updater._resumed_helper)
                self.assertIsNone(token_mgr.holder())

        # 4. close() releases leftover _handoff_mutation_lease when workflow is not in handoff_ready/restarting.
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            token_mgr = update_quiesce.RuntimeMutationToken()
            updater, _, _, _, _, _ = self._make_updater_fixture(root, token_mgr)
            updater._handoff_mutation_lease = token_mgr.acquire("online_update", "leftover")
            updater._save("workflow.json", {"state": "failed"})
            updater.close()
            self.assertIsNone(token_mgr.holder())

    def test_p1_coordinator_quiesce_resume_atomic_under_concurrent_switch_token(self):
        app = SimpleNamespace(state=SimpleNamespace(update_workers=[]))
        switch_held = threading.Event()
        violations: list[str] = []

        def _stop():
            if switch_held.is_set():
                violations.append("stop_while_switch_held")

        def _resume():
            if switch_held.is_set():
                violations.append("resume_while_switch_held")

        coord = update_web.WebUpdateCoordinator(app, SimpleNamespace(initialized=False), _stop, _resume)
        done = threading.Event()

        def _hammer_coordinator():
            while not done.is_set():
                if coord.quiesce():
                    coord.resume()

        t = threading.Thread(target=_hammer_coordinator, daemon=True)
        t.start()
        try:
            for _ in range(40):
                lease = None
                deadline = time.monotonic() + 2.0
                while lease is None and time.monotonic() < deadline:
                    lease = coord.mutation_token.acquire("workspace_switch", "race")
                    if lease is None:
                        time.sleep(0.001)
                self.assertIsNotNone(lease)
                switch_held.set()
                try:
                    self.assertFalse(coord.quiesce())
                    self.assertFalse(coord.resume())
                    time.sleep(0.002)
                finally:
                    switch_held.clear()
                    self.assertTrue(coord.mutation_token.release(lease))
        finally:
            done.set()
            t.join(timeout=3.0)
        self.assertEqual([], violations)

    def test_p1_butler_cancel_all_blocks_queued_launch_and_start_close_race_leaks_nothing(self):
        # 1. 1 running + 1 queued under cancel_all_active(): worker MUST NEVER start the queued job.
        with tempfile.TemporaryDirectory() as tmp:
            ws = workspace.initialize_workspace(Path(tmp) / "ws-cancel")
            butler = local_butler.LocalButler(ws, start_worker=True)
            try:
                sess1 = butler.create_session()["id"]
                sess2 = butler.create_session()["id"]
                entered = threading.Event()
                executed_ids: list[str] = []

                def _slow_execute(job):
                    executed_ids.append(job["id"])
                    entered.set()
                    while not (butler.cancel_event and butler.cancel_event.is_set()):
                        time.sleep(0.01)
                    raise InterruptedError("已取消")

                with patch.object(butler, "_execute", side_effect=_slow_execute):
                    j1 = butler.submit(sess1, "运行中问题")["id"]
                    self.assertTrue(entered.wait(3.0))
                    j2 = butler.submit(sess2, "排队中问题")["id"]
                    outcome = butler.cancel_all_active(wait_timeout=5.0)
                self.assertTrue(outcome["idle"])
                self.assertEqual([j1], executed_ids)
                self.assertEqual({j1, j2}, set(outcome["canceled_ids"]))
                # Verify active_jobs_summary includes settling active_id alongside a queued DB row.
                j3 = butler.submit(sess2, "新排队")["id"]
                with butler.lock:
                    butler.active = "settling-job-id"
                try:
                    summary = butler.active_jobs_summary()
                    self.assertIsNotNone(summary)
                    self.assertEqual("settling-job-id", summary["running_job_id"])
                    self.assertEqual(2, summary["active_count"])
                    self.assertEqual(["settling-job-id", j3], summary["job_ids"])
                finally:
                    with butler.lock:
                        butler.active = None
                    butler.cancel_all_active(wait_timeout=5.0)
            finally:
                butler.close()

        # 2. Concurrent start_background() vs close() with pending document leaves zero extractor threads.
        with tempfile.TemporaryDirectory() as tmp:
            ws = workspace.initialize_workspace(Path(tmp) / "ws-race")
            _seed_pending_document(ws)
            butler = local_butler.LocalButler(ws, start_worker=False)
            in_requeue = threading.Event()
            release_requeue = threading.Event()
            orig_requeue = butler.attachments._requeue_pending_documents

            def _sync_requeue():
                in_requeue.set()
                release_requeue.wait(3.0)
                return orig_requeue()

            butler.attachments._requeue_pending_documents = _sync_requeue
            t_start = threading.Thread(target=butler.start_background, daemon=True)
            t_close = threading.Thread(target=butler.close, daemon=True)
            t_start.start()
            self.assertTrue(in_requeue.wait(3.0))
            t_close.start()
            time.sleep(0.03)
            release_requeue.set()
            t_start.join(timeout=5.0)
            t_close.join(timeout=5.0)
            self.assertFalse(butler.worker.is_alive())
            self.assertIsNone(butler.attachments._extractor)
            # Calling start_background() after close() returns False and spawns no threads.
            self.assertFalse(butler.start_background())
            self.assertFalse(butler.worker.is_alive())
            self.assertIsNone(butler.attachments._extractor)

    def test_p1_retire_clears_previews_on_close_error_and_build_activation_failure_rolls_back(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            local_dir = base / "local"
            local_dir.mkdir()
            ws = workspace.initialize_workspace(base / "ws")

            with workspace.local_data_override(local_dir):
                # 1. _retire_workspace_state clears knowledge_objects._previews even when protection_control.close() raises.
                bundle = web._build_workspace_state(ws, test_mode=True, start_workers=False)
                bundle["knowledge_objects"]._previews["p1"] = {"secret": "plaintext"}
                orig_close = bundle["protection_control"].close
                bundle["protection_control"].close = Mock(side_effect=RuntimeError("synthetic close error"))
                try:
                    errs = web._retire_workspace_state(bundle)
                    self.assertEqual(1, len(errs))
                    self.assertIn("protection_control", errs[0])
                    self.assertEqual({}, bundle["knowledge_objects"]._previews)
                finally:
                    bundle["protection_control"].close = orig_close
                    orig_close()

                # 2. _build_workspace_state(start_workers=True) rolls back already-started auto-lock worker if activation fails.
                created_managers = []
                from knowledge_bridge import protection_control as pc_mod
                orig_cls = pc_mod.ProtectionLifecycleManager

                class _TrackedManager(orig_cls):
                    def __init__(self, *args, **kwargs):
                        super().__init__(*args, **kwargs)
                        created_managers.append(self)

                with patch.object(pc_mod, "ProtectionLifecycleManager", _TrackedManager), \
                     patch.object(local_butler.LocalButler, "start_background", side_effect=RuntimeError("activate boom")):
                    with self.assertRaisesRegex(RuntimeError, "activate boom"):
                        web._build_workspace_state(ws, test_mode=True, start_workers=True)
                self.assertEqual(1, len(created_managers))
                mgr = created_managers[0]
                self.assertIsNotNone(mgr._worker)
                self.assertFalse(mgr._worker.is_alive())
                self.assertNotEqual("unlocked", mgr.provider.status().lifecycle_state)

    def test_p2_legacy_workspace_vector_task_compat_and_token_duplicate_release(self):
        # 1. Legacy task.json without workspace_root remains readable by latest_task() and task_status().
        with tempfile.TemporaryDirectory() as tmp:
            ws = workspace.initialize_workspace(Path(tmp) / "ws-legacy")
            task_dir = ws.index_root("workspace")
            task_dir.mkdir(parents=True, exist_ok=True)
            legacy_payload = {
                "task_id": "legacy-task-001",
                "workspace_id": ws.workspace_id,
                "status": "rebuilt",
                "embedded_chunks": 3,
                "total_chunks": 3,
                "result": {"status": "rebuilt", "vector_count": 3},
            }
            (task_dir / "task.json").write_text(json.dumps(legacy_payload), encoding="utf-8")
            latest = workspace_vector.latest_task(ws)
            self.assertIsNotNone(latest)
            self.assertEqual("legacy-task-001", latest["task_id"])
            status = workspace_vector.task_status("legacy-task-001", ws)
            self.assertEqual("legacy-task-001", status["task_id"])

        # 2. RuntimeMutationToken duplicate release returns False and non-string tokens never raise.
        token_mgr = update_quiesce.RuntimeMutationToken()
        lease = token_mgr.acquire("workspace_switch", "dup-release")
        self.assertIsNotNone(lease)
        self.assertFalse(token_mgr.owns(123))  # type: ignore[arg-type]
        self.assertFalse(token_mgr.release(b"not-a-str"))  # type: ignore[arg-type]
        self.assertTrue(token_mgr.owns(lease))
        self.assertTrue(token_mgr.release(lease))
        self.assertFalse(token_mgr.release(lease))
        self.assertIsNone(token_mgr.holder())


if __name__ == "__main__":
    unittest.main()
