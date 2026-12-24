"""Owner-selected collection of locally available Claude conversation trees.

Chromium's current IndexedDB records are read from a temporary consistent
snapshot in the workspace's private cache. It is automatically deleted before
returning and is never archived. Only human text and completed assistant final
text are saved as messages.
"""
from __future__ import annotations

import ctypes
import hashlib
import os
import re
import tempfile
import threading
from datetime import datetime, timezone
from pathlib import Path

from filelock import FileLock

from .archive_store import ArchiveStore, NormalizedAttachment, NormalizedMessage
from .durable_state import read_object, write_object, StateCorruptError
from .workspace import WorkspaceContext, require_active_workspace


PARSER_VERSION = "claude-local-final-visible-v2"
MAX_TEXT_BYTES = 512 * 1024
_HUB_VERSION_RE = re.compile(r"[23]\.[0-9]+\.hub")
_LEVELDB_DIRNAME = "https_claude.ai_0.indexeddb.leveldb"
_BLOB_DIRNAME = "https_claude.ai_0.indexeddb.blob"
_HEARTBEAT_REFRESH_SECONDS = 30.0
_stop = threading.Event()


def _heartbeat_due(last_sync_at: str | None, *, interval: float = _HEARTBEAT_REFRESH_SECONDS) -> bool:
    if not last_sync_at:
        return True
    try:
        previous = datetime.fromisoformat(str(last_sync_at).replace("Z", "+00:00"))
        if previous.tzinfo is None:
            previous = previous.replace(tzinfo=timezone.utc)
        return (datetime.now(timezone.utc) - previous).total_seconds() >= interval
    except ValueError:
        return True


def _path_key(path: Path) -> str:
    try:
        resolved = path.expanduser().resolve()
    except OSError:
        resolved = path.expanduser()
    return os.path.normcase(str(resolved))


def _indexeddb_pair(user_data_dir: Path) -> tuple[Path, Path]:
    base = Path(user_data_dir).expanduser()
    if base.name.casefold() == _LEVELDB_DIRNAME:
        idb_root = base.parent
    elif base.name.casefold() == "indexeddb" or (base / _LEVELDB_DIRNAME).exists():
        idb_root = base
    else:
        idb_root = base / "IndexedDB"
    return idb_root / _LEVELDB_DIRNAME, idb_root / _BLOB_DIRNAME


def _user_data_root_from_leveldb(leveldb: Path) -> Path:
    parent = leveldb.parent
    return parent.parent if parent.name.casefold() == "indexeddb" else parent


def _split_windows_cmdline(cmdline: str) -> list[str]:
    """Tokenize a Windows command line without invoking any OS shell."""
    tokens: list[str] = []
    buf: list[str] = []
    in_quotes = False
    i = 0
    length = len(cmdline)
    while i < length:
        ch = cmdline[i]
        if ch in " \t\r\n" and not in_quotes:
            if buf:
                tokens.append("".join(buf))
                buf = []
            i += 1
            continue
        if ch == "\\":
            slashes = 0
            while i < length and cmdline[i] == "\\":
                slashes += 1
                i += 1
            if i < length and cmdline[i] == '"':
                buf.append("\\" * (slashes // 2))
                if slashes % 2 == 1:
                    buf.append('"')
                else:
                    in_quotes = not in_quotes
                i += 1
            else:
                buf.append("\\" * slashes)
            continue
        if ch == '"':
            if in_quotes and i + 1 < length and cmdline[i + 1] == '"':
                buf.append('"')
                i += 2
            else:
                in_quotes = not in_quotes
                i += 1
            continue
        buf.append(ch)
        i += 1
    if buf:
        tokens.append("".join(buf))
    return tokens


def _extract_user_data_dir(cmdline: str) -> Path | None:
    if not isinstance(cmdline, str) or "--user-data-dir" not in cmdline.casefold():
        return None
    tokens = _split_windows_cmdline(cmdline)
    for idx, token in enumerate(tokens):
        low = token.casefold()
        if low.startswith("--user-data-dir="):
            raw = token.split("=", 1)[1].strip().strip('"')
            return Path(raw).expanduser() if raw else None
        if low == "--user-data-dir" and idx + 1 < len(tokens):
            raw = tokens[idx + 1].strip().strip('"')
            return Path(raw).expanduser() if raw else None
    return None


def _running_claude_user_data_dirs() -> tuple[Path, ...]:
    """Pure read-only Win32 scan of running Claude.exe --user-data-dir values.

    Uses CreateToolhelp32Snapshot + OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION)
    + NtQueryInformationProcess(ProcessCommandLineInformation=60): zero
    subprocesses, zero VM_READ, zero side effects; degrades silently to () on
    non-Windows or any OS/permission error.
    """
    if os.name != "nt":
        return ()
    try:
        from ctypes import wintypes

        TH32CS_SNAPPROCESS = 0x00000002
        PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
        PROCESS_COMMAND_LINE_INFO = 60
        INVALID_HANDLE_VALUE = wintypes.HANDLE(-1).value
        RETRY_STATUSES = {0xC0000004, 0xC0000023, 0x80000005}

        class PROCESSENTRY32W(ctypes.Structure):
            _fields_ = [
                ("dwSize", wintypes.DWORD),
                ("cntUsage", wintypes.DWORD),
                ("th32ProcessID", wintypes.DWORD),
                ("th32DefaultHeapID", ctypes.c_size_t),
                ("th32ModuleID", wintypes.DWORD),
                ("cntThreads", wintypes.DWORD),
                ("th32ParentProcessID", wintypes.DWORD),
                ("pcPriClassBase", wintypes.LONG),
                ("dwFlags", wintypes.DWORD),
                ("szExeFile", wintypes.WCHAR * 260),
            ]

        class UNICODE_STRING(ctypes.Structure):
            _fields_ = [
                ("Length", wintypes.USHORT),
                ("MaximumLength", wintypes.USHORT),
                ("Buffer", ctypes.c_void_p),
            ]

        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        ntdll = ctypes.WinDLL("ntdll", use_last_error=True)

        kernel32.CreateToolhelp32Snapshot.argtypes = [wintypes.DWORD, wintypes.DWORD]
        kernel32.CreateToolhelp32Snapshot.restype = wintypes.HANDLE
        kernel32.Process32FirstW.argtypes = [wintypes.HANDLE, ctypes.POINTER(PROCESSENTRY32W)]
        kernel32.Process32FirstW.restype = wintypes.BOOL
        kernel32.Process32NextW.argtypes = [wintypes.HANDLE, ctypes.POINTER(PROCESSENTRY32W)]
        kernel32.Process32NextW.restype = wintypes.BOOL
        kernel32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
        kernel32.OpenProcess.restype = wintypes.HANDLE
        kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
        kernel32.CloseHandle.restype = wintypes.BOOL
        ntdll.NtQueryInformationProcess.argtypes = [
            wintypes.HANDLE, wintypes.ULONG, ctypes.c_void_p,
            wintypes.ULONG, ctypes.POINTER(wintypes.ULONG),
        ]
        ntdll.NtQueryInformationProcess.restype = wintypes.ULONG

        snap = kernel32.CreateToolhelp32Snapshot(TH32CS_SNAPPROCESS, 0)
        if not snap or snap == INVALID_HANDLE_VALUE:
            return ()
        found: list[Path] = []
        seen: set[str] = set()
        try:
            entry = PROCESSENTRY32W()
            entry.dwSize = ctypes.sizeof(PROCESSENTRY32W)
            ok = bool(kernel32.Process32FirstW(snap, ctypes.byref(entry)))
            while ok:
                if str(entry.szExeFile).casefold() == "claude.exe":
                    handle = kernel32.OpenProcess(
                        PROCESS_QUERY_LIMITED_INFORMATION, False, entry.th32ProcessID
                    )
                    if handle:
                        try:
                            buf_size = 8192
                            for _ in range(2):
                                buf = ctypes.create_string_buffer(buf_size)
                                needed = wintypes.ULONG(0)
                                status = ntdll.NtQueryInformationProcess(
                                    handle, PROCESS_COMMAND_LINE_INFO, buf, buf_size, ctypes.byref(needed)
                                )
                                if status == 0:
                                    ustr = UNICODE_STRING.from_buffer(buf)
                                    buf_start = ctypes.addressof(buf)
                                    buf_end = buf_start + buf_size
                                    ptr = int(ustr.Buffer or 0)
                                    byte_len = int(ustr.Length or 0)
                                    if (ptr and byte_len > 0 and byte_len % 2 == 0
                                            and buf_start <= ptr and ptr + byte_len <= buf_end):
                                        cmdline = ctypes.wstring_at(ptr, byte_len // 2)
                                        candidate = _extract_user_data_dir(cmdline)
                                        if candidate is not None:
                                            ldb, _ = _indexeddb_pair(candidate)
                                            if (ldb / "CURRENT").is_file():
                                                key = _path_key(ldb)
                                                if key not in seen:
                                                    seen.add(key)
                                                    found.append(candidate)
                                    break
                                if status in RETRY_STATUSES and needed.value > buf_size and needed.value <= 262144:
                                    buf_size = int(needed.value)
                                    continue
                                break
                        except Exception:
                            pass
                        finally:
                            kernel32.CloseHandle(handle)
                ok = bool(kernel32.Process32NextW(snap, ctypes.byref(entry)))
        finally:
            kernel32.CloseHandle(snap)
        return tuple(found)
    except Exception:
        return ()


def _redacted_source_summary(source_kind: str | None, leveldb: Path | None) -> dict | None:
    if not source_kind and leveldb is None:
        return None
    has_current = bool(leveldb is not None and (leveldb / "CURRENT").is_file())
    return {
        "source_kind": source_kind or "unknown",
        "has_current": has_current,
        "cache_layout": "indexeddb_leveldb" if leveldb is not None else None,
    }


def profile_paths():
    local = Path(os.environ.get("LOCALAPPDATA") or Path.home() / "AppData" / "Local")
    roaming = Path(os.environ.get("APPDATA") or Path.home() / "AppData" / "Roaming")
    roots = {
        "store": ("商店版", local / "Packages" / "Claude_pzs8sxrjxfjjc" /
                  "LocalCache" / "Roaming" / "Claude" / "IndexedDB"),
        "desktop": ("桌面版", roaming / "Claude" / "IndexedDB"),
    }
    profiles = {
        key: (label, root / _LEVELDB_DIRNAME, root / _BLOB_DIRNAME)
        for key, (label, root) in roots.items()
    }
    seen_keys = {_path_key(item[1]) for item in profiles.values()}
    running_index = 0
    for data_dir in _running_claude_user_data_dirs():
        ldb, blob = _indexeddb_pair(data_dir)
        if not (ldb / "CURRENT").is_file():
            continue
        key = _path_key(ldb)
        if key in seen_keys:
            continue
        seen_keys.add(key)
        running_index += 1
        pid = "discovered" if running_index == 1 else f"discovered_{running_index}"
        label = "自动发现目录" if running_index == 1 else f"自动发现目录 {running_index}"
        profiles[pid] = (label, ldb, blob)
    return profiles


def default_paths():
    profiles = profile_paths()
    seen = set()
    available = []
    for value in profiles.values():
        if (value[1] / "CURRENT").is_file():
            key = _path_key(value[1])
            if key not in seen:
                seen.add(key)
                available.append(value)
    if len(available) != 1:
        raise ValueError("Claude 本机来源不存在或有多个资料目录，请明确选择")
    return available[0][1:]


def _now():
    return datetime.now(timezone.utc).isoformat()


def _safe_string(value, limit=240):
    return value[:limit] if isinstance(value, str) else ""


_TOOL_BOUNDARY_BLOCKS = frozenset({
    "tool_use",
    "tool_result",
    "server_tool_use",
    "mcp_tool_use",
    "mcp_tool_result",
    "web_search_tool_result",
    "web_fetch_tool_result",
    "code_execution_tool_result",
    "bash_code_execution_tool_result",
    "text_editor_code_execution_tool_result",
    "tool_search_tool_result",
})
_KNOWN_CONTENT_BLOCKS = _TOOL_BOUNDARY_BLOCKS | frozenset({
    "text",
    "thinking",
    "redacted_thinking",
    "image",
    "document",
    "search_result",
    "citation",
    "citations",
    "container_upload",
    "compaction",
    "voice_note",
})


def _text(parts, *, assistant):
    if not isinstance(parts, list):
        return ""
    start = 0
    if assistant:
        for index, block in enumerate(parts):
            if isinstance(block, dict) and isinstance(block.get("type"), str) and block.get("type") in _TOOL_BOUNDARY_BLOCKS:
                start = index + 1
    text = "\n".join(block["text"] for block in parts[start:]
                     if isinstance(block, dict) and block.get("type") == "text"
                     and isinstance(block.get("text"), str) and block["text"])
    if len(text.encode("utf-8")) > MAX_TEXT_BYTES:
        raise ValueError("Claude 可见消息超过单条上限")
    return text


def _references(row):
    """Keep explicit message references only; never read arbitrary client files."""
    result = []
    seen = set()
    for field in ("attachments", "files", "files_v2"):
        values = row.get(field)
        for item in values if isinstance(values, list) else []:
            if not isinstance(item, dict):
                continue
            token = next((_safe_string(item.get(key)) for key in
                          ("id", "uuid", "file_uuid", "attachment_id") if _safe_string(item.get(key))), "")
            if not token or token in seen:
                continue
            seen.add(token)
            name = next((_safe_string(item.get(key), 200) for key in
                         ("file_name", "filename", "name") if _safe_string(item.get(key))), "附件")
            result.append(NormalizedAttachment(reference="claude:" + token,
                                               original_name=name, local_path=None))
    return tuple(result)


def _messages(tree, *, diagnostics=None):
    if not isinstance(tree, dict) or not isinstance(tree.get("messages"), list):
        raise ValueError("Claude 会话树结构未知")
    messages = tree["messages"]
    if len(messages) > 100_000:
        raise ValueError("Claude 会话消息数量超过上限")
    result = []
    for index, row in enumerate(messages):
        def issue(reason, *, excluded=False):
            if diagnostics is not None:
                diagnostics.append({'tree_index':index,
                    'message_id':_safe_string(row.get('uuid')) if isinstance(row,dict) else '',
                    'reason':reason, 'status':'excluded' if excluded else 'needs_review'})
        if not isinstance(row, dict):
            issue('unknown_message_structure');continue
        sender = row.get("sender")
        if not isinstance(sender,str):
            issue('unknown_sender');continue
        if sender not in {"human", "assistant"}:
            continue
        if sender == "assistant" and row.get("stop_reason") != "end_turn":
            issue('non_final_assistant', excluded=True)
            continue
        if not isinstance(row.get("content"), list):
            issue('unknown_content_structure');continue
        identity = _safe_string(row.get("uuid"))
        if not identity:
            issue('missing_message_identity');continue
        visible_blocks=row['content']
        if sender=='assistant':
            last_tool=max((i for i,block in enumerate(visible_blocks) if isinstance(block,dict) and isinstance(block.get('type'),str) and block.get('type') in _TOOL_BOUNDARY_BLOCKS),default=-1)
            visible_blocks=visible_blocks[last_tool+1:]
        if any(not isinstance(block,dict) or not isinstance(block.get('type'),str) or block.get('type') not in _KNOWN_CONTENT_BLOCKS or
               (block.get('type')=='text' and not isinstance(block.get('text'),str)) for block in visible_blocks):
            issue('unknown_content_block')
            # Do not publish a partial guess under a stable message ID. When
            # the structure becomes understood, the complete row can be retried.
            continue
        try:
            content = _text(row.get("content"), assistant=sender == "assistant")
        except ValueError:
            issue('text_exceeds_limit');continue
        attachments = _references(row) if sender == "human" else ()
        if sender == "assistant" and not content:
            issue('empty_final_answer');continue
        if not content and not attachments:
            issue('empty_user_message')
            continue
        result.append(NormalizedMessage(message_id=identity,
            role="user" if sender == "human" else "assistant", content=content,
            timestamp=_safe_string(row.get("created_at")) or None,
            attachments=attachments,
            provenance={"adapter": PARSER_VERSION, "source_message_id": identity,
                        "tree_index": index, "message_kind": sender},
            sync_position={"tree_index": index}))
    return result


def _read_current_trees(leveldb: Path, blob: Path, *, diagnostics=None):
    """Return effective live tree records; report unavailable current blobs."""
    from ccl_chromium_reader import ccl_chromium_indexeddb
    from .doubao_indexeddb_source import _latest_records

    db = ccl_chromium_indexeddb.WrappedIndexDB(leveldb, blob)
    trees = {}
    current_errors = 0
    current_verified = True
    found_store = False
    try:
        for meta in db.database_ids:
            database = db[meta.dbid_no]
            if "trees" not in database.object_store_names:
                continue
            found_store = True
            records, bad, _, verified = _latest_records(database["trees"], diagnostics=diagnostics)
            current_errors += bad
            current_verified &= verified
            for record in records:
                if not record.is_live:
                    continue
                value = record.value
                if not isinstance(value, dict) or not isinstance(value.get("tree"), dict):
                    current_errors += 1
                    if diagnostics is not None:diagnostics.append({'kind':'tree_schema','sequence':int(record.ldb_seq_no),'reason':'unknown_tree_structure','status':'unreadable'})
                    continue
                if (value.get("product") != "hub" or
                        not _HUB_VERSION_RE.fullmatch(str(value.get("v") or "")) or
                        value["tree"].get("kind") != "hub_transcript"):
                    current_errors += 1
                    if diagnostics is not None:diagnostics.append({'kind':'tree_schema','sequence':int(record.ldb_seq_no),'reason':'unsupported_tree_schema','status':'unreadable'})
                    continue
                conversation = _safe_string(value.get("conversationUuid"))
                if not conversation or value["tree"].get("conversationUuid") != conversation:
                    current_errors += 1
                    if diagnostics is not None:diagnostics.append({'kind':'tree_schema','sequence':int(record.ldb_seq_no),'reason':'conversation_identity_mismatch','status':'unreadable'})
                    continue
                old = trees.get(conversation)
                if old is None or int(record.ldb_seq_no) > old[0]:
                    trees[conversation] = (int(record.ldb_seq_no), value["tree"])
    finally:
        db.close()
    if not found_store:
        raise ValueError("Claude 当前 IndexedDB 未找到已验证的会话树存储")
    return {key: value[1] for key, value in trees.items()}, current_errors, current_verified


class ClaudeSourceAdapter:
    def __init__(self, context: WorkspaceContext | None = None, *,
                 leveldb: Path | None = None, blob: Path | None = None, reader=None,
                 profile_id: str | None = None, user_data_dir: Path | str | None = None):
        self.context = context or require_active_workspace()
        self.state_path = self.context.sync / "claude-source-adapter.json"
        self._profile_healed_from: str | None = None
        self._live_discovered_dir: Path | None = None
        self._last_read_missing = False
        if leveldb is not None:
            if blob is None:
                raise ValueError("自定义 Claude 测试来源需要完整 blob 路径")
            self.available_profiles = []
            self.profile_id = "fixture"
            self.source_kind = "fixture"
            self.leveldb, self.blob = leveldb.expanduser().resolve(), blob.expanduser().resolve()
        else:
            self._resolve_profiles(profile_id=profile_id, user_data_dir=user_data_dir)
        self.reader = reader
        self.read_diagnostics = []
        self.lock = FileLock(str(self.context.sync / "claude-source-adapter.lock"))

    def _resolve_profiles(self, *, profile_id: str | None = None,
                          user_data_dir: Path | str | None = None,
                          ignore_saved_custom: bool = False) -> None:
        self._profile_healed_from = None
        self._live_discovered_dir = None
        saved = read_object(self.state_path)
        profiles = dict(profile_paths())
        source_kinds = {
            key: ("running_process"
                  if key in {"discovered", "running"} or key.startswith(("discovered_", "running_"))
                  else key)
            for key in profiles
        }
        for key, (_, ldb, _) in profiles.items():
            if source_kinds.get(key) == "running_process" and (ldb / "CURRENT").is_file():
                self._live_discovered_dir = _user_data_root_from_leveldb(ldb.expanduser().resolve())
                break

        manual_key: str | None = None
        env_dir = str(os.environ.get("JIEDU_CLAUDE_USER_DATA_DIR") or "").strip()
        saved_custom = None if ignore_saved_custom else saved.get("custom_user_data_dir")
        if user_data_dir:
            m_ldb, m_blob = _indexeddb_pair(Path(user_data_dir))
            profiles["manual_custom"] = ("手动指定目录", m_ldb, m_blob)
            source_kinds["manual_custom"] = "manual_custom"
            manual_key = "manual_custom"
        elif env_dir:
            m_ldb, m_blob = _indexeddb_pair(Path(env_dir))
            profiles["manual_env"] = ("环境变量指定目录", m_ldb, m_blob)
            source_kinds["manual_env"] = "manual_env"
            manual_key = "manual_env"
        elif isinstance(saved_custom, str) and saved_custom.strip():
            m_ldb, m_blob = _indexeddb_pair(Path(saved_custom.strip()))
            profiles["manual_custom"] = ("手动指定目录", m_ldb, m_blob)
            source_kinds["manual_custom"] = "manual_custom"
            manual_key = "manual_custom"

        saved_discovered = saved.get("discovered_user_data_dir")
        if isinstance(saved_discovered, str) and saved_discovered.strip():
            d_ldb, d_blob = _indexeddb_pair(Path(saved_discovered.strip()))
            if (d_ldb / "CURRENT").is_file():
                existing_keys = {_path_key(item[1]) for item in profiles.values()}
                if _path_key(d_ldb) not in existing_keys:
                    # Reuse stable profile_id="discovered" when no live discovered profile
                    # occupies it so Claude start/stop never breaks resume_existing checks.
                    pid = "discovered" if "discovered" not in profiles else "saved_discovered"
                    profiles[pid] = ("已记住目录", d_ldb, d_blob)
                    source_kinds[pid] = "saved_discovered"

        seen_avail: set[str] = set()
        self.available_profiles = []
        for key, item in profiles.items():
            if (item[1] / "CURRENT").is_file():
                pkey = _path_key(item[1])
                if pkey in seen_avail:
                    continue
                seen_avail.add(pkey)
                self.available_profiles.append({
                    "id": key, "label": item[0], "source_kind": source_kinds.get(key, key),
                })

        saved_profile = saved.get("profile_id")
        if profile_id is not None:
            if profile_id not in profiles:
                raise ValueError("Claude 来源资料目录标识无效")
            chosen = profile_id
        elif manual_key is not None:
            chosen = manual_key
        elif saved_profile is not None:
            if saved_profile in profiles and (profiles[saved_profile][1] / "CURRENT").is_file():
                chosen = saved_profile
            elif len(self.available_profiles) == 1:
                # Smoothly self-heal dead old profile_id (e.g. retired store/desktop)
                # when a unique valid auto-discovered or fallback profile exists.
                chosen = self.available_profiles[0]["id"]
                self._profile_healed_from = str(saved_profile)
            elif len(self.available_profiles) > 1:
                chosen = None
            elif saved_profile in profiles:
                chosen = saved_profile
            else:
                chosen = None
        elif len(self.available_profiles) == 1:
            chosen = self.available_profiles[0]["id"]
        else:
            chosen = None

        self.profile_id = chosen
        self.source_kind = source_kinds.get(chosen) if chosen else None
        self.leveldb = profiles[chosen][1].expanduser().resolve() if chosen else None
        self.blob = profiles[chosen][2].expanduser().resolve() if chosen else None

    def _load(self):
        value = read_object(self.state_path)
        if self.state_path.exists() and (value.get("policy") not in {"paused", "all", "selected"}
                                         or not isinstance(value.get("sessions"), dict)):
            raise StateCorruptError("Claude 采集状态损坏；没有重置进度")
        return {"policy": value.get("policy", "paused"),
                "profile_id": value.get("profile_id"),
                "source_kind": value.get("source_kind"),
                "custom_user_data_dir": value.get("custom_user_data_dir"),
                "discovered_user_data_dir": value.get("discovered_user_data_dir"),
                "discovered_user_data_dir_verified_at": value.get("discovered_user_data_dir_verified_at"),
                "cache_signature": value.get("cache_signature"),
                "cache_parser_version": value.get("cache_parser_version"),
                "cache_profile_id": value.get("cache_profile_id"),
                "cache_policy_signature": value.get("cache_policy_signature"),
                "resume_policy": value.get("resume_policy", "selected"),
                "selected_session_ids": value.get("selected_session_ids", []),
                "sessions": value.get("sessions", {}), "last_sync_at": value.get("last_sync_at"),
                "last_error": value.get("last_error"),
                "last_error_transient": value.get("last_error_transient"),
                "current_decode_errors": value.get("current_decode_errors", 0),
                "decode_diagnostics": value.get("decode_diagnostics", []),
                "historical_decode_errors": value.get("historical_decode_errors", 0),
                "recovered_current_records": value.get("recovered_current_records", 0),
                "current_session_ids": value.get("current_session_ids", []),
                "current_state_verified": value.get("current_state_verified", False),
                "current_checked_at": value.get("current_checked_at")}

    def _is_source_missing(self) -> bool:
        if self.reader is not None:
            return False
        if self.profile_id is None and len(self.available_profiles) > 1:
            return False
        return self.leveldb is None or not (self.leveldb / "CURRENT").is_file()

    def _trees(self):
        self.read_diagnostics = []
        self._last_read_missing = False
        if self.reader is not None:
            return self.reader()
        if self.profile_id is None and len(self.available_profiles) > 1:
            raise ValueError("Claude 检出多个本机资料目录，请先选择一个来源")
        if self.leveldb is None or self.blob is None or not (self.leveldb / "CURRENT").is_file():
            self._last_read_missing = True
            return {}, 0, False
        from .doubao_indexeddb_source import consistent_snapshot
        # Keep the complete source copy only briefly in the private cache;
        # TemporaryDirectory removes it before return, including on failure.
        with tempfile.TemporaryDirectory(prefix="jiedu-claude-read-", dir=self.context.cache) as temporary:
            destination = Path(temporary) / "snapshot"
            consistent_snapshot(self.leveldb, self.blob, destination)
            return _read_current_trees(destination / "leveldb", destination / "blob", diagnostics=self.read_diagnostics)

    def discover(self):
        trees, errors, verified = self._trees()
        rows = [{"session_id": identity, "available_messages": len(tree.get("messages", []))}
                for identity, tree in sorted(trees.items())]
        return {"sessions": rows, "current_decode_errors": errors,
                "decode_diagnostics": self.read_diagnostics,
                "selected_profile": self.profile_id,
                "source_kind": self.source_kind,
                "source_missing": self._last_read_missing or self._is_source_missing(),
                "source_summary": _redacted_source_summary(self.source_kind, self.leveldb),
                "available_profiles": self.available_profiles,
                "current_state_verified": verified,
                "history_coverage": "仅本机当前 IndexedDB 缓存；云端和已清理历史总量未知"}

    def status(self):
        state = self._load()
        source_missing = self._is_source_missing()
        return {"adapter": "claude", "display_name": "Claude",
                "enabled": state["policy"] != "paused", "policy": state["policy"],
                "ever_configured": self.state_path.exists(),
                "resume_policy": state["resume_policy"],
                "selected_session_ids": state["selected_session_ids"],
                "source_detected": bool(self.available_profiles) or
                                   bool(self.leveldb and (self.leveldb / "CURRENT").is_file()),
                "source_missing": source_missing,
                "source_kind": self.source_kind or state.get("source_kind"),
                "source_summary": _redacted_source_summary(self.source_kind or state.get("source_kind"), self.leveldb),
                "selected_profile": self.profile_id,
                "current_session_ids": state["current_session_ids"],
                "current_state_verified": state["current_state_verified"],
                "current_checked_at": state["current_checked_at"],
                "available_profiles": self.available_profiles,
                "source_ambiguous": self.profile_id is None and len(self.available_profiles) > 1,
                "history": {"known_local_sessions": len(state["sessions"]),
                            "archived_messages": sum(int(row.get("saved_messages") or 0)
                                                     for row in state["sessions"].values()),
                            "current_decode_errors": state["current_decode_errors"],
                            "historical_decode_errors": state["historical_decode_errors"],
                            "recovered_current_records": state["recovered_current_records"],
                            "total_is_dynamic": True, "cloud_total_known": False},
                "sessions": {key: {field: row.get(field) for field in
                                   ("checked_messages", "saved_messages", "last_error", "message_issues")}
                             for key, row in state["sessions"].items()},
                "last_sync_at": state["last_sync_at"], "last_error": state["last_error"],
                "decode_diagnostics": state["decode_diagnostics"],
                "history_coverage": "仅本机当前缓存可读范围；不能证明云端历史已全部保存"}

    def _record_discovered_metadata(self, state: dict) -> None:
        if self.profile_id is not None:
            state["profile_id"] = self.profile_id
        if self.source_kind is not None:
            state["source_kind"] = self.source_kind
        if self._live_discovered_dir is not None:
            state["discovered_user_data_dir"] = str(self._live_discovered_dir)
            state["discovered_user_data_dir_verified_at"] = _now()
        elif self.source_kind == "running_process" and self.leveldb is not None and (self.leveldb / "CURRENT").is_file():
            state["discovered_user_data_dir"] = str(_user_data_root_from_leveldb(self.leveldb))
            state["discovered_user_data_dir_verified_at"] = _now()

    def configure(self, policy: str, selected_session_ids=(), *, owner_confirmed=False,
                  validate_before_write=None, custom_user_data_dir: Path | str | None = None):
        if not owner_confirmed:
            raise PermissionError("Claude 采集范围需由 Owner 确认")
        if policy not in {"paused", "all", "selected"}:
            raise ValueError("Claude 范围必须为 paused、all 或 selected")
        selected = sorted(set(selected_session_ids))
        prev_binding = (
            self.profile_id, self.source_kind, self.leveldb, self.blob,
            list(self.available_profiles), self._profile_healed_from, self._live_discovered_dir,
        )
        try:
            if custom_user_data_dir is not None and self.profile_id != "fixture":
                cleaned_arg = str(custom_user_data_dir).strip()
                self._resolve_profiles(
                    user_data_dir=cleaned_arg or None,
                    ignore_saved_custom=(cleaned_arg == ""),
                )
            if policy != "paused":
                discovered = self.discover()
                if discovered.get("source_missing"):
                    raise ValueError("未找到可用的 Claude 本机缓存目录，请先启动 Claude 或指定缓存目录")
                if not discovered["current_state_verified"]:
                    raise ValueError("Claude 当前缓存快照尚未验证")
                if not discovered["sessions"]:
                    raise ValueError("Claude 当前没有可读的本机会话")
                if any(item not in {row["session_id"] for row in discovered["sessions"]} for item in selected):
                    raise ValueError("选定的 Claude 会话不在当前本机缓存")
                if policy == "selected" and not selected:
                    raise ValueError("请选择至少一个 Claude 会话")
            with self.lock:
                state = self._load()
                if validate_before_write is not None:validate_before_write()
                if custom_user_data_dir is not None:
                    cleaned = str(custom_user_data_dir).strip()
                    state["custom_user_data_dir"] = cleaned or None
                    state["cache_signature"] = None
                if policy != "paused":
                    self._record_discovered_metadata(state)
                if policy == "paused":
                    if state["policy"] != "paused":
                        state["resume_policy"] = state["policy"]
                else:
                    state["resume_policy"] = policy
                    state["selected_session_ids"] = selected
                state["policy"] = policy
                write_object(self.state_path, state, backup=True)
                self._profile_healed_from = None
        except Exception:
            (self.profile_id, self.source_kind, self.leveldb, self.blob,
             self.available_profiles, self._profile_healed_from, self._live_discovered_dir) = prev_binding
            raise
        return self.status()

    def sync(self):
        with self.lock:
            state = self._load()
            if state["policy"] == "paused":
                return self.status()
            policy_sig = [state["policy"], list(state["selected_session_ids"])]
            current_sig = None
            if self.reader is None and self.leveldb is not None and self.blob is not None and (self.leveldb / "CURRENT").is_file():
                from .doubao_indexeddb_source import cache_signature
                try:
                    current_sig = hashlib.sha256(
                        repr((
                            _path_key(self.leveldb),
                            _path_key(self.blob),
                            cache_signature(self.leveldb, self.blob),
                        )).encode("utf-8")
                    ).hexdigest()
                except OSError:
                    current_sig = None
                short_circuit_error_ok = (
                    not state.get("last_error")
                    or state.get("last_error_transient") is False
                )
                if (current_sig is not None
                        and state.get("cache_signature") == current_sig
                        and state.get("cache_parser_version") == PARSER_VERSION
                        and state.get("cache_profile_id") == self.profile_id
                        and state.get("cache_policy_signature") == policy_sig
                        and state.get("current_state_verified") is True
                        and short_circuit_error_ok
                        and not state.get("current_decode_errors")
                        and self._profile_healed_from is None):
                    if _heartbeat_due(state.get("last_sync_at")):
                        now_iso = _now()
                        state["last_sync_at"] = now_iso
                        state["current_checked_at"] = now_iso
                        write_object(self.state_path, state, backup=True)
                    return {**self.status(), "saved_this_sync": 0, "cache_unchanged": True}
            try:
                trees, errors, verified = self._trees()
            except Exception as exc:
                state["last_error"] = "Claude 本机缓存快照或解码失败：" + type(exc).__name__
                state["last_error_transient"] = True
                state["cache_signature"] = None
                write_object(self.state_path, state, backup=True)
                return {**self.status(), "saved_this_sync": 0}
            if self._last_read_missing:
                state["current_decode_errors"] = 0
                state["decode_diagnostics"] = []
                state["current_session_ids"] = []
                state["current_state_verified"] = False
                state["current_checked_at"] = _now()
                state["cache_signature"] = None
                state["last_error"] = "未找到可用的 Claude 本机缓存目录；请启动桌面版 Claude 或手动指定缓存目录"
                state["last_error_transient"] = True
                write_object(self.state_path, state, backup=True)
                return {**self.status(), "saved_this_sync": 0}
            self._record_discovered_metadata(state)
            state["current_decode_errors"] = errors
            state["decode_diagnostics"] = list(self.read_diagnostics)
            state["historical_decode_errors"] = sum(item.get('decode_errors',0) for item in self.read_diagnostics if item.get('kind')=='historical_decode_summary')
            state["recovered_current_records"] = sum(item.get('status')=='recovered' for item in self.read_diagnostics)
            state["current_session_ids"] = sorted(trees)
            state["current_state_verified"] = bool(verified)
            state["current_checked_at"] = _now()
            if not trees and errors > 0:
                state["last_error"] = "Claude 本机缓存全部不可读（可能版本格式已升级），暂未采集新对话"
            elif errors or not verified:
                state["last_error"] = "Claude 当前缓存有不可读记录；仅已确认可读会话被采集"
            else:
                state["last_error"] = None
            selected = set(trees) if state["policy"] == "all" else set(state["selected_session_ids"])
            missing_selected = selected - set(trees)
            if missing_selected and (trees or not errors):
                state["last_error"] = "已选择的 Claude 会话当前不在可读本机缓存；原档案保留"
            has_transient_error = bool(errors or not verified or missing_selected)
            store = ArchiveStore(self.context, recover=False)
            saved = 0
            for sid, tree in trees.items():
                if sid not in selected:
                    continue
                row = state["sessions"].setdefault(sid, {"saved_messages": 0})
                try:
                    message_issues = []
                    normalized = _messages(tree, diagnostics=message_issues)
                    row['message_issues'] = message_issues
                    session = store.ensure_session(source_key="claude", source_session_id=sid,
                        source_instance="claude:" + hashlib.sha256(str(self.leveldb).encode()).hexdigest()[:16],
                        title="Claude " + sid[:8], acquisition_method="claude_local_cache_readonly")
                    raw_path = self.context.raw_message_store / f"{session['session_key']}.jsonl"
                    existing_rows = {item.get("message_id"): item for item in store._message_rows(raw_path)}
                    existing_att_refs = {
                        (item.get("source_message_id"), item.get("source_reference"))
                        for item in store.attachment_status(session["session_key"])
                    }
                    session_mutated = False
                    for message in normalized:
                        prev = existing_rows.get(message.message_id)
                        if prev is not None:
                            digest = hashlib.sha256(message.content.encode("utf-8")).hexdigest()
                            same_body = (
                                prev.get("content_sha256") == digest
                                and prev.get("role") == message.role.casefold()
                            )
                            same_atts = all(
                                (message.message_id, att.reference) in existing_att_refs
                                for att in message.attachments
                            )
                            if same_body and same_atts:
                                row["saved_messages"] = max(int(row.get("saved_messages") or 0), len(existing_rows))
                                continue
                        try:
                            result = store.append_normalized_message(session["session_key"], message, materialize=False)
                        except (OSError, ValueError) as exc:
                            issue_reason = ('archive_message_conflict'
                                            if isinstance(exc, ValueError) and str(exc) == '同一原始消息ID出现冲突内容'
                                            else 'archive_message_write_error')
                            if issue_reason == 'archive_message_write_error':
                                has_transient_error = True
                            message_issues.append({'tree_index':message.provenance['tree_index'],
                                'message_id':message.message_id, 'status':'needs_review',
                                'reason':issue_reason,
                                'exception_type':type(exc).__name__})
                            continue
                        if result["saved"]:
                            session_mutated = True
                            existing_rows[message.message_id] = result["record"]
                        if message.attachments:
                            for att_row in result["record"].get("attachments", ()):
                                ref_key = (att_row.get("source_message_id"), att_row.get("source_reference"))
                                if ref_key not in existing_att_refs:
                                    existing_att_refs.add(ref_key)
                                    session_mutated = True
                        row["saved_messages"] = max(int(row.get("saved_messages") or 0),
                                                    int(result["session"]["message_count"]))
                        saved += int(result["saved"])
                    if session_mutated:
                        store.materialize_session(session["session_key"])
                    needs_review = any(item['status']=='needs_review' for item in message_issues)
                    target_status = 'needs_review' if needs_review else 'synced'
                    if session_mutated or session.get('sync_status') != target_status:
                        store.update_session(session['session_key'], sync_status=target_status)
                    row.update(checked_messages=len(tree["messages"]), last_error="部分源消息需核对；其余正常消息已保留" if needs_review else None,
                               last_checked_at=_now())
                    if needs_review:state['last_error']='有 Claude 源消息需核对；其余正常消息已保留'
                except (OSError, ValueError) as exc:
                    has_transient_error = True
                    row["last_error"] = type(exc).__name__ + ": " + str(exc)[:240]
                    state["last_error"] = "有 Claude 会话未完成归档；原记录保留"
                write_object(self.state_path, state, backup=True)
            state["last_error_transient"] = bool(has_transient_error) if state.get("last_error") else False
            if current_sig is not None and verified and not errors and not has_transient_error:
                state["cache_signature"] = current_sig
                state["cache_parser_version"] = PARSER_VERSION
                state["cache_profile_id"] = self.profile_id
                state["cache_policy_signature"] = policy_sig
            else:
                state["cache_signature"] = None
            state["last_sync_at"] = _now()
            write_object(self.state_path, state, backup=True)
            self._profile_healed_from = None
            return {**self.status(), "saved_this_sync": saved}


def run(interval=10.0, stop_event=None):
    from .source_adapters import collector_backoff_delay, collector_generation, collector_wait
    stop = stop_event or _stop
    idle_streak = 0
    while not stop.is_set():
        gen = collector_generation("claude")
        backoff = False
        adapter = None
        try:
            adapter = ClaudeSourceAdapter()
            if adapter._load()["policy"] == "paused":
                backoff = True
            else:
                result = adapter.sync()
                if isinstance(result, dict) and (result.get("source_missing") or not result.get("source_detected")):
                    backoff = True
        except Exception as exc:
            try:
                if adapter is not None and adapter._load()["policy"] != "paused":
                    with adapter.lock:
                        state = adapter._load()
                        state["last_error"] = "Claude 采集检查未完成：" + type(exc).__name__
                        state["last_error_transient"] = True
                        state["cache_signature"] = None
                        write_object(adapter.state_path, state, backup=True)
            except Exception:
                pass
        if backoff:
            idle_streak += 1
            delay = collector_backoff_delay(idle_streak)
        else:
            idle_streak = 0
            delay = max(0.05, float(interval))
        if collector_wait("claude", stop, delay, since_generation=gen):
            idle_streak = 0
