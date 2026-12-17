"""Attachment security guardrails, status taxonomy, and cold-blob large-file queue."""
from __future__ import annotations

import hashlib
import os
import re
import stat
import threading
import urllib.parse
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from filelock import FileLock

from .durable_state import read_object, write_object
from .workspace import WorkspaceContext, require_active_workspace


DEFAULT_MAX_AUTO_ARCHIVE_BYTES = 50 * 1024 * 1024  # 50 MiB

ATTACHMENT_STATUS_AVAILABLE = "available"
ATTACHMENT_STATUS_SOURCE_MISSING = "source_missing"
ATTACHMENT_STATUS_SKIPPED_OVERSIZE = "skipped_oversize"
ATTACHMENT_STATUS_SKIPPED_DIRECTORY = "skipped_directory"
ATTACHMENT_STATUS_SKIPPED_SENSITIVE = "skipped_sensitive"
ATTACHMENT_STATUS_SKIPPED_POLICY = "skipped_policy"

SKIPPED_ATTACHMENT_STATUSES = frozenset({
    ATTACHMENT_STATUS_SKIPPED_OVERSIZE,
    ATTACHMENT_STATUS_SKIPPED_DIRECTORY,
    ATTACHMENT_STATUS_SKIPPED_SENSITIVE,
    ATTACHMENT_STATUS_SKIPPED_POLICY,
})
MISSING_ATTACHMENT_STATUSES = frozenset({"missing", ATTACHMENT_STATUS_SOURCE_MISSING})
SKIPPED_STATUS_LABELS = {
    ATTACHMENT_STATUS_SKIPPED_OVERSIZE: "已跳过：超过50MiB待确认",
    ATTACHMENT_STATUS_SKIPPED_DIRECTORY: "已跳过：目录不递归归档",
    ATTACHMENT_STATUS_SKIPPED_SENSITIVE: "已跳过：敏感路径拦截",
    ATTACHMENT_STATUS_SKIPPED_POLICY: "已跳过：安全策略拦截",
}

_EXTENDED_LOCAL_DRIVE_RE = re.compile(r"^\\\\\?\\[A-Za-z]:\\")
_LEADING_SLASH_DRIVE_RE = re.compile(r"^/[A-Za-z]:[\\/]")
_PATH_LIKE_REF_RE = re.compile(r"^(?:[A-Za-z]:[\\/]|[\\/]|file:)", re.I)
_SENSITIVE_SUFFIXES = frozenset({".key", ".pem", ".p12", ".pfx", ".jks", ".kdbx"})
_SENSITIVE_EXACT_NAMES = frozenset({
    ".env",
    "id_rsa",
    "id_ed25519",
    "id_ecdsa",
    "login data",
    "login data-journal",
    "login data-wal",
    "cookies",
    "cookies-journal",
    "cookies-wal",
    "local state",
    "web data",
    "web data-journal",
    "web data-wal",
})
_SENSITIVE_DIR_SEGMENTS = frozenset({".ssh", ".aws", ".gnupg"})
_SENSITIVE_JIEDU_SUBDIRS = frozenset({"protected", "control", "keys"})
_FILE_ATTRIBUTE_REPARSE_POINT = 0x0400

_LARGE_QUEUE_PUBLIC_FIELDS = (
    "item_id",
    "dedup_key",
    "session_key",
    "source_key",
    "source_session_id",
    "session_title",
    "message_id",
    "source_reference",
    "original_name",
    "mime_type",
    "media_type",
    "size_bytes",
    "limit_bytes",
    "status",
    "source_mtime_ns",
    "created_at",
    "updated_at",
    "decided_at",
    "storage_tier",
    "cold_blob_path",
    "stored_path",
    "sha256",
    "error",
)

_queue_locks: dict[str, FileLock] = {}
_queue_locks_guard = threading.Lock()
_confirm_locks: dict[tuple[str, str], threading.Lock] = {}
_confirm_locks_guard = threading.Lock()


class LargeAttachmentNotFoundError(LookupError):
    """Requested pending/processed large-attachment item does not exist."""


class LargeAttachmentConflictError(ValueError):
    """Source file disappeared/mutated or item state conflicts with requested action."""


class LargeAttachmentPolicyError(ValueError):
    """Source file failed non-size safety guardrails (UNC, symlink, directory, sensitive)."""


@dataclass(frozen=True)
class AttachmentInspection:
    allowed: bool
    status: str
    reason: str | None = None
    resolved_path: Path | None = None
    size_bytes: int | None = None
    mtime_ns: int | None = None


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def is_attachment_skipped(row: dict[str, Any] | None) -> bool:
    if not isinstance(row, dict):
        return False
    return str(row.get("status") or "").strip().casefold() in SKIPPED_ATTACHMENT_STATUSES


def is_attachment_missing(row: dict[str, Any] | None) -> bool:
    if not isinstance(row, dict):
        return False
    status = str(row.get("status") or "").strip().casefold()
    if status in SKIPPED_ATTACHMENT_STATUSES:
        return False
    if status in {"available", "mapped"} and not row.get("missing"):
        return False
    return bool(row.get("missing")) or status in MISSING_ATTACHMENT_STATUSES


def normalize_attachment_row(row: dict[str, Any]) -> dict[str, Any]:
    """Normalize first-class attachment statuses while keeping legacy ledgers compatible."""
    if not isinstance(row, dict):
        return row
    status = str(row.get("status") or "").strip().casefold()
    if status in SKIPPED_ATTACHMENT_STATUSES:
        if row.get("status") == status and row.get("missing") is False and row.get("skipped") is True:
            return row
        return dict(row, status=status, missing=False, skipped=True)
    if status in {"available", "mapped"} and not row.get("missing"):
        if row.get("missing") is False:
            return row
        return dict(row, missing=False)
    if bool(row.get("missing")) or status in {"missing", ATTACHMENT_STATUS_SOURCE_MISSING}:
        if row.get("status") == ATTACHMENT_STATUS_SOURCE_MISSING and row.get("missing") is True:
            return row
        return dict(row, status=ATTACHMENT_STATUS_SOURCE_MISSING, missing=True)
    if not status and not row.get("stored_path") and not row.get("sha256"):
        return dict(row, status=ATTACHMENT_STATUS_SOURCE_MISSING, missing=True)
    return row


def _unquote_fully(text: str, max_rounds: int = 4) -> str:
    cur = text
    for _ in range(max_rounds):
        nxt = urllib.parse.unquote(cur)
        if nxt == cur:
            break
        cur = nxt
    return cur


def attachment_counts_metadata(rows: list[dict[str, Any]]) -> dict[str, int]:
    """Compute consistent manifest attachment counts across available/missing/skipped."""
    available = 0
    skipped = 0
    missing = 0
    for row in rows:
        norm = normalize_attachment_row(row)
        st = str(norm.get("status") or "").strip().casefold()
        if st in {"available", "mapped"} and not norm.get("missing"):
            available += 1
        elif st in SKIPPED_ATTACHMENT_STATUSES:
            skipped += 1
        elif is_attachment_missing(norm):
            missing += 1
    return {
        "attachment_count": len(rows),
        "available_attachment_count": available,
        "missing_attachment_count": missing,
        "skipped_attachment_count": skipped,
    }


def is_unc_or_device_path(raw: str | os.PathLike[str] | None) -> bool:
    """Detect UNC network paths, remote/encoded file:// URIs, and NT device paths without syscalls."""
    if raw is None:
        return False
    text = os.fspath(raw)
    if not isinstance(text, str):
        return True
    s = text.strip()
    if not s:
        return False
    if "\x00" in s:
        return True
    low = s.casefold()
    if low.startswith("file:"):
        rest = _unquote_fully(s[5:])
        if "\x00" in rest:
            return True
        if rest.startswith(("\\\\", "\\/", "/\\")):
            return True
        try:
            parsed = urllib.parse.urlparse(s)
        except ValueError:
            return True
        netloc = _unquote_fully(parsed.netloc or "").strip()
        if netloc.casefold() not in {"", "localhost"}:
            return True
        decoded = _unquote_fully(parsed.path or "")
        if "\x00" in decoded:
            return True
        if len(decoded) >= 2 and decoded[0] in "\\/" and decoded[1] in "\\/":
            return True
        if _LEADING_SLASH_DRIVE_RE.match(decoded):
            decoded = decoded[1:]
        elif decoded.startswith("\\"):
            return True
        return is_unc_or_device_path(decoded)
    if len(s) >= 2 and s[0] in "\\/" and s[1] in "\\/":
        # Exempt ONLY canonical extended local drive paths (\\?\C:\...);
        # reject all bare/mixed-slash UNC (\\, //, \/, /\) and device namespaces (\\.\, \/.\).
        return not bool(_EXTENDED_LOCAL_DRIVE_RE.match(s))
    return False


def _path_segments_casefold(raw: str | os.PathLike[str]) -> list[str]:
    text = os.fspath(raw).strip()
    if _EXTENDED_LOCAL_DRIVE_RE.match(text):
        text = text[4:]
    normalized = text.replace("\\", "/")
    return [part.casefold() for part in normalized.split("/") if part and part != "."]


def is_sensitive_path(raw: str | os.PathLike[str], *, workspace_root: Path | None = None) -> bool:
    """Case-insensitive segment & filename blacklist for secrets, credentials, and Jiedu control dirs."""
    parts = _path_segments_casefold(raw)
    if not parts:
        return False
    filename = parts[-1]
    dir_parts = parts[:-1]

    if filename in _SENSITIVE_EXACT_NAMES or filename.startswith(".env."):
        return True
    dot_idx = filename.rfind(".")
    if dot_idx > 0 and filename[dot_idx:] in _SENSITIVE_SUFFIXES:
        return True
    if any(seg in _SENSITIVE_DIR_SEGMENTS for seg in dir_parts):
        return True
    for idx in range(len(dir_parts) - 1):
        if dir_parts[idx] == ".jiedu" and dir_parts[idx + 1] in _SENSITIVE_JIEDU_SUBDIRS:
            return True
    if len(parts) >= 2 and parts[-2] == ".jiedu" and parts[-1] in _SENSITIVE_JIEDU_SUBDIRS:
        return True

    if workspace_root is not None:
        ws_parts = _path_segments_casefold(workspace_root)
        if ws_parts and len(parts) > len(ws_parts) + 1 and parts[: len(ws_parts)] == ws_parts:
            rel = parts[len(ws_parts) :]
            if len(rel) >= 2 and rel[0] == ".jiedu" and rel[1] in _SENSITIVE_JIEDU_SUBDIRS:
                return True
    return False


def inspect_local_attachment_source(
    source: str | os.PathLike[str] | None,
    *,
    workspace_root: Path | None = None,
    max_bytes: int | None = None,
    allow_oversize: bool = False,
) -> AttachmentInspection:
    """Run all four attachment security guardrails before any copy or hash read."""
    if source is None:
        return AttachmentInspection(False, ATTACHMENT_STATUS_SOURCE_MISSING, "missing_locator")
    raw_str = os.fspath(source).strip()
    if not raw_str:
        return AttachmentInspection(False, ATTACHMENT_STATUS_SOURCE_MISSING, "missing_locator")

    # Gate 1: Block UNC / remote file:// / NT device paths BEFORE any resolve/exists/stat/lstat.
    if is_unc_or_device_path(raw_str):
        return AttachmentInspection(False, ATTACHMENT_STATUS_SKIPPED_POLICY, "unc_network_path_blocked")

    candidate = Path(raw_str)

    # Gate 2: Inspect the target itself via lstat without following symlinks.
    try:
        st = os.lstat(candidate)
    except FileNotFoundError:
        if is_sensitive_path(raw_str, workspace_root=workspace_root):
            return AttachmentInspection(False, ATTACHMENT_STATUS_SKIPPED_SENSITIVE, "sensitive_path_blocked")
        return AttachmentInspection(False, ATTACHMENT_STATUS_SOURCE_MISSING, "source_not_found")
    except OSError:
        if is_sensitive_path(raw_str, workspace_root=workspace_root):
            return AttachmentInspection(False, ATTACHMENT_STATUS_SKIPPED_SENSITIVE, "sensitive_path_blocked")
        return AttachmentInspection(False, ATTACHMENT_STATUS_SOURCE_MISSING, "source_unreadable")

    mode = st.st_mode
    file_attrs = int(getattr(st, "st_file_attributes", 0) or 0)
    if stat.S_ISLNK(mode) or bool(file_attrs & _FILE_ATTRIBUTE_REPARSE_POINT):
        return AttachmentInspection(False, ATTACHMENT_STATUS_SKIPPED_POLICY, "symlink_or_reparse_blocked")
    if stat.S_ISDIR(mode):
        return AttachmentInspection(False, ATTACHMENT_STATUS_SKIPPED_DIRECTORY, "directory_not_archived")
    if not stat.S_ISREG(mode):
        return AttachmentInspection(False, ATTACHMENT_STATUS_SKIPPED_POLICY, "non_regular_file_blocked")

    # Gate 3: Resolve realpath, re-verify non-UNC (blocks parent directory junctions -> UNC),
    # and apply case-insensitive sensitive/key/credential/Jiedu protected directory blacklist.
    try:
        real_str = os.path.realpath(str(candidate))
    except OSError:
        return AttachmentInspection(False, ATTACHMENT_STATUS_SOURCE_MISSING, "source_unresolvable")

    if is_unc_or_device_path(real_str):
        return AttachmentInspection(False, ATTACHMENT_STATUS_SKIPPED_POLICY, "resolved_unc_network_path_blocked")
    if is_sensitive_path(raw_str, workspace_root=workspace_root) or is_sensitive_path(
        real_str, workspace_root=workspace_root
    ):
        return AttachmentInspection(False, ATTACHMENT_STATUS_SKIPPED_SENSITIVE, "sensitive_path_blocked")

    # Gate 4: Default 50 MiB auto-archive size limit (bypassed only for owner cold-blob confirm).
    limit = DEFAULT_MAX_AUTO_ARCHIVE_BYTES if max_bytes is None else int(max_bytes)
    size_bytes = int(st.st_size)
    mtime_ns = int(st.st_mtime_ns)
    if not allow_oversize and size_bytes > limit:
        return AttachmentInspection(
            False,
            ATTACHMENT_STATUS_SKIPPED_OVERSIZE,
            "exceeds_auto_archive_limit",
            resolved_path=Path(real_str),
            size_bytes=size_bytes,
            mtime_ns=mtime_ns,
        )

    return AttachmentInspection(
        True,
        ATTACHMENT_STATUS_AVAILABLE,
        None,
        resolved_path=Path(real_str),
        size_bytes=size_bytes,
        mtime_ns=mtime_ns,
    )


def _queue_path(context: WorkspaceContext) -> Path:
    return context.queues / "large-attachments.json"


def _locators_path(context: WorkspaceContext) -> Path:
    return context.state / "large-attachment-locators.json"


@contextmanager
def _queue_lock(context: WorkspaceContext):
    context.queues.mkdir(parents=True, exist_ok=True)
    key = str((context.queues / "large-attachments.lock").resolve())
    with _queue_locks_guard:
        lock = _queue_locks.setdefault(key, FileLock(key))
    with lock:
        yield


@contextmanager
def _item_confirm_guard(context: WorkspaceContext, item_id: str):
    key = (str(context.root.resolve()), str(item_id))
    with _confirm_locks_guard:
        lock = _confirm_locks.setdefault(key, threading.Lock())
    with lock:
        yield


def _load_queue_unlocked(context: WorkspaceContext) -> dict[str, Any]:
    raw = read_object(_queue_path(context), {"format": "large-attachments-v1", "items": {}})
    items = raw.get("items") if isinstance(raw, dict) else None
    if not isinstance(items, dict):
        items = {}
    return {"format": "large-attachments-v1", "items": items}


def _save_queue_unlocked(context: WorkspaceContext, data: dict[str, Any]) -> None:
    write_object(_queue_path(context), data, backup=True)


def _load_locators_unlocked(context: WorkspaceContext) -> dict[str, dict[str, Any]]:
    raw = read_object(_locators_path(context), {"locators": {}})
    locators = raw.get("locators") if isinstance(raw, dict) else None
    return locators if isinstance(locators, dict) else {}


def _save_locators_unlocked(context: WorkspaceContext, locators: dict[str, dict[str, Any]]) -> None:
    write_object(_locators_path(context), {"format": "large-attachment-locators-v1", "locators": locators}, backup=False)


def _public_large_item(item: dict[str, Any]) -> dict[str, Any]:
    return {k: item.get(k) for k in _LARGE_QUEUE_PUBLIC_FIELDS if k in item}


def _large_dedup_key(
    session_key: str,
    message_id: str,
    source_reference: str,
    size_bytes: int,
    source_mtime_ns: int | None,
) -> str:
    payload = "\0".join((
        str(session_key),
        str(message_id),
        str(source_reference),
        str(int(size_bytes)),
        str(source_mtime_ns if source_mtime_ns is not None else ""),
    ))
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()[:32]


def _sanitize_public_filename(name: str | None) -> str:
    raw = str(name or "").replace("\\", "/").rstrip("/")
    tail = raw.rsplit("/", 1)[-1].strip() if raw else ""
    return tail or "未命名附件"


def _sanitize_public_reference(reference: str | None) -> str:
    raw = str(reference or "").strip()
    if not raw:
        return "ref:unknown"
    if _PATH_LIKE_REF_RE.match(raw) or is_unc_or_device_path(raw):
        return "path-ref:" + hashlib.sha256(raw.encode("utf-8")).hexdigest()[:16]
    return raw


def enqueue_large_attachment(
    context: WorkspaceContext,
    *,
    session_key: str,
    source_key: str | None,
    source_session_id: str | None,
    session_title: str | None,
    message_id: str,
    source_reference: str,
    original_name: str,
    mime_type: str | None,
    media_type: str | None,
    size_bytes: int,
    limit_bytes: int,
    source_mtime_ns: int | None,
    local_path: str | os.PathLike[str] | None,
) -> dict[str, Any]:
    """Record an oversize (>50 MiB) attachment for owner cold-blob confirmation without leaking raw paths."""
    raw_ref = str(source_reference or "")
    public_ref = _sanitize_public_reference(raw_ref)
    public_name = _sanitize_public_filename(original_name)
    dedup_key = _large_dedup_key(session_key, message_id, raw_ref, size_bytes, source_mtime_ns)
    item_id = f"lg-{dedup_key[:16]}"
    now = _now()

    with _queue_lock(context):
        data = _load_queue_unlocked(context)
        items = data["items"]
        existing = items.get(item_id)
        if existing is None:
            existing = next(
                (row for row in items.values() if isinstance(row, dict) and row.get("dedup_key") == dedup_key),
                None,
            )
        if existing is not None:
            existing_status = str(existing.get("status") or "")
            if existing_status in {"ignored", "archived_cold"}:
                return _public_large_item(existing)
            existing["session_title"] = session_title or existing.get("session_title")
            existing["original_name"] = public_name
            existing["source_reference"] = public_ref
            existing["updated_at"] = now
            _save_queue_unlocked(context, data)
            if local_path is not None:
                locators = _load_locators_unlocked(context)
                locators[existing["item_id"]] = {
                    "local_path": os.fspath(local_path),
                    "source_reference": raw_ref,
                    "size_bytes": int(size_bytes),
                    "mtime_ns": source_mtime_ns,
                    "updated_at": now,
                }
                _save_locators_unlocked(context, locators)
            return _public_large_item(existing)

        record: dict[str, Any] = {
            "item_id": item_id,
            "dedup_key": dedup_key,
            "session_key": str(session_key),
            "source_key": source_key,
            "source_session_id": source_session_id,
            "session_title": session_title,
            "message_id": str(message_id),
            "source_reference": public_ref,
            "original_name": public_name,
            "mime_type": mime_type,
            "media_type": media_type,
            "size_bytes": int(size_bytes),
            "limit_bytes": int(limit_bytes),
            "status": "pending",
            "source_mtime_ns": source_mtime_ns,
            "created_at": now,
            "updated_at": now,
            "decided_at": None,
            "storage_tier": None,
            "cold_blob_path": None,
            "stored_path": None,
            "sha256": None,
            "error": None,
        }
        items[item_id] = record
        _save_queue_unlocked(context, data)
        if local_path is not None:
            locators = _load_locators_unlocked(context)
            locators[item_id] = {
                "local_path": os.fspath(local_path),
                "source_reference": raw_ref,
                "size_bytes": int(size_bytes),
                "mtime_ns": source_mtime_ns,
                "updated_at": now,
            }
            _save_locators_unlocked(context, locators)
        return _public_large_item(record)


def list_large_attachments(
    context: WorkspaceContext | None = None,
    *,
    status: str | None = None,
    limit: int = 100,
) -> dict[str, Any]:
    """List pending/processed large attachments without exposing raw local paths."""
    ws = context or require_active_workspace()
    if not ws.initialized:
        raise ValueError("尚未选择或初始化工作区")
    limit = max(1, min(500, int(limit)))
    filter_status = str(status or "").strip().casefold()
    if filter_status in {"", "all"}:
        filter_status = ""
    elif filter_status not in {"pending", "archived_cold", "ignored"}:
        raise ValueError(f"无效的大文件状态筛选：{status}")

    with _queue_lock(ws):
        data = _load_queue_unlocked(ws)
        all_rows = [row for row in data["items"].values() if isinstance(row, dict)]

    counts = {"pending": 0, "archived_cold": 0, "ignored": 0, "total": len(all_rows)}
    for row in all_rows:
        st = str(row.get("status") or "")
        if st in counts:
            counts[st] += 1

    filtered = [row for row in all_rows if not filter_status or str(row.get("status") or "") == filter_status]
    filtered.sort(key=lambda r: (str(r.get("updated_at") or ""), str(r.get("item_id") or "")), reverse=True)
    return {
        "items": [_public_large_item(row) for row in filtered[:limit]],
        "counts": counts,
        "default_limit_bytes": DEFAULT_MAX_AUTO_ARCHIVE_BYTES,
    }


def confirm_large_attachment(
    context: WorkspaceContext | None,
    item_id: str,
) -> dict[str, Any]:
    """Owner-confirmed lock-free streaming archive of an oversize file into .jiedu/cold-blobs/."""
    ws = context or require_active_workspace()
    if not ws.initialized:
        raise ValueError("尚未选择或初始化工作区")
    item_key = str(item_id or "").strip()
    if not item_key:
        raise LargeAttachmentNotFoundError("待处理大文件条目编号不能为空")

    with _item_confirm_guard(ws, item_key):
        with _queue_lock(ws):
            data = _load_queue_unlocked(ws)
            item = data["items"].get(item_key)
            if not isinstance(item, dict):
                raise LargeAttachmentNotFoundError("找不到指定的待处理大文件条目")
            cur_status = str(item.get("status") or "")
            if cur_status == "archived_cold":
                return {
                    "ok": True,
                    "already_archived": True,
                    "item": _public_large_item(item),
                    "attachment": {
                        "source_message_id": item.get("message_id"),
                        "source_reference": item.get("source_reference"),
                        "sha256": item.get("sha256"),
                        "stored_path": item.get("stored_path"),
                        "blob_path": item.get("cold_blob_path"),
                        "storage_tier": item.get("storage_tier") or "cold_blob",
                        "status": ATTACHMENT_STATUS_AVAILABLE,
                        "missing": False,
                    },
                }
            if cur_status == "ignored":
                raise LargeAttachmentConflictError("该大文件已标记为仅留引用/忽略，无法直接归档")
            locators = _load_locators_unlocked(ws)
            locator = locators.get(item_key)
            if not isinstance(locator, dict) or not locator.get("local_path"):
                raise LargeAttachmentConflictError("原始大文件的本机来源定位已失效，请重新同步后再确认")
            local_path = str(locator["local_path"])
            actual_reference = str(locator.get("source_reference") or item["source_reference"])
            expected_size = int(locator.get("size_bytes") if locator.get("size_bytes") is not None else item["size_bytes"])
            expected_mtime_ns = locator.get("mtime_ns")
            if expected_mtime_ns is None:
                expected_mtime_ns = item.get("source_mtime_ns")
            item_snapshot = dict(item)

        # Validate non-size guardrails and unchanged source fingerprint OUTSIDE both locks.
        inspection = inspect_local_attachment_source(
            local_path,
            workspace_root=ws.root,
            allow_oversize=True,
        )
        if inspection.status == ATTACHMENT_STATUS_SOURCE_MISSING:
            raise LargeAttachmentConflictError("原始大文件已不存在或已被移动，拒绝静默冒名顶替，请重新核对")
        if not inspection.allowed:
            raise LargeAttachmentPolicyError(
                f"安全护栏拦截，禁止将此路径归档至冷仓（{inspection.status}：{inspection.reason}）"
            )
        if inspection.size_bytes != expected_size or (
            expected_mtime_ns is not None and inspection.mtime_ns != int(expected_mtime_ns)
        ):
            raise LargeAttachmentConflictError(
                "原始大文件体积或修改时间已发生变化，拒绝静默冒名顶替，请重新同步后再确认"
            )

        from .archive_store import ArchiveStore, NormalizedAttachment

        store = ArchiveStore(ws, recover=False)
        spec = NormalizedAttachment(
            reference=actual_reference,
            original_name=str(item_snapshot["original_name"]),
            local_path=Path(local_path),
            mime_type=item_snapshot.get("mime_type"),
            media_type=item_snapshot.get("media_type"),
            expected_size=expected_size,
        )
        try:
            att_rows = store.reconcile_attachments(
                str(item_snapshot["session_key"]),
                str(item_snapshot["message_id"]),
                [spec],
                materialize=False,
                allow_oversize=True,
                cold_blob=True,
                expected_mtime_ns=int(expected_mtime_ns) if expected_mtime_ns is not None else None,
            )
        except FileNotFoundError as exc:
            raise LargeAttachmentConflictError("原始大文件在归档读取期间已被删除或移动，请重新核对") from exc
        except OSError as exc:
            if "发生变化" in str(exc):
                raise LargeAttachmentConflictError("原始大文件在归档读取期间发生变化，请重新确认") from exc
            raise

        att_row = att_rows[0] if att_rows else {}
        if att_row.get("status") != ATTACHMENT_STATUS_AVAILABLE or att_row.get("missing"):
            if att_row.get("status") == ATTACHMENT_STATUS_SOURCE_MISSING:
                raise LargeAttachmentConflictError("原始大文件在归档前已移除，未完成冷仓入库")
            raise LargeAttachmentPolicyError(
                f"大文件未通过归档安全校验（{att_row.get('status') or 'unknown'}）"
            )

        session_key = str(item_snapshot["session_key"])
        fresh_atts = store.attachment_status(session_key)
        store.update_session(session_key, metadata=attachment_counts_metadata(fresh_atts))
        store.materialize_session(session_key)

        now = _now()
        with _queue_lock(ws):
            data = _load_queue_unlocked(ws)
            live_item = data["items"].get(item_key)
            if isinstance(live_item, dict):
                live_item.update({
                    "status": "archived_cold",
                    "decided_at": now,
                    "updated_at": now,
                    "storage_tier": att_row.get("storage_tier") or "cold_blob",
                    "cold_blob_path": att_row.get("blob_path") or att_row.get("stored_path"),
                    "stored_path": att_row.get("stored_path"),
                    "sha256": att_row.get("sha256"),
                    "error": None,
                })
                _save_queue_unlocked(ws, data)
                public_item = _public_large_item(live_item)
            else:
                public_item = _public_large_item(item_snapshot | {"status": "archived_cold", "decided_at": now})
            locators = _load_locators_unlocked(ws)
            if item_key in locators:
                locators.pop(item_key, None)
                _save_locators_unlocked(ws, locators)

        return {
            "ok": True,
            "already_archived": False,
            "item": public_item,
            "attachment": att_row,
        }


def ignore_large_attachment(
    context: WorkspaceContext | None,
    item_id: str,
) -> dict[str, Any]:
    """Mark an oversize attachment as ignored (keep reference only) and erase its private locator."""
    ws = context or require_active_workspace()
    if not ws.initialized:
        raise ValueError("尚未选择或初始化工作区")
    item_key = str(item_id or "").strip()
    if not item_key:
        raise LargeAttachmentNotFoundError("待处理大文件条目编号不能为空")

    with _item_confirm_guard(ws, item_key):
        with _queue_lock(ws):
            data = _load_queue_unlocked(ws)
            item = data["items"].get(item_key)
            if not isinstance(item, dict):
                raise LargeAttachmentNotFoundError("找不到指定的待处理大文件条目")
            cur_status = str(item.get("status") or "")
            if cur_status == "archived_cold":
                raise LargeAttachmentConflictError("该大文件已完成冷仓归档，无法再设为忽略")
            now = _now()
            item["status"] = "ignored"
            item["decided_at"] = item.get("decided_at") or now
            item["updated_at"] = now
            _save_queue_unlocked(ws, data)
            locators = _load_locators_unlocked(ws)
            if item_key in locators:
                locators.pop(item_key, None)
                _save_locators_unlocked(ws, locators)
            return {
                "ok": True,
                "item": _public_large_item(item),
            }
