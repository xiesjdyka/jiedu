"""Regression tests for WO-004a: 4 guardrails, CAS hard-link pool, lock-free staging,
large-file cold-blob queue & API, Codex UNC/size guardrails, and Claude zip in-place patching.
"""
from __future__ import annotations

import errno
import hashlib
import json
import os
import stat
import tempfile
import threading
import unittest
import zipfile
from pathlib import Path
from unittest.mock import patch

from fastapi.testclient import TestClient

from knowledge_bridge import (
    attachment_integrity,
    attachment_policy,
    codex_source_adapter,
    official_export_import as oei,
    web,
)
from knowledge_bridge.archive_store import ArchiveStore, NormalizedAttachment, NormalizedMessage, archive_transaction
from knowledge_bridge.codex_source_adapter import CodexSourceAdapter
from knowledge_bridge.workspace import initialize_workspace, runtime_workspace_override


class AttachmentGuardrailsAndCasTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.ws = initialize_workspace(self.root / "vault")
        self.store = ArchiveStore(self.ws)

    def _new_session_with_msg(self, sid: str, mid: str = "m1", source_key: str = "codex") -> str:
        sess = self.store.ensure_session(
            source_key=source_key,
            source_session_id=sid,
            title=f"会话-{sid}",
            source_instance="test-inst",
        )
        self.store.append_normalized_message(
            sess["session_key"],
            NormalizedMessage(message_id=mid, role="user", content="测试正文"),
        )
        return sess["session_key"]

    def test_four_guardrails_unc_symlink_reparse_dir_sensitive_and_realpath_unc(self):
        # 1. UNC / remote file:// / NT device paths blocked BEFORE any os.lstat/realpath/stat
        unc_samples = (
            r"\\evil-server\share\secret.pdf",
            "//evil-server/share/secret.pdf",
            r"\\?\UNC\evil-server\share\secret.pdf",
            r"\\.\UNC\evil-server\share\secret.pdf",
            r"\\.\PhysicalDrive0",
            "file://evil-server/share/secret.pdf",
        )
        with patch.object(os, "lstat", side_effect=AssertionError("UNC path must not call lstat")), \
             patch.object(os.path, "realpath", side_effect=AssertionError("UNC path must not call realpath")):
            for sample in unc_samples:
                res = attachment_policy.inspect_local_attachment_source(sample, workspace_root=self.ws.root)
                self.assertFalse(res.allowed, sample)
                self.assertEqual("skipped_policy", res.status, sample)
                self.assertEqual("unc_network_path_blocked", res.reason, sample)

        # Standard drive path & Windows extended drive path \\?\C:\... must NOT be falsely blocked as UNC
        normal = self.root / "normal_doc.txt"
        normal.write_text("safe normal content", encoding="utf-8")
        ok = attachment_policy.inspect_local_attachment_source(normal, workspace_root=self.ws.root)
        self.assertTrue(ok.allowed)
        self.assertEqual("available", ok.status)
        if os.name == "nt":
            ext_path = "\\\\?\\" + str(normal.resolve())
            self.assertFalse(attachment_policy.is_unc_or_device_path(ext_path))
            ok_ext = attachment_policy.inspect_local_attachment_source(ext_path, workspace_root=self.ws.root)
            self.assertTrue(ok_ext.allowed)

        # 2. Directory -> skipped_directory (no recursion)
        folder = self.root / "sub_dir"
        folder.mkdir()
        (folder / "nested.txt").write_text("nested", encoding="utf-8")
        res_dir = attachment_policy.inspect_local_attachment_source(folder, workspace_root=self.ws.root)
        self.assertFalse(res_dir.allowed)
        self.assertEqual("skipped_directory", res_dir.status)

        # 2b. Windows reparse point / symlink blocked via lstat
        fake_reparse_stat = os.stat_result((stat.S_IFREG | 0o644, 0, 0, 1, 0, 0, 10, 0, 0, 0))
        class _ReparseStat:
            st_mode = fake_reparse_stat.st_mode
            st_size = 10
            st_mtime_ns = 123
            st_file_attributes = 0x0400  # FILE_ATTRIBUTE_REPARSE_POINT
        with patch.object(os, "lstat", return_value=_ReparseStat()):
            res_rp = attachment_policy.inspect_local_attachment_source(normal, workspace_root=self.ws.root)
        self.assertFalse(res_rp.allowed)
        self.assertEqual("skipped_policy", res_rp.status)
        self.assertEqual("symlink_or_reparse_blocked", res_rp.reason)

        # 2c. Realpath resolving through a local junction to UNC MUST be blocked on Gate 3 secondary UNC check
        with patch.object(os.path, "realpath", return_value=r"\\remote-host\share\mapped.txt"):
            res_junc_unc = attachment_policy.inspect_local_attachment_source(normal, workspace_root=self.ws.root)
        self.assertFalse(res_junc_unc.allowed)
        self.assertEqual("skipped_policy", res_junc_unc.status)
        self.assertEqual("resolved_unc_network_path_blocked", res_junc_unc.reason)

        # 3. Case-insensitive sensitive / credential / Jiedu control directory blacklist
        sensitive_rel_paths = (
            ".env",
            ".ENV.Production",
            "certs/server.PEM",
            "certs/tls.key",
            "certs/bundle.p12",
            "certs/store.pfx",
            "certs/java.jks",
            "vault/pass.kdbx",
            "keys/ID_RSA",
            "keys/id_ed25519",
            "keys/id_ecdsa",
            ".ssh/config",
            ".AWS/credentials",
            ".gnupg/secring.gpg",
            "Chrome/Default/Login Data",
            "Chrome/Default/Cookies",
            "Chrome/Local State",
            "Chrome/Default/Web Data",
        )
        for rel in sensitive_rel_paths:
            p = self.root / "sens" / rel
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_bytes(b"SECRET")
            r = attachment_policy.inspect_local_attachment_source(p, workspace_root=self.ws.root)
            self.assertFalse(r.allowed, rel)
            self.assertEqual("skipped_sensitive", r.status, rel)

        # Workspace .jiedu/protected, .jiedu/control, .jiedu/keys blocked by exact segment; similar filename allowed
        for sub in ("protected", "control", "keys"):
            jp = self.ws.root / ".jiedu" / sub / "secret.json"
            jp.parent.mkdir(parents=True, exist_ok=True)
            jp.write_text('{"secret":true}', encoding="utf-8")
            rj = attachment_policy.inspect_local_attachment_source(jp, workspace_root=self.ws.root)
            self.assertFalse(rj.allowed, sub)
            self.assertEqual("skipped_sensitive", rj.status, sub)

        safe_similar = self.ws.root / "03_知识" / "protected_guide.md"
        safe_similar.write_text("regular note mentioning protected", encoding="utf-8")
        self.assertTrue(
            attachment_policy.inspect_local_attachment_source(safe_similar, workspace_root=self.ws.root).allowed
        )

    def test_cas_hardlink_pool_independence_and_cross_volume_fallback(self):
        payload = b"shared-evidence-bytes-" * 64
        expected_sha = hashlib.sha256(payload).hexdigest()
        src = self.root / "shared.bin"
        src.write_bytes(payload)

        sk1 = self._new_session_with_msg("cas-1")
        sk2 = self._new_session_with_msg("cas-2")

        r1 = self.store.reconcile_attachments(sk1, "m1", [NormalizedAttachment("ref1", "shared.bin", src)])[0]
        r2 = self.store.reconcile_attachments(sk2, "m1", [NormalizedAttachment("ref1", "shared.bin", src)])[0]

        self.assertEqual("available", r1["status"])
        self.assertEqual("available", r2["status"])
        self.assertFalse(r1["duplicate"])
        self.assertFalse(r1["pool_deduplicated"])
        self.assertFalse(r2["duplicate"])
        self.assertTrue(r2["pool_deduplicated"])
        self.assertEqual(r1["blob_path"], r2["blob_path"])
        self.assertTrue(r1["blob_path"].startswith(f".jiedu/blobs/{expected_sha[:2]}/{expected_sha}.bin"))

        blob_abs = self.ws.root / r1["blob_path"]
        s1_abs = self.ws.root / r1["stored_path"]
        s2_abs = self.ws.root / r2["stored_path"]
        self.assertTrue(blob_abs.is_file() and s1_abs.is_file() and s2_abs.is_file())
        # Same-volume NTFS hard link shares the exact inode
        self.assertEqual(os.stat(blob_abs).st_ino, os.stat(s1_abs).st_ino)
        self.assertEqual(os.stat(blob_abs).st_ino, os.stat(s2_abs).st_ino)

        # Deleting original source AND deleting session 1 copy leaves pool blob & session 2 copy 100% intact
        src.unlink()
        s1_abs.unlink()
        self.assertEqual(payload, blob_abs.read_bytes())
        self.assertEqual(payload, s2_abs.read_bytes())

        # Cross-volume / EXDEV hard-link fallback copies independently into session 3's 02_附件/
        sk3 = self._new_session_with_msg("cas-3")
        src3 = self.root / "shared3.bin"
        src3.write_bytes(payload)
        real_link = os.link
        def _exdev_on_session_link(src_p, dst_p):
            if "02_附件" in str(dst_p):
                raise OSError(errno.EXDEV, "cross-device link")
            return real_link(src_p, dst_p)
        with patch.object(attachment_integrity.os, "link", side_effect=_exdev_on_session_link):
            r3 = self.store.reconcile_attachments(sk3, "m1", [NormalizedAttachment("ref3", "shared3.bin", src3)])[0]
        s3_abs = self.ws.root / r3["stored_path"]
        self.assertTrue(s3_abs.is_file())
        self.assertEqual(payload, s3_abs.read_bytes())
        self.assertNotEqual(os.stat(blob_abs).st_ino, os.stat(s3_abs).st_ino)

    def test_lock_free_streaming_copy_does_not_hold_archive_store_lock(self):
        sk1 = self._new_session_with_msg("lock-1")
        sk2 = self._new_session_with_msg("lock-2")
        src = self.root / "slow.bin"
        src.write_bytes(b"slow-stream-payload")

        entered_copy = threading.Event()
        release_copy = threading.Event()
        other_session_completed = threading.Event()
        orig_store_blob = attachment_integrity.store_blob_verified

        def _slow_store_blob(*args, **kwargs):
            entered_copy.set()
            release_copy.wait(timeout=5.0)
            return orig_store_blob(*args, **kwargs)

        errors = []
        def _worker():
            try:
                with patch("knowledge_bridge.archive_store.store_blob_verified", side_effect=_slow_store_blob):
                    self.store.reconcile_attachments(sk1, "m1", [NormalizedAttachment("slow", "slow.bin", src)])
            except BaseException as exc:
                errors.append(exc)

        t = threading.Thread(target=_worker)
        t.start()
        self.assertTrue(entered_copy.wait(timeout=3.0), "staging never started")
        try:
            # While session 1 is streaming into CAS pool, session 2 MUST acquire archive-store.lock freely!
            res2 = self.store.append_normalized_message(
                sk2,
                NormalizedMessage(message_id="m2", role="assistant", content="锁外并发写入成功"),
            )
            self.assertTrue(res2["saved"])
            other_session_completed.set()
        finally:
            release_copy.set()
            t.join(timeout=5.0)

        self.assertEqual([], errors)
        self.assertTrue(other_session_completed.is_set())

    def test_mid_stream_growth_exceeding_limit_aborts_and_enqueues_skipped_oversize(self):
        sk = self._new_session_with_msg("grow-1")
        src = self.root / "growing.bin"
        src.write_bytes(b"A" * 512)

        # Simulate file growing past limit mid-copy (lstat says 512 <= 1024, stream reads > 1024)
        with patch.object(attachment_policy, "DEFAULT_MAX_AUTO_ARCHIVE_BYTES", 1024), \
             patch("knowledge_bridge.archive_store.store_blob_verified",
                   side_effect=attachment_integrity.AttachmentSizeLimitExceeded(2048, 1024)):
            row = self.store.reconcile_attachments(sk, "m1", [NormalizedAttachment("grow", "growing.bin", src)])[0]

        self.assertEqual("skipped_oversize", row["status"])
        self.assertFalse(row["missing"])
        self.assertTrue(row["skipped"])
        # Verify real mid-stream check in _stream_to_temp cleans up partial temp file
        big = self.root / "big_direct.bin"
        big.write_bytes(b"B" * (2 * 1024 * 1024))
        stage_root = self.root / "stage_check"
        with self.assertRaises(attachment_integrity.AttachmentSizeLimitExceeded):
            attachment_integrity.store_blob_verified(stage_root, ".bin", source=big, max_bytes=1024 * 1024)
        self.assertEqual([], list((stage_root / ".staging").glob(".attachment-*")))

    def test_legacy_missing_true_ledger_normalizes_to_source_missing(self):
        sk = self._new_session_with_msg("legacy-1")
        sess = self.store.session(sk)
        ledger = self.ws.root / sess["relative_path"] / "03_元数据" / "attachments.jsonl"
        ledger.parent.mkdir(parents=True, exist_ok=True)
        legacy_row = {
            "source_message_id": "m1",
            "source_reference": "old-ref",
            "original_name": "old.png",
            "missing": True,
            "sha256": None,
            "stored_path": None,
        }
        ledger.write_text(json.dumps(legacy_row, ensure_ascii=False) + "\n", encoding="utf-8")
        rows = self.store.attachment_status(sk)
        self.assertEqual(1, len(rows))
        self.assertEqual("source_missing", rows[0]["status"])
        self.assertTrue(rows[0]["missing"])

    def test_large_file_cold_blob_queue_api_confirm_ignore_idempotency_conflict_and_cross_vol(self):
        sk = self._new_session_with_msg("cold-1")
        big_file = self.root / "huge_video.mp4"
        big_bytes = b"VIDEO-DATA-" * 500
        big_file.write_bytes(big_bytes)
        expected_sha = hashlib.sha256(big_bytes).hexdigest()

        with patch.object(attachment_policy, "DEFAULT_MAX_AUTO_ARCHIVE_BYTES", 1024):
            row = self.store.reconcile_attachments(
                sk, "m1", [NormalizedAttachment("delivery:big1", "huge_video.mp4", big_file)]
            )[0]
        self.assertEqual("skipped_oversize", row["status"])
        self.assertFalse(row["missing"])

        # Queue JSON MUST NOT leak raw local path
        queue_text = (self.ws.queues / "large-attachments.json").read_text(encoding="utf-8")
        self.assertNotIn(str(self.root), queue_text)
        self.assertNotIn(str(big_file), queue_text)

        origin = "http://127.0.0.1:8765"
        headers = {"Origin": origin, "Host": "127.0.0.1:8765", "x-jiedu-local-action": "1"}
        with runtime_workspace_override(self.ws), \
             patch.object(web, "active_workspace", return_value=self.ws), \
             patch.object(web, "_owner", return_value=None), \
             patch.object(web, "_owner_read", return_value=None), \
             patch.object(web.app.state, "knowledge_objects", object(), create=True):
            client = TestClient(web.app)
            listed = client.get("/api/original-archives/large-attachments", headers=headers)
            self.assertEqual(200, listed.status_code, listed.text)
            self.assertIn("no-store", listed.headers.get("cache-control", ""))
            body = listed.json()
            self.assertEqual(1, body["counts"]["pending"])
            item = body["items"][0]
            self.assertNotIn("local_path", item)
            item_id = item["item_id"]

            # 0. Cross-origin POST is rejected with 403 by _same_origin
            evil_post = client.post(
                f"/api/original-archives/large-attachments/{item_id}/confirm",
                json={},
                headers={"Origin": "https://evil.example", "Host": "127.0.0.1:8765"},
            )
            self.assertEqual(403, evil_post.status_code)

            # 1. Source mutated -> 409 conflict (never silently accept impostor)
            orig_stat = big_file.stat()
            big_file.write_bytes(big_bytes + b"TAMPERED")
            conflict = client.post(f"/api/original-archives/large-attachments/{item_id}/confirm", json={}, headers=headers)
            self.assertEqual(409, conflict.status_code, conflict.text)

            # Restore exact original bytes & mtime_ns
            big_file.write_bytes(big_bytes)
            os.utime(big_file, ns=(orig_stat.st_atime_ns, orig_stat.st_mtime_ns))

            # 2. Confirm cold-blob archive -> succeeds, stores in .jiedu/cold-blobs/ + hard-links to 02_附件/, cleans locator
            confirmed = client.post(f"/api/original-archives/large-attachments/{item_id}/confirm", json={}, headers=headers)
            self.assertEqual(200, confirmed.status_code, confirmed.text)
            self.assertIn("no-store", confirmed.headers.get("cache-control", ""))
            cdata = confirmed.json()
            self.assertTrue(cdata["ok"])
            self.assertFalse(cdata["already_archived"])
            self.assertEqual("archived_cold", cdata["item"]["status"])
            self.assertEqual(expected_sha, cdata["item"]["sha256"])
            self.assertTrue(cdata["item"]["cold_blob_path"].startswith(f".jiedu/cold-blobs/{expected_sha[:2]}/"))

            # Verify 0 extra bytes on same volume (hard link shares inode) & locator erased
            cold_abs = self.ws.root / cdata["item"]["cold_blob_path"]
            sess_abs = self.ws.root / cdata["item"]["stored_path"]
            self.assertEqual(os.stat(cold_abs).st_ino, os.stat(sess_abs).st_ino)
            locators_after = json.loads((self.ws.state / "large-attachment-locators.json").read_text(encoding="utf-8"))
            self.assertNotIn(item_id, locators_after.get("locators", {}))

            # Verify ledger upgraded to available
            att_rows = self.store.attachment_status(sk)
            self.assertEqual("available", att_rows[0]["status"])
            self.assertFalse(att_rows[0]["missing"])
            self.assertEqual("cold_blob", att_rows[0]["storage_tier"])

            # 3. Repeat confirm is strictly idempotent (already_archived=True, 200 OK)
            again = client.post(f"/api/original-archives/large-attachments/{item_id}/confirm", json={}, headers=headers)
            self.assertEqual(200, again.status_code)
            self.assertTrue(again.json()["already_archived"])

            # 4. Cross-volume cold-blob confirm MUST keep ONLY single entity in .jiedu/cold-blobs/ (no double copy!)
            sk_xv = self._new_session_with_msg("cold-xv")
            big2 = self.root / "huge_cross_vol.mkv"
            big2_bytes = b"CROSS-VOL-MKV-" * 400
            big2.write_bytes(big2_bytes)
            with patch.object(attachment_policy, "DEFAULT_MAX_AUTO_ARCHIVE_BYTES", 1024):
                self.store.reconcile_attachments(sk_xv, "m1", [NormalizedAttachment("big2", "huge_cross_vol.mkv", big2)])
            pending_items = client.get("/api/original-archives/large-attachments?status=pending", headers=headers).json()["items"]
            xv_id = pending_items[0]["item_id"]
            real_link = os.link
            def _exdev_on_sess(s, d):
                if "02_附件" in str(d):
                    raise OSError(errno.EXDEV, "cross-device")
                return real_link(s, d)
            with patch.object(attachment_integrity.os, "link", side_effect=_exdev_on_sess):
                xv_resp = client.post(f"/api/original-archives/large-attachments/{xv_id}/confirm", json={}, headers=headers)
            self.assertEqual(200, xv_resp.status_code, xv_resp.text)
            xv_item = xv_resp.json()["item"]
            self.assertTrue(xv_item["stored_path"].startswith(".jiedu/cold-blobs/"))
            xv_sess_folder = self.ws.root / self.store.session(sk_xv)["relative_path"] / "02_附件"
            self.assertEqual([], list(xv_sess_folder.glob("*.mkv")), "cross-volume cold-blob must not double-copy")

            # 5. Ignore flow marks ignored, erases private locator, and same fingerprint never re-prompts
            sk_ig = self._new_session_with_msg("cold-ig")
            big3 = self.root / "ignore_me.zip"
            big3.write_bytes(b"ZIP-IGNORE-" * 400)
            with patch.object(attachment_policy, "DEFAULT_MAX_AUTO_ARCHIVE_BYTES", 1024):
                self.store.reconcile_attachments(sk_ig, "m1", [NormalizedAttachment("big3", "ignore_me.zip", big3)])
            ig_id = client.get("/api/original-archives/large-attachments?status=pending", headers=headers).json()["items"][0]["item_id"]
            ig_resp = client.post(f"/api/original-archives/large-attachments/{ig_id}/ignore", json={}, headers=headers)
            self.assertEqual(200, ig_resp.status_code)
            self.assertEqual("ignored", ig_resp.json()["item"]["status"])
            locators_ig = json.loads((self.ws.state / "large-attachment-locators.json").read_text(encoding="utf-8"))
            self.assertNotIn(ig_id, locators_ig.get("locators", {}))

            # Re-sync same oversize file fingerprint -> stays ignored, does not re-create pending
            with patch.object(attachment_policy, "DEFAULT_MAX_AUTO_ARCHIVE_BYTES", 1024):
                self.store.reconcile_attachments(sk_ig, "m1", [NormalizedAttachment("big3", "ignore_me.zip", big3)])
            after_ig = client.get("/api/original-archives/large-attachments?status=pending", headers=headers).json()
            self.assertEqual(0, after_ig["counts"]["pending"])
            self.assertEqual(1, after_ig["counts"]["ignored"])

    def test_claude_official_zip_in_place_patch_and_codex_unc_oversize_guardrails(self):
        # Part A: Claude local session with claude:<id> AND bare <id> missing attachments patched in-place by official .zip
        conv_uuid = "99999999-8888-7777-6666-555555555555"
        msg_uuid = "msg-claude-001"
        local_sess = self.store.ensure_session(
            source_key="claude",
            source_session_id=conv_uuid,
            title="本机 Claude 原标题",
            source_instance="claude:localhash1234",
            acquisition_method="claude_local_cache_readonly",
        )
        local_key = local_sess["session_key"]
        self.store.append_normalized_message(
            local_key,
            NormalizedMessage(
                message_id=msg_uuid,
                role="user",
                content="本机精简后保留的原始正文",
                attachments=(
                    NormalizedAttachment(reference="claude:att-img-01", original_name="arch.png", local_path=None),
                    NormalizedAttachment(reference="att-bare-02", original_name="notes.txt", local_path=None),
                    NormalizedAttachment(reference="claude:att-still-missing", original_name="lost.bin", local_path=None),
                ),
            ),
        )
        raw_before = (self.ws.raw_message_store / f"{local_key}.jsonl").read_bytes()
        img_bytes = b"\x89PNG\r\n\x1a\nPATCHED_ARCH_PNG"
        extra_bytes = b"EXTRA_FILES_V2_ATTACHMENT"

        zip_path = self.root / "claude-patch.zip"
        conversations = [
            {
                "uuid": conv_uuid,
                "name": "官网改过的新标题（原位补洞不可覆写）",
                "created_at": "2026-12-10T08:00:00Z",
                "chat_messages": [
                    {
                        "uuid": msg_uuid,
                        "sender": "human",
                        "text": "官网导出里有微小格式差异的正文（不可覆写本机正文）",
                        "created_at": "2026-12-10T08:01:00Z",
                        "attachments": [
                            {
                                "uuid": "att-bare-02",
                                "file_name": "notes.txt",
                                "file_type": "text/plain",
                                "extracted_content": "内联文本补洞内容",
                            },
                        ],
                        "files": [
                            {"file_uuid": "att-img-01", "file_name": "arch.png", "file_type": "image/png"},
                            {"file_uuid": "att-still-missing", "file_name": "lost.bin", "file_type": "application/octet-stream"},
                        ],
                        "files_v2": [
                            {"attachment_id": "att-new-v2", "filename": "extra.txt", "mime_type": "text/plain"},
                        ],
                    }
                ],
            }
        ]
        with zipfile.ZipFile(zip_path, "w") as zf:
            zf.writestr("conversations.json", json.dumps(conversations, ensure_ascii=False))
            zf.writestr("attachments/att-img-01/arch.png", img_bytes)
            zf.writestr("attachments/att-new-v2/extra.txt", extra_bytes)

        # Preview identifies in-place target without writing anything
        preview = oei.preview_official_export(zip_path, self.ws)
        self.assertEqual(0, preview["new_sessions"])
        self.assertEqual(1, preview["existing_sessions"])
        self.assertEqual(1, preview["patchable_sessions"])
        self.assertEqual(3, preview["patchable_attachments"])

        # Import patches local session in place: 0 new sessions, original body & title untouched, 3 patched
        patched = oei.import_official_export(zip_path, self.ws, convert_attachments=True)
        self.assertTrue(patched["ok"])
        self.assertEqual(0, patched["sessions_imported"])
        self.assertEqual(1, patched["patched_sessions"])
        self.assertEqual(3, patched["patched_attachments"])
        self.assertEqual(1, patched["attachments_missing"])
        self.assertEqual([], patched["errors"])

        # Confirm NO duplicate session created & original raw message JSONL + title untouched
        all_sessions = self.store._registry()["sessions"]
        self.assertEqual(1, len([s for s in all_sessions.values() if s["source_session_id"] == conv_uuid]))
        self.assertEqual(raw_before, (self.ws.raw_message_store / f"{local_key}.jsonl").read_bytes())
        self.assertEqual("本机 Claude 原标题", self.store.session(local_key)["title"])

        # Confirm exact references flipped to available without orphan missing rows
        rows_by_ref = {r["source_reference"]: r for r in self.store.attachment_status(local_key)}
        self.assertEqual({"claude:att-img-01", "att-bare-02", "claude:att-still-missing", "claude:att-new-v2"}, set(rows_by_ref))
        self.assertEqual("available", rows_by_ref["claude:att-img-01"]["status"])
        self.assertEqual(img_bytes, (self.ws.root / rows_by_ref["claude:att-img-01"]["stored_path"]).read_bytes())
        self.assertEqual("available", rows_by_ref["att-bare-02"]["status"])
        self.assertEqual("available", rows_by_ref["claude:att-new-v2"]["status"])
        self.assertEqual("source_missing", rows_by_ref["claude:att-still-missing"]["status"])

        # Confirm conversation.md & manifest.json refreshed with patched hashes and counts
        sess_folder = self.ws.root / self.store.session(local_key)["relative_path"]
        conv_md = (sess_folder / "01_对话" / "conversation.md").read_text(encoding="utf-8")
        self.assertIn(hashlib.sha256(img_bytes).hexdigest(), conv_md)
        manifest = json.loads((sess_folder / "03_元数据" / "manifest.json").read_text(encoding="utf-8"))
        self.assertEqual(3, manifest["available_attachment_count"])
        self.assertEqual(1, manifest["missing_attachment_count"])

        # Re-importing same zip is strictly idempotent (0 patched, 0 redundant missing ledger lines)
        ledger_before = (sess_folder / "03_元数据" / "attachments.jsonl").read_bytes()
        second = oei.import_official_export(zip_path, self.ws)
        self.assertEqual(0, second["patched_sessions"])
        self.assertEqual(0, second["patched_attachments"])
        self.assertEqual(3, second["attachments_deduplicated"])
        self.assertEqual(ledger_before, (sess_folder / "03_元数据" / "attachments.jsonl").read_bytes())

        # Part B: Codex UNC / oversize / sensitive / directory guardrails end-to-end
        codex_home = self.root / "codex_home"
        (codex_home / "sessions").mkdir(parents=True)
        (codex_home / "attachments").mkdir(parents=True)
        big_mp4 = self.root / "demo_big.mp4"
        big_mp4.write_bytes(b"MP4-BIG-" * 400)
        env_file = self.root / ".env"
        env_file.write_text("SECRET=1", encoding="utf-8")
        sub_folder = self.root / "folder_ref"
        sub_folder.mkdir()

        rollout = codex_home / "sessions" / "rollout-guard.jsonl"
        events = [
            {"timestamp": "2026-12-10T00:00:00Z", "type": "session_meta", "payload": {"id": "codex-guard-1"}},
            {
                "timestamp": "2026-12-10T00:00:01Z",
                "type": "response_item",
                "payload": {
                    "type": "message",
                    "id": "u-guard",
                    "role": "user",
                    "content": [
                        {"type": "input_text", "text": "检查安全护栏"},
                        {"type": "input_file", "path": r"\\evil-smb\share\leak.pdf", "name": "leak.pdf"},
                        {"type": "input_file", "path": str(env_file), "name": ".env"},
                        {"type": "input_file", "path": str(sub_folder), "name": "folder_ref"},
                    ],
                },
            },
            {
                "timestamp": "2026-12-10T00:00:02Z",
                "type": "response_item",
                "payload": {
                    "type": "message",
                    "id": "a-guard",
                    "role": "assistant",
                    "phase": "final",
                    "content": [
                        {
                            "type": "output_text",
                            "text": f"交付 [大视频]({big_mp4}) 与 [远程](//evil-smb/share/remote.mp4)",
                        }
                    ],
                },
            },
        ]
        rollout.write_text("".join(json.dumps(e, ensure_ascii=False) + "\n" for e in events), encoding="utf-8")

        adapter = CodexSourceAdapter(self.ws, codex_home=codex_home, machine_data=self.root / "codex_local")
        adapter.configure(policy="all", owner_confirmed=True)
        with patch.object(attachment_policy, "DEFAULT_MAX_AUTO_ARCHIVE_BYTES", 1024):
            adapter.sync(manual=True)

        codex_sess = next(s for s in self.store._registry()["sessions"].values() if s["source_session_id"] == "codex-guard-1")
        codex_atts = {r["original_name"]: r for r in self.store.attachment_status(codex_sess["session_key"])}
        self.assertEqual("skipped_policy", codex_atts["leak.pdf"]["status"])
        self.assertEqual("skipped_policy", codex_atts["remote.mp4"]["status"])
        self.assertEqual("skipped_sensitive", codex_atts[".env"]["status"])
        self.assertEqual("skipped_directory", codex_atts["folder_ref"]["status"])
        self.assertEqual("skipped_oversize", codex_atts["demo_big.mp4"]["status"])
        # All skipped_* are deterministic non-missing -> 0 retryable missing attachments!
        self.assertEqual(0, adapter.status()["missing_attachment_count"])
        queued = attachment_policy.list_large_attachments(self.ws, status="pending")
        self.assertTrue(any(it["original_name"] == "demo_big.mp4" for it in queued["items"]))

    def test_p0_mixed_slash_and_encoded_file_uri_unc_variants_blocked_before_syscalls(self):
        # P0 #1: Every mixed-slash, device-namespace, and encoded/uppercase file:// UNC variant MUST be blocked
        # BEFORE any os.lstat, os.path.realpath, or Path.resolve syscall.
        evil_variants = (
            r"\/evil-server\share\a.pdf",
            r"/\evil-server\share\a.pdf",
            r"\/?\UNC\evil-server\share\a.pdf",
            r"\/.\PhysicalDrive0",
            r"\\.\C:\Windows\win.ini",
            r"file:///\evil\share\a.pdf",
            "file://localhost/%5cevil/share/a.pdf",
            "file:///%5c%5cevil/share/a.pdf",
            "file:///%255c%255cevil/share/a.pdf",
            "FILE://EVIL-HOST/share/a.pdf",
            "FILE:///\\evil\\share\\a.pdf",
        )
        codex_home = self.root / "codex_p0"
        (codex_home / "attachments").mkdir(parents=True)
        adapter = CodexSourceAdapter(self.ws, codex_home=codex_home, machine_data=self.root / "codex_p0_local")

        with patch.object(os, "lstat", side_effect=AssertionError("UNC variant must not call lstat")), \
             patch.object(os.path, "realpath", side_effect=AssertionError("UNC variant must not call realpath")), \
             patch.object(Path, "resolve", side_effect=AssertionError("UNC variant must not call Path.resolve")):
            for sample in evil_variants:
                self.assertTrue(attachment_policy.is_unc_or_device_path(sample), sample)
                insp = attachment_policy.inspect_local_attachment_source(sample, workspace_root=self.ws.root)
                self.assertFalse(insp.allowed, sample)
                self.assertEqual("skipped_policy", insp.status, sample)
                self.assertIsNone(adapter._resolve_attachment(sample), sample)
                att = adapter._attachment({"type": "input_file", "path": sample, "name": "a.pdf"})
                self.assertEqual("skipped_policy", att.policy_status, sample)
                self.assertIsNone(att.local_path, sample)
                delivs = adapter._delivery_attachments(f"[f](<{sample}>)", "assistant", "final")
                if sample.casefold().endswith(".pdf"):
                    self.assertEqual(1, len(delivs), sample)
                    self.assertEqual("skipped_policy", delivs[0].policy_status, sample)
                else:
                    self.assertEqual([], delivs, sample)

        # Malformed IPv6 file:// URIs must fail-closed to True without crashing urlparse or Codex parser
        malformed_ipv6_uris = (
            "file://[invalid/share/a.txt",
            "file://[invalid/share/a.txt]",
            "FILE://[invalid/share/a.txt",
            "file://[invalid]/share/a.txt",
        )
        with patch.object(os, "lstat", side_effect=AssertionError("malformed URI must not call lstat")), \
             patch.object(os.path, "realpath", side_effect=AssertionError("malformed URI must not call realpath")), \
             patch.object(Path, "resolve", side_effect=AssertionError("malformed URI must not call Path.resolve")):
            for bad_uri in malformed_ipv6_uris:
                self.assertTrue(attachment_policy.is_unc_or_device_path(bad_uri), bad_uri)
                insp = attachment_policy.inspect_local_attachment_source(bad_uri, workspace_root=self.ws.root)
                self.assertFalse(insp.allowed, bad_uri)
                self.assertEqual("skipped_policy", insp.status, bad_uri)
                self.assertIsNone(adapter._resolve_attachment(bad_uri), bad_uri)
                att = adapter._attachment({"type": "input_file", "path": bad_uri, "name": "a.txt"})
                self.assertEqual("skipped_policy", att.policy_status, bad_uri)
                self.assertIsNone(att.local_path, bad_uri)
                delivs_angle = adapter._delivery_attachments(f"[f](<{bad_uri}>)", "assistant", "final")
                delivs_plain = adapter._delivery_attachments(f"[f]({bad_uri})", "assistant", "final")
                if bad_uri.casefold().endswith(".txt"):
                    self.assertEqual(1, len(delivs_angle), bad_uri)
                    self.assertEqual("skipped_policy", delivs_angle[0].policy_status, bad_uri)
                    self.assertEqual(1, len(delivs_plain), bad_uri)
                    self.assertEqual("skipped_policy", delivs_plain[0].policy_status, bad_uri)
                else:
                    self.assertEqual([], delivs_angle, bad_uri)
                    self.assertEqual([], delivs_plain, bad_uri)
        # Defense-in-depth: Codex urlparse guards alone also survive malformed IPv6 URIs without ValueError
        with patch.object(codex_source_adapter, "is_unc_or_device_path", return_value=False):
            self.assertIsNone(adapter._resolve_attachment("file://[invalid/share/a.txt"))
            self.assertEqual(
                [],
                adapter._delivery_attachments("[f](<file://[invalid/share/a.txt>)", "assistant", "final"),
            )
            bad_file_att = adapter._attachment({"type": "input_file", "path": "file://[invalid/share/a.txt"})
            self.assertIsNone(bad_file_att.local_path)
            self.assertEqual("a.txt", bad_file_att.original_name)
            bad_http_att = adapter._attachment({"type": "input_file", "url": "http://[invalid/share/a.txt"})
            self.assertEqual("a.txt", bad_http_att.original_name)

        # Valid uppercase local FILE:/// drive URI MUST NOT be falsely blocked
        local_doc = self.root / "local_ok.txt"
        local_doc.write_text("ok", encoding="utf-8")
        if os.name == "nt":
            file_uri = "FILE:///" + str(local_doc.resolve()).replace("\\", "/")
            self.assertFalse(attachment_policy.is_unc_or_device_path(file_uri))
            self.assertIsNotNone(adapter._resolve_attachment(file_uri))

    def test_p1_concurrent_rename_delivery_anti_impostor_and_no_ghost_large_enqueue(self):
        # Defect A: Session renamed between Phase 1 and Phase 3 MUST NOT write stale OldTitle stored_path
        sess = self.store.ensure_session(
            source_key="codex",
            source_session_id="race-rename",
            title="OldTitle",
            source_instance="test-inst",
        )
        sk = sess["session_key"]
        self.store.append_normalized_message(sk, NormalizedMessage(message_id="m1", role="user", content="正文"))
        f1 = self.root / "race1.txt"
        f1.write_bytes(b"first-content")
        spec1 = NormalizedAttachment("ref1", "race1.txt", f1)
        self.store.reconcile_attachments(sk, "m1", [spec1])

        f2 = self.root / "race2.txt"
        f2.write_bytes(b"second-content")
        spec2 = NormalizedAttachment("ref2", "race2.txt", f2)
        orig_archive = self.store._archive_normalized_attachment

        def _rename_during_stage(item, spec, mid, *args, **kwargs):
            # Trigger concurrent rename while Thread 1 is in lock-free Phase 2!
            self.store.ensure_session(
                source_key="codex",
                source_session_id="race-rename",
                title="NewTitle",
                source_instance="test-inst",
            )
            return orig_archive(item, spec, mid, *args, **kwargs)

        with patch.object(self.store, "_archive_normalized_attachment", side_effect=_rename_during_stage):
            rows = self.store.reconcile_attachments(sk, "m1", [spec1, spec2])

        new_sess = self.store.session(sk)
        self.assertIn("NewTitle", new_sess["relative_path"])
        ledger_path = self.ws.root / new_sess["relative_path"] / "03_元数据" / "attachments.jsonl"
        ledger_lines = [json.loads(line) for line in ledger_path.read_text("utf-8").splitlines() if line.strip()]
        # The newly appended lines MUST NOT contain stale OldTitle/02_附件/ paths!
        for row in ledger_lines[1:]:
            self.assertNotIn("OldTitle/02_附件/", str(row.get("stored_path") or ""))
        self.assertTrue(all("NewTitle/02_附件/" in r["stored_path"] for r in rows))

        # Defect A2: Session renamed AFTER Phase 1 releases lock and BEFORE L576 _verify_existing_archived
        # MUST NOT crash with FileNotFoundError; Phase 3 re-verifies against live ledger & path!
        sess_pre = self.store.ensure_session(
            source_key="codex",
            source_session_id="race-pre-verify-rename",
            title="PreVerifyOld",
            source_instance="test-inst",
        )
        sk_pre = sess_pre["session_key"]
        self.store.append_normalized_message(sk_pre, NormalizedMessage(message_id="m1", role="user", content="正文"))
        f_pre1 = self.root / "pre_verify1.txt"
        f_pre1.write_bytes(b"pre-verify-first")
        spec_pre1 = NormalizedAttachment("pre-ref1", "pre_verify1.txt", f_pre1)
        self.store.reconcile_attachments(sk_pre, "m1", [spec_pre1])

        f_pre2 = self.root / "pre_verify2.txt"
        f_pre2.write_bytes(b"pre-verify-second")
        spec_pre2 = NormalizedAttachment("pre-ref2", "pre_verify2.txt", f_pre2)
        orig_verify = self.store._verify_existing_archived
        pre_verify_state = {"calls": 0, "first_fnf": False}

        def _rename_before_l576_verify(ledger_arg, prev_arg):
            pre_verify_state["calls"] += 1
            if pre_verify_state["calls"] == 1:
                # Rename after Phase 1 unlocked and right before lock-free L576 verification runs!
                self.store.ensure_session(
                    source_key="codex",
                    source_session_id="race-pre-verify-rename",
                    title="PreVerifyNew",
                    source_instance="test-inst",
                )
                try:
                    return orig_verify(ledger_arg, prev_arg)
                except FileNotFoundError:
                    pre_verify_state["first_fnf"] = True
                    raise
            return orig_verify(ledger_arg, prev_arg)

        with patch.object(self.store, "_verify_existing_archived", side_effect=_rename_before_l576_verify):
            rows_pre = self.store.reconcile_attachments(sk_pre, "m1", [spec_pre1, spec_pre2])

        self.assertTrue(pre_verify_state["first_fnf"])
        self.assertEqual(2, pre_verify_state["calls"])
        self.assertEqual(["available", "available"], [r["status"] for r in rows_pre])
        self.assertTrue(all("PreVerifyNew/02_附件/" in str(r.get("stored_path") or "") for r in rows_pre))
        live_pre_sess = self.store.session(sk_pre)
        live_pre_ledger = self.ws.root / live_pre_sess["relative_path"] / "03_元数据" / "attachments.jsonl"
        live_pre_lines = [json.loads(line) for line in live_pre_ledger.read_text("utf-8").splitlines() if line.strip()]
        for row in live_pre_lines[1:]:
            self.assertNotIn("PreVerifyOld/02_附件/", str(row.get("stored_path") or ""))

        # Real corruption/deletion (no rename) MUST still raise OSError in Phase 3
        archived_pre1 = self.ws.root / rows_pre[0]["stored_path"]
        archived_pre1.unlink()
        with self.assertRaises(OSError):
            self.store.reconcile_attachments(sk_pre, "m1", [spec_pre1])

        # Defect B: Concurrent delivery: missing recorded before Phase 3 MUST block impostor overwrite
        sk_b = self._new_session_with_msg("race-delivery")
        impostor = self.root / "deliver.txt"
        impostor.write_bytes(b"later-impostor-bytes")
        spec_deliv = NormalizedAttachment("delivery:race-key", "deliver.txt", impostor)
        spec_missing = NormalizedAttachment("delivery:race-key", "deliver.txt", self.root / "nonexistent.txt")

        injected_b = {"done": False}
        def _commit_missing_during_stage(item, spec, mid, *args, **kwargs):
            staged = orig_archive(item, spec, mid, *args, **kwargs)
            if not injected_b["done"]:
                injected_b["done"] = True
                # Peer commits source_missing before this thread enters Phase 3
                self.store.reconcile_attachments(sk_b, "m1", [spec_missing])
            return staged

        with patch.object(self.store, "_archive_normalized_attachment", side_effect=_commit_missing_during_stage):
            res_b = self.store.reconcile_attachments(sk_b, "m1", [spec_deliv])
        self.assertEqual("source_missing", res_b[0]["status"])
        self.assertTrue(res_b[0]["missing"])
        self.assertIsNone(res_b[0]["stored_path"])

        # Defect C: Concurrent confirm/available before Phase 3 MUST prevent Phase 4 ghost large-file enqueue
        sk_c = self._new_session_with_msg("race-ghost")
        big = self.root / "race_big.bin"
        big_bytes = b"BIG-RACE-" * 300
        big.write_bytes(big_bytes)
        spec_big = NormalizedAttachment("ref-big-race", "race_big.bin", big)

        injected_c = {"done": False}
        def _confirm_available_during_oversize_stage(item, spec, mid, *args, **kwargs):
            staged = orig_archive(item, spec, mid, *args, **kwargs)
            if not injected_c["done"]:
                injected_c["done"] = True
                # Peer confirms/archives the exact same attachment as available before Phase 3
                self.store.reconcile_attachments(sk_c, "m1", [spec], allow_oversize=True, cold_blob=True)
            return staged

        with patch.object(attachment_policy, "DEFAULT_MAX_AUTO_ARCHIVE_BYTES", 512), \
             patch.object(self.store, "_archive_normalized_attachment", side_effect=_confirm_available_during_oversize_stage):
            res_c = self.store.reconcile_attachments(sk_c, "m1", [spec_big])
        self.assertEqual("available", res_c[0]["status"])
        pending_q = attachment_policy.list_large_attachments(self.ws, status="pending")
        self.assertFalse(
            any(it["session_key"] == sk_c and it["source_reference"] == "ref-big-race" for it in pending_q["items"]),
            "Phase 4 must not enqueue a ghost pending item when final status is available",
        )

    def test_p1_real_mid_stream_file_growth_triggers_size_limit_and_cleans_temp(self):
        # True real-loop growth test (no mock of store_blob_verified): file starts <= max_bytes at lstat
        # AND at os.fstat(incoming.fileno()), then grows beyond max_bytes AFTER NamedTemporaryFile is created
        # so _stream_to_temp genuinely enters the chunk read loop (L126-129) and cleans up the temp file (L143-146)!
        sk = self._new_session_with_msg("real-grow")
        growing = self.root / "real_growing.bin"
        growing.write_bytes(b"X" * 512)
        orig_named_temp = attachment_integrity.tempfile.NamedTemporaryFile
        created_temps: list[Path] = []
        grew = {"done": False}

        def _grow_after_fstat_on_temp_create(*args, **kwargs):
            handle = orig_named_temp(*args, **kwargs)
            if kwargs.get("prefix") == ".attachment-":
                created_temps.append(Path(handle.name))
                if not grew["done"]:
                    grew["done"] = True
                    # Append bytes AFTER os.fstat(incoming.fileno()) has already observed 512 <= 1024!
                    with growing.open("ab") as appender:
                        appender.write(b"Y" * 2048)
            return handle

        with patch.object(attachment_policy, "DEFAULT_MAX_AUTO_ARCHIVE_BYTES", 1024), \
             patch.object(
                 attachment_integrity.tempfile,
                 "NamedTemporaryFile",
                 side_effect=_grow_after_fstat_on_temp_create,
             ):
            row = self.store.reconcile_attachments(sk, "m1", [NormalizedAttachment("rg", "real_growing.bin", growing)])[0]

        self.assertTrue(grew["done"])
        self.assertGreaterEqual(len(created_temps), 1)
        for temp_path in created_temps:
            self.assertFalse(temp_path.exists(), f"temporary file was not cleaned up: {temp_path}")
        self.assertEqual("skipped_oversize", row["status"])
        self.assertFalse(row["missing"])
        self.assertTrue(row["skipped"])
        self.assertEqual(512 + 2048, row["size_bytes"])
        staging_dir = self.ws.blobs / ".staging"
        if staging_dir.exists():
            self.assertEqual([], list(staging_dir.glob(".attachment-*")))
        queued = attachment_policy.list_large_attachments(self.ws, status="pending")
        self.assertTrue(any(it["source_reference"] == "rg" for it in queued["items"]))

    def test_p1_inline_and_official_zip_block_sensitive_and_oversize_and_align_claude_id_priority(self):
        # 1. Direct ArchiveStore inline_data with sensitive filename MUST be blocked (0 bytes written)
        sk_inline = self._new_session_with_msg("inline-sens")
        r_env = self.store.reconcile_attachments(
            sk_inline,
            "m1",
            [
                NormalizedAttachment(reference="in-1", original_name=".env", inline_data=b"DB_PASS=supersecret"),
                NormalizedAttachment(reference="in-2", original_name="id_rsa", inline_data=b"-----BEGIN PRIVATE KEY-----"),
            ],
        )
        self.assertEqual(["skipped_sensitive", "skipped_sensitive"], [r["status"] for r in r_env])
        self.assertTrue(all(not r["missing"] and r["skipped"] for r in r_env))
        self.assertEqual([], list(self.ws.blobs.rglob("*")) if self.ws.blobs.exists() else [])

        # 2. Official Claude .zip: dual-ID priority (id > uuid), sensitive (.env / id_rsa), oversize, and extra msg
        conv_uuid = "aaaa1111-bbbb-2222-cccc-333344445555"
        local = self.store.ensure_session(
            source_key="claude",
            source_session_id=conv_uuid,
            title="本机安全补洞会话",
            source_instance="claude:prio1234",
            acquisition_method="claude_local_cache_readonly",
        )
        lkey = local["session_key"]
        self.store.append_normalized_message(
            lkey,
            NormalizedMessage(
                message_id="msg-p1",
                role="user",
                content="检查敏感与优先级",
                attachments=(
                    NormalizedAttachment(reference="claude:primary-id-01", original_name="ok.txt"),
                    NormalizedAttachment(reference="claude:sens-env-02", original_name=".env"),
                    NormalizedAttachment(reference="claude:big-zip-03", original_name="big.bin"),
                ),
            ),
        )
        zp = self.root / "claude-sec-prio.zip"
        convs = [
            {
                "uuid": conv_uuid,
                "name": "官网会话",
                "created_at": "2026-12-10T08:00:00Z",
                "chat_messages": [
                    {
                        "uuid": "msg-p1",
                        "sender": "human",
                        "text": "检查敏感与优先级",
                        "created_at": "2026-12-10T08:01:00Z",
                        "files": [
                            # Both id and uuid present: claude_source_adapter picks id first -> must match claude:primary-id-01!
                            {"id": "primary-id-01", "uuid": "secondary-uuid-99", "file_name": "ok.txt", "mime_type": "text/plain"},
                            {"id": "sens-env-02", "file_name": ".env", "mime_type": "text/plain"},
                            {"id": "big-zip-03", "file_name": "big.bin", "mime_type": "application/octet-stream"},
                            {"id": "sens-rsa-04", "file_name": "id_rsa", "mime_type": "text/plain"},
                        ],
                    },
                    {
                        "uuid": "msg-extra-not-in-local",
                        "sender": "assistant",
                        "text": "本机未采集的额外消息",
                        "created_at": "2026-12-10T08:02:00Z",
                        "files": [],
                    },
                ],
            }
        ]
        with zipfile.ZipFile(zp, "w") as zf:
            zf.writestr("conversations.json", json.dumps(convs, ensure_ascii=False))
            zf.writestr("attachments/primary-id-01/ok.txt", b"safe-ok-bytes")
            zf.writestr("attachments/sens-env-02/.env", b"SECRET_TOKEN=never_archive")
            zf.writestr("attachments/big-zip-03/big.bin", b"O" * 2048)
            zf.writestr("attachments/sens-rsa-04/id_rsa", b"PRIVATE_KEY_NEVER_ARCHIVE")

        with patch.object(attachment_policy, "DEFAULT_MAX_AUTO_ARCHIVE_BYTES", 1024):
            prev = oei.preview_official_export(zp, self.ws)
            # In-place target: new_messages must be 0, and sensitive/oversize excluded from patchable_attachments!
            self.assertEqual(0, prev["new_messages"])
            self.assertEqual(1, prev["patchable_sessions"])
            self.assertEqual(1, prev["patchable_attachments"])

            imp = oei.import_official_export(zp, self.ws)
        self.assertEqual(1, imp["patched_sessions"])
        self.assertEqual(1, imp["patched_attachments"])
        self.assertEqual(3, imp["attachments_skipped"])
        by_ref = {r["source_reference"]: r for r in self.store.attachment_status(lkey)}
        self.assertEqual("available", by_ref["claude:primary-id-01"]["status"])
        self.assertEqual("skipped_sensitive", by_ref["claude:sens-env-02"]["status"])
        self.assertEqual("skipped_oversize", by_ref["claude:big-zip-03"]["status"])
        self.assertEqual("skipped_sensitive", by_ref["claude:sens-rsa-04"]["status"])
        # Confirm ZERO secret bytes landed in blobs or 02_附件
        all_blob_bytes = b"".join(p.read_bytes() for p in self.ws.blobs.rglob("*") if p.is_file())
        self.assertNotIn(b"SECRET_TOKEN=never_archive", all_blob_bytes)
        self.assertNotIn(b"PRIVATE_KEY_NEVER_ARCHIVE", all_blob_bytes)
        # Confirm manifest.json has complete 4 counts
        sess_folder = self.ws.root / self.store.session(lkey)["relative_path"]
        manifest = json.loads((sess_folder / "03_元数据" / "manifest.json").read_text("utf-8"))
        self.assertEqual(4, manifest["attachment_count"])
        self.assertEqual(1, manifest["available_attachment_count"])
        self.assertEqual(0, manifest["missing_attachment_count"])
        self.assertEqual(3, manifest["skipped_attachment_count"])

    def test_p2_cold_blob_manifest_409_sanitize_no_rehash_replace_retry_and_download_guard(self):
        # 1. Public queue path sanitization + manifest refresh on cold-blob confirm + FileNotFoundError -> 409
        sk = self._new_session_with_msg("p2-cold")
        big_p = self.root / "raw_clip.mkv"
        big_bytes = b"MKV-STREAM-" * 400
        big_p.write_bytes(big_bytes)
        expected_sha = hashlib.sha256(big_bytes).hexdigest()

        # Enqueue with raw path-like original_name & source_reference -> public JSON MUST strip/hash them!
        path_ref = str(big_p)
        self.store.reconcile_attachments(
            sk, "m1", [NormalizedAttachment(reference=path_ref, original_name=str(big_p), local_path=big_p)],
            max_bytes=512,
        )
        queue_raw = (self.ws.queues / "large-attachments.json").read_text("utf-8")
        self.assertNotIn(str(self.root), queue_raw)
        items = attachment_policy.list_large_attachments(self.ws, status="pending")["items"]
        self.assertEqual(1, len(items))
        self.assertEqual("raw_clip.mkv", items[0]["original_name"])
        self.assertTrue(items[0]["source_reference"].startswith("path-ref:"))
        item_id = items[0]["item_id"]

        origin = "http://127.0.0.1:8765"
        headers = {"Origin": origin, "Host": "127.0.0.1:8765", "x-jiedu-local-action": "1"}
        with runtime_workspace_override(self.ws), \
             patch.object(web, "active_workspace", return_value=self.ws), \
             patch.object(web, "_owner", return_value=None), \
             patch.object(web, "_owner_read", return_value=None), \
             patch.object(web.app.state, "knowledge_objects", object(), create=True):
            client = TestClient(web.app)
            # Simulate FileNotFoundError during reconcile_attachments -> MUST return 409 (never 500)
            with patch.object(ArchiveStore, "reconcile_attachments", side_effect=FileNotFoundError("vanished")):
                resp_409 = client.post(f"/api/original-archives/large-attachments/{item_id}/confirm", json={}, headers=headers)
            self.assertEqual(409, resp_409.status_code, resp_409.text)

            # Cross-volume cold-blob confirm:
            # (a) MUST NOT re-run _verify_file_sha256 inside project_blob_to_session (already verified in Phase 2);
            # (b) MUST refresh manifest.json counts;
            # (c) GET /api/session-attachment/<sk>/<filename> MUST serve verified .jiedu/cold-blobs/<2-hex>/<file>
            #     and reject .staging files!
            real_link = os.link
            def _exdev_sess(s, d):
                if "02_附件" in str(d):
                    raise OSError(errno.EXDEV, "cross-device")
                return real_link(s, d)
            with patch.object(attachment_integrity.os, "link", side_effect=_exdev_sess), \
                 patch.object(attachment_integrity, "_verify_file_sha256", wraps=attachment_integrity._verify_file_sha256) as spy_verify:
                resp_ok = client.post(f"/api/original-archives/large-attachments/{item_id}/confirm", json={}, headers=headers)
            self.assertEqual(200, resp_ok.status_code, resp_ok.text)
            # Only 1 full hash verification (Phase 2 _publish_temp), NOT a 2nd multi-GB re-hash inside archive-store.lock!
            self.assertEqual(1, spy_verify.call_count)

            sess_folder = self.ws.root / self.store.session(sk)["relative_path"]
            manifest = json.loads((sess_folder / "03_元数据" / "manifest.json").read_text("utf-8"))
            self.assertEqual(1, manifest["attachment_count"])
            self.assertEqual(1, manifest["available_attachment_count"])
            self.assertEqual(0, manifest["missing_attachment_count"])
            self.assertEqual(0, manifest["skipped_attachment_count"])

            cold_name = f"{expected_sha}.mkv"
            dl = client.get(f"/api/session-attachment/{sk}/{cold_name}", headers=headers)
            self.assertEqual(200, dl.status_code, dl.text)
            self.assertEqual(big_bytes, dl.content)

            # Rogue .staging entry in cold-blobs MUST NEVER be served even if referenced!
            staging_file = self.ws.cold_blobs / ".staging" / "rogue.mkv"
            staging_file.parent.mkdir(parents=True, exist_ok=True)
            staging_file.write_bytes(b"ROGUE")
            ledger = sess_folder / "03_元数据" / "attachments.jsonl"
            with ledger.open("a", encoding="utf-8") as fh:
                fh.write(json.dumps({
                    "source_message_id": "m1",
                    "source_reference": "rogue",
                    "status": "available",
                    "missing": False,
                    "stored_path": ".jiedu/cold-blobs/.staging/rogue.mkv",
                }) + "\n")
            dl_rogue = client.get(f"/api/session-attachment/{sk}/rogue.mkv", headers=headers)
            self.assertEqual(404, dl_rogue.status_code)

        # 2. _publish_temp under EXDEV + concurrent Windows PermissionError(WinError 32) succeeds as duplicate=True
        pub_dir = self.root / "pub_retry"
        pub_dir.mkdir()
        payload = b"concurrent-replace-payload"
        sha = hashlib.sha256(payload).hexdigest()
        tmp_src = pub_dir / ".attachment-tmp"
        tmp_src.write_bytes(payload)
        dst = pub_dir / f"{sha}.bin"

        def _win32_sharing_violation(src_p, dst_p):
            # Peer finishes creating dst right as our os.replace hits WinError 32
            dst.write_bytes(payload)
            err = PermissionError(errno.EACCES, "sharing violation")
            err.winerror = 32
            raise err

        with patch.object(attachment_integrity.os, "link", side_effect=OSError(errno.EXDEV, "no hardlinks")), \
             patch.object(attachment_integrity.os, "replace", side_effect=_win32_sharing_violation), \
             patch.object(attachment_integrity.time, "sleep"):
            dup, rem = attachment_integrity._publish_temp(tmp_src, dst, sha, len(payload))
        self.assertTrue(dup)
        if rem is not None:
            rem.unlink(missing_ok=True)


if __name__ == "__main__":
    unittest.main()
