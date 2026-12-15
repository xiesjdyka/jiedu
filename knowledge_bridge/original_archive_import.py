"""Discover owner-supplied Markdown conversation masters in 90_原始档案.

The source Markdown is never rewritten. This module only keeps a small local
registry so the UI and the existing extraction pipeline can address each file
as a stable Session.
"""
from __future__ import annotations

from contextlib import contextmanager
from contextvars import ContextVar
import hashlib
import json
import os
import re
import stat as _stat
import threading
from datetime import datetime, timezone
from pathlib import Path

from ._lazy_paths import lazy_paths
from .core import ROOT
from .workspace import active_workspace, on_workspace_switch

_OP_SNAPSHOT: ContextVar[dict | None] = ContextVar("jiedu_original_archive_import_op_snapshot", default=None)


def _snap_val(key: str, fallback):
    snap = _OP_SNAPSHOT.get()
    if snap is None:
        return fallback()
    if key not in snap:
        snap[key] = fallback()
    return snap[key]


def _snap_workspace():
    return _snap_val("workspace", active_workspace)


_paths = lazy_paths(globals(), {
    "ARCHIVE_ROOT": lambda _g: _snap_val("archive_root", lambda: _snap_workspace().raw_archive),
    "STATE_PATH": lambda _g: _snap_val("state_path", lambda: _snap_workspace().state / "original-archive-imports.json"),
})
_p, __getattr__, __dir__ = _paths.get, _paths.module_getattr, _paths.module_dir


@contextmanager
def _operation_snapshot():
    existing = _OP_SNAPSHOT.get()
    if existing is not None:
        yield existing
        return
    snap: dict[str, object] = {}
    token = _OP_SNAPSHOT.set(snap)
    try:
        yield snap
    finally:
        _OP_SNAPSHOT.reset(token)
SOURCE_PATTERN = re.compile(r"^(ChatGPT|Hermes|Codex)[_-](.+)\.md$", re.I)
SOURCE_FOLDERS = {"chatgpt": "chatgpt", "hermes": "hermes", "codex": "codex"}
# Stored attachments and internal copies are not independent Markdown masters.
_ARCHIVE_INTERNAL_DIRS = {"attachments", "01_图片附件", "02_附件", "00_原始数据", "03_元数据"}
ROLE_HEADING = re.compile(
    r"(?mi)^(?:#{1,6}\s*)?(?:\[?MESSAGE\s+([^\]\s｜|]+)\]?\s*[｜|:-]?\s*)?\[?(USER|ASSISTANT|SYSTEM)\]?\s*$"
)
VALID_STATES = {"未处理", "待提炼", "已提炼", "已归档"}


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


_CACHE_LOCK = threading.RLock()
_STATE_CACHE: dict[str, tuple[tuple[int, int] | None, dict]] = {}
_RECORDS_CACHE: dict[tuple[str, bool, bool], tuple[tuple, list[dict]]] = {}


def _file_sig(path: Path) -> tuple[int, int] | None:
    try:
        st = path.stat()
        if not _stat.S_ISREG(st.st_mode):
            return None
        return (st.st_mtime_ns, st.st_size)
    except OSError:
        return None


def _invalidate_caches(path: Path | None = None) -> None:
    with _CACHE_LOCK:
        if path is None:
            _STATE_CACHE.clear()
            _RECORDS_CACHE.clear()
        else:
            key = str(Path(path).resolve())
            _STATE_CACHE.pop(key, None)
            for k in [k for k in _RECORDS_CACHE if k[0] == key]:
                _RECORDS_CACHE.pop(k, None)


def _on_workspace_switch(_previous, _current, _generation) -> None:
    _invalidate_caches()


on_workspace_switch(_on_workspace_switch)


def _read_state(path: Path | None = None) -> dict:
    p = Path(_p("STATE_PATH")) if path is None else Path(path)
    try:
        data = json.loads(p.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {"records": {}}
    except (OSError, ValueError):
        return {"records": {}}


def _read_state_cached(path: Path | None = None) -> tuple[tuple[int, int] | None, dict]:
    p = Path(_p("STATE_PATH")) if path is None else Path(path)
    key = str(p.resolve())
    sig = _file_sig(p)
    with _CACHE_LOCK:
        hit = _STATE_CACHE.get(key)
        if hit is not None and hit[0] == sig:
            return sig, hit[1]
    data = _read_state(p)
    with _CACHE_LOCK:
        if len(_STATE_CACHE) > 32:
            _STATE_CACHE.clear()
        _STATE_CACHE[key] = (sig, data)
    return sig, data


def _save_state(data: dict, path: Path | None = None) -> None:
    p = Path(_p("STATE_PATH")) if path is None else Path(path)
    p.parent.mkdir(parents=True, exist_ok=True)
    temp = p.with_suffix(".tmp")
    temp.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    os.replace(temp, p)
    _invalidate_caches(p)


def _source_and_title(path: Path, text: str) -> tuple[str, str] | None:
    match = SOURCE_PATTERN.match(path.name)
    folder_source = next(
        (SOURCE_FOLDERS[part.casefold()] for part in reversed(path.parts[:-1])
         if part.casefold() in SOURCE_FOLDERS),
        None,
    )
    if match:
        source = match.group(1).lower()
        fallback = re.sub(r"[_-]+", " ", match.group(2)).strip()
    elif folder_source:
        source = folder_source
        fallback = re.sub(r"[_-]+", " ", path.stem).strip()
    else:
        return None
    heading = next(
        (line.lstrip("# ").strip() for line in text.splitlines()
         if line.startswith("# ") and not ROLE_HEADING.match(line)),
        "",
    )
    return source, heading or fallback or path.stem


def parse_messages(text: str, session_id: str) -> list[dict]:
    matches = list(ROLE_HEADING.finditer(text))
    rows: list[dict] = []
    for order, match in enumerate(matches, 1):
        body = text[match.end(): matches[order].start() if order < len(matches) else len(text)]
        body = body.lstrip("\r\n").rstrip("\r\n")
        if not body:
            continue
        message_id = str(match.group(1) or order)
        rows.append({
            "client_id": session_id.split(":", 1)[0],
            "session_id": session_id,
            "message_id": message_id,
            "role": match.group(2).lower(),
            "timestamp": None,
            "original_text": body,
            "message_order": order,
            "attachment_refs": re.findall(r"(?:@image:([^\r\n]+)|\[IMAGE:\s*([^\]]+)\])", body),
            "attachments": [],
            "hash": hashlib.sha256(body.encode("utf-8")).hexdigest(),
            "provenance": {"kind": "owner_markdown_master"},
        })
    for row in rows:
        row["attachment_refs"] = [a or b for a, b in row["attachment_refs"]]
    return rows


def scan(root: Path | None = None, state_path: Path | None = None) -> dict:
    with _operation_snapshot():
        root = Path(_p("ARCHIVE_ROOT")) if root is None else Path(root)
        state_path = Path(_p("STATE_PATH")) if state_path is None else Path(state_path)
        data = _read_state(state_path)
        records = data.setdefault("records", {})
        seen: set[str] = set()
        try:
            extraction_state = json.loads((_snap_workspace().queues / "manual-chatgpt-extraction" / "state.json").read_text(encoding="utf-8"))
            processed = set(extraction_state.get("processed_messages", []))
        except (OSError, ValueError):
            processed = set()
        if root.exists():
            for path in sorted(root.rglob("*.md")):
                if path.name.casefold() == "conversation.md":
                    continue
                relative_path = path.resolve().relative_to(root.resolve())
                if any(part.casefold() in _ARCHIVE_INTERNAL_DIRS for part in relative_path.parts[:-1]):
                    continue
                try:
                    text = path.read_text(encoding="utf-8-sig")
                except OSError:
                    continue
                identified = _source_and_title(path, text)
                if not identified:
                    continue
                source, title = identified
                relative = relative_path.as_posix()
                session_id = f"{source}:md:{hashlib.sha256(relative.casefold().encode()).hexdigest()[:16]}"
                digest = hashlib.sha256(path.read_bytes()).hexdigest()
                messages = parse_messages(text, session_id)
                previous = records.get(session_id, {})
                derived_status = previous.get("status", "未处理")
                if messages and all(f"{session_id}\0{x['message_id']}" in processed for x in messages):
                    derived_status = "已提炼"
                records[session_id] = {
                    **previous,
                    "session_id": session_id,
                    "source": source,
                    "title": title,
                    "source_path": str(path.resolve()),
                    "relative_path": relative,
                    "source_sha256": digest,
                    "source_bytes": path.stat().st_size,
                    "updated_at": datetime.fromtimestamp(path.stat().st_mtime, timezone.utc).isoformat(),
                    "discovered_at": previous.get("discovered_at") or _now(),
                    "message_count": len(messages),
                    "status": derived_status,
                    "messages": messages,
                }
                seen.add(session_id)
        for sid, record in records.items():
            record["present"] = sid in seen
        data["last_scan_at"] = _now()
        _save_state(data, state_path)
        return status(root, state_path, rescan=False)


def status(root: Path | None = None, state_path: Path | None = None, *, rescan: bool = True) -> dict:
    with _operation_snapshot():
        root = Path(_p("ARCHIVE_ROOT")) if root is None else Path(root)
        state_path = Path(_p("STATE_PATH")) if state_path is None else Path(state_path)
        if rescan:
            return scan(root, state_path)
        _, data = _read_state_cached(state_path)
        rows = sorted(
            (x for x in data.get("records", {}).values() if x.get("present", True)),
            key=lambda x: str(x.get("updated_at") or ""),
            reverse=True,
        )
        return {
            "records": [{k: row.get(k) for k in (
                "session_id", "source", "title", "source_path", "relative_path",
                "source_sha256", "source_bytes", "updated_at", "discovered_at",
                "message_count", "status",
            )} for row in rows],
            "count": len(rows),
            "last_scan_at": data.get("last_scan_at"),
            "source_root": str(root),
        }


def set_status(session_id: str, value: str, state_path: Path | None = None, *, sync_extraction: bool = True) -> dict:
    if value not in VALID_STATES:
        raise ValueError("原始档案状态无效")
    with _operation_snapshot():
        state_path = Path(_p("STATE_PATH")) if state_path is None else Path(state_path)
        data = _read_state(state_path)
        record = data.get("records", {}).get(session_id)
        if not record:
            raise ValueError("原始档案不存在")
        record["status"] = value
        record["status_updated_at"] = _now()
        _save_state(data, state_path)
        if sync_extraction and value == "待提炼":
            from .manual_extraction import set_session_state
            set_session_state(session_id, "pending")
        elif sync_extraction and value in {"未处理", "已归档"}:
            from .manual_extraction import set_session_state
            set_session_state(session_id, "deferred")
        return {"session_id": session_id, "status": value, "source_unchanged": True}


def session_records(state_path: Path | None = None, *, include_conversation=True, read_fresh=False) -> list[dict]:
    p = Path(_p("STATE_PATH")) if state_path is None else Path(state_path)
    state_sig, state_data = _read_state_cached(p)
    raw_records = state_data.get("records", {})
    present_entries: list[tuple[dict, Path, tuple[int, int] | None]] = []
    source_sigs: list[tuple[str, tuple[int, int] | None]] = []
    for record in raw_records.values():
        if not record.get("present", True):
            continue
        src = Path(record["source_path"])
        src_sig = _file_sig(src)
        source_sigs.append((record["source_path"], src_sig))
        if src_sig is not None:
            present_entries.append((record, src, src_sig))

    full_sig = (state_sig, tuple(source_sigs))
    cache_key = (str(p.resolve()), bool(include_conversation), bool(read_fresh))
    with _CACHE_LOCK:
        hit = _RECORDS_CACHE.get(cache_key)
        if hit is not None and hit[0] == full_sig:
            return [dict(row) for row in hit[1]]

    rows = []
    for record, source_path, src_sig in present_entries:
        messages = record.get("messages", [])
        text = source_path.read_text(encoding="utf-8-sig") if include_conversation and not read_fresh else ""
        source_hash = record["source_sha256"]
        updated_at = record.get("updated_at")
        if read_fresh:
            # Source records are a scan cache, not an immutable message version.
            # Reparse the current text for status without rewriting the registry.
            raw = source_path.read_bytes()
            text = raw.decode("utf-8-sig")
            source_hash = hashlib.sha256(raw).hexdigest()
            updated_at = datetime.fromtimestamp(source_path.stat().st_mtime, timezone.utc).isoformat()
            messages = parse_messages(text, record["session_id"])
        user_count = sum(x.get("role") == "user" for x in messages)
        assistant_count = sum(x.get("role") == "assistant" for x in messages)
        rows.append({
            "client": record["source"],
            "source": record["source"],
            "session_id": record["session_id"],
            "session_title": record["title"],
            "started_at": record.get("updated_at"),
            "updated_at": updated_at,
            "message_count": len(messages),
            "user_count": user_count,
            "assistant_count": assistant_count,
            "turn_count": min(user_count, assistant_count),
            "archive_path": record["source_path"],
            "conversation": text if include_conversation else "",
            "messages": messages,
            "hash": source_hash,
            "attachment_count": 0,
            "missing_attachment_count": sum(len(x.get("attachment_refs", [])) for x in messages),
            "attachments": [],
            "sync_status": "owner_master",
            "completeness": "原文母档",
            "manual_archive_status": record.get("status", "未处理"),
        })
    with _CACHE_LOCK:
        if len(_RECORDS_CACHE) > 32:
            _RECORDS_CACHE.clear()
        _RECORDS_CACHE[cache_key] = (full_sig, rows)
    return [dict(row) for row in rows]


def get_session(session_id: str, state_path: Path | None = None) -> dict | None:
    return next((x for x in session_records(state_path) if x["session_id"] == session_id), None)
