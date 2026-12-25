import json
import os
import socket
import unittest
import tempfile
from pathlib import Path
from unittest.mock import Mock, patch
from knowledge_bridge import bridge_settings, workspace
from knowledge_bridge.bridge_launcher import Launcher

class LauncherPreflightTests(unittest.TestCase):
    def launcher(self,observe):
        x=Launcher.__new__(Launcher);x.vault=Path('D:/fixture');x.kb=Mock();x.kb.exists.return_value=True
        root = tempfile.TemporaryDirectory()
        self.addCleanup(root.cleanup)
        x.local_data = Path(root.name)
        x.bridge_dir = x.local_data / 'program'
        x.load=Mock(return_value={'vault':str(x.vault),'console_pid':123,'watcher_pid':456,'launch_id':'original'})
        x._observe=Mock(side_effect=observe);x._port_open=Mock(return_value=True);x._stop_owned=Mock();x.save=Mock();x.log=Mock()
        return x
    def test_preflight_error_never_stops_existing_processes(self):
        x=self.launcher([{'status':'partial','health':None,'health_owned':False,'console_alive':True}])
        with self.assertRaisesRegex(RuntimeError,'端口'):x._start(wait=0)
        x._stop_owned.assert_not_called();state=x.save.call_args.args[0]
        self.assertEqual((state['console_pid'],state['watcher_pid'],state['launch_id']),(123,456,'original'))
    def test_transient_health_failure_reuses_original_launch(self):
        x=self.launcher([{'status':'partial','health':None,'health_owned':False,'console_alive':True},{'status':'connected','health_owned':True}])
        with patch('knowledge_bridge.bridge_launcher.time.sleep'):
            self.assertTrue(x._start()['reused'])
        x._stop_owned.assert_not_called();x.save.assert_not_called()
    def test_loopback_health_disables_proxy(self):
        x=Launcher.__new__(Launcher);x.settings=Mock(return_value={'console':{'port':8765}})
        response=Mock();response.read.return_value=b'{"status":"ready"}'
        with patch('knowledge_bridge.bridge_launcher.urllib.request.build_opener') as build:
            build.return_value.open.return_value.__enter__.return_value=response
            self.assertEqual(x.health(),{'status':'ready'});self.assertEqual(build.call_args.args[0].proxies,{})

    def _real_launcher(self, root: Path, *, console_port: int, mcp_port: int = 8766, butler_port: int | None = None):
        bridge_dir = root / "program"
        vault = root / "vault"
        local_data = root / "control"
        bridge_dir.mkdir(parents=True, exist_ok=True)
        vault.mkdir(parents=True, exist_ok=True)
        local_data.mkdir(parents=True, exist_ok=True)
        (local_data / "bridge-settings.json").write_text(
            json.dumps({"console": {"host": "127.0.0.1", "port": console_port},
                        "mcp": {"mode": "stdio", "host": "127.0.0.1", "port": mcp_port}}),
            encoding="utf-8",
        )
        if butler_port is not None:
            butler_dir = vault / ".jiedu" / "state" / "local-butler"
            butler_dir.mkdir(parents=True, exist_ok=True)
            (butler_dir / "runtime.json").write_text(json.dumps({"enabled": True, "port": butler_port}), encoding="utf-8")
        launcher = Launcher(bridge_dir, vault, local_data=local_data)
        launcher.kb = bridge_dir / "fake-kb.exe"
        launcher.kb.write_bytes(b"fake")
        return launcher

    def test_port_negotiation_prefers_configured_skips_mcp_butler_and_ephemeral_fallback(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            # Pick a free base port from OS so tests never collide with host listeners.
            with socket.socket() as probe:
                probe.bind(("127.0.0.1", 0))
                base_port = probe.getsockname()[1]
            if base_port > 65400:
                base_port = 48120
            launcher = self._real_launcher(root, console_port=base_port, mcp_port=base_port + 1, butler_port=base_port + 2)
            settings = launcher.settings()

            # 1. Configured port free -> strictly keeps configured port (no drift).
            with patch.object(launcher, "_port_available", side_effect=lambda p: p == base_port):
                self.assertEqual(base_port, launcher._select_console_port(settings))

            # 2. Configured occupied -> skips mcp.port (base+1) AND vault butler port (base+2), lands on base+3.
            with patch.object(launcher, "_port_available", side_effect=lambda p: p != base_port):
                self.assertEqual(base_port + 3, launcher._select_console_port(settings))

            # 3. When mcp.port != configured+1 and butler != configured+1 -> lands on configured+1.
            settings_alt = {"console": {"host": "127.0.0.1", "port": base_port},
                            "mcp": {"mode": "stdio", "host": "127.0.0.1", "port": base_port + 10}}
            launcher_no_butler = self._real_launcher(root / "alt", console_port=base_port, mcp_port=base_port + 10)
            with patch.object(launcher_no_butler, "_port_available", side_effect=lambda p: p != base_port):
                self.assertEqual(base_port + 1, launcher_no_butler._select_console_port(settings_alt))

            # 4. Also skips hardcoded default butler port 8877.
            launcher_8876 = self._real_launcher(root / "b8876", console_port=8876, mcp_port=8766)
            with patch.object(launcher_8876, "_port_available", side_effect=lambda p: p != 8876):
                self.assertEqual(8878, launcher_8876._select_console_port(launcher_8876.settings()))

            # 5. All +0..+30 unavailable -> OS ephemeral bind(0) fallback.
            with patch.object(launcher, "_port_available", return_value=False):
                ephemeral = launcher._select_console_port(settings)
                self.assertGreaterEqual(ephemeral, 1024)
                self.assertLessEqual(ephemeral, 65535)
                self.assertNotIn(ephemeral, {base_port + 1, base_port + 2, 8877})

    def test_start_fallback_preserves_settings_and_stop_ignores_foreign_configured_port(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            foreign = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            foreign.bind(("127.0.0.1", 0))
            foreign.listen(5)
            self.addCleanup(foreign.close)
            occupied_port = foreign.getsockname()[1]

            launcher = self._real_launcher(root, console_port=occupied_port, mcp_port=occupied_port + 1)
            original_settings = (launcher.local_data / "bridge-settings.json").read_text("utf-8")
            spawned_ports = []
            running_token = [None]
            running_port = [None]

            def fake_spawn(role, token, log_handle):
                if role == "console":
                    spawned_ports.append(launcher._pending_console_port)
                    running_port[0] = launcher._pending_console_port
                running_token[0] = token
                rec = {"pid": 20001 if role == "console" else 20002, "created": 100,
                       "executable": "python.exe", "argv": ["python.exe"], "role": role,
                       "launch_id": token, "ready": True, "vault": str(launcher.vault),
                       "bridge_dir": str(launcher.bridge_dir), "local_data": str(launcher.local_data)}
                (launcher.runtime / f"process-{role}-{token}.json").write_text(json.dumps(rec), encoding="utf-8")
                return rec

            def fake_health(port=None, timeout=.8):
                if running_token[0] and port == running_port[0]:
                    return {"status": "ready", "pid": 20001, "launch_id": running_token[0],
                            "workspace_root": str(launcher.vault), "port": port}
                return None

            def fake_owned(record):
                return bool(record and running_token[0] and record.get("launch_id") == running_token[0])

            def fake_stop_owned(state):
                running_token[0] = None
                running_port[0] = None

            with patch.object(launcher, "_spawn", side_effect=fake_spawn), \
                 patch.object(launcher, "health", side_effect=fake_health), \
                 patch.object(launcher, "_owned", side_effect=fake_owned), \
                 patch.object(launcher, "_stop_owned", side_effect=fake_stop_owned), \
                 patch("knowledge_bridge.encoder_service.stop"), \
                 patch("knowledge_bridge.bridge_launcher.time.sleep"):
                started = launcher.start(wait=5)
                self.assertEqual("connected", started["status"])
                self.assertFalse(started["reused"])
                self.assertNotEqual(occupied_port, started["port"])
                self.assertNotEqual(occupied_port + 1, started["port"])
                self.assertEqual(occupied_port, started["configured_port"])
                self.assertEqual([started["port"]], spawned_ports)
                # bridge-settings.json must never be mutated.
                self.assertEqual(original_settings, (launcher.local_data / "bridge-settings.json").read_text("utf-8"))

                # bridge-runtime.json persists port & configured_port through status() and update_runtime_vault().
                saved = launcher.load()
                self.assertEqual(started["port"], saved["port"])
                self.assertEqual(occupied_port, saved["configured_port"])
                st = launcher.status()
                self.assertEqual("connected", st["status"])
                self.assertEqual(started["port"], launcher.load()["port"])
                self.assertEqual(occupied_port, launcher.load()["configured_port"])
                launcher.update_runtime_vault(launcher.vault)
                self.assertEqual(started["port"], launcher.load()["port"])
                self.assertEqual(occupied_port, launcher.load()["configured_port"])

                # Second start reuses live fallback port without drifting.
                reused = launcher.start(wait=5)
                self.assertTrue(reused["reused"])
                self.assertEqual(started["port"], reused["port"])

                # Stop while foreign still occupies configured_port -> MUST be "stopped", NOT "partial"!
                stopped = launcher.stop()
                self.assertEqual("stopped", stopped["status"])
                self.assertEqual(started["port"], launcher.load()["port"])
                self.assertEqual(occupied_port, launcher.load()["configured_port"])

                # Once foreign releases configured_port, next start returns to configured_port!
                foreign.close()
                restarted = launcher.start(wait=5)
                self.assertEqual("connected", restarted["status"])
                self.assertEqual(occupied_port, restarted["port"])

    def test_start_race_retry_up_to_3_times_and_fast_fail_on_real_crash(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            launcher = self._real_launcher(root, console_port=48200, mcp_port=48290)
            chosen_ports = []
            contended = set()

            def fake_spawn(role, token, log_handle):
                if role == "console":
                    chosen_ports.append(launcher._pending_console_port)
                rec = {"pid": 30001 if role == "console" else 30002, "created": 100,
                       "executable": "python.exe", "argv": ["python.exe"], "role": role,
                       "launch_id": token, "ready": True, "vault": str(launcher.vault),
                       "bridge_dir": str(launcher.bridge_dir), "local_data": str(launcher.local_data)}
                (launcher.runtime / f"process-{role}-{token}.json").write_text(json.dumps(rec), encoding="utf-8")
                # First 2 console attempts lose port race immediately after spawn.
                if role == "console" and len(chosen_ports) <= 2:
                    contended.add(launcher._pending_console_port)
                return rec

            def fake_owned(record):
                if not record:
                    return False
                if record.get("role") == "console" and len(chosen_ports) <= 2:
                    return False
                return True

            def fake_health(port=None, timeout=.8):
                if len(chosen_ports) == 3 and port == chosen_ports[-1]:
                    return {"status": "ready", "pid": 30001, "launch_id": launcher.load().get("launch_id"),
                            "workspace_root": str(launcher.vault), "port": port}
                return None

            with patch.object(launcher, "_spawn", side_effect=fake_spawn), \
                 patch.object(launcher, "_owned", side_effect=fake_owned), \
                 patch.object(launcher, "health", side_effect=fake_health), \
                 patch.object(launcher, "_port_open", side_effect=lambda p=None: p in contended), \
                 patch.object(launcher, "_port_available", side_effect=lambda p: p not in contended), \
                 patch.object(launcher, "_stop_owned") as stop_owned, \
                 patch("knowledge_bridge.bridge_launcher.time.sleep"):
                res = launcher.start(wait=5)
                self.assertEqual("connected", res["status"])
                self.assertEqual([48200, 48201, 48202], chosen_ports)
                self.assertEqual(48202, res["port"])
                # 1 initial _stop_owned + 2 race cleanups.
                self.assertEqual(3, stop_owned.call_count)

            # Real crash (console exits while port is STILL available) -> fails fast without retrying.
            crash_ports = []
            launcher2 = self._real_launcher(root / "crash", console_port=48300, mcp_port=48390)

            def crash_spawn(role, token, log_handle):
                if role == "console":
                    crash_ports.append(launcher2._pending_console_port)
                return {"pid": 31001, "created": 100, "executable": "python.exe", "argv": ["python.exe"],
                        "role": role, "launch_id": token}

            with patch.object(launcher2, "_spawn", side_effect=crash_spawn), \
                 patch.object(launcher2, "_owned", return_value=False), \
                 patch.object(launcher2, "health", return_value=None), \
                 patch.object(launcher2, "_port_open", return_value=False), \
                 patch.object(launcher2, "_port_available", return_value=True), \
                 patch.object(launcher2, "_stop_owned"), \
                 patch("knowledge_bridge.bridge_launcher.time.sleep"):
                with self.assertRaisesRegex(RuntimeError, "console进程在就绪前退出"):
                    launcher2.start(wait=5)
                self.assertEqual([48300], crash_ports)

            # Exhausting all 3 retries (4 total attempts) raises cleanly and records failed.
            exhaust_ports = []
            launcher3 = self._real_launcher(root / "exhaust", console_port=48400, mcp_port=48490)
            exhaust_contended = set()

            def exhaust_spawn(role, token, log_handle):
                if role == "console":
                    exhaust_ports.append(launcher3._pending_console_port)
                    exhaust_contended.add(launcher3._pending_console_port)
                return {"pid": 32001, "created": 100, "executable": "python.exe", "argv": ["python.exe"],
                        "role": role, "launch_id": token}

            with patch.object(launcher3, "_spawn", side_effect=exhaust_spawn), \
                 patch.object(launcher3, "_owned", return_value=False), \
                 patch.object(launcher3, "health", return_value=None), \
                 patch.object(launcher3, "_port_open", side_effect=lambda p=None: p in exhaust_contended), \
                 patch.object(launcher3, "_port_available", side_effect=lambda p: p not in exhaust_contended), \
                 patch.object(launcher3, "_stop_owned"), \
                 patch("knowledge_bridge.bridge_launcher.time.sleep"):
                with self.assertRaisesRegex(RuntimeError, "console进程在就绪前退出"):
                    launcher3.start(wait=5)
                self.assertEqual([48400, 48401, 48402, 48403], exhaust_ports)
                self.assertEqual("failed", launcher3.load()["status"])

    def test_active_console_port_validation_security_and_fallbacks(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            program = root / "program"
            other_program = root / "other-program"
            local_data = root / "control"
            runtime_dir = local_data / "runtime"
            program.mkdir()
            other_program.mkdir()
            runtime_dir.mkdir(parents=True)
            (local_data / "bridge-settings.json").write_text(
                json.dumps({"console": {"host": "127.0.0.1", "port": 8780}}), encoding="utf-8",
            )
            rt = runtime_dir / "bridge-runtime.json"

            # 1. Missing runtime -> falls back to bridge-settings.json.
            self.assertEqual(8780, bridge_settings.active_console_port(program, local_data))

            # 2. Live connected runtime matching program (case-insensitive) -> live port.
            rt.write_text(json.dumps({
                "status": "connected", "bridge_dir": str(program.resolve()).upper(), "port": 8782,
            }), encoding="utf-8")
            self.assertEqual(8782, bridge_settings.active_console_port(program, local_data))

            # 3. Inactive statuses -> fallback to settings.
            for status in ("stopped", "failed", "not_configured", ""):
                rt.write_text(json.dumps({"status": status, "bridge_dir": str(program), "port": 8783}), encoding="utf-8")
                self.assertEqual(8780, bridge_settings.active_console_port(program, local_data))

            # 4. Different bridge_dir -> fallback to settings.
            rt.write_text(json.dumps({"status": "connected", "bridge_dir": str(other_program), "port": 8784}), encoding="utf-8")
            self.assertEqual(8780, bridge_settings.active_console_port(program, local_data))

            # 5. Bool / out-of-range / string / oversized -> fallback to settings.
            for bad in (True, False, 80, 1023, 65536, "8785", None):
                rt.write_text(json.dumps({"status": "connected", "bridge_dir": str(program), "port": bad}), encoding="utf-8")
                self.assertEqual(8780, bridge_settings.active_console_port(program, local_data))
            rt.write_bytes(b" " * 65537)
            self.assertEqual(8780, bridge_settings.active_console_port(program, local_data))

            # 6. Link / junction rejected -> fallback to settings.
            rt.write_text(json.dumps({"status": "connected", "bridge_dir": str(program), "port": 8786}), encoding="utf-8")
            with patch.object(bridge_settings, "_is_link_or_junction", return_value=True):
                self.assertEqual(8780, bridge_settings.active_console_port(program, local_data))

            # 7. In-process console env shortcut (only when no explicit path args).
            with workspace.local_data_override(local_data), \
                 patch.dict(os.environ, {"KNOWLEDGE_BRIDGE_PROCESS_ROLE": "console", "KNOWLEDGE_BRIDGE_CONSOLE_PORT": "8789"}, clear=False):
                self.assertEqual(8789, bridge_settings.active_console_port())
                # Explicit local_data/program still inspects the requested scope, not env.
                self.assertEqual(8786, bridge_settings.active_console_port(program, local_data))

            # 8. Invalid/missing settings -> default 8765.
            (local_data / "bridge-settings.json").unlink()
            rt.unlink()
            self.assertEqual(8765, bridge_settings.active_console_port(program, local_data))
