"""Butler AI assistant, models, providers, tools, folders, network and sessions routes."""
from pathlib import Path
from typing import Literal
import base64
import hashlib
import json
import re
import sqlite3
import threading
import time
from functools import wraps

from fastapi import Body, HTTPException, Query, Request
from fastapi.responses import FileResponse, JSONResponse, Response, StreamingResponse
from pydantic import BaseModel, Field, SecretStr, StrictBool, StrictInt

from ..protected_storage import ProtectedIntegrityError
from ..storage import StorageUnavailableError
from . import OwnerConfirmRequest

class ButlerQuestion(BaseModel):
    question:str=Field(default='',max_length=2097152)
    scope:str='formal'
    username:str=Field(default='',max_length=80)
    thinking:bool=Field(default=False,strict=True)
    thinking_effort:Literal['auto','off','low','medium','high']|None=None
    native_search:bool=Field(default=False,strict=True)
    output_limit:StrictInt|str='auto'
    tools_enabled:bool=Field(default=False,strict=True)
    attachments:list[str]=Field(default_factory=list,max_length=4)


class ButlerPolicyUpdate(BaseModel):
    operation:str
    decision:str


class ButlerOperationConfirmation(BaseModel):
    approved:bool=Field(strict=True)
    duration:str='request'


class ButlerFolderSelection(BaseModel):
    path:str=Field(min_length=1,max_length=2048)


class ButlerNetworkConfig(BaseModel):
    enabled:bool=Field(strict=True)
    allow_context_queries:bool=Field(default=False,strict=True)
    search_endpoint:str=''
    api_key:str|None=None


class ButlerFolderRecovery(BaseModel):
    owner_confirmed:bool=Field(default=False,strict=True)


class ButlerProviderConfig(BaseModel):
    selected:str
    base_url:str=''
    model:str=''
    dialect:str='generic'
    protocol:Literal['openai_chat','openai_responses','anthropic_messages','gemini_generate_content']|None=None
    preset:str|None=None
    effort_param:Literal['reasoning_effort']|None=None
    vision_declared:bool|None=Field(default=None,strict=True)
    native_search:bool|None=Field(default=None,strict=True)
    api_key:str|None=None
    context_tokens:StrictInt=8192
    max_output_tokens:StrictInt|None=None
    output_capacity_source:str|None=None
    thinking_mode:str|None=None
    tools:bool=Field(default=False,strict=True)
    thinking:bool=Field(default=False,strict=True)
    data_scopes:list[str]=Field(default_factory=list)


class ButlerProviderProbe(BaseModel):
    check_tools:bool=Field(default=False,strict=True)
    check_thinking:bool=Field(default=False,strict=True)


def _butler(request):
    from .. import web as w
    w._owner_read(request)
    service=getattr(w.app.state,'local_butler',None)
    if service is None:raise HTTPException(503,'管家服务尚未启动，请重启界渡')
    return service


def _butler_call(call):
    try:return call()
    except ValueError as error:raise HTTPException(400,str(error)) from error
    except PermissionError as error:raise HTTPException(403,str(error)) from error


class ButlerModelSelection(BaseModel):
    model_id:str=Field(max_length=80)
    context_tokens:StrictInt=8192


class ButlerModelImport(BaseModel):
    path:str=Field(min_length=1,max_length=2048)
    name:str=Field(default='',max_length=100)
    thinking_mode:str='unverified'
    context_tokens:StrictInt=8192


def butler_model_import(payload:ButlerModelImport,request:Request):
    from .. import web as w
    w._butler(request)
    return w._butler_call(lambda:w.app.state.butler_models.import_existing(**payload.model_dump()))


def butler_model_list(request:Request):
    from .. import web as w
    w._butler(request)
    return w._butler_call(lambda:w.app.state.butler_models.status())


class ButlerModelDownload(ButlerModelSelection):
    network_mode:str='system_proxy'
    restart_failed:bool=Field(default=False,strict=True)


def butler_model_download(payload:ButlerModelDownload,request:Request):
    from .. import web as w
    w._butler(request)
    return w._butler_call(lambda:w.app.state.butler_models.start(payload.model_id,payload.network_mode,payload.restart_failed))


def butler_model_pause(request:Request):
    from .. import web as w
    w._butler(request)
    return w.app.state.butler_models.pause()


def butler_model_cancel(request:Request):
    from .. import web as w
    w._butler(request)
    return w._butler_call(lambda:w.app.state.butler_models.cancel())


def butler_model_select(payload:ButlerModelSelection,request:Request):
    from .. import web as w
    service=w._butler(request)
    def select():
        with service.lock,service.db() as db:
            if db.execute("SELECT 1 FROM jobs WHERE state IN ('queued','running') LIMIT 1").fetchone():raise ValueError('还有问答正在运行或排队，请先停止或等候完成再切换模型')
            result=w.app.state.butler_models.activate(**payload.model_dump())
            service.providers.configure(selected='local')
            return result
    return w._butler_call(select)


def butler_provider_presets(request:Request):
    from .. import web as w
    from ..butler_protocols import provider_presets
    w._butler(request)
    return {'presets':provider_presets()}


def _with_local_effort(service,result):
    from ..butler_protocols import local_effort_capability
    if isinstance(result,dict):
        result=dict(result)
        result['local']={'effort':local_effort_capability(service.runtime.config())}
    return result


def butler_providers(request:Request):
    from .. import web as w
    service=w._butler(request)
    return w._butler_call(lambda:_with_local_effort(service,service.providers.status()))


def butler_provider_save(payload:ButlerProviderConfig,request:Request):
    from .. import web as w
    service=w._butler(request)
    data=payload.model_dump()
    fields_set=payload.model_fields_set
    # Distinguish omitted fields from explicit null/false declarations (WO-005a).
    for field_name in ('effort_param','preset'):
        if field_name not in fields_set:
            data.pop(field_name,None)
    for field_name in ('protocol','vision_declared','native_search'):
        if field_name not in fields_set or data.get(field_name) is None:
            data.pop(field_name,None)
    return w._butler_call(lambda:_with_local_effort(service,service.providers.configure(**data)))


def butler_provider_clear(request:Request):
    from .. import web as w
    service=w._butler(request)
    return w._butler_call(lambda:_with_local_effort(service,service.providers.clear_external()))


def butler_select_existing_external(request:Request):
    from .. import web as w
    service=w._butler(request)
    def select():
        with service.lock,service.db() as db:
            if db.execute("SELECT 1 FROM jobs WHERE state IN ('queued','running') LIMIT 1").fetchone():raise ValueError('请先停止或等候本轮完成，再选择模型')
            return _with_local_effort(service,service.providers.select_existing_external())
    return w._butler_call(select)


def butler_select_hermes(request:Request):
    from .. import web as w
    service=w._butler(request)
    def select():
        with service.lock,service.db() as db:
            if db.execute("SELECT 1 FROM jobs WHERE state IN ('queued','running') LIMIT 1").fetchone():raise ValueError('请先停止或等候本轮完成，再选择 Hermes')
            return _with_local_effort(service,service.providers.select_hermes())
    return w._butler_call(select)


class ButlerHermesScopes(BaseModel):
    data_scopes:list[str]=Field(default_factory=list)


def butler_hermes_scopes(payload:ButlerHermesScopes,request:Request):
    from .. import web as w
    service=w._butler(request)
    def save():
        with service.lock,service.db() as db:
            if db.execute("SELECT 1 FROM jobs WHERE state IN ('queued','running') LIMIT 1").fetchone():
                raise ValueError('请先停止或等候本轮完成，再更改 Hermes 资料范围')
            return _with_local_effort(service,service.providers.set_hermes_data_scopes(payload.data_scopes))
    return w._butler_call(save)


class ButlerNativeSearch(BaseModel):
    enabled:bool=Field(strict=True)


def butler_native_search(payload:ButlerNativeSearch,request:Request):
    from .. import web as w
    service=w._butler(request)
    return w._butler_call(lambda:_with_local_effort(service,service.providers.set_native_search(payload.enabled)))


def butler_provider_probe(payload:ButlerProviderProbe,request:Request):
    from .. import web as w
    return w._butler_call(lambda:w._butler(request).providers.probe(**payload.model_dump()))


def butler_tools(request:Request):
    from .. import web as w
    service=w._butler(request)
    return {'catalog':service.tool_registry.catalog(),'groups':service.tool_registry.permission_groups(),'permissions':service.permissions.butler_policies()}


class ButlerGroupUpdate(BaseModel):
    group:str=Field(max_length=30)
    enabled:bool=Field(strict=True)


def butler_tool_group(payload:ButlerGroupUpdate,request:Request):
    from .. import web as w
    service=w._butler(request)
    def update():
        row=next((g for g in service.tool_registry.permission_groups() if g['id']==payload.group),None)
        if row is None:raise ValueError('权限组不存在')
        return service.permissions.set_butler_group(row['operations'],payload.enabled,known_operations=service.tool_registry.tools)
    return w._butler_call(update)


class ButlerFileAccess(BaseModel):
    mode:Literal['off','workspace','computer']


def butler_file_access(payload:ButlerFileAccess,request:Request):
    from .. import web as w
    service=w._butler(request)
    return w._butler_call(lambda:service.permissions.set_file_access(payload.mode,**service.tool_registry.file_range_operations()))


def butler_file_picker(request:Request,path:str='',kind:Literal['folder','model']='folder',offset:int=0):
    from .. import web as w
    from ..file_browser import FileBrowser
    service=w._butler(request)
    if offset<0:raise HTTPException(400,'文件列表位置无效')
    return w._butler_call(lambda:FileBrowser(service.context).browse(path,kind=kind,offset=offset))


class ButlerModelList(BaseModel):
    base_url:str=Field(max_length=2048)
    api_key:str|None=Field(default=None,max_length=4096)
    protocol:Literal['openai_chat','openai_responses','anthropic_messages','gemini_generate_content']='openai_chat'


def butler_provider_models(payload:ButlerModelList,request:Request):
    from .. import web as w
    return w._butler_call(lambda:w._butler(request).providers.list_models(**payload.model_dump()))


def butler_tool_policy(payload:ButlerPolicyUpdate,request:Request):
    from .. import web as w
    service=w._butler(request)
    return w._butler_call(lambda:service.permissions.set_butler_policy(**payload.model_dump(),known_operations=service.tool_registry.tools))


def butler_tool_confirm(request_id:str,payload:ButlerOperationConfirmation,request:Request):
    from .. import web as w
    return w._butler_call(lambda:w._butler(request).permissions.confirm_butler_operation(request_id,**payload.model_dump()))


def butler_tool_revoke(sid:str,request:Request):
    from .. import web as w
    return w._butler_call(lambda:w._butler(request).permissions.revoke_butler_session(sid))


def butler_folders(request:Request):
    from .. import web as w
    return w._butler_call(lambda:w._butler(request).tool_registry.folders.list())


def butler_folder_add(payload:ButlerFolderSelection,request:Request):
    from .. import web as w
    return w._butler_call(lambda:w._butler(request).tool_registry.folders.add(payload.path))


def butler_folder_revoke(folder_id:str,request:Request):
    from .. import web as w
    return w._butler_call(lambda:w._butler(request).tool_registry.folders.revoke(folder_id))


def butler_folder_changes(request:Request):
    from .. import web as w
    return w._butler_call(lambda:w._butler(request).tool_registry.folders.changes())


def butler_folder_recover(change_id:str,payload:ButlerFolderRecovery,request:Request):
    from .. import web as w
    service=w._butler(request)
    if payload.owner_confirmed is not True:raise HTTPException(400,'请先核对变更记录并确认恢复')
    def validate():w._owner_read(request)
    return w._butler_call(lambda:service.tool_registry.folders.recover(change_id,validate=validate))


def butler_network_settings(request:Request):
    from .. import web as w
    return w._butler_call(lambda:w._butler(request).tool_registry.network.status())


def butler_network_save(payload:ButlerNetworkConfig,request:Request):
    from .. import web as w
    return w._butler_call(lambda:w._butler(request).tool_registry.network.configure(**payload.model_dump()))


def butler_network_clear(request:Request):
    from .. import web as w
    return w._butler_call(lambda:w._butler(request).tool_registry.network.clear())


def butler_status(request:Request):
    from .. import web as w
    return w._butler(request).status()


def butler_sessions(request:Request,deleted:bool=False):
    from .. import web as w
    return {'sessions':w._butler(request).sessions(deleted)}


def butler_trash(sid:str,request:Request):
    from .. import web as w
    return w._butler_call(lambda:w._butler(request).trash(sid))


def butler_restore(sid:str,request:Request):
    from .. import web as w
    return w._butler_call(lambda:w._butler(request).trash(sid,restore=True))


def butler_archive(sid:str,request:Request):
    from .. import web as w
    return w._butler_call(lambda:w._butler(request).trash(sid))


def butler_unarchive(sid:str,request:Request):
    from .. import web as w
    return w._butler_call(lambda:w._butler(request).trash(sid,restore=True))


class ButlerSessionDelete(BaseModel):
    confirmed:bool=Field(default=False,strict=True)
    expected_title:str=''


def butler_delete_session(sid:str,payload:ButlerSessionDelete,request:Request):
    from .. import web as w
    return w._butler_call(lambda:w._butler(request).delete_session(sid,**payload.model_dump()))


_SSE_LOCK = threading.Lock()
_SSE_COND = threading.Condition(_SSE_LOCK)
_SSE_GENERATION = 0
_SSE_ACTIVE = 0


def sse_generation() -> int:
    with _SSE_LOCK:
        return _SSE_GENERATION


def active_sse_count() -> int:
    with _SSE_LOCK:
        return _SSE_ACTIVE


def advance_sse_generation(butler=None) -> int:
    global _SSE_GENERATION
    with _SSE_COND:
        _SSE_GENERATION += 1
        gen = _SSE_GENERATION
        _SSE_COND.notify_all()
    if butler is not None:
        changed = getattr(butler, 'changed', None)
        if changed is not None:
            with changed:
                changed.notify_all()
    return gen


def wait_sse_drained(butler=None, timeout: float = 10.0) -> bool:
    deadline = time.monotonic() + max(0.0, float(timeout))
    while True:
        with _SSE_LOCK:
            if _SSE_ACTIVE == 0:
                return True
        if butler is not None:
            changed = getattr(butler, 'changed', None)
            if changed is not None:
                with changed:
                    changed.notify_all()
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            with _SSE_LOCK:
                return _SSE_ACTIVE == 0
        with _SSE_COND:
            if _SSE_ACTIVE == 0:
                return True
            _SSE_COND.wait(timeout=min(remaining, 0.05))


async def butler_events(request:Request,sid:str=''):
    from .. import web as w
    import asyncio
    service=w._butler(request)
    start_gen=sse_generation()
    def frame(kind,payload,seq):return f'id: {seq}\nevent: {kind}\ndata: {json.dumps(payload,ensure_ascii=False)}\n\n'
    def poll_events(after_seq):
        changed=getattr(service,'changed',None)
        lock=getattr(service,'lock',None)
        if changed is not None and isinstance(lock,type(threading.RLock())):
            with changed:
                if sse_generation()!=start_gen:
                    return None
                return service.stream_events(sid,after_seq,10)
        if sse_generation()!=start_gen:
            return None
        return service.stream_events(sid,after_seq,10)
    async def events():
        global _SSE_ACTIVE
        with _SSE_LOCK:
            if _SSE_GENERATION!=start_gen:
                stale=True
            else:
                stale=False
                _SSE_ACTIVE+=1
        if stale:
            yield frame('workspace_switching',{'message':'正在切换工作区，请稍候重连'},0)
            return
        try:
            seq,initial=service.initial_stream(sid)
            if sse_generation()!=start_gen:
                yield frame('workspace_switching',{'message':'正在切换工作区，请稍候重连'},seq)
                return
            yield frame('snapshot',initial,seq)
            while not await request.is_disconnected():
                if sse_generation()!=start_gen:
                    yield frame('workspace_switching',{'message':'正在切换工作区，请稍候重连'},seq)
                    return
                w._owner_read(request)
                rows=await asyncio.to_thread(poll_events,seq)
                if rows is None or sse_generation()!=start_gen:
                    yield frame('workspace_switching',{'message':'正在切换工作区，请稍候重连'},seq)
                    return
                w._owner_read(request)
                if not rows:yield ': keepalive\n\n';continue
                for row in rows:
                    seq=row['seq'];yield frame(row['kind'],json.loads(row['payload']),seq)
                    if row['kind']=='session_deleted' and row['session']=='*' and json.loads(row['payload'])['id']==sid:return
        except (HTTPException,ValueError):yield frame('unavailable',{'message':'对话已移除或读取身份已失效，请刷新后重试'},0)
        finally:
            with _SSE_COND:
                _SSE_ACTIVE=max(0,_SSE_ACTIVE-1)
                _SSE_COND.notify_all()
    return StreamingResponse(events(),media_type='text/event-stream',headers={'Cache-Control':'no-store','X-Accel-Buffering':'no'})


def butler_create(request:Request):
    from .. import web as w
    return w._butler(request).create_session()


def butler_conversation(sid:str,request:Request):
    from .. import web as w
    return w._butler_call(lambda:w._butler(request).conversation(sid))


def butler_attachment_drafts(sid:str,request:Request):
    from .. import web as w
    service=w._butler(request)
    w._butler_call(lambda:service.conversation(sid))
    return w._butler_call(lambda:service.attachments.drafts(sid))


async def butler_attachment_upload(sid:str,request:Request,filename:str='image'):
    from .. import web as w
    import asyncio
    service=w._butler(request)
    conversation=w._butler_call(lambda:service.conversation(sid))
    if conversation['session'].get('archived_at'):raise HTTPException(400,'此对话已归档，请恢复后再添加附件')
    if len(filename)>512:raise HTTPException(400,'文件名称过长')
    data=await request.body()
    try:
        return await asyncio.to_thread(service.attachments.save,sid,filename,data)
    except ValueError as error:
        raise HTTPException(400,str(error)) from error
    except PermissionError as error:
        raise HTTPException(403,str(error)) from error


def butler_attachment_original(sid:str,attachment_id:str,request:Request):
    from .. import web as w
    service=w._butler(request)
    w._butler_call(lambda:service.conversation(sid))
    metadata=w._butler_call(lambda:service.attachments.get(sid,attachment_id))
    path=w._butler_call(lambda:service.attachments.original(sid,attachment_id))
    is_doc=metadata.get('kind')=='document'
    return FileResponse(path,media_type='application/octet-stream' if is_doc else metadata['mime'],filename=metadata['filename'],
                        content_disposition_type='attachment' if is_doc else 'inline',
                        headers={'Cache-Control':'no-store','X-Content-Type-Options':'nosniff'})


def butler_attachment_remove(sid:str,attachment_id:str,request:Request):
    from .. import web as w
    service=w._butler(request)
    w._butler_call(lambda:service.conversation(sid))
    return w._butler_call(lambda:service.attachments.delete(sid,attachment_id))


def butler_ask(sid:str,payload:ButlerQuestion,request:Request):
    from .. import web as w
    return w._butler_call(lambda:w._butler(request).submit(sid,payload.question,payload.scope,payload.username,payload.thinking,payload.output_limit,payload.tools_enabled,attachments=payload.attachments,thinking_effort=payload.thinking_effort))


def butler_product_help(request:Request):
    from .. import web as w
    w._butler(request)
    from ..product_help import catalog
    return catalog()


def butler_answer_directly(jid:str,request:Request):
    from .. import web as w
    return w._butler_call(lambda:w._butler(request).answer_directly(jid))


def butler_translate(jid:str,request:Request):
    from .. import web as w
    return w._butler_call(lambda:w._butler(request).translate_reasoning(jid))


def butler_cancel(jid:str,request:Request):
    from .. import web as w
    return w._butler_call(lambda:w._butler(request).cancel(jid))


def butler_source(jid:str,source_id:str,request:Request,cursor:str|None=None):
    from .. import web as w
    return w._butler_call(lambda:w._butler(request).source(jid,source_id,cursor=cursor))


def butler_snapshot(jid:str,request:Request):
    from .. import web as w
    return w._butler_call(lambda:w._butler(request).saved_snapshot(jid))


def register(w):
    w.app.post('/api/butler/models/import')(butler_model_import)
    w.app.get('/api/butler/models')(butler_model_list)
    w.app.post('/api/butler/models/download')(butler_model_download)
    w.app.post('/api/butler/models/pause')(butler_model_pause)
    w.app.post('/api/butler/models/cancel')(butler_model_cancel)
    w.app.post('/api/butler/models/select')(butler_model_select)
    w.app.get('/api/butler/provider-presets')(butler_provider_presets)
    w.app.get('/api/butler/providers')(butler_providers)
    w.app.post('/api/butler/providers')(butler_provider_save)
    w.app.post('/api/butler/providers/clear')(butler_provider_clear)
    w.app.post('/api/butler/providers/select-external')(butler_select_existing_external)
    w.app.post('/api/butler/providers/select-hermes')(butler_select_hermes)
    w.app.post('/api/butler/providers/hermes-scopes')(butler_hermes_scopes)
    w.app.post('/api/butler/providers/native-search')(butler_native_search)
    w.app.post('/api/butler/providers/probe')(butler_provider_probe)
    w.app.get('/api/butler/tools')(butler_tools)
    w.app.post('/api/butler/tools/group')(butler_tool_group)
    w.app.post('/api/butler/file-access')(butler_file_access)
    w.app.get('/api/butler/file-picker')(butler_file_picker)
    w.app.post('/api/butler/providers/models')(butler_provider_models)
    w.app.post('/api/butler/tools/policy')(butler_tool_policy)
    w.app.post('/api/butler/tools/requests/{request_id}/confirm')(butler_tool_confirm)
    w.app.post('/api/butler/sessions/{sid}/revoke-tools')(butler_tool_revoke)
    w.app.get('/api/butler/folders')(butler_folders)
    w.app.post('/api/butler/folders')(butler_folder_add)
    w.app.post('/api/butler/folders/{folder_id}/revoke')(butler_folder_revoke)
    w.app.get('/api/butler/folders/changes')(butler_folder_changes)
    w.app.post('/api/butler/folders/changes/{change_id}/recover')(butler_folder_recover)
    w.app.get('/api/butler/network')(butler_network_settings)
    w.app.post('/api/butler/network')(butler_network_save)
    w.app.post('/api/butler/network/clear')(butler_network_clear)
    w.app.get('/api/butler/status')(butler_status)
    w.app.get('/api/butler/sessions')(butler_sessions)
    w.app.post('/api/butler/sessions/{sid}/trash')(butler_trash)
    w.app.post('/api/butler/sessions/{sid}/restore')(butler_restore)
    w.app.post('/api/butler/sessions/{sid}/archive')(butler_archive)
    w.app.post('/api/butler/sessions/{sid}/unarchive')(butler_unarchive)
    w.app.post('/api/butler/sessions/{sid}/delete')(butler_delete_session)
    w.app.get('/api/butler/events')(butler_events)
    w.app.post('/api/butler/sessions')(butler_create)
    w.app.get('/api/butler/sessions/{sid}')(butler_conversation)
    w.app.get('/api/butler/sessions/{sid}/attachments')(butler_attachment_drafts)
    w.app.post('/api/butler/sessions/{sid}/attachments')(butler_attachment_upload)
    w.app.get('/api/butler/sessions/{sid}/attachments/{attachment_id}')(butler_attachment_original)
    w.app.post('/api/butler/sessions/{sid}/attachments/{attachment_id}/remove')(butler_attachment_remove)
    w.app.post('/api/butler/sessions/{sid}/ask')(butler_ask)
    w.app.get('/api/butler/product-help')(butler_product_help)
    w.app.post('/api/butler/jobs/{jid}/answer-directly')(butler_answer_directly)
    w.app.post('/api/butler/jobs/{jid}/translate')(butler_translate)
    w.app.post('/api/butler/jobs/{jid}/cancel')(butler_cancel)
    w.app.get('/api/butler/jobs/{jid}/sources/{source_id}')(butler_source)
    w.app.get('/api/butler/jobs/{jid}/snapshot')(butler_snapshot)
    for _name, _obj in (
        ("ButlerQuestion", ButlerQuestion),
        ("ButlerPolicyUpdate", ButlerPolicyUpdate),
        ("ButlerOperationConfirmation", ButlerOperationConfirmation),
        ("ButlerFolderSelection", ButlerFolderSelection),
        ("ButlerNetworkConfig", ButlerNetworkConfig),
        ("ButlerFolderRecovery", ButlerFolderRecovery),
        ("ButlerProviderConfig", ButlerProviderConfig),
        ("ButlerProviderProbe", ButlerProviderProbe),
        ("_butler", _butler),
        ("_butler_call", _butler_call),
        ("ButlerModelSelection", ButlerModelSelection),
        ("ButlerModelImport", ButlerModelImport),
        ("butler_model_import", butler_model_import),
        ("butler_model_list", butler_model_list),
        ("ButlerModelDownload", ButlerModelDownload),
        ("butler_model_download", butler_model_download),
        ("butler_model_pause", butler_model_pause),
        ("butler_model_cancel", butler_model_cancel),
        ("butler_model_select", butler_model_select),
        ("butler_provider_presets", butler_provider_presets),
        ("butler_providers", butler_providers),
        ("butler_provider_save", butler_provider_save),
        ("butler_provider_clear", butler_provider_clear),
        ("butler_select_existing_external", butler_select_existing_external),
        ("butler_select_hermes", butler_select_hermes),
        ("ButlerHermesScopes", ButlerHermesScopes),
        ("butler_hermes_scopes", butler_hermes_scopes),
        ("ButlerNativeSearch", ButlerNativeSearch),
        ("butler_native_search", butler_native_search),
        ("butler_provider_probe", butler_provider_probe),
        ("butler_tools", butler_tools),
        ("ButlerGroupUpdate", ButlerGroupUpdate),
        ("butler_tool_group", butler_tool_group),
        ("ButlerFileAccess", ButlerFileAccess),
        ("butler_file_access", butler_file_access),
        ("butler_file_picker", butler_file_picker),
        ("ButlerModelList", ButlerModelList),
        ("butler_provider_models", butler_provider_models),
        ("butler_tool_policy", butler_tool_policy),
        ("butler_tool_confirm", butler_tool_confirm),
        ("butler_tool_revoke", butler_tool_revoke),
        ("butler_folders", butler_folders),
        ("butler_folder_add", butler_folder_add),
        ("butler_folder_revoke", butler_folder_revoke),
        ("butler_folder_changes", butler_folder_changes),
        ("butler_folder_recover", butler_folder_recover),
        ("butler_network_settings", butler_network_settings),
        ("butler_network_save", butler_network_save),
        ("butler_network_clear", butler_network_clear),
        ("butler_status", butler_status),
        ("butler_sessions", butler_sessions),
        ("butler_trash", butler_trash),
        ("butler_restore", butler_restore),
        ("butler_archive", butler_archive),
        ("butler_unarchive", butler_unarchive),
        ("ButlerSessionDelete", ButlerSessionDelete),
        ("butler_delete_session", butler_delete_session),
        ("butler_events", butler_events),
        ("butler_create", butler_create),
        ("butler_conversation", butler_conversation),
        ("butler_attachment_drafts", butler_attachment_drafts),
        ("butler_attachment_upload", butler_attachment_upload),
        ("butler_attachment_original", butler_attachment_original),
        ("butler_attachment_remove", butler_attachment_remove),
        ("butler_ask", butler_ask),
        ("butler_product_help", butler_product_help),
        ("butler_answer_directly", butler_answer_directly),
        ("butler_translate", butler_translate),
        ("butler_cancel", butler_cancel),
        ("butler_source", butler_source),
        ("butler_snapshot", butler_snapshot),
    ):
        setattr(w, _name, _obj)
