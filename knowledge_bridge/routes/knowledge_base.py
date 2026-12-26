"""Knowledge base, search, documents, vector map, knowledge objects and governance routes."""
from pathlib import Path
from typing import Literal
import base64
import hashlib
import json
import re
import sqlite3
from functools import wraps

from fastapi import Body, HTTPException, Query, Request
from fastapi.responses import FileResponse, JSONResponse, Response, StreamingResponse
from pydantic import BaseModel, Field, SecretStr, StrictBool, StrictInt

from ..protected_storage import ProtectedIntegrityError
from ..storage import StorageUnavailableError
from . import OwnerConfirmRequest

class MapProjectionRequest(BaseModel):owner_confirmed:bool=False


class InternalSearchRequest(BaseModel):
    query:str=Field(min_length=1,max_length=4000)
    mode:str='hybrid'
    scope:str='formal'
    limit:int|None=10
    source_type:str|None=None
    folder:str|None=None
    project:str|None=None
    candidate_budget:int|None=80
    excerpt_budget:int|None=6000


def _clamp_search_budgets(limit:int|None,candidate_budget:int|None,excerpt_budget:int|None)->tuple[int,int,int]:
    raw_limit=10 if limit is None else int(limit)
    raw_candidate=80 if candidate_budget is None else int(candidate_budget)
    raw_excerpt=6000 if excerpt_budget is None else int(excerpt_budget)
    clamped_limit=max(1,min(raw_limit,50))
    clamped_candidate=max(clamped_limit,min(200,raw_candidate))
    clamped_excerpt=max(256,min(12000,raw_excerpt))
    return clamped_limit,clamped_candidate,clamped_excerpt


class KnowledgeImportPreviewRequest(BaseModel):
    path:str=Field(min_length=1,max_length=4096)
    default_policy:str|None=Field(default=None,max_length=16)
    overrides:dict[str,str]={}


class KnowledgeMigrationPreviewRequest(BaseModel):
    paths:list[str]=Field(min_length=1,max_length=500)


class KnowledgeObjectJobRequest(BaseModel):
    preview_id:str=Field(min_length=32,max_length=32)


def api_overview():
    from .. import web as w
    return w.overview()


def files():
    from .. import web as w
    knowledge_base = w.knowledge_base_status()
    indexed = w.state().get("files", {})
    return [{"source_path": path, "chunks": int(indexed.get(path, {}).get("chunks", 0)), "indexed": path in indexed}
            for path in knowledge_base.get("available_core_files", [])]


def document(request:Request,path:str,chunk_id:str|None=None,cursor:str|None=None,page_bytes:int=8192):
    from .. import web as w
    try:target=w.resolve_document_target(w.active_workspace(),path,chunk_id)
    except ValueError as exc:raise HTTPException(404,str(exc))
    if target.scope!=w.KnowledgeScope.FORMAL:
        w._owner_read(request)
    try:
        from ..source_reading import read_source
        binding='public' if target.scope==w.KnowledgeScope.FORMAL else hashlib.sha256((request.cookies.get(w.OWNER_COOKIE) or '').encode()).hexdigest()
        result=read_source(w.active_workspace(),target.relative_path,chunk_id,cursor=cursor,page_bytes=page_bytes,binding=binding)
        if target.scope!=w.KnowledgeScope.FORMAL:w._owner_read(request)
        return result
    except ValueError as exc:raise HTTPException(404,str(exc))


def document_original(request:Request,path:str):
    from .. import web as w
    try:target=w.resolve_document_target(w.active_workspace(),path)
    except ValueError as exc:raise HTTPException(404,str(exc))
    if target.scope!=w.KnowledgeScope.FORMAL:w._owner_read(request)
    source=w.active_workspace().root/target.relative_path
    return FileResponse(source,filename=source.name,headers={"Cache-Control":"no-store","X-Content-Type-Options":"nosniff"})


def api_search(request:Request,q:str,mode:str="hybrid",limit:int|None=Query(default=10),source_type:str|None=None,folder:str|None=None,project:str|None=None,detailed:bool=False,scope:str="formal",candidate_budget:int|None=Query(default=80),excerpt_budget:int|None=Query(default=6000)):
    from .. import web as w
    if scope not in {"formal","workspace","evidence","inbox"}:raise HTTPException(400,"无效检索范围；有效值：formal（正式知识）、workspace（本机资料）、evidence（原始证据）、inbox（收件箱）")
    if scope!="formal":w._owner_read(request)
    if mode not in {"keyword","vector","hybrid"}: raise HTTPException(400,"无效模式")
    clamped_limit,clamped_candidate,clamped_excerpt=w._clamp_search_budgets(limit,candidate_budget,excerpt_budget)
    try:
        result=w.RetrievalService(w.active_workspace()).search(q,mode=mode,scope=scope,limit=clamped_limit,
            source_type=source_type,folder=folder,project=project,include_context=bool(detailed),candidate_budget=clamped_candidate,excerpt_budget=clamped_excerpt)
        if scope!='formal':w._owner_read(request)
        return result
    except ValueError as exc:raise HTTPException(400,str(exc))


def api_internal_mcp_search(request:Request,payload:InternalSearchRequest):
    """Authenticated loopback handoff to the Console's single model instance."""
    from .. import web as w
    peer=(request.client.host if request.client else '')
    if peer not in {'127.0.0.1','::1'} or request.headers.get('forwarded') or request.headers.get('x-forwarded-for'):
        raise HTTPException(403,'只接受本机直接连接')
    context=w.active_workspace()
    if request.headers.get('x-jiedu-workspace-id')!=context.workspace_id:
        raise HTTPException(409,'工作区不匹配')
    claimed,secret=w.parse_authorization(request.headers.get('authorization'))
    registry=request.app.state.client_registry;permissions=request.app.state.client_permissions
    identity=registry.authenticate(claimed,secret,mark_seen=False)
    if not identity.authenticated:raise HTTPException(401,'客户端认证失败')
    if payload.scope not in {'formal','workspace','evidence'} or payload.mode not in {'vector','hybrid'}:
        raise HTTPException(400,'内部转交仅接受正式知识、本机资料或证据的向量或混合检索')
    clamped_limit,clamped_candidate,clamped_excerpt=w._clamp_search_budgets(
        payload.limit,payload.candidate_budget,payload.excerpt_budget)
    options={'mode':payload.mode,'folder':payload.folder,'project':payload.project,
             'source_type':payload.source_type,'candidate_budget':clamped_candidate,'excerpt_budget':clamped_excerpt}
    target,decision=w.ClientAccessGate(permissions,identity).search(
        payload.query,clamped_limit,False,scope=payload.scope,options=options)
    if decision.outcome!=w.PolicyDecision.ALLOW:raise HTTPException(403,'当前客户端没有此项检索权限')
    revision=hashlib.sha256(permissions.path.read_bytes()).hexdigest() if permissions.path.exists() else None
    result=w.RetrievalService(context).search(payload.query,mode=payload.mode,scope=payload.scope,
        limit=clamped_limit,source_type=payload.source_type,folder=payload.folder,project=payload.project,
        candidate_budget=clamped_candidate,excerpt_budget=clamped_excerpt)
    if (revision and (not permissions.path.exists() or hashlib.sha256(permissions.path.read_bytes()).hexdigest()!=revision)) or not registry.identity_current(identity):
        raise HTTPException(403,'检索期间权限或身份已变化')
    registry.mark_read_success(identity,payload.scope,'console_semantic_search')
    from ..redaction import redact_search_result
    result=redact_search_result(result)
    result['retrieval_process']='console_single_instance'
    return result


def api_search_status():
    from .. import web as w
    from ..package_layout import semantic_runtime_available
    from ..search_scopes import scope_health
    from ..evidence_index import table as evidence_vector_table
    context=w.active_workspace();summary=scope_health(context)
    runtime_ok=semantic_runtime_available()
    missing_reason='未安装语义搜索增强包，当前使用全文段落检索'
    for scope in ('formal','workspace','evidence','inbox'):
        summary[scope].update(vector_supported=scope in {'formal','workspace','evidence'},
                              reason=None if scope in {'formal','workspace','evidence'} else '该范围使用有界本地段落检索')
    formal_overview=w.overview()
    evidence_available=runtime_ok and evidence_vector_table(context) is not None
    formal_available=runtime_ok and bool(formal_overview.get('vector_count'))
    summary['formal'].update(vector_available=formal_available,
        reason=None if formal_available else (missing_reason if not runtime_ok else None))
    summary['evidence'].update(vector_available=evidence_available,
        reason=None if evidence_available else (missing_reason if not runtime_ok else '证据向量索引尚未建立；当前使用关键词检索'))
    summary['inbox']['vector_available']=False
    workspace_index=w.knowledge_base_status().get('workspace_index') or {}
    workspace_available=runtime_ok and bool(workspace_index.get('vector_ready'))
    summary['workspace'].update(vector_available=workspace_available,
        reason=None if workspace_available else (missing_reason if not runtime_ok else workspace_index.get('last_error') or '本机资料向量索引尚未建立；当前使用关键词检索'))
    return {"formal":formal_overview,"scopes":summary,"semantic_runtime_available":runtime_ok}


def api_message_context(message_id:str,request:Request,before:int=2,after:int=2):
    from .. import web as w
    w._owner_read(request)
    try: return w.message_context(message_id,min(before,3),min(after,3))
    except ValueError as e: raise HTTPException(404,str(e))


def api_context_status():
    from ..context_retrieval import context_status
    return context_status()


def vector_map():
    from .. import web as w
    coords=[]
    if w.MAP_PATH.exists():
        try: coords=__import__("json").loads(w.MAP_PATH.read_text("utf-8"))
        except (OSError,ValueError): coords=[]
    if not coords:
        return {"status":"projection_missing","vector_count":w.overview()["vector_count"],"points":[]}
    metadata={r["chunk_id"]:r for r in w.all_rows()}
    fields=("source_type","message_id","role","project","standardized_file","raw_source","image_refs")
    points=[]
    for point in coords:
        row=metadata.get(point.get("chunk_id"),{})
        if not w._formal_source(row.get("source_path") or point.get("source_path")):continue
        points.append(point|{key:row.get(key) for key in fields})
    return {"status":"ready","vector_count":len(points),"points":points}


def generate_vector_map(request:MapProjectionRequest):
    from .. import web as w
    from ..package_layout import semantic_runtime_available
    if not request.owner_confirmed: raise HTTPException(403,"生成空间投影需要Owner确认")
    if not semantic_runtime_available():
        raise HTTPException(409,"未安装语义搜索增强包，无法生成语义空间投影")
    current_ids={str(row["chunk_id"]) for row in w.all_rows()}
    candidates=sorted((w.ROOT/"backups").glob("**/vector_map.json"),key=lambda path:path.stat().st_mtime,reverse=True) if (w.ROOT/"backups").exists() else []
    for candidate in candidates:
        try: points=__import__("json").loads(candidate.read_text("utf-8"))
        except (OSError,ValueError): continue
        if len(points)==len(current_ids) and {str(point.get("chunk_id")) for point in points}==current_ids:
            w.MAP_PATH.parent.mkdir(parents=True,exist_ok=True);temp=w.MAP_PATH.with_suffix(".restore.tmp")
            temp.write_bytes(candidate.read_bytes());__import__("os").replace(temp,w.MAP_PATH)
            return {"status":"ready","source":"historical_projection","point_count":len(points)}
    try:
        points=w.build_map()
    except w._core.ExtensionRequiredError as exc:
        raise HTTPException(409,str(exc)) from None
    source=getattr(w._core,"_last_map_source","generated_umap")
    return {"status":"ready","source":source,"point_count":len(points)}


def similar_vectors(chunk_id:str,limit:int=8):
    from .. import web as w
    rows=[row for row in w.all_rows() if w._formal_source(row.get("source_path"))]; target=next((r for r in rows if r["chunk_id"]==chunk_id),None)
    if not target: raise HTTPException(404,"向量不存在")
    raw=target.get("vector")
    vector=[] if raw is None else [float(v) for v in raw]
    scored=[]
    for row in rows:
        if row["chunk_id"]==chunk_id: continue
        other=row.get("vector")
        if other is None: other=()
        scored.append((sum(a*float(b) for a,b in zip(vector,other)),row))
    scored.sort(key=lambda x:x[0],reverse=True)
    return [{k:r.get(k) for k in ("chunk_id","source_path","document_title","section_title","message_id","role","project")}|{"similarity":score} for score,r in scored[:min(limit,20)]]


def relation_graph():
    from .. import web as w
    return w.graph()


class EvidenceIndexBuildRequest(BaseModel):
    owner_confirmed:bool=False
    allow_large:bool=False
    max_chunks:int=Field(default=5000,ge=20,le=100000)


class KnowledgeBaseRequest(BaseModel):path:str;core_files:list[str]=[];owner_confirmed:bool=False


class WorkspaceSwitchRequest(BaseModel):
    path:str=Field(min_length=1,max_length=4096)
    owner_confirmed:bool=Field(default=False,strict=True)
    on_busy:Literal['wait','cancel','abort']='wait'


class ImportDiagnosticRequest(BaseModel):path:str


class CoreFilesRequest(BaseModel):core_files:list[str]


class GovernanceRequest(BaseModel):update:dict;owner_confirmed:bool=False


def _build_knowledge_base_recent_snapshot(base:Path,limit:int=6,days:int=56)->dict:
    from .. import web as w
    from ..knowledge_base import markdown_files as _kb_md
    from datetime import timedelta
    base=Path(base).resolve()
    limit=max(1,min(int(limit),20));days=max(7,min(int(days),180))
    rows=[]
    for rel in _kb_md(base):
        top=rel.split("/",1)[0]
        if top.startswith(("_",".")):continue
        try:st=(base/rel).stat()
        except OSError:continue
        rows.append((st.st_mtime,rel,st.st_size))
    rows.sort(reverse=True)
    def describe(rel):
        parts=rel.split("/")
        if parts[0]=="90_原始档案" and len(parts)>=3:return parts[2],parts[1],"chat"
        return parts[-1][:-3] if parts[-1].lower().endswith(".md") else parts[-1],parts[0],"doc"
    def meaningful(lines,skip_title=""):
        in_tag=False
        for line in lines:
            t=line.strip()
            if not t:continue
            if t.startswith("</"):in_tag=False;continue
            if t.startswith("<"):
                in_tag=not (t.endswith(">") and t.count("<")>1);continue
            if in_tag:continue
            if t.startswith(("#","```","![","- 附件","---","|")) or "AGENTS.md" in t:continue
            t=t.lstrip("-*> ").replace("**","").strip()
            if len(t)>=6 and t!=skip_title:return t[:80]
        return ""
    def snippet(rel,kind,title):
        try:
            with open(base/rel,"rb") as fh:
                if kind=="chat":
                    fh.seek(0,2);size=fh.tell();fh.seek(max(0,size-12000))
                    tail=fh.read().decode("utf-8","ignore")
                    blocks=tail.split("## MESSAGE ")
                    for block in reversed(blocks[1:] if len(blocks)>1 else blocks):
                        text=meaningful(block.splitlines()[1:],title)
                        if text:return text
                    return ""
                head=fh.read(6000).decode("utf-8","ignore")
        except OSError:return ""
        lines=head.splitlines();i=0
        if lines and lines[0].strip()=="---":
            i=1
            while i<len(lines) and lines[i].strip()!="---":i+=1
            i+=1
        return meaningful(lines[i:],title)
    items=[]
    for mtime,rel,size in rows[:limit]:
        title,group,kind=describe(rel)
        items.append({"path":rel,"title":title,"group":group,"kind":kind,"bytes":size,"snippet":snippet(rel,kind,title),
                      "modified_at":w.datetime.fromtimestamp(mtime,w.timezone.utc).isoformat()})
    now=w.datetime.now().astimezone();start=(now-timedelta(days=days-1)).date()
    daily=[0]*days
    for mtime,rel,size in rows:
        d=w.datetime.fromtimestamp(mtime).astimezone().date()
        if d>=start:daily[(d-start).days]+=1
    return {"available":True,"items":items,"daily":daily,"days":days,"start":start.isoformat(),"total":len(rows)}


def api_knowledge_base_recent(limit:int=6,days:int=56,refresh:int=0):
    """首页「最近收录」与「沉淀趋势」：只读文件修改时间，不读写知识内容以外的任何东西。"""
    from .. import web as w
    from ..knowledge_base import load as _kb_load
    try:base=Path(_kb_load()["vault_path"]).resolve()
    except Exception:return {"available":False,"items":[],"daily":[],"days":0}
    limit=max(1,min(int(limit),20));days=max(7,min(int(days),180))
    ws_key=str(base)
    workers=getattr(w.app.state,'update_workers',None)
    snap=w._STATUS_CACHE.get_swr(
        ws_key, f'knowledge_base_recent:{days}',
        lambda: w._build_knowledge_base_recent_snapshot(base, 20, days),
        fresh_ttl=15.0, force_refresh=bool(refresh), workers=workers,
    )
    if isinstance(snap,dict) and isinstance(snap.get("items"),list) and len(snap["items"])>limit:
        return {**snap,"items":snap["items"][:limit]}
    return snap


def _build_knowledge_base_snapshot()->dict:
    from .. import web as w
    result=w.knowledge_base_status()
    if result.get("configured") and not getattr(w.app.state,"knowledge_objects",None):
        result.update(restart_required=True,workspace_ready=False,connected=False,connection_state="restart_required",state_label="已初始化 · 请重启加载",restart_target_path=result["vault_path"])
    return result


def api_knowledge_base(refresh:int=0):
    from .. import web as w
    ws_key=str(w.active_workspace().root.resolve()) if w.active_workspace().initialized else 'uninitialized'
    workers=getattr(w.app.state,'update_workers',None)
    return w._STATUS_CACHE.get_swr(
        ws_key,'knowledge_base',w._build_knowledge_base_snapshot,
        fresh_ttl=15.0,force_refresh=bool(refresh),workers=workers,
    )


def api_knowledge_objects(request:Request):
    from .. import web as w
    service,_=w._knowledge_object_services(request);manager=w._protection_manager(request)
    with manager._lock:
        owner_active=manager.status(request.cookies.get(w.OWNER_COOKIE)).get("browser_session_active",False)
        epoch=manager.protection_session_id
    try:
        result=service.list_objects(include_protected=bool(owner_active))
        result['storage_enabled']=manager.storage_enabled
        if not manager.storage_enabled:
            result['protection_state']='disabled'
            result['locked_message']=''
        if owner_active:
            with manager._lock:
                if manager.protection_session_id!=epoch or not manager.status(request.cookies.get(w.OWNER_COOKIE)).get('browser_session_active'):
                    raise HTTPException(403,'读取期间保护会话已变化')
        return result
    except (w.KnowledgeObjectError,ValueError) as e:raise HTTPException(409,str(e))
    except (StorageUnavailableError,PermissionError):raise HTTPException(423,'保护层已锁定')


def _knowledge_job_view(request,items):
    from .. import web as w
    w._owner_read(request);service,_=w._knowledge_object_services(request)
    # Names are resolved only for this authorized response, never written into
    # the plaintext job ledger. Existing encrypted catalog remains authoritative.
    result=json.loads(json.dumps(items))
    if any(row.get('protected') for job in result for row in (job.get('result') or {}).get('conversion',{}).get('items',[])):
        try:catalog={r['entry_id']:r for r in service._catalog()}
        except (StorageUnavailableError,PermissionError):raise HTTPException(423,'保护层已锁定')
        for job in result:
            for row in (job.get('result') or {}).get('conversion',{}).get('items',[]):
                original=catalog.get(row.get('original_entry_id'))
                if original:row['display_title']=original['title']
    w._owner_read(request)
    return result


def api_knowledge_object_jobs(request:Request):
    from .. import web as w
    w._owner_read(request);_,jobs=w._knowledge_object_services(request)
    return {"items":w._knowledge_job_view(request,jobs.recent())}


def api_knowledge_object(entry_id:str,request:Request,cursor:str|None=None,mode:str='text'):
    from .. import web as w
    service,_=w._knowledge_object_services(request);manager=w._protection_manager(request)
    def owner_binding():
        with manager._lock:
            status=manager.status(request.cookies.get(w.OWNER_COOKIE))
            return manager.protection_session_id if status.get('browser_session_active') else None
    binding=owner_binding()
    if not service.reader.slots.acquire(blocking=False):raise HTTPException(429,'读取并发已满，请稍后重试')
    try:
        row=next((r for r in service._open_items() if r['entry_id']==entry_id),None)
        if row is None:
            pending=next((r for r in service._registry()['pending'] if r.get('entry_id')==entry_id),None)
            if pending is not None:
                w._owner_read(request)
                return service.object_detail(entry_id)
            if not binding:raise PermissionError('请先解锁并确认知识库主人身份')
            row=next((r for r in service._catalog() if r['entry_id']==entry_id),None)
        if not row:raise FileNotFoundError(entry_id)
        if not row.get('readable') and mode=='text':
            result={**service._public_protected_item(row),'binary':True,'content':None,'read_limits':service.reader.limits()}
        else:
            result=service.reader.page(row,mode=mode,cursor=cursor,binding='owner:'+str(binding),page_bytes=32768)
            result['binary']=not bool(row.get('readable'))
        if row['policy']=='protected' and (not binding or owner_binding()!=binding):raise PermissionError('读取期间保护会话失效')
        return result
    except PermissionError as e:raise HTTPException(403,str(e))
    except FileNotFoundError:raise HTTPException(404,"知识对象不存在")
    except (w.KnowledgeObjectError,ValueError) as e:raise HTTPException(409,str(e))
    except StorageUnavailableError:raise HTTPException(423,'保护会话已失效，未返回内容')
    except ProtectedIntegrityError:raise HTTPException(409,'对象完整性校验失败，未返回内容')
    finally:service.reader.slots.release()


def api_ocr_status():
    from ..local_ocr import runtime_status
    return runtime_status()


def api_object_preview(entry_id:str,request:Request,page:int=1):
    from .. import web as w
    from ..local_ocr import OCR_FORMATS,recognize_document
    from ..storage import StorageCancelledError
    service,_=w._knowledge_object_services(request);manager=w._protection_manager(request)
    row=next((r for r in service._open_items() if r['entry_id']==entry_id),None)
    binding=None
    if row is None:
        w._owner_read(request);binding=manager.protection_session_id
        row=next((r for r in service._catalog() if r['entry_id']==entry_id),None)
    if not row:raise HTTPException(404,'原件不存在')
    suffix=Path(row['logical_path']).suffix.lower()
    if suffix not in OCR_FORMATS or not 1<=page<=20:raise HTTPException(400,'仅支持图像/PDF，页码范围 1–20')
    def invalid():
        if binding is None:return False
        with manager._lock:
            return binding!=manager.protection_session_id or not manager.status(request.cookies.get(w.OWNER_COOKIE)).get('browser_session_active')
    try:
        chunks=[];offset=0;version=None
        while True:
            if invalid():raise StorageCancelledError('保护会话失效')
            part=service.reader._raw(row,offset,65536,version)
            if part['total_bytes']>16*1024*1024:raise ValueError('原件预览上限 16 MiB')
            chunks.append(part['data']);offset+=len(part['data']);version=part['version']
            if offset>=part['total_bytes']:break
        result=recognize_document(b''.join(chunks),suffix,cancel=invalid,preview_page=page)
        if invalid():raise StorageCancelledError('保护会话失效')
        if not isinstance(result,dict):raise ValueError(result.reason or '原件预览失败')
        return {**result,'entry_id':entry_id,'source_sha256':row.get('sha256'),'version':version}
    except (StorageCancelledError,StorageUnavailableError,PermissionError):raise HTTPException(423,'保护会话失效，预览已丢弃')
    except (ValueError,ProtectedIntegrityError) as exc:raise HTTPException(409,str(exc))


def api_knowledge_import_preview(payload:KnowledgeImportPreviewRequest,request:Request):
    from .. import web as w
    w._same_origin(request);w._owner_read(request);service,_=w._knowledge_object_services(request)
    default_policy=payload.default_policy or ('open' if not w._protection_manager(request).storage_enabled else 'pending')
    if not w._protection_manager(request).storage_enabled and (payload.default_policy=='protected' or 'protected' in payload.overrides.values()):raise HTTPException(409,'加密保护已关闭，请使用普通文件或待确认去向')
    try:return service.preview_import(payload.path,default_policy,payload.overrides)
    except (w.KnowledgeObjectConflict,w.KnowledgeObjectError,ValueError,OSError) as e:raise HTTPException(400,str(e))


def api_knowledge_migration_preview(payload:KnowledgeMigrationPreviewRequest,request:Request):
    from .. import web as w
    w._same_origin(request);w._owner_read(request);service,_=w._knowledge_object_services(request)
    if not w._protection_manager(request).storage_enabled:raise HTTPException(409,'加密保护已关闭')
    try:return service.preview_migration(payload.paths)
    except (w.KnowledgeObjectConflict,w.KnowledgeObjectError,ValueError,OSError) as e:raise HTTPException(400,str(e))


def api_knowledge_import_start(payload:KnowledgeObjectJobRequest,request:Request):
    from .. import web as w
    w._same_origin(request);w._owner(request,refresh=True);_,jobs=w._knowledge_object_services(request)
    try:return jobs.start("import",payload.preview_id,owner_confirmed=True)
    except PermissionError as e:raise HTTPException(403,str(e))
    except (w.KnowledgeObjectConflict,w.KnowledgeObjectError,ValueError,OSError) as e:raise HTTPException(400,str(e))


def api_knowledge_migration_start(payload:KnowledgeObjectJobRequest,request:Request):
    from .. import web as w
    w._same_origin(request);w._owner(request,refresh=True);_,jobs=w._knowledge_object_services(request)
    try:return jobs.start("migration",payload.preview_id,owner_confirmed=True)
    except PermissionError as e:raise HTTPException(403,str(e))
    except (w.KnowledgeObjectConflict,w.KnowledgeObjectError,ValueError,OSError) as e:raise HTTPException(400,str(e))


def api_knowledge_object_job(job_id:str,request:Request):
    from .. import web as w
    w._owner_read(request);_,jobs=w._knowledge_object_services(request)
    try:return w._knowledge_job_view(request,[jobs.get(job_id)])[0]
    except FileNotFoundError:raise HTTPException(404,"知识对象任务不存在")
    except ValueError as e:raise HTTPException(400,str(e))


def api_knowledge_object_job_cancel(job_id:str,request:Request):
    from .. import web as w
    w._same_origin(request);w._owner(request,refresh=True);_,jobs=w._knowledge_object_services(request)
    try:return jobs.cancel(job_id)
    except FileNotFoundError:raise HTTPException(404,"知识对象任务不存在")
    except (w.KnowledgeObjectError,ValueError) as e:raise HTTPException(409,str(e))


def api_knowledge_base_audit():
    from .. import web as w
    return w.refresh_knowledge_base_scan()


def api_select_knowledge_base():
    from .. import web as w
    try:return w.choose_folder()
    except RuntimeError as e:raise HTTPException(500,str(e))


def api_connect_knowledge_base(request:KnowledgeBaseRequest):
    from .. import web as w
    try:return w.connect_knowledge_base(request.path,request.core_files or None)
    except ValueError as e:raise HTTPException(400,str(e))


def api_initialize_knowledge_base(request:KnowledgeBaseRequest):
    from .. import web as w
    try:return w.initialize_knowledge_base(request.path,request.core_files,request.owner_confirmed)
    except PermissionError as e:raise HTTPException(403,str(e))
    except ValueError as e:raise HTTPException(400,str(e))


def api_switch_knowledge_base(payload:WorkspaceSwitchRequest,request:Request):
    from .. import web as w
    from ..package_layout import component
    from ..workspace_switch import WorkspaceSwitchConflict
    w._same_origin(request)
    if not w.active_workspace().initialized or getattr(request.app.state,'knowledge_objects',None) is None:
        raise HTTPException(409,'尚未加载工作区，请先完成初始化或连接并重启')
    w._owner(request,refresh=True)
    if payload.owner_confirmed is not True:
        raise HTTPException(403,'切换知识库需要 Owner 确认')
    if component('workspace',w.ROOT) is not None:
        raise HTTPException(409,'便携独立目录模式不支持运行期热切换工作区')
    if not payload.path.strip():
        raise HTTPException(400,'请选择有效的知识库文件夹路径')
    coordinator=w._switch_coordinator(request.app)
    try:
        result=coordinator.start_switch(payload.path,on_busy=payload.on_busy)
    except WorkspaceSwitchConflict as exc:
        raise HTTPException(409,detail={'error':exc.error_code,'message':str(exc),'holder':exc.holder}) from exc
    except ValueError as exc:
        raise HTTPException(400,str(exc)) from exc
    return JSONResponse(
        status_code=202,
        content=result,
        headers={'Cache-Control':'no-store, max-age=0','Pragma':'no-cache','X-Content-Type-Options':'nosniff'},
    )


def api_switch_knowledge_base_status(operation_id:str,request:Request):
    from .. import web as w
    if request.url.hostname not in {'127.0.0.1','localhost','::1'}:
        raise HTTPException(403,'只接受本机直接连接')
    peer=(request.client.host if request.client else '')
    allowed_peers={'127.0.0.1','::1'}
    if getattr(request.app.state,'update_test_mode',False):
        allowed_peers={'127.0.0.1','::1','testclient'}
    if peer not in allowed_peers or request.headers.get('forwarded') or request.headers.get('x-forwarded-for'):
        raise HTTPException(403,'只接受本机直接连接')
    origin=request.headers.get('origin')
    if origin is not None:
        expected=f"{request.url.scheme}://{request.headers.get('host','')}"
        if origin.rstrip('/')!=expected:
            raise HTTPException(403,'请求来源未通过本机同源校验')
    if request.headers.get('sec-fetch-site') not in {None,'same-origin','none'}:
        raise HTTPException(403,'请求不是本机页面的同源操作')
    coordinator=w._switch_coordinator(request.app)
    record=coordinator.get_operation(operation_id)
    if record is None:
        raise HTTPException(404,'切换任务不存在或已过期')
    return JSONResponse(
        status_code=200,
        content=record,
        headers={'Cache-Control':'no-store, max-age=0','Pragma':'no-cache','X-Content-Type-Options':'nosniff'},
    )


def api_import_diagnostic(request:ImportDiagnosticRequest):
    from .. import web as w
    try:return w.diagnose_import(request.path)
    except (ValueError,OSError) as e:raise HTTPException(400,str(e))


def api_build_knowledge_base_index(request:OwnerConfirmRequest):
    from .. import web as w
    try:
        result=w.build_knowledge_base_index(request.owner_confirmed)
        if result.get("status")=="index_busy":raise HTTPException(409,detail=result)
        return result
    except PermissionError as e:raise HTTPException(403,str(e))
    except ValueError as e:raise HTTPException(400,str(e))


def api_knowledge_base_index_task(task_id:str,request:Request):
    from .. import web as w
    w._owner_read(request)
    from ..workspace_vector import task_status
    try:return task_status(task_id,w.active_workspace())
    except ValueError as e:raise HTTPException(404,str(e))


def api_build_evidence_index(request:EvidenceIndexBuildRequest):
    from .. import web as w
    if not request.owner_confirmed:raise HTTPException(403,"证据索引重建需要 Owner 确认")
    from ..evidence_index import start_rebuild
    return start_rebuild(w.active_workspace(),max_chunks=request.max_chunks,allow_large=request.allow_large)


def api_evidence_index_task(task_id:str):
    from ..evidence_index import task_status
    try:return task_status(task_id)
    except ValueError as exc:raise HTTPException(404,str(exc))


def api_cancel_evidence_index_task(task_id:str,request:OwnerConfirmRequest):
    if not request.owner_confirmed:raise HTTPException(403,"取消证据索引需要 Owner 确认")
    from ..evidence_index import cancel_rebuild
    try:return cancel_rebuild(task_id)
    except ValueError as exc:raise HTTPException(404,str(exc))


def api_benchmark_evidence_index(request:OwnerConfirmRequest):
    from .. import web as w
    if not request.owner_confirmed:raise HTTPException(403,"证据索引测速需要 Owner 确认")
    from ..evidence_index import benchmark
    result=benchmark(w.active_workspace(),32)
    if isinstance(result,dict) and result.get("status")=="extension_required":
        raise HTTPException(409,result.get("message") or "未安装语义搜索增强包，无法执行向量测速")
    return result


def api_save_core_files(request:CoreFilesRequest):
    from .. import web as w
    try:return w.save_core_files(request.core_files)
    except ValueError as e:raise HTTPException(400,str(e))


def api_startup_instruction():
    from .. import web as w
    return w.startup_instruction()


def api_knowledge_governance():
    from .. import web as w
    return w.governance_status()


def api_knowledge_governance_update(request:GovernanceRequest):
    from .. import web as w
    try:return w.update_governance(request.update,request.owner_confirmed)
    except PermissionError as e:raise HTTPException(403,str(e))
    except ValueError as e:raise HTTPException(400,str(e))


def api_distillation_status(request:Request):
    from .. import web as w
    w._owner_read(request)
    from ..local_source_status import status
    from ..prompt_workflow import distillation_gate
    return distillation_gate(status())


def api_distillation_prompt(request:Request):
    from .. import web as w
    w._owner_read(request)
    from ..local_source_status import status
    from ..prompt_workflow import distillation_gate
    from ..prompt_templates import mother_distillation_prompt
    gate=distillation_gate(status())  # Recheck at the moment the prompt is copied.
    if not gate['ready']:raise HTTPException(409,{'reasons':gate['reasons']})
    context=w.active_workspace(required=True)
    return {**gate,'prompt':mother_distillation_prompt(gate['sources'],context.root.name)}


def api_workspace_startup_prompt(request:Request):
    from .. import web as w
    w._owner_read(request)
    from ..prompt_workflow import startup_status
    return startup_status(w.active_workspace(required=True),w.startup_instruction(respect_saved=False)['instruction'])


def api_generate_workspace_startup_prompt(request:Request):
    from .. import web as w
    w._same_origin(request);w._owner(request,refresh=True)
    from ..prompt_templates import startup_prompt_from_formal
    from ..prompt_workflow import save_startup,startup_status
    context=w.active_workspace(required=True)
    generated=startup_prompt_from_formal(context.root)
    if not generated.get('ready'):raise HTTPException(409,generated.get('reason') or '当前工作区的正式母档尚未就绪')
    save_startup(context,generated['prompt'],mode='generated',source_files=generated.get('source_files',[]),
                 skipped_files=generated.get('skipped_files',[]))
    return startup_status(context,w.startup_instruction(respect_saved=False)['instruction'])


def api_save_workspace_startup_prompt(payload:dict,request:Request):
    from .. import web as w
    w._same_origin(request);w._owner(request,refresh=True)
    if set(payload)!={'prompt'}:raise HTTPException(400,'只接受提示词正文')
    from ..prompt_workflow import save_startup,startup_status
    context=w.active_workspace(required=True)
    try:save_startup(context,payload['prompt'],mode='custom')
    except ValueError as exc:raise HTTPException(400,str(exc))
    return startup_status(context,w.startup_instruction(respect_saved=False)['instruction'])


def api_restore_workspace_startup_prompt(request:Request):
    from .. import web as w
    w._same_origin(request);w._owner(request,refresh=True)
    from ..prompt_workflow import restore_default,startup_status
    context=w.active_workspace(required=True);restore_default(context)
    return startup_status(context,w.startup_instruction(respect_saved=False)['instruction'])


def register(w):
    w.app.get('/api/overview')(api_overview)
    w.app.get('/api/files')(files)
    w.app.get('/api/document')(document)
    w.app.get('/api/document/original')(document_original)
    w.app.get('/api/search')(api_search)
    w.app.post('/api/internal/mcp-search', include_in_schema=False)(api_internal_mcp_search)
    w.app.get('/api/search/status')(api_search_status)
    w.app.get('/api/search/context/{message_id}')(api_message_context)
    w.app.get('/api/context/status')(api_context_status)
    w.app.get('/api/map')(vector_map)
    w.app.post('/api/map/generate')(generate_vector_map)
    w.app.get('/api/map/similar/{chunk_id}')(similar_vectors)
    w.app.get('/api/graph')(relation_graph)
    w.app.get('/api/knowledge-base/recent')(api_knowledge_base_recent)
    w.app.get('/api/knowledge-base')(api_knowledge_base)
    w.app.get('/api/knowledge-objects')(api_knowledge_objects)
    w.app.get('/api/knowledge-objects/jobs')(api_knowledge_object_jobs)
    w.app.get('/api/knowledge-objects/{entry_id}')(api_knowledge_object)
    w.app.get('/api/knowledge-objects/ocr/status')(api_ocr_status)
    w.app.get('/api/knowledge-objects/{entry_id}/preview')(api_object_preview)
    w.app.post('/api/knowledge-objects/import/preview')(api_knowledge_import_preview)
    w.app.post('/api/knowledge-objects/migration/preview')(api_knowledge_migration_preview)
    w.app.post('/api/knowledge-objects/jobs/import')(api_knowledge_import_start)
    w.app.post('/api/knowledge-objects/jobs/migration')(api_knowledge_migration_start)
    w.app.get('/api/knowledge-objects/jobs/{job_id}')(api_knowledge_object_job)
    w.app.post('/api/knowledge-objects/jobs/{job_id}/cancel')(api_knowledge_object_job_cancel)
    w.app.post('/api/knowledge-base/audit')(api_knowledge_base_audit)
    w.app.post('/api/knowledge-base/select-folder')(api_select_knowledge_base)
    w.app.post('/api/knowledge-base/connect')(api_connect_knowledge_base)
    w.app.post('/api/knowledge-base/initialize')(api_initialize_knowledge_base)
    w.app.post('/api/knowledge-base/switch')(api_switch_knowledge_base)
    w.app.get('/api/knowledge-base/switch/{operation_id}')(api_switch_knowledge_base_status)
    w.app.post('/api/knowledge-base/import-diagnostic')(api_import_diagnostic)
    w.app.post('/api/knowledge-base/build-index')(api_build_knowledge_base_index)
    w.app.get('/api/knowledge-base/index-tasks/{task_id}')(api_knowledge_base_index_task)
    w.app.post('/api/evidence-index/rebuild')(api_build_evidence_index)
    w.app.get('/api/evidence-index/tasks/{task_id}')(api_evidence_index_task)
    w.app.post('/api/evidence-index/tasks/{task_id}/cancel')(api_cancel_evidence_index_task)
    w.app.post('/api/evidence-index/benchmark')(api_benchmark_evidence_index)
    w.app.post('/api/knowledge-base/core-files')(api_save_core_files)
    w.app.get('/api/knowledge-base/startup-instruction')(api_startup_instruction)
    w.app.get('/api/knowledge-governance')(api_knowledge_governance)
    w.app.post('/api/knowledge-governance')(api_knowledge_governance_update)
    w.app.get('/api/prompt-workflow/distillation')(api_distillation_status)
    w.app.get('/api/prompt-workflow/distillation/prompt')(api_distillation_prompt)
    w.app.get('/api/prompt-workflow/startup')(api_workspace_startup_prompt)
    w.app.post('/api/prompt-workflow/startup/generate')(api_generate_workspace_startup_prompt)
    w.app.post('/api/prompt-workflow/startup/save')(api_save_workspace_startup_prompt)
    w.app.post('/api/prompt-workflow/startup/restore-default')(api_restore_workspace_startup_prompt)
    for _name, _obj in (
        ("MapProjectionRequest", MapProjectionRequest),
        ("InternalSearchRequest", InternalSearchRequest),
        ("_clamp_search_budgets", _clamp_search_budgets),
        ("KnowledgeImportPreviewRequest", KnowledgeImportPreviewRequest),
        ("KnowledgeMigrationPreviewRequest", KnowledgeMigrationPreviewRequest),
        ("KnowledgeObjectJobRequest", KnowledgeObjectJobRequest),
        ("api_overview", api_overview),
        ("files", files),
        ("document", document),
        ("document_original", document_original),
        ("api_search", api_search),
        ("api_internal_mcp_search", api_internal_mcp_search),
        ("api_search_status", api_search_status),
        ("api_message_context", api_message_context),
        ("api_context_status", api_context_status),
        ("vector_map", vector_map),
        ("generate_vector_map", generate_vector_map),
        ("similar_vectors", similar_vectors),
        ("relation_graph", relation_graph),
        ("EvidenceIndexBuildRequest", EvidenceIndexBuildRequest),
        ("KnowledgeBaseRequest", KnowledgeBaseRequest),
        ("WorkspaceSwitchRequest", WorkspaceSwitchRequest),
        ("ImportDiagnosticRequest", ImportDiagnosticRequest),
        ("CoreFilesRequest", CoreFilesRequest),
        ("GovernanceRequest", GovernanceRequest),
        ("_build_knowledge_base_recent_snapshot", _build_knowledge_base_recent_snapshot),
        ("api_knowledge_base_recent", api_knowledge_base_recent),
        ("_build_knowledge_base_snapshot", _build_knowledge_base_snapshot),
        ("api_knowledge_base", api_knowledge_base),
        ("api_knowledge_objects", api_knowledge_objects),
        ("_knowledge_job_view", _knowledge_job_view),
        ("api_knowledge_object_jobs", api_knowledge_object_jobs),
        ("api_knowledge_object", api_knowledge_object),
        ("api_ocr_status", api_ocr_status),
        ("api_object_preview", api_object_preview),
        ("api_knowledge_import_preview", api_knowledge_import_preview),
        ("api_knowledge_migration_preview", api_knowledge_migration_preview),
        ("api_knowledge_import_start", api_knowledge_import_start),
        ("api_knowledge_migration_start", api_knowledge_migration_start),
        ("api_knowledge_object_job", api_knowledge_object_job),
        ("api_knowledge_object_job_cancel", api_knowledge_object_job_cancel),
        ("api_knowledge_base_audit", api_knowledge_base_audit),
        ("api_select_knowledge_base", api_select_knowledge_base),
        ("api_connect_knowledge_base", api_connect_knowledge_base),
        ("api_initialize_knowledge_base", api_initialize_knowledge_base),
        ("api_switch_knowledge_base", api_switch_knowledge_base),
        ("api_switch_knowledge_base_status", api_switch_knowledge_base_status),
        ("api_import_diagnostic", api_import_diagnostic),
        ("api_build_knowledge_base_index", api_build_knowledge_base_index),
        ("api_knowledge_base_index_task", api_knowledge_base_index_task),
        ("api_build_evidence_index", api_build_evidence_index),
        ("api_evidence_index_task", api_evidence_index_task),
        ("api_cancel_evidence_index_task", api_cancel_evidence_index_task),
        ("api_benchmark_evidence_index", api_benchmark_evidence_index),
        ("api_save_core_files", api_save_core_files),
        ("api_startup_instruction", api_startup_instruction),
        ("api_knowledge_governance", api_knowledge_governance),
        ("api_knowledge_governance_update", api_knowledge_governance_update),
        ("api_distillation_status", api_distillation_status),
        ("api_distillation_prompt", api_distillation_prompt),
        ("api_workspace_startup_prompt", api_workspace_startup_prompt),
        ("api_generate_workspace_startup_prompt", api_generate_workspace_startup_prompt),
        ("api_save_workspace_startup_prompt", api_save_workspace_startup_prompt),
        ("api_restore_workspace_startup_prompt", api_restore_workspace_startup_prompt),
    ):
        setattr(w, _name, _obj)
