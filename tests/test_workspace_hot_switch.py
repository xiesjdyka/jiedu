"""WO-006b Batch 2: Workspace hot-switch orchestrator, 5-stage rollback, SSE cutoff, and watch handshake tests."""
from __future__ import annotations

import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest.mock import patch

from fastapi.testclient import TestClient
from filelock import FileLock

from knowledge_bridge import (
    bridge_launcher,
    core,
    encoder_service,
    evidence_index,
    knowledge_base,
    mcp_server,
    passage_index,
    process_runtime,
    search_scopes,
    update_quiesce,
    watcher,
    web,
    workspace,
    workspace_switch,
    workspace_vector,
)
from knowledge_bridge.routes import butler as routes_butler


ORIGIN = "http://127.0.0.1:8765"


def _make_workspace(root: Path, name: str, doc_text: str) -> workspace.WorkspaceContext:
    ws = workspace.initialize_workspace(root / name)
    (ws.knowledge / f"{name}_note.md").write_text(f"# {name}\n\n{doc_text}\n", encoding="utf-8")
    return ws


def _device_owner_headers(client: TestClient) -> dict[str, str]:
    status = client.get("/api/protection/status")
    assert status.status_code == 200, status.text
    csrf = status.json()["csrf_token"]
    resp = client.post(
        "/api/protection/device-session",
        json={},
        headers={"Origin": ORIGIN, "X-Jiedu-CSRF": csrf},
    )
    assert resp.status_code == 200, resp.text
    return {"Origin": ORIGIN, "X-Jiedu-CSRF": resp.json()["csrf_token"]}


def _poll_switch(client: TestClient, op_id: str, *, timeout: float = 15.0) -> dict:
    deadline = time.monotonic() + timeout
    last = None
    while time.monotonic() < deadline:
        resp = client.get(f"/api/knowledge-base/switch/{op_id}")
        assert resp.status_code == 200, resp.text
        data = resp.json()
        last = data
        if data.get("status") in {"completed", "failed"}:
            return data
        time.sleep(0.02)
    raise AssertionError(f"Switch {op_id} did not finish within {timeout}s; last={last}")


def _write_kb_config(local_data: Path, ws: workspace.WorkspaceContext) -> None:
    process_runtime.atomic_json(
        local_data / "knowledge-base.json",
        {
            "vault_path": str(ws.root.resolve()),
            "workspace_id": ws.workspace_id,
            "core_files": [],
            "initialized": True,
            "updated_at": "2026-01-01T00:00:00+00:00",
            "scan": None,
        },
    )


class _HotSwitchEnvMixin:
    def _enter_app_env(self, ws: workspace.WorkspaceContext, local_data: Path, *, extra_env: dict | None = None):
        env_patch = {
            "KNOWLEDGE_BRIDGE_LOCAL_DATA": str(local_data.resolve()),
            "KNOWLEDGE_BRIDGE_VAULT": str(ws.root.resolve()),
            "KNOWLEDGE_BRIDGE_PROTECTION_TEST_MODE": "1",
        }
        if extra_env:
            env_patch.update(extra_env)
        p_env = patch.dict(os.environ, env_patch, clear=False)
        p_peer = patch("knowledge_bridge.windows_trust.verify_current_user_peer", return_value=None)
        p_env.start()
        p_peer.start()
        if "KNOWLEDGE_BRIDGE_LAUNCH_ID" not in env_patch:
            os.environ.pop("KNOWLEDGE_BRIDGE_LAUNCH_ID", None)
        workspace._reset_runtime_for_tests(clear_hooks=False)
        _write_kb_config(local_data, ws)
        return (p_env, p_peer)

    def _cleanup_env(self, patches):
        p_env, p_peer = patches
        try:
            workspace._reset_runtime_for_tests(clear_hooks=False)
        finally:
            p_peer.stop()
            p_env.stop()


class WorkspaceHotSwitchStabilityTests(_HotSwitchEnvMixin, unittest.TestCase):
    def test_50_consecutive_switches_thread_and_cache_baseline_and_windows_rename(self):
        with tempfile.TemporaryDirectory(prefix="jiedu-hotswitch-50-") as tmp:
            base = Path(tmp)
            local_data = base / "local"
            local_data.mkdir()
            ws_a = _make_workspace(base, "ws-alpha", "Alpha knowledge content for 50x test.")
            ws_b = _make_workspace(base, "ws-beta", "Beta knowledge content for 50x test.")
            env_patch = self._enter_app_env(ws_a, local_data)
            try:
                with TestClient(web.app, base_url=ORIGIN, client=("127.0.0.1", 50000)) as client:
                    # Exercise A's SQLite butler DB, FTS5 passage index, search_scopes, and knowledge_objects
                    headers = _device_owner_headers(client)
                    s_resp = client.post("/api/butler/sessions", json={}, headers=headers)
                    self.assertEqual(200, s_resp.status_code)
                    self.assertEqual(200, client.get("/api/knowledge-objects").status_code)
                    passage_index.reconcile_all(ws_a)
                    search_scopes.scope_health(ws_a, max_age_seconds=60.0)
                    web.overview()

                    # Warm up one cycle to stabilize Python/anyio threadpool baseline
                    headers = _device_owner_headers(client)
                    warm = client.post(
                        "/api/knowledge-base/switch",
                        json={"path": str(ws_b.root), "owner_confirmed": True},
                        headers=headers,
                    )
                    self.assertEqual(202, warm.status_code, warm.text)
                    self.assertEqual("completed", _poll_switch(client, warm.json()["operation_id"])["status"])

                    headers = _device_owner_headers(client)
                    back = client.post(
                        "/api/knowledge-base/switch",
                        json={"path": str(ws_a.root), "owner_confirmed": True},
                        headers=headers,
                    )
                    self.assertEqual(202, back.status_code)
                    self.assertEqual("completed", _poll_switch(client, back.json()["operation_id"])["status"])
                    time.sleep(0.1)

                    baseline_threads = threading.active_count()
                    baseline_workers = len(web.app.state.update_workers)

                    op_ids: list[str] = []
                    targets = [ws_b, ws_a]
                    for idx in range(50):
                        target = targets[idx % 2]
                        headers = _device_owner_headers(client)
                        resp = client.post(
                            "/api/knowledge-base/switch",
                            json={"path": str(target.root), "owner_confirmed": True},
                            headers=headers,
                        )
                        self.assertEqual(202, resp.status_code, f"iter={idx}: {resp.text}")
                        op_id = resp.json()["operation_id"]
                        self.assertRegex(op_id, r"^[0-9a-f]{32}$")
                        op_ids.append(op_id)
                        done = _poll_switch(client, op_id)
                        self.assertEqual("completed", done["status"], f"iter={idx}: {done}")
                        self.assertEqual("IDLE", done["phase"])
                        self.assertFalse(done["rolled_back"])
                        self.assertEqual("skipped_no_watcher", done["watch_handoff"])
                        self.assertEqual(target.workspace_id, workspace.active_workspace().workspace_id)
                        self.assertEqual(str(target.root.resolve()), os.environ.get("KNOWLEDGE_BRIDGE_VAULT"))

                    # After 50 switches (even count -> back on ws_a), switch once more to ws_b and rename ws_a!
                    headers = _device_owner_headers(client)
                    final_resp = client.post(
                        "/api/knowledge-base/switch",
                        json={"path": str(ws_b.root), "owner_confirmed": True},
                        headers=headers,
                    )
                    self.assertEqual(202, final_resp.status_code)
                    final_done = _poll_switch(client, final_resp.json()["operation_id"])
                    self.assertEqual("completed", final_done["status"])

                    # Wait briefly for finished switch worker thread to exit
                    deadline = time.monotonic() + 2.0
                    while threading.active_count() > baseline_threads + 1 and time.monotonic() < deadline:
                        time.sleep(0.02)

                    # 1. Thread count & update_workers returned to baseline (zero thread leak)
                    self.assertLessEqual(threading.active_count(), baseline_threads + 1)
                    self.assertEqual(baseline_workers, len(web.app.state.update_workers))

                    # 2. History bounded at 16; evicted oldest op returns 404
                    coord = web._switch_coordinator(web.app)
                    self.assertEqual(workspace_switch.MAX_OPERATION_HISTORY, len(coord._history))
                    evicted = client.get(f"/api/knowledge-base/switch/{op_ids[0]}")
                    self.assertEqual(404, evicted.status_code)
                    self.assertIn("no-store", evicted.headers.get("cache-control", ""))

                    # 3. Caches bounded & mutation token clean
                    self.assertLessEqual(len(web._STATUS_CACHE._entries), 16)
                    self.assertLessEqual(len(web._WIKI_SNAPSHOT._entries), 16)
                    with search_scopes._STATUS_LOCK:
                        self.assertLessEqual(len(search_scopes._STATUS_CACHE), 4)
                    self.assertIsNone(web.app.state.update_coordinator.mutation_token.holder())

                    # 4. Windows real-machine handle release check: immediately rename old workspace A!
                    renamed_a = base / "ws-alpha-renamed-immediately"
                    os.rename(ws_a.root, renamed_a)
                    self.assertTrue(renamed_a.is_dir())
                    self.assertFalse(ws_a.root.exists())

                    # 5. B serves healthy traffic after A is gone
                    health = client.get("/api/health").json()
                    self.assertEqual(ws_b.workspace_id, health["workspace_id"])
                    self.assertEqual(str(ws_b.root.resolve()), health["workspace_root"])
            finally:
                self._cleanup_env(env_patch)


class WorkspaceHotSwitchRollbackTests(_HotSwitchEnvMixin, unittest.TestCase):
    def test_all_stage_fault_injection_and_five_stage_rollback_contracts(self):
        with tempfile.TemporaryDirectory(prefix="jiedu-hotswitch-rb-") as tmp:
            base = Path(tmp)
            local_data = base / "local"
            local_data.mkdir()
            ws_a = _make_workspace(base, "ws-a", "Workspace A")
            ws_b = _make_workspace(base, "ws-b", "Workspace B")
            launch_id = "deadbeef" * 4
            env_patch = self._enter_app_env(
                ws_a, local_data, extra_env={"KNOWLEDGE_BRIDGE_LAUNCH_ID": launch_id}
            )
            try:
                with TestClient(web.app, base_url=ORIGIN, client=("127.0.0.1", 50000)) as client:
                    coord = web._switch_coordinator(web.app)
                    update_coord = web.app.state.update_coordinator

                    # 1. VALIDATE failure (invalid uninitialized dir & injected exception)
                    headers = _device_owner_headers(client)
                    bad_dir = base / "not-a-workspace"
                    bad_dir.mkdir()
                    r = client.post(
                        "/api/knowledge-base/switch",
                        json={"path": str(bad_dir), "owner_confirmed": True},
                        headers=headers,
                    )
                    self.assertEqual(202, r.status_code)
                    res = _poll_switch(client, r.json()["operation_id"])
                    self.assertEqual("failed", res["status"])
                    self.assertEqual("VALIDATE", res["failed_phase"])
                    self.assertEqual("invalid_target", res["error_code"])
                    self.assertTrue(res["rolled_back"])
                    self.assertFalse(res["restart_required"])
                    self.assertEqual(ws_a.workspace_id, workspace.active_workspace().workspace_id)
                    self.assertIsNone(update_coord.mutation_token.holder())

                    # 2. PREPARE failure: B discarded, A untouched
                    def fail_prepare(phase, _rec):
                        if phase == "PREPARE":
                            raise RuntimeError("injected prepare failure")

                    coord._phase_hook = fail_prepare
                    try:
                        r = client.post(
                            "/api/knowledge-base/switch",
                            json={"path": str(ws_b.root), "owner_confirmed": True},
                            headers=_device_owner_headers(client),
                        )
                        res = _poll_switch(client, r.json()["operation_id"])
                    finally:
                        coord._phase_hook = None
                    self.assertEqual("failed", res["status"])
                    self.assertEqual("PREPARE", res["failed_phase"])
                    self.assertTrue(res["rolled_back"])
                    self.assertFalse(res["restart_required"])
                    self.assertFalse(update_coord.admission.closed)
                    self.assertEqual(ws_a.workspace_id, workspace.active_workspace().workspace_id)

                    # 3. DRAIN failure: admission reopened, A untouched
                    def fail_drain(phase, _rec):
                        if phase == "DRAIN":
                            raise RuntimeError("injected drain failure")

                    coord._phase_hook = fail_drain
                    try:
                        r = client.post(
                            "/api/knowledge-base/switch",
                            json={"path": str(ws_b.root), "owner_confirmed": True},
                            headers=_device_owner_headers(client),
                        )
                        res = _poll_switch(client, r.json()["operation_id"])
                    finally:
                        coord._phase_hook = None
                    self.assertEqual("failed", res["status"])
                    self.assertEqual("DRAIN", res["failed_phase"])
                    self.assertTrue(res["rolled_back"])
                    self.assertFalse(update_coord.admission.closed)
                    self.assertEqual(200, client.get("/api/overview").status_code)

                    # 4. QUIESCE failure: admission.reopen() MUST happen strictly BEFORE _start_workspace_workers
                    order_log: list[str] = []
                    orig_reopen = update_coord.admission.reopen
                    orig_start_workers = web._start_workspace_workers

                    def traced_reopen():
                        order_log.append("reopen")
                        return orig_reopen()

                    def traced_start_workers(target_app):
                        order_log.append("start_workers")
                        return orig_start_workers(target_app)

                    with patch.object(update_coord.admission, "reopen", side_effect=traced_reopen), \
                         patch.object(web, "_start_workspace_workers", side_effect=traced_start_workers), \
                         patch.object(web, "_quiesce_workspace_workers", return_value=["stubborn-worker"]):
                        r = client.post(
                            "/api/knowledge-base/switch",
                            json={"path": str(ws_b.root), "owner_confirmed": True},
                            headers=_device_owner_headers(client),
                        )
                        res = _poll_switch(client, r.json()["operation_id"])
                        if coord._last_rollback_thread:
                            coord._last_rollback_thread.join(timeout=2.0)

                    self.assertEqual("failed", res["status"])
                    self.assertEqual("QUIESCE", res["failed_phase"])
                    self.assertEqual("quiesce_workers_timeout", res["error_code"])
                    self.assertTrue(res["rolled_back"])
                    self.assertFalse(update_coord.admission.closed)
                    self.assertIn("reopen", order_log)
                    self.assertIn("start_workers", order_log)
                    self.assertLess(order_log.index("reopen"), order_log.index("start_workers"))

                    # 5. COMMIT failure with manual-lock A & exact byte restoration of 4 files + env
                    mgr_a = web.app.state.protection_control
                    init_res, creds = mgr_a.enable_new_storage("TestManualPass#2026!")
                    self.assertTrue(mgr_a.storage_enabled and not mgr_a.device_mode)
                    client.cookies.set(web.OWNER_COOKIE, creds.session_token)
                    manual_headers = {"Origin": ORIGIN, "X-Jiedu-CSRF": creds.csrf_token}

                    runtime_dir = local_data / "runtime"
                    runtime_dir.mkdir(parents=True, exist_ok=True)
                    kb_path = local_data / "knowledge-base.json"
                    rt_path = runtime_dir / "bridge-runtime.json"
                    con_path = runtime_dir / f"process-console-{launch_id}.json"
                    wat_path = runtime_dir / f"process-watch-{launch_id}.json"

                    # Distinctive raw bytes (custom spacing/marker) to prove bit-exact rollback
                    kb_orig = (json.dumps({
                        "vault_path": str(ws_a.root.resolve()),
                        "workspace_id": ws_a.workspace_id,
                        "core_files": [],
                        "initialized": True,
                        "custom_marker": "exact-kb-bytes",
                    }, indent=4) + "\n").encode("utf-8")
                    rt_orig = (json.dumps({
                        "status": "connected",
                        "bridge_dir": str(web.ROOT.resolve()),
                        "vault": str(ws_a.root.resolve()),
                        "launch_id": launch_id,
                        "console_pid": os.getpid(),
                        "custom_marker": "exact-rt-bytes",
                    }, indent=4) + "\n").encode("utf-8")
                    con_orig = (json.dumps({
                        "role": "console",
                        "launch_id": launch_id,
                        "vault": str(ws_a.root.resolve()),
                        "bridge_dir": str(web.ROOT.resolve()),
                        "local_data": str(local_data.resolve()),
                        "pid": os.getpid(),
                        "created": 12345,
                        "executable": sys.executable,
                        "argv": [sys.executable],
                    }, indent=4) + "\n").encode("utf-8")
                    wat_orig = (json.dumps({
                        "role": "watch",
                        "launch_id": launch_id,
                        "vault": str(ws_a.root.resolve()),
                        "bridge_dir": str(web.ROOT.resolve()),
                        "local_data": str(local_data.resolve()),
                        "pid": 999999,
                        "created": 67890,
                        "executable": sys.executable,
                        "argv": [sys.executable],
                    }, indent=4) + "\n").encode("utf-8")
                    kb_path.write_bytes(kb_orig)
                    rt_path.write_bytes(rt_orig)
                    con_path.write_bytes(con_orig)
                    wat_path.write_bytes(wat_orig)

                    saw_mutated_before_fail = []

                    def fail_commit(phase, _rec):
                        if phase == "COMMIT":
                            # Verify files WERE mutated to B before our injected failure fires
                            saw_mutated_before_fail.append(json.loads(kb_path.read_text("utf-8"))["vault_path"])
                            saw_mutated_before_fail.append(json.loads(rt_path.read_text("utf-8"))["vault"])
                            raise RuntimeError("injected mid-COMMIT failure")

                    coord._phase_hook = fail_commit
                    try:
                        r = client.post(
                            "/api/knowledge-base/switch",
                            json={"path": str(ws_b.root), "owner_confirmed": True},
                            headers=manual_headers,
                        )
                        self.assertEqual(202, r.status_code, r.text)
                        res = _poll_switch(client, r.json()["operation_id"])
                        if coord._last_rollback_thread:
                            coord._last_rollback_thread.join(timeout=2.0)
                    finally:
                        coord._phase_hook = None

                    self.assertEqual([str(ws_b.root.resolve()), str(ws_b.root.resolve())], saw_mutated_before_fail)
                    self.assertEqual("failed", res["status"])
                    self.assertEqual("COMMIT", res["failed_phase"])
                    self.assertTrue(res["rolled_back"])
                    self.assertTrue(res["requires_unlock"])
                    self.assertFalse(res["restart_required"])
                    # Byte-for-byte exact restoration of all 4 files & env & pointers
                    self.assertEqual(kb_orig, kb_path.read_bytes())
                    self.assertEqual(rt_orig, rt_path.read_bytes())
                    self.assertEqual(con_orig, con_path.read_bytes())
                    self.assertEqual(wat_orig, wat_path.read_bytes())
                    self.assertEqual(str(ws_a.root.resolve()), os.environ.get("KNOWLEDGE_BRIDGE_VAULT"))
                    self.assertEqual(ws_a.workspace_id, workspace.active_workspace().workspace_id)
                    self.assertIs(mgr_a, web.app.state.protection_control)
                    self.assertEqual(ws_a.workspace_id, update_coord.context.workspace_id)
                    self.assertFalse(coord.in_commit_window())
                    self.assertFalse(update_coord.admission.closed)
                    self.assertIsNone(update_coord.mutation_token.holder())

                    # 6. Rollback-itself failure -> restart_required=True, rolled_back=False, locks released
                    creds2 = mgr_a.unlock_with_passphrase("TestManualPass#2026!")
                    client.cookies.set(web.OWNER_COOKIE, creds2.session_token)
                    manual_headers2 = {"Origin": ORIGIN, "X-Jiedu-CSRF": creds2.csrf_token}

                    def fail_commit_and_rollback(phase, _rec):
                        if phase == "COMMIT":
                            raise RuntimeError("injected commit error")
                        if phase == "ROLLBACK":
                            raise RuntimeError("injected rollback error")

                    coord._phase_hook = fail_commit_and_rollback
                    try:
                        r = client.post(
                            "/api/knowledge-base/switch",
                            json={"path": str(ws_b.root), "owner_confirmed": True},
                            headers=manual_headers2,
                        )
                        self.assertEqual(202, r.status_code)
                        res = _poll_switch(client, r.json()["operation_id"])
                    finally:
                        coord._phase_hook = None
                    self.assertEqual("failed", res["status"])
                    self.assertFalse(res["rolled_back"])
                    self.assertTrue(res["restart_required"])
                    self.assertFalse(coord.in_commit_window())
                    self.assertFalse(update_coord.admission.closed)
                    self.assertIsNone(update_coord.mutation_token.holder())

                    # Restore clean A pointer/config to test RETIRE failure next
                    workspace.switch_runtime_workspace_isolated(ws_a, notify=True)
                    web._apply_workspace_state(web.app, web._build_workspace_state(ws_a, test_mode=True, start_workers=True))
                    update_coord.rebind_context(ws_a)
                    _write_kb_config(local_data, ws_a)
                    # Unlock A again in manual mode
                    creds3 = web.app.state.protection_control.unlock_with_passphrase("TestManualPass#2026!")
                    client.cookies.set(web.OWNER_COOKIE, creds3.session_token)
                    manual_headers3 = {"Origin": ORIGIN, "X-Jiedu-CSRF": creds3.csrf_token}

                    # 7. RETIRE failure: MUST NOT roll back; B stays live, warning recorded, admission open
                    def fail_retire(phase, _rec):
                        if phase == "RETIRE":
                            raise RuntimeError("injected retire warning")

                    coord._phase_hook = fail_retire
                    try:
                        with patch.object(encoder_service, "stop", side_effect=RuntimeError("encoder stuck")):
                            r = client.post(
                                "/api/knowledge-base/switch",
                                json={"path": str(ws_b.root), "owner_confirmed": True},
                                headers=manual_headers3,
                            )
                            self.assertEqual(202, r.status_code)
                            res = _poll_switch(client, r.json()["operation_id"])
                    finally:
                        coord._phase_hook = None
                    self.assertEqual("completed", res["status"])
                    self.assertFalse(res["rolled_back"])
                    self.assertFalse(res["restart_required"])
                    self.assertTrue(any("injected retire warning" in w for w in res["warnings"]))
                    self.assertTrue(any("encoder stuck" in w for w in res["warnings"]))
                    self.assertEqual(ws_b.workspace_id, workspace.active_workspace().workspace_id)
                    self.assertFalse(update_coord.admission.closed)
                    self.assertIsNone(update_coord.mutation_token.holder())
            finally:
                self._cleanup_env(env_patch)


class WorkspaceHotSwitchButlerAndSSETests(_HotSwitchEnvMixin, unittest.TestCase):
    def _start_blocked_butler_job(self, butler):
        started = threading.Event()
        release = threading.Event()
        sid = butler.create_session()["id"]

        def fake_execute(job):
            started.set()
            while not release.is_set():
                if butler.cancel_event and butler.cancel_event.is_set():
                    raise InterruptedError("canceled")
                if butler.stop.is_set():
                    raise InterruptedError("stopped")
                time.sleep(0.01)
            butler._update(job["id"], state="completed", stage="已完成")

        patcher = patch.object(butler, "_execute", side_effect=fake_execute)
        patcher.start()
        submitted = butler.submit(sid, "请分析这份资料")
        assert started.wait(3.0), "butler job did not start"
        return sid, submitted["id"], release, patcher

    def test_butler_on_busy_wait_cancel_abort_and_blocking_task_rejection(self):
        self.assertEqual(10.0, workspace_switch.DEFAULT_TIMEOUTS["butler_wait"])
        with tempfile.TemporaryDirectory(prefix="jiedu-hotswitch-busy-") as tmp:
            base = Path(tmp)
            local_data = base / "local"
            local_data.mkdir()
            ws_a = _make_workspace(base, "ws-a", "A")
            ws_b = _make_workspace(base, "ws-b", "B")
            env_patch = self._enter_app_env(ws_a, local_data)
            try:
                with TestClient(web.app, base_url=ORIGIN, client=("127.0.0.1", 50000)) as client:
                    coord = web._switch_coordinator(web.app)
                    coord._timeouts["butler_wait"] = 0.25
                    coord._timeouts["drain"] = 0.5

                    butler = web.app.state.local_butler
                    sid, jid, release, patcher = self._start_blocked_butler_job(butler)
                    try:
                        # 1. on_busy="abort": rejects immediately with butler_busy, job NOT canceled
                        headers = _device_owner_headers(client)
                        r = client.post(
                            "/api/knowledge-base/switch",
                            json={"path": str(ws_b.root), "owner_confirmed": True, "on_busy": "abort"},
                            headers=headers,
                        )
                        self.assertEqual(202, r.status_code)
                        res = _poll_switch(client, r.json()["operation_id"])
                        self.assertEqual("failed", res["status"])
                        self.assertEqual("butler_busy", res["error_code"])
                        self.assertIsNotNone(res["busy_butler"])
                        self.assertEqual(jid, res["busy_butler"]["running_job_id"])
                        self.assertEqual(sid, res["busy_butler"]["session_id"])
                        self.assertTrue(res["busy_butler"]["can_cancel"])
                        self.assertIsNotNone(butler.active_jobs_summary())  # job untouched

                        # 2. on_busy="wait" timeout: returns butler_busy_timeout + structured busy_butler
                        r = client.post(
                            "/api/knowledge-base/switch",
                            json={"path": str(ws_b.root), "owner_confirmed": True, "on_busy": "wait"},
                            headers=_device_owner_headers(client),
                        )
                        res = _poll_switch(client, r.json()["operation_id"])
                        self.assertEqual("failed", res["status"])
                        self.assertEqual("butler_busy_timeout", res["error_code"])
                        self.assertTrue(res["rolled_back"])
                        bb = res["busy_butler"]
                        for key in ("active_count", "running_job_id", "session_id", "state", "stage", "waited_seconds", "can_cancel"):
                            self.assertIn(key, bb)
                        self.assertGreaterEqual(bb["waited_seconds"], 0.2)
                        self.assertTrue(bb["can_cancel"])
                        self.assertFalse(web.app.state.update_coordinator.admission.closed)
                        self.assertIsNotNone(butler.active_jobs_summary())  # still not auto-canceled!

                        # 3. on_busy="cancel": cancels active butler job and completes switch to B
                        coord._timeouts["drain"] = 3.0
                        coord._timeouts["butler_wait"] = 3.0
                        r = client.post(
                            "/api/knowledge-base/switch",
                            json={"path": str(ws_b.root), "owner_confirmed": True, "on_busy": "cancel"},
                            headers=_device_owner_headers(client),
                        )
                        res = _poll_switch(client, r.json()["operation_id"])
                        self.assertEqual("completed", res["status"], res)
                        self.assertEqual(ws_b.workspace_id, workspace.active_workspace().workspace_id)
                    finally:
                        release.set()
                        patcher.stop()

                    # 4. on_busy="wait" succeeds when butler finishes within wait budget
                    butler_b = web.app.state.local_butler
                    _sid_b, _jid_b, release_b, patcher_b = self._start_blocked_butler_job(butler_b)
                    try:
                        def release_soon():
                            time.sleep(0.15)
                            release_b.set()

                        threading.Thread(target=release_soon, daemon=True).start()
                        r = client.post(
                            "/api/knowledge-base/switch",
                            json={"path": str(ws_a.root), "owner_confirmed": True, "on_busy": "wait"},
                            headers=_device_owner_headers(client),
                        )
                        res = _poll_switch(client, r.json()["operation_id"])
                        self.assertEqual("completed", res["status"], res)
                        self.assertEqual(ws_a.workspace_id, workspace.active_workspace().workspace_id)
                    finally:
                        release_b.set()
                        patcher_b.stop()

                    # 5. Non-butler blocking tasks (knowledge_object_jobs, workspace_vector, write.lock) rejected & NEVER canceled
                    jobs = web.app.state.knowledge_object_jobs
                    cancel_evt = threading.Event()
                    with jobs._lock:
                        jobs._cancel["fake-import-job"] = cancel_evt
                    try:
                        r = client.post(
                            "/api/knowledge-base/switch",
                            json={"path": str(ws_b.root), "owner_confirmed": True, "on_busy": "cancel"},
                            headers=_device_owner_headers(client),
                        )
                        res = _poll_switch(client, r.json()["operation_id"])
                        self.assertEqual("failed", res["status"])
                        self.assertEqual("workspace_busy", res["error_code"])
                        self.assertTrue(any(b["kind"] == "knowledge_object_jobs" for b in res["blocking_tasks"]))
                        self.assertFalse(cancel_evt.is_set())  # MUST NOT cancel import jobs!
                    finally:
                        with jobs._lock:
                            jobs._cancel.pop("fake-import-job", None)

                    # Blocking workspace_vector active thread
                    blocker = threading.Event()
                    t = threading.Thread(target=blocker.wait, args=(5.0,), daemon=True)
                    t.start()
                    key = (ws_a.workspace_id, str(ws_a.root.resolve()))
                    with workspace_vector._TASK_LOCK:
                        workspace_vector._ACTIVE[key] = {"task_id": "t1", "_thread": t}
                    try:
                        r = client.post(
                            "/api/knowledge-base/switch",
                            json={"path": str(ws_b.root), "owner_confirmed": True},
                            headers=_device_owner_headers(client),
                        )
                        res = _poll_switch(client, r.json()["operation_id"])
                        self.assertEqual("failed", res["status"])
                        self.assertEqual("workspace_busy", res["error_code"])
                        self.assertTrue(any(b["kind"] == "workspace_vector" for b in res["blocking_tasks"]))
                    finally:
                        blocker.set()
                        t.join(timeout=2.0)
                        with workspace_vector._TASK_LOCK:
                            workspace_vector._ACTIVE.pop(key, None)

                    # Blocking formal write.lock
                    lock_path = ws_a.index_root("formal") / "write.lock"
                    lock_path.parent.mkdir(parents=True, exist_ok=True)
                    with FileLock(str(lock_path), timeout=2):
                        r = client.post(
                            "/api/knowledge-base/switch",
                            json={"path": str(ws_b.root), "owner_confirmed": True},
                            headers=_device_owner_headers(client),
                        )
                        res = _poll_switch(client, r.json()["operation_id"])
                        self.assertEqual("failed", res["status"])
                        self.assertEqual("workspace_busy", res["error_code"])
                        self.assertTrue(any(b["kind"] == "write_lock" for b in res["blocking_tasks"]))
            finally:
                self._cleanup_env(env_patch)

    def test_active_sse_stream_terminated_by_generation_cutoff_in_drain(self):
        with tempfile.TemporaryDirectory(prefix="jiedu-hotswitch-sse-") as tmp:
            base = Path(tmp)
            local_data = base / "local"
            local_data.mkdir()
            ws_a = _make_workspace(base, "ws-a", "A")
            ws_b = _make_workspace(base, "ws-b", "B")
            env_patch = self._enter_app_env(ws_a, local_data)
            try:
                with TestClient(web.app, base_url=ORIGIN, client=("127.0.0.1", 50000)) as client:
                    headers = _device_owner_headers(client)
                    cookie_val = client.cookies.get(web.OWNER_COOKIE)
                    sse_connected = threading.Event()
                    sse_chunks: list[str] = []
                    sse_error: list[BaseException] = []

                    def consume_sse():
                        import asyncio

                        async def _run():
                            disconnect_evt = asyncio.Event()
                            scope = {
                                "type": "http",
                                "asgi": {"version": "3.0"},
                                "http_version": "1.1",
                                "method": "GET",
                                "scheme": "http",
                                "path": "/api/butler/events",
                                "raw_path": b"/api/butler/events",
                                "query_string": b"",
                                "headers": [
                                    (b"host", b"127.0.0.1:8765"),
                                    (b"cookie", f"{web.OWNER_COOKIE}={cookie_val}".encode("ascii")),
                                ],
                                "client": ("127.0.0.1", 50001),
                                "server": ("127.0.0.1", 8765),
                            }

                            async def receive():
                                try:
                                    await asyncio.wait_for(disconnect_evt.wait(), timeout=15.0)
                                except asyncio.TimeoutError:
                                    pass
                                return {"type": "http.disconnect"}

                            async def send(message):
                                if message.get("type") == "http.response.body":
                                    text = (message.get("body") or b"").decode("utf-8", "replace")
                                    if text:
                                        sse_chunks.append(text)
                                        if "event: snapshot" in text:
                                            sse_connected.set()
                                    if not message.get("more_body", False):
                                        disconnect_evt.set()

                            await web.app(scope, receive, send)

                        try:
                            asyncio.run(_run())
                        except BaseException as exc:
                            sse_error.append(exc)

                    sse_thread = threading.Thread(target=consume_sse, daemon=True)
                    sse_thread.start()
                    self.assertTrue(sse_connected.wait(3.0), f"SSE did not connect: {sse_error}")
                    # Wait until stream_events enters wait() and _SSE_ACTIVE == 1
                    deadline = time.monotonic() + 2.0
                    while routes_butler.active_sse_count() < 1 and time.monotonic() < deadline:
                        time.sleep(0.01)
                    self.assertGreaterEqual(routes_butler.active_sse_count(), 1)

                    t0 = time.monotonic()
                    r = client.post(
                        "/api/knowledge-base/switch",
                        json={"path": str(ws_b.root), "owner_confirmed": True},
                        headers=headers,
                    )
                    self.assertEqual(202, r.status_code)
                    done = _poll_switch(client, r.json()["operation_id"])
                    elapsed = time.monotonic() - t0
                    sse_thread.join(timeout=3.0)

                    self.assertEqual("completed", done["status"], done)
                    self.assertFalse(sse_thread.is_alive())
                    self.assertFalse(sse_error)
                    self.assertLess(elapsed, 4.0)  # Immediately woken; did NOT wait 10s!
                    self.assertEqual(0, routes_butler.active_sse_count())
                    self.assertTrue(any("event: workspace_switching" in chunk for chunk in sse_chunks), sse_chunks)
            finally:
                self._cleanup_env(env_patch)


class WorkspaceHotSwitchSecurityAndContractTests(_HotSwitchEnvMixin, unittest.TestCase):
    def test_commit_503_guard_and_status_security_and_manual_b_cookie_invalidation(self):
        with tempfile.TemporaryDirectory(prefix="jiedu-hotswitch-sec-") as tmp:
            base = Path(tmp)
            local_data = base / "local"
            local_data.mkdir()
            ws_a = _make_workspace(base, "ws-a", "A")
            ws_b = _make_workspace(base, "ws-b", "B")
            # Pre-configure ws_b in manual-lock mode (storage_enabled=True, device_mode=False)
            with workspace.workspace_override(ws_b), workspace.local_data_override(local_data):
                from knowledge_bridge.protection_control import ProtectionLifecycleManager
                mgr_b = ProtectionLifecycleManager(
                    ws_b,
                    settings_path=local_data / "protection-control.json",
                    minimum_auto_lock_seconds=1,
                    device_mode=True,
                )
                _, creds_b = mgr_b.enable_new_storage("ManualBPass#2026!")
                mgr_b.close()

            env_patch = self._enter_app_env(ws_a, local_data)
            try:
                with TestClient(web.app, base_url=ORIGIN, client=("127.0.0.1", 50000)) as client:
                    headers_a = _device_owner_headers(client)
                    coord = web._switch_coordinator(web.app)
                    coord._timeouts["commit"] = 5.0
                    entered_commit = threading.Event()
                    release_commit = threading.Event()

                    def hold_commit(phase, _rec):
                        if phase == "COMMIT":
                            entered_commit.set()
                            release_commit.wait(5.0)

                    coord._phase_hook = hold_commit
                    try:
                        r = client.post(
                            "/api/knowledge-base/switch",
                            json={"path": str(ws_b.root), "owner_confirmed": True},
                            headers=headers_a,
                        )
                        self.assertEqual(202, r.status_code, r.text)
                        op_id = r.json()["operation_id"]
                        self.assertTrue(entered_commit.wait(5.0))

                        # During COMMIT window: /api/protection/status & /api/software-update return 503!
                        prot_503 = client.get("/api/protection/status")
                        self.assertEqual(503, prot_503.status_code)
                        self.assertEqual("workspace_switching", prot_503.json()["error"])
                        self.assertEqual("1", prot_503.headers.get("retry-after"))

                        upd_503 = client.get("/api/software-update")
                        self.assertEqual(503, upd_503.status_code)
                        self.assertEqual("workspace_switching", upd_503.json()["error"])

                        post_503 = client.post(
                            "/api/knowledge-base/switch",
                            json={"path": str(ws_a.root), "owner_confirmed": True},
                            headers=headers_a,
                        )
                        self.assertEqual(503, post_503.status_code)

                        # /api/health and GET /api/knowledge-base/switch/{op_id} remain 200!
                        self.assertEqual(200, client.get("/api/health").status_code)
                        st_ok = client.get(f"/api/knowledge-base/switch/{op_id}")
                        self.assertEqual(200, st_ok.status_code)
                        self.assertEqual("COMMIT", st_ok.json()["phase"])
                        self.assertIn("no-store", st_ok.headers.get("cache-control", ""))

                        # Same-origin Origin header allowed on GET without Content-Type
                        st_same = client.get(
                            f"/api/knowledge-base/switch/{op_id}",
                            headers={"Origin": ORIGIN},
                        )
                        self.assertEqual(200, st_same.status_code)

                        # Cross-origin Origin header rejected (403)
                        st_evil = client.get(
                            f"/api/knowledge-base/switch/{op_id}",
                            headers={"Origin": "http://evil.example"},
                        )
                        self.assertEqual(403, st_evil.status_code)

                        # Forwarded header rejected (403)
                        st_fwd = client.get(
                            f"/api/knowledge-base/switch/{op_id}",
                            headers={"X-Forwarded-For": "10.0.0.1"},
                        )
                        self.assertEqual(403, st_fwd.status_code)

                        # Non-loopback peer rejected (403)
                        remote_client = TestClient(web.app, base_url=ORIGIN, client=("192.168.1.99", 50000))
                        self.assertEqual(403, remote_client.get(f"/api/knowledge-base/switch/{op_id}").status_code)

                        # Unknown operation_id returns 404 with no-store
                        st_404 = client.get(f"/api/knowledge-base/switch/{'0' * 32}")
                        self.assertEqual(404, st_404.status_code)
                        self.assertIn("no-store", st_404.headers.get("cache-control", ""))
                    finally:
                        release_commit.set()
                        coord._phase_hook = None

                    # Switch completed into manual-lock B: old A cookie is now invalid on B,
                    # yet GET /api/knowledge-base/switch/{op_id} STILL succeeds via capability token!
                    done = _poll_switch(client, op_id)
                    self.assertEqual("completed", done["status"])
                    self.assertTrue(done["requires_unlock"])
                    self.assertEqual(403, client.post("/api/butler/sessions", json={}, headers=headers_a).status_code)
                    still_readable = client.get(f"/api/knowledge-base/switch/{op_id}")
                    self.assertEqual(200, still_readable.status_code)
                    self.assertEqual("completed", still_readable.json()["status"])
            finally:
                self._cleanup_env(env_patch)

    def test_portable_cold_start_same_ws_conflict_connect_frozen_installed_warning_and_reconnect_clients(self):
        with tempfile.TemporaryDirectory(prefix="jiedu-hotswitch-bounds-") as tmp:
            base = Path(tmp)
            local_data = base / "local"
            local_data.mkdir()
            ws_a = _make_workspace(base, "ws-a", "A")
            ws_b = _make_workspace(base, "ws-b", "B")

            # 1. Cold start (uninitialized workspace) -> POST /api/knowledge-base/switch returns 409
            uninit_dir = base / "empty-cold"
            uninit_dir.mkdir()
            cold_env = patch.dict(
                os.environ,
                {
                    "KNOWLEDGE_BRIDGE_LOCAL_DATA": str(local_data.resolve()),
                    "KNOWLEDGE_BRIDGE_VAULT": str(uninit_dir.resolve()),
                    "KNOWLEDGE_BRIDGE_PROTECTION_TEST_MODE": "1",
                },
                clear=False,
            )
            cold_env.start()
            workspace._reset_runtime_for_tests(clear_hooks=False)
            try:
                with TestClient(web.app, base_url=ORIGIN, client=("127.0.0.1", 50000)) as cold_client:
                    r_cold = cold_client.post(
                        "/api/knowledge-base/switch",
                        json={"path": str(ws_a.root), "owner_confirmed": True},
                        headers={"Origin": ORIGIN},
                    )
                    self.assertEqual(409, r_cold.status_code)
                    # Frozen /initialize and /connect still return restart_required
                    init_target = base / "cold-init-ws"
                    r_init = cold_client.post(
                        "/api/knowledge-base/initialize",
                        json={"path": str(init_target), "owner_confirmed": True},
                    )
                    self.assertEqual(200, r_init.status_code)
                    self.assertTrue(r_init.json()["restart_required"])
                    r_conn = cold_client.post(
                        "/api/knowledge-base/connect",
                        json={"path": str(ws_a.root)},
                    )
                    self.assertEqual(200, r_conn.status_code)
                    self.assertTrue(r_conn.json()["restart_required"])
            finally:
                workspace._reset_runtime_for_tests(clear_hooks=False)
                cold_env.stop()

            # 2. Loaded workspace A checks: portable 409, same-ws idempotent, conflict 409,
            #    installed-mode control-dir warning, reconnect_clients, copied-workspace switch
            env_patch = self._enter_app_env(ws_a, local_data)
            try:
                with TestClient(web.app, base_url=ORIGIN, client=("127.0.0.1", 50000)) as client:
                    headers = _device_owner_headers(client)

                    # Owner confirmation required
                    r_unconf = client.post(
                        "/api/knowledge-base/switch",
                        json={"path": str(ws_b.root), "owner_confirmed": False},
                        headers=headers,
                    )
                    self.assertEqual(403, r_unconf.status_code)

                    # Portable mode returns 409
                    with patch("knowledge_bridge.package_layout.component", side_effect=lambda name, root=None: ws_a.root if name == "workspace" else None):
                        r_port = client.post(
                            "/api/knowledge-base/switch",
                            json={"path": str(ws_b.root), "owner_confirmed": True},
                            headers=headers,
                        )
                        self.assertEqual(409, r_port.status_code)

                    # Concurrent mutation_token held (e.g. online update) -> 409
                    lease = web.app.state.update_coordinator.mutation_token.acquire("online_update", "test")
                    try:
                        r_conf = client.post(
                            "/api/knowledge-base/switch",
                            json={"path": str(ws_b.root), "owner_confirmed": True},
                            headers=headers,
                        )
                        self.assertEqual(409, r_conf.status_code)
                    finally:
                        web.app.state.update_coordinator.mutation_token.release(lease)

                    # Same workspace (same workspace_id AND same root) -> idempotent 202 completed
                    r_same = client.post(
                        "/api/knowledge-base/switch",
                        json={"path": str(ws_a.root), "owner_confirmed": True},
                        headers=headers,
                    )
                    self.assertEqual(202, r_same.status_code)
                    self.assertTrue(r_same.json()["same_workspace"])
                    self.assertEqual("completed", r_same.json()["status"])
                    same_done = _poll_switch(client, r_same.json()["operation_id"])
                    self.assertTrue(same_done["same_workspace"])
                    self.assertEqual("skipped_same_workspace", same_done["watch_handoff"])

                    # Pair 2 external MCP clients on A (1 active, 1 revoked)
                    reg_a = web.app.state.client_registry
                    active_cli = reg_a.create("codex_live", "Codex CLI", "codex", "stdio")
                    revoked_cli = reg_a.create("cursor_old", "Cursor Old", "cursor", "stdio")
                    reg_a.revoke(revoked_cli["internal_id"])

                    # Installed mode where control dir lives in A (.jiedu/control-reference.json -> A)
                    fake_pkg = base / "installed" / ".jiedu"
                    fake_pkg.mkdir(parents=True)
                    (fake_pkg / "package.json").write_text(
                        json.dumps({"format_version": 1, "layout": "jiedu-application-v1", "program": "program"}),
                        encoding="utf-8",
                    )
                    with patch.object(workspace_switch, "package_root", return_value=fake_pkg), \
                         patch.object(workspace_switch, "connected_workspace", return_value=ws_a.root.resolve()):
                        r_sw = client.post(
                            "/api/knowledge-base/switch",
                            json={"path": str(ws_b.root), "owner_confirmed": True},
                            headers=headers,
                        )
                        self.assertEqual(202, r_sw.status_code)
                        done = _poll_switch(client, r_sw.json()["operation_id"])

                    self.assertEqual("completed", done["status"])
                    self.assertTrue(any("仍存放程序设置，不能移动或删除" in w for w in done["warnings"]), done["warnings"])
                    # reconnect_clients lists ONLY active client, zero secrets, NOT migrated into B
                    self.assertEqual(["codex_live"], [c["claimed_id"] for c in done["reconnect_clients"]])
                    self.assertNotIn("secret", done["reconnect_clients"][0])
                    self.assertNotIn("secret_verifier", done["reconnect_clients"][0])
                    self.assertEqual([], web.app.state.client_registry.list_clients())

                    # Copied workspace (same workspace_id as B, different root) performs REAL switch
                    ws_b_copy_root = base / "ws-b-copy"
                    shutil.copytree(ws_b.root, ws_b_copy_root)
                    r_copy = client.post(
                        "/api/knowledge-base/switch",
                        json={"path": str(ws_b_copy_root), "owner_confirmed": True},
                        headers=_device_owner_headers(client),
                    )
                    self.assertEqual(202, r_copy.status_code)
                    self.assertFalse(r_copy.json()["same_workspace"])
                    done_copy = _poll_switch(client, r_copy.json()["operation_id"])
                    self.assertEqual("completed", done_copy["status"])
                    self.assertEqual(ws_b_copy_root.resolve(), workspace.active_workspace().root.resolve())

                    # /connect while loaded still returns restart_required (frozen contract)
                    r_conn2 = client.post("/api/knowledge-base/connect", json={"path": str(ws_a.root)})
                    self.assertEqual(200, r_conn2.status_code)
                    self.assertTrue(r_conn2.json()["restart_required"])
            finally:
                self._cleanup_env(env_patch)

    def test_old_external_mcp_client_immediately_rejected_after_hot_switch(self):
        with tempfile.TemporaryDirectory(prefix="jiedu-hotswitch-mcp-") as tmp:
            base = Path(tmp)
            local_data = base / "local"
            local_data.mkdir()
            ws_a = _make_workspace(base, "ws-a", "Secret Alpha Doc")
            ws_b = _make_workspace(base, "ws-b", "Beta Doc")
            env_patch = self._enter_app_env(ws_a, local_data)
            saved_mcp = (
                mcp_server._REGISTRY,
                mcp_server._PERMISSIONS,
                mcp_server._IDENTITY,
                mcp_server._GATE,
                mcp_server._ACCESS_READY,
                mcp_server._ACCESS_WORKSPACE_ID,
                mcp_server._ACCESS_WORKSPACE_ROOT,
                mcp_server._ACCESS_BOUND_REGISTRY,
            )
            try:
                mcp_server._REGISTRY = mcp_server._PERMISSIONS = mcp_server._IDENTITY = mcp_server._GATE = None
                mcp_server._ACCESS_READY = False
                mcp_server._ACCESS_WORKSPACE_ID = None
                mcp_server._ACCESS_WORKSPACE_ROOT = None
                mcp_server._ACCESS_BOUND_REGISTRY = None

                with TestClient(web.app, base_url=ORIGIN, client=("127.0.0.1", 50000)) as client:
                    # Bind MCP to A
                    mcp_server._ensure_access_ready()
                    self.assertTrue(mcp_server._ACCESS_READY)
                    self.assertEqual(ws_a.workspace_id, mcp_server._ACCESS_WORKSPACE_ID)
                    mcp_server.prepare_tool_call("knowledge_search")
                    mcp_server.prepare_tool_call("get_document")

                    # Hot-switch A -> B
                    r = client.post(
                        "/api/knowledge-base/switch",
                        json={"path": str(ws_b.root), "owner_confirmed": True},
                        headers=_device_owner_headers(client),
                    )
                    self.assertEqual(202, r.status_code)
                    self.assertEqual("completed", _poll_switch(client, r.json()["operation_id"])["status"])

                    # 1. In-process check: immediate rejection
                    for tool_name in ("knowledge_search", "get_document"):
                        with self.assertRaisesRegex(PermissionError, "知识库已切换，请重新连接"):
                            mcp_server.prepare_tool_call(tool_name)

                    # 2. Simulate separate external MCP process whose own env still points to A
                    #    while machine-local knowledge-base.json now points to B
                    workspace._reset_runtime_for_tests(clear_hooks=False)
                    with patch.dict(os.environ, {"KNOWLEDGE_BRIDGE_VAULT": str(ws_a.root.resolve())}):
                        for tool_name in ("knowledge_search", "get_document"):
                            with self.assertRaisesRegex(PermissionError, "知识库已切换，请重新连接"):
                                mcp_server.prepare_tool_call(tool_name)
            finally:
                (
                    mcp_server._REGISTRY,
                    mcp_server._PERMISSIONS,
                    mcp_server._IDENTITY,
                    mcp_server._GATE,
                    mcp_server._ACCESS_READY,
                    mcp_server._ACCESS_WORKSPACE_ID,
                    mcp_server._ACCESS_WORKSPACE_ROOT,
                    mcp_server._ACCESS_BOUND_REGISTRY,
                ) = saved_mcp
                self._cleanup_env(env_patch)


class WorkspaceHotSwitchWatcherHandshakeTests(_HotSwitchEnvMixin, unittest.TestCase):
    def _spawn_real_watch(self, local_data: Path, ws: workspace.WorkspaceContext, launch_id: str) -> tuple[subprocess.Popen, int, list[str]]:
        process_runtime.atomic_json(
            local_data / "runtime" / "runtime-profile.json",
            {
                "version": 1,
                "python": str(Path(sys.executable).resolve()),
                "model_precision": "fp32",
                "embedding_batch_size": 32,
                "embedding_duty_cycle": 1.0,
            },
        )
        env = os.environ.copy()
        env["KNOWLEDGE_BRIDGE_LOCAL_DATA"] = str(local_data.resolve())
        env["KNOWLEDGE_BRIDGE_VAULT"] = str(ws.root.resolve())
        env["KNOWLEDGE_BRIDGE_PROTECTION_TEST_MODE"] = "1"
        env["KNOWLEDGE_BRIDGE_OFFLINE"] = "1"
        repo_str = str(web.ROOT.resolve())
        # Embeddable Python's ._pth ignores PYTHONPATH and prepends installed program/.
        # Strip installed program/ and prepend source repo inside the isolated child process.
        bootstrap = (
            "import os, sys; "
            f"repo = {repo_str!r}; "
            "sys.path = [p for p in sys.path if os.path.normcase(os.path.abspath(p)) != os.path.normcase(r'D:\\Jiedu\\.jiedu\\program')]; "
            "sys.path.insert(0, repo); "
            "from knowledge_bridge import cli; "
            "sys.argv = ['knowledge_bridge.cli', 'watch', "
            f"'--launch-id', {launch_id!r}, '--vault', {str(ws.root.resolve())!r}, "
            f"'--local-data', {str(local_data.resolve())!r}, '--isolated-test']; "
            "cli.main()"
        )
        canonical_argv = [
            sys.executable,
            "-B",
            "-m",
            "knowledge_bridge.cli",
            "watch",
            "--launch-id",
            launch_id,
            "--vault",
            str(ws.root.resolve()),
            "--local-data",
            str(local_data.resolve()),
            "--isolated-test",
        ]
        proc = subprocess.Popen(
            [sys.executable, "-B", "-c", bootstrap],
            cwd=repo_str,
            env=env,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.PIPE,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        receipt_path = local_data / "runtime" / f"process-watch-{launch_id}.json"
        deadline = time.monotonic() + 15.0
        while time.monotonic() < deadline:
            if proc.poll() is not None:
                _, err = proc.communicate(timeout=5)
                self.fail(f"Real watch exited early rc={proc.returncode}: {err.decode('utf-8', 'replace')}")
            if receipt_path.is_file():
                try:
                    data = json.loads(receipt_path.read_text("utf-8"))
                    watch_pid = data.get("pid")
                    if (
                        data.get("ready") is True
                        and data.get("role") == "watch"
                        and data.get("launch_id") == launch_id
                        and isinstance(watch_pid, int)
                        and not isinstance(watch_pid, bool)
                        and watch_pid > 0
                        and process_runtime.identity(watch_pid) is not None
                    ):
                        return proc, watch_pid, canonical_argv
                except (OSError, ValueError):
                    pass
            time.sleep(0.05)
        proc.terminate()
        proc.wait(timeout=5)
        self.fail("Real watch process did not publish ready receipt within 15s")

    @staticmethod
    def _watch_matches_patch(watch_pid: int, canonical_argv: list[str], *, console_pid: int | None = None, console_argv: list[str] | None = None):
        orig_matches = process_runtime.matches

        def _wrapped(actual, expected, allowed_images):
            if actual and expected and actual.get("pid") == watch_pid and expected.get("pid") == watch_pid:
                if actual.get("argv") == expected.get("argv"):
                    actual = {**actual, "argv": canonical_argv}
                    expected = {**expected, "argv": canonical_argv}
            if (
                console_pid is not None
                and console_argv is not None
                and actual
                and expected
                and actual.get("pid") == console_pid
                and expected.get("pid") == console_pid
            ):
                if actual.get("argv") == expected.get("argv"):
                    actual = {**actual, "argv": console_argv}
                    expected = {**expected, "argv": console_argv}
            return orig_matches(actual, expected, allowed_images)

        return patch.object(bridge_launcher, "matches", side_effect=_wrapped)

    def _stop_watch(
        self,
        proc: subprocess.Popen,
        local_data: Path,
        launch_id: str,
        watch_pid: int | None = None,
    ) -> None:
        if proc.poll() is None:
            try:
                update_quiesce.request_shutdown(
                    local_data, "f" * 32, launch_id, program=web.ROOT.resolve(), roles=("watch",)
                )
                proc.wait(timeout=5)
            except Exception:
                pass
        if proc.poll() is None:
            proc.terminate()
            try:
                proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait(timeout=5)
        if watch_pid is not None and watch_pid != proc.pid:
            ident = process_runtime.identity(watch_pid)
            if ident is not None and any(launch_id in arg for arg in ident.get("argv", ())):
                try:
                    k = process_runtime._kernel()
                    handle = k.OpenProcess(0x1 | 0x100000, False, int(watch_pid))
                    if handle:
                        try:
                            k.TerminateProcess(handle, 0)
                            k.WaitForSingleObject(handle, 5000)
                        finally:
                            k.CloseHandle(handle)
                except Exception:
                    pass

    def test_real_watcher_quiesced_to_committed_and_rename_and_launcher_connected(self):
        with tempfile.TemporaryDirectory(prefix="jiedu-hotswitch-watch-") as tmp:
            base = Path(tmp)
            local_data = base / "local"
            local_data.mkdir()
            ws_a = _make_workspace(base, "ws-watch-a", "Watch A")
            ws_b = _make_workspace(base, "ws-watch-b", "Watch B")
            launch_id = "1234567890abcdef" * 2

            env_patch = self._enter_app_env(
                ws_a, local_data, extra_env={"KNOWLEDGE_BRIDGE_LAUNCH_ID": launch_id}
            )
            watch_proc = None
            watch_pid = None
            try:
                watch_proc, watch_pid, watch_argv = self._spawn_real_watch(local_data, ws_a, launch_id)
                console_argv = [
                    sys.executable, "-B", "-m", "knowledge_bridge.cli", "console",
                    "--launch-id", launch_id, "--vault", str(ws_a.root.resolve()),
                    "--local-data", str(local_data.resolve()), "--isolated-test",
                ]
                with self._watch_matches_patch(watch_pid, watch_argv, console_pid=os.getpid(), console_argv=console_argv):
                    launcher_a = bridge_launcher.Launcher(web.ROOT, ws_a.root, local_data=local_data)
                    watch_rec = launcher_a.active_watcher_receipt(launch_id)
                    self.assertIsNotNone(watch_rec)
                    self.assertEqual(watch_pid, watch_rec["pid"])
                    self.assertEqual(str(web.ROOT.resolve()), watch_rec["bridge_dir"])

                    # Seed realistic bridge-runtime.json and console receipt matching current process
                    console_id = process_runtime.identity(os.getpid())
                    self.assertIsNotNone(console_id)
                    console_rec = {
                        **console_id,
                        "role": "console",
                        "launch_id": launch_id,
                        "ready": True,
                        "vault": str(ws_a.root.resolve()),
                        "bridge_dir": str(web.ROOT.resolve()),
                        "local_data": str(local_data.resolve()),
                    }
                    process_runtime.atomic_json(
                        local_data / "runtime" / f"process-console-{launch_id}.json", console_rec
                    )
                    process_runtime.atomic_json(
                        local_data / "runtime" / "bridge-runtime.json",
                        {
                            "status": "connected",
                            "bridge_dir": str(web.ROOT.resolve()),
                            "vault": str(ws_a.root.resolve()),
                            "launch_id": launch_id,
                            "console_pid": os.getpid(),
                            "watcher_pid": watch_pid,
                            "wrappers": [],
                        },
                    )

                    with TestClient(web.app, base_url=ORIGIN, client=("127.0.0.1", 50000)) as client:
                        r = client.post(
                            "/api/knowledge-base/switch",
                            json={"path": str(ws_b.root), "owner_confirmed": True},
                            headers=_device_owner_headers(client),
                        )
                        self.assertEqual(202, r.status_code, r.text)
                        op_id = r.json()["operation_id"]
                        done = _poll_switch(client, op_id, timeout=20.0)
                        self.assertEqual("completed", done["status"], done)
                        self.assertEqual("committed", done["watch_handoff"])

                        # Verify ack file & updated watch/console/runtime receipts all point to B
                        ack = workspace_switch.read_watch_switch_ack(
                            local_data, op_id, launch_id, bridge_dir=web.ROOT.resolve()
                        )
                        self.assertIsNotNone(ack)
                        self.assertEqual("committed", ack["state"])
                        self.assertEqual(str(ws_b.root.resolve()), ack["vault"])
                        self.assertEqual(watch_pid, ack["pid"])
                        self.assertFalse(workspace_switch.watch_switch_command_path(local_data).exists())

                        # Windows real handle release: rename A WHILE watch subprocess is STILL ALIVE!
                        renamed_a = base / "ws-watch-a-renamed-live"
                        os.rename(ws_a.root, renamed_a)
                        self.assertTrue(renamed_a.is_dir())
                        self.assertIsNone(watch_proc.poll())  # Watch is still alive, now watching B!

                        # Fresh Launcher(ROOT) (as on desktop icon re-click) observes status == "connected"!
                        health_payload = client.get("/api/health").json()
                        saved_vault_env = os.environ.pop("KNOWLEDGE_BRIDGE_VAULT", None)
                        try:
                            fresh_launcher = bridge_launcher.Launcher(web.ROOT, local_data=local_data)
                            self.assertEqual(ws_b.root.resolve(), fresh_launcher.vault)
                            with patch.object(fresh_launcher, "health", return_value=health_payload):
                                observed = fresh_launcher._observe(fresh_launcher.load())
                            self.assertEqual("connected", observed["status"], observed)
                            self.assertTrue(observed["watcher_alive"])
                            self.assertTrue(observed["console_alive"])
                            self.assertTrue(observed["health_owned"])
                            self.assertEqual(str(ws_b.root.resolve()), observed["vault"])
                            self.assertEqual(watch_pid, observed["watcher_pid"])
                        finally:
                            if saved_vault_env is not None:
                                os.environ["KNOWLEDGE_BRIDGE_VAULT"] = saved_vault_env
            finally:
                if watch_proc is not None:
                    self._stop_watch(watch_proc, local_data, launch_id, watch_pid=watch_pid)
                self._cleanup_env(env_patch)

    def test_real_watcher_quiesced_to_resumed_on_commit_rollback(self):
        with tempfile.TemporaryDirectory(prefix="jiedu-hotswitch-watch-rb-") as tmp:
            base = Path(tmp)
            local_data = base / "local"
            local_data.mkdir()
            ws_a = _make_workspace(base, "ws-watch-ra", "Watch RA")
            ws_b = _make_workspace(base, "ws-watch-rb", "Watch RB")
            launch_id = "abcdef1234567890" * 2

            env_patch = self._enter_app_env(
                ws_a, local_data, extra_env={"KNOWLEDGE_BRIDGE_LAUNCH_ID": launch_id}
            )
            watch_proc = None
            watch_pid = None
            try:
                watch_proc, watch_pid, watch_argv = self._spawn_real_watch(local_data, ws_a, launch_id)
                with self._watch_matches_patch(watch_pid, watch_argv):
                    with TestClient(web.app, base_url=ORIGIN, client=("127.0.0.1", 50000)) as client:
                        coord = web._switch_coordinator(web.app)

                        def fail_in_commit(phase, _rec):
                            if phase == "COMMIT":
                                raise RuntimeError("abort commit to test watch resume")

                        coord._phase_hook = fail_in_commit
                        try:
                            r = client.post(
                                "/api/knowledge-base/switch",
                                json={"path": str(ws_b.root), "owner_confirmed": True},
                                headers=_device_owner_headers(client),
                            )
                            self.assertEqual(202, r.status_code)
                            op_id = r.json()["operation_id"]
                            done = _poll_switch(client, op_id, timeout=20.0)
                        finally:
                            coord._phase_hook = None

                        self.assertEqual("failed", done["status"])
                        self.assertTrue(done["rolled_back"])
                        self.assertEqual("resumed", done["watch_handoff"])
                        ack = workspace_switch.read_watch_switch_ack(
                            local_data, op_id, launch_id, bridge_dir=web.ROOT.resolve()
                        )
                        self.assertIsNotNone(ack)
                        self.assertEqual("resumed", ack["state"])
                        self.assertEqual(str(ws_a.root.resolve()), ack["vault"])
                        # Watch receipt still points back to A and watch is still alive
                        watch_rec = json.loads((local_data / "runtime" / f"process-watch-{launch_id}.json").read_text("utf-8"))
                        self.assertEqual(str(ws_a.root.resolve()), watch_rec["vault"])
                        self.assertIsNone(watch_proc.poll())
            finally:
                if watch_proc is not None:
                    self._stop_watch(watch_proc, local_data, launch_id, watch_pid=watch_pid)
                self._cleanup_env(env_patch)

    def test_watcher_auto_resumes_when_quiesce_command_expires(self):
        with tempfile.TemporaryDirectory(prefix="jiedu-hotswitch-watch-exp-") as tmp:
            base = Path(tmp)
            local_data = base / "local"
            local_data.mkdir()
            ws_a = _make_workspace(base, "ws-exp-a", "Exp A")
            ws_b = _make_workspace(base, "ws-exp-b", "Exp B")
            launch_id = "9988776655443322" * 2
            op_id = "1122334455667788" * 2

            env_patch = self._enter_app_env(
                ws_a, local_data, extra_env={"KNOWLEDGE_BRIDGE_LAUNCH_ID": launch_id}
            )
            stop_evt = threading.Event()
            try:
                t = threading.Thread(target=watcher.run, args=(stop_evt,), daemon=True)
                t.start()
                receipt_path = local_data / "runtime" / f"process-watch-{launch_id}.json"
                deadline = time.monotonic() + 5.0
                while not receipt_path.is_file() and time.monotonic() < deadline:
                    time.sleep(0.05)
                self.assertTrue(receipt_path.is_file())

                # Send quiesce command with 1.0s TTL and never send commit -> watcher must auto-resume!
                workspace_switch.write_watch_switch_command(
                    local_data,
                    operation_id=op_id,
                    launch_id=launch_id,
                    bridge_dir=web.ROOT.resolve(),
                    action="quiesce",
                    from_vault=ws_a.root,
                    to_vault=ws_b.root,
                    to_workspace_id=ws_b.workspace_id,
                    ttl_seconds=1.0,
                )
                saw_quiesced = False
                saw_resumed = False
                deadline = time.monotonic() + 5.0
                while time.monotonic() < deadline:
                    ack = workspace_switch.read_watch_switch_ack(
                        local_data, op_id, launch_id, bridge_dir=web.ROOT.resolve()
                    )
                    if ack:
                        if ack["state"] == "quiesced":
                            saw_quiesced = True
                        elif ack["state"] == "resumed":
                            saw_resumed = True
                            break
                    time.sleep(0.05)
                self.assertTrue(saw_quiesced)
                self.assertTrue(saw_resumed)
            finally:
                stop_evt.set()
                t.join(timeout=5.0)
                self._cleanup_env(env_patch)

    def test_update_process_receipt_vault_preserves_birth_identity_for_matches(self):
        with tempfile.TemporaryDirectory(prefix="jiedu-receipt-vault-") as tmp:
            base = Path(tmp)
            local_data = base / "local"
            local_data.mkdir()
            ws_a = _make_workspace(base, "ws-a", "A")
            ws_b = _make_workspace(base, "ws-b", "B")
            launch_id = "0123456789abcdef" * 2
            exe = os.path.normcase(os.path.realpath(sys.executable))
            argv = [
                sys.executable, "-B", "-m", "knowledge_bridge.cli", "console",
                "--launch-id", launch_id, "--vault", str(ws_a.root.resolve()),
                "--local-data", str(local_data.resolve()),
            ]
            actual = {"pid": os.getpid(), "created": 987654321, "executable": exe, "argv": argv}
            receipt = {
                **actual,
                "role": "console",
                "launch_id": launch_id,
                "ready": True,
                "vault": str(ws_a.root.resolve()),
                "bridge_dir": str(web.ROOT.resolve()),
                "local_data": str(local_data.resolve()),
            }
            process_runtime.atomic_json(
                local_data / "runtime" / f"process-console-{launch_id}.json", receipt
            )
            updated = process_runtime.update_process_receipt_vault(
                local_data, "console", launch_id, ws_b.root, bridge_dir=web.ROOT.resolve()
            )
            self.assertIsNotNone(updated)
            self.assertEqual(str(ws_b.root.resolve()), updated["vault"])
            self.assertEqual(argv, updated["argv"])
            self.assertTrue(process_runtime.matches(actual, updated, {exe}))
            # Wrong bridge_dir or tampered created timestamp rejected
            self.assertIsNone(
                process_runtime.update_process_receipt_vault(
                    local_data, "console", launch_id, ws_b.root, bridge_dir=base / "other-program"
                )
            )
            self.assertFalse(process_runtime.matches({**actual, "created": 1}, updated, {exe}))


class WorkspaceHotSwitchAuditRegressionTests(_HotSwitchEnvMixin, unittest.TestCase):
    """WO-006b Batch 2 Section 7 zero-trust audit regression tests (4 mandatory groups + P1/P2 checks)."""

    def _start_blocked_butler_job_helper(self, butler):
        started = threading.Event()
        release = threading.Event()
        sid = butler.create_session()["id"]

        def fake_execute(job):
            started.set()
            while not release.is_set():
                if butler.cancel_event and butler.cancel_event.is_set():
                    raise InterruptedError("canceled")
                if butler.stop.is_set():
                    raise InterruptedError("stopped")
                time.sleep(0.01)
            butler._update(job["id"], state="completed", stage="已完成")

        patcher = patch.object(butler, "_execute", side_effect=fake_execute)
        patcher.start()
        return sid, started, release, patcher

    # Regression Group 1 (P0-1): failure in formerly pre-try setup of _execute_switch & worker.start() failure
    def test_p0_1_execute_switch_early_setup_error_and_worker_start_error_release_token(self):
        with tempfile.TemporaryDirectory(prefix="jiedu-hotswitch-p01-") as tmp:
            base = Path(tmp)
            local_data = base / "local"
            local_data.mkdir()
            ws_a = _make_workspace(base, "ws-p01-a", "A")
            ws_b = _make_workspace(base, "ws-p01-b", "B")
            env_patch = self._enter_app_env(ws_a, local_data)
            try:
                with TestClient(web.app, base_url=ORIGIN, client=("127.0.0.1", 50000)) as client:
                    coord = web._switch_coordinator(web.app)
                    update_coord = web.app.state.update_coordinator

                    # 1a. Inject error in workspace.local_path() specifically inside the switch worker thread
                    orig_local_path = workspace.local_path

                    def flaky_local_path(*args, **kwargs):
                        if threading.current_thread().name.startswith("workspace-switch-"):
                            raise RuntimeError("injected early local_path failure")
                        return orig_local_path(*args, **kwargs)

                    with patch.object(workspace, "local_path", side_effect=flaky_local_path):
                        r = client.post(
                            "/api/knowledge-base/switch",
                            json={"path": str(ws_b.root), "owner_confirmed": True},
                            headers=_device_owner_headers(client),
                        )
                        self.assertEqual(202, r.status_code, r.text)
                        op_id = r.json()["operation_id"]
                        res = _poll_switch(client, op_id)

                    self.assertEqual("failed", res["status"], res)
                    self.assertEqual("IDLE", res["phase"])
                    self.assertTrue(res["rolled_back"])
                    self.assertIn("injected early local_path failure", res["error"] or "")

                    # Wait briefly for worker thread finally block to exit cleanly
                    deadline = time.monotonic() + 2.0
                    while coord._active_thread is not None and time.monotonic() < deadline:
                        time.sleep(0.01)
                    self.assertIsNone(update_coord.mutation_token.holder())
                    self.assertIsNone(coord._active_thread)

                    # 1b. Inject worker.start() failure in start_switch() -> token & _active_thread cleaned, no stuck running op
                    with patch.object(threading.Thread, "start", side_effect=RuntimeError("thread spawn failed")):
                        with self.assertRaisesRegex(RuntimeError, "thread spawn failed"):
                            coord.start_switch(str(ws_b.root))
                    self.assertIsNone(update_coord.mutation_token.holder())
                    self.assertIsNone(coord._active_thread)
                    with coord._lock:
                        self.assertFalse(
                            any(rec.get("status") == "running" for rec in coord._history.values())
                        )

                    # 1c. Subsequent real switch succeeds immediately (no permanently leaked lock)
                    r2 = client.post(
                        "/api/knowledge-base/switch",
                        json={"path": str(ws_b.root), "owner_confirmed": True},
                        headers=_device_owner_headers(client),
                    )
                    self.assertEqual(202, r2.status_code, r2.text)
                    res2 = _poll_switch(client, r2.json()["operation_id"])
                    self.assertEqual("completed", res2["status"], res2)
                    self.assertEqual(ws_b.workspace_id, workspace.active_workspace().workspace_id)
            finally:
                self._cleanup_env(env_patch)

    # Regression Group 2 (P0-2 + P1-1): Watcher transient PermissionError during quiesced never erroneously resumes A
    def test_p0_2_watcher_transient_permission_error_during_quiesce_still_commits_to_b(self):
        with tempfile.TemporaryDirectory(prefix="jiedu-hotswitch-p02-perm-") as tmp:
            base = Path(tmp)
            local_data = base / "local"
            local_data.mkdir()
            ws_a = _make_workspace(base, "ws-perm-a", "Perm A")
            ws_b = _make_workspace(base, "ws-perm-b", "Perm B")
            launch_id = "2233445566778899" * 2
            op_id = "aa11bb22cc33dd44" * 2

            env_patch = self._enter_app_env(
                ws_a, local_data, extra_env={"KNOWLEDGE_BRIDGE_LAUNCH_ID": launch_id}
            )
            stop_evt = threading.Event()
            orig_read_cmd = workspace_switch.read_watch_switch_command
            inject_faults = threading.Event()
            faults_seen = {"perm": 0, "none": 0}
            faults_done = threading.Event()

            def flaky_read_cmd(ld, lid, *, bridge_dir=None):
                if inject_faults.is_set():
                    if faults_seen["perm"] < 3:
                        faults_seen["perm"] += 1
                        err = PermissionError(13, "Sharing violation")
                        err.winerror = 5
                        raise err
                    if faults_seen["none"] < 3:
                        faults_seen["none"] += 1
                        if faults_seen["none"] >= 3:
                            faults_done.set()
                        return None
                return orig_read_cmd(ld, lid, bridge_dir=bridge_dir)

            ack_states_seen: list[str] = []
            orig_write_ack = workspace_switch.write_watch_switch_ack

            def traced_write_ack(ld, command, *, state, vault, error=None):
                ack_states_seen.append(state)
                return orig_write_ack(ld, command, state=state, vault=vault, error=error)

            try:
                with patch.object(workspace_switch, "read_watch_switch_command", side_effect=flaky_read_cmd), \
                     patch.object(workspace_switch, "write_watch_switch_ack", side_effect=traced_write_ack):
                    t = threading.Thread(target=watcher.run, args=(stop_evt,), daemon=True)
                    t.start()
                    receipt_path = local_data / "runtime" / f"process-watch-{launch_id}.json"
                    deadline = time.monotonic() + 5.0
                    while not receipt_path.is_file() and time.monotonic() < deadline:
                        time.sleep(0.05)
                    self.assertTrue(receipt_path.is_file())

                    workspace_switch.write_watch_switch_command(
                        local_data,
                        operation_id=op_id,
                        launch_id=launch_id,
                        bridge_dir=web.ROOT.resolve(),
                        action="quiesce",
                        from_vault=ws_a.root,
                        to_vault=ws_b.root,
                        to_workspace_id=ws_b.workspace_id,
                        ttl_seconds=30.0,
                    )
                    deadline = time.monotonic() + 5.0
                    while "quiesced" not in ack_states_seen and time.monotonic() < deadline:
                        time.sleep(0.03)
                    self.assertIn("quiesced", ack_states_seen)

                    # Inject 3 direct PermissionErrors + 3 swallowed-None returns while quiesced
                    inject_faults.set()
                    self.assertTrue(faults_done.wait(5.0), f"faults_seen={faults_seen}")
                    time.sleep(0.15)
                    self.assertNotIn("resumed", ack_states_seen)
                    self.assertNotIn("failed", ack_states_seen)

                    # Now send commit -> watcher must transition cleanly to B!
                    workspace_switch.write_watch_switch_command(
                        local_data,
                        operation_id=op_id,
                        launch_id=launch_id,
                        bridge_dir=web.ROOT.resolve(),
                        action="commit",
                        from_vault=ws_a.root,
                        to_vault=ws_b.root,
                        to_workspace_id=ws_b.workspace_id,
                        ttl_seconds=30.0,
                    )
                    deadline = time.monotonic() + 5.0
                    while "committed" not in ack_states_seen and time.monotonic() < deadline:
                        time.sleep(0.03)
                    self.assertIn("committed", ack_states_seen)
                    self.assertNotIn("resumed", ack_states_seen)
                    ack = workspace_switch.read_watch_switch_ack(
                        local_data, op_id, launch_id, bridge_dir=web.ROOT.resolve()
                    )
                    self.assertEqual("committed", ack["state"])
                    self.assertEqual(str(ws_b.root.resolve()), ack["vault"])
                    self.assertEqual(ws_b.workspace_id, workspace.active_workspace().workspace_id)
            finally:
                stop_evt.set()
                t.join(timeout=5.0)
                self._cleanup_env(env_patch)

        # Also verify atomic_json & _atomic_bytes retry on Windows WinError 5/32 and clean up .tmp on error
        with tempfile.TemporaryDirectory(prefix="jiedu-atomic-retry-") as tmp:
            p_json = Path(tmp) / "a.json"
            p_bytes = Path(tmp) / "b.bin"
            orig_replace = os.replace
            calls = {"n": 0}

            def flaky_replace(src, dst):
                calls["n"] += 1
                if calls["n"] <= 2:
                    err = PermissionError(13, "sharing violation")
                    err.winerror = 32
                    raise err
                return orig_replace(src, dst)

            with patch.object(os, "replace", side_effect=flaky_replace):
                process_runtime.atomic_json(p_json, {"ok": True})
            self.assertEqual({"ok": True}, json.loads(p_json.read_text("utf-8")))
            self.assertEqual([], list(Path(tmp).glob("*.tmp")))

            calls["n"] = 0
            with patch.object(os, "replace", side_effect=flaky_replace):
                workspace_switch._atomic_bytes(p_bytes, b"hello")
            self.assertEqual(b"hello", p_bytes.read_bytes())
            self.assertEqual([], list(Path(tmp).glob("*.tmp")))

    # Regression Group 3 (P0-2): Slow encoder_service.stop exhausting retire budget still lets Watcher commit to B
    def test_p0_2_slow_encoder_stop_exhausting_retire_budget_still_commits_watcher(self):
        with tempfile.TemporaryDirectory(prefix="jiedu-hotswitch-p02-retire-") as tmp:
            base = Path(tmp)
            local_data = base / "local"
            local_data.mkdir()
            ws_a = _make_workspace(base, "ws-slow-a", "Slow A")
            ws_b = _make_workspace(base, "ws-slow-b", "Slow B")
            launch_id = "5566778899aabbcc" * 2

            env_patch = self._enter_app_env(
                ws_a, local_data, extra_env={"KNOWLEDGE_BRIDGE_LAUNCH_ID": launch_id}
            )
            helper = WorkspaceHotSwitchWatcherHandshakeTests()
            watch_proc = None
            watch_pid = None
            try:
                watch_proc, watch_pid, watch_argv = helper._spawn_real_watch(local_data, ws_a, launch_id)
                with helper._watch_matches_patch(watch_pid, watch_argv):
                    with TestClient(web.app, base_url=ORIGIN, client=("127.0.0.1", 50000)) as client:
                        coord = web._switch_coordinator(web.app)
                        coord._timeouts["retire"] = 0.25
                        saw_commit_before_encoder_finished: list[str] = []

                        def slow_encoder_stop(state_dir, wait_timeout=10.0):
                            # Check that action="commit" was ALREADY written before encoder stop runs!
                            cmd = workspace_switch.read_watch_switch_command(
                                local_data, launch_id, bridge_dir=web.ROOT.resolve()
                            )
                            if cmd:
                                saw_commit_before_encoder_finished.append(str(cmd.get("action")))
                            # Sleep past the entire 0.25s retire budget!
                            time.sleep(0.55)
                            return {"stopped": True, "exited": True}

                        with patch.object(encoder_service, "stop", side_effect=slow_encoder_stop):
                            r = client.post(
                                "/api/knowledge-base/switch",
                                json={"path": str(ws_b.root), "owner_confirmed": True},
                                headers=_device_owner_headers(client),
                            )
                            self.assertEqual(202, r.status_code, r.text)
                            op_id = r.json()["operation_id"]
                            done = _poll_switch(client, op_id, timeout=20.0)

                        self.assertEqual(["commit"], saw_commit_before_encoder_finished)
                        self.assertEqual("completed", done["status"], done)
                        self.assertEqual("committed", done["watch_handoff"], done)
                        ack = workspace_switch.read_watch_switch_ack(
                            local_data, op_id, launch_id, bridge_dir=web.ROOT.resolve()
                        )
                        self.assertIsNotNone(ack)
                        self.assertEqual("committed", ack["state"])
                        self.assertEqual(str(ws_b.root.resolve()), ack["vault"])
                        watch_rec = json.loads(
                            (local_data / "runtime" / f"process-watch-{launch_id}.json").read_text("utf-8")
                        )
                        self.assertEqual(str(ws_b.root.resolve()), watch_rec["vault"])
                        self.assertIsNone(watch_proc.poll())
                        # Zero split-brain handle leak: A can be renamed immediately while watch is live on B
                        renamed_a = base / "ws-slow-a-renamed"
                        os.rename(ws_a.root, renamed_a)
                        self.assertTrue(renamed_a.is_dir())
            finally:
                if watch_proc is not None:
                    helper._stop_watch(watch_proc, local_data, launch_id, watch_pid=watch_pid)
                self._cleanup_env(env_patch)

    # Regression Group 4 (P1-2): In-flight request submitting butler job AFTER admission.close()
    def test_p1_2_in_flight_butler_job_submitted_after_admission_close_handled_by_abort_and_cancel(self):
        with tempfile.TemporaryDirectory(prefix="jiedu-hotswitch-p12-") as tmp:
            base = Path(tmp)
            local_data = base / "local"
            local_data.mkdir()
            ws_a = _make_workspace(base, "ws-p12-a", "P12 A")
            ws_b = _make_workspace(base, "ws-p12-b", "P12 B")
            env_patch = self._enter_app_env(ws_a, local_data)
            try:
                with TestClient(web.app, base_url=ORIGIN, client=("127.0.0.1", 50000)) as client:
                    coord = web._switch_coordinator(web.app)
                    update_coord = web.app.state.update_coordinator
                    admission = update_coord.admission
                    coord._timeouts["butler_wait"] = 1.8
                    coord._timeouts["drain"] = 2.5

                    # 4a. on_busy="abort": late butler job submitted AFTER admission.close() -> immediate butler_busy
                    butler_a = web.app.state.local_butler
                    sid_a, started_a, release_a, patcher_a = self._start_blocked_butler_job_helper(butler_a)
                    in_flight_released = threading.Event()
                    try:
                        # Hold an in-flight admission slot BEFORE switch begins
                        self.assertTrue(admission.enter())
                        drain_entered = threading.Event()

                        def on_phase_abort(phase, _rec):
                            if phase == "DRAIN":
                                drain_entered.set()

                        def late_in_flight_ask():
                            try:
                                if drain_entered.wait(5.0):
                                    # Sleep briefly so post_close_details() runs while butler is still idle
                                    time.sleep(0.08)
                                    butler_a.submit(sid_a, "in-flight question after admission.close")
                                    started_a.wait(3.0)
                            finally:
                                admission.leave()
                                in_flight_released.set()

                        coord._phase_hook = on_phase_abort
                        ask_thread = threading.Thread(target=late_in_flight_ask, daemon=True)
                        ask_thread.start()
                        try:
                            t0 = time.monotonic()
                            r = client.post(
                                "/api/knowledge-base/switch",
                                json={"path": str(ws_b.root), "owner_confirmed": True, "on_busy": "abort"},
                                headers=_device_owner_headers(client),
                            )
                            self.assertEqual(202, r.status_code, r.text)
                            res = _poll_switch(client, r.json()["operation_id"])
                            elapsed = time.monotonic() - t0
                        finally:
                            coord._phase_hook = None
                            ask_thread.join(timeout=3.0)
                            self.assertTrue(in_flight_released.is_set())

                        self.assertEqual("failed", res["status"], res)
                        self.assertEqual("DRAIN", res["failed_phase"])
                        self.assertEqual("butler_busy", res["error_code"])  # NOT butler_busy_timeout!
                        self.assertLess(elapsed, 1.0)
                        self.assertIsNotNone(res["busy_butler"])
                        self.assertIsNotNone(butler_a.active_jobs_summary())  # abort did NOT cancel the job
                    finally:
                        release_a.set()
                        patcher_a.stop()
                    # Wait for released job to finish before 4b
                    deadline = time.monotonic() + 2.0
                    while butler_a.active_jobs_summary() is not None and time.monotonic() < deadline:
                        time.sleep(0.02)

                    # 4b. on_busy="cancel": late butler job submitted AFTER admission.close() -> canceled & switch completes!
                    sid_a2, started_a2, release_a2, patcher_a2 = self._start_blocked_butler_job_helper(butler_a)
                    in_flight_released2 = threading.Event()
                    try:
                        self.assertTrue(admission.enter())
                        drain_entered2 = threading.Event()

                        def on_phase_cancel(phase, _rec):
                            if phase == "DRAIN":
                                drain_entered2.set()

                        def late_in_flight_ask_cancel():
                            try:
                                if drain_entered2.wait(5.0):
                                    time.sleep(0.08)
                                    butler_a.submit(sid_a2, "in-flight question to be canceled")
                                    started_a2.wait(3.0)
                            finally:
                                admission.leave()
                                in_flight_released2.set()

                        coord._phase_hook = on_phase_cancel
                        ask_thread2 = threading.Thread(target=late_in_flight_ask_cancel, daemon=True)
                        ask_thread2.start()
                        try:
                            r2 = client.post(
                                "/api/knowledge-base/switch",
                                json={"path": str(ws_b.root), "owner_confirmed": True, "on_busy": "cancel"},
                                headers=_device_owner_headers(client),
                            )
                            self.assertEqual(202, r2.status_code, r2.text)
                            res2 = _poll_switch(client, r2.json()["operation_id"])
                        finally:
                            coord._phase_hook = None
                            ask_thread2.join(timeout=3.0)
                            self.assertTrue(in_flight_released2.is_set())

                        self.assertEqual("completed", res2["status"], res2)
                        self.assertEqual(ws_b.workspace_id, workspace.active_workspace().workspace_id)
                    finally:
                        release_a2.set()
                        patcher_a2.stop()
            finally:
                self._cleanup_env(env_patch)

    # Additional P1/P2 coverage: SWR warm_sequence generation fence & quiesce_swr_timeout, watcher quiesce failure survival, coordinator _closed guard
    def test_p1_4_swr_warm_sequence_generation_guard_and_quiesce_swr_timeout(self):
        cache = web._SnapshotCache(default_ttl=4.0)
        task1_entered = threading.Event()
        task1_release = threading.Event()
        task2_ran = threading.Event()

        def task1():
            task1_entered.set()
            task1_release.wait(3.0)
            return {"step": 1}

        def task2():
            task2_ran.set()
            return {"step": 2}

        self.assertTrue(cache.warm_sequence([("wsA", "t1", task1), ("wsA", "t2", task2)], thread_name="swr-seq-test"))
        self.assertTrue(task1_entered.wait(2.0))
        # Invalidate advances _gen; close(timeout=0.05) reports still-alive thread and clears _stop
        cache.invalidate()
        still_alive = cache.close(timeout=0.05)
        self.assertIn("swr-seq-test", still_alive)
        # Release task1 after _stop was cleared -> task2 MUST NOT run because seq_gen != _gen!
        task1_release.set()
        time.sleep(0.15)
        self.assertFalse(task2_ran.is_set())
        self.assertEqual([], cache.close(timeout=1.0))

        # End-to-end QUIESCE check: stuck SWR thread triggers quiesce_swr_timeout & rolls back cleanly
        with tempfile.TemporaryDirectory(prefix="jiedu-hotswitch-swr-") as tmp:
            base = Path(tmp)
            local_data = base / "local"
            local_data.mkdir()
            ws_a = _make_workspace(base, "ws-swr-a", "A")
            ws_b = _make_workspace(base, "ws-swr-b", "B")
            env_patch = self._enter_app_env(ws_a, local_data)
            try:
                with TestClient(web.app, base_url=ORIGIN, client=("127.0.0.1", 50000)) as client:
                    with patch.object(web._STATUS_CACHE, "close", return_value=["swr-stuck-worker"]):
                        r = client.post(
                            "/api/knowledge-base/switch",
                            json={"path": str(ws_b.root), "owner_confirmed": True},
                            headers=_device_owner_headers(client),
                        )
                        self.assertEqual(202, r.status_code, r.text)
                        res = _poll_switch(client, r.json()["operation_id"])
                    self.assertEqual("failed", res["status"])
                    self.assertEqual("QUIESCE", res["failed_phase"])
                    self.assertEqual("quiesce_swr_timeout", res["error_code"])
                    self.assertTrue(res["rolled_back"])
                    self.assertFalse(web.app.state.update_coordinator.admission.closed)
                    self.assertIsNone(web.app.state.update_coordinator.mutation_token.holder())
            finally:
                self._cleanup_env(env_patch)

    def test_p1_1_watcher_quiesce_error_survives_and_p2_1_coordinator_closed_rejects_switch(self):
        with tempfile.TemporaryDirectory(prefix="jiedu-hotswitch-p11-") as tmp:
            base = Path(tmp)
            local_data = base / "local"
            local_data.mkdir()
            ws_a = _make_workspace(base, "ws-qerr-a", "A")
            ws_b = _make_workspace(base, "ws-qerr-b", "B")
            launch_id = "77889900aabbccdd" * 2
            op_id = "cc11dd22ee33ff44" * 2
            env_patch = self._enter_app_env(
                ws_a, local_data, extra_env={"KNOWLEDGE_BRIDGE_LAUNCH_ID": launch_id}
            )
            stop_evt = threading.Event()
            try:
                orig_stop = watcher._stop_observer

                def fail_first_stop(obs, handler, *, flush_timeout=None):
                    if flush_timeout is not None:
                        raise RuntimeError("injected observer stop error")
                    return orig_stop(obs, handler, flush_timeout=flush_timeout)

                with patch.object(watcher, "_stop_observer", side_effect=fail_first_stop):
                    t = threading.Thread(target=watcher.run, args=(stop_evt,), daemon=True)
                    t.start()
                    receipt_path = local_data / "runtime" / f"process-watch-{launch_id}.json"
                    deadline = time.monotonic() + 5.0
                    while not receipt_path.is_file() and time.monotonic() < deadline:
                        time.sleep(0.05)
                    self.assertTrue(receipt_path.is_file())

                    workspace_switch.write_watch_switch_command(
                        local_data,
                        operation_id=op_id,
                        launch_id=launch_id,
                        bridge_dir=web.ROOT.resolve(),
                        action="quiesce",
                        from_vault=ws_a.root,
                        to_vault=ws_b.root,
                        to_workspace_id=ws_b.workspace_id,
                        ttl_seconds=30.0,
                    )
                    deadline = time.monotonic() + 5.0
                    ack = None
                    while time.monotonic() < deadline:
                        ack = workspace_switch.read_watch_switch_ack(
                            local_data, op_id, launch_id, bridge_dir=web.ROOT.resolve()
                        )
                        if ack and ack.get("state") == "failed":
                            break
                        time.sleep(0.05)
                    self.assertIsNotNone(ack)
                    self.assertEqual("failed", ack["state"])
                    self.assertIn("injected observer stop error", ack.get("error") or "")
                    # Watcher thread MUST still be alive (did not crash out of run())
                    self.assertTrue(t.is_alive())
            finally:
                stop_evt.set()
                t.join(timeout=5.0)
                self._cleanup_env(env_patch)

            # Verify P2-1 coordinator close() rejects subsequent start_switch()
            env_patch2 = self._enter_app_env(ws_a, local_data)
            try:
                with TestClient(web.app, base_url=ORIGIN, client=("127.0.0.1", 50000)):
                    coord = web._switch_coordinator(web.app)
                    coord.close()
                    with self.assertRaises(workspace_switch.WorkspaceSwitchConflict) as ctx:
                        coord.start_switch(str(ws_b.root))
                    self.assertEqual("coordinator_closed", ctx.exception.error_code)
            finally:
                self._cleanup_env(env_patch2)


class ControlReferenceMigrationTests(unittest.TestCase):
    """WO-132-A regression suite: atomic control migration, delete-A survival, and MCP redirect."""

    def tearDown(self) -> None:
        from knowledge_bridge import package_layout
        package_layout._invalidate_migration_cache()
        workspace._reset_runtime_for_tests(clear_hooks=False)
        web._STATUS_CACHE.invalidate()
        web._WIKI_SNAPSHOT.invalidate()

    @staticmethod
    def _tree_hashes(root: Path) -> dict[str, str]:
        import hashlib
        snapshot: dict[str, str] = {}
        for path in sorted(root.rglob("*")):
            if path.is_file():
                snapshot[path.relative_to(root).as_posix()] = hashlib.sha256(path.read_bytes()).hexdigest()
        return snapshot

    @staticmethod
    def _build_legacy_app(base: Path, ws_a: workspace.WorkspaceContext, *, layout: str = "jiedu-application-v1") -> tuple[Path, Path, Path]:
        app_pkg = base / "app" / ".jiedu"
        program = app_pkg / "program"
        program.mkdir(parents=True, exist_ok=True)
        py_bin = app_pkg / "runtime" / "python" / "python.exe"
        py_bin.parent.mkdir(parents=True, exist_ok=True)
        py_bin.write_bytes(b"")
        pkg_payload = {
            "format_version": 1,
            "layout": layout,
            "program": "program",
            "control": "control",
            "python": "runtime/python/python.exe",
        }
        if layout == "jiedu-self-contained-v1":
            pkg_payload["workspace"] = ".."
        (app_pkg / "package.json").write_text(json.dumps(pkg_payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        old_control = ws_a.root / ".jiedu" / "control"
        old_control.mkdir(parents=True, exist_ok=True)
        (app_pkg / "control-reference.json").write_text(
            json.dumps({
                "format": "jiedu-workspace-connection-v1",
                "workspace": str(ws_a.root.resolve()),
                "workspace_id": ws_a.workspace_id,
            }, ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8",
        )
        return app_pkg, program, old_control

    def test_legacy_control_migration_end_to_end_switch_delete_a_and_cold_start_b(self):
        from knowledge_bridge import client_access, package_layout, windows_trust

        with tempfile.TemporaryDirectory(prefix="jiedu-wo132a-e2e-") as tmp:
            base = Path(tmp)
            ws_a = _make_workspace(base, "ws-a", "Alpha Legacy Doc")
            ws_b = _make_workspace(base, "ws-b", "Beta Target Doc")
            app_pkg, program, old_control = self._build_legacy_app(base, ws_a)

            # Populate full legacy control assets + transient runtime files.
            (old_control / "knowledge-base.json").write_text(
                json.dumps({
                    "vault_path": "@package-workspace",
                    "workspace_id": ws_a.workspace_id,
                    "core_files": [],
                    "initialized": True,
                }, ensure_ascii=False, indent=2) + "\n",
                encoding="utf-8",
            )
            (old_control / "bridge-settings.json").write_text(
                json.dumps({"console": {"host": "127.0.0.1", "port": 8765}}, ensure_ascii=False) + "\n",
                encoding="utf-8",
            )
            (old_control / "device-keys").mkdir()
            (old_control / "device-keys" / f"{ws_a.workspace_id}.json").write_text(
                json.dumps({"format": 1, "workspace_id": ws_a.workspace_id, "sealed": "synthetic-dpapi"}) + "\n",
                encoding="utf-8",
            )
            reg_old = client_access.ClientIdentityRegistry(ws_a, root=old_control / "client-identities")
            paired = reg_old.create("codex_legacy", "Codex Legacy", "codex", "stdio")
            (old_control / "client-config").mkdir()
            (old_control / "client-config" / "audit.jsonl").write_text('{"action":"install"}\n', encoding="utf-8")
            (old_control / "codex-adapter").mkdir()
            (old_control / "codex-adapter" / "state.json").write_text('{"cursor":42}\n', encoding="utf-8")
            (old_control / "software-update").mkdir()
            (old_control / "software-update" / "reminder.json").write_text('{"remind_at":123}\n', encoding="utf-8")
            runtime = old_control / "runtime"
            runtime.mkdir()
            (runtime / "runtime-profile.json").write_text(
                json.dumps({"version": 1, "model_precision": "fp32", "embedding_batch_size": 32}) + "\n",
                encoding="utf-8",
            )
            for transient in (
                "launcher.lock",
                "process-console-deadbeef.json",
                "process-watch-deadbeef.json",
                "update-stop.json",
                "update-stop-abc-native.json",
                "bridge-runtime.json",
                "workspace-switch.json",
                "workspace-switch-ack-op1.json",
            ):
                (runtime / transient).write_text("{}", encoding="utf-8")

            before_a_snapshot = self._tree_hashes(old_control)

            with patch.dict(os.environ, {"LOCALAPPDATA": str(base / "appdata")}):
                result = package_layout.migrate_legacy_control_reference(program)
                self.assertEqual("migrated", result["status"])
                self.assertTrue(result["expanded_package_workspace"])

                # Top-level .jiedu/ stays clean; reference deleted; A completely untouched.
                self.assertEqual({"package.json", "program", "runtime", "control"}, {p.name for p in app_pkg.iterdir()})
                self.assertEqual(before_a_snapshot, self._tree_hashes(old_control))

                native_control = app_pkg / "control"
                self.assertEqual(native_control.resolve(), package_layout.component("control", program))
                migrated_kb = json.loads((native_control / "knowledge-base.json").read_text("utf-8"))
                self.assertEqual(str(ws_a.root.resolve()), migrated_kb["vault_path"])

                # Migration receipt & backup live strictly inside native control/.
                marker = json.loads((native_control / "control-migrated.json").read_text("utf-8"))
                self.assertEqual("jiedu-control-migrated-v1", marker["format"])
                self.assertEqual(str(old_control.resolve()), marker["from_control"])
                self.assertEqual(str(ws_a.root.resolve()), marker["from_workspace"])
                self.assertEqual(ws_a.workspace_id, marker["workspace_id"])
                self.assertTrue((native_control / "legacy-control-reference.json").is_file())

                # Persistent assets & runtime-profile.json preserved; transient runtime files skipped.
                self.assertTrue((native_control / "device-keys" / f"{ws_a.workspace_id}.json").is_file())
                self.assertTrue((native_control / "client-identities" / "verifier.key").is_file())
                self.assertTrue((native_control / "client-config" / "audit.jsonl").is_file())
                self.assertTrue((native_control / "codex-adapter" / "state.json").is_file())
                self.assertTrue((native_control / "software-update" / "reminder.json").is_file())
                self.assertTrue((native_control / "runtime" / "runtime-profile.json").is_file())
                for transient in (
                    "launcher.lock",
                    "process-console-deadbeef.json",
                    "process-watch-deadbeef.json",
                    "update-stop.json",
                    "update-stop-abc-native.json",
                    "bridge-runtime.json",
                    "workspace-switch.json",
                    "workspace-switch-ack-op1.json",
                ):
                    self.assertFalse((native_control / "runtime" / transient).exists(), transient)

                # Idempotent re-run via function and CLI.
                self.assertEqual("skipped", package_layout.migrate_legacy_control_reference(program)["status"])
                self.assertEqual(0, package_layout.main(["migrate-control", "--program", str(program)]))

                # External MCP holding old KNOWLEDGE_BRIDGE_LOCAL_DATA seamlessly verifies identity.
                with patch.object(workspace, "PROGRAM_ROOT", program), patch.dict(
                    os.environ,
                    {"KNOWLEDGE_BRIDGE_LOCAL_DATA": str(old_control.resolve()).lower() + "/"},
                    clear=False,
                ):
                    self.assertEqual(native_control.resolve(), workspace.local_path().resolve())
                    reg_migrated = client_access.ClientIdentityRegistry(ws_a)
                    self.assertEqual((native_control / "client-identities").resolve(), reg_migrated.root)
                    auth = reg_migrated.authenticate("codex_legacy", paired["secret"], mark_seen=False)
                    self.assertTrue(auth.authenticated)

                # Hot-switch A -> B after migration writes real path (not @package-workspace) and zero legacy warning.
                env_patch = patch.dict(
                    os.environ,
                    {
                        "KNOWLEDGE_BRIDGE_VAULT": str(ws_a.root.resolve()),
                        "KNOWLEDGE_BRIDGE_LOCAL_DATA": str(native_control.resolve()),
                        "KNOWLEDGE_BRIDGE_PROTECTION_TEST_MODE": "1",
                    },
                    clear=False,
                )
                env_patch.start()
                os.environ.pop("KNOWLEDGE_BRIDGE_LAUNCH_ID", None)
                try:
                    workspace.switch_runtime_workspace(ws_a, local_data=native_control, notify=False)
                    with patch.object(web, "ROOT", program), patch.object(workspace, "PROGRAM_ROOT", program), \
                         patch.object(windows_trust, "verify_current_user_peer", return_value=None):
                        with TestClient(web.app, base_url=ORIGIN, client=("127.0.0.1", 50000)) as client:
                            headers = _device_owner_headers(client)
                            r_sw = client.post(
                                "/api/knowledge-base/switch",
                                json={"path": str(ws_b.root), "owner_confirmed": True},
                                headers=headers,
                            )
                            self.assertEqual(202, r_sw.status_code)
                            done = _poll_switch(client, r_sw.json()["operation_id"])
                            self.assertEqual("completed", done["status"])
                            self.assertFalse(any("仍存放程序设置" in w for w in done["warnings"]), done["warnings"])
                            saved_kb = json.loads((native_control / "knowledge-base.json").read_text("utf-8"))
                            self.assertEqual(str(ws_b.root.resolve()), saved_kb["vault_path"])
                            self.assertNotEqual("@package-workspace", saved_kb["vault_path"])
                finally:
                    workspace._reset_runtime_for_tests(clear_hooks=False)
                    env_patch.stop()

                # Completely remove old workspace A; cold startup must load workspace B cleanly.
                shutil.rmtree(ws_a.root)
                self.assertFalse(ws_a.root.exists())
                cold_control = package_layout.component("control", program)
                self.assertEqual(native_control.resolve(), cold_control)
                cold_vault = workspace.resolve_workspace_root(program, cold_control)
                self.assertEqual(ws_b.root.resolve(), cold_vault)
                loaded_b = workspace.load_workspace(cold_vault)
                self.assertEqual(ws_b.workspace_id, loaded_b.workspace_id)

                # Even after A is deleted, old KNOWLEDGE_BRIDGE_LOCAL_DATA still redirects cleanly.
                self.assertEqual(
                    native_control.resolve(),
                    package_layout.resolve_migrated_local_data(str(old_control), program),
                )

    def test_external_mcp_redirect_dynamic_stat_awareness_and_test_isolation(self):
        from knowledge_bridge import package_layout
        from knowledge_bridge.bridge_launcher import Launcher

        with tempfile.TemporaryDirectory(prefix="jiedu-wo132a-redirect-") as tmp:
            base = Path(tmp)
            ws_a = _make_workspace(base, "ws-a", "Doc A")
            app_pkg, program, old_control = self._build_legacy_app(base, ws_a)
            unrelated_tmp = base / "isolated-test-local"
            unrelated_tmp.mkdir()

            # Before migration (control-reference.json still exists), no redirect happens.
            self.assertEqual(
                old_control.resolve(),
                package_layout.resolve_migrated_local_data(old_control, program),
            )

            # Real stat-cache invalidation test (WITHOUT calling _invalidate_migration_cache):
            # 1. Remove reference while native control/ does not exist yet -> populates negative cache.
            ref_backup = (app_pkg / "control-reference.json").read_text("utf-8")
            (app_pkg / "control-reference.json").unlink()
            self.assertEqual(
                old_control.resolve(),
                package_layout.resolve_migrated_local_data(old_control, program),
            )

            # 2. External process creates native control/ + control-migrated.json -> cache refreshes via stat.
            native_control = (app_pkg / "control").resolve()
            native_control.mkdir(parents=True, exist_ok=True)
            marker_path = native_control / "control-migrated.json"
            marker_path.write_text(
                json.dumps({
                    "format": "jiedu-control-migrated-v1",
                    "from_control": str(old_control.resolve()),
                    "from_workspace": str(ws_a.root.resolve()),
                    "workspace_id": ws_a.workspace_id,
                    "migrated_at": "2026-12-25T00:00:00+00:00",
                }) + "\n",
                encoding="utf-8",
            )
            self.assertEqual(
                native_control,
                package_layout.resolve_migrated_local_data(str(old_control).upper(), program),
            )

            # 3. Transient OSError during marker read MUST NOT poison the negative cache.
            alt_old = (base / "ws-a-alt" / ".jiedu" / "control").resolve()
            marker_path.write_text(
                json.dumps({
                    "format": "jiedu-control-migrated-v1",
                    "from_control": str(alt_old),
                    "from_workspace": str(ws_a.root.resolve()),
                    "workspace_id": ws_a.workspace_id,
                    "migrated_at": "2026-12-25T00:00:01+00:00",
                }) + "\n",
                encoding="utf-8",
            )
            orig_read_text = Path.read_text
            def transient_lock(self_p, *args, **kwargs):
                if self_p.name == "control-migrated.json":
                    raise PermissionError("transient av lock")
                return orig_read_text(self_p, *args, **kwargs)
            with patch.object(Path, "read_text", transient_lock):
                self.assertEqual(alt_old, package_layout.resolve_migrated_local_data(alt_old, program))
            # Next call succeeds without any manual cache clear.
            self.assertEqual(native_control, package_layout.resolve_migrated_local_data(alt_old, program))

            # 4. Tampered parent-traversal root ("C:\\a\\..") and empty input never redirect.
            marker_path.write_text(
                json.dumps({
                    "format": "jiedu-control-migrated-v1",
                    "from_control": str(Path(base.anchor) / "x" / ".."),
                    "from_workspace": str(ws_a.root.resolve()),
                    "workspace_id": ws_a.workspace_id,
                    "migrated_at": "2026-12-25T00:00:02+00:00",
                }) + "\n",
                encoding="utf-8",
            )
            self.assertEqual(Path(base.anchor), package_layout.resolve_migrated_local_data(base.anchor, program))
            self.assertEqual(Path.cwd().resolve(), package_layout.resolve_migrated_local_data("", program))

            # 5. Deleting control-migrated.json invalidates redirect; restoring valid marker re-enables it.
            marker_path.unlink()
            self.assertEqual(alt_old, package_layout.resolve_migrated_local_data(alt_old, program))

            # Restore legacy state and run full migration for Launcher / workspace checks.
            shutil.rmtree(native_control)
            (app_pkg / "control-reference.json").write_text(ref_backup, encoding="utf-8")
            with patch.dict(os.environ, {"LOCALAPPDATA": str(base / "appdata")}):
                package_layout.migrate_legacy_control_reference(program)

            with patch.object(workspace, "PROGRAM_ROOT", program), patch.dict(
                os.environ,
                {"KNOWLEDGE_BRIDGE_LOCAL_DATA": str(old_control), "KNOWLEDGE_BRIDGE_VAULT": ""},
                clear=False,
            ):
                self.assertEqual(native_control, workspace.local_path().resolve())
                launcher = Launcher(program)
                self.assertEqual(native_control, launcher.local_data)

            # Isolation red line: arbitrary tempfile or non-matching path NEVER redirects.
            with patch.object(workspace, "PROGRAM_ROOT", program), patch.dict(
                os.environ,
                {"KNOWLEDGE_BRIDGE_LOCAL_DATA": str(unrelated_tmp), "KNOWLEDGE_BRIDGE_VAULT": ""},
                clear=False,
            ):
                self.assertEqual(unrelated_tmp.resolve(), workspace.local_path().resolve())
                launcher_iso = Launcher(program)
                self.assertEqual(unrelated_tmp.resolve(), launcher_iso.local_data)

            # Source-repo (unpackaged) PROGRAM_ROOT never redirects.
            self.assertEqual(
                old_control.resolve(),
                package_layout.resolve_migrated_local_data(old_control, Path(__file__).resolve().parents[1]),
            )

            # ContextVar local_data_override takes precedence over env redirect.
            with patch.object(workspace, "PROGRAM_ROOT", program), patch.dict(
                os.environ,
                {"KNOWLEDGE_BRIDGE_LOCAL_DATA": str(old_control), "KNOWLEDGE_BRIDGE_VAULT": ""},
                clear=False,
            ), workspace.local_data_override(unrelated_tmp):
                self.assertEqual(unrelated_tmp.resolve(), workspace.local_path().resolve())

            # Re-introducing control-reference.json immediately disables redirect.
            (app_pkg / "control-reference.json").write_text(ref_backup, encoding="utf-8")
            self.assertEqual(old_control.resolve(), package_layout.resolve_migrated_local_data(old_control, program))

    def test_migration_portable_noop_target_conflict_empty_takeover_and_rollback(self):
        from knowledge_bridge import package_layout

        with tempfile.TemporaryDirectory(prefix="jiedu-wo132a-edge-") as tmp:
            base = Path(tmp)
            ws_a = _make_workspace(base, "ws-a", "Doc A")

            # 1. Portable layout (jiedu-self-contained-v1) is strictly a no-op.
            portable_pkg, portable_prog, _ = self._build_legacy_app(
                base / "portable", ws_a, layout="jiedu-self-contained-v1"
            )
            res_portable = package_layout.migrate_legacy_control_reference(portable_prog)
            self.assertEqual("skipped", res_portable["status"])
            self.assertEqual("not_application_layout", res_portable["reason"])
            self.assertTrue((portable_pkg / "control-reference.json").is_file())

            # 2. Target conflict protection (strict 1A): any user file or non-empty runtime/ refuses overwrite.
            app_pkg, program, old_control = self._build_legacy_app(base / "conflict", ws_a)
            (old_control / "knowledge-base.json").write_text(
                json.dumps({"vault_path": "@package-workspace", "workspace_id": ws_a.workspace_id}) + "\n",
                encoding="utf-8",
            )
            target_control = app_pkg / "control"
            (target_control / "runtime").mkdir(parents=True)
            (target_control / "runtime" / "launcher.lock").write_bytes(b"")
            with patch.dict(os.environ, {"LOCALAPPDATA": str(base / "appdata")}):
                with self.assertRaisesRegex(ValueError, "拒绝覆盖"):
                    package_layout.migrate_legacy_control_reference(program)
                self.assertTrue((app_pkg / "control-reference.json").is_file())
                self.assertTrue((target_control / "runtime" / "launcher.lock").is_file())

                (target_control / "runtime" / "launcher.lock").unlink()
                (target_control / "bridge-settings.json").write_text('{"console":{"port":8765}}\n', encoding="utf-8")
                with self.assertRaisesRegex(ValueError, "拒绝覆盖"):
                    package_layout.migrate_legacy_control_reference(program)
                self.assertTrue((target_control / "bridge-settings.json").is_file())
                (target_control / "bridge-settings.json").unlink()

                # 3. Active update-stop.json and active maintenance lock block migration.
                with patch("knowledge_bridge.update_quiesce.read_maintenance", return_value={"token": "a" * 32, "phase": "helper"}):
                    with self.assertRaisesRegex(RuntimeError, "维护更新"):
                        package_layout.migrate_legacy_control_reference(program)

                now_ts = time.time()
                (old_control / "runtime").mkdir(exist_ok=True)
                (old_control / "runtime" / "update-stop.json").write_text(
                    json.dumps({
                        "schema": 1,
                        "format": "jiedu-update-stop-v1",
                        "token": "a" * 32,
                        "launch_id": "b" * 32,
                        "bridge_dir": str(program.resolve()),
                        "local_data": str(old_control.resolve()),
                        "roles": ["console", "watch", "native"],
                        "created_at_epoch": now_ts - 5,
                        "expires_at_epoch": now_ts + 300,
                    }),
                    encoding="utf-8",
                )
                with self.assertRaisesRegex(RuntimeError, "软件更新正在安全退出"):
                    package_layout.migrate_legacy_control_reference(program)
                (old_control / "runtime" / "update-stop.json").unlink()

                # 3b. Symlink/junction on target control or inside source tree is rejected before any move.
                orig_is_link = package_layout._is_link_or_junction
                with patch.object(
                    package_layout,
                    "_is_link_or_junction",
                    side_effect=lambda p: True if p.resolve() == target_control.resolve() else orig_is_link(p),
                ):
                    with self.assertRaisesRegex(ValueError, "符号链接|目录联接"):
                        package_layout.migrate_legacy_control_reference(program)
                with patch.object(
                    package_layout,
                    "_is_link_or_junction",
                    side_effect=lambda p: True if p.name == "knowledge-base.json" else orig_is_link(p),
                ):
                    with self.assertRaisesRegex(ValueError, "符号链接"):
                        package_layout.migrate_legacy_control_reference(program)
                self.assertEqual([], list(app_pkg.glob("control.migrating-*")))

                # 4. Mid-flight copy failure cleans staging and leaves reference & empty runtime/ intact.
                with patch.object(package_layout.shutil, "copy2", side_effect=OSError("disk full")):
                    with self.assertRaisesRegex(OSError, "disk full"):
                        package_layout.migrate_legacy_control_reference(program)
                self.assertEqual([], list(app_pkg.glob("control.migrating-*")))
                self.assertTrue((app_pkg / "control-reference.json").is_file())
                self.assertTrue((target_control / "runtime").is_dir())

                # 5. Unlink failure after promotion rolls back target_control & displaced cleanly.
                orig_unlink = Path.unlink
                def fail_ref_unlink(self_path, *args, **kwargs):
                    if self_path.name == "control-reference.json":
                        raise PermissionError("locked reference")
                    return orig_unlink(self_path, *args, **kwargs)

                with patch.object(Path, "unlink", fail_ref_unlink):
                    with self.assertRaisesRegex(PermissionError, "locked reference"):
                        package_layout.migrate_legacy_control_reference(program)
                self.assertEqual([], list(app_pkg.glob("control.migrating-*")))
                self.assertEqual([], list(app_pkg.glob("control.displaced-*")))
                self.assertTrue((app_pkg / "control-reference.json").is_file())
                self.assertTrue((target_control / "runtime").is_dir())
                self.assertFalse((target_control / "control-migrated.json").exists())

                # 6. Retry cleans orphaned empty displaced dir, takes over empty runtime/ and completes migration.
                orphan_displaced = app_pkg / "control.displaced-deadbeef"
                orphan_displaced.mkdir()
                ok = package_layout.migrate_legacy_control_reference(program)
                self.assertEqual("migrated", ok["status"])
                self.assertFalse((app_pkg / "control-reference.json").exists())
                self.assertEqual([], list(app_pkg.glob("control.migrating-*")))
                self.assertEqual([], list(app_pkg.glob("control.displaced-*")))
                self.assertTrue((target_control / "control-migrated.json").is_file())

            # 7. Pure empty target_control (without runtime/) also cleanly migrates.
            app_pkg2, program2, old_control2 = self._build_legacy_app(base / "empty-target", ws_a)
            (app_pkg2 / "control").mkdir()
            with patch.dict(os.environ, {"LOCALAPPDATA": str(base / "appdata")}):
                res2 = package_layout.migrate_legacy_control_reference(program2)
                self.assertEqual("migrated", res2["status"])
                self.assertEqual({"package.json", "program", "runtime", "control"}, {p.name for p in app_pkg2.iterdir()})

    def test_migration_power_loss_resume_transient_retry_p2_guards_and_desktop_launcher(self):
        from unittest.mock import MagicMock
        from knowledge_bridge import desktop_launcher, package_layout

        with tempfile.TemporaryDirectory(prefix="jiedu-wo132a-p1p2-") as tmp:
            base = Path(tmp)
            ws_a = _make_workspace(base, "ws-a", "Power Loss Doc")
            app_pkg, program, old_control = self._build_legacy_app(base / "resume", ws_a)
            (old_control / "knowledge-base.json").write_text(
                json.dumps({"vault_path": "@package-workspace", "workspace_id": ws_a.workspace_id}) + "\n",
                encoding="utf-8",
            )
            (old_control / "bridge-settings.json").write_text('{"console":{"port":8765}}\n', encoding="utf-8")
            ref_path = app_pkg / "control-reference.json"
            original_ref_bytes = ref_path.read_bytes()

            # 1. Transient Windows lock retries on os.replace (winerror=32) and ref unlink (winerror=5).
            replace_attempts = {"n": 0}
            unlink_attempts = {"n": 0}
            real_replace = package_layout.os.replace
            real_unlink = Path.unlink

            def flaky_replace(src, dst):
                replace_attempts["n"] += 1
                if replace_attempts["n"] <= 2:
                    raise PermissionError(13, "sharing violation", None, 32)
                return real_replace(src, dst)

            def flaky_unlink(self_p, *args, **kwargs):
                if self_p.name == "control-reference.json":
                    unlink_attempts["n"] += 1
                    if unlink_attempts["n"] <= 2:
                        raise PermissionError(13, "access denied", None, 5)
                return real_unlink(self_p, *args, **kwargs)

            with patch.dict(os.environ, {"LOCALAPPDATA": str(base / "appdata")}), \
                 patch.object(package_layout.os, "replace", side_effect=flaky_replace), \
                 patch.object(Path, "unlink", flaky_unlink), \
                 patch.object(package_layout.time, "sleep") as sleep_mock:
                res = package_layout.migrate_legacy_control_reference(program)
            self.assertEqual("migrated", res["status"])
            self.assertEqual(3, replace_attempts["n"])
            self.assertEqual(3, unlink_attempts["n"])
            self.assertEqual(4, sleep_mock.call_count)
            target_control = app_pkg / "control"
            self.assertEqual(original_ref_bytes, (target_control / "legacy-control-reference.json").read_bytes())

            # 2. Simulate power loss after target_control promotion before control-reference.json was unlinked.
            ref_path.write_bytes(original_ref_bytes)
            orphan_mig = app_pkg / "control.migrating-orphan1"
            orphan_mig.mkdir()
            orphan_disp = app_pkg / "control.displaced-orphan1"
            (orphan_disp / "runtime").mkdir(parents=True)
            with patch.dict(os.environ, {"LOCALAPPDATA": str(base / "appdata")}):
                resumed = package_layout.migrate_legacy_control_reference(program)
            self.assertEqual("migrated", resumed["status"])
            self.assertTrue(resumed.get("resumed_finalization"))
            self.assertFalse(ref_path.exists())
            self.assertFalse(orphan_mig.exists())
            self.assertFalse(orphan_disp.exists())
            self.assertTrue((target_control / "bridge-settings.json").is_file())

            # 3. Strict 1A negative checks: byte mismatch on legacy-control-reference.json or link inside target refuses resume.
            ref_path.write_bytes(original_ref_bytes + b" ")
            with patch.dict(os.environ, {"LOCALAPPDATA": str(base / "appdata")}):
                with self.assertRaisesRegex(ValueError, "拒绝覆盖"):
                    package_layout.migrate_legacy_control_reference(program)
            ref_path.write_bytes(original_ref_bytes)
            orig_is_link = package_layout._is_link_or_junction
            with patch.dict(os.environ, {"LOCALAPPDATA": str(base / "appdata")}), patch.object(
                package_layout,
                "_is_link_or_junction",
                side_effect=lambda p: True if p.name == "bridge-settings.json" else orig_is_link(p),
            ):
                with self.assertRaisesRegex(ValueError, "拒绝覆盖"):
                    package_layout.migrate_legacy_control_reference(program)
            ref_path.unlink()

            # 4. P2 guards: Path("") / Path(".") never redirect even if cwd matches from_control;
            #    bool format_version/schema & non-str token/launch_id & linked runtime dir are rejected.
            orig_cwd = os.getcwd()
            try:
                os.chdir(old_control)
                self.assertEqual(old_control.resolve(), package_layout.resolve_migrated_local_data(Path(""), program))
                self.assertEqual(old_control.resolve(), package_layout.resolve_migrated_local_data(Path("."), program))
                self.assertEqual(old_control.resolve(), package_layout.resolve_migrated_local_data(".", program))
            finally:
                os.chdir(orig_cwd)

            pkg_json_path = app_pkg / "package.json"
            saved_pkg_json = pkg_json_path.read_text("utf-8")
            pkg_json_path.write_text(
                json.dumps({"format_version": True, "layout": "jiedu-application-v1", "program": "program", "control": "control"}),
                encoding="utf-8",
            )
            self.assertEqual(old_control.resolve(), package_layout.resolve_migrated_local_data(old_control, program))
            with self.assertRaisesRegex(ValueError, "Unsupported Jiedu package layout"):
                package_layout.package_root(program)
            pkg_json_path.write_text(saved_pkg_json, encoding="utf-8")

            now_ts = time.time()
            (old_control / "runtime").mkdir(exist_ok=True)
            stop_file = old_control / "runtime" / "update-stop.json"
            stop_file.write_text(
                json.dumps({
                    "schema": True,
                    "format": "jiedu-update-stop-v1",
                    "token": "a" * 32,
                    "launch_id": "b" * 32,
                    "bridge_dir": str(program.resolve()),
                    "local_data": str(old_control.resolve()),
                    "roles": ["console"],
                    "created_at_epoch": now_ts - 5,
                    "expires_at_epoch": now_ts + 300,
                }),
                encoding="utf-8",
            )
            self.assertFalse(package_layout._has_active_update_stop(old_control, program))
            stop_file.write_text(
                json.dumps({
                    "schema": 1,
                    "format": "jiedu-update-stop-v1",
                    "token": 12345,
                    "launch_id": "b" * 32,
                    "bridge_dir": str(program.resolve()),
                    "local_data": str(old_control.resolve()),
                    "roles": ["console"],
                    "created_at_epoch": now_ts - 5,
                    "expires_at_epoch": now_ts + 300,
                }),
                encoding="utf-8",
            )
            self.assertFalse(package_layout._has_active_update_stop(old_control, program))
            stop_file.write_text(
                json.dumps({
                    "schema": 1,
                    "format": "jiedu-update-stop-v1",
                    "token": "a" * 32,
                    "launch_id": "b" * 32,
                    "bridge_dir": str(program.resolve()),
                    "local_data": str(old_control.resolve()),
                    "roles": ["console"],
                    "created_at_epoch": now_ts - 5,
                    "expires_at_epoch": now_ts + 300,
                }),
                encoding="utf-8",
            )
            with patch.object(
                package_layout,
                "_is_link_or_junction",
                side_effect=lambda p: True if p.resolve() == (old_control / "runtime").resolve() else orig_is_link(p),
            ):
                self.assertFalse(package_layout._has_active_update_stop(old_control, program))

            # 5. desktop_launcher.main(): migrates ONLY on start/restart without KNOWLEDGE_BRIDGE_LOCAL_DATA override.
            fake_launcher = MagicMock()
            fake_launcher.settings.return_value = {"console": {"port": 8765}}
            with patch.object(desktop_launcher, "Launcher", return_value=fake_launcher), \
                 patch.object(desktop_launcher.webbrowser, "open"), \
                 patch.object(desktop_launcher, "migrate_legacy_control_reference") as mig_mock:
                with patch.dict(os.environ, {"KNOWLEDGE_BRIDGE_LOCAL_DATA": ""}, clear=False):
                    with patch("sys.argv", ["jiedu", "start", "--no-open"]):
                        self.assertEqual(0, desktop_launcher.main())
                    self.assertEqual(1, mig_mock.call_count)

                    with patch("sys.argv", ["jiedu", "restart", "--no-open"]):
                        self.assertEqual(0, desktop_launcher.main())
                    self.assertEqual(2, mig_mock.call_count)

                    with patch("sys.argv", ["jiedu", "stop", "--no-open"]):
                        self.assertEqual(0, desktop_launcher.main())
                    self.assertEqual(2, mig_mock.call_count)

                with patch.dict(os.environ, {"KNOWLEDGE_BRIDGE_LOCAL_DATA": str(base / "override")}, clear=False):
                    with patch("sys.argv", ["jiedu", "start", "--no-open"]):
                        self.assertEqual(0, desktop_launcher.main())
                    self.assertEqual(2, mig_mock.call_count)

    def test_wo132b_consumers_and_lifecycle_env_align_with_active_console_port(self):
        from unittest.mock import MagicMock
        from knowledge_bridge import desktop_launcher, local_ai
        from knowledge_bridge.routes import client_access as client_access_routes

        with tempfile.TemporaryDirectory(prefix="jiedu-wo132b-consumers-") as tmp:
            base = Path(tmp)
            local_data = base / "control"
            (local_data / "runtime").mkdir(parents=True)
            (local_data / "bridge-settings.json").write_text(
                json.dumps({"console": {"host": "127.0.0.1", "port": 8765}}), encoding="utf-8",
            )
            (local_data / "runtime" / "bridge-runtime.json").write_text(
                json.dumps({"status": "connected", "bridge_dir": str(workspace.PROGRAM_ROOT), "port": 8776}),
                encoding="utf-8",
            )
            ws = workspace.initialize_workspace(base / "ws")

            # 1. local_ai & routes/client_access report live fallback port 8776.
            with workspace.workspace_override(ws), workspace.local_data_override(local_data):
                with patch.object(local_ai, "config_statuses", return_value=[]):
                    st = local_ai.client_status()
                self.assertEqual("127.0.0.1:8776", st["security"]["console_listen"])
                cfg = local_ai.custom_client_config("chatgpt")
                self.assertEqual("http://127.0.0.1:8776/api/chatgpt-adapter", cfg["adapter_endpoint"])
                adapter_st = client_access_routes.api_chatgpt_adapter_status()
                self.assertEqual("http://127.0.0.1:8776/api/chatgpt-adapter", adapter_st["endpoint"])
                with patch.object(web, "knowledge_base_status", return_value={"connected": True, "vault_path": str(ws.root), "markdown_count": 0}), \
                     patch.object(web, "overview", return_value={"chunk_count": 0, "vector_count": 0}), \
                     patch.object(web, "chatgpt_adapter_status", wraps=web.chatgpt_adapter_status) as spy_adapter:
                    client_access_routes.api_bridge_status()
                self.assertEqual(8776, spy_adapter.call_args.args[0])

                # 2. web.health(None) falls back to active_console_port (8776) while keeping configured_port (8765).
                with patch("knowledge_bridge.core.local_model_status", return_value={"state": "unavailable"}):
                    health = web.health(None)
                self.assertEqual(8776, health["port"])
                self.assertEqual(8765, health["configured_port"])

                # 3. /api/lifecycle/restart strips KNOWLEDGE_BRIDGE_CONSOLE_PORT & KNOWLEDGE_BRIDGE_PROCESS_ROLE.
                captured_env = {}

                def fake_popen(cmd, **kwargs):
                    captured_env.update(kwargs.get("env") or {})
                    return MagicMock()

                with patch.dict(
                    os.environ,
                    {
                        "KNOWLEDGE_BRIDGE_CONSOLE_PORT": "8776",
                        "KNOWLEDGE_BRIDGE_PROCESS_ROLE": "console",
                        "KNOWLEDGE_BRIDGE_LAUNCH_ID": "abc",
                    },
                    clear=False,
                ), patch.object(web, "knowledge_base_status", return_value={"workspace_id": ws.workspace_id}), \
                     patch.object(web.subprocess, "Popen", side_effect=fake_popen):
                    res = web.api_lifecycle_action("restart", web.OwnerConfirmRequest(owner_confirmed=True))
                self.assertTrue(res["accepted"])
                self.assertNotIn("KNOWLEDGE_BRIDGE_CONSOLE_PORT", captured_env)
                self.assertNotIn("KNOWLEDGE_BRIDGE_PROCESS_ROLE", captured_env)
                self.assertNotIn("KNOWLEDGE_BRIDGE_LAUNCH_ID", captured_env)

            # 4. desktop_launcher.main() prefers start() returned port, else active_console_port(local_data), else settings.
            fake_returned = MagicMock()
            fake_returned.local_data = local_data
            fake_returned.settings.return_value = {"console": {"port": 8765}}
            fake_returned.start.return_value = {"status": "connected", "port": 8778}
            with patch.object(desktop_launcher, "Launcher", return_value=fake_returned), \
                 patch.object(desktop_launcher, "migrate_legacy_control_reference"), \
                 patch.object(desktop_launcher.webbrowser, "open") as open_mock, \
                 patch("sys.argv", ["jiedu", "start"]):
                self.assertEqual(0, desktop_launcher.main())
            open_mock.assert_called_once_with("http://127.0.0.1:8778/")

            fake_runtime_only = MagicMock()
            fake_runtime_only.local_data = local_data
            fake_runtime_only.settings.return_value = {"console": {"port": 8765}}
            fake_runtime_only.start.return_value = None
            with patch.object(desktop_launcher, "Launcher", return_value=fake_runtime_only), \
                 patch.object(desktop_launcher, "migrate_legacy_control_reference"), \
                 patch.object(desktop_launcher.webbrowser, "open") as open_mock, \
                 patch("sys.argv", ["jiedu", "start"]):
                self.assertEqual(0, desktop_launcher.main())
            open_mock.assert_called_once_with("http://127.0.0.1:8776/")

    def test_wo132c1_optional_component_dynamic_semantic_mount_and_pending_remove(self):
        import importlib.util
        from knowledge_bridge import core, package_layout

        saved_sys_path = list(sys.path)
        saved_mounted_paths = {k: set(v) for k, v in package_layout._MOUNTED_SEMANTIC_PATHS.items()}
        saved_mounted_by_prog = {k: set(v) for k, v in package_layout._MOUNTED_SEMANTIC_BY_PROGRAM.items()}
        try:
            with tempfile.TemporaryDirectory(prefix="jiedu-wo132c1-layout-") as tmp:
                base = Path(tmp)
                pkg = base / "app" / ".jiedu"
                program = pkg / "program"
                program.mkdir(parents=True)
                # Minimal package.json omitting optional keys (models, ocr, semantic, cache).
                (pkg / "package.json").write_text(
                    json.dumps({
                        "format_version": 1,
                        "layout": "jiedu-application-v1",
                        "program": "program",
                        "control": "control",
                        "evil": "../outside",
                        "drive_rel": "C:foo",
                        "root_rel": "\\foo",
                        "linked_dir": "linked_comp",
                    }),
                    encoding="utf-8",
                )

                # 1. optional_component never raises KeyError on missing optional keys & blocks escape/drive/root/links.
                self.assertEqual((pkg / "models").resolve(), package_layout.optional_component("models", program, "models"))
                self.assertEqual((pkg / "runtime" / "ocr").resolve(), package_layout.optional_component("ocr", program, "runtime/ocr"))
                self.assertEqual((pkg / "runtime" / "semantic").resolve(), package_layout.optional_component("semantic", program, "runtime/semantic"))
                self.assertIsNone(package_layout.optional_component("missing_no_default", program))
                self.assertIsNone(package_layout.optional_component("evil", program))
                self.assertIsNone(package_layout.optional_component("drive_rel", program))
                self.assertIsNone(package_layout.optional_component("root_rel", program))

                # Symlink / junction guard on optional_component & configure_environment (never bypasses via or (control / ...)).
                link_target = base / "outside_link_target"
                link_target.mkdir()
                linked_comp = pkg / "linked_comp"
                created_junction = False
                if os.name == "nt":
                    mk = subprocess.run(
                        ["cmd", "/c", "mklink", "/J", str(linked_comp), str(link_target)],
                        capture_output=True, text=True, check=False,
                    )
                    created_junction = mk.returncode == 0 and linked_comp.exists()
                if created_junction:
                    try:
                        self.assertIsNone(package_layout.optional_component("linked_dir", program))
                    finally:
                        if linked_comp.exists():
                            os.rmdir(linked_comp)
                else:
                    orig_is_link = package_layout._is_link_or_junction
                    with patch.object(
                        package_layout,
                        "_is_link_or_junction",
                        side_effect=lambda p: True if p.name == "linked_comp" else orig_is_link(p),
                    ):
                        self.assertIsNone(package_layout.optional_component("linked_dir", program))

                pkg_bad_env = base / "app_bad_env" / ".jiedu"
                prog_bad_env = pkg_bad_env / "program"
                prog_bad_env.mkdir(parents=True)
                (pkg_bad_env / "package.json").write_text(
                    json.dumps({
                        "format_version": 1,
                        "layout": "jiedu-application-v1",
                        "program": "program",
                        "control": "control",
                        "cache": "../outside_cache",
                        "models": "C:outside_models",
                    }),
                    encoding="utf-8",
                )
                with patch.object(package_layout, "package_root", return_value=pkg_bad_env), \
                     patch.dict(os.environ, {}, clear=False) as env_copy:
                    for key in ("HF_HOME", "TORCH_HOME", "TORCHINDUCTOR_CACHE_DIR", "XDG_CACHE_HOME", "TEMP", "TMP"):
                        env_copy.pop(key, None)
                    package_layout.configure_environment()
                    self.assertFalse((pkg_bad_env / "cache").exists())
                    for key in ("HF_HOME", "TORCH_HOME", "TORCHINDUCTOR_CACHE_DIR", "XDG_CACHE_HOME", "TEMP", "TMP"):
                        self.assertNotIn(key, env_copy)

                # 2. mount_semantic_runtime mounts site-packages (and .pth extra dir); missing mount for another
                #    program_root (including None) NEVER evicts existing mounts; .pending-remove unmounts & disables!
                sem_root = pkg / "runtime" / "semantic"
                site_dir = sem_root / "site-packages"
                extra_dir = site_dir / "extra_vendor"
                extra_dir.mkdir(parents=True)
                (site_dir / "wo132c1_probe_mod.py").write_text("VALUE = 42\n", encoding="utf-8")
                (extra_dir / "wo132c1_pth_mod.py").write_text("PTH_VAL = 99\n", encoding="utf-8")
                (site_dir / "extra.pth").write_text("extra_vendor\n", encoding="utf-8")

                mounted = package_layout.mount_semantic_runtime(program)
                self.assertEqual(site_dir.resolve(), mounted)
                self.assertIsNotNone(importlib.util.find_spec("wo132c1_probe_mod"))
                self.assertIsNotNone(importlib.util.find_spec("wo132c1_pth_mod"))

                # Calling mount_semantic_runtime(None) or another empty program_root must preserve `program`'s mount.
                self.assertIsNone(package_layout.mount_semantic_runtime(None))
                self.assertIsNone(package_layout.mount_semantic_runtime(prog_bad_env))
                self.assertIsNotNone(importlib.util.find_spec("wo132c1_probe_mod"))
                self.assertIsNotNone(importlib.util.find_spec("wo132c1_pth_mod"))

                # Writing .pending-remove makes semantic_runtime_root / site_packages / available all False & unmounts sys.path.
                marker = sem_root / ".pending-remove"
                marker.write_text("pending\n", encoding="utf-8")
                self.assertIsNone(package_layout.semantic_runtime_root(program))
                self.assertIsNone(package_layout.semantic_runtime_site_packages(program))
                self.assertFalse(package_layout.semantic_runtime_available(program))
                self.assertIsNone(importlib.util.find_spec("wo132c1_probe_mod"))
                self.assertIsNone(importlib.util.find_spec("wo132c1_pth_mod"))

                # Removing .pending-remove restores mount; explicit unmount removes cleanly.
                marker.unlink()
                self.assertEqual(site_dir.resolve(), package_layout.mount_semantic_runtime(program))
                self.assertIsNotNone(importlib.util.find_spec("wo132c1_probe_mod"))
                self.assertTrue(package_layout.unmount_semantic_runtime(program))
                self.assertIsNone(importlib.util.find_spec("wo132c1_probe_mod"))

                # 3. core.bundled_model_path resolves .jiedu/models/bge-m3 (safetensors/bin) and skips .pending-remove.
                model_dir = pkg / "models" / "bge-m3"
                model_dir.mkdir(parents=True)
                (model_dir / "config.json").write_text("{}", encoding="utf-8")
                (model_dir / "modules.json").write_text("[]", encoding="utf-8")
                (model_dir / "model.safetensors").write_bytes(b"safetensors")
                with patch.object(core, "ROOT", program), patch.dict(core.CFG, {"model_name": "BAAI/bge-m3"}):
                    self.assertEqual(model_dir.resolve(), core.bundled_model_path())
                    (model_dir / ".pending-remove").write_text("remove\n", encoding="utf-8")
                    self.assertIsNone(core.bundled_model_path())

                # 4. Runtime hot-install: directly calling context_retrieval.context_status() triggers lazy mount
                #    with real semantic package names; .pending-remove never imports numpy DLL!
                hot_script = f"""
import importlib.machinery
import importlib.util
import json
import os
import sys
from pathlib import Path
from unittest.mock import patch

repo = Path({str(web.ROOT.resolve())!r}).resolve()
sys.path = [
    p for p in sys.path
    if not (p and (Path(p) / "knowledge_bridge" / "__init__.py").is_file() and Path(p).resolve() != repo)
]
sys.path.insert(0, str(repo))

base = Path({str(base.resolve())!r})
hot_pkg = base / "hot_app" / ".jiedu"
hot_prog = hot_pkg / "program"
hot_prog.mkdir(parents=True)
(hot_pkg / "package.json").write_text(json.dumps({{
    "format_version": 1,
    "layout": "jiedu-application-v1",
    "program": "program",
    "control": "control",
}}), encoding="utf-8")
sem_root = hot_pkg / "runtime" / "semantic"
sem_site = sem_root / "site-packages"
SEM_PKGS = {{"numpy", "lancedb", "torch", "sentence_transformers"}}

class IsolateSemanticFinder:
    def find_spec(self, fullname, path=None, target=None):
        top = fullname.split(".", 1)[0]
        if top not in SEM_PKGS:
            return None
        allowed = []
        for entry in sys.path:
            if not entry:
                continue
            try:
                if Path(entry).resolve().is_relative_to(sem_root.resolve()):
                    allowed.append(entry)
            except OSError:
                pass
        if allowed:
            spec = importlib.machinery.PathFinder.find_spec(fullname, allowed)
            if spec is not None:
                return spec
        raise ModuleNotFoundError(fullname)

sys.meta_path.insert(0, IsolateSemanticFinder())

from knowledge_bridge import context_retrieval, package_layout, workspace

ws = workspace.initialize_workspace(base / "hot_ws")
ev = ws.index_root("evidence")
ev.mkdir(parents=True, exist_ok=True)
(ev / "context-windows.json").write_text(json.dumps([{{"window_id": "ctx:1"}}]), encoding="utf-8")
(ev / "context-windows.npy").write_bytes(b"fake-npy")

orig_pkg_root = package_layout.package_root
with workspace.runtime_workspace_override(ws), \\
     patch.object(package_layout, "package_root", side_effect=lambda pr=None: hot_pkg if pr is None else orig_pkg_root(pr)):
    # Before hot-install: context_status returns extension_required=True.
    st_before = context_retrieval.context_status()
    assert st_before["ready"] is False, st_before
    assert st_before["extension_required"] is True, st_before
    assert "numpy" not in sys.modules

    # Hot-install semantic packages into runtime/semantic/site-packages WITHOUT manually calling mount_semantic_runtime().
    sem_site.mkdir(parents=True)
    for mod in SEM_PKGS:
        (sem_site / f"{{mod}}.py").write_text("HOT_INSTALLED = True\\n", encoding="utf-8")

    # Confirm numpy is still NOT discoverable before context_status() triggers lazy mount.
    try:
        spec_before_mount = importlib.util.find_spec("numpy")
    except ModuleNotFoundError:
        spec_before_mount = None
    assert spec_before_mount is None

    # Directly calling context_status() triggers lazy mount and sees ready=True without importing numpy!
    st_after = context_retrieval.context_status()
    assert st_after["ready"] is True, st_after
    assert "extension_required" not in st_after, st_after
    assert any(Path(p).resolve() == sem_site.resolve() for p in sys.path if p), sys.path
    assert "numpy" not in sys.modules

    # Dropping .pending-remove unmounts & blocks build_context_index/context_search BEFORE _numpy_or_none()!
    (sem_root / ".pending-remove").write_text("pending\\n", encoding="utf-8")
    with patch.object(context_retrieval, "_numpy_or_none", side_effect=AssertionError("must not import numpy under .pending-remove")):
        st_pending = context_retrieval.context_status()
        assert st_pending["ready"] is False, st_pending
        assert st_pending["extension_required"] is True, st_pending
        assert context_retrieval.build_context_index()["status"] == "extension_required"
        assert context_retrieval.context_search([1.0, 0.0]) == []
    assert not any(Path(p).resolve() == sem_site.resolve() for p in sys.path if p), sys.path
    assert "numpy" not in sys.modules
print("HOT_LAZY_MOUNT_OK")
"""
                hot_env = {
                    **os.environ,
                    "KNOWLEDGE_BRIDGE_LOCAL_DATA": str(base / "hot_local_data"),
                    "KNOWLEDGE_BRIDGE_OFFLINE": "1",
                    "HF_HUB_OFFLINE": "1",
                    "TRANSFORMERS_OFFLINE": "1",
                    "PYTHONNOUSERSITE": "1",
                    "PYTHONUTF8": "1",
                }
                hot_res = subprocess.run(
                    [sys.executable, "-B", "-c", hot_script],
                    capture_output=True, text=True, timeout=60, env=hot_env,
                )
                self.assertEqual(0, hot_res.returncode, f"stdout:\n{hot_res.stdout}\nstderr:\n{hot_res.stderr}")
                self.assertIn("HOT_LAZY_MOUNT_OK", hot_res.stdout)
        finally:
            sys.path[:] = saved_sys_path
            package_layout._MOUNTED_SEMANTIC_PATHS.clear()
            package_layout._MOUNTED_SEMANTIC_PATHS.update(saved_mounted_paths)
            package_layout._MOUNTED_SEMANTIC_BY_PROGRAM.clear()
            package_layout._MOUNTED_SEMANTIC_BY_PROGRAM.update(saved_mounted_by_prog)
            import importlib
            importlib.invalidate_caches()


if __name__ == "__main__":
    unittest.main()
