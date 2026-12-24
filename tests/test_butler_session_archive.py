import json
import sqlite3
import tempfile
import threading
import unittest
from contextlib import closing
from pathlib import Path
from unittest.mock import Mock
from knowledge_bridge.workspace import initialize_workspace
from knowledge_bridge.local_butler import LocalButler
from knowledge_bridge.client_access import ClientIdentityRegistry,ClientPermissionService

class ArchiveTests(unittest.TestCase):
    def setUp(self):
        self.temp=tempfile.TemporaryDirectory();self.addCleanup(self.temp.cleanup)
        self.ctx=initialize_workspace(Path(self.temp.name)/'workspace')
        self.runtime=Mock(config=Mock(return_value={}),status=Mock(return_value={'state':'stopped'}))
        self.permissions=ClientPermissionService(ClientIdentityRegistry(self.ctx,root=Path(self.temp.name)/'identities'))
    def service(self):
        service=LocalButler(self.ctx,runtime=self.runtime,permissions=self.permissions,start_worker=False)
        self.addCleanup(service.close);return service
    def test_legacy_migration_preserves_fields_and_does_not_rearchive_restored_session(self):
        root=self.ctx.state/'local-butler';root.mkdir();path=root/'conversations.sqlite3'
        # Use the actual configured DB name so the migration is tested on the
        # previous public schema rather than freshly created rows.
        service=self.service();path=service.db_path;service.close()
        with closing(sqlite3.connect(path)) as db:
            with db:
                db.execute("DELETE FROM butler_migrations WHERE name='session-archive-v1'")
                db.execute("INSERT INTO sessions(id,title,created,updated,deleted_at) VALUES('legacy','Original title','created-value','updated-value','deleted-value')")
                db.execute("INSERT INTO messages(session,role,content,sources,created,job) VALUES('legacy','user','original body','[]','message-time','old-job')")
        migrated=self.service();row=migrated.sessions(True)[0]
        self.assertEqual({key:row[key] for key in ['title','created','updated','deleted_at']},{'title':'Original title','created':'created-value','updated':'updated-value','deleted_at':'deleted-value'})
        self.assertEqual(row['archived_at'],'deleted-value');migrated.trash('legacy',restore=True)
        reopened=self.service();self.assertEqual(reopened.sessions(True),[]);self.assertEqual(reopened.conversation('legacy')['messages'][0]['content'],'original body')
    def test_delete_cancels_active_and_queued_then_blocks_late_outputs_and_keeps_other_data(self):
        service=self.service();sid=service.create_session()['id'];other=service.create_session()['id']
        jid=service.submit(sid,'first')['id']
        service.cancel_event=threading.Event();service.active=jid;service.active_provider='local'
        service._update(jid,state='running')
        with service.db() as db:
            job=dict(db.execute('SELECT * FROM jobs WHERE id=?',(jid,)).fetchone())
            queued={**job,'id':'queued-fixture','state':'queued'}
            db.execute('INSERT INTO jobs('+','.join(queued)+') VALUES('+','.join('?' for _ in queued)+')',list(queued.values()))
        original=self.ctx.root/'90_原始档案'/'original.jsonl';original.write_text('original archive sentinel',encoding='utf-8')
        with self.assertRaises(ValueError):service.delete_session(sid,confirmed=False,expected_title='新对话')
        title=next(row['title'] for row in service.sessions() if row['id']==sid)
        with self.assertRaises(ValueError):service.delete_session(sid,confirmed=True,expected_title='wrong title')
        service.delete_session(sid,confirmed=True,expected_title=title)
        if service.cancel_thread:service.cancel_thread.join()
        service.cancel_event.clear()
        with self.assertRaises(InterruptedError):service._delta(job,'late chunk')
        with self.assertRaises(InterruptedError):service._complete(job,'late completion',{})
        service._update(jid,state='completed');service._provider_changed()
        self.assertTrue(service.delete_session(sid,confirmed=True,expected_title=title)['already_deleted'])
        with service.db() as db:
            for table in ['messages','jobs','stream_events']:self.assertEqual(db.execute('SELECT count(*) FROM '+table+' WHERE session=?',(sid,)).fetchone()[0],0)
        self.assertEqual(service.conversation(other)['messages'],[])
        self.assertEqual(original.read_text(),'original archive sentinel')

    def test_wo131b_butler_tools_archive_visibility_and_candidate_submit_scope_guards(self):
        from knowledge_bridge.archive_store import ArchiveStore, NormalizedAttachment, NormalizedMessage
        from knowledge_bridge.butler_tools import ProductTools
        from knowledge_bridge.durable_state import write_object

        store = ArchiveStore(self.ctx, recover=False)
        normal = store.ensure_session(
            source_key='codex', source_session_id='normal-1',
            source_instance='codex:test', title='公开正常对话',
            acquisition_method='codex_local_readonly',
        )
        store.append_normalized_message(
            normal['session_key'],
            NormalizedMessage(
                'm-norm-1', 'user', '正常消息',
                attachments=(NormalizedAttachment(reference='att-norm', original_name='a.txt', inline_data=b'hello'),),
            ),
        )
        excluded_sub = store.ensure_session(
            source_key='antigravity', source_session_id='ag-sub-1',
            source_instance='antigravity:test', title='敏感子代理标题',
            acquisition_method='antigravity_local_readonly',
        )
        store.append_normalized_message(
            excluded_sub['session_key'],
            NormalizedMessage(
                'm-sub-1', 'user', '内部子代理消息',
                attachments=(NormalizedAttachment(reference='att-sub', original_name='secret.txt', inline_data=b'sub'),),
            ),
        )
        write_object(self.ctx.sync / 'antigravity-source-adapter.json', {
            'policy': 'all',
            'resume_policy': 'all',
            'selected_session_ids': [],
            'selected_sources': {},
            'sessions': {},
            'excluded_sessions': {'ag-sub-1': {'reason': 'antigravity_subagent', 'session_key': excluded_sub['session_key']}},
        })
        excluded_shell = store.ensure_session(
            source_key='antigravity', source_session_id='ag-shell-1',
            source_instance='antigravity:test', title='纯助手历史空壳',
            acquisition_method='antigravity_local_readonly',
        )
        store.append_normalized_message(
            excluded_shell['session_key'],
            NormalizedMessage('m-shell-1', 'assistant', '空壳回执'),
        )

        tools = ProductTools(self.ctx)
        noop_check = lambda: None

        listed = tools._archives({}, noop_check)
        listed_keys = {row['session_key'] for row in listed['sessions']}
        self.assertEqual({normal['session_key']}, listed_keys)

        normal_atts = tools._archive_attachments({'session_key': normal['session_key']}, noop_check)
        self.assertEqual(1, len(normal_atts))
        with self.assertRaises(PermissionError):
            tools._archive_attachments({'session_key': excluded_sub['session_key']}, noop_check)
        with self.assertRaises(PermissionError):
            tools._archive_attachments({'session_key': excluded_shell['session_key']}, noop_check)
        with self.assertRaises(ValueError):
            tools._archive_attachments({'session_key': 'nonexistent-session-key'}, noop_check)

        # candidate_submit data_scope must resolve workspace-absolute paths via self.context and reject bad JSON cleanly.
        submit_tool = tools.tools['candidate_submit']
        abs_evidence_path = str((self.ctx.raw_archive / 'codex' / 'demo.md').resolve())
        scopes = submit_tool.data_scope({'evidence_json': json.dumps([{'source_path': abs_evidence_path, 'quote': '片段'}])})
        self.assertEqual({'formal', 'inbox', 'evidence'}, scopes)

        abs_protected_path = str((self.ctx.root / '.jiedu' / 'protected' / 'secret.md').resolve())
        prot_scopes = submit_tool.data_scope({'evidence_json': json.dumps([{'source_path': abs_protected_path}])})
        self.assertIn('protected', prot_scopes)

        with self.assertRaisesRegex(ValueError, '有效 JSON'):
            submit_tool.data_scope({'evidence_json': '{not-valid-json'})
        with self.assertRaisesRegex(ValueError, '有效 JSON'):
            tools._submit({'evidence_json': '{not-valid-json'}, noop_check)
