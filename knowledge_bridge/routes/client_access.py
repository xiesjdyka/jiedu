"""Client access, pairing, handoff, policies, local AI and bridge routes."""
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

from ..client_access import ClientOperation, KnowledgeScope
from ..protected_storage import ProtectedIntegrityError
from ..storage import StorageUnavailableError
from . import OwnerConfirmRequest

class ClientPairRequest(BaseModel):
    claimed_id:str=Field(min_length=2,max_length=64)
    display_name:str=Field(min_length=1,max_length=120)
    client_type:str=Field(default="local_agent",max_length=80)
    transport:str=Field(default="stdio",max_length=32)
    read_policies:dict[str,str]|None=None
    product_family:str|None=Field(default=None,max_length=80)


class ClientHandoffRequest(BaseModel):
    token:str=Field(min_length=32,max_length=128)
    workspace_id:str=Field(min_length=1,max_length=128)


class ClientPolicyRequest(BaseModel):
    scope:str;operation:str;decision:str;selector:dict|None=None


class ClientApprovalRequest(BaseModel):
    approval_id:str=Field(min_length=64,max_length=64)


class ProtectedClientReadRequest(BaseModel):
    object_id:str=Field(min_length=1,max_length=2048)
    approval_token:str|None=Field(default=None,max_length=1024)


_ORDINARY_READ_OPERATIONS=(
    (KnowledgeScope.FORMAL,ClientOperation.SEARCH),(KnowledgeScope.FORMAL,ClientOperation.READ),
    (KnowledgeScope.FORMAL,ClientOperation.CONTEXT),(KnowledgeScope.EVIDENCE,ClientOperation.SEARCH),
    (KnowledgeScope.EVIDENCE,ClientOperation.READ),(KnowledgeScope.INBOX,ClientOperation.SEARCH),
    (KnowledgeScope.INBOX,ClientOperation.READ),(KnowledgeScope.INBOX,ClientOperation.CONTEXT),
    (KnowledgeScope.WORKSPACE,ClientOperation.SEARCH),(KnowledgeScope.WORKSPACE,ClientOperation.READ),
    (KnowledgeScope.WORKSPACE,ClientOperation.CONTEXT),
)


def _client_ordinary_read_policy(internal_id,policies,permissions):
    from .. import web as w
    decisions=[permissions._policy(internal_id,scope,operation,None) for scope,operation in w._ORDINARY_READ_OPERATIONS]
    read_keys={(scope.value,operation.value) for scope,operation in w._ORDINARY_READ_OPERATIONS}
    exact=[row for row in policies if (row.get('scope'),row.get('operation')) in read_keys and row.get('selector')]
    effective=decisions+[w.PolicyDecision(row['decision']) for row in exact]
    state=('allow' if effective and all(value==w.PolicyDecision.ALLOW for value in effective) else
           'deny' if all(value==w.PolicyDecision.DENY for value in effective) else 'partial')
    return {'state':state,'allow_count':sum(value==w.PolicyDecision.ALLOW for value in decisions),
            'total_count':len(decisions),'exact_rule_count':len(exact)}


def _cursor_configuration_detail(row):
    from .. import web as w
    if row.get('client_type') not in {'cursor','antigravity'}:return {'present':None,'modified_at':None}
    from ..client_config import ADAPTERS, NAME
    path=ADAPTERS[row['client_type']].path
    try:
        file_stat=path.stat()
    except FileNotFoundError:return {'present':False,'modified_at':None}
    except OSError:return {'present':None,'modified_at':None}
    try:
        data=json.loads(path.read_text('utf-8'))
    except FileNotFoundError:return {'present':False,'modified_at':None}
    except OSError:return {'present':None,'modified_at':None}
    except ValueError:data=None
    servers=data.get('mcpServers') if isinstance(data,dict) else None
    present=(not isinstance(data,dict) or
             (servers is not None and not isinstance(servers,dict)) or
             (isinstance(servers,dict) and NAME in servers))
    try:
        modified=w.datetime.fromtimestamp(file_stat.st_mtime,w.timezone.utc).isoformat() if present else None
        return {'present':present,'modified_at':modified}
    except (OverflowError,ValueError):return {'present':None,'modified_at':None}


def _client_status_priority(row: dict) -> tuple:
    order = {
        "read_verified": 5,
        "authenticated": 4,
        "paired_not_seen": 3,
        "pending": 2,
        "pairing": 2,
        "awaiting_configuration": 2,
        "configuration_failed": 2,
        "revoked": 1,
    }
    status = str(row.get("status") or "")
    status_score = order.get(status, 0)
    cfg_ok = 1 if row.get("configuration_current") is True else 0
    active_valid = 1 if (status in {"read_verified", "authenticated"} and cfg_ok) else 0
    ts = str(row.get("last_used_at") or row.get("verified_at") or row.get("created_at") or "")
    return (active_valid, status_score, cfg_ok, ts)


def _cached_local_sources_raw(ws_key: str, *, force_refresh: bool = False, min_ts: float | None = None) -> dict:
    from .. import web as w
    from ..local_source_status import status as local_sources_raw
    return w._STATUS_CACHE.get_or_compute(
        ws_key, "local_sources_raw", local_sources_raw,
        ttl=4.0, force_refresh=force_refresh, min_ts=min_ts,
    )


def _enriched_clients_snapshot_core(registry, permissions, manager, ws_key: str, *, force_refresh: bool = False, min_ts: float | None = None) -> tuple[list[dict], dict]:
    from .. import web as w
    from ..source_connections import SourceConnections
    from ..source_adapters import (matrix as source_adapter_matrix, for_client as source_adapter_for_client,
                                  connection_status as source_connection_status)
    from ..client_installation import state as installation_state

    def _build():
        adapter_matrix = source_adapter_matrix()
        registered = []
        session_id = getattr(manager, "protection_session_id", None) if manager is not None else None
        for row in registry.list_clients():
            configuration_evidence = w._client_configuration_evidence(row, registry)
            configuration_current = configuration_evidence['current']
            installation = installation_state(row.get('client_type'))
            configuration_detail = w._cursor_configuration_detail(row)
            archive_status = SourceConnections(registry.context).status(row['internal_id'])
            client_adapter = source_adapter_for_client(row.get("client_type"), adapter_matrix)
            if client_adapter.get("adapter_id") == "generic_mcp_push" and archive_status.get("bound"):
                client_adapter = source_adapter_for_client(archive_status.get("source_key"), adapter_matrix)
            client_policies = permissions.policies(row["internal_id"])
            client_adapter = client_adapter | {"connection": source_connection_status(row, archive_status, client_policies, client_adapter)}
            if row.get('client_type') in {'antigravity', 'claude'}:
                row = dict(row, connection_read_verified=configuration_current is True and
                           w._client_read_verification_current(row, client_policies, permissions, True, configuration_detail['modified_at'], recent=False))
            entry = row | {"archive": archive_status, "policies": client_policies,
                "read_verification_current": w._client_read_verification_current(row, client_policies, permissions, configuration_current, configuration_detail['modified_at']),
                "configuration_current": configuration_current,
                "installation_state": installation,
                "configuration_present": configuration_detail['present'] if row.get('client_type') == 'cursor' else configuration_evidence['present'],
                "configuration_state": configuration_evidence['state'],
                "ordinary_read_policy": w._client_ordinary_read_policy(row['internal_id'], client_policies, permissions),
                "source_adapter": client_adapter,
                'session_read_scopes': permissions.session_read_scopes(row['internal_id'], session_id) if row['status'] != 'revoked' else []}
            registered.append(entry)
        return {"registered": registered, "adapter_matrix": adapter_matrix}

    snap = w._STATUS_CACHE.get_or_compute(
        ws_key, "enriched_clients", _build,
        ttl=4.0, force_refresh=force_refresh, min_ts=min_ts,
    )
    return snap["registered"], snap["adapter_matrix"]


def _enriched_clients_snapshot(request: Request, registry, permissions, ws_key: str, *, force_refresh: bool = False, min_ts: float | None = None) -> tuple[list[dict], dict]:
    from .. import web as w
    manager = w._protection_manager(request)
    return w._enriched_clients_snapshot_core(registry, permissions, manager, ws_key, force_refresh=force_refresh, min_ts=min_ts)


def _best_client_by_tool(enriched_rows: list[dict]) -> dict[str, dict]:
    from .. import web as w
    from ..source_adapters import canonical_tool_id, _CUSTOM_CLIENT_TYPES
    best: dict[str, dict] = {}
    for row in enriched_rows:
        ctype = str(row.get("client_type") or "").strip().casefold()
        if ctype in _CUSTOM_CLIENT_TYPES:
            continue
        tk = canonical_tool_id(row.get("client_type") or row.get("claimed_id"))
        prev = best.get(tk)
        if prev is None or w._client_status_priority(row) > w._client_status_priority(prev):
            best[tk] = row
    return best


def _build_client_access_status_snapshot(registry, permissions, manager, pairings, ws_key: str, *, force_refresh: bool = False, min_ts: float | None = None) -> dict:
    from .. import web as w
    from ..client_visibility import hidden_client_types
    from ..claude_source_adapter import profile_paths as claude_profile_paths
    from ..doubao_session_adapter import status as doubao_adapter_status
    from ..source_adapters import (generator_status, legacy_client_view,
                                  canonical_tool_id, compute_unified_status, _CUSTOM_CLIENT_TYPES)
    registered, adapter_matrix = w._enriched_clients_snapshot_core(
        registry, permissions, manager, ws_key, force_refresh=force_refresh, min_ts=min_ts,
    )
    try:
        local_map = {canonical_tool_id(s.get('id')): s for s in (w._cached_local_sources_raw(ws_key, force_refresh=force_refresh, min_ts=min_ts).get('sources') or [])}
    except Exception:
        local_map = {}
    best_by_tool = w._best_client_by_tool(registered)
    for entry in registered:
        ctype = str(entry.get('client_type') or '').strip().casefold()
        if ctype in _CUSTOM_CLIENT_TYPES:
            entry.update(compute_unified_status(local_source=None, client_row=entry))
        else:
            tool_key = canonical_tool_id(entry.get('client_type') or entry.get('claimed_id'))
            representative = best_by_tool.get(tool_key, entry)
            entry.update(compute_unified_status(local_source=local_map.get(tool_key), client_row=representative))
    legacy = []; local_collectors = []
    for row in w.client_status().get("clients", []):
        if row.get("id") in {item.get("claimed_id") for item in registered}: continue
        if row.get("id") == "hermes" and row.get("session_adapter"):
            local_collectors.append({"display_name": "Hermes", "status": row["session_adapter"].get("status", "已保留"), "archive_preserved": True})
        if row.get('configured') or row.get('connected'):
            legacy.append(legacy_client_view(row, adapter_matrix))
    doubao_status = doubao_adapter_status()
    if doubao_status.get('source_found'):
        local_collectors.append({"display_name": "豆包工作版", "status": doubao_status.get("status"),
                                 "archive_preserved": True, "details": doubao_status})
    return {"workspace_id": registry.context.workspace_id, "registered": registered, "legacy": legacy, "local_collectors": local_collectors,
            "hidden_client_types": sorted(hidden_client_types(registry.context)),
            "default_policies": permissions.default_policies(),
            "adapter_matrix": adapter_matrix, "adapter_generator": generator_status(),
            "pairing_presets": pairings.presets(),
            "claude_profiles": [{"id": key, "label": label} for key, (label, database, _) in claude_profile_paths().items() if database.parent.parent.is_dir()],
            "pending_confirmations": len(permissions.pending()),
            "confirmed_waiting_consumption": len(permissions.confirmed()),
            "public_boundary": "公开文件权限只约束经界渡的访问，不能阻止同权限程序直接读取普通文件。",
            "protected_default": "deny"}


def api_client_access_status(request:Request,refresh:int=0):
    from .. import web as w
    registry,permissions=w._client_services(request)
    manager=w._protection_manager(request)
    pairings=w._pairing_service(request)
    ws_key=str(registry.context.root.resolve())
    force=bool(refresh)
    workers=getattr(request.app.state,'update_workers',None)
    return w._STATUS_CACHE.get_swr(
        ws_key, 'client_access_status',
        lambda: w._build_client_access_status_snapshot(registry, permissions, manager, pairings, ws_key, force_refresh=force),
        fresh_ttl=10.0, force_refresh=force, workers=workers,
        bg_builder=lambda stale_ts: (lambda: w._build_client_access_status_snapshot(registry, permissions, manager, pairings, ws_key, force_refresh=False, min_ts=stale_ts)),
    )


class ClientVisibilityRequest(BaseModel):
    client_type: Literal['kimi']
    hidden: bool = Field(strict=True)


def api_client_visibility(request:Request):
    from .. import web as w
    w._owner_read(request)
    from ..client_visibility import hidden_client_types
    registry,_=w._client_services(request)
    return {'workspace_id':registry.context.workspace_id,
            'hidden_client_types':sorted(hidden_client_types(registry.context))}


def api_client_visibility_update(request:Request,payload:ClientVisibilityRequest):
    from .. import web as w
    w._same_origin(request);w._owner(request,refresh=True)
    from ..client_visibility import set_client_hidden
    registry,_=w._client_services(request)
    try:return set_client_hidden(registry.context,payload.client_type,payload.hidden)
    except ValueError as exc:raise HTTPException(400,str(exc)) from exc


def api_client_access_create(request:Request,payload:ClientPairRequest):
    from .. import web as w
    w._same_origin(request);w._owner(request,refresh=True)
    try:return w._pairing_service(request).begin(
        payload.claimed_id,payload.display_name,payload.client_type,payload.transport,payload.read_policies,payload.product_family)
    except ValueError as exc:raise HTTPException(400,str(exc))


class QuickConnectRequest(BaseModel):
    profile_id: str | None = None
    internal_id: str | None = None


def api_client_quick_connect(client_type:str,request:Request,payload:QuickConnectRequest | None = None):
    from .. import web as w
    w._same_origin(request);w._owner(request,refresh=True)
    try:return w._pairing_service(request).quick_connect(client_type,payload.profile_id if payload else None,internal_id=payload.internal_id if payload else None)
    except (ValueError,OSError) as exc:raise HTTPException(409,str(exc))


def api_claude_extension_download(request:Request,internal_id:str|None=None):
    from .. import web as w
    w._same_origin(request);w._owner(request,refresh=True)
    from ..claude_extension import delivery_path, inspect_bundle, read_bundle
    registry=w._pairing_service(request).registry
    clients=[row for row in registry.list_clients() if row.get('client_type')=='claude' and row.get('status')!='revoked'
             and (internal_id is None or row['internal_id']==internal_id)]
    if not clients:raise HTTPException(404,'未找到可交付的 Claude 身份')
    try:
        data=read_bundle(delivery_path(clients[0]['internal_id'])) if len(clients)==1 else read_bundle()
    except (OSError, ValueError) as exc:
        raise HTTPException(409, 'Claude 扩展包无法读取，请重新准备') from exc
    if data is None:raise HTTPException(404,'Claude 扩展包尚未准备')
    row=inspect_bundle(data=data)
    if not row:raise HTTPException(409,'Claude 扩展包入口无法核验，请重新准备并下载')
    if not any(client['claimed_id']==row['client_id'] and
               registry.configured_secret_matches(client['internal_id'],row['secret']) for client in clients):
        raise HTTPException(409,'Claude 扩展包身份无法核对')
    return Response(data,media_type='application/octet-stream',
                    headers={'Content-Disposition':'attachment; filename="jiedu-claude.mcpb"',
                             'Cache-Control':'no-store','X-Content-Type-Options':'nosniff'})


def api_client_handoff_issue(client_type:str,request:Request):
    from .. import web as w
    w._same_origin(request);w._owner(request,refresh=True)
    from ..package_layout import python_executable
    import sys
    try:result=w._pairing_service(request).issue_handoff(client_type)
    except ValueError as exc:raise HTTPException(400,str(exc))
    executable=python_executable(w.ROOT)
    return result|{'python_executable':str(executable if executable.is_file() else Path(sys.executable).resolve()),
                   'program_root':str(w.ROOT),'console_pid':w.os.getpid()}


def api_client_handoff_redeem(client_type:str,request:Request,payload:ClientHandoffRequest):
    from .. import web as w
    w._same_origin(request)
    if request.headers.get('forwarded') or request.headers.get('x-forwarded-for'):
        raise HTTPException(403,'只接受本机直接连接')
    from ..windows_trust import verify_current_user_peer
    try:verify_current_user_peer(request.scope.get('client'),request.scope.get('server'))
    except OSError:raise HTTPException(403,'本机 Windows 身份未通过核验')
    try:return w._pairing_service(request).redeem_handoff(payload.token,client_type,payload.workspace_id)
    except (ValueError,OSError) as exc:raise HTTPException(409,str(exc))


def api_client_pairing_commit(pairing_id:str,request:Request):
    from .. import web as w
    w._same_origin(request);w._owner(request,refresh=True)
    try:return w._pairing_service(request).commit(pairing_id)
    except (ValueError,OSError) as exc:raise HTTPException(409,str(exc))


def api_client_pairing_cancel(pairing_id:str,request:Request):
    from .. import web as w
    w._same_origin(request);w._owner(request,refresh=True)
    return w._pairing_service(request).cancel(pairing_id)


def api_generic_client_config(internal_id:str,request:Request):
    from .. import web as w
    w._owner_read(request);registry,_=w._client_services(request)
    row=next((x for x in registry.list_clients() if x['internal_id']==internal_id and x['status']!='revoked'),None)
    if not row:raise HTTPException(404,'客户端不存在或已撤销')
    from ..client_config import generic_stdio_config
    from ..workspace import local_path
    return {'client':row,'delivery':generic_stdio_config(row['claimed_id'],registry.context.root,local_path()),'secret_available':False}


def api_generic_client_configured(internal_id:str,request:Request):
    from .. import web as w
    w._same_origin(request);w._owner(request,refresh=True);registry,_=w._client_services(request)
    try:return registry.acknowledge_configuration(internal_id)
    except ValueError as exc:raise HTTPException(400,str(exc))


def api_bind_archive_source(internal_id:str,request:Request,payload:dict):
    from .. import web as w
    from ..source_connections import SourceConnections
    w._same_origin(request);w._owner(request,refresh=True)
    registry,_=w._client_services(request)
    if not any(row['internal_id']==internal_id and row['status']!='revoked' for row in registry.list_clients()):
        raise HTTPException(404,'连接不存在或已撤销')
    try:
        service=SourceConnections(registry.context)
        descriptor=service.descriptor(payload.get('source_key','custom'),payload.get('product_family'))
        service.bind(internal_id,descriptor)
        registry.audit('archive_source_bound',None,internal_id,'success',source_key=descriptor['source_key'])
        return service.status(internal_id)
    except ValueError as exc:raise HTTPException(400,str(exc))


def api_append_client_archive(request:Request,payload:dict):
    from .. import web as w
    from ..source_connections import SourceConnections
    registry,permissions=w._client_services(request)
    with permissions._lock,registry._lock:
        identity=w._http_client_identity(request)
        try:return SourceConnections(registry.context).append(identity,permissions,payload)
        except PermissionError as exc:raise HTTPException(403,str(exc))
        except (ValueError,KeyError) as exc:raise HTTPException(400,str(exc))


def api_owner_inbox_capture(request:Request,payload:dict):
    from .. import web as w
    from ..inbox_capture import capture
    w._same_origin(request);w._owner(request,refresh=True)
    try:return capture(w.active_workspace(),payload['session_key'],payload['message_id'],payload.get('note',''))
    except (ValueError,KeyError) as exc:raise HTTPException(400,str(exc))


def api_client_inbox_capture(request:Request,payload:dict):
    from .. import web as w
    from ..inbox_capture import capture
    registry,permissions=w._client_services(request)
    with permissions._lock,registry._lock:
        identity=w._http_client_identity(request)
        selector={'session_id':payload.get('session_key'),'message_id':payload.get('message_id')}
        for scope,operation in [('evidence','read'),('inbox','save_inbox')]:
            decision=permissions.authorize(identity,scope,operation,selector,payload.get('approval_token'))
            if decision.outcome.value=='ask':raise HTTPException(428,'保存到收件箱需要Owner确认')
            if decision.outcome.value!='allow':raise HTTPException(403,'读取收件箱不等于写入授权')
        try:return capture(w.active_workspace(),payload['session_key'],payload['message_id'],payload.get('note',''))
        except (ValueError,KeyError) as exc:raise HTTPException(400,str(exc))


def api_client_access_rotate(internal_id:str,request:Request):
    from .. import web as w
    w._same_origin(request);w._owner(request,refresh=True)
    try:return w._pairing_service(request).begin_rotation(internal_id)
    except ValueError as exc:raise HTTPException(404,str(exc))


def api_client_access_rotation_commit(rotation_id:str,request:Request):
    from .. import web as w
    w._same_origin(request);w._owner(request,refresh=True)
    try:return w._pairing_service(request).commit_rotation(rotation_id)
    except (ValueError,OSError) as exc:raise HTTPException(409,str(exc))


def api_client_access_rotation_cancel(rotation_id:str,request:Request):
    from .. import web as w
    w._same_origin(request);w._owner(request,refresh=True)
    return w._pairing_service(request).cancel(rotation_id)


def api_client_access_revoke(internal_id:str,request:Request):
    from .. import web as w
    w._same_origin(request);w._owner(request,refresh=True);registry,_=w._client_services(request)
    try:return registry.revoke(internal_id)
    except ValueError as exc:raise HTTPException(404,str(exc))


class ClientDeleteRequest(BaseModel):
    pause_collector: bool = False


def _pause_local_collector_for_client(client_type: str | None) -> bool:
    from .. import web as w
    source = str(client_type or "").strip().casefold()
    if source in {"dsh", "cursor", "claude", "antigravity", "workbuddy", "opencode", "zcode", "kimi"}:
        collector = w._local_chat_collector(source)
        state_path = getattr(collector, "state_path", None)
        if isinstance(state_path, Path):
            if not state_path.exists():
                return True
            from ..durable_state import read_object
            saved = read_object(state_path, {})
            if isinstance(saved, dict) and saved.get("policy") == "paused":
                return True
        else:
            st = collector.status() if hasattr(collector, "status") else {}
            if isinstance(st, dict) and (not st.get("ever_configured") or not st.get("enabled")):
                return True
        collector.configure("paused", (), owner_confirmed=True)
        return True
    if source == "codex":
        from ..codex_source_adapter import CodexSourceAdapter
        from ..durable_state import read_object
        probe = CodexSourceAdapter(status_only=True)
        if not probe.state_path.exists():
            return True
        saved = read_object(probe.state_path, {})
        policy = saved.get("archive_policy") if isinstance(saved, dict) else None
        if policy not in {"paused", "all", "selected"}:
            policy = "selected" if isinstance(saved, dict) and saved.get("enabled") else "paused"
        if policy == "paused":
            return True
        CodexSourceAdapter().configure(enabled=False, owner_confirmed=True)
        return True
    if source == "hermes":
        from .. import hermes_session_adapter
        if not hermes_session_adapter.is_active_or_configured():
            return True
        hermes_session_adapter.configure_pause(True, owner_confirmed=True)
        return True
    # doubao_work 采集器严格绑定活跃客户端身份，无独立暂停配置；删除客户端连接后会自动停止采集。
    return False


def api_client_access_delete(internal_id:str,request:Request,payload:ClientDeleteRequest|None=Body(default=None)):
    from .. import web as w
    w._same_origin(request);w._owner(request,refresh=True);registry,_=w._client_services(request)
    existing = next((r for r in registry.list_clients() if r.get("internal_id") == internal_id), None)
    client_type = existing.get("client_type") if isinstance(existing, dict) else None
    try:result=registry.delete(internal_id)
    except ValueError as exc:raise HTTPException(404,str(exc))
    from ..client_config import remove_identity_configuration
    try:result['configuration']=remove_identity_configuration(registry,internal_id)
    except (ValueError,OSError):
        result['configuration_warning']='连接已删除，旧凭据已失效；配置文件未能清理，可稍后手动移除对应旧连接。'
    if payload and payload.pause_collector and client_type:
        try:
            result['collector_paused']=w._pause_local_collector_for_client(client_type)
        except Exception:
            result['collector_paused']=False
            result['collector_warning']='连接已删除，但未能自动暂停本机聊天采集器；可稍后在界面中手动暂停。'
    return result


def api_client_access_policy(internal_id:str,request:Request,payload:ClientPolicyRequest):
    from .. import web as w
    w._same_origin(request);w._owner(request,refresh=True);_,permissions=w._client_services(request)
    try:
        if payload.scope=='protected' and payload.decision=='allow':
            raise ValueError('保护层读取请使用本次会话授信，不能持久允许')
        return permissions.set_policy(internal_id,payload.scope,payload.operation,payload.decision,payload.selector)
    except ValueError as exc:raise HTTPException(400,str(exc))


def api_client_access_restore_recommended(internal_id:str,request:Request):
    from .. import web as w
    w._same_origin(request);w._owner(request,refresh=True);_,permissions=w._client_services(request)
    try:return {'policies':permissions.restore_recommended(internal_id)}
    except ValueError as exc:raise HTTPException(400,str(exc))


def api_client_access_confirmations(request:Request):
    from .. import web as w
    manager=w._protection_manager(request)
    try:manager.owner_session(request.cookies.get(w.OWNER_COOKIE))
    except Exception:raise HTTPException(403,"Owner 会话无效或已过期")
    permissions=w._client_services(request)[1]
    return {"pending":permissions.pending(),"confirmed":permissions.confirmed()}


def api_client_access_audit(request:Request):
    from .. import web as w
    manager=w._protection_manager(request)
    try:manager.owner_session(request.cookies.get(w.OWNER_COOKIE))
    except Exception:raise HTTPException(403,"Owner 会话无效或已过期")
    registry,_=w._client_services(request);rows=[]
    try:
        with registry.audit_path.open(encoding="utf-8") as stream:
            lines=[line for line in stream if line.strip()][-50:]
    except OSError:
        lines=[]
    for line in reversed(lines):
        try:
            row=json.loads(line)
        except ValueError:
            continue
        rows.append({key:row.get(key) for key in (
            "at","action","claimed_identity","authenticated_identity","result",
            "failure_category","scope","operation","decision")})
    return {"events":rows}


def api_client_access_confirm(request:Request,payload:ClientApprovalRequest):
    from .. import web as w
    w._same_origin(request);w._owner(request,refresh=True);_,permissions=w._client_services(request)
    try:return permissions.confirm(payload.approval_id)
    except ValueError as exc:raise HTTPException(409,str(exc))


def api_client_access_whoami(request:Request):
    from .. import web as w
    identity=w._http_client_identity(request)
    return {"claimed_identity":identity.claimed_id,"authenticated_identity":identity.authenticated_id,
            "internal_client_id":identity.internal_id,"status":identity.status}


class SessionReadGrant(BaseModel):
    scopes:list[str]=Field(default_factory=list,max_length=1)


def api_session_read_grant(internal_id:str,request:Request,payload:SessionReadGrant):
    from .. import web as w
    w._same_origin(request);w._owner(request)
    manager=w._protection_manager(request)
    if any(scope!='protected' for scope in payload.scopes):raise HTTPException(400,'临时授权只用于受保护知识')
    if payload.scopes and not manager.storage_enabled:raise HTTPException(409,'加密保护已关闭')
    with manager._lock:
        try:w._client_services(request)[1].grant_session_read(internal_id,manager.protection_session_id,payload.scopes)
        except ValueError as exc:raise HTTPException(400,str(exc))
    return {'scopes':payload.scopes,'lifetime':'until_lock_or_service_exit','read_only':True}


class ClientObjectQuery(BaseModel):
    query:str|None=Field(default=None,max_length=500)
    chunk_id:str|None=Field(default=None,max_length=120)
    search_mode:str='keyword'
    folder:str|None=Field(default=None,max_length=500)
    project:str|None=Field(default=None,max_length=200)
    candidate_budget:int|None=80
    excerpt_budget:int|None=6000
    scope:str='protected'
    entry_id:str|None=Field(default=None,max_length=100)
    source_path:str|None=Field(default=None,max_length=2000)
    offset:int=Field(default=0,ge=0)
    limit:int=Field(default=25,ge=1,le=100)
    mode:str='bytes'
    cursor:str|None=Field(default=None,max_length=4096)
    version:str|None=Field(default=None,max_length=200)
    page_bytes:int=Field(default=65536,ge=4,le=65536)


def _client_object_operation(request:Request,payload:ClientObjectQuery,listing:bool):
    from .. import web as w
    manager=w._protection_manager(request);registry,permissions=w._client_services(request)
    service,_=w._knowledge_object_services(request)
    def authorize():
        with manager._lock, permissions._lock, registry._lock:
            identity=w._http_client_identity(request)
            manager.expire_if_needed()
            if payload.scope not in {'protected','inbox'}:raise HTTPException(400,'请选择保护层或收件箱')
            if payload.scope=='protected' and manager.provider.status().lifecycle_state!='unlocked':raise HTTPException(423,'旧受保护数据尚未解密；请完成一次设备托管或使用恢复材料')
            operation='search' if listing else 'read_protected' if payload.scope=='protected' else 'read'
            selector={'object_token':hashlib.sha256((payload.entry_id or payload.source_path or '').encode()).hexdigest()} if not listing else None
            decision=permissions.authorize(identity,payload.scope,operation,selector,
                protection_session=manager.protection_session_id)
            if decision.outcome.value!='allow':raise HTTPException(403,'此客户端未获得本次会话的读取授权，请在 AI连接授信')
            return hashlib.sha256(json.dumps([manager.protection_session_id,identity.internal_id,
                identity.credential_version,payload.scope,permissions._read_grant_revision.get(identity.internal_id,0),
                permissions.policies(identity.internal_id)],sort_keys=True).encode()).hexdigest()
    binding=authorize()
    if not service.reader.slots.acquire(blocking=False):raise HTTPException(429,'读取并发已满，请稍后重试')
    try:
        if payload.query is not None:
            if payload.scope!='inbox':raise HTTPException(400,'仅支持公开收件箱全文检索；保护内容未建立全文索引')
            clamped_limit,clamped_candidate,clamped_excerpt=w._clamp_search_budgets(payload.limit,payload.candidate_budget,payload.excerpt_budget)
            result=w.RetrievalService(w.active_workspace()).search(payload.query,scope='inbox',mode=payload.search_mode,limit=clamped_limit,folder=payload.folder,project=payload.project,candidate_budget=clamped_candidate,excerpt_budget=clamped_excerpt)
            if authorize()!=binding:raise HTTPException(403,'检索期间授权已变化，结果已丢弃')
            return result
        if payload.scope=='protected':
            rows=service._catalog()
        else:
            rows=[r for r in service._open_items() if r['logical_path'].startswith('99_收件箱/')]
        if listing:
            result={'items':[service._public_protected_item(r) for r in rows[payload.offset:payload.offset+payload.limit]],
                'total':len(rows),'next_offset':payload.offset+payload.limit if len(rows)>payload.offset+payload.limit else None,
                'read_limits':service.reader.limits()}
        else:
            row=next((r for r in rows if r['entry_id']==payload.entry_id or
                      (payload.scope=='inbox' and r['logical_path']==payload.source_path)),None)
            if not row:raise HTTPException(404,'授权范围内未找到该知识对象')
            if payload.scope=='inbox' and payload.mode=='text' and (payload.chunk_id or payload.source_path):
                from ..source_reading import read_source
                result=read_source(w.active_workspace(),row['logical_path'],payload.chunk_id,cursor=payload.cursor,page_bytes=payload.page_bytes,binding=binding)
            else:
                result=service.reader.page(row,mode=payload.mode,offset=payload.offset,cursor=payload.cursor,
                    version=payload.version,binding=binding,page_bytes=payload.page_bytes)
        if authorize()!=binding:raise HTTPException(403,'读取期间授权已变化，结果已丢弃')
        manager.note_protected_activity()
        return result
    except ValueError as exc:raise HTTPException(409,str(exc))
    except PermissionError:raise HTTPException(403,'读取期间保护会话失效')
    except FileNotFoundError:raise HTTPException(404,'对象已变化或不存在')
    except StorageUnavailableError:raise HTTPException(423,'保护层已锁定，读取结果已丢弃')
    except ProtectedIntegrityError:raise HTTPException(409,'对象完整性校验失败，未返回内容')
    finally:service.reader.slots.release()


def api_client_object_list(request:Request,payload:ClientObjectQuery):
    from .. import web as w
    return w._client_object_operation(request,payload,True)


def api_client_object_read(request:Request,payload:ClientObjectQuery):
    from .. import web as w
    return w._client_object_operation(request,payload,False)


def api_client_inbox_search(request:Request,payload:ClientObjectQuery):
    from .. import web as w
    if not payload.query:raise HTTPException(400,'查询不能为空')
    return w._client_object_operation(request,payload,True)


def api_client_access_protected_read(request:Request,payload:ProtectedClientReadRequest):
    from .. import web as w
    manager=w._protection_manager(request);registry,permissions=w._client_services(request)
    with manager._lock,permissions._lock,registry._lock:
        from ..client_access import PolicyDecision
        from ..storage import StorageAuthorization,StorageOperation
        identity=w._http_client_identity(request);_,permissions=w._client_services(request)
        manager=w._protection_manager(request)
        if manager.provider.status().lifecycle_state!="unlocked":raise HTTPException(423,"受保护存储当前已锁定")
        selector={"object_token":hashlib.sha256((manager.context.workspace_id+"\0"+payload.object_id).encode()).hexdigest()}
        decision=permissions.authorize(identity,"protected","read_protected",selector,payload.approval_token,
            protection_session=manager.protection_session_id)
        if decision.outcome==PolicyDecision.ASK:
            raise HTTPException(428,detail={"error":"owner_confirmation_required"})
        if decision.outcome!=PolicyDecision.ALLOW:raise HTTPException(403,"当前客户端没有此项权限")
        try:content=manager.provider.read_object(payload.object_id,StorageAuthorization.allow(StorageOperation.READ))
        except FileNotFoundError:raise HTTPException(404,"受保护对象不存在")
        manager.note_protected_activity()
        return {"object_token":selector["object_token"],"encoding":"base64",
                "content":base64.b64encode(content).decode("ascii"),"bytes":len(content)}


def api_local_ai_status():
    from .. import web as w
    return w.client_status()


def api_local_ai_config(client:str,request:Request):
    from .. import web as w
    w._owner_read(request)
    if client not in {"hermes","codex","other"}: raise HTTPException(404,"未知本地客户端")
    return w.generated_config(client)


def api_local_ai_test(client:str,request:Request):
    from .. import web as w
    w._same_origin(request);w._owner(request,refresh=True)
    if client not in {"chatgpt","hermes","codex","other"} and client not in {x["id"] for x in w.client_status()["clients"]}: raise HTTPException(404,"未知本地客户端")
    return w.test_client(client)


def api_local_ai_disconnect(client:str,request:Request):
    from .. import web as w
    w._same_origin(request);w._owner(request,refresh=True);return w.disconnect_client(client)


class ClientConfigPreviewRequest(BaseModel): action:str="install"


class ClientConfigApplyRequest(BaseModel): token:str


def api_local_ai_config_preview(client:str,payload:ClientConfigPreviewRequest,request:Request):
    from .. import web as w
    w._same_origin(request);w._owner(request,refresh=True)
    registry=getattr(request.app.state,"client_registry",None)
    if registry and any(
            row["claimed_id"]==client for row in registry.list_clients()):
        raise HTTPException(409,"此客户端已有正式配对；请在客户端访问中使用“修复连接”，保留原身份、权限和归档来源")
    try:return w.config_preview(client,payload.action)
    except (ValueError,OSError) as e:raise HTTPException(400,str(e))


def api_local_ai_config_apply(client:str,payload:ClientConfigApplyRequest,request:Request):
    from .. import web as w
    w._same_origin(request);w._owner(request,refresh=True)
    try:
        result=w.config_apply(payload.token)
        if result["client"]!=client:raise ValueError("客户端与预览不一致")
        result["connection_test"]=w.test_client(client)
        if not result["connection_test"].get("connected"):
            result["rollback"]=w.config_rollback(result)
            raise ValueError("连接测试失败，客户端配置已自动回滚")
        return result
    except (ValueError,OSError) as e:raise HTTPException(400,str(e))


class ClientPermissionRequest(BaseModel): enabled:bool; tool:str|None=None


class CustomClientRequest(BaseModel):name:str;client_id:str


class ChatGPTAdapterDiscoveryRequest(BaseModel):client_product:str="local-adapter-test";session_id:str|None=None


class ChatGPTAdapterCallRequest(BaseModel):tool:str;arguments:dict={};client_product:str="local-adapter-test";session_id:str|None=None


class ChatGPTBridgeTestRequest(BaseModel):query:str


class ChatGPTConversationRequest(BaseModel):messages:list[dict];session_id:str|None=None;source:str="external-local-client"


class AIContextRequest(BaseModel):query:str;project:str|None=None;session_id:str|None=None;source:str="external-local-client";client_id:str="chatgpt"


class BridgeContextRequest(BaseModel):client_id:str;query:str;session_id:str|None=None


class AIChatRequest(BaseModel):question:str;project:str|None=None;session_id:str|None=None


class AIChatProviderRequest(BaseModel):provider:str="openai-compatible";model:str;endpoint:str;api_key:SecretStr=SecretStr("")


def api_chatgpt_adapter_status():
    from .. import web as w
    from ..bridge_settings import active_console_port
    return w.chatgpt_adapter_status(active_console_port(settings=w.load_settings()))


def api_chatgpt_adapter_discover(request:ChatGPTAdapterDiscoveryRequest):
    from .. import web as w
    return w.chatgpt_adapter_discover(request.client_product,request.session_id)


def api_chatgpt_adapter_call(request:ChatGPTAdapterCallRequest):
    from .. import web as w
    try:return w.chatgpt_adapter_call(request.tool,request.arguments,request.client_product,request.session_id)
    except (ValueError,PermissionError) as e:raise HTTPException(403,str(e))


def api_chatgpt_adapter_test(request:ChatGPTBridgeTestRequest):
    from .. import web as w
    query=request.query.strip()
    if not query:raise HTTPException(400,"请输入测试问题")
    tool="context_state" if "知识状态" in query or "知识库状态" in query else "knowledge_search"
    arguments={} if tool=="context_state" else {"query":query,"limit":10}
    try:return {"query":query,"bridge_status":"界渡本地可用","chatgpt_status":"桥接等待连接",**w.chatgpt_adapter_call(tool,arguments,"local-adapter-test")}
    except (ValueError,PermissionError) as e:raise HTTPException(403,str(e))


def api_chatgpt_bridge_conversation(request:ChatGPTConversationRequest):
    from .. import web as w
    try:return w.chatgpt_conversation_request(request.messages,request.session_id,request.source)
    except (ValueError,PermissionError) as e:raise HTTPException(403,str(e))


def api_ai_bridge_context(request:AIContextRequest):
    from .. import web as w
    try:return w.ai_context_request(request.query,request.project,request.session_id,request.source,request.client_id)
    except (ValueError,PermissionError) as e:raise HTTPException(403,str(e))


def api_bridge_context(request:BridgeContextRequest):
    from .. import web as w
    try:return w.bridge_context(request.client_id,request.query,request.session_id)
    except ValueError as e:raise HTTPException(400,str(e))
    except PermissionError as e:raise HTTPException(403,str(e))


def api_bridge_status():
    from .. import web as w
    from ..bridge_settings import active_console_port
    kb=w.knowledge_base_status();metrics=w.overview();adapter=w.chatgpt_adapter_status(active_console_port(settings=w.load_settings()))
    return {"bridge":"运行中","knowledge_base":{"connected":kb.get("connected",False),"path":kb.get("vault_path"),"markdown_count":kb.get("markdown_count",0)},"index":{"knowledge_units":metrics.get("chunk_count",0),"vector_count":metrics.get("vector_count",0)},"supported_clients":["ChatGPT","Codex","Hermes","其他支持MCP/Bridge的AI"],"recent":{"client_id":adapter.get("bridge_last_client"),"source":adapter.get("bridge_last_source"),"tool":adapter.get("bridge_last_tool") or ("context_state + knowledge_search" if adapter.get("bridge_last_call") else None),"time":adapter.get("bridge_last_call"),"result":adapter.get("bridge_last_result") or ("成功" if adapter.get("bridge_last_call") else None),"count":adapter.get("bridge_request_count",0)},"message":"界渡已准备完成，等待支持MCP的AI客户端连接"}


def api_ai_chat_status():
    from .. import web as w
    return w.ai_chat_status()


def api_ai_chat_provider(request:AIChatProviderRequest):
    from .. import web as w
    if request.provider!="openai-compatible":raise HTTPException(400,"当前仅支持OpenAI-compatible接口")
    try:return w.redact(w.save_ai_chat_provider(request.provider,request.model,request.endpoint,request.api_key.get_secret_value()))
    except (ValueError,OSError) as e:raise HTTPException(400,w.redact_text(e))


def api_ai_chat_test():
    from .. import web as w
    try:return w.ai_chat_test_connection()
    except Exception as e:raise HTTPException(502,str(e))


def api_ai_chat_query(request:AIChatRequest):
    from .. import web as w
    try:return w.ai_chat_ask(request.question,request.project,request.session_id)
    except (ValueError,PermissionError) as e:raise HTTPException(400,str(e))


def api_create_custom_client(request:CustomClientRequest):
    from .. import web as w
    try:return w.create_custom_client(request.name,request.client_id)
    except ValueError as e:raise HTTPException(400,str(e))


def api_custom_client_config(client_id:str):
    from .. import web as w
    try:return w.custom_client_config(client_id)
    except ValueError as e:raise HTTPException(404,str(e))


def api_client_permission(client:str,request:ClientPermissionRequest):
    from .. import web as w
    try:return w.update_client_permission(client,request.enabled,request.tool)
    except ValueError as e:raise HTTPException(400,str(e))


def register(w):
    w.app.get('/api/client-access/status')(api_client_access_status)
    w.app.get('/api/client-access/visibility')(api_client_visibility)
    w.app.post('/api/client-access/visibility')(api_client_visibility_update)
    w.app.post('/api/client-access/clients')(api_client_access_create)
    w.app.post('/api/client-access/quick-connect/{client_type}')(api_client_quick_connect)
    w.app.post('/api/client-access/claude-extension/download')(api_claude_extension_download)
    w.app.post('/api/client-access/handoff/{client_type}')(api_client_handoff_issue)
    w.app.post('/api/client-access/handoff/{client_type}/redeem')(api_client_handoff_redeem)
    w.app.post('/api/client-access/pairings/{pairing_id}/commit')(api_client_pairing_commit)
    w.app.post('/api/client-access/pairings/{pairing_id}/cancel')(api_client_pairing_cancel)
    w.app.get('/api/client-access/clients/{internal_id}/stdio-config')(api_generic_client_config)
    w.app.post('/api/client-access/clients/{internal_id}/configuration-ready')(api_generic_client_configured)
    w.app.post('/api/client-access/clients/{internal_id}/archive-source')(api_bind_archive_source)
    w.app.post('/api/client-access/archive/append')(api_append_client_archive)
    w.app.post('/api/inbox/save-message')(api_owner_inbox_capture)
    w.app.post('/api/client-access/inbox/save')(api_client_inbox_capture)
    w.app.post('/api/client-access/clients/{internal_id}/rotate')(api_client_access_rotate)
    w.app.post('/api/client-access/rotations/{rotation_id}/commit')(api_client_access_rotation_commit)
    w.app.post('/api/client-access/rotations/{rotation_id}/cancel')(api_client_access_rotation_cancel)
    w.app.post('/api/client-access/clients/{internal_id}/revoke')(api_client_access_revoke)
    w.app.post('/api/client-access/clients/{internal_id}/delete')(api_client_access_delete)
    w.app.post('/api/client-access/clients/{internal_id}/policy')(api_client_access_policy)
    w.app.post('/api/client-access/clients/{internal_id}/restore-recommended')(api_client_access_restore_recommended)
    w.app.get('/api/client-access/confirmations')(api_client_access_confirmations)
    w.app.get('/api/client-access/audit')(api_client_access_audit)
    w.app.post('/api/client-access/confirmations/approve')(api_client_access_confirm)
    w.app.get('/api/client-access/whoami')(api_client_access_whoami)
    w.app.post('/api/client-access/clients/{internal_id}/session-read')(api_session_read_grant)
    w.app.post('/api/client-access/knowledge/list')(api_client_object_list)
    w.app.post('/api/client-access/knowledge/read')(api_client_object_read)
    w.app.post('/api/client-access/knowledge/search')(api_client_inbox_search)
    w.app.post('/api/client-access/protected/read')(api_client_access_protected_read)
    w.app.get('/api/local-ai/status')(api_local_ai_status)
    w.app.get('/api/local-ai/config/{client}')(api_local_ai_config)
    w.app.post('/api/local-ai/test/{client}')(api_local_ai_test)
    w.app.post('/api/local-ai/disconnect/{client}')(api_local_ai_disconnect)
    w.app.post('/api/local-ai/config/{client}/preview')(api_local_ai_config_preview)
    w.app.post('/api/local-ai/config/{client}/apply')(api_local_ai_config_apply)
    w.app.get('/api/chatgpt-adapter/status')(api_chatgpt_adapter_status)
    w.app.post('/api/chatgpt-adapter/discover')(api_chatgpt_adapter_discover)
    w.app.post('/api/chatgpt-adapter/call')(api_chatgpt_adapter_call)
    w.app.post('/api/chatgpt-adapter/test')(api_chatgpt_adapter_test)
    w.app.post('/api/chatgpt-bridge/conversation')(api_chatgpt_bridge_conversation)
    w.app.post('/api/ai-bridge/context')(api_ai_bridge_context)
    w.app.post('/api/bridge/context')(api_bridge_context)
    w.app.get('/api/bridge/status')(api_bridge_status)
    w.app.get('/api/ai-chat/status')(api_ai_chat_status)
    w.app.post('/api/ai-chat/provider')(api_ai_chat_provider)
    w.app.post('/api/ai-chat/test')(api_ai_chat_test)
    w.app.post('/api/ai-chat/query')(api_ai_chat_query)
    w.app.post('/api/local-ai/custom-clients')(api_create_custom_client)
    w.app.get('/api/local-ai/custom-clients/{client_id}/config')(api_custom_client_config)
    w.app.post('/api/local-ai/permission/{client}')(api_client_permission)
    for _name, _obj in (
        ("ClientPairRequest", ClientPairRequest),
        ("ClientHandoffRequest", ClientHandoffRequest),
        ("ClientPolicyRequest", ClientPolicyRequest),
        ("ClientApprovalRequest", ClientApprovalRequest),
        ("ProtectedClientReadRequest", ProtectedClientReadRequest),
        ("_ORDINARY_READ_OPERATIONS", _ORDINARY_READ_OPERATIONS),
        ("_client_ordinary_read_policy", _client_ordinary_read_policy),
        ("_cursor_configuration_detail", _cursor_configuration_detail),
        ("_client_status_priority", _client_status_priority),
        ("_cached_local_sources_raw", _cached_local_sources_raw),
        ("_enriched_clients_snapshot_core", _enriched_clients_snapshot_core),
        ("_enriched_clients_snapshot", _enriched_clients_snapshot),
        ("_best_client_by_tool", _best_client_by_tool),
        ("_build_client_access_status_snapshot", _build_client_access_status_snapshot),
        ("api_client_access_status", api_client_access_status),
        ("ClientVisibilityRequest", ClientVisibilityRequest),
        ("api_client_visibility", api_client_visibility),
        ("api_client_visibility_update", api_client_visibility_update),
        ("api_client_access_create", api_client_access_create),
        ("QuickConnectRequest", QuickConnectRequest),
        ("api_client_quick_connect", api_client_quick_connect),
        ("api_claude_extension_download", api_claude_extension_download),
        ("api_client_handoff_issue", api_client_handoff_issue),
        ("api_client_handoff_redeem", api_client_handoff_redeem),
        ("api_client_pairing_commit", api_client_pairing_commit),
        ("api_client_pairing_cancel", api_client_pairing_cancel),
        ("api_generic_client_config", api_generic_client_config),
        ("api_generic_client_configured", api_generic_client_configured),
        ("api_bind_archive_source", api_bind_archive_source),
        ("api_append_client_archive", api_append_client_archive),
        ("api_owner_inbox_capture", api_owner_inbox_capture),
        ("api_client_inbox_capture", api_client_inbox_capture),
        ("api_client_access_rotate", api_client_access_rotate),
        ("api_client_access_rotation_commit", api_client_access_rotation_commit),
        ("api_client_access_rotation_cancel", api_client_access_rotation_cancel),
        ("api_client_access_revoke", api_client_access_revoke),
        ("ClientDeleteRequest", ClientDeleteRequest),
        ("_pause_local_collector_for_client", _pause_local_collector_for_client),
        ("api_client_access_delete", api_client_access_delete),
        ("api_client_access_policy", api_client_access_policy),
        ("api_client_access_restore_recommended", api_client_access_restore_recommended),
        ("api_client_access_confirmations", api_client_access_confirmations),
        ("api_client_access_audit", api_client_access_audit),
        ("api_client_access_confirm", api_client_access_confirm),
        ("api_client_access_whoami", api_client_access_whoami),
        ("SessionReadGrant", SessionReadGrant),
        ("api_session_read_grant", api_session_read_grant),
        ("ClientObjectQuery", ClientObjectQuery),
        ("_client_object_operation", _client_object_operation),
        ("api_client_object_list", api_client_object_list),
        ("api_client_object_read", api_client_object_read),
        ("api_client_inbox_search", api_client_inbox_search),
        ("api_client_access_protected_read", api_client_access_protected_read),
        ("api_local_ai_status", api_local_ai_status),
        ("api_local_ai_config", api_local_ai_config),
        ("api_local_ai_test", api_local_ai_test),
        ("api_local_ai_disconnect", api_local_ai_disconnect),
        ("ClientConfigPreviewRequest", ClientConfigPreviewRequest),
        ("ClientConfigApplyRequest", ClientConfigApplyRequest),
        ("api_local_ai_config_preview", api_local_ai_config_preview),
        ("api_local_ai_config_apply", api_local_ai_config_apply),
        ("ClientPermissionRequest", ClientPermissionRequest),
        ("CustomClientRequest", CustomClientRequest),
        ("ChatGPTAdapterDiscoveryRequest", ChatGPTAdapterDiscoveryRequest),
        ("ChatGPTAdapterCallRequest", ChatGPTAdapterCallRequest),
        ("ChatGPTBridgeTestRequest", ChatGPTBridgeTestRequest),
        ("ChatGPTConversationRequest", ChatGPTConversationRequest),
        ("AIContextRequest", AIContextRequest),
        ("BridgeContextRequest", BridgeContextRequest),
        ("AIChatRequest", AIChatRequest),
        ("AIChatProviderRequest", AIChatProviderRequest),
        ("api_chatgpt_adapter_status", api_chatgpt_adapter_status),
        ("api_chatgpt_adapter_discover", api_chatgpt_adapter_discover),
        ("api_chatgpt_adapter_call", api_chatgpt_adapter_call),
        ("api_chatgpt_adapter_test", api_chatgpt_adapter_test),
        ("api_chatgpt_bridge_conversation", api_chatgpt_bridge_conversation),
        ("api_ai_bridge_context", api_ai_bridge_context),
        ("api_bridge_context", api_bridge_context),
        ("api_bridge_status", api_bridge_status),
        ("api_ai_chat_status", api_ai_chat_status),
        ("api_ai_chat_provider", api_ai_chat_provider),
        ("api_ai_chat_test", api_ai_chat_test),
        ("api_ai_chat_query", api_ai_chat_query),
        ("api_create_custom_client", api_create_custom_client),
        ("api_custom_client_config", api_custom_client_config),
        ("api_client_permission", api_client_permission),
    ):
        setattr(w, _name, _obj)
