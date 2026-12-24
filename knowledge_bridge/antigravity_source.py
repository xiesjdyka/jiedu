"""Read the visible fields of local Antigravity trajectories, never tool payloads.

Field numbers follow the embedded trajectory.proto/cortex.proto used by the
Windows SQLite format (steps.step_format=0). No client executable or RPC runs.
"""
import hashlib
import mimetypes
import os
import re
import shutil
import sqlite3
import sys
import tempfile
import time
import uuid
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import unquote, urlsplit

from .archive_store import NormalizedAttachment, NormalizedMessage
from .attachment_policy import (
    ATTACHMENT_STATUS_SKIPPED_DIRECTORY,
    ATTACHMENT_STATUS_SKIPPED_POLICY,
    is_unc_or_device_path,
)

_WAL_MAGICS = (b"\x37\x7f\x06\x82", b"\x37\x7f\x06\x83")
_WAL_HEADER_BYTES = 32

_IMAGE_EXTS = frozenset({
    ".png", ".jpg", ".jpeg", ".webp", ".gif", ".bmp", ".svg",
    ".ico", ".heic", ".avif", ".tif", ".tiff",
})
_VIDEO_EXTS = frozenset({
    ".mp4", ".mov", ".mkv", ".avi", ".webm", ".m4v", ".wmv", ".flv",
})
_AUDIO_EXTS = frozenset({
    ".mp3", ".wav", ".m4a", ".ogg", ".flac", ".aac", ".opus", ".wma",
})
_DOCUMENT_EXTS = frozenset({
    ".pdf", ".doc", ".docx", ".xls", ".xlsx", ".ppt", ".pptx",
    ".rtf", ".odt", ".ods", ".odp", ".epub",
})
_DOCUMENT_MIMES = frozenset({
    "application/pdf",
    "application/msword",
    "application/vnd.ms-excel",
    "application/vnd.ms-powerpoint",
    "application/rtf",
})
_TEXT_EXTS = frozenset({
    ".txt", ".md", ".markdown", ".csv", ".tsv", ".json", ".yaml", ".yml",
    ".xml", ".html", ".htm", ".log", ".ini", ".cfg", ".toml", ".py",
    ".js", ".ts", ".tsx", ".jsx", ".css", ".sql", ".sh", ".bat", ".ps1", ".tex",
})
_TEXT_MIMES = frozenset({
    "application/json",
    "application/xml",
    "application/javascript",
    "application/x-yaml",
    "application/yaml",
})
_MIME_DEFAULT_EXT = {
    "image/png": ".png",
    "image/jpeg": ".jpg",
    "image/webp": ".webp",
    "image/gif": ".gif",
    "application/pdf": ".pdf",
    "application/vnd.openxmlformats-officedocument.wordprocessingml.document": ".docx",
    "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet": ".xlsx",
    "application/vnd.openxmlformats-officedocument.presentationml.presentation": ".pptx",
    "text/plain": ".txt",
    "text/markdown": ".md",
    "application/json": ".json",
}
_LEADING_SLASH_DRIVE_RE = re.compile(r"^/[A-Za-z]:(?:[\\/]|$)")
_EXTENDED_LOCAL_DRIVE_RE = re.compile(r"^\\\\\?\\[A-Za-z]:\\")
_NON_DRIVE_SCHEME_RE = re.compile(r"^[A-Za-z][A-Za-z0-9+.-]+:")
_WIN_EXPLICIT_PATH_RE = re.compile(r"^[A-Za-z]:[\\/][^<>\"|?*:\x00]+$")
_FENCE_OPEN_RE = re.compile(r"^[ \t]*(`{3,}|~{3,})(.*)$")
_AT_BRACKET_RE = re.compile(
    r"@\[((?:[^\[\]\r\n]|\[[^\[\]\r\n]*\]){3,512}|(?i:file:)[^\]\r\n]{2,510})\]"
)
_PLACEHOLDER_CHARS = frozenset('<>{}*?"|')


def _stat(p):
    s = p.stat()
    return s.st_ino, s.st_size, s.st_mtime_ns


def _stat_or_none(p):
    try:
        if p.is_file():
            return _stat(p)
    except OSError:
        return None
    return None


def _cleanup_tmpdir(tmpdir: Path, *, delays: tuple[float, ...] = (0.05, 0.15)) -> bool:
    """Best-effort temp WAL cleanup with brief retry so transient AV locks never clobber reads."""
    last_exc: OSError | None = None
    for attempt in range(len(delays) + 1):
        try:
            if not tmpdir.exists():
                return True
            shutil.rmtree(tmpdir, ignore_errors=False)
            return True
        except OSError as exc:
            last_exc = exc
            if attempt < len(delays):
                time.sleep(delays[attempt])
    if last_exc is not None:
        stream = sys.stderr
        if stream is not None:
            try:
                print(
                    f"Jiedu Antigravity: temp WAL cleanup deferred ({type(last_exc).__name__}): {tmpdir.name}",
                    file=stream,
                    flush=True,
                )
            except Exception:
                pass
    return False


def _wal_path(path):
    return Path(str(path) + "-wal")


def _shm_path(path):
    return Path(str(path) + "-shm")


def _journal_path(path):
    return Path(str(path) + "-journal")


def _validate_wal_header(wal_path):
    with wal_path.open("rb") as handle:
        head = handle.read(_WAL_HEADER_BYTES)
    if len(head) < _WAL_HEADER_BYTES or head[:4] not in _WAL_MAGICS:
        raise ValueError("来源 WAL 头未就绪或无效，等待稳定快照")


def file_snapshot_token(path):
    """Return a JSON-serializable stat token covering db, -wal, and -journal."""
    db_stat = list(_stat(path))
    wal_stat = _stat_or_none(_wal_path(path))
    journal_stat = _stat_or_none(_journal_path(path))
    return [db_stat, list(wal_stat) if wal_stat is not None else None,
            list(journal_stat) if journal_stat is not None else None]


def _resolve_wal_temp_parent(cache_root):
    if cache_root is None:
        from .workspace import active_workspace
        ws = active_workspace()
        if ws is None:
            raise ValueError("缺少工作区私有缓存目录，无法创建 WAL 临时快照")
        cache_root = ws.cache
    return Path(cache_root) / "antigravity-wal"


@contextmanager
def snapshot(path, *, cache_root=None):
    """Open an Antigravity SQLite file read-only without mutating the source dir.

    Idle databases without a non-empty -wal use zero-copy immutable=1.
    Hot WAL databases are validated and copied (db + -wal + optional -shm) into
    the workspace private cache with before/after stat verification so SQLite
    never writes or creates -shm in Antigravity's live directory and never
    touches the system default temp drive.
    """
    path = Path(path)
    wal = _wal_path(path)
    shm = _shm_path(path)
    journal = _journal_path(path)

    def idle_state():
        jstat = _stat_or_none(journal)
        if jstat is not None:
            raise ValueError("来源正在写入，等待稳定快照")
        wstat = _stat_or_none(wal)
        if wstat is not None and wstat[1] > 0:
            raise ValueError("来源存在未检查点 WAL，等待快照切换")
        return _stat(path), wstat

    jstat = _stat_or_none(journal)
    if jstat is not None:
        raise ValueError("来源正在写入，等待稳定快照")

    wstat = _stat_or_none(wal)
    if wstat is None or wstat[1] == 0:
        before = idle_state()
        db = sqlite3.connect(path.as_uri() + "?mode=ro&immutable=1", uri=True)
        try:
            db.setlimit(sqlite3.SQLITE_LIMIT_LENGTH, 32 * 1024 * 1024)
            yield db
            if idle_state() != before:
                raise ValueError("读取期间来源发生变化，等待重试")
        finally:
            db.close()
        return

    # Hot non-empty WAL path: validate header first, then snapshot into workspace cache.
    _validate_wal_header(wal)
    temp_parent = _resolve_wal_temp_parent(cache_root)
    temp_parent.mkdir(parents=True, exist_ok=True)
    tmpdir = Path(tempfile.mkdtemp(prefix="ag-wal-", dir=str(temp_parent)))
    db = None
    try:
        copied_db = None
        for _ in range(2):
            before_db = _stat(path)
            before_wal = _stat_or_none(wal)
            if _stat_or_none(journal) is not None:
                raise ValueError("来源正在写入，等待稳定快照")
            if before_wal is None or before_wal[1] == 0:
                raise ValueError("读取期间 WAL 已检查点，等待重试")
            dst_db = tmpdir / path.name
            dst_wal = _wal_path(dst_db)
            dst_shm = _shm_path(dst_db)
            shutil.copyfile(path, dst_db)
            shutil.copyfile(wal, dst_wal)
            if shm.is_file():
                try:
                    shutil.copyfile(shm, dst_shm)
                except OSError:
                    # -shm is optional; SQLite rebuilds the WAL index inside tmpdir.
                    if dst_shm.exists():
                        dst_shm.unlink()
            after_db = _stat(path)
            after_wal = _stat_or_none(wal)
            if after_db == before_db and after_wal == before_wal:
                copied_db = dst_db
                break
            for candidate in (dst_db, dst_wal, dst_shm):
                if candidate.exists():
                    candidate.unlink()
        if copied_db is None:
            raise ValueError("读取期间来源发生变化，等待重试")
        _validate_wal_header(_wal_path(copied_db))
        db = sqlite3.connect(copied_db.as_uri() + "?mode=ro", uri=True, timeout=1.0)
        db.execute("PRAGMA query_only=ON")
        db.setlimit(sqlite3.SQLITE_LIMIT_LENGTH, 32 * 1024 * 1024)
        yield db
    finally:
        if db is not None:
            try:
                db.close()
            except Exception:
                pass
        _cleanup_tmpdir(tmpdir)


def _valid_uuid(value):
    if not isinstance(value, str) or not value:
        return False
    try:
        return str(uuid.UUID(value)) == value
    except (ValueError, AttributeError):
        return False


def discover(home, *, cache_root=None, diagnostics=None):
    home_resolved = Path(home).resolve()
    base = home_resolved / ".gemini/antigravity"
    index = base / "conversation_summaries.db"
    if not index.is_file():
        return []
    if not index.resolve().is_relative_to(home_resolved):
        raise ValueError("索引不在来源目录")
    with snapshot(index, cache_root=cache_root) as db:
        cols = {row[1] for row in db.execute("pragma table_info(conversation_summaries)").fetchall()}
        optional = ("parent_conversation_id", "nesting_depth", "agent_name", "status", "not_fully_idle")
        present = [name for name in optional if name in cols]
        select_cols = ["conversation_id", "title", "last_modified_time", *present]
        rows = db.execute(f"select {','.join(select_cols)} from conversation_summaries").fetchall()
    items = []
    indexed_all = set()
    folder = base / "conversations"
    base_resolved = base.resolve()
    for raw_row in rows:
        sid, title, updated = raw_row[0], raw_row[1], raw_row[2]
        extra = dict(zip(present, raw_row[3:]))
        if not _valid_uuid(sid):
            if diagnostics is not None:
                diagnostics.append({"kind": "invalid_session_id", "session_id": str(sid)[:80]})
            continue
        indexed_all.add(sid)
        parent_id = str(extra.get("parent_conversation_id") or "").strip()
        try:
            nesting_depth = int(extra.get("nesting_depth") or 0)
        except (TypeError, ValueError):
            nesting_depth = 0
        agent_name = str(extra.get("agent_name") or "").strip()
        if parent_id or nesting_depth > 0 or agent_name:
            if diagnostics is not None:
                diagnostics.append({
                    "kind": "subagent_excluded",
                    "session_id": sid,
                    "agent_name": agent_name,
                    "nesting_depth": nesting_depth,
                })
            continue
        p = folder / (sid + ".db")
        if not p.resolve().is_relative_to(base_resolved) or not base_resolved.is_relative_to(home_resolved):
            raise ValueError("会话文件不在来源目录")
        not_fully_idle = extra.get("not_fully_idle")
        items.append(dict(
            session_id=sid,
            title=title or "Antigravity",
            updated=updated,
            path=str(p),
            source_bytes=p.stat().st_size if p.is_file() else 0,
            status=str(extra["status"]) if extra.get("status") else None,
            not_fully_idle=bool(not_fully_idle) if not_fully_idle is not None else None,
        ))
    items.sort(key=lambda entry: entry["session_id"])
    if diagnostics is not None and folder.is_dir():
        for p in sorted(folder.glob("*.db")):
            stem = p.stem
            if stem in indexed_all:
                continue
            if not _valid_uuid(stem):
                diagnostics.append({"kind": "invalid_filename", "name": p.name})
            else:
                diagnostics.append({"kind": "unregistered_db_skipped", "session_id": stem})
    return items


def _varint(data, pos):
    n = 0
    for shift in range(0, 70, 7):
        if pos >= len(data):
            break
        b = data[pos]
        pos += 1
        n |= (b & 127) << shift
        if b < 128:
            return n, pos
    raise ValueError("来源 protobuf 数据不完整")


def _fields(data, wanted):
    result = {}
    pos = 0
    while pos < len(data):
        tag, pos = _varint(data, pos)
        key, wire = tag >> 3, tag & 7
        if not key:
            raise ValueError("来源 protobuf 字段无效")
        if wire == 0:
            val, pos = _varint(data, pos)
        elif wire in (1, 2, 5):
            if wire == 2:
                size, pos = _varint(data, pos)
            else:
                size = 8 if wire == 1 else 4
            if size > len(data) - pos:
                raise ValueError("来源 protobuf 长度无效")
            val = data[pos:pos+size] if key in wanted else None
            pos += size
        else:
            raise ValueError("来源 protobuf 格式未支持")
        if key in wanted:
            if wire != wanted[key]:
                raise ValueError("来源 protobuf 字段类型已变化")
            result.setdefault(key, []).append(val)
    return result


def _one(d, k, default=b""):
    vals = d.get(k, [])
    if len(vals) > 1:
        raise ValueError("来源字段重复")
    return vals[0] if vals else default


def _unquote_fully(text: str, max_rounds: int = 4) -> str:
    cur = text
    for _ in range(max_rounds):
        nxt = unquote(cur)
        if nxt == cur:
            break
        cur = nxt
    return cur


def _classify_media_type(mime_type: str | None, name: str) -> str:
    mime_low = str(mime_type or "").split(";", 1)[0].strip().casefold()
    major = mime_low.split("/", 1)[0] if "/" in mime_low else ""
    ext = Path(name).suffix.casefold() if name else ""
    if major == "image" or ext in _IMAGE_EXTS:
        return "image"
    if major == "video" or ext in _VIDEO_EXTS:
        return "video"
    if major == "audio" or ext in _AUDIO_EXTS:
        return "audio"
    if (
        mime_low in _DOCUMENT_MIMES
        or mime_low.startswith("application/vnd.openxmlformats-officedocument.")
        or ext in _DOCUMENT_EXTS
    ):
        return "document"
    if major == "text" or mime_low in _TEXT_MIMES or ext in _TEXT_EXTS:
        return "text"
    return "file"


def _default_name_for_mime(mime_type: str | None) -> str:
    mime_low = str(mime_type or "").split(";", 1)[0].strip().casefold()
    if not mime_low:
        return "attachment"
    ext = _MIME_DEFAULT_EXT.get(mime_low)
    if not ext:
        guessed = mimetypes.guess_extension(mime_low) or ""
        ext = ".jpg" if guessed == ".jpe" else guessed
    major = mime_low.split("/", 1)[0] if "/" in mime_low else ""
    if major == "image":
        return "image" + ext if ext else "image"
    if major == "video":
        return "video" + ext if ext else "video"
    if major == "audio":
        return "audio" + ext if ext else "audio"
    if mime_low in _DOCUMENT_MIMES or mime_low.startswith("application/vnd.openxmlformats-officedocument."):
        return "document" + ext if ext else "document"
    if major == "text" or mime_low in _TEXT_MIMES:
        return "text" + ext if ext else "text"
    return "attachment" + ext if ext else "attachment"


def _canonical_blocked_key(raw: str) -> str:
    s = _unquote_fully(raw.strip())
    if s.casefold().startswith("file:"):
        body_norm = s[5:].replace("\\", "/")
        if body_norm.startswith("//"):
            return "blocked://" + body_norm.lstrip("/").casefold()
        return "blocked:file:" + body_norm.casefold()
    slash_norm = s.replace("\\", "/")
    if slash_norm.startswith("//"):
        return "blocked://" + slash_norm.lstrip("/").casefold()
    return "blocked:" + slash_norm.casefold()


def _basename_from_locator(raw_locator: str, local_path: Path | None) -> str:
    if local_path is not None and local_path.name:
        return local_path.name
    s = (raw_locator or "").strip()
    if not s:
        return ""
    if s.casefold().startswith("file:"):
        s = _unquote_fully(s[5:])
    tail = s.replace("\\", "/").rstrip("/").rsplit("/", 1)[-1]
    return tail if tail and tail not in {".", ".."} else ""


def _parse_local_locator(raw_locator: str) -> tuple[Path | None, str | None, str | None, str | None]:
    """Parse a local path or file:// URI without syscalls or symlink dereferencing.

    Returns (local_path, canonical_key, policy_status, policy_reason).
    """
    text = (raw_locator or "").strip()
    if not text:
        return None, None, None, None
    if is_unc_or_device_path(text):
        return None, _canonical_blocked_key(text), ATTACHMENT_STATUS_SKIPPED_POLICY, "unc_network_path_blocked"
    if text.casefold().startswith("file:"):
        try:
            parsed = urlsplit(text)
        except ValueError:
            return None, _canonical_blocked_key(text), ATTACHMENT_STATUS_SKIPPED_POLICY, "unc_network_path_blocked"
        netloc = unquote(parsed.netloc or "").strip()
        if netloc.casefold() not in {"", "localhost"}:
            return None, _canonical_blocked_key(text), ATTACHMENT_STATUS_SKIPPED_POLICY, "unc_network_path_blocked"
        decoded = unquote(parsed.path or "")
        if is_unc_or_device_path(decoded):
            return None, _canonical_blocked_key(text), ATTACHMENT_STATUS_SKIPPED_POLICY, "unc_network_path_blocked"
        if _LEADING_SLASH_DRIVE_RE.match(decoded):
            decoded = decoded[1:]
        if is_unc_or_device_path(decoded):
            return None, _canonical_blocked_key(text), ATTACHMENT_STATUS_SKIPPED_POLICY, "unc_network_path_blocked"
        text = decoded
    elif _NON_DRIVE_SCHEME_RE.match(text):
        return None, None, None, None

    if not text:
        return None, None, None, None
    if is_unc_or_device_path(text):
        return None, _canonical_blocked_key(text), ATTACHMENT_STATUS_SKIPPED_POLICY, "unc_network_path_blocked"
    if _EXTENDED_LOCAL_DRIVE_RE.match(text):
        plain = text[4:]
        canon = os.path.normcase(os.path.normpath(plain)).replace("\\", "/")
        return Path(text), canon, None, None
    p = Path(text)
    if not p.is_absolute():
        return None, None, None, None
    normalized = os.path.normpath(text)
    if is_unc_or_device_path(normalized):
        return None, _canonical_blocked_key(text), ATTACHMENT_STATUS_SKIPPED_POLICY, "unc_network_path_blocked"
    canon = os.path.normcase(normalized).replace("\\", "/")
    return Path(normalized), canon, None, None


def _media_with_key(raw, folder, index) -> tuple[NormalizedAttachment, str | None]:
    # Never read field 6 (image thumbnail bytes) as inline_data; only field 2 carries inline_data.
    m = _fields(raw, {1: 2, 2: 2, 4: 2, 5: 2, 9: 2})
    uri = _one(m, 5).decode("utf-8", errors="replace").strip()
    inline = _one(m, 2)
    mime_raw = _one(m, 1).decode("utf-8", errors="replace").strip()
    name_f9 = _one(m, 9).decode("utf-8", errors="replace").strip()
    name_f4 = _one(m, 4).decode("utf-8", errors="replace").strip()

    local_path, canon_key, policy_status, policy_reason = _parse_local_locator(uri)
    raw_locator = uri if policy_status is not None else None

    f9_base = Path(name_f9.replace("\\", "/")).name if name_f9 else ""
    f4_base = Path(name_f4.replace("\\", "/")).name if name_f4 else ""
    loc_base = _basename_from_locator(uri, local_path)
    if f9_base:
        name = f9_base
    elif local_path is not None and local_path.name:
        name = local_path.name
    elif policy_status is not None and loc_base:
        name = loc_base
    elif f4_base:
        name = f4_base
    elif loc_base:
        name = loc_base
    else:
        name = _default_name_for_mime(mime_raw)

    mime_type = mime_raw or (mimetypes.guess_type(name)[0] if Path(name).suffix else None)
    media_type = _classify_media_type(mime_type, name)
    ref = hashlib.sha256((str(index) + ":" + uri).encode() + inline).hexdigest()
    att = NormalizedAttachment(
        reference="antigravity-media:" + ref,
        original_name=name,
        local_path=None if inline else local_path,
        mime_type=mime_type,
        media_type=media_type,
        inline_data=inline or None,
        raw_locator=None if inline else raw_locator,
        policy_status=None if inline else policy_status,
        policy_reason=None if inline else policy_reason,
    )
    return att, canon_key


def _media(raw, folder, index):
    att, _canon = _media_with_key(raw, folder, index)
    return att


def _strip_inline_code_spans(line: str) -> str:
    """Strip CommonMark equal-length backtick code spans without regex backtracking."""
    if "`" not in line:
        return line
    out: list[str] = []
    i = 0
    n = len(line)
    while i < n:
        if line[i] != "`":
            out.append(line[i])
            i += 1
            continue
        j = i
        while j < n and line[j] == "`":
            j += 1
        tick_len = j - i
        k = j
        found_end = -1
        while k < n:
            if line[k] != "`":
                k += 1
                continue
            m = k
            while m < n and line[m] == "`":
                m += 1
            if m - k == tick_len:
                found_end = m
                break
            k = m
        if found_end != -1:
            out.append(" ")
            i = found_end
        else:
            out.append(line[i:j])
            i = j
    return "".join(out)


def _strip_markdown_code_and_quotes(text: str) -> str:
    normalized = text.replace("\r\n", "\n").replace("\r", "\n")
    kept: list[str] = []
    fence_char: str | None = None
    fence_len = 0
    for line in normalized.split("\n"):
        if fence_char is not None:
            stripped = line.strip(" \t")
            if len(stripped) >= fence_len and set(stripped) == {fence_char}:
                fence_char = None
                fence_len = 0
            continue
        if line.lstrip().startswith(">"):
            continue
        m = _FENCE_OPEN_RE.match(line)
        if m is not None:
            marker, info = m.group(1), m.group(2)
            # CommonMark: backtick fence info string cannot contain backticks
            # (otherwise line-start ```inline``` is an inline code span, not a fence).
            if not (marker[0] == "`" and "`" in info):
                fence_char = marker[0]
                fence_len = len(marker)
                continue
        kept.append(_strip_inline_code_spans(line))
    return "\n".join(kept)


def _has_balanced_brackets(text: str) -> bool:
    depth = 0
    for ch in text:
        if ch == "[":
            depth += 1
            if depth > 1:
                return False
        elif ch == "]":
            depth -= 1
            if depth < 0:
                return False
    return depth == 0


def _is_explicit_text_at_locator(inner: str) -> bool:
    s = (inner or "").strip()
    if not s or len(s) > 512 or "\x00" in s or "..." in s:
        return False
    if is_unc_or_device_path(s):
        return not any(ch in '<>{}*"|' for ch in s)
    if not _has_balanced_brackets(s):
        return False
    if any(ch in _PLACEHOLDER_CHARS for ch in s):
        if _EXTENDED_LOCAL_DRIVE_RE.match(s):
            tail = s[4:]
            return (
                len(tail) > 3
                and bool(tail[3:].strip("\\/"))
                and ":" not in tail[2:]
                and not any(ch in _PLACEHOLDER_CHARS for ch in tail)
            )
        return False
    if s.casefold().startswith("file:"):
        return True
    if _WIN_EXPLICIT_PATH_RE.match(s) and len(s) > 3 and s[3:].strip("\\/"):
        return True
    if os.name != "nt" and s.startswith("/") and not s.startswith("//"):
        segments = [seg for seg in s.split("/") if seg]
        return len(segments) >= 2
    return False


def _attachment_from_locator(
    raw_locator: str,
    *,
    is_directory: bool = False,
) -> tuple[NormalizedAttachment | None, str | None]:
    local_path, canon_key, policy_status, policy_reason = _parse_local_locator(raw_locator)
    if canon_key is None:
        return None, None
    ref = "antigravity-ref:" + hashlib.sha256(canon_key.encode("utf-8")).hexdigest()
    if policy_status is not None:
        name = _basename_from_locator(raw_locator, None) or "attachment"
        mime_type = mimetypes.guess_type(name)[0] if Path(name).suffix else None
        return (
            NormalizedAttachment(
                reference=ref,
                original_name=name,
                local_path=None,
                mime_type=mime_type,
                media_type=_classify_media_type(mime_type, name),
                raw_locator=raw_locator.strip(),
                policy_status=policy_status,
                policy_reason=policy_reason,
            ),
            canon_key,
        )
    if is_directory:
        name = _basename_from_locator(raw_locator, local_path) or "folder"
        return (
            NormalizedAttachment(
                reference=ref,
                original_name=name,
                local_path=None,
                mime_type=None,
                media_type="file",
                policy_status=ATTACHMENT_STATUS_SKIPPED_DIRECTORY,
                policy_reason="directory_not_archived",
            ),
            canon_key,
        )
    assert local_path is not None
    name = local_path.name or _basename_from_locator(raw_locator, local_path) or "attachment"
    mime_type = mimetypes.guess_type(name)[0] if Path(name).suffix else None
    return (
        NormalizedAttachment(
            reference=ref,
            original_name=name,
            local_path=local_path,
            mime_type=mime_type,
            media_type=_classify_media_type(mime_type, name),
        ),
        canon_key,
    )


def _extract_user_attachments(
    row: dict,
    content_text: str,
    resolved_media_root: Path,
) -> tuple[NormalizedAttachment, ...]:
    attachments: list[NormalizedAttachment] = []
    seen_path_keys: set[str] = set()
    for idx, media_raw in enumerate(row.get(9, [])):
        att, canon = _media_with_key(media_raw, resolved_media_root, idx)
        if canon is not None:
            if canon in seen_path_keys:
                continue
            seen_path_keys.add(canon)
        attachments.append(att)

    for item_raw in row.get(3, []):
        try:
            tosi = _fields(item_raw, {2: 2})
            scope_raw = _one(tosi, 2)
            if not scope_raw:
                continue
            scope = _fields(scope_raw, {1: 2, 2: 2})
        except ValueError:
            continue
        for field_no, is_dir in ((1, False), (2, True)):
            for target_raw in scope.get(field_no, []):
                try:
                    uri_bytes = _one(_fields(target_raw, {5: 2}), 5)
                except ValueError:
                    continue
                if not uri_bytes:
                    continue
                uri_str = uri_bytes.decode("utf-8", errors="replace").strip()
                att, canon = _attachment_from_locator(uri_str, is_directory=is_dir)
                if att is None or canon is None or canon in seen_path_keys:
                    continue
                seen_path_keys.add(canon)
                attachments.append(att)

    if content_text and "@[" in content_text:
        cleaned = _strip_markdown_code_and_quotes(content_text)
        for match in _AT_BRACKET_RE.finditer(cleaned):
            inner = match.group(1).strip()
            if not _is_explicit_text_at_locator(inner):
                continue
            att, canon = _attachment_from_locator(inner, is_directory=False)
            if att is None or canon is None or canon in seen_path_keys:
                continue
            seen_path_keys.add(canon)
            attachments.append(att)
    return tuple(attachments)


def messages_with_progress(item, *, cache_root=None):
    path = Path(item["path"])
    sid = item["session_id"]
    media_root = path.parent.parent / "brain" / sid
    if not media_root.resolve().is_relative_to(path.parent.parent.resolve()):
        raise ValueError("附件目录超出来源范围")
    visible, progress, ids, pending = [], [], set(), 0
    summary_status = str(item.get("status") or "")
    not_fully_idle = item.get("not_fully_idle")
    conv_running = (summary_status == "CASCADE_RUN_STATUS_RUNNING") or (not_fully_idle is True)
    conv_explicitly_idle = (summary_status == "CASCADE_RUN_STATUS_IDLE") and (not_fully_idle is not True)
    with snapshot(path, cache_root=cache_root) as db:
        if db.execute("select cascade_id from trajectory_meta").fetchall() != [(sid,)]:
            raise ValueError("来源会话身份不匹配")
        raw_steps = db.execute(
            "select idx,step_type,status,step_format,"
            "case when step_type in (14,15) then step_payload else null end,"
            "case when step_type in (14,15) then render_info else null end "
            "from steps order by idx"
        ).fetchall()

    turns = []
    turn_index = 0
    current_turn = {"turn_index": 0, "user_idx": None, "steps": []}
    resolved_media_root = media_root.resolve()
    for idx, kind, status, fmt, payload, render in raw_steps:
        if kind not in (14, 15):
            current_turn["steps"].append(("other", idx, kind, status, None, False))
            continue
        if fmt != 0:
            raise ValueError("未识别的轨迹版本")
        if status != 3:
            if not conv_explicitly_idle:
                pending += 1
            current_turn["steps"].append(("incomplete", idx, kind, status, None, False))
            continue
        if _one(_fields(render or b"", {4: 0}), 4, 0):
            current_turn["steps"].append(("hidden", idx, kind, status, None, False))
            continue
        s = _fields(payload, {1: 0, 4: 0, 5: 2, 19: 2, 20: 2})
        if _one(s, 1) != kind or _one(s, 4) != status:
            raise ValueError("来源轨迹字段不一致")
        md = _fields(_one(s, 5), {3: 0, 1: 2, 35: 2})
        is_user = kind == 14
        if _one(md, 3) != (4 if is_user else 2):
            current_turn["steps"].append(("non_visible", idx, kind, status, None, False))
            continue
        if is_user:
            row = _fields(_one(s, 19), {2: 2, 3: 2, 9: 2, 19: 2})
            role, id_field, content = "user", 19, _one(row, 2)
            content_text = content.decode("utf-8", errors="replace") if content else ""
            attachments = _extract_user_attachments(row, content_text, resolved_media_root)
            has_tool_calls = False
        else:
            row = _fields(_one(s, 20), {1: 2, 8: 2, 6: 2, 7: 2})
            role, id_field, content = "assistant", 6, _one(row, 8) or _one(row, 1)
            attachments = ()
            has_tool_calls = bool(row.get(7))
        if not content.strip() and not attachments:
            if not is_user and has_tool_calls:
                current_turn["steps"].append(("tool_only_assistant", idx, kind, status, None, True))
            continue
        native = _one(row, id_field) or _one(md, 35)
        if not native:
            raise ValueError("可见消息缺少稳定编号")
        mid = role + ":" + hashlib.sha256(native).hexdigest()
        if mid in ids:
            raise ValueError("可见消息编号重复")
        ids.add(mid)
        t = _fields(_one(md, 1), {1: 0, 2: 0})
        timestamp = datetime.fromtimestamp(_one(t, 1, 0), timezone.utc).replace(
            microsecond=_one(t, 2, 0) // 1000).isoformat() if t else None
        if is_user:
            if current_turn["steps"] or current_turn["user_idx"] is not None:
                turns.append(current_turn)
            turn_index += 1
            current_turn = {"turn_index": turn_index, "user_idx": idx, "steps": []}
            msg = NormalizedMessage(
                mid, role, content.decode(), timestamp, attachments,
                provenance={"adapter": "antigravity_local", "position": idx, "turn": turn_index},
                sync_position={"byte_offset": idx},
            )
            current_turn["steps"].append(("user", idx, kind, status, msg, False))
        else:
            msg = NormalizedMessage(
                mid, role, content.decode(), timestamp, attachments,
                provenance={"adapter": "antigravity_local", "position": idx,
                            "turn": current_turn["turn_index"], "bubble_id": mid},
                sync_position={"byte_offset": idx},
            )
            current_turn["steps"].append(("assistant", idx, kind, status, msg, has_tool_calls))

    if current_turn["steps"] or current_turn["user_idx"] is not None:
        turns.append(current_turn)

    if not any(turn["user_idx"] is not None for turn in turns):
        return [], [], 0

    for t_pos, turn in enumerate(turns):
        if turn["user_idx"] is None:
            continue
        is_last_turn = t_pos == len(turns) - 1
        steps = turn["steps"]
        last_assistant_pos = max(
            (i for i, entry in enumerate(steps) if entry[0] == "assistant"),
            default=-1,
        )
        trailing_steps = steps[last_assistant_pos + 1:] if last_assistant_pos >= 0 else steps
        has_trailing_incomplete_other = any(
            entry[0] == "other" and entry[3] != 3 for entry in trailing_steps
        )
        has_trailing_incomplete_msg = any(entry[0] == "incomplete" for entry in trailing_steps)
        if conv_explicitly_idle:
            turn_unsettled = False
        else:
            turn_unsettled = is_last_turn and (
                conv_running or has_trailing_incomplete_other or has_trailing_incomplete_msg
            )
            if is_last_turn and (conv_running or has_trailing_incomplete_other) and not has_trailing_incomplete_msg:
                if any(entry[0] in ("user", "assistant", "other") for entry in steps):
                    pending += 1
        for pos, entry in enumerate(steps):
            tag, idx, kind, status, msg, has_tool_calls = entry
            if tag == "user":
                visible.append(msg)
            elif tag == "assistant":
                has_following_work = any(
                    nxt[0] in ("assistant", "other", "incomplete", "tool_only_assistant")
                    for nxt in steps[pos + 1:]
                )
                if has_tool_calls or has_following_work or turn_unsettled:
                    progress.append((turn["turn_index"], idx, msg.message_id, msg.content, msg.timestamp))
                else:
                    visible.append(msg)

    return visible, progress, pending


def messages(item, *, cache_root=None):
    visible, _progress, pending = messages_with_progress(item, cache_root=cache_root)
    return visible, pending
