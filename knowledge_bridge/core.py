from __future__ import annotations
from contextlib import contextmanager
from contextvars import ContextVar
import hashlib, json, math, os, re, threading, time, uuid
from datetime import datetime, timezone
from pathlib import Path
from ._lazy_paths import lazy_paths
from .redaction import SECRET_PATTERNS, redact_secrets as redact
from .workspace import FORMAL_LAYERS, PROGRAM_ROOT, active_workspace, on_workspace_switch
from .index_gate import IndexBusyError, IndexWriteGate


class ExtensionRequiredError(RuntimeError):
    """Raised when an operation requires an optional extension that is not installed."""

    def __init__(self, message: str, *, extension: str = "semantic"):
        super().__init__(message)
        self.extension = extension


ROOT = PROGRAM_ROOT
CFG = json.loads((ROOT / ("config.json" if (ROOT / "config.json").exists() else "config.example.json")).read_text("utf-8"))
from .package_layout import optional_component
_models_dir = optional_component('models', ROOT, 'models')
if _models_dir is not None:
    CFG['model_cache'] = str(_models_dir)

_OP_SNAPSHOT: ContextVar[dict | None] = ContextVar("jiedu_core_op_snapshot", default=None)


def _snap_val(key: str, fallback):
    snap = _OP_SNAPSHOT.get()
    if snap is None:
        return fallback()
    if key not in snap:
        snap[key] = fallback()
    return snap[key]


_paths = lazy_paths(globals(), {
    "_WORKSPACE": lambda _g: _snap_val("workspace", active_workspace),
    "VAULT": lambda g: _snap_val("vault", lambda: g("_WORKSPACE").root),
    "DB_PATH": lambda g: _snap_val("db_path", lambda: g("_WORKSPACE").index_root("formal") / "lancedb"),
    "STATE_PATH": lambda g: _snap_val("state_path", lambda: g("_WORKSPACE").index_root("formal") / "state.json"),
    "ACTIVE_INDEX_PATH": lambda g: _snap_val("active_index_path", lambda: g("_WORKSPACE").index_root("formal") / "active.json"),
    "GENERATION_ROOT": lambda g: _snap_val("generation_root", lambda: g("_WORKSPACE").index_root("formal") / "generations"),
    "MAP_PATH": lambda g: _snap_val("map_path", lambda: g("_WORKSPACE").cache / "vector_map.json"),
})
_p, __getattr__, __dir__ = _paths.get, _paths.module_getattr, _paths.module_dir


@contextmanager
def _operation_snapshot():
    """Pin one consistent on-demand workspace/path snapshot for the duration of an operation."""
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
EXCLUDED = {".jiedu", ".obsidian", ".knowledge-bridge", ".git", ".venv", "venv", "node_modules", "__pycache__", "dist", "build"}
DEDICATED_MEMORY_SOURCES={"00_系统/我的长期画像.md","00_系统/AI协作规则.md","00_系统/AI错误与教训.md"}
_model = None
_model_error = None
_model_load_ms = None
_model_loading = False
_model_last_batch_size = None
_model_oom_reductions = 0
_lock = threading.RLock()
_model_lock = threading.RLock()
_freshness_lock = threading.Lock()
_freshness_cache = None

def configured_model_precision():
    value=os.environ.get('KNOWLEDGE_BRIDGE_MODEL_PRECISION','fp32').strip().lower()
    if value not in {'fp32','fp16'}:raise ValueError('KNOWLEDGE_BRIDGE_MODEL_PRECISION 只支持 fp32 或 fp16')
    return value

def configured_embedding_batch_size():
    default=4 if configured_model_precision()=='fp16' else 32
    raw=os.environ.get('KNOWLEDGE_BRIDGE_EMBEDDING_BATCH_SIZE',str(default)).strip()
    try:value=int(raw)
    except ValueError:raise ValueError('KNOWLEDGE_BRIDGE_EMBEDDING_BATCH_SIZE 必须是正整数')
    if value<1 or value>128:raise ValueError('KNOWLEDGE_BRIDGE_EMBEDDING_BATCH_SIZE 必须在 1 到 128 之间')
    return value

def configured_embedding_duty_cycle():
    raw=os.environ.get('KNOWLEDGE_BRIDGE_EMBEDDING_DUTY_CYCLE','1.0').strip()
    try:value=float(raw)
    except ValueError:raise ValueError('KNOWLEDGE_BRIDGE_EMBEDDING_DUTY_CYCLE 必须是小数')
    if value<.1 or value>1:raise ValueError('KNOWLEDGE_BRIDGE_EMBEDDING_DUTY_CYCLE 必须在 0.1 到 1.0 之间')
    return value

def utcnow(): return datetime.now(timezone.utc).isoformat()
def _vault_path() -> Path: return Path(_p("VAULT"))
def rel(path: Path): return path.resolve().relative_to(_vault_path()).as_posix()
def is_allowed(path: Path):
    try: parts = path.resolve().relative_to(_vault_path()).parts
    except ValueError: return False
    source=Path(*parts).as_posix()
    return bool(parts) and parts[0] in FORMAL_LAYERS and path.suffix.lower() == ".md" and source not in DEDICATED_MEMORY_SOURCES and not any(p in EXCLUDED or p.startswith(".") for p in parts[:-1])
def is_formal_document(path: Path):
    """Direct-read policy for formal Markdown, independent from index ingestion."""
    try: parts=path.resolve().relative_to(_vault_path().resolve()).parts
    except ValueError:return False
    return bool(parts) and parts[0] in FORMAL_LAYERS and path.suffix.lower()==".md" and not any(p in EXCLUDED or p.startswith(".") for p in parts[:-1])
def scan_files():
    with _operation_snapshot():
        vault = _vault_path()
        return sorted(p for name in FORMAL_LAYERS for p in (vault/name).rglob("*.md") if is_allowed(p))
def sha(text: str): return hashlib.sha256(text.encode("utf-8")).hexdigest()
def layer_project(source: str):
    parts = Path(source).parts; layer = parts[0] if parts else "根目录"
    project = parts[1] if layer == "02_项目" and len(parts) > 1 else ""
    return layer, project
def _chat_context(source: str):
    """Load manifest-backed context for a normalized raw-chat Markdown file."""
    path=(_vault_path()/source).resolve()
    if not path.parent.name.startswith("02_"): return None
    manifest_path=path.parent.parent/"manifest.json"
    if not manifest_path.exists(): return None
    try: manifest=json.loads(manifest_path.read_text("utf-8"))
    except (OSError, ValueError): return None
    if path.name not in {Path(item["file"]).name for item in manifest.get("normalized_files",[])}: return None
    return {"project":path.parent.parent.name,"raw_source":manifest.get("source_file",""),"standardized_file":source,
      "messages":{m["message_id"]:m for m in manifest.get("messages",[])}}

def split_long(text: str, limit: int, overlap: int):
    paras = re.split(r"\n\s*\n", text); out=[]; buf=""
    for para in paras:
        if len(buf)+len(para)+2 <= limit: buf += ("\n\n" if buf else "")+para
        else:
            if buf: out.append(buf.strip())
            if len(para) <= limit: buf=para
            else:
                start=0
                while start < len(para):
                    end=min(len(para), start+limit)
                    cut=end if end==len(para) else para.rfind("。", start, end)
                    if cut <= start+limit//2: cut=end
                    out.append(para[start:cut].strip())
                    if cut == len(para): break
                    start=max(cut-overlap, start+1)
                buf=""
    if buf.strip(): out.append(buf.strip())
    return out
def parse_markdown(path: Path):
    raw=path.read_text("utf-8-sig", errors="replace"); source=rel(path)
    title=path.stem; current="正文"; sections=[]; buf=[]; chat=_chat_context(source); current_message=None
    def flush():
        if any(x.strip() for x in buf): sections.append((current, "\n".join(buf).strip(), current_message))
        buf.clear()
    for line in raw.splitlines():
        m=re.match(r"^(#{1,6})\s+(.+?)\s*$", line)
        if m:
            flush(); current=m.group(2).strip()
            message_match=re.fullmatch(r"MESSAGE\s+(\d{6})[｜|](USER|ASSISTANT)",current)
            if message_match: current_message=(message_match.group(1),message_match.group(2))
            if len(m.group(1)) == 1 and title == path.stem: title=current
        else: buf.append(line)
    flush(); layer, project=layer_project(source); rows=[]; idx=0; message_chunk_indices={}
    doc_role=""; doc_entity_id=""; doc_superseded_by=""
    try:
        from .knowledge_entities import parse_frontmatter, normalize_page_role, safe_formal_path
        fm,_=parse_frontmatter(raw)
        raw_role=fm.get("document_role") or fm.get("文档角色")
        doc_role=normalize_page_role(source,str(raw_role) if isinstance(raw_role,str) else None)
        eid=fm.get("entity_id") or fm.get("实体ID")
        doc_entity_id=str(eid).strip() if isinstance(eid,str) and eid.strip() else ""
        sup=safe_formal_path(fm.get("superseded_by") or fm.get("被取代"))
        doc_superseded_by=sup or ""
    except Exception:
        pass
    for section, body, message_ctx in sections:
        for piece in split_long(redact(body), CFG["max_chunk_chars"], CFG["overlap_chars"]):
            if not piece: continue
            metadata={"source_type":"vault_document","raw_source":"","standardized_file":"","message_id":"","role":"","image_refs":[],"message_order":-1,"chunk_index_in_message":-1,"document_role":doc_role,"entity_id":doc_entity_id,"superseded_by":doc_superseded_by}
            row_project=project
            if chat:
                row_project=chat["project"]
                metadata.update({"source_type":"raw_chat_metadata","raw_source":chat["raw_source"],"standardized_file":source})
                if message_ctx:
                    message_id,role=message_ctx; info=chat["messages"].get(message_id,{})
                    chunk_in_message=message_chunk_indices.get(message_id,0); message_chunk_indices[message_id]=chunk_in_message+1
                    metadata.update({"source_type":"raw_chat","message_id":message_id,"role":role,"image_refs":info.get("image_refs",[]),
                      "message_order":info.get("order",int(message_id)),"chunk_index_in_message":chunk_in_message})
            h=sha(piece); rows.append({"source_path":source,"document_title":title,"section_title":section,
              "chunk_id":f"{sha(source)[:12]}-{idx:04d}","content":piece,"modified_at":datetime.fromtimestamp(path.stat().st_mtime,timezone.utc).isoformat(),
              "content_hash":h,"knowledge_layer":layer,"project":row_project,**metadata}); idx+=1
    return raw, rows
def _has_model_weights(candidate: Path) -> bool:
    from .package_layout import _has_pending_remove, _is_link_or_junction
    if _is_link_or_junction(candidate) or _has_pending_remove(candidate):
        return False
    return (
        (candidate / 'config.json').is_file()
        and (candidate / 'modules.json').is_file()
        and ((candidate / 'pytorch_model.bin').is_file() or (candidate / 'model.safetensors').is_file())
    )


def bundled_model_path():
    """Fixed, read-only model shipped with the program or optional models directory."""
    if CFG["model_name"] != "BAAI/bge-m3":
        return None
    candidates = []
    models_dir = optional_component('models', ROOT, 'models')
    if models_dir is not None:
        candidates.append(models_dir / 'bge-m3')
    candidates.append(ROOT / 'resources' / 'models' / 'bge-m3')
    for candidate in candidates:
        if _has_model_weights(candidate):
            return candidate
    return None

def local_model_status():
    from .package_layout import semantic_runtime_available
    cache=Path(CFG["model_cache"]);model_dir=cache/("models--"+CFG["model_name"].replace("/","--"))
    snapshots=model_dir/"snapshots";complete=[]
    if snapshots.is_dir():
        for item in snapshots.iterdir():
            if item.is_dir() and (item/"config.json").is_file() and ((item/"model.safetensors").is_file() or (item/"pytorch_model.bin").is_file()):
                complete.append(item.name)
    if bundled_model_path() is not None:complete.append('bundled-bge-m3-5617a9f61b028005a4858fdac845db406aefb181')
    precision=configured_model_precision()
    runtime_ok=semantic_runtime_available(ROOT)
    if not runtime_ok:
        return {"name":CFG["model_name"],"state":"unavailable","installation_state":"extension_missing",
                "runtime_state":"unavailable","actual_vector_recall_ready":False,
                "semantic_runtime_available":False,"weights_installed":bool(complete),
                "local_only":True,"cached_snapshots":len(complete),
                "configured_precision":precision,"actual_precision":None,"device":None,
                "configured_batch_size":configured_embedding_batch_size(),"last_batch_size":_model_last_batch_size,
                "configured_duty_cycle":configured_embedding_duty_cycle(),
                "oom_batch_reductions":_model_oom_reductions,
                "load_ms":_model_load_ms,"error":_model_error}
    state="loaded" if _model is not None else "loading" if _model_loading else "load_failed" if _model_error else "available_unloaded" if complete else "unavailable"
    runtime={"loaded":"loaded","loading":"loading","load_failed":"failed","available_unloaded":"unloaded","unavailable":"unavailable"}[state]
    device=None;actual_precision=None
    if _model is not None:
        try:
            parameter=next(_model.parameters());device=str(parameter.device);actual_precision=str(parameter.dtype).replace('torch.','')
        except (StopIteration,AttributeError):pass
    result={"name":CFG["model_name"],"state":state,"installation_state":"installed" if complete else "missing",
            "runtime_state":runtime,"actual_vector_recall_ready":state=="loaded",
            "semantic_runtime_available":True,"weights_installed":bool(complete),
            "local_only":True,"cached_snapshots":len(complete),
            "configured_precision":precision,"actual_precision":actual_precision,"device":device,
            "configured_batch_size":configured_embedding_batch_size(),"last_batch_size":_model_last_batch_size,
            "configured_duty_cycle":configured_embedding_duty_cycle(),
            "oom_batch_reductions":_model_oom_reductions,
            "load_ms":_model_load_ms,"error":_model_error}
    from . import encoder_service
    if encoder_service.enabled():
        worker=encoder_service.status()
        result.update(worker)
        result['actual_vector_recall_ready']=result['state']=='loaded'
        if not complete and not worker.get('pid'):result.update(state='unavailable',runtime_state='unavailable')
    return result
def model(*,local_only=False):
    global _model,_model_error,_model_load_ms,_model_loading
    with _model_lock:
        if _model is None:
            started=time.perf_counter();os.environ["HF_HOME"] = CFG["model_cache"];_model_loading=True
            try:
                from sentence_transformers import SentenceTransformer
                precision=configured_model_precision()
                bundled=bundled_model_path()
                candidate=SentenceTransformer(str(bundled) if bundled else CFG["model_name"],
                                              cache_folder=CFG["model_cache"],device=None,
                                              local_files_only=True if bundled else bool(local_only))
                if precision=='fp16':
                    import torch
                    # The bundled CPU runtime must still read workspaces configured
                    # on a CUDA machine. Keep the preference and use FP32 on CPU.
                    if torch.cuda.is_available():
                        candidate.to('cuda');candidate.half()
                _model=candidate
                _model_error=None;_model_load_ms=round((time.perf_counter()-started)*1000,1)
            except Exception as exc:
                _model=None;_model_error=type(exc).__name__;raise
            finally:_model_loading=False
    return _model
class ModelBusyError(TimeoutError):
    """The shared encoder is occupied; interactive callers should use passages."""

def model_busy():
    from . import encoder_service
    if encoder_service.enabled():return bool(encoder_service.status().get('busy'))
    if not _model_lock.acquire(blocking=False):return True
    _model_lock.release();return False

def embed(texts,*,local_only=False,batch_size=None,lock_timeout=None):
    global _model_last_batch_size,_model_oom_reductions
    from . import encoder_service
    if encoder_service.enabled():
        try:return encoder_service.encode(texts,local_only=local_only,batch_size=batch_size,lock_timeout=lock_timeout)
        except TimeoutError as exc:raise ModelBusyError(str(exc)) from exc
    selected=max(1,int(batch_size or configured_embedding_batch_size()))
    acquired=_model_lock.acquire() if lock_timeout is None else _model_lock.acquire(timeout=max(0,float(lock_timeout)))
    if not acquired:raise ModelBusyError('共享向量模型正忙')
    try:
        encoder=model(local_only=local_only)
        while True:
            try:
                vectors=encoder.encode(texts,normalize_embeddings=True,show_progress_bar=len(texts)>10,
                                       batch_size=selected).astype('float32')
                _model_last_batch_size=selected
                return vectors
            except Exception as exc:
                try:
                    import torch
                    oom=isinstance(exc,torch.cuda.OutOfMemoryError)
                except ImportError:oom=False
                if not oom or selected<=1:raise
                selected=max(1,selected//2);_model_oom_reductions+=1;torch.cuda.empty_cache()
    finally:_model_lock.release()
def start_model_warmup():
    """Load the cached model in the background so the first query never hangs."""
    from .package_layout import semantic_runtime_available
    if not semantic_runtime_available(ROOT):return False
    from . import encoder_service
    if encoder_service.enabled():return encoder_service.warmup()
    global _model_loading
    if not _model_lock.acquire(blocking=False):return False
    try:
        if _model is not None or _model_loading:return False
        _model_loading=True
    finally:_model_lock.release()
    def load():
        global _model_loading,_model_error
        try:model(local_only=True)
        except Exception as exc:_model_error=type(exc).__name__
        finally:_model_loading=False
    timer=threading.Timer(.5,load);timer.name="jiedu-model-warmup";timer.daemon=True;timer.start();return True

_file_hash_cache: dict[str, tuple[int, int, str]] = {}

def _path_stat_sig(path: Path):
    try:
        st = path.stat()
        return (st.st_mtime_ns, st.st_size)
    except OSError:
        return None

def index_freshness(*,max_age_seconds=60.0):
    global _freshness_cache
    with _operation_snapshot():
        now=time.monotonic()
        ttl=max(0,float(max_age_seconds))
        ws_key=str(_vault_path())
        with _freshness_lock:
            if ttl>0 and _freshness_cache and _freshness_cache.get('workspace')==ws_key and now-_freshness_cache['at']<=ttl:
                return _freshness_cache['value']
        state_sig=_path_stat_sig(_active_state_path()) if _p("_WORKSPACE").initialized else None
        scanned=scan_files()
        entries=[]
        for path in scanned:
            entries.append((path,rel(path),_path_stat_sig(path)))
        fingerprint=(ws_key,state_sig,tuple((r,s) for _,r,s in entries))
        with _freshness_lock:
            if ttl>0 and _freshness_cache and _freshness_cache.get('fingerprint')==fingerprint:
                _freshness_cache['at']=now
                return _freshness_cache['value']
        indexed=state().get("files",{});current={};unreadable=[]
        for path,relative,sig in entries:
            cache_key=str(path)
            digest=None
            if ttl>0 and sig is not None:
                with _freshness_lock:
                    hit=_file_hash_cache.get(cache_key)
                    if hit and hit[0]==sig[0] and hit[1]==sig[1]:
                        digest=hit[2]
            if digest is None:
                try:
                    raw,_=parse_markdown(path);digest=sha(raw)
                    if sig is not None:
                        with _freshness_lock:
                            if len(_file_hash_cache)>8192:_file_hash_cache.clear()
                            _file_hash_cache[cache_key]=(sig[0],sig[1],digest)
                except (OSError,UnicodeError,ValueError):
                    unreadable.append(relative);continue
            current[relative]=digest
        stale=sorted(path for path,digest in current.items() if path not in indexed or indexed[path].get("hash")!=digest)
        missing=sorted(path for path in indexed if path not in current)
        value={"fresh":not stale and not missing and not unreadable,"actual_files":len(current),"indexed_files":len(indexed),
               "stale_or_unindexed":stale,"indexed_but_missing":missing,"unreadable":unreadable,"checked_at":utcnow(),"cache_ttl_seconds":ttl}
        with _freshness_lock:_freshness_cache={'at':now,'workspace':ws_key,'fingerprint':fingerprint,'value':value}
        return value
def invalidate_index_freshness():
    global _freshness_cache
    with _freshness_lock:
        _freshness_cache=None
        _file_hash_cache.clear()
def _on_workspace_switch(_previous, _current, _generation):
    invalidate_index_freshness()
on_workspace_switch(_on_workspace_switch)
def _atomic_json(path: Path, value: dict):
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary=path.with_name(f".{path.name}.{uuid.uuid4().hex}.tmp")
    temporary.write_text(json.dumps(value,ensure_ascii=False,indent=2)+"\n","utf-8")
    os.replace(temporary,path)
def _active_descriptor():
    active_index_path=Path(_p("ACTIVE_INDEX_PATH"))
    state_path=Path(_p("STATE_PATH"))
    try:
        value=json.loads(active_index_path.read_text("utf-8"))
        if isinstance(value,dict) and value.get("version")==1:return value
    except (OSError,ValueError):pass
    return {"version":0,"table":"chunks","state_file":state_path.name}
def _active_state_path():
    descriptor=_active_descriptor();state_path=Path(_p("STATE_PATH"))
    relative=Path(str(descriptor.get("state_file") or state_path.name))
    if relative.is_absolute() or ".." in relative.parts:return state_path
    if descriptor.get("version")!=1 and relative==Path(state_path.name) and _paths.is_overridden("STATE_PATH"):
        return state_path
    return _p("_WORKSPACE").index_root("formal")/relative
def state():
    with _operation_snapshot():
        if not _p("_WORKSPACE").initialized: return {"files":{},"last_sync":None,"last_result":{"status":"workspace_required"},"model":CFG["model_name"]}
        state_path=_active_state_path()
        if state_path.exists(): return json.loads(state_path.read_text("utf-8"))
        return {"files":{},"last_sync":None,"last_result":{},"model":CFG["model_name"]}
def save_state(s,path:Path|None=None):
    with _operation_snapshot():
        target=Path(path) if path is not None else _active_state_path()
        _atomic_json(target,s);invalidate_index_freshness()
def _lancedb():
    try:
        import lancedb
    except ModuleNotFoundError as exc:
        raise ImportError("缺少向量索引依赖 lancedb，请安装后重试") from exc
    return lancedb


def db():
    with _operation_snapshot():
        if not _p("_WORKSPACE").initialized: raise RuntimeError("尚未选择或初始化工作区")
        lancedb=_lancedb()
        db_path=Path(_p("DB_PATH"))
        db_path.mkdir(parents=True,exist_ok=True); return lancedb.connect(db_path)
def table():
    with _operation_snapshot():
        if not _p("_WORKSPACE").initialized:return None
        from .package_layout import semantic_runtime_available
        if not semantic_runtime_available(ROOT):return None
        name=_active_descriptor().get("table")
        if not name or not Path(_p("DB_PATH")).exists():return None
        try:d=db()
        except ImportError:return None
        # table_names() is paginated (ten by default); an active generation can be
        # outside its first page. Open the exact atomically published name instead.
        try:return d.open_table(name)
        except ValueError as exc:
            if 'was not found' in str(exc):return None
            raise
def _source_version(files):
    compact={path:{'hash':item.get('hash'),'chunks':item.get('chunks')} for path,item in sorted(files.items())}
    return hashlib.sha256(json.dumps(compact,ensure_ascii=False,separators=(',',':')).encode('utf-8')).hexdigest()
def _project_rows_for_table(t, rows: list[dict]) -> list[dict]:
    try:
        allowed = set(t.schema.names)
        if allowed:
            return [{k: v for k, v in r.items() if k in allowed} for r in rows]
    except Exception:
        pass
    return rows


def _sync_locked(paths=None,operation='incremental'):
    with _operation_snapshot():
        ws=_p("_WORKSPACE")
        if not ws.initialized:
            return {"status":"workspace_required","error":"workspace_not_initialized","message":"尚未选择或初始化工作区","added_or_modified":0,"deleted":0,"unchanged":0,"embedded_chunks":0,"changed_paths":[]}
        from .package_layout import semantic_runtime_available
        if not semantic_runtime_available(ROOT):
            return {"status":"extension_required","extension":"semantic","message":"未安装语义搜索增强包，当前使用全文段落检索","added_or_modified":0,"deleted":0,"unchanged":0,"embedded_chunks":0,"changed_paths":[]}
        with _lock:
            started=time.perf_counter();s=state();before_version=_source_version(s.get('files',{}));descriptor=_active_descriptor();files=scan_files(); selected=set(rel(Path(p)) if Path(p).is_absolute() else str(p).replace("\\","/") for p in paths) if paths else None
            current={rel(p):p for p in files}; prior=set(s["files"]); changed=[]; unchanged=[]
            for source,p in current.items():
                if selected is not None and source not in selected: continue
                raw,_=parse_markdown(p); h=sha(raw)
                if source not in s["files"] or s["files"][source]["hash"] != h: changed.append((source,p,h))
                else: unchanged.append(source)
            deleted=[x for x in prior-set(current) if selected is None or x in selected]
            t=table()
            for source in deleted:
                if t: t.delete(f"source_path = '{source.replace(chr(39), chr(39)*2)}'")
                s["files"].pop(source,None)
            added_rows=[]
            for source,p,h in changed:
                raw,rows=parse_markdown(p)
                if t: t.delete(f"source_path = '{source.replace(chr(39), chr(39)*2)}'")
                if rows:
                    vectors=embed([r["content"] for r in rows],local_only=True)
                    for r,v in zip(rows,vectors): r["vector"]=v.tolist()
                    if t is None:
                        table_name=_active_descriptor().get("table") or "chunks"
                        t=db().create_table(table_name,data=rows)
                    else: t.add(_project_rows_for_table(t,rows))
                    added_rows.extend(rows)
                s["files"][source]={"hash":h,"mtime":p.stat().st_mtime,"chunks":len(rows)}
            result={"status":"incremental_synced","operation":operation,"generation":descriptor.get('generation'),
                    "added_or_modified":len(changed),"deleted":len(deleted),"unchanged":len(unchanged),"embedded_chunks":len(added_rows),
                    "changed_paths":[x[0] for x in changed],"deleted_paths":deleted,"source_version_before":before_version,
                    "source_version_after":_source_version(s.get('files',{})),"model_process":{"pid":os.getpid(),**local_model_status()},
                    "elapsed_ms":round((time.perf_counter()-started)*1000,3)}
            s["last_sync"]=utcnow(); s["source_version"]=result['source_version_after'];s["last_result"]=result; save_state(s)
            audit=ws.audit/'index-incremental.jsonl';audit.parent.mkdir(parents=True,exist_ok=True)
            with audit.open('a',encoding='utf-8',newline='\n') as handle:
                handle.write(json.dumps({'at':s['last_sync'],**result},ensure_ascii=False,separators=(',',':'))+'\n')
            # The semantic map is a separately frozen projection. Ordinary Markdown
            # indexing must not trigger an expensive full UMAP recomputation.
            return result
def rebuild_index(*,lock_timeout:float=8.0,operation:str="manual_rebuild"):
    """Build and validate a complete generation before an atomic pointer switch."""
    with _operation_snapshot():
        ws=_p("_WORKSPACE")
        if not ws.initialized:
            return {"status":"workspace_required","error":"workspace_not_initialized","message":"尚未选择或初始化工作区"}
        from .package_layout import semantic_runtime_available
        if not semantic_runtime_available(ROOT):
            return {"status":"extension_required","extension":"semantic","message":"未安装语义搜索增强包，当前使用全文段落检索","added_or_modified":0,"deleted":0,"unchanged":0,"embedded_chunks":0,"changed_paths":[]}
        gate=IndexWriteGate(ws)
        try:
            with gate.hold(operation,lock_timeout):
                files=scan_files();rows=[];file_state={}
                for path in files:
                    raw,parsed=parse_markdown(path);source=rel(path);digest=sha(raw)
                    if parsed:
                        vectors=embed([row["content"] for row in parsed],local_only=True)
                        for row,vector in zip(parsed,vectors):row["vector"]=vector.tolist()
                        rows.extend(parsed)
                    file_state[source]={"hash":digest,"mtime":path.stat().st_mtime,"chunks":len(parsed)}
                chunk_ids=[row["chunk_id"] for row in rows]
                if len(chunk_ids)!=len(set(chunk_ids)):
                    raise RuntimeError("索引重建校验失败：知识块身份重复")
                expected=sum(item["chunks"] for item in file_state.values())
                if expected!=len(rows):raise RuntimeError("索引重建校验失败：知识块数量不一致")
                generation=uuid.uuid4().hex
                table_name=f"chunks_{generation}"
                state_relative=f"generations/state-{generation}.json"
                state_path=ws.index_root("formal")/state_relative
                if rows:
                    created=db().create_table(table_name,data=rows)
                    written=created.to_arrow().to_pylist()
                    if len(written)!=len(rows) or len({row["chunk_id"] for row in written})!=len(rows):
                        db().drop_table(table_name)
                        raise RuntimeError("索引重建校验失败：落盘数据重复或缺失")
                source_version=_source_version(file_state)
                rebuilt={"files":file_state,"source_version":source_version,"last_sync":utcnow(),"last_result":{
                    "status":"rebuilt","added_or_modified":len(files),"deleted":0,"unchanged":0,
                    "embedded_chunks":len(rows),"changed_paths":sorted(file_state),"generation":generation,"source_version_after":source_version,
                },"model":CFG["model_name"]}
                save_state(rebuilt,state_path)
                descriptor={"version":1,"workspace_id":ws.workspace_id,
                            "generation":generation,"table":table_name if rows else None,
                            "state_file":state_relative,"activated_at":utcnow()}
                _atomic_json(Path(_p("ACTIVE_INDEX_PATH")),descriptor)
                from .index_retention import after_publish
                after_publish(ws,'formal')
                return rebuilt["last_result"]|{"file_count":len(files),"unique_chunks":len(chunk_ids)}
        except IndexBusyError as exc:return exc.public_status()
def sync(force=False,paths=None,*,operation:str="incremental",lock_timeout:float=8.0):
    if force:return rebuild_index(lock_timeout=lock_timeout,operation=operation if operation!="incremental" else "forced_rebuild")
    with _operation_snapshot():
        ws=_p("_WORKSPACE")
        if not ws.initialized:return _sync_locked(paths,operation)
        try:
            with IndexWriteGate(ws).hold(operation,lock_timeout):return _sync_locked(paths,operation)
        except IndexBusyError as exc:return exc.public_status()
def recover_index_writer():
    ws=_p("_WORKSPACE")
    if not ws.initialized:return False
    return IndexWriteGate(ws).recover_if_abandoned()
def rows_from_arrow(data): return data.to_pylist()
def _format(rows, method):
    out=[]
    for i,r in enumerate(rows):
        dist=r.get("_distance"); score=r.get("_relevance_score", r.get("_score", (1/(1+dist) if dist is not None else None)))
        base={k:r.get(k) for k in ("source_path","document_title","section_title","chunk_id","content","knowledge_layer","project","source_type","raw_source","standardized_file","message_id","role","image_refs","message_order","chunk_index_in_message")}
        for opt in ("document_role","entity_id","superseded_by"):
            if opt in r and r.get(opt) is not None:base[opt]=r.get(opt)
        out.append(base | {"search_method":method,"rank":i+1,"score":float(score) if score is not None else None})
    return out

_LEXICAL_STOP={"什么","为什么","怎么","哪些","时候","以前","后来","当时","开始","主要","方向","明确","一个","这个","那个","可以","需要","如何","是否","我的","我以","了吗","方向做"}
def _lexical_terms(query):
    terms=[]
    for latin in re.findall(r"[A-Za-z][A-Za-z0-9_.+-]+",query.casefold()):
        if len(latin)>=2: terms.append(latin)
    # Error/status codes such as 500 and explicit versions carry more signal than
    # surrounding Chinese function words and must remain available to keyword search.
    terms.extend(re.findall(r"(?<!\d)\d{3,}(?:\.\d+)*(?!\d)",query.casefold()))
    for run in re.findall(r"[\u3400-\u9fff]+",query):
        for size in (4,3,2):
            terms.extend(run[i:i+size] for i in range(len(run)-size+1) if run[i:i+size] not in _LEXICAL_STOP)
    return list(dict.fromkeys(terms))

def _expand_project_filter(project:str|None,entities=None):
    if not project: return None, None
    try:
        if entities is None:
            from .knowledge_entities import KnowledgeEntities
            entities=KnowledgeEntities(_p("_WORKSPACE"))
        routing=entities.expand_routing(project=project)
        if routing.get("matched_entity"):
            names={n.casefold() for n in routing.get("expanded_aliases",[])}
            names.add(project.casefold())
            paths=list(dict.fromkeys([*routing.get("expanded_paths",[]), *routing.get("one_hop_paths",[])]))
            return names, paths
    except Exception:
        pass
    return {project.casefold()}, None

def _expand_query_terms(query:str,project:str|None=None,entities=None):
    base=_lexical_terms(query)
    try:
        if entities is None:
            from .knowledge_entities import KnowledgeEntities
            entities=KnowledgeEntities(_p("_WORKSPACE"))
        routing=entities.expand_routing(project=project,query=query)
        extra=[]
        for alias in routing.get("expanded_aliases") or []:
            for t in _lexical_terms(alias):
                if t not in base and t not in extra:extra.append(t)
        if extra:return list(dict.fromkeys(base+extra))
    except Exception:
        pass
    return base

def _matches_filters(row,source_type=None,folder=None,project=None,expanded_names=None,expanded_paths=None):
    if source_type and row.get("source_type") != source_type: return False
    src=row.get("source_path","")
    if folder and not src.startswith(folder.strip("/")+"/"): return False
    if project:
        row_proj=str(row.get("project") or "")
        if expanded_names or expanded_paths:
            name_hit=bool(expanded_names and row_proj.casefold() in expanded_names)
            path_hit=bool(expanded_paths and any(src==p or src.startswith(p.rstrip("/")+"/") for p in expanded_paths))
            if not (name_hit or path_hit): return False
        elif row_proj.casefold() != project.casefold():
            return False
    return True

def _quality(row,query):
    content=row.get("content","").strip(); factor=1.0
    if row.get("source_type")=="raw_chat_metadata": factor*=.18
    if re.fullmatch(r"(?:\[\[[^]]+\]\]|\[[^]]+\]\([^)]+\))\s*",content): factor*=.18
    elif len(content)<45: factor*=.68
    return factor

def _keyword_rows(query,limit,source_type=None,folder=None,project=None,*,entities=None):
    with _operation_snapshot():
        expanded_names,expanded_paths=_expand_project_filter(project,entities=entities)
        rows=[r for r in all_rows() if _matches_filters(r,source_type,folder,project,expanded_names,expanded_paths)]
        # Three formal mother documents are deliberately outside the vector table.
        # Make all four formal Core sources retrievable as exact, read-only evidence
        # without creating vectors or treating the compiled Core as a fifth source.
        if source_type in (None,"formal_core") and project is None:
            vault=_vault_path()
            for path in (vault/"00_系统").glob("*.md"):
                source=rel(path)
                if source not in {"00_系统/我的长期画像.md","00_系统/AI协作规则.md","00_系统/AI错误与教训.md","00_系统/知识库规则.md"}: continue
                if folder and not source.startswith(folder.rstrip("/")+"/"): continue
                text=path.read_text("utf-8-sig")
                rows.append({"chunk_id":"formal-core-"+hashlib.sha256(source.encode()).hexdigest()[:12],"source_path":source,"document_title":path.stem,"section_title":"正式母档全文","content":text,"knowledge_layer":"00_系统","project":"","source_type":"formal_core","raw_source":"","standardized_file":"","message_id":"","role":"","image_refs":"[]","message_order":-1,"chunk_index_in_message":0})
        terms=_expand_query_terms(query,project=project,entities=entities)
        if not terms: return []
        folded=[r.get("content","").casefold() for r in rows]
        dfs={term:sum(term in text for text in folded) for term in terms}
        terms=sorted((term for term in terms if dfs[term]),key=lambda term:(math.log((len(rows)+1)/(dfs[term]+1))+1)*(len(term)**1.35),reverse=True)[:12]
        scored=[]; total=max(1,len(rows))
        for row,text in zip(rows,folded):
            score=0.0
            for term in terms:
                hits=text.count(term)
                if hits: score+=(1+math.log(hits))*(math.log((total+1)/(dfs[term]+1))+1)*(len(term)**1.35)
            # Metadata remains searchable, but can never outweigh substantive body matches.
            meta=(row.get("document_title","")+" "+row.get("section_title","")).casefold()
            score+=sum((math.log((total+1)/(dfs[t]+1))+1)*len(t)*.04 for t in terms if t in meta)
            if score:
                item=dict(row); item["_score"]=score*_quality(row,query); scored.append(item)
        scored.sort(key=lambda r:r["_score"],reverse=True)
        return scored[:limit]

def _result_key(row): return ("message",row["message_id"]) if row.get("message_id") else ("chunk",row["chunk_id"])
def _diversify(rows,limit):
    selected=[]; seen=set(); recent_orders=[]
    for row in rows:
        key=_result_key(row)
        if key in seen: continue
        order=row.get("message_order",-1)
        if order is not None and order>=0 and sum(abs(order-other)<=3 for other in recent_orders)>=2: continue
        seen.add(key); selected.append(row)
        if order is not None and order>=0: recent_orders.append(order)
        if len(selected)>=limit: break
    return selected

def _vector_rows(query,query_vector,limit,source_type=None,folder=None,project=None,*,entities=None):
    t=table(); candidates=rows_from_arrow(t.search(query_vector).limit(max(100,limit*20)).to_arrow()); ranked=[]
    expanded_names,expanded_paths=_expand_project_filter(project,entities=entities)
    terms=_expand_query_terms(query,project=project,entities=entities)
    for r in candidates:
        if not _matches_filters(r,source_type,folder,project,expanded_names,expanded_paths): continue
        semantic=1/(1+float(r.get("_distance",1)))
        overlap=sum(len(term) for term in terms if term in r.get("content","").casefold())
        item=dict(r); item["_score"]=(semantic+.006*overlap)*_quality(r,query); ranked.append(item)
    ranked.sort(key=lambda r:r["_score"],reverse=True)
    return _format(ranked[:limit],"vector")

def search_detailed(query,limit=10,source_type=None,folder=None,project=None,include_context=True):
    with _operation_snapshot():
        t=table()
        if not t or not query.strip(): return {"query":query,"results":[],"observability":{"keyword_candidates":0,"vector_candidates":0,"context_candidates":0,"hybrid_candidates":0,"deduplicated_candidates":0,"returned":0,"requested_limit":limit}}
        from .knowledge_entities import KnowledgeEntities
        entities=KnowledgeEntities(_p("_WORKSPACE"))
        expanded_names,expanded_paths=_expand_project_filter(project,entities=entities)
        candidate_limit=max(50,limit*5); query_vector=embed([query])[0]
        keyword=_format(_keyword_rows(query,candidate_limit,source_type,folder,project,entities=entities),"keyword")
        vector=_vector_rows(query,query_vector,candidate_limit,source_type,folder,project,entities=entities)
        context=[]
        if include_context and (source_type in (None,"raw_chat")):
            from .context_retrieval import context_search
            context=context_search(query_vector,candidate_limit)
        merged={}
        vector_max=max((r.get("score") or 0 for r in vector),default=1) or 1
        for weight,group in ((.75,keyword),(1.15,vector)):
            for r in group:
                item=merged.setdefault(_result_key(r),dict(r)|{"_fusion":0.0,"retrieval_channels":[]})
                item["_fusion"]+=weight/(20+r["rank"])
                if group is vector: item["_fusion"]+=.035*((r.get("score") or 0)/vector_max)
                item["retrieval_channels"].append("keyword" if group is keyword else "vector")
        rows_by_message={r.get("message_id"):r for r in all_rows() if r.get("message_id")}
        for window in context:
            for position,message_id in enumerate(window["member_message_ids"]):
                row=rows_by_message.get(message_id)
                if not row or not _matches_filters(row,source_type,folder,project,expanded_names,expanded_paths): continue
                key=_result_key(row); item=merged.setdefault(key,dict(row)|{"search_method":"hybrid","rank":0,"score":None,"_fusion":0.0,"retrieval_channels":[]})
                center_distance=abs(position-(len(window["member_message_ids"])-1)/2); item["_fusion"]+=.92/(20+window["rank"])/(1+.08*center_distance)
                item["retrieval_channels"].append("context"); item.setdefault("context_window_ids",[]).append(window["window_id"])
        ranked=list(merged.values())
        for item in ranked: item["_score"]=item.pop("_fusion"); item["retrieval_channels"]=list(dict.fromkeys(item["retrieval_channels"]))
        ranked.sort(key=lambda r:r["_score"],reverse=True); diversified=_diversify(ranked,limit)
        results=_format(diversified,"hybrid")
        for formatted,raw in zip(results,diversified): formatted["retrieval_channels"]=raw["retrieval_channels"]; formatted["context_window_ids"]=raw.get("context_window_ids",[])
        channel_contributions=len(keyword)+len(vector)+sum(len(w["member_message_ids"]) for w in context)
        return {"query":query,"results":results,"observability":{"keyword_candidates":len(keyword),"vector_candidates":len(vector),"context_candidates":len(context),"hybrid_candidates":channel_contributions,"deduplicated_candidates":len(ranked),"returned":len(results),"requested_limit":limit}}

def search(query, method="hybrid", limit=8, source_type=None, folder=None, project=None):
    with _operation_snapshot():
        t=table()
        if not t or not query.strip(): return []
        if method == "keyword":
            return _format(_keyword_rows(query,limit,source_type,folder,project),method)
        elif method == "vector":
            return _vector_rows(query,embed([query])[0],limit,source_type,folder,project)
        else:
            return search_detailed(query,limit,source_type,folder,project)["results"]

def message_context(message_id:str,before=2,after=2):
    rows=[r for r in all_rows() if r.get("source_type")=="raw_chat" and r.get("message_id")]
    by_message={}
    for row in rows: by_message.setdefault(row["message_id"],row)
    target=by_message.get(str(message_id).zfill(6))
    if not target: raise ValueError("MESSAGE不存在")
    ordered=sorted((r for r in by_message.values() if r.get("raw_source")==target.get("raw_source")),key=lambda r:r.get("message_order",0)); index=next(i for i,r in enumerate(ordered) if r["message_id"]==target["message_id"])
    selected=ordered[max(0,index-before):index+after+1]
    return {"core_message_id":target["message_id"],"messages":[{k:r.get(k) for k in ("message_id","role","content","source_path","raw_source","standardized_file","image_refs")}|{"is_core":r["message_id"]==target["message_id"]} for r in selected]}
def get_document(source, chunk_id=None, context=1):
    with _operation_snapshot():
        p=(_vault_path()/source).resolve()
        if not is_formal_document(p) or not p.is_file(): raise ValueError("无效或不存在的知识文件")
        raw, chunks=parse_markdown(p); index=next((i for i,x in enumerate(chunks) if x["chunk_id"]==chunk_id),None)
        selected=chunks if index is None else chunks[max(0,index-context):index+context+1]
        return {"source_path":source,"content":redact(raw),"chunks":selected}
def overview():
    with _operation_snapshot():
        if not _p("_WORKSPACE").initialized:
            return {"status":"workspace_required","workspace_state":"uninitialized","workspace_id":None,"file_count":0,"chunk_count":0,"vector_count":0,"project_count":0,"embedding_model":CFG["model_name"],"index_status":"尚未选择工作区","last_sync":None,"last_result":{}}
        s=state(); t=table(); count=t.count_rows() if t else 0; projects={x.split("/")[1] for x in s["files"] if x.startswith("02_项目/") and len(x.split("/"))>2}
        freshness=index_freshness();model_state=local_model_status()
        descriptor=_active_descriptor()
        index_ready=bool(t and freshness['fresh']);loaded=model_state['state']=='loaded';installed=model_state['installation_state']=='installed'
        return {"file_count":len(s["files"]),"chunk_count":count,"vector_count":count,"project_count":len(projects),"embedding_model":CFG["model_name"],"index_status":"就绪" if index_ready else "待同步" if t else "未建立","last_sync":s["last_sync"],"last_result":s["last_result"],"index_freshness":freshness,"active_generation":descriptor.get('generation'),"source_version":s.get('source_version') or _source_version(s.get('files',{})),"model_process":{"pid":os.getpid(),**model_state},"vector_model":model_state,"vector_index_ready":index_ready,"vector_query_available":bool(index_ready and installed),"vector_query_requires_model_load":bool(index_ready and installed and not loaded),"vector_query_ready":bool(index_ready and loaded),"vector_status_explanation":('本进程模型已加载，可立即执行向量召回' if loaded and index_ready else '向量索引可用；模型已安装但本进程尚未加载，keyword 查询不会触发向量召回' if index_ready and installed else '向量索引或模型尚未就绪')}
def all_rows():
    t=table(); return [] if not t else t.to_arrow().to_pylist()
_last_map_source = "generated_umap"


def build_map_with_source():
    global _last_map_source
    with _operation_snapshot():
        map_path=Path(_p("MAP_PATH"))
        rows=all_rows()
        if not rows:
            from .package_layout import semantic_runtime_available
            if not semantic_runtime_available(ROOT):
                raise ExtensionRequiredError("未安装语义搜索增强包，无法生成语义空间投影")
            map_path.parent.mkdir(parents=True,exist_ok=True); map_path.write_text("[]","utf-8")
            _last_map_source = "generated_pca"
            return [], _last_map_source
        try:
            import numpy as np
        except ImportError as exc:
            raise ExtensionRequiredError("未安装语义搜索增强包，无法生成语义空间投影") from exc
        vec=np.array([r["vector"] for r in rows],dtype="float32")
        source="generated_pca"
        if len(rows)>=4:
            try:
                import umap
                xy=umap.UMAP(n_components=2,n_neighbors=min(15,len(rows)-1),min_dist=.15,metric="cosine",random_state=42).fit_transform(vec)
                source="generated_umap"
            except ImportError:
                try:
                    from sklearn.decomposition import PCA
                except ImportError as exc:
                    raise ExtensionRequiredError("未安装语义搜索增强包，无法生成语义空间投影") from exc
                xy=PCA(n_components=2).fit_transform(vec)
                source="generated_pca"
        elif len(rows)>=2:
            try:
                from sklearn.decomposition import PCA
            except ImportError as exc:
                raise ExtensionRequiredError("未安装语义搜索增强包，无法生成语义空间投影") from exc
            xy=PCA(n_components=2).fit_transform(vec)
            source="generated_pca"
        else:
            xy=np.array([[0.,0.]])
            source="generated_pca"
        data=[{k:r.get(k) for k in ("chunk_id","source_path","document_title","section_title","knowledge_layer","project","content")} | {"x":float(x),"y":float(y)} for r,(x,y) in zip(rows,xy)]
        map_path.parent.mkdir(parents=True,exist_ok=True); map_path.write_text(json.dumps(data,ensure_ascii=False),"utf-8")
        _last_map_source = source
        return data, source


def build_map():
    data, _ = build_map_with_source()
    return data
def graph():
    with _operation_snapshot():
        nodes={}; edges=[]; files=scan_files()
        by_stem={}
        for candidate in files: by_stem.setdefault(candidate.stem,rel(candidate))
        for p in files:
            source=rel(p); nodes[source]={"id":source,"label":p.stem,"layer":layer_project(source)[0]}; text=p.read_text("utf-8-sig",errors="replace")
            parent="dir:"+str(Path(source).parent).replace("\\","/"); nodes.setdefault(parent,{"id":parent,"label":str(Path(source).parent),"layer":"目录"}); edges.append({"source":parent,"target":source,"type":"目录"})
            for target in re.findall(r"\[\[([^\]|#]+)",text):
                match=by_stem.get(Path(target).stem)
                if match: edges.append({"source":source,"target":match,"type":"Wikilink"})
            for target in re.findall(r"\[[^]]+\]\(([^)]+\.md)(?:#[^)]+)?\)",text):
                q=(p.parent/target).resolve()
                if is_allowed(q) and q.exists(): edges.append({"source":source,"target":rel(q),"type":"Markdown链接"})
        return {"nodes":list(nodes.values()),"edges":edges}
