"""Static AST guard against import-time workspace/local path freezing + Batch 1-4 runtime tests.

All 21 originally frozen modules, 3 consumer modules (web, watcher, knowledge_governance),
and the workspace.LOCAL_DATA_ROOT root have been migrated. All three AST allowlists MUST
remain strictly empty ({}).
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

import numpy as np

from knowledge_bridge import (
    _lazy_paths,
    ai_access,
    bridge_settings,
    chatgpt_adapter,
    claude_extension,
    client_config,
    context_retrieval,
    core,
    core_bootstrap,
    hermes_session_adapter,
    knowledge_base,
    knowledge_governance,
    live_acceptance,
    local_ai,
    manual_extraction,
    mcp_audit,
    memory_control,
    memory_pipeline,
    original_archive_import,
    production_writer,
    provider_config,
    session_archive,
    session_manager,
    watcher,
    web,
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

# Migrated dynamic exports: NEVER allowed as top-level `from .x import CONST` anywhere in knowledge_bridge/.
_MIGRATED_DYNAMIC_EXPORTS: dict[str, frozenset[str]] = {
    "workspace": frozenset({"LOCAL_DATA_ROOT"}),
    "bridge_settings": frozenset({"SETTINGS_PATH"}),
    "provider_config": frozenset({"PATH", "AUDIT"}),
    "claude_extension": frozenset({"BUNDLE"}),
    "local_ai": frozenset({"STATE_PATH"}),
    "client_config": frozenset({"DATA", "BACKUPS", "AUDIT", "PENDING", "VAULT"}),
    "core": frozenset({
        "_WORKSPACE", "VAULT", "DB_PATH", "STATE_PATH",
        "ACTIVE_INDEX_PATH", "GENERATION_ROOT", "MAP_PATH",
    }),
    "session_manager": frozenset({"_WORKSPACE", "SESSION_ROOT", "SESSIONS_PATH", "ARCHIVE_ROOT"}),
    "web": frozenset({"MAP_PATH"}),
    "watcher": frozenset({"VAULT"}),
    "knowledge_governance": frozenset({"VAULT"}),
    "session_archive": frozenset({"CANONICAL_ROOT", "ATTACHMENT_MANIFEST", "DISPLAY_CACHE", "ARCHIVE_ROOT", "SESSIONS_PATH"}),
    "manual_extraction": frozenset({"STORE", "PACKAGES", "RESULTS", "STATE", "SESSIONS_PATH", "ARCHIVE_ROOT"}),
    "original_archive_import": frozenset({"ARCHIVE_ROOT", "STATE_PATH"}),
    "hermes_session_adapter": frozenset({"STATE", "ARCHIVE_ROOT"}),
    "memory_pipeline": frozenset({
        "VAULT", "RUNTIME_ROOT", "RAW_STORE", "CANDIDATE_EVENTS",
        "STAGING_EVENTS", "ATTACHMENT_MANIFEST", "AUDIT_EVENTS",
    }),
    "context_retrieval": frozenset({"INDEX_META", "INDEX_VECTOR"}),
    "live_acceptance": frozenset({"PATH"}),
    "mcp_audit": frozenset({"AUDIT_PATH"}),
    "memory_control": frozenset({
        "VAULT", "DRAFT", "INTERFACE_STATE", "BACKUPS",
        "MANIFEST", "RAW_SOURCE", "PROJECT_ROOT", "STATUS_ROOT",
    }),
    "knowledge_base": frozenset({"VAULT", "CONFIG_PATH", "AUDIT_PATH"}),
    "core_bootstrap": frozenset({"VAULT", "STORE", "CURRENT"}),
    "production_writer": frozenset({"VAULT", "ACCEPTANCE_ROOT", "ACCEPTANCE_VERSIONS", "REAL_VERSIONS"}),
    "ai_access": frozenset({"REQUESTS"}),
    "chatgpt_adapter": frozenset({"STATE_PATH"}),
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

_BATCH2_MODULES = frozenset({
    "core",
    "session_manager",
    "web",
    "watcher",
    "knowledge_governance",
})

_BATCH3_MODULES = frozenset({
    "session_archive",
    "manual_extraction",
    "original_archive_import",
    "hermes_session_adapter",
    "memory_pipeline",
    "context_retrieval",
    "live_acceptance",
    "mcp_audit",
})

_BATCH4_MODULES = frozenset({
    "memory_control",
    "knowledge_base",
    "core_bootstrap",
    "production_writer",
    "ai_access",
    "chatgpt_adapter",
})

# All 4 batches complete: ZERO import-time path constants, frozen imports, or default-arg bindings permitted.
_ALLOW_TOP_LEVEL_PATH_CONSTANTS: dict[str, set[str]] = {}

_ALLOW_TOP_LEVEL_FROZEN_IMPORTS: dict[str, set[str]] = {}

_ALLOW_DEFAULT_ARG_BINDINGS: dict[str, set[tuple[str, str]]] = {}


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
    def setUp(self) -> None:
        self._saved_hermes_worker = (
            hermes_session_adapter._worker_thread,
            hermes_session_adapter._worker_error,
        )

    def tearDown(self) -> None:
        memory_control._clear_pending_diffs()
        hermes_session_adapter._worker_thread, hermes_session_adapter._worker_error = self._saved_hermes_worker
        workspace._reset_runtime_for_tests(clear_hooks=False)

    def test_ast_guard_zero_import_time_paths_across_entire_package(self):
        # Verify all 4 batches are migrated and all three allowlists are completely empty ({}).
        migrated = _BATCH1_MODULES | _BATCH2_MODULES | _BATCH3_MODULES | _BATCH4_MODULES
        self.assertEqual({}, _ALLOW_TOP_LEVEL_PATH_CONSTANTS)
        self.assertEqual({}, _ALLOW_TOP_LEVEL_FROZEN_IMPORTS)
        self.assertEqual({}, _ALLOW_DEFAULT_ARG_BINDINGS)
        self.assertTrue(migrated.isdisjoint(_ALLOW_TOP_LEVEL_PATH_CONSTANTS.keys()))
        self.assertTrue(migrated.isdisjoint(_ALLOW_TOP_LEVEL_FROZEN_IMPORTS.keys()))
        self.assertTrue(migrated.isdisjoint(_ALLOW_DEFAULT_ARG_BINDINGS.keys()))

        constants, frozen, defaults = _scan_package_import_time_paths(_PKG_ROOT)
        self.assertEqual(
            {},
            constants,
            "All import-time top-level path constants must be zero across knowledge_bridge/",
        )
        self.assertEqual(
            {},
            frozen,
            "All top-level frozen path imports must be zero across knowledge_bridge/",
        )
        self.assertEqual(
            {},
            defaults,
            "All default-argument path bindings must be zero across knowledge_bridge/",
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
                (loc_a / "runtime").mkdir(exist_ok=True)
                (loc_a / "runtime" / "bridge-runtime.json").write_text(
                    json.dumps({"status": "connected", "bridge_dir": str(workspace.PROGRAM_ROOT), "port": 8879}),
                    encoding="utf-8",
                )
                self.assertEqual(8879, bridge_settings.active_console_port())
            with workspace.local_data_override(loc_b):
                self.assertEqual(loc_b.resolve() / "bridge-settings.json", bridge_settings.SETTINGS_PATH)
                self.assertEqual(8765, bridge_settings.load_settings()["console"]["port"])
                self.assertEqual(8765, bridge_settings.active_console_port())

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

    def test_batch2_core_dynamic_paths_dual_patch_hot_path_snapshot_and_switch_hook(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            ws_a = workspace.initialize_workspace(root / "ws-a")
            ws_b = workspace.initialize_workspace(root / "ws-b")
            local_dir = root / "local-data"
            local_dir.mkdir()
            (local_dir / "knowledge-base.json").write_text(
                json.dumps({"vault_path": str(ws_a.root)}), encoding="utf-8"
            )
            (ws_a.knowledge / "alpha.md").write_text("# Alpha\n\nalpha content", encoding="utf-8")
            (ws_a.knowledge / "alpha2.md").write_text("# Alpha2\n\nalpha2 content", encoding="utf-8")
            (ws_b.knowledge / "beta.md").write_text("# Beta\n\nbeta content", encoding="utf-8")

            # 1. Dynamic runtime pointer + Pitfall 1 ("loaded != configured"): writing
            # knowledge-base.json while pinned to ws_a must NOT silently move core.VAULT.
            with patch.dict(os.environ, {"KNOWLEDGE_BRIDGE_VAULT": "", "KNOWLEDGE_BRIDGE_LOCAL_DATA": str(local_dir)}):
                workspace.switch_runtime_workspace(ws_a, local_data=local_dir, notify=True)
                self.assertEqual(ws_a.root, core.VAULT)
                self.assertEqual(ws_a.index_root("formal") / "lancedb", core.DB_PATH)
                self.assertEqual(ws_a.index_root("formal") / "state.json", core.STATE_PATH)
                self.assertEqual(ws_a.index_root("formal") / "active.json", core.ACTIVE_INDEX_PATH)
                self.assertEqual(ws_a.index_root("formal") / "generations", core.GENERATION_ROOT)
                self.assertEqual(ws_a.cache / "vector_map.json", core.MAP_PATH)
                (local_dir / "knowledge-base.json").write_text(
                    json.dumps({"vault_path": str(ws_b.root)}), encoding="utf-8"
                )
                self.assertEqual(ws_b.root.resolve(), workspace.configured_workspace_root())
                self.assertEqual(ws_a.root, core.VAULT)

            # 2. Dual-path patch compatibility: active_workspace patch cascades; single-constant patches win.
            with patch.object(core, "active_workspace", return_value=ws_b):
                self.assertEqual(ws_b.root, core.VAULT)
                self.assertEqual(["03_知识/beta.md"], [core.rel(p) for p in core.scan_files()])
            with patch.object(core, "VAULT", ws_b.root):
                self.assertEqual(["03_知识/beta.md"], [core.rel(p) for p in core.scan_files()])
                self.assertTrue(core.is_allowed(ws_b.knowledge / "beta.md"))
                self.assertFalse(core.is_allowed(ws_a.knowledge / "alpha.md"))
            custom_state = root / "custom-state.json"
            with patch.object(core, "STATE_PATH", custom_state):
                core.save_state({"files": {"03_知识/custom.md": {"hash": "abc", "chunks": 1}}, "last_sync": "now", "last_result": {}})
                self.assertTrue(custom_state.is_file())
                self.assertIn("03_知识/custom.md", core.state()["files"])

            # 3. Hot path scan_files resolves active_workspace once across multiple files.
            workspace._reset_runtime_for_tests(clear_hooks=False)
            calls = {"n": 0}

            def _counting_ws():
                calls["n"] += 1
                return ws_a

            with patch.object(core, "active_workspace", side_effect=_counting_ws):
                scanned = core.scan_files()
            self.assertEqual(2, len(scanned))
            self.assertEqual(1, calls["n"])

            # 3b. On-demand lazy snapshot: patching only core.VAULT never touches active_workspace().
            with patch.object(core, "VAULT", ws_b.root), \
                 patch.object(core, "active_workspace", side_effect=AssertionError("must not read host workspace")):
                self.assertEqual(["03_知识/beta.md"], [core.rel(p) for p in core.scan_files()])

            # 4. Single-operation snapshot in rebuild_index prevents mid-operation switch tearing.
            workspace.switch_runtime_workspace(ws_a, notify=True)
            switched_mid_rebuild = {"done": False}

            def _fake_embed_and_switch(texts, **_kw):
                if not switched_mid_rebuild["done"]:
                    switched_mid_rebuild["done"] = True
                    workspace.switch_runtime_workspace(ws_b, notify=True)
                return np.asarray([[float(i + 1), 0.0, 0.0, 1.0] for i, _ in enumerate(texts)], dtype="float32")

            with patch.object(core, "embed", side_effect=_fake_embed_and_switch):
                rebuilt = core.rebuild_index(operation="test_snapshot_isolation")
            self.assertEqual("rebuilt", rebuilt["status"])
            self.assertEqual(ws_b, workspace.active_workspace())
            # Generation pointer and state MUST have been written strictly to ws_a, never torn into ws_b.
            self.assertTrue((ws_a.index_root("formal") / "active.json").is_file())
            self.assertFalse((ws_b.index_root("formal") / "active.json").exists())
            desc_a = json.loads((ws_a.index_root("formal") / "active.json").read_text("utf-8"))
            self.assertEqual(ws_a.workspace_id, desc_a["workspace_id"])

            # 4b. Single-operation snapshot in _sync_locked prevents mid-operation switch tearing.
            workspace.switch_runtime_workspace(ws_a, notify=True)
            (ws_a.knowledge / "alpha3.md").write_text("# Alpha3\n\nalpha3 incremental content", encoding="utf-8")
            switched_mid_sync = {"done": False}

            def _fake_sync_embed(texts, **_kw):
                if not switched_mid_sync["done"]:
                    switched_mid_sync["done"] = True
                    workspace.switch_runtime_workspace(ws_b, notify=True)
                return np.asarray([[float(i + 1), 0.0, 0.0, 1.0] for i, _ in enumerate(texts)], dtype="float32")

            with patch.object(core, "embed", side_effect=_fake_sync_embed):
                synced = core._sync_locked(paths=["03_知识/alpha3.md"], operation="test_sync_snapshot")
            self.assertEqual("incremental_synced", synced["status"])
            self.assertEqual(ws_b, workspace.active_workspace())
            self.assertTrue((ws_a.audit / "index-incremental.jsonl").is_file())
            self.assertFalse((ws_b.audit / "index-incremental.jsonl").exists())
            with workspace.runtime_workspace_override(ws_a):
                self.assertIn("03_知识/alpha3.md", core.state()["files"])

            # 4c. Single-operation snapshot in search_detailed keeps retrieval pinned to ws_a across embed().
            workspace.switch_runtime_workspace(ws_a, notify=True)
            switched_mid_search = {"done": False}

            def _fake_search_embed(texts, **_kw):
                if not switched_mid_search["done"]:
                    switched_mid_search["done"] = True
                    workspace.switch_runtime_workspace(ws_b, notify=True)
                return np.asarray([[1.0, 0.0, 0.0, 1.0] for _ in texts], dtype="float32")

            with patch.object(core, "embed", side_effect=_fake_search_embed):
                detailed = core.search_detailed("alpha3", limit=5, include_context=False)
            self.assertEqual(ws_b, workspace.active_workspace())
            self.assertTrue(any(r["source_path"] == "03_知识/alpha3.md" for r in detailed["results"]))
            self.assertFalse(any(r["source_path"] == "03_知识/beta.md" for r in detailed["results"]))

            # 5. Switch hook clears _freshness_cache & _file_hash_cache idempotently without deadlock.
            workspace.switch_runtime_workspace(ws_a, notify=True)
            core.index_freshness(max_age_seconds=60.0)
            self.assertIsNotNone(core._freshness_cache)
            workspace.switch_runtime_workspace(ws_b, notify=True)
            self.assertIsNone(core._freshness_cache)
            self.assertEqual({}, core._file_hash_cache)
            # Idempotent second switch with already-empty cache succeeds cleanly.
            workspace.switch_runtime_workspace(ws_b, notify=True)
            self.assertIsNone(core._freshness_cache)

    def test_batch2_session_manager_dynamic_paths_and_none_defaults(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            ws_a = workspace.initialize_workspace(root / "ws-a")
            ws_b = workspace.initialize_workspace(root / "ws-b")

            with workspace.runtime_workspace_override(ws_a):
                self.assertEqual(ws_a.state, session_manager.SESSION_ROOT)
                self.assertEqual(ws_a.sessions_state, session_manager.SESSIONS_PATH)
                self.assertEqual(ws_a.raw_message_store, session_manager.ARCHIVE_ROOT)
                session_manager.session_start("s-a", "codex", "codex", memory_mode="full", session_title="A1")
                session_manager.session_append(
                    "s-a", "m1", "user", "hello A", "2026-12-14T10:00:00Z", materialize_archive=False
                )
                session_manager.update_session_metadata("s-a", session_title="A2")
                session_manager.record_bootstrap("s-a", version="v1")
                session_manager.refresh_memory_context("s-a", supports_push=True)
                ended = session_manager.session_end("s-a")
                self.assertEqual("A2", ended["session_title"])
                self.assertEqual(1, len(session_manager.list_sessions()))
                self.assertTrue(ws_a.sessions_state.is_file())
                self.assertFalse(ws_b.sessions_state.exists())

            with workspace.runtime_workspace_override(ws_b):
                self.assertEqual([], session_manager.list_sessions())
                session_manager.session_start("s-b", "codex", "codex", memory_mode="full")
                self.assertEqual(["s-b"], [r["session_id"] for r in session_manager.list_sessions()])
                self.assertTrue(ws_b.sessions_state.is_file())

            # Dual-path patch: active_workspace patch AND single-constant SESSIONS_PATH/ARCHIVE_ROOT patch.
            with patch.object(session_manager, "active_workspace", return_value=ws_b):
                self.assertEqual(ws_b.state, session_manager.SESSION_ROOT)
                self.assertEqual(ws_b.sessions_state, session_manager.SESSIONS_PATH)
                self.assertEqual(ws_b.raw_message_store, session_manager.ARCHIVE_ROOT)
                self.assertEqual(["s-b"], [r["session_id"] for r in session_manager.list_sessions()])

            # Single-snapshot anti-tearing in session_append: _WORKSPACE is resolved ONCE for both
            # default_state and default_archive even if a workspace switch happens immediately after.
            ws_snap_calls = {"n": 0}

            def _switching_ws():
                ws_snap_calls["n"] += 1
                return ws_a if ws_snap_calls["n"] == 1 else ws_b

            with patch.object(session_manager, "active_workspace", side_effect=_switching_ws):
                appended = session_manager.session_append(
                    "s-a", "m2", "user", "single snapshot msg", "2026-12-14T10:02:00Z", materialize_archive=False
                )
            self.assertTrue(appended["saved"])
            self.assertEqual(1, ws_snap_calls["n"])
            self.assertTrue(session_manager._archive_path("s-a", ws_a.raw_message_store).is_file())
            self.assertFalse(session_manager._archive_path("s-a", ws_b.raw_message_store).exists())

            custom_state = root / "custom-sessions.json"
            custom_archive = root / "custom-raw"
            with patch.object(session_manager, "SESSIONS_PATH", custom_state), \
                 patch.object(session_manager, "ARCHIVE_ROOT", custom_archive):
                session_manager.session_start("s-custom", "codex", "codex", memory_mode="full")
                session_manager.session_append(
                    "s-custom", "mc1", "user", "custom msg", "2026-12-14T10:05:00Z", materialize_archive=False
                )
                self.assertTrue(custom_state.is_file())
                self.assertTrue(session_manager._archive_path("s-custom").is_file())
                self.assertEqual("s-custom", session_manager.session_status("s-custom")["session_id"])

            # Explicit custom state_path != default skips L0 materialize cleanly.
            isolated_state = root / "isolated-sessions.json"
            isolated_archive = root / "isolated-raw"
            with workspace.runtime_workspace_override(ws_a):
                session_manager.session_start("s-iso", "codex", "codex", memory_mode="full", state_path=isolated_state)
                with patch("knowledge_bridge.session_archive.materialize", side_effect=AssertionError("must not materialize")):
                    res = session_manager.session_append(
                        "s-iso", "mi1", "user", "isolated", "2026-12-14T10:06:00Z",
                        state_path=isolated_state, archive_root=isolated_archive, materialize_archive=True,
                    )
                self.assertTrue(res["saved"])
                self.assertNotIn("l0_archive", res)

    def test_batch2_web_facade_watcher_and_knowledge_governance_forwarding(self):
        from fastapi.routing import APIRoute
        from knowledge_bridge.routes import knowledge_base as routes_kb

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            ws_a = workspace.initialize_workspace(root / "ws-a")
            ws_b = workspace.initialize_workspace(root / "ws-b")
            (ws_a.projects / "项目甲").mkdir(parents=True, exist_ok=True)
            (ws_b.projects / "项目乙").mkdir(parents=True, exist_ok=True)

            (ws_a.cache / "vector_map.json").write_text(
                json.dumps([{"chunk_id": "c-a", "source_path": "03_知识/a.md", "x": 1.0, "y": 2.0}], ensure_ascii=False),
                encoding="utf-8",
            )
            (ws_b.cache / "vector_map.json").write_text(
                json.dumps([{"chunk_id": "c-b", "source_path": "03_知识/b.md", "x": 3.0, "y": 4.0}], ensure_ascii=False),
                encoding="utf-8",
            )
            custom_map = root / "custom_vector_map.json"
            custom_map.write_text(
                json.dumps([{"chunk_id": "c-custom", "source_path": "03_知识/custom.md", "x": 9.0, "y": 9.0}], ensure_ascii=False),
                encoding="utf-8",
            )

            # 1. web Facade __getattr__ / __dir__ + routes/knowledge_base.py w.MAP_PATH (unpatched & patched).
            self.assertIn("MAP_PATH", dir(web))
            self.assertEqual(275, sum(1 for r in web.app.routes if isinstance(r, APIRoute)))
            with patch.object(web, "all_rows", return_value=[]):
                with workspace.runtime_workspace_override(ws_a):
                    self.assertEqual(ws_a.cache / "vector_map.json", web.MAP_PATH)
                    vm_a = routes_kb.vector_map()
                    self.assertEqual("ready", vm_a["status"])
                    self.assertEqual(["c-a"], [p["chunk_id"] for p in vm_a["points"]])
                with workspace.runtime_workspace_override(ws_b):
                    self.assertEqual(ws_b.cache / "vector_map.json", web.MAP_PATH)
                    vm_b = routes_kb.vector_map()
                    self.assertEqual(["c-b"], [p["chunk_id"] for p in vm_b["points"]])
                    with patch.object(web, "MAP_PATH", custom_map):
                        self.assertEqual(custom_map, web.MAP_PATH)
                        self.assertEqual(ws_b.cache / "vector_map.json", core.MAP_PATH)
                        vm_custom = routes_kb.vector_map()
                        self.assertEqual(["c-custom"], [p["chunk_id"] for p in vm_custom["points"]])
                    # After exiting patch.object(web, "MAP_PATH", ...), dynamic forwarding resumes cleanly.
                    self.assertEqual(ws_b.cache / "vector_map.json", web.MAP_PATH)

            # 2. watcher.VAULT & knowledge_governance.VAULT follow runtime switch, core patch, and direct patch.
            with workspace.runtime_workspace_override(ws_a):
                self.assertEqual(ws_a.root, watcher.VAULT)
                self.assertEqual(ws_a.root, knowledge_governance.VAULT)
                self.assertEqual("03_知识/note.md", watcher._relative(ws_a.knowledge / "note.md").as_posix())
                self.assertEqual(["项目甲"], knowledge_governance._project_names())
            with workspace.runtime_workspace_override(ws_b):
                self.assertEqual(ws_b.root, watcher.VAULT)
                self.assertEqual(ws_b.root, knowledge_governance.VAULT)
                self.assertEqual("03_知识/note.md", watcher._relative(ws_b.knowledge / "note.md").as_posix())
                self.assertEqual(["项目乙"], knowledge_governance._project_names())
                with patch.object(watcher, "VAULT", ws_a.root):
                    self.assertEqual("03_知识/note.md", watcher._relative(ws_a.knowledge / "note.md").as_posix())
                with patch.object(knowledge_governance, "VAULT", ws_a.root):
                    self.assertEqual(["项目甲"], knowledge_governance._project_names())
                with patch.object(core, "VAULT", ws_a.root):
                    self.assertEqual(ws_a.root, watcher.VAULT)
                    self.assertEqual(ws_a.root, knowledge_governance.VAULT)
                    self.assertEqual("03_知识/note.md", watcher._relative(ws_a.knowledge / "note.md").as_posix())
                    self.assertEqual(["项目甲"], knowledge_governance._project_names())

    def test_batch3_session_archive_dynamic_forwarding_snapshot_and_switch_hook(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            ws_a = workspace.initialize_workspace(root / "ws-a")
            ws_b = workspace.initialize_workspace(root / "ws-b")
            (ws_a.projects / "项目甲").mkdir(parents=True, exist_ok=True)
            (ws_b.projects / "项目乙").mkdir(parents=True, exist_ok=True)

            # 1. Runtime switch dynamically updates all session_archive lazy paths and forwarded constants.
            with workspace.runtime_workspace_override(ws_a):
                self.assertEqual(ws_a.raw_archive, session_archive.CANONICAL_ROOT)
                self.assertEqual(ws_a.state / "attachments" / "manifest.jsonl", session_archive.ATTACHMENT_MANIFEST)
                self.assertEqual(ws_a.cache / "archive-display.json", session_archive.DISPLAY_CACHE)
                self.assertEqual(ws_a.sessions_state, session_archive.SESSIONS_PATH)
                self.assertEqual(ws_a.raw_message_store, session_archive.ARCHIVE_ROOT)
                self.assertFalse(hasattr(session_archive, "VAULT"))
                # Populate display cache and session index cache for ws_a.
                session_archive.rebuild_archive_display_cache()
                session_archive._display_cache()
                session_archive._canonical_session_index()
                self.assertIn(str(ws_a.cache / "archive-display.json"), session_archive._DISPLAY_CACHE_MEM)
                self.assertIn(str(ws_a.raw_archive), session_archive._SESSION_INDEX_CACHE)

            # 2. Switch hook idempotently clears module caches without holding locks across external calls.
            workspace.switch_runtime_workspace(ws_a, notify=False)
            with workspace.runtime_workspace_override(ws_a):
                session_archive._display_cache()
                self.assertTrue(session_archive._DISPLAY_CACHE_MEM)
            workspace.switch_runtime_workspace(ws_b, notify=True)
            self.assertEqual({}, session_archive._DISPLAY_CACHE_MEM)
            self.assertEqual({}, session_archive._SESSION_INDEX_CACHE)
            self.assertEqual({}, session_archive._SESSIONS_STATE_CACHE)
            workspace.switch_runtime_workspace(ws_b, notify=True)
            self.assertEqual({}, session_archive._DISPLAY_CACHE_MEM)

            # 3. Cascade from session_manager + direct override on session_archive.
            custom_sessions = root / "custom-sessions.json"
            custom_raw = root / "custom-raw"
            direct_sessions = root / "direct-sessions.json"
            with workspace.runtime_workspace_override(ws_b):
                with patch.object(session_manager, "SESSIONS_PATH", custom_sessions), \
                     patch.object(session_manager, "ARCHIVE_ROOT", custom_raw):
                    self.assertEqual(custom_sessions, session_archive.SESSIONS_PATH)
                    self.assertEqual(custom_raw, session_archive.ARCHIVE_ROOT)
                    with patch.object(session_archive, "SESSIONS_PATH", direct_sessions):
                        self.assertEqual(direct_sessions, session_archive.SESSIONS_PATH)
                        self.assertEqual(custom_sessions, session_manager.SESSIONS_PATH)

            # 4. Single-snapshot anti-tearing in rebuild_archive_display_cache.
            calls = {"n": 0}

            def _flip_ws():
                calls["n"] += 1
                return ws_a if calls["n"] == 1 else ws_b

            with patch.object(session_archive, "active_workspace", side_effect=_flip_ws):
                result = session_archive.rebuild_archive_display_cache()
            self.assertEqual(1, calls["n"])
            self.assertEqual(str(ws_a.cache / "archive-display.json"), result["path"])
            self.assertTrue((ws_a.cache / "archive-display.json").is_file())
            self.assertFalse((ws_b.cache / "archive-display.json").exists())

            # 5. Lazy on-demand: direct patch of DISPLAY_CACHE never calls active_workspace.
            custom_display = root / "isolated-display.json"
            custom_display.write_text(json.dumps({"sessions": {"s1": {"display_title": "T"}}}), encoding="utf-8")
            with patch.object(session_archive, "DISPLAY_CACHE", custom_display), \
                 patch.object(session_archive, "active_workspace", side_effect=AssertionError("must not read workspace")):
                self.assertEqual({"s1": {"display_title": "T"}}, session_archive._display_cache())

    def test_batch3_manual_extraction_and_original_archive_import_defaults_and_snapshots(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            ws_a = workspace.initialize_workspace(root / "ws-a")
            ws_b = workspace.initialize_workspace(root / "ws-b")

            # Seed one owner markdown master in ws_a and another in ws_b.
            (ws_a.raw_archive / "ChatGPT_alpha.md").write_text("# Alpha\n\n## USER\nhello alpha\n", encoding="utf-8")
            (ws_b.raw_archive / "ChatGPT_beta.md").write_text("# Beta\n\n## USER\nhello beta\n", encoding="utf-8")
            self.assertFalse(hasattr(original_archive_import, "VAULT"))

            # 1. Default args (None) dynamically follow runtime_workspace_override.
            with workspace.runtime_workspace_override(ws_a):
                self.assertEqual(ws_a.queues / "manual-chatgpt-extraction", manual_extraction.STORE)
                self.assertEqual(ws_a.queues / "manual-chatgpt-extraction" / "packages", manual_extraction.PACKAGES)
                self.assertEqual(ws_a.queues / "manual-chatgpt-extraction" / "results", manual_extraction.RESULTS)
                self.assertEqual(ws_a.queues / "manual-chatgpt-extraction" / "state.json", manual_extraction.STATE)
                self.assertEqual(ws_a.sessions_state, manual_extraction.SESSIONS_PATH)
                self.assertEqual(ws_a.raw_message_store, manual_extraction.ARCHIVE_ROOT)
                res_a = original_archive_import.scan()
                self.assertEqual(1, res_a["count"])
                self.assertEqual("Alpha", res_a["records"][0]["title"])
                self.assertTrue((ws_a.state / "original-archive-imports.json").is_file())

            with workspace.runtime_workspace_override(ws_b):
                res_b = original_archive_import.scan()
                self.assertEqual(1, res_b["count"])
                self.assertEqual("Beta", res_b["records"][0]["title"])
                self.assertTrue((ws_b.state / "original-archive-imports.json").is_file())
                # Verify switch hook clears original_archive_import caches.
                self.assertTrue(original_archive_import._STATE_CACHE)

            workspace.switch_runtime_workspace(ws_a, notify=True)
            self.assertEqual({}, original_archive_import._STATE_CACHE)
            self.assertEqual({}, original_archive_import._RECORDS_CACHE)

            # 2. Cascade: STORE -> PACKAGES/RESULTS/STATE, session_manager -> manual_extraction.
            custom_store = root / "custom-store"
            custom_archive = root / "custom-sm-archive"
            direct_archive = root / "direct-me-archive"
            with patch.object(manual_extraction, "STORE", custom_store), \
                 patch.object(manual_extraction, "active_workspace", side_effect=AssertionError("must not read workspace")):
                self.assertEqual(custom_store / "packages", manual_extraction.PACKAGES)
                self.assertEqual(custom_store / "results", manual_extraction.RESULTS)
                self.assertEqual(custom_store / "state.json", manual_extraction.STATE)
            with patch.object(session_manager, "ARCHIVE_ROOT", custom_archive):
                self.assertEqual(custom_archive, manual_extraction.ARCHIVE_ROOT)
                with patch.object(manual_extraction, "ARCHIVE_ROOT", direct_archive):
                    self.assertEqual(direct_archive, manual_extraction.ARCHIVE_ROOT)
                    self.assertEqual(custom_archive, session_manager.ARCHIVE_ROOT)

            # 3. Single-snapshot anti-tearing in manual_extraction.record_import_failure & original_archive_import.set_status.
            me_state_a = ws_a.queues / "manual-chatgpt-extraction" / "state.json"
            me_state_a.parent.mkdir(parents=True, exist_ok=True)
            me_state_a.write_text(
                json.dumps({"packages": {"pkg1": {"package_id": "pkg1", "status": "等待ChatGPT处理"}}, "processed_messages": [], "session_states": {}}),
                encoding="utf-8",
            )
            me_calls = {"n": 0}

            def _flip_me_ws():
                me_calls["n"] += 1
                return ws_a if me_calls["n"] == 1 else ws_b

            with patch.object(manual_extraction, "active_workspace", side_effect=_flip_me_ws):
                manual_extraction.record_import_failure({"package_id": "pkg1"}, "boom")
            self.assertEqual(1, me_calls["n"])
            self.assertEqual("导入失败", json.loads(me_state_a.read_text("utf-8"))["packages"]["pkg1"]["status"])
            self.assertFalse((ws_b.queues / "manual-chatgpt-extraction" / "state.json").exists())

            oai_calls = {"n": 0}

            def _flip_oai_ws():
                oai_calls["n"] += 1
                return ws_a if oai_calls["n"] == 1 else ws_b

            sid_a = res_a["records"][0]["session_id"]
            with patch.object(original_archive_import, "active_workspace", side_effect=_flip_oai_ws):
                updated = original_archive_import.set_status(sid_a, "已归档", sync_extraction=False)
            self.assertEqual(1, oai_calls["n"])
            self.assertEqual("已归档", updated["status"])
            saved_a = json.loads((ws_a.state / "original-archive-imports.json").read_text("utf-8"))
            self.assertEqual("已归档", saved_a["records"][sid_a]["status"])

            # 4. Lazy on-demand: direct STATE patch never triggers active_workspace.
            direct_state = root / "direct-me-state.json"
            with patch.object(manual_extraction, "STATE", direct_state), \
                 patch.object(manual_extraction, "active_workspace", side_effect=AssertionError("must not read workspace")):
                self.assertEqual({"packages": {}, "processed_messages": [], "session_states": {}}, manual_extraction._load())

    def test_batch3_hermes_memory_pipeline_and_leaf_modules_snapshots_and_threads(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            ws_a = workspace.initialize_workspace(root / "ws-a")
            ws_b = workspace.initialize_workspace(root / "ws-b")

            # 1. hermes_session_adapter: dynamic paths, cascade, single-snapshot & thread-local iteration snapshot.
            with workspace.runtime_workspace_override(ws_a):
                self.assertEqual(ws_a.sync / "hermes-adapter.json", hermes_session_adapter.STATE)
                self.assertEqual(ws_a.raw_message_store, hermes_session_adapter.ARCHIVE_ROOT)
            custom_sm_archive = root / "sm-archive-for-hermes"
            with patch.object(session_manager, "ARCHIVE_ROOT", custom_sm_archive):
                self.assertEqual(custom_sm_archive, hermes_session_adapter.ARCHIVE_ROOT)

            # Worker thread runs hermes.run() with a failing sync_once; outer _load/_save must stay on ws_a snapshot
            # even if workspace flips during sync_once, without relying on cross-thread ContextVar inheritance.
            old_worker, old_error = (
                hermes_session_adapter._worker_thread,
                hermes_session_adapter._worker_error,
            )
            try:
                workspace.switch_runtime_workspace(ws_a, notify=False)
                (ws_a.sync / "hermes-adapter.json").write_text(
                    json.dumps({"cursor": 7, "status": "watching"}), encoding="utf-8"
                )
                stop = threading.Event()
                flip_calls = {"n": 0}

                def _flip_hermes_ws():
                    flip_calls["n"] += 1
                    return ws_a if flip_calls["n"] == 1 else ws_b

                def _failing_sync(_db):
                    # Trigger snapshot resolution inside the worker thread iteration, then fail.
                    _ = hermes_session_adapter._load()
                    stop.set()
                    raise RuntimeError("synthetic outer failure")

                with patch.object(hermes_session_adapter, "active_workspace", side_effect=_flip_hermes_ws), \
                     patch.object(hermes_session_adapter, "sync_once", side_effect=_failing_sync), \
                     self.assertLogs(hermes_session_adapter._logger, level="ERROR"):
                    worker = threading.Thread(target=hermes_session_adapter.run, args=(0.01, stop, "unused.db"))
                    worker.start()
                    worker.join(3)
                    self.assertFalse(worker.is_alive())
                self.assertEqual(1, flip_calls["n"])
                err_a = json.loads((ws_a.sync / "hermes-adapter.json").read_text("utf-8"))
                self.assertEqual("error", err_a["status"])
                self.assertEqual(7, err_a["cursor"])
                self.assertFalse((ws_b.sync / "hermes-adapter.json").exists())

                # Two-iteration worker loop across runtime workspace switch: iter 1 reads ws_a,
                # switching runtime pointer causes iter 2 on the same worker thread to read ws_b.
                (ws_a.sync / "hermes-adapter.json").write_text(
                    json.dumps({"cursor": 11, "status": "watching"}), encoding="utf-8"
                )
                (ws_b.sync / "hermes-adapter.json").write_text(
                    json.dumps({"cursor": 22, "status": "watching"}), encoding="utf-8"
                )
                workspace.switch_runtime_workspace(ws_a, notify=False)
                stop2 = threading.Event()
                iter1_done = threading.Event()
                switched = threading.Event()
                seen_iters: list[tuple[Path, int]] = []

                def _two_iter_sync(_db):
                    seen_iters.append((Path(hermes_session_adapter.STATE), hermes_session_adapter._load()["cursor"]))
                    if len(seen_iters) == 1:
                        iter1_done.set()
                        self.assertTrue(switched.wait(3))
                    else:
                        stop2.set()
                    return {"last_error": None}

                with patch.object(hermes_session_adapter, "sync_once", side_effect=_two_iter_sync):
                    worker2 = threading.Thread(target=hermes_session_adapter.run, args=(0.01, stop2, "unused.db"))
                    worker2.start()
                    self.assertTrue(iter1_done.wait(3))
                    workspace.switch_runtime_workspace(ws_b, notify=True)
                    switched.set()
                    worker2.join(3)
                    self.assertFalse(worker2.is_alive())
                self.assertEqual(
                    [
                        (ws_a.sync / "hermes-adapter.json", 11),
                        (ws_b.sync / "hermes-adapter.json", 22),
                    ],
                    seen_iters,
                )
            finally:
                hermes_session_adapter._worker_thread = old_worker
                hermes_session_adapter._worker_error = old_error
            self.assertIs(old_worker, hermes_session_adapter._worker_thread)
            self.assertEqual(old_error, hermes_session_adapter._worker_error)

            # Direct STATE patch never touches active_workspace.
            direct_hermes = root / "direct-hermes.json"
            with patch.object(hermes_session_adapter, "STATE", direct_hermes), \
                 patch.object(hermes_session_adapter, "active_workspace", side_effect=AssertionError("must not read workspace")):
                hermes_session_adapter._save({"cursor": 3, "status": "watching"})
                self.assertEqual(3, hermes_session_adapter._load()["cursor"])

            # 2. memory_pipeline: in_workspace precedence, lazy_paths fallback, cascade, and single-snapshot transaction.
            with workspace.runtime_workspace_override(ws_a):
                self.assertEqual(ws_a.root, memory_pipeline.VAULT)
                self.assertEqual(ws_a.state / "memory-control" / "candidate-events.jsonl", memory_pipeline.CANDIDATE_EVENTS)
                with memory_pipeline.in_workspace(ws_b):
                    self.assertEqual(ws_b.root, memory_pipeline._workspace_root())
                    self.assertEqual(ws_b.state / "memory-control" / "candidate-events.jsonl", memory_pipeline._workspace_path("CANDIDATE_EVENTS"))
                self.assertEqual(ws_a.state / "memory-control" / "candidate-events.jsonl", memory_pipeline._workspace_path("CANDIDATE_EVENTS"))

            custom_rt = root / "custom-mp-runtime"
            with patch.object(memory_pipeline, "RUNTIME_ROOT", custom_rt), \
                 patch.object(memory_pipeline, "active_workspace", side_effect=AssertionError("must not read workspace")):
                self.assertEqual(custom_rt / "candidate-events.jsonl", memory_pipeline.CANDIDATE_EVENTS)
                self.assertEqual(custom_rt / "approved-staging.jsonl", memory_pipeline.STAGING_EVENTS)
                self.assertEqual(custom_rt / "attachment-manifest.json", memory_pipeline.ATTACHMENT_MANIFEST)
            with patch.object(core, "VAULT", ws_b.root):
                self.assertEqual(ws_b.root, memory_pipeline.VAULT)

            # Single-snapshot anti-tearing across candidate_transaction (CANDIDATE_EVENTS + STAGING_EVENTS + AUDIT_EVENTS).
            with workspace.runtime_workspace_override(ws_a):
                created = memory_pipeline.create_candidate({
                    "type": "preference",
                    "title": "snapshot rule",
                    "content": "keep snapshot consistent",
                    "evidence": [{"conversation_id": "c1", "message_id": "m1"}],
                })
                cid = created["candidate"]["candidate_id"]
            mp_calls = {"n": 0}

            def _flip_mp_ws():
                mp_calls["n"] += 1
                return ws_a if mp_calls["n"] == 1 else ws_b

            with patch.object(memory_pipeline, "active_workspace", side_effect=_flip_mp_ws):
                approved = memory_pipeline.review_candidate(cid, "accept")
            self.assertEqual("approved_staging", approved["status"])
            self.assertEqual(1, mp_calls["n"])
            self.assertTrue((ws_a.state / "memory-control" / "approved-staging.jsonl").is_file())
            self.assertFalse((ws_b.state / "memory-control" / "approved-staging.jsonl").exists())
            self.assertFalse((ws_b.audit / "memory-control.jsonl").exists())

            # 3. context_retrieval: paired single-snapshot INDEX_META / INDEX_VECTOR.
            cr_calls = {"n": 0}

            def _flip_cr_ws():
                cr_calls["n"] += 1
                return ws_a if cr_calls["n"] == 1 else ws_b

            fake_rows = [
                {"source_type": "raw_chat", "message_id": "1", "role": "user", "raw_source": "s.md", "standardized_file": "s.md", "message_order": 1, "vector": [1.0, 0.0], "content": "hi"},
                {"source_type": "raw_chat", "message_id": "2", "role": "assistant", "raw_source": "s.md", "standardized_file": "s.md", "message_order": 2, "vector": [0.0, 1.0], "content": "ok"},
            ]
            with patch.object(context_retrieval, "active_workspace", side_effect=_flip_cr_ws), \
                 patch.object(context_retrieval, "all_rows", return_value=fake_rows):
                st = context_retrieval.build_context_index(force=True)
            self.assertEqual(1, cr_calls["n"])
            self.assertTrue(st["ready"])
            self.assertTrue((ws_a.index_root("evidence") / "context-windows.json").is_file())
            self.assertTrue((ws_a.index_root("evidence") / "context-windows.npy").is_file())
            self.assertFalse((ws_b.index_root("evidence") / "context-windows.json").exists())

            # 4. live_acceptance: single-snapshot across load() + save() without changing their signatures.
            la_calls = {"n": 0}

            def _flip_la_ws():
                la_calls["n"] += 1
                return ws_a if la_calls["n"] == 1 else ws_b

            with patch.object(live_acceptance, "active_workspace", side_effect=_flip_la_ws):
                live_acceptance.record_message("s-1", 1, "m-1", [])
            self.assertEqual(1, la_calls["n"])
            self.assertTrue((ws_a.audit / "live-acceptance.json").is_file())
            self.assertFalse((ws_b.audit / "live-acceptance.json").exists())

            direct_la = root / "direct-la.json"
            with patch.object(live_acceptance, "PATH", direct_la), \
                 patch.object(live_acceptance, "active_workspace", side_effect=AssertionError("must not read workspace")):
                live_acceptance.record_message("s-2", 1, "m-2", [])
                self.assertEqual("s-2", live_acceptance.load()["session_switch"]["sequence"][-1]["session_id"])

            # 5. mcp_audit: _lock preserved separately from lazy AUDIT_PATH + dynamic & patched isolation.
            self.assertTrue(hasattr(mcp_audit, "_lock"))
            self.assertTrue(hasattr(mcp_audit._lock, "acquire"))
            with workspace.runtime_workspace_override(ws_a):
                mcp_audit.record("client-a", "knowledge_search", {"query": "q"}, "success")
                self.assertEqual(1, mcp_audit.client_summary("client-a")["mcp_call_count"])
            with workspace.runtime_workspace_override(ws_b):
                self.assertEqual(0, mcp_audit.client_summary("client-a")["mcp_call_count"])
                mcp_audit.record("client-b", "knowledge_search", {"query": "q"}, "success")
                self.assertEqual(1, mcp_audit.client_summary("client-b")["mcp_call_count"])
            direct_audit = root / "direct-audit.jsonl"
            with patch.object(mcp_audit, "AUDIT_PATH", direct_audit), \
                 patch.object(mcp_audit, "active_workspace", side_effect=AssertionError("must not read workspace")):
                mcp_audit.record("client-d", "get_document", {"path": "x.md"}, "success")
                self.assertEqual(1, mcp_audit.client_summary("client-d")["mcp_call_count"])

    def test_batch4_memory_control_dynamic_paths_cascade_and_pending_diffs_isolation(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            ws_a = workspace.initialize_workspace(root / "ws-a")
            ws_b = workspace.initialize_workspace(root / "ws-b")
            local_a = root / "local-a"
            local_b = root / "local-b"
            local_a.mkdir()
            local_b.mkdir()

            proj_a = ws_a.projects / "项目甲" / "当前状态.md"
            proj_b = ws_b.projects / "项目甲" / "当前状态.md"
            proj_a.parent.mkdir(parents=True, exist_ok=True)
            proj_b.parent.mkdir(parents=True, exist_ok=True)
            proj_a.write_text("# 项目甲\n\n- 状态：进行中\n- 当前状态：初始A\n", encoding="utf-8")
            proj_b.write_text("# 项目甲\n\n- 状态：进行中\n- 当前状态：初始B\n", encoding="utf-8")

            # 1. All W + L + secondary derived paths track runtime switch dynamically.
            with workspace.runtime_workspace_override(ws_a, local_data=local_a):
                self.assertEqual(ws_a.root, memory_control.VAULT)
                self.assertEqual(ws_a.queues / "memory-draft", memory_control.DRAFT)
                self.assertEqual(local_a.resolve() / "memory_interfaces.json", memory_control.INTERFACE_STATE)
                self.assertEqual(ws_a.versions / "project-backups", memory_control.BACKUPS)
                self.assertEqual(ws_a.root / "02_项目", memory_control.PROJECT_ROOT)
                self.assertEqual(ws_a.root / "01_当前状态", memory_control.STATUS_ROOT)
                self.assertEqual(ws_a.root / "90_原始档案" / "原始聊天记忆" / "落地项目" / "manifest.json", memory_control.MANIFEST)

            with workspace.runtime_workspace_override(ws_b, local_data=local_b):
                self.assertEqual(ws_b.root, memory_control.VAULT)
                self.assertEqual(local_b.resolve() / "memory_interfaces.json", memory_control.INTERFACE_STATE)
                self.assertEqual(ws_b.root / "02_项目", memory_control.PROJECT_ROOT)

            # 2. Cascade: core.VAULT -> memory_control.VAULT -> secondary derived paths, plus direct override.
            with patch.object(core, "VAULT", ws_a.root):
                self.assertEqual(ws_a.root, memory_control.VAULT)
                self.assertEqual(ws_a.root / "02_项目", memory_control.PROJECT_ROOT)
                self.assertEqual(ws_a.root / "01_当前状态", memory_control.STATUS_ROOT)
                with patch.object(memory_control, "VAULT", ws_b.root):
                    self.assertEqual(ws_b.root, memory_control.VAULT)
                    self.assertEqual(ws_b.root / "02_项目", memory_control.PROJECT_ROOT)
                    self.assertEqual(ws_a.root, core.VAULT)

            # Direct INTERFACE_STATE patch never touches active_workspace.
            direct_iface = root / "direct-interfaces.json"
            with patch.object(memory_control, "INTERFACE_STATE", direct_iface), \
                 patch.object(memory_control, "active_workspace", side_effect=AssertionError("must not read workspace")):
                updated_iface = memory_control.update_interface("mcp", True)
                self.assertTrue(updated_iface["mcp_enabled"])
                self.assertTrue(direct_iface.is_file())

            # Both patch.object(memory_control, "active_workspace") and patch("knowledge_bridge.workspace.active_workspace") work.
            with patch("knowledge_bridge.workspace.active_workspace", return_value=ws_b):
                self.assertEqual("初始B", memory_control.project_detail("项目甲")["summary"])
            with patch.object(memory_control, "active_workspace", return_value=ws_a):
                self.assertEqual("初始A", memory_control.project_detail("项目甲")["summary"])

            # 3. Pitfall 8: _pending_diffs binds workspace_id, clears on switch hook, and rejects cross-workspace confirm.
            workspace.switch_runtime_workspace(ws_a, local_data=local_a, notify=True)
            before_a = proj_a.read_text("utf-8")
            preview_1 = memory_control.preview_project_update("项目甲", "# 项目甲\n\n- 状态：进行中\n- 当前状态：改版1\n")
            self.assertIn(preview_1["token"], memory_control._pending_diffs)
            self.assertEqual(ws_a.workspace_id, memory_control._pending_diffs[preview_1["token"]]["workspace_id"])

            # 3a. Runtime switch with notify=True clears _pending_diffs via idempotent hook.
            workspace.switch_runtime_workspace(ws_b, local_data=local_b, notify=True)
            self.assertEqual({}, memory_control._pending_diffs)
            with self.assertRaisesRegex(ValueError, "Diff确认已失效"):
                memory_control.confirm_project_update(preview_1["token"])
            self.assertEqual(before_a, proj_a.read_text("utf-8"))
            self.assertFalse(any((ws_a.versions / "project-backups").glob("*")) if (ws_a.versions / "project-backups").exists() else False)

            # 3b. Cross-workspace confirm WITHOUT switch hook (ContextVar workspace_override) MUST still be rejected with 0 writes.
            workspace.switch_runtime_workspace(ws_a, local_data=local_a, notify=True)
            preview_2 = memory_control.preview_project_update("项目甲", "# 项目甲\n\n- 状态：进行中\n- 当前状态：改版2\n")
            with workspace.workspace_override(ws_b):
                with self.assertRaisesRegex(ValueError, "工作区已切换"):
                    memory_control.confirm_project_update(preview_2["token"])
            self.assertEqual(before_a, proj_a.read_text("utf-8"))
            self.assertFalse((ws_a.versions / "project-backups").exists())

            # 3c. Confirm in the SAME workspace succeeds and writes backup into ws_a.
            preview_3 = memory_control.preview_project_update("项目甲", "# 项目甲\n\n- 状态：进行中\n- 当前状态：改版3\n")
            confirmed = memory_control.confirm_project_update(preview_3["token"])
            self.assertTrue(confirmed["saved"])
            self.assertIn("改版3", proj_a.read_text("utf-8"))
            self.assertTrue(Path(confirmed["backup"]).is_file())
            self.assertEqual(ws_a.versions / "project-backups", Path(confirmed["backup"]).parent)

    def test_batch4_knowledge_base_loaded_vs_configured_and_audit_override_sentinel(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            ws_a = workspace.initialize_workspace(root / "ws-a")
            ws_b = workspace.initialize_workspace(root / "ws-b")
            local_dir = root / "local-ctrl"
            local_dir.mkdir()
            (ws_a.system / "画像.md").write_text("# 画像A\n", encoding="utf-8")
            (ws_b.system / "画像.md").write_text("# 画像B\n", encoding="utf-8")

            # Pitfall 14: _DEFAULT_AUDIT_PATH sentinel is removed.
            self.assertFalse(hasattr(knowledge_base, "_DEFAULT_AUDIT_PATH"))

            with patch.dict(os.environ, {"KNOWLEDGE_BRIDGE_VAULT": "", "KNOWLEDGE_BRIDGE_LOCAL_DATA": str(local_dir)}):
                workspace.switch_runtime_workspace(ws_a, local_data=local_dir, notify=True)
                self.assertEqual(ws_a.root, knowledge_base.VAULT)
                self.assertEqual(local_dir.resolve() / "knowledge-base.json", knowledge_base.CONFIG_PATH)

                # Pitfall 1: connect(ws_b) updates CONFIG_PATH to ws_b, while VAULT stays at loaded ws_a.
                connected_b = knowledge_base.connect(str(ws_b.root))
                self.assertEqual(ws_a.root, knowledge_base.VAULT)
                self.assertEqual("restart_required", connected_b["connection_state"])
                self.assertTrue(connected_b["restart_required"])
                self.assertFalse(connected_b["connected"])
                self.assertEqual(str(ws_a.root.resolve()), connected_b["active_runtime_path"])
                self.assertEqual(str(ws_b.root.resolve()), connected_b["restart_target_path"])
                self.assertEqual(ws_a.workspace_id, connected_b["loaded_workspace_id"])
                self.assertEqual(ws_b.workspace_id, connected_b["workspace_id"])

                # Pitfall 14: without AUDIT_PATH override, connect()/audit() writes to target ws_b's audit dir (NOT ws_a).
                self.assertTrue((ws_b.audit / "knowledge-base.json").is_file())
                self.assertFalse((ws_a.audit / "knowledge-base.json").exists())
                self.assertIsNotNone(connected_b["audit"])
                self.assertEqual(str(ws_b.root.resolve()), connected_b["audit"]["vault_path"])

                # refresh_scan() still distinguishes loaded ws_a vs configured ws_b.
                refreshed = knowledge_base.refresh_scan()
                self.assertTrue(refreshed["restart_required"])
                self.assertEqual("restart_required", refreshed["connection_state"])

                # Pitfall 14: patching AUDIT_PATH explicitly routes audit() and _audit_summary() to the override path.
                custom_audit = root / "custom-kb-audit.json"
                with patch.object(knowledge_base, "AUDIT_PATH", custom_audit):
                    res_custom = knowledge_base.audit(ws_b.root)
                    self.assertEqual(str(custom_audit), res_custom["audit_path"])
                    self.assertTrue(custom_audit.is_file())
                    summary = knowledge_base._audit_summary()
                    self.assertIsNotNone(summary)
                    self.assertEqual(str(ws_b.root.resolve()), summary["vault_path"])

                # Once runtime switches to ws_b, loaded == configured -> connected without restart_required.
                workspace.switch_runtime_workspace(ws_b, local_data=local_dir, notify=True)
                matched = knowledge_base.status()
                self.assertFalse(matched["restart_required"])
                self.assertTrue(matched["connected"])
                self.assertEqual(ws_b.workspace_id, matched["loaded_workspace_id"])
                self.assertEqual(str(ws_b.root.resolve()), matched["active_runtime_path"])

    def test_batch4_core_bootstrap_production_writer_ai_access_and_chatgpt_adapter(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            ws_a = workspace.initialize_workspace(root / "ws-a")
            ws_b = workspace.initialize_workspace(root / "ws-b")
            local_dir = root / "local-ctrl"
            local_dir.mkdir()
            core_file_a = ws_a.system / "我的长期画像.md"
            core_file_a.write_text("# 我的长期画像\n\n- 偏好简洁清晰\n", encoding="utf-8")

            # 1. core_bootstrap: cascade, Pitfall 1 L24 restart guard, single-snapshot compile.
            with workspace.runtime_workspace_override(ws_a, local_data=local_dir):
                self.assertEqual(ws_a.root, core_bootstrap.VAULT)
                self.assertEqual(ws_a.cache / "core-bootstrap", core_bootstrap.STORE)
                self.assertEqual(ws_a.cache / "core-bootstrap" / "current.json", core_bootstrap.CURRENT)
                with patch.object(core_bootstrap, "load_knowledge_base", return_value={"vault_path": str(ws_b.root), "core_files": ["00_系统/我的长期画像.md"]}):
                    with self.assertRaises(core_bootstrap.CoreUnavailable) as ctx_err:
                        core_bootstrap.sources()
                    self.assertEqual("workspace_changed", ctx_err.exception.reason)

                with patch.object(core_bootstrap, "load_knowledge_base", return_value={"vault_path": str(ws_a.root), "core_files": ["00_系统/我的长期画像.md"]}):
                    compiled = core_bootstrap.compile_core()
                    self.assertEqual("正式Core已就绪", compiled["status"])
                    self.assertTrue((ws_a.cache / "core-bootstrap" / "current.json").is_file())
                    self.assertEqual(1, len(core_bootstrap.versions()))

            custom_cb_store = root / "custom-cb-store"
            with patch.object(core_bootstrap, "STORE", custom_cb_store), \
                 patch.object(core_bootstrap, "active_workspace", side_effect=AssertionError("must not read workspace")):
                self.assertEqual(custom_cb_store / "current.json", core_bootstrap.CURRENT)

            # 2. production_writer: cascade, paired single-snapshot, direct patch isolation.
            with workspace.runtime_workspace_override(ws_a):
                self.assertEqual(ws_a.root, production_writer.VAULT)
                self.assertEqual(ws_a.cache / "production-writer-acceptance", production_writer.ACCEPTANCE_ROOT)
                self.assertEqual(ws_a.cache / "production-writer-acceptance" / "versions", production_writer.ACCEPTANCE_VERSIONS)
                self.assertEqual(ws_a.versions / "formal-memory", production_writer.REAL_VERSIONS)
                w_prod = production_writer.writer("production")
                self.assertEqual(ws_a.root.resolve(), w_prod.root)
                self.assertEqual((ws_a.versions / "formal-memory").resolve(), w_prod.versions)

            pw_calls = {"n": 0}

            def _flip_pw_ws():
                pw_calls["n"] += 1
                return ws_a if pw_calls["n"] == 1 else ws_b

            with patch.object(production_writer, "active_workspace", side_effect=_flip_pw_ws):
                w_acc = production_writer.writer("acceptance")
            self.assertEqual(1, pw_calls["n"])
            self.assertEqual((ws_a.cache / "production-writer-acceptance" / "vault").resolve(), w_acc.root)
            self.assertEqual((ws_a.cache / "production-writer-acceptance" / "versions").resolve(), w_acc.versions)

            with patch.multiple(production_writer, VAULT=ws_b.root, REAL_VERSIONS=root / "custom-rv"), \
                 patch.object(production_writer, "active_workspace", side_effect=AssertionError("must not read workspace")):
                w_direct = production_writer.writer("production")
                self.assertEqual(ws_b.root.resolve(), w_direct.root)
                self.assertEqual((root / "custom-rv").resolve(), w_direct.versions)

            # 3. ai_access: REQUESTS tracks runtime switch & honors direct patch.
            with workspace.runtime_workspace_override(ws_a):
                self.assertEqual(ws_a.queues / "change-requests.jsonl", ai_access.REQUESTS)
            with workspace.runtime_workspace_override(ws_b):
                self.assertEqual(ws_b.queues / "change-requests.jsonl", ai_access.REQUESTS)
            direct_req = root / "direct-requests.jsonl"
            with patch.object(ai_access, "REQUESTS", direct_req):
                self.assertEqual(direct_req, ai_access.REQUESTS)

            # 4. chatgpt_adapter: dynamic STATE_PATH, single-snapshot anti-tearing in _save(), direct patch isolation.
            ca_calls = {"n": 0}

            def _flip_ca_ws():
                ca_calls["n"] += 1
                return ws_a if ca_calls["n"] == 1 else ws_b

            (ws_a.sync / "chatgpt-adapter.json").write_text(json.dumps({"bridge_request_count": 4}), encoding="utf-8")
            with patch.object(chatgpt_adapter, "active_workspace", side_effect=_flip_ca_ws):
                saved = chatgpt_adapter._save({"last_probe_product": "test"})
            self.assertEqual(1, ca_calls["n"])
            self.assertEqual(4, saved["bridge_request_count"])
            self.assertEqual("test", json.loads((ws_a.sync / "chatgpt-adapter.json").read_text("utf-8"))["last_probe_product"])
            self.assertFalse((ws_b.sync / "chatgpt-adapter.json").exists())

            direct_ca = root / "direct-ca.json"
            with patch.object(chatgpt_adapter, "STATE_PATH", direct_ca), \
                 patch.object(chatgpt_adapter, "active_workspace", side_effect=AssertionError("must not read workspace")):
                chatgpt_adapter._save({"bound_session": "s-1"})
                self.assertEqual("s-1", chatgpt_adapter._load()["bound_session"])


if __name__ == "__main__":
    unittest.main()
