"""Static AST guard against import-time workspace/local path freezing + Batch 1 runtime tests.

The allowlists below track ONLY the remaining unmigrated Batch 2-4 modules.
Batch 1 modules (workspace, _lazy_paths, bridge_settings, provider_config,
claude_extension, local_ai, client_config) MUST stay 100% outside all allowlists.
"""
from __future__ import annotations

import ast
import json
import os
import tempfile
import threading
import types
import unittest
from pathlib import Path
from unittest.mock import patch

from knowledge_bridge import (
    _lazy_paths,
    bridge_settings,
    claude_extension,
    client_config,
    core,
    local_ai,
    provider_config,
    workspace,
)


_PKG_ROOT = Path(__file__).resolve().parents[1] / "knowledge_bridge"

_PATH_SOURCE_FUNCS = frozenset({
    "active_workspace",
    "configured_workspace_root",
    "require_active_workspace",
    "local_path",
    "resolve_workspace_root",
})
_ENV_PATH_KEYS = frozenset({"KNOWLEDGE_BRIDGE_LOCAL_DATA", "KNOWLEDGE_BRIDGE_VAULT"})

# Migrated dynamic exports: NEVER allowed as top-level `from .x import CONST` anywhere.
_MIGRATED_DYNAMIC_EXPORTS: dict[str, frozenset[str]] = {
    "workspace": frozenset({"LOCAL_DATA_ROOT"}),
    "bridge_settings": frozenset({"SETTINGS_PATH"}),
    "provider_config": frozenset({"PATH", "AUDIT"}),
    "claude_extension": frozenset({"BUNDLE"}),
    "local_ai": frozenset({"STATE_PATH"}),
    "client_config": frozenset({"DATA", "BACKUPS", "AUDIT", "PENDING", "VAULT"}),
}

_BATCH1_MODULES = frozenset({
    "workspace",
    "_lazy_paths",
    "bridge_settings",
    "provider_config",
    "claude_extension",
    "local_ai",
    "client_config",
})

# Shrinking allowlists for unmigrated Batch 2-4 modules (zero Batch 1 modules permitted).
_ALLOW_TOP_LEVEL_PATH_CONSTANTS: dict[str, set[str]] = {
    # Batch 2 (root providers)
    "core": {"ACTIVE_INDEX_PATH", "DB_PATH", "GENERATION_ROOT", "MAP_PATH", "STATE_PATH", "VAULT", "_WORKSPACE"},
    "session_manager": {"ARCHIVE_ROOT", "SESSIONS_PATH", "SESSION_ROOT", "_WORKSPACE"},
    # Batch 3 (evidence / session chain)
    "session_archive": {"ATTACHMENT_MANIFEST", "CANONICAL_ROOT", "DISPLAY_CACHE"},
    "manual_extraction": {"PACKAGES", "RESULTS", "STATE", "STORE"},
    "original_archive_import": {"ARCHIVE_ROOT", "STATE_PATH"},
    "hermes_session_adapter": {"STATE"},
    "memory_pipeline": {
        "ATTACHMENT_MANIFEST", "AUDIT_EVENTS", "CANDIDATE_EVENTS",
        "RAW_STORE", "RUNTIME_ROOT", "STAGING_EVENTS",
    },
    "context_retrieval": {"INDEX_META", "INDEX_VECTOR"},
    "live_acceptance": {"PATH"},
    "mcp_audit": {"AUDIT_PATH"},
    # Batch 4 (memory governance / writer chain)
    "memory_control": {"BACKUPS", "DRAFT", "INTERFACE_STATE", "MANIFEST", "PROJECT_ROOT", "RAW_SOURCE", "STATUS_ROOT"},
    "knowledge_base": {"AUDIT_PATH", "CONFIG_PATH", "_DEFAULT_AUDIT_PATH"},
    "core_bootstrap": {"CURRENT", "STORE"},
    "production_writer": {"ACCEPTANCE_ROOT", "ACCEPTANCE_VERSIONS", "REAL_VERSIONS"},
    "ai_access": {"REQUESTS"},
    "chatgpt_adapter": {"STATE_PATH"},
}

_ALLOW_TOP_LEVEL_FROZEN_IMPORTS: dict[str, set[str]] = {
    # Batch 2
    "web": {"MAP_PATH"},
    "watcher": {"VAULT"},
    "knowledge_governance": {"VAULT"},
    # Batch 3
    "session_archive": {"ARCHIVE_ROOT", "SESSIONS_PATH", "VAULT"},
    "manual_extraction": {"ARCHIVE_ROOT", "SESSIONS_PATH"},
    "original_archive_import": {"VAULT"},
    "hermes_session_adapter": {"ARCHIVE_ROOT"},
    "memory_pipeline": {"VAULT"},
    # Batch 4
    "core_bootstrap": {"VAULT"},
    "knowledge_base": {"VAULT"},
    "memory_control": {"VAULT"},
    "production_writer": {"VAULT"},
}

_ALLOW_DEFAULT_ARG_BINDINGS: dict[str, set[tuple[str, str]]] = {
    # Batch 2
    "session_manager": {
        ("_archive_path", "ARCHIVE_ROOT"),
        ("_load", "SESSIONS_PATH"),
        ("_save", "SESSIONS_PATH"),
        ("list_sessions", "SESSIONS_PATH"),
        ("record_bootstrap", "SESSIONS_PATH"),
        ("refresh_memory_context", "SESSIONS_PATH"),
        ("session_append", "ARCHIVE_ROOT"),
        ("session_append", "SESSIONS_PATH"),
        ("session_end", "SESSIONS_PATH"),
        ("session_start", "ARCHIVE_ROOT"),
        ("session_start", "SESSIONS_PATH"),
        ("session_status", "SESSIONS_PATH"),
        ("update_session_metadata", "SESSIONS_PATH"),
    },
    # Batch 3
    "manual_extraction": {
        ("_load", "STATE"),
        ("_messages", "ARCHIVE_ROOT"),
        ("_save", "STATE"),
        ("_sessions", "SESSIONS_PATH"),
        ("export_package", "ARCHIVE_ROOT"),
        ("export_package", "PACKAGES"),
        ("export_package", "SESSIONS_PATH"),
        ("export_package", "STATE"),
        ("import_result", "ARCHIVE_ROOT"),
        ("import_result", "RESULTS"),
        ("import_result", "SESSIONS_PATH"),
        ("import_result", "STATE"),
        ("record_import_failure", "STATE"),
        ("session_state", "SESSIONS_PATH"),
        ("session_state", "STATE"),
        ("set_session_state", "SESSIONS_PATH"),
        ("set_session_state", "STATE"),
        ("status", "ARCHIVE_ROOT"),
        ("status", "SESSIONS_PATH"),
        ("status", "STATE"),
        ("update_review_state", "STATE"),
    },
    "original_archive_import": {
        ("_read_state", "STATE_PATH"),
        ("_read_state_cached", "STATE_PATH"),
        ("_save_state", "STATE_PATH"),
        ("get_session", "STATE_PATH"),
        ("scan", "ARCHIVE_ROOT"),
        ("scan", "STATE_PATH"),
        ("session_records", "STATE_PATH"),
        ("set_status", "STATE_PATH"),
        ("status", "ARCHIVE_ROOT"),
        ("status", "STATE_PATH"),
    },
}


def _expr_uses_eager_path_source(node: ast.AST, tainted: set[str]) -> bool:
    """Detect eager evaluation of path sources, ignoring deferred lambda bodies unless immediately invoked."""
    stack: list[ast.AST] = [node]
    while stack:
        current = stack.pop()
        if isinstance(current, ast.Lambda):
            # Deferred closure body is not executed at import time.
            continue
        if isinstance(current, ast.Call):
            fn = current.func
            if isinstance(fn, ast.Lambda):
                # Immediately invoked lambda IS eager at import time.
                stack.append(fn.body)
                stack.extend(current.args)
                stack.extend(kw.value for kw in current.keywords)
                continue
            fname = (
                fn.id if isinstance(fn, ast.Name)
                else (fn.attr if isinstance(fn, ast.Attribute) else None)
            )
            if fname in _PATH_SOURCE_FUNCS:
                return True
            if (
                fname == "component"
                and current.args
                and isinstance(current.args[0], ast.Constant)
                and current.args[0].value in {"control", "workspace"}
            ):
                return True
            if (
                isinstance(fn, ast.Attribute)
                and fn.attr == "get"
                and current.args
                and isinstance(current.args[0], ast.Constant)
                and current.args[0].value in _ENV_PATH_KEYS
            ):
                return True
        elif isinstance(current, ast.Name) and isinstance(current.ctx, ast.Load) and current.id in tainted:
            return True
        stack.extend(ast.iter_child_nodes(current))
    return False


def _scan_package_import_time_paths(
    pkg_root: Path,
) -> tuple[dict[str, set[str]], dict[str, set[str]], dict[str, set[tuple[str, str]]]]:
    trees: dict[str, ast.Module] = {}
    for path in sorted(pkg_root.rglob("*.py")):
        if "__pycache__" in path.parts:
            continue
        rel = path.relative_to(pkg_root).with_suffix("").as_posix().replace("/", ".")
        if rel.endswith(".__init__"):
            rel = rel[:-9] or "__init__"
        trees[rel] = ast.parse(path.read_text(encoding="utf-8-sig"), filename=str(path))

    module_constants: dict[str, set[str]] = {mod: set() for mod in trees}
    frozen_imports: dict[str, set[str]] = {mod: set() for mod in trees}

    changed = True
    while changed:
        changed = False
        known_exports: dict[str, set[str]] = {mod: set(names) for mod, names in module_constants.items()}
        for mod, names in _MIGRATED_DYNAMIC_EXPORTS.items():
            known_exports.setdefault(mod, set()).update(names)

        for mod, tree in trees.items():
            tainted = set(module_constants[mod]) | set(frozen_imports[mod])
            for stmt in tree.body:
                if isinstance(stmt, ast.ImportFrom) and stmt.level >= 1 and stmt.module:
                    src_mod = stmt.module
                    if src_mod in known_exports:
                        for alias in stmt.names:
                            if alias.name in known_exports[src_mod]:
                                local_name = alias.asname or alias.name
                                if local_name not in frozen_imports[mod]:
                                    frozen_imports[mod].add(local_name)
                                    tainted.add(local_name)
                                    changed = True
                elif isinstance(stmt, (ast.Assign, ast.AnnAssign)):
                    val = stmt.value
                    if val is None:
                        continue
                    if _expr_uses_eager_path_source(val, tainted):
                        targets = stmt.targets if isinstance(stmt, ast.Assign) else [stmt.target]
                        for tgt in targets:
                            for sub in ast.walk(tgt):
                                if isinstance(sub, ast.Name) and isinstance(sub.ctx, ast.Store):
                                    if sub.id not in module_constants[mod]:
                                        module_constants[mod].add(sub.id)
                                        tainted.add(sub.id)
                                        changed = True

    default_bindings: dict[str, set[tuple[str, str]]] = {}
    for mod, tree in trees.items():
        tainted = module_constants[mod] | frozen_imports[mod]
        if not tainted:
            continue
        found: set[tuple[str, str]] = set()
        for node in ast.walk(tree):
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                defaults = list(node.args.defaults) + [x for x in node.args.kw_defaults if x is not None]
                for default_expr in defaults:
                    for sub in ast.walk(default_expr):
                        if isinstance(sub, ast.Name) and isinstance(sub.ctx, ast.Load) and sub.id in tainted:
                            found.add((node.name, sub.id))
        if found:
            default_bindings[mod] = found

    return (
        {m: s for m, s in module_constants.items() if s},
        {m: s for m, s in frozen_imports.items() if s},
        default_bindings,
    )


class ImportTimePathsGuardTests(unittest.TestCase):
    def tearDown(self) -> None:
        workspace._reset_runtime_for_tests(clear_hooks=False)

    def test_ast_guard_matches_shrinking_allowlist_and_excludes_batch1(self):
        # Verify Batch 1 modules are completely removed from all allowlists.
        self.assertTrue(_BATCH1_MODULES.isdisjoint(_ALLOW_TOP_LEVEL_PATH_CONSTANTS.keys()))
        self.assertTrue(_BATCH1_MODULES.isdisjoint(_ALLOW_TOP_LEVEL_FROZEN_IMPORTS.keys()))
        self.assertTrue(_BATCH1_MODULES.isdisjoint(_ALLOW_DEFAULT_ARG_BINDINGS.keys()))

        constants, frozen, defaults = _scan_package_import_time_paths(_PKG_ROOT)
        self.assertEqual(
            _ALLOW_TOP_LEVEL_PATH_CONSTANTS,
            constants,
            "Import-time top-level path constants drifted from Batch 2-4 allowlist",
        )
        self.assertEqual(
            _ALLOW_TOP_LEVEL_FROZEN_IMPORTS,
            frozen,
            "Top-level frozen path imports drifted from Batch 2-4 allowlist",
        )
        self.assertEqual(
            _ALLOW_DEFAULT_ARG_BINDINGS,
            defaults,
            "Default-argument path bindings drifted from Batch 2-4 allowlist",
        )

    def test_ast_guard_self_check_catches_newly_introduced_freezing(self):
        with tempfile.TemporaryDirectory() as tmp:
            fake_pkg = Path(tmp) / "fake_pkg"
            fake_pkg.mkdir()
            (fake_pkg / "bad_mod.py").write_text(
                "from .workspace import LOCAL_DATA_ROOT, local_path\n"
                "FROZEN = local_path('x.json')\n"
                "def fn(p=FROZEN):\n"
                "    return p\n",
                encoding="utf-8",
            )
            constants, frozen, defaults = _scan_package_import_time_paths(fake_pkg)
            self.assertEqual({"bad_mod": {"FROZEN"}}, constants)
            self.assertEqual({"bad_mod": {"LOCAL_DATA_ROOT"}}, frozen)
            self.assertEqual({"bad_mod": {("fn", "FROZEN")}}, defaults)

    def test_lazy_paths_supports_patch_object_patch_multiple_nesting_and_cascade(self):
        mod = types.ModuleType("synthetic_lazy_mod")
        base_holder = {"dir": Path("/default/root")}
        lp = _lazy_paths.lazy_paths(mod.__dict__, {
            "BASE": lambda g: base_holder["dir"],
            "CHILD": lambda g: g("BASE") / "child.json",
        })
        mod._p = lp.get
        mod.__getattr__ = lp.module_getattr
        mod.__dir__ = lp.module_dir

        self.assertEqual(Path("/default/root"), mod.BASE)
        self.assertEqual(Path("/default/root/child.json"), mod.CHILD)
        self.assertFalse(lp.is_overridden("BASE"))
        self.assertIn("BASE", dir(mod))
        with self.assertRaises(AttributeError):
            _ = mod.NON_EXISTENT

        # Dynamic underlying change without patch.
        base_holder["dir"] = Path("/switched/root")
        self.assertEqual(Path("/switched/root/child.json"), mod.CHILD)

        # patch.object cascades BASE -> CHILD, and restores cleanly on exit.
        with patch.object(mod, "BASE", Path("/patched/one")):
            self.assertTrue(lp.is_overridden("BASE"))
            self.assertEqual(Path("/patched/one"), mod._p("BASE"))
            self.assertEqual(Path("/patched/one/child.json"), mod._p("CHILD"))
            # Nested patch overrides CHILD specifically.
            with patch.multiple(mod, BASE=Path("/patched/two"), CHILD=Path("/custom/child.json")):
                self.assertEqual(Path("/patched/two"), mod.BASE)
                self.assertEqual(Path("/custom/child.json"), mod.CHILD)
            self.assertEqual(Path("/patched/one"), mod.BASE)
            self.assertEqual(Path("/patched/one/child.json"), mod.CHILD)

        self.assertFalse(lp.is_overridden("BASE"))
        self.assertEqual(Path("/switched/root"), mod.BASE)
        self.assertEqual(Path("/switched/root/child.json"), mod.CHILD)

    def test_workspace_runtime_pointer_no_split_brain_hooks_and_thread_visibility(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            ws_a = workspace.initialize_workspace(root / "ws-a")
            ws_b = workspace.initialize_workspace(root / "ws-b")
            local_a = root / "local-a"
            local_b = root / "local-b"
            local_a.mkdir()
            local_b.mkdir()
            (local_a / "knowledge-base.json").write_text(
                json.dumps({"vault_path": str(ws_a.root)}), encoding="utf-8"
            )

            events: list[tuple[str | None, str | None, int]] = []
            unregister = workspace.on_workspace_switch(
                lambda prev, cur, gen: events.append((
                    prev.workspace_id if prev else None,
                    cur.workspace_id if cur else None,
                    gen,
                ))
            )
            try:
                with patch.dict(os.environ, {"KNOWLEDGE_BRIDGE_VAULT": "", "KNOWLEDGE_BRIDGE_LOCAL_DATA": str(local_a)}):
                    gen1 = workspace.switch_runtime_workspace(ws_a, local_data=local_a)
                    self.assertEqual(1, gen1)
                    self.assertEqual(ws_a, workspace.runtime_workspace())
                    self.assertEqual(ws_a, workspace.active_workspace())
                    self.assertEqual(local_a.resolve(), workspace.LOCAL_DATA_ROOT)

                    # Pitfall 1: updating knowledge-base.json to ws_b MUST NOT silently move
                    # the pinned runtime pointer away from ws_a ("loaded != configured").
                    (local_a / "knowledge-base.json").write_text(
                        json.dumps({"vault_path": str(ws_b.root)}), encoding="utf-8"
                    )
                    self.assertEqual(ws_b.root.resolve(), workspace.configured_workspace_root())
                    self.assertEqual(ws_a, workspace.active_workspace())

                    # ContextVar override takes precedence in current thread without altering runtime pointer.
                    with workspace.workspace_override(ws_b):
                        self.assertEqual(ws_b, workspace.active_workspace())
                        self.assertEqual(ws_a, workspace.runtime_workspace())
                    self.assertEqual(ws_a, workspace.active_workspace())

                    # Explicit runtime switch advances generation and notifies hooks.
                    gen2 = workspace.switch_runtime_workspace(ws_b, local_data=local_b)
                    self.assertEqual(2, gen2)
                    self.assertEqual(ws_b, workspace.active_workspace())
                    self.assertEqual(local_b.resolve(), workspace.LOCAL_DATA_ROOT)
                    self.assertEqual(
                        [(None, ws_a.workspace_id, 1), (ws_a.workspace_id, ws_b.workspace_id, 2)],
                        events,
                    )

                # Pitfall 9: runtime_workspace_override crosses threads and restores on exit.
                seen_in_thread: dict[str, object] = {}
                with workspace.runtime_workspace_override(ws_a, local_data=local_a):
                    def _worker():
                        seen_in_thread["ws"] = workspace.active_workspace()
                        seen_in_thread["local"] = workspace.LOCAL_DATA_ROOT
                    t = threading.Thread(target=_worker)
                    t.start()
                    t.join(timeout=5)
                self.assertEqual(ws_a, seen_in_thread["ws"])
                self.assertEqual(local_a.resolve(), seen_in_thread["local"])
                self.assertEqual(ws_b, workspace.active_workspace())
            finally:
                unregister()

            # Unregistered hook no longer receives notifications.
            before_len = len(events)
            workspace.switch_runtime_workspace(ws_a)
            self.assertEqual(before_len, len(events))

    def test_runtime_workspace_override_restores_pointers_when_entry_hook_raises(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            ws_a = workspace.initialize_workspace(root / "ws-a")
            ws_b = workspace.initialize_workspace(root / "ws-b")
            local_a = root / "local-a"
            local_b = root / "local-b"
            local_a.mkdir()
            local_b.mkdir()

            workspace.switch_runtime_workspace(ws_a, local_data=local_a, notify=False)
            seen: list[tuple[str | None, str | None, int]] = []
            body_entered = False

            def _flaky_hook(prev, cur, gen):
                seen.append((prev.workspace_id if prev else None, cur.workspace_id if cur else None, gen))
                if cur == ws_b:
                    raise RuntimeError("synthetic entry hook failure")

            unregister = workspace.on_workspace_switch(_flaky_hook)
            try:
                with self.assertRaisesRegex(RuntimeError, "synthetic entry hook failure"):
                    with workspace.runtime_workspace_override(ws_b, local_data=local_b, notify=True):
                        body_entered = True
            finally:
                unregister()

            self.assertFalse(body_entered)
            self.assertEqual(ws_a, workspace.runtime_workspace())
            self.assertEqual(ws_a, workspace.active_workspace())
            self.assertEqual(local_a.resolve(), workspace.LOCAL_DATA_ROOT)
            self.assertEqual(
                [(ws_a.workspace_id, ws_b.workspace_id, 2), (ws_b.workspace_id, ws_a.workspace_id, 3)],
                seen,
            )

    def test_function_local_from_workspace_import_local_data_root_is_dynamic_under_pep562(self):
        from knowledge_bridge import web

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            dir_a = root / "control-a"
            dir_b = root / "control-b"
            dir_c = root / "control-c"
            dir_d = root / "control-d"
            for d in (dir_a, dir_b, dir_c, dir_d):
                d.mkdir()

            # Pattern used inside cli.py (L97/L112) and web.py (L622): function-body `from .workspace import LOCAL_DATA_ROOT`.
            def _read_like_cli_and_web() -> Path:
                from knowledge_bridge.workspace import LOCAL_DATA_ROOT
                return LOCAL_DATA_ROOT

            # Pattern used inside routes/client_access.py (L357): function-body `from ..workspace import local_path`.
            def _read_like_client_access_route() -> Path:
                from knowledge_bridge.workspace import local_path
                return local_path()

            with workspace.local_data_override(dir_a):
                self.assertEqual(dir_a.resolve(), _read_like_cli_and_web())
                self.assertEqual(dir_a.resolve(), _read_like_client_access_route())

            with workspace.local_data_override(dir_b):
                self.assertEqual(dir_b.resolve(), _read_like_cli_and_web())
                self.assertEqual(dir_b.resolve(), _read_like_client_access_route())

            with patch.object(workspace, "LOCAL_DATA_ROOT", dir_c):
                self.assertEqual(dir_c, _read_like_cli_and_web())
                self.assertEqual(dir_c, _read_like_client_access_route())

            # Exercise web._update_service() directly across two distinct local_data overrides.
            captured_roots: list[Path] = []

            class _FakeOnlineUpdate:
                def __init__(self, program_root, local_data_root, **_kwargs):
                    captured_roots.append(local_data_root)

            fake_coord = types.SimpleNamespace(busy=lambda: False, quiesce=lambda: None, resume=lambda: None)
            with patch("knowledge_bridge.online_update.OnlineUpdate", _FakeOnlineUpdate), \
                 patch.object(web.app.state, "update_coordinator", fake_coord, create=True), \
                 patch.object(web, "_online_updater", None):
                with workspace.local_data_override(dir_a):
                    web._update_service()
                web._online_updater = None
                with workspace.local_data_override(dir_d):
                    web._update_service()
            self.assertEqual([dir_a.resolve(), dir_d.resolve()], captured_roots)

    def test_l_family_five_modules_resolve_dynamically_and_preserve_patch_compatibility(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            loc_a = root / "loc-a"
            loc_b = root / "loc-b"
            loc_a.mkdir()
            loc_b.mkdir()

            # 1. bridge_settings: dynamic SETTINGS_PATH & non-frozen default args.
            with workspace.local_data_override(loc_a):
                self.assertEqual(loc_a.resolve() / "bridge-settings.json", bridge_settings.SETTINGS_PATH)
                bridge_settings.save_settings({"console": {"port": 8877}})
                self.assertTrue((loc_a / "bridge-settings.json").is_file())
                self.assertEqual(8877, bridge_settings.load_settings()["console"]["port"])
            with workspace.local_data_override(loc_b):
                self.assertEqual(loc_b.resolve() / "bridge-settings.json", bridge_settings.SETTINGS_PATH)
                self.assertEqual(8765, bridge_settings.load_settings()["console"]["port"])

            # 2. provider_config: dynamic PATH/AUDIT & non-frozen default args.
            with workspace.local_data_override(loc_a):
                self.assertEqual(loc_a.resolve() / "provider-config.json", provider_config.PATH)
                self.assertEqual(loc_a.resolve() / "provider-calls.jsonl", provider_config.AUDIT)
                provider_config.save({"provider_type": "manual-chatgpt"})
                provider_config.record_call({"ok": True})
                self.assertEqual("已配置", provider_config.status()["state"])
                self.assertEqual(1, provider_config.status()["network_calls"])
            with workspace.local_data_override(loc_b):
                self.assertEqual("未配置", provider_config.status()["state"])
                self.assertEqual(0, provider_config.status()["network_calls"])

            # 3. claude_extension: dynamic BUNDLE & identity_bundle_path / replace_bundle / read_bundle.
            cid = "11111111-1111-4111-8111-111111111111"
            with workspace.local_data_override(loc_a):
                self.assertEqual(loc_a.resolve() / "client-config" / "jiedu-claude.mcpb", claude_extension.BUNDLE)
                self.assertEqual(
                    loc_a.resolve() / "client-config" / "claude-identities" / cid / "jiedu-claude.mcpb",
                    claude_extension.identity_bundle_path(cid),
                )
                claude_extension.replace_bundle(b"bundle-a", None)
                self.assertEqual(b"bundle-a", claude_extension.read_bundle())
            with workspace.local_data_override(loc_b):
                self.assertIsNone(claude_extension.read_bundle())

            # 4. local_ai: dynamic STATE_PATH and unused VAULT import removed.
            self.assertFalse(hasattr(local_ai, "VAULT"))
            with workspace.local_data_override(loc_a):
                self.assertEqual(loc_a.resolve() / "local_ai_clients.json", local_ai.STATE_PATH)
                local_ai._save({"clients": {"demo": {"custom": True, "name": "Demo"}}})
                self.assertIn("demo", local_ai._state()["clients"])
            with workspace.local_data_override(loc_b):
                self.assertEqual({"clients": {}}, local_ai._state())

            # 5. client_config: dynamic DATA/BACKUPS/AUDIT/PENDING cascade + VAULT forwarding & patch override.
            with workspace.local_data_override(loc_a):
                self.assertEqual(loc_a.resolve() / "client-config", client_config.DATA)
                self.assertEqual(loc_a.resolve() / "client-config" / "backups", client_config.BACKUPS)
                self.assertEqual(loc_a.resolve() / "client-config" / "audit.jsonl", client_config.AUDIT)
                self.assertEqual(loc_a.resolve() / "client-config" / "pending.json", client_config.PENDING)
                with patch.object(client_config, "DATA", root / "custom-cc"):
                    self.assertEqual(root / "custom-cc" / "backups", client_config.BACKUPS)
                    self.assertEqual(root / "custom-cc" / "audit.jsonl", client_config.AUDIT)
                    self.assertEqual(root / "custom-cc" / "pending.json", client_config.PENDING)

            alt_vault_1 = root / "alt-vault-1"
            alt_vault_2 = root / "alt-vault-2"
            with patch.object(core, "VAULT", alt_vault_1):
                self.assertEqual(alt_vault_1, client_config.VAULT)
                with patch.object(client_config, "VAULT", alt_vault_2):
                    self.assertEqual(alt_vault_2, client_config.VAULT)
                    self.assertEqual(alt_vault_1, core.VAULT)
                self.assertEqual(alt_vault_1, client_config.VAULT)


if __name__ == "__main__":
    unittest.main()
