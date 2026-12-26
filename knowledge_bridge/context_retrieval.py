from __future__ import annotations

from contextlib import contextmanager
from contextvars import ContextVar
import json
from pathlib import Path

from ._lazy_paths import lazy_paths
from .core import all_rows
from .package_layout import semantic_runtime_available
from .workspace import active_workspace

_OP_SNAPSHOT: ContextVar[dict | None] = ContextVar("jiedu_context_retrieval_op_snapshot", default=None)


def _snap_val(key: str, fallback):
    snap = _OP_SNAPSHOT.get()
    if snap is None:
        return fallback()
    if key not in snap:
        snap[key] = fallback()
    return snap[key]


def _snap_workspace():
    return _snap_val("workspace", active_workspace)


_paths = lazy_paths(globals(), {
    "INDEX_META": lambda _g: _snap_val("index_meta", lambda: _snap_workspace().index_root("evidence") / "context-windows.json"),
    "INDEX_VECTOR": lambda _g: _snap_val("index_vector", lambda: _snap_workspace().index_root("evidence") / "context-windows.npy"),
})
_p, __getattr__, __dir__ = _paths.get, _paths.module_getattr, _paths.module_dir


@contextmanager
def _operation_snapshot():
    existing = _OP_SNAPSHOT.get()
    if existing is not None:
        yield existing
        return
    snap: dict[str, object] = {}
    token = _OP_SNAPSHOT.set(snap)
    try:
        yield snap
    finally:
        _OP_SNAPSHOT.reset(token)


WINDOW_SIZE=5
WINDOW_OVERLAP=2

def _numpy_or_none():
    try:
        import numpy as np
    except ImportError:
        return None
    return np


def _normalize(vector):
    import numpy as np
    vector=np.asarray(vector,dtype="float32"); norm=float(np.linalg.norm(vector))
    return vector/norm if norm else vector

def build_context_index(force=False):
    with _operation_snapshot():
        if not semantic_runtime_available():
            return {"window_count":0,"window_size":WINDOW_SIZE,"overlap":WINDOW_OVERLAP,"history_reembedded":0,"ready":False,"status":"extension_required","extension_required":True,"extension":"semantic"}
        np = _numpy_or_none()
        if np is None:
            return {"window_count":0,"window_size":WINDOW_SIZE,"overlap":WINDOW_OVERLAP,"history_reembedded":0,"ready":False,"status":"extension_required","extension_required":True,"extension":"semantic"}
        index_meta = Path(_p("INDEX_META"))
        index_vector = Path(_p("INDEX_VECTOR"))
        if not force and index_meta.exists() and index_vector.exists(): return context_status()
        grouped={}
        for row in all_rows():
            if row.get("source_type")!="raw_chat" or not row.get("message_id"): continue
            key=(row.get("raw_source") or row.get("source_path"),row["message_id"])
            item=grouped.setdefault(key,{"message_id":row["message_id"],"role":row.get("role"),"source":row.get("raw_source"),"standardized_file":row.get("standardized_file"),"order":row.get("message_order",int(row["message_id"])),"vectors":[],"contents":[]})
            item["vectors"].append(row["vector"]); item["contents"].append(row.get("content", ""))
        conversations={}
        for (source,_),item in grouped.items():
            item["vector"]=_normalize(np.mean(np.asarray(item.pop("vectors"),dtype="float32"),axis=0)); item["content"]="\n".join(item.pop("contents"))
            conversations.setdefault(source,[]).append(item)
        windows=[]; vectors=[]; stride=WINDOW_SIZE-WINDOW_OVERLAP
        for source,messages in conversations.items():
            messages.sort(key=lambda x:x["order"])
            for start in range(0,len(messages),stride):
                members=messages[start:start+WINDOW_SIZE]
                if len(members)<2: continue
                window_id=f"ctx:{Path(source).stem}:{members[0]['message_id']}-{members[-1]['message_id']}"
                windows.append({"window_id":window_id,"member_message_ids":[m["message_id"] for m in members],"roles":[m["role"] for m in members],"source":source,"start_id":members[0]["message_id"],"end_id":members[-1]["message_id"],"standardized_files":list(dict.fromkeys(m["standardized_file"] for m in members)),"member_contents":[m["content"] for m in members]})
                vectors.append(_normalize(np.mean(np.asarray([m["vector"] for m in members],dtype="float32"),axis=0)))
        index_meta.parent.mkdir(parents=True,exist_ok=True); index_meta.write_text(json.dumps(windows,ensure_ascii=False),"utf-8"); np.save(index_vector,np.asarray(vectors,dtype="float32"))
        return context_status()

def context_status():
    with _operation_snapshot():
        index_meta = Path(_p("INDEX_META"))
        index_vector = Path(_p("INDEX_VECTOR"))
        windows=json.loads(index_meta.read_text("utf-8")) if index_meta.exists() else []
        if not semantic_runtime_available():
            return {"window_count":len(windows),"window_size":WINDOW_SIZE,"overlap":WINDOW_OVERLAP,"history_reembedded":0,"ready":False,"extension_required":True,"extension":"semantic"}
        return {"window_count":len(windows),"window_size":WINDOW_SIZE,"overlap":WINDOW_OVERLAP,"history_reembedded":0,"ready":bool(windows) and index_vector.exists()}

def context_search(query_vector,limit=50):
    with _operation_snapshot():
        if not semantic_runtime_available():
            return []
        np = _numpy_or_none()
        if np is None:
            return []
        index_meta = Path(_p("INDEX_META"))
        index_vector = Path(_p("INDEX_VECTOR"))
        if not index_meta.exists() or not index_vector.exists(): build_context_index()
        if not index_meta.exists() or not index_vector.exists(): return []
        windows=json.loads(index_meta.read_text("utf-8")); vectors=np.load(index_vector,mmap_mode="r")
        if not windows: return []
        scores=np.asarray(vectors@_normalize(query_vector),dtype="float32"); indexes=np.argsort(-scores)[:min(limit,len(windows))]
        return [windows[int(i)]|{"score":float(scores[int(i)]),"rank":rank+1} for rank,i in enumerate(indexes)]
