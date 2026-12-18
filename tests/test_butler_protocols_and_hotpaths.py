import http.server
import json
import os
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
import types
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

from knowledge_bridge import butler_generation as bg
from knowledge_bridge import butler_protocols as bproto
from knowledge_bridge import butler_provider as bp
from knowledge_bridge import encoder_service
from knowledge_bridge import local_butler as lb
from knowledge_bridge import workspace


class MemorySecrets:
    def __init__(self):
        self.values = {}

    def put(self, target, value):
        self.values[target] = value

    def get(self, target):
        return self.values.get(target, "")

    def delete(self, target):
        self.values.pop(target, None)


class StubRuntime:
    def __init__(self, thinking_mode="switchable"):
        self._cfg = {"context_tokens": 8192, "thinking_mode": thinking_mode, "model": "stub-local"}

    def config(self):
        return dict(self._cfg)

    def status(self):
        return {"state": "stopped", "model": self._cfg["model"]}

    def close(self):
        pass


class MockHTTPServer:
    """Thread-backed local HTTP server returning scripted SSE/JSON responses."""

    def __init__(self, handler_fn):
        self.requests = []
        outer = self

        class Handler(http.server.BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def _handle(self, method):
                length = int(self.headers.get("Content-Length") or 0)
                raw = self.rfile.read(length) if length else b""
                rec = {
                    "method": method,
                    "path": self.path,
                    "headers": {k.lower(): v for k, v in self.headers.items()},
                    "raw": raw,
                    "json": json.loads(raw.decode("utf-8")) if raw else None,
                }
                outer.requests.append(rec)
                status, headers, chunks = handler_fn(rec, len(outer.requests) - 1)
                self.send_response(status)
                for k, v in headers.items():
                    self.send_header(k, v)
                self.end_headers()
                for chunk in chunks:
                    data = chunk.encode("utf-8") if isinstance(chunk, str) else chunk
                    self.wfile.write(data)
                    self.wfile.flush()

            def do_GET(self):
                self._handle("GET")

            def do_POST(self):
                self._handle("POST")

        self.server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.url = f"http://127.0.0.1:{self.server.server_port}"
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()

    def close(self):
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=3)


class GoldenAndProtocolAdapterTests(unittest.TestCase):
    def test_legacy_four_dialects_golden_payload_byte_for_byte(self):
        msgs = [{"role": "system", "content": "sys"}, {"role": "user", "content": "hi"}]
        adapter = bproto.adapter_for("openai_chat")
        cases = [
            (
                {"model": "deepseek-chat", "dialect": "deepseek", "thinking_mode": "switchable", "thinking": True},
                "off",
                {"model": "deepseek-chat", "messages": msgs, "stream": True, "max_tokens": 512,
                 "thinking": {"type": "disabled"}, "temperature": 0.2},
            ),
            (
                {"model": "deepseek-chat", "dialect": "deepseek", "thinking_mode": "switchable", "thinking": True},
                "auto",
                {"model": "deepseek-chat", "messages": msgs, "stream": True, "max_tokens": 512,
                 "thinking": {"type": "enabled"}},
            ),
            (
                {"model": "qwen3-max", "dialect": "dashscope", "thinking_mode": "switchable", "thinking": True, "native_search": True},
                "off",
                {"model": "qwen3-max", "messages": msgs, "stream": True, "max_tokens": 512,
                 "enable_thinking": False, "enable_search": True, "temperature": 0.2},
            ),
            (
                {"model": "qwen3-max", "dialect": "dashscope", "thinking_mode": "switchable", "thinking": True},
                "auto",
                {"model": "qwen3-max", "messages": msgs, "stream": True, "max_tokens": 512,
                 "enable_thinking": True},
            ),
            (
                {"model": "qwen-local", "dialect": "qwen_template", "thinking_mode": "switchable", "thinking": True},
                "off",
                {"model": "qwen-local", "messages": msgs, "stream": True, "max_tokens": 512,
                 "chat_template_kwargs": {"enable_thinking": False}, "temperature": 0.2},
            ),
            (
                {"model": "qwen-local", "dialect": "qwen_template", "thinking_mode": "switchable", "thinking": True},
                "auto",
                {"model": "qwen-local", "messages": msgs, "stream": True, "max_tokens": 512,
                 "chat_template_kwargs": {"enable_thinking": True}},
            ),
            (
                {"model": "jiedu-local-butler", "dialect": "llama_cpp", "thinking_mode": "switchable", "thinking": True},
                "auto",
                {"model": "jiedu-local-butler", "messages": msgs, "stream": True, "max_tokens": 512,
                 "chat_template_kwargs": {"enable_thinking": True}, "reasoning_format": "deepseek"},
            ),
            (
                {"model": "custom-model", "dialect": "generic", "thinking_mode": "unverified", "thinking": False},
                "off",
                {"model": "custom-model", "messages": msgs, "stream": True, "max_tokens": 512,
                 "temperature": 0.2},
            ),
        ]
        for cfg, effort, expected in cases:
            with self.subTest(dialect=cfg["dialect"], effort=effort):
                enc = adapter.encode(config=cfg, messages=msgs, max_tokens=512, effort=effort, api_key="k", base_url="https://example.invalid/v1")
                actual_bytes = json.dumps(enc.payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
                expected_bytes = json.dumps(expected, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
                self.assertEqual(actual_bytes, expected_bytes)

    def test_generic_thinking_enabled_does_not_crash_and_sends_no_thinking_fields(self):
        with tempfile.TemporaryDirectory() as tmp:
            ctx = workspace.initialize_workspace(Path(tmp) / "ws")
            secrets = MemorySecrets()
            seen = []

            def handler(rec, idx):
                seen.append(rec["json"])
                return 200, {"Content-Type": "text/event-stream"}, [
                    'data: {"choices":[{"delta":{"content":"ok"},"finish_reason":"stop"}]}\n\n',
                    "data: [DONE]\n\n",
                ]

            server = MockHTTPServer(handler)
            try:
                providers = bp.ButlerProviders(ctx, secrets=secrets, isolated=True)
                providers.configure(
                    selected="external",
                    base_url=server.url,
                    model="custom-generic",
                    dialect="generic",
                    api_key="synthetic-key",
                    thinking=True,
                    thinking_mode="switchable",
                )
                transport = bp.CompatibleTransport(providers, providers.snapshot(), cancel=threading.Event())
                result, finish = transport.complete([{"role": "user", "content": "hi"}], thinking=True)
                self.assertEqual(finish, "stop")
                self.assertEqual(result["content"], "ok")
                body = seen[0]
                for forbidden in ("thinking", "reasoning", "reasoning_effort", "enable_thinking", "chat_template_kwargs", "thinking_budget"):
                    self.assertNotIn(forbidden, body)
            finally:
                server.close()

    def test_url_normalization_and_gemini_model_validation(self):
        self.assertEqual(bproto.normalize_base_url("https://api.openai.com/v1/chat/completions", "openai_chat"), "https://api.openai.com/v1")
        self.assertEqual(bproto.normalize_base_url("https://api.openai.com/v1/responses", "openai_responses"), "https://api.openai.com/v1")
        self.assertEqual(bproto.normalize_base_url("https://api.anthropic.com/v1/messages", "anthropic_messages"), "https://api.anthropic.com")
        self.assertEqual(bproto.normalize_base_url("https://api.anthropic.com/v1", "anthropic_messages"), "https://api.anthropic.com")
        self.assertEqual(bproto.normalize_base_url("https://generativelanguage.googleapis.com/v1beta", "gemini_generate_content"), "https://generativelanguage.googleapis.com")
        self.assertEqual(bproto.validate_gemini_model("models/gemini-3-pro"), "gemini-3-pro")
        for bad in ("../evil", "gemini/3", "gemini?key=1", "gemini 3", ""):
            with self.assertRaises(bproto.ProtocolError):
                bproto.validate_gemini_model(bad)

    def test_effort_matrix_all_protocols_and_families(self):
        msgs = [{"role": "user", "content": "hello"}]
        # 1. OpenAI Responses & Chat: gpt-6 (can_disable=True), o3 (can_disable=False)
        resp = bproto.adapter_for("openai_responses")
        gpt6 = {"protocol": "openai_responses", "preset": "openai", "base_url": "https://api.openai.com/v1", "model": "gpt-6-astra", "dialect": "generic"}
        self.assertEqual(resp.encode(config=gpt6, messages=msgs, max_tokens=2048, effort="off").payload["reasoning"], {"effort": "none"})
        self.assertEqual(resp.encode(config=gpt6, messages=msgs, max_tokens=2048, effort="high").payload["reasoning"], {"effort": "high", "summary": "auto"})
        self.assertNotIn("reasoning", resp.encode(config=gpt6, messages=msgs, max_tokens=2048, effort="auto").payload)
        self.assertIs(resp.encode(config=gpt6, messages=msgs, max_tokens=2048, effort="medium").payload["store"], False)
        self.assertNotIn("temperature", resp.encode(config=gpt6, messages=msgs, max_tokens=2048, effort="off").payload)

        chat = bproto.adapter_for("openai_chat")
        gpt5_chat = {"protocol": "openai_chat", "preset": "openai", "base_url": "https://api.openai.com/v1", "model": "gpt-5", "dialect": "generic"}
        e_chat = chat.encode(config=gpt5_chat, messages=msgs, max_tokens=1000, effort="low")
        self.assertEqual(e_chat.payload["max_completion_tokens"], 1000)
        self.assertNotIn("max_tokens", e_chat.payload)
        self.assertEqual(e_chat.payload["reasoning_effort"], "low")
        self.assertNotIn("temperature", e_chat.payload)
        o3 = {"protocol": "openai_responses", "preset": "openai", "base_url": "https://api.openai.com/v1", "model": "o3-mini", "dialect": "generic"}
        e_o3 = resp.encode(config=o3, messages=msgs, max_tokens=2048, effort="off")
        self.assertEqual(e_o3.effective_effort, "low")
        self.assertIn("不支持关闭", e_o3.effort_note or "")

        # 2. Claude 4.6+ (Opus 5 non-disableable, Sonnet 5 between_tools, Sonnet 4.6 disabled, Haiku 4.6 auto omits)
        anth = bproto.adapter_for("anthropic_messages")
        opus5 = {"protocol": "anthropic_messages", "model": "claude-opus-5-5", "dialect": "generic"}
        e_op = anth.encode(config=opus5, messages=msgs, max_tokens=4096, effort="off")
        self.assertEqual(e_op.effective_effort, "low")
        self.assertEqual(e_op.payload["thinking"], {"type": "adaptive", "display": "summarized"})
        self.assertEqual(e_op.payload["output_config"], {"effort": "low"})
        self.assertIn("不支持关闭", e_op.effort_note or "")
        self.assertNotIn("temperature", e_op.payload)

        sonnet5 = {"protocol": "anthropic_messages", "model": "claude-sonnet-5-5", "dialect": "generic"}
        self.assertEqual(anth.encode(config=sonnet5, messages=msgs, max_tokens=4096, effort="off").payload["thinking"], {"type": "between_tools"})
        self.assertEqual(anth.encode(config=sonnet5, messages=msgs, max_tokens=4096, effort="auto").payload["thinking"], {"type": "adaptive", "display": "summarized"})

        sonnet46 = {"protocol": "anthropic_messages", "model": "claude-sonnet-4-6", "dialect": "generic"}
        self.assertEqual(anth.encode(config=sonnet46, messages=msgs, max_tokens=4096, effort="off").payload["thinking"], {"type": "disabled"})

        haiku46 = {"protocol": "anthropic_messages", "model": "claude-haiku-4-6", "dialect": "generic"}
        self.assertNotIn("thinking", anth.encode(config=haiku46, messages=msgs, max_tokens=4096, effort="auto").payload)

        # 3. Claude 4.5 budget clamping + <1024 auto-off
        sonnet45 = {"protocol": "anthropic_messages", "model": "claude-sonnet-4-5", "dialect": "generic"}
        self.assertNotIn("thinking", anth.encode(config=sonnet45, messages=msgs, max_tokens=8192, effort="off").payload)
        self.assertEqual(anth.encode(config=sonnet45, messages=msgs, max_tokens=32768, effort="medium").payload["thinking"], {"type": "enabled", "budget_tokens": 8192})
        self.assertEqual(anth.encode(config=sonnet45, messages=msgs, max_tokens=32768, effort="high").payload["thinking"], {"type": "enabled", "budget_tokens": 24576})
        # Tight max_tokens=2000 -> 2000 - max(1024, 500) = 976 < 1024 -> auto-off + note
        e_tight = anth.encode(config=sonnet45, messages=msgs, max_tokens=2000, effort="high")
        self.assertEqual(e_tight.effective_effort, "off")
        self.assertNotIn("thinking", e_tight.payload)
        self.assertIn("1024", e_tight.effort_note or "")

        # 4. Gemini 3/4 (level, non-disableable) and Gemini 2.5 (Pro non-disableable vs Flash budget=0)
        gem = bproto.adapter_for("gemini_generate_content")
        g3 = {"protocol": "gemini_generate_content", "model": "gemini-3-pro", "dialect": "generic"}
        e_g3_off = gem.encode(config=g3, messages=msgs, max_tokens=4096, effort="off")
        self.assertEqual(e_g3_off.effective_effort, "low")
        self.assertEqual(e_g3_off.payload["generationConfig"]["thinkingConfig"], {"thinkingLevel": "low", "includeThoughts": True})
        self.assertEqual(gem.encode(config=g3, messages=msgs, max_tokens=4096, effort="auto").payload["generationConfig"]["thinkingConfig"], {"includeThoughts": True})

        g25_pro = {"protocol": "gemini_generate_content", "model": "gemini-2.5-pro", "dialect": "generic"}
        e_g25p = gem.encode(config=g25_pro, messages=msgs, max_tokens=4096, effort="off")
        self.assertEqual(e_g25p.effective_effort, "low")
        self.assertEqual(e_g25p.payload["generationConfig"]["thinkingConfig"], {"thinkingBudget": 1024, "includeThoughts": True})

        g25_flash = {"protocol": "gemini_generate_content", "model": "gemini-2.5-flash", "dialect": "generic"}
        self.assertEqual(gem.encode(config=g25_flash, messages=msgs, max_tokens=4096, effort="off").payload["generationConfig"]["thinkingConfig"], {"thinkingBudget": 0})
        self.assertEqual(gem.encode(config=g25_flash, messages=msgs, max_tokens=4096, effort="high").payload["generationConfig"]["thinkingConfig"], {"thinkingBudget": 24576, "includeThoughts": True})
        self.assertEqual(gem.encode(config=g25_flash, messages=msgs, max_tokens=4096, effort="auto").payload["generationConfig"]["thinkingConfig"], {"includeThoughts": True})

        # 5. DeepSeek official + medium note
        ds = {"protocol": "openai_chat", "dialect": "deepseek", "base_url": "https://api.deepseek.com", "model": "deepseek-flash"}
        e_ds_med = chat.encode(config=ds, messages=msgs, max_tokens=4096, effort="medium")
        self.assertEqual(e_ds_med.payload["thinking"], {"type": "enabled"})
        self.assertEqual(e_ds_med.payload["reasoning_effort"], "medium")
        self.assertIn("高档", e_ds_med.effort_note or "")

        # 6. DashScope: Qwen3.6 effort vs Qwen3 budget (NEVER both!)
        q36 = {"protocol": "openai_chat", "dialect": "dashscope", "model": "qwen3.6-plus", "thinking": True, "thinking_mode": "switchable"}
        p_q36 = chat.encode(config=q36, messages=msgs, max_tokens=4096, effort="high").payload
        self.assertEqual(p_q36["enable_thinking"], True)
        self.assertEqual(p_q36["reasoning_effort"], "high")
        self.assertNotIn("thinking_budget", p_q36)

        q3 = {"protocol": "openai_chat", "dialect": "dashscope", "model": "qwen3-max", "thinking": True, "thinking_mode": "switchable"}
        p_q3 = chat.encode(config=q3, messages=msgs, max_tokens=4096, effort="medium").payload
        self.assertEqual(p_q3["enable_thinking"], True)
        self.assertEqual(p_q3["thinking_budget"], 8192)
        self.assertNotIn("reasoning_effort", p_q3)

        # 7. qwen_template collapses low/medium/high -> enable_thinking: True
        qt = {"protocol": "openai_chat", "dialect": "qwen_template", "model": "qwen-vllm", "thinking": True, "thinking_mode": "switchable"}
        e_qt = chat.encode(config=qt, messages=msgs, max_tokens=4096, effort="high")
        self.assertEqual(e_qt.effective_effort, "auto")
        self.assertEqual(e_qt.payload["chat_template_kwargs"], {"enable_thinking": True})

        # 8. Generic with explicit effort_param='reasoning_effort'
        gen_eff = {"protocol": "openai_chat", "dialect": "generic", "model": "custom-r", "effort_param": "reasoning_effort", "thinking": True}
        p_ge = chat.encode(config=gen_eff, messages=msgs, max_tokens=4096, effort="low").payload
        self.assertEqual(p_ge["reasoning_effort"], "low")

    def test_sse_frame_decoder_handles_split_crlf_and_multiline_data(self):
        decoder = bproto.SSEFrameDecoder()
        raw = b"event: content_block_delta\r\ndata: {\"a\":\r\ndata: 1}\r\n\r\n: keepalive\n\ndata: [DONE]\n\n"
        frames = []
        for idx in range(0, len(raw), 5):
            frames.extend(decoder.feed(raw[idx:idx + 5]))
        frames.extend(decoder.finish())
        self.assertEqual(frames, [("content_block_delta", '{"a":\n1}'), (None, "[DONE]")])


class MultiProtocolTransportAndIsolationTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.ctx = workspace.initialize_workspace(Path(self.temp.name) / "ws")
        self.secrets = MemorySecrets()

    def tearDown(self):
        self.temp.cleanup()

    def _service(self, providers):
        return lb.LocalButler(self.ctx, runtime=StubRuntime(), providers=providers, start_worker=False)

    def _run_external_job(self, service, *, question="你好", thinking=False, thinking_effort=None, tools_enabled=False):
        sid = service.create_session()["id"]
        jid = service.submit(sid, question, thinking=thinking, thinking_effort=thinking_effort, tools_enabled=tools_enabled)["id"]
        service.active = jid
        service.cancel_event = threading.Event()
        with service.db() as db:
            db.execute("UPDATE jobs SET state='running' WHERE id=?", (jid,))
            job = dict(db.execute("SELECT * FROM jobs WHERE id=?", (jid,)).fetchone())
        provider = bg.settings_for(job)["provider_snapshot"]
        service._execute_external(job, provider)
        return sid, jid

    def test_non_isolated_pinned_ip_preserves_gemini_alt_sse_and_sni(self):
        captured = {}

        class FakeResp:
            status_code = 200
            headers = {"content-type": "text/event-stream"}

            async def __aenter__(self):
                return self

            async def __aexit__(self, *a):
                return False

            async def aiter_bytes(self):
                yield b'data: {"candidates":[{"content":{"parts":[{"text":"hi"}]},"finishReason":"STOP"}]}\n\n'

        class FakeClient:
            def stream(self, method, target_url, **kwargs):
                captured["method"] = method
                captured["target_url"] = target_url
                captured["headers"] = kwargs.get("headers", {})
                captured["extensions"] = kwargs.get("extensions", {})
                return FakeResp()

        async def fake_resolve(host, port):
            self.assertEqual(host, "generativelanguage.googleapis.com")
            self.assertEqual(port, 443)
            return [(2, 1, 6, "", ("93.184.216.34", 443))]

        import asyncio
        adapter = bproto.adapter_for("gemini_generate_content")
        url = adapter.stream_url("https://generativelanguage.googleapis.com", "gemini-3-pro")
        headers = adapter.headers("AIza-SYNTHETIC-TEST-KEY")
        self.assertNotIn("AIza-SYNTHETIC-TEST-KEY", url)
        self.assertIn("?alt=sse", url)

        async def run():
            async with bp._open_stream(FakeClient(), "POST", url, headers=headers, isolated=False, json_body={}) as resp:
                self.assertEqual(resp.status_code, 200)

        with patch.object(bp, "resolve_addresses", side_effect=fake_resolve):
            asyncio.run(run())

        self.assertEqual(captured["target_url"], "https://93.184.216.34/v1beta/models/gemini-3-pro:streamGenerateContent?alt=sse")
        self.assertEqual(captured["headers"]["Host"], "generativelanguage.googleapis.com")
        self.assertEqual(captured["headers"]["x-goog-api-key"], "AIza-SYNTHETIC-TEST-KEY")
        self.assertEqual(captured["extensions"]["sni_hostname"], "generativelanguage.googleapis.com")

    def test_all_four_protocols_parallel_tools_opaque_replay_truncation_and_refusal(self):
        tools = [{
            "type": "function",
            "function": {
                "name": "product_operation",
                "description": "run op",
                "parameters": {
                    "type": "object",
                    "properties": {"operation": {"type": "string"}, "arguments": {"type": "string"}},
                    "required": ["operation"],
                    "additionalProperties": False,
                },
            },
        }]

        # 1. OpenAI Responses: split SSE, reasoning + encrypted_content opaque replay, 2 parallel tool calls
        enc_sentinel = "OPAQUE_RESPONSES_ENCRYPTED_TOKEN_98765"
        resp_calls = []

        def responses_handler(rec, idx):
            resp_calls.append(rec)
            if idx == 0:
                chunks = [
                    'event: response.reasoning_summary_text.delta\r\ndata: {"type":"response.reasoning_summary_text.delta","delta":"想"}\r\n\r\n',
                    'event: response.output_item.done\r\ndata: {"type":"response.output_item.done","item":{"type":"reasoning","id":"rs_1","encrypted_content":"' + enc_sentinel + '"}}\r\n\r\n',
                    'event: response.output_item.added\r\ndata: {"type":"response.output_item.added","output_index":0,"item":{"type":"function_call","id":"fc_1","call_id":"call_1","name":"product_operation","arguments":""}}\r\n\r\n',
                    'event: response.function_call_arguments.delta\r\ndata: {"type":"response.function_call_arguments.delta","item_id":"fc_1","delta":"{\\"operation\\":\\"a\\"}"}\r\n\r\n',
                    'event: response.output_item.added\r\ndata: {"type":"response.output_item.added","output_index":1,"item":{"type":"function_call","id":"fc_2","call_id":"call_2","name":"product_operation","arguments":"{\\"operation\\":\\"b\\"}"}}\r\n\r\n',
                    'event: response.completed\r\ndata: {"type":"response.completed","response":{"status":"completed"}}\r\n\r\n',
                ]
                return 200, {"Content-Type": "text/event-stream"}, chunks
            return 200, {"Content-Type": "text/event-stream"}, [
                'data: {"type":"response.output_text.delta","delta":"完成"}\n\n',
                'data: {"type":"response.completed","response":{"status":"completed"}}\n\n',
            ]

        srv = MockHTTPServer(responses_handler)
        try:
            providers = bp.ButlerProviders(self.ctx, secrets=self.secrets, isolated=True)
            providers.configure(selected="external", base_url=srv.url, model="gpt-6-astra", protocol="openai_responses", preset="openai", api_key="k", tools=True, thinking=True)
            tr = bp.CompatibleTransport(providers, providers.snapshot(), cancel=threading.Event())
            dispatched = []
            res, finish, hist = tr.run([{"role": "user", "content": "test"}], dispatch=lambda n, a: (dispatched.append((n, a)) or {"ok": True}), tools=tools, thinking=True, effort="high")
            self.assertEqual(finish, "stop")
            self.assertEqual(res["content"], "完成")
            self.assertEqual(len(dispatched), 2)
            self.assertNotIn("_opaque", res)
            self.assertFalse(any("_opaque" in m for m in hist))
            # Verify round 2 replayed encrypted_content reasoning item and store=False
            self.assertIs(resp_calls[0]["json"]["store"], False)
            self.assertIn(enc_sentinel, json.dumps(resp_calls[1]["json"]))
        finally:
            srv.close()

        # 2. Anthropic Messages: x-api-key, thinking + signature opaque replay, 2 parallel tools merged into 1 user msg, no temperature
        sig_sentinel = "OPAQUE_ANTHROPIC_SIG_TOKEN_54321"
        anth_calls = []

        def anthropic_handler(rec, idx):
            anth_calls.append(rec)
            if idx == 0:
                return 200, {"Content-Type": "text/event-stream"}, [
                    'event: content_block_start\ndata: {"type":"content_block_start","index":0,"content_block":{"type":"thinking","thinking":""}}\n\n',
                    'event: content_block_delta\ndata: {"type":"content_block_delta","index":0,"delta":{"type":"thinking_delta","thinking":"分析"}}\n\n',
                    'event: content_block_delta\ndata: {"type":"content_block_delta","index":0,"delta":{"type":"signature_delta","signature":"' + sig_sentinel + '"}}\n\n',
                    'event: content_block_stop\ndata: {"type":"content_block_stop","index":0}\n\n',
                    'event: content_block_start\ndata: {"type":"content_block_start","index":1,"content_block":{"type":"tool_use","id":"tu_1","name":"product_operation"}}\n\n',
                    'event: content_block_delta\ndata: {"type":"content_block_delta","index":1,"delta":{"type":"input_json_delta","partial_json":"{\\"operation\\":\\"x\\"}"}}\n\n',
                    'event: content_block_stop\ndata: {"type":"content_block_stop","index":1}\n\n',
                    'event: content_block_start\ndata: {"type":"content_block_start","index":2,"content_block":{"type":"tool_use","id":"tu_2","name":"product_operation"}}\n\n',
                    'event: content_block_delta\ndata: {"type":"content_block_delta","index":2,"delta":{"type":"input_json_delta","partial_json":"{\\"operation\\":\\"y\\"}"}}\n\n',
                    'event: content_block_stop\ndata: {"type":"content_block_stop","index":2}\n\n',
                    'event: message_delta\ndata: {"type":"message_delta","delta":{"stop_reason":"tool_use"}}\n\n',
                    'event: message_stop\ndata: {"type":"message_stop"}\n\n',
                ]
            return 200, {"Content-Type": "text/event-stream"}, [
                'event: content_block_delta\ndata: {"type":"content_block_delta","index":0,"delta":{"type":"text_delta","text":"答复"}}\n\n',
                'event: message_delta\ndata: {"type":"message_delta","delta":{"stop_reason":"end_turn"}}\n\n',
                'event: message_stop\ndata: {"type":"message_stop"}\n\n',
            ]

        srv = MockHTTPServer(anthropic_handler)
        try:
            providers = bp.ButlerProviders(self.ctx, secrets=self.secrets, isolated=True)
            providers.configure(selected="external", base_url=srv.url, model="claude-sonnet-4-6", protocol="anthropic_messages", preset="anthropic", api_key="ant-key", tools=True, thinking=True)
            tr = bp.CompatibleTransport(providers, providers.snapshot(), cancel=threading.Event())
            res, finish, _ = tr.run([{"role": "user", "content": "hi"}], dispatch=lambda n, a: {"ok": True}, tools=tools, thinking=True, effort="medium")
            self.assertEqual(finish, "stop")
            self.assertEqual(res["content"], "答复")
            self.assertEqual(anth_calls[0]["headers"]["x-api-key"], "ant-key")
            self.assertEqual(anth_calls[0]["headers"]["anthropic-version"], bproto.ANTHROPIC_VERSION)
            self.assertNotIn("temperature", anth_calls[0]["json"])
            # Round 2 has thinking block + signature replayed AND both tool_results merged in ONE user message
            r2_msgs = anth_calls[1]["json"]["messages"]
            self.assertIn(sig_sentinel, json.dumps(r2_msgs))
            last_user = r2_msgs[-1]
            self.assertEqual(last_user["role"], "user")
            self.assertEqual([b["type"] for b in last_user["content"]], ["tool_result", "tool_result"])
        finally:
            srv.close()

        # 3. Gemini generateContent: x-goog-api-key, schema whitelist, thoughtSignature replay, 2 parallel functionCalls
        gem_sig = "OPAQUE_GEMINI_THOUGHT_SIG_77777"
        gem_calls = []

        def gemini_handler(rec, idx):
            gem_calls.append(rec)
            if idx == 0:
                p1 = {
                    "candidates": [{
                        "content": {"role": "model", "parts": [
                            {"thought": True, "text": "思", "thoughtSignature": gem_sig},
                            {"functionCall": {"id": "gc1", "name": "product_operation", "args": {"operation": "p1"}}},
                            {"functionCall": {"id": "gc2", "name": "product_operation", "args": {"operation": "p2"}}},
                        ]},
                        "finishReason": "STOP",
                    }]
                }
                return 200, {"Content-Type": "text/event-stream"}, [f"data: {json.dumps(p1, ensure_ascii=False)}\n\n"]
            p2 = {"candidates": [{"content": {"role": "model", "parts": [{"text": "好了"}]}, "finishReason": "STOP"}]}
            return 200, {"Content-Type": "text/event-stream"}, [f"data: {json.dumps(p2, ensure_ascii=False)}\n\n"]

        srv = MockHTTPServer(gemini_handler)
        try:
            providers = bp.ButlerProviders(self.ctx, secrets=self.secrets, isolated=True)
            providers.configure(selected="external", base_url=srv.url, model="gemini-3-pro", protocol="gemini_generate_content", preset="gemini", api_key="gem-key", tools=True, thinking=True)
            tr = bp.CompatibleTransport(providers, providers.snapshot(), cancel=threading.Event())
            res, finish, _ = tr.run([{"role": "user", "content": "hi"}], dispatch=lambda n, a: {"ok": True}, tools=tools, thinking=True, effort="low")
            self.assertEqual(finish, "stop")
            self.assertEqual(res["content"], "好了")
            self.assertIn("?alt=sse", gem_calls[0]["path"])
            self.assertNotIn("gem-key", gem_calls[0]["path"])
            self.assertEqual(gem_calls[0]["headers"]["x-goog-api-key"], "gem-key")
            # Schema filtered: additionalProperties stripped
            decl_params = gem_calls[0]["json"]["tools"][0]["functionDeclarations"][0]["parameters"]
            self.assertNotIn("additionalProperties", decl_params)
            # Round 2 replayed thoughtSignature & merged 2 functionResponse parts
            self.assertIn(gem_sig, json.dumps(gem_calls[1]["json"]["contents"]))
            last_turn = gem_calls[1]["json"]["contents"][-1]
            self.assertEqual(last_turn["role"], "user")
            self.assertEqual(len(last_turn["parts"]), 2)
            self.assertEqual(last_turn["parts"][0]["functionResponse"]["id"], "gc1")
            self.assertEqual(last_turn["parts"][1]["functionResponse"]["id"], "gc2")
        finally:
            srv.close()

        # 4. Mid-stream truncation raises ProviderError
        srv = MockHTTPServer(lambda rec, idx: (200, {"Content-Type": "text/event-stream"}, ['data: {"choices":[{"delta":{"content":"half"}}]}\n\n']))
        try:
            providers = bp.ButlerProviders(self.ctx, secrets=self.secrets, isolated=True)
            providers.configure(selected="external", base_url=srv.url, model="m", dialect="generic", api_key="k")
            tr = bp.CompatibleTransport(providers, providers.snapshot(), cancel=threading.Event())
            with self.assertRaisesRegex(bp.ProviderError, "中断"):
                tr.complete([{"role": "user", "content": "hi"}])
        finally:
            srv.close()

        # 5. Claude refusal -> content_filter -> user-facing "服务商拒绝了这次回答"
        srv = MockHTTPServer(lambda rec, idx: (200, {"Content-Type": "text/event-stream"}, [
            'event: message_delta\ndata: {"type":"message_delta","delta":{"stop_reason":"refusal"}}\n\n',
            'event: message_stop\ndata: {"type":"message_stop"}\n\n',
        ]))
        try:
            providers = bp.ButlerProviders(self.ctx, secrets=self.secrets, isolated=True)
            providers.configure(selected="external", base_url=srv.url, model="claude-sonnet-4-6", protocol="anthropic_messages", api_key="k")
            service = self._service(providers)
            try:
                with self.assertRaisesRegex(ValueError, "服务商拒绝了这次回答"):
                    self._run_external_job(service, question="refuse me", thinking_effort="off")
            finally:
                service.close()
        finally:
            srv.close()

    def test_fake_key_error_redaction_and_opaque_absent_from_db_and_sse(self):
        fake_secret = "sk-FAKE-SECRET-NEVER-LEAK-987654"
        opaque_sentinel = "OPAQUE_SIG_NEVER_PERSIST_12345"

        # Part A: Error containing fake key is NEVER leaked into exception, probe, DB, or SSE
        def err_handler(rec, idx):
            body = json.dumps({
                "error": {
                    "type": "authentication_error",
                    "code": "invalid_api_key",
                    "message": f"Invalid API key provided: {fake_secret} " + ("X" * 12000),
                }
            })
            return 401, {"Content-Type": "application/json"}, [body]

        srv = MockHTTPServer(err_handler)
        try:
            providers = bp.ButlerProviders(self.ctx, secrets=self.secrets, isolated=True)
            providers.configure(selected="external", base_url=srv.url, model="m", dialect="generic", api_key=fake_secret)
            probe_out = providers.probe()
            self.assertEqual(probe_out["state"], "failed")
            self.assertEqual(probe_out["code"], "invalid_api_key")
            self.assertIn("hint", probe_out)
            self.assertNotIn(fake_secret, json.dumps(probe_out, ensure_ascii=False))

            service = self._service(providers)
            try:
                sid = service.create_session()["id"]
                jid = service.submit(sid, "hi")["id"]
                with service.db() as db:
                    db.execute("UPDATE jobs SET state='running' WHERE id=?", (jid,))
                    job = dict(db.execute("SELECT * FROM jobs WHERE id=?", (jid,)).fetchone())
                service.active = jid
                service.cancel_event = threading.Event()
                with self.assertRaises(bp.ProviderError) as ctx_err:
                    service._execute_external(job, bg.settings_for(job)["provider_snapshot"])
                err_text = str(ctx_err.exception)
                self.assertIn("401", err_text)
                self.assertNotIn(fake_secret, err_text)
                service._update(jid, state="failed", stage="请求失败", error=err_text[:300])
                with service.db() as db:
                    dump_all = json.dumps({
                        "jobs": [dict(r) for r in db.execute("SELECT * FROM jobs")],
                        "messages": [dict(r) for r in db.execute("SELECT * FROM messages")],
                        "events": [dict(r) for r in db.execute("SELECT * FROM stream_events")],
                    }, ensure_ascii=False)
                self.assertNotIn(fake_secret, dump_all)
                self.assertNotIn(fake_secret, json.dumps(service.initial_stream(sid)[1], ensure_ascii=False))
            finally:
                service.close()
        finally:
            srv.close()

        # Part B: _opaque reasoning tokens NEVER appear in SQLite or SSE frames
        def opaque_handler(rec, idx):
            return 200, {"Content-Type": "text/event-stream"}, [
                'event: content_block_start\ndata: {"type":"content_block_start","index":0,"content_block":{"type":"thinking","thinking":""}}\n\n',
                'event: content_block_delta\ndata: {"type":"content_block_delta","index":0,"delta":{"type":"thinking_delta","thinking":"想好了"}}\n\n',
                'event: content_block_delta\ndata: {"type":"content_block_delta","index":0,"delta":{"type":"signature_delta","signature":"' + opaque_sentinel + '"}}\n\n',
                'event: content_block_stop\ndata: {"type":"content_block_stop","index":0}\n\n',
                'event: content_block_delta\ndata: {"type":"content_block_delta","index":1,"delta":{"type":"text_delta","text":"最终答复"}}\n\n',
                'event: message_delta\ndata: {"type":"message_delta","delta":{"stop_reason":"end_turn"}}\n\n',
                'event: message_stop\ndata: {"type":"message_stop"}\n\n',
            ]

        srv = MockHTTPServer(opaque_handler)
        try:
            providers = bp.ButlerProviders(self.ctx, secrets=self.secrets, isolated=True)
            providers.configure(selected="external", base_url=srv.url, model="claude-sonnet-4-6", protocol="anthropic_messages", api_key="k", thinking=True)
            service = self._service(providers)
            try:
                sid, jid = self._run_external_job(service, question="hello", thinking_effort="medium")
                with service.db() as db:
                    dump_all = json.dumps({
                        "jobs": [dict(r) for r in db.execute("SELECT * FROM jobs")],
                        "messages": [dict(r) for r in db.execute("SELECT * FROM messages")],
                        "events": [dict(r) for r in db.execute("SELECT * FROM stream_events")],
                    }, ensure_ascii=False)
                self.assertNotIn(opaque_sentinel, dump_all)
                self.assertNotIn("_opaque", dump_all)
                self.assertNotIn(opaque_sentinel, json.dumps(service.initial_stream(sid)[1], ensure_ascii=False))
                self.assertNotIn(opaque_sentinel, json.dumps(service.conversation(sid), ensure_ascii=False))
            finally:
                service.close()
        finally:
            srv.close()

    def test_400_422_thinking_param_retry_once_and_rechecks_before_send(self):
        attempts = []

        def retry_handler(rec, idx):
            attempts.append(rec["json"])
            if len(attempts) == 1:
                return 400, {"Content-Type": "application/json"}, [
                    json.dumps({"error": {"type": "invalid_request_error", "param": "reasoning_effort", "message": "Unsupported parameter: reasoning_effort sk-LEAK"}})
                ]
            return 200, {"Content-Type": "text/event-stream"}, [
                'data: {"choices":[{"delta":{"content":"retried-ok"},"finish_reason":"stop"}]}\n\n',
                "data: [DONE]\n\n",
            ]

        srv = MockHTTPServer(retry_handler)
        try:
            providers = bp.ButlerProviders(self.ctx, secrets=self.secrets, isolated=True)
            providers.configure(selected="external", base_url=srv.url, model="deepseek-chat", dialect="deepseek", api_key="k", thinking=True)
            before_calls = []
            tr = bp.CompatibleTransport(providers, providers.snapshot(), cancel=threading.Event(), before_send=lambda m: before_calls.append(len(m)))
            res, finish = tr.complete([{"role": "user", "content": "hi"}], thinking=True, effort="high")
            self.assertEqual(finish, "stop")
            self.assertEqual(res["content"], "retried-ok")
            self.assertEqual(len(attempts), 2)
            self.assertEqual(len(before_calls), 2)
            self.assertIn("reasoning_effort", attempts[0])
            self.assertNotIn("reasoning_effort", attempts[1])
            self.assertNotIn("thinking", attempts[1])
            self.assertIn("去掉思考参数", tr.last_effort["effort_note"])

            # If before_send rejects on retry (e.g. auth revoked), retry must NOT fire!
            attempts.clear()
            call_count = [0]

            def revoke_on_second(_msgs):
                call_count[0] += 1
                if call_count[0] >= 2:
                    raise InterruptedError("授权已撤销")

            tr2 = bp.CompatibleTransport(providers, providers.snapshot(), cancel=threading.Event(), before_send=revoke_on_second)
            with self.assertRaisesRegex(InterruptedError, "授权已撤销"):
                tr2.complete([{"role": "user", "content": "hi"}], thinking=True, effort="high")
            self.assertEqual(len(attempts), 1)
        finally:
            srv.close()

        # Non-thinking 400 (model_not_found / context_length) MUST NOT retry!
        non_retry_attempts = []

        def model_err_handler(rec, idx):
            non_retry_attempts.append(idx)
            return 400, {"Content-Type": "application/json"}, [
                json.dumps({"error": {"code": "model_not_found", "message": "model does not exist"}})
            ]

        srv = MockHTTPServer(model_err_handler)
        try:
            providers = bp.ButlerProviders(self.ctx, secrets=self.secrets, isolated=True)
            providers.configure(selected="external", base_url=srv.url, model="deepseek-chat", dialect="deepseek", api_key="k", thinking=True)
            tr = bp.CompatibleTransport(providers, providers.snapshot(), cancel=threading.Event())
            with self.assertRaises(bp.ProviderError):
                tr.complete([{"role": "user", "content": "hi"}], thinking=True, effort="high")
            self.assertEqual(len(non_retry_attempts), 1)
        finally:
            srv.close()

        # HTTP 422 thinking-param rejection retries once; mid-stream error after output NEVER retries!
        attempts_422 = []

        def handler_422(rec, idx):
            attempts_422.append(rec["json"])
            if len(attempts_422) == 1:
                return 422, {"Content-Type": "application/json"}, [
                    json.dumps({"error": {"type": "unprocessable_entity", "message": "thinking_budget not supported"}})
                ]
            return 200, {"Content-Type": "text/event-stream"}, [
                'data: {"choices":[{"delta":{"content":"ok-422"},"finish_reason":"stop"}]}\n\n',
                "data: [DONE]\n\n",
            ]

        srv = MockHTTPServer(handler_422)
        try:
            providers = bp.ButlerProviders(self.ctx, secrets=self.secrets, isolated=True)
            providers.configure(selected="external", base_url=srv.url, model="qwen3-max", dialect="dashscope", api_key="k", thinking=True)
            tr = bp.CompatibleTransport(providers, providers.snapshot(), cancel=threading.Event())
            res, finish = tr.complete([{"role": "user", "content": "hi"}], thinking=True, effort="medium")
            self.assertEqual(finish, "stop")
            self.assertEqual(res["content"], "ok-422")
            self.assertEqual(len(attempts_422), 2)
            self.assertIn("thinking_budget", attempts_422[0])
            self.assertNotIn("thinking_budget", attempts_422[1])
        finally:
            srv.close()

        partial_attempts = []

        def handler_partial_err(rec, idx):
            partial_attempts.append(idx)
            return 200, {"Content-Type": "text/event-stream"}, [
                'data: {"choices":[{"delta":{"content":"partial"}}]}\n\n',
                'data: {"error":{"type":"invalid_request_error","param":"reasoning_effort","message":"bad reasoning_effort"}}\n\n',
            ]

        srv = MockHTTPServer(handler_partial_err)
        try:
            providers = bp.ButlerProviders(self.ctx, secrets=self.secrets, isolated=True)
            providers.configure(selected="external", base_url=srv.url, model="deepseek-chat", dialect="deepseek", api_key="k", thinking=True)
            tr = bp.CompatibleTransport(providers, providers.snapshot(), cancel=threading.Event())
            with self.assertRaises(bp.ProviderError):
                tr.complete([{"role": "user", "content": "hi"}], thinking=True, effort="high")
            self.assertEqual(len(partial_attempts), 1)
        finally:
            srv.close()

    def test_zero_migration_storage_binding_routes_and_native_search_fix(self):
        from knowledge_bridge.routes import butler as rb
        from knowledge_bridge import web as w

        providers = bp.ButlerProviders(self.ctx, secrets=self.secrets, isolated=True)
        # 1. DashScope native_search preserved when omitted on re-save
        providers.configure(selected="external", base_url="http://127.0.0.1:18080", model="qwen3-max", dialect="dashscope", api_key="k1", native_search=True)
        self.assertTrue(providers.status()["external"]["native_search"])
        # Verify on-disk `external` keeps EXACTLY 13 legacy keys
        raw_disk = json.loads(providers.path.read_text("utf-8"))
        self.assertEqual(set(raw_disk["external"].keys()), bp._EXTERNAL_LEGACY_KEYS)
        self.assertIn("external_profile", raw_disk)

        # Route-level POST /providers omitting native_search preserves True via model_fields_set
        service = self._service(providers)
        try:
            with patch.object(w, "_owner_read", return_value=None), patch.object(w.app.state, "local_butler", service, create=True):
                req = types.SimpleNamespace(headers={})
                presets_resp = rb.butler_provider_presets(req)
                preset_ids = [p["id"] for p in presets_resp["presets"]]
                self.assertEqual(preset_ids, ["openai", "anthropic", "gemini", "deepseek", "dashscope", "qwen_template", "custom"])
                gem_preset = next(p for p in presets_resp["presets"] if p["id"] == "gemini")
                self.assertIn("AI Studio", gem_preset["retention_notice"])

                # Save via route omitting native_search -> must remain True!
                p_omitted = rb.ButlerProviderConfig(selected="external", base_url="http://127.0.0.1:18080", model="qwen3-max", dialect="dashscope")
                saved_status = rb.butler_provider_save(p_omitted, req)
                self.assertTrue(saved_status["external"]["native_search"])

                # Set effort_param & vision_declared on custom generic, then explicitly clear via null/false
                p_custom = rb.ButlerProviderConfig(
                    selected="external", base_url="http://127.0.0.1:18080", model="my-m", dialect="generic",
                    api_key="k2", effort_param="reasoning_effort", vision_declared=True,
                )
                st1 = rb.butler_provider_save(p_custom, req)
                self.assertEqual(st1["external"]["effort_param"], "reasoning_effort")
                self.assertTrue(st1["external"]["vision_declared"])
                self.assertTrue(st1["external"]["vision_supported"])

                p_clear = rb.ButlerProviderConfig(
                    selected="external", base_url="http://127.0.0.1:18080", model="my-m", dialect="generic",
                    effort_param=None, vision_declared=False,
                )
                st2 = rb.butler_provider_save(p_clear, req)
                self.assertIsNone(st2["external"]["effort_param"])
                self.assertFalse(st2["external"]["vision_declared"])
                self.assertFalse(st2["external"]["vision_supported"])

                # Re-declare then change model -> auto resets effort_param & vision_declared
                rb.butler_provider_save(p_custom, req)
                p_changed = rb.ButlerProviderConfig(selected="external", base_url="http://127.0.0.1:18080", model="my-m2", dialect="generic")
                st3 = rb.butler_provider_save(p_changed, req)
                self.assertIsNone(st3["external"]["effort_param"])
                self.assertFalse(st3["external"]["vision_declared"])

                # GET /providers includes local.effort and external.effort
                got = rb.butler_providers(req)
                self.assertIn("local", got)
                self.assertEqual(got["local"]["effort"]["control"], "switch")
                self.assertIn(got["external"]["effort"]["control"], {"levels", "switch", "none"})

                # Save non-chat protocol -> disk external.dialect='generic', binding mismatch falls back to openai_chat
                p_anth = rb.ButlerProviderConfig(
                    selected="external", base_url="http://127.0.0.1:18080", model="claude-sonnet-4-6",
                    protocol="anthropic_messages", preset="anthropic",
                )
                st_anth = rb.butler_provider_save(p_anth, req)
                self.assertEqual(st_anth["external"]["protocol"], "anthropic_messages")
                disk_anth = json.loads(providers.path.read_text("utf-8"))
                self.assertEqual(disk_anth["external"]["dialect"], "generic")
                self.assertEqual(set(disk_anth["external"].keys()), bp._EXTERNAL_LEGACY_KEYS)
                # Simulate old 1.2.28 modifying model without touching external_profile
                disk_anth["external"]["model"] = "other-model"
                providers.path.write_text(json.dumps(disk_anth), "utf-8")
                self.assertEqual(providers.status()["external"]["protocol"], "openai_chat")
        finally:
            service.close()

    def test_list_models_anthropic_gemini_and_404_fallback(self):
        def handler(rec, idx):
            if rec["path"] == "/v1/models" and "x-api-key" in rec["headers"]:
                return 200, {"Content-Type": "application/json"}, [json.dumps({
                    "data": [{"id": "claude-sonnet-4-6", "display_name": "Claude Sonnet 4.6", "max_input_tokens": 200000, "max_tokens": 64000, "capabilities": {"thinking": True}}]
                })]
            if rec["path"] == "/v1beta/models" and "x-goog-api-key" in rec["headers"]:
                return 200, {"Content-Type": "application/json"}, [json.dumps({
                    "models": [
                        {"name": "models/gemini-3-pro", "displayName": "Gemini 3 Pro", "inputTokenLimit": 1048576, "outputTokenLimit": 65536, "thinking": True, "supportedGenerationMethods": ["generateContent"]},
                        {"name": "models/embedding-001", "supportedGenerationMethods": ["embedContent"]},
                    ]
                })]
            return 404, {"Content-Type": "application/json"}, [b"{}"]

        srv = MockHTTPServer(handler)
        try:
            providers = bp.ButlerProviders(self.ctx, secrets=self.secrets, isolated=True)
            anth_m = providers.list_models(base_url=srv.url, api_key="k", protocol="anthropic_messages")
            self.assertEqual(anth_m["models"], ["claude-sonnet-4-6"])
            self.assertEqual(anth_m["metadata"][0]["context_window"], 200000)
            self.assertEqual(anth_m["metadata"][0]["max_output_tokens"], 64000)

            gem_m = providers.list_models(base_url=srv.url, api_key="k", protocol="gemini_generate_content")
            self.assertEqual(gem_m["models"], ["gemini-3-pro"])
            self.assertEqual(gem_m["metadata"][0]["context_window"], 1048576)
            self.assertTrue(gem_m["metadata"][0]["thinking"])

            with self.assertRaisesRegex(bp.ProviderError, "自定义型号"):
                providers.list_models(base_url=srv.url, api_key="k", protocol="openai_chat")
        finally:
            srv.close()

    def test_requested_effort_sync_and_external_reasoning_summary_budget(self):
        # Non-disableable external model (claude-opus-5-5): off -> low + effort_note, thinking stays True, providers.json untouched!
        srv = MockHTTPServer(lambda rec, idx: (200, {"Content-Type": "text/event-stream"}, [
            'event: content_block_delta\ndata: {"type":"content_block_delta","index":0,"delta":{"type":"text_delta","text":"中文概述要点"}}\n\n',
            'event: message_delta\ndata: {"type":"message_delta","delta":{"stop_reason":"end_turn"}}\n\n',
            'event: message_stop\ndata: {"type":"message_stop"}\n\n',
        ]))
        try:
            providers = bp.ButlerProviders(self.ctx, secrets=self.secrets, isolated=True)
            providers.configure(selected="external", base_url=srv.url, model="claude-opus-5-5", protocol="anthropic_messages", api_key="k")
            before_rev = providers.status()["revision"]
            before_disk = providers.path.read_bytes()
            service = self._service(providers)
            try:
                sid, jid = self._run_external_job(service, question="hello", thinking=False, thinking_effort="off")
                self.assertEqual(providers.status()["revision"], before_rev)
                self.assertEqual(providers.path.read_bytes(), before_disk)
                conv = service.conversation(sid)
                job = conv["jobs"][0]
                self.assertTrue(job["requested"]["thinking"])
                self.assertEqual(job["requested"]["effort"], "low")
                self.assertTrue(job["effective"]["thinking"])
                self.assertEqual(job["effective"]["effort"], "low")
                self.assertIn("不支持关闭", job["effective"].get("effort_note", ""))

                # Reasoning summary on non-disableable external model -> effort=low, max_output_tokens=4096
                with service.db() as db:
                    db.execute("UPDATE jobs SET reasoning='step 1 thinking' WHERE id=?", (jid,))
                t_id = service.translate_reasoning(jid)["id"]
                with service.db() as db:
                    t_row = dict(db.execute("SELECT * FROM jobs WHERE id=?", (t_id,)).fetchone())
                t_req = bg.settings_for(t_row)
                self.assertTrue(t_req["thinking"])
                self.assertEqual(t_req["effort"], "low")
                self.assertEqual(t_req["max_output_tokens"], 4096)

                # Local reasoning summary remains untouched at 384 / thinking=False
                local_t = bg.settings_for({"requested": {"thinking": False, "operation": "reasoning_summary", "context_tokens": 8192}})
                self.assertFalse(local_t["thinking"])
                self.assertEqual(local_t["max_output_tokens"], 384)
            finally:
                service.close()
        finally:
            srv.close()


class HotPathDeltaAndEncoderStopTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.ctx = workspace.initialize_workspace(Path(self.temp.name) / "ws")

    def tearDown(self):
        self.temp.cleanup()

    def test_delta_buffered_batches_4000_deltas_preserves_offsets_and_flushes_on_transitions(self):
        service = lb.LocalButler(self.ctx, runtime=StubRuntime(), providers=bp.ButlerProviders(self.ctx, secrets=MemorySecrets(), isolated=True), start_worker=False)
        try:
            sid = service.create_session()["id"]
            jid = service.submit(sid, "stream test")["id"]
            with service.db() as db:
                db.execute("UPDATE jobs SET state='running' WHERE id=?", (jid,))
                job = dict(db.execute("SELECT * FROM jobs WHERE id=?", (jid,)).fetchone())

            # Emit 2000 reasoning chunks (multi-byte Chinese/emoji) + 2000 answer chunks rapidly
            reasoning = ""
            for i in range(2000):
                reasoning += "思" if i % 2 == 0 else "😀"
                service._delta_buffered(job, reasoning, "reasoning")
            # Channel switch MUST immediately flush all buffered reasoning before answer begins!
            answer = ""
            for i in range(2000):
                answer += "答" if i % 2 == 0 else "a"
                service._delta_buffered(job, answer, "answer")
            # Snapshot read (conversation) MUST flush trailing buffered answer with 0 lost chars!
            conv = service.conversation(sid)
            self.assertEqual(conv["jobs"][0]["reasoning"], reasoning)
            self.assertEqual(conv["jobs"][0]["preview"], answer)

            with service.db() as db:
                events = [json.loads(r["payload"]) for r in db.execute("SELECT payload FROM stream_events WHERE session=? AND kind='delta' ORDER BY seq", (sid,))]
            # Total commits must be strictly < 1/10 of 4000 (< 400)
            self.assertLess(len(events), 400)
            # Reconstruct both channels strictly via Python codepoint offsets
            recon = {"reasoning": "", "answer": ""}
            for ev in events:
                ch = ev["channel"]
                self.assertEqual(ev["offset"], len(recon[ch]))
                recon[ch] += ev["text"]
            self.assertEqual(recon["reasoning"], reasoning)
            self.assertEqual(recon["answer"], answer)

            # Cancel flushes any pending buffered chars without loss
            extra = answer + "尾段未满512字"
            service._delta_buffered(job, extra, "answer")
            service.cancel(jid)
            with service.db() as db:
                row = db.execute("SELECT state,preview FROM jobs WHERE id=?", (jid,)).fetchone()
            self.assertEqual(row["state"], "canceled")
            self.assertEqual(row["preview"], extra)
        finally:
            service.close()

    def test_stream_events_pruning_keeps_active_recent_and_global_rows(self):
        service = lb.LocalButler(self.ctx, runtime=StubRuntime(), providers=bp.ButlerProviders(self.ctx, secrets=MemorySecrets(), isolated=True), start_worker=False)
        try:
            sid = service.create_session()["id"]
            old_ts = (datetime.now(timezone.utc) - timedelta(seconds=lb.STREAM_EVENT_RETENTION_SECONDS + 120)).isoformat()
            recent_ts = datetime.now(timezone.utc).isoformat()
            with service.db() as db:
                db.execute("INSERT INTO jobs(id,session,question,scope,username,state,stage,error,preview,context,created,updated) VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
                           ("job_done", sid, "q", "formal", "", "completed", "done", None, "", "{}", old_ts, old_ts))
                db.execute("INSERT INTO jobs(id,session,question,scope,username,state,stage,error,preview,context,created,updated) VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
                           ("job_running", sid, "q", "formal", "", "running", "run", None, "", "{}", old_ts, old_ts))
                # Old terminal delta -> SHOULD BE PRUNED
                db.execute("INSERT INTO stream_events(session,kind,payload,created) VALUES(?,?,?,?)",
                           (sid, "delta", json.dumps({"id": "job_done", "text": "old"}), old_ts))
                # Recent terminal delta -> KEEP
                db.execute("INSERT INTO stream_events(session,kind,payload,created) VALUES(?,?,?,?)",
                           (sid, "delta", json.dumps({"id": "job_done", "text": "recent"}), recent_ts))
                # Old active job delta -> KEEP
                db.execute("INSERT INTO stream_events(session,kind,payload,created) VALUES(?,?,?,?)",
                           (sid, "delta", json.dumps({"id": "job_running", "text": "active"}), old_ts))
                # Old global '*' event -> KEEP
                db.execute("INSERT INTO stream_events(session,kind,payload,created) VALUES(?,?,?,?)",
                           ("*", "delta", json.dumps({"id": "job_done", "text": "global"}), old_ts))
                # Old non-delta job event -> KEEP
                db.execute("INSERT INTO stream_events(session,kind,payload,created) VALUES(?,?,?,?)",
                           (sid, "job", json.dumps({"id": "job_done"}), old_ts))
                removed = service._prune_stream_events(db, force=True)
                self.assertEqual(removed, 1)
                remaining = [(r["session"], r["kind"], json.loads(r["payload"]).get("text")) for r in db.execute("SELECT session,kind,payload FROM stream_events")]
            self.assertNotIn((sid, "delta", "old"), remaining)
            self.assertIn((sid, "delta", "recent"), remaining)
            self.assertIn((sid, "delta", "active"), remaining)
            self.assertIn(("*", "delta", "global"), remaining)
            self.assertIn((sid, "job", None), remaining)
        finally:
            service.close()

    def test_encoder_service_stop_skips_own_pid_and_waits_for_external_pid(self):
        enc_dir = Path(self.temp.name) / "enc"
        enc_dir.mkdir(parents=True, exist_ok=True)
        # 1. Own PID MUST skip wait immediately
        (enc_dir / "service.json").write_text(json.dumps({"pid": os.getpid(), "port": 1, "token": "t"}), "utf-8")
        with patch.object(encoder_service, "call", return_value={"stopped": False, "finishing_current_request": True}), \
                patch.object(encoder_service, "_wait_pid_exit") as wait_fn:
            res = encoder_service.stop(enc_dir)
            self.assertFalse(res["stopped"])
            wait_fn.assert_not_called()

        # 2. Real external child subprocess: stop() waits until child exits cleanly
        child = subprocess.Popen(
            [sys.executable, "-c", "import time; time.sleep(0.35)"],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        try:
            (enc_dir / "service.json").write_text(json.dumps({"pid": child.pid, "port": 1, "token": "t"}), "utf-8")
            with patch.object(encoder_service, "call", return_value={"stopped": True}):
                res = encoder_service.stop(enc_dir, wait_timeout=5.0)
            self.assertTrue(res.get("exited"))
            self.assertIsNotNone(child.poll())
        finally:
            if child.poll() is None:
                child.kill()
                child.wait(timeout=3)


class CrossAuditRegressionTests(unittest.TestCase):
    """Regression coverage for WO-005a Section 6 cross-audit findings (2 P0 + 8 P1 + 6 P2)."""

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.ctx = workspace.initialize_workspace(Path(self.temp.name) / "ws")
        self.secrets = MemorySecrets()

    def tearDown(self):
        self.temp.cleanup()

    def _service(self, providers=None):
        prov = providers or bp.ButlerProviders(self.ctx, secrets=self.secrets, isolated=True)
        return lb.LocalButler(self.ctx, runtime=StubRuntime(), providers=prov, start_worker=False)

    def test_p0_1_initial_stream_commits_flush_before_snapshot_no_reasoning_loss_or_offset_drift(self):
        service = self._service()
        try:
            sid = service.create_session()["id"]
            jid = service.submit(sid, "reconnect test")["id"]
            with service.db() as db:
                db.execute("UPDATE jobs SET state='running' WHERE id=?", (jid,))
                job = dict(db.execute("SELECT * FROM jobs WHERE id=?", (jid,)).fetchone())
            service.active = jid
            service.cancel_event = threading.Event()

            # Chunk 1 flushes immediately (first reasoning chunk).
            service._delta_buffered(job, "首段思考", "reasoning")
            # Chunk 2 stays buffered in memory (<512 chars, <80ms).
            service._delta_buffered(job, "首段思考+未落盘缓冲思考", "reasoning")
            self.assertIn(jid, service._delta_buffers)

            # SSE reconnect calls initial_stream(); must commit flush BEFORE reading conversation() and max(seq).
            seq, snap = service.initial_stream(sid)
            snap_job = snap["conversation"]["jobs"][0]
            self.assertEqual(snap_job["reasoning"], "首段思考+未落盘缓冲思考")
            self.assertTrue(snap_job["reasoning_started_at"])

            # Subsequent delta after reconnect starts at exact codepoint offset with zero gap.
            service._delta_buffered(job, "首段思考+未落盘缓冲思考+后续增量", "reasoning")
            service._flush_delta(jid, allow_terminal=True)
            rows = service.stream_events(sid, seq, timeout=0.05)
            delta_events = [json.loads(r["payload"]) for r in rows if r["kind"] == "delta"]
            self.assertEqual(len(delta_events), 1)
            self.assertEqual(delta_events[0]["offset"], len(snap_job["reasoning"]))
            self.assertEqual(snap_job["reasoning"] + delta_events[0]["text"], "首段思考+未落盘缓冲思考+后续增量")
        finally:
            service.close()

    def test_p0_2_classify_error_non_json_and_truncated_json_never_leak_secrets(self):
        fake_sk = "sk-secret-123456"
        fake_aiza = "AIzaSyFakeKey999888"

        # 1. HTML reverse-proxy error page echoing secret in "code": "..." shape -> must NOT extract!
        html_body = f'<html><body>Proxy error: "code": "{fake_sk}", "type": "{fake_aiza}"</body></html>'.encode("utf-8")
        err_html = bproto.classify_error(502, html_body)
        self.assertIsNone(err_html.code)
        self.assertNotIn(fake_sk, str(err_html))
        self.assertNotIn(fake_aiza, str(err_html))

        # 2. Plain-text error page echoing secret -> must NOT extract!
        text_body = f'Upstream rejected: "code": "{fake_sk}" "param": "sk-other-999"'.encode("utf-8")
        err_text = bproto.classify_error(401, text_body)
        self.assertIsNone(err_text.code)
        self.assertNotIn(fake_sk, str(err_text))
        self.assertNotIn("sk-other-999", str(err_text))

        # 3. Valid JSON and >8 KiB truncated JSON carrying secret-like token in code/param -> rejected!
        json_secret = json.dumps({"error": {"code": fake_sk, "type": "authentication_error", "param": fake_aiza, "message": fake_sk}}).encode("utf-8")
        err_json = bproto.classify_error(401, json_secret)
        self.assertEqual(err_json.code, "authentication_error")
        self.assertNotIn(fake_sk, str(err_json))
        self.assertNotIn(fake_aiza, str(err_json))

        trunc_secret = (f'{{"error":{{"code":"{fake_sk}","type":"authentication_error","message":"' + ("Z" * 10000)).encode("utf-8")
        err_trunc = bproto.classify_error(401, trunc_secret)
        self.assertEqual(err_trunc.code, "authentication_error")
        self.assertNotIn(fake_sk, str(err_trunc))

    def test_p1_3_gemini_json_array_error_body_extracts_status_and_triggers_thinking_retry(self):
        arr_body = json.dumps([{
            "error": {
                "code": 400,
                "message": "Invalid JSON payload received. Unknown name \"thinkingLevel\" at 'generation_config.thinking_config'",
                "status": "INVALID_ARGUMENT",
            }
        }]).encode("utf-8")
        err = bproto.classify_error(400, arr_body, "gemini_generate_content")
        self.assertEqual(err.code, "INVALID_ARGUMENT")
        self.assertTrue(err.is_thinking_param_error)

        # End-to-end Gemini 400 JSON array error retries once with thinkingConfig stripped.
        seen = []

        def handler(rec, idx):
            seen.append(rec["json"])
            if len(seen) == 1:
                return 400, {"Content-Type": "application/json"}, [arr_body]
            return 200, {"Content-Type": "text/event-stream"}, [
                'data: {"candidates":[{"content":{"parts":[{"text":"gemini-retried"}]},"finishReason":"STOP"}]}\n\n'
            ]

        srv = MockHTTPServer(handler)
        try:
            providers = bp.ButlerProviders(self.ctx, secrets=self.secrets, isolated=True)
            providers.configure(selected="external", base_url=srv.url, model="gemini-3-pro", protocol="gemini_generate_content", api_key="k", thinking=True)
            tr = bp.CompatibleTransport(providers, providers.snapshot(), cancel=threading.Event())
            res, finish = tr.complete([{"role": "user", "content": "hi"}], thinking=True, effort="high")
            self.assertEqual(finish, "stop")
            self.assertEqual(res["content"], "gemini-retried")
            self.assertEqual(len(seen), 2)
            self.assertIn("thinkingConfig", seen[0].get("generationConfig", {}))
            self.assertNotIn("thinkingConfig", seen[1].get("generationConfig", {}))
        finally:
            srv.close()

    def test_p1_4_unknown_anthropic_uses_8192_fallback_and_unknown_models_emit_zero_thinking_fields(self):
        seen = []

        def handler(rec, idx):
            seen.append(rec["json"])
            return 200, {"Content-Type": "text/event-stream"}, [
                'event: content_block_delta\ndata: {"type":"content_block_delta","index":0,"delta":{"type":"text_delta","text":"hi"}}\n\n',
                'event: message_delta\ndata: {"type":"message_delta","delta":{"stop_reason":"end_turn"}}\n\n',
                'event: message_stop\ndata: {"type":"message_stop"}\n\n',
            ]

        srv = MockHTTPServer(handler)
        try:
            providers = bp.ButlerProviders(self.ctx, secrets=self.secrets, isolated=True)
            providers.configure(
                selected="external",
                base_url=srv.url,
                model="claude-3-haiku-20240307",
                protocol="anthropic_messages",
                api_key="k",
                context_tokens=200000,
                thinking=False,
            )
            tr = bp.CompatibleTransport(providers, providers.snapshot(), cancel=threading.Event())
            res, finish = tr.complete([{"role": "user", "content": "hi"}], max_tokens=None, thinking=False)
            self.assertEqual(finish, "stop")
            self.assertEqual(res["content"], "hi")
            self.assertEqual(seen[0]["max_tokens"], 8192)
            self.assertNotIn("thinking", seen[0])
            self.assertNotIn("output_config", seen[0])
        finally:
            srv.close()

        # Unknown models across Anthropic / Gemini / Responses MUST NOT emit thinking fields (Blueprint 2.4).
        msgs = [{"role": "user", "content": "hi"}]
        for proto, model in (
            ("anthropic_messages", "claude-3-haiku-20240307"),
            ("gemini_generate_content", "gemini-1.5-pro"),
            ("openai_responses", "unknown-resp-model"),
        ):
            cfg = {"protocol": proto, "model": model, "dialect": "generic", "thinking_mode": "unverified", "thinking": False}
            self.assertEqual(bproto.effort_capability(cfg)["source"], "unknown")
            for eff in ("off", "auto", "medium"):
                payload = bproto.adapter_for(proto).encode(config=cfg, messages=msgs, max_tokens=None, effort=eff, context_tokens=200000).payload
                self.assertNotIn("thinking", payload)
                self.assertNotIn("output_config", payload)
                self.assertNotIn("reasoning", payload)
                self.assertNotIn("thinkingConfig", payload.get("generationConfig", {}))

    def test_p1_5_configure_switching_provider_omitting_protocol_resets_to_openai_chat(self):
        providers = bp.ButlerProviders(self.ctx, secrets=self.secrets, isolated=True)
        # Start on Anthropic non-chat protocol
        providers.configure(
            selected="external",
            base_url="http://127.0.0.1:18081",
            model="claude-sonnet-4-6",
            protocol="anthropic_messages",
            preset="anthropic",
            api_key="k1",
        )
        self.assertEqual(providers.status()["external"]["protocol"], "anthropic_messages")

        # 1. Re-saving SAME base_url & dialect='generic' omitting protocol preserves anthropic_messages
        st_same = providers.configure(
            selected="external",
            base_url="http://127.0.0.1:18081",
            model="claude-opus-4-6",
            dialect="generic",
        )
        self.assertEqual(st_same["external"]["protocol"], "anthropic_messages")

        # 2. Switching to different base_url + dialect='deepseek' omitting protocol MUST NOT inherit anthropic_messages!
        st_ds = providers.configure(
            selected="external",
            base_url="http://127.0.0.1:18082",
            model="deepseek-chat",
            dialect="deepseek",
            api_key="k2",
        )
        self.assertEqual(st_ds["external"]["protocol"], "openai_chat")
        self.assertEqual(st_ds["external"]["dialect"], "deepseek")

        # 3. Switching dialect on SAME base_url while omitting protocol also resets to openai_chat
        providers.configure(
            selected="external",
            base_url="http://127.0.0.1:18082",
            model="claude-sonnet-4-6",
            protocol="anthropic_messages",
        )
        st_dialect = providers.configure(
            selected="external",
            base_url="http://127.0.0.1:18082",
            model="deepseek-chat",
            dialect="deepseek",
        )
        self.assertEqual(st_dialect["external"]["protocol"], "openai_chat")
        self.assertEqual(st_dialect["external"]["dialect"], "deepseek")

    def test_p1_6_probe_claude45_thinking_budget_and_tool_round2_opaque_replay(self):
        sig = "PROBE_OPAQUE_CLAUDE45_SIG_777"
        seen = []

        def handler(rec, idx):
            seen.append(rec["json"])
            if idx == 0:
                return 200, {"Content-Type": "text/event-stream"}, [
                    'event: content_block_start\ndata: {"type":"content_block_start","index":0,"content_block":{"type":"thinking","thinking":""}}\n\n',
                    'event: content_block_delta\ndata: {"type":"content_block_delta","index":0,"delta":{"type":"thinking_delta","thinking":"检查工具"}}\n\n',
                    'event: content_block_delta\ndata: {"type":"content_block_delta","index":0,"delta":{"type":"signature_delta","signature":"' + sig + '"}}\n\n',
                    'event: content_block_stop\ndata: {"type":"content_block_stop","index":0}\n\n',
                    'event: content_block_start\ndata: {"type":"content_block_start","index":1,"content_block":{"type":"tool_use","id":"tu_p1","name":"probe_echo"}}\n\n',
                    'event: content_block_delta\ndata: {"type":"content_block_delta","index":1,"delta":{"type":"input_json_delta","partial_json":"{}"}}\n\n',
                    'event: content_block_stop\ndata: {"type":"content_block_stop","index":1}\n\n',
                    'event: message_delta\ndata: {"type":"message_delta","delta":{"stop_reason":"tool_use"}}\n\n',
                    'event: message_stop\ndata: {"type":"message_stop"}\n\n',
                ]
            return 200, {"Content-Type": "text/event-stream"}, [
                'event: content_block_delta\ndata: {"type":"content_block_delta","index":0,"delta":{"type":"text_delta","text":"你好"}}\n\n',
                'event: message_delta\ndata: {"type":"message_delta","delta":{"stop_reason":"end_turn"}}\n\n',
                'event: message_stop\ndata: {"type":"message_stop"}\n\n',
            ]

        srv = MockHTTPServer(handler)
        try:
            providers = bp.ButlerProviders(self.ctx, secrets=self.secrets, isolated=True)
            providers.configure(selected="external", base_url=srv.url, model="claude-sonnet-4-5", protocol="anthropic_messages", api_key="k", tools=True, thinking=True)
            outcome = providers.probe(check_tools=True, check_thinking=True)
            self.assertEqual(outcome["state"], "completed")
            self.assertTrue(outcome["chat"])
            self.assertEqual(outcome["thinking"], "observed")
            self.assertEqual(outcome["tools"], "observed")
            # Round 1 had sufficient budget (>=2048) so budget_tokens=1024 was sent
            self.assertGreaterEqual(seen[0]["max_tokens"], 2048)
            self.assertEqual(seen[0]["thinking"], {"type": "enabled", "budget_tokens": 1024})
            # Round 2 replayed thinking block + signature in memory
            self.assertIn(sig, json.dumps(seen[1]["messages"]))
            # Signature NEVER leaked into probe outcome or providers.json
            self.assertNotIn(sig, json.dumps(outcome, ensure_ascii=False))
            self.assertNotIn(sig, providers.path.read_text("utf-8"))
        finally:
            srv.close()

    def test_p1_7_documented_capabilities_clears_legacy_max_output_tokens_when_catalog_omits_it(self):
        ds_legacy = {
            "base_url": "https://api.deepseek.com",
            "model": "deepseek-chat",
            "dialect": "deepseek",
            "max_output_tokens": 4096,
            "output_capacity_source": None,
        }
        ds_doc = bp.documented_capabilities(ds_legacy)
        self.assertIsNone(ds_doc["max_output_tokens"])
        self.assertEqual(ds_doc["output_capacity_source"], "service_default")

        qwen_legacy = {
            "base_url": "https://dashscope.aliyuncs.com/compatible-mode/v1",
            "model": "qwen3-max",
            "dialect": "dashscope",
            "max_output_tokens": 4096,
            "output_capacity_source": None,
        }
        qwen_doc = bp.documented_capabilities(qwen_legacy)
        self.assertIsNone(qwen_doc["max_output_tokens"])
        self.assertEqual(qwen_doc["output_capacity_source"], "service_default")

        # Verified service_metadata is still respected
        ds_meta = {**ds_legacy, "output_capacity_source": "service_metadata"}
        self.assertEqual(bp.documented_capabilities(ds_meta)["max_output_tokens"], 4096)

    def test_p1_8_effort_capability_responses_unsupported_and_generic_required(self):
        resp_unsup = bproto.effort_capability({
            "protocol": "openai_responses",
            "model": "custom-non-reasoning",
            "dialect": "generic",
            "thinking_mode": "unsupported",
            "thinking": False,
        })
        self.assertEqual(resp_unsup["control"], "none")
        self.assertTrue(resp_unsup["can_disable"])

        gen_req_cfg = {
            "protocol": "openai_chat",
            "dialect": "generic",
            "model": "custom-always-think",
            "thinking_mode": "required",
            "thinking": True,
            "context_tokens": 65536,
        }
        gen_req = bproto.effort_capability(gen_req_cfg)
        self.assertFalse(gen_req["can_disable"])
        # External reasoning_summary on generic required model gets 4096 cap (not 384 starvation!)
        summary_req = bg.settings_for({
            "requested": {
                "thinking": False,
                "operation": "reasoning_summary",
                "context_tokens": 65536,
                "provider_snapshot": {"selected": "external", "external": gen_req_cfg},
            }
        })
        self.assertTrue(summary_req["thinking"])
        self.assertEqual(summary_req["max_output_tokens"], 4096)

    def test_p1_9_late_delta_buffered_never_pollutes_previews_after_cancel_or_trash_restore(self):
        service = self._service()
        try:
            sid = service.create_session()["id"]
            jid = service.submit(sid, "cancel race test")["id"]
            with service.db() as db:
                db.execute("UPDATE jobs SET state='running' WHERE id=?", (jid,))
                job = dict(db.execute("SELECT * FROM jobs WHERE id=?", (jid,)).fetchone())
            service.active = jid
            service.cancel_event = threading.Event()
            service._delta_buffered(job, "合法输出", "answer")

            # Trash cancels active job and clears previews; simulate worker finishing & clearing cancel_event
            service.trash(sid)
            service.active = None
            service.cancel_event = None

            # Late stray delta MUST raise InterruptedError and MUST NOT pollute self.previews[jid]
            with self.assertRaises(InterruptedError):
                service._delta_buffered(job, "合法输出+迟到泄露文本", "answer")
            self.assertNotIn(jid, service.previews)

            # Restoring session and reading conversation() MUST NOT expose rejected text
            service.trash(sid, restore=True)
            conv = service.conversation(sid)
            self.assertEqual(conv["jobs"][0]["preview"], "合法输出")
            self.assertNotIn("迟到泄露文本", conv["jobs"][0]["preview"])
        finally:
            service.close()

    def test_p1_10_gemini_function_call_without_wire_id_omits_synthetic_id_in_function_response(self):
        tools = [{
            "type": "function",
            "function": {
                "name": "product_operation",
                "description": "op",
                "parameters": {"type": "object", "properties": {"operation": {"type": "string"}}},
            },
        }]
        seen = []

        def handler(rec, idx):
            seen.append(rec["json"])
            if idx == 0:
                # Gemini wire functionCall WITHOUT an "id" field
                chunk = {
                    "candidates": [{
                        "content": {"role": "model", "parts": [
                            {"functionCall": {"name": "product_operation", "args": {"operation": "ping"}}}
                        ]},
                        "finishReason": "STOP",
                    }]
                }
                return 200, {"Content-Type": "text/event-stream"}, [f"data: {json.dumps(chunk)}\n\n"]
            chunk = {"candidates": [{"content": {"role": "model", "parts": [{"text": "pong"}]}, "finishReason": "STOP"}]}
            return 200, {"Content-Type": "text/event-stream"}, [f"data: {json.dumps(chunk)}\n\n"]

        srv = MockHTTPServer(handler)
        try:
            providers = bp.ButlerProviders(self.ctx, secrets=self.secrets, isolated=True)
            providers.configure(selected="external", base_url=srv.url, model="gemini-2.5-flash", protocol="gemini_generate_content", api_key="k", tools=True)
            tr = bp.CompatibleTransport(providers, providers.snapshot(), cancel=threading.Event())
            res, finish, _ = tr.run([{"role": "user", "content": "ping"}], dispatch=lambda n, a: {"ok": True}, tools=tools, thinking=False)
            self.assertEqual(finish, "stop")
            self.assertEqual(res["content"], "pong")
            # Round 2 functionResponse MUST NOT send synthetic "gemini-call-0" id
            fr = seen[1]["contents"][-1]["parts"][0]["functionResponse"]
            self.assertEqual(fr["name"], "product_operation")
            self.assertEqual(fr["response"], {"ok": True})
            self.assertNotIn("id", fr)
        finally:
            srv.close()

    def test_p2_strip_temp_url_norm_responses_refusal_nested_err_local_effort_and_hermes_empty_piece(self):
        # P2 #11: strip_thinking=True omits temperature: 0.2
        chat = bproto.adapter_for("openai_chat")
        enc_strip = chat.encode(
            config={"model": "deepseek-chat", "dialect": "deepseek", "thinking": True},
            messages=[{"role": "user", "content": "hi"}],
            max_tokens=512,
            effort="high",
            strip_thinking=True,
        )
        self.assertNotIn("temperature", enc_strip.payload)

        # P2 #12: openai_chat normalize_base_url strips /messages and /responses too
        self.assertEqual(bproto.normalize_base_url("https://example.invalid/v1/messages", "openai_chat"), "https://example.invalid/v1")
        self.assertEqual(bproto.normalize_base_url("https://example.invalid/v1/responses", "openai_chat"), "https://example.invalid/v1")

        # P2 #13: Responses refusal via response.refusal.done AND message content[].type == 'refusal'
        resp = bproto.adapter_for("openai_responses")
        st1 = bproto.StreamState(protocol="openai_responses")
        resp.decode(st1, "response.refusal.done", json.dumps({"type": "response.refusal.done", "refusal": "no"}))
        resp.decode(st1, "response.completed", json.dumps({"type": "response.completed", "response": {"status": "completed"}}))
        _, fin1 = resp.finalize_state(st1, config={}, tools=None)
        self.assertEqual(fin1, "content_filter")

        st2 = bproto.StreamState(protocol="openai_responses")
        resp.decode(st2, "response.output_item.done", json.dumps({
            "type": "response.output_item.done",
            "item": {"type": "message", "content": [{"type": "refusal", "refusal": "nope"}]},
        }))
        resp.decode(st2, "response.completed", json.dumps({"type": "response.completed", "response": {"status": "completed"}}))
        _, fin2 = resp.finalize_state(st2, config={}, tools=None)
        self.assertEqual(fin2, "content_filter")

        # P2 #14: reasoning.effort param + nested Responses SSE {"type":"error","error":{...}} unwrapping
        err_r = bproto.classify_error(400, json.dumps({"error": {"param": "reasoning.effort", "message": "unsupported"}}).encode("utf-8"))
        self.assertTrue(err_r.is_thinking_param_error)
        err_kw = bproto.classify_error(400, json.dumps({"error": {"message": "reasoning parameter is not supported"}}).encode("utf-8"))
        self.assertTrue(err_kw.is_thinking_param_error)
        st_err = bproto.StreamState(protocol="openai_responses")
        with self.assertRaises(bproto.ProtocolError) as ctx_err:
            resp.decode(st_err, "error", json.dumps({"type": "error", "error": {"code": "server_overloaded", "message": "sk-secret-999"}}))
        self.assertEqual(ctx_err.exception.code, "server_overloaded")
        self.assertNotIn("sk-secret-999", str(ctx_err.exception))

        # P2 #15: Provider mutation endpoints return local.effort consistently with GET /providers
        from knowledge_bridge.routes import butler as rb
        from knowledge_bridge import web as w

        providers = bp.ButlerProviders(self.ctx, secrets=self.secrets, isolated=True)
        service = self._service(providers)
        try:
            with patch.object(w, "_owner_read", return_value=None), patch.object(w.app.state, "local_butler", service, create=True):
                req = types.SimpleNamespace(headers={})
                r_save = rb.butler_provider_save(
                    rb.ButlerProviderConfig(selected="external", base_url="http://127.0.0.1:18080", model="qwen3-max", dialect="dashscope", api_key="k"),
                    req,
                )
                self.assertIn("local", r_save)
                self.assertEqual(r_save["local"]["effort"]["control"], "switch")
                r_ns = rb.butler_native_search(rb.ButlerNativeSearch(enabled=True), req)
                self.assertIn("local", r_ns)
                r_sel = rb.butler_select_existing_external(req)
                self.assertIn("local", r_sel)
                r_clr = rb.butler_provider_clear(req)
                self.assertIn("local", r_clr)
        finally:
            service.close()


if __name__ == "__main__":
    unittest.main()
