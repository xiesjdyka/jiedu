"""Synthetic per-message recovery and current Chromium external-blob selection."""
import copy
import hashlib
import json
from pathlib import Path
from types import SimpleNamespace as NS
import tempfile
import unittest
from unittest.mock import patch

from knowledge_bridge.claude_source_adapter import ClaudeSourceAdapter, _messages
from knowledge_bridge.doubao_indexeddb_source import _latest_records
from knowledge_bridge.workspace import initialize_workspace


def varint(n):
    result=bytearray()
    while n>=128:result.append((n&127)|128);n>>=7
    return bytes(result)+bytes([n])


def row(identity,sender='assistant',text='synthetic final'):
    return {'uuid':identity,'sender':sender,'stop_reason':'end_turn','content':[{'type':'text','text':text}]}


class ClaudeMessageRecoveryTests(unittest.TestCase):
    def test_empty_final_and_unknown_records_do_not_drop_valid_messages(self):
        rows=[row('user','human','synthetic question'),row('empty'),None,
            {'uuid':'unknown','sender':'assistant','stop_reason':'end_turn','content':{'text':'DO_NOT_GUESS'}},
            row('final')]
        rows[1]['content']=[];issues=[]
        messages=_messages({'messages':rows},diagnostics=issues)
        self.assertEqual(['user','final'],[m.message_id for m in messages])
        self.assertEqual({'empty_final_answer','unknown_message_structure','unknown_content_structure'},
            {i['reason'] for i in issues})
        self.assertTrue(all(i['status']=='needs_review' for i in issues))
        self.assertNotIn('DO_NOT_GUESS',json.dumps(issues))

    def test_thinking_tools_and_nonfinal_are_never_published_as_final(self):
        hidden='SYNTHETIC_INTERNAL_ONLY'
        draft=row('draft',text=hidden);draft['stop_reason']='tool_use'
        final=row('final');final['content']=[{'type':'thinking','thinking':hidden},
            {'type':'text','text':None},{'type':'tool_use','input':hidden},
            {'type':'tool_result','content':hidden},{'type':'text','text':'visible final'}]
        only_internal=row('no-final');only_internal['content']=[{'type':'thinking','thinking':hidden}]
        issues=[];messages=_messages({'messages':[draft,final,only_internal]},diagnostics=issues)
        self.assertEqual(['visible final'],[m.content for m in messages])
        self.assertEqual(['non_final_assistant','empty_final_answer'],[i['reason'] for i in issues])
        self.assertNotIn(hidden,repr(messages)+json.dumps(issues))

    def test_unknown_block_and_nonstring_role_are_reported_without_crashing(self):
        invalid=row('bad');invalid['content']=[{'type':['future'],'text':'DO_NOT_GUESS'}]
        unknown_sender=row('bad-role');unknown_sender['sender']={}
        issues=[];messages=_messages({'messages':[invalid,unknown_sender,row('valid')]},diagnostics=issues)
        self.assertEqual(['valid'],[m.message_id for m in messages])
        self.assertIn('unknown_content_block',{i['reason'] for i in issues})
        self.assertIn('unknown_sender',{i['reason'] for i in issues})

    def test_empty_record_can_recover_later_and_repeat_sync_is_idempotent(self):
        with tempfile.TemporaryDirectory() as folder:
            root=Path(folder);ctx=initialize_workspace(root/'vault');db=root/'leveldb';db.mkdir()
            (db/'CURRENT').write_text('MANIFEST-fixture');blob=root/'blob';blob.mkdir()
            tree={'messages':[row('user','human','synthetic question'),row('missing'),row('final')]}
            tree['messages'][1]['content']=[]
            with patch('knowledge_bridge.claude_source_adapter.profile_paths',return_value={}):
                adapter=ClaudeSourceAdapter(ctx,leveldb=db,blob=blob,reader=lambda:({'synthetic-session':tree},0,True))
            adapter.configure('selected',['synthetic-session'],owner_confirmed=True)
            first=adapter.sync();self.assertEqual(first['saved_this_sync'],2)
            self.assertIsNotNone(first['sessions']['synthetic-session']['last_error'])
            self.assertEqual(first['sessions']['synthetic-session']['message_issues'][0]['message_id'],'missing')
            self.assertEqual(adapter.sync()['saved_this_sync'],0)
            tree['messages'][1]=row('missing',text='restored final')
            after=adapter.sync();self.assertEqual(after['saved_this_sync'],1)
            self.assertEqual(after['sessions']['synthetic-session']['message_issues'],[])
            self.assertIsNone(after['sessions']['synthetic-session']['last_error'])
            self.assertIsNone(after['last_error']);self.assertEqual(adapter.sync()['saved_this_sync'],0)

    def test_conflicting_existing_id_keeps_original_and_does_not_block_later_message(self):
        with tempfile.TemporaryDirectory() as folder:
            root=Path(folder);ctx=initialize_workspace(root/'vault');db=root/'leveldb';db.mkdir()
            (db/'CURRENT').write_text('MANIFEST-fixture');blob=root/'blob';blob.mkdir()
            tree={'messages':[row('fixed',text='original evidence')]}
            with patch('knowledge_bridge.claude_source_adapter.profile_paths',return_value={}):
                adapter=ClaudeSourceAdapter(ctx,leveldb=db,blob=blob,reader=lambda:({'session':tree},0,True))
            adapter.configure('selected',['session'],owner_confirmed=True)
            self.assertEqual(adapter.sync()['saved_this_sync'],1)
            tree['messages']=[row('fixed',text='conflicting later body'),row('later',text='normal later answer')]
            result=adapter.sync();self.assertEqual(result['saved_this_sync'],1)
            issue=result['sessions']['session']['message_issues'][0]
            self.assertEqual(issue['reason'],'archive_message_conflict');self.assertEqual(issue['message_id'],'fixed')
            raw=[json.loads(line) for p in ctx.raw_message_store.glob('*.jsonl') for line in p.read_text('utf-8').splitlines()]
            self.assertEqual({m['message_id']:m['original_text'] for m in raw},
                {'fixed':'original evidence','later':'normal later answer'})
            self.assertEqual(adapter.sync()['saved_this_sync'],0)

    def test_unknown_block_is_held_as_one_row_then_can_recover_without_partial_conflict(self):
        with tempfile.TemporaryDirectory() as folder:
            root=Path(folder);ctx=initialize_workspace(root/'vault');db=root/'leveldb';db.mkdir()
            (db/'CURRENT').write_text('MANIFEST-fixture');blob=root/'blob';blob.mkdir()
            unknown=row('future',text='known fragment');unknown['content'].append({'type':'future','text':'DO_NOT_GUESS'})
            tree={'messages':[unknown,row('later')]}
            with patch('knowledge_bridge.claude_source_adapter.profile_paths',return_value={}):
                adapter=ClaudeSourceAdapter(ctx,leveldb=db,blob=blob,reader=lambda:({'session':tree},0,True))
            adapter.configure('selected',['session'],owner_confirmed=True)
            result=adapter.sync();self.assertEqual(result['saved_this_sync'],1)
            self.assertEqual(result['sessions']['session']['message_issues'][0]['reason'],'unknown_content_block')
            tree['messages'][0]=row('future',text='complete understood body')
            result=adapter.sync();self.assertEqual(result['saved_this_sync'],1)
            self.assertEqual(result['sessions']['session']['message_issues'],[])


class CurrentBlobTests(unittest.TestCase):
    def setUp(self):
        try:from ccl_chromium_reader import ccl_chromium_indexeddb as ccl
        except ImportError:self.skipTest('ccl_chromium_reader required')
        self.ccl=ccl;self.temp=tempfile.TemporaryDirectory();self.addCleanup(self.temp.cleanup)
        self.blob=Path(self.temp.name)/'blob';(self.blob/'1/00').mkdir(parents=True)
        self.key=b'\x01\x01\x00k';self.prefix=ccl.IndexedDb.make_prefix(1,1,1)
        self.meta_prefix=ccl.IndexedDb.make_prefix(1,1,3)
        self.body=self.serialized('synthetic current')
        (self.blob/'1/00/2').write_bytes(self.body)

    def serialized(self,text):
        raw=text.encode();return b'\xff\x10\xff\x0fS'+varint(len(raw))+raw

    def raw(self,prefix,seq,value,*,file='000001.log',deleted=False):
        return NS(user_key=prefix+self.key,seq=seq,value=value,origin_file=file,
            state=NS(name='Deleted' if deleted else 'Live'))

    def meta(self,number,size):return b'\0'+varint(number)+b'\0'+varint(size)

    def store(self,*,decoded=False,deleted=False,unknown=False):
        body=self.body
        if unknown:
            body=b'\xff\x10\xff\x0f~';(self.blob/'1/00/2').write_bytes(body)
        value=varint(1)+b'\xff\x11\x01'+varint(len(body))+b'\0'
        current=self.raw(self.prefix,10,value)
        latest=self.raw(self.meta_prefix,12,self.meta(2,len(body)),deleted=deleted)
        old=self.raw(self.meta_prefix,2,self.meta(1,len(body)),file='000002.ldb')
        inactive=self.raw(self.meta_prefix,99,self.meta(99,len(body)),file='000003.ldb')
        records=[current,latest,old,inactive]
        raw=NS(_blob_dir=self.blob,_fetched_records=records,make_prefix=self.ccl.IndexedDb.make_prefix,
            read_record_precursor=lambda *a:None,
            _db=NS(manifest=[NS(deleted_files=(),new_files=[NS(file_no=2)],log_number=1,prev_log_number=0)]))
        class Store:
            _raw_db=raw;_dbid_no=1;_obj_store_id=1
            def iterate_records(inner,bad_deserializer_data_handler=None):
                if decoded:
                    yield NS(key=NS(raw_key=self.key),ldb_seq_no=10,value='WRONG_OLD_VALUE',is_live=True)
                else:bad_deserializer_data_handler(NS(raw_key=self.key),b'synthetic failure')
        return Store()

    def test_current_metadata_can_follow_value_seq_and_ignores_old_or_inactive(self):
        diagnostics=[];records,bad,old,verified=_latest_records(self.store(),diagnostics=diagnostics)
        self.assertTrue(verified);self.assertEqual(bad,0);self.assertEqual(old,0)
        self.assertEqual(records[0].value,'synthetic current')
        self.assertEqual(diagnostics[0]['blob_metadata_sequence'],12)
        self.assertEqual(diagnostics[0]['sequence'],10)
        self.assertEqual(diagnostics[0]['blob_number'],2)
        self.assertEqual(diagnostics[0]['status'],'recovered')

    def test_missing_current_blob_does_not_fall_back_to_old_decoded_value(self):
        (self.blob/'1/00/2').unlink();diagnostics=[]
        records,bad,_,_=_latest_records(self.store(decoded=True),diagnostics=diagnostics)
        self.assertEqual(records,[]);self.assertEqual(bad,1)
        self.assertEqual(diagnostics[0]['reason'],'missing_blob')

    def test_deleted_current_metadata_does_not_use_previous_live_blob(self):
        diagnostics=[];records,bad,_,_=_latest_records(self.store(deleted=True),diagnostics=diagnostics)
        self.assertEqual(records,[]);self.assertEqual(bad,1)
        self.assertEqual(diagnostics[0]['reason'],'blob_metadata_missing')

    def test_unsupported_serializer_is_distinct_from_missing_blob(self):
        diagnostics=[];records,bad,_,_=_latest_records(self.store(unknown=True),diagnostics=diagnostics)
        self.assertEqual(records,[]);self.assertEqual(bad,1)
        self.assertNotEqual(diagnostics[0]['reason'],'missing_blob')
        self.assertIn(diagnostics[0]['reason'],{'decode_error','unsupported_serialization'})

    def test_existing_blob_size_mismatch_is_not_claimed_missing_or_recovered(self):
        store=self.store();(self.blob/'1/00/2').write_bytes(b'short')
        diagnostics=[];records,bad,_,_=_latest_records(store,diagnostics=diagnostics)
        self.assertEqual(records,[]);self.assertEqual(bad,1)
        self.assertEqual(diagnostics[0]['reason'],'blob_size_mismatch')

    def test_recovered_current_failure_is_not_reclassified_as_historical_error(self):
        store=self.store()
        def legacy(bad_deserializer_data_handler=None):
            for _ in range(3):bad_deserializer_data_handler(NS(raw_key=self.key),b'synthetic failure')
            yield from ()
        store.iterate_records=legacy
        diagnostics=[];records,bad,historical,_=_latest_records(store,diagnostics=diagnostics)
        self.assertEqual(len(records),1);self.assertEqual(bad,0);self.assertEqual(historical,2)
        self.assertEqual(diagnostics[-1]['decode_errors'],2)

    def test_one_unknown_current_value_does_not_block_another_valid_current_value(self):
        store=self.store(unknown=True)
        other=self.raw(self.prefix,11,varint(1)+self.serialized('another valid current'))
        other.user_key=self.prefix+b'\x01\x01\x00z'
        store._raw_db._fetched_records.append(other)
        diagnostics=[];records,bad,_,_=_latest_records(store,diagnostics=diagnostics)
        self.assertEqual([r.value for r in records],['another valid current']);self.assertEqual(bad,1)


class ClaudeDiscoveryAndEfficiencyTests(unittest.TestCase):
    def _make_idb(self, user_data_dir: Path) -> tuple[Path, Path]:
        idb = user_data_dir / "IndexedDB"
        ldb = idb / "https_claude.ai_0.indexeddb.leveldb"
        blob = idb / "https_claude.ai_0.indexeddb.blob"
        ldb.mkdir(parents=True, exist_ok=True)
        blob.mkdir(parents=True, exist_ok=True)
        (ldb / "CURRENT").write_text("MANIFEST-000001\n", encoding="utf-8")
        (ldb / "MANIFEST-000001").write_bytes(b"synthetic-manifest")
        (ldb / "000001.log").write_bytes(b"synthetic-leveldb-log")
        return ldb, blob

    def test_extract_user_data_dir_handles_quotes_spaces_and_separate_arg(self):
        from knowledge_bridge.claude_source_adapter import _extract_user_data_dir

        self.assertEqual(
            Path(r"D:\Isolated\Claude Data"),
            _extract_user_data_dir(r'"C:\Program Files\Claude\Claude.exe" --user-data-dir="D:\Isolated\Claude Data" --type=gpu'),
        )
        self.assertEqual(
            Path(r"D:\Claude-Data"),
            _extract_user_data_dir(r'Claude.exe --user-data-dir D:\Claude-Data --disable-gpu'),
        )
        self.assertIsNone(_extract_user_data_dir(r'Claude.exe --type=renderer'))

    def test_hub_version_allows_2x_and_3x_minor_and_rejects_other_majors(self):
        from knowledge_bridge.claude_source_adapter import _HUB_VERSION_RE

        for ok in ("2.2.hub", "2.3.hub", "2.15.hub", "3.0.hub", "3.2.hub", "3.15.hub"):
            self.assertIsNotNone(_HUB_VERSION_RE.fullmatch(ok), ok)
        for bad in ("1.9.hub", "4.0.hub", "2.x.hub", "3.x.hub", "2.2.other", "2.٢.hub", "3.٢.hub", ""):
            self.assertIsNone(_HUB_VERSION_RE.fullmatch(bad), bad)

    def test_running_process_discovery_self_heals_dead_store_and_persists_offline_fallback(self):
        import os
        from knowledge_bridge import claude_source_adapter
        from knowledge_bridge.durable_state import write_object

        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            ctx = initialize_workspace(root / "vault")
            empty_local = root / "empty_local"
            empty_roaming = root / "empty_roaming"
            isolated_dir = root / "secret_isolated_claude_dir"
            self._make_idb(isolated_dir)
            sid = "eeeeeeee-eeee-eeee-eeee-eeeeeeeeeeee"
            tree = {"conversationUuid": sid, "messages": [row("u1", "human", "hello")]}

            # Seed stale legacy state pointing at dead "store" profile.
            state_path = ctx.sync / "claude-source-adapter.json"
            write_object(state_path, {
                "policy": "all", "profile_id": "store", "resume_policy": "all",
                "selected_session_ids": [], "sessions": {},
            })

            env = {"LOCALAPPDATA": str(empty_local), "APPDATA": str(empty_roaming), "JIEDU_CLAUDE_USER_DATA_DIR": ""}
            with patch.dict(os.environ, env), \
                 patch.object(claude_source_adapter, "_running_claude_user_data_dirs", return_value=(isolated_dir,)), \
                 patch.object(claude_source_adapter, "_read_current_trees", return_value=({sid: tree}, 0, True)):
                adapter = ClaudeSourceAdapter(ctx)
                st = adapter.status()
                self.assertEqual("discovered", st["selected_profile"])
                self.assertEqual("running_process", st["source_kind"])
                self.assertFalse(st["source_ambiguous"])
                self.assertFalse(st["source_missing"])
                self.assertNotIn("secret_isolated_claude_dir", json.dumps(st, ensure_ascii=False))
                res = adapter.sync()
                self.assertEqual(1, res["saved_this_sync"])
                self.assertIsNone(res["last_error"])
                # Same long-lived adapter instance must short-circuit after healed profile_id is persisted.
                res_again = adapter.sync()
                self.assertTrue(res_again.get("cache_unchanged"))

            # After Claude exits, offline fallback keeps the SAME stable profile_id="discovered"
            # (so source_control.resume_existing never rejects it) while source_kind reports saved_discovered.
            with patch.dict(os.environ, env), \
                 patch.object(claude_source_adapter, "_running_claude_user_data_dirs", return_value=()), \
                 patch.object(claude_source_adapter, "_read_current_trees", return_value=({sid: tree}, 0, True)):
                offline = ClaudeSourceAdapter(ctx)
                st_off = offline.status()
                self.assertEqual("discovered", st_off["selected_profile"])
                self.assertEqual("saved_discovered", st_off["source_kind"])
                self.assertFalse(st_off["source_missing"])
                self.assertNotIn("secret_isolated_claude_dir", json.dumps(st_off, ensure_ascii=False))
                # Pause then verify source_control.resume_preview / resume_existing accepts stable profile_id.
                from knowledge_bridge.source_control import resume_existing, resume_preview
                offline.configure("paused", owner_confirmed=True)
                preview = resume_preview("claude", ctx)
                self.assertTrue(preview.get("scope_preserved"), preview)
                self.assertTrue(preview.get("cursor_preserved"), preview)
                resumed = resume_existing("claude", ctx, expected=preview)
                self.assertTrue(resumed.get("enabled") or resumed.get("policy") == "all", resumed)

    def test_manual_env_override_and_source_missing_error_distinction(self):
        import os
        from knowledge_bridge import claude_source_adapter
        from knowledge_bridge.durable_state import write_object

        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            ctx = initialize_workspace(root / "vault")
            empty_local = root / "empty_local"
            empty_roaming = root / "empty_roaming"
            write_object(ctx.sync / "claude-source-adapter.json", {
                "policy": "all", "profile_id": "desktop", "resume_policy": "all",
                "selected_session_ids": [], "sessions": {},
            })

            env_missing = {"LOCALAPPDATA": str(empty_local), "APPDATA": str(empty_roaming), "JIEDU_CLAUDE_USER_DATA_DIR": ""}
            with patch.dict(os.environ, env_missing), \
                 patch.object(claude_source_adapter, "_running_claude_user_data_dirs", return_value=()):
                missing_adapter = ClaudeSourceAdapter(ctx)
                res = missing_adapter.sync()
                self.assertTrue(res["source_missing"])
                self.assertIn("未找到可用", res["last_error"] or "")
                self.assertNotIn("不可读记录", res["last_error"] or "")

            manual_dir = root / "manual_claude_dir"
            self._make_idb(manual_dir)
            sid = "ffffffff-ffff-ffff-ffff-ffffffffffff"
            tree = {"conversationUuid": sid, "messages": [row("u1", "human", "manual hi")]}
            env_manual = {**env_missing, "JIEDU_CLAUDE_USER_DATA_DIR": str(manual_dir)}
            with patch.dict(os.environ, env_manual), \
                 patch.object(claude_source_adapter, "_running_claude_user_data_dirs", return_value=()), \
                 patch.object(claude_source_adapter, "_read_current_trees", return_value=({sid: tree}, 0, True)):
                manual_adapter = ClaudeSourceAdapter(ctx)
                self.assertEqual("manual_env", manual_adapter.status()["source_kind"])
                res2 = manual_adapter.sync()
                self.assertEqual(1, res2["saved_this_sync"])
                self.assertIsNone(res2["last_error"])

    def test_cache_signature_short_circuits_and_repeat_sync_avoids_redundant_materialize(self):
        from knowledge_bridge import claude_source_adapter, doubao_indexeddb_source
        from knowledge_bridge.archive_store import ArchiveStore

        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            ctx = initialize_workspace(root / "vault")
            ldb, blob = self._make_idb(root / "claude_data")
            sid = "11111111-2222-3333-4444-555555555555"
            tree = {"conversationUuid": sid, "messages": [
                row("u1", "human", "first question"),
                row("a1", "assistant", "first answer"),
            ]}
            with patch.object(claude_source_adapter, "_read_current_trees", return_value=({sid: tree}, 0, True)), \
                 patch.object(doubao_indexeddb_source, "consistent_snapshot", wraps=doubao_indexeddb_source.consistent_snapshot) as spy_snap, \
                 patch.object(ArchiveStore, "materialize_session", wraps=ArchiveStore.materialize_session, autospec=True) as spy_mat:
                adapter = ClaudeSourceAdapter(ctx, leveldb=ldb, blob=blob)
                adapter.configure("all", owner_confirmed=True)
                spy_snap.reset_mock()
                spy_mat.reset_mock()

                first = adapter.sync()
                self.assertEqual(2, first["saved_this_sync"])
                self.assertEqual(1, spy_snap.call_count)
                # Batch of 2 new messages materializes once per session, not per message.
                self.assertEqual(1, spy_mat.call_count)

                # Unchanged IndexedDB directory must short-circuit with 0 snapshot copies and 0 materializations.
                second = adapter.sync()
                self.assertEqual(0, second["saved_this_sync"])
                self.assertTrue(second.get("cache_unchanged"))
                self.assertEqual(1, spy_snap.call_count)
                self.assertEqual(1, spy_mat.call_count)

                # Mutating a file in leveldb triggers a re-read, yet identical already-archived messages
                # must NOT trigger redundant materialize_session calls.
                (ldb / "000002.log").write_bytes(b"new-log-no-new-messages")
                third = adapter.sync()
                self.assertEqual(0, third["saved_this_sync"])
                self.assertEqual(2, spy_snap.call_count)
                self.assertEqual(1, spy_mat.call_count)

                # Changing body of existing message_id still raises archive_message_conflict (never swallowed).
                tree["messages"][0] = row("u1", "human", "tampered question")
                (ldb / "000003.log").write_bytes(b"new-log-with-conflict")
                fourth = adapter.sync()
                self.assertEqual(0, fourth["saved_this_sync"])
                issues = fourth["sessions"][sid]["message_issues"]
                self.assertTrue(any(i["reason"] == "archive_message_conflict" and i["message_id"] == "u1" for i in issues))

    def test_running_process_matching_desktop_physical_path_is_deduplicated_without_ambiguity(self):
        import os
        from knowledge_bridge import claude_source_adapter

        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            ctx = initialize_workspace(root / "vault")
            local = root / "local"
            roaming = root / "roaming"
            desktop_data = roaming / "Claude"
            self._make_idb(desktop_data)
            env = {"LOCALAPPDATA": str(local), "APPDATA": str(roaming), "JIEDU_CLAUDE_USER_DATA_DIR": ""}
            with patch.dict(os.environ, env), \
                 patch.object(claude_source_adapter, "_running_claude_user_data_dirs", return_value=(desktop_data,)):
                adapter = ClaudeSourceAdapter(ctx)
                st = adapter.status()
                self.assertFalse(st["source_ambiguous"])
                self.assertEqual("desktop", st["selected_profile"])
                self.assertEqual(1, len(st["available_profiles"]))

    def test_short_circuit_refreshes_stale_heartbeat_and_physical_path_change_invalidates_signature(self):
        import os
        import shutil
        from datetime import datetime, timedelta, timezone
        from knowledge_bridge import claude_source_adapter, doubao_indexeddb_source
        from knowledge_bridge.durable_state import read_object, write_object

        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            ctx = initialize_workspace(root / "vault")
            empty_local = root / "empty_local"
            empty_roaming = root / "empty_roaming"
            dir_a = root / "claude_copy_a"
            dir_b = root / "claude_copy_b"
            self._make_idb(dir_a)
            # Copy dir_a -> dir_b preserving exact file metadata/mtime_ns via copytree(copy_function=copy2).
            shutil.copytree(dir_a, dir_b, copy_function=shutil.copy2)

            sid_a = "22222222-2222-2222-2222-222222222222"
            sid_b = "33333333-3333-3333-3333-333333333333"
            tree_a = {"conversationUuid": sid_a, "messages": [row("u-a", "human", "from dir a")]}
            tree_b = {"conversationUuid": sid_b, "messages": [row("u-b", "human", "from dir b")]}

            env_a = {"LOCALAPPDATA": str(empty_local), "APPDATA": str(empty_roaming),
                     "JIEDU_CLAUDE_USER_DATA_DIR": str(dir_a)}
            with patch.dict(os.environ, env_a), \
                 patch.object(claude_source_adapter, "_running_claude_user_data_dirs", return_value=()), \
                 patch.object(claude_source_adapter, "_read_current_trees", return_value=({sid_a: tree_a}, 0, True)), \
                 patch.object(doubao_indexeddb_source, "consistent_snapshot", wraps=doubao_indexeddb_source.consistent_snapshot) as spy_snap:
                adapter_a = ClaudeSourceAdapter(ctx)
                adapter_a.configure("all", owner_confirmed=True)
                spy_snap.reset_mock()
                first = adapter_a.sync()
                self.assertEqual(1, first["saved_this_sync"])
                self.assertEqual(1, spy_snap.call_count)

                # Backdate last_sync_at beyond 30s heartbeat threshold: short-circuit must still do 0 snapshots
                # YET refresh last_sync_at so local_source_status does not flip stale after 120s.
                stale_ts = (datetime.now(timezone.utc) - timedelta(seconds=95)).isoformat()
                st_obj = read_object(adapter_a.state_path)
                st_obj["last_sync_at"] = stale_ts
                write_object(adapter_a.state_path, st_obj)

                hb = adapter_a.sync()
                self.assertTrue(hb.get("cache_unchanged"))
                self.assertEqual(1, spy_snap.call_count)
                self.assertNotEqual(stale_ts, hb["last_sync_at"])
                refreshed_dt = datetime.fromisoformat(hb["last_sync_at"].replace("Z", "+00:00"))
                self.assertLess((datetime.now(timezone.utc) - refreshed_dt).total_seconds(), 15)

            # Switch JIEDU_CLAUDE_USER_DATA_DIR (same profile_id="manual_env") to mtime-preserved clone dir_b:
            # cache_signature includes physical path so it MUST NOT falsely short-circuit!
            env_b = {**env_a, "JIEDU_CLAUDE_USER_DATA_DIR": str(dir_b)}
            with patch.dict(os.environ, env_b), \
                 patch.object(claude_source_adapter, "_running_claude_user_data_dirs", return_value=()), \
                 patch.object(claude_source_adapter, "_read_current_trees", return_value=({sid_b: tree_b}, 0, True)), \
                 patch.object(doubao_indexeddb_source, "consistent_snapshot", wraps=doubao_indexeddb_source.consistent_snapshot) as spy_snap_b:
                adapter_b = ClaudeSourceAdapter(ctx)
                res_b = adapter_b.sync()
                self.assertFalse(res_b.get("cache_unchanged"))
                self.assertEqual(1, res_b["saved_this_sync"])
                self.assertEqual(1, spy_snap_b.call_count)

    def test_configure_custom_user_data_dir_applies_before_discover(self):
        import os
        from knowledge_bridge import claude_source_adapter

        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            ctx = initialize_workspace(root / "vault")
            empty_local = root / "empty_local"
            empty_roaming = root / "empty_roaming"
            custom_dir = root / "custom_claude"
            self._make_idb(custom_dir)
            sid = "44444444-4444-4444-4444-444444444444"
            tree = {"conversationUuid": sid, "messages": [row("u-c", "human", "custom hi")]}

            env = {"LOCALAPPDATA": str(empty_local), "APPDATA": str(empty_roaming), "JIEDU_CLAUDE_USER_DATA_DIR": ""}
            with patch.dict(os.environ, env), \
                 patch.object(claude_source_adapter, "_running_claude_user_data_dirs", return_value=()), \
                 patch.object(claude_source_adapter, "_read_current_trees", return_value=({sid: tree}, 0, True)):
                # Adapter starts with NO detected source; passing custom_user_data_dir to configure()
                # must bind and validate the new directory BEFORE discover().
                adapter = ClaudeSourceAdapter(ctx)
                self.assertTrue(adapter.status()["source_missing"])
                configured = adapter.configure("all", owner_confirmed=True, custom_user_data_dir=custom_dir)
                self.assertTrue(configured["enabled"])
                self.assertEqual("manual_custom", configured["source_kind"])
                self.assertFalse(configured["source_missing"])

    def test_modern_tool_blocks_preserve_final_text_and_deterministic_needs_review_short_circuits(self):
        import os
        from datetime import datetime, timedelta, timezone
        from knowledge_bridge import claude_source_adapter, doubao_indexeddb_source
        from knowledge_bridge.durable_state import read_object, write_object

        # 1. Modern Claude content blocks (server_tool_use / web_search_tool_result / mcp_tool_use / mcp_tool_result / citation)
        #    MUST advance tool boundary cleanly, preserve final text, and raise 0 needs_review issues.
        modern_assistant = {
            "uuid": "a-modern",
            "sender": "assistant",
            "stop_reason": "end_turn",
            "content": [
                {"type": "thinking", "thinking": "INTERNAL_THOUGHT"},
                {"type": "text", "text": "PRE_TOOL_NARRATION"},
                {"type": "server_tool_use", "id": "srv_1", "name": "web_search"},
                {"type": "web_search_tool_result", "tool_use_id": "srv_1", "content": []},
                {"type": "mcp_tool_use", "id": "mcp_1", "name": "knowledge_search"},
                {"type": "mcp_tool_result", "tool_use_id": "mcp_1", "content": []},
                {"type": "redacted_thinking", "data": "REDACTED"},
                {"type": "citation", "source": "doc-1"},
                {"type": "text", "text": "最终可见结论：现代工具块正常兼容。"},
            ],
        }
        modern_issues = []
        modern_msgs = _messages({"messages": [row("u-1", "human", "问题"), modern_assistant]}, diagnostics=modern_issues)
        self.assertEqual([], modern_issues)
        self.assertEqual(["问题", "最终可见结论：现代工具块正常兼容。"], [m.content for m in modern_msgs])
        self.assertNotIn("INTERNAL_THOUGHT", repr(modern_msgs))
        self.assertNotIn("PRE_TOOL_NARRATION", repr(modern_msgs))

        # 2. Deterministic needs_review (empty_final_answer / archive_message_conflict) on disk-backed adapter:
        #    sync #1 runs 1 snapshot; syncs #2..#5 short-circuit with 0 additional consistent_snapshot calls!
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            ctx = initialize_workspace(root / "vault")
            user_dir = root / "claude_data"
            self._make_idb(user_dir)
            sid = "55555555-5555-5555-5555-555555555555"
            empty_row = row("a-empty")
            empty_row["content"] = []
            tree = {"conversationUuid": sid, "messages": [row("u-ok", "human", "正常问题"), empty_row, row("a-ok", "assistant", "正常回答")]}
            env = {
                "LOCALAPPDATA": str(root / "empty_local"),
                "APPDATA": str(root / "empty_roaming"),
                "JIEDU_CLAUDE_USER_DATA_DIR": str(user_dir),
            }
            with patch.dict(os.environ, env), \
                 patch.object(claude_source_adapter, "_running_claude_user_data_dirs", return_value=()), \
                 patch.object(claude_source_adapter, "_read_current_trees", return_value=({sid: tree}, 0, True)):
                adapter = ClaudeSourceAdapter(ctx)
                adapter.configure("all", owner_confirmed=True)

                with patch.object(doubao_indexeddb_source, "consistent_snapshot", wraps=doubao_indexeddb_source.consistent_snapshot) as spy_snap:
                    first = adapter.sync()
                    self.assertEqual(2, first["saved_this_sync"])
                    self.assertIsNotNone(first["last_error"])
                    self.assertEqual(1, spy_snap.call_count)

                    # Syncs #2..#5 on unchanged disk MUST all short-circuit (total snapshots remains 1!)
                    for _ in range(4):
                        nxt = adapter.sync()
                        self.assertTrue(nxt.get("cache_unchanged"))
                        self.assertEqual(0, nxt["saved_this_sync"])
                        self.assertIsNotNone(nxt["last_error"])
                    self.assertEqual(1, spy_snap.call_count)

                    # Heartbeat refreshes after >30s even during deterministic needs_review short-circuit
                    stale_ts = (datetime.now(timezone.utc) - timedelta(seconds=95)).isoformat()
                    st_obj = read_object(adapter.state_path)
                    st_obj["last_sync_at"] = stale_ts
                    write_object(adapter.state_path, st_obj)
                    hb = adapter.sync()
                    self.assertTrue(hb.get("cache_unchanged"))
                    self.assertEqual(1, spy_snap.call_count)
                    self.assertNotEqual(stale_ts, hb["last_sync_at"])

                    # Legacy state without last_error_transient key MUST rescan once to classify
                    st_legacy = read_object(adapter.state_path)
                    st_legacy.pop("last_error_transient", None)
                    write_object(adapter.state_path, st_legacy)
                    rescanned = adapter.sync()
                    self.assertFalse(rescanned.get("cache_unchanged"))
                    self.assertEqual(2, spy_snap.call_count)
                    self.assertIs(read_object(adapter.state_path).get("last_error_transient"), False)
                    # Next sync short-circuits again
                    again = adapter.sync()
                    self.assertTrue(again.get("cache_unchanged"))
                    self.assertEqual(2, spy_snap.call_count)

    def test_run_outer_exception_marks_transient_and_clears_cache_signature(self):
        import os
        import threading
        from knowledge_bridge import claude_source_adapter, doubao_indexeddb_source
        from knowledge_bridge.durable_state import read_object, write_object
        from knowledge_bridge.workspace import runtime_workspace_override

        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            ctx = initialize_workspace(root / "vault")
            user_dir = root / "claude_data"
            self._make_idb(user_dir)
            sid = "66666666-6666-6666-6666-666666666666"
            empty_row = row("a-empty")
            empty_row["content"] = []
            tree = {"conversationUuid": sid, "messages": [row("u-ok", "human", "问题"), empty_row, row("a-ok", "assistant", "回答")]}
            env = {
                "LOCALAPPDATA": str(root / "empty_local"),
                "APPDATA": str(root / "empty_roaming"),
                "JIEDU_CLAUDE_USER_DATA_DIR": str(user_dir),
            }
            with runtime_workspace_override(ctx), \
                 patch.dict(os.environ, env), \
                 patch.object(claude_source_adapter, "_running_claude_user_data_dirs", return_value=()), \
                 patch.object(claude_source_adapter, "_read_current_trees", return_value=({sid: tree}, 0, True)):
                adapter = ClaudeSourceAdapter(ctx)
                adapter.configure("all", owner_confirmed=True)
                # 1. First sync produces deterministic needs_review (last_error_transient=False, cache_signature set)
                adapter.sync()
                st_before = read_object(adapter.state_path)
                self.assertIs(st_before.get("last_error_transient"), False)
                self.assertIsNotNone(st_before.get("cache_signature"))

                # 2. Simulate unexpected exception escaping adapter.sync() inside run()
                stop_ev = threading.Event()
                def _boom_sync(self_inner):
                    stop_ev.set()
                    raise RuntimeError("synthetic outer boom")
                with patch.object(ClaudeSourceAdapter, "sync", _boom_sync):
                    claude_source_adapter.run(interval=0.01, stop_event=stop_ev)

                st_after = read_object(adapter.state_path)
                self.assertEqual("Claude 采集检查未完成：RuntimeError", st_after.get("last_error"))
                self.assertIs(st_after.get("last_error_transient"), True)
                self.assertIsNone(st_after.get("cache_signature"))

                # 3. Subsequent sync on unchanged disk MUST NOT short-circuit
                with patch.object(doubao_indexeddb_source, "consistent_snapshot", wraps=doubao_indexeddb_source.consistent_snapshot) as spy_snap:
                    recovered = adapter.sync()
                    self.assertFalse(recovered.get("cache_unchanged"))
                    self.assertEqual(1, spy_snap.call_count)

    def test_hub_32_read_and_all_unreadable_hard_error_and_local_source_status_fields(self):
        import sys
        import types
        from knowledge_bridge import claude_source_adapter, local_source_status
        from knowledge_bridge.source_adapters import classify_collector_issue
        from knowledge_bridge.workspace import runtime_workspace_override

        sid_ok = "77777777-7777-7777-7777-777777777777"
        sid_v4 = "88888888-8888-8888-8888-888888888888"

        class _FakeRec:
            def __init__(self, seq, value, is_live=True):
                self.ldb_seq_no = seq
                self.value = value
                self.is_live = is_live

        class _FakeStore:
            def __init__(self, records):
                self._records = records

            def iterate_records(self, **_kwargs):
                return iter(self._records)

        class _FakeDBObj:
            def __init__(self, records):
                self.object_store_names = ["trees"]
                self._store = _FakeStore(records)

            def __getitem__(self, name):
                assert name == "trees"
                return self._store

        class _FakeIndexedDB:
            def __init__(self, records):
                self.database_ids = [types.SimpleNamespace(dbid_no=1)]
                self._db = _FakeDBObj(records)

            def __getitem__(self, dbid):
                assert dbid == 1
                return self._db

            def close(self):
                pass

        rec_32 = _FakeRec(10, {
            "product": "hub",
            "v": "3.2.hub",
            "conversationUuid": sid_ok,
            "tree": {
                "kind": "hub_transcript",
                "conversationUuid": sid_ok,
                "messages": [
                    row("u-32", "human", "桌面版 3.2.hub 问题"),
                    row("a-32", "assistant", "桌面版 3.2.hub 答复"),
                ],
            },
        })
        rec_40 = _FakeRec(11, {
            "product": "hub",
            "v": "4.0.hub",
            "conversationUuid": sid_v4,
            "tree": {
                "kind": "hub_transcript",
                "conversationUuid": sid_v4,
                "messages": [row("u-40", "human", "unsupported v4")],
            },
        })

        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            ctx = initialize_workspace(root / "vault")
            idb = root / "idb" / "https_claude.ai_0.indexeddb.leveldb"
            blob = root / "idb" / "https_claude.ai_0.indexeddb.blob"
            idb.mkdir(parents=True, exist_ok=True)
            blob.mkdir(parents=True, exist_ok=True)
            (idb / "CURRENT").write_text("MANIFEST-000001\n", encoding="utf-8")

            # 1. 3.2.hub parses cleanly while 4.0.hub is strictly rejected as unreadable.
            from ccl_chromium_reader import ccl_chromium_indexeddb
            from knowledge_bridge import doubao_indexeddb_source

            with patch.object(ccl_chromium_indexeddb, "WrappedIndexDB", side_effect=lambda _ldb, _blob: _FakeIndexedDB([rec_32, rec_40])), \
                 patch.object(doubao_indexeddb_source, "_latest_records", return_value=([rec_32, rec_40], 0, 0, True)):
                trees, errors, verified = claude_source_adapter._read_current_trees(idb, blob)
            self.assertEqual([sid_ok], sorted(trees.keys()))
            self.assertEqual(1, errors)
            self.assertTrue(verified)

            # 2. Partial readable (trees non-empty, errors > 0) keeps soft notice;
            #    All unreadable (trees empty, errors > 0) emits hard error even under policy="selected".
            state_box = {"trees": {sid_ok: trees[sid_ok]}, "errors": 1, "verified": True}
            adapter = ClaudeSourceAdapter(
                ctx, leveldb=idb, blob=blob,
                reader=lambda: (state_box["trees"], state_box["errors"], state_box["verified"]),
            )
            adapter.configure("selected", [sid_ok], owner_confirmed=True)

            partial_res = adapter.sync()
            self.assertEqual(2, partial_res["saved_this_sync"])
            self.assertEqual("Claude 当前缓存有不可读记录；仅已确认可读会话被采集", partial_res["last_error"])
            self.assertEqual("soft", classify_collector_issue({"last_error": partial_res["last_error"]}))

            with runtime_workspace_override(ctx), \
                 patch.object(claude_source_adapter, "ClaudeSourceAdapter", return_value=adapter):
                ls_partial = next(s for s in local_source_status.status()["sources"] if s["id"] == "claude")
            self.assertEqual([sid_ok], ls_partial["current_session_ids"])
            self.assertEqual(1, ls_partial["current_decode_errors"])
            self.assertEqual(1, ls_partial["history"]["current_decode_errors"])
            self.assertEqual("partial", ls_partial["history"]["status"])
            self.assertEqual("soft", ls_partial["issue_severity"])

            # Now all live trees become unreadable (e.g. 4.0.hub upgrade: 0 readable, 10 decode errors).
            state_box["trees"] = {}
            state_box["errors"] = 10
            all_bad_res = adapter.sync()
            self.assertEqual(0, all_bad_res["saved_this_sync"])
            self.assertEqual(
                "Claude 本机缓存全部不可读（可能版本格式已升级），暂未采集新对话",
                all_bad_res["last_error"],
            )
            self.assertEqual("hard", classify_collector_issue({"last_error": all_bad_res["last_error"]}))

            with runtime_workspace_override(ctx), \
                 patch.object(claude_source_adapter, "ClaudeSourceAdapter", return_value=adapter):
                ls_hard = next(s for s in local_source_status.status()["sources"] if s["id"] == "claude")
            self.assertEqual([], ls_hard["current_session_ids"])
            self.assertEqual(10, ls_hard["current_decode_errors"])
            self.assertEqual(10, ls_hard["history"]["current_decode_errors"])
            self.assertEqual("error", ls_hard["history"]["status"])
            self.assertEqual("hard", ls_hard["issue_severity"])
            self.assertEqual("attention", ls_hard["unified_status"])
