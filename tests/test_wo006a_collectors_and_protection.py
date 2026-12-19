"""WO-006a Batch 2 regression tests: collector backoff/wake, Hermes stop-write, auto-lock, and protected storage."""
from __future__ import annotations

import hashlib
import json
import logging
import os
import sqlite3
import tempfile
import threading
import time
import unittest
from contextlib import closing
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from knowledge_bridge import (
    claude_source_adapter,
    codex_source_adapter,
    cursor_source_adapter,
    doubao_session_adapter,
    dsh_source_adapter,
    four_local_collectors,
    hermes_session_adapter as ha,
    protected_storage as ps,
    source_adapters as sa,
    source_control,
    web,
)
from knowledge_bridge.client_access import ClientIdentityRegistry, ClientPermissionService
from knowledge_bridge.client_pairing import PairingTransactionManager
from knowledge_bridge.protected_storage import (
    EncryptedProtectedStorageProvider,
    ProtectedIntegrityError,
)
from knowledge_bridge.protection_control import ProtectionLifecycleManager
from knowledge_bridge.storage import (
    StorageAuthorization,
    StorageOperation,
    StorageUnavailableError,
)
from knowledge_bridge.workspace import initialize_workspace


PASSPHRASE = "fictional-wo006a-passphrase-2026"
TEST_KDF = {
    "name": "argon2id",
    "iterations": 2,
    "lanes": 1,
    "memory_cost_kib": 19 * 1024,
    "length": 32,
}
AUTH_RW = StorageAuthorization.allow(
    StorageOperation.WRITE_ORIGINAL,
    StorageOperation.READ,
    StorageOperation.LIST,
    StorageOperation.VERIFY,
    StorageOperation.DELETE,
    owner_confirmed=True,
    reason="wo006a-test",
)


class _FakeClock:
    def __init__(self, start: float = 100.0):
        self.value = float(start)

    def __call__(self) -> float:
        return self.value

    def advance(self, seconds: float) -> None:
        self.value += float(seconds)


class _ListHandler(logging.Handler):
    def __init__(self) -> None:
        super().__init__()
        self.records: list[logging.LogRecord] = []

    def emit(self, record: logging.LogRecord) -> None:
        self.records.append(record)


class HermesSilentStopWriteTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.state = self.root / "hermes-adapter.json"
        self.missing_db = self.root / "absent-hermes" / "state.db"
        self.old_worker = ha._worker_thread
        self.old_error = ha._worker_error
        self.addCleanup(self._restore)

    def _restore(self) -> None:
        ha._worker_thread = self.old_worker
        ha._worker_error = self.old_error

    def test_fresh_absent_db_zero_disk_writes_zero_logs_and_probe_clean(self) -> None:
        handler = _ListHandler()
        ha._logger.addHandler(handler)
        self.addCleanup(ha._logger.removeHandler, handler)
        save_calls: list[dict] = []
        orig_save = ha._save

        def _spy_save(data):
            save_calls.append(dict(data))
            return orig_save(data)

        with patch.object(ha, "STATE", self.state), \
             patch.object(ha, "selected_db_path", return_value=self.missing_db), \
             patch.object(ha, "list_sessions", return_value=[]), \
             patch.object(ha, "_save", side_effect=_spy_save):
            for _ in range(10):
                init_res = ha.initialize(self.missing_db)
                sync_res = ha.sync_once(self.missing_db)
                self.assertEqual("source_absent", init_res["status"])
                self.assertEqual("source_absent", sync_res["status"])
                self.assertIsNone(sync_res["last_error"])
            self.assertEqual([], save_calls)
            self.assertFalse(self.state.exists())
            self.assertEqual([], handler.records)
            self.assertIsNone(ha._worker_error)
            self.assertEqual("source_absent", ha.status()["status"])
            self.assertEqual("source_absent", ha.summary_status()["status"])
            self.assertFalse(ha.is_active_or_configured(self.missing_db))
            probe = sa._hermes_probe()
            self.assertEqual("source_unavailable", probe["state"])
            self.assertEqual("未发现来源", probe["saved"]["last_result"])

    def test_legacy_error_transitions_once_then_zero_writes_forever(self) -> None:
        handler = _ListHandler()
        ha._logger.addHandler(handler)
        self.addCleanup(ha._logger.removeHandler, handler)
        self.state.write_text(
            json.dumps({
                "cursor": None,
                "status": "error",
                "last_error": "unable to open database file",
                "last_sync": "2026-01-01T00:00:00+00:00",
                "synced_messages": 0,
            }),
            encoding="utf-8",
        )
        ha._worker_error = "OperationalError: unable to open database file"
        save_calls: list[dict] = []
        orig_save = ha._save

        def _spy_save(data):
            save_calls.append(dict(data))
            return orig_save(data)

        with patch.object(ha, "STATE", self.state), \
             patch.object(ha, "selected_db_path", return_value=self.missing_db), \
             patch.object(ha, "_save", side_effect=_spy_save):
            first = ha.sync_once(self.missing_db)
            self.assertEqual("source_absent", first["status"])
            self.assertIsNone(first["last_error"])
            self.assertIsNone(ha._worker_error)
            self.assertEqual(1, len(save_calls))
            for _ in range(25):
                nxt = ha.sync_once(self.missing_db)
                self.assertEqual("source_absent", nxt["status"])
                self.assertIsNone(nxt["last_error"])
            self.assertEqual(1, len(save_calls))
            self.assertEqual([], handler.records)

    def test_explicit_paused_takes_precedence_over_source_absent(self) -> None:
        self.state.write_text(
            json.dumps({
                "cursor": 5,
                "paused": True,
                "status": "paused",
                "last_error": None,
                "synced_messages": 3,
            }),
            encoding="utf-8",
        )
        save_calls: list[dict] = []
        orig_save = ha._save

        def _spy_save(data):
            save_calls.append(dict(data))
            return orig_save(data)

        with patch.object(ha, "STATE", self.state), \
             patch.object(ha, "selected_db_path", return_value=self.missing_db), \
             patch.object(ha, "_save", side_effect=_spy_save):
            r_init = ha.initialize(self.missing_db)
            r_sync = ha.sync_once(self.missing_db)
            self.assertEqual("paused", r_init["status"])
            self.assertEqual("paused", r_sync["status"])
            self.assertTrue(r_sync["paused"])
            self.assertEqual([], save_calls)


class CollectorBackoffAndWakeTests(unittest.TestCase):
    def test_backoff_ladder_10_60_300_across_all_seven_collectors(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            ws = initialize_workspace(root / "vault")

            def _capture_delays(run_fn, expected_source: str, patches: list) -> list[float]:
                recorded: list[float] = []
                stop = sa.make_collector_stop_event(expected_source)

                def _fake_wait(source, stop_event, timeout, *, since_generation=None):
                    recorded.append(float(timeout))
                    if len(recorded) >= 4:
                        stop.set()
                    return False

                stack = [patch.object(sa, "collector_wait", side_effect=_fake_wait), *patches]
                for p in stack:
                    p.start()
                try:
                    run_fn(stop)
                finally:
                    for p in reversed(stack):
                        p.stop()
                return recorded

            # 1. Hermes (source_absent)
            missing_db = root / "no-hermes" / "state.db"
            delays = _capture_delays(
                lambda stop: ha.run(interval=2.0, stop_event=stop, db_path=missing_db),
                "hermes",
                [patch.object(ha, "STATE", root / "hermes-state.json")],
            )
            self.assertEqual([10.0, 60.0, 300.0, 300.0], delays)

            # 2. Codex (paused)
            fake_codex = SimpleNamespace(
                codex_home=root / "no-codex",
                sync=lambda **kw: {"status": "paused", "enabled": False, "saved_messages": 0},
            )
            delays = _capture_delays(
                lambda stop: codex_source_adapter.run(interval=2.0, stop_event=stop),
                "codex",
                [patch.object(codex_source_adapter, "CodexSourceAdapter", return_value=fake_codex)],
            )
            self.assertEqual([10.0, 60.0, 300.0, 300.0], delays)

            # 3. Doubao (source_not_found)
            fake_doubao = SimpleNamespace(
                sync_once=lambda: {"status": "source_not_found", "source_found": False},
            )
            delays = _capture_delays(
                lambda stop: doubao_session_adapter.run(interval_seconds=5.0, stop_event=stop),
                "doubao",
                [
                    patch.object(doubao_session_adapter, "_adapter", return_value=fake_doubao),
                    patch.object(
                        doubao_session_adapter,
                        "default_cache_paths",
                        return_value=(root / "no-ldb", root / "no-blob"),
                    ),
                ],
            )
            self.assertEqual([10.0, 60.0, 300.0, 300.0], delays)

            # 4. DSH (paused)
            fake_dsh = SimpleNamespace(
                root=root / "no-dsh",
                _load=lambda: {"policy": "paused"},
            )
            delays = _capture_delays(
                lambda stop: dsh_source_adapter.run(interval=5.0, stop_event=stop),
                "dsh",
                [patch.object(dsh_source_adapter, "DSHSourceAdapter", return_value=fake_dsh)],
            )
            self.assertEqual([10.0, 60.0, 300.0, 300.0], delays)

            # 5. Claude (paused)
            fake_claude = SimpleNamespace(_load=lambda: {"policy": "paused"})
            delays = _capture_delays(
                lambda stop: claude_source_adapter.run(interval=10.0, stop_event=stop),
                "claude",
                [patch.object(claude_source_adapter, "ClaudeSourceAdapter", return_value=fake_claude)],
            )
            self.assertEqual([10.0, 60.0, 300.0, 300.0], delays)

            # 6. Cursor (paused)
            fake_cursor = SimpleNamespace(
                database=root / "no-cursor.vscdb",
                _load=lambda: {"policy": "paused"},
            )
            delays = _capture_delays(
                lambda stop: cursor_source_adapter.run(interval=10.0, stop_event=stop),
                "cursor",
                [patch.object(cursor_source_adapter, "CursorSourceAdapter", return_value=fake_cursor)],
            )
            self.assertEqual([10.0, 60.0, 300.0, 300.0], delays)

            # 7. Four local collectors (all paused)
            fake_four = SimpleNamespace(
                _load=lambda: {"policy": "paused"},
                _paths=lambda: (root / "no-four.db", None),
            )
            delays = _capture_delays(
                lambda stop: four_local_collectors.run(interval=10.0, stop_event=stop),
                "four_local",
                [patch.object(four_local_collectors, "LocalCompletedCollector", return_value=fake_four)],
            )
            self.assertEqual([10.0, 60.0, 300.0, 300.0], delays)
            self.assertTrue(ws.initialized)

    def test_make_collector_stop_event_and_plain_event_never_hang_300s(self) -> None:
        # 1. make_collector_stop_event exits 300s backoff sleep in < 0.1s
        stop = sa.make_collector_stop_event("hermes")
        entered = threading.Event()
        calls = {"n": 0}

        def _absent_sync(_db):
            calls["n"] += 1
            entered.set()
            return {"status": "source_absent", "last_error": None}

        with patch.object(ha, "sync_once", side_effect=_absent_sync):
            worker = threading.Thread(target=ha.run, args=(5.0, stop, "absent.db"), daemon=True)
            worker.start()
            self.assertTrue(entered.wait(1.0))
            time.sleep(0.03)
            t0 = time.perf_counter()
            stop.set()
            worker.join(1.0)
            elapsed = time.perf_counter() - t0
            self.assertFalse(worker.is_alive())
            self.assertLess(elapsed, 0.15)

        # 2. Plain threading.Event also exits 300s backoff sleep in <= 0.35s (never hangs)
        plain = threading.Event()
        entered2 = threading.Event()

        def _absent_sync2(_db):
            entered2.set()
            return {"status": "source_absent", "last_error": None}

        with patch.object(ha, "sync_once", side_effect=_absent_sync2):
            worker2 = threading.Thread(target=ha.run, args=(5.0, plain, "absent.db"), daemon=True)
            worker2.start()
            self.assertTrue(entered2.wait(1.0))
            time.sleep(0.03)
            t0 = time.perf_counter()
            plain.set()
            worker2.join(1.0)
            elapsed2 = time.perf_counter() - t0
            self.assertFalse(worker2.is_alive())
            self.assertLess(elapsed2, 0.4)

        # 3. Verify web.py top-level 7 collector stop events are _CollectorStopEvent instances
        for attr in (
            "_adapter_stop",
            "_codex_adapter_stop",
            "_doubao_adapter_stop",
            "_dsh_adapter_stop",
            "_claude_adapter_stop",
            "_cursor_adapter_stop",
            "_four_adapter_stop",
        ):
            self.assertIsInstance(getattr(web, attr), sa._CollectorStopEvent)

    def test_lost_wakeup_guard_and_immediate_wake_under_1s(self) -> None:
        # Wake arriving DURING sync_once must NOT be lost when entering collector_wait
        stop = sa.make_collector_stop_event("dsh")
        calls = {"n": 0}
        first_entered = threading.Event()
        second_entered = threading.Event()

        def _load():
            calls["n"] += 1
            if calls["n"] == 1:
                first_entered.set()
                sa.collector_wake("dsh")  # Wake arrives mid-tick before collector_wait
            else:
                second_entered.set()
                stop.set()
            return {"policy": "paused"}

        fake_dsh = SimpleNamespace(root=Path("nonexistent"), _load=_load)
        with patch.object(dsh_source_adapter, "DSHSourceAdapter", return_value=fake_dsh):
            t0 = time.perf_counter()
            worker = threading.Thread(target=dsh_source_adapter.run, args=(5.0, stop), daemon=True)
            worker.start()
            self.assertTrue(first_entered.wait(1.0))
            self.assertTrue(second_entered.wait(1.0))
            worker.join(1.0)
            self.assertLess(time.perf_counter() - t0, 0.5)
            self.assertEqual(2, calls["n"])

        # Sub-source alias ('workbuddy') wakes 'four_local' sleeping in backoff within < 1s
        stop_four = sa.make_collector_stop_event("four_local")
        ticks = {"n": 0}
        tick1 = threading.Event()
        tick2 = threading.Event()

        class _FakeFour:
            def __init__(self, source):
                self.source = source

            def _load(self):
                if self.source == "antigravity":
                    ticks["n"] += 1
                    if ticks["n"] == 1:
                        tick1.set()
                    elif ticks["n"] >= 2:
                        tick2.set()
                        stop_four.set()
                return {"policy": "paused"}

            def _paths(self):
                return Path("nonexistent.db"), None

        with patch.object(four_local_collectors, "LocalCompletedCollector", _FakeFour):
            worker = threading.Thread(target=four_local_collectors.run, args=(10.0, stop_four), daemon=True)
            worker.start()
            self.assertTrue(tick1.wait(1.0))
            time.sleep(0.04)
            t0 = time.perf_counter()
            sa.collector_wake("workbuddy")
            self.assertTrue(tick2.wait(1.0))
            elapsed = time.perf_counter() - t0
            worker.join(1.0)
            self.assertLess(elapsed, 0.5)

    def test_four_collector_wake_entrypoints(self) -> None:
        from fastapi.testclient import TestClient

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            ws = initialize_workspace(root / "vault")
            reg = ClientIdentityRegistry(ws, root / "machine")
            perm = ClientPermissionService(reg)
            mgr = SimpleNamespace(
                _lock=threading.RLock(),
                protection_session_id="p-wake",
                storage_enabled=False,
                expire_if_needed=lambda: None,
                note_protected_activity=lambda: None,
            )

            # Entrypoint 1 & 4: routes/archives_sources configure + manual retry + sync
            woken: list[str | None] = []
            orig_wake = sa.collector_wake

            def _spy_wake(source=None):
                woken.append(source)
                return orig_wake(source)

            fake_collector = SimpleNamespace(
                configure=lambda policy, selected, owner_confirmed=False: {"enabled": policy != "paused", "policy": policy},
                status=lambda: {"enabled": True, "policy": "all"},
                sync=lambda **kw: {"saved_this_sync": 0},
            )
            fake_raw = {"sources": [{"id": "dsh", "last_error": None}], "detected_source_ids": [], "generated_at": ""}
            web._STATUS_CACHE.invalidate()
            with patch.object(sa, "collector_wake", side_effect=_spy_wake), \
                 patch.object(web, "active_workspace", return_value=ws), \
                 patch.object(web, "_owner_read"), \
                 patch.object(web, "_owner"), \
                 patch.object(web, "_same_origin"), \
                 patch.object(web, "_client_services", return_value=(reg, perm)), \
                 patch.object(web, '_protection_manager', return_value=mgr), \
                 patch.object(web, "_cached_local_sources_raw", return_value=fake_raw), \
                 patch.object(web, "_local_chat_collector", return_value=fake_collector), \
                 patch.object(web.app.state, "knowledge_objects", object(), create=True), \
                 patch.object(web.app.state, "update_coordinator", None, create=True):
                client = TestClient(web.app, client=("127.0.0.1", 51099))
                # Entrypoint 1: configure endpoint
                r_cfg = client.post(
                    "/api/local-chat-collectors/dsh/configure",
                    json={"policy": "all", "selected_session_ids": [], "owner_confirmed": True},
                )
                self.assertEqual(200, r_cfg.status_code, r_cfg.text)
                self.assertIn("dsh", woken)
                woken.clear()

                # Entrypoint 4: manual retry + manual sync endpoints
                r_retry = client.post("/api/local-sources/dsh/retry", json={})
                self.assertEqual(200, r_retry.status_code, r_retry.text)
                self.assertIn("dsh", woken)
                woken.clear()

                r_sync = client.post(
                    "/api/local-chat-collectors/workbuddy/sync",
                    json={"owner_confirmed": True},
                )
                self.assertEqual(200, r_sync.status_code, r_sync.text)
                self.assertIn("workbuddy", woken)
                woken.clear()
            web._STATUS_CACHE.close()

            # Entrypoint 1b: source_control.resume_existing
            fake_adapter = SimpleNamespace(configure=lambda *a, **k: {"policy": "all"})
            fake_preview = {"fingerprint": "ok", "scope_fingerprint": "s", "state_fingerprint": "st"}
            with patch.object(sa, "collector_wake", side_effect=_spy_wake), \
                 patch.object(
                     source_control,
                     "_source",
                     return_value=(fake_adapter, {"resume_policy": "all", "selected_session_ids": []}, fake_preview),
                 ):
                res = source_control.resume_existing("dsh", ws, expected=fake_preview)
                self.assertEqual("resumed", res["state"])
                self.assertIn("dsh", woken)
            woken.clear()

            # Entrypoint 2: client_pairing._ensure_existing_collection wakes collector
            pairing = PairingTransactionManager(reg, perm)
            with patch.object(sa, "collector_wake", side_effect=_spy_wake), \
                 patch("knowledge_bridge.client_pairing.collector_wake", side_effect=_spy_wake), \
                 patch.object(codex_source_adapter.CodexSourceAdapter, "enable_for_first_pairing", return_value=True):
                outcome = pairing._ensure_existing_collection("codex")
                self.assertEqual("enabled", outcome)
                self.assertIn("codex", woken)
            woken.clear()

            # Entrypoint 3: client_access.mark_read_success first verified read wakes collector (<1s)
            created = reg.create("wb_client", "WorkBuddy", "workbuddy", "stdio")
            ident = reg.authenticate("wb_client", created["secret"])
            wb_state_path = ws.sync / "workbuddy-source-adapter.json"
            self.assertFalse(wb_state_path.exists())

            def _fake_configure(self_adapter, policy, selected=(), *, owner_confirmed=False, only_if_absent=False):
                self_adapter.state_path.parent.mkdir(parents=True, exist_ok=True)
                self_adapter.state_path.write_text(json.dumps({"policy": policy, "sessions": {}}), encoding="utf-8")
                return {"policy": policy}

            with patch.object(sa, "collector_wake", side_effect=_spy_wake), \
                 patch.object(four_local_collectors.LocalCompletedCollector, "configure", _fake_configure):
                reg.mark_read_success(ident, "formal", "knowledge_search")
                self.assertEqual(["workbuddy"], woken)
                # Second read after state exists MUST NOT spam collector_wake
                woken.clear()
                reg.mark_read_success(ident, "formal", "knowledge_search")
                self.assertEqual([], woken)


class AutoLockOnDemandWaitTests(unittest.TestCase):
    def test_no_deadline_zero_polling_and_fast_close(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            ws = initialize_workspace(root / "workspace")
            mgr = ProtectionLifecycleManager(
                ws,
                settings_path=root / "machine" / "protection-control.json",
                default_auto_lock_seconds=0,
                minimum_auto_lock_seconds=1,
                initialization_kdf_parameters=TEST_KDF,
            )
            expire_calls = {"n": 0}
            orig_expire = mgr.expire_if_needed

            def _counted_expire():
                expire_calls["n"] += 1
                return orig_expire()

            with patch.object(mgr, "expire_if_needed", side_effect=_counted_expire):
                mgr.start_auto_lock_worker(interval_seconds=0.05)
                time.sleep(0.35)
                # Without an active deadline, the worker runs once then parks on Condition.wait()
                self.assertLessEqual(expire_calls["n"], 2)
                t0 = time.perf_counter()
                mgr.close()
                self.assertLess(time.perf_counter() - t0, 0.25)
                self.assertFalse(mgr._worker.is_alive())

    def test_real_clock_auto_lock_precision_under_1s_and_max_30s_slice(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            ws = initialize_workspace(root / "workspace")
            mgr = ProtectionLifecycleManager(
                ws,
                settings_path=root / "machine" / "protection-control.json",
                default_auto_lock_seconds=0,
                minimum_auto_lock_seconds=1,
                initialization_kdf_parameters=TEST_KDF,
            )
            try:
                _, owner = mgr.initialize(PASSPHRASE)
                # Verify 60s auto-lock caps wait slice at 30.0s (not 0.5s busy polling)
                wait_timeouts: list[float | None] = []
                orig_wait = mgr._wake.wait

                def _spy_wait(timeout=None):
                    wait_timeouts.append(timeout)
                    return orig_wait(timeout=timeout)

                with patch.object(mgr._wake, "wait", side_effect=_spy_wait):
                    mgr.start_auto_lock_worker(interval_seconds=0.5)
                    time.sleep(0.05)
                    mgr.set_auto_lock(60, owner.session_token, owner.csrf_token)
                    time.sleep(0.08)
                    bounded = [t for t in wait_timeouts if t is not None]
                    self.assertTrue(bounded, f"expected bounded wait, got {wait_timeouts}")
                    self.assertGreater(bounded[-1], 25.0)
                    self.assertLessEqual(bounded[-1], 30.0)

                    # Now switch to 1-second real deadline and verify accuracy < 1s
                    t_set = time.monotonic()
                    mgr.set_auto_lock(1, owner.session_token, owner.csrf_token)
                    locked_at = None
                    deadline = time.monotonic() + 2.5
                    while time.monotonic() < deadline:
                        if mgr.provider.status().lifecycle_state == "locked":
                            locked_at = time.monotonic()
                            break
                        time.sleep(0.02)
                    self.assertIsNotNone(locked_at)
                    elapsed = locked_at - t_set
                    self.assertGreaterEqual(elapsed, 0.9)
                    self.assertLess(abs(elapsed - 1.0), 0.5)
            finally:
                mgr.close()

    def test_fake_clock_auto_lock_worker_remains_responsive(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            ws = initialize_workspace(root / "workspace")
            clock = _FakeClock(1000.0)
            mgr = ProtectionLifecycleManager(
                ws,
                settings_path=root / "machine" / "protection-control.json",
                clock=clock,
                default_auto_lock_seconds=0,
                minimum_auto_lock_seconds=1,
                initialization_kdf_parameters=TEST_KDF,
            )
            try:
                _, owner = mgr.initialize(PASSPHRASE)
                mgr.start_auto_lock_worker(interval_seconds=0.05)
                mgr.set_auto_lock(60, owner.session_token, owner.csrf_token)
                clock.advance(61.0)
                t0 = time.perf_counter()
                while time.perf_counter() - t0 < 1.0:
                    if mgr.provider.status().lifecycle_state == "locked":
                        break
                    time.sleep(0.02)
                self.assertEqual("locked", mgr.provider.status().lifecycle_state)
            finally:
                mgr.close()


class ProtectedStorageCacheToleranceAndHkdfTests(unittest.TestCase):
    def _create_400_objects_fast(self, provider: EncryptedProtectedStorageProvider, count: int = 400) -> list[str]:
        """Populate valid encrypted 64-hex object directories with real sealed manifests."""
        aesgcm, token_key, _ = provider._enum_key_snapshot()
        ids = []
        for idx in range(count):
            oid = f"bench/obj-{idx:04d}"
            token = provider._token_with_key(token_key, oid)
            folder = provider._object_dir_from_token(token)
            (folder / "chunks").mkdir(parents=True, exist_ok=True)
            manifest = {
                "format": "JIEDU_PROTECTED_OBJECT",
                "format_version": ps.OBJECT_FORMAT_VERSION,
                "object_id": oid,
                "object_token": token,
                "object_version": f"v{idx}",
                "plaintext_sha256": hashlib.sha256(oid.encode()).hexdigest(),
                "plaintext_size": 0,
                "chunk_size": ps.DEFAULT_CHUNK_SIZE,
                "chunks": [],
                "created_at": "2026-01-01T00:00:00+00:00",
            }
            nonce = os.urandom(ps.NONCE_BYTES)
            ct = aesgcm.encrypt(nonce, ps._canonical(manifest), provider._manifest_aad(token))
            (folder / "manifest.bin").write_bytes(nonce + ct)
            ids.append(oid)
        provider.invalidate_count_cache()
        return ids

    def test_400_objects_status_under_10ms_and_cache_invalidation(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            ws = initialize_workspace(root / "workspace")
            mgr = ProtectionLifecycleManager(
                ws,
                settings_path=root / "machine" / "protection-control.json",
                minimum_auto_lock_seconds=1,
                initialization_kdf_parameters=TEST_KDF,
            )
            try:
                _, owner = mgr.initialize(PASSPHRASE)
                self._create_400_objects_fast(mgr.provider, 400)

                # First call warms the 64-hex count cache without decrypting any manifest
                with patch.object(mgr.provider, "_open_manifest", side_effect=AssertionError("status must not decrypt")), \
                     patch.object(mgr.provider, "list_objects", side_effect=AssertionError("status must not call list_objects")):
                    st1 = mgr.status(owner.session_token)
                    self.assertEqual(400, st1["protected_object_count"])
                    self.assertEqual(0, st1["corrupt_object_count"])
                    self.assertTrue(st1["has_protected_objects"])

                    # Steady-state cached status() over 400 objects MUST be < 10 ms
                    t0 = time.perf_counter()
                    st2 = mgr.status(owner.session_token)
                    elapsed_ms = (time.perf_counter() - t0) * 1000.0
                    self.assertEqual(400, st2["protected_object_count"])
                    self.assertLess(elapsed_ms, 10.0, f"expected < 10 ms, got {elapsed_ms:.2f} ms")

                # Write invalidates cache immediately -> 401
                mgr.provider.write_original("live/extra", b"hello-extra", AUTH_RW)
                self.assertIsNone(mgr.provider._count_cache)
                self.assertEqual(401, mgr.status(owner.session_token)["protected_object_count"])

                # Delete invalidates cache immediately -> 400
                mgr.provider.delete_object("live/extra", AUTH_RW)
                self.assertIsNone(mgr.provider._count_cache)
                self.assertEqual(400, mgr.status(owner.session_token)["protected_object_count"])

                # Rollback invalidates cache immediately
                rollback = mgr.provider.prepare_import_rollback("live/rolled-back", AUTH_RW)
                mgr.provider.write_original("live/rolled-back", b"temp-payload", AUTH_RW)
                self.assertEqual(401, mgr.status(owner.session_token)["protected_object_count"])
                rollback()
                self.assertIsNone(mgr.provider._count_cache)
                self.assertEqual(400, mgr.status(owner.session_token)["protected_object_count"])

                # Lock invalidates cache immediately
                mgr.lock()
                self.assertIsNone(mgr.provider._count_cache)
            finally:
                mgr.close()

    def test_tmp_leftovers_excluded_from_status_list_and_disable_empty_storage(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            ws = initialize_workspace(root / "workspace")
            mgr = ProtectionLifecycleManager(
                ws,
                settings_path=root / "machine" / "protection-control.json",
                minimum_auto_lock_seconds=1,
                initialization_kdf_parameters=TEST_KDF,
            )
            try:
                _, owner = mgr.initialize(PASSPHRASE)
                obj_root = mgr.provider.objects_root
                # Plant various crash leftovers and malformed directories
                (obj_root / ".stray.tmp").write_bytes(b"leftover")
                tmp_dir = obj_root / "ab" / "cd" / ".deadbeef.tmp"
                tmp_dir.mkdir(parents=True, exist_ok=True)
                (tmp_dir / "manifest.bin").write_bytes(b"corrupt-tmp-manifest")
                suffix_tmp = obj_root / "ab" / "cd" / ("a" * 60 + ".tmp")
                suffix_tmp.mkdir(parents=True, exist_ok=True)
                (suffix_tmp / "manifest.bin").write_bytes(b"corrupt-tmp-2")
                # Valid 64-hex name under mismatched prefix buckets
                wrong_prefix = obj_root / "ab" / "cd" / ("ff" * 32)
                wrong_prefix.mkdir(parents=True, exist_ok=True)
                (wrong_prefix / "manifest.bin").write_bytes(b"wrong-bucket")

                self.assertFalse(mgr.provider.has_objects())
                st = mgr.status(owner.session_token)
                self.assertEqual(0, st["protected_object_count"])
                self.assertEqual(0, st["corrupt_object_count"])
                self.assertFalse(st["has_protected_objects"])
                self.assertEqual([], mgr.provider.list_objects("", AUTH_RW))

                # Must NOT block disabling empty protection layer!
                mgr.disable_empty_storage()
                self.assertFalse(mgr.storage_enabled)
                self.assertEqual("disabled", mgr.status()["state"])
            finally:
                mgr.close()

    def test_single_corrupt_manifest_tolerant_status_200_and_fail_closed_list_objects(self) -> None:
        from fastapi.testclient import TestClient

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            ws = initialize_workspace(root / "workspace")
            mgr = ProtectionLifecycleManager(
                ws,
                settings_path=root / "machine" / "protection-control.json",
                minimum_auto_lock_seconds=1,
                initialization_kdf_parameters=TEST_KDF,
            )
            try:
                _, owner = mgr.initialize(PASSPHRASE)
                mgr.provider.write_original("doc/ok1", b"payload-1", AUTH_RW)
                mgr.provider.write_original("doc/ok2", b"payload-2", AUTH_RW)
                mgr.provider.write_original("doc/target", b"payload-3", AUTH_RW)
                _, folder, _ = mgr.provider._object("doc/target")
                manifest_path = folder / "manifest.bin"
                original_manifest = manifest_path.read_bytes()

                # Case A: 1-byte ciphertext flip (size unchanged > NONCE_BYTES + 16)
                flipped = bytearray(original_manifest)
                flipped[-1] ^= 0x01
                manifest_path.write_bytes(bytes(flipped))
                mgr.provider.invalidate_count_cache()

                # list_objects() MUST stay fail-closed
                with self.assertRaises(ProtectedIntegrityError):
                    mgr.provider.list_objects("", AUTH_RW)

                # Hot status() returns normally (never throws)
                hot = mgr.status(owner.session_token)
                self.assertEqual(3, hot["protected_object_count"])
                self.assertEqual(0, hot["corrupt_object_count"])
                # Deep verify_manifests=True detects the 1-byte flip without throwing
                deep = mgr.status(owner.session_token, verify_manifests=True)
                self.assertEqual(2, deep["protected_object_count"])
                self.assertEqual(1, deep["corrupt_object_count"])
                self.assertTrue(deep["has_protected_objects"])

                # HTTP /api/protection/status returns 200 for both default and verify_manifests=1
                with patch.object(web, "active_workspace", return_value=ws), \
                     patch.object(web.app.state, "protection_control", mgr, create=True), \
                     patch.object(web.app.state, "knowledge_objects", object(), create=True), \
                     patch.object(web.app.state, "update_coordinator", None, create=True):
                    client = TestClient(web.app, base_url="http://127.0.0.1:8765")
                    client.cookies.set(web.OWNER_COOKIE, owner.session_token)
                    r_hot = client.get("/api/protection/status")
                    self.assertEqual(200, r_hot.status_code, r_hot.text)
                    self.assertEqual(3, r_hot.json()["protected_object_count"])
                    r_deep = client.get("/api/protection/status", params={"verify_manifests": 1})
                    self.assertEqual(200, r_deep.status_code, r_deep.text)
                    self.assertEqual(2, r_deep.json()["protected_object_count"])
                    self.assertEqual(1, r_deep.json()["corrupt_object_count"])

                # Case B: truncated manifest (<= NONCE_BYTES + 16) detected even on zero-decrypt hot path
                manifest_path.write_bytes(original_manifest[:16])
                mgr.provider.invalidate_count_cache()
                with self.assertRaises(ProtectedIntegrityError):
                    mgr.provider.list_objects("", AUTH_RW)
                hot_trunc = mgr.status(owner.session_token)
                self.assertEqual(2, hot_trunc["protected_object_count"])
                self.assertEqual(1, hot_trunc["corrupt_object_count"])
                self.assertTrue(hot_trunc["has_protected_objects"])
                # Cannot disable_empty_storage when a damaged object still exists
                with self.assertRaises(ValueError):
                    mgr.disable_empty_storage()
            finally:
                mgr.close()

    def test_hkdf_subkey_reused_per_enumeration_and_invalidated_on_lock(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ws = initialize_workspace(Path(tmp) / "workspace")
            provider = EncryptedProtectedStorageProvider(ws)
            provider.initialize(PASSPHRASE, kdf_parameters=TEST_KDF)
            for i in range(15):
                provider.write_original(f"hkdf/item-{i:02d}", f"body-{i}".encode(), AUTH_RW)

            # 1. list_objects derives exactly 2 HKDF subkeys total (not 2 * 15 = 30)
            with patch.object(ps, "_subkey", wraps=ps._subkey) as spy_subkey:
                items = provider.list_objects("", AUTH_RW)
                self.assertEqual(15, len(items))
                self.assertEqual(2, spy_subkey.call_count)

            # 2. inspect_objects_status also derives exactly 2 HKDF subkeys total
            with patch.object(ps, "_subkey", wraps=ps._subkey) as spy_subkey:
                summary = provider.inspect_objects_status(AUTH_RW)
                self.assertEqual(15, summary["object_count"])
                self.assertEqual(0, summary["corrupt_object_count"])
                self.assertEqual(2, spy_subkey.call_count)

            # 3. Locking mid-enumeration immediately invalidates the reused subkey via _key_generation
            orig_open = provider._open_manifest
            seen = {"n": 0}

            def _lock_after_first(*args, **kwargs):
                res = orig_open(*args, **kwargs)
                seen["n"] += 1
                if seen["n"] == 1:
                    provider.lock()
                return res

            with patch.object(provider, "_open_manifest", side_effect=_lock_after_first):
                with self.assertRaises(StorageUnavailableError):
                    provider.list_objects("", AUTH_RW)
            self.assertEqual(1, seen["n"])

            provider.unlock_with_passphrase(PASSPHRASE)
            seen["n"] = 0
            with patch.object(provider, "_open_manifest", side_effect=_lock_after_first):
                with self.assertRaises(StorageUnavailableError):
                    provider.inspect_objects_status(AUTH_RW)
            self.assertEqual(1, seen["n"])


if __name__ == "__main__":
    unittest.main()
