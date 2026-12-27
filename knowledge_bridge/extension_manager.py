"""Optional extension package manager (semantic runtime/weights & offline OCR).

Supports Ed25519-verified extension manifests, Range 206 resumable downloads
with SSRF protections, streaming safe ZIP extraction, read-only NTFS hardlink
inheritance from verified 1.3.1 update backups, dynamic hot-activation, and
Windows DLL-lock-safe `.pending-remove` deferred uninstallation.
"""
from __future__ import annotations

from contextlib import contextmanager
from datetime import datetime, timezone
import errno
import gc
import hashlib
import ipaddress
import json
import logging
import os
from pathlib import Path, PurePosixPath
import re
import shutil
import socket
import stat
import sys
import threading
import time
from urllib.parse import urljoin, urlsplit, urlunsplit
from urllib.request import getproxies, proxy_bypass
import uuid
import zipfile

from filelock import FileLock, Timeout
import httpx

from .attachment_integrity import _is_hardlink_unsupported_error
from .butler_model_manager import (
    DownloadHTTPError,
    digest as cancellable_digest,
    download_error,
    save as save_json_atomic,
)
from .full_installer_update import (
    HANDOFF_FORMAT,
    INSTALL_IDENTITY,
    _same_volume,
    no_links,
    transaction_roots,
)
from .local_ocr import MODEL_HASHES, runtime_python as ocr_runtime_python
from .online_update import verify_signed_envelope
from .package_layout import (
    _has_pending_remove,
    _is_link_or_junction,
    _retry_windows_fs,
    mount_semantic_runtime,
    optional_component,
    package_root,
    semantic_runtime_available,
    unmount_semantic_runtime,
)

LOGGER = logging.getLogger(__name__)

EXTENSIONS_MANIFEST_FORMAT = "jiedu-extensions-manifest-v1"
MANIFEST_MAX_BYTES = 128 * 1024
PENDING_REMOVE_MARKER = ".pending-remove"
INSTALLED_MARKER = ".installed.json"

EXTENSION_IDS = ("semantic", "ocr")
COMPONENT_IDS = ("semantic_runtime", "bge_m3", "ocr_runtime")

EXTENSION_SPECS: dict[str, dict[str, object]] = {
    "semantic": {
        "id": "semantic",
        "name": "语义搜索增强包",
        "description": "启用语义向量检索、语境窗口与二维语义空间投影（含精简语义运行时与 bge-m3 模型权重）",
        "components": ("semantic_runtime", "bge_m3"),
    },
    "ocr": {
        "id": "ocr",
        "name": "离线 OCR 识别包",
        "description": "支持离线识别图片、截图与扫描版 PDF 文档中的文字内容",
        "components": ("ocr_runtime",),
    },
}

_PENDING_REMOVE_WHITELIST_RELS: tuple[tuple[str, ...], ...] = (
    ("runtime", "semantic"),
    ("runtime", "ocr"),
    ("models", "bge-m3"),
)

MAX_COMPONENT_DOWNLOAD_BYTES = 4 * 1024 * 1024 * 1024
MAX_COMPONENT_INSTALL_BYTES = 6 * 1024 * 1024 * 1024
MAX_ARCHIVE_FILES = 60_000
MAX_ARCHIVE_UNCOMPRESSED_BYTES = 6 * 1024 * 1024 * 1024
DISK_HEADROOM_BYTES = 128 * 1024 * 1024
DOWNLOAD_CHUNK_BYTES = 64 * 1024
MAX_REDIRECT_HOPS = 6
MAX_RANGE_STEPS = 4096
TRANSIENT_HTTP_STATUSES = frozenset({408, 429, 500, 502, 503, 504})
WINDOWS_LOCK_WINERRORS = frozenset({5, 32, 33, 145})

_PLACEHOLDER_RE = re.compile(r"(?i)(<|>|\{|\}|placeholder|changeme|replace-me)")
_SHA256_RE = re.compile(r"^[0-9a-f]{64}$")
_HEX32_RE = re.compile(r"^[0-9a-f]{32}$")
_CONTENT_RANGE_RE = re.compile(r"^bytes (\d+)-(\d+)/(\d+)$")
_FORBIDDEN_WIN_CHARS = frozenset('<>"|?*')
_WINDOWS_RESERVED_NAMES = frozenset({
    "CON", "PRN", "AUX", "NUL", "CONIN$", "CONOUT$",
    *(f"COM{i}" for i in range(10)),
    *(f"LPT{i}" for i in range(10)),
})
_BLOCKED_PROD_SUFFIXES = (".example", ".test", ".invalid", ".localhost", ".local")
_BLOCKED_PROD_HOSTS = frozenset({"localhost", "example.com", "example.net", "example.org", "127.0.0.1", "::1"})
_NON_RETRY_ERRNOS = frozenset(
    code for name in ("ENOSPC", "EACCES", "EPERM", "EROFS", "EISDIR", "ENOTDIR")
    if (code := getattr(errno, name, None)) is not None
)


_HTTP_LOG_SUPPRESS_LOCAL = threading.local()


@contextmanager
def _suppress_http_logs():
    depth = getattr(_HTTP_LOG_SUPPRESS_LOCAL, "depth", 0)
    _HTTP_LOG_SUPPRESS_LOCAL.depth = depth + 1
    try:
        yield
    finally:
        _HTTP_LOG_SUPPRESS_LOCAL.depth = max(0, getattr(_HTTP_LOG_SUPPRESS_LOCAL, "depth", 1) - 1)


class _ExtensionDownloadLogFilter(logging.Filter):
    def filter(self, record: logging.LogRecord) -> bool:
        if getattr(_HTTP_LOG_SUPPRESS_LOCAL, "depth", 0) > 0:
            return False
        return not str(getattr(record, "threadName", "")).startswith("extension-download-")


for _logger_name in (
    "httpx",
    "httpcore",
    "httpcore.connection",
    "httpcore.http11",
    "httpcore.http2",
    "httpcore.proxy",
    "httpcore.socks",
):
    _lg = logging.getLogger(_logger_name)
    if not any(isinstance(f, _ExtensionDownloadLogFilter) for f in _lg.filters):
        _lg.addFilter(_ExtensionDownloadLogFilter())


class ExtensionError(RuntimeError):
    status_code = 400

    def __init__(self, message: str, *, status_code: int | None = None):
        super().__init__(message)
        if status_code is not None:
            self.status_code = status_code


class ExtensionBadRequestError(ExtensionError):
    status_code = 400


class ExtensionPermissionError(ExtensionError):
    status_code = 403


class ExtensionNotFoundError(ExtensionError):
    status_code = 404


class ExtensionConflictError(ExtensionError):
    status_code = 409


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


def _normalize_key(path: Path) -> str:
    try:
        resolved = path.resolve()
    except OSError:
        resolved = Path(os.path.abspath(str(path)))
    return os.path.normcase(os.path.normpath(str(resolved)))


def _is_windows_lock_error(exc: BaseException) -> bool:
    if isinstance(exc, PermissionError):
        return True
    if isinstance(exc, OSError):
        if getattr(exc, "winerror", None) in WINDOWS_LOCK_WINERRORS:
            return True
        if exc.errno in {errno.EACCES, errno.EPERM, errno.EBUSY}:
            return True
    return False


def _dir_size_bytes(root: Path) -> int:
    if not root.is_dir() or _is_link_or_junction(root):
        return 0
    total = 0
    for cur_root, dirs, files in os.walk(root, topdown=True, followlinks=False):
        cur = Path(cur_root)
        dirs[:] = [d for d in dirs if not _is_link_or_junction(cur / d)]
        for fname in files:
            fpath = cur / fname
            if _is_link_or_junction(fpath):
                continue
            try:
                total += fpath.lstat().st_size
            except OSError:
                pass
    return total


def _clear_readonly(path: Path) -> None:
    try:
        info = path.lstat()
        mode = info.st_mode
        if not (mode & stat.S_IWRITE):
            os.chmod(path, mode | stat.S_IWRITE)
    except OSError:
        pass


def _write_pending_remove_marker(target: Path, component_id: str, reason: str) -> None:
    target.mkdir(parents=True, exist_ok=True)
    marker = target / PENDING_REMOVE_MARKER
    save_json_atomic(
        marker,
        {
            "format": "jiedu-pending-remove-v1",
            "component_id": component_id,
            "reason": reason,
            "marked_at": _now_iso(),
        },
    )


def _remove_tree_preserving_pending_marker(target: Path) -> tuple[bool, int]:
    """Delete contents of `target` EXCEPT `.pending-remove`, then delete marker & `target` LAST.

    Uses explicit top-down `os.scandir()` checking `_is_link_or_junction` BEFORE ever
    descending into any subdirectory (prevents Windows NTFS directory junction traversal!).
    Returns `(fully_removed, freed_bytes)`. If any file is locked (e.g. Windows
    DLL/PYD handle), `.pending-remove` remains intact so the directory stays
    disabled and will be retried on next cold start.
    """
    if not target.exists() and not _is_link_or_junction(target):
        return True, 0
    if _is_link_or_junction(target):
        raise ValueError(f"拒绝清理符号链接或目录联接: {target}")
    if not target.is_dir():
        return True, 0

    freed = 0
    had_lock_error = False

    def _clean_dir(cur: Path, *, is_root: bool) -> bool:
        nonlocal freed, had_lock_error
        clean = True
        try:
            with os.scandir(cur) as it:
                entries = list(it)
        except OSError:
            had_lock_error = True
            return False

        for entry in entries:
            if is_root and entry.name == PENDING_REMOVE_MARKER:
                continue
            child = Path(entry.path)
            # Check symlink / Windows junction BEFORE ever entering child!
            if _is_link_or_junction(child):
                had_lock_error = True
                clean = False
                continue
            try:
                is_dir = entry.is_dir(follow_symlinks=False)
            except OSError:
                had_lock_error = True
                clean = False
                continue
            if is_dir:
                sub_clean = _clean_dir(child, is_root=False)
                if sub_clean:
                    try:
                        _clear_readonly(child)
                        child.rmdir()
                    except OSError:
                        had_lock_error = True
                        clean = False
                else:
                    clean = False
            else:
                size = 0
                try:
                    size = child.lstat().st_size
                except OSError:
                    pass
                try:
                    _clear_readonly(child)
                    child.unlink()
                    freed += size
                except OSError:
                    had_lock_error = True
                    clean = False
        return clean

    _clean_dir(target, is_root=True)
    if had_lock_error:
        return False, freed

    # Verify nothing remains in target except (optional) .pending-remove.
    try:
        leftovers = [p.name for p in target.iterdir() if p.name != PENDING_REMOVE_MARKER]
    except OSError:
        return False, freed
    if leftovers:
        return False, freed

    marker = target / PENDING_REMOVE_MARKER
    if marker.exists() and not _is_link_or_junction(marker):
        try:
            _clear_readonly(marker)
            marker.unlink()
        except OSError:
            return False, freed
    try:
        _clear_readonly(target)
        target.rmdir()
    except OSError:
        return False, freed
    return True, freed


def _safe_rmtree_temp(path: Path) -> None:
    if not path.exists() or _is_link_or_junction(path):
        return

    def _onexc(_func, p, _exc):
        try:
            os.chmod(p, stat.S_IWRITE | stat.S_IREAD)
            if os.path.isdir(p) and not os.path.islink(p):
                os.rmdir(p)
            else:
                os.unlink(p)
        except OSError:
            pass

    try:
        shutil.rmtree(path, onexc=_onexc)
    except OSError:
        pass


def cleanup_pending_removals(program_root: Path | None = None) -> dict[str, object]:
    """Cold-start cleanup of hardcoded 3-path whitelist under packaged `.jiedu/`.

    NEVER reads or trusts any path stored inside `.pending-remove`.
    Best-effort: logs errors and never raises to block startup.
    """
    result: dict[str, object] = {"cleaned": [], "pending": [], "freed_bytes": 0}
    try:
        pkg = package_root(program_root)
    except (OSError, ValueError) as exc:
        LOGGER.warning("Pending extension cleanup skipped (invalid package root): %s", exc)
        return result
    if pkg is None:
        return result
    try:
        pkg_resolved = no_links(pkg)
    except (OSError, ValueError) as exc:
        LOGGER.warning("Pending extension cleanup skipped (linked package root): %s", exc)
        return result

    for rel_parts in _PENDING_REMOVE_WHITELIST_RELS:
        target = pkg_resolved.joinpath(*rel_parts)
        rel_label = "/".join(rel_parts)
        try:
            if not target.exists() and not _is_link_or_junction(target):
                continue
            resolved_target = no_links(target)
            if pkg_resolved not in resolved_target.parents:
                continue
            marker = resolved_target / PENDING_REMOVE_MARKER
            if _is_link_or_junction(marker) or not marker.is_file():
                continue
            fully_removed, freed = _remove_tree_preserving_pending_marker(resolved_target)
            result["freed_bytes"] = int(result["freed_bytes"]) + freed
            if fully_removed:
                result["cleaned"].append(rel_label)
            else:
                result["pending"].append(rel_label)
        except (OSError, ValueError) as exc:
            LOGGER.warning("Failed to clean pending extension %s: %s", rel_label, exc)
            result["pending"].append(rel_label)
    return result


def has_pending_semantic_removal(program_root: Path | None = None) -> bool:
    """Return True if either semantic runtime or bge-m3 has a pending-remove marker."""
    try:
        pkg = package_root(program_root)
    except (OSError, ValueError):
        return False
    if pkg is None:
        return False
    for rel_parts in (("runtime", "semantic"), ("models", "bge-m3")):
        target = pkg.joinpath(*rel_parts)
        if not _is_link_or_junction(target) and _has_pending_remove(target):
            return True
    return False


def _validate_download_url(url: str, *, allowed_hosts: set[str], test_only: bool) -> str:
    if not isinstance(url, str) or not url or url.strip() != url:
        raise ValueError("下载地址格式无效")
    if any(ord(c) < 33 for c in url) or "\\" in url or _PLACEHOLDER_RE.search(url):
        raise ValueError("下载地址包含非法字符或占位符")
    parsed = urlsplit(url)
    host = (parsed.hostname or "").lower()
    if not host or parsed.username is not None or parsed.password is not None or parsed.fragment:
        raise ValueError("下载地址缺少主机或包含非法凭据/片段")
    if test_only:
        if parsed.scheme == "http":
            if host != "127.0.0.1":
                raise ValueError("测试通道仅允许 http://127.0.0.1")
        elif parsed.scheme != "https":
            raise ValueError("下载地址协议不受支持")
    else:
        if parsed.scheme != "https":
            raise ValueError("生产下载地址必须使用 HTTPS")
        if parsed.port not in {None, 443}:
            raise ValueError("生产下载地址仅允许默认 HTTPS 443 端口")
        if host in _BLOCKED_PROD_HOSTS or host.endswith(_BLOCKED_PROD_SUFFIXES):
            raise ValueError("下载地址指向禁止的本地或保留域名")
        try:
            ip_obj = ipaddress.ip_address(host)
            if not ip_obj.is_global:
                raise ValueError("下载地址指向非公网 IP")
        except ValueError as exc:
            if "非公网" in str(exc):
                raise
    if host not in allowed_hosts:
        raise ValueError(f"下载地址域名不在白名单内: {host}")
    return url


def _validate_zip_member(info: zipfile.ZipInfo) -> tuple[PurePosixPath, bool]:
    if info.flag_bits & 0x1:
        raise ValueError("扩展包压缩文件包含加密条目，拒绝解压")
    raw_name = info.filename
    is_dir = info.is_dir() or (isinstance(raw_name, str) and raw_name.endswith("/"))
    mode = info.external_attr >> 16
    file_type = stat.S_IFMT(mode)
    if file_type != 0:
        if stat.S_ISLNK(mode):
            raise ValueError(f"扩展包压缩文件包含符号链接条目，拒绝解压: {raw_name}")
        if file_type not in {stat.S_IFREG, stat.S_IFDIR}:
            raise ValueError(f"扩展包压缩文件包含非常规特殊文件条目，拒绝解压: {raw_name}")
        if file_type == stat.S_IFDIR and not is_dir:
            raise ValueError(f"扩展包压缩文件目录条目格式异常，拒绝解压: {raw_name}")
    # Reject Windows FILE_ATTRIBUTE_REPARSE_POINT (0x400) in DOS/NTFS low attributes.
    if info.create_system in {0, 10, 11, 14} and (info.external_attr & 0x0400):
        raise ValueError(f"扩展包压缩文件包含 Windows 重解析点/符号链接条目，拒绝解压: {raw_name}")

    if not isinstance(raw_name, str) or not raw_name:
        raise ValueError("扩展包压缩文件包含空路径条目")
    if "\\" in raw_name or ":" in raw_name or raw_name.startswith("/"):
        raise ValueError(f"扩展包压缩文件路径非法: {raw_name}")
    if any(ord(c) < 32 or ord(c) == 0x7F for c in raw_name):
        raise ValueError(f"扩展包压缩文件路径包含控制字符: {raw_name}")

    cleaned = raw_name[:-1] if raw_name.endswith("/") else raw_name
    if not cleaned or cleaned.endswith("/") or "//" in cleaned:
        raise ValueError(f"扩展包压缩文件路径格式非法: {raw_name}")

    segments = cleaned.split("/")
    for seg in segments:
        if not seg or seg in {".", ".."}:
            raise ValueError(f"扩展包压缩文件路径包含越权遍历段: {raw_name}")
        if seg != seg.rstrip(" ."):
            raise ValueError(f"扩展包压缩文件路径段尾含非法点或空格: {raw_name}")
        if any(ch in _FORBIDDEN_WIN_CHARS for ch in seg):
            raise ValueError(f"扩展包压缩文件路径包含 Windows 非法字符: {raw_name}")
        base_name = seg.split(".", 1)[0].rstrip(" ").upper()
        if base_name in _WINDOWS_RESERVED_NAMES:
            raise ValueError(f"扩展包压缩文件路径包含 Windows 保留设备名: {raw_name}")

    rel = PurePosixPath(*segments)
    if rel.is_absolute() or ".." in rel.parts or not rel.parts:
        raise ValueError(f"扩展包压缩文件路径非法: {raw_name}")
    if len(rel.parts) == 1 and rel.parts[0].casefold() in {PENDING_REMOVE_MARKER, INSTALLED_MARKER}:
        raise ValueError(f"扩展包压缩文件禁止伪造保留控制标记: {raw_name}")
    return rel, is_dir


def safe_extract_zip(
    archive_path: Path,
    dest_dir: Path,
    *,
    cancel_event: threading.Event | None = None,
    max_files: int | None = None,
    max_bytes: int | None = None,
) -> int:
    """Safely stream-extract `archive_path` into empty `dest_dir` with bomb & symlink guards."""
    file_limit = MAX_ARCHIVE_FILES if max_files is None else max_files
    byte_limit = MAX_ARCHIVE_UNCOMPRESSED_BYTES if max_bytes is None else max_bytes
    dest_dir.mkdir(parents=True, exist_ok=True)
    dest_resolved = no_links(dest_dir)

    seen_casefold: dict[str, bool] = {}
    file_count = 0
    total_bytes = 0

    with zipfile.ZipFile(archive_path, "r") as zf:
        infos = zf.infolist()
        if len(infos) > file_limit * 2:
            raise ValueError(f"扩展包条目总数超过安全上限（{file_limit * 2}）")
        validated: list[tuple[zipfile.ZipInfo, PurePosixPath, bool]] = []
        for info in infos:
            rel, is_dir = _validate_zip_member(info)
            rel_posix = rel.as_posix()
            cf = rel_posix.casefold()
            if cf in seen_casefold:
                if not (is_dir and seen_casefold[cf]):
                    raise ValueError(f"扩展包压缩文件存在大小写冲突或重复条目: {rel_posix}")
            else:
                # Check file-vs-directory prefix collisions against ancestors.
                cur = rel.parent
                while cur.parts:
                    anc_cf = cur.as_posix().casefold()
                    if anc_cf in seen_casefold and not seen_casefold[anc_cf]:
                        raise ValueError(f"扩展包压缩文件存在文件与目录前缀冲突: {rel_posix}")
                    cur = cur.parent
                seen_casefold[cf] = is_dir
            if not is_dir:
                file_count += 1
                if file_count > file_limit:
                    raise ValueError(f"扩展包文件数量超过安全上限（{file_limit}）")
            validated.append((info, rel, is_dir))

        # Second pass: verify no directory entry collides with a file ancestor/descendant.
        for _info, rel, is_dir in validated:
            cur = rel.parent
            while cur.parts:
                anc_cf = cur.as_posix().casefold()
                if anc_cf in seen_casefold and not seen_casefold[anc_cf]:
                    raise ValueError(f"扩展包压缩文件存在文件与目录前缀冲突: {rel.as_posix()}")
                cur = cur.parent

        for info, rel, is_dir in validated:
            if cancel_event is not None and cancel_event.is_set():
                raise InterruptedError("已暂停或取消扩展包解压")
            out_path = dest_resolved.joinpath(*rel.parts)
            resolved_out = out_path.resolve()
            if dest_resolved not in resolved_out.parents:
                raise ValueError(f"扩展包条目越出目标目录: {rel.as_posix()}")
            if is_dir:
                out_path.mkdir(parents=True, exist_ok=True)
                continue
            out_path.parent.mkdir(parents=True, exist_ok=True)
            with zf.open(info, "r") as src, out_path.open("wb") as dst:
                while True:
                    if cancel_event is not None and cancel_event.is_set():
                        raise InterruptedError("已暂停或取消扩展包解压")
                    chunk = src.read(DOWNLOAD_CHUNK_BYTES)
                    if not chunk:
                        break
                    total_bytes += len(chunk)
                    if total_bytes > byte_limit:
                        raise ValueError(f"扩展包展开总字节超过安全上限（{byte_limit}）")
                    dst.write(chunk)
    return total_bytes


def _tree_has_no_links(root: Path) -> bool:
    if not root.is_dir() or _is_link_or_junction(root):
        return False
    for cur_root, dirs, files in os.walk(root, topdown=True, followlinks=False):
        cur = Path(cur_root)
        for name in dirs + files:
            if _is_link_or_junction(cur / name):
                return False
    return True


def _verify_component_dir(
    component_id: str,
    directory: Path,
    *,
    verify_ocr_hashes: bool = True,
    check_tree_links: bool = True,
) -> None:
    if check_tree_links:
        if not directory.is_dir() or not _tree_has_no_links(directory):
            raise ValueError(f"组件目录无效或包含符号链接: {component_id}")
    else:
        if not directory.is_dir() or _is_link_or_junction(directory):
            raise ValueError(f"组件目录无效或包含符号链接: {component_id}")
    if component_id == "semantic_runtime":
        site_dir = directory / "site-packages"
        if not site_dir.is_dir() or _is_link_or_junction(site_dir):
            raise ValueError("语义运行时缺少 site-packages 目录")
        required = ("numpy", "lancedb", "torch", "sentence_transformers")
        missing = []
        entries_lower: dict[str, Path] | None = None
        for pkg in required:
            pkg_dir = site_dir / pkg
            pkg_file = site_dir / f"{pkg}.py"
            has_pkg = (
                (pkg_dir.is_dir() and not _is_link_or_junction(pkg_dir))
                or (pkg_file.is_file() and not _is_link_or_junction(pkg_file))
            )
            if not has_pkg:
                if entries_lower is None:
                    entries_lower = {p.name.lower(): p for p in site_dir.iterdir()}
                has_pkg = any(
                    name.startswith(f"{pkg}-") and name.endswith(".dist-info") and not _is_link_or_junction(p)
                    for name, p in entries_lower.items()
                )
            if not has_pkg:
                missing.append(pkg)
        if missing:
            raise ValueError(f"语义运行时缺少关键组件元数据: {', '.join(missing)}")
    elif component_id == "bge_m3":
        cfg = directory / "config.json"
        mod = directory / "modules.json"
        w_bin = directory / "pytorch_model.bin"
        w_safe = directory / "model.safetensors"
        has_cfg = cfg.is_file() and not _is_link_or_junction(cfg)
        has_mod = mod.is_file() and not _is_link_or_junction(mod)
        has_weights = (
            (w_bin.is_file() and not _is_link_or_junction(w_bin))
            or (w_safe.is_file() and not _is_link_or_junction(w_safe))
        )
        if not (has_cfg and has_mod and has_weights):
            raise ValueError("bge-m3 语义模型权重文件不完整")
    elif component_id == "ocr_runtime":
        py_exe = ocr_runtime_python(directory)
        if not py_exe.is_file() or _is_link_or_junction(py_exe) or _is_link_or_junction(py_exe.parent):
            raise ValueError("离线 OCR 运行时缺少 Python 可执行文件")
        models_dir = directory / "models"
        if not models_dir.is_dir() or _is_link_or_junction(models_dir):
            raise ValueError("离线 OCR 缺少模型目录")
        for name, expected_hash in MODEL_HASHES.items():
            model_file = models_dir / name
            if not model_file.is_file() or _is_link_or_junction(model_file):
                raise ValueError(f"离线 OCR 缺少模型文件: {name}")
            if verify_ocr_hashes:
                actual = hashlib.sha256(model_file.read_bytes()).hexdigest()
                if actual != expected_hash:
                    raise ValueError(f"离线 OCR 模型校验不通过: {name}")
    else:
        raise ValueError(f"未知扩展组件: {component_id}")


def _quick_component_bytes(component_id: str, directory: Path, marker: dict[str, object] | None = None) -> int:
    """O(1) component byte estimate for status polling (NEVER invokes os.walk)."""
    recorded = (marker or {}).get("bytes")
    if type(recorded) is int and recorded > 0:
        return recorded
    if not directory.is_dir() or _is_link_or_junction(directory):
        return 0
    total = 0
    if component_id == "bge_m3":
        for fname in ("pytorch_model.bin", "model.safetensors", "config.json", "modules.json"):
            p = directory / fname
            if p.is_file() and not _is_link_or_junction(p):
                try:
                    total += p.lstat().st_size
                except OSError:
                    pass
    elif component_id == "ocr_runtime":
        models_dir = directory / "models"
        if models_dir.is_dir() and not _is_link_or_junction(models_dir):
            for fname in MODEL_HASHES:
                p = models_dir / fname
                if p.is_file() and not _is_link_or_junction(p):
                    try:
                        total += p.lstat().st_size
                    except OSError:
                        pass
    return total


def _read_installed_marker(directory: Path) -> dict[str, object] | None:
    marker = directory / INSTALLED_MARKER
    if not marker.is_file() or _is_link_or_junction(marker):
        return None
    try:
        data = json.loads(marker.read_text("utf-8-sig"))
        return data if isinstance(data, dict) else None
    except (OSError, ValueError):
        return None


def _locator_hash_for_target(target: Path) -> str:
    return hashlib.sha256(str(target).lower().encode("utf-8")).hexdigest()


def _legacy_migration_workspace(pkg: Path) -> Path | None:
    control_dir = pkg / "control"
    if _is_link_or_junction(control_dir) or not control_dir.is_dir():
        return None
    marker = control_dir / "control-migrated.json"
    if not marker.is_file() or _is_link_or_junction(marker):
        return None
    try:
        if marker.stat().st_size > 8192:
            return None
        data = json.loads(marker.read_text("utf-8-sig"))
    except (OSError, ValueError):
        return None
    if not isinstance(data, dict) or data.get("format") != "jiedu-control-migrated-v1":
        return None
    raw_ws = data.get("from_workspace")
    if not isinstance(raw_ws, str) or not raw_ws.strip():
        return None
    ws_path = Path(raw_ws)
    if not ws_path.is_absolute() or ".." in ws_path.parts or ws_path == Path(ws_path.anchor):
        return None
    return ws_path


def _hardlink_or_copy_tree(src_root: Path, dst_root: Path) -> tuple[str, int]:
    """Read-only hardlink (fallback streaming copy) from `src_root` into `dst_root`.

    NEVER writes, deletes, renames, or chmods anything inside `src_root`.
    """
    if not src_root.is_dir() or _is_link_or_junction(src_root):
        raise ValueError("旧备份源目录无效或包含符号链接")
    dst_root.mkdir(parents=True, exist_ok=True)
    used_copy = False
    total_bytes = 0

    for cur_root, dirs, files in os.walk(src_root, topdown=True, followlinks=False):
        cur_path = Path(cur_root)
        rel = cur_path.relative_to(src_root)
        out_dir = dst_root / rel if str(rel) != "." else dst_root
        out_dir.mkdir(parents=True, exist_ok=True)

        for dname in dirs:
            if _is_link_or_junction(cur_path / dname):
                raise ValueError(f"旧备份源目录包含符号链接子目录: {dname}")
        for fname in files:
            if str(rel) == "." and fname in {PENDING_REMOVE_MARKER, INSTALLED_MARKER}:
                continue
            src_file = cur_path / fname
            if _is_link_or_junction(src_file):
                raise ValueError(f"旧备份源目录包含符号链接文件: {fname}")
            dst_file = out_dir / fname
            try:
                os.link(src_file, dst_file)
                total_bytes += src_file.lstat().st_size
            except OSError as exc:
                if not _is_hardlink_unsupported_error(exc):
                    raise
                used_copy = True
                with src_file.open("rb") as rfh, dst_file.open("wb") as wfh:
                    while True:
                        chunk = rfh.read(DOWNLOAD_CHUNK_BYTES)
                        if not chunk:
                            break
                        wfh.write(chunk)
                        total_bytes += len(chunk)
    origin = "inherited_copy" if used_copy else "inherited_hardlink"
    return origin, total_bytes


class ExtensionManager:
    """Manages optional Jiedu extensions (`semantic` and `ocr`)."""

    def __init__(
        self,
        program_root: Path | None = None,
        *,
        local_data: Path | None = None,
        mutation_token=None,
        client: httpx.Client | None = None,
    ):
        self._explicit_program = Path(program_root).resolve() if program_root is not None else None
        self._explicit_local_data = Path(local_data).resolve() if local_data is not None else None
        self.mutation_token = mutation_token
        self.client = client

        self._lock = threading.RLock()
        self._stop_event = threading.Event()
        self._cancel_event = threading.Event()
        self._worker: threading.Thread | None = None
        self._adopt_thread: threading.Thread | None = None
        self._active_response: httpx.Response | None = None
        self._active_file_lock: FileLock | None = None
        self._last_progress_save = 0.0
        self._active_uninstall = False
        self._starting_install = False
        self._adopting = False

        # In-memory verified manifest cache for current process session.
        self._manifest_record: dict[str, object] | None = None
        self._manifest_state: str | None = None
        self._manifest_checked_at: str | None = None
        self._manifest_error: str | None = None

    @property
    def program(self) -> Path:
        if self._explicit_program is not None:
            return self._explicit_program
        from .workspace import PROGRAM_ROOT
        return Path(PROGRAM_ROOT).resolve()

    def _local_data_root(self) -> Path:
        if self._explicit_local_data is not None:
            return self._explicit_local_data
        from .workspace import local_path
        return local_path()

    def _storage_dir(self) -> Path:
        return self._local_data_root() / "extensions"

    def _downloads_dir(self) -> Path:
        return self._storage_dir() / "downloads"

    def _state_path(self) -> Path:
        return self._storage_dir() / "state.json"

    def _manifest_cache_path(self) -> Path:
        return self._storage_dir() / "manifest-envelope.json"

    def _lock_path(self) -> Path:
        return self._storage_dir() / "extension.lock"

    def _package_root(self) -> Path | None:
        try:
            return package_root(self.program)
        except (OSError, ValueError):
            return None

    def is_packaged(self) -> bool:
        return self._package_root() is not None

    def _component_target_dir(self, component_id: str) -> Path | None:
        pkg = self._package_root()
        if pkg is None:
            return None
        if component_id == "semantic_runtime":
            return optional_component("semantic", self.program, "runtime/semantic")
        if component_id == "bge_m3":
            models = optional_component("models", self.program, "models")
            return (models / "bge-m3") if models is not None else None
        if component_id == "ocr_runtime":
            return optional_component("ocr", self.program, "runtime/ocr")
        return None

    def _channel_config(self) -> dict[str, object]:
        path = self.program / "knowledge_bridge" / "update-channel.json"
        if not path.is_file():
            return {}
        try:
            data = json.loads(path.read_text("utf-8-sig"))
            return data if isinstance(data, dict) else {}
        except (OSError, ValueError):
            return {}

    def _extensions_manifest_url(self, config: dict[str, object]) -> str | None:
        explicit = config.get("extensions_manifest_url")
        if isinstance(explicit, str) and explicit.strip():
            return explicit.strip()
        manifest_url = config.get("manifest_url")
        if not isinstance(manifest_url, str) or not manifest_url.strip():
            return None
        parsed = urlsplit(manifest_url.strip())
        if not parsed.scheme or not parsed.netloc:
            return None
        base_dir = parsed.path.rsplit("/", 1)[0] if "/" in parsed.path else ""
        derived_path = f"{base_dir}/extensions.json"
        return urlunsplit((parsed.scheme, parsed.netloc, derived_path, "", ""))

    def _allowed_hosts(self, config: dict[str, object], *, extra_url: str | None = None) -> tuple[set[str], bool]:
        test_only = config.get("test_only") is True
        raw_hosts = config.get("asset_hosts")
        hosts: set[str] = set()
        if isinstance(raw_hosts, list):
            for entry in raw_hosts:
                if isinstance(entry, str) and entry.strip():
                    hosts.add(entry.strip().lower())
        if extra_url:
            extra_host = (urlsplit(extra_url).hostname or "").lower()
            if extra_host:
                hosts.add(extra_host)
        if test_only:
            hosts.add("127.0.0.1")
        return hosts, test_only

    def _load_state(self) -> dict[str, object]:
        path = self._state_path()
        if not path.is_file():
            return {"task": None, "adopted_tokens": {}, "suppressed_inherit": {}}
        try:
            data = json.loads(path.read_text("utf-8-sig"))
            if not isinstance(data, dict):
                return {"task": None, "adopted_tokens": {}, "suppressed_inherit": {}}
        except (OSError, ValueError):
            return {"task": None, "adopted_tokens": {}, "suppressed_inherit": {}}
        data.setdefault("task", None)
        if not isinstance(data.get("adopted_tokens"), dict):
            data["adopted_tokens"] = {}
        if not isinstance(data.get("suppressed_inherit"), dict):
            data["suppressed_inherit"] = {}
        return data

    def _save_state(self, state: dict[str, object]) -> None:
        save_json_atomic(self._state_path(), state)

    def _save_task_guarded(self, task: dict[str, object], *, force: bool = False) -> bool:
        now_m = time.monotonic()
        if not force and (now_m - self._last_progress_save) < 0.2:
            return True
        with self._lock:
            state = self._load_state()
            existing = state.get("task")
            if isinstance(existing, dict):
                if existing.get("run_id") and existing.get("run_id") != task.get("run_id"):
                    return False
                if existing.get("state") == "cancelled" and task.get("state") != "cancelled":
                    return False
                if existing.get("state") == "paused" and task.get("state") not in {"paused", "cancelled"}:
                    return False
            state["task"] = dict(task)
            self._save_state(state)
            self._last_progress_save = now_m
            return True

    def _verify_manifest_raw(self, raw: bytes | str) -> dict[str, object]:
        record = verify_signed_envelope(
            self.program,
            raw,
            expected_format=EXTENSIONS_MANIFEST_FORMAT,
            max_bytes=MANIFEST_MAX_BYTES,
        )
        config = self._channel_config()
        allowed_hosts, test_only = self._allowed_hosts(config)

        rec_test_only = record.get("test_only", False)
        if type(rec_test_only) is not bool or rec_test_only != test_only:
            raise ValueError("扩展包清单 test_only 标记与当前通道不匹配")

        rec_channel = record.get("channel")
        if not isinstance(rec_channel, str) or not rec_channel.strip():
            raise ValueError("扩展包清单缺少 channel 字段")
        expected_channel = config.get("channel")
        if isinstance(expected_channel, str) and expected_channel.strip() and rec_channel != expected_channel.strip():
            raise ValueError("扩展包清单 channel 与当前通道不匹配")

        raw_components = record.get("components")
        normalized_components: dict[str, dict[str, object]] = {}
        if isinstance(raw_components, dict):
            items_iter = [(k, v) for k, v in raw_components.items()]
        elif isinstance(raw_components, list):
            items_iter = [(item.get("id") if isinstance(item, dict) else None, item) for item in raw_components]
        else:
            raise ValueError("扩展包清单缺少 components 定义")

        for key_id, item in items_iter:
            if not isinstance(item, dict):
                raise ValueError("扩展包组件元数据格式无效")
            comp_id = item.get("id", key_id)
            if not isinstance(comp_id, str) or comp_id not in COMPONENT_IDS:
                raise ValueError(f"扩展包清单包含未知组件: {comp_id}")
            if comp_id in normalized_components:
                raise ValueError(f"扩展包清单包含重复组件: {comp_id}")
            if isinstance(key_id, str) and key_id != comp_id:
                raise ValueError(f"扩展包组件 ID 不一致: {key_id} vs {comp_id}")

            version = item.get("version")
            if not isinstance(version, str) or not version.strip() or len(version) > 64 or any(ord(c) < 32 for c in version):
                raise ValueError(f"扩展包组件版本无效: {comp_id}")
            url = item.get("url")
            _validate_download_url(url, allowed_hosts=allowed_hosts, test_only=test_only)
            sha256 = item.get("sha256")
            if not isinstance(sha256, str) or not _SHA256_RE.fullmatch(sha256):
                raise ValueError(f"扩展包组件 SHA256 无效: {comp_id}")
            dl_bytes = item.get("download_bytes")
            inst_bytes = item.get("install_bytes")
            if type(dl_bytes) is not int or not (0 < dl_bytes <= MAX_COMPONENT_DOWNLOAD_BYTES):
                raise ValueError(f"扩展包组件下载体积无效: {comp_id}")
            if type(inst_bytes) is not int or not (0 < inst_bytes <= MAX_COMPONENT_INSTALL_BYTES):
                raise ValueError(f"扩展包组件安装体积无效: {comp_id}")

            normalized_components[comp_id] = {
                "id": comp_id,
                "version": version.strip(),
                "url": url,
                "sha256": sha256,
                "download_bytes": dl_bytes,
                "install_bytes": inst_bytes,
            }

        if not normalized_components:
            raise ValueError("扩展包清单未包含任何有效组件")
        return {**record, "components": normalized_components}

    def _load_cached_manifest(self) -> dict[str, object] | None:
        cache_path = self._manifest_cache_path()
        if not cache_path.is_file() or _is_link_or_junction(cache_path):
            return None
        try:
            if cache_path.stat().st_size > MANIFEST_MAX_BYTES:
                return None
            raw = cache_path.read_bytes()
            return self._verify_manifest_raw(raw)
        except (OSError, ValueError):
            return None

    def _proxy_for_url(self, url: str, *, network_mode: str) -> str | None:
        if network_mode != "system_proxy":
            return None
        parsed = urlsplit(url)
        host = parsed.hostname or ""
        if not host or proxy_bypass(host):
            return None
        proxies = getproxies()
        scheme_proxy = str(proxies.get(parsed.scheme) or "").strip()
        all_proxy = str(proxies.get("all") or "").strip()
        proxy_str = scheme_proxy or all_proxy
        if not proxy_str:
            return None
        if any(ord(c) < 32 or ord(c) == 0x7F for c in proxy_str):
            raise ValueError(
                "当前系统代理地址包含非法控制字符，请切换为直连模式（direct）或在系统代理中修正 HTTP/HTTPS 代理"
            )
        if "://" not in proxy_str:
            raise ValueError(
                "当前系统代理地址缺少 http:// 或 https:// 协议前缀，请切换为直连模式（direct）或在系统代理中修正 HTTP/HTTPS 代理"
            )
        proxy_parsed = urlsplit(proxy_str)
        proxy_scheme = (proxy_parsed.scheme or "").lower()
        if proxy_scheme not in {"http", "https"}:
            shown = proxy_scheme or "未知协议"
            raise ValueError(
                f"当前系统代理协议（{shown}）暂不支持，请切换为直连模式（direct）或在系统代理中改用 HTTP/HTTPS 代理"
            )
        if not proxy_parsed.hostname:
            raise ValueError(
                "当前系统代理地址格式无效（缺少主机名），请切换为直连模式（direct）或在系统代理中修正 HTTP/HTTPS 代理"
            )
        try:
            _ = proxy_parsed.port
        except ValueError:
            raise ValueError(
                "当前系统代理地址格式无效（端口非法），请切换为直连模式（direct）或在系统代理中修正 HTTP/HTTPS 代理"
            ) from None
        return proxy_str

    def _resolve_pinned_request(
        self,
        url: str,
        *,
        network_mode: str,
        test_only: bool,
    ) -> tuple[str, dict[str, str], dict[str, object], str | None]:
        parsed = urlsplit(url)
        host = (parsed.hostname or "").lower()
        port = parsed.port or (443 if parsed.scheme == "https" else 80)
        proxy_url = self._proxy_for_url(url, network_mode=network_mode)
        if test_only or proxy_url is not None or self.client is not None:
            return url, {}, {}, proxy_url

        infos = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
        if not infos:
            raise OSError(f"无法解析主机地址: {host}")
        addresses = [ipaddress.ip_address(item[4][0]) for item in infos]
        if any(not addr.is_global for addr in addresses):
            raise ValueError(f"安全拦截：目标域名解析到非公网地址 ({host})")
        # Prefer IPv4 on Windows dual-stack hosts to avoid broken AAAA blackholes.
        chosen = next((addr for addr in addresses if addr.version == 4), addresses[0])
        ip_host = f"[{chosen}]" if chosen.version == 6 else str(chosen)
        authority = f"{ip_host}:{port}" if parsed.port else ip_host
        pinned_url = urlunsplit((parsed.scheme, authority, parsed.path, parsed.query, ""))
        # Connection: close prevents httpcore from pooling TLS connections across
        # distinct redirect hostnames that happen to share a CDN IP.
        headers = {"Host": parsed.netloc, "Connection": "close"}
        extensions = {"sni_hostname": host} if parsed.scheme == "https" else {}
        return pinned_url, headers, extensions, None

    def _make_client(self, *, proxy_url: str | None = None) -> tuple[httpx.Client, bool]:
        if self.client is not None:
            return self.client, False
        try:
            return httpx.Client(
                timeout=httpx.Timeout(30.0, connect=10.0),
                follow_redirects=False,
                trust_env=False,
                proxy=proxy_url,
            ), True
        except ImportError as exc:
            raise ValueError(
                "当前系统代理缺少可选网络依赖（如 SOCKS 代理支持），请切换为直连模式（direct）或改用 HTTP/HTTPS 代理"
            ) from exc
        except httpx.InvalidURL as exc:
            raise ValueError(
                "当前系统代理地址格式无效，请切换为直连模式（direct）或在系统代理中修正 HTTP/HTTPS 代理"
            ) from exc

    def _http_get_bytes(
        self,
        url: str,
        *,
        limit: int,
        allowed_hosts: set[str],
        test_only: bool,
        network_mode: str = "system_proxy",
    ) -> bytes:
        current_url = _validate_download_url(url, allowed_hosts=allowed_hosts, test_only=test_only)
        with _suppress_http_logs():
            for _hop in range(MAX_REDIRECT_HOPS + 1):
                req_url, extra_headers, extensions, proxy_url = self._resolve_pinned_request(
                    current_url, network_mode=network_mode, test_only=test_only
                )
                client, owns_client = self._make_client(proxy_url=proxy_url)
                try:
                    with client.stream(
                        "GET", req_url, headers=extra_headers, extensions=extensions
                    ) as response:
                        if response.status_code in {301, 302, 303, 307, 308}:
                            location = response.headers.get("location")
                            if not location:
                                raise DownloadHTTPError(response.status_code)
                            current_url = _validate_download_url(
                                urljoin(current_url, location),
                                allowed_hosts=allowed_hosts,
                                test_only=test_only,
                            )
                            continue
                        if response.status_code != 200:
                            raise DownloadHTTPError(response.status_code)
                        body = bytearray()
                        for chunk in response.iter_bytes(DOWNLOAD_CHUNK_BYTES):
                            if len(body) + len(chunk) > limit:
                                raise ValueError("扩展包清单超过大小限制")
                            body.extend(chunk)
                        return bytes(body)
                finally:
                    if owns_client:
                        client.close()
        raise ValueError("重定向次数过多")

    def refresh_manifest(self, *, network_mode: str = "system_proxy") -> dict[str, object]:
        if network_mode not in {"system_proxy", "direct"}:
            raise ExtensionBadRequestError("network_mode 必须为 system_proxy 或 direct")
        config = self._channel_config()
        manifest_url = self._extensions_manifest_url(config)
        checked_at = _now_iso()

        if not manifest_url:
            cached = self._load_cached_manifest()
            with self._lock:
                self._manifest_checked_at = checked_at
                if cached is not None:
                    self._manifest_record = cached
                    self._manifest_state = "cached"
                    self._manifest_error = "未配置扩展包清单地址，已使用本地缓存清单"
                else:
                    self._manifest_record = None
                    self._manifest_state = "unavailable"
                    self._manifest_error = "未配置扩展包清单地址"
            return self.status()

        allowed_hosts, test_only = self._allowed_hosts(config, extra_url=manifest_url)
        try:
            raw = self._http_get_bytes(
                manifest_url,
                limit=MANIFEST_MAX_BYTES,
                allowed_hosts=allowed_hosts,
                test_only=test_only,
                network_mode=network_mode,
            )
            record = self._verify_manifest_raw(raw)
            envelope_obj = json.loads(raw.decode("utf-8"))
            save_json_atomic(self._manifest_cache_path(), envelope_obj)
            with self._lock:
                self._manifest_record = record
                self._manifest_state = "verified"
                self._manifest_checked_at = checked_at
                self._manifest_error = None
        except DownloadHTTPError as exc:
            cached = self._load_cached_manifest()
            with self._lock:
                self._manifest_checked_at = checked_at
                if exc.status == 404:
                    self._manifest_record = None
                    self._manifest_state = "unpublished"
                    self._manifest_error = "当前发布通道尚未发布可选扩展包清单"
                elif cached is not None:
                    self._manifest_record = cached
                    self._manifest_state = "cached"
                    self._manifest_error = download_error(exc)
                else:
                    self._manifest_record = None
                    self._manifest_state = "unavailable"
                    self._manifest_error = download_error(exc)
        except (ValueError, ImportError, httpx.InvalidURL) as exc:
            cached = self._load_cached_manifest()
            if isinstance(exc, ValueError):
                err_text = str(exc)
            elif isinstance(exc, ImportError):
                err_text = (
                    "当前系统代理缺少可选网络依赖（如 SOCKS 代理支持），请切换为直连模式（direct）或改用 HTTP/HTTPS 代理"
                )
            else:
                err_text = "当前系统代理地址格式无效，请切换为直连模式（direct）或在系统代理中修正 HTTP/HTTPS 代理"
            with self._lock:
                self._manifest_checked_at = checked_at
                if cached is not None:
                    self._manifest_record = cached
                    self._manifest_state = "cached"
                    self._manifest_error = (
                        f"{err_text}（已回退本地缓存清单）"
                        if "代理" in err_text
                        else f"在线清单校验失败，已回退本地缓存清单：{err_text}"
                    )
                else:
                    self._manifest_record = None
                    self._manifest_state = "unavailable"
                    self._manifest_error = (
                        err_text
                        if "代理" in err_text
                        else f"扩展包清单校验失败或已过期：{err_text}"
                    )
        except (httpx.HTTPError, OSError) as exc:
            cached = self._load_cached_manifest()
            with self._lock:
                self._manifest_checked_at = checked_at
                if cached is not None:
                    self._manifest_record = cached
                    self._manifest_state = "cached"
                    self._manifest_error = download_error(exc)
                else:
                    self._manifest_record = None
                    self._manifest_state = "unavailable"
                    self._manifest_error = download_error(exc)
        return self.status()

    def _effective_manifest(self) -> tuple[dict[str, object] | None, str, str | None, str | None]:
        with self._lock:
            if self._manifest_record is not None and self._manifest_state is not None:
                # Re-check expiry on in-memory record.
                try:
                    exp = datetime.fromisoformat(str(self._manifest_record["expires_at"]).replace("Z", "+00:00"))
                    if exp.tzinfo is not None and exp > datetime.now(timezone.utc):
                        return (
                            self._manifest_record,
                            self._manifest_state,
                            self._manifest_checked_at,
                            self._manifest_error,
                        )
                except (KeyError, ValueError):
                    pass
                self._manifest_record = None
                self._manifest_state = "unavailable"
                self._manifest_error = "扩展包清单已过期，请刷新"
            if self._manifest_state in {"unpublished", "unavailable"} and self._manifest_checked_at is not None:
                return None, self._manifest_state, self._manifest_checked_at, self._manifest_error

        cached = self._load_cached_manifest()
        if cached is not None:
            with self._lock:
                self._manifest_record = cached
                self._manifest_state = "cached"
                return cached, "cached", self._manifest_checked_at, self._manifest_error
        return None, self._manifest_state or "unavailable", self._manifest_checked_at, self._manifest_error

    def _detect_component_state(self, component_id: str) -> dict[str, object]:
        pkg = self._package_root()
        if pkg is None:
            return self._detect_unpackaged_component(component_id)

        target = self._component_target_dir(component_id)
        if target is None:
            return {"id": component_id, "state": "not_installed", "origin": None, "bytes": 0, "version": None}

        if _is_link_or_junction(target):
            return {"id": component_id, "state": "not_installed", "origin": None, "bytes": 0, "version": None}

        if _has_pending_remove(target):
            marker = _read_installed_marker(target)
            return {
                "id": component_id,
                "state": "pending_remove",
                "origin": None,
                "bytes": _quick_component_bytes(component_id, target, marker),
                "version": None,
            }

        if target.is_dir():
            try:
                _verify_component_dir(component_id, target, verify_ocr_hashes=False, check_tree_links=False)
                marker = _read_installed_marker(target)
                origin = (marker or {}).get("origin")
                if origin not in {"downloaded", "inherited_hardlink", "inherited_copy", "bundled"}:
                    origin = "bundled"
                comp_bytes = _quick_component_bytes(component_id, target, marker)
                comp_ver = (marker or {}).get("version")
                return {
                    "id": component_id,
                    "state": "installed",
                    "origin": origin,
                    "bytes": comp_bytes,
                    "version": comp_ver if isinstance(comp_ver, str) else None,
                }
            except ValueError:
                pass

        # Fallback: detect legacy bundled locations inside program/resources if present.
        if component_id == "bge_m3":
            legacy_dir = self.program / "resources" / "models" / "bge-m3"
            if legacy_dir.is_dir() and not _is_link_or_junction(legacy_dir) and not _has_pending_remove(legacy_dir):
                try:
                    _verify_component_dir("bge_m3", legacy_dir, verify_ocr_hashes=False, check_tree_links=False)
                    return {
                        "id": component_id,
                        "state": "installed",
                        "origin": "bundled",
                        "bytes": _quick_component_bytes("bge_m3", legacy_dir),
                        "version": None,
                    }
                except ValueError:
                    pass
        elif component_id == "ocr_runtime":
            legacy_dir = self.program / "resources" / "ocr"
            if legacy_dir.is_dir() and not _is_link_or_junction(legacy_dir) and not _has_pending_remove(legacy_dir):
                try:
                    _verify_component_dir("ocr_runtime", legacy_dir, verify_ocr_hashes=False, check_tree_links=False)
                    return {
                        "id": component_id,
                        "state": "installed",
                        "origin": "bundled",
                        "bytes": _quick_component_bytes("ocr_runtime", legacy_dir),
                        "version": None,
                    }
                except ValueError:
                    pass

        return {"id": component_id, "state": "not_installed", "origin": None, "bytes": 0, "version": None}

    def _detect_unpackaged_component(self, component_id: str) -> dict[str, object]:
        if component_id == "semantic_runtime":
            if semantic_runtime_available(self.program, auto_mount=False):
                return {"id": component_id, "state": "installed", "origin": "bundled", "bytes": 0, "version": None}
            return {"id": component_id, "state": "not_installed", "origin": None, "bytes": 0, "version": None}
        if component_id == "bge_m3":
            from . import core
            bundled = core.bundled_model_path()
            if bundled is not None and bundled.is_dir():
                return {"id": component_id, "state": "installed", "origin": "bundled", "bytes": _quick_component_bytes("bge_m3", bundled), "version": None}
            return {"id": component_id, "state": "not_installed", "origin": None, "bytes": 0, "version": None}
        if component_id == "ocr_runtime":
            from . import local_ocr
            st = local_ocr.runtime_status()
            if st.get("ready"):
                return {"id": component_id, "state": "installed", "origin": "bundled", "bytes": _quick_component_bytes("ocr_runtime", local_ocr.runtime_root()), "version": None}
            return {"id": component_id, "state": "not_installed", "origin": None, "bytes": 0, "version": None}
        return {"id": component_id, "state": "not_installed", "origin": None, "bytes": 0, "version": None}

    def is_busy(self) -> tuple[bool, str | None]:
        with self._lock:
            if self._active_uninstall:
                return True, "正在卸载可选扩展包"
            if self._starting_install or (self._worker is not None and self._worker.is_alive()):
                return True, "正在下载或安装可选扩展包"
            if self._adopting or (self._adopt_thread is not None and self._adopt_thread.is_alive()):
                return True, "正在继承旧版本可选扩展包"
        return False, None

    def _reconcile_task(self) -> dict[str, object] | None:
        with self._lock:
            state = self._load_state()
            task = state.get("task")
            if not isinstance(task, dict):
                return None
            worker_alive = self._worker is not None and self._worker.is_alive()
            if not worker_alive and task.get("state") in {"downloading", "retrying", "verifying", "extracting", "activating"}:
                task = {
                    **task,
                    "state": "paused",
                    "message": "扩展包安装已中断，可继续断点续传",
                }
                state["task"] = task
                try:
                    self._save_state(state)
                except OSError:
                    pass
            return dict(task)

    def _free_bytes(self) -> int:
        pkg = self._package_root()
        probe = pkg if pkg is not None and pkg.exists() else self.program
        try:
            return int(shutil.disk_usage(probe).free)
        except OSError:
            return 0

    def status(self) -> dict[str, object]:
        packaged = self.is_packaged()
        manifest, manifest_state, checked_at, manifest_error = self._effective_manifest()
        manifest_components: dict[str, dict[str, object]] = (
            manifest.get("components", {}) if isinstance(manifest, dict) else {}
        )
        task = self._reconcile_task()
        extensions_list: list[dict[str, object]] = []

        for ext_id in EXTENSION_IDS:
            spec = EXTENSION_SPECS[ext_id]
            comp_ids = tuple(spec["components"])
            comp_items: list[dict[str, object]] = []
            installed_bytes = 0
            total_dl_bytes = 0
            remaining_dl_bytes = 0
            total_install_bytes = 0
            versions: list[str] = []

            for cid in comp_ids:
                detected = self._detect_component_state(cid)
                mcomp = manifest_components.get(cid)
                m_dl = int(mcomp["download_bytes"]) if isinstance(mcomp, dict) else 0
                m_inst = int(mcomp["install_bytes"]) if isinstance(mcomp, dict) else 0
                total_dl_bytes += m_dl
                total_install_bytes += m_inst

                c_state = str(detected["state"])
                if c_state == "installed":
                    installed_bytes += int(detected["bytes"])
                else:
                    remaining_dl_bytes += m_dl

                if isinstance(task, dict) and task.get("extension_id") == ext_id and task.get("component_id") == cid:
                    t_state = task.get("state")
                    if t_state in {"downloading", "retrying", "verifying", "extracting", "activating"}:
                        c_state = "installing"
                    elif t_state == "paused" and c_state != "installed":
                        c_state = "paused"
                    elif t_state == "failed" and c_state != "installed":
                        c_state = "failed"

                ver = detected.get("version") or (mcomp.get("version") if isinstance(mcomp, dict) else None)
                if isinstance(ver, str) and ver:
                    versions.append(ver)

                comp_items.append({
                    "id": cid,
                    "state": c_state,
                    "origin": detected.get("origin"),
                    "bytes": int(detected["bytes"]),
                })

            c_states = [item["state"] for item in comp_items]
            has_pending = any(s == "pending_remove" for s in c_states)
            all_installed = all(s == "installed" for s in c_states)
            any_installed = any(s == "installed" for s in c_states)
            task_matches = isinstance(task, dict) and task.get("extension_id") == ext_id
            t_state = str(task.get("state")) if task_matches else ""

            if has_pending:
                ext_state = "pending_remove"
                ready = False
                restart_required = True
                message = "已停用并标记卸载，下次重启界渡后自动释放磁盘空间"
            elif task_matches and t_state in {"downloading", "retrying", "verifying", "extracting", "activating"}:
                ext_state = "installing"
                ready = False
                restart_required = False
                message = str(task.get("message") or "正在安装扩展包")
            elif all_installed:
                ext_state = "installed"
                if ext_id == "semantic":
                    ready = bool(semantic_runtime_available(self.program, auto_mount=True))
                else:
                    ready = True
                restart_required = not ready
                message = "已就绪" if ready else "文件已就绪，重启界渡后生效"
            elif task_matches and t_state == "paused":
                ext_state = "paused"
                ready = False
                restart_required = False
                message = str(task.get("message") or "下载已暂停，可继续断点续传")
            elif task_matches and t_state == "failed":
                ext_state = "failed"
                ready = False
                restart_required = False
                message = str(task.get("error") or task.get("message") or "安装未完成，请重试")
            elif any_installed:
                ext_state = "partial"
                ready = False
                restart_required = False
                inherited_bge = any(
                    item["id"] == "bge_m3" and item["state"] == "installed"
                    and item["origin"] in {"inherited_hardlink", "inherited_copy"}
                    for item in comp_items
                )
                if ext_id == "semantic" and inherited_bge:
                    message = "已自动从旧版继承语义模型权重，仅需下载运行时组件"
                else:
                    message = "部分组件已安装，点击安装可补齐剩余组件"
            else:
                ext_state = "not_installed"
                ready = False
                restart_required = False
                message = "未安装"

            extensions_list.append({
                "id": ext_id,
                "name": str(spec["name"]),
                "description": str(spec["description"]),
                "state": ext_state,
                "ready": ready,
                "restart_required": restart_required,
                "installed_bytes": installed_bytes,
                "download_bytes": total_dl_bytes,
                "remaining_download_bytes": max(0, remaining_dl_bytes),
                "install_bytes": total_install_bytes,
                "version": versions[0] if versions else (str(manifest.get("version")) if isinstance(manifest, dict) and manifest.get("version") else None),
                "components": comp_items,
                "message": message,
            })

        return {
            "packaged": packaged,
            "manifest_state": manifest_state,
            "manifest_checked_at": checked_at,
            "manifest_error": manifest_error,
            "free_bytes": self._free_bytes(),
            "extensions": extensions_list,
            "task": task,
        }

    def _validate_ext_id(self, ext_id: str) -> str:
        if ext_id not in EXTENSION_SPECS:
            raise ExtensionNotFoundError(f"未知扩展包: {ext_id}")
        return ext_id

    def _clear_suppressed_inherit(self, ext_id: str) -> None:
        comp_ids = tuple(EXTENSION_SPECS[ext_id]["components"])
        with self._lock:
            state = self._load_state()
            suppressed = state.get("suppressed_inherit")
            if isinstance(suppressed, dict):
                changed = False
                for cid in comp_ids:
                    if suppressed.pop(cid, None) is not None:
                        changed = True
                if changed:
                    self._save_state(state)

    def start_install(
        self,
        ext_id: str,
        *,
        network_mode: str = "system_proxy",
        restart_failed: bool = False,
    ) -> dict[str, object]:
        self._validate_ext_id(ext_id)
        if network_mode not in {"system_proxy", "direct"}:
            raise ExtensionBadRequestError("network_mode 必须为 system_proxy 或 direct")
        if not self.is_packaged():
            raise ExtensionConflictError("当前为非打包开发运行模式，不支持通过扩展管理器安装扩展包")

        # If background adoption just started at cold boot, give it a brief moment to finish cleanly.
        adopt_wait = None
        with self._lock:
            if self._adopt_thread is not None and self._adopt_thread.is_alive():
                adopt_wait = self._adopt_thread
        if adopt_wait is not None and adopt_wait is not threading.current_thread():
            adopt_wait.join(timeout=2.0)

        # Acquire in-process guard + cross-process FileLock BEFORE mutating any disk/state files!
        with self._lock:
            busy, reason = self.is_busy()
            if busy:
                raise ExtensionConflictError(reason or "已有扩展包任务正在执行，请等待完成后重试")
            self._starting_install = True

        file_lock: FileLock | None = None
        handed_off_lock = False
        try:
            self._storage_dir().mkdir(parents=True, exist_ok=True)
            file_lock = FileLock(str(self._lock_path()), thread_local=False)
            try:
                file_lock.acquire(timeout=0)
            except Timeout:
                raise ExtensionConflictError("另一进程正在安装或卸载扩展包，请稍后重试") from None

            comp_ids = tuple(EXTENSION_SPECS[ext_id]["components"])
            # Opportunistically inherit legacy bge_m3/ocr_runtime under the held extension.lock,
            # allowing re-inheritance for this explicitly requested ext_id.
            self.adopt_legacy_extensions(
                wait_applying=False,
                hold_lock=False,
                ignore_suppressed_for=set(comp_ids),
            )

            pending_components: list[str] = []
            for cid in comp_ids:
                det = self._detect_component_state(cid)
                if det["state"] == "pending_remove":
                    target = self._component_target_dir(cid)
                    if target is not None and target.exists():
                        cleaned, _ = _remove_tree_preserving_pending_marker(target)
                        if not cleaned:
                            raise ExtensionConflictError("请先重启界渡释放旧扩展占用后再重新安装")
                    pending_components.append(cid)
                elif det["state"] != "installed":
                    pending_components.append(cid)

            if not pending_components:
                self._clear_suppressed_inherit(ext_id)
                if ext_id == "semantic":
                    self._activate_semantic_runtime()
                return self.status()

            manifest, manifest_state, _checked, _err = self._effective_manifest()
            if manifest is None:
                self.refresh_manifest(network_mode=network_mode)
                manifest, manifest_state, _checked, _err = self._effective_manifest()
            if manifest is None:
                if manifest_state == "unpublished":
                    raise ExtensionConflictError("当前发布通道尚未发布可选扩展包，请稍后再试")
                raise ExtensionConflictError("无法获取已验签的扩展包清单，请检查网络或稍后刷新重试")

            manifest_components: dict[str, dict[str, object]] = manifest["components"]
            plan: list[dict[str, object]] = []
            remaining_dl_total = 0
            install_total = 0
            for cid in pending_components:
                spec = manifest_components.get(cid)
                if not isinstance(spec, dict):
                    raise ExtensionConflictError(f"当前扩展包清单缺少组件 {cid}")
                part_path = self._downloads_dir() / f"{cid}-{str(spec['sha256'])[:12]}.zip.part"
                existing_bytes = 0 if restart_failed else (part_path.stat().st_size if part_path.is_file() else 0)
                if existing_bytes > int(spec["download_bytes"]):
                    existing_bytes = 0
                remaining_dl_total += max(0, int(spec["download_bytes"]) - existing_bytes)
                install_total += int(spec["install_bytes"])
                plan.append(spec)

            # Dual-volume disk space check: target pkg volume + downloads volume.
            pkg = self._package_root()
            dl_dir = self._downloads_dir()
            dl_dir.mkdir(parents=True, exist_ok=True)
            same_vol = pkg is not None and _same_volume(pkg, dl_dir)
            if same_vol:
                required_space = remaining_dl_total + install_total + DISK_HEADROOM_BYTES
                free_space = self._free_bytes()
                if free_space < required_space:
                    raise ExtensionConflictError(
                        f"磁盘可用空间不足（需要约 {required_space // (1024 * 1024)} MiB，当前可用 {free_space // (1024 * 1024)} MiB）"
                    )
            else:
                req_target = install_total + DISK_HEADROOM_BYTES
                free_target = self._free_bytes()
                if free_target < req_target:
                    raise ExtensionConflictError(
                        f"安装目录磁盘可用空间不足（需要约 {req_target // (1024 * 1024)} MiB，当前可用 {free_target // (1024 * 1024)} MiB）"
                    )
                req_dl = remaining_dl_total + 64 * 1024 * 1024
                free_dl = int(shutil.disk_usage(dl_dir).free)
                if free_dl < req_dl:
                    raise ExtensionConflictError(
                        f"下载缓存目录磁盘可用空间不足（需要约 {req_dl // (1024 * 1024)} MiB，当前可用 {free_dl // (1024 * 1024)} MiB）"
                    )

            # Only mutate .part / suppressed_inherit AFTER all validations pass under lock.
            if restart_failed:
                for spec in plan:
                    pp = self._downloads_dir() / f"{spec['id']}-{str(spec['sha256'])[:12]}.zip.part"
                    try:
                        pp.unlink(missing_ok=True)
                    except OSError:
                        pass
            self._clear_suppressed_inherit(ext_id)

            run_id = uuid.uuid4().hex
            first_spec = plan[0]
            initial_task = {
                "run_id": run_id,
                "extension_id": ext_id,
                "component_id": str(first_spec["id"]),
                "state": "downloading",
                "received": 0,
                "total": int(first_spec["download_bytes"]),
                "percent": 0.0,
                "network_mode": network_mode,
                "message": f"正在准备下载 {first_spec['id']}",
                "error": None,
            }

            with self._lock:
                self._cancel_event = threading.Event()
                self._active_file_lock = file_lock
                state = self._load_state()
                state["task"] = initial_task
                self._save_state(state)
                self._last_progress_save = time.monotonic()

                worker = threading.Thread(
                    target=self._run_install_worker,
                    args=(run_id, ext_id, plan, network_mode, self._cancel_event, file_lock),
                    daemon=True,
                    name=f"extension-download-{run_id[:8]}",
                )
                self._worker = worker
                worker.start()
                handed_off_lock = True
        finally:
            with self._lock:
                self._starting_install = False
            if not handed_off_lock and file_lock is not None:
                with self._lock:
                    if self._active_file_lock is file_lock:
                        self._active_file_lock = None
                try:
                    if file_lock.is_locked:
                        file_lock.release()
                except OSError:
                    pass

        return self.status()

    def _run_install_worker(
        self,
        run_id: str,
        ext_id: str,
        plan: list[dict[str, object]],
        network_mode: str,
        cancel_event: threading.Event,
        file_lock: FileLock,
    ) -> None:
        config = self._channel_config()
        allowed_hosts, test_only = self._allowed_hosts(config)
        current_comp = str(plan[0]["id"])
        current_total = int(plan[0]["download_bytes"])
        current_received = 0
        try:
            for spec in plan:
                if cancel_event.is_set() or self._stop_event.is_set():
                    raise InterruptedError("已暂停或取消扩展包安装")
                comp_id = str(spec["id"])
                current_comp = comp_id
                current_total = int(spec["download_bytes"])
                current_received = 0

                part_path = self._download_component(
                    run_id=run_id,
                    ext_id=ext_id,
                    spec=spec,
                    network_mode=network_mode,
                    allowed_hosts=allowed_hosts,
                    test_only=test_only,
                    cancel_event=cancel_event,
                )
                current_received = current_total

                # Verify SHA256
                self._save_task_guarded(
                    {
                        "run_id": run_id,
                        "extension_id": ext_id,
                        "component_id": comp_id,
                        "state": "verifying",
                        "received": current_total,
                        "total": current_total,
                        "percent": 100.0,
                        "network_mode": network_mode,
                        "message": f"正在校验 {comp_id} 完整性（SHA256）",
                        "error": None,
                    },
                    force=True,
                )
                actual_sha = cancellable_digest(part_path, cancel_event)
                if actual_sha != str(spec["sha256"]):
                    try:
                        part_path.unlink()
                    except OSError:
                        pass
                    raise ValueError(f"组件 {comp_id} SHA256 校验不通过，已清理损坏的下载文件")

                # Extract & promote atomically
                self._save_task_guarded(
                    {
                        "run_id": run_id,
                        "extension_id": ext_id,
                        "component_id": comp_id,
                        "state": "extracting",
                        "received": current_total,
                        "total": current_total,
                        "percent": 100.0,
                        "network_mode": network_mode,
                        "message": f"正在安全解压并校验 {comp_id}",
                        "error": None,
                    },
                    force=True,
                )
                self._extract_and_promote_component(
                    component_id=comp_id,
                    archive_path=part_path,
                    spec=spec,
                    cancel_event=cancel_event,
                )
                try:
                    part_path.unlink()
                except OSError:
                    pass

            # Activate (check cancellation immediately before activating & completing!)
            if cancel_event.is_set() or self._stop_event.is_set():
                raise InterruptedError("已暂停或取消扩展包安装")
            self._save_task_guarded(
                {
                    "run_id": run_id,
                    "extension_id": ext_id,
                    "component_id": current_comp,
                    "state": "activating",
                    "received": current_total,
                    "total": current_total,
                    "percent": 100.0,
                    "network_mode": network_mode,
                    "message": "正在激活扩展包",
                    "error": None,
                },
                force=True,
            )
            if ext_id == "semantic":
                self._activate_semantic_runtime()

            if cancel_event.is_set() or self._stop_event.is_set():
                raise InterruptedError("已暂停或取消扩展包安装")
            self._save_task_guarded(
                {
                    "run_id": run_id,
                    "extension_id": ext_id,
                    "component_id": current_comp,
                    "state": "completed",
                    "received": current_total,
                    "total": current_total,
                    "percent": 100.0,
                    "network_mode": network_mode,
                    "message": "扩展包安装完成并已启用",
                    "error": None,
                },
                force=True,
            )
        except InterruptedError:
            with self._lock:
                st = self._load_state()
                existing = st.get("task")
                if isinstance(existing, dict) and existing.get("run_id") == run_id and existing.get("state") == "cancelled":
                    return
            part_size = current_received
            for spec in plan:
                if str(spec["id"]) == current_comp:
                    pp = self._downloads_dir() / f"{current_comp}-{str(spec['sha256'])[:12]}.zip.part"
                    if pp.is_file():
                        part_size = min(current_total, pp.stat().st_size)
                    break
            pct = round((part_size / current_total) * 100.0, 2) if current_total > 0 else 0.0
            self._save_task_guarded(
                {
                    "run_id": run_id,
                    "extension_id": ext_id,
                    "component_id": current_comp,
                    "state": "paused",
                    "received": part_size,
                    "total": current_total,
                    "percent": pct,
                    "network_mode": network_mode,
                    "message": "已暂停，已下载部分已保留",
                    "error": None,
                },
                force=True,
            )
        except Exception as exc:
            if isinstance(exc, (ExtensionError, ValueError)):
                err_msg = str(exc)
            elif isinstance(exc, ImportError):
                err_msg = "当前系统代理缺少可选网络依赖（如 SOCKS 代理支持），请切换为直连模式（direct）或改用 HTTP/HTTPS 代理"
            else:
                err_msg = download_error(exc)
            part_size = current_received
            for spec in plan:
                if str(spec["id"]) == current_comp:
                    pp = self._downloads_dir() / f"{current_comp}-{str(spec['sha256'])[:12]}.zip.part"
                    if pp.is_file():
                        part_size = min(current_total, pp.stat().st_size)
                    break
            self._save_task_guarded(
                {
                    "run_id": run_id,
                    "extension_id": ext_id,
                    "component_id": current_comp,
                    "state": "failed",
                    "received": part_size,
                    "total": current_total,
                    "percent": round((part_size / current_total) * 100.0, 2) if current_total > 0 else 0.0,
                    "network_mode": network_mode,
                    "message": err_msg,
                    "error": err_msg,
                },
                force=True,
            )
        finally:
            with self._lock:
                self._active_response = None
                if self._active_file_lock is file_lock:
                    self._active_file_lock = None
            try:
                if file_lock.is_locked:
                    file_lock.release()
            except OSError:
                pass

    def _download_component(
        self,
        *,
        run_id: str,
        ext_id: str,
        spec: dict[str, object],
        network_mode: str,
        allowed_hosts: set[str],
        test_only: bool,
        cancel_event: threading.Event,
    ) -> Path:
        comp_id = str(spec["id"])
        expected_bytes = int(spec["download_bytes"])
        sha_prefix = str(spec["sha256"])[:12]
        self._downloads_dir().mkdir(parents=True, exist_ok=True)
        part_path = self._downloads_dir() / f"{comp_id}-{sha_prefix}.zip.part"

        for attempt in range(4):
            if cancel_event.is_set() or self._stop_event.is_set():
                raise InterruptedError("已暂停或取消下载")
            try:
                self._download_once_resumable(
                    run_id=run_id,
                    ext_id=ext_id,
                    comp_id=comp_id,
                    url=str(spec["url"]),
                    expected_bytes=expected_bytes,
                    part_path=part_path,
                    network_mode=network_mode,
                    allowed_hosts=allowed_hosts,
                    test_only=test_only,
                    cancel_event=cancel_event,
                )
                return part_path
            except InterruptedError:
                raise
            except (httpx.TransportError, DownloadHTTPError, OSError) as exc:
                if cancel_event.is_set() or self._stop_event.is_set():
                    raise InterruptedError("已暂停或取消下载") from None
                if isinstance(exc, DownloadHTTPError) and exc.status not in TRANSIENT_HTTP_STATUSES:
                    raise
                if isinstance(exc, OSError) and exc.errno in _NON_RETRY_ERRNOS:
                    raise
                if attempt >= 3:
                    raise
                part_size = part_path.stat().st_size if part_path.is_file() else 0
                pct = round((part_size / expected_bytes) * 100.0, 2) if expected_bytes > 0 else 0.0
                self._save_task_guarded(
                    {
                        "run_id": run_id,
                        "extension_id": ext_id,
                        "component_id": comp_id,
                        "state": "retrying",
                        "received": min(part_size, expected_bytes),
                        "total": expected_bytes,
                        "percent": min(100.0, pct),
                        "network_mode": network_mode,
                        "message": f"网络波动，正在第 {attempt + 1} 次重试下载 {comp_id}",
                        "error": download_error(exc),
                    },
                    force=True,
                )
                backoff = min(1 << attempt, 4)
                if cancel_event.wait(backoff) or self._stop_event.is_set():
                    raise InterruptedError("已暂停或取消下载")
        return part_path

    def _download_once_resumable(
        self,
        *,
        run_id: str,
        ext_id: str,
        comp_id: str,
        url: str,
        expected_bytes: int,
        part_path: Path,
        network_mode: str,
        allowed_hosts: set[str],
        test_only: bool,
        cancel_event: threading.Event,
    ) -> None:
        offset = part_path.stat().st_size if part_path.is_file() else 0
        if offset > expected_bytes:
            part_path.unlink(missing_ok=True)
            offset = 0
        if offset == expected_bytes:
            return

        with _suppress_http_logs():
            self._download_once_resumable_inner(
                run_id=run_id,
                ext_id=ext_id,
                comp_id=comp_id,
                url=url,
                expected_bytes=expected_bytes,
                part_path=part_path,
                offset=offset,
                network_mode=network_mode,
                allowed_hosts=allowed_hosts,
                test_only=test_only,
                cancel_event=cancel_event,
            )

    def _download_once_resumable_inner(
        self,
        *,
        run_id: str,
        ext_id: str,
        comp_id: str,
        url: str,
        expected_bytes: int,
        part_path: Path,
        offset: int,
        network_mode: str,
        allowed_hosts: set[str],
        test_only: bool,
        cancel_event: threading.Event,
    ) -> None:
        for _step in range(MAX_RANGE_STEPS):
            if offset >= expected_bytes:
                break
            if cancel_event.is_set() or self._stop_event.is_set():
                raise InterruptedError("已暂停或取消下载")

            current_url = _validate_download_url(url, allowed_hosts=allowed_hosts, test_only=test_only)
            received_in_step = False
            for _hop in range(MAX_REDIRECT_HOPS + 1):
                req_url, extra_headers, extensions, proxy_url = self._resolve_pinned_request(
                    current_url, network_mode=network_mode, test_only=test_only
                )
                headers = {"Accept-Encoding": "identity", **extra_headers}
                if offset > 0:
                    headers["Range"] = f"bytes={offset}-"

                client, owns_client = self._make_client(proxy_url=proxy_url)
                try:
                    with client.stream(
                        "GET", req_url, headers=headers, extensions=extensions
                    ) as response:
                        with self._lock:
                            self._active_response = response
                        try:
                            if cancel_event.is_set() or self._stop_event.is_set():
                                raise InterruptedError("已暂停或取消下载")
                            if response.status_code in {301, 302, 303, 307, 308}:
                                location = response.headers.get("location")
                                if not location:
                                    raise DownloadHTTPError(response.status_code)
                                current_url = _validate_download_url(
                                    urljoin(current_url, location),
                                    allowed_hosts=allowed_hosts,
                                    test_only=test_only,
                                )
                                continue

                            if offset > 0:
                                if response.status_code == 200:
                                    raise ValueError("下载源不支持断点续传（Range 请求返回 HTTP 200）")
                                if response.status_code != 206:
                                    raise DownloadHTTPError(response.status_code)
                                cr = response.headers.get("content-range", "")
                                match = _CONTENT_RANGE_RE.fullmatch(cr.strip())
                                if not match:
                                    raise ValueError(f"断点续传响应缺少合法 Content-Range: {cr}")
                                start_b, end_b, total_b = (int(match.group(1)), int(match.group(2)), int(match.group(3)))
                                if start_b != offset or total_b != expected_bytes or not (offset <= end_b < expected_bytes):
                                    raise ValueError(f"断点续传 Content-Range 不匹配: {cr}")
                                expected_end = end_b + 1
                            else:
                                if response.status_code == 206:
                                    cr = response.headers.get("content-range", "")
                                    match = _CONTENT_RANGE_RE.fullmatch(cr.strip())
                                    if not match:
                                        raise ValueError(f"分片响应缺少合法 Content-Range: {cr}")
                                    start_b, end_b, total_b = (int(match.group(1)), int(match.group(2)), int(match.group(3)))
                                    if start_b != 0 or total_b != expected_bytes or not (0 <= end_b < expected_bytes):
                                        raise ValueError(f"分片响应 Content-Range 不匹配: {cr}")
                                    expected_end = end_b + 1
                                elif response.status_code == 200:
                                    cl_header = response.headers.get("content-length")
                                    if cl_header is not None:
                                        try:
                                            if int(cl_header) != expected_bytes:
                                                raise ValueError("下载响应体大小与签名清单不匹配")
                                        except ValueError:
                                            raise ValueError("下载响应体大小与签名清单不匹配") from None
                                    expected_end = expected_bytes
                                else:
                                    raise DownloadHTTPError(response.status_code)

                            if cancel_event.is_set() or self._stop_event.is_set():
                                raise InterruptedError("已暂停或取消下载")

                            mode = "ab" if offset > 0 else "wb"
                            with part_path.open(mode) as fh:
                                try:
                                    try:
                                        for chunk in response.iter_bytes(DOWNLOAD_CHUNK_BYTES):
                                            if cancel_event.is_set() or self._stop_event.is_set():
                                                raise InterruptedError("已暂停或取消下载")
                                            if not chunk:
                                                continue
                                            if offset + len(chunk) > expected_end or offset + len(chunk) > expected_bytes:
                                                raise ValueError("下载数据超过签名清单声明的大小")
                                            fh.write(chunk)
                                            offset += len(chunk)
                                            pct = round((offset / expected_bytes) * 100.0, 2) if expected_bytes > 0 else 0.0
                                            self._save_task_guarded(
                                                {
                                                    "run_id": run_id,
                                                    "extension_id": ext_id,
                                                    "component_id": comp_id,
                                                    "state": "downloading",
                                                    "received": offset,
                                                    "total": expected_bytes,
                                                    "percent": min(100.0, pct),
                                                    "network_mode": network_mode,
                                                    "message": f"正在下载 {comp_id}（{pct:.1f}%）",
                                                    "error": None,
                                                },
                                                force=False,
                                            )
                                    except Exception:
                                        if cancel_event.is_set() or self._stop_event.is_set():
                                            raise InterruptedError("已暂停或取消下载") from None
                                        raise
                                finally:
                                    fh.flush()
                                    os.fsync(fh.fileno())

                            if offset < expected_end:
                                raise httpx.ReadError("下载连接提前中断")
                            received_in_step = True
                            break
                        finally:
                            with self._lock:
                                if self._active_response is response:
                                    self._active_response = None
                finally:
                    if owns_client:
                        client.close()
            if not received_in_step:
                raise ValueError("重定向次数过多")
        if offset != expected_bytes:
            raise httpx.ReadError("下载未达到预期字节数")

    def _extract_and_promote_component(
        self,
        *,
        component_id: str,
        archive_path: Path,
        spec: dict[str, object],
        cancel_event: threading.Event,
    ) -> Path:
        target = self._component_target_dir(component_id)
        if target is None:
            raise ExtensionConflictError("无法定位目标扩展安装目录")
        target.parent.mkdir(parents=True, exist_ok=True)
        no_links(target.parent)

        staging = target.parent / f".staging-{uuid.uuid4().hex}"
        try:
            extracted_bytes = safe_extract_zip(archive_path, staging, cancel_event=cancel_event)
            _verify_component_dir(component_id, staging, verify_ocr_hashes=True)
            save_json_atomic(
                staging / INSTALLED_MARKER,
                {
                    "component_id": component_id,
                    "version": str(spec["version"]),
                    "sha256": str(spec["sha256"]),
                    "origin": "downloaded",
                    "installed_at": _now_iso(),
                    "bytes": extracted_bytes,
                },
            )
            self._promote_staging_dir(staging, target)
            return target
        except Exception:
            _safe_rmtree_temp(staging)
            raise

    def _promote_staging_dir(self, staging: Path, target: Path) -> None:
        if target.exists() or _is_link_or_junction(target):
            if _is_link_or_junction(target):
                raise ExtensionConflictError("目标扩展目录为符号链接或目录联接，拒绝覆写")
            if _has_pending_remove(target):
                cleaned, _ = _remove_tree_preserving_pending_marker(target)
                if not cleaned:
                    raise ExtensionConflictError("请先重启界渡释放旧扩展占用后再重新安装")
            else:
                displaced = target.parent / f".displaced-{uuid.uuid4().hex}"
                try:
                    _retry_windows_fs(os.replace, target, displaced)
                except OSError as exc:
                    if _is_windows_lock_error(exc):
                        raise ExtensionConflictError("请先重启界渡释放旧扩展占用后再重新安装") from None
                    raise
                try:
                    _retry_windows_fs(os.replace, staging, target)
                except OSError as exc:
                    try:
                        _retry_windows_fs(os.replace, displaced, target)
                    except OSError:
                        pass
                    if _is_windows_lock_error(exc):
                        raise ExtensionConflictError("请先重启界渡释放旧扩展占用后再重新安装") from None
                    raise
                _safe_rmtree_temp(displaced)
                return

        try:
            _retry_windows_fs(os.replace, staging, target)
        except OSError as exc:
            if _is_windows_lock_error(exc):
                raise ExtensionConflictError("请先重启界渡释放旧扩展占用后再重新安装") from None
            raise

    def _activate_semantic_runtime(self) -> None:
        lease = None
        if self.mutation_token is not None:
            lease = self.mutation_token.acquire("extension_manager", "activate_semantic")
            if lease is None:
                raise ExtensionConflictError("当前有其他系统变更正在进行，请稍后重试激活扩展")
        try:
            mount_semantic_runtime(self.program)
        finally:
            if lease is not None and self.mutation_token is not None:
                self.mutation_token.release(lease)

    def pause(self, ext_id: str) -> dict[str, object]:
        self._validate_ext_id(ext_id)
        resp_to_close = None
        worker_to_join = None
        with self._lock:
            state = self._load_state()
            task = state.get("task")
            if isinstance(task, dict) and task.get("extension_id") == ext_id:
                if task.get("state") in {"downloading", "retrying", "verifying", "extracting", "activating"}:
                    self._cancel_event.set()
                    resp_to_close = self._active_response
                    worker_to_join = self._worker
                    state["task"] = {
                        **task,
                        "state": "paused",
                        "message": "已暂停，已下载部分已保留",
                    }
                    self._save_state(state)
        if resp_to_close is not None:
            try:
                resp_to_close.close()
            except Exception:
                pass
        if worker_to_join is not None and worker_to_join.is_alive() and worker_to_join is not threading.current_thread():
            worker_to_join.join(timeout=1.5)
        return self.status()

    def cancel(self, ext_id: str) -> dict[str, object]:
        self._validate_ext_id(ext_id)
        resp_to_close = None
        worker_to_join = None
        with self._lock:
            state = self._load_state()
            task = state.get("task")
            if isinstance(task, dict) and task.get("extension_id") == ext_id:
                if task.get("state") in {"downloading", "retrying", "verifying", "extracting", "activating", "paused", "failed"}:
                    self._cancel_event.set()
                    resp_to_close = self._active_response
                    worker_to_join = self._worker
                    state["task"] = {
                        **task,
                        "state": "cancelled",
                        "error": None,
                        "message": "已取消安装（已下载部分已保留，可稍后继续）",
                    }
                    self._save_state(state)
        if resp_to_close is not None:
            try:
                resp_to_close.close()
            except Exception:
                pass
        if worker_to_join is not None and worker_to_join.is_alive() and worker_to_join is not threading.current_thread():
            worker_to_join.join(timeout=1.5)
        return self.status()

    def _check_semantic_uninstall_busy(self) -> None:
        # 1. Cross-process formal/evidence/workspace IndexWriteGate
        try:
            from .workspace import active_workspace
            ws = active_workspace()
            if ws and getattr(ws, "initialized", False):
                lock_path = ws.index_root("formal") / "write.lock"
                if lock_path.parent.exists():
                    try:
                        with FileLock(str(lock_path), timeout=0):
                            pass
                    except Timeout:
                        raise ExtensionConflictError("当前正在执行向量索引写入或重建，请等待完成后再卸载") from None
        except ExtensionError:
            raise
        except Exception:
            pass

        # 2. In-process evidence_index tasks/sync thread
        ev_mod = sys.modules.get("knowledge_bridge.evidence_index")
        if ev_mod is not None:
            with ev_mod._TASK_LOCK:
                if any(row.get("_thread") and row["_thread"].is_alive() for row in ev_mod._TASKS.values()):
                    raise ExtensionConflictError("当前正在重建证据向量索引，请等待完成或取消后再卸载")
            with ev_mod._SYNC_THREAD_LOCK:
                if ev_mod._SYNC_THREAD and ev_mod._SYNC_THREAD.is_alive():
                    raise ExtensionConflictError("当前正在增量同步向量索引，请等待完成后再卸载")

        # 3. In-process workspace_vector tasks
        wv_mod = sys.modules.get("knowledge_bridge.workspace_vector")
        if wv_mod is not None and wv_mod.has_active_tasks():
            raise ExtensionConflictError("当前正在重建本机资料向量索引，请等待完成后再卸载")

        # 4. Model loading / embedding busy / warmup pending
        core_mod = sys.modules.get("knowledge_bridge.core")
        if core_mod is not None:
            if getattr(core_mod, "_model_loading", False) or core_mod.model_busy():
                raise ExtensionConflictError("当前正在加载或运行语义向量模型，请等待完成后再卸载")
        enc_mod = sys.modules.get("knowledge_bridge.encoder_service")
        if enc_mod is not None:
            with enc_mod._warmup_lock:
                if getattr(enc_mod, "_warmup_pending", False):
                    raise ExtensionConflictError("语义模型正在后台预热，请稍后再试卸载")

    def uninstall(
        self,
        ext_id: str,
        *,
        owner_confirmed: bool = False,
        keep_weights: bool = False,
    ) -> dict[str, object]:
        self._validate_ext_id(ext_id)
        if owner_confirmed is not True:
            raise ExtensionPermissionError("卸载可选扩展包需要明确确认")
        if not self.is_packaged():
            raise ExtensionConflictError("当前为非打包开发运行模式，不支持通过扩展管理器卸载扩展包")

        with self._lock:
            busy, reason = self.is_busy()
            if busy:
                raise ExtensionConflictError(reason or "已有扩展包任务正在执行，请等待完成后再卸载")
            self._active_uninstall = True

        file_lock: FileLock | None = None
        try:
            self._storage_dir().mkdir(parents=True, exist_ok=True)
            file_lock = FileLock(str(self._lock_path()), thread_local=False)
            try:
                file_lock.acquire(timeout=0)
            except Timeout:
                raise ExtensionConflictError("另一进程正在安装或卸载扩展包，请稍后重试") from None

            if ext_id == "semantic":
                return self._uninstall_semantic(keep_weights=bool(keep_weights))
            return self._uninstall_ocr()
        finally:
            if file_lock is not None:
                try:
                    if file_lock.is_locked:
                        file_lock.release()
                except OSError:
                    pass
            with self._lock:
                self._active_uninstall = False

    def _mark_suppressed_inherit(self, component_ids: list[str], *, clear_task_ext_id: str | None = None) -> None:
        with self._lock:
            state = self._load_state()
            suppressed = state.setdefault("suppressed_inherit", {})
            if isinstance(suppressed, dict):
                for cid in component_ids:
                    suppressed[cid] = _now_iso()
            if clear_task_ext_id is not None:
                task = state.get("task")
                if isinstance(task, dict) and task.get("extension_id") == clear_task_ext_id:
                    state["task"] = None
            self._save_state(state)

    def _uninstall_semantic(self, *, keep_weights: bool) -> dict[str, object]:
        self._check_semantic_uninstall_busy()
        targets: list[tuple[str, Path]] = []
        comp_order = ["semantic_runtime"] if keep_weights else ["semantic_runtime", "bge_m3"]
        for cid in comp_order:
            t = self._component_target_dir(cid)
            if t is not None and not _is_link_or_junction(t) and t.exists():
                targets.append((cid, t))

        lease = None
        if self.mutation_token is not None:
            lease = self.mutation_token.acquire("extension_manager", "uninstall_semantic")
            if lease is None:
                raise ExtensionConflictError("当前正在执行系统更新或工作区切换，请稍后再卸载扩展包")

        freed_bytes = 0
        pending = False
        try:
            # Re-verify busy checks AFTER acquiring mutation_token (closes TOCTOU).
            self._check_semantic_uninstall_busy()

            # 1. Write .pending-remove FIRST on every existing target to immediately disable
            #    semantic_runtime_available() / bundled_model_path() and block new warmups.
            for cid, tpath in targets:
                _write_pending_remove_marker(tpath, cid, "user_uninstall")

            # 2. Stop encoder child process cleanly (always check initialized workspace, even if
            #    current process role didn't spawn it) AND release any in-process core._model mmap.
            encoder_exited = True
            try:
                from . import encoder_service
                from .workspace import active_workspace
                ws = active_workspace()
                if ws and getattr(ws, "initialized", False):
                    stop_res = encoder_service.stop(ws.state / "encoder", wait_timeout=10.0)
                    if isinstance(stop_res, dict) and stop_res.get("exited") is False:
                        encoder_exited = False
            except Exception as exc:
                LOGGER.warning("encoder_service.stop during semantic uninstall failed: %s", exc)
                encoder_exited = False
            try:
                core_mod = sys.modules.get("knowledge_bridge.core")
                if core_mod is not None and hasattr(core_mod, "_model_lock"):
                    with core_mod._model_lock:
                        if getattr(core_mod, "_model", None) is not None:
                            core_mod._model = None
            except Exception:
                pass

            # 3. Unmount sys.path entries & run GC before attempting file deletion.
            unmount_semantic_runtime(self.program)
            gc.collect()

            # 4. Delete contents first, removing .pending-remove + root dir LAST.
            for _cid, tpath in targets:
                fully_removed, freed = _remove_tree_preserving_pending_marker(tpath)
                freed_bytes += freed
                if not fully_removed:
                    pending = True

            if not encoder_exited and any(t.exists() for _, t in targets):
                pending = True

            self._mark_suppressed_inherit(comp_order, clear_task_ext_id="semantic")
        finally:
            if lease is not None and self.mutation_token is not None:
                self.mutation_token.release(lease)

        if pending:
            return {
                "extension_id": "semantic",
                "status": "pending_remove",
                "restart_required": True,
                "freed_bytes": freed_bytes,
                "message": "已停用并标记卸载，下次重启界渡后自动释放磁盘空间",
            }
        return {
            "extension_id": "semantic",
            "status": "uninstalled",
            "restart_required": False,
            "freed_bytes": freed_bytes,
            "message": "语义搜索增强包已卸载",
        }

    def _uninstall_ocr(self) -> dict[str, object]:
        target = self._component_target_dir("ocr_runtime")
        cache_dir = optional_component("cache", self.program, "cache")
        lock_root = cache_dir if cache_dir is not None else (target if target is not None else self._storage_dir())
        lock_root.mkdir(parents=True, exist_ok=True)
        ocr_lock = FileLock(str(lock_root / "ocr-worker.lock"))
        try:
            ocr_lock.acquire(timeout=0)
        except Timeout:
            raise ExtensionConflictError("当前有离线 OCR 识别任务正在进行，请等待完成后再卸载") from None

        freed_bytes = 0
        pending = False
        try:
            if target is not None and not _is_link_or_junction(target) and target.exists():
                _write_pending_remove_marker(target, "ocr_runtime", "user_uninstall")
                fully_removed, freed = _remove_tree_preserving_pending_marker(target)
                freed_bytes += freed
                if not fully_removed:
                    pending = True
            self._mark_suppressed_inherit(["ocr_runtime"], clear_task_ext_id="ocr")
        finally:
            try:
                ocr_lock.release()
            except OSError:
                pass

        if pending:
            return {
                "extension_id": "ocr",
                "status": "pending_remove",
                "restart_required": True,
                "freed_bytes": freed_bytes,
                "message": "已停用并标记卸载，下次重启界渡后自动释放磁盘空间",
            }
        return {
            "extension_id": "ocr",
            "status": "uninstalled",
            "restart_required": False,
            "freed_bytes": freed_bytes,
            "message": "离线 OCR 识别包已卸载",
        }

    def _candidate_transaction_roots(self, pkg: Path, target: Path) -> list[Path]:
        roots: list[Path] = []
        seen: set[str] = set()

        def _add(cand: Path) -> None:
            key = _normalize_key(cand)
            if key not in seen:
                seen.add(key)
                roots.append(cand)

        try:
            for r in transaction_roots(target):
                if r.is_dir():
                    _add(r)
        except (OSError, ValueError) as exc:
            LOGGER.debug("transaction_roots lookup skipped during legacy adoption: %s", exc)
            if target.parent.is_dir():
                _add(target.parent)
            fallback_updates = target.with_name(target.name + ".updates")
            if fallback_updates.is_dir():
                _add(fallback_updates)

        from_ws = _legacy_migration_workspace(pkg)
        if from_ws is not None:
            loc_hash = _locator_hash_for_target(target)
            legacy_store = from_ws / ".jiedu" / "update-maintenance" / loc_hash
            try:
                if legacy_store.is_dir():
                    resolved_store = no_links(legacy_store)
                    if _same_volume(target, resolved_store):
                        inst_file = resolved_store / "installation.txt"
                        if inst_file.is_file() and not _is_link_or_junction(inst_file):
                            recorded = inst_file.read_text("utf-8-sig").strip()
                            if recorded and _normalize_key(Path(recorded)) == _normalize_key(target):
                                _add(resolved_store)
            except (OSError, ValueError):
                pass
        return roots

    def _scan_verified_backups(self, pkg: Path, target: Path, *, wait_applying: bool) -> list[tuple[float, str, Path]]:
        roots = self._candidate_transaction_roots(pkg, target)
        verified: list[tuple[float, str, Path]] = []
        seen_backups: set[str] = set()

        for root in roots:
            try:
                resolved_root = no_links(root)
                entries = list(resolved_root.iterdir())
            except (OSError, ValueError):
                continue

            for entry in entries:
                if not entry.name.startswith(".jiedu-update-") or _is_link_or_junction(entry) or not entry.is_dir():
                    continue
                token = entry.name[len(".jiedu-update-"):]
                if not _HEX32_RE.fullmatch(token):
                    continue
                backup = resolved_root / f"{target.name}.previous-{token}"
                if not backup.is_dir() or _is_link_or_junction(backup):
                    continue
                b_key = _normalize_key(backup)
                if b_key in seen_backups:
                    continue
                try:
                    work_resolved = no_links(entry)
                    backup_resolved = no_links(backup)
                    job_path = work_resolved / "job.json"
                    res_path = work_resolved / "result.json"
                    id_path = backup_resolved / "jiedu-install.txt"
                    if not (job_path.is_file() and res_path.is_file() and id_path.is_file()):
                        continue
                    if any(_is_link_or_junction(p) for p in (job_path, res_path, id_path)):
                        continue
                    job = json.loads(job_path.read_text("utf-8-sig"))
                    if not isinstance(job, dict):
                        continue
                    if job.get("format") != HANDOFF_FORMAT or job.get("token") != token:
                        continue
                    if _normalize_key(no_links(Path(str(job.get("target", ""))))) != _normalize_key(target):
                        continue
                    if _normalize_key(no_links(Path(str(job.get("backup", ""))))) != _normalize_key(backup_resolved):
                        continue
                    if id_path.read_text("utf-8-sig").strip() != INSTALL_IDENTITY:
                        continue

                    result_data = json.loads(res_path.read_text("utf-8-sig"))
                    res_state = result_data.get("state") if isinstance(result_data, dict) else None
                    # HELPER_SCRIPT launches 界渡.exe before writing Report 'installed'.
                    if res_state == "applying" and wait_applying:
                        for _ in range(6):
                            if self._stop_event.wait(0.5):
                                break
                            try:
                                result_data = json.loads(res_path.read_text("utf-8-sig"))
                                res_state = result_data.get("state") if isinstance(result_data, dict) else None
                            except (OSError, ValueError):
                                continue
                            if res_state != "applying":
                                break
                    if not isinstance(result_data, dict) or result_data.get("token") != token:
                        continue
                    if res_state not in {"installed", "finalizing", "complete"}:
                        continue
                    seen_backups.add(b_key)
                    verified.append((res_path.stat().st_mtime, token, backup_resolved))
                except (OSError, ValueError):
                    continue

        verified.sort(key=lambda item: item[0], reverse=True)
        return verified

    def adopt_legacy_extensions(
        self,
        *,
        wait_applying: bool = False,
        hold_lock: bool = True,
        ignore_suppressed_for: set[str] | None = None,
    ) -> dict[str, object]:
        """Idempotently hardlink-inherit `bge_m3` & `ocr_runtime` from verified legacy backups.

        Strictly read-only toward `$backup` (zero writes/deletes/renames/chmods inside `$backup`).
        Serialized against install/uninstall via `extension.lock` and `_adopting`.
        """
        summary: dict[str, object] = {"adopted": {}, "skipped": [], "errors": {}}
        pkg = self._package_root()
        if pkg is None:
            return summary
        try:
            target = no_links(pkg.parent)
        except (OSError, ValueError):
            return summary

        file_lock: FileLock | None = None
        acquired_adopt_flag = False
        if hold_lock:
            with self._lock:
                if self._active_uninstall or self._starting_install or (self._worker is not None and self._worker.is_alive()) or self._adopting:
                    return summary
                self._adopting = True
                acquired_adopt_flag = True

        try:
            if hold_lock:
                self._storage_dir().mkdir(parents=True, exist_ok=True)
                file_lock = FileLock(str(self._lock_path()), thread_local=False)
                try:
                    file_lock.acquire(timeout=0)
                except Timeout:
                    return summary

            ignore_set = ignore_suppressed_for or set()
            state = self._load_state()
            suppressed = state.get("suppressed_inherit") if isinstance(state.get("suppressed_inherit"), dict) else {}

            eligible: list[str] = []
            for cid in ("bge_m3", "ocr_runtime"):
                if cid in suppressed and cid not in ignore_set:
                    summary["skipped"].append(cid)
                    continue
                det = self._detect_component_state(cid)
                if det["state"] in {"installed", "pending_remove"}:
                    summary["skipped"].append(cid)
                    continue
                eligible.append(cid)
            if not eligible:
                return summary

            backups = self._scan_verified_backups(pkg, target, wait_applying=wait_applying)
            if not backups:
                return summary

            source_candidates_map = {
                "bge_m3": (
                    (".jiedu", "program", "resources", "models", "bge-m3"),
                    (".jiedu", "models", "bge-m3"),
                ),
                "ocr_runtime": (
                    (".jiedu", "program", "resources", "ocr"),
                    (".jiedu", "runtime", "ocr"),
                ),
            }

            for cid in eligible:
                if self._stop_event.is_set():
                    break
                dst_target = self._component_target_dir(cid)
                if dst_target is None or dst_target.exists() or _is_link_or_junction(dst_target):
                    continue
                adopted_this = False
                for _mtime, token, backup_dir in backups:
                    for rel_parts in source_candidates_map[cid]:
                        src_dir = backup_dir.joinpath(*rel_parts)
                        if not src_dir.is_dir():
                            continue
                        try:
                            src_resolved = no_links(src_dir)
                            if backup_dir not in src_resolved.parents:
                                continue
                        except (OSError, ValueError):
                            continue
                        dst_target.parent.mkdir(parents=True, exist_ok=True)
                        staging = dst_target.parent / f".staging-{uuid.uuid4().hex}"
                        try:
                            no_links(dst_target.parent)
                            origin, copied_bytes = _hardlink_or_copy_tree(src_resolved, staging)
                            _verify_component_dir(cid, staging, verify_ocr_hashes=True)
                            save_json_atomic(
                                staging / INSTALLED_MARKER,
                                {
                                    "component_id": cid,
                                    "version": None,
                                    "sha256": None,
                                    "origin": origin,
                                    "inherited_from_token": token,
                                    "installed_at": _now_iso(),
                                    "bytes": copied_bytes,
                                },
                            )
                            with self._lock:
                                st = self._load_state()
                                cur_suppressed = st.get("suppressed_inherit") if isinstance(st.get("suppressed_inherit"), dict) else {}
                                if self._active_uninstall or (cid in cur_suppressed and cid not in ignore_set) or dst_target.exists():
                                    _safe_rmtree_temp(staging)
                                    continue
                                _retry_windows_fs(os.replace, staging, dst_target)
                                tokens_map = st.setdefault("adopted_tokens", {})
                                if isinstance(tokens_map, dict):
                                    tokens_map[cid] = token
                                if cid in ignore_set and isinstance(cur_suppressed, dict):
                                    cur_suppressed.pop(cid, None)
                                self._save_state(st)
                            summary["adopted"][cid] = {"origin": origin, "token": token, "bytes": copied_bytes}
                            summary["errors"].pop(cid, None)
                            adopted_this = True
                            break
                        except Exception as exc:
                            _safe_rmtree_temp(staging)
                            summary["errors"][cid] = str(exc)
                            continue
                    if adopted_this:
                        break
            return summary
        finally:
            if file_lock is not None:
                try:
                    if file_lock.is_locked:
                        file_lock.release()
                except OSError:
                    pass
            if acquired_adopt_flag:
                with self._lock:
                    self._adopting = False

    def start_background_adoption(self) -> None:
        """Launch a single daemon thread to run idempotent legacy hardlink inheritance."""
        with self._lock:
            if self._adopt_thread is not None and self._adopt_thread.is_alive():
                return
            if not self.is_packaged():
                return
            thread = threading.Thread(
                target=self._run_background_adoption,
                daemon=True,
                name="extension-legacy-adopt",
            )
            self._adopt_thread = thread
            thread.start()

    def _run_background_adoption(self) -> None:
        try:
            self.adopt_legacy_extensions(wait_applying=True)
        except Exception as exc:
            LOGGER.warning("Background legacy extension adoption failed: %s", exc)

    def close(self, timeout: float = 3.0) -> None:
        self._stop_event.set()
        self._cancel_event.set()
        resp = None
        with self._lock:
            resp = self._active_response
            adopt_thread = self._adopt_thread
            worker = self._worker
        if resp is not None:
            try:
                resp.close()
            except Exception:
                pass
        if adopt_thread is not None and adopt_thread.is_alive():
            adopt_thread.join(timeout=timeout)
        if worker is not None and worker.is_alive():
            worker.join(timeout=timeout)
