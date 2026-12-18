"""Explicit Butler providers. No ambient credentials or private probe context."""
from __future__ import annotations

import asyncio
import ctypes
import ipaddress
import json
import os
import socket
import threading
import uuid
from contextlib import asynccontextmanager
from pathlib import Path
from urllib.parse import urlsplit, urlunsplit

import httpx

from .butler_protocols import (
    MAX_ERROR_BODY_BYTES,
    ProtocolError,
    SSEFrameDecoder,
    StreamState,
    VALID_PROTOCOLS,
    adapter_for,
    derive_thinking_mode,
    effort_capability,
    match_model_capability,
    normalize_base_url,
    normalize_effort,
    preset_by_id,
    profile_binding,
    provider_presets,
    validate_gemini_model,
)

MAX_REQUEST_BODY_BYTES = 48 * 1024 * 1024
MAX_STREAM_RESPONSE_BYTES = 16 * 1024 * 1024
STREAM_IDLE_TIMEOUT_SECONDS = 90.0
STREAM_TOTAL_TIMEOUT_SECONDS = 600.0
_UNSET = object()

_EXTERNAL_LEGACY_KEYS = frozenset({
    "base_url", "model", "dialect", "context_tokens", "max_output_tokens",
    "output_capacity_source", "thinking_mode", "tools", "thinking",
    "native_search", "data_scopes", "credential_target", "probe",
})


class ProviderError(ValueError):
    def __init__(self, message, *, status_code=None, code=None, hint=None):
        super().__init__(message)
        self.status_code = status_code
        self.code = code
        self.hint = hint


def documented_capabilities(config):
    """Exact official endpoint/model documentation, never a weight-identity claim."""
    value = dict(config)
    value.setdefault("protocol", "openai_chat")
    value.setdefault("preset", None)
    value.setdefault("effort_param", None)
    value.setdefault("vision_declared", False)
    cap = match_model_capability(value)
    if cap is not None:
        if value.get("output_capacity_source") != "service_metadata":
            if cap.get("max_output_tokens") is not None:
                value["max_output_tokens"] = cap["max_output_tokens"]
                value["output_capacity_source"] = cap.get("output_capacity_source", "official_docs")
            elif value.get("dialect") != "llama_cpp":
                value["max_output_tokens"] = None
                value["output_capacity_source"] = "service_default"
        eff = effort_capability(value)
        value["effort"] = eff
        if value.get("thinking_mode") in {None, "unverified"}:
            derived = derive_thinking_mode(eff, value.get("thinking_mode"))
            value["thinking_mode"] = derived
        if value.get("thinking_mode") in {"switchable", "required"}:
            value["thinking"] = True
    else:
        if value.get("dialect") != "llama_cpp" and value.get("output_capacity_source") != "service_metadata":
            # Legacy values came from a user quota input, not verified capability.
            value["max_output_tokens"] = None
            value["output_capacity_source"] = "service_default"
        value["effort"] = effort_capability(value)
    return value


def model_output_capacity(config):
    """A model/service capability, never inferred from its context window."""
    capacity = documented_capabilities(config).get("max_output_tokens")
    if capacity is None:
        return None
    if type(capacity) is not int or capacity < 1:
        raise ProviderError("服务返回的单次输出能力无效")
    return capacity


def supports_images(config):
    """Documented model vision capability or explicit owner declaration."""
    if not isinstance(config, dict):
        return False
    if config.get("vision_declared") is True:
        return True
    cap = match_model_capability(config)
    if cap is not None:
        return bool(cap.get("vision_supported"))
    return False


def vision_source(config):
    if not isinstance(config, dict):
        return ""
    cap = match_model_capability(config)
    if cap is not None and cap.get("vision_supported"):
        return str(cap.get("vision_source") or "")
    if config.get("vision_declared") is True:
        return "owner_declared"
    return ""


def message_input_estimate(messages):
    """Text UTF-8 bytes plus Flash's documented upper bound of 1024 tokens/image.

    Base64 transport bytes are not language-model tokens. The actual serialized
    body has a separate size limit below. Only this adapter's inline images pass.
    """
    bounded = []
    images = 0
    for message in messages:
        item = {k: v for k, v in message.items() if k != "_opaque"}
        content = item.get("content")
        if isinstance(content, list):
            parts = []
            for part in content:
                if part.get("type") == "image_url":
                    image = part.get("image_url") or {}
                    url = image.get("url", "")
                    if message.get("role") != "user" or not isinstance(url, str) or not any(
                        url.startswith("data:image/" + kind + ";base64,") for kind in ("png", "jpeg", "gif", "webp")
                    ):
                        raise ProviderError("图片必须是本轮选定的受支持本机图片，不接受外部图片链接")
                    images += 1
                    parts.append({"type": "text", "text": "[本轮图片]"})
                else:
                    parts.append(part)
            item["content"] = parts
        bounded.append(item)
    if images > 4:
        raise ProviderError("每轮最多4张图片")
    return len(json.dumps(bounded, ensure_ascii=False, separators=(",", ":")).encode("utf-8")) + 128 + 1024 * images


_dns_slots = threading.BoundedSemaphore(8)


async def resolve_addresses(host, port):
    """A cancelled DNS wait cannot block loop shutdown or later send an HTTP request."""
    if not _dns_slots.acquire(blocking=False):
        raise ProviderError("地址核验繁忙，请稍后重试")
    loop = asyncio.get_running_loop()
    future = loop.create_future()

    def publish(value, error):
        if future.done():
            return
        if error:
            future.set_exception(ProviderError("无法核验服务地址"))
        else:
            future.set_result(value)

    def resolve():
        try:
            try:
                value = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
                error = False
            except OSError:
                value = None
                error = True
            try:
                loop.call_soon_threadsafe(publish, value, error)
            except RuntimeError:
                pass
        finally:
            _dns_slots.release()

    threading.Thread(target=resolve, daemon=True, name="butler-dns-check").start()
    return await asyncio.wait_for(future, 15)


@asynccontextmanager
async def _open_stream(
    client: httpx.AsyncClient,
    method: str,
    url: str,
    *,
    headers: dict[str, str],
    isolated: bool,
    json_body: dict | None = None,
    on_response=None,
):
    """Open one HTTP stream with verified DNS IP pinning, preserving query string (e.g. ?alt=sse)."""
    parsed = urlsplit(url)
    host = parsed.hostname or ""
    request_headers = dict(headers)
    extensions = {}
    target_url = url
    if not (isolated and host in {"localhost", "127.0.0.1", "::1"}):
        try:
            resolved = await resolve_addresses(host, parsed.port or (443 if parsed.scheme == "https" else 80))
            addresses = [ipaddress.ip_address(x[4][0]) for x in resolved]
        except ProviderError:
            raise
        except (OSError, ValueError, TimeoutError) as exc:
            raise ProviderError("无法核验模型服务地址") from exc
        if not addresses or any(not address.is_global for address in addresses):
            raise ProviderError("模型服务地址已指向私有网络，连接已阻止")
        address = str(addresses[0])
        authority = "[" + address + "]" if ":" in address else address
        if parsed.port:
            authority += ":" + str(parsed.port)
        request_headers["Host"] = parsed.netloc
        extensions["sni_hostname"] = host
        # Preserve parsed.query so Gemini ?alt=sse is never dropped when pinning IP.
        target_url = urlunsplit((parsed.scheme, authority, parsed.path, parsed.query, ""))
    kwargs = {"headers": request_headers, "extensions": extensions}
    if json_body is not None:
        kwargs["json"] = json_body
    async with client.stream(method, target_url, **kwargs) as response:
        if on_response is not None:
            on_response(response)
        yield response


class WindowsSecrets:
    """Only targets supplied by this module; never enumerate credential storage."""
    class Credential(ctypes.Structure):
        _fields_ = [("Flags", ctypes.c_ulong), ("Type", ctypes.c_ulong),
                    ("TargetName", ctypes.c_wchar_p), ("Comment", ctypes.c_wchar_p),
                    ("LastWritten", ctypes.c_byte * 8), ("CredentialBlobSize", ctypes.c_ulong),
                    ("CredentialBlob", ctypes.POINTER(ctypes.c_ubyte)), ("Persist", ctypes.c_ulong),
                    ("AttributeCount", ctypes.c_ulong), ("Attributes", ctypes.c_void_p),
                    ("TargetAlias", ctypes.c_wchar_p), ("UserName", ctypes.c_wchar_p)]

    def put(self, target, value):
        if os.name != "nt":
            raise ProviderError("当前系统没有Windows凭据管理器")
        raw = value.encode("utf-16-le")
        buffer = ctypes.create_string_buffer(raw)
        credential = self.Credential(0, 1, target, "界渡管家独立凭据", (ctypes.c_byte * 8)(),
            len(raw), ctypes.cast(buffer, ctypes.POINTER(ctypes.c_ubyte)), 2, 0, None, None, "界渡管家")
        if not ctypes.windll.advapi32.CredWriteW(ctypes.byref(credential), 0):
            raise ProviderError("无法保存管家凭据")

    def get(self, target):
        if os.name != "nt":
            return ""
        pointer = ctypes.POINTER(self.Credential)()
        if not ctypes.windll.advapi32.CredReadW(target, 1, 0, ctypes.byref(pointer)):
            return ""
        try:
            c = pointer.contents
            return ctypes.string_at(c.CredentialBlob, c.CredentialBlobSize).decode("utf-16-le")
        finally:
            ctypes.windll.advapi32.CredFree(pointer)

    def delete(self, target):
        if os.name == "nt":
            ctypes.windll.advapi32.CredDeleteW(target, 1, 0)


def endpoint(value, *, isolated=False, resolve_dns=True):
    """Require a clean public HTTPS endpoint; isolated tests may use loopback HTTP."""
    value = str(value).strip().rstrip("/")
    try:
        parsed = urlsplit(value)
        port = parsed.port
    except ValueError as exc:
        raise ProviderError("模型服务地址无效") from exc
    host = parsed.hostname or ""
    if (not host or parsed.username or parsed.password or parsed.query or parsed.fragment
            or "\\" in value or any(ord(c) < 33 for c in value)):
        raise ProviderError("模型服务地址无效")
    loopback = host in {"localhost", "127.0.0.1", "::1"}
    if parsed.scheme != "https" and not (isolated and loopback and parsed.scheme == "http"):
        raise ProviderError("外部模型服务必须使用HTTPS")
    if not (isolated and loopback) and resolve_dns:
        try:
            addresses = [ipaddress.ip_address(x[4][0]) for x in socket.getaddrinfo(host, port or 443, type=socket.SOCK_STREAM)]
        except (OSError, ValueError) as exc:
            raise ProviderError("无法核验模型服务地址") from exc
        if not addresses or any(not addr.is_global for addr in addresses):
            raise ProviderError("外部模型服务不能指向本机或私有网络")
    return value


class ButlerProviders:
    def __init__(self, context, *, secrets=None, isolated=False):
        self.path = context.state / "local-butler" / "providers.json"
        self.target_prefix = "Jiedu.Butler.Provider." + str(context.workspace_id) + "."
        self.secrets = secrets or WindowsSecrets()
        self.isolated = isolated
        self.lock = threading.RLock()
        self.on_change = []

    def _load(self):
        if not self.path.exists():
            return {"selected": "local", "revision": "initial", "external": None, "hermes_data_scopes": []}
        try:
            value = json.loads(self.path.read_text("utf-8"))
            if value["selected"] not in {"local", "external", "hermes"}:
                raise ValueError()
            external = value.get("external")
            if external:
                if not isinstance(external, dict) or set(external) - _EXTERNAL_LEGACY_KEYS:
                    raise ValueError()
                target = external.get("credential_target", "")
                if not isinstance(target, str) or not target.startswith(self.target_prefix) or len(target) != len(self.target_prefix) + 32:
                    raise ValueError()
            if value["selected"] == "external" and not external:
                raise ValueError()
            scopes = value.get("hermes_data_scopes", [])
            if not isinstance(scopes, list) or any(not isinstance(scope, str) for scope in scopes) or not set(scopes) <= {"formal", "evidence", "inbox", "selected_folders"}:
                raise ValueError()
            value["hermes_data_scopes"] = sorted(set(scopes))
            return value
        except (OSError, ValueError, KeyError, TypeError) as exc:
            raise ProviderError("管家模型配置损坏，请在设置中重新保存") from exc

    @staticmethod
    def _valid_profile(value):
        default = {"protocol": "openai_chat", "preset": None, "effort_param": None, "vision_declared": False}
        external = value.get("external")
        prof = value.get("external_profile")
        if not isinstance(external, dict) or not isinstance(prof, dict):
            return default
        if prof.get("v") != 1:
            return default
        expected = profile_binding(
            credential_target=str(external.get("credential_target") or ""),
            base_url=str(external.get("base_url") or ""),
            model=str(external.get("model") or ""),
            dialect=str(external.get("dialect") or ""),
        )
        if prof.get("binding") != expected:
            return default
        protocol = str(prof.get("protocol") or "openai_chat")
        if protocol not in VALID_PROTOCOLS:
            return default
        preset = prof.get("preset")
        if preset is not None and not isinstance(preset, str):
            preset = None
        effort_param = prof.get("effort_param")
        if effort_param not in {None, "reasoning_effort"}:
            effort_param = None
        vision_declared = bool(prof.get("vision_declared", False))
        return {
            "protocol": protocol,
            "preset": preset,
            "effort_param": effort_param,
            "vision_declared": vision_declared,
        }

    def status(self):
        with self.lock:
            value = self._load()
            external = value.get("external")
            public = {k: v for k, v in (external or {}).items() if k != "credential_target"}
            if external:
                prof = self._valid_profile(value)
                public["protocol"] = prof["protocol"]
                public["preset"] = prof["preset"]
                public["effort_param"] = prof["effort_param"]
                public["vision_declared"] = prof["vision_declared"]
                public = documented_capabilities(public)
                public["vision_supported"] = supports_images(public)
                public["vision_source"] = vision_source(public)
            public["credential_present"] = bool(external and self.secrets.get(external["credential_target"]))
            from .hermes_client import status as hermes_status
            hermes = hermes_status()
            if hermes.get("ready") and value.get("hermes_revision") and value["hermes_revision"] != hermes.get("revision"):
                hermes = {**hermes, "ready": False, "error": "Hermes 配置已变化，请重新选择以确认使用新配置"}
            return {
                "selected": value["selected"],
                "revision": value["revision"],
                "external": public,
                "hermes": {**hermes, "data_scopes": value["hermes_data_scopes"]},
            }

    def set_hermes_data_scopes(self, scopes):
        if not isinstance(scopes, list) or any(not isinstance(scope, str) for scope in scopes) or not set(scopes) <= {"formal", "evidence", "inbox", "selected_folders"}:
            raise ProviderError("不支持的 Hermes 外发资料范围")
        with self.lock:
            old = self._load()
            if old["selected"] != "hermes":
                raise ProviderError("请先选择 Hermes")
            self._save({**old, "hermes_data_scopes": sorted(set(scopes)), "revision": uuid.uuid4().hex})
            public = self.status()
        for callback in self.on_change:
            callback()
        return public

    def select_hermes(self):
        from .hermes_client import status as hermes_status
        hermes = hermes_status()
        if not hermes["ready"]:
            raise ProviderError(hermes["error"])
        with self.lock:
            self._save({**self._load(), "selected": "hermes", "hermes_revision": hermes["revision"], "revision": uuid.uuid4().hex})
            public = self.status()
        for callback in self.on_change:
            callback()
        return public

    def _save(self, value):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        temporary = self.path.with_name("." + uuid.uuid4().hex + ".tmp")
        try:
            with temporary.open("w", encoding="utf-8", newline="\n") as handle:
                json.dump(value, handle, ensure_ascii=False, indent=2)
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(temporary, self.path)
        finally:
            temporary.unlink(missing_ok=True)

    def configure(
        self,
        *,
        selected,
        base_url="",
        model="",
        dialect="generic",
        api_key=None,
        context_tokens=8192,
        max_output_tokens=None,
        output_capacity_source=None,
        thinking_mode=None,
        tools=False,
        thinking=False,
        native_search=_UNSET,
        data_scopes=(),
        protocol=_UNSET,
        preset=_UNSET,
        effort_param=_UNSET,
        vision_declared=_UNSET,
    ):
        if selected not in {"local", "external"}:
            raise ProviderError("请选择本机或外部模型")
        if dialect not in {"generic", "deepseek", "qwen_template", "dashscope"}:
            raise ProviderError("不支持的模型协议")
        if type(tools) is not bool or type(thinking) is not bool:
            raise ProviderError("能力开关必须是布尔值")
        if native_search is not _UNSET and type(native_search) is not bool:
            raise ProviderError("搜索开关必须是布尔值")
        if protocol is not _UNSET and (not isinstance(protocol, str) or protocol not in VALID_PROTOCOLS):
            raise ProviderError("不支持的模型协议")
        if preset is not _UNSET and preset is not None and preset != "":
            if not isinstance(preset, str) or preset_by_id(preset) is None:
                raise ProviderError("不支持的服务商预设")
        if effort_param is not _UNSET and effort_param not in {None, "reasoning_effort"}:
            raise ProviderError("思考强度参数声明无效")
        if vision_declared is not _UNSET and type(vision_declared) is not bool:
            raise ProviderError("看图能力声明必须是布尔值")

        scopes = sorted(set(data_scopes))
        if not set(scopes) <= {"formal", "evidence", "inbox", "selected_folders"}:
            raise ProviderError("不支持的外发资料范围")
        if type(context_tokens) is not int or not 1024 <= context_tokens <= 8388608:
            raise ProviderError("模型上下文容量须在1024至8388608词元之间")
        if output_capacity_source not in {None, "service_metadata"}:
            raise ProviderError("模型输出能力来源无效")
        thinking_mode = thinking_mode or ("switchable" if thinking else "unverified")
        if thinking_mode not in {"switchable", "required", "unsupported", "unverified"}:
            raise ProviderError("思考能力类型无效")
        if thinking_mode == "required":
            thinking = True
        if thinking_mode == "unsupported":
            thinking = False
        if api_key is not None and (not isinstance(api_key, str) or not api_key.strip() or
                len(api_key) > 4096 or any(ord(c) < 33 for c in api_key)):
            raise ProviderError("密钥格式无效")

        with self.lock:
            old = self._load()
            revision = uuid.uuid4().hex
            external = old.get("external")
            prev_profile = self._valid_profile(old)
            new_profile = old.get("external_profile")
            fresh_target = None
            try:
                if selected == "external":
                    if protocol is _UNSET:
                        prev_url = (external or {}).get("base_url") or ""
                        prev_dialect = (external or {}).get("dialect")
                        cand_prev_url = normalize_base_url(base_url, prev_profile["protocol"])
                        if external and cand_prev_url == prev_url and dialect == prev_dialect:
                            eff_protocol = prev_profile["protocol"]
                        else:
                            eff_protocol = "openai_chat"
                    else:
                        eff_protocol = protocol
                    # Non-chat protocols persist dialect='generic' so 1.2.28 downgrade stays safe.
                    eff_dialect = dialect if eff_protocol == "openai_chat" else "generic"
                    normalized_raw_url = normalize_base_url(base_url, eff_protocol)
                    url = endpoint(normalized_raw_url, isolated=self.isolated)
                    clean_model = model.strip() if isinstance(model, str) else ""
                    if not clean_model or len(clean_model) > 200:
                        raise ProviderError("请填写供应商当前模型标识")
                    if eff_protocol == "gemini_generate_content":
                        try:
                            clean_model = validate_gemini_model(clean_model)
                        except ProtocolError as exc:
                            raise ProviderError(str(exc)) from exc
                    if external and external.get("base_url") != url and api_key is None:
                        raise ProviderError("模型端点已变更，请为新端点重新填写密钥")

                    same_model = bool(
                        external
                        and external.get("base_url") == url
                        and external.get("model") == clean_model
                        and external.get("dialect") == eff_dialect
                        and prev_profile["protocol"] == eff_protocol
                    )

                    if native_search is _UNSET:
                        eff_native_search = bool(external.get("native_search")) if (same_model and eff_dialect == "dashscope" and eff_protocol == "openai_chat") else False
                    else:
                        if native_search and (eff_dialect != "dashscope" or eff_protocol != "openai_chat"):
                            raise ProviderError("当前接入方式未提供服务商自带搜索")
                        eff_native_search = native_search

                    if preset is _UNSET:
                        eff_preset = prev_profile["preset"] if same_model else None
                    else:
                        eff_preset = preset or None

                    if effort_param is _UNSET:
                        eff_effort_param = prev_profile["effort_param"] if same_model else None
                    else:
                        eff_effort_param = effort_param

                    if vision_declared is _UNSET:
                        eff_vision_declared = prev_profile["vision_declared"] if same_model else False
                    else:
                        eff_vision_declared = vision_declared

                    capability_probe_cfg = {
                        "base_url": url,
                        "model": clean_model,
                        "dialect": eff_dialect,
                        "protocol": eff_protocol,
                        "preset": eff_preset,
                        "effort_param": eff_effort_param,
                        "vision_declared": eff_vision_declared,
                        "max_output_tokens": max_output_tokens if output_capacity_source == "service_metadata" else external.get("max_output_tokens") if same_model else None,
                        "output_capacity_source": output_capacity_source or (external.get("output_capacity_source") if same_model else None),
                    }
                    capability_config = documented_capabilities(capability_probe_cfg)
                    capability = model_output_capacity(capability_config)
                    target = (external or {}).get("credential_target")
                    if api_key is not None:
                        target = fresh_target = self.target_prefix + revision
                        self.secrets.put(target, api_key)
                    if not target or not self.secrets.get(target):
                        raise ProviderError("请单独配置管家模型密钥")

                    # Derive persisted thinking/thinking_mode safely without adding keys to `external`.
                    doc_external = documented_capabilities({
                        "base_url": url,
                        "model": clean_model,
                        "dialect": eff_dialect,
                        "protocol": eff_protocol,
                        "preset": eff_preset,
                        "effort_param": eff_effort_param,
                        "vision_declared": eff_vision_declared,
                        "thinking_mode": thinking_mode,
                        "thinking": thinking,
                        "max_output_tokens": capability,
                        "output_capacity_source": capability_config["output_capacity_source"],
                    })
                    external = {
                        "base_url": url,
                        "model": clean_model,
                        "dialect": eff_dialect,
                        "context_tokens": context_tokens,
                        "max_output_tokens": doc_external["max_output_tokens"],
                        "output_capacity_source": doc_external["output_capacity_source"],
                        "thinking_mode": doc_external["thinking_mode"],
                        "tools": tools,
                        "thinking": doc_external["thinking"],
                        "native_search": eff_native_search,
                        "data_scopes": scopes,
                        "credential_target": target,
                        "probe": {"state": "untested"},
                    }
                    new_profile = {
                        "v": 1,
                        "binding": profile_binding(
                            credential_target=target,
                            base_url=url,
                            model=clean_model,
                            dialect=eff_dialect,
                        ),
                        "protocol": eff_protocol,
                        "preset": eff_preset,
                        "effort_param": eff_effort_param,
                        "vision_declared": eff_vision_declared,
                    }
                else:
                    if native_search is True:
                        raise ProviderError("当前接入方式未提供服务商自带搜索")
                saved_doc = {**old, "selected": selected, "revision": revision, "external": external}
                if new_profile is not None:
                    saved_doc["external_profile"] = new_profile
                self._save(saved_doc)
            except Exception:
                if fresh_target:
                    self.secrets.delete(fresh_target)
                raise
            if fresh_target and old.get("external") and old["external"]["credential_target"] != fresh_target:
                self.secrets.delete(old["external"]["credential_target"])
            public = self.status()
        for callback in self.on_change:
            callback()
        return public

    def select_existing_external(self):
        with self.lock:
            old = self._load()
            external = old.get("external")
            if not external or not self.secrets.get(external["credential_target"]):
                raise ProviderError("请先添加并保存外部服务")
            self._save({**old, "selected": "external", "revision": uuid.uuid4().hex})
            public = self.status()
        for callback in self.on_change:
            callback()
        return public

    def set_native_search(self, enabled):
        if type(enabled) is not bool:
            raise ProviderError("搜索开关无效")
        with self.lock:
            old = self._load()
            external = old.get("external")
            prof = self._valid_profile(old)
            if (old["selected"] != "external" or not external or external.get("dialect") != "dashscope"
                    or prof["protocol"] != "openai_chat" or not self.secrets.get(external["credential_target"])):
                raise ProviderError("当前已保存的接入方式未提供服务商自带搜索")
            self._save({**old, "external": {**external, "native_search": enabled}, "revision": uuid.uuid4().hex})
            public = self.status()
        for callback in self.on_change:
            callback()
        return public

    def clear_external(self):
        with self.lock:
            old = self._load()
            cleaned = {**old, "selected": "local", "revision": uuid.uuid4().hex, "external": None}
            cleaned.pop("external_profile", None)
            self._save(cleaned)
            if old.get("external"):
                self.secrets.delete(old["external"]["credential_target"])
            public = self.status()
        for callback in self.on_change:
            callback()
        return public

    def snapshot(self):
        value = self.status()
        if value["selected"] == "hermes" and not value["hermes"]["ready"]:
            raise ProviderError(value["hermes"].get("error", "Hermes 未就绪"))
        if value["selected"] == "external" and not value["external"]["credential_present"]:
            raise ProviderError("管家外部模型凭据不可用")
        return value

    def connection(self, snapshot):
        with self.lock:
            current = self._load()
            if snapshot["revision"] != current["revision"] or current["selected"] != "external":
                raise ProviderError("模型配置已变更或撤销，请重新发起请求")
            external = current["external"]
            endpoint(external["base_url"], isolated=self.isolated, resolve_dns=False)
            key = self.secrets.get(external["credential_target"])
            if not key:
                raise ProviderError("管家模型凭据不可用")
            prof = self._valid_profile(current)
            try:
                adapter = adapter_for(prof["protocol"])
                url = adapter.stream_url(external["base_url"], external["model"])
            except ProtocolError as exc:
                raise ProviderError(str(exc)) from exc
            return url, key

    def list_models(self, *, base_url, api_key=None, protocol="openai_chat"):
        if not isinstance(protocol, str) or protocol not in VALID_PROTOCOLS:
            raise ProviderError("不支持的模型协议")
        adapter = adapter_for(protocol)
        base = endpoint(normalize_base_url(base_url, protocol), isolated=self.isolated, resolve_dns=False)
        if api_key is not None and (not isinstance(api_key, str) or not api_key.strip() or len(api_key) > 4096 or any(ord(c) < 33 for c in api_key)):
            raise ProviderError("模型密钥格式无效")
        with self.lock:
            external = self._load().get("external") or {}
            key = api_key or (self.secrets.get(external["credential_target"]) if external.get("base_url") == base else "")
        if not key:
            raise ProviderError("请先填写该服务的密钥，再读取模型列表")

        async def fetch():
            url = adapter.models_url(base)
            headers = adapter.headers(key)
            async with httpx.AsyncClient(timeout=httpx.Timeout(15, connect=5), follow_redirects=False, trust_env=False) as client:
                async with _open_stream(client, "GET", url, headers=headers, isolated=self.isolated) as response:
                    if response.status_code in {404, 405}:
                        raise ProviderError("该服务不提供模型列表，请使用“自定义型号”填写服务商给出的名称", status_code=response.status_code)
                    if response.status_code in {401, 403}:
                        raise ProviderError("密钥未通过验证，请核对密钥和服务区域", status_code=response.status_code)
                    if response.status_code != 200:
                        err_body = bytearray()
                        async for chunk in response.aiter_bytes():
                            err_body.extend(chunk)
                            if len(err_body) >= MAX_ERROR_BODY_BYTES:
                                break
                        err = adapter.classify_error(response.status_code, bytes(err_body))
                        raise ProviderError(
                            f"读取模型列表返回HTTP {response.status_code}，可稍后重试或自定义型号",
                            status_code=response.status_code,
                            code=err.code,
                            hint=err.hint,
                        )
                    body = bytearray()
                    async for chunk in response.aiter_bytes():
                        if len(body) + len(chunk) > 256 * 1024:
                            raise ProviderError("模型列表过大，请使用自定义型号")
                        body.extend(chunk)
            try:
                return adapter.parse_models(bytes(body))
            except ProtocolError as exc:
                raise ProviderError(str(exc), code=exc.code, hint=exc.hint) from None

        try:
            return asyncio.run(asyncio.wait_for(fetch(), 20))
        except ProviderError:
            raise
        except (httpx.HTTPError, OSError, TimeoutError):
            raise ProviderError("模型列表连接未完成，请核对网络、服务地址或区域；密钥未保存") from None

    def probe(self, *, check_tools=False, check_thinking=False):
        """Owner-triggered test sends fixed public text and a no-op schema only."""
        snapshot = self.snapshot()
        if snapshot["selected"] != "external":
            raise ProviderError("请先配置并选择外部模型")
        eff_cap = documented_capabilities(snapshot["external"]).get("effort") or effort_capability(snapshot["external"])
        can_disable = bool(eff_cap.get("can_disable", True))
        need_thinking_budget = check_thinking or not can_disable
        snapshot["external"]["tools"] = check_tools
        snapshot["external"]["thinking"] = True if need_thinking_budget else False
        snapshot["external"]["native_search"] = False
        transport = CompatibleTransport(self, snapshot, cancel=threading.Event())
        schema = [{"type": "function", "function": {"name": "probe_echo", "description": "返回固定问候，无任何业务操作",
                  "parameters": {"type": "object", "properties": {}, "additionalProperties": False}}}]
        messages = [{"role": "user", "content": "你好。这是公开的连接测试，请简短回复你好。" +
                     ("请先调用probe_echo，然后简短回复。" if check_tools else "")}]
        outcome = {"state": "failed", "chat": False, "tools": "not_tested", "thinking": "not_tested"}
        probe_max = 2048 if need_thinking_budget else 256
        probe_effort = "low" if need_thinking_budget else "off"
        try:
            answer, finish = transport._complete_once(
                messages,
                max_tokens=probe_max,
                thinking=need_thinking_budget,
                effort=probe_effort,
                tools=schema if check_tools else None,
                keep_opaque=bool(check_tools),
            )
            try:
                outcome["chat"] = bool(answer.get("content") or answer.get("tool_calls"))
                if check_thinking:
                    outcome["thinking"] = "observed" if answer.get("reasoning_content") else "not_observed"
                if check_tools:
                    calls = answer.get("tool_calls", [])
                    if len(calls) != 1 or calls[0]["function"]["name"] != "probe_echo" or json.loads(calls[0]["function"]["arguments"]) != {}:
                        outcome["tools"] = "not_observed"
                    else:
                        messages.extend([answer, {"role": "tool", "tool_call_id": calls[0]["id"], "content": '{"greeting":"你好"}'}])
                        final, _ = transport._complete_once(
                            messages,
                            max_tokens=probe_max,
                            thinking=need_thinking_budget,
                            effort=probe_effort,
                            tools=schema,
                            keep_opaque=False,
                        )
                        outcome["tools"] = "observed" if final.get("content") and not final.get("tool_calls") else "incomplete"
            finally:
                answer.pop("_opaque", None)
            outcome["state"] = "completed"
        except ProviderError as exc:
            outcome["error"] = "探测未完成；请核对端点、模型和供应商协议。没有发送工作区资料。"
            if exc.code:
                outcome["code"] = exc.code
            if exc.hint:
                outcome["hint"] = exc.hint
        except ValueError:
            outcome["error"] = "探测未完成；请核对端点、模型和供应商协议。没有发送工作区资料。"
        finally:
            transport.close()
        with self.lock:
            current = self._load()
            if current["revision"] != snapshot["revision"]:
                raise ProviderError("探测期间模型配置已变更，结果未保存")
            current["external"]["probe"] = outcome
            self._save(current)
        return outcome


class CompatibleTransport:
    """One cancellable HTTP stream and bounded, lossless assistant tool replay."""
    def __init__(self, providers, snapshot, *, cancel, emit=lambda channel, text: None, before_send=lambda messages: None):
        self.providers = providers
        self.snapshot = snapshot
        self.cancel = cancel
        self.emit = emit
        self.lock = threading.Lock()
        self.response = None
        self.client = None
        self.before_send = before_send
        self.loop = None
        self.task = None
        self.last_budget = None
        self.last_effort = None

    def close(self):
        with self.lock:
            if self.loop and self.task:
                try:
                    self.loop.call_soon_threadsafe(self.task.cancel)
                except RuntimeError:
                    pass  # Completion already closed its loop.
                return
            if self.response:
                self.response.close()
            if self.client:
                self.client.close()

    def complete(self, messages, *, max_tokens=None, thinking=False, effort=None, tools=None):
        result, finish = self._complete_once(
            messages, max_tokens=max_tokens, thinking=thinking, effort=effort, tools=tools, keep_opaque=False
        )
        return result, finish

    def _complete_once(
        self,
        messages,
        *,
        max_tokens=None,
        thinking=False,
        effort=None,
        tools=None,
        keep_opaque=False,
        allow_retry=True,
        force_strip_thinking=False,
    ):
        config = documented_capabilities(self.snapshot["external"])
        protocol = str(config.get("protocol") or "openai_chat")
        try:
            adapter = adapter_for(protocol)
        except ProtocolError as exc:
            raise ProviderError(str(exc)) from exc
        if tools and not config["tools"]:
            raise ProviderError("该模型尚未声明工具调用能力，请先探测并配置")

        norm_thinking, norm_effort = normalize_effort(thinking, effort)
        mode = config.get("thinking_mode")
        eff_cap = config.get("effort") or effort_capability(config)
        if mode == "required":
            if norm_effort == "off":
                norm_effort = "low" if eff_cap.get("control") == "levels" else "auto"
            norm_thinking = True
        if mode == "unsupported" and norm_thinking:
            raise ProviderError("该模型不支持思考")
        if norm_thinking and not config.get("thinking") and eff_cap.get("control") == "none":
            raise ProviderError("该模型尚未声明思考能力")
        if self.cancel.is_set():
            raise ProviderError("请求已取消")

        count = self.before_send(messages)
        has_images = any(
            isinstance(message.get("content"), list) and any(part.get("type") == "image_url" for part in message["content"])
            for message in messages
        )
        if has_images and not supports_images(config):
            raise ProviderError("当前接入未支持图片，未发送；不会自动改用OCR")

        request_bytes = message_input_estimate(messages)
        if tools:
            request_bytes += len(json.dumps(tools, ensure_ascii=False).encode("utf-8"))
        input_tokens = count if type(count) is int else request_bytes
        if (max_tokens is not None and (type(max_tokens) is not int or max_tokens < 1)) or input_tokens >= config["context_tokens"]:
            raise ProviderError("本轮请求和工具记录超出已配置的模型上下文额度")

        capacity = model_output_capacity(config)
        managed = capacity is None and max_tokens is None and config["dialect"] != "llama_cpp"
        resolved_max_tokens = (
            None
            if managed
            else min(
                [config["context_tokens"] - input_tokens]
                + ([capacity] if capacity is not None else [])
                + ([max_tokens] if max_tokens is not None else [])
            )
        )
        self.last_budget = {
            "input_tokens": input_tokens,
            "context_tokens": config["context_tokens"],
            "max_output_tokens": resolved_max_tokens,
            "output_limit_source": "service_default" if managed else "model_capacity" if capacity is not None else "runtime_context",
            "count_kind": "local_tokenizer" if type(count) is int else "conservative_utf8_bytes_plus_1024_per_image" if has_images else "conservative_utf8_byte_estimate",
        }
        conn_url, key = self.providers.connection(self.snapshot)

        def build_encoded(*, strip_thinking: bool = False):
            try:
                enc = adapter.encode(
                    config=config,
                    messages=messages,
                    max_tokens=resolved_max_tokens,
                    effort=norm_effort,
                    tools=tools,
                    api_key=key,
                    base_url=config.get("base_url", ""),
                    strip_thinking=strip_thinking,
                    context_tokens=config["context_tokens"],
                    input_tokens=input_tokens,
                )
            except ProtocolError as exc:
                raise ProviderError(str(exc), status_code=exc.status_code, code=exc.code, hint=exc.hint) from exc
            # Respect provider connection() URL (critical for isolated mock / RuntimeConnection endpoints).
            enc.url = conn_url
            if len(json.dumps(enc.payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")) > MAX_REQUEST_BODY_BYTES:
                raise ProviderError("请求正文超过48MiB，未发送，请减少图片或文字")
            return enc

        encoded = build_encoded(strip_thinking=force_strip_thinking)
        self.last_effort = {
            "effort": encoded.effective_effort,
            "effort_sent": encoded.effort_sent,
            "effort_note": encoded.effort_note,
            "stripped": bool(force_strip_thinking),
        }

        def execute_attempt(attempt_encoded, emitted_flag):
            state = StreamState(protocol=protocol)

            async def request():
                with self.lock:
                    self.loop = asyncio.get_running_loop()
                    self.task = asyncio.current_task()
                    if self.cancel.is_set():
                        raise asyncio.CancelledError()
                timeout_cfg = httpx.Timeout(
                    STREAM_TOTAL_TIMEOUT_SECONDS,
                    connect=15.0,
                    read=STREAM_IDLE_TIMEOUT_SECONDS,
                )
                async with httpx.AsyncClient(timeout=timeout_cfg, follow_redirects=False, trust_env=False) as client:
                    with self.lock:
                        self.client = client

                    def _bind_response(resp):
                        with self.lock:
                            self.response = resp

                    async with _open_stream(
                        client,
                        "POST",
                        attempt_encoded.url,
                        headers=attempt_encoded.headers,
                        isolated=bool(getattr(self.providers, "isolated", False)),
                        json_body=attempt_encoded.payload,
                        on_response=_bind_response,
                    ) as response:
                        if not 200 <= response.status_code < 300:
                            err_buf = bytearray()
                            async for chunk in response.aiter_bytes():
                                err_buf.extend(chunk)
                                if len(err_buf) >= MAX_ERROR_BODY_BYTES:
                                    break
                            raise adapter.classify_error(response.status_code, bytes(err_buf))
                        if "text/event-stream" not in response.headers.get("content-type", ""):
                            raise ProviderError("模型未返回兼容的流式响应")
                        decoder = SSEFrameDecoder()
                        total = 0
                        async for chunk in response.aiter_bytes():
                            if self.cancel.is_set():
                                raise ProviderError("请求已取消")
                            total += len(chunk)
                            if total > MAX_STREAM_RESPONSE_BYTES:
                                raise ProviderError("模型响应超出安全额度")
                            for event_name, data in decoder.feed(chunk):
                                deltas = adapter.decode(state, event_name, data)
                                if state.tool_calls or state.content or state.reasoning:
                                    emitted_flag[0] = True
                                for delta in deltas:
                                    emitted_flag[0] = True
                                    self.emit(delta.channel, delta.text)
                                if state.saw_done:
                                    break
                            if state.saw_done:
                                break
                        if not state.saw_done:
                            for event_name, data in decoder.finish():
                                deltas = adapter.decode(state, event_name, data)
                                if state.tool_calls or state.content or state.reasoning:
                                    emitted_flag[0] = True
                                for delta in deltas:
                                    emitted_flag[0] = True
                                    self.emit(delta.channel, delta.text)
                                if state.saw_done:
                                    break
                        return adapter.finalize_state(state, config=config, tools=tools)

            try:
                async def bounded_request():
                    return await asyncio.wait_for(request(), timeout=STREAM_TOTAL_TIMEOUT_SECONDS)

                return asyncio.run(bounded_request())
            except asyncio.CancelledError as exc:
                raise InterruptedError("请求已取消或模型配置已撤销") from exc
            except TimeoutError as exc:
                raise ProviderError("模型本轮请求超时，已停止连接，可调整请求后重试") from exc
            except (httpx.HTTPError, OSError) as exc:
                raise ProviderError("模型连接中断或超时，请检查服务后重试") from exc
            finally:
                with self.lock:
                    self.response = None
                    self.client = None
                    self.loop = None
                    self.task = None

        attempt_emitted = [False]
        try:
            result, finish = execute_attempt(encoded, attempt_emitted)
        except ProtocolError as exc:
            # Strict 400/422 thinking-parameter rejection retry once:
            # only when no output was emitted and thinking params were actually sent.
            if (
                allow_retry
                and not force_strip_thinking
                and not attempt_emitted[0]
                and exc.status_code in {400, 422}
                and exc.is_thinking_param_error
                and encoded.effort_sent is not None
            ):
                if self.cancel.is_set():
                    raise InterruptedError("请求已取消") from exc
                # Re-run before_send authorization check before retrying (Boundary 2).
                self.before_send(messages)
                if self.cancel.is_set():
                    raise InterruptedError("请求已取消") from exc
                retry_encoded = build_encoded(strip_thinking=True)
                self.last_effort = {
                    "effort": retry_encoded.effective_effort,
                    "effort_sent": None,
                    "effort_note": retry_encoded.effort_note,
                    "stripped": True,
                }
                retry_emitted = [False]
                try:
                    result, finish = execute_attempt(retry_encoded, retry_emitted)
                except ProtocolError as retry_exc:
                    raise ProviderError(
                        str(retry_exc),
                        status_code=retry_exc.status_code,
                        code=retry_exc.code,
                        hint=retry_exc.hint,
                    ) from None
            else:
                raise ProviderError(str(exc), status_code=exc.status_code, code=exc.code, hint=exc.hint) from None

        if not keep_opaque:
            result.pop("_opaque", None)
        return result, finish

    def run(self, messages, *, dispatch, tools, max_tokens=None, thinking=False, effort=None, rounds=8, receipt=lambda item: None):
        messages = [dict(message) for message in messages]
        search_sources = []
        stripped = False
        for round_index in range(rounds):
            assistant, finish = self._complete_once(
                messages,
                max_tokens=max_tokens,
                thinking=thinking,
                effort=effort,
                tools=tools,
                keep_opaque=True,
                allow_retry=(round_index == 0),
                force_strip_thinking=stripped,
            )
            if self.last_effort and self.last_effort.get("stripped"):
                stripped = True
            search_sources.extend(assistant.pop("provider_search_sources", [])[: 16 - len(search_sources)])
            messages.append(assistant)
            if not assistant.get("tool_calls"):
                result = {k: v for k, v in assistant.items() if k != "_opaque"}
                if search_sources:
                    result["provider_search_sources"] = search_sources
                clean_history = [{k: v for k, v in m.items() if k != "_opaque"} for m in messages]
                return result, finish, clean_history
            if finish != "tool_calls":
                raise ProviderError("模型工具回合未完整结束，未执行任何工具")
            for call in assistant["tool_calls"]:
                if self.cancel.is_set():
                    raise ProviderError("请求已取消")
                # dispatch owns schema validation and authorization; model arguments grant nothing.
                output = dispatch(call["function"]["name"], call["function"]["arguments"])
                text = json.dumps(output, ensure_ascii=False, separators=(",", ":"))
                if len(text.encode()) > 128 * 1024:
                    raise ProviderError("工具结果超出本轮额度")
                item = {"role": "tool", "tool_call_id": call["id"], "content": text}
                messages.append(item)
                receipt({"round": round_index, "tool": call["function"]["name"], "result": output})
            if message_input_estimate(messages) > 3 * 1024 * 1024:
                raise ProviderError("工具回合上下文超出本轮额度")
        raise ProviderError("已达到工具回合上限，请检查活动记录后继续")


class RuntimeConnection:
    """Owned local llama.cpp endpoint through the same tool-round transport."""
    isolated = True

    def __init__(self, runtime, context_tokens):
        self.runtime = runtime
        self.snapshot = {
            "selected": "local",
            "external": {
                "model": "jiedu-local-butler",
                "dialect": "llama_cpp",
                "protocol": "openai_chat",
                "context_tokens": context_tokens,
                "max_output_tokens": runtime.config().get("output_capacity"),
                "tools": True,
                "thinking": True,
            },
        }

    def connection(self, snapshot):
        if self.runtime.status().get("state") != "ready":
            raise ProviderError("本机模型尚未就绪")
        authorization = self.runtime.headers().get("Authorization", "")
        if not authorization.startswith("Bearer "):
            raise ProviderError("本机模型私有凭据不可用")
        return self.runtime.endpoint() + "/v1/chat/completions", authorization[7:]
