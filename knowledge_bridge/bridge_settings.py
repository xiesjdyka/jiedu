from __future__ import annotations

import json
import os
import socket
import stat
from pathlib import Path

from ._lazy_paths import lazy_paths
from .workspace import local_path


_paths = lazy_paths(globals(), {"SETTINGS_PATH": lambda g: local_path("bridge-settings.json")})
_p, __getattr__, __dir__ = _paths.get, _paths.module_getattr, _paths.module_dir
DEFAULTS = {
    "console": {"host": "127.0.0.1", "port": 8765},
    "mcp": {"mode": "stdio", "host": "127.0.0.1", "port": 8766},
    "weight_boost": {"mode": "manual", "automatic": False, "formal_core_enabled": False, "reminders": True, "turn_threshold": 30,
                     "project_switch_reminder": True, "memory_update_reminder": True},
    "clients": {"codex": {"memory_mode": "readonly","knowledge_access_mode":"normal"}, "hermes": {"memory_mode": "readonly","knowledge_access_mode":"normal"}, "other": {"memory_mode": "readonly","knowledge_access_mode":"normal"}},
    "security": {"knowledge_local_only": True, "public_access": False, "remote_mcp": False,
                 "cloud_sync": False, "public_bind_allowed": False},
    "governance": {
        "extraction_sources": {"chatgpt": True, "hermes": False, "codex": False},
        "owner_trust_mode": False,
    },
    "search": {"index_engine": "auto"},
}


def _merge(base: dict, update: dict) -> dict:
    result = {key: (value.copy() if isinstance(value, dict) else value) for key, value in base.items()}
    for key, value in update.items():
        result[key] = _merge(result.get(key, {}), value) if isinstance(value, dict) and isinstance(result.get(key), dict) else value
    return result


def load_settings(path: Path | None = None) -> dict:
    target = Path(path) if path is not None else _p("SETTINGS_PATH")
    try: return _merge(DEFAULTS, json.loads(target.read_text("utf-8")))
    except (OSError, ValueError): return _merge(DEFAULTS, {})


def validate_settings(data: dict, check_port: bool = False) -> None:
    if data["console"]["host"] != "127.0.0.1" or data["mcp"]["host"] != "127.0.0.1":
        raise ValueError("安全策略拒绝非localhost监听")
    if data["mcp"]["mode"] not in {"stdio", "localhost_http"}: raise ValueError("MCP连接方式无效")
    if not isinstance(data["mcp"]["port"], int) or not 1024 <= data["mcp"]["port"] <= 65535: raise ValueError("MCP端口必须在1024到65535之间")
    port = data["console"]["port"]
    if not isinstance(port, int) or not 1024 <= port <= 65535: raise ValueError("控制台端口必须在1024到65535之间")
    threshold = data["weight_boost"]["turn_threshold"]
    if not isinstance(threshold, int) or not 5 <= threshold <= 999: raise ValueError("提醒轮数必须在5到999之间")
    if not isinstance(data["weight_boost"]["automatic"], bool): raise ValueError("自动权重提升配置无效")
    governance = data.get("governance", {})
    if not isinstance(governance.get("owner_trust_mode"), bool): raise ValueError("Owner信任模式配置无效")
    sources = governance.get("extraction_sources", {})
    if any(not isinstance(sources.get(key), bool) for key in ("chatgpt", "hermes", "codex")):
        raise ValueError("提炼来源配置无效")
    for client in ("codex","hermes","other"):
        if data["clients"][client].get("knowledge_access_mode","normal") not in {"normal","bridge_only"}: raise ValueError("知识访问模式无效")
    if any((not data["security"][key]) for key in ("knowledge_local_only",)) or any(data["security"][key] for key in ("public_access", "remote_mcp", "cloud_sync", "public_bind_allowed")):
        raise ValueError("安全锁定项不可关闭")
    search_cfg = data.get("search", {})
    if not isinstance(search_cfg, dict) or search_cfg.get("index_engine", "auto") not in {"auto", "off"}:
        raise ValueError("检索引擎配置必须为 auto 或 off")
    if check_port:
        with socket.socket() as sock:
            try: sock.bind(("127.0.0.1", port))
            except OSError as exc: raise ValueError(f"端口 {port} 已被占用") from exc


def save_settings(update: dict, path: Path | None = None, check_port: bool = False, owner_confirmed: bool = False) -> dict:
    target = Path(path) if path is not None else _p("SETTINGS_PATH")
    old = load_settings(target); candidate = _merge(old, update); validate_settings(candidate, check_port)
    target.parent.mkdir(parents=True, exist_ok=True); tmp = target.with_suffix(".tmp")
    try:
        tmp.write_text(json.dumps(candidate, ensure_ascii=False, indent=2) + "\n", "utf-8"); os.replace(tmp, target)
    except Exception:
        if tmp.exists(): tmp.unlink()
        raise
    return candidate


def reminder_state(session: dict, settings: dict | None = None) -> dict:
    cfg = (settings or load_settings())["weight_boost"]
    if session.get("memory_mode") != "full": return {"status": "unavailable", "due": False, "turns_since": None}
    last = session.get("last_weight_boost_turn") or 0; turns_since = max(0, session.get("turn_count", 0) - last)
    if session.get("refresh_status") == "refresh_required": status = "waiting"
    elif session.get("refresh_status") == "boosted": status = "boosted"
    elif cfg["reminders"] and turns_since >= cfg["turn_threshold"]: status = "suggested"
    else: status = "normal"
    return {"status": status, "due": status == "suggested", "turns_since": turns_since, "threshold": cfg["turn_threshold"]}


_MAX_RUNTIME_STATE_BYTES = 65536
_INACTIVE_RUNTIME_STATUSES = frozenset({"stopped", "failed", "not_configured"})


def _valid_console_port(value) -> int | None:
    return value if type(value) is int and 1024 <= value <= 65535 else None


def _parse_console_port_str(value: str | None) -> int | None:
    if not isinstance(value, str):
        return None
    text = value.strip()
    if not text or not text.isascii() or not text.isdigit():
        return None
    port = int(text)
    return port if 1024 <= port <= 65535 else None


def _is_link_or_junction(path: Path) -> bool:
    try:
        if path.is_symlink():
            return True
        is_junction = getattr(path, "is_junction", None)
        if callable(is_junction) and is_junction():
            return True
    except OSError:
        return True
    return False


def _norm_resolved_path(value: Path | str) -> str | None:
    if isinstance(value, str):
        if not value.strip():
            return None
        path = Path(value)
    elif isinstance(value, Path):
        if not str(value).strip():
            return None
        path = value
    else:
        return None
    try:
        return os.path.normcase(str(path.expanduser().resolve()))
    except OSError:
        return None


def active_console_port(
    program_root: Path | None = None,
    local_data: Path | None = None,
    *,
    settings: dict | None = None,
) -> int:
    """Return the live Console loopback port if verified active, else configured port."""
    if (
        program_root is None
        and local_data is None
        and os.environ.get("KNOWLEDGE_BRIDGE_PROCESS_ROLE") == "console"
    ):
        env_port = _parse_console_port_str(os.environ.get("KNOWLEDGE_BRIDGE_CONSOLE_PORT"))
        if env_port is not None:
            return env_port

    resolved_local: Path | None = None
    local_is_link = False
    try:
        raw_local = Path(local_data).expanduser() if local_data is not None else local_path()
        local_is_link = _is_link_or_junction(raw_local)
        resolved_local = raw_local.resolve()
    except OSError:
        resolved_local = None

    if resolved_local is not None and not local_is_link:
        if program_root is not None:
            expected_program = _norm_resolved_path(program_root)
        else:
            from .workspace import PROGRAM_ROOT
            expected_program = _norm_resolved_path(PROGRAM_ROOT)
        runtime_dir = resolved_local / "runtime"
        runtime_path = runtime_dir / "bridge-runtime.json"
        if (
            expected_program is not None
            and not _is_link_or_junction(runtime_dir)
            and not _is_link_or_junction(runtime_path)
        ):
            try:
                st = runtime_path.lstat()
                if stat.S_ISREG(st.st_mode) and st.st_size <= _MAX_RUNTIME_STATE_BYTES:
                    with runtime_path.open("rb") as handle:
                        raw = handle.read(_MAX_RUNTIME_STATE_BYTES + 1)
                    if len(raw) <= _MAX_RUNTIME_STATE_BYTES:
                        state = json.loads(raw.decode("utf-8"))
                        if isinstance(state, dict):
                            status = state.get("status")
                            bridge_dir = state.get("bridge_dir")
                            live_port = _valid_console_port(state.get("port"))
                            if (
                                isinstance(status, str)
                                and status
                                and status not in _INACTIVE_RUNTIME_STATUSES
                                and live_port is not None
                                and isinstance(bridge_dir, str)
                                and _norm_resolved_path(bridge_dir) == expected_program
                            ):
                                return live_port
            except (OSError, ValueError, UnicodeError):
                pass

    cfg = settings
    if cfg is None:
        cfg = (
            load_settings(resolved_local / "bridge-settings.json")
            if local_data is not None and resolved_local is not None
            else load_settings()
        )
    console_cfg = cfg.get("console") if isinstance(cfg, dict) else None
    configured = _valid_console_port(console_cfg.get("port") if isinstance(console_cfg, dict) else None)
    return configured if configured is not None else DEFAULTS["console"]["port"]
