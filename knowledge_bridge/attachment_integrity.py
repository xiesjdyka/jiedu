"""Publish complete attachment bytes without trusting or replacing existing evidence."""
from __future__ import annotations

import hashlib
import io
import os
import tempfile
from functools import lru_cache
from pathlib import Path


@lru_cache(maxsize=512)
def _sha256(path: Path, signature: tuple) -> str:
    # Status polling must not reread a large moved attachment on every tick.
    with path.open('rb') as stream:
        return hashlib.file_digest(stream, 'sha256').hexdigest()


def session_attachment(root: Path, folder: Path, row: dict) -> dict:
    """Project a title-dependent ledger path without rewriting historical rows."""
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
    return dict(row, status='missing', missing=True, stored_path=None)


def store_verified(folder: Path, name_for_digest, *, source=None, data=None,
                   expected_sha256=None, expected_size=None):
    folder.mkdir(parents=True, exist_ok=True)
    temporary = None
    try:
        with (io.BytesIO(data) if data is not None else Path(source).open('rb')) as incoming:
            before = os.fstat(incoming.fileno()) if data is None else None
            digest = hashlib.sha256(); size = 0
            with tempfile.NamedTemporaryFile(dir=folder, prefix='.attachment-', delete=False) as outgoing:
                temporary = Path(outgoing.name)
                while chunk := incoming.read(1024 * 1024):
                    outgoing.write(chunk); digest.update(chunk); size += len(chunk)
                outgoing.flush(); os.fsync(outgoing.fileno())
            if before is not None:
                after = os.fstat(incoming.fileno())
                if (before.st_size, before.st_mtime_ns) != (after.st_size, after.st_mtime_ns):
                    raise OSError('附件读取期间来源发生变化，请重试')
        sha = digest.hexdigest()
        if ((expected_sha256 is not None and sha.casefold() != expected_sha256.casefold()) or
                (expected_size is not None and size != expected_size)):
            raise OSError('来源附件在核验后发生变化；未归档该文件')
        destination = folder / name_for_digest(sha)
        duplicate = False
        try:
            # Same-volume hard link atomically publishes completed bytes and never clobbers.
            os.link(temporary, destination)
        except FileExistsError:
            duplicate = True
        with destination.open('rb') as stored:
            actual = hashlib.sha256(); actual_size = 0
            while chunk := stored.read(1024 * 1024):
                actual.update(chunk); actual_size += len(chunk)
        if actual.hexdigest() != sha or actual_size != size:
            raise OSError('已归档附件SHA256校验失败；保留现有实体等待核查')
        return destination, sha, size, duplicate
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)
