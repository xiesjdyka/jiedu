"""Absolute-path STDIO entry point; never depends on the caller's cwd."""
from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from knowledge_bridge.cli import main


def _reject_non_stdio_transport(args: list[str]) -> None:
    i = 0
    while i < len(args):
        arg = args[i]
        if arg == '--':
            break
        if arg == '--transport' or (arg.startswith('--tr') and '=' not in arg and '--transport'.startswith(arg)):
            val = args[i + 1] if i + 1 < len(args) else ''
            if val != 'stdio':
                raise SystemExit(f'scripts/mcp_stdio.py 仅允许 stdio 传输，拒绝 {arg} {val}'.strip())
            i += 2
            continue
        if '=' in arg:
            opt, val = arg.split('=', 1)
            if (opt == '--transport' or (opt.startswith('--tr') and '--transport'.startswith(opt))) and val != 'stdio':
                raise SystemExit(f'scripts/mcp_stdio.py 仅允许 stdio 传输，拒绝 {arg}')
        i += 1


if __name__ == '__main__':
    _reject_non_stdio_transport(sys.argv[1:])
    sys.argv = [sys.argv[0], 'mcp', *sys.argv[1:], '--transport', 'stdio']
    main()
