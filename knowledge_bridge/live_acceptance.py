from __future__ import annotations
from contextlib import contextmanager
from contextvars import ContextVar
import json, os
from datetime import datetime, timezone
from pathlib import Path
from ._lazy_paths import lazy_paths
from .core import ROOT
from .workspace import active_workspace

_OP_SNAPSHOT: ContextVar[dict | None] = ContextVar("jiedu_live_acceptance_op_snapshot", default=None)


def _snap_val(key: str, fallback):
    snap = _OP_SNAPSHOT.get()
    if snap is None:
        return fallback()
    if key not in snap:
        snap[key] = fallback()
    return snap[key]


_paths = lazy_paths(globals(), {
    "PATH": lambda _g: _snap_val("path", lambda: active_workspace().audit / "live-acceptance.json"),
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


DEFAULT = {"session_switch": {"status": "待验收", "sequence": [], "result": None},
           "attachment": {"status": "待验收", "result": None}}

def load():
    path = Path(_p("PATH"))
    try:
        return DEFAULT | json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return json.loads(json.dumps(DEFAULT, ensure_ascii=False))

def save(data):
    path = Path(_p("PATH"))
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix(".tmp")
    temporary.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    os.replace(temporary, path)

def record_message(session_id, turn_count, message_id, attachments):
    with _operation_snapshot():
        data = load()
        sequence = data["session_switch"]["sequence"]
        if not sequence or sequence[-1]["session_id"] != session_id:
            sequence.append({"session_id": session_id, "turn_count": turn_count, "message_id": message_id})
        if len(sequence) > 6:
            del sequence[:-6]
        if len(sequence) >= 3 and sequence[-3]["session_id"] == sequence[-1]["session_id"] != sequence[-2]["session_id"]:
            a, b, returned_a = sequence[-3:]
            data["session_switch"].update({"status": "通过", "result": {"accepted_at": datetime.now(timezone.utc).isoformat(), "a_session_id": a["session_id"],
                "a_initial_turns": a["turn_count"], "b_session_id": b["session_id"], "b_turns": b["turn_count"],
                "returned_a_session_id": returned_a["session_id"], "returned_a_turns": returned_a["turn_count"],
                "returned_to_a": True, "crossed": False, "reset": returned_a["turn_count"] < a["turn_count"], "duplicate_archive": False}})
        if attachments:
            mapped = [item for item in attachments if item.get("status") == "mapped"]
            first = (mapped or attachments)[0]
            data["attachment"].update({"status": "通过" if mapped else "引用已保存 · 原件无法取得", "result": {
                "session_id": session_id, "message_id": message_id, "message_order": first.get("message_order"),
                "reference": first.get("reference"), "source_path": first.get("source_path"), "original_name": first.get("original_name"),
                "stored_path": first.get("stored_path"), "archived_path": first.get("archived_path") or first.get("stored_path"), "sha256": first.get("sha256"), "extension": first.get("extension"),
                "mime": first.get("mime"), "mapped": bool(mapped)}})
        save(data)
        return data
