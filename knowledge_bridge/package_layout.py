"""Explicit self-contained package layout; no installation-name assumptions."""
from __future__ import annotations

import argparse
from datetime import datetime, timezone
import hashlib
import importlib
import importlib.util
import json
import os
from pathlib import Path
import shutil
import site
import stat
import sys
import threading
import time
import uuid

_MIGRATION_FORMAT = "jiedu-control-migrated-v1"
_MIGRATION_MARKER_NAME = "control-migrated.json"
_LEGACY_REFERENCE_BACKUP_NAME = "legacy-control-reference.json"
_MIGRATION_MARKER_MAX_BYTES = 8192
_MIGRATION_CACHE_MAX_ENTRIES = 64
_TRANSIENT_WINERRORS = frozenset({5, 32, 33})
_TRANSIENT_RETRY_DELAYS = (0.025, 0.05, 0.1, 0.2, 0.4, None)
_MIGRATION_CACHE_LOCK = threading.RLock()
_MIGRATION_CACHE: dict[str, tuple[tuple, str | None, Path | None]] = {}
_PENDING_REMOVE_MARKER = ".pending-remove"
_SEMANTIC_REQUIRED_PACKAGES = ("numpy", "lancedb", "torch", "sentence_transformers")
_SEMANTIC_MOUNT_LOCK = threading.RLock()
_MOUNTED_SEMANTIC_PATHS: dict[str, set[str]] = {}
_MOUNTED_SEMANTIC_BY_PROGRAM: dict[str, set[str]] = {}


def _retry_windows_fs(op, *args):
    for delay in _TRANSIENT_RETRY_DELAYS:
        try:
            return op(*args)
        except OSError as exc:
            winerror = getattr(exc, "winerror", None)
            if winerror not in _TRANSIENT_WINERRORS or delay is None:
                raise
            time.sleep(delay)


def _is_link_or_junction(path: Path) -> bool:
    try:
        if path.is_symlink():
            return True
        if hasattr(path, "is_junction") and path.is_junction():
            return True
        info = path.lstat()
        reparse_flag = getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400)
        return bool(getattr(info, "st_file_attributes", 0) & reparse_flag)
    except OSError:
        return False


def _normalize_path_key(path: Path | str) -> str:
    raw = Path(path).expanduser()
    try:
        resolved = raw.resolve()
    except OSError:
        resolved = Path(os.path.abspath(str(raw)))
    return os.path.normcase(os.path.normpath(str(resolved)))


def _resolve_existing_or_abs(path: Path | str) -> Path:
    raw = Path(path).expanduser()
    try:
        return raw.resolve()
    except OSError:
        return Path(os.path.abspath(str(raw)))


def _native_control_dir(control: Path, data: dict) -> Path:
    if _is_link_or_junction(control):
        raise ValueError("安装包控制根目录不能为符号链接或目录联接")
    raw_value = data.get("control")
    value = Path(raw_value) if isinstance(raw_value, str) and raw_value.strip() else Path("control")
    if value.is_absolute() or value.drive or ".." in value.parts:
        raise ValueError("Package component must use an internal relative path")
    current = control
    for part in value.parts:
        current = current / part
        if _is_link_or_junction(current):
            raise ValueError("目标控制目录不能经过符号链接或目录联接")
    target = (control / value).resolve()
    if control not in target.parents:
        raise ValueError("Package component escapes .jiedu")
    return target


def _migration_lock_path(control: Path) -> Path:
    if os.name == "nt":
        from .update_quiesce import _windows_local_appdata
        base = _windows_local_appdata() or (Path.home() / "AppData" / "Local")
    else:
        base = Path(os.environ.get("XDG_DATA_HOME") or (Path.home() / ".local" / "share"))
    key = hashlib.sha256(_normalize_path_key(control).encode("utf-8")).hexdigest()[:32]
    return base.expanduser().resolve() / "Jiedu" / "locks" / f"control-migrate-{key}.lock"


def _should_skip_runtime_entry(name: str) -> bool:
    lower = name.casefold()
    if lower in {"launcher.lock", "bridge-runtime.json"}:
        return True
    if lower.startswith("process-") and lower.endswith(".json"):
        return True
    if lower.startswith("update-stop") and lower.endswith(".json"):
        return True
    if lower.startswith(".update-stop-") and lower.endswith(".tmp"):
        return True
    if lower.startswith("workspace-switch") and lower.endswith(".json"):
        return True
    if lower.startswith(".") and lower.endswith(".tmp"):
        return True
    return False


def _rmtree_staging(path: Path) -> None:
    if not path.exists() and not _is_link_or_junction(path):
        return

    def _handle_readonly(func, target, _exc):
        try:
            os.chmod(target, stat.S_IWRITE)
            func(target)
        except OSError:
            pass

    try:
        shutil.rmtree(path, onexc=_handle_readonly)
    except TypeError:
        shutil.rmtree(path, onerror=_handle_readonly)


def _validate_target_control_for_migration(target_control: Path) -> bool:
    """Return True if target_control exists as an empty dir or contains only an empty runtime/."""
    if not target_control.exists() and not _is_link_or_junction(target_control):
        return False
    if _is_link_or_junction(target_control) or not target_control.is_dir():
        raise ValueError("目标控制目录不是有效目录，拒绝覆盖")
    entries = list(target_control.iterdir())
    if not entries:
        return True
    if len(entries) == 1 and entries[0].name == "runtime":
        runtime_dir = entries[0]
        if _is_link_or_junction(runtime_dir) or not runtime_dir.is_dir():
            raise ValueError("目标控制目录已存在用户配置或数据，拒绝覆盖")
        if not list(runtime_dir.iterdir()):
            return True
    raise ValueError("目标控制目录已存在用户配置或数据，拒绝覆盖")


def _has_active_update_stop(source_control: Path, program: Path) -> bool:
    runtime_dir = source_control / "runtime"
    stop_path = runtime_dir / "update-stop.json"
    try:
        if _is_link_or_junction(runtime_dir) or not stop_path.exists() or _is_link_or_junction(stop_path):
            return False
        if stop_path.stat().st_size > 8192:
            return False
        row = json.loads(stop_path.read_text("utf-8-sig"))
        if not isinstance(row, dict):
            return False
        schema = row.get("schema")
        if type(schema) is not int or schema != 1 or row.get("format") != "jiedu-update-stop-v1":
            return False
        from .update_quiesce import ROLES, TOKEN
        token = row.get("token")
        launch_id = row.get("launch_id")
        if (
            not isinstance(token, str)
            or not isinstance(launch_id, str)
            or not TOKEN.fullmatch(token)
            or not TOKEN.fullmatch(launch_id)
        ):
            return False
        roles = row.get("roles")
        if not isinstance(roles, list) or not roles or not set(roles) <= ROLES:
            return False
        raw_bridge = row.get("bridge_dir")
        raw_local = row.get("local_data")
        if not isinstance(raw_bridge, str) or not raw_bridge.strip() or not isinstance(raw_local, str) or not raw_local.strip():
            return False
        bridge_p, local_p = Path(raw_bridge), Path(raw_local)
        if not bridge_p.is_absolute() or ".." in bridge_p.parts or not local_p.is_absolute() or ".." in local_p.parts:
            return False
        if _normalize_path_key(bridge_p) != _normalize_path_key(program):
            return False
        if _normalize_path_key(local_p) != _normalize_path_key(source_control):
            return False
        created = row.get("created_at_epoch")
        expires = row.get("expires_at_epoch")
        now = time.time()
        if (
            type(created) not in (int, float)
            or type(expires) not in (int, float)
            or not 0 < expires - created <= 601
            or created > now + 30
            or expires <= now
        ):
            return False
        if row.get("maintenance_managed") is True:
            from .update_quiesce import read_maintenance
            maintenance = read_maintenance(program)
            if not maintenance or maintenance.get("token") != row.get("token"):
                return False
        return True
    except (OSError, ValueError, TypeError):
        return False


def _copy_control_tree(source_control: Path, staging: Path) -> tuple[int, list[str]]:
    copied_files = 0
    skipped_runtime: list[str] = []
    staging.mkdir(parents=True, exist_ok=False)
    for current_root, dirs, files in os.walk(source_control, topdown=True, followlinks=False):
        current_path = Path(current_root)
        rel_dir = current_path.relative_to(source_control)
        is_runtime_root = rel_dir.parts == ("runtime",)
        dst_dir = staging / rel_dir if rel_dir != Path(".") else staging
        dst_dir.mkdir(parents=True, exist_ok=True)

        kept_dirs: list[str] = []
        for dirname in dirs:
            src_sub = current_path / dirname
            if _is_link_or_junction(src_sub):
                raise ValueError(f"旧控制目录包含符号链接或目录联接，拒绝迁移：{src_sub.relative_to(source_control).as_posix()}")
            kept_dirs.append(dirname)
            (dst_dir / dirname).mkdir(exist_ok=True)
        dirs[:] = kept_dirs

        for filename in files:
            src_file = current_path / filename
            if _is_link_or_junction(src_file):
                raise ValueError(f"旧控制目录包含符号链接，拒绝迁移：{src_file.relative_to(source_control).as_posix()}")
            if is_runtime_root and _should_skip_runtime_entry(filename):
                skipped_runtime.append(f"runtime/{filename}")
                continue
            if not src_file.is_file():
                continue
            shutil.copy2(src_file, dst_dir / filename)
            copied_files += 1
    return copied_files, sorted(skipped_runtime)


def _safe_stat_sig(path: Path) -> tuple[bool, int, int, int]:
    try:
        if _is_link_or_junction(path):
            return (False, -1, -1, -1)
        st = path.lstat()
        if not stat.S_ISREG(st.st_mode):
            return (False, -1, -1, -1)
        return (True, st.st_mtime_ns, st.st_size, st.st_ino)
    except OSError:
        return (False, 0, 0, 0)


def _invalidate_migration_cache(program: Path | None = None) -> None:
    with _MIGRATION_CACHE_LOCK:
        if program is None:
            _MIGRATION_CACHE.clear()
        else:
            _MIGRATION_CACHE.pop(_normalize_path_key(program), None)


def _cleanup_migration_orphans(control: Path) -> None:
    for orphan in control.glob("control.migrating-*"):
        if orphan.is_dir() and not _is_link_or_junction(orphan):
            _rmtree_staging(orphan)
    for orphan in control.glob("control.displaced-*"):
        if orphan.is_dir() and not _is_link_or_junction(orphan):
            try:
                if _validate_target_control_for_migration(orphan):
                    _rmtree_staging(orphan)
            except ValueError:
                pass


def _is_completed_unfinalized_migration(
    target_control: Path,
    source_control: Path,
    connected: Path,
    workspace_id: str,
    ref_raw_bytes: bytes,
) -> dict | None:
    """Strictly verify whether target_control is an already-promoted copy awaiting ref unlink."""
    if not target_control.exists() or _is_link_or_junction(target_control) or not target_control.is_dir():
        return None
    marker_path = target_control / _MIGRATION_MARKER_NAME
    backup_path = target_control / _LEGACY_REFERENCE_BACKUP_NAME
    if (
        _is_link_or_junction(marker_path)
        or _is_link_or_junction(backup_path)
        or not marker_path.is_file()
        or not backup_path.is_file()
    ):
        return None
    try:
        if marker_path.stat().st_size > _MIGRATION_MARKER_MAX_BYTES or backup_path.stat().st_size > 4096:
            return None
        if backup_path.read_bytes() != ref_raw_bytes:
            return None
        marker = json.loads(marker_path.read_text("utf-8-sig"))
    except (OSError, ValueError):
        return None
    if not isinstance(marker, dict) or marker.get("format") != _MIGRATION_FORMAT:
        return None
    raw_from_control = marker.get("from_control")
    raw_from_workspace = marker.get("from_workspace")
    migrated_at = marker.get("migrated_at")
    if (
        not isinstance(raw_from_control, str)
        or not isinstance(raw_from_workspace, str)
        or not isinstance(migrated_at, str)
        or not migrated_at.strip()
        or marker.get("workspace_id") != workspace_id
    ):
        return None
    fc_path, fw_path = Path(raw_from_control), Path(raw_from_workspace)
    if (
        not fc_path.is_absolute()
        or ".." in fc_path.parts
        or not fw_path.is_absolute()
        or ".." in fw_path.parts
    ):
        return None
    if (
        _normalize_path_key(fc_path) != _normalize_path_key(source_control)
        or _normalize_path_key(fw_path) != _normalize_path_key(connected)
    ):
        return None
    # Verify the entire promoted tree contains zero symlinks or junctions.
    for current_root, dirs, files in os.walk(target_control, topdown=True, followlinks=False):
        current_path = Path(current_root)
        for name in dirs + files:
            if _is_link_or_junction(current_path / name):
                return None
    return marker


def package_root(program_root: Path | None = None) -> Path | None:
    program = Path(program_root or Path(__file__).resolve().parents[1]).resolve()
    control = program.parent
    marker = control / 'package.json'
    if control.name != '.jiedu' or not marker.is_file():
        return None
    data = json.loads(marker.read_text('utf-8-sig'))
    fmt_ver = data.get('format_version') if isinstance(data, dict) else None
    if type(fmt_ver) is not int or fmt_ver != 1 or data.get('layout') not in {'jiedu-self-contained-v1','jiedu-application-v1'}:
        raise ValueError('Unsupported Jiedu package layout')
    if data.get('program') != 'program' or (control / 'program').resolve() != program:
        raise ValueError('Package program location mismatch')
    return control


def connected_workspace(control: Path) -> Path | None:
    """A validated application connection may reuse an existing workspace control."""
    reference = control / 'control-reference.json'
    if not reference.exists() and not reference.is_symlink():
        return None
    if reference.is_symlink() or reference.stat().st_size > 4096:
        raise ValueError('Invalid Jiedu workspace connection')
    try:
        data = json.loads(reference.read_text('utf-8-sig'))
        workspace = Path(data['workspace'])
        if (data.get('format') != 'jiedu-workspace-connection-v1'
                or not workspace.is_absolute() or workspace == Path(workspace.anchor)
                or not data.get('workspace_id')):
            raise ValueError('Invalid Jiedu workspace connection')
        for part in (workspace, *workspace.parents):
            if part.is_symlink() or (hasattr(part, 'is_junction') and part.is_junction()):
                raise ValueError('Linked Jiedu workspace connection')
        workspace = workspace.resolve(strict=True)
        workspace_control = workspace / '.jiedu'
        local_data = workspace_control / 'control'
        manifest = workspace_control / 'workspace.json'
        if any(path.is_symlink() or (hasattr(path, 'is_junction') and path.is_junction())
               for path in (workspace_control, local_data, manifest)):
            raise ValueError('Linked Jiedu workspace connection')
        if not local_data.is_dir():
            raise ValueError('Jiedu workspace control is missing')
        existing = json.loads(manifest.read_text('utf-8-sig'))
        if existing.get('workspace_id') != data['workspace_id']:
            raise ValueError('Jiedu workspace connection identity mismatch')
        return workspace
    except (OSError, KeyError, TypeError, json.JSONDecodeError) as exc:
        raise ValueError('Invalid Jiedu workspace connection') from exc


def component(name: str, program_root: Path | None = None) -> Path | None:
    control = package_root(program_root)
    if control is None:
        return None
    data = json.loads((control / 'package.json').read_text('utf-8-sig'))
    if data.get('layout') == 'jiedu-application-v1' and name == 'control':
        connected = connected_workspace(control)
        if connected is not None:
            return connected / '.jiedu' / 'control'
    if data.get('layout') == 'jiedu-application-v1' and name == 'workspace':
        return None # Installed software follows the saved workspace choice.
    value = Path(data[name])
    if name == 'workspace':
        if str(value) != '..':
            raise ValueError('Package workspace must contain .jiedu')
        return control.parent
    if value.is_absolute() or '..' in value.parts:
        raise ValueError('Package component must use an internal relative path')
    target = (control / value).resolve()
    if control not in target.parents:
        raise ValueError('Package component escapes .jiedu')
    return target


def _has_pending_remove(path: Path) -> bool:
    marker = path / _PENDING_REMOVE_MARKER
    try:
        return marker.exists() or _is_link_or_junction(marker)
    except OSError:
        return True


def _validate_internal_rel_path(control: Path, rel_str: str) -> Path:
    if _is_link_or_junction(control):
        raise ValueError("安装包控制根目录不能为符号链接或目录联接")
    if not isinstance(rel_str, str) or not rel_str.strip():
        raise ValueError("Package component must use an internal relative path")
    value = Path(rel_str)
    if value.is_absolute() or value.drive or value.root or ".." in value.parts:
        raise ValueError("Package component must use an internal relative path")
    current = control
    for part in value.parts:
        current = current / part
        if _is_link_or_junction(current):
            raise ValueError("Package component must not traverse links")
    target = (control / value).resolve()
    if control not in target.parents:
        raise ValueError("Package component escapes .jiedu")
    return target


def optional_component(
    name: str,
    program_root: Path | None = None,
    default_rel: str | None = None,
) -> Path | None:
    """Resolve an optional package component without raising KeyError on missing keys."""
    control = package_root(program_root)
    if control is None:
        return None
    data = json.loads((control / "package.json").read_text("utf-8-sig"))
    if not isinstance(data, dict):
        return None
    if data.get("layout") == "jiedu-application-v1" and name == "control":
        connected = connected_workspace(control)
        if connected is not None:
            return connected / ".jiedu" / "control"
    if data.get("layout") == "jiedu-application-v1" and name == "workspace":
        return None
    raw = data.get(name)
    if raw is None:
        if not default_rel:
            return None
        raw = default_rel
    if not isinstance(raw, str) or not raw.strip():
        return None
    if name == "workspace":
        if str(Path(raw)) != "..":
            return None
        return control.parent
    try:
        return _validate_internal_rel_path(control, raw)
    except ValueError:
        return None


def _raw_semantic_runtime_root(program_root: Path | None = None) -> Path | None:
    return optional_component("semantic", program_root, "runtime/semantic")


def semantic_runtime_root(program_root: Path | None = None) -> Path | None:
    root = _raw_semantic_runtime_root(program_root)
    if root is None or _is_link_or_junction(root) or _has_pending_remove(root):
        return None
    return root


def semantic_runtime_site_packages(program_root: Path | None = None) -> Path | None:
    root = semantic_runtime_root(program_root)
    if root is None:
        return None
    site_dir = root / "site-packages"
    if _is_link_or_junction(site_dir) or _has_pending_remove(site_dir) or not site_dir.is_dir():
        return None
    return site_dir


def _remove_sys_path_entries(target_keys: set[str]) -> bool:
    if not target_keys:
        return False
    removed = False
    kept: list[str] = []
    for entry in sys.path:
        try:
            if entry and _normalize_path_key(entry) in target_keys:
                removed = True
                continue
        except OSError:
            pass
        kept.append(entry)
    if removed:
        sys.path[:] = kept
    return removed


def _program_key(program_root: Path | None) -> str:
    return _normalize_path_key(program_root or Path(__file__).resolve().parents[1])


def _unmount_semantic_runtime_for_program(program_root: Path | None) -> bool:
    with _SEMANTIC_MOUNT_LOCK:
        targets: set[str] = set()
        prog_key = _program_key(program_root)
        popped_sites = set(_MOUNTED_SEMANTIC_BY_PROGRAM.pop(prog_key, ()))
        raw_root = _raw_semantic_runtime_root(program_root)
        if raw_root is not None:
            popped_sites.add(_normalize_path_key(raw_root / "site-packages"))
        still_referenced_sites = {
            s for other_sites in _MOUNTED_SEMANTIC_BY_PROGRAM.values() for s in other_sites
        }
        for site_key in popped_sites:
            if site_key not in still_referenced_sites:
                targets.add(site_key)
                targets.update(_MOUNTED_SEMANTIC_PATHS.pop(site_key, ()))
        still_mounted: set[str] = set()
        for site_key in still_referenced_sites:
            still_mounted.add(site_key)
            still_mounted.update(_MOUNTED_SEMANTIC_PATHS.get(site_key, ()))
        targets -= still_mounted
        removed = _remove_sys_path_entries(targets)
        if removed:
            importlib.invalidate_caches()
        return removed


def unmount_semantic_runtime(program_root: Path | None = None) -> bool:
    with _SEMANTIC_MOUNT_LOCK:
        if program_root is not None:
            return _unmount_semantic_runtime_for_program(program_root)
        targets: set[str] = set()
        for site_key, extra_keys in list(_MOUNTED_SEMANTIC_PATHS.items()):
            targets.add(site_key)
            targets.update(extra_keys)
        raw_root = _raw_semantic_runtime_root(None)
        if raw_root is not None:
            targets.add(_normalize_path_key(raw_root / "site-packages"))
        _MOUNTED_SEMANTIC_PATHS.clear()
        _MOUNTED_SEMANTIC_BY_PROGRAM.clear()
        removed = _remove_sys_path_entries(targets)
        if removed:
            importlib.invalidate_caches()
        return removed


def mount_semantic_runtime(program_root: Path | None = None) -> Path | None:
    with _SEMANTIC_MOUNT_LOCK:
        site_dir = semantic_runtime_site_packages(program_root)
        if site_dir is None:
            _unmount_semantic_runtime_for_program(program_root)
            return None
        prog_key = _program_key(program_root)
        site_str = str(site_dir)
        site_key = _normalize_path_key(site_dir)
        existing_keys = {_normalize_path_key(entry) for entry in sys.path if entry}
        if site_key not in existing_keys:
            has_pth = False
            try:
                has_pth = any(
                    child.suffix.lower() == ".pth" and child.is_file() and not _is_link_or_junction(child)
                    for child in site_dir.iterdir()
                )
            except OSError:
                has_pth = False
            if has_pth:
                site.addsitedir(site_str)
            else:
                sys.path.append(site_str)
            after_keys = {_normalize_path_key(entry) for entry in sys.path if entry}
            added_keys = (after_keys - existing_keys) | {site_key}
            _MOUNTED_SEMANTIC_PATHS[site_key] = added_keys
            _MOUNTED_SEMANTIC_BY_PROGRAM.setdefault(prog_key, set()).add(site_key)
            importlib.invalidate_caches()
        else:
            _MOUNTED_SEMANTIC_PATHS.setdefault(site_key, {site_key})
            _MOUNTED_SEMANTIC_BY_PROGRAM.setdefault(prog_key, set()).add(site_key)
        return site_dir


def semantic_runtime_available(
    program_root: Path | None = None,
    *,
    auto_mount: bool = True,
) -> bool:
    with _SEMANTIC_MOUNT_LOCK:
        raw_root = _raw_semantic_runtime_root(program_root)
        if raw_root is not None and (_has_pending_remove(raw_root) or _has_pending_remove(raw_root / "site-packages")):
            _unmount_semantic_runtime_for_program(program_root)
            return False
        if auto_mount:
            mount_semantic_runtime(program_root)
        elif semantic_runtime_site_packages(program_root) is None:
            _unmount_semantic_runtime_for_program(program_root)
        for pkg in _SEMANTIC_REQUIRED_PACKAGES:
            try:
                if importlib.util.find_spec(pkg) is None:
                    return False
            except (ImportError, ValueError, OSError):
                return False
        return True


def python_executable(program_root: Path, *, windowless: bool = False) -> Path:
    portable = component('pythonw' if windowless else 'python', program_root)
    if portable is not None:
        return portable
    return Path(program_root) / '.venv312' / 'Scripts' / ('pythonw.exe' if windowless else 'python.exe')


def configure_environment():
    import os
    control = package_root()
    if control is None:
        return
    mount_semantic_runtime()
    cache = optional_component('cache', default_rel='cache')
    models = optional_component('models', default_rel='models')
    env_updates: dict[str, Path] = {}
    if cache is not None:
        for directory in (cache, cache / 'tmp'):
            directory.mkdir(parents=True, exist_ok=True)
        env_updates.update({
            'TORCH_HOME': cache / 'torch',
            'TORCHINDUCTOR_CACHE_DIR': cache / 'torchinductor',
            'XDG_CACHE_HOME': cache,
            'TEMP': cache / 'tmp',
            'TMP': cache / 'tmp',
        })
    if models is not None:
        env_updates['HF_HOME'] = models
    for key, value in env_updates.items():
        os.environ[key] = str(value)


def migrate_legacy_control_reference(program_root: Path | None = None) -> dict:
    """Atomically copy a legacy application control-reference into native .jiedu/control.

    Idempotent and read-only toward the old workspace A. Only triggers for
    jiedu-application-v1 when .jiedu/control-reference.json is present.
    """
    program = Path(program_root or Path(__file__).resolve().parents[1]).resolve()
    control = package_root(program)
    if control is None:
        return {"status": "skipped", "reason": "not_packaged"}
    pkg_data = json.loads((control / "package.json").read_text("utf-8-sig"))
    if pkg_data.get("layout") != "jiedu-application-v1":
        return {"status": "skipped", "reason": "not_application_layout"}

    ref_path = control / "control-reference.json"
    if not ref_path.exists() and not _is_link_or_junction(ref_path):
        return {"status": "skipped", "reason": "no_control_reference"}

    from filelock import FileLock

    lock_path = _migration_lock_path(control)
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    with FileLock(str(lock_path), timeout=60):
        # Double-check after acquiring the cross-process lock.
        if not ref_path.exists() and not _is_link_or_junction(ref_path):
            return {"status": "skipped", "reason": "no_control_reference"}

        from .update_quiesce import MAINTENANCE_MESSAGE, read_maintenance

        if read_maintenance(program):
            raise RuntimeError(MAINTENANCE_MESSAGE)

        connected = connected_workspace(control)
        if connected is None:
            return {"status": "skipped", "reason": "no_control_reference"}

        source_control = (connected / ".jiedu" / "control").resolve()
        target_control = _native_control_dir(control, pkg_data)
        if (
            _normalize_path_key(source_control) == _normalize_path_key(target_control)
            or source_control.is_relative_to(target_control)
            or target_control.is_relative_to(source_control)
        ):
            raise ValueError("旧控制目录与目标控制目录路径重叠，拒绝迁移")

        if _has_active_update_stop(source_control, program):
            raise RuntimeError("软件更新正在安全退出，暂不执行控制目录迁移，请等待更新完成后再启动")

        ref_raw_bytes = ref_path.read_bytes()
        ref_data = json.loads(ref_raw_bytes.decode("utf-8-sig"))
        workspace_id = str(ref_data["workspace_id"])

        completed_marker = _is_completed_unfinalized_migration(
            target_control,
            source_control,
            connected,
            workspace_id,
            ref_raw_bytes,
        )
        if completed_marker is not None:
            _retry_windows_fs(ref_path.unlink)
            _cleanup_migration_orphans(control)
            _invalidate_migration_cache(program)
            return {
                "status": "migrated",
                "resumed_finalization": True,
                "from_control": str(source_control),
                "to_control": str(target_control),
                "from_workspace": str(connected.resolve()),
                "workspace_id": workspace_id,
                "expanded_package_workspace": False,
                "copied_files": 0,
                "skipped_runtime": [],
                "migrated_at": completed_marker["migrated_at"],
            }

        target_exists = _validate_target_control_for_migration(target_control)

        # Clean up orphaned staging/displaced directories left by an earlier hard power-off.
        _cleanup_migration_orphans(control)

        staging = control / f"control.migrating-{uuid.uuid4().hex}"
        displaced: Path | None = None
        promoted = False
        expanded_vault = False
        try:
            copied_files, skipped_runtime = _copy_control_tree(source_control, staging)

            kb_path = staging / "knowledge-base.json"
            if kb_path.is_file():
                try:
                    kb_data = json.loads(kb_path.read_text("utf-8-sig"))
                except ValueError:
                    kb_data = None
                if isinstance(kb_data, dict) and kb_data.get("vault_path") == "@package-workspace":
                    kb_data["vault_path"] = str(connected.resolve())
                    kb_path.write_text(
                        json.dumps(kb_data, ensure_ascii=False, indent=2) + "\n",
                        encoding="utf-8",
                        newline="\n",
                    )
                    expanded_vault = True

            migrated_at = datetime.now(timezone.utc).isoformat()
            migrated_record = {
                "format": _MIGRATION_FORMAT,
                "from_control": str(source_control),
                "from_workspace": str(connected.resolve()),
                "workspace_id": workspace_id,
                "migrated_at": migrated_at,
            }
            (staging / _LEGACY_REFERENCE_BACKUP_NAME).write_bytes(ref_raw_bytes)
            (staging / _MIGRATION_MARKER_NAME).write_text(
                json.dumps(migrated_record, ensure_ascii=False, indent=2) + "\n",
                encoding="utf-8",
                newline="\n",
            )

            if target_exists:
                displaced = control / f"control.displaced-{uuid.uuid4().hex}"
                _retry_windows_fs(os.replace, target_control, displaced)
            _retry_windows_fs(os.replace, staging, target_control)
            promoted = True
            _retry_windows_fs(ref_path.unlink)
        except Exception:
            if promoted:
                try:
                    _retry_windows_fs(os.replace, target_control, staging)
                except OSError:
                    pass
            if displaced is not None and displaced.exists() and not target_control.exists():
                try:
                    _retry_windows_fs(os.replace, displaced, target_control)
                except OSError:
                    pass
            _rmtree_staging(staging)
            raise

        if displaced is not None:
            _rmtree_staging(displaced)
        _invalidate_migration_cache(program)

        return {
            "status": "migrated",
            "from_control": str(source_control),
            "to_control": str(target_control),
            "from_workspace": str(connected.resolve()),
            "workspace_id": workspace_id,
            "expanded_package_workspace": expanded_vault,
            "copied_files": copied_files,
            "skipped_runtime": skipped_runtime,
            "migrated_at": migrated_at,
        }


def resolve_migrated_local_data(path: Path | str, program_root: Path | None = None) -> Path:
    """Transparently redirect a legacy KNOWLEDGE_BRIDGE_LOCAL_DATA value after migration.

    Only redirects when ``program_root`` is a migrated ``jiedu-application-v1``
    package whose native ``control/control-migrated.json`` records a ``from_control``
    matching ``path`` (case-insensitive normalized). All other paths—including
    test temporary directories—are returned unchanged.
    """
    resolved_input = _resolve_existing_or_abs(path)
    raw_str = str(path)
    if not raw_str.strip() or not Path(path).parts:
        return resolved_input
    program = _resolve_existing_or_abs(program_root or Path(__file__).resolve().parents[1])
    control = program.parent
    if control.name != ".jiedu":
        return resolved_input

    pkg_marker = control / "package.json"
    pkg_sig = _safe_stat_sig(pkg_marker)
    ref_path = control / "control-reference.json"
    ref_exists = ref_path.exists() or _is_link_or_junction(ref_path)
    if not pkg_sig[0] or ref_exists:
        return resolved_input

    prog_key = _normalize_path_key(program)
    from_key: str | None = None
    native_control: Path | None = None

    with _MIGRATION_CACHE_LOCK:
        cached = _MIGRATION_CACHE.get(prog_key)
        if cached is not None:
            cached_sig, cached_from_key, cached_native = cached
            cached_pkg_sig, cached_ref_exists, cached_marker_sig, cached_native_str, cached_dir_ok = cached_sig
            if cached_pkg_sig == pkg_sig and cached_ref_exists == ref_exists:
                if cached_native_str is None:
                    from_key, native_control = None, None
                    cache_hit = True
                else:
                    candidate_native = Path(cached_native_str)
                    dir_ok = candidate_native.is_dir() and not _is_link_or_junction(candidate_native)
                    marker_sig = _safe_stat_sig(candidate_native / _MIGRATION_MARKER_NAME) if dir_ok else (False, 0, 0, 0)
                    if dir_ok == cached_dir_ok and marker_sig == cached_marker_sig:
                        from_key, native_control = cached_from_key, cached_native
                        cache_hit = True
                    else:
                        cache_hit = False
            else:
                cache_hit = False
        else:
            cache_hit = False

    if not cache_hit:
        native_str: str | None = None
        dir_ok = False
        marker_sig = (False, 0, 0, 0)
        from_key = None
        native_control = None
        transient_io_error = False
        try:
            pkg_data = json.loads(pkg_marker.read_text("utf-8-sig"))
            pkg_fmt_ver = pkg_data.get("format_version") if isinstance(pkg_data, dict) else None
            if (
                isinstance(pkg_data, dict)
                and type(pkg_fmt_ver) is int
                and pkg_fmt_ver == 1
                and pkg_data.get("layout") == "jiedu-application-v1"
                and pkg_data.get("program") == "program"
                and (control / "program").resolve() == program
            ):
                candidate_native = _native_control_dir(control, pkg_data)
                native_str = str(candidate_native)
                dir_ok = candidate_native.is_dir() and not _is_link_or_junction(candidate_native)
                marker_path = candidate_native / _MIGRATION_MARKER_NAME
                marker_sig = _safe_stat_sig(marker_path) if dir_ok else (False, 0, 0, 0)
                if dir_ok and marker_sig[0] and marker_sig[2] <= _MIGRATION_MARKER_MAX_BYTES:
                    marker_data = json.loads(marker_path.read_text("utf-8-sig"))
                    raw_from = marker_data.get("from_control") if isinstance(marker_data, dict) else None
                    if (
                        isinstance(marker_data, dict)
                        and marker_data.get("format") == _MIGRATION_FORMAT
                        and isinstance(raw_from, str)
                        and raw_from.strip()
                    ):
                        from_path = Path(raw_from)
                        if from_path.is_absolute() and ".." not in from_path.parts:
                            norm_from = _resolve_existing_or_abs(from_path)
                            if norm_from != Path(norm_from.anchor):
                                from_key = _normalize_path_key(norm_from)
                                native_control = candidate_native
        except OSError:
            transient_io_error = True
            from_key = None
            native_control = None
        except (ValueError, TypeError, KeyError):
            from_key = None
            native_control = None

        if not transient_io_error:
            with _MIGRATION_CACHE_LOCK:
                if len(_MIGRATION_CACHE) >= _MIGRATION_CACHE_MAX_ENTRIES:
                    _MIGRATION_CACHE.clear()
                _MIGRATION_CACHE[prog_key] = (
                    (pkg_sig, ref_exists, marker_sig, native_str, dir_ok),
                    from_key,
                    native_control,
                )

    if from_key and native_control is not None and _normalize_path_key(resolved_input) == from_key:
        return native_control
    return resolved_input


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser("jiedu-package-layout")
    sub = parser.add_subparsers(dest="cmd", required=True)
    migrate = sub.add_parser("migrate-control")
    migrate.add_argument("--program", default=None)
    args = parser.parse_args(argv)
    if args.cmd == "migrate-control":
        try:
            result = migrate_legacy_control_reference(Path(args.program) if args.program else None)
        except Exception as exc:
            print(str(exc), file=sys.stderr, flush=True)
            return 1
        print(json.dumps(result, ensure_ascii=False), flush=True)
        return 0
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
