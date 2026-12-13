"""Lossless preview and idempotent import for ChatGPT and Claude official export .zip archives.

Preview performs zero disk writes. Import writes strictly through ArchiveStore
using deterministic session/message identities and verified SHA-256 attachment
storage so repeated imports never duplicate or alter existing sessions.
"""
from __future__ import annotations

import hashlib
import json
import mimetypes
import os
import re
import zipfile
import zlib
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from .archive_store import (
    ArchiveStore,
    NormalizedAttachment,
    NormalizedMessage,
    SourceRegistry,
    _safe_title,
    _session_key,
)
from .document_converter import DocumentConverter
from .durable_state import read_jsonl, read_object, replace_bytes
from .workspace import WorkspaceContext, require_active_workspace


SOURCE_INSTANCE = "official-export"
ACQUISITION_METHOD = "official_export_zip"
PLATFORM_SOURCE_KEYS = {
    "chatgpt": "chatgpt_web",
    "claude": "claude_web",
}

MAX_MULTIPART_UPLOAD_BYTES = 256 * 1024 * 1024  # 256 MiB per HTTP upload
MAX_ZIP_ENTRIES = 20_000
MAX_SINGLE_ENTRY_BYTES = 256 * 1024 * 1024  # 256 MiB per uncompressed entry
MAX_TOTAL_UNCOMPRESSED_BYTES = 2 * 1024 * 1024 * 1024  # 2 GiB total uncompressed
MAX_COMPRESSION_RATIO = 100.0
RATIO_CHECK_MIN_BYTES = 1 * 1024 * 1024  # 1 MiB threshold before ratio enforcement
PREVIEW_SESSION_LIMIT = 200
_READ_CHUNK_BYTES = 64 * 1024

_S_IFMT = 0o170000
_S_IFREG = 0o100000
_S_IFDIR = 0o040000
_S_IFLNK = 0o120000
_WIN_ATTR_REPARSE_POINT = 0x0400
_ZIP_MAGIC_PREFIXES = (b"PK\x03\x04", b"PK\x05\x06", b"PK\x07\x08")
_SAFE_SHORT_EXT_RE = re.compile(r"^\.[a-z0-9]{1,12}$")

_CHATGPT_COMPANION_FILES = {
    "chat.html",
    "user.json",
    "message_feedback.json",
    "model_comparisons.json",
    "shared_conversations.json",
    "export_manifest.json",
}
_CLAUDE_COMPANION_FILES = {
    "users.json",
    "projects.json",
    "memories.json",
}
_NON_ATTACHMENT_ROOT_FILES = (
    {"conversations.json"} | _CHATGPT_COMPANION_FILES | _CLAUDE_COMPANION_FILES
)
_ASSET_SCHEME_RE = re.compile(r"^(?:file-service|sediment|file)://", re.I)


class OfficialExportError(ValueError):
    """Base error for official export archive inspection or import."""


class OfficialExportSecurityError(OfficialExportError):
    """Raised when a zip archive violates path traversal, symlink, or zip-bomb bounds."""


class OfficialExportFormatError(OfficialExportError):
    """Raised when a zip archive is malformed or does not match supported official schemas."""


@dataclass(frozen=True)
class ZipLimits:
    max_entries: int = MAX_ZIP_ENTRIES
    max_single_entry_bytes: int = MAX_SINGLE_ENTRY_BYTES
    max_total_uncompressed_bytes: int = MAX_TOTAL_UNCOMPRESSED_BYTES
    max_compression_ratio: float = MAX_COMPRESSION_RATIO
    ratio_check_min_bytes: int = RATIO_CHECK_MIN_BYTES


@dataclass(frozen=True)
class _SafeZipEntry:
    info: zipfile.ZipInfo
    normalized_path: str
    relative_path: str  # stripped of single common root folder if present


@dataclass(frozen=True)
class _ParsedAttachmentRef:
    reference: str
    original_name: str
    mime_type: str | None = None
    zip_entry: _SafeZipEntry | None = None
    inline_text: str | None = None
    original_name_source: str = "source"

    @property
    def matched(self) -> bool:
        return self.zip_entry is not None or self.inline_text is not None


@dataclass(frozen=True)
class _ParsedMessage:
    message_id: str
    role: str
    content: str
    timestamp: str | None
    attachments: tuple[_ParsedAttachmentRef, ...]
    provenance: dict[str, Any]
    order_index: int


@dataclass(frozen=True)
class _ParsedConversation:
    source_session_id: str
    title: str
    created_at: str | None
    updated_at: str | None
    messages: tuple[_ParsedMessage, ...]


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _epoch_or_iso_to_utc(value: Any) -> str | None:
    if value is None or value == "":
        return None
    if isinstance(value, (int, float)):
        try:
            if value > 1e12:
                value = value / 1000.0
            return datetime.fromtimestamp(float(value), timezone.utc).isoformat()
        except (OSError, OverflowError, ValueError):
            return None
    if isinstance(value, str):
        text = value.strip()
        if not text:
            return None
        try:
            dt = datetime.fromisoformat(text.replace("Z", "+00:00"))
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=timezone.utc)
            return dt.astimezone(timezone.utc).isoformat()
        except ValueError:
            try:
                return _epoch_or_iso_to_utc(float(text))
            except ValueError:
                return None
    return None


def _sha256_file(path: Path) -> tuple[str, int]:
    digest = hashlib.sha256()
    total = 0
    with path.open("rb") as handle:
        while chunk := handle.read(1024 * 1024):
            digest.update(chunk)
            total += len(chunk)
    return digest.hexdigest(), total


def _sanitize_attachment_name(raw_name: str | None, *, fallback: str = "attachment") -> str:
    """Clean untrusted attachment filenames from export JSON (strip ADS colons, separators, controls)."""
    text = re.sub(r"[\x00-\x1f\x7f]+", "", str(raw_name or "")).strip()
    if text:
        segments = [seg for seg in re.split(r"[\\/]+", text) if seg and seg not in {".", ".."}]
        text = segments[-1] if segments else ""
    text = re.sub(r"^[A-Za-z]:", "", text).strip()
    if not text:
        text = fallback
    if ":" in text:
        head, _ = text.split(":", 1)
        if "." in head and head.strip(" ."):
            text = head
        else:
            text = text.replace(":", "_")
    dot_idx = text.rfind(".")
    stem = text
    ext = ""
    if 0 < dot_idx < len(text) - 1:
        cand_ext = text[dot_idx:].casefold()
        if _SAFE_SHORT_EXT_RE.fullmatch(cand_ext):
            stem = text[:dot_idx]
            ext = cand_ext
        else:
            stem = text[:dot_idx]
    safe_stem = _safe_title(stem, fallback=fallback, limit=96)
    return f"{safe_stem}{ext}"


def _validate_zip_path(raw_name: str, *, is_dir: bool = False) -> str:
    if not isinstance(raw_name, str) or not raw_name or "\x00" in raw_name:
        raise OfficialExportSecurityError(f"导出包包含非法空路径或空字节：{raw_name!r}")
    if raw_name.startswith(("/", "\\")) or re.match(r"^[A-Za-z]:", raw_name):
        raise OfficialExportSecurityError(f"导出包包含绝对路径或盘符路径，已拦截：{raw_name}")
    parts = [part for part in re.split(r"[\\/]+", raw_name) if part != ""]
    for part in parts:
        if part == "..":
            raise OfficialExportSecurityError(f"导出包包含目录穿越路径（Zip Slip），已拦截：{raw_name}")
        if re.match(r"^[A-Za-z]:", part):
            raise OfficialExportSecurityError(f"导出包包含盘符路径段，已拦截：{raw_name}")
    cleaned = [part for part in parts if part != "."]
    if not cleaned:
        if is_dir and parts and all(part == "." for part in parts):
            return "."
        raise OfficialExportSecurityError(f"导出包包含无效目录路径：{raw_name!r}")
    return "/".join(cleaned)


def _check_compression_ratio(
    uncompressed_bytes: int,
    compressed_bytes: int,
    entry_name: str,
    limits: ZipLimits,
) -> None:
    if uncompressed_bytes < limits.ratio_check_min_bytes:
        return
    if compressed_bytes <= 0 or (uncompressed_bytes / compressed_bytes) > limits.max_compression_ratio:
        raise OfficialExportSecurityError(
            f"导出包条目 {entry_name} 压缩比异常（疑似 Zip Bomb），已拦截"
        )


def _inspect_zip_entries(
    zf: zipfile.ZipFile,
    limits: ZipLimits,
) -> tuple[list[_SafeZipEntry], str]:
    infos = zf.infolist()
    if len(infos) > limits.max_entries:
        raise OfficialExportSecurityError(
            f"导出包文件数量 {len(infos)} 超过安全上限 {limits.max_entries}，已拦截"
        )
    raw_entries: list[tuple[zipfile.ZipInfo, str]] = []
    declared_total = 0
    for info in infos:
        normalized = _validate_zip_path(info.filename, is_dir=info.is_dir())
        if info.external_attr & _WIN_ATTR_REPARSE_POINT:
            raise OfficialExportSecurityError(
                f"导出包包含 Windows 重解析点/符号链接条目，已拦截：{info.filename}"
            )
        mode = (info.external_attr >> 16) & _S_IFMT
        if mode == _S_IFLNK:
            raise OfficialExportSecurityError(f"导出包包含符号链接条目，已拦截：{info.filename}")
        if mode != 0 and mode not in (_S_IFREG, _S_IFDIR):
            raise OfficialExportSecurityError(
                f"导出包包含非常规文件类型（FIFO/设备/Socket 等），已拦截：{info.filename}"
            )
        if info.is_dir():
            continue
        if info.flag_bits & 0x1:
            raise OfficialExportFormatError("导出包已加密，暂不支持带密码的 ZIP 文件")
        if info.file_size < 0 or info.compress_size < 0:
            raise OfficialExportSecurityError(f"导出包条目体积字段非法：{info.filename}")
        if info.file_size > limits.max_single_entry_bytes:
            raise OfficialExportSecurityError(
                f"导出包单文件 {normalized} 解压体积超过安全上限（{limits.max_single_entry_bytes // (1024 * 1024)} MiB），已拦截"
            )
        declared_total += info.file_size
        if declared_total > limits.max_total_uncompressed_bytes:
            raise OfficialExportSecurityError(
                f"导出包总解压体积超过安全上限（{limits.max_total_uncompressed_bytes // (1024 * 1024)} MiB），已拦截"
            )
        _check_compression_ratio(info.file_size, info.compress_size, normalized, limits)
        raw_entries.append((info, normalized))

    if not raw_entries:
        raise OfficialExportFormatError("导出包为空，未包含任何文件")

    # Detect a single shared top-level folder (common when re-zipped locally).
    top_levels = {path.split("/", 1)[0] for _, path in raw_entries if "/" in path}
    has_root_file = any("/" not in path for _, path in raw_entries)
    common_prefix = ""
    if not has_root_file and len(top_levels) == 1:
        common_prefix = next(iter(top_levels)) + "/"

    entries: list[_SafeZipEntry] = []
    for info, normalized in raw_entries:
        rel = normalized[len(common_prefix):] if common_prefix and normalized.startswith(common_prefix) else normalized
        entries.append(_SafeZipEntry(info=info, normalized_path=normalized, relative_path=rel))
    return entries, common_prefix


def _read_zip_entry_bounded(
    zf: zipfile.ZipFile,
    entry: _SafeZipEntry,
    limits: ZipLimits,
    total_read_state: list[int],
) -> bytes:
    """Decompress a single entry with live byte-budget and ratio enforcement."""
    buf = bytearray()
    entry_read = 0
    try:
        with zf.open(entry.info, "r") as stream:
            while True:
                chunk = stream.read(_READ_CHUNK_BYTES)
                if not chunk:
                    break
                n = len(chunk)
                entry_read += n
                total_read_state[0] += n
                if entry_read > limits.max_single_entry_bytes:
                    raise OfficialExportSecurityError(
                        f"导出包单文件 {entry.relative_path} 实际解压体积超出上限，已拦截"
                    )
                if total_read_state[0] > limits.max_total_uncompressed_bytes:
                    raise OfficialExportSecurityError("导出包累计解压体积超出安全上限，已拦截")
                _check_compression_ratio(
                    entry_read, entry.info.compress_size, entry.relative_path, limits
                )
                buf.extend(chunk)
    except OfficialExportError:
        raise
    except (zipfile.BadZipFile, zipfile.LargeZipFile, zlib.error, EOFError, RuntimeError) as exc:
        raise OfficialExportFormatError(f"导出包条目 {entry.relative_path} 解压失败或已损坏：{exc}") from exc
    return bytes(buf)


class _ZipAssetIndex:
    """Fast lookup from ChatGPT/Claude attachment references to validated zip entries."""

    def __init__(self, entries: list[_SafeZipEntry]):
        self.by_rel: dict[str, _SafeZipEntry] = {}
        self.by_norm: dict[str, _SafeZipEntry] = {}
        self.by_basename: dict[str, list[_SafeZipEntry]] = {}
        self.asset_entries: list[_SafeZipEntry] = []
        self._basename_pairs: list[tuple[str, str, _SafeZipEntry]] = []

        for entry in entries:
            rel_key = entry.relative_path.casefold()
            norm_key = entry.normalized_path.casefold()
            self.by_rel[rel_key] = entry
            self.by_norm[norm_key] = entry
            if rel_key in _NON_ATTACHMENT_ROOT_FILES:
                continue
            self.asset_entries.append(entry)
            base = Path(entry.relative_path).name.casefold()
            self.by_basename.setdefault(base, []).append(entry)
            base_norm = base.replace("_", "-")
            self._basename_pairs.append((base, base_norm, entry))

    def match(
        self,
        *,
        asset_id: str | None = None,
        file_name: str | None = None,
        rel_path: str | None = None,
        conversation_id: str | None = None,
    ) -> _SafeZipEntry | None:
        if rel_path:
            cleaned = rel_path.strip().replace("\\", "/").lstrip("./").casefold()
            if cleaned in self.by_rel:
                return self.by_rel[cleaned]
            if cleaned in self.by_norm:
                return self.by_norm[cleaned]

        clean_id = _ASSET_SCHEME_RE.sub("", (asset_id or "").strip())
        clean_id_cf = clean_id.casefold()
        clean_id_norm = clean_id_cf.replace("_", "-")
        name_cf = Path(file_name).name.casefold() if file_name else ""
        conv_cf = (conversation_id or "").strip().casefold()

        # 1. Exact <asset_id>-<name> or <asset_id>_<name> match.
        if clean_id_cf and name_cf:
            for candidate in (f"{clean_id_cf}-{name_cf}", f"{clean_id_cf}_{name_cf}"):
                hits = self.by_basename.get(candidate)
                if hits:
                    return self._pick_best(hits, conv_cf)

        # 2. Exact <conv_id>/<file_name> or attachments/<asset_id>/<file_name>.
        if name_cf:
            for prefix in (
                f"{conv_cf}/{name_cf}" if conv_cf else "",
                f"attachments/{clean_id_cf}/{name_cf}" if clean_id_cf else "",
                f"files/{clean_id_cf}/{name_cf}" if clean_id_cf else "",
                f"attachments/{name_cf}",
                f"files/{name_cf}",
            ):
                if prefix and prefix in self.by_rel:
                    return self.by_rel[prefix]

        # 3. Asset ID prefix / exact stem match in basename (e.g. file-abc-sanitized.png).
        if clean_id_cf and len(clean_id_cf) >= 4:
            id_matches: list[_SafeZipEntry] = []
            for base, base_norm, entry in self._basename_pairs:
                if (
                    base == clean_id_cf
                    or base.startswith((clean_id_cf + "-", clean_id_cf + "_", clean_id_cf + "."))
                    or base_norm.startswith((clean_id_norm + "-", clean_id_norm + "."))
                ):
                    id_matches.append(entry)
            if id_matches:
                return self._pick_best(id_matches, conv_cf, prefer_name=name_cf)

        # 4. Exact basename fallback.
        if name_cf:
            hits = self.by_basename.get(name_cf)
            if hits:
                return self._pick_best(hits, conv_cf)

        return None

    @staticmethod
    def _pick_best(
        candidates: list[_SafeZipEntry],
        conv_cf: str,
        *,
        prefer_name: str = "",
    ) -> _SafeZipEntry:
        if len(candidates) == 1:
            return candidates[0]
        if conv_cf:
            for entry in candidates:
                if conv_cf in entry.relative_path.casefold():
                    return entry
        if prefer_name:
            for entry in candidates:
                if entry.relative_path.casefold().endswith(prefer_name):
                    return entry
        return sorted(candidates, key=lambda item: item.relative_path.casefold())[0]


def _detect_platform(
    raw_conversations: list[Any],
    entries: list[_SafeZipEntry],
    requested_platform: str,
) -> str:
    req = (requested_platform or "auto").strip().casefold()
    if req not in {"auto", "chatgpt", "claude"}:
        raise OfficialExportFormatError(f"不支持的平台参数：{requested_platform}")

    detected: str | None = None
    for item in raw_conversations:
        if not isinstance(item, dict):
            continue
        if isinstance(item.get("mapping"), dict) or "current_node" in item:
            detected = "chatgpt"
            break
        if isinstance(item.get("chat_messages"), list) or (
            "uuid" in item and ("name" in item or "account" in item)
        ):
            detected = "claude"
            break

    if detected is None:
        rel_names = {entry.relative_path.casefold() for entry in entries}
        if rel_names & _CHATGPT_COMPANION_FILES:
            detected = "chatgpt"
        elif rel_names & _CLAUDE_COMPANION_FILES:
            detected = "claude"

    if detected is None:
        if req in {"chatgpt", "claude"} and raw_conversations == []:
            return req
        raise OfficialExportFormatError(
            "无法识别导出包来源平台；目前支持 ChatGPT 与 Claude 官方导出的 .zip 压缩包"
        )
    if req != "auto" and req != detected:
        raise OfficialExportFormatError(
            f"指定平台为 {req}，但导出包结构识别为 {detected}，请核对文件或使用 auto 自动识别"
        )
    return detected


def _extract_chatgpt_branch_nodes(mapping: dict[str, Any], current_node: str | None) -> list[tuple[str, dict]]:
    if not isinstance(mapping, dict) or not mapping:
        return []
    if isinstance(current_node, str) and current_node in mapping:
        chain: list[tuple[str, dict]] = []
        visited: set[str] = set()
        cursor: str | None = current_node
        while cursor and cursor in mapping and cursor not in visited:
            visited.add(cursor)
            node = mapping.get(cursor)
            if isinstance(node, dict):
                chain.append((cursor, node))
                parent = node.get("parent")
                cursor = parent if isinstance(parent, str) else None
            else:
                break
        chain.reverse()
        return chain

    # Fallback: deterministic chronological traversal from root nodes.
    roots = [
        nid for nid, node in mapping.items()
        if isinstance(node, dict) and (not node.get("parent") or node.get("parent") not in mapping)
    ]
    ordered: list[tuple[str, dict]] = []
    visited: set[str] = set()

    def _walk(start_id: str) -> None:
        stack = [start_id]
        while stack:
            nid = stack.pop()
            if nid in visited or nid not in mapping:
                continue
            visited.add(nid)
            node = mapping.get(nid)
            if not isinstance(node, dict):
                continue
            ordered.append((nid, node))
            children = node.get("children") or []
            if isinstance(children, list):
                for child in reversed(children):
                    if isinstance(child, str) and child not in visited:
                        stack.append(child)

    def _node_sort_key(nid: str) -> tuple[float, str]:
        node = mapping.get(nid) or {}
        msg = node.get("message") if isinstance(node, dict) else None
        ts = msg.get("create_time") if isinstance(msg, dict) else None
        return (float(ts) if isinstance(ts, (int, float)) else 0.0, str(nid))

    for root_id in sorted(roots, key=_node_sort_key):
        _walk(root_id)
    for nid in sorted(mapping.keys(), key=_node_sort_key):
        _walk(nid)
    return ordered


def _collect_chatgpt_pointer_refs(part: dict[str, Any]) -> list[tuple[str, str | None, str | None]]:
    """Return list of (asset_id, name_hint, mime_hint) from a ChatGPT multimodal part."""
    refs: list[tuple[str, str | None, str | None]] = []
    ctype = str(part.get("content_type") or "").casefold()
    mime = part.get("mime_type") or part.get("mimeType")
    if not mime:
        if "image" in ctype:
            mime = "image/png"
        elif "audio" in ctype:
            mime = "audio/wav"
        elif "video" in ctype:
            mime = "video/mp4"
    name_hint = part.get("name") or part.get("file_name")
    seen_local: set[str] = set()
    for pointer_key in ("asset_pointer", "file_id", "fileId"):
        raw_pointer = part.get(pointer_key)
        if isinstance(raw_pointer, str) and raw_pointer.strip():
            asset_id = _ASSET_SCHEME_RE.sub("", raw_pointer.strip())
            if asset_id and asset_id.casefold() not in seen_local:
                seen_local.add(asset_id.casefold())
                refs.append((asset_id, name_hint, mime))
    for nested_key in ("audio_asset_pointer", "video_container_asset_pointer", "image_asset_pointer"):
        nested = part.get(nested_key)
        if isinstance(nested, dict):
            refs.extend(_collect_chatgpt_pointer_refs(nested))
    frames = part.get("frames_asset_pointers")
    if isinstance(frames, list):
        for frame in frames:
            if isinstance(frame, dict):
                refs.extend(_collect_chatgpt_pointer_refs(frame))
    return refs


def _parse_chatgpt_conversations(
    raw_conversations: list[Any],
    assets: _ZipAssetIndex,
    archive_sha256: str,
) -> tuple[list[_ParsedConversation], list[str]]:
    conversations: list[_ParsedConversation] = []
    warnings: list[str] = []
    for index, conv in enumerate(raw_conversations):
        if not isinstance(conv, dict):
            warnings.append(f"跳过第 {index + 1} 条非对象会话记录")
            continue
        conv_id = str(conv.get("id") or conv.get("conversation_id") or "").strip()
        if not conv_id:
            fallback_seed = json.dumps(
                {"i": index, "title": conv.get("title"), "ct": conv.get("create_time")},
                ensure_ascii=False,
                sort_keys=True,
            )
            conv_id = f"chatgpt-{hashlib.sha256(fallback_seed.encode('utf-8')).hexdigest()[:16]}"
        title = str(conv.get("title") or "").strip() or "未命名对话"
        created_at = _epoch_or_iso_to_utc(conv.get("create_time"))
        updated_at = _epoch_or_iso_to_utc(conv.get("update_time")) or created_at
        mapping = conv.get("mapping") if isinstance(conv.get("mapping"), dict) else {}
        branch = _extract_chatgpt_branch_nodes(mapping, conv.get("current_node"))

        parsed_messages: list[_ParsedMessage] = []
        seen_msg_ids: set[str] = set()
        for order_idx, (node_id, node) in enumerate(branch, 1):
            msg = node.get("message")
            if not isinstance(msg, dict):
                continue
            author = msg.get("author") if isinstance(msg.get("author"), dict) else {}
            raw_role = str(author.get("role") or "").strip().casefold()
            if raw_role not in {"user", "assistant", "system", "tool"}:
                continue
            metadata = msg.get("metadata") if isinstance(msg.get("metadata"), dict) else {}
            content_obj = msg.get("content") if isinstance(msg.get("content"), dict) else {}
            ctype = str(content_obj.get("content_type") or "text").casefold()

            text_chunks: list[str] = []
            pointer_refs: list[tuple[str, str | None, str | None]] = []
            parts = content_obj.get("parts")
            if isinstance(parts, list):
                for part in parts:
                    if isinstance(part, str):
                        if part:
                            text_chunks.append(part)
                    elif isinstance(part, dict):
                        part_type = str(part.get("content_type") or "").casefold()
                        if part_type == "audio_transcription" and isinstance(part.get("text"), str):
                            text_chunks.append(part["text"])
                        elif isinstance(part.get("text"), str) and not part.get("asset_pointer"):
                            text_chunks.append(part["text"])
                        pointer_refs.extend(_collect_chatgpt_pointer_refs(part))
            elif isinstance(content_obj.get("text"), str) and content_obj["text"]:
                text_chunks.append(content_obj["text"])
            elif isinstance(content_obj.get("result"), str) and content_obj["result"]:
                text_chunks.append(content_obj["result"])
            elif ctype == "thoughts" and isinstance(content_obj.get("thoughts"), list):
                thought_lines = [
                    str(item.get("content") or item.get("summary") or "").strip()
                    for item in content_obj["thoughts"]
                    if isinstance(item, dict)
                ]
                thought_lines = [line for line in thought_lines if line]
                if thought_lines:
                    text_chunks.append("\n".join(thought_lines))

            # Collect attachments from metadata.attachments and multimodal asset pointers.
            attachment_refs: list[_ParsedAttachmentRef] = []
            seen_att_keys: set[str] = set()
            meta_attachments = metadata.get("attachments")
            if isinstance(meta_attachments, list):
                for att_idx, att in enumerate(meta_attachments):
                    if not isinstance(att, dict):
                        continue
                    att_id = str(att.get("id") or "").strip()
                    att_name = str(att.get("name") or "").strip()
                    mime = att.get("mime_type") or att.get("mimeType")
                    dedup_key = (att_id or att_name or f"att-{att_idx}").casefold()
                    if dedup_key in seen_att_keys:
                        continue
                    seen_att_keys.add(dedup_key)
                    matched = assets.match(
                        asset_id=att_id or None,
                        file_name=att_name or None,
                        conversation_id=conv_id,
                    )
                    raw_resolved = att_name or (Path(matched.relative_path).name if matched else (att_id or f"attachment-{att_idx + 1}"))
                    resolved_name = _sanitize_attachment_name(raw_resolved, fallback=f"attachment-{att_idx + 1}")
                    attachment_refs.append(
                        _ParsedAttachmentRef(
                            reference=att_id or resolved_name,
                            original_name=resolved_name,
                            mime_type=mime or mimetypes.guess_type(resolved_name)[0],
                            zip_entry=matched,
                        )
                    )

            for p_idx, (asset_id, name_hint, mime_hint) in enumerate(pointer_refs):
                dedup_key = asset_id.casefold()
                if dedup_key in seen_att_keys:
                    continue
                seen_att_keys.add(dedup_key)
                matched = assets.match(
                    asset_id=asset_id,
                    file_name=name_hint,
                    conversation_id=conv_id,
                )
                if matched:
                    raw_resolved = name_hint or Path(matched.relative_path).name
                else:
                    ext = mimetypes.guess_extension(mime_hint or "") or ""
                    raw_resolved = name_hint or (f"{asset_id}{ext}" if ext and not Path(asset_id).suffix else asset_id)
                resolved_name = _sanitize_attachment_name(raw_resolved, fallback=f"asset-{p_idx + 1}")
                attachment_refs.append(
                    _ParsedAttachmentRef(
                        reference=asset_id or f"asset-{p_idx + 1}",
                        original_name=resolved_name,
                        mime_type=mime_hint or mimetypes.guess_type(resolved_name)[0],
                        zip_entry=matched,
                    )
                )

            text = "\n".join(text_chunks).strip()
            hidden = bool(metadata.get("is_visually_hidden_from_conversation"))
            if not text and not attachment_refs:
                continue
            if hidden and not attachment_refs:
                continue
            archived_role = raw_role
            if raw_role == "tool":
                if not attachment_refs:
                    continue
                # Preserve user-facing tool artifacts (e.g. DALL-E outputs) under assistant role.
                archived_role = "assistant"

            msg_id = str(msg.get("id") or node_id or f"msg-{order_idx}").strip()
            if msg_id in seen_msg_ids:
                msg_id = f"{msg_id}:{order_idx}"
            seen_msg_ids.add(msg_id)
            parsed_messages.append(
                _ParsedMessage(
                    message_id=msg_id,
                    role=archived_role,
                    content=text,
                    timestamp=_epoch_or_iso_to_utc(msg.get("create_time")),
                    attachments=tuple(attachment_refs),
                    provenance={
                        "adapter": ACQUISITION_METHOD,
                        "platform": "chatgpt",
                        "export_archive_sha256": archive_sha256,
                        "conversation_id": conv_id,
                        "node_id": node_id,
                        "content_type": ctype,
                        "model_slug": metadata.get("model_slug"),
                        **({"source_role": raw_role} if raw_role != archived_role else {}),
                    },
                    order_index=len(parsed_messages) + 1,
                )
            )

        if not parsed_messages:
            warnings.append(f"会话「{title}」（{conv_id}）无有效消息，已跳过")
            continue
        conversations.append(
            _ParsedConversation(
                source_session_id=conv_id,
                title=title,
                created_at=created_at,
                updated_at=updated_at,
                messages=tuple(parsed_messages),
            )
        )
    return conversations, warnings


def _extract_claude_message_text(msg: dict[str, Any]) -> str:
    top_text = str(msg.get("text") or "").strip()
    blocks = msg.get("content")
    block_texts: list[str] = []
    if isinstance(blocks, list):
        for block in blocks:
            if isinstance(block, str):
                if block.strip():
                    block_texts.append(block.strip())
            elif isinstance(block, dict):
                btype = str(block.get("type") or "text").casefold()
                if btype == "text" and isinstance(block.get("text"), str) and block["text"].strip():
                    block_texts.append(block["text"].strip())
    joined_blocks = "\n\n".join(block_texts).strip()
    if top_text and joined_blocks:
        norm_top = re.sub(r"\s+", " ", top_text).strip()
        norm_blocks = re.sub(r"\s+", " ", joined_blocks).strip()
        if norm_top == norm_blocks or norm_top in norm_blocks:
            return joined_blocks
        if norm_blocks in norm_top:
            return top_text
        return f"{top_text}\n\n{joined_blocks}"
    return top_text or joined_blocks


def _parse_claude_conversations(
    raw_conversations: list[Any],
    assets: _ZipAssetIndex,
    archive_sha256: str,
) -> tuple[list[_ParsedConversation], list[str]]:
    conversations: list[_ParsedConversation] = []
    warnings: list[str] = []
    role_map = {
        "human": "user",
        "user": "user",
        "assistant": "assistant",
        "system": "system",
        "tool": "tool",
    }

    for index, conv in enumerate(raw_conversations):
        if not isinstance(conv, dict):
            warnings.append(f"跳过第 {index + 1} 条非对象会话记录")
            continue
        conv_id = str(conv.get("uuid") or conv.get("id") or "").strip()
        if not conv_id:
            fallback_seed = json.dumps(
                {"i": index, "name": conv.get("name") or conv.get("title"), "ct": conv.get("created_at")},
                ensure_ascii=False,
                sort_keys=True,
            )
            conv_id = f"claude-{hashlib.sha256(fallback_seed.encode('utf-8')).hexdigest()[:16]}"
        title = str(conv.get("name") or conv.get("title") or "").strip() or "未命名对话"
        created_at = _epoch_or_iso_to_utc(conv.get("created_at"))
        updated_at = _epoch_or_iso_to_utc(conv.get("updated_at")) or created_at
        raw_messages = conv.get("chat_messages") if isinstance(conv.get("chat_messages"), list) else []

        indexed_msgs = list(enumerate(raw_messages))
        indexed_msgs.sort(
            key=lambda pair: (
                _epoch_or_iso_to_utc(pair[1].get("created_at")) or ""
                if isinstance(pair[1], dict) else "",
                pair[0],
            )
        )

        parsed_messages: list[_ParsedMessage] = []
        seen_msg_ids: set[str] = set()
        for orig_idx, msg in indexed_msgs:
            if not isinstance(msg, dict):
                continue
            raw_sender = str(msg.get("sender") or msg.get("role") or "").strip().casefold()
            role = role_map.get(raw_sender)
            if not role:
                continue
            text = _extract_claude_message_text(msg)
            attachment_refs: list[_ParsedAttachmentRef] = []
            seen_att_keys: set[str] = set()

            for source_field in ("attachments", "files"):
                items = msg.get(source_field)
                if not isinstance(items, list):
                    continue
                for att_idx, att in enumerate(items):
                    if not isinstance(att, dict):
                        continue
                    att_id = str(att.get("uuid") or att.get("file_uuid") or att.get("id") or "").strip()
                    file_name = str(att.get("file_name") or att.get("name") or "").strip()
                    rel_hint = str(att.get("path") or att.get("file_path") or "").strip() or None
                    mime = att.get("file_type") or att.get("mime_type") or att.get("mimeType")
                    extracted = att.get("extracted_content")
                    inline_text = extracted if isinstance(extracted, str) and extracted != "" else None
                    dedup_key = (att_id or rel_hint or file_name or f"{source_field}-{att_idx}").casefold()
                    if dedup_key in seen_att_keys:
                        continue
                    seen_att_keys.add(dedup_key)

                    matched = assets.match(
                        asset_id=att_id or None,
                        file_name=file_name or None,
                        rel_path=rel_hint,
                        conversation_id=conv_id,
                    )
                    raw_resolved = (
                        file_name
                        or (Path(matched.relative_path).name if matched else "")
                        or (Path(rel_hint).name if rel_hint else "")
                        or att_id
                        or f"attachment-{att_idx + 1}.txt"
                    )
                    resolved_name = _sanitize_attachment_name(
                        raw_resolved,
                        fallback=f"attachment-{att_idx + 1}.txt",
                    )
                    if matched is not None:
                        attachment_refs.append(
                            _ParsedAttachmentRef(
                                reference=att_id or rel_hint or resolved_name,
                                original_name=resolved_name,
                                mime_type=mime or mimetypes.guess_type(resolved_name)[0],
                                zip_entry=matched,
                                original_name_source="source",
                            )
                        )
                    elif inline_text is not None:
                        attachment_refs.append(
                            _ParsedAttachmentRef(
                                reference=att_id or resolved_name,
                                original_name=resolved_name,
                                mime_type=mime or mimetypes.guess_type(resolved_name)[0] or "text/plain",
                                zip_entry=None,
                                inline_text=inline_text,
                                original_name_source="claude_export_inline",
                            )
                        )
                    else:
                        attachment_refs.append(
                            _ParsedAttachmentRef(
                                reference=att_id or rel_hint or resolved_name,
                                original_name=resolved_name,
                                mime_type=mime or mimetypes.guess_type(resolved_name)[0],
                                zip_entry=None,
                                inline_text=None,
                            )
                        )

            if not text and not attachment_refs:
                continue
            archived_role = role
            if role == "tool":
                if not attachment_refs:
                    continue
                archived_role = "assistant"

            msg_id = str(msg.get("uuid") or msg.get("id") or f"msg-{orig_idx + 1}").strip()
            if msg_id in seen_msg_ids:
                msg_id = f"{msg_id}:{orig_idx + 1}"
            seen_msg_ids.add(msg_id)
            parsed_messages.append(
                _ParsedMessage(
                    message_id=msg_id,
                    role=archived_role,
                    content=text,
                    timestamp=_epoch_or_iso_to_utc(msg.get("created_at") or msg.get("updated_at")),
                    attachments=tuple(attachment_refs),
                    provenance={
                        "adapter": ACQUISITION_METHOD,
                        "platform": "claude",
                        "export_archive_sha256": archive_sha256,
                        "conversation_uuid": conv_id,
                        "message_uuid": msg_id,
                        **({"source_role": role} if role != archived_role else {}),
                    },
                    order_index=len(parsed_messages) + 1,
                )
            )

        if not parsed_messages:
            warnings.append(f"会话「{title}」（{conv_id}）无有效消息，已跳过")
            continue
        conversations.append(
            _ParsedConversation(
                source_session_id=conv_id,
                title=title,
                created_at=created_at,
                updated_at=updated_at,
                messages=tuple(parsed_messages),
            )
        )
    return conversations, warnings


def _load_and_parse_zip(
    zip_path: Path,
    *,
    platform: str = "auto",
    limits: ZipLimits | None = None,
) -> tuple[zipfile.ZipFile, str, str, str, int, int, list[_ParsedConversation], list[str], list[int]]:
    """Open, security-check, and parse conversations.json from an official export zip.

    Caller owns closing the returned ZipFile.
    """
    active_limits = limits or ZipLimits()
    path = Path(zip_path).expanduser().resolve()
    if not path.is_file():
        raise OfficialExportFormatError(f"导出包文件不存在：{zip_path}")
    try:
        with path.open("rb") as fh:
            magic = fh.read(4)
    except OSError as exc:
        raise OfficialExportFormatError(f"无法读取导出包文件：{exc}") from exc
    if magic not in _ZIP_MAGIC_PREFIXES:
        raise OfficialExportFormatError("文件头魔数校验失败：不是有效的 ZIP 压缩包")
    archive_sha256, archive_bytes = _sha256_file(path)
    try:
        zf = zipfile.ZipFile(path, "r")
    except (zipfile.BadZipFile, zipfile.LargeZipFile, OSError) as exc:
        raise OfficialExportFormatError(f"不是有效的 ZIP 压缩包：{exc}") from exc

    try:
        entries, _ = _inspect_zip_entries(zf, active_limits)
        conv_entry = next(
            (entry for entry in entries if entry.relative_path.casefold() == "conversations.json"),
            None,
        )
        if conv_entry is None:
            raise OfficialExportFormatError(
                "导出包中未找到 conversations.json，请确认是否为 ChatGPT 或 Claude 官方导出包"
            )
        total_read_state = [0]
        raw_bytes = _read_zip_entry_bounded(zf, conv_entry, active_limits, total_read_state)
        try:
            parsed_json = json.loads(raw_bytes.decode("utf-8-sig"))
        except (UnicodeError, ValueError) as exc:
            raise OfficialExportFormatError(f"conversations.json 解析失败：{exc}") from exc
        if not isinstance(parsed_json, list):
            raise OfficialExportFormatError("conversations.json 顶层结构必须为会话数组")

        detected_platform = _detect_platform(parsed_json, entries, platform)
        source_key = PLATFORM_SOURCE_KEYS[detected_platform]
        assets = _ZipAssetIndex(entries)
        if detected_platform == "chatgpt":
            conversations, warnings = _parse_chatgpt_conversations(parsed_json, assets, archive_sha256)
        else:
            conversations, warnings = _parse_claude_conversations(parsed_json, assets, archive_sha256)
        return (
            zf,
            detected_platform,
            source_key,
            archive_sha256,
            archive_bytes,
            len(entries),
            conversations,
            warnings,
            total_read_state,
        )
    except Exception:
        zf.close()
        raise


def _read_registry_readonly(context: WorkspaceContext) -> dict[str, dict]:
    if not context.archive_registry.is_file():
        return {}
    data = read_object(context.archive_registry, {"sessions": {}})
    sessions = data.get("sessions")
    return sessions if isinstance(sessions, dict) else {}


def _resolve_descriptor_readonly(context: WorkspaceContext, source_key: str):
    key = source_key.strip().casefold()
    custom_path = context.state / "source-registry.json"
    if custom_path.is_file():
        try:
            custom = json.loads(custom_path.read_text(encoding="utf-8")).get("sources", {}).get(key)
            if isinstance(custom, dict):
                from .archive_store import SourceDescriptor
                return SourceDescriptor(
                    key,
                    custom["product_family"],
                    custom["session_source"],
                    custom["client_type"],
                )
        except (OSError, ValueError, KeyError):
            pass
    family, source, kind = SourceRegistry.BUILTINS[key]
    from .archive_store import SourceDescriptor
    return SourceDescriptor(key, family, source, kind)


def preview_official_export(
    zip_path: str | Path,
    context: WorkspaceContext | None = None,
    *,
    platform: str = "auto",
    limits: ZipLimits | None = None,
) -> dict[str, Any]:
    """Read-only inspection of a ChatGPT/Claude official export .zip; writes zero files."""
    ws = context or require_active_workspace()
    if not ws.initialized:
        raise ValueError("尚未选择或初始化工作区")
    zf, detected_platform, source_key, archive_sha256, archive_bytes, entry_count, conversations, warnings, _ = (
        _load_and_parse_zip(Path(zip_path), platform=platform, limits=limits)
    )
    try:
        descriptor = _resolve_descriptor_readonly(ws, source_key)
        existing_sessions_map = _read_registry_readonly(ws)
        family_titles: dict[str, set[str]] = {}
        for skey, item in existing_sessions_map.items():
            if item.get("product_family") == descriptor.product_family:
                norm_title = _safe_title(item.get("title")).casefold()
                family_titles.setdefault(norm_title, set()).add(skey)

        seen_zip_titles: set[str] = set()
        new_sessions = 0
        existing_sessions = 0
        duplicate_titles = 0
        total_messages = 0
        new_messages = 0
        existing_messages = 0
        total_attachments = 0
        matched_attachments = 0
        missing_attachments = 0
        session_rows: list[dict[str, Any]] = []

        for conv in conversations:
            skey = _session_key(descriptor, SOURCE_INSTANCE, conv.source_session_id)
            already_imported = skey in existing_sessions_map
            if already_imported:
                existing_sessions += 1
            else:
                new_sessions += 1

            norm_title = _safe_title(conv.title).casefold()
            same_title_other_keys = family_titles.get(norm_title, set()) - {skey}
            dup_title = bool(same_title_other_keys) or (norm_title in seen_zip_titles)
            seen_zip_titles.add(norm_title)
            if dup_title:
                duplicate_titles += 1

            existing_msg_ids: set[str] = set()
            if already_imported:
                raw_path = ws.raw_message_store / f"{skey}.jsonl"
                if raw_path.is_file():
                    existing_msg_ids = {
                        str(row.get("message_id"))
                        for row in read_jsonl(raw_path)
                        if row.get("message_id") is not None
                    }

            conv_msg_count = len(conv.messages)
            conv_existing_msgs = sum(1 for msg in conv.messages if msg.message_id in existing_msg_ids)
            conv_new_msgs = conv_msg_count - conv_existing_msgs
            total_messages += conv_msg_count
            existing_messages += conv_existing_msgs
            new_messages += conv_new_msgs

            conv_att_total = 0
            conv_att_matched = 0
            conv_att_missing = 0
            for msg in conv.messages:
                for att in msg.attachments:
                    conv_att_total += 1
                    if att.matched:
                        conv_att_matched += 1
                    else:
                        conv_att_missing += 1
            total_attachments += conv_att_total
            matched_attachments += conv_att_matched
            missing_attachments += conv_att_missing

            if len(session_rows) < PREVIEW_SESSION_LIMIT:
                session_rows.append({
                    "source_session_id": conv.source_session_id,
                    "title": conv.title,
                    "message_count": conv_msg_count,
                    "new_messages": conv_new_msgs,
                    "existing_messages": conv_existing_msgs,
                    "attachment_count": conv_att_total,
                    "matched_attachments": conv_att_matched,
                    "missing_attachments": conv_att_missing,
                    "already_imported": already_imported,
                    "duplicate_title": dup_title,
                    "created_at": conv.created_at,
                    "updated_at": conv.updated_at,
                })

        return {
            "platform": detected_platform,
            "source_key": source_key,
            "archive_sha256": archive_sha256,
            "archive_bytes": archive_bytes,
            "entry_count": entry_count,
            "session_count": len(conversations),
            "new_sessions": new_sessions,
            "existing_sessions": existing_sessions,
            "duplicate_titles": duplicate_titles,
            "message_count": total_messages,
            "new_messages": new_messages,
            "existing_messages": existing_messages,
            "attachment_count": total_attachments,
            "matched_attachments": matched_attachments,
            "missing_attachments": missing_attachments,
            "warnings": warnings,
            "sessions": session_rows,
            "sessions_truncated": len(conversations) > PREVIEW_SESSION_LIMIT,
        }
    finally:
        zf.close()


def _existing_available_attachment_keys(ws: WorkspaceContext, session_item: dict) -> set[tuple[str, str]]:
    ledger = ws.root / session_item["relative_path"] / "03_元数据" / "attachments.jsonl"
    if not ledger.is_file():
        return set()
    latest: dict[tuple[str, str], dict] = {}
    for row in read_jsonl(ledger):
        key = (str(row.get("source_message_id") or ""), str(row.get("source_reference") or ""))
        latest[key] = row
    return {
        key for key, row in latest.items()
        if not row.get("missing") and row.get("sha256") and row.get("stored_path")
    }


def _convert_session_attachment(
    ws: WorkspaceContext,
    session_folder: Path,
    attachment_row: dict[str, Any],
    converter: DocumentConverter,
    converted_shas: set[str],
    summary: dict[str, int],
) -> None:
    sha = attachment_row.get("sha256")
    stored_rel = attachment_row.get("stored_path")
    if attachment_row.get("missing") or not sha or not stored_rel:
        return
    if sha in converted_shas:
        summary["skipped"] += 1
        return
    stored_path = (ws.root / stored_rel).resolve()
    if not stored_path.is_file() or not stored_path.is_relative_to(ws.raw_archive.resolve()):
        summary["skipped"] += 1
        return
    summary["attempted"] += 1
    result = converter.convert(stored_path)
    meta_dir = session_folder / "03_元数据"
    conv_dir = meta_dir / "attachment-conversions"
    derived_rel = None
    if result.status == "converted" and result.markdown is not None:
        conv_dir.mkdir(parents=True, exist_ok=True)
        derived_path = conv_dir / f"{sha}.md"
        replace_bytes(derived_path, (result.markdown.rstrip() + "\n").encode("utf-8"))
        derived_rel = ws.relative(derived_path)
        outcome_bucket = "converted"
    elif result.status == "needs_ocr" or result.requires_ocr:
        outcome_bucket = "needs_ocr"
    elif result.status in {"unsupported", "source_markdown", "size_limit", "converter_unavailable"}:
        outcome_bucket = "unsupported"
    else:
        outcome_bucket = "failed"

    ledger = meta_dir / "attachment-conversions.jsonl"
    ledger.parent.mkdir(parents=True, exist_ok=True)
    record = {
        "sha256": sha,
        "original_name": attachment_row.get("original_name"),
        "stored_path": stored_rel,
        "derived_markdown_path": derived_rel,
        "recorded_at": _now(),
        **result.public(),
    }
    with ledger.open("a", encoding="utf-8", newline="\n") as handle:
        handle.write(json.dumps(record, ensure_ascii=False, separators=(",", ":")) + "\n")
        handle.flush()
        os.fsync(handle.fileno())
    summary[outcome_bucket] += 1
    converted_shas.add(sha)


def import_official_export(
    zip_path: str | Path,
    context: WorkspaceContext | None = None,
    *,
    platform: str = "auto",
    convert_attachments: bool = False,
    limits: ZipLimits | None = None,
) -> dict[str, Any]:
    """Losslessly and idempotently import a ChatGPT/Claude official export .zip into ArchiveStore."""
    ws = context or require_active_workspace()
    if not ws.initialized:
        raise ValueError("尚未选择或初始化工作区")
    active_limits = limits or ZipLimits()
    zf, detected_platform, source_key, archive_sha256, archive_bytes, entry_count, conversations, warnings, total_read_state = (
        _load_and_parse_zip(Path(zip_path), platform=platform, limits=active_limits)
    )
    try:
        store = ArchiveStore(ws)
        descriptor = store.sources.resolve(source_key)
        pre_existing_keys = set(store._registry().get("sessions", {}).keys())
        converter = DocumentConverter() if convert_attachments else None

        sessions_imported = 0
        sessions_deduplicated = 0
        messages_saved = 0
        messages_deduplicated = 0
        attachments_saved = 0
        attachments_deduplicated = 0
        attachments_missing = 0
        conversion_summary = {
            "enabled": bool(convert_attachments),
            "attempted": 0,
            "converted": 0,
            "needs_ocr": 0,
            "unsupported": 0,
            "failed": 0,
            "skipped": 0,
        }
        errors: list[dict[str, Any]] = []
        session_results: list[dict[str, Any]] = []

        for conv in conversations:
            skey = _session_key(descriptor, SOURCE_INSTANCE, conv.source_session_id)
            existed_before = skey in pre_existing_keys
            try:
                if existed_before:
                    session = store.session(skey)
                else:
                    session = store.ensure_session(
                        source_key=source_key,
                        source_session_id=conv.source_session_id,
                        title=conv.title,
                        source_instance=SOURCE_INSTANCE,
                        acquisition_method=ACQUISITION_METHOD,
                    )
            except (OSError, ValueError) as exc:
                errors.append({
                    "source_session_id": conv.source_session_id,
                    "title": conv.title,
                    "stage": "ensure_session",
                    "error": str(exc),
                })
                continue

            if existed_before:
                sessions_deduplicated += 1
            else:
                sessions_imported += 1
                pre_existing_keys.add(skey)

            session_folder = Path(session["archive_path"])
            known_available_atts = _existing_available_attachment_keys(ws, session)
            converted_shas: set[str] = set()
            if converter is not None:
                conv_ledger = session_folder / "03_元数据" / "attachment-conversions.jsonl"
                if conv_ledger.is_file():
                    converted_shas = {
                        str(row.get("sha256"))
                        for row in read_jsonl(conv_ledger)
                        if row.get("sha256")
                    }

            conv_saved_msgs = 0
            conv_dup_msgs = 0
            conv_saved_atts = 0
            conv_dup_atts = 0
            conv_missing_atts = 0
            needs_materialize = not existed_before

            for msg in conv.messages:
                normalized_atts: list[NormalizedAttachment] = []
                for att in msg.attachments:
                    att_bytes: bytes | None = None
                    ref_key = (msg.message_id, att.reference)
                    if ref_key not in known_available_atts:
                        if att.zip_entry is not None:
                            att_bytes = _read_zip_entry_bounded(
                                zf, att.zip_entry, active_limits, total_read_state
                            )
                        elif att.inline_text is not None:
                            att_bytes = att.inline_text.encode("utf-8")
                    normalized_atts.append(
                        NormalizedAttachment(
                            reference=att.reference,
                            original_name=att.original_name,
                            mime_type=att.mime_type,
                            inline_data=att_bytes,
                            original_name_source=att.original_name_source,
                        )
                    )

                normalized_msg = NormalizedMessage(
                    message_id=msg.message_id,
                    role=msg.role,
                    content=msg.content,
                    timestamp=msg.timestamp,
                    attachments=tuple(normalized_atts),
                    provenance=msg.provenance,
                    sync_position={"export_order": msg.order_index},
                )
                try:
                    res = store.append_normalized_message(
                        session["session_key"],
                        normalized_msg,
                        materialize=False,
                    )
                except (OSError, ValueError) as exc:
                    errors.append({
                        "source_session_id": conv.source_session_id,
                        "message_id": msg.message_id,
                        "stage": "append_message",
                        "error": str(exc),
                    })
                    continue

                if res.get("saved"):
                    messages_saved += 1
                    conv_saved_msgs += 1
                    needs_materialize = True
                elif res.get("duplicate"):
                    messages_deduplicated += 1
                    conv_dup_msgs += 1

                for att_row in res.get("record", {}).get("attachments", []):
                    ref_key = (msg.message_id, str(att_row.get("source_reference") or ""))
                    if att_row.get("missing"):
                        attachments_missing += 1
                        conv_missing_atts += 1
                    elif ref_key in known_available_atts:
                        attachments_deduplicated += 1
                        conv_dup_atts += 1
                    else:
                        known_available_atts.add(ref_key)
                        needs_materialize = True
                        if att_row.get("duplicate"):
                            attachments_deduplicated += 1
                            conv_dup_atts += 1
                        else:
                            attachments_saved += 1
                            conv_saved_atts += 1

                    if converter is not None and not att_row.get("missing"):
                        try:
                            _convert_session_attachment(
                                ws,
                                session_folder,
                                att_row,
                                converter,
                                converted_shas,
                                conversion_summary,
                            )
                        except Exception as exc:
                            conversion_summary["failed"] += 1
                            errors.append({
                                "source_session_id": conv.source_session_id,
                                "message_id": msg.message_id,
                                "attachment": att_row.get("original_name"),
                                "stage": "convert_attachment",
                                "error": str(exc),
                            })

            if needs_materialize:
                store.materialize_session(session["session_key"])
            if len(session_results) < PREVIEW_SESSION_LIMIT:
                session_results.append({
                    "session_key": session["session_key"],
                    "source_session_id": conv.source_session_id,
                    "title": conv.title,
                    "relative_path": session["relative_path"],
                    "deduplicated": existed_before,
                    "messages_saved": conv_saved_msgs,
                    "messages_deduplicated": conv_dup_msgs,
                    "attachments_saved": conv_saved_atts,
                    "attachments_deduplicated": conv_dup_atts,
                    "attachments_missing": conv_missing_atts,
                })

        return {
            "ok": True,
            "platform": detected_platform,
            "source_key": source_key,
            "archive_sha256": archive_sha256,
            "archive_bytes": archive_bytes,
            "entry_count": entry_count,
            "sessions_imported": sessions_imported,
            "sessions_deduplicated": sessions_deduplicated,
            "messages_saved": messages_saved,
            "messages_deduplicated": messages_deduplicated,
            "attachments_saved": attachments_saved,
            "attachments_deduplicated": attachments_deduplicated,
            "attachments_missing": attachments_missing,
            "converted_attachments": conversion_summary,
            "warnings": warnings,
            "errors": errors,
            "sessions": session_results,
            "sessions_truncated": len(conversations) > PREVIEW_SESSION_LIMIT,
        }
    finally:
        zf.close()
