"""Runtime workspace hot-switch orchestrator, 5-stage rollback, and watch handshake.

Strict lock hierarchy (blueprint 2.3):
  mutation_token ('workspace_switch')
    -> launcher.lock (disk receipt/config writes only; never held across joins)
    -> admission
    -> _workspace_workers_lock (snapshot under lock, bounded join outside lock, prune under lock)
    -> protection._lock
    -> client_permissions._lock
    -> client_registry._lock
"""
from __future__ import annotations

from collections import OrderedDict
from contextlib import ExitStack, contextmanager
from datetime import datetime, timezone
import gc
import json
import logging
import os
from pathlib import Path
import re
import secrets
import threading
import time
import uuid

from .package_layout import component, connected_workspace, package_root
from .process_runtime import atomic_json
from .redaction import redact_text

_LOGGER = logging.getLogger(__name__)
_OP_ID_RE = re.compile(r"^[0-9a-f]{32}\Z")
_MISSING = object()

SWITCH_CMD_FORMAT = "jiedu-workspace-switch-v1"
SWITCH_ACK_FORMAT = "jiedu-workspace-switch-ack-v1"
WATCH_HANDSHAKE_TTL_SECONDS = 60.0
MAX_OPERATION_HISTORY = 16

DEFAULT_TIMEOUTS: dict[str, float] = {
    "validate": 2.0,
    "prepare": 10.0,
    "drain": 10.0,
    "butler_wait": 10.0,
    "quiesce": 15.0,
    "commit": 2.0,
    "retire": 15.0,
    "watch_resume": 5.0,
    "watch_ttl": WATCH_HANDSHAKE_TTL_SECONDS,
}


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _safe_err(value: object) -> str:
    text = redact_text(str(value or "")).strip()
    return text[:500]


def _atomic_bytes(path: Path, raw: bytes) -> None:
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(f".{path.name}.{uuid.uuid4().hex}.tmp")
    try:
        temporary.write_bytes(raw)
        for delay in (0.025, 0.05, 0.1, 0.2, 0.4, None):
            try:
                os.replace(temporary, path)
                return
            except OSError as exc:
                if getattr(exc, "winerror", None) not in {5, 32, 33} or delay is None:
                    raise
                time.sleep(delay)
    finally:
        temporary.unlink(missing_ok=True)


def _is_link(path: Path) -> bool:
    try:
        if path.is_symlink():
            return True
        is_junc = getattr(path, "is_junction", None)
        if callable(is_junc) and is_junc():
            return True
    except OSError:
        return True
    return False


def _workspace_ref(context) -> dict | None:
    if context is None:
        return None
    root = getattr(context, "root", None)
    root_path = Path(root).resolve() if root is not None else None
    return {
        "workspace_id": getattr(context, "workspace_id", None),
        "path": str(root_path) if root_path is not None else None,
        "name": root_path.name if root_path is not None else None,
    }


def _format_busy_butler(summary: dict | None, waited_seconds: float) -> dict | None:
    if not isinstance(summary, dict):
        return None
    return {
        "active_count": int(summary.get("active_count") or 1),
        "running_job_id": summary.get("running_job_id"),
        "session_id": summary.get("session_id"),
        "state": str(summary.get("state") or "running"),
        "stage": str(summary.get("stage") or ""),
        "kind": str(summary.get("kind") or "answer"),
        "waited_seconds": round(max(0.0, float(waited_seconds)), 3),
        "can_cancel": not bool(summary.get("unverified")),
    }


def _format_blocking_tasks(items: list | None) -> list[dict]:
    out: list[dict] = []
    for item in items or []:
        if isinstance(item, dict):
            out.append({
                "kind": str(item.get("kind") or "unknown"),
                "reason": _safe_err(item.get("reason") or "后台任务正在运行"),
            })
    return out


# ---------------------------------------------------------------------------
# Watch cross-process handshake files (runtime/workspace-switch*.json)
# ---------------------------------------------------------------------------

def watch_switch_command_path(local_data: Path | str) -> Path:
    return Path(local_data).expanduser().resolve() / "runtime" / "workspace-switch.json"


def watch_switch_ack_path(local_data: Path | str, operation_id: str) -> Path:
    if not isinstance(operation_id, str) or not _OP_ID_RE.fullmatch(operation_id):
        raise ValueError("无效的切换操作标识")
    return Path(local_data).expanduser().resolve() / "runtime" / f"workspace-switch-ack-{operation_id}.json"


def write_watch_switch_command(
    local_data: Path | str,
    *,
    operation_id: str,
    launch_id: str,
    bridge_dir: Path | str,
    action: str,
    from_vault: Path | str,
    to_vault: Path | str,
    to_workspace_id: str | None = None,
    ttl_seconds: float = WATCH_HANDSHAKE_TTL_SECONDS,
) -> dict:
    if not isinstance(operation_id, str) or not _OP_ID_RE.fullmatch(operation_id):
        raise ValueError("切换操作标识无效")
    if not isinstance(launch_id, str) or not launch_id.isalnum():
        raise ValueError("启动标识无效")
    if action not in {"quiesce", "commit", "resume"}:
        raise ValueError("未知的 watch 切换动作")
    ttl = max(1.0, min(float(ttl_seconds), WATCH_HANDSHAKE_TTL_SECONDS))
    now_epoch = time.time()
    row = {
        "format": SWITCH_CMD_FORMAT,
        "schema": 1,
        "operation_id": operation_id,
        "launch_id": launch_id,
        "bridge_dir": str(Path(bridge_dir).expanduser().resolve()),
        "local_data": str(Path(local_data).expanduser().resolve()),
        "action": action,
        "from_vault": str(Path(from_vault).expanduser().resolve()),
        "to_vault": str(Path(to_vault).expanduser().resolve()),
        "to_workspace_id": to_workspace_id,
        "created_at_epoch": now_epoch,
        "expires_at_epoch": now_epoch + ttl,
    }
    atomic_json(watch_switch_command_path(local_data), row)
    return row


def read_watch_switch_command(
    local_data: Path | str,
    launch_id: str | None,
    *,
    bridge_dir: Path | str | None = None,
) -> dict | None:
    if not isinstance(launch_id, str) or not launch_id or not launch_id.isalnum():
        return None
    resolved_local = Path(local_data).expanduser().resolve()
    resolved_bridge = (
        Path(bridge_dir).expanduser().resolve()
        if bridge_dir is not None
        else Path(__file__).resolve().parents[1]
    )
    path = watch_switch_command_path(resolved_local)
    try:
        if not path.is_file() or _is_link(path) or _is_link(path.parent):
            return None
        if path.stat().st_size > 16384:
            return None
        row = json.loads(path.read_text(encoding="utf-8-sig"))
        if not isinstance(row, dict):
            return None
        if (
            row.get("format") != SWITCH_CMD_FORMAT
            or row.get("schema") != 1
            or not isinstance(row.get("operation_id"), str)
            or not _OP_ID_RE.fullmatch(row["operation_id"])
            or row.get("launch_id") != launch_id
            or row.get("action") not in {"quiesce", "commit", "resume"}
            or Path(str(row.get("bridge_dir") or "")).resolve() != resolved_bridge
            or Path(str(row.get("local_data") or "")).resolve() != resolved_local
        ):
            return None
        created = row.get("created_at_epoch")
        expires = row.get("expires_at_epoch")
        now_epoch = time.time()
        if (
            not isinstance(created, (int, float))
            or not isinstance(expires, (int, float))
            or not 0 < (expires - created) <= WATCH_HANDSHAKE_TTL_SECONDS + 1.0
            or created > now_epoch + 30.0
            or expires < now_epoch
        ):
            return None
        if not isinstance(row.get("from_vault"), str) or not isinstance(row.get("to_vault"), str):
            return None
        return row
    except (OSError, ValueError, TypeError):
        return None


def write_watch_switch_ack(
    local_data: Path | str,
    command: dict,
    *,
    state: str,
    vault: Path | str,
    error: str | None = None,
) -> dict:
    if state not in {"quiesced", "committed", "resumed", "failed"}:
        raise ValueError("未知的 watch 切换回执状态")
    op_id = str(command.get("operation_id") or "")
    row = {
        "format": SWITCH_ACK_FORMAT,
        "schema": 1,
        "operation_id": op_id,
        "launch_id": str(command.get("launch_id") or ""),
        "bridge_dir": str(command.get("bridge_dir") or ""),
        "local_data": str(Path(local_data).expanduser().resolve()),
        "state": state,
        "vault": str(Path(vault).expanduser().resolve()),
        "pid": os.getpid(),
        "error": _safe_err(error) if error else None,
        "updated_at_epoch": time.time(),
    }
    atomic_json(watch_switch_ack_path(local_data, op_id), row)
    return row


def read_watch_switch_ack(
    local_data: Path | str,
    operation_id: str,
    launch_id: str | None,
    *,
    bridge_dir: Path | str | None = None,
) -> dict | None:
    if not isinstance(launch_id, str) or not launch_id or not launch_id.isalnum():
        return None
    if not isinstance(operation_id, str) or not _OP_ID_RE.fullmatch(operation_id):
        return None
    resolved_local = Path(local_data).expanduser().resolve()
    resolved_bridge = (
        Path(bridge_dir).expanduser().resolve()
        if bridge_dir is not None
        else Path(__file__).resolve().parents[1]
    )
    path = watch_switch_ack_path(resolved_local, operation_id)
    try:
        if not path.is_file() or _is_link(path) or _is_link(path.parent):
            return None
        if path.stat().st_size > 16384:
            return None
        row = json.loads(path.read_text(encoding="utf-8-sig"))
        if not isinstance(row, dict):
            return None
        if (
            row.get("format") != SWITCH_ACK_FORMAT
            or row.get("schema") != 1
            or row.get("operation_id") != operation_id
            or row.get("launch_id") != launch_id
            or row.get("state") not in {"quiesced", "committed", "resumed", "failed"}
            or Path(str(row.get("bridge_dir") or "")).resolve() != resolved_bridge
            or Path(str(row.get("local_data") or "")).resolve() != resolved_local
        ):
            return None
        return row
    except (OSError, ValueError, TypeError):
        return None


def clear_watch_switch_command(local_data: Path | str, operation_id: str | None = None) -> None:
    path = watch_switch_command_path(local_data)
    try:
        if operation_id is not None and path.is_file():
            try:
                existing = json.loads(path.read_text(encoding="utf-8-sig"))
                if isinstance(existing, dict) and existing.get("operation_id") != operation_id:
                    return
            except (OSError, ValueError):
                pass
        path.unlink(missing_ok=True)
    except OSError:
        pass


def _prune_old_watch_acks(local_data: Path | str, keep: int = MAX_OPERATION_HISTORY) -> None:
    runtime = Path(local_data).expanduser().resolve() / "runtime"
    try:
        acks = sorted(
            runtime.glob("workspace-switch-ack-*.json"),
            key=lambda p: p.stat().st_mtime,
            reverse=True,
        )
        for stale in acks[keep:]:
            stale.unlink(missing_ok=True)
    except OSError:
        pass


# ---------------------------------------------------------------------------
# Orchestrator exceptions and helpers
# ---------------------------------------------------------------------------

class WorkspaceSwitchConflict(RuntimeError):
    def __init__(self, message: str, *, error_code: str = "workspace_switch_conflict", holder: dict | None = None):
        super().__init__(message)
        self.error_code = error_code
        self.holder = holder


class _SwitchStageError(RuntimeError):
    def __init__(
        self,
        phase: str,
        error_code: str,
        message: str,
        *,
        busy_butler: dict | None = None,
        blocking_tasks: list[dict] | None = None,
    ):
        super().__init__(message)
        self.phase = phase
        self.error_code = error_code
        self.busy_butler = busy_butler
        self.blocking_tasks = blocking_tasks or []


def _collect_reconnect_clients(bundle_a: dict | None) -> list[dict]:
    if not isinstance(bundle_a, dict):
        return []
    registry = bundle_a.get("client_registry")
    if registry is None:
        return []
    try:
        rows = registry.list_clients()
    except Exception:
        return []
    items: list[dict] = []
    for row in rows:
        if not isinstance(row, dict) or row.get("status") == "revoked" or row.get("revoked_at"):
            continue
        items.append({
            "internal_id": str(row.get("internal_id") or ""),
            "claimed_id": str(row.get("claimed_id") or ""),
            "display_name": str(row.get("display_name") or ""),
            "client_type": str(row.get("client_type") or ""),
            "transport": str(row.get("transport") or ""),
            "status": str(row.get("status") or ""),
        })
    return items


def _installed_control_dir_warning(program_root: Path, from_ctx, target_ctx) -> str | None:
    try:
        pkg = package_root(program_root)
        if pkg is None:
            return None
        data = json.loads((pkg / "package.json").read_text(encoding="utf-8-sig"))
        if data.get("layout") != "jiedu-application-v1":
            return None
        connected = connected_workspace(pkg)
        if connected is None:
            return None
        connected_resolved = connected.resolve()
        target_resolved = target_ctx.root.resolve()
        if target_resolved != connected_resolved:
            return f"原工作区（{connected_resolved}）仍存放程序设置，不能移动或删除"
    except Exception:
        return None
    return None


def _write_workspace_config(config_path: Path, target_ctx, *, program_root: Path) -> None:
    try:
        previous = json.loads(config_path.read_text(encoding="utf-8"))
        if not isinstance(previous, dict):
            previous = {}
    except (OSError, ValueError):
        previous = {}
    same_id = previous.get("workspace_id") == target_ctx.workspace_id
    chosen_core: list[str] = []
    if same_id and isinstance(previous.get("core_files"), list):
        target_resolved = target_ctx.root.resolve()
        for rel in previous["core_files"]:
            if not isinstance(rel, str):
                continue
            try:
                candidate = (target_resolved / rel).resolve()
                candidate.relative_to(target_resolved)
                if candidate.suffix.lower() == ".md" and candidate.is_file():
                    chosen_core.append(rel)
            except (OSError, ValueError):
                continue
    vault_str = str(target_ctx.root.resolve())
    try:
        pkg = package_root(program_root)
        connected = connected_workspace(pkg) if pkg is not None else None
    except ValueError:
        connected = None
    if component("workspace", program_root) is not None or (
        connected is not None and target_ctx.root.resolve() == connected.resolve()
    ):
        vault_str = "@package-workspace"
    payload = {
        "vault_path": vault_str,
        "workspace_id": target_ctx.workspace_id,
        "core_files": chosen_core,
        "initialized": True,
        "updated_at": _now_iso(),
        "scan": None,
    }
    atomic_json(config_path, payload)


@contextmanager
def _enter_service_locks(bundle: dict | None):
    """Acquire protection -> client_permissions -> client_registry locks in blueprint 2.3 order."""
    stack = ExitStack()
    try:
        if isinstance(bundle, dict):
            for key in ("protection_control", "client_permissions", "client_registry"):
                service = bundle.get(key)
                lock = getattr(service, "_lock", None) if service is not None else None
                if lock is not None:
                    stack.enter_context(lock)
        yield
    finally:
        stack.close()


# ---------------------------------------------------------------------------
# WorkspaceSwitchCoordinator
# ---------------------------------------------------------------------------

class WorkspaceSwitchCoordinator:
    """Process-scoped hot-switch orchestrator with bounded history and 5-stage rollback."""

    def __init__(self, app, *, timeouts: dict[str, float] | None = None):
        self.app = app
        self._timeouts = dict(DEFAULT_TIMEOUTS)
        if timeouts:
            for key, value in timeouts.items():
                if key in self._timeouts:
                    self._timeouts[key] = max(0.01, float(value))
        self._lock = threading.RLock()
        self._history: OrderedDict[str, dict] = OrderedDict()
        self._commit_window = threading.Event()
        self._closed = threading.Event()
        self._active_thread: threading.Thread | None = None
        self._last_rollback_thread: threading.Thread | None = None
        # Optional test hook invoked as hook(phase_name: str, record: dict)
        self._phase_hook = None

    def _timeout(self, key: str) -> float:
        return float(self._timeouts.get(key, DEFAULT_TIMEOUTS[key]))

    def in_commit_window(self) -> bool:
        return self._commit_window.is_set()

    def _coordinator(self):
        coord = getattr(self.app.state, "update_coordinator", None)
        if coord is None:
            raise RuntimeError("运行期更新协调器尚未初始化")
        return coord

    def _store_record(self, operation_id: str, record: dict) -> dict:
        with self._lock:
            self._history[operation_id] = record
            self._history.move_to_end(operation_id)
            while len(self._history) > MAX_OPERATION_HISTORY:
                self._history.popitem(last=False)
            return self._clone_record(record)

    def _update_record(self, operation_id: str, **updates) -> dict:
        with self._lock:
            record = self._history[operation_id]
            record.update(updates)
            record["updated_at"] = _now_iso()
            return self._clone_record(record)

    def _append_warning(self, operation_id: str, message: str) -> None:
        cleaned = _safe_err(message)
        if not cleaned:
            return
        with self._lock:
            record = self._history.get(operation_id)
            if record is not None and cleaned not in record["warnings"]:
                record["warnings"].append(cleaned)
                record["updated_at"] = _now_iso()

    @staticmethod
    def _clone_record(record: dict) -> dict:
        return json.loads(json.dumps(record, ensure_ascii=False))

    def get_operation(self, operation_id: str) -> dict | None:
        if not isinstance(operation_id, str) or not _OP_ID_RE.fullmatch(operation_id):
            return None
        with self._lock:
            matched_key = None
            for key in self._history:
                if secrets.compare_digest(key, operation_id):
                    matched_key = key
            if matched_key is None:
                return None
            return self._clone_record(self._history[matched_key])

    def close(self, timeout: float = 5.0) -> None:
        self._closed.set()
        with self._lock:
            worker = self._active_thread
        if worker and worker.is_alive() and worker is not threading.current_thread():
            worker.join(timeout=max(0.0, float(timeout)))
        with self._lock:
            rb_worker = self._last_rollback_thread
        if rb_worker and rb_worker.is_alive() and rb_worker is not threading.current_thread():
            rb_worker.join(timeout=min(2.0, max(0.0, float(timeout))))

    def _fire_hook(self, phase: str, operation_id: str) -> None:
        hook = self._phase_hook
        if callable(hook):
            snap = self.get_operation(operation_id) or {}
            hook(phase, snap)

    def start_switch(self, target_path: str, *, on_busy: str = "wait") -> dict:
        from . import web as web_mod
        from .update_quiesce import read_maintenance
        from .workspace import active_workspace, is_workspace, load_workspace

        if not isinstance(target_path, str) or not target_path.strip():
            raise ValueError("请选择有效的知识库文件夹路径")
        if on_busy not in {"wait", "cancel", "abort"}:
            raise ValueError("无效的忙碌处理策略")
        if self._closed.is_set():
            raise WorkspaceSwitchConflict(
                "服务正在关闭，暂不可切换知识库",
                error_code="coordinator_closed",
            )

        current_ctx = active_workspace()
        if not current_ctx.initialized or getattr(self.app.state, "knowledge_objects", None) is None:
            raise WorkspaceSwitchConflict(
                "尚未加载工作区，请先初始化或连接并重启",
                error_code="workspace_not_initialized",
            )
        if component("workspace", web_mod.ROOT) is not None:
            raise WorkspaceSwitchConflict(
                "便携独立目录模式不支持运行期热切换工作区",
                error_code="portable_mode_unsupported",
            )

        update_coord = self._coordinator()
        op_id = secrets.token_hex(16)
        lease = update_coord.mutation_token.acquire("workspace_switch", f"switch:{op_id}")
        if lease is None:
            holder = update_coord.mutation_token.holder()
            owner = (holder or {}).get("owner")
            if owner == "workspace_switch":
                msg = "已有知识库热切换正在进行，请等待完成后重试"
            elif owner == "extension_manager":
                msg = "当前正在安装或卸载扩展包，暂不可切换知识库"
            else:
                msg = "当前正在执行软件更新，暂不可切换知识库"
            raise WorkspaceSwitchConflict(msg, error_code="workspace_switch_conflict", holder=holder)

        worker: threading.Thread | None = None
        record_stored = False
        try:
            if self._closed.is_set():
                raise WorkspaceSwitchConflict(
                    "服务正在关闭，暂不可切换知识库",
                    error_code="coordinator_closed",
                )
            if read_maintenance(web_mod.ROOT):
                raise WorkspaceSwitchConflict(
                    "界渡正在维护更新，暂不可切换知识库",
                    error_code="maintenance_active",
                )
            # Re-read active workspace AFTER acquiring mutation_token (closes TOCTOU).
            current_ctx = active_workspace()
            if not current_ctx.initialized or getattr(self.app.state, "knowledge_objects", None) is None:
                raise WorkspaceSwitchConflict(
                    "尚未加载工作区，请先初始化或连接并重启",
                    error_code="workspace_not_initialized",
                )

            now_stamp = _now_iso()
            from_ref = _workspace_ref(current_ctx)

            # Fast idempotent path for exact same workspace (same workspace_id AND same resolved root).
            same_ws = False
            resolved_target: Path | None = None
            target_ref: dict | None = {"workspace_id": None, "path": str(target_path), "name": Path(target_path).name}
            try:
                candidate_path = Path(target_path).expanduser().resolve()
                resolved_target = candidate_path
                target_ref = {"workspace_id": None, "path": str(candidate_path), "name": candidate_path.name}
                if candidate_path == current_ctx.root.resolve() and is_workspace(candidate_path):
                    loaded = load_workspace(candidate_path)
                    target_ref = _workspace_ref(loaded)
                    if loaded.workspace_id == current_ctx.workspace_id:
                        same_ws = True
            except (OSError, ValueError):
                pass

            if same_ws:
                record = {
                    "operation_id": op_id,
                    "status": "completed",
                    "phase": "IDLE",
                    "failed_phase": None,
                    "from": from_ref,
                    "to": target_ref,
                    "on_busy": on_busy,
                    "same_workspace": True,
                    "error": None,
                    "error_code": None,
                    "rolled_back": False,
                    "requires_unlock": False,
                    "restart_required": False,
                    "warnings": [],
                    "busy_butler": None,
                    "blocking_tasks": [],
                    "reconnect_clients": [],
                    "watch_handoff": "skipped_same_workspace",
                    "started_at": now_stamp,
                    "updated_at": now_stamp,
                    "finished_at": now_stamp,
                }
                self._store_record(op_id, record)
                update_coord.mutation_token.release(lease)
                lease = None
                return {
                    "accepted": True,
                    "operation_id": op_id,
                    "status": "completed",
                    "phase": "IDLE",
                    "same_workspace": True,
                    "from": from_ref,
                    "to": target_ref,
                }

            record = {
                "operation_id": op_id,
                "status": "running",
                "phase": "VALIDATE",
                "failed_phase": None,
                "from": from_ref,
                "to": target_ref,
                "on_busy": on_busy,
                "same_workspace": False,
                "error": None,
                "error_code": None,
                "rolled_back": False,
                "requires_unlock": False,
                "restart_required": False,
                "warnings": [],
                "busy_butler": None,
                "blocking_tasks": [],
                "reconnect_clients": [],
                "watch_handoff": "pending",
                "started_at": now_stamp,
                "updated_at": now_stamp,
                "finished_at": None,
            }
            self._store_record(op_id, record)
            record_stored = True

            worker = threading.Thread(
                target=self._execute_switch,
                args=(op_id, lease, target_path, on_busy),
                daemon=True,
                name=f"workspace-switch-{op_id[:8]}",
            )
            with self._lock:
                self._active_thread = worker
            worker.start()
            # Ownership of lease has moved to worker thread.
            lease = None
            return {
                "accepted": True,
                "operation_id": op_id,
                "status": "running",
                "phase": "VALIDATE",
                "same_workspace": False,
                "from": from_ref,
                "to": target_ref,
            }
        except BaseException as exc:
            if lease is not None:
                with self._lock:
                    if worker is not None and self._active_thread is worker:
                        self._active_thread = None
                    if record_stored and op_id in self._history and self._history[op_id].get("status") == "running":
                        rec = self._history[op_id]
                        rec["status"] = "failed"
                        rec["phase"] = "IDLE"
                        rec["failed_phase"] = rec.get("failed_phase") or "VALIDATE"
                        rec["error"] = _safe_err(exc) or "启动工作区切换线程失败"
                        rec["error_code"] = "switch_start_failed"
                        rec["rolled_back"] = True
                        rec["updated_at"] = _now_iso()
                        rec["finished_at"] = rec["updated_at"]
                update_coord.mutation_token.release(lease)
            raise

    # -----------------------------------------------------------------------
    # Background worker executing the 7-phase state machine
    # -----------------------------------------------------------------------

    def _execute_switch(self, op_id: str, lease: str, target_path: str, on_busy: str) -> None:
        update_coord = None
        admission = None
        switch_done = threading.Event()
        web_mod = None
        Launcher = None
        active_workspace = None
        switch_runtime_workspace_isolated = None
        program_root: Path | None = None
        local_data: Path | None = None
        launch_id: str | None = None
        from_ctx = None
        bundle_a: dict | None = None
        bundle_b: dict | None = None
        target_ctx = None
        launcher = None

        current_phase = "VALIDATE"
        admission_closed = False
        workers_stopped = False
        watch_cmd_written = False
        watch_quiesced = False
        watch_active = False
        commit_touched = False
        pre_commit_files: dict[Path, bytes | None] = {}
        pre_commit_env_vault: object = _MISSING
        a_mgr = None
        a_manual_lock = False
        commit_succeeded = False

        try:
            from . import web as web_mod
            from .bridge_launcher import Launcher
            from .knowledge_base import _safe_base
            from .routes import butler as routes_butler
            from .update_quiesce import read_maintenance
            from .workspace import active_workspace, load_workspace, local_path, switch_runtime_workspace_isolated

            update_coord = self._coordinator()
            admission = update_coord.admission
            program_root = Path(web_mod.ROOT).resolve()
            local_data = Path(local_path()).resolve()
            raw_launch_id = os.environ.get("KNOWLEDGE_BRIDGE_LAUNCH_ID")
            if isinstance(raw_launch_id, str) and raw_launch_id.isalnum():
                launch_id = raw_launch_id

            from_ctx = active_workspace()
            bundle_a = web_mod._capture_workspace_state(self.app)
            a_mgr = bundle_a.get("protection_control")
            a_manual_lock = bool(a_mgr is not None and a_mgr.storage_enabled and not a_mgr.device_mode)
            # ===============================================================
            # Phase 1: VALIDATE (2s)
            # ===============================================================
            current_phase = "VALIDATE"
            self._update_record(op_id, phase="VALIDATE")
            validate_start = time.monotonic()
            self._fire_hook("VALIDATE", op_id)

            if component("workspace", program_root) is not None:
                raise _SwitchStageError("VALIDATE", "portable_mode_unsupported", "便携独立目录模式不支持运行期热切换工作区")
            if read_maintenance(program_root):
                raise _SwitchStageError("VALIDATE", "maintenance_active", "界渡正在维护更新，暂不可切换知识库")
            if not from_ctx.initialized:
                raise _SwitchStageError("VALIDATE", "workspace_not_initialized", "当前尚未加载工作区")

            try:
                target_root = _safe_base(target_path)
                target_ctx = load_workspace(target_root)
            except (OSError, ValueError) as exc:
                raise _SwitchStageError("VALIDATE", "invalid_target", str(exc)) from exc

            self._update_record(op_id, to=_workspace_ref(target_ctx))

            if (
                target_ctx.workspace_id == from_ctx.workspace_id
                and target_ctx.root.resolve() == from_ctx.root.resolve()
            ):
                self._update_record(
                    op_id,
                    status="completed",
                    phase="IDLE",
                    same_workspace=True,
                    rolled_back=False,
                    watch_handoff="skipped_same_workspace",
                    finished_at=_now_iso(),
                )
                return

            details = update_coord.busy_details()
            if details.get("has_blocking"):
                blocking = _format_blocking_tasks(details.get("blocking"))
                reasons = "、".join(item["reason"] for item in blocking) or "存在正在运行的后台索引或导入任务"
                raise _SwitchStageError(
                    "VALIDATE",
                    "workspace_busy",
                    f"当前无法切换知识库：{reasons}",
                    blocking_tasks=blocking,
                )
            if details.get("butler") and on_busy == "abort":
                raise _SwitchStageError(
                    "VALIDATE",
                    "butler_busy",
                    "管家正在回答当前问题，已按选择取消切换",
                    busy_butler=_format_busy_butler(details.get("butler"), 0.0),
                )

            if time.monotonic() - validate_start > self._timeout("validate"):
                raise _SwitchStageError("VALIDATE", "validate_timeout", "工作区切换校验超时")

            # ===============================================================
            # Phase 2: PREPARE (10s)
            # ===============================================================
            current_phase = "PREPARE"
            self._update_record(op_id, phase="PREPARE")
            prepare_start = time.monotonic()
            self._fire_hook("PREPARE", op_id)

            test_mode = bool(getattr(self.app.state, "update_test_mode", False))
            bundle_b = web_mod._build_workspace_state(target_ctx, test_mode=test_mode, start_workers=False)

            reconnect_clients = _collect_reconnect_clients(bundle_a)
            self._update_record(op_id, reconnect_clients=reconnect_clients)
            ctrl_warning = _installed_control_dir_warning(program_root, from_ctx, target_ctx)
            if ctrl_warning:
                self._append_warning(op_id, ctrl_warning)

            if time.monotonic() - prepare_start > self._timeout("prepare"):
                raise _SwitchStageError("PREPARE", "prepare_timeout", "预加载目标工作区超时")

            # ===============================================================
            # Phase 3: DRAIN (10s)
            # ===============================================================
            current_phase = "DRAIN"
            self._update_record(op_id, phase="DRAIN")
            drain_start = time.monotonic()
            drain_deadline = drain_start + self._timeout("drain")
            butler_wait_timeout = self._timeout("butler_wait")
            butler_deadline = min(drain_deadline, drain_start + butler_wait_timeout)

            admission.close()
            admission_closed = True

            butler_a = bundle_a.get("local_butler")
            routes_butler.advance_sse_generation(butler_a)

            self._fire_hook("DRAIN", op_id)

            # Re-check non-butler blocking tasks AFTER admission is closed (closes TOCTOU).
            post_close_details = update_coord.busy_details()
            if post_close_details.get("has_blocking"):
                blocking = _format_blocking_tasks(post_close_details.get("blocking"))
                reasons = "、".join(item["reason"] for item in blocking) or "存在正在运行的后台任务"
                raise _SwitchStageError(
                    "DRAIN",
                    "workspace_busy",
                    f"当前无法切换知识库：{reasons}",
                    blocking_tasks=blocking,
                )

            if butler_a is not None and on_busy == "abort":
                summary = post_close_details.get("butler")
                if summary is not None:
                    raise _SwitchStageError(
                        "DRAIN",
                        "butler_busy",
                        "管家正在回答当前问题，已按选择取消切换",
                        busy_butler=_format_busy_butler(summary, 0.0),
                    )

            if butler_a is not None and on_busy == "cancel":
                summary = post_close_details.get("butler")
                if summary is not None:
                    cancel_budget = max(0.05, min(butler_wait_timeout, drain_deadline - time.monotonic()))
                    cancel_res = butler_a.cancel_all_active(wait_timeout=cancel_budget)
                    if not cancel_res.get("idle"):
                        raise _SwitchStageError(
                            "DRAIN",
                            "butler_cancel_timeout",
                            "取消管家当前回答超时，已放弃切换并保持原工作区",
                            busy_butler=_format_busy_butler(
                                cancel_res.get("remaining") or butler_a.active_jobs_summary(),
                                time.monotonic() - drain_start,
                            ),
                        )

            while True:
                if routes_butler.active_sse_count() > 0 and butler_a is not None:
                    changed = getattr(butler_a, "changed", None)
                    if changed is not None:
                        with changed:
                            changed.notify_all()

                # Re-check blocking tasks and butler state in a single busy_details() call.
                cur_details = update_coord.busy_details()
                if cur_details.get("has_blocking"):
                    blocking = _format_blocking_tasks(cur_details.get("blocking"))
                    reasons = "、".join(item["reason"] for item in blocking) or "存在正在运行的后台任务"
                    raise _SwitchStageError(
                        "DRAIN",
                        "workspace_busy",
                        f"当前无法切换知识库：{reasons}",
                        blocking_tasks=blocking,
                    )

                active_reqs = int(admission.active)
                active_sse = routes_butler.active_sse_count()
                butler_summary = cur_details.get("butler") if butler_a is not None else None

                if butler_summary is not None:
                    if on_busy == "abort":
                        raise _SwitchStageError(
                            "DRAIN",
                            "butler_busy",
                            "管家正在回答当前问题，已按选择取消切换",
                            busy_butler=_format_busy_butler(butler_summary, time.monotonic() - drain_start),
                        )
                    if on_busy == "cancel":
                        remaining = max(0.05, min(butler_wait_timeout, drain_deadline - time.monotonic()))
                        cancel_res = butler_a.cancel_all_active(wait_timeout=remaining)
                        if not cancel_res.get("idle"):
                            raise _SwitchStageError(
                                "DRAIN",
                                "butler_cancel_timeout",
                                "取消管家当前回答超时，已放弃切换并保持原工作区",
                                busy_butler=_format_busy_butler(
                                    cancel_res.get("remaining") or butler_a.active_jobs_summary(),
                                    time.monotonic() - drain_start,
                                ),
                            )
                        continue

                if active_reqs == 0 and active_sse == 0 and butler_summary is None:
                    break

                now_m = time.monotonic()
                if butler_summary is not None and now_m >= butler_deadline:
                    raise _SwitchStageError(
                        "DRAIN",
                        "butler_busy_timeout",
                        "管家正在回答当前问题，等待超时；可选择取消当前回答并切换，或先不切换",
                        busy_butler=_format_busy_butler(butler_summary, now_m - drain_start),
                    )
                if now_m >= drain_deadline:
                    if active_sse > 0:
                        msg = f"等待 {active_sse} 条实时事件流结束超时"
                    elif active_reqs > 0:
                        msg = f"等待 {active_reqs} 个在途请求完成超时"
                    else:
                        msg = "排空在途请求超时"
                    raise _SwitchStageError("DRAIN", "drain_timeout", msg)
                time.sleep(0.05 if (active_reqs == 0 and active_sse == 0 and butler_summary is not None) else 0.02)

            # ===============================================================
            # Phase 4: QUIESCE (15s)
            # ===============================================================
            current_phase = "QUIESCE"
            self._update_record(op_id, phase="QUIESCE")
            quiesce_start = time.monotonic()
            quiesce_deadline = quiesce_start + self._timeout("quiesce")
            self._fire_hook("QUIESCE", op_id)

            # Invalidate SWR caches BEFORE closing them (prevents stale re-fill),
            # then close SWR/wiki warmup threads with bounded budget, then stop & join workers.
            web_mod._STATUS_CACHE.invalidate()
            web_mod._WIKI_SNAPSHOT.invalidate()
            swr_budget = max(0.05, min(2.0, quiesce_deadline - time.monotonic()))
            swr_alive = list(web_mod._STATUS_CACHE.close(timeout=swr_budget) or [])
            wiki_budget = max(0.05, min(1.5, quiesce_deadline - time.monotonic()))
            swr_alive.extend(web_mod._WIKI_SNAPSHOT.close(timeout=wiki_budget) or [])
            if swr_alive:
                raise _SwitchStageError(
                    "QUIESCE",
                    "quiesce_swr_timeout",
                    "后台快照刷新线程未在限定时间内停止：" + "、".join(swr_alive),
                )

            workers_stopped = True
            worker_budget = max(0.05, quiesce_deadline - time.monotonic())
            still_alive = web_mod._quiesce_workspace_workers(self.app, timeout=worker_budget)
            if still_alive:
                raise _SwitchStageError(
                    "QUIESCE",
                    "quiesce_workers_timeout",
                    "后台同步线程未在限定时间内停止：" + "、".join(still_alive),
                )

            # Final blocking check (e.g. external write lock held by another process).
            post_quiesce_details = update_coord.busy_details()
            if post_quiesce_details.get("has_blocking"):
                blocking = _format_blocking_tasks(post_quiesce_details.get("blocking"))
                reasons = "、".join(item["reason"] for item in blocking) or "写入锁仍被占用"
                raise _SwitchStageError(
                    "QUIESCE",
                    "workspace_busy",
                    f"后台静默后仍有阻塞任务：{reasons}",
                    blocking_tasks=blocking,
                )

            # Watch cross-process handshake: check if a live owned watch exists.
            launcher = Launcher(program_root, from_ctx.root, local_data=local_data)
            watcher_receipt = launcher.active_watcher_receipt(launch_id) if launch_id else None
            if watcher_receipt is None:
                self._update_record(op_id, watch_handoff="skipped_no_watcher")
            else:
                watch_active = True
                watch_cmd_written = True
                write_watch_switch_command(
                    local_data,
                    operation_id=op_id,
                    launch_id=launch_id,
                    bridge_dir=program_root,
                    action="quiesce",
                    from_vault=from_ctx.root,
                    to_vault=target_ctx.root,
                    to_workspace_id=target_ctx.workspace_id,
                    ttl_seconds=self._timeout("watch_ttl"),
                )
                while True:
                    ack = read_watch_switch_ack(local_data, op_id, launch_id, bridge_dir=program_root)
                    if ack and ack.get("state") == "quiesced":
                        watch_quiesced = True
                        self._update_record(op_id, watch_handoff="quiesced")
                        break
                    if ack and ack.get("state") == "failed":
                        raise _SwitchStageError(
                            "QUIESCE",
                            "watch_quiesce_failed",
                            f"文件监听进程静默失败：{ack.get('error') or '未知错误'}",
                        )
                    if time.monotonic() >= quiesce_deadline:
                        raise _SwitchStageError(
                            "QUIESCE",
                            "watch_quiesce_timeout",
                            "等待文件监听进程静默确认超时",
                        )
                    # Stop waiting immediately if the watched process died unexpectedly.
                    if launcher.active_watcher_receipt(launch_id) is None:
                        watch_active = False
                        clear_watch_switch_command(local_data, op_id)
                        watch_cmd_written = False
                        self._update_record(op_id, watch_handoff="skipped_no_watcher")
                        self._append_warning(op_id, "文件监听进程在静默期间已退出，已跳过监听握手")
                        break
                    time.sleep(0.05)

            # ===============================================================
            # Phase 5: COMMIT (2s) — COMMIT-503 window active
            # ===============================================================
            current_phase = "COMMIT"
            self._update_record(op_id, phase="COMMIT")
            commit_start = time.monotonic()
            self._commit_window.set()

            if launcher is None:
                launcher = Launcher(program_root, from_ctx.root, local_data=local_data)
            launcher.runtime.mkdir(parents=True, exist_ok=True)

            config_path = local_data / "knowledge-base.json"
            runtime_state_path = launcher.state_path
            console_receipt_path = (
                launcher.runtime / f"process-console-{launch_id}.json" if launch_id else None
            )
            watch_receipt_path = (
                launcher.runtime / f"process-watch-{launch_id}.json" if launch_id else None
            )
            tracked_paths = [p for p in (config_path, runtime_state_path, console_receipt_path, watch_receipt_path) if p is not None]

            pre_commit_env_vault = (
                os.environ["KNOWLEDGE_BRIDGE_VAULT"] if "KNOWLEDGE_BRIDGE_VAULT" in os.environ else _MISSING
            )

            # Lock order: mutation_token -> launcher.lock -> protection -> permissions -> registry
            commit_lock_timeout = max(0.2, self._timeout("commit"))
            with launcher.lock.acquire(timeout=commit_lock_timeout):
                for path in tracked_paths:
                    pre_commit_files[path] = path.read_bytes() if path.is_file() else None
                commit_touched = True

                with _enter_service_locks(bundle_a):
                    # Recompute live manual-lock state under COMMIT-503 & protection._lock
                    # before locking A, closing any race with /api/protection/* during DRAIN/QUIESCE.
                    a_manual_lock = bool(
                        a_mgr is not None and a_mgr.storage_enabled and not a_mgr.device_mode
                    )
                    if a_mgr is not None:
                        a_mgr.lock("workspace_switch")
                    _write_workspace_config(config_path, target_ctx, program_root=program_root)
                    launcher.update_runtime_vault(
                        target_ctx.root,
                        launch_id=launch_id,
                        update_watch_receipt=True,
                        lock_held=True,
                    )

            # Update process environment, runtime pointer, isolated hooks, app.state, coordinator, SWR caches.
            os.environ["KNOWLEDGE_BRIDGE_VAULT"] = str(target_ctx.root.resolve())
            _gen, hook_errors = switch_runtime_workspace_isolated(target_ctx, notify=True)
            for item in hook_errors:
                self._append_warning(op_id, f"切换钩子 {item.get('hook')} 异常：{item.get('error')}")

            self._fire_hook("COMMIT", op_id)

            web_mod._apply_workspace_state(self.app, bundle_b)
            update_coord.rebind_context(target_ctx)
            web_mod._invalidate_status_caches()
            web_mod._WIKI_SNAPSHOT.invalidate()

            if time.monotonic() - commit_start > self._timeout("commit"):
                raise _SwitchStageError("COMMIT", "commit_timeout", "工作区切换提交超时")

            commit_succeeded = True
            self._commit_window.clear()

            # ===============================================================
            # Phase 6: RETIRE (15s) — NEVER rolls back; failures are warnings
            # ===============================================================
            current_phase = "RETIRE"
            self._update_record(op_id, phase="RETIRE")
            retire_start = time.monotonic()
            retire_deadline = retire_start + self._timeout("retire")

            # Dispatch watch commit immediately so Watcher transitions to B in parallel
            # with A retirement & encoder shutdown (prevents split-brain on slow retire).
            watch_commit_sent = False
            if watch_active and watch_quiesced and launch_id:
                try:
                    write_watch_switch_command(
                        local_data,
                        operation_id=op_id,
                        launch_id=launch_id,
                        bridge_dir=program_root,
                        action="commit",
                        from_vault=from_ctx.root,
                        to_vault=target_ctx.root,
                        to_workspace_id=target_ctx.workspace_id,
                        ttl_seconds=self._timeout("watch_ttl"),
                    )
                    watch_commit_sent = True
                except Exception as exc:
                    self._update_record(op_id, watch_handoff="failed")
                    self._append_warning(op_id, f"通知文件监听进程切换失败：{exc}")

            try:
                self._fire_hook("RETIRE", op_id)
            except Exception as exc:
                self._append_warning(op_id, f"旧工作区退役阶段告警：{exc}")

            try:
                retire_errors = web_mod._retire_workspace_state(bundle_a)
                for err in retire_errors:
                    self._append_warning(op_id, f"关闭旧工作区服务告警：{err}")
            except Exception as exc:
                self._append_warning(op_id, f"关闭旧工作区服务异常：{exc}")

            try:
                from . import encoder_service
                enc_timeout = max(0.5, min(10.0, retire_deadline - time.monotonic()))
                enc_res = encoder_service.stop(from_ctx.state / "encoder", wait_timeout=enc_timeout)
                if isinstance(enc_res, dict) and enc_res.get("exited") is False:
                    self._append_warning(op_id, "旧工作区向量编码器尚未完全退出，可能短暂占用旧目录")
            except Exception as exc:
                self._append_warning(op_id, f"停止旧工作区向量编码器失败：{exc}")

            # Release any unreferenced SQLite/LanceDB Python objects pointing at A.
            gc.collect()

            try:
                web_mod._activate_workspace_state(bundle_b, test_mode=test_mode)
            except Exception as exc:
                self._append_warning(op_id, f"激活新工作区后台服务异常：{exc}")

            try:
                web_mod._start_workspace_workers(self.app)
            except Exception as exc:
                self._append_warning(op_id, f"启动新工作区后台同步线程异常：{exc}")

            if watch_active and watch_quiesced and launch_id:
                try:
                    if watch_commit_sent:
                        committed_ack = False
                        watch_commit_deadline = max(retire_deadline, time.monotonic() + 3.0)
                        while time.monotonic() < watch_commit_deadline:
                            ack = read_watch_switch_ack(local_data, op_id, launch_id, bridge_dir=program_root)
                            if ack and ack.get("state") == "committed":
                                committed_ack = True
                                self._update_record(op_id, watch_handoff="committed")
                                break
                            if ack and ack.get("state") == "failed":
                                self._update_record(op_id, watch_handoff="failed")
                                self._append_warning(
                                    op_id,
                                    f"文件监听进程切换到新工作区失败：{ack.get('error') or '未知错误'}",
                                )
                                break
                            time.sleep(0.05)
                        if not committed_ack:
                            cur = self.get_operation(op_id) or {}
                            if cur.get("watch_handoff") != "failed":
                                self._update_record(op_id, watch_handoff="failed")
                                self._append_warning(op_id, "等待文件监听进程切换到新工作区超时，文件变更监听可能延迟")
                except Exception as exc:
                    self._update_record(op_id, watch_handoff="failed")
                    self._append_warning(op_id, f"等待文件监听进程切换确认失败：{exc}")
                finally:
                    clear_watch_switch_command(local_data, op_id)
                    _prune_old_watch_acks(local_data)

            if admission_closed:
                admission.reopen()
                admission_closed = False

            b_mgr = bundle_b.get("protection_control") if isinstance(bundle_b, dict) else None
            b_requires_unlock = False
            if b_mgr is not None:
                try:
                    b_requires_unlock = bool(
                        b_mgr.storage_enabled
                        and b_mgr.provider.status().lifecycle_state == "locked"
                    )
                except Exception:
                    b_requires_unlock = False

            self._update_record(
                op_id,
                status="completed",
                phase="IDLE",
                failed_phase=None,
                error=None,
                error_code=None,
                rolled_back=False,
                requires_unlock=b_requires_unlock,
                restart_required=False,
                finished_at=_now_iso(),
            )
            return

        except Exception as exc:
            if commit_succeeded:
                # Defensive guard: RETIRE errors must never trigger rollback once B is live.
                _LOGGER.exception("Unexpected error after COMMIT during workspace switch %s", op_id)
                self._append_warning(op_id, f"退役阶段异常：{exc}")
                if admission_closed:
                    try:
                        admission.reopen()
                    except Exception:
                        pass
                self._update_record(
                    op_id,
                    status="completed",
                    phase="IDLE",
                    rolled_back=False,
                    finished_at=_now_iso(),
                )
                return

            failed_phase = exc.phase if isinstance(exc, _SwitchStageError) else current_phase
            error_code = exc.error_code if isinstance(exc, _SwitchStageError) else f"{failed_phase.lower()}_error"
            busy_butler = exc.busy_butler if isinstance(exc, _SwitchStageError) else None
            blocking_tasks = exc.blocking_tasks if isinstance(exc, _SwitchStageError) else []
            error_text = _safe_err(exc)

            _LOGGER.warning("Workspace switch %s failed in %s (%s): %s", op_id, failed_phase, error_code, error_text)

            # ===============================================================
            # 5-Stage ROLLBACK
            # ===============================================================
            self._update_record(
                op_id,
                phase="ROLLBACK",
                failed_phase=failed_phase,
                error=error_text,
                error_code=error_code,
                busy_butler=busy_butler,
                blocking_tasks=blocking_tasks,
            )

            requires_unlock = False
            rolled_back = False
            restart_required = False
            try:
                self._fire_hook("ROLLBACK", op_id)

                if commit_touched:
                    # Stage 4 (COMMIT failure): keep COMMIT-503 active while atomically restoring A.
                    if launcher is None:
                        launcher = Launcher(program_root, from_ctx.root, local_data=local_data)
                    launcher.runtime.mkdir(parents=True, exist_ok=True)
                    with launcher.lock.acquire(timeout=5.0):
                        for path, orig_bytes in pre_commit_files.items():
                            if orig_bytes is None:
                                path.unlink(missing_ok=True)
                            else:
                                _atomic_bytes(path, orig_bytes)
                    if pre_commit_env_vault is _MISSING:
                        os.environ.pop("KNOWLEDGE_BRIDGE_VAULT", None)
                    else:
                        os.environ["KNOWLEDGE_BRIDGE_VAULT"] = str(pre_commit_env_vault)

                    switch_runtime_workspace_isolated(from_ctx, notify=True)
                    web_mod._apply_workspace_state(self.app, bundle_a)
                    update_coord.rebind_context(from_ctx)
                    web_mod._invalidate_status_caches()
                    web_mod._WIKI_SNAPSHOT.invalidate()

                    if a_manual_lock:
                        requires_unlock = True
                    elif a_mgr is not None and a_mgr.storage_enabled and a_mgr.device_mode:
                        try:
                            with a_mgr._lock:
                                a_mgr._try_device_unlock()
                        except Exception:
                            pass

                    self._commit_window.clear()

                # Stage 2/3/4: ALWAYS reopen admission BEFORE background recovery of A's workers.
                if admission_closed:
                    admission.reopen()
                    admission_closed = False

                # Discard B (if constructed) — A remains untouched/restored.
                if bundle_b is not None:
                    retire_b_errors = web_mod._retire_workspace_state(bundle_b)
                    for err in retire_b_errors:
                        self._append_warning(op_id, f"清理目标工作区预构建对象告警：{err}")
                    bundle_b = None

                # Notify watch to resume A if we sent a quiesce command.
                if watch_cmd_written and launch_id:
                    self._resume_watch_after_rollback(
                        op_id=op_id,
                        local_data=local_data,
                        program_root=program_root,
                        launch_id=launch_id,
                        from_ctx=from_ctx,
                        target_ctx=target_ctx or from_ctx,
                        watch_quiesced=watch_quiesced,
                    )

                # Recover A's background workers asynchronously AFTER admission is reopened.
                # Join any stubborn workers outside both mutation_token and _workspace_workers_lock,
                # then re-check generation & acquire mutation_token briefly before restarting A's workers
                # so a subsequent switch or update can never race with delayed rollback recovery.
                if workers_stopped and not self._closed.is_set() and web_mod is not None and update_coord is not None:
                    from .workspace import workspace_generation
                    expected_gen = workspace_generation()
                    expected_root = from_ctx.root.resolve()

                    def _recover_a_workers():
                        try:
                            switch_done.wait(timeout=5.0)
                            if self._closed.is_set():
                                return
                            stop_events = {
                                name: evt for name, _t, _a, evt in web_mod._workspace_workers(self.app)
                            }
                            with web_mod._workspace_workers_lock:
                                lingering = [
                                    w for w in list(getattr(self.app.state, "update_workers", []) or [])
                                    if w.is_alive()
                                    and stop_events.get(w.name) is not None
                                    and stop_events[w.name].is_set()
                                ]
                            deadline = time.monotonic() + 15.0
                            for w in lingering:
                                if self._closed.is_set():
                                    return
                                remaining = deadline - time.monotonic()
                                if remaining <= 0:
                                    break
                                w.join(timeout=remaining)
                            if self._closed.is_set():
                                return
                            if any(w.is_alive() for w in lingering):
                                _LOGGER.warning("Skipping worker restart after rollback; stubborn worker still alive")
                                return
                            rb_lease = update_coord.mutation_token.acquire(
                                "workspace_switch", f"rollback_resume:{op_id}"
                            )
                            if rb_lease is None:
                                return
                            try:
                                if (
                                    self._closed.is_set()
                                    or workspace_generation() != expected_gen
                                    or active_workspace().root.resolve() != expected_root
                                    or admission.closed
                                ):
                                    return
                                web_mod._start_workspace_workers(self.app)
                            finally:
                                update_coord.mutation_token.release(rb_lease)
                        except Exception:
                            _LOGGER.exception("Failed to restart A workspace workers after rollback")

                    if not self._closed.is_set():
                        rb_thread = threading.Thread(
                            target=_recover_a_workers,
                            daemon=True,
                            name=f"workspace-switch-resume-{op_id[:8]}",
                        )
                        with self._lock:
                            self._last_rollback_thread = rb_thread
                        rb_thread.start()

                rolled_back = True
            except Exception as rb_exc:
                _LOGGER.exception("Workspace switch %s rollback failed; marking restart_required", op_id)
                restart_required = True
                rolled_back = False
                self._append_warning(op_id, f"回滚过程发生异常，请重启界渡：{rb_exc}")
                error_text = f"{error_text}（回滚异常：{_safe_err(rb_exc)}）"
            finally:
                self._commit_window.clear()
                if bundle_b is not None and web_mod is not None:
                    try:
                        web_mod._retire_workspace_state(bundle_b)
                    except Exception:
                        pass
                    bundle_b = None
                if admission_closed and admission is not None:
                    try:
                        admission.reopen()
                    except Exception:
                        pass
                    admission_closed = False

            self._update_record(
                op_id,
                status="failed",
                phase="IDLE",
                failed_phase=failed_phase,
                error=error_text,
                error_code=error_code,
                rolled_back=rolled_back,
                requires_unlock=requires_unlock,
                restart_required=restart_required,
                busy_butler=busy_butler,
                blocking_tasks=blocking_tasks,
                finished_at=_now_iso(),
            )
        finally:
            self._commit_window.clear()
            if admission_closed and admission is not None:
                try:
                    admission.reopen()
                except Exception:
                    pass
            coord = update_coord or getattr(self.app.state, "update_coordinator", None)
            if coord is not None:
                try:
                    coord.mutation_token.release(lease)
                except Exception:
                    _LOGGER.exception("Failed to release mutation_token for workspace switch %s", op_id)
            with self._lock:
                if self._active_thread is threading.current_thread():
                    self._active_thread = None
                rec = self._history.get(op_id)
                if rec is not None and rec.get("status") == "running":
                    now_stamp = _now_iso()
                    rec["status"] = "failed"
                    rec["phase"] = "IDLE"
                    rec["failed_phase"] = rec.get("failed_phase") or current_phase
                    rec["error"] = rec.get("error") or "工作区切换异常中止"
                    rec["error_code"] = rec.get("error_code") or f"{current_phase.lower()}_error"
                    rec["rolled_back"] = not commit_succeeded
                    rec["updated_at"] = now_stamp
                    rec["finished_at"] = now_stamp
            switch_done.set()

    def _resume_watch_after_rollback(
        self,
        *,
        op_id: str,
        local_data: Path,
        program_root: Path,
        launch_id: str,
        from_ctx,
        target_ctx,
        watch_quiesced: bool,
    ) -> None:
        try:
            write_watch_switch_command(
                local_data,
                operation_id=op_id,
                launch_id=launch_id,
                bridge_dir=program_root,
                action="resume",
                from_vault=from_ctx.root,
                to_vault=target_ctx.root,
                to_workspace_id=getattr(target_ctx, "workspace_id", None),
                ttl_seconds=self._timeout("watch_ttl"),
            )
            wait_budget = self._timeout("watch_resume") if watch_quiesced else min(0.5, self._timeout("watch_resume"))
            deadline = time.monotonic() + max(0.05, wait_budget)
            resumed = False
            while time.monotonic() < deadline:
                ack = read_watch_switch_ack(local_data, op_id, launch_id, bridge_dir=program_root)
                if ack and ack.get("state") == "resumed":
                    resumed = True
                    self._update_record(op_id, watch_handoff="resumed")
                    break
                time.sleep(0.05)
            if watch_quiesced and not resumed:
                self._update_record(op_id, watch_handoff="failed")
                self._append_warning(op_id, "等待文件监听进程恢复原工作区超时")
        except Exception as exc:
            self._append_warning(op_id, f"通知文件监听进程恢复失败：{exc}")
        finally:
            clear_watch_switch_command(local_data, op_id)
            _prune_old_watch_acks(local_data)
