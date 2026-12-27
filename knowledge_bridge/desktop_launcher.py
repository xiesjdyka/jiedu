"""Independent desktop entry point; Obsidian is only an optional editor."""
from __future__ import annotations
import argparse
import os
from pathlib import Path
import webbrowser
from .bridge_launcher import Launcher
from .bridge_settings import active_console_port
from .package_layout import migrate_legacy_control_reference
from .workspace import PROGRAM_ROOT


def _resolve_browser_port(launcher, result) -> int:
    if isinstance(result, dict):
        port = result.get("port")
        if type(port) is int and 1024 <= port <= 65535:
            return port
    settings = launcher.settings()
    local_data = getattr(launcher, "local_data", None)
    if isinstance(local_data, Path):
        return active_console_port(PROGRAM_ROOT, local_data, settings=settings)
    if isinstance(local_data, str) and local_data.strip():
        return active_console_port(PROGRAM_ROOT, Path(local_data), settings=settings)
    return int(settings["console"]["port"])


def main():
    parser=argparse.ArgumentParser('界渡')
    parser.add_argument('command',nargs='?',default='start',choices=['start','stop','restart'])
    parser.add_argument('--no-open',action='store_true')
    args=parser.parse_args()
    launcher=None
    try:
        if args.command in {"start", "restart"} and not os.environ.get("KNOWLEDGE_BRIDGE_LOCAL_DATA"):
            migrate_legacy_control_reference(PROGRAM_ROOT)
        if args.command in {"start", "restart"}:
            try:
                from .extension_manager import cleanup_pending_removals
                cleanup_pending_removals(PROGRAM_ROOT)
            except Exception:
                pass
        launcher=Launcher(PROGRAM_ROOT)
        result=getattr(launcher,args.command)()
        if args.command!='stop' and not args.no_open:
            webbrowser.open(f"http://127.0.0.1:{_resolve_browser_port(launcher, result)}/")
        return 0
    except Exception as exc:
        if launcher is not None:
            launcher.log(f'Desktop {args.command} failed: {exc}')
        if not args.no_open and os.name=='nt':
            import ctypes
            detail=f'\n\n日志：{launcher.log_path}' if launcher is not None else ''
            ctypes.windll.user32.MessageBoxW(None,f'界渡启动操作未完成：{exc}{detail}','界渡',0x10)
        return 1


if __name__=='__main__':raise SystemExit(main())
