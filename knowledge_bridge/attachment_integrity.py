"""Publish complete attachment bytes without trusting or replacing existing evidence."""
from __future__ import annotations

import errno
import hashlib
import io
import os
import tempfile
import time
from functools import lru_cache
from pathlib import Path

from .attachment_policy import (
    ATTACHMENT_STATUS_SOURCE_MISSING,
    SKIPPED_ATTACHMENT_STATUSES,
    normalize_attachment_row,
)

_HARDLINK_UNSUPPORTED_ERRNOS = frozenset(
    code
    for name in ("EXDEV", "ENOTSUP", "EOPNOTSUPP", "EMLINK")
    if (code := getattr(errno, name, None)) is not None
)
_HARDLINK_UNSUPPORTED_WINERRORS = frozenset({1, 17, 50, 1142})


class AttachmentSizeLimitExceeded(OSError):
    """Raised mid-stream when an auto-archived attachment grows past the size limit."""

    def __init__(self, read_bytes: int, limit_bytes: int):
        super().__init__(f"附件读取体积（{read_bytes} 字节）超过自动归档上限（{limit_bytes} 字节）")
        self.read_bytes = int(read_bytes)
        self.limit_bytes = int(limit_bytes)


def _is_hardlink_unsupported_error(exc: OSError) -> bool:
    if exc.errno in _HARDLINK_UNSUPPORTED_ERRNOS:
        return True
    if getattr(exc, "winerror", None) in _HARDLINK_UNSUPPORTED_WINERRORS:
        return True
    return False


@lru_cache(maxsize=512)
def _sha256(path: Path, signature: tuple) -> str:
    # Status polling must not reread a large moved attachment on every tick.
    with path.open('rb') as stream:
        return hashlib.file_digest(stream, 'sha256').hexdigest()


def _verify_file_sha256(path: Path, expected_sha256: str, expected_size: int | None = None) -> None:
    actual = hashlib.sha256()
    actual_size = 0
    with path.open('rb') as stored:
        while chunk := stored.read(1024 * 1024):
            actual.update(chunk)
            actual_size += len(chunk)
    if actual.hexdigest() != expected_sha256 or (expected_size is not None and actual_size != expected_size):
        raise OSError('已归档附件SHA256校验失败；保留现有实体等待核查')


def session_attachment(root: Path, folder: Path, row: dict) -> dict:
    """Project a title-dependent ledger path without rewriting historical rows."""
    row = normalize_attachment_row(row)
    status = str(row.get('status') or '').strip().casefold()
    if status in SKIPPED_ATTACHMENT_STATUSES:
        return row
    stored = row.get('stored_path')
    digest = row.get('sha256')
    if not isinstance(stored, str) or not digest or row.get('missing') or row.get('archived_path'):
        return row
    path = Path(stored)
    if path.is_absolute() or path.parent.name != '02_附件':
        return row
    resolved_root = Path(root).resolve()
    resolved_folder = Path(folder).resolve()
    if not resolved_folder.is_relative_to(resolved_root):
        return row
    current = resolved_folder.relative_to(resolved_root)
    old_folder = path.parent.parent
    if old_folder == current or old_folder.parent != current.parent:
        return row
    # A different session may already occupy the old title. Only consider
    # the exact entity in this session's folder, verified by its full digest.
    candidate = resolved_folder / '02_附件' / path.name
    try:
        resolved = candidate.resolve()
        if resolved == resolved_folder / '02_附件' / path.name and resolved.is_relative_to(resolved_root):
            stat = resolved.stat()
            sig = (stat.st_dev, stat.st_ino, stat.st_size, stat.st_mtime_ns, stat.st_ctime_ns)
            if _sha256(resolved, sig) == digest:
                return dict(row, stored_path=resolved.relative_to(resolved_root).as_posix())
    except OSError:
        pass
    return dict(row, status=ATTACHMENT_STATUS_SOURCE_MISSING, missing=True, stored_path=None)


def _stream_to_temp(
    temp_dir: Path,
    *,
    source=None,
    data=None,
    expected_sha256=None,
    expected_size=None,
    expected_mtime_ns=None,
    max_bytes: int | None = None,
) -> tuple[Path, str, int]:
    temp_dir.mkdir(parents=True, exist_ok=True)
    temporary: Path | None = None
    try:
        with (io.BytesIO(data) if data is not None else Path(source).open('rb')) as incoming:
            before = os.fstat(incoming.fileno()) if data is None else None
            if before is not None:
                if expected_mtime_ns is not None and before.st_mtime_ns != expected_mtime_ns:
                    raise OSError('附件读取前来源发生变化，请重试')
                if expected_size is not None and before.st_size != expected_size:
                    raise OSError('附件读取前来源发生变化，请重试')
                if max_bytes is not None and before.st_size > max_bytes:
                    raise AttachmentSizeLimitExceeded(before.st_size, max_bytes)
            elif max_bytes is not None and len(data) > max_bytes:
                raise AttachmentSizeLimitExceeded(len(data), max_bytes)
            digest = hashlib.sha256()
            size = 0
            with tempfile.NamedTemporaryFile(dir=temp_dir, prefix='.attachment-', delete=False) as outgoing:
                temporary = Path(outgoing.name)
                while chunk := incoming.read(1024 * 1024):
                    size += len(chunk)
                    if max_bytes is not None and size > max_bytes:
                        raise AttachmentSizeLimitExceeded(size, max_bytes)
                    outgoing.write(chunk)
                    digest.update(chunk)
                outgoing.flush()
                os.fsync(outgoing.fileno())
            if before is not None:
                after = os.fstat(incoming.fileno())
                if (before.st_size, before.st_mtime_ns) != (after.st_size, after.st_mtime_ns):
                    raise OSError('附件读取期间来源发生变化，请重试')
        sha = digest.hexdigest()
        if ((expected_sha256 is not None and sha.casefold() != expected_sha256.casefold()) or
                (expected_size is not None and size != expected_size)):
            raise OSError('来源附件在核验后发生变化；未归档该文件')
        return temporary, sha, size
    except BaseException:
        if temporary is not None:
            temporary.unlink(missing_ok=True)
        raise


def _publish_temp(temporary: Path, destination: Path, sha: str, size: int) -> tuple[bool, Path | None]:
    """Atomically publish temp file to destination and verify SHA-256 readback."""
    destination.parent.mkdir(parents=True, exist_ok=True)
    duplicate = False
    remaining_temp: Path | None = temporary
    try:
        # Same-volume hard link atomically publishes completed bytes and never clobbers.
        os.link(temporary, destination)
    except FileExistsError:
        duplicate = True
    except OSError as exc:
        if not _is_hardlink_unsupported_error(exc):
            raise
        for attempt in range(4):
            if destination.exists():
                duplicate = True
                break
            try:
                os.replace(temporary, destination)
                remaining_temp = None
                break
            except PermissionError as rep_exc:
                winerr = getattr(rep_exc, "winerror", None)
                if winerr in {5, 32} or rep_exc.errno in {errno.EACCES, errno.EPERM}:
                    if attempt < 3:
                        time.sleep(0.02 * (attempt + 1))
                    if destination.exists():
                        duplicate = True
                        break
                    if attempt == 3:
                        raise
                else:
                    raise
    _verify_file_sha256(destination, sha, size)
    return duplicate, remaining_temp


def store_verified(
    folder: Path,
    name_for_digest,
    *,
    source=None,
    data=None,
    expected_sha256=None,
    expected_size=None,
    expected_mtime_ns=None,
    max_bytes: int | None = None,
):
    folder = Path(folder)
    temporary: Path | None = None
    try:
        temporary, sha, size = _stream_to_temp(
            folder,
            source=source,
            data=data,
            expected_sha256=expected_sha256,
            expected_size=expected_size,
            expected_mtime_ns=expected_mtime_ns,
            max_bytes=max_bytes,
        )
        destination = folder / name_for_digest(sha)
        duplicate, temporary = _publish_temp(temporary, destination, sha, size)
        return destination, sha, size, duplicate
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)


def store_blob_verified(
    blob_root: Path,
    extension: str,
    *,
    source=None,
    data=None,
    expected_sha256=None,
    expected_size=None,
    expected_mtime_ns=None,
    max_bytes: int | None = None,
) -> tuple[Path, str, int, bool]:
    """Stream-verify into workspace CAS pool: <blob_root>/<sha256[:2]>/<sha256><ext>."""
    root = Path(blob_root)
    staging = root / '.staging'
    temporary: Path | None = None
    try:
        temporary, sha, size = _stream_to_temp(
            staging,
            source=source,
            data=data,
            expected_sha256=expected_sha256,
            expected_size=expected_size,
            expected_mtime_ns=expected_mtime_ns,
            max_bytes=max_bytes,
        )
        destination = root / sha[:2] / f'{sha}{extension}'
        duplicate, temporary = _publish_temp(temporary, destination, sha, size)
        return destination, sha, size, duplicate
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)


def project_blob_to_session(
    blob_path: Path,
    session_attachments_dir: Path,
    filename: str,
    *,
    expected_sha256: str,
    expected_size: int | None = None,
    allow_copy_fallback: bool = True,
    already_verified: bool = False,
) -> tuple[Path, bool, bool]:
    """Hard-link a verified CAS blob into a session's 02_附件/, with controlled fallback.

    Returns (stored_path, session_duplicate, projected_in_session).
    When allow_copy_fallback is False (cold-blob tier on cross-volume/no-hardlink FS),
    keeps the single entity strictly in cold-blobs without creating a duplicate copy.
    """
    session_dir = Path(session_attachments_dir)
    session_dir.mkdir(parents=True, exist_ok=True)
    destination = session_dir / filename
    try:
        os.link(blob_path, destination)
        return destination, False, True
    except FileExistsError:
        if already_verified:
            try:
                st_b = os.stat(blob_path)
                st_d = os.stat(destination)
                if st_b.st_dev == st_d.st_dev and st_b.st_ino == st_d.st_ino and (
                    expected_size is None or st_d.st_size == expected_size
                ):
                    return destination, True, True
            except OSError:
                pass
        _verify_file_sha256(destination, expected_sha256, expected_size)
        return destination, True, True
    except OSError as exc:
        if not _is_hardlink_unsupported_error(exc):
            raise
        if not allow_copy_fallback:
            if already_verified:
                st = Path(blob_path).stat()
                if expected_size is not None and st.st_size != expected_size:
                    raise OSError('已归档附件SHA256校验失败；保留现有实体等待核查')
            else:
                _verify_file_sha256(blob_path, expected_sha256, expected_size)
            return Path(blob_path), False, False
        copied, _, _, dup = store_verified(
            session_dir,
            lambda _sha: filename,
            source=blob_path,
            expected_sha256=expected_sha256,
            expected_size=expected_size,
        )
        return copied, dup, True
