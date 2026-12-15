from __future__ import annotations
from contextlib import contextmanager
from contextvars import ContextVar
from pathlib import Path
from ._lazy_paths import lazy_paths
from . import core as _core
from .core import ROOT
from .writer_core import Writer
from .workspace import active_workspace

_OP_SNAPSHOT: ContextVar[dict | None] = ContextVar("jiedu_production_writer_op_snapshot", default=None)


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
    "VAULT": lambda _g: _snap_val("vault", lambda: _core.VAULT),
    "ACCEPTANCE_ROOT": lambda _g: _snap_val("acceptance_root", lambda: _snap_workspace().cache / "production-writer-acceptance"),
    "ACCEPTANCE_VERSIONS": lambda g: _snap_val("acceptance_versions", lambda: Path(g("ACCEPTANCE_ROOT")) / "versions"),
    "REAL_VERSIONS": lambda _g: _snap_val("real_versions", lambda: _snap_workspace().versions / "formal-memory"),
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


def writer(mode="acceptance"):
    with _operation_snapshot():
        if mode=="acceptance":return Writer(Path(_p("ACCEPTANCE_ROOT"))/"vault",Path(_p("ACCEPTANCE_VERSIONS")))
        if mode=="production":return Writer(Path(_p("VAULT")),Path(_p("REAL_VERSIONS")))
        raise ValueError("Writer模式无效")
def preview(relative,title,content,evidence=None,supersedes=None,mode="acceptance",**options):return writer(mode).preview(relative,title,content,evidence,supersedes,**options)
def apply(item,owner_confirmed=False,mode="acceptance",validate=None):return writer(mode).apply(item,owner_confirmed,validate)
def undo(version,owner_confirmed=False,mode="acceptance"):return writer(mode).undo(version,owner_confirmed)
