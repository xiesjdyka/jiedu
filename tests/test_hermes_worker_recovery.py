import ctypes
import json
import os
import tempfile
import threading
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

from knowledge_bridge import hermes_session_adapter as ha
from knowledge_bridge import source_adapters as adapters
from knowledge_bridge.knowledge_governance import _project_intro


class HermesWorkerRecoveryTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.state = Path(self.tmp.name) / 'hermes.json'
        self.patch = patch.object(ha, 'STATE', self.state)
        self.patch.start(); self.addCleanup(self.patch.stop)
        self.old_worker, self.old_error = ha._worker_thread, ha._worker_error
        self.addCleanup(self.restore_runtime)

    def restore_runtime(self):
        ha._worker_thread, ha._worker_error = self.old_worker, self.old_error

    def test_transient_replace_failure_retries_without_touching_previous_checkpoint(self):
        ha._save({'cursor': 12})
        actual = os.replace
        observed = []

        def replace(source, target):
            observed.append(Path(source))
            if len(observed) < 3:
                self.assertEqual(12, json.loads(self.state.read_text())['cursor'])
                raise PermissionError('sharing violation')
            return actual(source, target)

        with patch.object(ha.os, 'replace', side_effect=replace), patch.object(ha.time, 'sleep'):
            ha._save({'cursor': 13})
        self.assertEqual(13, ha._load()['cursor'])
        self.assertEqual(3, len(observed))
        self.assertFalse(list(self.state.parent.glob('*.tmp')))

    def test_persistent_failure_preserves_checkpoint_and_cleans_own_temp(self):
        ha._save({'cursor': 12}); before = self.state.read_bytes()
        with patch.object(ha.os, 'replace', side_effect=PermissionError('denied')), patch.object(ha.time, 'sleep'):
            with self.assertRaises(PermissionError): ha._save({'cursor': 99})
        self.assertEqual(before, self.state.read_bytes())
        self.assertFalse(list(self.state.parent.glob('*.tmp')))

    def test_invalid_checkpoint_is_not_reset_to_source_end(self):
        self.state.write_text('{broken')
        with patch.object(ha, '_connect') as connect:
            with self.assertRaises(ValueError): ha.initialize('unused.db')
        connect.assert_not_called()
        self.assertEqual('{broken', self.state.read_text())

    def test_outer_failure_stays_visible_and_next_iteration_recovers(self):
        ha._save({'cursor': 12, 'last_sync': 'previous-success', 'status': 'watching'})
        stop = threading.Event(); calls = []

        def sync(_):
            calls.append(True)
            if len(calls) == 1: raise PermissionError('checkpoint locked')
            failed = ha._load()
            self.assertEqual(12, failed['cursor'])
            self.assertEqual('previous-success', failed['last_sync'])
            self.assertEqual('error', failed['status'])
            with patch.object(ha, 'list_sessions', return_value=[]):
                self.assertIn('checkpoint locked', ha.status()['last_error'])
            stop.set()
            return {'last_error': None}

        with patch.object(ha, 'sync_once', side_effect=sync), self.assertLogs(ha._logger, level='ERROR'):
            ha.run(.01, stop, 'fixture.db')
        self.assertEqual(2, len(calls)); self.assertIsNone(ha._worker_error)

    def test_stop_interrupts_poll_wait(self):
        stop = threading.Event(); entered = threading.Event()
        with patch.object(ha, 'sync_once', side_effect=lambda _: (entered.set() or {'last_error': None})):
            worker = threading.Thread(target=ha.run, args=(60, stop, 'fixture.db'))
            worker.start()
            self.assertTrue(entered.wait(1)); stop.set(); worker.join(1)
            self.assertFalse(worker.is_alive())

    @unittest.skipUnless(os.name == 'nt', 'Windows file sharing regression')
    def test_real_windows_reader_without_delete_share_recovers(self):
        ha._save({'cursor': 20})
        kernel = ctypes.WinDLL('kernel32', use_last_error=True)
        kernel.CreateFileW.argtypes = [ctypes.c_wchar_p, ctypes.c_ulong, ctypes.c_ulong,
                                      ctypes.c_void_p, ctypes.c_ulong, ctypes.c_ulong, ctypes.c_void_p]
        kernel.CreateFileW.restype = ctypes.c_void_p
        kernel.CloseHandle.argtypes = [ctypes.c_void_p]
        handle = kernel.CreateFileW(str(self.state), 0x80000000, 3, None, 3, 0x80, None)
        self.assertNotEqual(ctypes.c_void_p(-1).value, handle)
        release = threading.Timer(.10, kernel.CloseHandle, args=(handle,)); release.start()
        try:
            with patch.object(ha.os, 'replace', wraps=os.replace) as replace:
                ha._save({'cursor': 21})
                self.assertGreater(replace.call_count, 1)
            self.assertEqual(21, ha._load()['cursor'])
        finally: release.join(1)


class HermesHealthAndLegacyControlsTests(unittest.TestCase):
    def test_stale_and_dead_workers_cannot_claim_automatic(self):
        import sqlite3
        with tempfile.TemporaryDirectory() as tmp:
            database = Path(tmp) / 'state.db'
            with sqlite3.connect(database) as db:
                db.executescript('create table sessions(id);create table messages(id);')
            db.close()
            now = datetime.now(timezone.utc)
            for alive, stamp, expected in [(True, now-timedelta(seconds=121), 'degraded'),
                                           (False, now, 'error'), (True, now, 'automatic')]:
                with patch.object(ha, 'DEFAULT_DB', database), patch.object(ha, 'selected_db_path', return_value=database), patch.object(ha, 'status', return_value={
                        'status': 'watching', 'last_sync': stamp.isoformat(), 'worker_alive': alive}):
                    self.assertEqual(expected, adapters._hermes_probe()['state'])

    def test_legacy_controls_retain_existing_values_without_identity_upgrade(self):
        row={'id':'hermes','client':'Hermes','client_access':False,'tool_permissions':{
            'search_memory':True,'save_raw_conversation':False,'create_candidate':True,'delete_memory':False}}
        with patch.object(adapters, 'for_client', return_value={}):
            view=adapters.legacy_client_view(row, [])
        self.assertEqual('legacy_unverified', view['status'])
        self.assertFalse(view['public_access_unchanged'])
        self.assertEqual({'search_memory':True,'save_raw_conversation':False,'create_candidate':True},view['tool_permissions'])
        self.assertEqual('deny', view['protected_access'])
        self.assertNotIn('internal_id', view)

    def test_project_intro_requires_saved_overview_not_detected_status(self):
        self.assertEqual('', _project_intro({'status':'暂无数据'}))
        self.assertEqual('保存过的项目说明。', _project_intro({'overview':'---\nstatus: old\n---\n# 项目\n\n> 文档说明\n\n保存过的项目说明。\n\n## 后续'}))


class HermesChannelCompatibilityAndLocalRetryTests(unittest.TestCase):
    def test_hermes_source_channel_switch_and_bad_row_isolation(self):
        import sqlite3
        from contextlib import closing
        from knowledge_bridge import session_manager as sm
        from knowledge_bridge.workspace import initialize_workspace

        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            ws = initialize_workspace(base / 'vault')
            db_path = base / 'hermes_state.db'
            state_path = base / 'hermes-adapter.json'
            sessions_path = base / 'sessions.json'
            archive_root = base / 'raw_messages'
            now_ts = datetime.now(timezone.utc).timestamp()

            with closing(sqlite3.connect(db_path)) as db:
                db.executescript("""
                    create table sessions(id text primary key, source text, title text, started_at real, last_activity_at real);
                    create table messages(id integer primary key, session_id text, role text, content text,
                        timestamp real, token_count integer, platform_message_id text, display_metadata text, active integer);
                """)
                # Existing session originally stored under channel 'gui'
                db.execute("insert into sessions values ('s1','gui','第一场',?,?)", (now_ts, now_ts))
                db.execute("insert into sessions values ('s2','desktop','第二场',?,?)", (now_ts, now_ts))
                db.execute("insert into messages values (1,'s1','user','历史首条消息',?,10,'pm1',null,1)", (now_ts,))
                db.commit()

            def _start(*args, **kwargs):
                return sm.session_start(*args, state_path=sessions_path, archive_root=archive_root, **kwargs)

            def _append(*args, **kwargs):
                return sm.session_append(*args, state_path=sessions_path, archive_root=archive_root, **kwargs)

            def _status(sid):
                return sm.session_status(sid, state_path=sessions_path)

            def _list(cid=None):
                return sm.list_sessions(cid, state_path=sessions_path)

            def _update_meta(sid, **kw):
                return sm.update_session_metadata(sid, state_path=sessions_path, **kw)

            # Seed pre-existing historical session with source='gui' (as older versions wrote)
            _start('hermes:s1', 'hermes', 'gui', memory_mode='full')
            # Seed a conflicting non-hermes session to prove single bad row is isolated & does not lock cursor
            _start('hermes:conflict', 'other_client', 'other', memory_mode='full')

            with patch.object(ha, 'STATE', state_path), \
                 patch.object(ha, 'ARCHIVE_ROOT', archive_root), \
                 patch.object(ha, 'active_workspace', return_value=ws), \
                 patch.object(ha, 'session_start', side_effect=_start), \
                 patch.object(ha, 'session_append', side_effect=_append), \
                 patch.object(ha, 'session_status', side_effect=_status), \
                 patch.object(ha, 'list_sessions', side_effect=_list), \
                 patch.object(ha, 'update_session_metadata', side_effect=_update_meta), \
                 patch.object(ha, '_flush_projection'), \
                 patch('knowledge_bridge.memory_control.interface_state', return_value={'interfaces': {'save_raw_conversation': {'enabled': True}}}), \
                 patch('knowledge_bridge.live_acceptance.record_message'):
                ha._save({'cursor': 0, 'status': 'watching', 'db_path': str(db_path), 'synced_messages': 0})
                r1 = ha.sync_once(db_path)
                self.assertEqual(1, r1['cursor'])
                self.assertIsNone(r1['last_error'])

                # Switch sessions.source from 'gui' -> 'desktop' and 'local', plus add conflicting row (id=3) before healthy row (id=4)
                with closing(sqlite3.connect(db_path)) as db:
                    db.execute("update sessions set source='desktop' where id='s1'")
                    db.execute("insert into sessions values ('conflict','local','冲突会话',?,?)", (now_ts, now_ts))
                    db.execute("insert into messages values (2,'s1','assistant','切通道后的回复',?,12,'pm2',null,1)", (now_ts,))
                    db.execute("insert into messages values (3,'conflict','user','异常会话正文SECRET_BODY',?,8,'pm3',null,1)", (now_ts,))
                    db.execute("insert into messages values (4,'s2','user','后续正常会话消息',?,9,'pm4',null,1)", (now_ts,))
                    db.commit()

                r2 = ha.sync_once(db_path)
                # Global cursor MUST advance past id=3 to id=4; s1 & s2 both archived cleanly
                self.assertEqual(4, r2['cursor'])
                self.assertIsNone(r2['last_error'])
                self.assertEqual(1, r2['failed_rows'])
                self.assertEqual(3, r2['last_failed_row_id'])
                self.assertNotIn('SECRET_BODY', str(r2.get('last_row_error') or ''))
                # Verify s1 kept historical source 'gui' while recording channel 'desktop' in provenance
                s1_rows = [json.loads(line) for line in sm._archive_path('hermes:s1', archive_root).read_text('utf-8').splitlines()]
                self.assertEqual(2, len(s1_rows))
                self.assertEqual('desktop', s1_rows[1]['provenance']['hermes_source_channel'])
                # Verify s2 (new session) uses canonical source 'hermes' and records 'desktop' in provenance
                self.assertEqual('hermes', _status('hermes:s2')['source'])
                s2_rows = [json.loads(line) for line in sm._archive_path('hermes:s2', archive_root).read_text('utf-8').splitlines()]
                self.assertEqual(1, len(s2_rows))
                self.assertEqual('desktop', s2_rows[0]['provenance']['hermes_source_channel'])

                summary = ha.summary_status()
                self.assertEqual(1, summary['failed_rows'])
                self.assertEqual(3, summary['last_failed_row_id'])

    def test_local_sources_diagnostics_and_retry_endpoint_contract(self):
        from types import SimpleNamespace
        from fastapi.testclient import TestClient
        from knowledge_bridge import web
        from knowledge_bridge.client_access import ClientIdentityRegistry, ClientPermissionService
        from knowledge_bridge.workspace import initialize_workspace

        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            ws = initialize_workspace(base / 'vault')
            reg = ClientIdentityRegistry(ws, base / 'machine')
            perm = ClientPermissionService(reg)
            mgr = SimpleNamespace(_lock=threading.RLock(), protection_session_id='p-retry', storage_enabled=False,
                                  expire_if_needed=lambda: None, note_protected_activity=lambda: None)
            web._STATUS_CACHE.invalidate()

            fake_raw = {
                'sources': [
                    {'id': 'hermes', 'installed': True, 'detected': True, 'readable': True, 'configured': True,
                     'participating': True, 'paused': False, 'history': {'status': 'complete'},
                     'live': {'status': 'watching'}, 'last_error': None,
                     'diagnostics': {'stage': 'idle', 'cursor': 10, 'skipped_rows': 0, 'failed_rows': 0, 'retry_supported': True}},
                    {'id': 'doubao', 'installed': False, 'detected': False, 'readable': False, 'configured': False,
                     'participating': False, 'paused': False, 'history': {'status': 'unknown'},
                     'live': {'status': 'source_not_found'}, 'last_error': None,
                     'diagnostics': {'stage': 'source_not_found', 'cursor': None, 'skipped_rows': 0, 'failed_rows': 0, 'retry_supported': False}},
                ],
                'detected_source_ids': ['hermes'],
                'generated_at': datetime.now(timezone.utc).isoformat(),
            }
            fake_collector = SimpleNamespace(status=lambda: {'enabled': False}, sync=lambda: None)

            with patch.object(web, 'active_workspace', return_value=ws), \
                 patch.object(web, '_owner_read'), \
                 patch.object(web, '_owner'), \
                 patch.object(web, '_same_origin'), \
                 patch.object(web, '_client_services', return_value=(reg, perm)), \
                 patch.object(web, '_protection_manager', return_value=mgr), \
                 patch.object(web, '_cached_local_sources_raw', return_value=fake_raw), \
                 patch.object(web, '_local_chat_collector', return_value=fake_collector), \
                 patch.object(web.app.state, 'knowledge_objects', object(), create=True), \
                 patch.object(web.app.state, 'update_coordinator', None, create=True), \
                 patch.object(ha, 'summary_status', return_value={'paused': False, 'status': 'watching'}), \
                 patch.object(ha, 'sync_once', return_value={'status': 'watching', 'last_error': None, 'cursor': 10}) as mock_sync:
                client = TestClient(web.app, client=('127.0.0.1', 51026))
                # 1. GET /api/local-sources/status includes no-store header & diagnostics
                st = client.get('/api/local-sources/status', params={'refresh': 1})
                self.assertEqual(200, st.status_code, st.text)
                self.assertIn('no-store', st.headers.get('cache-control', ''))
                hermes_item = next(x for x in st.json()['sources'] if x['id'] == 'hermes')
                self.assertEqual('idle', hermes_item['diagnostics']['stage'])
                self.assertEqual(10, hermes_item['diagnostics']['cursor'])

                # 2. POST /api/local-sources/hermes/retry accepts empty {} without owner_confirmed
                r_h = client.post('/api/local-sources/hermes/retry', json={})
                self.assertEqual(200, r_h.status_code, r_h.text)
                self.assertTrue(r_h.json()['ok'])
                self.assertTrue(r_h.json()['supported'])
                self.assertEqual('retried', r_h.json()['reason'])
                self.assertEqual(1, mock_sync.call_count)
                self.assertIn('no-store', r_h.headers.get('cache-control', ''))

                # 3. Disabled collector returns structured not_enabled (never 500)
                r_dsh = client.post('/api/local-sources/dsh/retry', json={})
                self.assertEqual(200, r_dsh.status_code, r_dsh.text)
                self.assertFalse(r_dsh.json()['ok'])
                self.assertEqual('not_enabled', r_dsh.json()['reason'])

                # 4. Unsupported source (doubao / unknown) returns structured unsupported_retry (never 500)
                r_db = client.post('/api/local-sources/doubao/retry', json={})
                self.assertEqual(200, r_db.status_code, r_db.text)
                self.assertFalse(r_db.json()['ok'])
                self.assertFalse(r_db.json()['supported'])
                self.assertEqual('unsupported_retry', r_db.json()['reason'])

                # 5. Global raw archive disabled -> sync_once returns status='paused' -> retry MUST report ok=False, reason='paused'
                with patch.object(ha, 'sync_once', return_value={'status': 'paused', 'last_error': None}):
                    r_paused = client.post('/api/local-sources/hermes/retry', json={})
                    self.assertEqual(200, r_paused.status_code, r_paused.text)
                    self.assertFalse(r_paused.json()['ok'])
                    self.assertEqual('paused', r_paused.json()['reason'])
            web._STATUS_CACHE.close()

    def test_os_permission_error_preserves_cursor_worker_error_clears_and_history_not_double_counted(self):
        import sqlite3
        from contextlib import closing
        from knowledge_bridge import local_source_status, session_manager as sm
        from knowledge_bridge.workspace import initialize_workspace

        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            ws = initialize_workspace(base / 'vault')
            db_path = base / 'hermes_os_perm.db'
            state_path = base / 'hermes-adapter.json'
            sessions_path = base / 'sessions.json'
            archive_root = base / 'raw_messages'
            now_ts = datetime.now(timezone.utc).timestamp()

            with closing(sqlite3.connect(db_path)) as db:
                db.executescript("""
                    create table sessions(id text primary key, source text, title text, started_at real, last_activity_at real);
                    create table messages(id integer primary key, session_id text, role text, content text,
                        timestamp real, token_count integer, platform_message_id text, display_metadata text, active integer);
                """)
                db.execute("insert into sessions values ('h1','desktop','历史冲突',?,?)", (now_ts, now_ts))
                db.execute("insert into sessions values ('s_ok','desktop','正常会话',?,?)", (now_ts, now_ts))
                db.execute("insert into messages values (1,'h1','user','历史冲突行',?,5,'hm1',null,1)", (now_ts,))
                db.execute("insert into messages values (2,'s_ok','user','实时正常行',?,5,'sm2',null,1)", (now_ts,))
                db.commit()

            def _start(*args, **kwargs):
                return sm.session_start(*args, state_path=sessions_path, archive_root=archive_root, **kwargs)

            def _append(*args, **kwargs):
                return sm.session_append(*args, state_path=sessions_path, archive_root=archive_root, **kwargs)

            def _status(sid):
                return sm.session_status(sid, state_path=sessions_path)

            def _list(cid=None):
                return sm.list_sessions(cid, state_path=sessions_path)

            def _update_meta(sid, **kw):
                return sm.update_session_metadata(sid, state_path=sessions_path, **kw)

            # Seed conflicting non-hermes session for h1 so history step hits logical ValueError
            _start('hermes:h1', 'other_client', 'other', memory_mode='full')
            old_worker_err = ha._worker_error
            try:
                with patch.object(ha, 'STATE', state_path), \
                     patch.object(ha, 'ARCHIVE_ROOT', archive_root), \
                     patch.object(ha, 'active_workspace', return_value=ws), \
                     patch.object(ha, 'session_start', side_effect=_start), \
                     patch.object(ha, 'session_append', side_effect=_append), \
                     patch.object(ha, 'session_status', side_effect=_status), \
                     patch.object(ha, 'list_sessions', side_effect=_list), \
                     patch.object(ha, 'update_session_metadata', side_effect=_update_meta), \
                     patch.object(ha, '_flush_projection'), \
                     patch('knowledge_bridge.memory_control.interface_state', return_value={'interfaces': {'save_raw_conversation': {'enabled': True}}}), \
                     patch('knowledge_bridge.live_acceptance.record_message'):
                    # 1. OS-level PermissionError (errno=13) MUST stop & preserve cursor (never skip row)
                    ha._save({'cursor': 1, 'status': 'watching', 'db_path': str(db_path), 'synced_messages': 0})
                    os_perm = PermissionError(13, 'Permission denied')
                    with patch.object(ha, '_accept_row', side_effect=os_perm):
                        err_res = ha.sync_once(db_path)
                    self.assertEqual('error', err_res['status'])
                    self.assertEqual(1, err_res['cursor'])
                    self.assertEqual('live_ingest', err_res['last_stage'])

                    # 2. Successful sync_once MUST clear stale _worker_error and preserve history_ingest stage without double-counting failed_rows
                    ha._worker_error = 'OSError: stale worker lock'
                    ha._save({
                        'cursor': 1, 'status': 'watching', 'db_path': str(db_path), 'synced_messages': 0,
                        'history': {
                            'status': 'running', 'cursor': 0, 'upper_id': 1, 'source_rows_at_start': 1,
                            'processed_rows': 0, 'accepted_rows': 0, 'excluded_rows': 0, 'ignored_rows': 0,
                            'orphan_rows': 0, 'missing_rows': 0, 'db_path': str(db_path.resolve()), 'last_error': None,
                        },
                    })
                    ok_res = ha.sync_once(db_path)
                    self.assertEqual(2, ok_res['cursor'])
                    self.assertIsNone(ok_res['last_error'])
                    self.assertIsNone(ha._worker_error)
                    self.assertEqual('history_ingest', ok_res['last_stage'])
                    self.assertEqual(0, int(ok_res.get('failed_rows') or 0))
                    self.assertEqual(1, int(ok_res['history'].get('failed_rows') or 0))

                    # summary_status() reflects cleared _worker_error & single-counted failed_rows
                    summary = ha.summary_status()
                    self.assertIsNone(summary['last_error'])
                    self.assertEqual(0, summary['failed_rows'])
                    self.assertEqual(1, summary['history']['failed_rows'])

                    # 3. local_source_status diagnostics: paused/error overrides stale 'idle' stage
                    with patch.dict(os.environ, {'KNOWLEDGE_BRIDGE_VAULT': str(ws.root)}), \
                         patch.object(ha, 'selected_db_path', return_value=db_path), \
                         patch.object(ha, 'db_candidates', return_value=[db_path]), \
                         patch.object(ha, 'summary_status', return_value={
                             'status': 'paused', 'paused': True, 'db_path': str(db_path),
                             'last_stage': 'idle', 'cursor': 2, 'failed_rows': 0, 'excluded_messages': 0,
                             'history': {'status': 'complete', 'failed_rows': 1}, 'archive_enabled': False,
                         }):
                        st_paused = next(s for s in local_source_status.status()['sources'] if s['id'] == 'hermes')
                        self.assertEqual('paused', st_paused['diagnostics']['stage'])
                        self.assertEqual(1, st_paused['diagnostics']['failed_rows'])

                    with patch.dict(os.environ, {'KNOWLEDGE_BRIDGE_VAULT': str(ws.root)}), \
                         patch.object(ha, 'selected_db_path', return_value=db_path), \
                         patch.object(ha, 'db_candidates', return_value=[db_path]), \
                         patch.object(ha, 'summary_status', return_value={
                             'status': 'error', 'paused': False, 'db_path': str(db_path),
                             'last_stage': 'idle', 'last_error': 'worker crashed', 'cursor': 2,
                             'failed_rows': 0, 'excluded_messages': 0, 'history': {}, 'archive_enabled': True,
                         }):
                        st_err = next(s for s in local_source_status.status()['sources'] if s['id'] == 'hermes')
                        self.assertEqual('error', st_err['diagnostics']['stage'])
            finally:
                ha._worker_error = old_worker_err


if __name__ == '__main__': unittest.main()
