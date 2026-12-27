import importlib.util
import json
import os
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from knowledge_bridge.index_gate import IndexBusyError, IndexWriteGate
from knowledge_bridge.workspace import initialize_workspace

_HAS_SEMANTIC_RUNTIME = all(
    importlib.util.find_spec(pkg) is not None
    for pkg in ("numpy", "lancedb", "torch", "sentence_transformers", "sklearn")
)


HOLDER = r'''
import sys,time
from pathlib import Path
from knowledge_bridge.index_gate import IndexWriteGate
from knowledge_bridge.workspace import load_workspace
gate=IndexWriteGate(load_workspace(Path(sys.argv[1])))
with gate.hold(sys.argv[2],5):
    print("LOCKED",flush=True)
    time.sleep(float(sys.argv[3]))
'''


class IndexGateProcessTests(unittest.TestCase):
    def _python(self):
        candidate=Path(__file__).resolve().parents[1]/".venv312"/"Scripts"/"python.exe"
        return str(candidate if candidate.exists() else Path(sys.executable))

    def test_two_real_processes_allow_only_one_writer(self):
        with tempfile.TemporaryDirectory() as temporary:
            context=initialize_workspace(Path(temporary)/"workspace")
            first=subprocess.Popen([self._python(),"-c",HOLDER,str(context.root),"first", "1.5"],
                cwd=Path(__file__).resolve().parents[1],stdout=subprocess.PIPE,stderr=subprocess.PIPE,
                text=True,encoding="utf-8",env=os.environ.copy())
            self.assertEqual("LOCKED",first.stdout.readline().strip())
            gate=IndexWriteGate(context);started=time.monotonic()
            with self.assertRaises(IndexBusyError) as caught:
                with gate.hold("second",timeout=.25):pass
            self.assertLess(time.monotonic()-started,1.2)
            self.assertEqual("first",caught.exception.owner["operation"])
            self.assertEqual(0,first.wait(timeout=5),first.stderr.read())
            first.stdout.close();first.stderr.close()
            with gate.hold("after",timeout=.5):pass

    def test_abnormal_exit_recovers_only_after_os_lock_release(self):
        with tempfile.TemporaryDirectory() as temporary:
            context=initialize_workspace(Path(temporary)/"workspace")
            child=subprocess.Popen([self._python(),"-c",HOLDER,str(context.root),"crash", "30"],
                cwd=Path(__file__).resolve().parents[1],stdout=subprocess.PIPE,stderr=subprocess.PIPE,
                text=True,encoding="utf-8",env=os.environ.copy())
            self.assertEqual("LOCKED",child.stdout.readline().strip())
            gate=IndexWriteGate(context)
            self.assertFalse(gate.recover_if_abandoned())
            child.kill();child.wait(timeout=5)
            child.stdout.close();child.stderr.close()
            self.assertTrue(gate.recover_if_abandoned())
            audit=gate.audit_path.read_text("utf-8")
            self.assertIn('"previous_operation":"crash"',audit)


class IndexGenerationTests(unittest.TestCase):
    @unittest.skipUnless(_HAS_SEMANTIC_RUNTIME, "requires semantic ML runtime")
    def test_empty_evidence_rebuild_reports_throttle_without_loading_model(self):
        import knowledge_bridge.evidence_index as evidence_index
        with tempfile.TemporaryDirectory() as temporary:
            context=initialize_workspace(Path(temporary)/'workspace')
            with patch.dict(os.environ,{'KNOWLEDGE_BRIDGE_EMBEDDING_DUTY_CYCLE':'.5'},clear=False), \
                 patch('knowledge_bridge.core.local_model_status',return_value={'state':'available_unloaded'}):
                result=evidence_index.rebuild(context)
            self.assertEqual('rebuilt',result['status']);self.assertEqual(0,result['embedded_chunks'])
            self.assertEqual(.5,result['throttle_duty_cycle']);self.assertEqual(0,result['throttle_wait_seconds'])
            self.assertTrue((context.index_root('evidence')/'active-vector.json').is_file())

    @unittest.skipUnless(_HAS_SEMANTIC_RUNTIME, "requires semantic ML runtime")
    def test_fp16_preference_falls_back_to_cpu_float32_without_cuda(self):
        import knowledge_bridge.core as core
        marker=object()
        with patch.dict(os.environ,{'KNOWLEDGE_BRIDGE_MODEL_PRECISION':'fp16'},clear=False), \
             patch.object(core,'_model',None),patch.object(core,'_model_error',None), \
             patch('sentence_transformers.SentenceTransformer',return_value=marker), \
             patch('torch.cuda.is_available',return_value=False):
            self.assertIs(core.model(local_only=True),marker)
            self.assertIs(core._model,marker)
            self.assertEqual('loaded',core.local_model_status()['state'])
            self.assertEqual(4,core.configured_embedding_batch_size())

    @unittest.skipUnless(_HAS_SEMANTIC_RUNTIME, "requires semantic ML runtime")
    def test_evidence_build_can_cancel_without_switching_pointer(self):
        import knowledge_bridge.evidence_index as evidence_index
        with tempfile.TemporaryDirectory() as temporary:
            context=initialize_workspace(Path(temporary)/'workspace')
            evidence=context.raw_archive/'fixture.md';evidence.write_text('# 证据\n\n取消前不应切换。','utf-8')
            cancelled=threading.Event();cancelled.set()
            result=evidence_index.rebuild(context,operation='fixture_cancel',cancel_event=cancelled)
            self.assertEqual('cancelled',result['status']);self.assertFalse(result['pointer_switched'])
            self.assertFalse((context.index_root('evidence')/'active-vector.json').exists())

    @unittest.skipUnless(_HAS_SEMANTIC_RUNTIME, "requires semantic ML runtime")
    def test_throttled_evidence_build_wait_is_cancel_responsive(self):
        import numpy as np
        import knowledge_bridge.evidence_index as evidence_index
        class CancelDuringWait:
            def __init__(self):self.waits=[]
            def is_set(self):return False
            def wait(self,seconds):self.waits.append(seconds);return True
        with tempfile.TemporaryDirectory() as temporary:
            context=initialize_workspace(Path(temporary)/'workspace')
            evidence=context.raw_archive/'fixture.md';evidence.write_text('# A\n\n第一块。\n\n# B\n\n第二块。','utf-8')
            cancel=CancelDuringWait()
            def fake_embed(texts,**_):time.sleep(.01);return np.ones((len(texts),4),dtype='float32')
            with patch.dict(os.environ,{'KNOWLEDGE_BRIDGE_EMBEDDING_DUTY_CYCLE':'.5','KNOWLEDGE_BRIDGE_EMBEDDING_BATCH_SIZE':'1'}), \
                 patch('knowledge_bridge.core.model',return_value=object()),patch('knowledge_bridge.core.embed',side_effect=fake_embed):
                result=evidence_index.rebuild(context,cancel_event=cancel)
            self.assertEqual('cancelled',result['status']);self.assertEqual(1,result['embedded_chunks'])
            self.assertTrue(cancel.waits and cancel.waits[0]>=.009)
            self.assertEqual(.5,result['throttle_duty_cycle']);self.assertFalse(result['pointer_switched'])

    @unittest.skipUnless(_HAS_SEMANTIC_RUNTIME, "requires semantic ML runtime")
    def test_evidence_generation_isolated_atomic_and_incremental(self):
        import numpy as np
        import knowledge_bridge.evidence_index as evidence_index
        from knowledge_bridge.archive_store import ArchiveStore
        with tempfile.TemporaryDirectory() as temporary:
            context=initialize_workspace(Path(temporary)/"workspace");store=ArchiveStore(context)
            session=store.ensure_session(source_key='codex',source_session_id='fixture-session',title='虚构证据')
            store.append_message(session['session_key'],message_id='m1',role='user',content='最初选择甲方案。')
            store.append_message(session['session_key'],message_id='m1b',role='assistant',content='收到甲方案。')
            def fake_embed(texts,**_):return np.asarray([[float(i+1),0.0,0.0,1.0] for i,_ in enumerate(texts)],dtype='float32')
            with patch('knowledge_bridge.core.embed',side_effect=fake_embed),patch('knowledge_bridge.core.local_model_status',return_value={'state':'loaded'}):
                built=evidence_index.rebuild(context,operation='fixture_evidence')
                self.assertEqual('rebuilt',built['status']);self.assertGreater(built['embedded_chunks'],0)
                formal=context.index_root('formal')/'active.json';self.assertFalse(formal.exists())
                pointer=(context.index_root('evidence')/'active-vector.json').read_bytes()
                store.append_message(session['session_key'],message_id='m2',role='user',content='后来纠正为乙方案。')
                conversation=Path(store.session(session['session_key'])['archive_path'])/'01_对话'/'conversation.md'
                changed=evidence_index.sync([context.relative(conversation)],context,operation='fixture_incremental',lock_timeout=1)
                self.assertEqual('incremental_synced',changed['status']);self.assertGreater(changed['embedded_chunks'],0)
                self.assertLessEqual(changed['embedded_chunks'],2);self.assertGreaterEqual(changed['reused_vectors'],1)
                self.assertNotEqual(pointer,(context.index_root('evidence')/'active-vector.json').read_bytes())
                rows=evidence_index.table(context).to_arrow().to_pylist()
                self.assertEqual(len(rows),len({row['chunk_id'] for row in rows}))
                self.assertTrue(any(row['message_id']=='m2' and row['source_version'] for row in rows))
                stable=(context.index_root('evidence')/'active-vector.json').read_bytes()
                store.append_message(session['session_key'],message_id='m3',role='user',content='第三条消息。')
                with patch('knowledge_bridge.core.embed',side_effect=RuntimeError('fictional evidence build failure')):
                    with self.assertRaisesRegex(RuntimeError,'fictional'):
                        evidence_index.sync([context.relative(conversation)],context,operation='fixture_failure',lock_timeout=1)
                self.assertEqual(stable,(context.index_root('evidence')/'active-vector.json').read_bytes())

    def test_attachment_message_headings_do_not_collide_with_canonical_conversation(self):
        import knowledge_bridge.evidence_index as evidence_index
        from knowledge_bridge.archive_store import ArchiveStore
        with tempfile.TemporaryDirectory() as temporary:
            context=initialize_workspace(Path(temporary)/'workspace');store=ArchiveStore(context)
            session=store.ensure_session(source_key='codex',source_session_id='same-message',title='块身份')
            store.append_message(session['session_key'],message_id='m1',role='user',content='标准正文。')
            folder=Path(store.session(session['session_key'])['archive_path'])
            conversation=folder/'01_对话'/'conversation.md'
            attachment=folder/'02_附件'/'带消息标题.md';attachment.write_text('## MESSAGE m1｜USER\n\n附件派生正文。','utf-8')
            canonical=evidence_index.rows_for_file(conversation,context)[1]
            derived=evidence_index.rows_for_file(attachment,context)[1]
            self.assertFalse({row['chunk_id'] for row in canonical}&{row['chunk_id'] for row in derived})
            self.assertTrue(all(row['source_type']=='raw_chat' for row in canonical))
            self.assertTrue(all(row['source_type']=='derived_document' for row in derived))

    @unittest.skipUnless(_HAS_SEMANTIC_RUNTIME, "requires semantic ML runtime")
    def test_rebuild_switches_only_valid_unique_generation_and_failure_keeps_old(self):
        import numpy as np
        import knowledge_bridge.core as core
        with tempfile.TemporaryDirectory() as temporary:
            context=initialize_workspace(Path(temporary)/"workspace")
            (context.knowledge/"a.md").write_text("# A\n\nalpha unique body",encoding="utf-8")
            (context.projects/"demo").mkdir()
            (context.projects/"demo"/"b.md").write_text("# B\n\nbeta unique body",encoding="utf-8")
            formal=context.index_root("formal")
            replacements={"VAULT":context.root,"_WORKSPACE":context,"DB_PATH":formal/"lancedb",
                          "STATE_PATH":formal/"state.json","ACTIVE_INDEX_PATH":formal/"active.json",
                          "GENERATION_ROOT":formal/"generations"}
            def fake_embed(texts,**_):return np.asarray([[float(i+1),0.0,0.0,1.0] for i,_ in enumerate(texts)],dtype="float32")
            with patch.multiple(core,**replacements),patch.object(core,"active_workspace",return_value=context),patch.object(core,"embed",side_effect=fake_embed):
                result=core.rebuild_index(operation="test_rebuild")
                self.assertEqual("rebuilt",result["status"])
                rows=core.all_rows();self.assertEqual(len(rows),len({row["chunk_id"] for row in rows}))
                self.assertEqual(set(core.state()["files"]),{"02_\u9879\u76ee/demo/b.md","03_\u77e5\u8bc6/a.md"})
                pointer_before=(formal/"active.json").read_bytes();rows_before=rows
                with patch.object(core,"embed",side_effect=RuntimeError("fictional build failure")):
                    with self.assertRaisesRegex(RuntimeError,"fictional"):
                        core.rebuild_index(operation="failed_rebuild")
                self.assertEqual(pointer_before,(formal/"active.json").read_bytes())
                self.assertEqual([row["chunk_id"] for row in rows_before],[row["chunk_id"] for row in core.all_rows()])

    @unittest.skipUnless(_HAS_SEMANTIC_RUNTIME, "requires semantic ML runtime")
    def test_incremental_sync_reports_generation_source_versions_changes_and_deletions(self):
        import numpy as np
        import knowledge_bridge.core as core
        with tempfile.TemporaryDirectory() as temporary:
            context=initialize_workspace(Path(temporary)/"workspace");formal=context.index_root("formal")
            a=context.knowledge/"a.md";a.write_text("# A\n\nalpha",encoding="utf-8")
            replacements={"VAULT":context.root,"_WORKSPACE":context,"DB_PATH":formal/"lancedb",
                          "STATE_PATH":formal/"state.json","ACTIVE_INDEX_PATH":formal/"active.json",
                          "GENERATION_ROOT":formal/"generations"}
            def fake_embed(texts,**_):return np.asarray([[float(i+1),0.0,0.0,1.0] for i,_ in enumerate(texts)],dtype="float32")
            with patch.multiple(core,**replacements),patch.object(core,"active_workspace",return_value=context),patch.object(core,"embed",side_effect=fake_embed):
                built=core.rebuild_index(operation="fixture_build");generation=built["generation"]
                before=core.state()["source_version"];a.write_text("# A\n\nalpha changed",encoding="utf-8")
                b=context.knowledge/"b.md";b.write_text("# B\n\nbeta",encoding="utf-8")
                changed=core.sync(paths=["03_知识/a.md","03_知识/b.md"],operation="fixture_incremental")
                self.assertEqual("incremental_synced",changed["status"]);self.assertEqual(generation,changed["generation"])
                self.assertEqual(before,changed["source_version_before"]);self.assertNotEqual(before,changed["source_version_after"])
                self.assertEqual(["03_知识/a.md","03_知识/b.md"],changed["changed_paths"]);self.assertGreater(changed["embedded_chunks"],0)
                b.unlink();deleted=core.sync(paths=["03_知识/b.md"],operation="fixture_delete")
                self.assertEqual(["03_知识/b.md"],deleted["deleted_paths"]);self.assertEqual(generation,deleted["generation"])
                audit=(context.audit/"index-incremental.jsonl").read_text("utf-8")
                self.assertIn('"operation":"fixture_incremental"',audit);self.assertIn('"operation":"fixture_delete"',audit)

    @unittest.skipUnless(_HAS_SEMANTIC_RUNTIME, "requires semantic ML runtime")
    def test_watcher_retains_paths_while_rebuild_is_busy(self):
        import knowledge_bridge.watcher as watcher
        handler=watcher.Handler();handler._pending={"03_\u77e5\u8bc6/a.md"};handler._last_change=0
        with patch.object(watcher,"sync",side_effect=[{"status":"index_busy"},{"added_or_modified":1}]):
            handler.flush(force=True);self.assertEqual({"03_\u77e5\u8bc6/a.md"},handler._pending)
            handler.flush(force=True);self.assertFalse(handler._pending)

    @unittest.skipUnless(_HAS_SEMANTIC_RUNTIME, "requires semantic ML runtime")
    def test_background_evidence_sync_failure_keeps_active_generation(self):
        from knowledge_bridge import evidence_index
        with tempfile.TemporaryDirectory() as temporary:
            context=initialize_workspace(Path(temporary)/'workspace');pointer=context.index_root('evidence')/'active-vector.json'
            pointer.parent.mkdir(parents=True,exist_ok=True);pointer.write_bytes(b'{"generation":"stable"}\n');before=pointer.read_bytes()
            evidence_index._SYNC_THREAD=None
            with patch.object(evidence_index,'sync',return_value={'status':'failed'}):
                self.assertEqual('started',evidence_index.start_sync(context)['status']);evidence_index._SYNC_THREAD.join(5)
            self.assertEqual(before,pointer.read_bytes())

    @unittest.skipUnless(os.name=='nt','Windows extended path syntax')
    def test_watcher_normalizes_windows_extended_length_event_paths(self):
        import knowledge_bridge.watcher as watcher
        with tempfile.TemporaryDirectory() as temporary:
            context=initialize_workspace(Path(temporary)/'workspace')
            target=context.knowledge/'a.md';target.write_text('x','utf-8')
            extended=Path('\\\\?\\'+str(target.resolve()))
            with patch.object(watcher,'VAULT',context.root):
                self.assertEqual('03_知识/a.md',watcher._relative(extended).as_posix())

    @unittest.skipUnless(_HAS_SEMANTIC_RUNTIME, "requires semantic ML runtime")
    def test_rebuild_and_sync_do_not_build_unused_fts_and_quality_has_no_eval_boosts(self):
        import numpy as np
        import knowledge_bridge.core as core

        self.assertFalse(hasattr(core, "_fts"))
        # Early eval hardcoded expansion & boost words must be removed
        terms = core._lexical_terms("不满 跨聊天 主要解决")
        for removed in ("停止重试", "协作档案", "带走", "幻觉", "聊天窗口"):
            self.assertNotIn(removed, terms)
        long_text = "这是一段足够长的普通技术记录正文，包含真实需求、不满和主要解决等普通词汇，用于验证不再触发早期评测专用硬编码加权。"
        self.assertEqual(1.0, core._quality({"source_type": "vault_document", "content": long_text, "knowledge_layer": "00_系统"}, "我为什么不满主要解决什么跨聊天"))
        # Reasonable demotions remain intact
        self.assertAlmostEqual(0.18, core._quality({"source_type": "raw_chat_metadata", "content": long_text}, "测试"))
        self.assertAlmostEqual(0.18, core._quality({"source_type": "vault_document", "content": "[[索引页]]"}, "测试"))
        self.assertAlmostEqual(0.68, core._quality({"source_type": "vault_document", "content": "短文本"}, "测试"))

        # Verify rebuild_index and incremental sync never invoke create_fts_index
        with tempfile.TemporaryDirectory() as temporary:
            context = initialize_workspace(Path(temporary) / "workspace")
            (context.knowledge / "a.md").write_text("# A\n\nalpha unique body", encoding="utf-8")
            formal = context.index_root("formal")
            replacements = {
                "VAULT": context.root, "_WORKSPACE": context, "DB_PATH": formal / "lancedb",
                "STATE_PATH": formal / "state.json", "ACTIVE_INDEX_PATH": formal / "active.json",
                "GENERATION_ROOT": formal / "generations",
            }
            def fake_embed(texts, **_):
                return np.asarray([[float(i + 1), 0.0, 0.0, 1.0] for i, _ in enumerate(texts)], dtype="float32")
            real_db = core.db
            class _NoFTSTable:
                def __init__(self, inner): self._inner = inner
                def create_fts_index(self, *args, **kwargs):
                    raise AssertionError("unused LanceDB FTS index must not be created")
                def __getattr__(self, name): return getattr(self._inner, name)
            class _NoFTSDB:
                def __init__(self, inner): self._inner = inner
                def create_table(self, *args, **kwargs): return _NoFTSTable(self._inner.create_table(*args, **kwargs))
                def open_table(self, *args, **kwargs): return _NoFTSTable(self._inner.open_table(*args, **kwargs))
                def __getattr__(self, name): return getattr(self._inner, name)
            with patch.multiple(core, **replacements), \
                 patch.object(core, "active_workspace", return_value=context), \
                 patch.object(core, "embed", side_effect=fake_embed), \
                 patch.object(core, "db", side_effect=lambda: _NoFTSDB(real_db())):
                rebuilt = core.rebuild_index(operation="no_fts_rebuild")
                self.assertEqual("rebuilt", rebuilt["status"])
                (context.knowledge / "b.md").write_text("# B\n\nbeta unique body", encoding="utf-8")
                synced = core.sync(paths=["03_知识/b.md"], operation="no_fts_sync")
                self.assertEqual("incremental_synced", synced["status"])

    def test_core_imports_without_lancedb_and_lazy_connect_reports_missing_dependency(self):
        import subprocess
        import sys

        repo = str(Path(__file__).resolve().parents[1])
        with tempfile.TemporaryDirectory() as tmp:
            script = (
                "import importlib.abc, os, sys\n"
                "class BlockLance(importlib.abc.MetaPathFinder):\n"
                "    def find_spec(self, fullname, path, target=None):\n"
                "        if fullname in {'lancedb', 'pyarrow'} or fullname.startswith(('lancedb.', 'pyarrow.')):\n"
                "            raise ModuleNotFoundError(f'blocked {fullname}')\n"
                "        return None\n"
                "sys.meta_path.insert(0, BlockLance())\n"
                f"sys.path.insert(0, {repo!r})\n"
                "from knowledge_bridge import core\n"
                "from knowledge_bridge.workspace import initialize_workspace, runtime_workspace_override\n"
                f"ws = initialize_workspace({str(Path(tmp) / 'vault')!r})\n"
                "with runtime_workspace_override(ws):\n"
                "    assert core.table() is None\n"
                "    assert not core.DB_PATH.exists(), 'DB_PATH should not exist before db()'\n"
                "    try:\n"
                "        core.db()\n"
                "        raise AssertionError('expected ImportError')\n"
                "    except ImportError as exc:\n"
                "        assert 'lancedb' in str(exc), str(exc)\n"
                "    assert not core.DB_PATH.exists(), 'failed db() must not create empty DB_PATH dir'\n"
                "    assert core.table() is None, 'subsequent table() must still return None'\n"
                "print('LAZY_LANCEDB_OK')\n"
            )
            env = {
                **os.environ,
                "KNOWLEDGE_BRIDGE_LOCAL_DATA": str(Path(tmp) / "local"),
                "PYTHONNOUSERSITE": "1",
                "PYTHONUTF8": "1",
            }
            done = subprocess.run([sys.executable, "-B", "-c", script], capture_output=True, text=True, env=env, timeout=30)
            self.assertEqual(0, done.returncode, done.stderr + done.stdout)
            self.assertIn("LAZY_LANCEDB_OK", done.stdout)

    def test_slim_core_zero_crash_with_25_ml_ocr_packages_blocked(self):
        import subprocess
        import sys

        repo = str(Path(__file__).resolve().parents[1])
        with tempfile.TemporaryDirectory(prefix="jiedu-slim-core-") as tmp:
            script = f"""
import importlib.abc, json, os, sys
from pathlib import Path
from unittest.mock import patch

BLOCKED = {{
    "numpy", "lancedb", "lance", "torch", "torchvision", "torchaudio",
    "transformers", "sentence_transformers", "pyarrow", "scipy",
    "sklearn", "scikit_learn", "umap", "numba", "llvmlite", "pynndescent",
    "rapidocr", "rapidocr_onnxruntime", "onnxruntime", "pypdfium2",
    "PIL", "cv2", "safetensors", "tokenizers", "huggingface_hub",
}}

class BlockHeavyML(importlib.abc.MetaPathFinder):
    def find_spec(self, fullname, path, target=None):
        root = fullname.split(".", 1)[0]
        if root in BLOCKED:
            raise ModuleNotFoundError(f"blocked heavy package: {{fullname}}")
        return None

sys.meta_path.insert(0, BlockHeavyML())
repo_path = Path({repo!r}).resolve()
sys.path = [
    p for p in sys.path
    if not (p and (Path(p) / "knowledge_bridge" / "__init__.py").is_file() and Path(p).resolve() != repo_path)
]
sys.path.insert(0, str(repo_path))

import knowledge_bridge
assert Path(knowledge_bridge.__file__).resolve().is_relative_to(repo_path)

from knowledge_bridge import (
    core, context_retrieval, document_converter, encoder_service,
    evidence_index, evidence_storage, evidence_updates, index_retention,
    knowledge_base, local_ocr, mcp_server, retrieval, watcher, web,
    workspace, workspace_vector,
)

base = Path({tmp!r})
ws = workspace.initialize_workspace(base / "vault")
doc = ws.knowledge / "精简核心说明.md"
doc.write_text("# 精简核心说明\\n\\n精简核心默认使用 FTS5 全文段落检索零崩溃运行。\\n", encoding="utf-8")
ordinary = ws.root / "普通笔记.md"
ordinary.write_text("# 普通笔记\\n\\n本机资料普通文档正文。\\n", encoding="utf-8")
raw_doc = ws.raw_archive / "demo.md"
raw_doc.parent.mkdir(parents=True, exist_ok=True)
raw_doc.write_text("# 归档\\n\\n历史对话摘录。\\n", encoding="utf-8")

# Simulate upgraded legacy user: old lancedb/ dirs + descriptors + inherited bge-m3 weights, NO ML runtime!
for kind, fname in (("formal", "active.json"), ("evidence", "active-vector.json"), ("workspace", "active-vector.json")):
    idx = ws.index_root(kind)
    (idx / "lancedb").mkdir(parents=True, exist_ok=True)
    (idx / fname).write_text(json.dumps({{"version": 2, "workspace_id": ws.workspace_id, "table": kind + "_00000000000000000000000000000000"}}), encoding="utf-8")

fake_cache = base / "models"
snap = fake_cache / "models--BAAI--bge-m3" / "snapshots" / "abc123"
snap.mkdir(parents=True, exist_ok=True)
(snap / "config.json").write_text("{{}}", encoding="utf-8")
(snap / "pytorch_model.bin").write_bytes(b"weights")

os.environ["KNOWLEDGE_BRIDGE_PROCESS_ROLE"] = "console"
assert encoder_service.enabled() is True

with workspace.runtime_workspace_override(ws), patch.dict(core.CFG, {{"model_cache": str(fake_cache)}}):
    # 1. local_model_status MUST NOT be overwritten to available_unloaded by encoder_service!
    ms = core.local_model_status()
    assert ms["state"] == "unavailable", ms
    assert ms["runtime_state"] == "unavailable", ms
    assert ms["installation_state"] == "extension_missing", ms
    assert ms["actual_vector_recall_ready"] is False, ms
    assert ms["semantic_runtime_available"] is False, ms
    assert ms["weights_installed"] is True, ms
    assert core.start_model_warmup() is False
    assert encoder_service.warmup() is False

    # 2. table() returns None on legacy lancedb dirs; db() still raises ImportError mentioning lancedb.
    assert core.table() is None
    assert evidence_index.table(ws) is None
    assert workspace_vector.table(ws) is None
    ws_empty = workspace.initialize_workspace(base / "vault_empty")
    with workspace.runtime_workspace_override(ws_empty):
        try:
            core.db()
            raise AssertionError("core.db() must raise ImportError")
        except ImportError as exc:
            assert "lancedb" in str(exc), str(exc)
        assert not core.DB_PATH.exists()

    # 3. Sync / rebuild / maintenance / retention all degrade cleanly without crashing.
    assert core.sync()["status"] == "extension_required"
    assert core.rebuild_index()["status"] == "extension_required"
    assert evidence_index.rebuild(ws)["status"] == "extension_required"
    assert evidence_index.start_rebuild(ws)["status"] == "extension_required"
    assert evidence_index.sync(None, ws)["status"] == "extension_required"
    assert workspace_vector.status(ws)["ready"] is False
    assert workspace_vector.status(ws)["extension_required"] is True
    assert workspace_vector.rebuild(ws)["status"] == "extension_required"
    assert workspace_vector.start_rebuild(ws)["status"] == "extension_required"
    assert not (ws.index_root("workspace") / "task.json").exists()
    assert evidence_storage.maintain(ws, {{"version": 2, "table": "evidence_0"}}, force=True) is None
    assert index_retention.prune(ws, "formal") == []

    # 4. evidence_updates.drain() short-circuits with extension_missing WITHOUT touching disk!
    evidence_updates.enqueue(["90_原始档案/demo.md"], context=ws)
    qpath = ws.queues / "evidence-updates.json"
    before_bytes = qpath.read_bytes()
    drain_res = evidence_updates.drain(ws, force=True)
    assert drain_res["status"] == "extension_missing", drain_res
    assert qpath.read_bytes() == before_bytes

    # 5. watcher.flush() clears _pending without looping and still rebuilds scope manifests!
    handler = watcher.Handler()
    handler._add(doc)
    handler._mark_scope(("03_知识", "精简核心说明.md"))
    flushed = handler.flush(force=True)
    assert flushed["status"] == "extension_required", flushed
    assert not handler._pending, "watcher _pending must be cleared"
    assert "formal" in flushed.get("scope_manifests", []), flushed

    # 6. Hybrid retrieval falls back cleanly to FTS5 with friendly extension reason.
    r = retrieval.RetrievalService(ws).search("精简核心", mode="hybrid", scope="formal")
    assert r["results"], r
    assert "语义搜索增强包" in (r.get("fallback_reason") or ""), r

    # 7. knowledge_base.build_index returns degraded WITHOUT mocking status,
    #    including a formal-only workspace (no ordinary_files -> indexed=False must NOT report empty_corpus).
    ws_formal_only = workspace.initialize_workspace(base / "vault_formal_only")
    (ws_formal_only.knowledge / "仅正式层.md").write_text("# 仅正式层\\n\\n正式层正文内容。\\n", encoding="utf-8")
    with workspace.runtime_workspace_override(ws_formal_only):
        knowledge_base.connect(str(ws_formal_only.root))
        built_formal = knowledge_base.build_index(owner_confirmed=True)
    assert built_formal["knowledge_base"]["indexed"] is False, built_formal
    assert built_formal["status"] == "degraded", built_formal
    assert built_formal["extension_required"] is True, built_formal
    assert "task_id" not in built_formal, built_formal

    knowledge_base.connect(str(ws.root))
    built = knowledge_base.build_index(owner_confirmed=True)
    assert built["status"] == "degraded", built
    assert built["extension_required"] is True
    assert "task_id" not in built
    # Also verify non-matching runtime workspace fallback branch reports workspace_index.extension_required=True!
    knowledge_base.connect(str(ws_formal_only.root))
    st_mismatch = knowledge_base.status()
    assert st_mismatch["connection_state"] == "restart_required", st_mismatch
    assert st_mismatch["workspace_index"]["extension_required"] is True, st_mismatch
    knowledge_base.connect(str(ws.root))

    # 7b. context_retrieval degrades cleanly without triggering numpy import.
    assert context_retrieval.build_context_index()["status"] == "extension_required"
    assert context_retrieval.context_search([1.0, 0.0]) == []

    # 8. mcp_server.search_memory skips neighbor_context cleanly when all_rows() is empty.
    with patch.object(mcp_server, "_knowledge_search_impl", return_value={{"results": [{{"source_path": "03_知识/精简核心说明.md", "message_id": "000001"}}]}}):
        mem = mcp_server.search_memory("精简核心")
    assert "neighbor_context" not in mem["results"][0]

    # 9. Web API routes: zero 500 across all endpoints (with real FastAPI lifespan under 25 blocked packages)!
    from fastapi.testclient import TestClient
    with TestClient(web.app) as client:
        r_health = client.get("/api/health")
        assert r_health.status_code == 200, r_health.text
        assert r_health.json()["vector_model"]["installation_state"] == "extension_missing"

        r_ov = client.get("/api/overview")
        assert r_ov.status_code == 200, r_ov.text

        r_kb = client.get("/api/knowledge-base")
        assert r_kb.status_code == 200, r_kb.text
        assert r_kb.json()["workspace_index"]["extension_required"] is True, r_kb.json()

        r_ss = client.get("/api/search/status")
        assert r_ss.status_code == 200, r_ss.text
        assert r_ss.json()["semantic_runtime_available"] is False
        assert r_ss.json()["scopes"]["evidence"]["vector_available"] is False

        r_cs = client.get("/api/context/status")
        assert r_cs.status_code == 200, r_cs.text
        assert r_cs.json()["ready"] is False
        assert r_cs.json()["extension_required"] is True

        r_map = client.get("/api/map")
        assert r_map.status_code == 200, r_map.text

        r_gen = client.post("/api/map/generate", json={{"owner_confirmed": True}})
        assert r_gen.status_code == 409, (r_gen.status_code, r_gen.text)

        r_sim_miss = client.get("/api/map/similar/missing")
        assert r_sim_miss.status_code == 404, (r_sim_miss.status_code, r_sim_miss.text)

        # Pure-Python dot product works for /api/map/similar without numpy (incl. target vector=None guard)!
        fake_rows = [
            {{"chunk_id": "c1", "source_path": "03_知识/a.md", "document_title": "A", "section_title": "S", "vector": [1.0, 0.0]}},
            {{"chunk_id": "c2", "source_path": "03_知识/b.md", "document_title": "B", "section_title": "S", "vector": [0.8, 0.6]}},
            {{"chunk_id": "c3", "source_path": "03_知识/c.md", "document_title": "C", "section_title": "S", "vector": None}},
        ]
        with patch.object(web, "all_rows", return_value=fake_rows):
            r_sim_ok = client.get("/api/map/similar/c1")
            r_sim_none = client.get("/api/map/similar/c3")
        assert r_sim_ok.status_code == 200, r_sim_ok.text
        assert abs(r_sim_ok.json()[0]["similarity"] - 0.8) < 1e-6
        assert r_sim_none.status_code == 200, r_sim_none.text
        assert len(r_sim_none.json()) == 2
        assert all(item["similarity"] == 0 for item in r_sim_none.json())

        r_eb = client.post("/api/evidence-index/rebuild", json={{"owner_confirmed": True}})
        assert r_eb.status_code == 200, (r_eb.status_code, r_eb.text)
        assert r_eb.json()["status"] == "extension_required"

        r_bench = client.post("/api/evidence-index/benchmark", json={{"owner_confirmed": True}})
        assert r_bench.status_code == 409, (r_bench.status_code, r_bench.text)

leaked = sorted(m for m in sys.modules if m.split(".", 1)[0] in BLOCKED)
assert not leaked, f"Blocked packages leaked into sys.modules: {{leaked}}"
print("SLIM_CORE_25_BLOCKED_OK")
"""
            env = {
                **os.environ,
                "KNOWLEDGE_BRIDGE_LOCAL_DATA": str(Path(tmp) / "local"),
                "KNOWLEDGE_BRIDGE_OFFLINE": "1",
                "HF_HUB_OFFLINE": "1",
                "TRANSFORMERS_OFFLINE": "1",
                "PYTHONNOUSERSITE": "1",
                "PYTHONUTF8": "1",
            }
            done = subprocess.run([sys.executable, "-B", "-c", script], capture_output=True, text=True, env=env, timeout=60)
            self.assertEqual(0, done.returncode, done.stderr + done.stdout)
            self.assertIn("SLIM_CORE_25_BLOCKED_OK", done.stdout)

    @unittest.skipUnless(_HAS_SEMANTIC_RUNTIME, "requires semantic ML runtime")
    def test_build_map_umap_optional_pca_fallback(self):
        import subprocess
        import sys

        repo = str(Path(__file__).resolve().parents[1])
        with tempfile.TemporaryDirectory(prefix="jiedu-pca-fallback-") as tmp:
            # Block umap only (keep numpy + sklearn) -> build_map falls back cleanly to PCA!
            script_pca = f"""
import importlib.abc, json, math, sys
from pathlib import Path
from unittest.mock import patch

class BlockUmap(importlib.abc.MetaPathFinder):
    def find_spec(self, fullname, path, target=None):
        if fullname == "umap" or fullname.startswith("umap."):
            raise ModuleNotFoundError("blocked umap")
        return None

sys.meta_path.insert(0, BlockUmap())
repo_path = Path({repo!r}).resolve()
sys.path = [
    p for p in sys.path
    if not (p and (Path(p) / "knowledge_bridge" / "__init__.py").is_file() and Path(p).resolve() != repo_path)
]
sys.path.insert(0, str(repo_path))

from knowledge_bridge import core, workspace
ws = workspace.initialize_workspace(Path({tmp!r}) / "vault_pca")
rows = [
    {{"chunk_id": f"c{{i}}", "source_path": f"03_知识/d{{i}}.md", "document_title": f"D{{i}}",
      "section_title": "S", "knowledge_layer": "03_知识", "project": "", "content": f"body {{i}}",
      "vector": [float(i + 1), float((i * 2) % 5), float(5 - i), float(i % 3)]}}
    for i in range(6)
]
with workspace.runtime_workspace_override(ws), patch.object(core, "all_rows", return_value=rows):
    points = core.build_map()
    assert isinstance(points, list) and len(points) == 6
    assert core._last_map_source == "generated_pca", core._last_map_source
    assert all(math.isfinite(p["x"]) and math.isfinite(p["y"]) for p in points)
    assert json.loads(core.MAP_PATH.read_text("utf-8")) == points
print("PCA_FALLBACK_OK")
"""
            env = {
                **os.environ,
                "KNOWLEDGE_BRIDGE_LOCAL_DATA": str(Path(tmp) / "local"),
                "PYTHONNOUSERSITE": "1",
                "PYTHONUTF8": "1",
            }
            done1 = subprocess.run([sys.executable, "-B", "-c", script_pca], capture_output=True, text=True, env=env, timeout=45)
            self.assertEqual(0, done1.returncode, done1.stderr + done1.stdout)
            self.assertIn("PCA_FALLBACK_OK", done1.stdout)

    def test_build_map_dual_missing_raises_extension_required(self):
        import subprocess
        import sys

        repo = str(Path(__file__).resolve().parents[1])
        with tempfile.TemporaryDirectory(prefix="jiedu-no-proj-") as tmp:
            # Block both umap and sklearn -> build_map raises ExtensionRequiredError (zero raw ModuleNotFoundError).
            script_both = f"""
import importlib.abc, sys
from pathlib import Path
from unittest.mock import patch

class BlockProj(importlib.abc.MetaPathFinder):
    def find_spec(self, fullname, path, target=None):
        if fullname.split(".", 1)[0] in {{"umap", "sklearn"}}:
            raise ModuleNotFoundError(f"blocked {{fullname}}")
        return None

sys.meta_path.insert(0, BlockProj())
repo_path = Path({repo!r}).resolve()
sys.path = [
    p for p in sys.path
    if not (p and (Path(p) / "knowledge_bridge" / "__init__.py").is_file() and Path(p).resolve() != repo_path)
]
sys.path.insert(0, str(repo_path))

from knowledge_bridge import core, workspace
ws = workspace.initialize_workspace(Path({tmp!r}) / "vault_no_proj")
rows = [
    {{"chunk_id": f"c{{i}}", "source_path": f"03_知识/d{{i}}.md", "document_title": f"D{{i}}",
      "section_title": "S", "knowledge_layer": "03_知识", "project": "", "content": f"body {{i}}",
      "vector": [float(i + 1), float(5 - i)]}}
    for i in range(5)
]
with workspace.runtime_workspace_override(ws), patch.object(core, "all_rows", return_value=rows):
    try:
        core.build_map()
        raise AssertionError("expected ExtensionRequiredError")
    except core.ExtensionRequiredError as exc:
        assert exc.extension == "semantic"
print("DUAL_MISSING_OK")
"""
            env = {
                **os.environ,
                "KNOWLEDGE_BRIDGE_LOCAL_DATA": str(Path(tmp) / "local"),
                "PYTHONNOUSERSITE": "1",
                "PYTHONUTF8": "1",
            }
            done2 = subprocess.run([sys.executable, "-B", "-c", script_both], capture_output=True, text=True, env=env, timeout=45)
            self.assertEqual(0, done2.returncode, done2.stderr + done2.stdout)
            self.assertIn("DUAL_MISSING_OK", done2.stdout)


if __name__=="__main__":unittest.main()
