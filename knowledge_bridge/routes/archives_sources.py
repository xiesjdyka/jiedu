"""Session archives, local sources, local chat collectors and Codex/Hermes archive routes."""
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

class SessionStartRequest(BaseModel): session_id:str; client_id:str; source:str; memory_mode:str="readonly"; current_project:str|None=None


class SessionAppendRequest(BaseModel): message_id:str; role:str; content:str; timestamp:str; attachment_refs:list[str]=[]; token_usage:int|None=None; provenance:dict={}


class OriginalArchiveStateRequest(BaseModel):status:str


class CodexArchiveConfigRequest(BaseModel):
    policy:str|None=None
    enabled:bool|None=None
    authorize:list[str]=[]
    revoke:list[str]=[]
    exclude:list[str]=[]
    include:list[str]=[]
    owner_confirmed:bool=False


def api_original_archives(request:Request):
    from .. import web as w
    w._owner_read(request);result=w.original_archive_status(rescan=False)
    # Never scanned yet: scan once so the first visit is not an empty list.
    return w.scan_original_archives() if result.get("last_scan_at") is None else result


def api_original_archives_refresh(request:Request):
    from .. import web as w
    w._same_origin(request);w._owner(request,refresh=True);return w.scan_original_archives()


def api_original_archive_state(session_id:str,payload:OriginalArchiveStateRequest,request:Request):
    from .. import web as w
    w._same_origin(request);w._owner(request,refresh=True)
    try:return w.set_original_archive_status(session_id,payload.status)
    except ValueError as e:raise HTTPException(400,str(e))


def _build_local_sources_status_snapshot(registry, permissions, manager, ws_key: str, *, force_refresh: bool = False, min_ts: float | None = None) -> dict:
    from .. import web as w
    from ..client_visibility import hidden_client_types
    from ..source_adapters import canonical_tool_id, compute_unified_status
    result = w._cached_local_sources_raw(ws_key, force_refresh=force_refresh, min_ts=min_ts)
    enriched, _ = w._enriched_clients_snapshot_core(registry, permissions, manager, ws_key, force_refresh=force_refresh, min_ts=min_ts)
    clients_by_tool = w._best_client_by_tool(enriched)
    for src in result.get('sources') or []:
        tk = canonical_tool_id(src.get('id'))
        src.update(compute_unified_status(local_source=src, client_row=clients_by_tool.get(tk)))
    result['hidden_client_types'] = sorted(hidden_client_types(registry.context))
    return result


def api_local_sources_status(request:Request,refresh:int=0):
    from .. import web as w
    w._owner_read(request)
    registry,permissions=w._client_services(request)
    manager=w._protection_manager(request)
    ws_key=str(registry.context.root.resolve())
    force=bool(refresh)
    workers=getattr(request.app.state,'update_workers',None)
    return w._STATUS_CACHE.get_swr(
        ws_key,'local_sources_status',
        lambda: w._build_local_sources_status_snapshot(registry, permissions, manager, ws_key, force_refresh=force),
        fresh_ttl=10.0,force_refresh=force,workers=workers,
        bg_builder=lambda stale_ts: (lambda: w._build_local_sources_status_snapshot(registry, permissions, manager, ws_key, force_refresh=False, min_ts=stale_ts)),
    )


def api_local_sources_retry(source_id: str, request: Request, payload: dict | None = Body(default=None)):
    from .. import web as w
    w._same_origin(request); w._owner(request, refresh=True)
    registry, permissions = w._client_services(request)
    manager = w._protection_manager(request)
    ws_key = str(registry.context.root.resolve())
    sid = str(source_id or "").strip().casefold()

    def _fresh_source(target_id: str):
        w._invalidate_status_caches()
        snap = w._build_local_sources_status_snapshot(registry, permissions, manager, ws_key, force_refresh=True)
        for item in snap.get("sources") or []:
            if str(item.get("id") or "").casefold() == target_id:
                return item
        return None

    try:
        if sid == "hermes":
            from ..hermes_session_adapter import summary_status as hermes_summary, sync_once as hermes_sync_once
            cur = hermes_summary()
            if cur.get("paused") or cur.get("status") == "paused":
                return {"ok": False, "supported": True, "source_id": sid, "reason": "paused",
                        "message": "Hermes 采集已暂停，请先恢复后再重试", "source": _fresh_source(sid)}
            result = hermes_sync_once()
            source_view = _fresh_source(sid)
            if result.get("status") == "paused":
                return {"ok": False, "supported": True, "source_id": sid, "reason": "paused",
                        "message": "Hermes 采集或全局原始归档已暂停", "source": source_view}
            ok = result.get("status") != "error" and not result.get("last_error")
            return {"ok": ok, "supported": True, "source_id": sid,
                    "reason": "retried" if ok else "sync_error",
                    "error": result.get("last_error"),
                    "source": source_view}
        if sid == "codex":
            from ..codex_source_adapter import CodexSourceAdapter
            adapter = CodexSourceAdapter()
            if not adapter.status().get("enabled"):
                return {"ok": False, "supported": True, "source_id": sid, "reason": "not_enabled",
                        "message": "Codex 采集未启用或已暂停", "source": _fresh_source(sid)}
            adapter.sync(manual=True)
            source_view = _fresh_source(sid)
            err = (source_view or {}).get("last_error")
            return {"ok": not bool(err), "supported": True, "source_id": sid,
                    "reason": "retried" if not err else "sync_error",
                    "error": err, "source": source_view}
        if sid in {"dsh", "claude", "cursor", "antigravity", "workbuddy", "opencode", "zcode", "kimi"}:
            collector = w._local_chat_collector(sid)
            cur = collector.status()
            if not cur.get("enabled"):
                return {"ok": False, "supported": True, "source_id": sid, "reason": "not_enabled",
                        "message": f"{sid} 采集未启用或已暂停", "source": _fresh_source(sid)}
            collector.sync()
            source_view = _fresh_source(sid)
            err = (source_view or {}).get("last_error")
            return {"ok": not bool(err), "supported": True, "source_id": sid,
                    "reason": "retried" if not err else "sync_error",
                    "error": err, "source": source_view}
        return {"ok": False, "supported": False, "source_id": sid, "reason": "unsupported_retry",
                "message": "该来源暂不支持手动触发同步重试", "source": _fresh_source(sid)}
    except (OSError, ValueError, sqlite3.Error, PermissionError) as exc:
        return {"ok": False, "supported": True, "source_id": sid, "reason": "sync_failed",
                "error": str(exc), "source": _fresh_source(sid)}


def _local_chat_collector(source: str, profile_id: str | None = None):
    if source in {"antigravity", "workbuddy", "opencode", "zcode", "kimi"}:
        from ..four_local_collectors import LocalCompletedCollector
        return LocalCompletedCollector(source)
    if source == "cursor":
        from ..cursor_source_adapter import CursorSourceAdapter
        return CursorSourceAdapter()
    if source == "dsh":
        from ..dsh_source_adapter import DSHSourceAdapter
        return DSHSourceAdapter()
    if source == "claude":
        from ..claude_source_adapter import ClaudeSourceAdapter
        return ClaudeSourceAdapter(profile_id=profile_id)
    raise HTTPException(404, "未知本机聊天来源")


class LocalChatCollectorConfig(BaseModel):
    policy: Literal["paused", "all", "selected"]
    selected_session_ids: list[str] = Field(default_factory=list)
    profile_id: str | None = None
    owner_confirmed: bool = Field(default=False, strict=True)


def api_local_chat_collector_status(source: str, request: Request):
    from .. import web as w
    w._owner_read(request)
    from ..source_adapters import classify_collector_issue
    try:
        result = w._local_chat_collector(source).status()
        if isinstance(result, dict):
            result = {**result, "issue_severity": classify_collector_issue(result)}
        return result
    except (OSError, ValueError) as exc:
        raise HTTPException(409, str(exc)) from exc


def api_local_chat_collector_discover(source: str, request: Request, profile_id: str | None = None):
    from .. import web as w
    w._owner_read(request)
    try:
        adapter = w._local_chat_collector(source, profile_id)
        result = adapter.discover()
        return result if isinstance(result, dict) else {"sessions": result}
    except (OSError, ValueError) as exc:
        raise HTTPException(409, str(exc)) from exc


def api_local_chat_conversations(source: str, request: Request):
    from .. import web as w
    w._owner_read(request)
    from ..visible_conversations import list_conversations
    try:return list_conversations(source)
    except ValueError as exc:raise HTTPException(404, str(exc)) from exc


def api_local_chat_conversation(source: str, session_id: str, request: Request):
    from .. import web as w
    w._owner_read(request)
    from ..visible_conversations import conversation
    try:return conversation(source, session_id)
    except ValueError as exc:raise HTTPException(404, str(exc)) from exc


def api_local_chat_collector_configure(source: str, payload: LocalChatCollectorConfig, request: Request):
    from .. import web as w
    w._same_origin(request); w._owner(request, refresh=True)
    try:
        return w._local_chat_collector(source, payload.profile_id).configure(
            payload.policy, payload.selected_session_ids, owner_confirmed=payload.owner_confirmed)
    except PermissionError as exc:
        raise HTTPException(403, str(exc)) from exc
    except (OSError, ValueError) as exc:
        raise HTTPException(409, str(exc)) from exc


def api_local_chat_collector_sync(source: str, payload: OwnerConfirmRequest, request: Request):
    from .. import web as w
    w._same_origin(request); w._owner(request, refresh=True)
    if not payload.owner_confirmed:
        raise HTTPException(403, "立即同步需要 Owner 确认")
    try:
        return w._local_chat_collector(source).sync()
    except (OSError, ValueError) as exc:
        raise HTTPException(409, str(exc)) from exc


def api_codex_archive_status():
    from ..codex_source_adapter import CodexSourceAdapter
    try:return CodexSourceAdapter().status()
    except Exception as e:return {"adapter":"codex","enabled":False,"status":"error","last_error":str(e)}


def api_codex_archive_summary(request:Request):
    from .. import web as w
    w._owner_read(request)
    from ..codex_source_adapter import status_summary
    return status_summary()


def api_codex_archive_issues(request:Request, offset:int=0, limit:int=30):
    from .. import web as w
    w._owner_read(request)
    from ..codex_source_adapter import status_issues
    return status_issues(offset=offset,limit=limit)


def api_codex_archive_configure(request:CodexArchiveConfigRequest):
    from ..codex_source_adapter import CodexSourceAdapter
    try:return CodexSourceAdapter().configure(policy=request.policy,enabled=request.enabled,
                                               authorize=request.authorize,revoke=request.revoke,
                                               exclude=request.exclude,include=request.include,
                                               owner_confirmed=request.owner_confirmed)
    except PermissionError as e:raise HTTPException(403,str(e))
    except ValueError as e:raise HTTPException(400,str(e))


def api_codex_archive_sync(request:OwnerConfirmRequest):
    if not request.owner_confirmed:raise HTTPException(403,"立即同步需要 Owner 确认")
    from ..codex_source_adapter import CodexSourceAdapter
    try:return CodexSourceAdapter().sync(manual=True)
    except Exception as e:raise HTTPException(500,str(e))


def api_sessions(request:Request,client_id:str|None=None):
    from .. import web as w
    w._owner_read(request)
    rows=w.list_sessions(client_id)
    if client_id=="hermes":rows=[row for row in rows if row.get("user_message_count",0)+row.get("assistant_message_count",0)>0]
    # Build every row from the one snapshot list_sessions read: re-reading the state
    # per session is N² file reads and fails when a session disappears in between.
    return [w.session_view(row)|{"reminder":w.reminder_state(row)} for row in rows]


def api_session_archives(request:Request,offset:int=0,limit:int=50,client:str|None=None,status:str|None=None,query:str|None=None,refresh:int=0):
    from .. import web as w
    w._owner_read(request)
    if str(query or "").strip():
        return w.list_archive_summaries(offset,limit,client,status,query)
    ws_key=str(w.active_workspace().root.resolve())
    workers=getattr(request.app.state,'update_workers',None)
    items=w._STATUS_CACHE.get_swr(
        ws_key,'session_archives_all',w.list_all_archive_summaries,
        fresh_ttl=10.0,force_refresh=bool(refresh),workers=workers,
    )
    return w.filter_archive_summaries(items,offset=offset,limit=limit,client=client,status=status,query=None)


class HermesHistoryRequest(BaseModel):
    action:str
    owner_confirmed:bool=Field(default=False,strict=True)


def api_hermes_history(payload:HermesHistoryRequest,request:Request):
    from .. import web as w
    w._owner_read(request)
    from ..hermes_session_adapter import history_control
    try:return history_control(payload.action,owner_confirmed=payload.owner_confirmed)
    except PermissionError as error:raise HTTPException(403,str(error))
    except ValueError as error:raise HTTPException(400,str(error))


def api_session_archives_status(request:Request,summary:bool=False):
    from .. import web as w
    w._owner_read(request)
    if summary:
        from ..hermes_session_adapter import summary_status
        return {'adapter':summary_status(),'archive_enabled':w.owner_capabilities()['raw_archive']['enabled']}
    page=w.list_archive_summaries(0,1);rows=page["items"];latest=rows[0] if rows else None
    return {"adapter":w.hermes_adapter_status(),"archive_enabled":w.owner_capabilities()["raw_archive"]["enabled"],"current_session":latest.get("session_id") if latest else None,"recent_archive":latest.get("updated_at") if latest else None,"message_count":latest.get("message_count",0) if latest else 0,"attachment_count":latest.get("attachment_count",0) if latest else 0,"archive_path":latest.get("archive_path") if latest else None,"completeness":latest.get("completeness") if latest else "暂无数据"}


def api_session_archive(session_id:str,request:Request,before:int|None=None,limit:int=20,include_attachments:bool=False):
    from .. import web as w
    w._owner_read(request)
    try:return w.materialize_page(session_id,before,limit,include_attachments)
    except ValueError as e:raise HTTPException(404,str(e))


def api_session_attachment(session_id:str,filename:str,request:Request):
    from .. import web as w
    w._owner_read(request)
    try:item=w.materialize(session_id)
    except ValueError as e:raise HTTPException(404,str(e))
    archive_root=Path(item["archive_path"])
    root=archive_root/"02_附件"
    if not root.is_dir():root=archive_root/"attachments"
    if not root.is_dir():root=archive_root/"01_图片附件"
    root=root.resolve();path=(root/Path(filename).name).resolve()
    if path.parent!=root or not path.is_file():raise HTTPException(404,"附件不存在")
    return FileResponse(path,filename=path.name)


def api_session_start(request:SessionStartRequest):
    from .. import web as w
    try:return w.session_start(**request.model_dump())
    except ValueError as e:raise HTTPException(400,str(e))


def api_session_append(session_id:str,request:SessionAppendRequest):
    from .. import web as w
    try:return w.session_append(session_id=session_id,**request.model_dump())
    except PermissionError as e:raise HTTPException(403,str(e))
    except ValueError as e:raise HTTPException(400,str(e))


def api_session_status(session_id:str,request:Request):
    from .. import web as w
    w._owner_read(request)
    try:
        item=w.session_status(session_id);return item|{"reminder":w.reminder_state(item)}
    except ValueError as e:raise HTTPException(404,str(e))


def api_session_end(session_id:str):
    from .. import web as w
    try:return w.session_end(session_id)
    except ValueError as e:raise HTTPException(404,str(e))


def api_session_refresh(session_id:str):
    from .. import web as w
    settings=w.load_settings();formal_enabled=settings["weight_boost"].get("formal_core_enabled",False)
    if not formal_enabled:return {"executed":False,"status":"formal_core_pending","message":"桥梁权重提升机制已经就绪，但当前还没有Owner确认的正式核心前置背景，因此本次不会向真实AI会话注入内容。"}
    try:
        core=w.current_core();result=w.refresh_memory_context(session_id,False)
        return result|{"core_version":core["version"],"core_available":True,"delivery":"等待该AI下一次读取Core","message":"正式Core已就绪；当前客户端不支持Bridge主动注入，已记录为等待下次读取。"}
    except ValueError as e:raise HTTPException(404,str(e))


def register(w):
    w.app.get('/api/original-archives')(api_original_archives)
    w.app.post('/api/original-archives/refresh')(api_original_archives_refresh)
    w.app.post('/api/original-archives/{session_id}/state')(api_original_archive_state)
    w.app.get('/api/local-sources/status')(api_local_sources_status)
    w.app.post('/api/local-sources/{source_id}/retry')(api_local_sources_retry)
    w.app.get('/api/local-chat-collectors/{source}/status')(api_local_chat_collector_status)
    w.app.get('/api/local-chat-collectors/{source}/discover')(api_local_chat_collector_discover)
    w.app.get('/api/local-chat-collectors/{source}/conversations')(api_local_chat_conversations)
    w.app.get('/api/local-chat-collectors/{source}/conversations/{session_id}')(api_local_chat_conversation)
    w.app.post('/api/local-chat-collectors/{source}/configure')(api_local_chat_collector_configure)
    w.app.post('/api/local-chat-collectors/{source}/sync')(api_local_chat_collector_sync)
    w.app.get('/api/codex-archive/status')(api_codex_archive_status)
    w.app.get('/api/codex-archive/summary')(api_codex_archive_summary)
    w.app.get('/api/codex-archive/issues')(api_codex_archive_issues)
    w.app.post('/api/codex-archive/configure')(api_codex_archive_configure)
    w.app.post('/api/codex-archive/sync')(api_codex_archive_sync)
    w.app.get('/api/sessions')(api_sessions)
    w.app.get('/api/session-archives')(api_session_archives)
    w.app.post('/api/hermes-archive/history')(api_hermes_history)
    w.app.get('/api/session-archives/status')(api_session_archives_status)
    w.app.get('/api/session-archives/{session_id:path}')(api_session_archive)
    w.app.get('/api/session-attachment/{session_id:path}/{filename}')(api_session_attachment)
    w.app.post('/api/sessions/start')(api_session_start)
    w.app.post('/api/sessions/{session_id}/append')(api_session_append)
    w.app.get('/api/sessions/{session_id}')(api_session_status)
    w.app.post('/api/sessions/{session_id}/end')(api_session_end)
    w.app.post('/api/sessions/{session_id}/refresh')(api_session_refresh)
    for _name, _obj in (
        ("SessionStartRequest", SessionStartRequest),
        ("SessionAppendRequest", SessionAppendRequest),
        ("OriginalArchiveStateRequest", OriginalArchiveStateRequest),
        ("CodexArchiveConfigRequest", CodexArchiveConfigRequest),
        ("api_original_archives", api_original_archives),
        ("api_original_archives_refresh", api_original_archives_refresh),
        ("api_original_archive_state", api_original_archive_state),
        ("_build_local_sources_status_snapshot", _build_local_sources_status_snapshot),
        ("api_local_sources_status", api_local_sources_status),
        ("api_local_sources_retry", api_local_sources_retry),
        ("_local_chat_collector", _local_chat_collector),
        ("LocalChatCollectorConfig", LocalChatCollectorConfig),
        ("api_local_chat_collector_status", api_local_chat_collector_status),
        ("api_local_chat_collector_discover", api_local_chat_collector_discover),
        ("api_local_chat_conversations", api_local_chat_conversations),
        ("api_local_chat_conversation", api_local_chat_conversation),
        ("api_local_chat_collector_configure", api_local_chat_collector_configure),
        ("api_local_chat_collector_sync", api_local_chat_collector_sync),
        ("api_codex_archive_status", api_codex_archive_status),
        ("api_codex_archive_summary", api_codex_archive_summary),
        ("api_codex_archive_issues", api_codex_archive_issues),
        ("api_codex_archive_configure", api_codex_archive_configure),
        ("api_codex_archive_sync", api_codex_archive_sync),
        ("api_sessions", api_sessions),
        ("api_session_archives", api_session_archives),
        ("HermesHistoryRequest", HermesHistoryRequest),
        ("api_hermes_history", api_hermes_history),
        ("api_session_archives_status", api_session_archives_status),
        ("api_session_archive", api_session_archive),
        ("api_session_attachment", api_session_attachment),
        ("api_session_start", api_session_start),
        ("api_session_append", api_session_append),
        ("api_session_status", api_session_status),
        ("api_session_end", api_session_end),
        ("api_session_refresh", api_session_refresh),
    ):
        setattr(w, _name, _obj)
