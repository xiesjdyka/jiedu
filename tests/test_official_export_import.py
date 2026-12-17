"""Isolated tests for ChatGPT / Claude official export (.zip) preview and lossless import."""
from __future__ import annotations

import hashlib
import json
import tempfile
import unittest
import zipfile
from pathlib import Path
from unittest.mock import patch

from fastapi import HTTPException
from fastapi.testclient import TestClient

from knowledge_bridge import official_export_import as oei
from knowledge_bridge import session_archive as sa
from knowledge_bridge import web
from knowledge_bridge.archive_store import ArchiveStore, NormalizedMessage
from knowledge_bridge.workspace import initialize_workspace


def _snapshot_tree(root: Path) -> list[tuple[str, int, int]]:
    rows = []
    for path in sorted(root.rglob("*")):
        st = path.stat()
        rows.append((path.relative_to(root).as_posix(), st.st_size, st.st_mtime_ns))
    return rows


def _build_chatgpt_zip(target: Path, *, png_bytes: bytes, wav_bytes: bytes, txt_bytes: bytes) -> Path:
    conversations = [
        {
            "id": "conv-gpt-001",
            "title": "架构复盘与语音记录",
            "create_time": 1765000000.0,
            "update_time": 1765000300.0,
            "current_node": "node-a2",
            "mapping": {
                "node-root": {
                    "id": "node-root",
                    "parent": None,
                    "children": ["node-sys"],
                    "message": None,
                },
                "node-sys": {
                    "id": "node-sys",
                    "parent": "node-root",
                    "children": ["node-u1"],
                    "message": {
                        "id": "msg-sys-hidden",
                        "author": {"role": "system"},
                        "create_time": 1765000001.0,
                        "content": {"content_type": "text", "parts": [""]},
                        "metadata": {"is_visually_hidden_from_conversation": True},
                    },
                },
                "node-u1": {
                    "id": "node-u1",
                    "parent": "node-sys",
                    "children": ["node-a1", "node-abandoned"],
                    "message": {
                        "id": "msg-u1",
                        "author": {"role": "user"},
                        "create_time": 1765000010.0,
                        "content": {
                            "content_type": "multimodal_text",
                            "parts": [
                                "请查看设计图和说明文档。",
                                {
                                    "content_type": "image_asset_pointer",
                                    "asset_pointer": "file-service://file-img001",
                                },
                                {
                                    "content_type": "audio_asset_pointer",
                                    "asset_pointer": "sediment://file_audio001",
                                },
                                {
                                    "content_type": "audio_transcription",
                                    "text": "（语音转写：确认使用离线无损归档）",
                                },
                            ],
                        },
                        "metadata": {
                            "attachments": [
                                {"id": "file-doc001", "name": "spec.txt", "mime_type": "text/plain"},
                                {"id": "file-missing999", "name": "lost.pdf", "mime_type": "application/pdf"},
                            ],
                        },
                    },
                },
                "node-abandoned": {
                    "id": "node-abandoned",
                    "parent": "node-u1",
                    "children": [],
                    "message": {
                        "id": "msg-dead-branch",
                        "author": {"role": "assistant"},
                        "create_time": 1765000015.0,
                        "content": {"content_type": "text", "parts": ["被放弃的旧分支回复"]},
                        "metadata": {},
                    },
                },
                "node-a1": {
                    "id": "node-a1",
                    "parent": "node-u1",
                    "children": ["node-a2"],
                    "message": {
                        "id": "msg-a1",
                        "author": {"role": "assistant"},
                        "create_time": 1765000020.0,
                        "content": {"content_type": "text", "parts": ["已收到设计图、语音与文档。"]},
                        "metadata": {"model_slug": "gpt-4o"},
                    },
                },
                "node-a2": {
                    "id": "node-a2",
                    "parent": "node-a1",
                    "children": [],
                    "message": {
                        "id": "msg-u2",
                        "author": {"role": "user"},
                        "create_time": 1765000030.0,
                        "content": {"content_type": "text", "parts": ["确认保留原件校验。"]},
                        "metadata": {},
                    },
                },
            },
        },
        {
            "id": "conv-gpt-002",
            "title": "第二次讨论",
            "create_time": 1765001000.0,
            "update_time": 1765001100.0,
            "current_node": "n2",
            "mapping": {
                "n1": {
                    "id": "n1",
                    "parent": None,
                    "children": ["n2"],
                    "message": {
                        "id": "m2-1",
                        "author": {"role": "user"},
                        "create_time": 1765001001.0,
                        "content": {"content_type": "text", "parts": ["列出验收项"]},
                        "metadata": {},
                    },
                },
                "n2": {
                    "id": "n2",
                    "parent": "n1",
                    "children": [],
                    "message": {
                        "id": "m2-2",
                        "author": {"role": "assistant"},
                        "create_time": 1765001050.0,
                        "content": {"content_type": "text", "parts": ["1. 无损校验\n2. 幂等去重"]},
                        "metadata": {},
                    },
                },
            },
        },
    ]
    with zipfile.ZipFile(target, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("conversations.json", json.dumps(conversations, ensure_ascii=False, indent=2))
        zf.writestr("user.json", json.dumps({"id": "user-fixture"}))
        zf.writestr("file-img001-design.png", png_bytes)
        zf.writestr("conv-gpt-001/audio/file_audio001-memo.wav", wav_bytes)
        zf.writestr("file-doc001-spec.txt", txt_bytes)
    return target


def _build_claude_zip(target: Path, *, png_bytes: bytes) -> Path:
    conversations = [
        {
            "uuid": "claude-conv-001",
            "name": "Claude 方法卡提炼",
            "created_at": "2026-12-10T08:00:00Z",
            "updated_at": "2026-12-10T08:15:00Z",
            "chat_messages": [
                {
                    "uuid": "c-msg-2",
                    "sender": "assistant",
                    "text": "已整理出排查步骤与边界。",
                    "content": [{"type": "text", "text": "已整理出排查步骤与边界。"}],
                    "created_at": "2026-12-10T08:05:00Z",
                    "attachments": [],
                    "files": [],
                },
                {
                    "uuid": "c-msg-1",
                    "sender": "human",
                    "text": "请根据附件排查部署超时问题。",
                    "created_at": "2026-12-10T08:01:00Z",
                    "attachments": [
                        {
                            "uuid": "att-inline-01",
                            "file_name": "deploy-notes.txt",
                            "file_type": "text/plain",
                            "extracted_content": "timeout=30s\nretry=3\n",
                        }
                    ],
                    "files": [
                        {
                            "file_uuid": "file-cl-img01",
                            "file_name": "topology.png",
                            "file_type": "image/png",
                        },
                        {
                            "file_uuid": "file-cl-missing",
                            "file_name": "gone.bin",
                            "file_type": "application/octet-stream",
                        },
                    ],
                },
            ],
        }
    ]
    with zipfile.ZipFile(target, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("claude-export-2026/conversations.json", json.dumps(conversations, ensure_ascii=False, indent=2))
        zf.writestr("claude-export-2026/users.json", json.dumps([{"uuid": "u-1"}]))
        zf.writestr("claude-export-2026/attachments/file-cl-img01/topology.png", png_bytes)
    return target


class OfficialExportImportTests(unittest.TestCase):
    def test_chatgpt_zip_preview_zero_writes_lossless_import_and_idempotency(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            ws = initialize_workspace(base / "vault")

            # Seed an existing Codex session to prove official export import never alters it.
            store = ArchiveStore(ws)
            existing_codex = store.ensure_session(
                source_key="codex",
                source_session_id="codex-keep-001",
                title="已有 Codex 会话",
                source_instance="local-codex",
            )
            store.append_normalized_message(
                existing_codex["session_key"],
                NormalizedMessage(message_id="cx-1", role="user", content="保留原样"),
            )
            codex_conv_path = Path(existing_codex["archive_path"]) / "01_对话" / "conversation.md"
            codex_before = codex_conv_path.read_bytes()

            png_bytes = b"\x89PNG\r\n\x1a\n" + b"FAKE_PNG_BINARY_CONTENT_123456"
            wav_bytes = b"RIFF\x24\x00\x00\x00WAVEfmt " + b"\x00" * 32
            txt_bytes = "离线架构说明：原件字节不可改写。\n第二行验收要点。\n".encode("utf-8")
            zip_path = _build_chatgpt_zip(
                base / "chatgpt-export.zip",
                png_bytes=png_bytes,
                wav_bytes=wav_bytes,
                txt_bytes=txt_bytes,
            )

            # 1. Preview MUST perform zero disk writes inside the workspace.
            before_tree = _snapshot_tree(ws.root)
            preview = oei.preview_official_export(zip_path, ws)
            after_tree = _snapshot_tree(ws.root)
            self.assertEqual(before_tree, after_tree, "Preview must not write any files to disk")
            self.assertEqual("chatgpt", preview["platform"])
            self.assertEqual("chatgpt_web", preview["source_key"])
            self.assertEqual(2, preview["session_count"])
            self.assertEqual(2, preview["new_sessions"])
            self.assertEqual(0, preview["existing_sessions"])
            self.assertEqual(5, preview["message_count"])
            self.assertEqual(4, preview["attachment_count"])
            self.assertEqual(3, preview["matched_attachments"])
            self.assertEqual(1, preview["missing_attachments"])

            # 2. Import with offline document conversion enabled.
            first = oei.import_official_export(zip_path, ws, convert_attachments=True)
            self.assertTrue(first["ok"])
            self.assertEqual("chatgpt", first["platform"])
            self.assertEqual(2, first["sessions_imported"])
            self.assertEqual(0, first["sessions_deduplicated"])
            self.assertEqual(5, first["messages_saved"])
            self.assertEqual(0, first["messages_deduplicated"])
            self.assertEqual(3, first["attachments_saved"])
            self.assertEqual(0, first["attachments_deduplicated"])
            self.assertEqual(1, first["attachments_missing"])
            self.assertEqual([], first["errors"])
            self.assertGreaterEqual(first["converted_attachments"]["converted"], 1)

            # Verify existing Codex session is completely untouched.
            self.assertEqual(codex_before, codex_conv_path.read_bytes())

            # Verify lossless SHA-256 original bytes in 02_附件/ and active branch only.
            s1_info = next(s for s in first["sessions"] if s["source_session_id"] == "conv-gpt-001")
            s1_folder = ws.root / s1_info["relative_path"]
            conv_md = (s1_folder / "01_对话" / "conversation.md").read_text(encoding="utf-8")
            self.assertIn("请查看设计图和说明文档", conv_md)
            self.assertIn("语音转写：确认使用离线无损归档", conv_md)
            self.assertNotIn("被放弃的旧分支回复", conv_md)

            att_rows = store.attachment_status(s1_info["session_key"])
            available_shas = {row["sha256"]: ws.root / row["stored_path"] for row in att_rows if not row["missing"]}
            for raw in (png_bytes, wav_bytes, txt_bytes):
                expected_sha = hashlib.sha256(raw).hexdigest()
                self.assertIn(expected_sha, available_shas)
                self.assertEqual(raw, available_shas[expected_sha].read_bytes())

            txt_sha = hashlib.sha256(txt_bytes).hexdigest()
            derived_md = s1_folder / "03_元数据" / "attachment-conversions" / f"{txt_sha}.md"
            self.assertTrue(derived_md.is_file())
            self.assertIn("离线架构说明", derived_md.read_text(encoding="utf-8"))

            msg_lines_before = (s1_folder / "03_元数据" / "messages.jsonl").read_text(encoding="utf-8").splitlines()
            self.assertEqual(3, len(msg_lines_before))

            # 3. Preview again shows all existing sessions/messages.
            preview_again = oei.preview_official_export(zip_path, ws)
            self.assertEqual(0, preview_again["new_sessions"])
            self.assertEqual(2, preview_again["existing_sessions"])
            self.assertEqual(0, preview_again["new_messages"])
            self.assertEqual(5, preview_again["existing_messages"])

            # 4. Second import is strictly idempotent (zero double counting, zero message duplication).
            second = oei.import_official_export(zip_path, ws, convert_attachments=True)
            self.assertEqual(0, second["sessions_imported"])
            self.assertEqual(2, second["sessions_deduplicated"])
            self.assertEqual(0, second["messages_saved"])
            self.assertEqual(5, second["messages_deduplicated"])
            self.assertEqual(0, second["attachments_saved"])
            self.assertEqual(3, second["attachments_deduplicated"])
            self.assertEqual(1, second["attachments_missing"])
            self.assertEqual([], second["errors"])
            msg_lines_after = (s1_folder / "03_元数据" / "messages.jsonl").read_text(encoding="utf-8").splitlines()
            self.assertEqual(msg_lines_before, msg_lines_after)

            # Verify session_archive lists imported ChatGPT sessions under client='chatgpt'.
            with patch.object(sa, "active_workspace", return_value=ws), \
                 patch.object(sa, "CANONICAL_ROOT", ws.raw_archive), \
                 patch.object(sa, "SESSIONS_PATH", ws.sessions_state):
                listed = sa.list_archive_summaries(client="chatgpt")
            self.assertEqual(2, listed["total"])

    def test_claude_zip_preview_lossless_binary_and_inline_attachments_and_filter(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            ws = initialize_workspace(base / "claude-vault")
            png_bytes = b"\x89PNG\r\n\x1a\nCLAUDE_TOPOLOGY_IMAGE"
            zip_path = _build_claude_zip(base / "claude-export.zip", png_bytes=png_bytes)

            before_tree = _snapshot_tree(ws.root)
            preview = oei.preview_official_export(zip_path, ws)
            self.assertEqual(before_tree, _snapshot_tree(ws.root))
            self.assertEqual("claude", preview["platform"])
            self.assertEqual("claude_web", preview["source_key"])
            self.assertEqual(1, preview["session_count"])
            self.assertEqual(2, preview["message_count"])
            self.assertEqual(3, preview["attachment_count"])
            self.assertEqual(2, preview["matched_attachments"])
            self.assertEqual(1, preview["missing_attachments"])

            imported = oei.import_official_export(zip_path, ws)
            self.assertEqual("claude", imported["platform"])
            self.assertEqual(1, imported["sessions_imported"])
            self.assertEqual(2, imported["messages_saved"])
            self.assertEqual(2, imported["attachments_saved"])
            self.assertEqual(1, imported["attachments_missing"])
            self.assertEqual([], imported["errors"])

            store = ArchiveStore(ws)
            s_info = imported["sessions"][0]
            s_folder = ws.root / s_info["relative_path"]
            self.assertTrue(s_info["relative_path"].startswith("90_原始档案/Claude/"))

            # Verify chronological ordering (c-msg-1 before c-msg-2 even though reversed in JSON).
            messages = [
                json.loads(line)
                for line in (s_folder / "03_元数据" / "messages.jsonl").read_text(encoding="utf-8").splitlines()
                if line.strip()
            ]
            self.assertEqual(["c-msg-1", "c-msg-2"], [m["message_id"] for m in messages])
            self.assertEqual(["user", "assistant"], [m["role"] for m in messages])

            # Verify both binary PNG and inline extracted_content were losslessly archived.
            att_rows = store.attachment_status(s_info["session_key"])
            stored_map = {row["original_name"]: (row, ws.root / row["stored_path"]) for row in att_rows if not row["missing"]}
            self.assertIn("topology.png", stored_map)
            self.assertEqual(png_bytes, stored_map["topology.png"][1].read_bytes())
            self.assertIn("deploy-notes.txt", stored_map)
            self.assertEqual(b"timeout=30s\nretry=3\n", stored_map["deploy-notes.txt"][1].read_bytes())

            # Re-import is strictly idempotent.
            second = oei.import_official_export(zip_path, ws)
            self.assertEqual(0, second["sessions_imported"])
            self.assertEqual(1, second["sessions_deduplicated"])
            self.assertEqual(0, second["messages_saved"])
            self.assertEqual(2, second["messages_deduplicated"])
            self.assertEqual(0, second["attachments_saved"])
            self.assertEqual(2, second["attachments_deduplicated"])

            # Verify session_archive client='claude' filter includes claude_web.
            filtered = sa.filter_archive_summaries(
                [{"client": "claude", "session_title": "a"}, {"client": "claude_web", "session_title": "b"}, {"client": "codex", "session_title": "c"}],
                client="claude",
            )
            self.assertEqual(["claude", "claude_web"], [row["client"] for row in filtered["items"]])

    def test_security_blocks_zip_slip_symlinks_and_zip_bombs(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            ws = initialize_workspace(base / "sec-vault")
            before_tree = _snapshot_tree(ws.root)

            # 1. Zip Slip paths (relative traversal, backslash traversal, absolute Unix, Windows drive, per-segment drive).
            for idx, evil_name in enumerate((
                "../../evil.txt",
                "subdir\\..\\..\\evil.txt",
                "/etc/passwd",
                "C:\\Windows\\win.ini",
                "./C:\\foo.txt",
                "a/C:foo.txt",
            )):
                zp = base / f"slip-{idx}.zip"
                with zipfile.ZipFile(zp, "w") as zf:
                    zf.writestr("conversations.json", "[]")
                    zf.writestr(evil_name, "pwned")
                with self.assertRaises(oei.OfficialExportSecurityError, msg=f"Should block {evil_name}"):
                    oei.preview_official_export(zp, ws)
                with self.assertRaises(oei.OfficialExportSecurityError, msg=f"Import should block {evil_name}"):
                    oei.import_official_export(zp, ws)

            # 2. POSIX symlink, FIFO, socket, and Windows reparse point entries.
            for label, ext_attr in (
                ("symlink", 0o120777 << 16),
                ("fifo", 0o010644 << 16),
                ("socket", 0o140755 << 16),
                ("win-reparse", 0x0400),
            ):
                special_zip = base / f"{label}.zip"
                with zipfile.ZipFile(special_zip, "w") as zf:
                    zf.writestr("conversations.json", "[]")
                    info = zipfile.ZipInfo("special.txt")
                    info.external_attr = ext_attr
                    zf.writestr(info, "payload")
                with self.assertRaises(oei.OfficialExportSecurityError, msg=f"Should block {label}"):
                    oei.preview_official_export(special_zip, ws)

            # 2b. Legitimate directory entries ("./" and "export/") are NOT falsely rejected.
            legit_dir_zip = base / "legit-dir.zip"
            with zipfile.ZipFile(legit_dir_zip, "w") as zf:
                zf.writestr("./", b"")
                zf.writestr("export/", b"")
                zf.writestr("conversations.json", "[]")
                zf.writestr("user.json", "{}")
            legit_prev = oei.preview_official_export(legit_dir_zip, ws)
            self.assertEqual("chatgpt", legit_prev["platform"])

            # 3. Zip Bomb by compression ratio (2 MiB zeros compresses > 500:1 -> blocked by default limits).
            ratio_bomb = base / "ratio-bomb.zip"
            with zipfile.ZipFile(ratio_bomb, "w", compression=zipfile.ZIP_DEFLATED) as zf:
                zf.writestr("conversations.json", "[]")
                zf.writestr("bomb.bin", b"\x00" * (2 * 1024 * 1024))
            with self.assertRaises(oei.OfficialExportSecurityError):
                oei.preview_official_export(ratio_bomb, ws)

            # 4. Zip Bomb by entry count limit.
            many_zip = base / "many-files.zip"
            with zipfile.ZipFile(many_zip, "w") as zf:
                zf.writestr("conversations.json", "[]")
                for i in range(8):
                    zf.writestr(f"f{i}.txt", "ok")
            with self.assertRaises(oei.OfficialExportSecurityError):
                oei.preview_official_export(many_zip, ws, limits=oei.ZipLimits(max_entries=5))

            # 5. Zip Bomb by total uncompressed size limit.
            big_zip = base / "total-size.zip"
            with zipfile.ZipFile(big_zip, "w", compression=zipfile.ZIP_STORED) as zf:
                zf.writestr("conversations.json", "[]")
                zf.writestr("blob1.bin", b"A" * 4096)
                zf.writestr("blob2.bin", b"B" * 4096)
            with self.assertRaises(oei.OfficialExportSecurityError):
                oei.preview_official_export(
                    big_zip,
                    ws,
                    limits=oei.ZipLimits(max_total_uncompressed_bytes=4096),
                )

            # 6. Missing conversations.json & corrupted zip -> OfficialExportFormatError.
            no_conv = base / "no-conv.zip"
            with zipfile.ZipFile(no_conv, "w") as zf:
                zf.writestr("readme.txt", "hello")
            with self.assertRaises(oei.OfficialExportFormatError):
                oei.preview_official_export(no_conv, ws)

            bad_zip = base / "bad.zip"
            bad_zip.write_bytes(b"not a zip file")
            with patch.object(oei, "_sha256_file", wraps=oei._sha256_file) as spy_sha:
                with self.assertRaises(oei.OfficialExportFormatError):
                    oei.preview_official_export(bad_zip, ws)
            spy_sha.assert_not_called()

            # Zero workspace changes after all rejected payloads.
            self.assertEqual(before_tree, _snapshot_tree(ws.root))

    def test_http_routes_auth_json_multipart_size_limit_temp_cleanup_and_cache_invalidation(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            ws = initialize_workspace(base / "http-vault")
            zip_path = _build_chatgpt_zip(
                base / "export.zip",
                png_bytes=b"\x89PNG\r\n\x1a\nHTTP_IMG",
                wav_bytes=b"RIFF\x10\x00\x00\x00WAVE",
                txt_bytes=b"http test spec\n",
            )
            slip_zip = base / "http-slip.zip"
            with zipfile.ZipFile(slip_zip, "w") as zf:
                zf.writestr("conversations.json", "[]")
                zf.writestr("../escape.txt", "bad")

            origin = "http://127.0.0.1:8765"
            temp_dir = Path(tempfile.gettempdir())
            before_temps = set(temp_dir.glob("jiedu-official-export-*.zip"))

            with patch.object(web, "active_workspace", return_value=ws), \
                 patch.object(web, "_owner", return_value=None), \
                 patch.object(web.app.state, "knowledge_objects", object(), create=True), \
                 patch.object(web.app.state, "update_coordinator", None, create=True):
                client = TestClient(web.app, base_url=origin)

                # 1. Cross-origin rejected with 403.
                bad_origin = client.post(
                    "/api/original-archives/official-export/preview",
                    json={"path": str(zip_path)},
                    headers={"Origin": "http://evil.invalid"},
                )
                self.assertEqual(403, bad_origin.status_code)

                # 2. Missing owner auth rejected with 403.
                with patch.object(web, "_owner", side_effect=HTTPException(403, "需要 Owner 会话")):
                    no_owner = client.post(
                        "/api/original-archives/official-export/import",
                        json={"path": str(zip_path)},
                        headers={"Origin": origin},
                    )
                    self.assertEqual(403, no_owner.status_code)

                # 3. JSON {path} rejects relative path, non-.zip suffix, null byte, directory, and missing file.
                non_zip = base / "notes.txt"
                non_zip.write_text("not zip", encoding="utf-8")
                dir_zip = base / "fake.zip"
                dir_zip.mkdir()
                for bad_path in (
                    "relative-export.zip",
                    str(non_zip),
                    str(zip_path) + "\x00.zip",
                    str(dir_zip),
                    str(base / "does-not-exist.zip"),
                ):
                    bad_resp = client.post(
                        "/api/original-archives/official-export/preview",
                        json={"path": bad_path},
                        headers={"Origin": origin},
                    )
                    self.assertEqual(400, bad_resp.status_code, f"Should reject {bad_path!r}: {bad_resp.text}")

                # 3b. JSON {path} preview succeeds with zero disk writes.
                before_tree = _snapshot_tree(ws.root)
                json_preview = client.post(
                    "/api/original-archives/official-export/preview",
                    json={"path": str(zip_path)},
                    headers={"Origin": origin},
                )
                self.assertEqual(200, json_preview.status_code, json_preview.text)
                self.assertEqual(before_tree, _snapshot_tree(ws.root))
                self.assertEqual("chatgpt", json_preview.json()["platform"])
                self.assertEqual(2, json_preview.json()["session_count"])

                # 4. Multipart upload preview succeeds and cleans up temp file.
                with zip_path.open("rb") as fh:
                    mp_preview = client.post(
                        "/api/original-archives/official-export/preview",
                        files={"file": ("export.zip", fh, "application/zip")},
                        headers={"Origin": origin},
                    )
                self.assertEqual(200, mp_preview.status_code, mp_preview.text)
                self.assertEqual(2, mp_preview.json()["session_count"])
                self.assertEqual(before_temps, set(temp_dir.glob("jiedu-official-export-*.zip")))

                # 5. Multipart upload exceeding limit returns structured 413 guiding to JSON {path} and leaves no temp file.
                with patch.object(oei, "MAX_MULTIPART_UPLOAD_BYTES", 512):
                    oversized = client.post(
                        "/api/original-archives/official-export/preview",
                        files={"file": ("big.zip", b"Z" * 4096, "application/zip")},
                        headers={"Origin": origin},
                    )
                self.assertEqual(413, oversized.status_code, oversized.text)
                err_body = oversized.json()
                self.assertEqual("upload_too_large", err_body["error"])
                self.assertEqual(512, err_body["max_bytes"])
                self.assertIn("path", err_body["detail"])
                self.assertEqual(before_temps, set(temp_dir.glob("jiedu-official-export-*.zip")))

                # 5b. Streaming chunked multipart upload WITHOUT Content-Length exceeding limit -> 413 mid-stream + no temp leak.
                boundary = b"----JieduBoundaryChunked"
                raw_mp_part = (
                    b"--" + boundary + b"\r\n"
                    b'Content-Disposition: form-data; name="file"; filename="stream.zip"\r\n'
                    b"Content-Type: application/zip\r\n\r\n"
                    + (b"S" * 4096)
                    + b"\r\n--" + boundary + b"--\r\n"
                )

                def _chunked_body():
                    for pos in range(0, len(raw_mp_part), 256):
                        yield raw_mp_part[pos:pos + 256]

                with patch.object(oei, "MAX_MULTIPART_UPLOAD_BYTES", 512):
                    streamed_over = client.post(
                        "/api/original-archives/official-export/preview",
                        content=_chunked_body(),
                        headers={
                            "Origin": origin,
                            "Content-Type": f"multipart/form-data; boundary={boundary.decode()}",
                        },
                    )
                self.assertEqual(413, streamed_over.status_code, streamed_over.text)
                self.assertEqual("upload_too_large", streamed_over.json()["error"])
                self.assertEqual(before_temps, set(temp_dir.glob("jiedu-official-export-*.zip")))

                # 6. Malicious Zip Slip uploaded via multipart returns 400 and cleans up temp file.
                with slip_zip.open("rb") as fh:
                    mp_slip = client.post(
                        "/api/original-archives/official-export/import",
                        files={"file": ("slip.zip", fh, "application/zip")},
                        headers={"Origin": origin},
                    )
                self.assertEqual(400, mp_slip.status_code, mp_slip.text)
                self.assertEqual(before_temps, set(temp_dir.glob("jiedu-official-export-*.zip")))

                # 7. Multipart import succeeds, invalidates status + wiki caches, and cleans up temp file.
                with patch.object(web._STATUS_CACHE, "invalidate", wraps=web._STATUS_CACHE.invalidate) as spy_status, \
                     patch.object(web._WIKI_SNAPSHOT, "invalidate", wraps=web._WIKI_SNAPSHOT.invalidate) as spy_wiki:
                    with zip_path.open("rb") as fh:
                        mp_import = client.post(
                            "/api/original-archives/official-export/import",
                            files={"file": ("export.zip", fh, "application/zip")},
                            data={"platform": "chatgpt", "convert_attachments": "true"},
                            headers={"Origin": origin},
                        )
                self.assertEqual(200, mp_import.status_code, mp_import.text)
                body = mp_import.json()
                self.assertEqual(2, body["sessions_imported"])
                self.assertEqual(5, body["messages_saved"])
                self.assertEqual(3, body["attachments_saved"])
                self.assertEqual(before_temps, set(temp_dir.glob("jiedu-official-export-*.zip")))

                invalidated_prefixes = {
                    call.kwargs.get("prefix")
                    for call in spy_status.call_args_list
                    if "prefix" in call.kwargs
                }
                self.assertTrue({"session_archives", "knowledge_base", "local_sources"} <= invalidated_prefixes)
                self.assertGreaterEqual(spy_wiki.call_count, 1)

    def test_duplicate_titles_preview_and_conflicting_message_preserves_existing(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            ws = initialize_workspace(base / "conflict-vault")
            convs = [
                {
                    "uuid": "c-dup-1",
                    "name": "同名标题测试",
                    "created_at": "2026-12-10T01:00:00Z",
                    "chat_messages": [
                        {"uuid": "m-1", "sender": "human", "text": "原始内容不可覆盖", "created_at": "2026-12-10T01:01:00Z"}
                    ],
                },
                {
                    "uuid": "c-dup-2",
                    "name": "同名标题测试",
                    "created_at": "2026-12-10T02:00:00Z",
                    "chat_messages": [
                        {"uuid": "m-2", "sender": "human", "text": "第二条同名会话", "created_at": "2026-12-10T02:01:00Z"}
                    ],
                },
            ]
            zp1 = base / "dup1.zip"
            with zipfile.ZipFile(zp1, "w") as zf:
                zf.writestr("conversations.json", json.dumps(convs, ensure_ascii=False))

            prev = oei.preview_official_export(zp1, ws)
            self.assertEqual(1, prev["duplicate_titles"])
            res1 = oei.import_official_export(zp1, ws)
            self.assertEqual(2, res1["sessions_imported"])
            self.assertEqual([], res1["errors"])

            # Now mutate message m-1 content with same session/message ID and re-import:
            # existing archived message MUST stay intact and conflict MUST be reported in errors.
            convs_conflict = [
                {
                    "uuid": "c-dup-1",
                    "name": "同名标题测试",
                    "created_at": "2026-12-10T01:00:00Z",
                    "chat_messages": [
                        {"uuid": "m-1", "sender": "human", "text": "篡改后的冲突内容", "created_at": "2026-12-10T01:01:00Z"},
                        {"uuid": "m-new", "sender": "assistant", "text": "新增追加回复", "created_at": "2026-12-10T01:02:00Z"},
                    ],
                }
            ]
            zp2 = base / "conflict.zip"
            with zipfile.ZipFile(zp2, "w") as zf:
                zf.writestr("conversations.json", json.dumps(convs_conflict, ensure_ascii=False))

            res2 = oei.import_official_export(zp2, ws)
            self.assertEqual(0, res2["sessions_imported"])
            self.assertEqual(1, res2["sessions_deduplicated"])
            self.assertEqual(1, res2["messages_saved"])
            self.assertEqual(1, len(res2["errors"]))
            self.assertEqual("m-1", res2["errors"][0]["message_id"])

            s_folder = ws.root / res1["sessions"][0]["relative_path"]
            conv_md = (s_folder / "01_对话" / "conversation.md").read_text(encoding="utf-8")
            self.assertIn("原始内容不可覆盖", conv_md)
            self.assertNotIn("篡改后的冲突内容", conv_md)
            self.assertIn("新增追加回复", conv_md)

    def test_convert_attachment_exception_is_isolated_and_still_materializes(self):
        from knowledge_bridge.document_converter import DocumentConverter

        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            ws = initialize_workspace(base / "conv-err-vault")
            zip_path = _build_chatgpt_zip(
                base / "chatgpt.zip",
                png_bytes=b"\x89PNG\r\n\x1a\nIMG_DATA",
                wav_bytes=b"RIFF\x10\x00\x00\x00WAVE",
                txt_bytes="正常说明文档。\n".encode("utf-8"),
            )
            real_convert = DocumentConverter.convert

            def flaky_convert(self_conv, path, *args, **kwargs):
                if Path(path).suffix.casefold() == ".png":
                    raise RuntimeError("simulated ocr worker crash")
                return real_convert(self_conv, path, *args, **kwargs)

            with patch.object(DocumentConverter, "convert", flaky_convert):
                res = oei.import_official_export(zip_path, ws, convert_attachments=True)

            self.assertTrue(res["ok"])
            self.assertEqual(2, res["sessions_imported"])
            self.assertEqual(5, res["messages_saved"])
            self.assertEqual(3, res["attachments_saved"])
            self.assertEqual(1, res["converted_attachments"]["failed"])
            self.assertGreaterEqual(res["converted_attachments"]["converted"], 1)
            self.assertEqual(1, len(res["errors"]))
            self.assertEqual("convert_attachment", res["errors"][0]["stage"])
            # Main conversation.md must still be materialized despite conversion failure.
            s1 = next(s for s in res["sessions"] if s["source_session_id"] == "conv-gpt-001")
            conv_md = ws.root / s1["relative_path"] / "01_对话" / "conversation.md"
            self.assertTrue(conv_md.is_file())
            self.assertIn("确认保留原件校验", conv_md.read_text(encoding="utf-8"))

    def test_tool_role_cannot_pierce_user_gate_and_export_filters_hidden_and_internal_tool(self):
        from knowledge_bridge import organizer

        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            ws = initialize_workspace(base / "tool-gate-vault")

            # Part A: organizer & session_archive treat TOOL as an independent non-user boundary
            # even when a preceding USER turn contains an unclosed code fence.
            sess_dir = ws.raw_archive / "ChatGPT" / "tool-gate-test"
            (sess_dir / "01_对话").mkdir(parents=True, exist_ok=True)
            (sess_dir / "03_元数据").mkdir(parents=True, exist_ok=True)
            conv_text = (
                "# tool-gate-test\n\n"
                "## MESSAGE m-u1｜USER\n\n"
                "```python\nprint('unclosed user fence')\n\n"
                "## MESSAGE m-t1｜TOOL\n\n"
                "决定：工具输出绝不能冒充用户原话拍板。\n\n"
                "## MESSAGE m-a1｜ASSISTANT\n\n"
                "收到。\n"
            )
            conv_path = sess_dir / "01_对话" / "conversation.md"
            conv_bytes = conv_text.encode("utf-8")
            conv_path.write_bytes(conv_bytes)
            (sess_dir / "03_元数据" / "manifest.json").write_text(
                json.dumps({"session_key": "k-tool", "source_key": "chatgpt_web", "title": "tool-gate-test"}),
                encoding="utf-8",
            )
            (sess_dir / "03_元数据" / "messages.jsonl").write_text(
                "\n".join([
                    json.dumps({"message_id": "m-u1", "role": "user", "original_text": "```python\nprint('unclosed user fence')"}),
                    json.dumps({"message_id": "m-t1", "role": "tool", "original_text": "决定：工具输出绝不能冒充用户原话拍板。"}),
                    json.dumps({"message_id": "m-a1", "role": "assistant", "original_text": "收到。"}),
                ]) + "\n",
                encoding="utf-8",
            )
            needle = "决定：工具输出绝不能冒充用户原话拍板。".encode("utf-8")
            start = conv_bytes.index(needle)
            end = start + len(needle)
            rel_path = conv_path.relative_to(ws.root).as_posix()
            kind, role = organizer._inspect_source_evidence(ws, rel_path, conv_bytes, start, end)
            self.assertEqual("chat_archive", kind)
            self.assertEqual("tool", role)
            self.assertNotEqual("user", role)
            # Also verify legacy/fallback heading parsing in session_archive recognizes TOOL.
            headings = sa.STANDARD_MESSAGE_HEADING.findall(conv_text)
            self.assertEqual([("m-u1", "USER"), ("m-t1", "TOOL"), ("m-a1", "ASSISTANT")], headings)

            # Part B: ChatGPT export skips hidden & attachment-less tool turns, keeps tool artifact
            # with file_id under assistant role, sanitizes untrusted attachment names, and handles
            # deep mapping trees (1500 nodes) without RecursionError.
            dalle_bytes = b"\x89PNG\r\n\x1a\nDALLE_ARTIFACT_BYTES"
            ads_bytes = b"safe text inside untrusted ads filename\n"
            deep_mapping: dict[str, dict] = {}
            prev_id = None
            for idx in range(1500):
                nid = f"deep-{idx}"
                deep_mapping[nid] = {
                    "id": nid,
                    "parent": prev_id,
                    "children": [f"deep-{idx + 1}"] if idx < 1499 else [],
                    "message": {
                        "id": f"dm-{idx}",
                        "author": {"role": "user" if idx % 2 == 0 else "assistant"},
                        "create_time": 1765000000.0 + idx,
                        "content": {"content_type": "text", "parts": [f"msg-{idx}"]},
                        "metadata": {},
                    } if idx in (0, 1499) else None,
                }
                prev_id = nid

            convs = [
                {
                    "id": "conv-tool-filter",
                    "title": "工具与清洗校验",
                    "create_time": 1765000000.0,
                    "current_node": "n4",
                    "mapping": {
                        "n0": {
                            "id": "n0", "parent": None, "children": ["n1"],
                            "message": {
                                "id": "m-hidden-u", "author": {"role": "user"},
                                "content": {"content_type": "text", "parts": ["隐藏注入文本"]},
                                "metadata": {"is_visually_hidden_from_conversation": True},
                            },
                        },
                        "n1": {
                            "id": "n1", "parent": "n0", "children": ["n2"],
                            "message": {
                                "id": "m-user-real", "author": {"role": "user"},
                                "content": {"content_type": "text", "parts": ["画一张示意图"]},
                                "metadata": {
                                    "attachments": [
                                        {"id": "file-ads1", "name": "../../dir/report.txt:Zone.Identifier", "mime_type": "text/plain"},
                                    ]
                                },
                            },
                        },
                        "n2": {
                            "id": "n2", "parent": "n1", "children": ["n3"],
                            "message": {
                                "id": "m-tool-internal", "author": {"role": "tool"},
                                "content": {"content_type": "text", "parts": ["内部搜索原始 JSON 输出"]},
                                "metadata": {},
                            },
                        },
                        "n3": {
                            "id": "n3", "parent": "n2", "children": ["n4"],
                            "message": {
                                "id": "m-tool-dalle", "author": {"role": "tool"},
                                "content": {
                                    "content_type": "multimodal_text",
                                    "parts": [
                                        {"content_type": "image_asset_pointer", "file_id": "file-dalle001", "name": "C:\\bad\\CON.png:stream"},
                                    ],
                                },
                                "metadata": {},
                            },
                        },
                        "n4": {
                            "id": "n4", "parent": "n3", "children": [],
                            "message": {
                                "id": "m-asst-final", "author": {"role": "assistant"},
                                "content": {"content_type": "text", "parts": ["图片已生成。"]},
                                "metadata": {},
                            },
                        },
                    },
                },
                {
                    "id": "conv-deep-no-current",
                    "title": "超深对话无current_node",
                    "create_time": 1765005000.0,
                    "current_node": None,
                    "mapping": deep_mapping,
                },
            ]
            zp = base / "chatgpt-hardening.zip"
            with zipfile.ZipFile(zp, "w") as zf:
                zf.writestr("conversations.json", json.dumps(convs, ensure_ascii=False))
                zf.writestr("file-dalle001-art.png", dalle_bytes)
                zf.writestr("file-ads1-report.txt", ads_bytes)

            res = oei.import_official_export(zp, ws)
            self.assertTrue(res["ok"])
            self.assertEqual(2, res["sessions_imported"])
            self.assertEqual([], res["errors"])

            s_filter = next(s for s in res["sessions"] if s["source_session_id"] == "conv-tool-filter")
            rows = [
                json.loads(line)
                for line in (ws.root / s_filter["relative_path"] / "03_元数据" / "messages.jsonl").read_text(encoding="utf-8").splitlines()
                if line.strip()
            ]
            self.assertEqual(["m-user-real", "m-tool-dalle", "m-asst-final"], [r["message_id"] for r in rows])
            self.assertEqual(["user", "assistant", "assistant"], [r["role"] for r in rows])
            self.assertEqual("tool", rows[1]["provenance"]["source_role"])

            # Verify sanitized attachment filenames contain zero ':' / '/' / '\\' and files exist cleanly.
            atts = ArchiveStore(ws).attachment_status(s_filter["session_key"])
            self.assertEqual(2, len(atts))
            names = {row["original_name"] for row in atts}
            self.assertEqual({"report.txt", "_CON.png"}, names)
            for row in atts:
                self.assertFalse(row["missing"])
                self.assertNotIn(":", row["stored_path"])

            # Verify deep 1500-node tree parsed cleanly without RecursionError.
            s_deep = next(s for s in res["sessions"] if s["source_session_id"] == "conv-deep-no-current")
            self.assertEqual(2, s_deep["messages_saved"])

    def test_p2_skip_redecompress_claude_multiblock_text_rematerialize_same_sha_and_cancelled_cleanup(self):
        import asyncio
        from knowledge_bridge.routes import archives_sources

        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            ws = initialize_workspace(base / "p2-vault")
            shared_png = b"\x89PNG\r\n\x1a\nSHARED_SAME_SHA_IMAGE"

            # 1. Claude multi-block content vs top_text preserves ALL text blocks without truncation,
            #    AND 2nd import filling a previously missing attachment with same SHA re-materializes conversation.md.
            convs_v1 = [{
                "uuid": "c-p2-1",
                "name": "P2 验证会话",
                "created_at": "2026-12-10T01:00:00Z",
                "chat_messages": [
                    {
                        "uuid": "cm-1",
                        "sender": "human",
                        "text": "第一段说明",
                        "content": [
                            {"type": "text", "text": "第一段说明"},
                            {"type": "tool_use", "name": "calc"},
                            {"type": "text", "text": "第二段补充不可丢失"},
                        ],
                        "created_at": "2026-12-10T01:01:00Z",
                        "files": [
                            {"file_uuid": "f-missing-first", "file_name": "later.png", "file_type": "image/png"},
                        ],
                    },
                    {
                        "uuid": "cm-2",
                        "sender": "assistant",
                        "text": "另一条消息先归档同内容图片",
                        "created_at": "2026-12-10T01:02:00Z",
                        "files": [
                            {"file_uuid": "f-present-first", "file_name": "existing.png", "file_type": "image/png"},
                        ],
                    },
                ],
            }]
            zp1 = base / "p2-v1.zip"
            with zipfile.ZipFile(zp1, "w") as zf:
                zf.writestr("conversations.json", json.dumps(convs_v1, ensure_ascii=False))
                zf.writestr("attachments/f-present-first/existing.png", shared_png)

            res1 = oei.import_official_export(zp1, ws)
            self.assertEqual(1, res1["attachments_saved"])
            self.assertEqual(1, res1["attachments_missing"])
            s_folder = ws.root / res1["sessions"][0]["relative_path"]
            conv_md_1 = (s_folder / "01_对话" / "conversation.md").read_text(encoding="utf-8")
            self.assertIn("第一段说明", conv_md_1)
            self.assertIn("第二段补充不可丢失", conv_md_1)
            self.assertIn("later.png（缺失）", conv_md_1)

            # Import #2 provides the missing f-missing-first using the EXACT SAME bytes (same SHA as existing.png).
            zp2 = base / "p2-v2.zip"
            with zipfile.ZipFile(zp2, "w") as zf:
                zf.writestr("conversations.json", json.dumps(convs_v1, ensure_ascii=False))
                zf.writestr("attachments/f-present-first/existing.png", shared_png)
                zf.writestr("attachments/f-missing-first/later.png", shared_png)

            read_paths: list[str] = []
            real_read = oei._read_zip_entry_bounded

            def spy_read(zf_arg, entry, *args, **kwargs):
                read_paths.append(entry.relative_path)
                return real_read(zf_arg, entry, *args, **kwargs)

            with patch.object(oei, "_read_zip_entry_bounded", spy_read):
                res2 = oei.import_official_export(zp2, ws)

            # f-present-first was ALREADY in known_available_atts -> MUST NOT be decompressed again!
            self.assertNotIn("attachments/f-present-first/existing.png", read_paths)
            self.assertIn("attachments/f-missing-first/later.png", read_paths)
            self.assertEqual(0, res2["attachments_missing"])

            # conversation.md MUST be re-materialized so later.png now shows real SHA instead of （缺失）!
            conv_md_2 = (s_folder / "01_对话" / "conversation.md").read_text(encoding="utf-8")
            expected_sha = hashlib.sha256(shared_png).hexdigest()
            self.assertIn(f"later.png（{expected_sha}）", conv_md_2)
            self.assertNotIn("later.png（缺失）", conv_md_2)

            # 2. Simulate asyncio.CancelledError mid-stream during raw zip upload -> temp file cleaned up.
            temp_dir = Path(tempfile.gettempdir())
            before_temps = set(temp_dir.glob("jiedu-official-export-*.zip"))

            class _CancelledRequest:
                headers = {"content-type": "application/zip"}
                query_params = {}

                async def stream(self):
                    yield b"PK\x03\x04partial"
                    raise asyncio.CancelledError()

            with self.assertRaises(asyncio.CancelledError):
                asyncio.run(archives_sources._resolve_official_export_request(_CancelledRequest()))
            self.assertEqual(before_temps, set(temp_dir.glob("jiedu-official-export-*.zip")))

    def test_claude_zip_patches_existing_local_claude_session_without_duplication(self):
        from knowledge_bridge.archive_store import NormalizedAttachment

        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            ws = initialize_workspace(base / "claude-patch-vault")
            store = ArchiveStore(ws)
            local = store.ensure_session(
                source_key="claude",
                source_session_id="claude-conv-001",
                title="本机 Claude 会话",
                source_instance="claude:abc1234567890def",
                acquisition_method="claude_local_cache_readonly",
            )
            store.append_normalized_message(
                local["session_key"],
                NormalizedMessage(
                    message_id="c-msg-1",
                    role="user",
                    content="请根据附件排查部署超时问题。",
                    attachments=(
                        NormalizedAttachment(reference="claude:file-cl-img01", original_name="topology.png"),
                        NormalizedAttachment(reference="claude:att-inline-01", original_name="deploy-notes.txt"),
                    ),
                ),
            )
            png_bytes = b"\x89PNG\r\n\x1a\nPATCH_TOPOLOGY"
            zp = _build_claude_zip(base / "claude-export.zip", png_bytes=png_bytes)

            prev = oei.preview_official_export(zp, ws)
            self.assertEqual(0, prev["new_sessions"])
            self.assertEqual(1, prev["patchable_sessions"])
            self.assertEqual(2, prev["patchable_attachments"])

            res = oei.import_official_export(zp, ws)
            self.assertEqual(0, res["sessions_imported"])
            self.assertEqual(1, res["patched_sessions"])
            self.assertEqual(2, res["patched_attachments"])
            self.assertEqual(1, len(store._registry()["sessions"]))
            atts = {r["source_reference"]: r for r in store.attachment_status(local["session_key"])}
            self.assertEqual("available", atts["claude:file-cl-img01"]["status"])
            self.assertEqual("available", atts["claude:att-inline-01"]["status"])
            self.assertEqual(png_bytes, (ws.root / atts["claude:file-cl-img01"]["stored_path"]).read_bytes())


if __name__ == "__main__":
    unittest.main()
