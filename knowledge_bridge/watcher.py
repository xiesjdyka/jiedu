from collections import deque
import gc,logging,os,threading,time
from pathlib import Path
from watchdog.events import FileSystemEventHandler
from watchdog.observers import Observer
from . import core as _core
from ._lazy_paths import lazy_paths
from .core import is_allowed, rel, recover_index_writer, sync
from .workspace import active_workspace

_paths = lazy_paths(globals(), {"VAULT": lambda _g: _core.VAULT})
_p, __getattr__, __dir__ = _paths.get, _paths.module_getattr, _paths.module_dir

INTERNAL_ROOTS={'.jiedu','.knowledge-bridge','.obsidian','.git','node_modules','__pycache__'}
SCOPE_QUIET_SECONDS=5.0
WATCH_ROOTS=('00_系统','01_当前状态','02_项目','03_知识','90_原始档案','99_收件箱')

def _normalized(path):
    value=os.path.normpath(os.path.abspath(str(path)))
    if value.startswith('\\\\?\\UNC\\'):value='\\\\'+value[8:]
    elif value.startswith('\\\\?\\'):value=value[4:]
    return Path(value)

def _relative(path):return _normalized(path).relative_to(_normalized(_p("VAULT")))

class Handler(FileSystemEventHandler):
    def __init__(self):
        super().__init__();self._pending=set();self._scope_pending=set();self._lock=threading.Lock();self._last_change=0.0;self._scope_last_change=0.0
    def dispatch(self,event):
        try:
            return super().dispatch(event)
        except Exception:
            logging.getLogger(__name__).exception('File event failed; keeping formal paths for retry')
            # An unrelated archive queue failure must not kill the observer's
            # dispatch thread or drop a formal document change.
            for value in (event.src_path,getattr(event,'dest_path',None)):
                if not value:continue
                path=_normalized(value)
                try:parts=_relative(path).parts
                except ValueError:continue
                if path.suffix.lower()=='.md':
                    self._mark_scope(parts)
                    if is_allowed(path):self._add(path)
    def _mark_scope(self,parts):
        if not parts:return
        # Evidence manifests are published from the evidence generation's
        # already-parsed file state.  Re-parsing every long transcript here
        # would duplicate incremental work and periodically consume one core.
        scope=('formal' if parts[0] in {'00_系统','01_当前状态','02_项目','03_知识'} else
               'inbox' if parts[0]=='99_收件箱' else None)
        if scope:
            with self._lock:self._scope_pending.add(scope);self._scope_last_change=time.monotonic()
    def _add(self,path):
        try:relative=_relative(path).as_posix()
        except ValueError:return
        with self._lock:self._pending.add(relative);self._last_change=time.monotonic()
    def on_any_event(self,event):
        if event.event_type not in {"created", "modified", "deleted", "moved"}: return
        # Register evidence before the formal-index exclusions, including folder renames.
        evidence_paths=[]
        passage_paths=[]
        for value in (event.src_path, getattr(event,'dest_path',None)):
            if not value:continue
            try:relative=_relative(value)
            except ValueError:continue
            if not relative.parts or relative.parts[0].casefold() in INTERNAL_ROOTS:continue
            if relative.parts[0]=='90_原始档案':
                # Directory metadata is also modified by archive locks/manifests.
                # Real file changes have their own events; only membership changes
                # require a scope-wide reconciliation (plus the 5-minute fallback).
                if event.is_directory and event.event_type in {'created','deleted','moved'}:evidence_paths.append('*')
                elif relative.suffix.lower()=='.md':evidence_paths.append(relative.as_posix())
            if relative.parts[0] in WATCH_ROOTS:
                if event.is_directory and event.event_type in {'created','deleted','moved'}:
                    passage_paths.append('*')
                elif not event.is_directory and relative.suffix.lower()=='.md':
                    passage_paths.append(relative.as_posix())
        if evidence_paths:
            from .evidence_updates import enqueue
            enqueue(evidence_paths,active_workspace())
        if passage_paths:
            try:
                from .passage_index import enqueue as enqueue_passages
                enqueue_passages(passage_paths,active_workspace())
            except Exception:
                logging.getLogger(__name__).exception('Passage index queue enqueue failed')
        if event.is_directory:return
        p=Path(event.src_path)
        try: parts=_relative(p).parts
        except ValueError: return
        if parts and parts[0].casefold() in INTERNAL_ROOTS:return
        from .continuous_organization import ContinuousOrganizer
        intake=ContinuousOrganizer(active_workspace())
        intake.capture(Path(*parts).as_posix())
        if p.suffix.lower()=='.md':self._mark_scope(parts)
        if event.event_type=='moved' and getattr(event,'dest_path',None):
            destination=_normalized(event.dest_path)
            try:relative=_relative(destination)
            except ValueError:relative=None
            if relative is not None:
                intake.capture(relative.as_posix())
                if destination.suffix.lower()=='.md':self._mark_scope(relative.parts)
        if len(parts)>=2 and parts[0]=="90_原始档案" and parts[1] in {"ChatGPT","Hermes","Codex"}: return
        if p.suffix.lower()==".md" and (is_allowed(p) or event.event_type in {"deleted","moved"}):self._add(p)
        destination=Path(event.dest_path) if event.event_type=="moved" and getattr(event,"dest_path",None) else None
        if destination and destination.suffix.lower()==".md" and is_allowed(destination):self._add(destination)
    def flush(self,force=False):
        with self._lock:
            now=time.monotonic()
            paths=sorted(self._pending) if force or now-self._last_change>=.4 else []
            scopes=sorted(self._scope_pending) if force or now-self._scope_last_change>=SCOPE_QUIET_SECONDS else []
            if not paths and not scopes:return None
        result={'status':'scope_only'}
        if paths:
            from .package_layout import semantic_runtime_available
            if not semantic_runtime_available():
                result={'status':'extension_required','extension':'semantic','message':'未安装语义搜索增强包，当前使用全文段落检索'}
                with self._lock:self._pending.difference_update(paths)
            else:
                try:
                    result=sync(paths=paths,operation="watcher_incremental",lock_timeout=.15)
                except ImportError:
                    result={'status':'extension_required','extension':'semantic','message':'未安装语义搜索增强包，当前使用全文段落检索'}
                if result.get("status")!="index_busy":
                    with self._lock:self._pending.difference_update(paths)
                else:return result
        from .search_scopes import rebuild_scope_stable
        completed=[]
        for scope in scopes:
            snapshot=rebuild_scope_stable(scope,active_workspace())
            if snapshot.get('stable_snapshot'):
                completed.append(scope)
        with self._lock:self._scope_pending.difference_update(completed)
        return result|{'scope_manifests':completed}
def _start_observer(vault: Path, handler: Handler) -> Observer:
    observer = Observer()
    # Subscribe only to user-facing knowledge roots.  Watching the whole vault
    # also receives every LanceDB, audit and runtime write before Handler can
    # reject it, which can saturate one core during an incremental generation.
    for name in WATCH_ROOTS:
        path = vault / name
        if path.is_dir():
            observer.schedule(handler, str(path), recursive=True)
    observer.start()
    return observer


def _stop_observer(observer: Observer | None, handler: Handler, *, flush_timeout: float | None = None) -> bool:
    stopped = True
    if observer is not None:
        observer.stop()
        observer.join(timeout=5.0 if flush_timeout is not None else None)
        stopped = not observer.is_alive()
    deadline = (time.monotonic() + max(0.0, float(flush_timeout))) if flush_timeout is not None else None
    while True:
        try:
            result = handler.flush(force=True)
        except Exception:
            logging.getLogger(__name__).exception('Watcher final flush failed')
            break
        if not result or result.get('status') != 'index_busy':
            break
        if deadline is not None and time.monotonic() >= deadline:
            break
        # An existing writer keeps ownership. Preserve pending paths and
        # wait; the update helper may time out but must never force exit.
        time.sleep(.15)
    return bool(stopped)


def run(stop_event=None):
    # 启动只建立监听，不扫描或重建已有知识库。完整刷新必须由用户明确触发。
    from .process_runtime import publish_process
    from .workspace import load_workspace, local_path, switch_runtime_workspace_isolated
    from .workspace_switch import (
        read_watch_switch_command,
        watch_switch_command_path,
        write_watch_switch_ack,
    )

    if not active_workspace().initialized:
        publish_process("watch", ready=True)
    stop_event = stop_event or threading.Event()
    while not active_workspace().initialized:
        if stop_event.wait(1):
            return
    if stop_event.is_set():
        return
    recover_index_writer()
    handler = Handler()
    vault = Path(_p("VAULT")).resolve()
    observer: Observer | None = _start_observer(vault, handler)
    publish_process("watch", ready=True, vault=vault)

    bridge_dir = Path(__file__).resolve().parents[1]
    quiesced_cmd: dict | None = None
    quiesced_prev_vault: Path = vault
    cmd_missing_since: float | None = None
    handled_ops: deque[str] = deque(maxlen=64)

    try:
        while not stop_event.wait(0.1 if quiesced_cmd is not None else 0.25):
            launch_id = os.environ.get("KNOWLEDGE_BRIDGE_LAUNCH_ID")
            if launch_id:
                local_data = Path(local_path()).resolve()
                cmd_path = watch_switch_command_path(local_data)
                try:
                    cmd = read_watch_switch_command(local_data, launch_id, bridge_dir=bridge_dir)
                    cmd_read_error = False
                except (OSError, ValueError, TypeError):
                    cmd = None
                    cmd_read_error = True
                if quiesced_cmd is None:
                    if cmd and cmd.get("action") == "quiesce" and cmd.get("operation_id") not in handled_ops:
                        quiesce_op = cmd["operation_id"]
                        try:
                            stopped = _stop_observer(observer, handler, flush_timeout=5.0)
                            if not stopped:
                                raise RuntimeError("文件监听线程未能在限定时间内停止")
                            observer = None
                            gc.collect()
                            quiesced_cmd = cmd
                            quiesced_prev_vault = vault
                            cmd_missing_since = None
                            write_watch_switch_ack(local_data, cmd, state="quiesced", vault=vault)
                        except Exception as exc:
                            logging.getLogger(__name__).exception(
                                "Watch hot-switch quiesce failed; keeping previous vault"
                            )
                            quiesced_cmd = None
                            cmd_missing_since = None
                            if observer is None or not observer.is_alive():
                                try:
                                    handler = Handler()
                                    observer = _start_observer(vault, handler)
                                    publish_process("watch", ready=True, vault=vault)
                                except Exception:
                                    logging.getLogger(__name__).exception(
                                        "Watch hot-switch quiesce recovery failed"
                                    )
                            try:
                                write_watch_switch_ack(
                                    local_data, cmd, state="failed", vault=vault, error=str(exc)
                                )
                            except Exception:
                                logging.getLogger(__name__).exception(
                                    "Watch hot-switch quiesce failed ack write failed"
                                )
                            handled_ops.append(quiesce_op)
                        continue
                else:
                    op_id = quiesced_cmd["operation_id"]
                    same_op = bool(cmd is not None and cmd.get("operation_id") == op_id)
                    expired = time.time() >= float(quiesced_cmd.get("expires_at_epoch") or 0.0)
                    if same_op and cmd.get("action") == "commit":
                        try:
                            target_root = Path(cmd["to_vault"]).resolve()
                            target_ctx = load_workspace(target_root)
                            expected_id = cmd.get("to_workspace_id")
                            if expected_id and target_ctx.workspace_id != expected_id:
                                raise ValueError("目标工作区身份与切换指令不一致")
                            os.environ["KNOWLEDGE_BRIDGE_VAULT"] = str(target_root)
                            switch_runtime_workspace_isolated(target_ctx, notify=True)
                            recover_index_writer()
                            vault = target_root
                            handler = Handler()
                            observer = _start_observer(vault, handler)
                            publish_process("watch", ready=True, vault=vault)
                            write_watch_switch_ack(local_data, cmd, state="committed", vault=vault)
                        except Exception as exc:
                            logging.getLogger(__name__).exception("Watch hot-switch commit failed; resuming previous vault")
                            if observer is not None:
                                try:
                                    _stop_observer(observer, handler, flush_timeout=2.0)
                                except Exception:
                                    logging.getLogger(__name__).exception("Stopping partial target observer failed")
                                observer = None
                            try:
                                prev_root = quiesced_prev_vault
                                prev_ctx = load_workspace(prev_root)
                                os.environ["KNOWLEDGE_BRIDGE_VAULT"] = str(prev_root)
                                switch_runtime_workspace_isolated(prev_ctx, notify=True)
                                vault = prev_root
                                handler = Handler()
                                observer = _start_observer(vault, handler)
                                publish_process("watch", ready=True, vault=vault)
                            except Exception:
                                logging.getLogger(__name__).exception("Watch hot-switch fallback resume failed")
                            try:
                                write_watch_switch_ack(local_data, quiesced_cmd, state="failed", vault=vault, error=str(exc))
                            except Exception:
                                logging.getLogger(__name__).exception("Watch hot-switch commit failed ack write failed")
                        handled_ops.append(op_id)
                        quiesced_cmd = None
                        cmd_missing_since = None
                        continue

                    if cmd is not None:
                        cmd_missing_since = None
                        other_op = not same_op
                    else:
                        other_op = False
                        if cmd_read_error:
                            cmd_missing_since = None
                        else:
                            try:
                                os.lstat(cmd_path)
                                cmd_file_absent = False
                            except FileNotFoundError:
                                cmd_file_absent = True
                            except OSError:
                                cmd_file_absent = False
                            if cmd_file_absent:
                                if cmd_missing_since is None:
                                    cmd_missing_since = time.monotonic()
                            else:
                                cmd_missing_since = None

                    missing_too_long = (
                        cmd_missing_since is not None and (time.monotonic() - cmd_missing_since) >= 1.0
                    )
                    if (same_op and cmd.get("action") == "resume") or other_op or expired or missing_too_long:
                        try:
                            if observer is not None:
                                _stop_observer(observer, handler, flush_timeout=2.0)
                                observer = None
                            prev_root = quiesced_prev_vault
                            prev_ctx = load_workspace(prev_root)
                            os.environ["KNOWLEDGE_BRIDGE_VAULT"] = str(prev_root)
                            switch_runtime_workspace_isolated(prev_ctx, notify=True)
                            vault = prev_root
                            handler = Handler()
                            observer = _start_observer(vault, handler)
                            publish_process("watch", ready=True, vault=vault)
                            write_watch_switch_ack(local_data, quiesced_cmd, state="resumed", vault=vault)
                        except Exception as exc:
                            logging.getLogger(__name__).exception("Watch hot-switch resume failed")
                            try:
                                write_watch_switch_ack(local_data, quiesced_cmd, state="failed", vault=vault, error=str(exc))
                            except Exception:
                                logging.getLogger(__name__).exception("Watch hot-switch resume failed ack write failed")
                        handled_ops.append(op_id)
                        quiesced_cmd = None
                        cmd_missing_since = None
                        continue
                    continue
            if observer is not None:
                try:
                    handler.flush()
                except Exception:
                    logging.getLogger(__name__).exception('Watcher update failed; pending paths retained for retry')
    except KeyboardInterrupt:
        pass
    finally:
        # Finish the current flush, stop admitting new file events, and only
        # then persist the last pending batch before acknowledging shutdown.
        if observer is not None:
            _stop_observer(observer, handler, flush_timeout=None)
