"""Protection lifecycle, unlock, recovery and device custody routes."""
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

class ProtectionInitializeRequest(BaseModel):
    passphrase: SecretStr = Field(min_length=12,max_length=1024)
    confirmation: SecretStr = Field(min_length=12,max_length=1024)


class ProtectionUnlockRequest(BaseModel):
    passphrase: SecretStr = Field(min_length=1,max_length=1024)


class ProtectionDisableRequest(BaseModel):
    current_passphrase: SecretStr = Field(min_length=1,max_length=1024)


class ProtectionRecoveryUnlockRequest(BaseModel):
    recovery_key: SecretStr = Field(min_length=1,max_length=2048)


class ProtectionPassphraseChangeRequest(BaseModel):
    current_passphrase: SecretStr = Field(min_length=1,max_length=1024)
    new_passphrase: SecretStr = Field(min_length=12,max_length=1024)
    confirmation: SecretStr = Field(min_length=12,max_length=1024)


class ProtectionAutoLockRequest(BaseModel):
    seconds:int


def api_protection_status(request:Request, verify_manifests: bool = False):
    from .. import web as w
    manager=w._protection_manager(request)
    owner_token=request.cookies.get(w.OWNER_COOKIE)
    if not manager.storage_enabled:
        credentials=manager.open_browser(owner_token)
        status=manager.status(credentials.session_token, verify_manifests=verify_manifests)
        response=JSONResponse({**status,"csrf_token":credentials.csrf_token})
        w._cookie(response,w.OWNER_COOKIE,credentials.session_token)
        response.delete_cookie(w.CHALLENGE_COOKIE,path="/api")
        return response
    status=manager.status(owner_token, verify_manifests=verify_manifests)
    csrf=manager.browser_session(owner_token).csrf_token if status["browser_session_active"] else None
    response=JSONResponse({**status,"csrf_token":csrf})
    if csrf:
        response.delete_cookie(w.CHALLENGE_COOKIE,path="/api")
    else:
        challenge=manager.issue_challenge(request.cookies.get(w.CHALLENGE_COOKIE))
        response=JSONResponse({**status,"csrf_token":challenge.csrf_token})
        w._cookie(response,w.CHALLENGE_COOKIE,challenge.session_token,300)
    return response


def api_device_session(request:Request):
    from .. import web as w
    from ..windows_trust import verify_current_user_peer, DeviceTrustUnavailable
    from ..protection_control import OwnerSessionRequired
    w._same_origin(request)
    if request.headers.get('authorization') or request.headers.get('forwarded') or request.headers.get('x-forwarded-for'):
        raise HTTPException(403,'设备会话只接受本机直接浏览入口')
    manager=w._protection_manager(request)
    w._challenge(request,manager)
    try:
        verify_current_user_peer(request.scope.get('client'),request.scope.get('server'))
        credentials=manager.local_browser(request.cookies.get(w.OWNER_COOKIE))
    except (DeviceTrustUnavailable,OwnerSessionRequired):
        raise HTTPException(403,'无法确认当前 Windows 账户，或已启用额外手动锁')
    return w._unlock_response(manager,credentials)


def api_device_custody(request:Request):
    from .. import web as w
    w._same_origin(request);w._owner(request,refresh=True)
    manager=w._protection_manager(request)
    if manager.provider.status().lifecycle_state!='unlocked':
        raise HTTPException(423,'旧密文需要一次旧口令或恢复密钥来完成设备托管；日常管理无需解锁')
    try:manager.enroll_device()
    except (OSError,ValueError,StorageUnavailableError):
        raise HTTPException(409,'设备托管未完成；原密文及恢复材料保持不变')
    return manager.status(request.cookies.get(w.OWNER_COOKIE))


def api_disable_unused_protection(request:Request):
    from .. import web as w
    w._same_origin(request);w._owner(request,refresh=True)
    manager=w._protection_manager(request)
    try:manager.disable_empty_storage()
    except ValueError as exc:raise HTTPException(409,str(exc))
    return manager.status(request.cookies.get(w.OWNER_COOKIE))


def api_disable_protection(request:Request,payload:ProtectionDisableRequest):
    from .. import web as w
    from ..protected_storage import InvalidUnlockMaterial
    from ..protection_control import UnlockRateLimited
    w._same_origin(request);w._owner(request,refresh=True)
    manager=w._protection_manager(request)
    service,jobs=w._knowledge_object_services(request)
    if any(row.get('status') in {'queued','running'} for row in jobs.recent(1000)):
        raise HTTPException(409,'导入或迁移仍在运行，完成后再关闭密码保护')
    try:
        result=service.exit_protection_to_open(manager,payload.current_passphrase.get_secret_value())
    except UnlockRateLimited as exc:
        raise HTTPException(429,'密码验证暂时受限，请稍后重试',headers={'Retry-After':str(max(1,int(exc.retry_after_seconds)+1))})
    except InvalidUnlockMaterial:raise HTTPException(403,'当前密码不正确')
    except (StorageUnavailableError,w.KnowledgeObjectConflict,w.KnowledgeObjectError,ValueError,OSError,PermissionError) as exc:
        raise HTTPException(409,str(exc))
    credentials=manager.open_browser(None)
    response=JSONResponse({**manager.status(credentials.session_token),
                           'csrf_token':credentials.csrf_token,'exit':result})
    w._cookie(response,w.OWNER_COOKIE,credentials.session_token)
    return response


def api_enable_existing_protection(request:Request):
    from .. import web as w
    w._same_origin(request);w._owner(request,refresh=True)
    manager=w._protection_manager(request)
    try:manager.enable_existing_storage()
    except ValueError as exc:raise HTTPException(409,str(exc))
    return manager.status(request.cookies.get(w.OWNER_COOKIE))


def api_enable_protection(request:Request,payload:ProtectionInitializeRequest):
    from .. import web as w
    w._same_origin(request);w._owner(request,refresh=True)
    if payload.passphrase.get_secret_value()!=payload.confirmation.get_secret_value():
        raise HTTPException(400,'两次输入的口令不一致')
    manager=w._protection_manager(request)
    try:initialized,credentials=manager.enable_new_storage(payload.passphrase.get_secret_value())
    except FileExistsError as exc:raise HTTPException(409,str(exc))
    except ValueError as exc:raise HTTPException(400,str(exc))
    service=getattr(request.app.state,'knowledge_objects',None)
    if service:service.protected=manager.provider
    response=JSONResponse({**manager.status(credentials.session_token),
                           'csrf_token':credentials.csrf_token,
                           'recovery_key':initialized.recovery_key,
                           'recovery_key_once':True})
    w._cookie(response,w.OWNER_COOKIE,credentials.session_token)
    return response


def api_device_initialize(request:Request):
    from .. import web as w
    w._same_origin(request);w._owner(request,refresh=True)
    manager=w._protection_manager(request)
    if not manager.device_mode:raise HTTPException(409,'当前使用额外手动锁')
    try:initialized,credentials=manager.initialize_device()
    except FileExistsError:raise HTTPException(409,'已有受保护存储，拒绝覆盖')
    response=JSONResponse({**manager.status(credentials.session_token),'csrf_token':credentials.csrf_token,
                           'recovery_key':initialized.recovery_key,'recovery_key_once':True})
    w._cookie(response,w.OWNER_COOKIE,credentials.session_token)
    return response


def api_manual_mode(request:Request,payload:ProtectionInitializeRequest):
    from .. import web as w
    w._same_origin(request);w._owner(request,refresh=True)
    if payload.passphrase.get_secret_value()!=payload.confirmation.get_secret_value():raise HTTPException(400,'两次输入不一致')
    manager=w._protection_manager(request)
    try:manager.enable_manual_lock(payload.passphrase.get_secret_value())
    except StorageUnavailableError:raise HTTPException(423,'请先完成旧密文的一次迁移')
    response=JSONResponse(manager.status());w._clear_protection_cookies(response);return response


def api_protection_initialize(request:Request,payload:ProtectionInitializeRequest):
    from .. import web as w
    w._same_origin(request);manager=w._protection_manager(request)
    if manager.status().get("configured"):
        raise HTTPException(409,"受保护存储已经配置，不能重复初始化")
    w._challenge(request,manager)
    passphrase=payload.passphrase.get_secret_value()
    if passphrase!=payload.confirmation.get_secret_value():
        raise HTTPException(400,"两次输入的口令不一致")
    try:
        if manager.storage_enabled:
            initialized,credentials=manager.initialize(passphrase)
        else:
            initialized,credentials=manager.enable_new_storage(passphrase)
    except FileExistsError:raise HTTPException(409,"受保护存储已经配置，不能重复初始化")
    except ValueError as exc:raise HTTPException(400,str(exc))
    response=JSONResponse({**manager.status(credentials.session_token),
                           "csrf_token":credentials.csrf_token,
                           "recovery_key":initialized.recovery_key,
                           "recovery_key_once":True})
    w._cookie(response,w.OWNER_COOKIE,credentials.session_token)
    response.delete_cookie(w.CHALLENGE_COOKIE,path="/api")
    return response


def _unlock_response(manager,credentials):
    from .. import web as w
    response=JSONResponse({**manager.status(credentials.session_token),
                           "csrf_token":credentials.csrf_token})
    w._cookie(response,w.OWNER_COOKIE,credentials.session_token)
    response.delete_cookie(w.CHALLENGE_COOKIE,path="/api")
    return response


def api_protection_unlock_password(request:Request,payload:ProtectionUnlockRequest):
    from .. import web as w
    from ..protection_control import UnlockRateLimited
    from ..protected_storage import InvalidUnlockMaterial
    w._same_origin(request);manager=w._protection_manager(request)
    if not manager.storage_enabled:raise HTTPException(409,'加密保护已关闭，无需输入口令')
    w._challenge(request,manager)
    try:credentials=manager.unlock_with_passphrase(payload.passphrase.get_secret_value())
    except UnlockRateLimited as exc:
        raise HTTPException(429,"解锁暂时受限，请稍后重试",headers={"Retry-After":str(max(1,int(exc.retry_after_seconds)+1))})
    except InvalidUnlockMaterial:raise HTTPException(401,"解锁失败，请稍后重试")
    return w._unlock_response(manager,credentials)


def api_protection_unlock_recovery(request:Request,payload:ProtectionRecoveryUnlockRequest):
    from .. import web as w
    from ..protection_control import UnlockRateLimited
    from ..protected_storage import InvalidUnlockMaterial
    w._same_origin(request);manager=w._protection_manager(request)
    if not manager.storage_enabled:raise HTTPException(409,'加密保护已关闭，无需恢复密钥')
    w._challenge(request,manager)
    try:credentials=manager.unlock_with_recovery(payload.recovery_key.get_secret_value())
    except UnlockRateLimited as exc:
        raise HTTPException(429,"解锁暂时受限，请稍后重试",headers={"Retry-After":str(max(1,int(exc.retry_after_seconds)+1))})
    except InvalidUnlockMaterial:raise HTTPException(401,"解锁失败，请稍后重试")
    return w._unlock_response(manager,credentials)


def api_protection_lock(request:Request):
    from .. import web as w
    w._same_origin(request)
    try:w._protection_manager(request).browser_session(request.cookies.get(w.OWNER_COOKIE),w._csrf(request),require_csrf=True)
    except PermissionError:raise HTTPException(403,'请确认本机浏览身份')
    manager=w._protection_manager(request);manager.lock("manual")
    response=JSONResponse(manager.status())
    w._clear_protection_cookies(response)
    return response


def api_protection_change_passphrase(request:Request,payload:ProtectionPassphraseChangeRequest):
    from .. import web as w
    from ..protection_control import OwnerSessionRequired, UnlockRateLimited
    from ..protected_storage import InvalidUnlockMaterial
    w._same_origin(request);manager=w._protection_manager(request)
    current=payload.current_passphrase.get_secret_value();new=payload.new_passphrase.get_secret_value()
    if new!=payload.confirmation.get_secret_value():raise HTTPException(400,"两次输入的新口令不一致")
    try:manager.change_passphrase(current,new,request.cookies.get(w.OWNER_COOKIE) or "",w._csrf(request))
    except UnlockRateLimited as exc:
        raise HTTPException(429,"验证暂时受限，请稍后重试",headers={"Retry-After":str(max(1,int(exc.retry_after_seconds)+1))})
    except InvalidUnlockMaterial:raise HTTPException(401,"验证失败，请稍后重试")
    except OwnerSessionRequired:raise HTTPException(403,"Owner 会话无效或已过期")
    return manager.status(request.cookies.get(w.OWNER_COOKIE))


def api_protection_recovery_acknowledgement(request:Request):
    from .. import web as w
    from ..protection_control import OwnerSessionRequired
    w._same_origin(request);manager=w._protection_manager(request)
    try:manager.acknowledge_recovery(request.cookies.get(w.OWNER_COOKIE) or "",w._csrf(request))
    except OwnerSessionRequired:raise HTTPException(403,"Owner 会话无效或已过期")
    return manager.status(request.cookies.get(w.OWNER_COOKIE))


def api_protection_auto_lock(request:Request,payload:ProtectionAutoLockRequest):
    from .. import web as w
    from ..protection_control import OwnerSessionRequired
    w._same_origin(request);manager=w._protection_manager(request)
    try:manager.set_auto_lock(payload.seconds,request.cookies.get(w.OWNER_COOKIE) or "",w._csrf(request))
    except ValueError as exc:raise HTTPException(400,str(exc))
    except OwnerSessionRequired:raise HTTPException(403,"Owner 会话无效或已过期")
    return manager.status(request.cookies.get(w.OWNER_COOKIE))


def register(w):
    w.app.get('/api/protection/status')(api_protection_status)
    w.app.post('/api/protection/device-session')(api_device_session)
    w.app.post('/api/protection/device-custody')(api_device_custody)
    w.app.post('/api/protection/disable-unused')(api_disable_unused_protection)
    w.app.post('/api/protection/disable')(api_disable_protection)
    w.app.post('/api/protection/enable-existing')(api_enable_existing_protection)
    w.app.post('/api/protection/enable')(api_enable_protection)
    w.app.post('/api/protection/device-initialize')(api_device_initialize)
    w.app.post('/api/protection/manual-mode')(api_manual_mode)
    w.app.post('/api/protection/initialize')(api_protection_initialize)
    w.app.post('/api/protection/unlock/password')(api_protection_unlock_password)
    w.app.post('/api/protection/unlock/recovery')(api_protection_unlock_recovery)
    w.app.post('/api/protection/lock')(api_protection_lock)
    w.app.post('/api/protection/change-passphrase')(api_protection_change_passphrase)
    w.app.post('/api/protection/recovery-acknowledgement')(api_protection_recovery_acknowledgement)
    w.app.post('/api/protection/auto-lock')(api_protection_auto_lock)
    for _name, _obj in (
        ("ProtectionInitializeRequest", ProtectionInitializeRequest),
        ("ProtectionUnlockRequest", ProtectionUnlockRequest),
        ("ProtectionDisableRequest", ProtectionDisableRequest),
        ("ProtectionRecoveryUnlockRequest", ProtectionRecoveryUnlockRequest),
        ("ProtectionPassphraseChangeRequest", ProtectionPassphraseChangeRequest),
        ("ProtectionAutoLockRequest", ProtectionAutoLockRequest),
        ("api_protection_status", api_protection_status),
        ("api_device_session", api_device_session),
        ("api_device_custody", api_device_custody),
        ("api_disable_unused_protection", api_disable_unused_protection),
        ("api_disable_protection", api_disable_protection),
        ("api_enable_existing_protection", api_enable_existing_protection),
        ("api_enable_protection", api_enable_protection),
        ("api_device_initialize", api_device_initialize),
        ("api_manual_mode", api_manual_mode),
        ("api_protection_initialize", api_protection_initialize),
        ("_unlock_response", _unlock_response),
        ("api_protection_unlock_password", api_protection_unlock_password),
        ("api_protection_unlock_recovery", api_protection_unlock_recovery),
        ("api_protection_lock", api_protection_lock),
        ("api_protection_change_passphrase", api_protection_change_passphrase),
        ("api_protection_recovery_acknowledgement", api_protection_recovery_acknowledgement),
        ("api_protection_auto_lock", api_protection_auto_lock),
    ):
        setattr(w, _name, _obj)
