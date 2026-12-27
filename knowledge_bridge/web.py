from pathlib import Path

from datetime import datetime, timezone

from typing import Literal

import base64,hashlib,json,re,sqlite3

from fastapi import Body, FastAPI, HTTPException, Query, Request

from contextlib import asynccontextmanager

import os

import subprocess

import threading

import time

from functools import wraps

from pydantic import BaseModel, Field, SecretStr, StrictBool, StrictInt

from fastapi.responses import FileResponse, JSONResponse, Response, StreamingResponse

from fastapi.staticfiles import StaticFiles

from ._lazy_paths import lazy_paths

from . import core as _core

from .core import ROOT, overview, state, search, search_detailed, message_context, get_document, all_rows, build_map, graph

_paths = lazy_paths(globals(), {"MAP_PATH": lambda _g: _core.MAP_PATH})
__getattr__, __dir__ = _paths.module_getattr, _paths.module_dir

from .workspace import active_workspace, local_path, workspace_override, workspace_runtime_status

from .storage import StorageUnavailableError

from .protected_storage import ProtectedIntegrityError

from .retrieval import RetrievalService

from .memory_control import memory_status, memory_awareness, bootstrap_documents, projects as memory_projects, project_detail, preview_project_update, confirm_project_update, update_interface, update_client_permission, memory_chain,owner_capabilities

from .memory_control import require_interface, record_call

from .memory_pipeline import save_raw_conversation, create_candidate, edit_candidate, review_candidate, list_candidates, candidate_source, memory_apply_dry_run, build_attachment_manifest, mark_candidate_written, revert_candidate_written, serialized_candidate

from .memory_control import raw_message

from .local_ai import client_status,generated_config,test_client,disconnect_client,config_preview,config_apply,config_rollback,create_custom_client,custom_client_config

from .bridge_settings import load_settings,save_settings,reminder_state

from .session_manager import session_start,session_append,session_status,session_view,session_end,refresh_memory_context,list_sessions

from .session_archive import list_archives,materialize,list_archive_summaries,list_all_archive_summaries,filter_archive_summaries,materialize_page

from .hermes_session_adapter import status as hermes_adapter_status

from .core_bootstrap import current as current_core,read_status as core_status,versions as core_versions,rollback as rollback_core

from .provider_config import status as provider_status,save as save_provider,save_ai_chat as save_ai_chat_provider

from .production_writer import preview as production_preview,apply as production_apply,undo as production_undo
from .writer_core import WriterCommitError

from .live_acceptance import load as live_acceptance

from .manual_extraction import status as manual_extraction_status,export_package as export_manual_package,import_result as import_manual_result,update_review_state,record_import_failure,set_session_state

from .automatic_extraction import extract as automatic_extract

from .knowledge_base import refresh_scan as refresh_knowledge_base_scan,status as knowledge_base_status,connect as connect_knowledge_base,initialize as initialize_knowledge_base,build_index as build_knowledge_base_index,save_core_files,choose_folder,startup_instruction,diagnose_import

from .knowledge_governance import status as governance_status, update as update_governance

from .original_archive_import import status as original_archive_status,scan as scan_original_archives,set_status as set_original_archive_status

from .knowledge_objects import KnowledgeObjectService,KnowledgeObjectJobManager,KnowledgeObjectConflict,KnowledgeObjectError

from .client_access import (resolve_document_target,KnowledgeScope,ClientOperation,ClientAccessGate,
                            PolicyDecision,parse_authorization)

from .redaction import redact,redact_text

from .chatgpt_adapter import status as chatgpt_adapter_status, discover as chatgpt_adapter_discover, call as chatgpt_adapter_call, conversation_request as chatgpt_conversation_request,context_request as ai_context_request,bridge_context

from .ai_chat_bridge import status as ai_chat_status,ask as ai_chat_ask,test_connection as ai_chat_test_connection
import sys as _sys
from .routes import OwnerConfirmRequest, register_all as _register_all_routes
from .source_adapters import make_collector_stop_event

_adapter_stop=make_collector_stop_event("hermes")

_codex_adapter_stop=make_collector_stop_event("codex")

_doubao_adapter_stop=make_collector_stop_event("doubao")

_dsh_adapter_stop=make_collector_stop_event("dsh")

_claude_adapter_stop=make_collector_stop_event("claude")

_cursor_adapter_stop=make_collector_stop_event("cursor")

_four_adapter_stop=make_collector_stop_event("four_local")

_governance_stop=threading.Event()

_evidence_stop=threading.Event()

_workspace_workers_lock=threading.RLock()

OWNER_COOKIE="jiedu_owner_session"

CHALLENGE_COOKIE="jiedu_protection_challenge"

def _workspace_workers(app):
    from .knowledge_governance import run as governance
    specs=[('knowledge-governance-snapshot',governance,(60.0,_governance_stop),_governance_stop)]
    if not app.state.update_test_mode:
        from .evidence_updates import run as evidence
        from .hermes_session_adapter import run as hermes
        from .codex_source_adapter import run as codex
        from .doubao_session_adapter import run as doubao
        from .dsh_source_adapter import run as dsh
        from .claude_source_adapter import run as claude
        from .cursor_source_adapter import run as cursor
        from .four_local_collectors import run as four_collectors
        specs.extend([('evidence-update-worker',evidence,(_evidence_stop,),_evidence_stop),
            ('hermes-session-adapter',hermes,(5.0,_adapter_stop),_adapter_stop),
            ('codex-source-adapter',codex,(10.0,_codex_adapter_stop),_codex_adapter_stop),
            ('doubao-session-adapter',doubao,(5.0,_doubao_adapter_stop),_doubao_adapter_stop),
            ('dsh-source-adapter',dsh,(5.0,_dsh_adapter_stop),_dsh_adapter_stop),
            ('claude-source-adapter',claude,(10.0,_claude_adapter_stop),_claude_adapter_stop),
            ('cursor-source-adapter',cursor,(10.0,_cursor_adapter_stop),_cursor_adapter_stop),
            ('four-local-collectors',four_collectors,(10.0,_four_adapter_stop),_four_adapter_stop)])
    return specs

def _start_workspace_workers(app):
    with _workspace_workers_lock:
        if not active_workspace().initialized:return
        for name,target,args,event in _workspace_workers(app):
            current=[worker for worker in app.state.update_workers if worker.name==name and worker.is_alive()]
            if event.is_set():
                # A live thread may already be in its final cleanup. Keep its
                # stop signal set until it truly exits before starting a successor.
                for worker in current:worker.join()
            elif current:
                continue
            event.clear()
            worker=threading.Thread(target=target,args=args,daemon=True,name=name)
            worker.start();app.state.update_workers.append(worker)

def _stop_workspace_workers(app):
    with _workspace_workers_lock:
        for event in (_adapter_stop,_codex_adapter_stop,_doubao_adapter_stop,
                      _dsh_adapter_stop,_claude_adapter_stop,_cursor_adapter_stop,_four_adapter_stop,_governance_stop,_evidence_stop):event.set()


def _quiesce_workspace_workers(app, *, timeout: float = 15.0) -> list[str]:
    """Stop workspace workers, bounded-join OUTSIDE _workspace_workers_lock, then prune exited threads."""
    _stop_workspace_workers(app)
    with _workspace_workers_lock:
        workers = list(getattr(app.state, "update_workers", []) or [])
    deadline = time.monotonic() + max(0.0, float(timeout))
    current = threading.current_thread()
    for worker in workers:
        if worker is current or not worker.is_alive():
            continue
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            break
        worker.join(timeout=remaining)
    still_alive = [worker.name for worker in workers if worker.is_alive()]
    with _workspace_workers_lock:
        tracked = getattr(app.state, "update_workers", None)
        if isinstance(tracked, list):
            tracked[:] = [worker for worker in tracked if worker.is_alive()]
    return still_alive

class _SnapshotCache:
    """Per-workspace snapshot cache supporting both sync short-TTL and Stale-While-Revalidate (SWR)."""
    def __init__(self, default_ttl: float = 4.0, default_fresh_ttl: float = 12.0, *, max_entries: int = 128):
        self.default_ttl = default_ttl
        self.default_fresh_ttl = default_fresh_ttl
        self.max_entries = max_entries
        self._guard = threading.Lock()
        self._entries: dict[tuple[str, str], tuple[float, object]] = {}
        self._refreshing: set[tuple[str, str]] = set()
        self._flight_locks: dict[tuple[str, str], threading.Lock] = {}
        self._gen = 0
        self._stop = threading.Event()
        self._threads: list[threading.Thread] = []

    def _flight(self, key: tuple[str, str]) -> threading.Lock:
        with self._guard:
            lock = self._flight_locks.get(key)
            if lock is None:
                lock = threading.Lock()
                self._flight_locks[key] = lock
            return lock

    def _compute(self, scope_key: str, name: str, builder, *, reuse_fresh_ttl: float | None = None):
        import copy as _copy
        cache_key = (scope_key, name)
        with self._flight(cache_key):
            if reuse_fresh_ttl is not None and reuse_fresh_ttl > 0:
                now_m = time.monotonic()
                with self._guard:
                    hit = self._entries.get(cache_key)
                    if hit is not None and (now_m - hit[0]) < reuse_fresh_ttl:
                        return _copy.deepcopy(hit[1])
            with self._guard:
                start_gen = self._gen
            value = builder()
            with self._guard:
                if self._gen == start_gen and not self._stop.is_set():
                    if len(self._entries) >= self.max_entries:
                        self._entries.clear()
                    self._entries[cache_key] = (time.monotonic(), _copy.deepcopy(value))
            return value

    def _register_thread(self, t: threading.Thread, workers: list | None = None):
        with self._guard:
            self._threads = [x for x in self._threads if x.is_alive()]
            self._threads.append(t)
        if workers is not None:
            with _workspace_workers_lock:
                workers[:] = [x for x in workers if x.is_alive() or not str(getattr(x, "name", "")).startswith("swr-")]
                workers.append(t)

    def get_or_compute(self, scope_key: str, name: str, builder, *, ttl: float | None = None, force_refresh: bool = False, min_ts: float | None = None):
        import copy as _copy
        ttl_s = self.default_ttl if ttl is None else max(0.0, float(ttl))
        cache_key = (scope_key, name)
        now_m = time.monotonic()
        if not force_refresh and ttl_s > 0:
            with self._guard:
                hit = self._entries.get(cache_key)
                if hit is not None and (now_m - hit[0]) < ttl_s and (min_ts is None or hit[0] > min_ts):
                    return _copy.deepcopy(hit[1])
        with self._flight(cache_key):
            now_m = time.monotonic()
            with self._guard:
                if not force_refresh and ttl_s > 0:
                    hit = self._entries.get(cache_key)
                    if hit is not None and (now_m - hit[0]) < ttl_s and (min_ts is None or hit[0] > min_ts):
                        return _copy.deepcopy(hit[1])
                start_gen = self._gen
            value = builder()
            with self._guard:
                if self._gen == start_gen and not self._stop.is_set():
                    if len(self._entries) >= self.max_entries:
                        self._entries.clear()
                    self._entries[cache_key] = (time.monotonic(), _copy.deepcopy(value))
            return value

    def warm_async(self, scope_key: str, name: str, builder, *, workers: list | None = None, thread_name: str | None = None) -> bool:
        cache_key = (scope_key, name)
        t_ref: list[threading.Thread] = []

        with self._guard:
            if self._stop.is_set() or cache_key in self._refreshing:
                return False
            self._refreshing.add(cache_key)
            start_gen = self._gen

            def _run():
                try:
                    with self._guard:
                        if self._stop.is_set() or self._gen != start_gen:
                            return
                    self._compute(scope_key, name, builder)
                except Exception:
                    pass
                finally:
                    with self._guard:
                        self._refreshing.discard(cache_key)

            t = threading.Thread(target=_run, daemon=True, name=thread_name or f"swr-refresh-{name}")
            self._threads = [x for x in self._threads if x.is_alive()]
            self._threads.append(t)
            t_ref.append(t)
        if workers is not None:
            with _workspace_workers_lock:
                workers[:] = [x for x in workers if x.is_alive() or not str(getattr(x, "name", "")).startswith("swr-")]
                workers.append(t_ref[0])
        t_ref[0].start()
        return True

    def warm_sequence(self, tasks: list[tuple[str, str, object]], *, workers: list | None = None, thread_name: str = "swr-warmup") -> bool:
        if not tasks:
            return False

        t_ref: list[threading.Thread] = []
        with self._guard:
            if self._stop.is_set():
                return False
            seq_gen = self._gen

            def _run():
                for scope_key, name, builder in tasks:
                    cache_key = (scope_key, name)
                    with self._guard:
                        if self._stop.is_set() or self._gen != seq_gen:
                            return
                        if cache_key in self._refreshing:
                            continue
                        self._refreshing.add(cache_key)
                    try:
                        with self._guard:
                            if self._stop.is_set() or self._gen != seq_gen:
                                return
                        self._compute(scope_key, name, builder)
                    except Exception:
                        pass
                    finally:
                        with self._guard:
                            self._refreshing.discard(cache_key)

            t = threading.Thread(target=_run, daemon=True, name=thread_name)
            self._threads = [x for x in self._threads if x.is_alive()]
            self._threads.append(t)
            t_ref.append(t)
        if workers is not None:
            with _workspace_workers_lock:
                workers[:] = [x for x in workers if x.is_alive() or not str(getattr(x, "name", "")).startswith("swr-")]
                workers.append(t_ref[0])
        t_ref[0].start()
        return True

    def get_swr(self, scope_key: str, name: str, builder, *, fresh_ttl: float | None = None, force_refresh: bool = False, workers: list | None = None, bg_builder=None):
        import copy as _copy
        f_ttl = self.default_fresh_ttl if fresh_ttl is None else max(0.0, float(fresh_ttl))
        cache_key = (scope_key, name)
        now_m = time.monotonic()
        if not force_refresh and f_ttl > 0:
            with self._guard:
                hit = self._entries.get(cache_key)
            if hit is not None:
                if (now_m - hit[0]) < f_ttl:
                    return _copy.deepcopy(hit[1])
                refresh_fn = bg_builder(hit[0]) if callable(bg_builder) else builder
                self.warm_async(scope_key, name, refresh_fn, workers=workers)
                return _copy.deepcopy(hit[1])
        return self._compute(scope_key, name, builder, reuse_fresh_ttl=None if force_refresh else f_ttl)

    def invalidate(self, name: str | None = None, *, prefix: str | None = None):
        with self._guard:
            self._gen += 1
            if name is None and prefix is None:
                self._entries.clear()
            else:
                for k in [
                    k for k in self._entries
                    if (name is not None and k[1] == name)
                    or (prefix is not None and k[1].startswith(prefix))
                ]:
                    self._entries.pop(k, None)

    def close(self, timeout: float = 1.5) -> list[str]:
        self._stop.set()
        with self._guard:
            threads = list(self._threads)
        deadline = time.monotonic() + max(0.0, float(timeout))
        for t in threads:
            if not t.is_alive() or t is threading.current_thread():
                continue
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                break
            t.join(timeout=remaining)
        with self._guard:
            self._threads = [x for x in self._threads if x.is_alive()]
            still_alive = [str(getattr(x, "name", "") or "swr-thread") for x in self._threads]
            if not self._threads and len(self._flight_locks) > 64:
                self._flight_locks = {k: v for k, v in self._flight_locks.items() if v.locked()}
        self._stop.clear()
        return still_alive

class _WikiAsyncSnapshot:
    """Stale-while-revalidate Wiki status snapshot with generation guard and managed threads."""
    def __init__(self, fresh_ttl: float = 12.0, stale_ttl: float = 60.0):
        self.fresh_ttl = fresh_ttl
        self.stale_ttl = stale_ttl
        self._guard = threading.Lock()
        self._entries: dict[str, tuple[float, dict]] = {}
        self._refreshing: set[str] = set()
        self._flight_locks: dict[str, threading.Lock] = {}
        self._gen = 0
        self._stop = threading.Event()
        self._threads: list[threading.Thread] = []

    def _flight(self, ws_key: str) -> threading.Lock:
        with self._guard:
            lock = self._flight_locks.get(ws_key)
            if lock is None:
                lock = threading.Lock()
                self._flight_locks[ws_key] = lock
            return lock

    def _compute(self, ws_key: str, builder) -> dict:
        import copy as _copy
        with self._flight(ws_key):
            with self._guard:
                start_gen = self._gen
            value = builder()
            with self._guard:
                if self._gen == start_gen and not self._stop.is_set():
                    if len(self._entries) > 16:
                        self._entries.clear()
                    self._entries[ws_key] = (time.monotonic(), _copy.deepcopy(value))
            return value

    def warm_async(self, ws_key: str, builder, *, workers: list | None = None):
        t_ref: list[threading.Thread] = []
        with self._guard:
            if self._stop.is_set() or ws_key in self._refreshing:
                return False
            self._refreshing.add(ws_key)
            start_gen = self._gen

            def _run():
                try:
                    with self._guard:
                        if self._stop.is_set() or self._gen != start_gen:
                            return
                    self._compute(ws_key, builder)
                except Exception:
                    pass
                finally:
                    with self._guard:
                        self._refreshing.discard(ws_key)

            t = threading.Thread(target=_run, daemon=True, name="wiki-status-warmup")
            self._threads = [x for x in self._threads if x.is_alive()]
            self._threads.append(t)
            t_ref.append(t)
        if workers is not None:
            workers.append(t_ref[0])
        t_ref[0].start()
        return True

    def get(self, ws_key: str, builder, *, force_refresh: bool = False) -> dict:
        import copy as _copy
        now_m = time.monotonic()
        if not force_refresh:
            with self._guard:
                hit = self._entries.get(ws_key)
            if hit is not None:
                age = now_m - hit[0]
                if age < self.fresh_ttl:
                    return _copy.deepcopy(hit[1])
                if age < self.stale_ttl:
                    self.warm_async(ws_key, builder)
                    return _copy.deepcopy(hit[1])
        return self._compute(ws_key, builder)

    def invalidate(self, ws_key: str | None = None):
        with self._guard:
            self._gen += 1
            if ws_key is None:
                self._entries.clear()
            else:
                self._entries.pop(ws_key, None)

    def close(self, timeout: float = 1.0) -> list[str]:
        self._stop.set()
        with self._guard:
            threads = list(self._threads)
        deadline = time.monotonic() + max(0.0, float(timeout))
        for t in threads:
            if not t.is_alive() or t is threading.current_thread():
                continue
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                break
            t.join(timeout=remaining)
        with self._guard:
            self._threads = [x for x in self._threads if x.is_alive()]
            still_alive = [str(getattr(x, "name", "") or "wiki-status-warmup") for x in self._threads]
            if not self._threads and len(self._flight_locks) > 32:
                self._flight_locks = {k: v for k, v in self._flight_locks.items() if v.locked()}
        self._stop.clear()
        return still_alive

_STATUS_CACHE = _SnapshotCache(default_ttl=4.0)

_WIKI_SNAPSHOT = _WikiAsyncSnapshot(fresh_ttl=12.0, stale_ttl=60.0)

def _invalidate_status_caches():
    _STATUS_CACHE.invalidate()

_WORKSPACE_STATE_ATTRS = (
    "protection_control",
    "knowledge_objects",
    "knowledge_object_jobs",
    "client_registry",
    "client_permissions",
    "client_pairings",
    "selected_folders",
    "butler_network",
    "local_butler",
    "butler_models",
)


def _build_workspace_state(context, *, test_mode: bool = False, start_workers: bool = True) -> dict:
    """Build an isolated workspace service bundle without mutating app.state.

    When ``start_workers=False`` (PREPARE phase), no background threads are started
    and ``recover_index_writer()`` is NOT invoked so target write-lock state stays untouched.
    """
    if context is None or not context.initialized:
        raise ValueError("尚未选择或初始化工作区")
    bundle: dict[str, object] = {"context": context, "activated": False}
    try:
        with workspace_override(context):
            from .protection_control import ProtectionLifecycleManager
            manager = ProtectionLifecycleManager(
                context,
                settings_path=local_path("protection-control.json"),
                default_auto_lock_seconds=int(os.environ.get("KNOWLEDGE_BRIDGE_PROTECTION_AUTO_LOCK_SECONDS", "0")),
                owner_session_seconds=int(os.environ.get("KNOWLEDGE_BRIDGE_OWNER_SESSION_SECONDS", "3" if test_mode else "600")),
                minimum_auto_lock_seconds=1 if test_mode else 60,
                failure_delay_base=.02 if test_mode else .35,
                device_mode=True,
            )
            bundle["protection_control"] = manager
            knowledge_objects = KnowledgeObjectService(context, manager.provider)
            manager.on_session_end = knowledge_objects._previews.clear
            bundle["knowledge_objects"] = knowledge_objects
            knowledge_object_jobs = KnowledgeObjectJobManager(knowledge_objects)
            bundle["knowledge_object_jobs"] = knowledge_object_jobs
            from .client_access import ClientIdentityRegistry, ClientPermissionService
            client_registry = ClientIdentityRegistry(context)
            client_permissions = ClientPermissionService(client_registry)
            bundle["client_registry"] = client_registry
            bundle["client_permissions"] = client_permissions
            from .client_pairing import PairingTransactionManager
            client_pairings = PairingTransactionManager(client_registry, client_permissions)
            bundle["client_pairings"] = client_pairings
            from .local_butler import LocalButler
            from .butler_tools import ProductTools
            from .bounded_files import SelectedFolders
            from .butler_network import WebSettings
            selected_folders = SelectedFolders(context, client_permissions)
            butler_network = WebSettings(context)
            bundle["selected_folders"] = selected_folders
            bundle["butler_network"] = butler_network
            product_tools = ProductTools(
                context,
                objects=knowledge_objects,
                object_jobs=knowledge_object_jobs,
                folders=selected_folders,
                network=butler_network,
            )
            butler = LocalButler(
                context,
                permissions=client_permissions,
                tool_registry=product_tools,
                start_worker=False,
            )
            bundle["local_butler"] = butler
            from .butler_model_manager import ModelManager
            butler_models = ModelManager(context, butler.runtime)
            bundle["butler_models"] = butler_models
            # Explicitly capture this bundle's butler instance; never bounce through app.state.
            butler_models.on_change.append(butler._provider_changed)
            product_tools.snapshot = butler.snapshot
            selected_folders.on_change.append(lambda key, b=butler: b._permissions_changed('*'))
            butler_network.on_change.append(butler._provider_changed)
            product_tools.add(
                'runtime_status',
                '读取查询时的真实运行状态',
                'state',
                {},
                lambda args, check, b=butler: b.snapshot(),
                'formal',
            )
        if start_workers:
            _activate_workspace_state(bundle, test_mode=test_mode)
    except BaseException:
        _retire_workspace_state(bundle)
        raise
    return bundle


def _apply_workspace_state(app, bundle: dict | None) -> None:
    """Atomically assign workspace-bound services onto app.state."""
    for key in _WORKSPACE_STATE_ATTRS:
        setattr(app.state, key, bundle.get(key) if isinstance(bundle, dict) else None)


def _activate_workspace_state(bundle: dict | None, *, test_mode: bool = False) -> dict | None:
    """Start workspace-scoped recovery and background workers after state is committed."""
    if not isinstance(bundle, dict) or bundle.get("activated"):
        return bundle
    context = bundle.get("context")
    cm = workspace_override(context) if context is not None else None
    if cm is not None:
        cm.__enter__()
    try:
        from .core import recover_index_writer
        recover_index_writer()
        manager = bundle.get("protection_control")
        if manager is not None:
            manager.start_auto_lock_worker(.1 if test_mode else 30.0)
        butler = bundle.get("local_butler")
        if butler is not None:
            butler.start_background()
        bundle["activated"] = True
    finally:
        if cm is not None:
            cm.__exit__(None, None, None)
    return bundle


def _capture_workspace_state(app) -> dict:
    """Snapshot currently attached workspace services from app.state."""
    captured: dict[str, object] = {"context": active_workspace()}
    for key in _WORKSPACE_STATE_ATTRS:
        captured[key] = getattr(app.state, key, None)
    return captured


def _retire_workspace_state(bundle: dict | None) -> list[str]:
    """Close model downloads, local butler, and protection lifecycle for a retired workspace."""
    if not isinstance(bundle, dict):
        return []
    errors: list[str] = []
    for key in ("butler_models", "local_butler", "protection_control"):
        service = bundle.get(key)
        if service is None:
            continue
        try:
            service.close()
        except Exception as exc:
            errors.append(f"{key}: {type(exc).__name__}: {exc}")
    knowledge_objects = bundle.get("knowledge_objects")
    previews = getattr(knowledge_objects, "_previews", None) if knowledge_objects is not None else None
    if previews is not None and hasattr(previews, "clear"):
        try:
            previews.clear()
        except Exception as exc:
            errors.append(f"knowledge_objects._previews: {type(exc).__name__}: {exc}")
    bundle["activated"] = False
    return errors


@asynccontextmanager
async def lifespan(app):
    global _online_updater
    _online_updater=None
    workers=[]
    app.state.update_workers=workers
    app.state.update_test_mode=os.environ.get('KNOWLEDGE_BRIDGE_PROTECTION_TEST_MODE')=='1'
    from .update_web import WebUpdateCoordinator
    from .workspace_switch import WorkspaceSwitchCoordinator
    from .extension_manager import ExtensionManager
    from .workspace import PROGRAM_ROOT as _EXT_PROGRAM_ROOT
    app.state.update_coordinator=WebUpdateCoordinator(app,active_workspace(),
        lambda:_stop_workspace_workers(app),lambda:_start_workspace_workers(app))
    app.state.workspace_switch=WorkspaceSwitchCoordinator(app)
    app.state.extension_manager=ExtensionManager(_EXT_PROGRAM_ROOT,
        mutation_token=getattr(app.state.update_coordinator,'mutation_token',None))
    if active_workspace().initialized:
        ws = active_workspace()
        bundle = _build_workspace_state(ws, test_mode=app.state.update_test_mode, start_workers=False)
        _apply_workspace_state(app, bundle)
        _activate_workspace_state(bundle, test_mode=app.state.update_test_mode)
        _start_workspace_workers(app)
        if not app.state.update_test_mode:
            ws_snap = active_workspace()
            ws_key_snap = str(ws_snap.root.resolve())
            _WIKI_SNAPSHOT.warm_async(ws_key_snap, lambda: _build_wiki_status_snapshot(ws_snap), workers=workers)
            _STATUS_CACHE.warm_sequence([
                (ws_key_snap, 'knowledge_base', _build_knowledge_base_snapshot),
                (ws_key_snap, 'knowledge_base_recent:56', lambda: _build_knowledge_base_recent_snapshot(ws_snap.root, 20, 56)),
                (ws_key_snap, 'session_archives_all', list_all_archive_summaries),
            ], workers=workers, thread_name="swr-warmup-home")
            reg_snap = app.state.client_registry
            perm_snap = app.state.client_permissions
            mgr_snap = app.state.protection_control
            pair_snap = app.state.client_pairings
            _STATUS_CACHE.warm_sequence([
                (ws_key_snap, 'local_sources_status', lambda: _build_local_sources_status_snapshot(reg_snap, perm_snap, mgr_snap, ws_key_snap)),
                (ws_key_snap, 'client_access_status', lambda: _build_client_access_status_snapshot(reg_snap, perm_snap, mgr_snap, pair_snap, ws_key_snap)),
            ], workers=workers, thread_name="swr-warmup-sources")
    # Isolated protection fixtures never contact the real release channel.
    if not app.state.update_test_mode:
        _update_service().startup_check()
        app.state.extension_manager.start_background_adoption()
    yield
    switch_coord=getattr(app.state,'workspace_switch',None)
    if switch_coord is not None:switch_coord.close(timeout=5.0)
    ext_mgr=getattr(app.state,'extension_manager',None)
    if ext_mgr is not None:ext_mgr.close(timeout=3.0)
    _STATUS_CACHE.close()
    _WIKI_SNAPSHOT.close()
    if _online_updater:_online_updater.close()
    _retire_workspace_state(_capture_workspace_state(app))
    _adapter_stop.set();_codex_adapter_stop.set();_doubao_adapter_stop.set();_dsh_adapter_stop.set();_claude_adapter_stop.set();_cursor_adapter_stop.set();_four_adapter_stop.set();_governance_stop.set();_evidence_stop.set()
    for worker in list(getattr(app.state,'update_workers',workers)):worker.join(timeout=3)

app=FastAPI(title="界渡",docs_url="/api/docs",lifespan=lifespan)

@app.exception_handler(HTTPException)
async def redacted_http_error(request:Request,exc:HTTPException):
    detail=redact(exc.detail)
    return JSONResponse(status_code=exc.status_code,content={"detail":detail},headers=exc.headers)

_WORKSPACE_FREE_API_PATHS={
    "/api/health", "/api/knowledge-base", "/api/knowledge-base/select-folder",
    "/api/knowledge-base/connect", "/api/knowledge-base/initialize",
    "/api/knowledge-base/import-diagnostic", "/api/lifecycle/status", "/api/lifecycle/restart",
    "/api/bridge/settings", "/api/docs", "/api/openapi.json",
}

_LOCAL_ADMIN_MUTATIONS=(
    '/api/butler', '/api/software-update', '/api/extensions',
    '/api/lifecycle/', '/api/bridge/settings', '/api/local-ai/',
    '/api/memory/interfaces/', '/api/memory/governance',
    '/api/codex-archive/', '/api/hermes-archive/',
)

def _is_workspace_switch_post(path:str,method:str)->bool:
    return method=='POST' and path=='/api/knowledge-base/switch'


def _is_workspace_switch_status(path:str,method:str)->bool:
    prefix='/api/knowledge-base/switch/'
    return method in {'GET','HEAD'} and path.startswith(prefix) and '/' not in path[len(prefix):] and bool(path[len(prefix):])


def _switch_coordinator(target_app=None):
    target_app=target_app or app
    coord=getattr(target_app.state,'workspace_switch',None)
    if coord is None:
        from .workspace_switch import WorkspaceSwitchCoordinator
        coord=WorkspaceSwitchCoordinator(target_app)
        target_app.state.workspace_switch=coord
    return coord


@app.middleware("http")
async def workspace_boundary(request:Request,call_next):
    path=request.url.path.rstrip("/") or "/"
    update_path=path=='/api/software-update' or path.startswith('/api/software-update/')
    ext_path=path=='/api/extensions' or path.startswith('/api/extensions/')
    switch_status_path=_is_workspace_switch_status(path,request.method)
    switch_path=_is_workspace_switch_post(path,request.method) or switch_status_path
    image_upload=(request.method=='POST' and bool(re.fullmatch(r'/api/butler/sessions/[a-f0-9]{32}/attachments',path)))
    if path.startswith('/api/butler/') and request.method=='POST':
        limit=(8 if image_upload else 3)*1024*1024
        try:declared=int(request.headers.get('content-length','0'))
        except ValueError:return JSONResponse(status_code=400,content={'detail':'请求长度无效'})
        if declared>limit:return JSONResponse(status_code=413,content={'detail':'文件超过单个8MiB上限' if image_upload else '请求超过3MiB，请缩短本轮输入；模型上下文容量不等于单次HTTP上传大小'})
        body=bytearray()
        async for chunk in request.stream():
            if len(body)+len(chunk)>limit:return JSONResponse(status_code=413,content={'detail':'文件超过单个8MiB上限' if image_upload else '请求超过3MiB，请缩短本轮输入'})
            body.extend(chunk)
        request._body=bytes(body)

    if path.startswith("/api") and not update_path and not ext_path and not switch_status_path and path not in _WORKSPACE_FREE_API_PATHS and not active_workspace().initialized:
        return JSONResponse(status_code=409,content={
            "status":"workspace_required", "error":"workspace_not_initialized",
            **workspace_runtime_status(),
        })
    if path.startswith("/api") and not update_path and not ext_path and not switch_status_path and path not in _WORKSPACE_FREE_API_PATHS and not getattr(app.state,"knowledge_objects",None):
        return JSONResponse(status_code=409,content={"error":"workspace_restart_required","message":"工作区已初始化，请重启并加载后继续"})
    if request.method=='POST' and (path.startswith('/api/memory/candidates') or path.startswith('/api/memory/writer')):
        try:_same_origin(request);_owner(request,refresh=True)
        except HTTPException as exc:return JSONResponse(status_code=exc.status_code,content={'detail':exc.detail})
    if request.method=='POST' and path.startswith('/api/sessions/'):
        try:_same_origin(request);_owner(request,refresh=True)
        except HTTPException as exc:return JSONResponse(status_code=exc.status_code,content={'detail':exc.detail})
    if request.method=='POST' and path.startswith(_LOCAL_ADMIN_MUTATIONS):
        no_store_headers={"Cache-Control":"no-store, max-age=0","Pragma":"no-cache","X-Content-Type-Options":"nosniff"} if ext_path else None
        try:
            _same_origin(request,allow_image_upload=image_upload)
            if getattr(app.state,'protection_control',None):
                _owner(request,refresh=True)
            else:
                # Initial setup has no workspace or data key yet. The OS peer,
                # same origin and non-simple custom header form its bootstrap.
                from .windows_trust import verify_current_user_peer
                if request.headers.get('x-jiedu-local-action')!='1' or request.headers.get('forwarded') or request.headers.get('x-forwarded-for'):
                    raise HTTPException(403,'需要本机界面操作')
                verify_current_user_peer(request.scope.get('client'),request.scope.get('server'))
        except HTTPException as exc:return JSONResponse(status_code=exc.status_code,content={'detail':exc.detail},headers=no_store_headers)
        except OSError:return JSONResponse(status_code=403,content={'detail':'本机 Windows 身份未通过核验'},headers=no_store_headers)
    response=await call_next(request)
    if request.method in {'POST','PUT','PATCH','DELETE'} and response.status_code<400:
        if path.startswith(('/api/protection','/api/client-access','/api/local-ai','/api/local-sources','/api/local-chat-collectors','/api/codex-archive','/api/hermes-archive','/api/knowledge-base','/api/memory/projects','/api/bridge/settings','/api/extensions')):
            _invalidate_status_caches()
        elif path.startswith(('/api/sessions','/api/session-archives','/api/original-archives','/api/memory/raw-conversations')):
            _STATUS_CACHE.invalidate(prefix='session_archives')
            _STATUS_CACHE.invalidate(prefix='knowledge_base')
            if path.startswith('/api/original-archives/official-export/import'):
                _STATUS_CACHE.invalidate(prefix='local_sources')
                _WIKI_SNAPSHOT.invalidate()
        elif path.startswith(('/api/memory/writer','/api/memory/candidates','/api/memory/manual-extraction','/api/memory/automatic-extraction','/api/memory/core-bootstrap','/api/prompt-workflow/startup','/api/knowledge-objects','/api/wiki')):
            _STATUS_CACHE.invalidate(prefix='knowledge_base')
        if path.startswith(('/api/wiki','/api/memory/candidates','/api/memory/writer','/api/memory/projects','/api/protection','/api/client-access')):
            _WIKI_SNAPSHOT.invalidate()
    if (path.startswith("/api/protection") or path.startswith("/api/client-access") or
        path.startswith("/api/local-ai") or path.startswith("/api/local-sources") or path.startswith("/api/memory") or path.startswith('/api/wiki') or
        path.startswith("/api/session") or path.startswith("/api/original-archives") or path.startswith('/api/codex-archive') or path.startswith('/api/hermes-archive') or
        path.startswith('/api/butler') or update_path or ext_path or switch_path or path.startswith("/api/knowledge-objects") or path.startswith('/api/search') or path.startswith('/api/document')):
        response.headers["Cache-Control"]="no-store, max-age=0"
        response.headers["Pragma"]="no-cache"
        response.headers["X-Content-Type-Options"]="nosniff"
    return response

@app.middleware('http')
async def update_admission_boundary(request:Request,call_next):
    path=request.url.path.rstrip('/') or '/'
    coordinator=getattr(app.state,'update_coordinator',None)
    switch_coord=getattr(app.state,'workspace_switch',None)
    is_switch_post=_is_workspace_switch_post(path,request.method)
    is_switch_status=_is_workspace_switch_status(path,request.method)
    if path.startswith('/api') and switch_coord is not None and switch_coord.in_commit_window():
        if path!='/api/health' and not is_switch_status:
            ext_headers={'Pragma':'no-cache','X-Content-Type-Options':'nosniff'} if (path=='/api/extensions' or path.startswith('/api/extensions/')) else {}
            return JSONResponse(
                status_code=503,
                content={'error':'workspace_switching','message':'正在切换知识库，请稍后重试'},
                headers={'Retry-After':'1','Cache-Control':'no-store, max-age=0',**ext_headers},
            )
    exempt=(not path.startswith('/api') or path=='/api/health' or
        is_switch_post or is_switch_status or
        path=='/api/software-update' or path.startswith(('/api/software-update/','/api/protection/')) or
        (request.method in {'GET','HEAD'} and path=='/api/extensions') or
        path.endswith('/cancel') or (request.method in {'GET','HEAD'} and ('/jobs/' in path or '/tasks/' in path)))
    if not coordinator or exempt:return await call_next(request)
    if not coordinator.admission.enter():
        holder=coordinator.mutation_token.holder() if hasattr(coordinator,'mutation_token') else None
        ext_headers={'Pragma':'no-cache','X-Content-Type-Options':'nosniff'} if (path=='/api/extensions' or path.startswith('/api/extensions/')) else {}
        if holder and holder.get('owner')=='workspace_switch':
            return JSONResponse(
                status_code=503,
                content={'error':'workspace_switching','message':'正在切换知识库，请稍后重试'},
                headers={'Retry-After':'1','Cache-Control':'no-store, max-age=0',**ext_headers},
            )
        return JSONResponse(status_code=503,content={'error':'update_preparing',
            'message':'正在准备更新，当前任务完成后会自动继续。可在更新提示中取消本次更新。'},
            headers={'Retry-After':'2',**(({'Cache-Control':'no-store, max-age=0',**ext_headers}) if ext_headers else {})})
    try:return await call_next(request)
    finally:coordinator.admission.leave()

STATIC=ROOT/"static"; app.mount("/static",StaticFiles(directory=STATIC),name="static")

_online_updater=None

def _update_service():
    global _online_updater
    if _online_updater is None:
        from .online_update import OnlineUpdate
        from .workspace import PROGRAM_ROOT,LOCAL_DATA_ROOT
        coordinator=app.state.update_coordinator
        _online_updater=OnlineUpdate(PROGRAM_ROOT,LOCAL_DATA_ROOT,busy=coordinator.busy,
            quiesce=coordinator.quiesce,resume=coordinator.resume,
            mutation_token=getattr(coordinator,'mutation_token',None))
    return _online_updater

def _updates(request):
    if getattr(request.app.state,'protection_control',None):_owner_read(request)
    else:
        from .windows_trust import verify_current_user_peer
        verify_current_user_peer(request.scope.get('client'),request.scope.get('server'))
    return _update_service()

@app.get('/api/software-update')
def software_update_status(request:Request):return _butler_call(lambda:_updates(request).status())

def _notice_program(request:Request, *, write:bool=False):
    if write:_same_origin(request)
    from .windows_trust import verify_current_user_peer
    from .workspace import PROGRAM_ROOT
    verify_current_user_peer(request.scope.get('client'),request.scope.get('server'))
    return PROGRAM_ROOT

@app.get('/api/update-notice')
def update_notice_status(request:Request):
    from .update_notice import status
    return status(_notice_program(request))

@app.post('/api/update-notice/acknowledge')
def update_notice_acknowledge(request:Request):
    from .update_notice import acknowledge
    return _butler_call(lambda:acknowledge(_notice_program(request,write=True)))

@app.post('/api/update-notice/onboarding-complete')
def update_notice_onboarding_complete(request:Request):
    from .update_notice import complete_onboarding
    return _butler_call(lambda:complete_onboarding(_notice_program(request,write=True)))

@app.post('/api/software-update/{action}')
def software_update_action(action:str,request:Request):
    _same_origin(request)
    if getattr(request.app.state,'protection_control',None):_owner(request,refresh=True)
    if action not in {'check','download','apply','start','remind','cancel','recover'}:raise HTTPException(404,'未知更新操作')
    return _butler_call(lambda:getattr(_updates(request),action)())

class ExtensionRefreshRequest(BaseModel):
    network_mode:str="system_proxy"

class ExtensionInstallRequest(BaseModel):
    network_mode:str="system_proxy"
    restart_failed:bool=False

class ExtensionUninstallRequest(BaseModel):
    owner_confirmed:object=False
    keep_weights:bool=False

def _extensions_service(target_app=None):
    target_app=target_app or app
    mgr=getattr(target_app.state,'extension_manager',None)
    if mgr is None:
        from .extension_manager import ExtensionManager
        from .workspace import PROGRAM_ROOT
        coordinator=getattr(target_app.state,'update_coordinator',None)
        mgr=ExtensionManager(PROGRAM_ROOT,mutation_token=getattr(coordinator,'mutation_token',None))
        target_app.state.extension_manager=mgr
    return mgr

def _extensions_read_auth(request:Request):
    if getattr(request.app.state,'protection_control',None):_owner_read(request)
    else:
        from .windows_trust import verify_current_user_peer
        try:verify_current_user_peer(request.scope.get('client'),request.scope.get('server'))
        except OSError:raise HTTPException(403,'本机 Windows 身份未通过核验') from None

def _extensions_call(call):
    from .extension_manager import ExtensionError
    try:return call()
    except ExtensionError as exc:raise HTTPException(exc.status_code,str(exc)) from None
    except PermissionError as exc:raise HTTPException(403,str(exc)) from None
    except ValueError as exc:raise HTTPException(400,str(exc)) from None
    except ImportError as exc:raise HTTPException(409,f'当前扩展管理操作缺少可选运行依赖：{exc}') from None
    except OSError as exc:raise HTTPException(409,f'本地磁盘或文件访问失败：{exc}') from None

@app.get('/api/extensions')
def extensions_status(request:Request):
    _extensions_read_auth(request)
    return _extensions_call(lambda:_extensions_service(request.app).status())

@app.post('/api/extensions/refresh')
def extensions_refresh(request:Request,payload:ExtensionRefreshRequest|None=Body(default=None)):
    mode=payload.network_mode if payload is not None else "system_proxy"
    return _extensions_call(lambda:_extensions_service(request.app).refresh_manifest(network_mode=mode))

@app.post('/api/extensions/{ext_id}/install')
def extensions_install(ext_id:str,request:Request,payload:ExtensionInstallRequest=Body(default_factory=ExtensionInstallRequest)):
    return _extensions_call(lambda:_extensions_service(request.app).start_install(
        ext_id,network_mode=payload.network_mode,restart_failed=bool(payload.restart_failed)))

@app.post('/api/extensions/{ext_id}/pause')
def extensions_pause(ext_id:str,request:Request):
    return _extensions_call(lambda:_extensions_service(request.app).pause(ext_id))

@app.post('/api/extensions/{ext_id}/cancel')
def extensions_cancel(ext_id:str,request:Request):
    return _extensions_call(lambda:_extensions_service(request.app).cancel(ext_id))

@app.post('/api/extensions/{ext_id}/uninstall')
def extensions_uninstall(ext_id:str,request:Request,payload:ExtensionUninstallRequest=Body(default_factory=ExtensionUninstallRequest)):
    return _extensions_call(lambda:_extensions_service(request.app).uninstall(
        ext_id,owner_confirmed=(payload.owner_confirmed is True),keep_weights=bool(payload.keep_weights)))

@app.get("/")
def home(): return FileResponse(STATIC/"index.html",headers={"Cache-Control":"no-store"})

def _serving_port(request,fallback):
    """The port this request actually reached; the settings value only when unknown."""
    server=request.scope.get("server") if request is not None else None
    return server[1] if isinstance(server,(tuple,list)) and len(server)==2 and isinstance(server[1],int) else fallback

@app.get("/api/health")
def health(request:Request):
    from . import core
    workspace=workspace_runtime_status()
    if workspace["workspace_ready"] and not getattr(app.state,"knowledge_objects",None):
        workspace.update(workspace_ready=False,workspace_state="selected",message="工作区已初始化，请重启并加载后继续")
    table_ready=False
    if workspace["workspace_ready"]:
        try: table_ready=core.table() is not None
        except Exception: pass
    from .bridge_settings import active_console_port, load_settings
    settings=load_settings()
    model_state=core.local_model_status()
    return {"status":"ready","console":"ready","watcher":"external","launch_id":os.environ.get("KNOWLEDGE_BRIDGE_LAUNCH_ID"),"lancedb":"ready" if table_ready else "unavailable","bge_m3":model_state["state"],"vector_model":model_state,"mcp":"ready","environment":"isolated_test" if os.environ.get("KNOWLEDGE_BRIDGE_PROTECTION_TEST_MODE")=="1" else "production","vault":core.VAULT.name if workspace["workspace_ready"] else None,"program_root":str(core.ROOT),"pid":__import__('os').getpid(),"port":_serving_port(request,active_console_port(settings=settings)),"configured_port":settings["console"]["port"],**workspace}

def _protection_manager(request:Request):
    manager=getattr(request.app.state,"protection_control",None)
    if not manager:raise HTTPException(409,"保护层需要已加载的工作区")
    return manager

def _same_origin(request:Request,*,allow_image_upload:bool=False,allow_zip_upload:bool=False):
    origin=(request.headers.get("origin") or "").rstrip("/")
    expected=f"{request.url.scheme}://{request.headers.get('host','')}"
    if request.url.hostname not in {"127.0.0.1","localhost","::1"} or origin!=expected:
        raise HTTPException(403,"请求来源未通过本机同源校验")
    content_type=(request.headers.get("content-type") or "").lower()
    media_type=content_type.split(';',1)[0].strip()
    binary_image=allow_image_upload and media_type in {'image/png','image/jpeg','image/gif','image/webp','application/octet-stream'}
    zip_upload=allow_zip_upload and media_type in {'multipart/form-data','application/zip','application/x-zip-compressed','application/octet-stream'}
    if not content_type.startswith("application/json") and not binary_image and not zip_upload:
        raise HTTPException(415,"保护操作只接受 JSON 请求")
    if request.headers.get('sec-fetch-site') not in {None, 'same-origin'}:
        raise HTTPException(403,'请求不是本机页面的同源操作')

def _csrf(request:Request)->str:
    value=request.headers.get("x-jiedu-csrf")
    if not value:raise HTTPException(403,"操作确认已失效，请刷新页面后重试")
    return value

def _challenge(request:Request,manager):
    from .protection_control import OwnerSessionRequired
    try:
        manager.browser_session(request.cookies.get(OWNER_COOKIE),_csrf(request),require_csrf=True)
        return
    except OwnerSessionRequired:
        pass
    try:manager.require_challenge(request.cookies.get(CHALLENGE_COOKIE),_csrf(request))
    except OwnerSessionRequired:raise HTTPException(403,"操作确认已失效，请刷新页面后重试")

def _cookie(response:JSONResponse,name:str,value:str,max_age:int|None=None):
    response.set_cookie(name,value,max_age=max_age,path="/api",httponly=True,
                        samesite="strict",secure=False)

def _clear_protection_cookies(response:JSONResponse):
    response.delete_cookie(OWNER_COOKIE,path="/api",httponly=True,samesite="strict")
    response.delete_cookie(CHALLENGE_COOKIE,path="/api",httponly=True,samesite="strict")

def _owner(request:Request,*,refresh:bool=False):
    from .protection_control import OwnerSessionRequired
    manager=_protection_manager(request)
    try:return manager.owner_session(request.cookies.get(OWNER_COOKIE),_csrf(request),
                                     require_csrf=True,refresh=refresh)
    except OwnerSessionRequired:raise HTTPException(403,"Owner 会话无效或已过期")

def _owner_read(request:Request):
    manager=_protection_manager(request)
    if not manager.storage_enabled:
        return {"access_mode":"open","storage_enabled":False}
    try:return manager.browser_session(request.cookies.get(OWNER_COOKIE))
    except Exception:raise HTTPException(403,"请在保护与隐私确认本机浏览身份；锁定或服务重启后需要重新确认")

def _formal_source(value:object)->bool:
    path=str(value or "").replace("\\","/")
    return path.startswith(("00_系统/","01_当前状态/","02_项目/","03_知识/"))

def _client_services(request:Request):
    registry=getattr(request.app.state,"client_registry",None)
    permissions=getattr(request.app.state,"client_permissions",None)
    if not registry or not permissions:raise HTTPException(409,"客户端身份服务需要已加载工作区")
    return registry,permissions

def _pairing_service(request:Request):
    service=getattr(request.app.state,"client_pairings",None)
    if not service:raise HTTPException(409,"客户端配对服务需要已加载工作区")
    return service

def _knowledge_object_services(request:Request):
    service=getattr(request.app.state,"knowledge_objects",None)
    jobs=getattr(request.app.state,"knowledge_object_jobs",None)
    if not service or not jobs:raise HTTPException(409,"统一知识对象服务需要已加载工作区")
    return service,jobs

def _http_client_identity(request:Request):
    from .client_access import parse_authorization
    registry,_=_client_services(request)
    claimed,secret=parse_authorization(request.headers.get("authorization"))
    identity=registry.authenticate(claimed,secret)
    if not identity.authenticated:raise HTTPException(401,"客户端认证失败",headers={"WWW-Authenticate":"JieduClient"})
    return identity

def _client_read_verification_current(row,policies,permissions,configuration_current=True,configuration_modified_at=None,*,recent=True):
    last_read=row.get('last_read_at')
    if not last_read or row.get('status')=='revoked' or configuration_current is False:return False
    if not recent and row.get('client_type') in {'antigravity','claude'} and configuration_current is not True:return False
    # Fresh reads and a previously verified pairing answer different questions.
    try:
        age=(datetime.now(timezone.utc)-datetime.fromisoformat(last_read.replace('Z','+00:00'))).total_seconds()
        if age<0 or (recent and age>300):return False
    except (ValueError,TypeError,OverflowError):return False
    # These collectors do not own a readable MCP config file, so also require
    # independent evidence that the application is installed.
    if row.get('client_type') in {'workbuddy','opencode','zcode','kimi'}:
        from .client_installation import state as installation_state
        if installation_state(row['client_type'])!='present':return False
    # The durable Antigravity check already verifies the current entry and secret.
    # Its shared config file can be rewritten without changing this MCP entry.
    if configuration_modified_at and (row.get('client_type')=='cursor' or (recent and row.get('client_type')=='antigravity')):
        try:
            if datetime.fromisoformat(configuration_modified_at)>datetime.fromisoformat(last_read):return False
        except ValueError:return False
    if (row.get('rotated_at') or '')>last_read or (row.get('last_auth_failure_at') or '')>last_read:return False
    if any((policy.get('updated_at') or '')>last_read for policy in policies):return False
    tool=row.get('last_read_tool') or ''
    operation=('context' if tool in {'memory_bootstrap','get_project_state','context_state'} else
               'search' if 'search' in tool else 'read')
    try:
        return permissions._policy(row['internal_id'],KnowledgeScope(row.get('last_read_scope')),
                                   ClientOperation(operation),None)==PolicyDecision.ALLOW
    except (ValueError,TypeError):return False

def _client_configuration_current(row,registry):
    return _client_configuration_evidence(row,registry)['current']

def _client_configuration_evidence(row,registry):
    """Read-only evidence; no installation/process/old read implies a live link."""
    unknown={'current':None,'present':None,'state':'unknown'}
    if row.get('client_type') in {'workbuddy','opencode','zcode','kimi'}:
        # No managed config adapter exists for these clients. A saved pairing or
        # local conversation database is not evidence of a current MCP config.
        from .client_installation import state as installation_state
        return unknown|{'current':False if installation_state(row['client_type'])=='absent' else None}
    if row.get('client_type')=='claude':
        from .claude_extension import delivery_path, inspect_bundle
        try:bundle=inspect_bundle(delivery_path(row['internal_id']))
        except (OSError,ValueError):return unknown|{'state':'unreadable'}
        matches=bool(bundle and bundle['client_id']==row['claimed_id'] and
                     registry.configured_secret_matches(row['internal_id'],bundle['secret']))
        # This verifies the prepared bundle, not whether Claude enabled it.
        return {'current':matches,'present':bool(bundle),'state':'bundle_prepared' if matches else 'unknown'}
    if row.get('client_type') not in {'codex','hermes','dsh','cursor','antigravity'}:return unknown
    from .client_config import ADAPTERS, _entry_identity, _valid_entry
    try:
        adapter=ADAPTERS[row['client_type']]
        path=getattr(adapter,'path',None)
        if isinstance(path,Path) and path.is_file():adapter.validate(path.read_text('utf-8'))
        detected=adapter.detect();entry=detected.get('entry')
        if detected.get('config_exists') is False or entry is None:
            return {'current':False,'present':False,'state':'missing'}
        if isinstance(entry,dict) and entry.get('invalid_existing'):
            return {'current':False,'present':True,'state':'invalid'}
        if isinstance(entry,dict) and (entry.get('enabled') is False or entry.get('disabled') is True):
            return {'current':False,'present':True,'state':'disabled'}
        env=entry.get('env') if isinstance(entry,dict) else None
        secret=env.get('KNOWLEDGE_BRIDGE_CLIENT_SECRET') if isinstance(env,dict) else None
        try:
            matches=bool(_entry_identity(entry)==row['claimed_id'] and _valid_entry(entry,row['claimed_id']) and
                         registry.configured_secret_matches(row['internal_id'],secret))
        except Exception:return unknown|{'present':True,'state':'unreadable'}
        return {'current':matches,'present':True,'state':'valid' if matches else 'mismatch'}
    except FileNotFoundError:return {'current':False,'present':False,'state':'missing'}
    except OSError:return unknown|{'state':'unreadable'}
    except Exception as exc:
        import yaml
        return {'current':False,'present':None,'state':'invalid'} if isinstance(exc,(ValueError,TypeError,AttributeError,yaml.YAMLError)) else unknown

class SettingsRequest(BaseModel): update:dict; check_port:bool=False; owner_confirmed:bool=False

@app.get("/api/lifecycle/status")
def api_lifecycle_status():
    from .bridge_launcher import Launcher
    return Launcher(ROOT).status()

@app.post("/api/lifecycle/{action}")
def api_lifecycle_action(action:str,request:OwnerConfirmRequest):
    if action not in {"stop","restart"}:raise HTTPException(404,"不支持的生命周期操作")
    if not request.owner_confirmed:raise HTTPException(403,"需要Owner确认")
    protection=getattr(app.state,"protection_control",None)
    if protection:protection.lock("service_"+action)
    runtime=local_path("runtime");runtime.mkdir(parents=True,exist_ok=True)
    from .package_layout import python_executable
    pythonw=python_executable(ROOT,windowless=True)
    python=pythonw if pythonw.exists() else python_executable(ROOT)
    log=(runtime/"bridge-lifecycle.log").open("a",encoding="utf-8")
    from .process_runtime import detached_flags
    flags=detached_flags()
    target=knowledge_base_status()
    environment=os.environ.copy()
    # The helper must resolve the just-saved target from machine-local config.
    # Keeping a stale candidate here would restart every module against A again.
    environment.pop("KNOWLEDGE_BRIDGE_VAULT",None)
    environment.pop("KNOWLEDGE_BRIDGE_LAUNCH_ID",None)
    environment.pop("KNOWLEDGE_BRIDGE_CONSOLE_PORT",None)
    environment.pop("KNOWLEDGE_BRIDGE_PROCESS_ROLE",None)
    try:
        subprocess.Popen([str(python),"-m","knowledge_bridge.bridge_launcher",action],cwd=ROOT,stdin=subprocess.DEVNULL,stdout=log,stderr=log,creationflags=flags,close_fds=True,env=environment)
    finally:log.close()
    return {
        "accepted":True,"action":action,
        "message":"界渡正在重启" if action=="restart" else "界渡正在关闭",
        "current_runtime_path":target.get("current_runtime_path"),
        "restart_target_path":target.get("restart_target_path") or target.get("selected_workspace_path"),
        "workspace_id":target.get("workspace_id"),
    }

@app.get("/api/live-acceptance")
def api_live_acceptance():return live_acceptance()

@app.get("/api/bridge/settings")
def api_bridge_settings():return load_settings()

@app.post("/api/bridge/settings")
def api_bridge_settings_update(request:SettingsRequest):
    try:return save_settings(request.update,check_port=request.check_port,owner_confirmed=request.owner_confirmed)
    except PermissionError as e:raise HTTPException(403,str(e))
    except ValueError as e:raise HTTPException(400,str(e))

_register_all_routes(_sys.modules[__name__])
