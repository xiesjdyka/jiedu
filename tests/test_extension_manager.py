"""End-to-end isolated regression tests for WO-132-C2 optional extension manager."""
from __future__ import annotations

import base64
from datetime import datetime, timedelta, timezone
import errno
import hashlib
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import importlib
import importlib.util
import io
import json
import os
from pathlib import Path
import shutil
import stat
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest.mock import MagicMock, patch
import zipfile

from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from fastapi.testclient import TestClient
from filelock import FileLock

from knowledge_bridge import (
    bridge_launcher,
    desktop_launcher,
    extension_manager,
    full_installer_update,
    local_ocr,
    online_update,
    package_layout,
    web,
    workspace,
)
from knowledge_bridge.extension_manager import (
    EXTENSIONS_MANIFEST_FORMAT,
    ExtensionBadRequestError,
    ExtensionConflictError,
    ExtensionManager,
    ExtensionNotFoundError,
    ExtensionPermissionError,
    PENDING_REMOVE_MARKER,
    cleanup_pending_removals,
    safe_extract_zip,
)
from knowledge_bridge.online_update import OnlineUpdate, verify_signed_envelope


ORIGIN = "http://127.0.0.1:8765"


def _make_ed25519_pair() -> tuple[Ed25519PrivateKey, str]:
    priv = Ed25519PrivateKey.generate()
    pub_raw = priv.public_key().public_bytes(
        encoding=serialization.Encoding.Raw,
        format=serialization.PublicFormat.Raw,
    )
    return priv, base64.b64encode(pub_raw).decode("ascii")


def _sign_envelope(priv: Ed25519PrivateKey, payload_obj: dict) -> bytes:
    payload_bytes = json.dumps(payload_obj, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    sig = priv.sign(payload_bytes)
    envelope = {
        "payload": base64.b64encode(payload_bytes).decode("ascii"),
        "signature": base64.b64encode(sig).decode("ascii"),
    }
    return json.dumps(envelope, ensure_ascii=False).encode("utf-8")


def _make_zip_bytes(entries: dict[str, bytes]) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        for name, data in entries.items():
            zf.writestr(name, data)
    return buf.getvalue()


def _make_packaged_app(
    base: Path,
    pub_b64: str,
    *,
    manifest_url: str,
    channel: str = "stable",
    test_only: bool = True,
    asset_hosts: list[str] | None = None,
    name: str = "JieduApp",
) -> tuple[Path, Path, Path, Path]:
    app_root = base / name
    pkg = app_root / ".jiedu"
    program = pkg / "program"
    kb_dir = program / "knowledge_bridge"
    control = pkg / "control"
    kb_dir.mkdir(parents=True, exist_ok=True)
    control.mkdir(parents=True, exist_ok=True)
    (pkg / "package.json").write_text(
        json.dumps(
            {
                "format_version": 1,
                "layout": "jiedu-application-v1",
                "program": "program",
                "control": "control",
                "python": "runtime/python/python.exe",
                "pythonw": "runtime/python/pythonw.exe",
            }
        ),
        encoding="utf-8",
    )
    (kb_dir / "update-public-key.txt").write_text(pub_b64, encoding="ascii")
    (kb_dir / "update-channel.json").write_text(
        json.dumps(
            {
                "channel": channel,
                "manifest_url": manifest_url,
                "asset_hosts": asset_hosts if asset_hosts is not None else ["127.0.0.1"],
                "test_only": test_only,
            }
        ),
        encoding="utf-8",
    )
    return app_root, pkg, program, control


def _fake_ocr_models() -> tuple[dict[str, bytes], dict[str, str]]:
    blobs = {
        "PP-OCRv6_det_small.onnx": b"det-model-bytes-wo132c2",
        "PP-OCRv6_rec_small.onnx": b"rec-model-bytes-wo132c2",
        "ch_ppocr_mobile_v2.0_cls_mobile.onnx": b"cls-model-bytes-wo132c2",
    }
    hashes = {k: hashlib.sha256(v).hexdigest() for k, v in blobs.items()}
    return blobs, hashes


def _build_component_zips(ocr_blobs: dict[str, bytes]) -> dict[str, bytes]:
    sem_entries = {
        "site-packages/numpy.py": b"__version__ = '2.0.0'\n",
        "site-packages/lancedb.py": b"__version__ = '0.1.0'\n",
        "site-packages/torch.py": b"__version__ = '2.5.0'\n",
        "site-packages/sentence_transformers.py": b"__version__ = '3.0.0'\n",
        "site-packages/wo132c2_hot_probe.py": b"HOT_PROBE = 132\n",
        "site-packages/native_ext.pyd": b"MZ" + b"X" * 1024,
    }
    # Pad semantic zip with incompressible random bytes (> 256 KiB) so pause/resume pauses AFTER >= 64 KiB flushed.
    sem_entries["site-packages/payload_blob.bin"] = os.urandom(256 * 1024)

    bge_entries = {
        "config.json": b'{"architectures": ["XLMRobertaModel"]}',
        "modules.json": b"[]",
        "model.safetensors": b"BGE_WEIGHTS_" * 1024,
    }
    ocr_entries = {
        "python/python.exe": b"MZ_FAKE_PYTHON",
        **{f"models/{k}": v for k, v in ocr_blobs.items()},
    }
    return {
        "semantic_runtime": _make_zip_bytes(sem_entries),
        "bge_m3": _make_zip_bytes(bge_entries),
        "ocr_runtime": _make_zip_bytes(ocr_entries),
    }


class _LocalExtensionServer:
    """Real loopback HTTP server supporting signed manifest, Range 206, and mid-stream pause gate."""

    def __init__(self):
        self.routes: dict[str, bytes] = {}
        self.status_overrides: dict[str, int] = {}
        self.requests: list[tuple[str, str | None]] = []
        self.pause_after_bytes: int | None = None
        self.ignore_range = False
        self.paused_hit = threading.Event()
        self.release_pause = threading.Event()
        self.release_pause.set()
        self.chunk_size = 8192

        outer = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, format, *args):
                return

            def do_GET(self):
                path = self.path.split("?", 1)[0]
                rng = self.headers.get("Range")
                outer.requests.append((path, rng))
                if path in outer.status_overrides:
                    self.send_response(outer.status_overrides[path])
                    self.end_headers()
                    return
                body = outer.routes.get(path)
                if body is None:
                    self.send_response(404)
                    self.end_headers()
                    return
                total = len(body)
                start = 0
                end = total - 1
                status = 200
                if rng and rng.startswith("bytes=") and not outer.ignore_range:
                    spec = rng[len("bytes="):].strip()
                    s_raw, e_raw = spec.split("-", 1)
                    start = int(s_raw)
                    end = int(e_raw) if e_raw else total - 1
                    status = 206
                slice_bytes = body[start:end + 1]
                self.send_response(status)
                self.send_header("Content-Type", "application/octet-stream")
                self.send_header("Content-Length", str(len(slice_bytes)))
                if status == 206:
                    self.send_header("Content-Range", f"bytes {start}-{end}/{total}")
                self.end_headers()
                sent = 0
                try:
                    while sent < len(slice_bytes):
                        piece = slice_bytes[sent:sent + outer.chunk_size]
                        self.wfile.write(piece)
                        self.wfile.flush()
                        sent += len(piece)
                        if outer.pause_after_bytes is not None and (start + sent) >= outer.pause_after_bytes:
                            outer.paused_hit.set()
                            outer.release_pause.wait(timeout=5.0)
                except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError, OSError):
                    return

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.port = self.server.server_address[1]
        self.base_url = f"http://127.0.0.1:{self.port}"
        self._thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self._thread.start()

    def close(self):
        self.release_pause.set()
        self.server.shutdown()
        self.server.server_close()
        self._thread.join(timeout=3.0)


def _device_owner_headers(client: TestClient) -> dict[str, str]:
    st_resp = client.get("/api/protection/status")
    assert st_resp.status_code == 200, st_resp.text
    csrf = st_resp.json()["csrf_token"]
    r = client.post(
        "/api/protection/device-session",
        json={},
        headers={"Origin": ORIGIN, "Content-Type": "application/json", "X-Jiedu-CSRF": csrf},
    )
    assert r.status_code == 200, r.text
    return {
        "Origin": ORIGIN,
        "Content-Type": "application/json",
        "X-Jiedu-CSRF": r.json()["csrf_token"],
    }


def _wait_task_states(mgr: ExtensionManager, states: set[str], timeout: float = 15.0) -> dict:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        st = mgr.status()
        task = st.get("task")
        if isinstance(task, dict) and task.get("state") in states:
            return st
        time.sleep(0.03)
    return mgr.status()


class ExtensionManagerEndToEndTests(unittest.TestCase):
    def setUp(self):
        self.saved_sys_path = list(sys.path)
        self.saved_mounted_paths = {k: set(v) for k, v in package_layout._MOUNTED_SEMANTIC_PATHS.items()}
        self.saved_mounted_by_prog = {k: set(v) for k, v in package_layout._MOUNTED_SEMANTIC_BY_PROGRAM.items()}

    def tearDown(self):
        sys.path[:] = self.saved_sys_path
        package_layout._MOUNTED_SEMANTIC_PATHS.clear()
        package_layout._MOUNTED_SEMANTIC_PATHS.update(self.saved_mounted_paths)
        package_layout._MOUNTED_SEMANTIC_BY_PROGRAM.clear()
        package_layout._MOUNTED_SEMANTIC_BY_PROGRAM.update(self.saved_mounted_by_prog)
        importlib.invalidate_caches()

    def _manifest_payload(
        self,
        base_url: str,
        zips: dict[str, bytes],
        *,
        expires_delta_hours: int = 24,
        channel: str = "stable",
        test_only: bool = True,
        sha_overrides: dict[str, str] | None = None,
        url_overrides: dict[str, str] | None = None,
    ) -> dict:
        sha_overrides = sha_overrides or {}
        url_overrides = url_overrides or {}
        comps = {}
        for cid, blob in zips.items():
            comps[cid] = {
                "id": cid,
                "version": "1.3.2",
                "url": url_overrides.get(cid, f"{base_url}/assets/{cid}.zip"),
                "sha256": sha_overrides.get(cid, hashlib.sha256(blob).hexdigest()),
                "download_bytes": len(blob),
                "install_bytes": max(len(blob) * 2, 4096),
            }
        return {
            "format": EXTENSIONS_MANIFEST_FORMAT,
            "version": "1.3.2",
            "channel": channel,
            "test_only": test_only,
            "expires_at": (datetime.now(timezone.utc) + timedelta(hours=expires_delta_hours)).isoformat().replace("+00:00", "Z"),
            "components": comps,
        }

    # ------------------------------------------------------------------
    # Group 1: Ed25519 verification, OnlineUpdate compatibility, SSRF, offline fallback
    # ------------------------------------------------------------------
    def test_1_ed25519_verification_tamper_expiry_ssrf_and_offline_fallback(self):
        priv, pub_b64 = _make_ed25519_pair()
        other_priv, _ = _make_ed25519_pair()
        ocr_blobs, ocr_hashes = _fake_ocr_models()
        zips = _build_component_zips(ocr_blobs)
        srv = _LocalExtensionServer()
        try:
            with tempfile.TemporaryDirectory(prefix="jiedu-ext-t1-") as tmp:
                base = Path(tmp)
                _app, _pkg, program, control = _make_packaged_app(
                    base, pub_b64, manifest_url=f"{srv.base_url}/releases/latest/download/update.json"
                )
                # 1a. Verify OnlineUpdate.verify() continues working via extracted verify_signed_envelope.
                upd_payload = {
                    "format": "jiedu-update-channel-v1",
                    "version": "1.3.2",
                    "kind": "program-only",
                    "url": "https://127.0.0.1/app.zip",
                    "size": 1024,
                    "sha256": "a" * 64,
                    "test_only": True,
                    "expires_at": (datetime.now(timezone.utc) + timedelta(hours=2)).isoformat(),
                }
                upd_env = _sign_envelope(priv, upd_payload)
                updater = OnlineUpdate(program, control)
                verified_upd = updater.verify(upd_env)
                self.assertEqual("1.3.2", verified_upd["version"])
                with self.assertRaises(ValueError):
                    updater.verify(_sign_envelope(other_priv, upd_payload))
                # Real bare JSON constant NaN/Infinity rejected in outer envelope AND inside signed payload!
                with self.assertRaises(ValueError):
                    verify_signed_envelope(program, b'{"payload":NaN,"signature":"x"}', expected_format=EXTENSIONS_MANIFEST_FORMAT)
                for bare_tok in (b"NaN", b"Infinity"):
                    inner_bad = (
                        b'{"format":"jiedu-extensions-manifest-v1","expires_at":"2099-01-01T00:00:00Z","x":'
                        + bare_tok + b"}"
                    )
                    bad_env = json.dumps({
                        "payload": base64.b64encode(inner_bad).decode("ascii"),
                        "signature": base64.b64encode(priv.sign(inner_bad)).decode("ascii"),
                    }).encode("utf-8")
                    with self.assertRaises(ValueError):
                        verify_signed_envelope(program, bad_env, expected_format=EXTENSIONS_MANIFEST_FORMAT)

                # 1b. ExtensionManager derives .../extensions.json from manifest_url and verifies Ed25519.
                valid_manifest = self._manifest_payload(srv.base_url, zips)
                srv.routes["/releases/latest/download/extensions.json"] = _sign_envelope(priv, valid_manifest)
                mgr = ExtensionManager(program, local_data=control)
                try:
                    st = mgr.refresh_manifest()
                    self.assertEqual("verified", st["manifest_state"])
                    self.assertIsNone(st["manifest_error"])
                    self.assertTrue((control / "extensions" / "manifest-envelope.json").is_file())

                    # 1c. Tampered signature -> rejected, preserves valid cached manifest!
                    srv.routes["/releases/latest/download/extensions.json"] = _sign_envelope(other_priv, valid_manifest)
                    st_tamper = mgr.refresh_manifest()
                    self.assertEqual("cached", st_tamper["manifest_state"])
                    self.assertIsNotNone(st_tamper["manifest_error"])

                    # 1c-2. Tampered or oversized cached manifest-envelope.json on disk is rejected cleanly (never 500)!
                    cache_file = control / "extensions" / "manifest-envelope.json"
                    saved_cache_bytes = cache_file.read_bytes()
                    cache_file.write_bytes(_sign_envelope(other_priv, valid_manifest))
                    mgr._manifest_record = None
                    mgr._manifest_state = None
                    self.assertIsNone(mgr._load_cached_manifest())
                    self.assertEqual("unavailable", mgr.status()["manifest_state"])
                    # Oversized cached manifest (> MANIFEST_MAX_BYTES) rejected before read_bytes()!
                    cache_file.write_bytes(b" " * (extension_manager.MANIFEST_MAX_BYTES + 16))
                    with patch.object(Path, "read_bytes", side_effect=AssertionError("oversized cache must not be read")):
                        self.assertIsNone(mgr._load_cached_manifest())
                    cache_file.write_bytes(saved_cache_bytes)

                    # 1d. Without cache: tampered / expired / wrong channel / non-allowlisted host -> unavailable.
                    (control / "extensions" / "manifest-envelope.json").unlink()
                    mgr._manifest_record = None
                    mgr._manifest_state = None

                    st_no_cache = mgr.refresh_manifest()
                    self.assertEqual("unavailable", st_no_cache["manifest_state"])

                    expired = self._manifest_payload(srv.base_url, zips, expires_delta_hours=-1)
                    srv.routes["/releases/latest/download/extensions.json"] = _sign_envelope(priv, expired)
                    self.assertEqual("unavailable", mgr.refresh_manifest()["manifest_state"])

                    bad_channel = self._manifest_payload(srv.base_url, zips, channel="beta")
                    srv.routes["/releases/latest/download/extensions.json"] = _sign_envelope(priv, bad_channel)
                    self.assertEqual("unavailable", mgr.refresh_manifest()["manifest_state"])

                    bad_host = self._manifest_payload(
                        srv.base_url, zips, url_overrides={"ocr_runtime": "https://evil.attacker.com/ocr.zip"}
                    )
                    srv.routes["/releases/latest/download/extensions.json"] = _sign_envelope(priv, bad_host)
                    self.assertEqual("unavailable", mgr.refresh_manifest()["manifest_state"])

                    # 1e. HTTP 404 -> unpublished; network unreachable -> unavailable (or cached if present).
                    srv.status_overrides["/releases/latest/download/extensions.json"] = 404
                    self.assertEqual("unpublished", mgr.refresh_manifest()["manifest_state"])
                    srv.status_overrides.pop("/releases/latest/download/extensions.json", None)

                    # 1f. Production SSRF guards: non-HTTPS, non-443, empty userinfo, private IP,
                    #     DNS resolving to 127.0.0.1, proxy_bypass(NO_PROXY) still pins, and IPv4 preference!
                    with self.assertRaises(ValueError):
                        extension_manager._validate_download_url(
                            "http://github.com/a.zip", allowed_hosts={"github.com"}, test_only=False
                        )
                    with self.assertRaises(ValueError):
                        extension_manager._validate_download_url(
                            "https://github.com:8443/a.zip", allowed_hosts={"github.com"}, test_only=False
                        )
                    with self.assertRaises(ValueError):
                        extension_manager._validate_download_url(
                            "https://@github.com/a.zip", allowed_hosts={"github.com"}, test_only=False
                        )
                    with self.assertRaises(ValueError):
                        extension_manager._validate_download_url(
                            "https://10.0.0.1/a.zip", allowed_hosts={"10.0.0.1"}, test_only=False
                        )
                    with patch("socket.getaddrinfo", return_value=[(2, 1, 6, "", ("127.0.0.1", 443))]):
                        with self.assertRaisesRegex(ValueError, "非公网"):
                            mgr._resolve_pinned_request(
                                "https://github.com/a.zip", network_mode="direct", test_only=False
                            )
                    # proxy_bypass (NO_PROXY) MUST NOT bypass DNS SSRF pinning; dual-stack prefers IPv4!
                    with patch.object(extension_manager, "getproxies", return_value={"https": "http://127.0.0.1:7890"}), \
                         patch.object(extension_manager, "proxy_bypass", return_value=True), \
                         patch("socket.getaddrinfo", return_value=[(23, 1, 6, "", ("2606:4700::1", 443, 0, 0)), (2, 1, 6, "", ("140.82.121.4", 443))]):
                        pinned_url, pin_hdrs, pin_ext, proxy_url = mgr._resolve_pinned_request(
                            "https://github.com/a.zip", network_mode="system_proxy", test_only=False
                        )
                        self.assertIsNone(proxy_url)
                        self.assertIn("140.82.121.4", pinned_url)
                        self.assertEqual("close", pin_hdrs.get("Connection"))
                        self.assertEqual("github.com", pin_ext.get("sni_hostname"))
                finally:
                    mgr.close()
        finally:
            srv.close()

    # ------------------------------------------------------------------
    # Group 2: Range 206 resume, pause/cancel .part retention, run_id guard, SHA256 mismatch, disk check
    # ------------------------------------------------------------------
    def test_2_range206_resume_pause_cancel_late_write_sha_mismatch_and_disk_check(self):
        priv, pub_b64 = _make_ed25519_pair()
        ocr_blobs, ocr_hashes = _fake_ocr_models()
        zips = _build_component_zips(ocr_blobs)
        srv = _LocalExtensionServer()
        try:
            for cid, blob in zips.items():
                srv.routes[f"/assets/{cid}.zip"] = blob
            manifest = self._manifest_payload(srv.base_url, zips)
            srv.routes["/releases/latest/download/extensions.json"] = _sign_envelope(priv, manifest)

            with tempfile.TemporaryDirectory(prefix="jiedu-ext-t2-") as tmp, \
                 patch.object(extension_manager, "MODEL_HASHES", ocr_hashes), \
                 patch.object(local_ocr, "MODEL_HASHES", ocr_hashes):
                base = Path(tmp)
                _app, pkg, program, control = _make_packaged_app(
                    base, pub_b64, manifest_url=f"{srv.base_url}/releases/latest/download/update.json"
                )
                mgr = ExtensionManager(program, local_data=control)
                try:
                    mgr.refresh_manifest()

                    # 2a. Pause mid-stream -> .part retained (> 64 KiB) -> resume sends Range 206 -> completes & mounts!
                    sem_sha = hashlib.sha256(zips["semantic_runtime"]).hexdigest()[:12]
                    part_file = control / "extensions" / "downloads" / f"semantic_runtime-{sem_sha}.zip.part"
                    srv.pause_after_bytes = 96 * 1024
                    srv.release_pause.clear()
                    srv.paused_hit.clear()

                    mgr.start_install("semantic", network_mode="direct")
                    self.assertTrue(srv.paused_hit.wait(timeout=5.0))
                    # Wait briefly until client flushes first 64 KiB chunk into .part.
                    wait_dl = time.monotonic() + 3.0
                    while time.monotonic() < wait_dl and not (part_file.is_file() and part_file.stat().st_size > 0):
                        time.sleep(0.02)
                    st_paused = mgr.pause("semantic")
                    srv.release_pause.set()
                    if mgr._worker is not None:
                        mgr._worker.join(timeout=5.0)

                    st_paused = mgr.status()
                    self.assertEqual("paused", st_paused["task"]["state"])
                    self.assertTrue(part_file.is_file())
                    paused_size = part_file.stat().st_size
                    self.assertGreater(paused_size, 0)
                    self.assertLess(paused_size, len(zips["semantic_runtime"]))

                    # Resume: server MUST receive a Range: bytes=<paused_size>- request!
                    srv.pause_after_bytes = None
                    srv.requests.clear()
                    mgr.start_install("semantic", network_mode="direct")
                    done = _wait_task_states(mgr, {"completed", "failed"}, timeout=15.0)
                    self.assertEqual("completed", done["task"]["state"], done)
                    range_reqs = [rng for path, rng in srv.requests if path == "/assets/semantic_runtime.zip" and rng]
                    self.assertTrue(any(rng.startswith(f"bytes={paused_size}-") for rng in range_reqs), srv.requests)
                    self.assertFalse(part_file.exists())

                    # Hot-activation verified: site-packages mounted in sys.path & discoverable!
                    self.assertTrue((pkg / "runtime" / "semantic" / "site-packages").is_dir())
                    self.assertTrue((pkg / "models" / "bge-m3" / "model.safetensors").is_file())
                    self.assertIsNotNone(importlib.util.find_spec("wo132c2_hot_probe"))

                    # 2b. Cancel mid-stream retains .part and blocks stale run_id late writes!
                    # Reset ocr target & stream pause on ocr zip (pad ocr zip slightly)
                    padded_ocr = _make_zip_bytes({
                        "python/python.exe": b"MZ_PY",
                        **{f"models/{k}": v for k, v in ocr_blobs.items()},
                        "pad.bin": os.urandom(256 * 1024),
                    })
                    zips_cancel = {**zips, "ocr_runtime": padded_ocr}
                    srv.routes["/assets/ocr_runtime.zip"] = padded_ocr
                    srv.routes["/releases/latest/download/extensions.json"] = _sign_envelope(
                        priv, self._manifest_payload(srv.base_url, zips_cancel)
                    )
                    mgr.refresh_manifest()
                    ocr_sha = hashlib.sha256(padded_ocr).hexdigest()[:12]
                    ocr_part = control / "extensions" / "downloads" / f"ocr_runtime-{ocr_sha}.zip.part"
                    srv.pause_after_bytes = 96 * 1024
                    srv.release_pause.clear()
                    srv.paused_hit.clear()

                    st_go = mgr.start_install("ocr", network_mode="direct")
                    old_run_id = st_go["task"]["run_id"]
                    self.assertTrue(srv.paused_hit.wait(timeout=5.0))
                    wait_dl = time.monotonic() + 3.0
                    while time.monotonic() < wait_dl and not (ocr_part.is_file() and ocr_part.stat().st_size > 0):
                        time.sleep(0.02)
                    mgr.cancel("ocr")
                    srv.release_pause.set()
                    if mgr._worker is not None:
                        mgr._worker.join(timeout=5.0)

                    st_cancel = mgr.status()
                    self.assertEqual("cancelled", st_cancel["task"]["state"])
                    self.assertTrue(ocr_part.is_file())
                    # Late write from cancelled run_id MUST be dropped!
                    self.assertFalse(
                        mgr._save_task_guarded(
                            {**st_cancel["task"], "run_id": old_run_id, "state": "downloading"}, force=True
                        )
                    )
                    self.assertEqual("cancelled", mgr.status()["task"]["state"])

                    # 2c. SHA256 mismatch cleans up corrupt .part and marks failed!
                    srv.pause_after_bytes = None
                    bad_sha_manifest = self._manifest_payload(
                        srv.base_url, zips_cancel, sha_overrides={"ocr_runtime": "0" * 64}
                    )
                    srv.routes["/releases/latest/download/extensions.json"] = _sign_envelope(priv, bad_sha_manifest)
                    mgr.refresh_manifest()
                    mgr.start_install("ocr", network_mode="direct", restart_failed=True)
                    st_fail = _wait_task_states(mgr, {"failed", "completed"}, timeout=15.0)
                    self.assertEqual("failed", st_fail["task"]["state"], st_fail)
                    self.assertIn("SHA256", st_fail["task"]["error"] or "")
                    self.assertEqual(
                        "failed",
                        next(e for e in st_fail["extensions"] if e["id"] == "ocr")["state"],
                    )
                    bad_part = control / "extensions" / "downloads" / f"ocr_runtime-{'0' * 12}.zip.part"
                    self.assertFalse(bad_part.exists())

                    # 2c-1. Cancelling a failed task transitions to cancelled, clears error, and resets card state!
                    st_fail_cancel = mgr.cancel("ocr")
                    self.assertEqual("cancelled", st_fail_cancel["task"]["state"])
                    self.assertIsNone(st_fail_cancel["task"]["error"])
                    self.assertEqual(
                        "not_installed",
                        next(e for e in st_fail_cancel["extensions"] if e["id"] == "ocr")["state"],
                    )

                    # Also verify partial semantic extension recovers from failed -> partial on cancel!
                    sem_rt_dir = pkg / "runtime" / "semantic"
                    if sem_rt_dir.exists():
                        shutil.rmtree(sem_rt_dir, ignore_errors=True)
                    # bge_m3 is still installed from step 2a -> semantic is now partial.
                    self.assertEqual(
                        "partial",
                        next(e for e in mgr.status()["extensions"] if e["id"] == "semantic")["state"],
                    )
                    bad_sem_manifest = self._manifest_payload(
                        srv.base_url, zips_cancel, sha_overrides={"semantic_runtime": "1" * 64}
                    )
                    srv.routes["/releases/latest/download/extensions.json"] = _sign_envelope(priv, bad_sem_manifest)
                    mgr.refresh_manifest()
                    mgr.start_install("semantic", network_mode="direct", restart_failed=True)
                    st_sem_fail = _wait_task_states(mgr, {"failed", "completed"}, timeout=15.0)
                    self.assertEqual("failed", st_sem_fail["task"]["state"], st_sem_fail)
                    self.assertEqual(
                        "failed",
                        next(e for e in st_sem_fail["extensions"] if e["id"] == "semantic")["state"],
                    )
                    st_sem_cancel = mgr.cancel("semantic")
                    self.assertEqual("cancelled", st_sem_cancel["task"]["state"])
                    self.assertIsNone(st_sem_cancel["task"]["error"])
                    self.assertEqual(
                        "partial",
                        next(e for e in st_sem_cancel["extensions"] if e["id"] == "semantic")["state"],
                    )

                    # 2c-2. Server returning HTTP 200 for offset > 0 Range request is cleanly rejected!
                    srv.routes["/releases/latest/download/extensions.json"] = _sign_envelope(
                        priv, self._manifest_payload(srv.base_url, zips)
                    )
                    mgr.refresh_manifest()
                    ocr_valid_sha = hashlib.sha256(zips["ocr_runtime"]).hexdigest()[:12]
                    ocr_valid_part = control / "extensions" / "downloads" / f"ocr_runtime-{ocr_valid_sha}.zip.part"
                    ocr_valid_part.parent.mkdir(parents=True, exist_ok=True)
                    ocr_valid_part.write_bytes(zips["ocr_runtime"][:64])
                    srv.ignore_range = True
                    try:
                        mgr.start_install("ocr", network_mode="direct", restart_failed=False)
                        st_no_range = _wait_task_states(mgr, {"failed", "completed"}, timeout=15.0)
                        self.assertEqual("failed", st_no_range["task"]["state"], st_no_range)
                        self.assertIn("200", st_no_range["task"]["error"] or "")
                    finally:
                        srv.ignore_range = False
                        ocr_valid_part.unlink(missing_ok=True)

                    # 2d. Disk space check blocks install with 409 conflict!
                    srv.routes["/releases/latest/download/extensions.json"] = _sign_envelope(
                        priv, self._manifest_payload(srv.base_url, zips)
                    )
                    mgr.refresh_manifest()
                    fake_usage = shutil._ntuple_diskusage(1024, 1000, 24)
                    with patch("shutil.disk_usage", return_value=fake_usage):
                        with self.assertRaises(ExtensionConflictError):
                            mgr.start_install("ocr", network_mode="direct")
                finally:
                    mgr.close()
        finally:
            srv.close()

    # ------------------------------------------------------------------
    # Group 3: Safe streaming ZIP extraction security guards
    # ------------------------------------------------------------------
    def test_3_safe_extract_zip_blocks_zipslip_reserved_symlinks_encrypted_and_bombs(self):
        with tempfile.TemporaryDirectory(prefix="jiedu-ext-t3-") as tmp:
            base = Path(tmp)

            bad_cases = [
                ("zipslip", "../evil.txt", None),
                ("nested_dotdot", "a/../../evil.txt", None),
                ("single_dot", ".", None),
                ("colon_drive", "C:evil.txt", None),
                ("reserved_con", "CON.txt", None),
                ("reserved_con_space", "CON .txt", None),
                ("reserved_nul", "sub/NUL", None),
                ("reserved_com0", "COM0.txt", None),
                ("trailing_dot", "bad./a.txt", None),
                ("forbidden_char", "a<b.txt", None),
            ]
            for label, member_name, extra in bad_cases:
                zp = base / f"{label}.zip"
                with zipfile.ZipFile(zp, "w") as zf:
                    zf.writestr(member_name, b"boom")
                with self.assertRaises(ValueError, msg=f"Should reject {label}: {member_name}"):
                    safe_extract_zip(zp, base / f"out_{label}")

            # Raw backslash entry guard (directly on ZipInfo since Python ZipInfo on Windows normalizes os.sep)
            zi_bs = zipfile.ZipInfo("placeholder")
            zi_bs.filename = "dir\\evil.txt"
            with self.assertRaises(ValueError):
                extension_manager._validate_zip_member(zi_bs)

            # Case-insensitive duplicate & file-vs-dir prefix collision
            dup_zip = base / "dup.zip"
            with zipfile.ZipFile(dup_zip, "w") as zf:
                zf.writestr("Foo/Bar.txt", b"1")
                zf.writestr("foo/bar.txt", b"2")
            with self.assertRaises(ValueError):
                safe_extract_zip(dup_zip, base / "out_dup")

            prefix_zip = base / "prefix.zip"
            with zipfile.ZipFile(prefix_zip, "w") as zf:
                zf.writestr("pkg", b"file")
                zf.writestr("pkg/sub.txt", b"child")
            with self.assertRaises(ValueError):
                safe_extract_zip(prefix_zip, base / "out_prefix")

            # Encrypted entry (real flag_bits & 0x1 bit set in central directory & local file header)
            enc_zip = base / "enc.zip"
            with zipfile.ZipFile(enc_zip, "w") as zf:
                zf.writestr("secret.txt", b"encrypted")
            raw_enc = bytearray(enc_zip.read_bytes())
            # Set bit 0 (encrypted) in local header (PK\x03\x04 + 6) and central dir (PK\x01\x02 + 8).
            lh = raw_enc.index(b"PK\x03\x04")
            raw_enc[lh + 6] |= 0x01
            cd = raw_enc.index(b"PK\x01\x02")
            raw_enc[cd + 8] |= 0x01
            enc_zip.write_bytes(bytes(raw_enc))
            with self.assertRaisesRegex(ValueError, "加密"):
                safe_extract_zip(enc_zip, base / "out_enc")

            # Spoofed root .pending-remove marker inside ZIP rejected
            spoof_zip = base / "spoof.zip"
            with zipfile.ZipFile(spoof_zip, "w") as zf:
                zf.writestr(".pending-remove", b"{}")
            with self.assertRaisesRegex(ValueError, "控制标记"):
                safe_extract_zip(spoof_zip, base / "out_spoof")

            # Symlink entry via external_attr (S_IFLNK)
            sym_zip = base / "sym.zip"
            with zipfile.ZipFile(sym_zip, "w") as zf:
                zi = zipfile.ZipInfo("link.txt")
                zi.create_system = 3
                zi.external_attr = (stat.S_IFLNK | 0o777) << 16
                zf.writestr(zi, b"/etc/passwd")
            with self.assertRaisesRegex(ValueError, "符号链接"):
                safe_extract_zip(sym_zip, base / "out_sym")

            # File count limit & real streamed decompressed byte bomb limit
            count_zip = base / "count.zip"
            with zipfile.ZipFile(count_zip, "w") as zf:
                for i in range(4):
                    zf.writestr(f"f{i}.txt", b"ok")
            with self.assertRaisesRegex(ValueError, "文件数量"):
                safe_extract_zip(count_zip, base / "out_count", max_files=2)

            bomb_zip = base / "bomb.zip"
            with zipfile.ZipFile(bomb_zip, "w", compression=zipfile.ZIP_DEFLATED) as zf:
                zf.writestr("zeros.bin", b"\x00" * 65536)
            with self.assertRaisesRegex(ValueError, "总字节"):
                safe_extract_zip(bomb_zip, base / "out_bomb", max_bytes=4096)

    # ------------------------------------------------------------------
    # Group 4: 1.3.1 -> 1.3.2 read-only hardlink inheritance (installed + complete + from_workspace + copy fallback)
    # ------------------------------------------------------------------
    def _seed_legacy_backup(
        self,
        store_root: Path,
        app_root: Path,
        token: str,
        *,
        result_state: str,
        ocr_blobs: dict[str, bytes],
        with_backup_files_json: bool = False,
    ) -> Path:
        work = store_root / f".jiedu-update-{token}"
        backup = store_root / f"{app_root.name}.previous-{token}"
        work.mkdir(parents=True, exist_ok=True)
        (backup / ".jiedu" / "program" / "resources" / "models" / "bge-m3").mkdir(parents=True, exist_ok=True)
        (backup / ".jiedu" / "program" / "resources" / "ocr" / "python").mkdir(parents=True, exist_ok=True)
        (backup / ".jiedu" / "program" / "resources" / "ocr" / "models").mkdir(parents=True, exist_ok=True)

        (backup / "jiedu-install.txt").write_text(full_installer_update.INSTALL_IDENTITY + "\n", encoding="utf-8")
        bge_src = backup / ".jiedu" / "program" / "resources" / "models" / "bge-m3"
        (bge_src / "config.json").write_text('{"id": "bge"}', encoding="utf-8")
        (bge_src / "modules.json").write_text("[]", encoding="utf-8")
        (bge_src / "pytorch_model.bin").write_bytes(b"LEGACY_BGE_2190MB_SIM_" * 512)

        ocr_src = backup / ".jiedu" / "program" / "resources" / "ocr"
        (ocr_src / "python" / "python.exe").write_bytes(b"MZ_LEGACY_OCR_PY")
        for mname, mbytes in ocr_blobs.items():
            (ocr_src / "models" / mname).write_bytes(mbytes)

        (work / "job.json").write_text(
            json.dumps(
                {
                    "format": full_installer_update.HANDOFF_FORMAT,
                    "token": token,
                    "target": str(app_root.resolve()),
                    "backup": str(backup.resolve()),
                }
            ),
            encoding="utf-8",
        )
        (work / "result.json").write_text(
            json.dumps({"state": result_state, "phase": result_state, "token": token}),
            encoding="utf-8",
        )
        if with_backup_files_json:
            (work / "backup-files.json").write_text(json.dumps({"format": "jiedu-update-tree-v1", "files": {}}), encoding="utf-8")
        return backup

    def _snapshot_tree_hashes(self, root: Path) -> dict[str, str]:
        out = {}
        for cur, _dirs, files in os.walk(root):
            for fn in files:
                p = Path(cur) / fn
                rel = p.relative_to(root).as_posix()
                out[rel] = hashlib.sha256(p.read_bytes()).hexdigest()
        return out

    def test_4_legacy_hardlink_inheritance_skips_bge_download_from_workspace_and_copy_fallback(self):
        priv, pub_b64 = _make_ed25519_pair()
        ocr_blobs, ocr_hashes = _fake_ocr_models()
        zips = _build_component_zips(ocr_blobs)
        srv = _LocalExtensionServer()
        try:
            for cid, blob in zips.items():
                srv.routes[f"/assets/{cid}.zip"] = blob
            srv.routes["/releases/latest/download/extensions.json"] = _sign_envelope(
                priv, self._manifest_payload(srv.base_url, zips)
            )
            with tempfile.TemporaryDirectory(prefix="jiedu-ext-t4-") as tmp, \
                 patch.object(extension_manager, "MODEL_HASHES", ocr_hashes), \
                 patch.object(local_ocr, "MODEL_HASHES", ocr_hashes):
                base = Path(tmp)
                app_root, pkg, program, control = _make_packaged_app(
                    base, pub_b64, manifest_url=f"{srv.base_url}/releases/latest/download/update.json"
                )
                updates_root = app_root.with_name(app_root.name + ".updates")
                token_a = "a" * 32
                # Case 4a: state='installed' with NO backup-files.json yet!
                backup_a = self._seed_legacy_backup(
                    updates_root, app_root, token_a, result_state="installed", ocr_blobs=ocr_blobs, with_backup_files_json=False
                )
                before_hashes = self._snapshot_tree_hashes(backup_a)

                with patch.dict(os.environ, {"LOCALAPPDATA": str(base / "localappdata")}, clear=False):
                    mgr = ExtensionManager(program, local_data=control)
                    try:
                        adopted = mgr.adopt_legacy_extensions()
                        self.assertIn("bge_m3", adopted["adopted"])
                        self.assertIn("ocr_runtime", adopted["adopted"])
                        self.assertEqual("inherited_hardlink", adopted["adopted"]["bge_m3"]["origin"])
                        self.assertEqual("inherited_hardlink", adopted["adopted"]["ocr_runtime"]["origin"])

                        # Verify $backup is 100% unmodified byte-for-byte & hardlink st_nlink >= 2!
                        self.assertEqual(before_hashes, self._snapshot_tree_hashes(backup_a))
                        src_bin = backup_a / ".jiedu/program/resources/models/bge-m3/pytorch_model.bin"
                        dst_bin = pkg / "models/bge-m3/pytorch_model.bin"
                        self.assertGreaterEqual(src_bin.lstat().st_nlink, 2)
                        self.assertEqual(src_bin.lstat().st_ino, dst_bin.lstat().st_ino)
                        self.assertFalse((backup_a / ".jiedu/program/resources/models/bge-m3/.installed.json").exists())

                        # Installing `semantic` skips already-inherited bge_m3 and ONLY downloads semantic_runtime!
                        st = mgr.refresh_manifest()
                        sem_item = next(x for x in st["extensions"] if x["id"] == "semantic")
                        self.assertEqual("partial", sem_item["state"])
                        self.assertEqual(len(zips["semantic_runtime"]), sem_item["remaining_download_bytes"])

                        srv.requests.clear()
                        mgr.start_install("semantic", network_mode="direct")
                        done = _wait_task_states(mgr, {"completed", "failed"}, timeout=15.0)
                        self.assertEqual("completed", done["task"]["state"], done)
                        requested_paths = {p for p, _ in srv.requests}
                        self.assertIn("/assets/semantic_runtime.zip", requested_paths)
                        self.assertNotIn("/assets/bge_m3.zip", requested_paths)

                        # Uninstalling OCR suppresses resurrection from still-present $backup on restart!
                        u_res = mgr.uninstall("ocr", owner_confirmed=True)
                        self.assertEqual("uninstalled", u_res["status"])
                        self.assertFalse((pkg / "runtime" / "ocr").exists())
                        re_adopt = mgr.adopt_legacy_extensions()
                        self.assertNotIn("ocr_runtime", re_adopt["adopted"])
                        self.assertFalse((pkg / "runtime" / "ocr").exists())
                    finally:
                        mgr.close()

                # Case 4b: from_workspace old update-maintenance store via control-migrated.json (state='complete')
                app2, pkg2, prog2, ctrl2 = _make_packaged_app(
                    base, pub_b64, manifest_url=f"{srv.base_url}/releases/latest/download/update.json", name="JieduApp2"
                )
                old_ws = base / "LegacyVaultA"
                loc_hash = hashlib.sha256(str(app2.resolve()).lower().encode("utf-8")).hexdigest()
                legacy_store = old_ws / ".jiedu" / "update-maintenance" / loc_hash
                legacy_store.mkdir(parents=True, exist_ok=True)
                (legacy_store / "installation.txt").write_text(str(app2.resolve()) + "\n", encoding="utf-8")
                self._seed_legacy_backup(
                    legacy_store, app2, "b" * 32, result_state="complete", ocr_blobs=ocr_blobs, with_backup_files_json=True
                )
                (ctrl2 / "control-migrated.json").write_text(
                    json.dumps(
                        {
                            "format": "jiedu-control-migrated-v1",
                            "from_control": str((old_ws / ".jiedu" / "control").resolve()),
                            "from_workspace": str(old_ws.resolve()),
                            "workspace_id": "ws-legacy",
                            "migrated_at": "2026-12-26T00:00:00Z",
                        }
                    ),
                    encoding="utf-8",
                )
                with patch.dict(os.environ, {"LOCALAPPDATA": str(base / "localappdata2")}, clear=False):
                    mgr2 = ExtensionManager(prog2, local_data=ctrl2)
                    try:
                        # Case 4c: simulate EXDEV cross-volume -> fallback streaming copy!
                        with patch("os.link", side_effect=OSError(errno.EXDEV, "cross-device")):
                            adopted2 = mgr2.adopt_legacy_extensions()
                        self.assertEqual("inherited_copy", adopted2["adopted"]["bge_m3"]["origin"])
                        self.assertEqual("inherited_copy", adopted2["adopted"]["ocr_runtime"]["origin"])
                        self.assertTrue((pkg2 / "models" / "bge-m3" / "pytorch_model.bin").is_file())
                        self.assertTrue((pkg2 / "runtime" / "ocr" / "python" / "python.exe").is_file())
                    finally:
                        mgr2.close()
        finally:
            srv.close()

    # ------------------------------------------------------------------
    # Group 5: Safe uninstall (.pending-remove on DLL lock), busy 409 locks, 3-path whitelist cleanup
    # ------------------------------------------------------------------
    def test_5_uninstall_dll_lock_pending_remove_busy_locks_and_whitelist_cleanup(self):
        priv, pub_b64 = _make_ed25519_pair()
        ocr_blobs, ocr_hashes = _fake_ocr_models()
        with tempfile.TemporaryDirectory(prefix="jiedu-ext-t5-") as tmp, \
             patch.object(extension_manager, "MODEL_HASHES", ocr_hashes), \
             patch.object(local_ocr, "MODEL_HASHES", ocr_hashes):
            base = Path(tmp)
            _app, pkg, program, control = _make_packaged_app(
                base, pub_b64, manifest_url="http://127.0.0.1:9/update.json"
            )
            ws = workspace.initialize_workspace(base / "ws")

            # Seed installed semantic + ocr targets
            sem_dir = pkg / "runtime" / "semantic"
            site_dir = sem_dir / "site-packages"
            site_dir.mkdir(parents=True)
            for mod in ("numpy", "lancedb", "torch", "sentence_transformers"):
                (site_dir / f"{mod}.py").write_text("X = 1\n", encoding="utf-8")
            locked_pyd = site_dir / "locked_native.pyd"
            locked_pyd.write_bytes(b"MZ_LOCKED_DLL")

            bge_dir = pkg / "models" / "bge-m3"
            bge_dir.mkdir(parents=True)
            (bge_dir / "config.json").write_text("{}", encoding="utf-8")
            (bge_dir / "modules.json").write_text("[]", encoding="utf-8")
            (bge_dir / "model.safetensors").write_bytes(b"W" * 512)

            ocr_dir = pkg / "runtime" / "ocr"
            (ocr_dir / "python").mkdir(parents=True)
            (ocr_dir / "models").mkdir(parents=True)
            (ocr_dir / "python" / "python.exe").write_bytes(b"PY")
            for k, v in ocr_blobs.items():
                (ocr_dir / "models" / k).write_bytes(v)

            mgr = ExtensionManager(program, local_data=control)
            try:
                with workspace.runtime_workspace_override(ws):
                    # 5a. Active IndexWriteGate blocks semantic uninstall with 409!
                    write_lock_path = ws.index_root("formal") / "write.lock"
                    write_lock_path.parent.mkdir(parents=True, exist_ok=True)
                    with FileLock(str(write_lock_path)):
                        with self.assertRaises(ExtensionConflictError):
                            mgr.uninstall("semantic", owner_confirmed=True)

                    # 5b. Active ocr-worker.lock blocks ocr uninstall with 409!
                    cache_dir = pkg / "cache"
                    cache_dir.mkdir(parents=True, exist_ok=True)
                    with FileLock(str(cache_dir / "ocr-worker.lock")):
                        with self.assertRaises(ExtensionConflictError):
                            mgr.uninstall("ocr", owner_confirmed=True)

                    # 5c. Simulated Windows DLL PermissionError -> pending_remove + restart_required=True!
                    orig_unlink = Path.unlink

                    def fake_unlink(self_path, *args, **kwargs):
                        if self_path.name == "locked_native.pyd":
                            raise PermissionError(13, "locked dll", str(self_path))
                        return orig_unlink(self_path, *args, **kwargs)

                    with patch.object(Path, "unlink", fake_unlink):
                        res = mgr.uninstall("semantic", owner_confirmed=True)
                    self.assertEqual("pending_remove", res["status"])
                    self.assertTrue(res["restart_required"])
                    self.assertTrue((sem_dir / PENDING_REMOVE_MARKER).is_file())
                    self.assertFalse(bge_dir.exists())  # bge-m3 had no DLL lock and was freed!
                    self.assertFalse(package_layout.semantic_runtime_available(program))

                    # Reinstalling while .pending-remove is still locked MUST fail cleanly with 409!
                    with patch.object(Path, "unlink", fake_unlink):
                        with self.assertRaisesRegex(ExtensionConflictError, "请先重启界渡"):
                            mgr.start_install("semantic", network_mode="direct")

                    # 5d. cleanup_pending_removals(): ignores fake paths inside .pending-remove,
                    #     keeps marker if still locked, cleans ONLY hardcoded 3 paths once unlocked!
                    outside_dir = base / "must_not_delete"
                    outside_dir.mkdir()
                    (outside_dir / "precious.txt").write_text("safe", encoding="utf-8")
                    (sem_dir / PENDING_REMOVE_MARKER).write_text(
                        json.dumps({"path": str(outside_dir), "target": str(outside_dir)}),
                        encoding="utf-8",
                    )
                    # Non-whitelisted dir under .jiedu/ with .pending-remove MUST NEVER be touched!
                    non_wl = pkg / "other_custom"
                    non_wl.mkdir()
                    (non_wl / PENDING_REMOVE_MARKER).write_text("{}", encoding="utf-8")

                    with patch.object(Path, "unlink", fake_unlink):
                        still_locked = cleanup_pending_removals(program)
                    self.assertIn("runtime/semantic", still_locked["pending"])
                    self.assertTrue((sem_dir / PENDING_REMOVE_MARKER).is_file())

                    cleaned = cleanup_pending_removals(program)
                    self.assertIn("runtime/semantic", cleaned["cleaned"])
                    self.assertFalse(sem_dir.exists())
                    self.assertTrue((outside_dir / "precious.txt").is_file())
                    self.assertTrue(non_wl.is_dir())

                    # 5d-extra. Real Windows NTFS directory junction inside a target MUST NOT be traversed/emptied!
                    junc_outside = base / "junction_target_keep"
                    junc_outside.mkdir()
                    (junc_outside / "precious_external.txt").write_text("DO_NOT_DELETE", encoding="utf-8")
                    if os.name == "nt":
                        junc_parent = pkg / "runtime" / "semantic"
                        junc_parent.mkdir(parents=True, exist_ok=True)
                        (junc_parent / PENDING_REMOVE_MARKER).write_text("{}", encoding="utf-8")
                        junc_child = junc_parent / "evil_junction"
                        mk = subprocess.run(
                            ["cmd", "/c", "mklink", "/J", str(junc_child), str(junc_outside)],
                            capture_output=True, text=True, check=False,
                        )
                        if mk.returncode == 0 and junc_child.exists():
                            try:
                                j_res = cleanup_pending_removals(program)
                                self.assertIn("runtime/semantic", j_res["pending"])
                                self.assertTrue((junc_outside / "precious_external.txt").is_file())
                                self.assertTrue((junc_parent / PENDING_REMOVE_MARKER).is_file())
                            finally:
                                os.rmdir(junc_child)
                                cleanup_pending_removals(program)

                    # 5e. desktop_launcher.main() invokes cleanup_pending_removals on start/restart (not stop),
                    #     and bridge_launcher._start() invokes stop_encoder + cleanup_pending_removals!
                    fake_launcher = MagicMock()
                    fake_launcher.settings.return_value = {"console": {"port": 8765}}
                    with patch.object(desktop_launcher, "Launcher", return_value=fake_launcher), \
                         patch.object(desktop_launcher, "migrate_legacy_control_reference"), \
                         patch.object(extension_manager, "cleanup_pending_removals") as clean_mock:
                        with patch("sys.argv", ["jiedu", "start", "--no-open"]):
                            self.assertEqual(0, desktop_launcher.main())
                        self.assertEqual(1, clean_mock.call_count)
                        with patch("sys.argv", ["jiedu", "stop", "--no-open"]):
                            self.assertEqual(0, desktop_launcher.main())
                        self.assertEqual(1, clean_mock.call_count)

                    # Verify bridge_launcher._start() imports & calls encoder_service.stop before cleanup_pending_removals.
                    from knowledge_bridge import encoder_service
                    bl = bridge_launcher.Launcher(program, vault=ws.root, local_data=control)
                    bl.kb.parent.mkdir(parents=True, exist_ok=True)
                    bl.kb.write_bytes(b"MZ")
                    (pkg / "runtime" / "semantic").mkdir(parents=True, exist_ok=True)
                    (pkg / "runtime" / "semantic" / PENDING_REMOVE_MARKER).write_text("{}", encoding="utf-8")
                    with patch.object(bl, "_observe", return_value={"status": "stopped", "console_alive": False, "health_owned": False}), \
                         patch.object(bl, "_stop_owned"), \
                         patch.object(bl, "settings", side_effect=RuntimeError("stop_after_cleanup")), \
                         patch.object(encoder_service, "stop", return_value={"exited": True}) as stop_enc_mock, \
                         patch.object(extension_manager, "cleanup_pending_removals", wraps=cleanup_pending_removals) as bl_clean_mock:
                        with self.assertRaisesRegex(RuntimeError, "stop_after_cleanup"):
                            bl._start(wait=1)
                    self.assertEqual(1, stop_enc_mock.call_count)
                    self.assertEqual(1, bl_clean_mock.call_count)
                    self.assertFalse((pkg / "runtime" / "semantic").exists())

                    # 5f. local_ocr.recognize_document() returns ocr_unavailable (not failed) if OCR dir is
                    #     deleted while waiting on ocr-worker.lock!
                    with patch.object(local_ocr, "runtime_root", return_value=base / "vanished_ocr"), \
                         patch.object(local_ocr, "runtime_status", return_value={"ready": False, "reason": "未安装"}):
                        conv = local_ocr.recognize_document(b"fake-png", ".png")
                        self.assertEqual("ocr_unavailable", conv.status)

                    # 5g. Non-Timeout OSError during lock dir mkdir MUST NOT wedge is_busy()!
                    with patch.object(Path, "mkdir", side_effect=OSError(errno.EACCES, "denied")):
                        with self.assertRaises(OSError):
                            mgr.start_install("ocr", network_mode="direct")
                        with self.assertRaises(OSError):
                            mgr.uninstall("ocr", owner_confirmed=True)
                        with self.assertRaises(OSError):
                            mgr.adopt_legacy_extensions()
                    self.assertEqual((False, None), mgr.is_busy())
            finally:
                mgr.close()

    # ------------------------------------------------------------------
    # Group 6: FastAPI 6 routes auth, no-store headers, busy_details, admission & switch conflict
    # ------------------------------------------------------------------
    def test_6_fastapi_6_routes_auth_headers_busy_details_and_admission(self):
        priv, pub_b64 = _make_ed25519_pair()
        ocr_blobs, ocr_hashes = _fake_ocr_models()
        zips = _build_component_zips(ocr_blobs)
        srv = _LocalExtensionServer()
        try:
            for cid, blob in zips.items():
                srv.routes[f"/assets/{cid}.zip"] = blob
            srv.routes["/releases/latest/download/extensions.json"] = _sign_envelope(
                priv, self._manifest_payload(srv.base_url, zips)
            )
            with tempfile.TemporaryDirectory(prefix="jiedu-ext-t6-") as tmp, \
                 patch.object(extension_manager, "MODEL_HASHES", ocr_hashes), \
                 patch.object(local_ocr, "MODEL_HASHES", ocr_hashes):
                base = Path(tmp)
                _app, _pkg, program, control = _make_packaged_app(
                    base, pub_b64, manifest_url=f"{srv.base_url}/releases/latest/download/update.json"
                )
                ws_uninit = workspace.WorkspaceContext(
                    base / "uninit_vault", workspace_id=None, format_version=None, created_at=None
                )

                # 6a. Uninitialized first-run workspace: dual-mode auth + OSError->403 (never 500) + no-store headers!
                with workspace.runtime_workspace_override(ws_uninit), \
                     workspace.local_data_override(control), \
                     patch.dict(os.environ, {"KNOWLEDGE_BRIDGE_PROTECTION_TEST_MODE": "1"}, clear=False):
                    with TestClient(web.app, base_url=ORIGIN, client=("127.0.0.1", 50000)) as client:
                        # Inject packaged ExtensionManager on app.state for end-to-end test
                        old_mgr = web.app.state.extension_manager
                        old_mgr.close()
                        web.app.state.extension_manager = ExtensionManager(
                            program,
                            local_data=control,
                            mutation_token=web.app.state.update_coordinator.mutation_token,
                        )
                        try:
                            # Peer check fails with OSError -> MUST return 403 (NOT 500) with no-store headers!
                            with patch("knowledge_bridge.windows_trust.verify_current_user_peer", side_effect=OSError("peer fail")):
                                r_deny = client.get("/api/extensions")
                            self.assertEqual(403, r_deny.status_code, r_deny.text)
                            self.assertEqual("no-store, max-age=0", r_deny.headers.get("cache-control"))
                            self.assertEqual("no-cache", r_deny.headers.get("pragma"))
                            self.assertEqual("nosniff", r_deny.headers.get("x-content-type-options"))

                            with patch("knowledge_bridge.windows_trust.verify_current_user_peer", return_value=None):
                                r_get = client.get("/api/extensions")
                                self.assertEqual(200, r_get.status_code, r_get.text)
                                self.assertEqual("no-store, max-age=0", r_get.headers.get("cache-control"))
                                body = r_get.json()
                                for key in ("packaged", "manifest_state", "manifest_checked_at", "manifest_error", "free_bytes", "extensions", "task"):
                                    self.assertIn(key, body)
                                self.assertTrue(body["packaged"])
                                self.assertEqual(["semantic", "ocr"], [e["id"] for e in body["extensions"]])

                                # Missing x-jiedu-local-action header on POST -> 403 + no-store headers!
                                r_nohdr = client.post(
                                    "/api/extensions/refresh",
                                    json={},
                                    headers={"Origin": ORIGIN, "Content-Type": "application/json"},
                                )
                                self.assertEqual(403, r_nohdr.status_code)
                                self.assertEqual("no-store, max-age=0", r_nohdr.headers.get("cache-control"))

                                hdrs = {
                                    "Origin": ORIGIN,
                                    "Content-Type": "application/json",
                                    "X-Jiedu-Local-Action": "1",
                                }
                                r_ref = client.post("/api/extensions/refresh", json={}, headers=hdrs)
                                self.assertEqual(200, r_ref.status_code, r_ref.text)
                                self.assertEqual("verified", r_ref.json()["manifest_state"])

                                # Explicit 404 / 400 / 403 mappings
                                r_404 = client.post("/api/extensions/bogus/install", json={}, headers=hdrs)
                                self.assertEqual(404, r_404.status_code)
                                self.assertEqual("no-store, max-age=0", r_404.headers.get("cache-control"))

                                r_400 = client.post(
                                    "/api/extensions/ocr/install",
                                    json={"network_mode": "invalid_mode"},
                                    headers=hdrs,
                                )
                                self.assertEqual(400, r_400.status_code)

                                r_403 = client.post(
                                    "/api/extensions/ocr/uninstall",
                                    json={"owner_confirmed": False},
                                    headers=hdrs,
                                )
                                self.assertEqual(403, r_403.status_code)

                                # 6a-2. SOCKS5 system proxy never returns 500 on refresh/install;
                                #       refresh accepts optional network_mode="direct" AND empty body!
                                socks_env = {
                                    "ALL_PROXY": "socks5://127.0.0.1:20808",
                                    "HTTP_PROXY": "socks5://127.0.0.1:20808",
                                    "HTTPS_PROXY": "socks5h://127.0.0.1:20808",
                                    "all_proxy": "socks5://127.0.0.1:20808",
                                    "http_proxy": "socks5://127.0.0.1:20808",
                                    "https_proxy": "socks5h://127.0.0.1:20808",
                                }
                                with patch.dict(os.environ, socks_env, clear=False), \
                                     patch.object(extension_manager, "proxy_bypass", return_value=False):
                                    # Without cache: system_proxy SOCKS5 -> HTTP 200 unavailable + clear Chinese guidance (never 500)!
                                    (control / "extensions" / "manifest-envelope.json").unlink(missing_ok=True)
                                    web.app.state.extension_manager._manifest_record = None
                                    web.app.state.extension_manager._manifest_state = None
                                    r_socks = client.post("/api/extensions/refresh", json={}, headers=hdrs)
                                    self.assertEqual(200, r_socks.status_code, r_socks.text)
                                    self.assertEqual("unavailable", r_socks.json()["manifest_state"])
                                    self.assertIn("代理", r_socks.json()["manifest_error"] or "")

                                    # Switching refresh to network_mode="direct" succeeds even under SOCKS5 env!
                                    r_direct = client.post("/api/extensions/refresh", json={"network_mode": "direct"}, headers=hdrs)
                                    self.assertEqual(200, r_direct.status_code, r_direct.text)
                                    self.assertEqual("verified", r_direct.json()["manifest_state"])

                                    # Refresh with empty body (no JSON bytes) stays 100% compatible!
                                    r_empty = client.post("/api/extensions/refresh", content=b"", headers=hdrs)
                                    self.assertEqual(200, r_empty.status_code, r_empty.text)
                                    self.assertEqual("cached", r_empty.json()["manifest_state"])

                                    # Refresh with invalid network_mode returns 400!
                                    r_bad_mode = client.post("/api/extensions/refresh", json={"network_mode": "ftp"}, headers=hdrs)
                                    self.assertEqual(400, r_bad_mode.status_code)

                                    # Install under SOCKS5 system_proxy marks task failed cleanly (never 500)!
                                    r_inst_socks = client.post(
                                        "/api/extensions/ocr/install",
                                        json={"network_mode": "system_proxy"},
                                        headers=hdrs,
                                    )
                                    self.assertEqual(200, r_inst_socks.status_code, r_inst_socks.text)
                                    st_socks_fail = _wait_task_states(web.app.state.extension_manager, {"failed", "completed"}, timeout=15.0)
                                    self.assertEqual("failed", st_socks_fail["task"]["state"], st_socks_fail)
                                    self.assertIn("代理", st_socks_fail["task"]["error"] or "")

                                # Malformed proxy URL (bad port / schemeless host:port) also never returns 500!
                                for bad_proxy in ("http://127.0.0.1:abc", "localhost:7890", "http://"):
                                    bad_env = {k: bad_proxy for k in ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "http_proxy", "https_proxy", "all_proxy")}
                                    with patch.dict(os.environ, bad_env, clear=False), \
                                         patch.object(extension_manager, "proxy_bypass", return_value=False):
                                        r_badp = client.post("/api/extensions/refresh", json={}, headers=hdrs)
                                        self.assertEqual(200, r_badp.status_code, r_badp.text)
                                        self.assertIn("代理", r_badp.json()["manifest_error"] or "")

                                # Unexpected ImportError inside _extensions_call maps to 409 (never 500)!
                                with patch.object(web.app.state.extension_manager, "refresh_manifest", side_effect=ImportError("socksio missing")):
                                    r_imp = client.post("/api/extensions/refresh", json={}, headers=hdrs)
                                self.assertEqual(409, r_imp.status_code)
                                self.assertEqual("no-store, max-age=0", r_imp.headers.get("cache-control"))

                                # P2-1: _suppress_http_logs suppresses httpx log records during refresh_manifest
                                #       (non-vacuous: proves real httpx.get IS captured outside the scope,
                                #        and NOT captured during refresh_manifest!).
                                import logging as _logging
                                import httpx as _httpx
                                httpx_logger = _logging.getLogger("httpx")
                                prev_level = httpx_logger.level
                                captured_logs = []

                                class _CapHandler(_logging.Handler):
                                    def emit(self, record):
                                        captured_logs.append(record.getMessage())

                                cap_h = _CapHandler()
                                httpx_logger.setLevel(_logging.INFO)
                                httpx_logger.addHandler(cap_h)
                                try:
                                    with _httpx.Client(trust_env=False) as probe_cli:
                                        probe_resp = probe_cli.get(f"{srv.base_url}/releases/latest/download/extensions.json")
                                        self.assertEqual(200, probe_resp.status_code)
                                    self.assertTrue(any("extensions.json" in msg for msg in captured_logs), captured_logs)
                                    captured_logs.clear()
                                    r_ref2 = client.post("/api/extensions/refresh", json={"network_mode": "direct"}, headers=hdrs)
                                    self.assertEqual(200, r_ref2.status_code)
                                finally:
                                    httpx_logger.removeHandler(cap_h)
                                    httpx_logger.setLevel(prev_level)
                                self.assertFalse(any("extensions.json" in msg for msg in captured_logs), captured_logs)

                                # Install OCR via API -> poll status WITHOUT calling _tree_has_no_links / os.walk -> uninstall!
                                r_inst = client.post(
                                    "/api/extensions/ocr/install",
                                    json={"network_mode": "direct"},
                                    headers=hdrs,
                                )
                                self.assertEqual(200, r_inst.status_code, r_inst.text)
                                done = _wait_task_states(web.app.state.extension_manager, {"completed", "failed"}, timeout=15.0)
                                self.assertEqual("completed", done["task"]["state"], done)

                                # P1-2: GET /api/extensions & _detect_component_state MUST NOT invoke _tree_has_no_links or os.walk!
                                with patch.object(extension_manager, "_tree_has_no_links", side_effect=AssertionError("polling must not walk tree")), \
                                     patch.object(os, "walk", side_effect=AssertionError("polling must not call os.walk")):
                                    r_poll = client.get("/api/extensions")
                                self.assertEqual(200, r_poll.status_code, r_poll.text)
                                ocr_item = next(x for x in r_poll.json()["extensions"] if x["id"] == "ocr")
                                self.assertEqual("installed", ocr_item["state"])
                                self.assertGreater(ocr_item["installed_bytes"], 0)

                                # P2-4: all_installed with ready=False sets restart_required=True!
                                with patch.object(
                                    web.app.state.extension_manager,
                                    "_detect_component_state",
                                    side_effect=lambda cid: {"id": cid, "state": "installed", "origin": "downloaded", "bytes": 100, "version": "1.3.2"},
                                ), patch.object(extension_manager, "semantic_runtime_available", return_value=False):
                                    st_need_restart = web.app.state.extension_manager.status()
                                sem_need_restart = next(x for x in st_need_restart["extensions"] if x["id"] == "semantic")
                                self.assertEqual("installed", sem_need_restart["state"])
                                self.assertFalse(sem_need_restart["ready"])
                                self.assertTrue(sem_need_restart["restart_required"])

                                r_un = client.post(
                                    "/api/extensions/ocr/uninstall",
                                    json={"owner_confirmed": True},
                                    headers=hdrs,
                                )
                                self.assertEqual(200, r_un.status_code, r_un.text)
                                self.assertEqual("uninstalled", r_un.json()["status"])

                                # update_admission_boundary: when admission.closed, GET /api/extensions & POST .../cancel
                                # stay allowed, while POST .../install returns 503 with no-store headers!
                                coord = web.app.state.update_coordinator
                                coord.admission.close()
                                try:
                                    self.assertEqual(200, client.get("/api/extensions").status_code)
                                    self.assertEqual(200, client.post("/api/extensions/ocr/cancel", json={}, headers=hdrs).status_code)
                                    r_503 = client.post("/api/extensions/ocr/install", json={"network_mode": "direct"}, headers=hdrs)
                                    self.assertEqual(503, r_503.status_code)
                                    self.assertEqual("no-store, max-age=0", r_503.headers.get("cache-control"))
                                finally:
                                    coord.admission.reopen()
                        finally:
                            web.app.state.extension_manager.close()

                # 6b. Initialized workspace: non-packaged 409, busy_details() blocking, & workspace_switch conflict wording!
                ws_init = workspace.initialize_workspace(base / "init_vault")
                with workspace.runtime_workspace_override(ws_init), \
                     workspace.local_data_override(base / "init_control"), \
                     patch("knowledge_bridge.windows_trust.verify_current_user_peer", return_value=None), \
                     patch.dict(os.environ, {"KNOWLEDGE_BRIDGE_PROTECTION_TEST_MODE": "1"}, clear=False):
                    with TestClient(web.app, base_url=ORIGIN, client=("127.0.0.1", 50000)) as client:
                        hdrs = _device_owner_headers(client)
                        # Default source-repo ExtensionManager is unpackaged -> GET 200 (packaged=False), install 409!
                        r_dev = client.get("/api/extensions")
                        self.assertEqual(200, r_dev.status_code, r_dev.text)
                        self.assertFalse(r_dev.json()["packaged"])
                        r_dev_409 = client.post("/api/extensions/ocr/install", json={"network_mode": "direct"}, headers=hdrs)
                        self.assertEqual(409, r_dev_409.status_code)
                        self.assertEqual("no-store, max-age=0", r_dev_409.headers.get("cache-control"))

                        # Unexpected OSError inside manager maps to 409 (NEVER 500) with no-store headers!
                        with patch.object(web.app.state.extension_manager, "refresh_manifest", side_effect=OSError("disk error")):
                            r_oserr = client.post("/api/extensions/refresh", json={}, headers=hdrs)
                        self.assertEqual(409, r_oserr.status_code)
                        self.assertEqual("no-store, max-age=0", r_oserr.headers.get("cache-control"))

                        # busy_details() reports extension_manager when active!
                        ext_mgr = web.app.state.extension_manager
                        with patch.object(ext_mgr, "is_busy", return_value=(True, "正在下载或安装可选扩展包")):
                            details = web.app.state.update_coordinator.busy_details()
                            self.assertTrue(details["has_blocking"])
                            self.assertTrue(any(b.get("kind") == "extension_manager" for b in details["blocking"]))

                        # WorkspaceSwitchCoordinator reports accurate extension_manager conflict wording!
                        token = web.app.state.update_coordinator.mutation_token
                        lease = token.acquire("extension_manager", "activate_semantic")
                        self.assertIsNotNone(lease)
                        try:
                            switch_coord = web._switch_coordinator(web.app)
                            with self.assertRaisesRegex(Exception, "安装或卸载扩展包"):
                                switch_coord.start_switch(str(base / "other_ws"))
                        finally:
                            token.release(lease)
        finally:
            srv.close()


if __name__ == "__main__":
    unittest.main()
