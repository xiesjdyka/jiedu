"""Pure-function wire protocol adapters, preset capability catalog, and effort resolver.

This module performs NO network I/O and freezes NO workspace/local paths at import time.
"""
from __future__ import annotations

import copy
import hashlib
import json
import re
from dataclasses import dataclass, field
from functools import lru_cache
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

PROTOCOLS = (
    "openai_chat",
    "openai_responses",
    "anthropic_messages",
    "gemini_generate_content",
)
VALID_PROTOCOLS = frozenset(PROTOCOLS)
EFFORT_LEVELS = ("low", "medium", "high")
VALID_EFFORTS = frozenset({"auto", "off", "low", "medium", "high"})
BUDGET_BY_EFFORT = {"low": 1024, "medium": 8192, "high": 24576, "auto": 8192}
LEGACY_CHAT_DIALECTS = frozenset({"generic", "deepseek", "qwen_template", "dashscope", "llama_cpp"})
ANTHROPIC_VERSION = "2023-06-01"
MAX_ERROR_BODY_BYTES = 8 * 1024

_SAFE_TOKEN_RE = re.compile(r"^[A-Za-z0-9_.-]{1,64}$")
_SECRET_LIKE_TOKEN_RE = re.compile(
    r"(?:^(?:sk[-_]|pk[-_]|rk[-_]|ak[-_]|aiza|akia|eyj|bearer|gh[pousr]_|glpat-|xox[bpas]-|ya29\.)|secret)",
    re.IGNORECASE,
)
_GEMINI_MODEL_RE = re.compile(r"^[A-Za-z0-9._-]{1,200}$")
_DATA_IMAGE_RE = re.compile(r"^data:(image/(?:png|jpeg|gif|webp));base64,([A-Za-z0-9+/=\r\n]+)$")
_GEMINI_ALLOWED_SCHEMA_KEYS = frozenset({"type", "properties", "required", "enum", "description", "items"})

_THINKING_PARAM_NAMES = frozenset({
    "thinking", "reasoning", "reasoning_effort", "reasoning.effort", "thinking_budget",
    "thinking_config", "thinkingconfig", "thinkinglevel", "thinkingbudget",
    "output_config", "effort", "enable_thinking", "chat_template_kwargs",
    "reasoning_format", "temperature", "top_p",
})
_NON_THINKING_ERROR_HINTS = (
    "model_not_found", "not_found", "invalid_api_key", "authentication",
    "unauthorized", "permission", "rate_limit", "quota", "insufficient",
    "context_length", "maximum context", "too many tokens", "billing",
)
_THINKING_ERROR_KEYWORDS = (
    "thinking", "reasoning", "reasoning_effort", "reasoning.effort", "thinking_budget",
    "thinkingbudget", "thinkinglevel", "thinkingconfig", "thinking_config",
    "output_config", "enable_thinking", "chat_template_kwargs", "includethoughts",
)


def _is_safe_error_token(value: str) -> bool:
    return bool(_SAFE_TOKEN_RE.fullmatch(value)) and not bool(_SECRET_LIKE_TOKEN_RE.search(value))


class ProtocolError(ValueError):
    """Sanitized protocol / upstream error carrying safe metadata only."""

    def __init__(
        self,
        message: str,
        *,
        status_code: int | None = None,
        code: str | None = None,
        hint: str | None = None,
        is_thinking_param_error: bool = False,
    ):
        super().__init__(message)
        self.status_code = status_code
        self.code = code
        self.hint = hint
        self.is_thinking_param_error = bool(is_thinking_param_error)


@dataclass
class EncodedRequest:
    url: str
    headers: dict[str, str]
    payload: dict[str, Any]
    effective_effort: str
    effort_sent: Any = None
    effort_note: str | None = None


@dataclass
class StreamDelta:
    channel: str  # "answer" | "reasoning"
    text: str


@dataclass
class StreamState:
    protocol: str
    content: str = ""
    reasoning: str = ""
    tool_calls: dict[int, dict[str, Any]] = field(default_factory=dict)
    tool_call_index_by_id: dict[str, int] = field(default_factory=dict)
    opaque: dict[str, Any] = field(default_factory=dict)
    provider_search_sources: list[Any] = field(default_factory=list)
    finish_reason: str | None = None
    saw_done: bool = False
    refusal_seen: bool = False
    _anthropic_blocks: dict[int, dict[str, Any]] = field(default_factory=dict)
    _responses_item_index: dict[str, int] = field(default_factory=dict)


@lru_cache(maxsize=1)
def _presets_catalog() -> dict[str, Any]:
    asset = Path(__file__).with_name("butler_provider_presets.json")
    return json.loads(asset.read_text("utf-8"))


def provider_presets() -> list[dict[str, Any]]:
    return copy.deepcopy(_presets_catalog()["presets"])


def preset_by_id(preset_id: str | None) -> dict[str, Any] | None:
    if not isinstance(preset_id, str) or not preset_id:
        return None
    for item in _presets_catalog()["presets"]:
        if item["id"] == preset_id:
            return copy.deepcopy(item)
    return None


def profile_binding(*, credential_target: str, base_url: str, model: str, dialect: str) -> str:
    raw = f"{credential_target}|{base_url}|{model}|{dialect}".encode("utf-8")
    return hashlib.sha256(raw).hexdigest()


def normalize_effort(thinking: bool = False, thinking_effort: str | None = None) -> tuple[bool, str]:
    """Normalize legacy boolean `thinking` and new `thinking_effort` keeping both in sync."""
    if thinking_effort is not None:
        if not isinstance(thinking_effort, str) or thinking_effort not in VALID_EFFORTS:
            raise ValueError("思考强度仅支持 auto、off、low、medium、high")
        return (thinking_effort != "off"), thinking_effort
    if type(thinking) is not bool:
        raise ValueError("思考选项必须是开启或关闭")
    return thinking, ("auto" if thinking else "off")


def normalize_base_url(base_url: str, protocol: str = "openai_chat") -> str:
    """Strip mistakenly pasted endpoint suffixes without mutating host or port."""
    value = str(base_url or "").strip().rstrip("/")
    if not value:
        return ""
    parsed = urlsplit(value)
    path = parsed.path.rstrip("/")
    low = path.casefold()
    if protocol == "openai_chat":
        for suffix in ("/chat/completions", "/messages", "/responses"):
            if low.endswith(suffix):
                path = path[: len(path) - len(suffix)]
                break
    elif protocol == "openai_responses":
        for suffix in ("/responses", "/chat/completions"):
            if low.endswith(suffix):
                path = path[: len(path) - len(suffix)]
                break
    elif protocol == "anthropic_messages":
        for suffix in ("/v1/messages", "/messages", "/chat/completions"):
            if low.endswith(suffix):
                path = path[: len(path) - len(suffix)]
                low = path.casefold()
                break
        if low.endswith("/v1"):
            path = path[: len(path) - 3]
    elif protocol == "gemini_generate_content":
        for suffix in ("/v1beta", "/v1", "/chat/completions", "/messages", "/responses"):
            if low.endswith(suffix):
                path = path[: len(path) - len(suffix)]
                break
    from urllib.parse import urlunsplit
    return urlunsplit((parsed.scheme, parsed.netloc, path.rstrip("/"), parsed.query, parsed.fragment)).rstrip("/")


def validate_gemini_model(model: str) -> str:
    value = str(model or "").strip()
    if value.startswith("models/"):
        value = value[7:]
    if not _GEMINI_MODEL_RE.fullmatch(value) or ".." in value:
        raise ProtocolError("Gemini 模型标识包含无效字符，仅允许字母、数字及 ._-")
    return value


def _is_official_host(base_url: str, hosts: list[str], allowed_paths: list[str] | None = None) -> bool:
    parsed = urlsplit(str(base_url or ""))
    if parsed.scheme != "https" or parsed.port not in {None, 443}:
        return False
    if parsed.username or parsed.password or parsed.query or parsed.fragment:
        return False
    if (parsed.hostname or "").casefold() not in {h.casefold() for h in hosts}:
        return False
    if allowed_paths is not None:
        return parsed.path.rstrip("/") in set(allowed_paths)
    return True


def match_model_capability(config: dict[str, Any]) -> dict[str, Any] | None:
    """Match a provider config against the static official capability table."""
    if not isinstance(config, dict):
        return None
    protocol = str(config.get("protocol") or "openai_chat")
    dialect = str(config.get("dialect") or "generic")
    preset = str(config.get("preset") or "")
    model = str(config.get("model") or "").strip()
    model_low = model.casefold()
    base_url = str(config.get("base_url") or "")
    if not model_low:
        return None
    for entry in _presets_catalog()["models"]:
        if protocol not in entry.get("protocols", ()):
            continue
        dialects = entry.get("dialects")
        if dialects and dialect not in dialects:
            continue
        official_hosts = entry.get("official_hosts")
        if official_hosts:
            host_ok = _is_official_host(base_url, official_hosts, entry.get("official_paths"))
            presets_allowed = entry.get("presets")
            # DeepSeek strictly requires official host; OpenAI matches official host OR explicit openai preset/responses.
            if dialect == "deepseek":
                if not host_ok:
                    continue
            else:
                if not (host_ok or (presets_allowed and preset in presets_allowed) or protocol == "openai_responses"):
                    continue
        pattern = str(entry["pattern"]).casefold()
        match_kind = entry.get("match", "exact")
        if match_kind == "exact" and model_low != pattern:
            continue
        if match_kind == "prefix" and not model_low.startswith(pattern):
            continue
        return copy.deepcopy(entry)
    return None


def effort_capability(config: dict[str, Any] | None) -> dict[str, Any]:
    """Return frozen frontend-aligned effort capability descriptor for an external config."""
    if not isinstance(config, dict) or not config:
        return {"control": "none", "levels": [], "can_disable": True, "default": "off", "source": "unknown"}
    protocol = str(config.get("protocol") or "openai_chat")
    dialect = str(config.get("dialect") or "generic")
    mode = str(config.get("thinking_mode") or "unverified")
    effort_param = config.get("effort_param")
    cap = match_model_capability(config)
    if cap and isinstance(cap.get("effort"), dict):
        eff = copy.deepcopy(cap["effort"])
        # Respect explicit owner thinking_mode='required' override if set on switchable models.
        if mode == "required":
            eff["can_disable"] = False
            if eff["control"] == "none":
                eff = {"control": "switch", "levels": [], "can_disable": False, "default": "auto", "source": "owner_declared"}
        elif mode == "unsupported":
            eff = {"control": "none", "levels": [], "can_disable": True, "default": "off", "source": eff.get("source", "owner_declared")}
        return _sanitize_effort_descriptor(eff)
    if dialect == "deepseek":
        if mode == "unsupported":
            return _sanitize_effort_descriptor({"control": "none", "levels": [], "can_disable": True, "default": "off", "source": "owner_declared"})
        if mode == "required":
            return _sanitize_effort_descriptor({"control": "levels", "levels": ["low", "medium", "high"], "can_disable": False, "default": "medium", "source": "owner_declared"})
        if mode == "switchable" or config.get("thinking"):
            return _sanitize_effort_descriptor({"control": "levels", "levels": ["low", "medium", "high"], "can_disable": True, "default": "medium", "source": "owner_declared"})
        return _sanitize_effort_descriptor({"control": "none", "levels": [], "can_disable": True, "default": "off", "source": "unknown"})
    if dialect == "dashscope":
        if mode == "unsupported":
            return _sanitize_effort_descriptor({"control": "none", "levels": [], "can_disable": True, "default": "off", "source": "owner_declared"})
        if mode == "required":
            return _sanitize_effort_descriptor({"control": "levels", "levels": ["low", "medium", "high"], "can_disable": False, "default": "medium", "source": "owner_declared"})
        if mode == "switchable" or config.get("thinking"):
            return _sanitize_effort_descriptor({"control": "levels", "levels": ["low", "medium", "high"], "can_disable": True, "default": "medium", "source": "owner_declared"})
        return _sanitize_effort_descriptor({"control": "none", "levels": [], "can_disable": True, "default": "off", "source": "unknown"})
    if dialect in {"qwen_template", "llama_cpp"}:
        if mode == "required":
            return _sanitize_effort_descriptor({"control": "switch", "levels": [], "can_disable": False, "default": "auto", "source": "owner_declared"})
        if mode == "switchable" or config.get("thinking"):
            return _sanitize_effort_descriptor({"control": "switch", "levels": [], "can_disable": True, "default": "auto", "source": "owner_declared"})
        return _sanitize_effort_descriptor({"control": "none", "levels": [], "can_disable": True, "default": "off", "source": "unknown"})
    if protocol in {"openai_responses", "anthropic_messages", "gemini_generate_content"}:
        if mode == "unsupported":
            return _sanitize_effort_descriptor({"control": "none", "levels": [], "can_disable": True, "default": "off", "source": "owner_declared"})
        if mode == "required":
            return _sanitize_effort_descriptor({
                "control": "levels",
                "levels": ["low", "medium", "high"],
                "can_disable": False,
                "default": "medium",
                "source": "owner_declared",
            })
        if mode == "switchable" or config.get("thinking"):
            return _sanitize_effort_descriptor({
                "control": "levels",
                "levels": ["low", "medium", "high"],
                "can_disable": True,
                "default": "medium",
                "source": "owner_declared",
            })
        return _sanitize_effort_descriptor({"control": "none", "levels": [], "can_disable": True, "default": "off", "source": "unknown"})
    # Generic openai_chat compatible endpoint
    if effort_param == "reasoning_effort":
        if mode == "unsupported":
            return _sanitize_effort_descriptor({"control": "none", "levels": [], "can_disable": True, "default": "off", "source": "owner_declared"})
        return _sanitize_effort_descriptor({
            "control": "levels",
            "levels": ["low", "medium", "high"],
            "can_disable": mode != "required",
            "default": "medium",
            "source": "owner_declared",
        })
    if mode == "required":
        return _sanitize_effort_descriptor({"control": "none", "levels": [], "can_disable": False, "default": "auto", "source": "owner_declared"})
    if mode == "unsupported":
        return _sanitize_effort_descriptor({"control": "none", "levels": [], "can_disable": True, "default": "off", "source": "owner_declared"})
    return _sanitize_effort_descriptor({"control": "none", "levels": [], "can_disable": True, "default": "off", "source": "unknown"})


def local_effort_capability(runtime_config: dict[str, Any] | None) -> dict[str, Any]:
    from .butler_runtime import thinking_mode as local_thinking_mode
    mode = local_thinking_mode(runtime_config or {})
    if mode == "switchable":
        return _sanitize_effort_descriptor({"control": "switch", "levels": [], "can_disable": True, "default": "auto", "source": "official_docs"})
    if mode == "required":
        return _sanitize_effort_descriptor({"control": "switch", "levels": [], "can_disable": False, "default": "auto", "source": "official_docs"})
    if mode == "unsupported":
        return _sanitize_effort_descriptor({"control": "none", "levels": [], "can_disable": True, "default": "off", "source": "official_docs"})
    return _sanitize_effort_descriptor({"control": "none", "levels": [], "can_disable": True, "default": "off", "source": "unknown"})


def _sanitize_effort_descriptor(raw: dict[str, Any]) -> dict[str, Any]:
    control = str(raw.get("control") or "none")
    if control not in {"levels", "switch", "none"}:
        control = "none"
    levels = [lvl for lvl in (raw.get("levels") or ()) if lvl in EFFORT_LEVELS] if control == "levels" else []
    can_disable = bool(raw.get("can_disable", True))
    default = str(raw.get("default") or ("off" if control == "none" else "auto"))
    if default not in VALID_EFFORTS:
        default = "auto" if control != "none" else "off"
    source = str(raw.get("source") or "unknown")
    if source not in {"official_docs", "service_metadata", "owner_declared", "unknown"}:
        source = "unknown"
    return {
        "control": control,
        "levels": levels,
        "can_disable": can_disable,
        "default": default,
        "source": source,
    }


def derive_thinking_mode(effort_desc: dict[str, Any], current_mode: str | None = None) -> str:
    """Derive backward-compatible thinking_mode from effort descriptor."""
    control = effort_desc.get("control")
    if control == "none":
        if current_mode in {"unsupported", "unverified"}:
            return current_mode
        return "unsupported" if effort_desc.get("source") == "official_docs" else "unverified"
    if not effort_desc.get("can_disable", True):
        return "required"
    return "switchable"


def classify_error(status_code: int, raw_body: bytes, protocol: str = "openai_chat") -> ProtocolError:
    """Parse <=8 KiB error body, extract ONLY safe identifier tokens, never leak raw messages."""
    snippet = (raw_body or b"")[:MAX_ERROR_BODY_BYTES]
    safe_fields: dict[str, str] = {}
    raw_msg_for_classifier = ""
    raw_param_for_classifier = ""
    try:
        parsed = json.loads(snippet.decode("utf-8", errors="ignore"))
        if isinstance(parsed, list):
            parsed = next((item for item in parsed if isinstance(item, dict)), None)
        err_obj = parsed.get("error") if isinstance(parsed, dict) and isinstance(parsed.get("error"), dict) else parsed
        if isinstance(err_obj, dict):
            for key in ("type", "code", "status", "param"):
                val = err_obj.get(key)
                if isinstance(val, str):
                    stripped = val.strip()
                    if key == "param":
                        raw_param_for_classifier = stripped.casefold()
                    if _is_safe_error_token(stripped):
                        safe_fields[key] = stripped
            msg_val = err_obj.get("message")
            if isinstance(msg_val, str):
                raw_msg_for_classifier = msg_val[:1024].casefold()
    except (ValueError, TypeError):
        # Fallback ONLY for truncated >8 KiB JSON bodies starting with '{' or '[';
        # never run regex extraction on HTML/plain-text error pages, and always
        # reject secret-like tokens (e.g. sk-*, AIza*, Bearer*).
        text_snippet = snippet.decode("utf-8", errors="ignore")
        if text_snippet.lstrip().startswith(("{", "[")):
            for key in ("type", "code", "status", "param"):
                m = re.search(r'"' + key + r'"\s*:\s*"([A-Za-z0-9_.-]{1,64})"', text_snippet)
                if m:
                    val = m.group(1)
                    if key == "param":
                        raw_param_for_classifier = val.casefold()
                    if _is_safe_error_token(val):
                        safe_fields[key] = val
            msg_m = re.search(r'"message"\s*:\s*"([^"]{1,1024})', text_snippet)
            if msg_m:
                raw_msg_for_classifier = msg_m.group(1).casefold()

    code_token = safe_fields.get("code") or safe_fields.get("type") or safe_fields.get("status")
    param_token = safe_fields.get("param")

    # Classify whether a 400/422 specifically rejected a thinking/effort/sampling parameter.
    is_thinking_err = False
    if status_code in {400, 422}:
        combined_tokens = " ".join(v.casefold() for v in safe_fields.values())
        non_thinking = any(bad in combined_tokens or bad in raw_msg_for_classifier for bad in _NON_THINKING_ERROR_HINTS)
        if not non_thinking:
            if raw_param_for_classifier in _THINKING_PARAM_NAMES:
                is_thinking_err = True
            elif any(kw in raw_msg_for_classifier for kw in _THINKING_ERROR_KEYWORDS):
                is_thinking_err = True

    if status_code in {401, 403}:
        hint = "密钥未通过验证或无权限，请核对密钥、模型权限与服务区域。"
    elif status_code == 404:
        hint = "未找到对应端点或模型标识，请核对 Base URL、协议类型与模型名称。"
    elif status_code == 429:
        hint = "服务商触发频率或额度限制，请稍后重试。"
    elif status_code in {400, 422}:
        hint = "服务商拒绝当前请求参数，请核对协议类型、模型能力或思考设置。"
    elif status_code >= 500:
        hint = "上游模型服务暂时不可用，请稍后重试。"
    else:
        hint = "请核对端点、模型、协议与能力配置。"

    suffix_parts = []
    if code_token:
        suffix_parts.append(f"code={code_token}")
    if param_token:
        suffix_parts.append(f"param={param_token}")
    detail = f"（{', '.join(suffix_parts)}）" if suffix_parts else ""
    message = f"模型服务返回HTTP {status_code}{detail}；{hint}"
    return ProtocolError(
        message,
        status_code=status_code,
        code=code_token,
        hint=hint,
        is_thinking_param_error=is_thinking_err,
    )


def _split_data_image(url: str) -> tuple[str, str]:
    match = _DATA_IMAGE_RE.fullmatch(url or "")
    if not match:
        raise ProtocolError("图片必须是本轮选定的受支持本机图片，不接受外部图片链接")
    return match.group(1), match.group(2).replace("\r", "").replace("\n", "")


def _filter_gemini_schema(schema: Any) -> Any:
    if not isinstance(schema, dict):
        return schema
    filtered: dict[str, Any] = {}
    for key, value in schema.items():
        if key not in _GEMINI_ALLOWED_SCHEMA_KEYS:
            continue
        if key == "properties" and isinstance(value, dict):
            filtered[key] = {k: _filter_gemini_schema(v) for k, v in value.items()}
        elif key == "items" and isinstance(value, dict):
            filtered[key] = _filter_gemini_schema(value)
        else:
            filtered[key] = value
    return filtered


def _strip_opaque_messages(messages: list[dict[str, Any]]) -> list[dict[str, Any]]:
    cleaned = []
    for msg in messages:
        if "_opaque" in msg:
            cleaned.append({k: v for k, v in msg.items() if k != "_opaque"})
        else:
            cleaned.append(dict(msg))
    return cleaned


def _resolve_effective_effort(
    config: dict[str, Any],
    requested_effort: str,
    *,
    strip_thinking: bool = False,
) -> tuple[str, str | None]:
    """Resolve effective effort honoring non-disableable models and retry stripping."""
    if strip_thinking:
        return "off", "服务商拒绝思考参数，已自动去掉思考参数重试一次"
    eff_cap = effort_capability(config)
    can_disable = bool(eff_cap.get("can_disable", True))
    control = eff_cap.get("control", "none")
    if requested_effort == "off" and not can_disable:
        fallback = "low" if control == "levels" else "auto"
        return fallback, "当前模型不支持关闭思考，已按最低档（low）执行" if fallback == "low" else "当前模型不支持关闭思考，已保持思考开启"
    if control == "none":
        if requested_effort == "off":
            return "off", None
        return "auto", "当前兼容端点未声明思考参数，请求体未附加思考字段"
    if control == "switch" and requested_effort in {"low", "medium", "high"}:
        return "auto", None
    return requested_effort, None


class WireAdapter:
    protocol: str = "openai_chat"

    def normalize_base_url(self, base_url: str) -> str:
        return normalize_base_url(base_url, self.protocol)

    def stream_url(self, base_url: str, model: str) -> str:
        raise NotImplementedError

    def models_url(self, base_url: str) -> str:
        raise NotImplementedError

    def headers(self, api_key: str) -> dict[str, str]:
        raise NotImplementedError

    def encode(
        self,
        *,
        config: dict[str, Any],
        messages: list[dict[str, Any]],
        max_tokens: int | None,
        effort: str,
        tools: list[dict[str, Any]] | None = None,
        api_key: str = "",
        base_url: str = "",
        strip_thinking: bool = False,
        context_tokens: int = 8192,
        input_tokens: int = 0,
    ) -> EncodedRequest:
        raise NotImplementedError

    def decode(self, state: StreamState, event_name: str | None, data: str) -> list[StreamDelta]:
        raise NotImplementedError

    def finalize_state(self, state: StreamState, *, config: dict[str, Any], tools: list[dict[str, Any]] | None) -> tuple[dict[str, Any], str]:
        if not state.saw_done and not state.finish_reason:
            raise ProtocolError("模型响应中断，未收到完成记录")
        finish = state.finish_reason or ("content_filter" if state.refusal_seen else "tool_calls" if state.tool_calls else "stop")
        if state.refusal_seen and finish == "stop":
            finish = "content_filter"
        result: dict[str, Any] = {"role": "assistant", "content": state.content}
        if state.tool_calls:
            result["tool_calls"] = [state.tool_calls[i] for i in sorted(state.tool_calls)]
            ids = [c["id"] for c in result["tool_calls"]]
            if any(not c["id"] or not c["function"]["name"] for c in result["tool_calls"]) or len(ids) != len(set(ids)):
                raise ProtocolError("工具调用身份无效")
            if finish == "stop":
                finish = "tool_calls"
        if state.provider_search_sources:
            result["provider_search_sources"] = state.provider_search_sources
        if state.reasoning or (tools and config.get("dialect") == "deepseek" and self.protocol == "openai_chat"):
            result["reasoning_content"] = state.reasoning
        if state.opaque:
            result["_opaque"] = state.opaque
        return result, finish

    def parse_models(self, body: bytes) -> dict[str, Any]:
        try:
            rows = json.loads(body).get("data")
        except (ValueError, AttributeError):
            raise ProtocolError("服务返回的模型列表格式不兼容，请使用自定义型号") from None
        if not isinstance(rows, list):
            raise ProtocolError("服务返回的模型列表格式不兼容，请使用自定义型号")
        metadata = []
        for row in rows:
            if not isinstance(row, dict) or not isinstance(row.get("id"), str) or not 0 < len(row["id"]) <= 200 or any(ord(c) < 32 for c in row["id"]):
                continue
            item: dict[str, Any] = {"id": row["id"], "name": str(row.get("name") or row["id"])[:200]}
            for field_name in ("context_window", "max_output_tokens"):
                if type(row.get(field_name)) is int and row[field_name] > 0:
                    item[field_name] = row[field_name]
            metadata.append(item)
        models = sorted({r["id"] for r in metadata})[:200]
        if not models:
            raise ProtocolError("该密钥没有可选模型，请核对服务开通情况或使用自定义型号")
        return {"models": models, "metadata": metadata[:200]}

    def classify_error(self, status_code: int, raw_body: bytes) -> ProtocolError:
        return classify_error(status_code, raw_body, self.protocol)


class OpenAIChatAdapter(WireAdapter):
    protocol = "openai_chat"

    def stream_url(self, base_url: str, model: str) -> str:
        return self.normalize_base_url(base_url) + "/chat/completions"

    def models_url(self, base_url: str) -> str:
        return self.normalize_base_url(base_url) + "/models"

    def headers(self, api_key: str) -> dict[str, str]:
        return {"Authorization": "Bearer " + api_key}

    def encode(
        self,
        *,
        config: dict[str, Any],
        messages: list[dict[str, Any]],
        max_tokens: int | None,
        effort: str,
        tools: list[dict[str, Any]] | None = None,
        api_key: str = "",
        base_url: str = "",
        strip_thinking: bool = False,
        context_tokens: int = 8192,
        input_tokens: int = 0,
    ) -> EncodedRequest:
        dialect = str(config.get("dialect") or "generic")
        cap = match_model_capability(config) or {}
        strategy = str(cap.get("effort_strategy") or "")
        preset = str(config.get("preset") or "")
        effort_param = config.get("effort_param")
        is_openai_style = bool(cap.get("uses_max_completion_tokens")) or preset == "openai"

        effective_effort, effort_note = _resolve_effective_effort(config, effort, strip_thinking=strip_thinking)
        thinking_on = effective_effort != "off"
        effort_sent: Any = None

        payload: dict[str, Any] = {
            "model": config["model"],
            "messages": _strip_opaque_messages(messages),
            "stream": True,
        }
        if max_tokens is not None:
            if is_openai_style:
                payload["max_completion_tokens"] = max_tokens
            else:
                payload["max_tokens"] = max_tokens

        if not strip_thinking:
            if dialect == "deepseek":
                payload["thinking"] = {"type": "enabled" if thinking_on else "disabled"}
                effort_sent = "disabled" if not thinking_on else effective_effort
                if effective_effort in EFFORT_LEVELS:
                    payload["reasoning_effort"] = effective_effort
                    if effective_effort == "medium" and (cap.get("medium_as_high") or dialect == "deepseek"):
                        effort_note = effort_note or "此服务按高档执行中档思考"
            elif dialect == "llama_cpp":
                payload["chat_template_kwargs"] = {"enable_thinking": thinking_on}
                payload["reasoning_format"] = "deepseek"
                effort_sent = "enabled" if thinking_on else "disabled"
            elif dialect == "qwen_template":
                payload["chat_template_kwargs"] = {"enable_thinking": thinking_on}
                effort_sent = "enabled" if thinking_on else "disabled"
            elif dialect == "dashscope":
                payload["enable_thinking"] = thinking_on
                effort_sent = "disabled" if not thinking_on else effective_effort
                if effective_effort in EFFORT_LEVELS:
                    if strategy == "dashscope_effort":
                        payload["reasoning_effort"] = effective_effort
                    else:
                        payload["thinking_budget"] = BUDGET_BY_EFFORT[effective_effort]
            elif strategy == "openai":
                if effective_effort == "off" and cap.get("effort", {}).get("can_disable", False):
                    payload["reasoning_effort"] = "none"
                    effort_sent = "none"
                elif effective_effort in EFFORT_LEVELS:
                    payload["reasoning_effort"] = effective_effort
                    effort_sent = effective_effort
                # effort == "auto" omits reasoning_effort per Blueprint 2.2
            elif effort_param == "reasoning_effort" and effective_effort in EFFORT_LEVELS:
                payload["reasoning_effort"] = effective_effort
                effort_sent = effective_effort

        if config.get("native_search"):
            if dialect != "dashscope":
                raise ProtocolError("当前接入方式未提供服务商自带搜索")
            payload["enable_search"] = True

        # Only legacy 4 dialects (+ non-OpenAI custom generic) send temperature=0.2 when thinking is off.
        if not thinking_on and not is_openai_style and not strip_thinking:
            payload["temperature"] = 0.2

        if tools:
            payload["tools"] = tools

        return EncodedRequest(
            url=self.stream_url(base_url or config.get("base_url", ""), config["model"]),
            headers=self.headers(api_key),
            payload=payload,
            effective_effort=effective_effort,
            effort_sent=effort_sent,
            effort_note=effort_note,
        )

    def decode(self, state: StreamState, event_name: str | None, data: str) -> list[StreamDelta]:
        if data == "[DONE]":
            state.saw_done = True
            return []
        try:
            event = json.loads(data)
        except ValueError as exc:
            raise ProtocolError("模型流式响应格式无效") from exc
        if not isinstance(event, dict):
            raise ProtocolError("模型流式响应格式无效")
        if "error" in event:
            raise self.classify_error(502, json.dumps(event, ensure_ascii=False).encode("utf-8"))
        choices = event.get("choices", [])
        if not choices:
            return []
        choice = choices[0]
        delta = choice.get("delta") or {}
        for source in (
            event.get("search_info"),
            choice.get("search_info"),
            delta.get("search_info"),
            delta.get("annotations"),
            delta.get("citations"),
        ):
            if source is not None and len(json.dumps(source, ensure_ascii=False).encode("utf-8")) <= 8192:
                if len(state.provider_search_sources) < 16:
                    state.provider_search_sources.append(source)
        raw_finish = choice.get("finish_reason")
        if raw_finish:
            if raw_finish in {"stop", "length", "tool_calls", "content_filter"}:
                state.finish_reason = raw_finish
            elif raw_finish == "function_call":
                state.finish_reason = "tool_calls"
            else:
                state.finish_reason = "error"
        emitted: list[StreamDelta] = []
        if delta.get("refusal"):
            state.refusal_seen = True
        for field_name, channel in (("content", "answer"), ("reasoning_content", "reasoning")):
            value = delta.get(field_name) or ""
            if not isinstance(value, str):
                raise ProtocolError("模型输出格式无效")
            if value:
                if channel == "answer":
                    state.content += value
                else:
                    state.reasoning += value
                emitted.append(StreamDelta(channel=channel, text=value))
        for fragment in delta.get("tool_calls", []):
            index = fragment.get("index")
            if type(index) is not int or not 0 <= index < 16:
                raise ProtocolError("工具调用序号无效")
            call = state.tool_calls.setdefault(
                index, {"id": "", "type": "function", "function": {"name": "", "arguments": ""}}
            )
            if fragment.get("type", "function") != "function":
                raise ProtocolError("工具调用类型不支持")
            call["id"] += fragment.get("id") or ""
            fn = fragment.get("function") or {}
            call["function"]["name"] += fn.get("name") or ""
            call["function"]["arguments"] += fn.get("arguments") or ""
        return emitted


class OpenAIResponsesAdapter(WireAdapter):
    protocol = "openai_responses"

    def stream_url(self, base_url: str, model: str) -> str:
        return self.normalize_base_url(base_url) + "/responses"

    def models_url(self, base_url: str) -> str:
        return self.normalize_base_url(base_url) + "/models"

    def headers(self, api_key: str) -> dict[str, str]:
        return {"Authorization": "Bearer " + api_key}

    def encode(
        self,
        *,
        config: dict[str, Any],
        messages: list[dict[str, Any]],
        max_tokens: int | None,
        effort: str,
        tools: list[dict[str, Any]] | None = None,
        api_key: str = "",
        base_url: str = "",
        strip_thinking: bool = False,
        context_tokens: int = 8192,
        input_tokens: int = 0,
    ) -> EncodedRequest:
        cap = match_model_capability(config) or {}
        eff_cap = effort_capability(config)
        effective_effort, effort_note = _resolve_effective_effort(config, effort, strip_thinking=strip_thinking)
        effort_sent: Any = None

        system_parts: list[str] = []
        input_items: list[dict[str, Any]] = []
        for msg in messages:
            role = msg.get("role")
            if role == "system":
                text = msg.get("content") or ""
                if isinstance(text, str) and text:
                    system_parts.append(text)
            elif role == "user":
                content = msg.get("content")
                if isinstance(content, list):
                    parts = []
                    for part in content:
                        if part.get("type") == "image_url":
                            url = (part.get("image_url") or {}).get("url", "")
                            _split_data_image(url)
                            parts.append({"type": "input_image", "image_url": url})
                        else:
                            parts.append({"type": "input_text", "text": str(part.get("text") or "")})
                    input_items.append({"role": "user", "content": parts})
                else:
                    input_items.append({"role": "user", "content": str(content or "")})
            elif role == "assistant":
                opaque = msg.get("_opaque") or {}
                for r_item in opaque.get("responses_reasoning_items", ()):
                    if isinstance(r_item, dict):
                        input_items.append(copy.deepcopy(r_item))
                text = msg.get("content") or ""
                if text:
                    input_items.append({
                        "type": "message",
                        "role": "assistant",
                        "content": [{"type": "output_text", "text": str(text)}],
                    })
                for call in msg.get("tool_calls", ()):
                    fn = call.get("function") or {}
                    input_items.append({
                        "type": "function_call",
                        "call_id": str(call.get("id") or ""),
                        "name": str(fn.get("name") or ""),
                        "arguments": str(fn.get("arguments") or "{}"),
                    })
            elif role == "tool":
                input_items.append({
                    "type": "function_call_output",
                    "call_id": str(msg.get("tool_call_id") or ""),
                    "output": str(msg.get("content") or ""),
                })

        payload: dict[str, Any] = {
            "model": config["model"],
            "input": input_items,
            "store": False,
            "stream": True,
        }
        if system_parts:
            payload["instructions"] = "\n\n".join(system_parts)
        if max_tokens is not None:
            payload["max_output_tokens"] = max_tokens

        if not strip_thinking and eff_cap.get("control") != "none" and eff_cap.get("source") != "unknown":
            if effective_effort == "off" and eff_cap.get("can_disable", False) and cap.get("effort_strategy") == "openai":
                payload["reasoning"] = {"effort": "none"}
                effort_sent = "none"
            elif effective_effort in EFFORT_LEVELS:
                payload["reasoning"] = {"effort": effective_effort, "summary": "auto"}
                effort_sent = effective_effort
            # auto omits reasoning effort per Blueprint 2.2

        if tools:
            resp_tools = []
            for tool in tools:
                fn = tool.get("function") or {}
                resp_tools.append({
                    "type": "function",
                    "name": fn.get("name", ""),
                    "description": fn.get("description", ""),
                    "parameters": fn.get("parameters", {"type": "object", "properties": {}}),
                })
            payload["tools"] = resp_tools

        return EncodedRequest(
            url=self.stream_url(base_url or config.get("base_url", ""), config["model"]),
            headers=self.headers(api_key),
            payload=payload,
            effective_effort=effective_effort,
            effort_sent=effort_sent,
            effort_note=effort_note,
        )

    def decode(self, state: StreamState, event_name: str | None, data: str) -> list[StreamDelta]:
        if data == "[DONE]":
            state.saw_done = True
            return []
        try:
            event = json.loads(data)
        except ValueError as exc:
            raise ProtocolError("模型流式响应格式无效") from exc
        if not isinstance(event, dict):
            raise ProtocolError("模型流式响应格式无效")
        etype = str(event.get("type") or event_name or "")
        if etype in {"error", "response.failed"}:
            if isinstance(event.get("response"), dict) and isinstance(event["response"].get("error"), dict):
                err_payload = event["response"]["error"]
            elif isinstance(event.get("error"), dict):
                err_payload = event["error"]
            else:
                err_payload = event
            raise self.classify_error(502, json.dumps({"error": err_payload}, ensure_ascii=False).encode("utf-8"))
        emitted: list[StreamDelta] = []
        if etype == "response.output_text.delta":
            piece = event.get("delta") or ""
            if not isinstance(piece, str):
                raise ProtocolError("模型输出格式无效")
            if piece:
                state.content += piece
                emitted.append(StreamDelta(channel="answer", text=piece))
        elif etype in {"response.reasoning_summary_text.delta", "response.reasoning_text.delta"}:
            piece = event.get("delta") or ""
            if not isinstance(piece, str):
                raise ProtocolError("模型输出格式无效")
            if piece:
                state.reasoning += piece
                emitted.append(StreamDelta(channel="reasoning", text=piece))
        elif etype in {"response.refusal.delta", "response.refusal.done"}:
            state.refusal_seen = True
        elif etype == "response.output_item.added":
            item = event.get("item") or {}
            if isinstance(item, dict) and item.get("type") == "function_call":
                idx = event.get("output_index")
                if type(idx) is not int or not 0 <= idx < 32:
                    idx = len(state.tool_calls)
                item_id = str(item.get("id") or "")
                call_id = str(item.get("call_id") or item_id)
                if item_id:
                    state._responses_item_index[item_id] = idx
                state.tool_calls[idx] = {
                    "id": call_id,
                    "type": "function",
                    "function": {"name": str(item.get("name") or ""), "arguments": str(item.get("arguments") or "")},
                }
        elif etype == "response.function_call_arguments.delta":
            item_id = str(event.get("item_id") or "")
            idx = state._responses_item_index.get(item_id)
            if idx is None:
                raw_idx = event.get("output_index")
                idx = raw_idx if type(raw_idx) is int else 0
            call = state.tool_calls.setdefault(idx, {"id": item_id, "type": "function", "function": {"name": "", "arguments": ""}})
            call["function"]["arguments"] += str(event.get("delta") or "")
        elif etype == "response.function_call_arguments.done":
            item_id = str(event.get("item_id") or "")
            idx = state._responses_item_index.get(item_id)
            if idx is None:
                raw_idx = event.get("output_index")
                idx = raw_idx if type(raw_idx) is int else 0
            if idx in state.tool_calls and not state.tool_calls[idx]["function"]["arguments"] and isinstance(event.get("arguments"), str):
                state.tool_calls[idx]["function"]["arguments"] = event["arguments"]
        elif etype == "response.output_item.done":
            item = event.get("item") or {}
            if isinstance(item, dict):
                if item.get("type") == "reasoning":
                    state.opaque.setdefault("responses_reasoning_items", []).append(copy.deepcopy(item))
                elif item.get("type") == "refusal":
                    state.refusal_seen = True
                elif item.get("type") == "message":
                    for part in item.get("content") or ():
                        if isinstance(part, dict) and part.get("type") == "refusal":
                            state.refusal_seen = True
                elif item.get("type") == "function_call":
                    item_id = str(item.get("id") or "")
                    idx = state._responses_item_index.get(item_id)
                    if idx is None:
                        raw_idx = event.get("output_index")
                        idx = raw_idx if type(raw_idx) is int else len(state.tool_calls)
                    call = state.tool_calls.setdefault(idx, {"id": "", "type": "function", "function": {"name": "", "arguments": ""}})
                    if not call["id"]:
                        call["id"] = str(item.get("call_id") or item_id)
                    if not call["function"]["name"]:
                        call["function"]["name"] = str(item.get("name") or "")
                    if not call["function"]["arguments"] and isinstance(item.get("arguments"), str):
                        call["function"]["arguments"] = item["arguments"]
        elif etype == "response.completed":
            resp = event.get("response") or {}
            status = str(resp.get("status") or "completed")
            state.saw_done = True
            if status == "incomplete":
                reason = str((resp.get("incomplete_details") or {}).get("reason") or "")
                state.finish_reason = "content_filter" if reason == "content_filter" else "length"
            elif status == "failed":
                state.finish_reason = "error"
            elif state.refusal_seen:
                state.finish_reason = "content_filter"
            elif state.tool_calls:
                state.finish_reason = "tool_calls"
            else:
                state.finish_reason = "stop"
        elif etype == "response.incomplete":
            resp = event.get("response") or {}
            reason = str((resp.get("incomplete_details") or {}).get("reason") or "")
            state.saw_done = True
            state.finish_reason = "content_filter" if reason == "content_filter" else "length"
        return emitted


class AnthropicMessagesAdapter(WireAdapter):
    protocol = "anthropic_messages"

    def stream_url(self, base_url: str, model: str) -> str:
        return self.normalize_base_url(base_url) + "/v1/messages"

    def models_url(self, base_url: str) -> str:
        return self.normalize_base_url(base_url) + "/v1/models"

    def headers(self, api_key: str) -> dict[str, str]:
        return {"x-api-key": api_key, "anthropic-version": ANTHROPIC_VERSION}

    def encode(
        self,
        *,
        config: dict[str, Any],
        messages: list[dict[str, Any]],
        max_tokens: int | None,
        effort: str,
        tools: list[dict[str, Any]] | None = None,
        api_key: str = "",
        base_url: str = "",
        strip_thinking: bool = False,
        context_tokens: int = 8192,
        input_tokens: int = 0,
    ) -> EncodedRequest:
        cap = match_model_capability(config) or {}
        eff_cap = effort_capability(config)
        if cap:
            strategy = str(cap.get("effort_strategy") or "none")
        elif eff_cap.get("source") != "unknown" and eff_cap.get("control") != "none":
            strategy = "anthropic_budget"
        else:
            strategy = "none"
        effective_effort, effort_note = _resolve_effective_effort(config, effort, strip_thinking=strip_thinking)
        effort_sent: Any = None

        # Anthropic requires max_tokens on every request.
        if max_tokens is None:
            remaining = max(1, context_tokens - input_tokens)
            fallback_cap = cap.get("max_output_tokens") or 8192
            effective_max_tokens = min(int(fallback_cap), remaining)
        else:
            effective_max_tokens = int(max_tokens)

        system_parts: list[str] = []
        anth_messages: list[dict[str, Any]] = []
        idx = 0
        while idx < len(messages):
            msg = messages[idx]
            role = msg.get("role")
            if role == "system":
                text = msg.get("content") or ""
                if isinstance(text, str) and text:
                    system_parts.append(text)
                idx += 1
            elif role == "tool":
                # Merge consecutive tool results into ONE user message per Anthropic Messages spec.
                tool_blocks = []
                while idx < len(messages) and messages[idx].get("role") == "tool":
                    tmsg = messages[idx]
                    tool_blocks.append({
                        "type": "tool_result",
                        "tool_use_id": str(tmsg.get("tool_call_id") or ""),
                        "content": str(tmsg.get("content") or ""),
                    })
                    idx += 1
                anth_messages.append({"role": "user", "content": tool_blocks})
            elif role == "user":
                content = msg.get("content")
                if isinstance(content, list):
                    blocks = []
                    for part in content:
                        if part.get("type") == "image_url":
                            mime, b64 = _split_data_image((part.get("image_url") or {}).get("url", ""))
                            blocks.append({"type": "image", "source": {"type": "base64", "media_type": mime, "data": b64}})
                        else:
                            blocks.append({"type": "text", "text": str(part.get("text") or "")})
                    anth_messages.append({"role": "user", "content": blocks})
                else:
                    anth_messages.append({"role": "user", "content": str(content or "")})
                idx += 1
            elif role == "assistant":
                blocks = []
                opaque = msg.get("_opaque") or {}
                for tb in opaque.get("anthropic_thinking_blocks", ()):
                    if isinstance(tb, dict):
                        blocks.append(copy.deepcopy(tb))
                text = msg.get("content") or ""
                if text:
                    blocks.append({"type": "text", "text": str(text)})
                for call in msg.get("tool_calls", ()):
                    fn = call.get("function") or {}
                    raw_args = fn.get("arguments") or "{}"
                    try:
                        parsed_args = json.loads(raw_args) if isinstance(raw_args, str) else raw_args
                    except ValueError:
                        parsed_args = {}
                    if not isinstance(parsed_args, dict):
                        parsed_args = {}
                    blocks.append({
                        "type": "tool_use",
                        "id": str(call.get("id") or ""),
                        "name": str(fn.get("name") or ""),
                        "input": parsed_args,
                    })
                anth_messages.append({"role": "assistant", "content": blocks or [{"type": "text", "text": ""}]})
                idx += 1
            else:
                idx += 1

        payload: dict[str, Any] = {
            "model": config["model"],
            "max_tokens": effective_max_tokens,
            "messages": anth_messages,
            "stream": True,
        }
        if system_parts:
            payload["system"] = "\n\n".join(system_parts)

        # Never send temperature / top_p to Anthropic Messages API (Blueprint 1.3).
        if not strip_thinking and strategy != "none":
            if strategy == "anthropic_adaptive":
                off_mode = str(cap.get("off_mode") or "disabled")
                if effective_effort == "off":
                    payload["thinking"] = {"type": off_mode}
                    effort_sent = off_mode
                elif effective_effort in EFFORT_LEVELS:
                    payload["thinking"] = {"type": "adaptive", "display": "summarized"}
                    payload["output_config"] = {"effort": effective_effort}
                    effort_sent = effective_effort
                elif effective_effort == "auto" and cap.get("default_thinking"):
                    payload["thinking"] = {"type": "adaptive", "display": "summarized"}
                    effort_sent = "adaptive"
            elif strategy == "anthropic_budget":
                if effective_effort in {"low", "medium", "high", "auto"}:
                    target = BUDGET_BY_EFFORT[effective_effort]
                    margin = max(1024, effective_max_tokens // 4)
                    allowed_budget = min(target, effective_max_tokens - margin)
                    if allowed_budget < 1024:
                        effective_effort = "off"
                        effort_sent = None
                        effort_note = "当前可用输出额度不足以启用思考（需保留至少 1024 词元思考预算），已自动关闭思考"
                    else:
                        payload["thinking"] = {"type": "enabled", "budget_tokens": allowed_budget}
                        effort_sent = allowed_budget

        if tools:
            anth_tools = []
            for tool in tools:
                fn = tool.get("function") or {}
                anth_tools.append({
                    "name": fn.get("name", ""),
                    "description": fn.get("description", ""),
                    "input_schema": fn.get("parameters", {"type": "object", "properties": {}}),
                })
            payload["tools"] = anth_tools

        return EncodedRequest(
            url=self.stream_url(base_url or config.get("base_url", ""), config["model"]),
            headers=self.headers(api_key),
            payload=payload,
            effective_effort=effective_effort,
            effort_sent=effort_sent,
            effort_note=effort_note,
        )

    def decode(self, state: StreamState, event_name: str | None, data: str) -> list[StreamDelta]:
        if data == "[DONE]":
            state.saw_done = True
            return []
        try:
            event = json.loads(data)
        except ValueError as exc:
            raise ProtocolError("模型流式响应格式无效") from exc
        if not isinstance(event, dict):
            raise ProtocolError("模型流式响应格式无效")
        etype = str(event.get("type") or event_name or "")
        if etype == "error":
            raise self.classify_error(502, json.dumps(event, ensure_ascii=False).encode("utf-8"))
        emitted: list[StreamDelta] = []
        if etype == "content_block_start":
            idx = event.get("index")
            block = event.get("content_block") or {}
            if type(idx) is int and isinstance(block, dict):
                btype = block.get("type")
                if btype == "thinking":
                    state._anthropic_blocks[idx] = {
                        "type": "thinking",
                        "thinking": str(block.get("thinking") or ""),
                        "signature": str(block.get("signature") or ""),
                    }
                elif btype == "redacted_thinking":
                    state.opaque.setdefault("anthropic_thinking_blocks", []).append({
                        "type": "redacted_thinking",
                        "data": str(block.get("data") or ""),
                    })
                elif btype == "tool_use":
                    slot = len(state.tool_calls)
                    state._anthropic_blocks[idx] = {"type": "tool_use", "slot": slot}
                    state.tool_calls[slot] = {
                        "id": str(block.get("id") or ""),
                        "type": "function",
                        "function": {"name": str(block.get("name") or ""), "arguments": ""},
                    }
        elif etype == "content_block_delta":
            idx = event.get("index")
            delta = event.get("delta") or {}
            dtype = delta.get("type")
            if dtype == "text_delta":
                piece = delta.get("text") or ""
                if not isinstance(piece, str):
                    raise ProtocolError("模型输出格式无效")
                if piece:
                    state.content += piece
                    emitted.append(StreamDelta(channel="answer", text=piece))
            elif dtype == "thinking_delta":
                piece = delta.get("thinking") or ""
                if not isinstance(piece, str):
                    raise ProtocolError("模型输出格式无效")
                if type(idx) is int and idx in state._anthropic_blocks and state._anthropic_blocks[idx].get("type") == "thinking":
                    state._anthropic_blocks[idx]["thinking"] += piece
                if piece:
                    state.reasoning += piece
                    emitted.append(StreamDelta(channel="reasoning", text=piece))
            elif dtype == "signature_delta":
                sig = delta.get("signature") or ""
                if type(idx) is int and idx in state._anthropic_blocks and state._anthropic_blocks[idx].get("type") == "thinking":
                    state._anthropic_blocks[idx]["signature"] += str(sig)
            elif dtype == "input_json_delta":
                partial = delta.get("partial_json") or ""
                if type(idx) is int and idx in state._anthropic_blocks and state._anthropic_blocks[idx].get("type") == "tool_use":
                    slot = state._anthropic_blocks[idx]["slot"]
                    state.tool_calls[slot]["function"]["arguments"] += str(partial)
        elif etype == "content_block_stop":
            idx = event.get("index")
            if type(idx) is int and idx in state._anthropic_blocks:
                blk = state._anthropic_blocks.pop(idx)
                if blk.get("type") == "thinking":
                    state.opaque.setdefault("anthropic_thinking_blocks", []).append(blk)
                elif blk.get("type") == "tool_use":
                    slot = blk["slot"]
                    if not state.tool_calls[slot]["function"]["arguments"]:
                        state.tool_calls[slot]["function"]["arguments"] = "{}"
        elif etype == "message_delta":
            delta = event.get("delta") or {}
            reason = delta.get("stop_reason")
            if reason in {"end_turn", "stop_sequence", "pause_turn"}:
                state.finish_reason = "stop"
            elif reason == "max_tokens":
                state.finish_reason = "length"
            elif reason == "tool_use":
                state.finish_reason = "tool_calls"
            elif reason == "refusal":
                state.refusal_seen = True
                state.finish_reason = "content_filter"
            elif reason:
                state.finish_reason = "error"
        elif etype == "message_stop":
            state.saw_done = True
        return emitted

    def parse_models(self, body: bytes) -> dict[str, Any]:
        try:
            rows = json.loads(body).get("data")
        except (ValueError, AttributeError):
            raise ProtocolError("服务返回的模型列表格式不兼容，请使用自定义型号") from None
        if not isinstance(rows, list):
            raise ProtocolError("服务返回的模型列表格式不兼容，请使用自定义型号")
        metadata = []
        for row in rows:
            if not isinstance(row, dict) or not isinstance(row.get("id"), str) or not 0 < len(row["id"]) <= 200 or any(ord(c) < 32 for c in row["id"]):
                continue
            item: dict[str, Any] = {"id": row["id"], "name": str(row.get("display_name") or row.get("name") or row["id"])[:200]}
            if type(row.get("max_input_tokens")) is int and row["max_input_tokens"] > 0:
                item["context_window"] = row["max_input_tokens"]
            elif type(row.get("context_window")) is int and row["context_window"] > 0:
                item["context_window"] = row["context_window"]
            if type(row.get("max_tokens")) is int and row["max_tokens"] > 0:
                item["max_output_tokens"] = row["max_tokens"]
            elif type(row.get("max_output_tokens")) is int and row["max_output_tokens"] > 0:
                item["max_output_tokens"] = row["max_output_tokens"]
            if isinstance(row.get("capabilities"), dict):
                item["capabilities"] = row["capabilities"]
            metadata.append(item)
        models = sorted({r["id"] for r in metadata})[:200]
        if not models:
            raise ProtocolError("该密钥没有可选模型，请核对服务开通情况或使用自定义型号")
        return {"models": models, "metadata": metadata[:200]}


class GeminiGenerateContentAdapter(WireAdapter):
    protocol = "gemini_generate_content"

    def stream_url(self, base_url: str, model: str) -> str:
        clean_model = validate_gemini_model(model)
        return f"{self.normalize_base_url(base_url)}/v1beta/models/{clean_model}:streamGenerateContent?alt=sse"

    def models_url(self, base_url: str) -> str:
        return f"{self.normalize_base_url(base_url)}/v1beta/models"

    def headers(self, api_key: str) -> dict[str, str]:
        return {"x-goog-api-key": api_key}

    def encode(
        self,
        *,
        config: dict[str, Any],
        messages: list[dict[str, Any]],
        max_tokens: int | None,
        effort: str,
        tools: list[dict[str, Any]] | None = None,
        api_key: str = "",
        base_url: str = "",
        strip_thinking: bool = False,
        context_tokens: int = 8192,
        input_tokens: int = 0,
    ) -> EncodedRequest:
        cap = match_model_capability(config) or {}
        eff_cap = effort_capability(config)
        if cap:
            strategy = str(cap.get("effort_strategy") or "none")
        elif eff_cap.get("source") != "unknown" and eff_cap.get("control") != "none":
            strategy = "gemini_budget"
        else:
            strategy = "none"
        effective_effort, effort_note = _resolve_effective_effort(config, effort, strip_thinking=strip_thinking)
        effort_sent: Any = None

        system_parts: list[str] = []
        contents: list[dict[str, Any]] = []
        call_name_by_id: dict[str, str] = {}
        synthetic_call_ids: set[str] = set()
        idx = 0
        while idx < len(messages):
            msg = messages[idx]
            role = msg.get("role")
            if role == "system":
                text = msg.get("content") or ""
                if isinstance(text, str) and text:
                    system_parts.append(text)
                idx += 1
            elif role == "user":
                content = msg.get("content")
                parts = []
                if isinstance(content, list):
                    for part in content:
                        if part.get("type") == "image_url":
                            mime, b64 = _split_data_image((part.get("image_url") or {}).get("url", ""))
                            parts.append({"inlineData": {"mimeType": mime, "data": b64}})
                        else:
                            parts.append({"text": str(part.get("text") or "")})
                else:
                    parts.append({"text": str(content or "")})
                contents.append({"role": "user", "parts": parts})
                idx += 1
            elif role == "assistant":
                for call in msg.get("tool_calls", ()):
                    cid = str(call.get("id") or "")
                    cname = str((call.get("function") or {}).get("name") or "")
                    if cid and cname:
                        call_name_by_id[cid] = cname
                opaque = msg.get("_opaque") or {}
                for synth_id in opaque.get("gemini_synthetic_call_ids", ()):
                    if isinstance(synth_id, str) and synth_id:
                        synthetic_call_ids.add(synth_id)
                raw_parts = opaque.get("gemini_model_parts")
                if isinstance(raw_parts, list) and raw_parts:
                    contents.append({"role": "model", "parts": copy.deepcopy(raw_parts)})
                else:
                    parts = []
                    text = msg.get("content") or ""
                    if text:
                        parts.append({"text": str(text)})
                    for call in msg.get("tool_calls", ()):
                        fn = call.get("function") or {}
                        raw_args = fn.get("arguments") or "{}"
                        try:
                            parsed_args = json.loads(raw_args) if isinstance(raw_args, str) else raw_args
                        except ValueError:
                            parsed_args = {}
                        if not isinstance(parsed_args, dict):
                            parsed_args = {}
                        fc: dict[str, Any] = {"name": str(fn.get("name") or ""), "args": parsed_args}
                        if call.get("id") and str(call["id"]) not in synthetic_call_ids:
                            fc["id"] = str(call["id"])
                        parts.append({"functionCall": fc})
                    contents.append({"role": "model", "parts": parts or [{"text": ""}]})
                idx += 1
            elif role == "tool":
                resp_parts = []
                while idx < len(messages) and messages[idx].get("role") == "tool":
                    tmsg = messages[idx]
                    cid = str(tmsg.get("tool_call_id") or "")
                    cname = call_name_by_id.get(cid, "product_operation")
                    raw_out = tmsg.get("content") or ""
                    try:
                        parsed_out = json.loads(raw_out) if isinstance(raw_out, str) else raw_out
                    except ValueError:
                        parsed_out = {"result": str(raw_out)}
                    if not isinstance(parsed_out, dict):
                        parsed_out = {"result": parsed_out}
                    fr: dict[str, Any] = {"name": cname, "response": parsed_out}
                    if cid and cid not in synthetic_call_ids:
                        fr["id"] = cid
                    resp_parts.append({"functionResponse": fr})
                    idx += 1
                contents.append({"role": "user", "parts": resp_parts})
            else:
                idx += 1

        gen_cfg: dict[str, Any] = {}
        if max_tokens is not None:
            gen_cfg["maxOutputTokens"] = int(max_tokens)

        if not strip_thinking and strategy != "none":
            if strategy == "gemini_level":
                if effective_effort in EFFORT_LEVELS:
                    gen_cfg["thinkingConfig"] = {"thinkingLevel": effective_effort, "includeThoughts": True}
                    effort_sent = effective_effort
                elif effective_effort == "auto":
                    gen_cfg["thinkingConfig"] = {"includeThoughts": True}
                    effort_sent = "auto"
            elif strategy == "gemini_budget":
                if effective_effort == "off" and eff_cap.get("can_disable", False):
                    gen_cfg["thinkingConfig"] = {"thinkingBudget": 0}
                    effort_sent = 0
                elif effective_effort in EFFORT_LEVELS:
                    budget = BUDGET_BY_EFFORT[effective_effort]
                    gen_cfg["thinkingConfig"] = {"thinkingBudget": budget, "includeThoughts": True}
                    effort_sent = budget
                elif effective_effort == "auto":
                    gen_cfg["thinkingConfig"] = {"includeThoughts": True}
                    effort_sent = "auto"

        payload: dict[str, Any] = {"contents": contents}
        if system_parts:
            payload["systemInstruction"] = {"parts": [{"text": "\n\n".join(system_parts)}]}
        if gen_cfg:
            payload["generationConfig"] = gen_cfg

        if tools:
            decls = []
            for tool in tools:
                fn = tool.get("function") or {}
                decls.append({
                    "name": fn.get("name", ""),
                    "description": fn.get("description", ""),
                    "parameters": _filter_gemini_schema(fn.get("parameters", {"type": "object", "properties": {}})),
                })
            payload["tools"] = [{"functionDeclarations": decls}]

        return EncodedRequest(
            url=self.stream_url(base_url or config.get("base_url", ""), config["model"]),
            headers=self.headers(api_key),
            payload=payload,
            effective_effort=effective_effort,
            effort_sent=effort_sent,
            effort_note=effort_note,
        )

    def decode(self, state: StreamState, event_name: str | None, data: str) -> list[StreamDelta]:
        if data == "[DONE]":
            state.saw_done = True
            return []
        try:
            event = json.loads(data)
        except ValueError as exc:
            raise ProtocolError("模型流式响应格式无效") from exc
        if not isinstance(event, dict):
            raise ProtocolError("模型流式响应格式无效")
        if "error" in event:
            raise self.classify_error(502, json.dumps(event, ensure_ascii=False).encode("utf-8"))
        feedback = event.get("promptFeedback") or {}
        if isinstance(feedback, dict) and feedback.get("blockReason"):
            state.refusal_seen = True
            state.finish_reason = "content_filter"
            return []
        candidates = event.get("candidates") or []
        if not candidates:
            return []
        cand = candidates[0] or {}
        content = cand.get("content") or {}
        parts = content.get("parts") or []
        emitted: list[StreamDelta] = []
        for part in parts:
            if not isinstance(part, dict):
                continue
            state.opaque.setdefault("gemini_model_parts", []).append(copy.deepcopy(part))
            if part.get("thought") is True and isinstance(part.get("text"), str):
                piece = part["text"]
                if piece:
                    state.reasoning += piece
                    emitted.append(StreamDelta(channel="reasoning", text=piece))
            elif isinstance(part.get("text"), str) and not part.get("thought"):
                piece = part["text"]
                if piece:
                    state.content += piece
                    emitted.append(StreamDelta(channel="answer", text=piece))
            if isinstance(part.get("functionCall"), dict):
                fc = part["functionCall"]
                slot = len(state.tool_calls)
                raw_wire_id = fc.get("id")
                has_wire_id = isinstance(raw_wire_id, str) and bool(raw_wire_id)
                call_id = raw_wire_id if has_wire_id else f"gemini-call-{slot}"
                if not has_wire_id:
                    state.opaque.setdefault("gemini_synthetic_call_ids", []).append(call_id)
                args_obj = fc.get("args") if isinstance(fc.get("args"), dict) else {}
                state.tool_calls[slot] = {
                    "id": call_id,
                    "type": "function",
                    "function": {
                        "name": str(fc.get("name") or ""),
                        "arguments": json.dumps(args_obj, ensure_ascii=False, separators=(",", ":")),
                    },
                }
        raw_finish = cand.get("finishReason")
        if raw_finish:
            if raw_finish == "STOP":
                state.finish_reason = "tool_calls" if state.tool_calls else "stop"
            elif raw_finish == "MAX_TOKENS":
                state.finish_reason = "length"
            elif raw_finish in {"SAFETY", "RECITATION", "PROHIBITED_CONTENT", "BLOCKLIST", "SPII"}:
                state.refusal_seen = True
                state.finish_reason = "content_filter"
            else:
                state.finish_reason = "error"
        return emitted

    def parse_models(self, body: bytes) -> dict[str, Any]:
        try:
            rows = json.loads(body).get("models")
        except (ValueError, AttributeError):
            raise ProtocolError("服务返回的模型列表格式不兼容，请使用自定义型号") from None
        if not isinstance(rows, list):
            raise ProtocolError("服务返回的模型列表格式不兼容，请使用自定义型号")
        metadata = []
        for row in rows:
            if not isinstance(row, dict) or not isinstance(row.get("name"), str):
                continue
            methods = row.get("supportedGenerationMethods")
            if isinstance(methods, list) and not any(m in {"generateContent", "streamGenerateContent"} for m in methods):
                continue
            raw_id = row["name"]
            model_id = raw_id[7:] if raw_id.startswith("models/") else raw_id
            if not _GEMINI_MODEL_RE.fullmatch(model_id):
                continue
            item: dict[str, Any] = {
                "id": model_id,
                "name": str(row.get("displayName") or model_id)[:200],
            }
            if type(row.get("inputTokenLimit")) is int and row["inputTokenLimit"] > 0:
                item["context_window"] = row["inputTokenLimit"]
            if type(row.get("outputTokenLimit")) is int and row["outputTokenLimit"] > 0:
                item["max_output_tokens"] = row["outputTokenLimit"]
            if isinstance(row.get("thinking"), bool):
                item["thinking"] = row["thinking"]
            metadata.append(item)
        models = sorted({r["id"] for r in metadata})[:200]
        if not models:
            raise ProtocolError("该密钥没有可选模型，请核对服务开通情况或使用自定义型号")
        return {"models": models, "metadata": metadata[:200]}


class SSEFrameDecoder:
    """Incremental SSE frame decoder supporting CRLF, split chunks, and multi-line data:."""

    def __init__(self) -> None:
        self._buf = bytearray()
        self._event_name: str | None = None
        self._data_lines: list[str] = []

    def feed(self, chunk: bytes) -> list[tuple[str | None, str]]:
        if chunk:
            self._buf.extend(chunk)
        frames: list[tuple[str | None, str]] = []
        while True:
            idx = self._buf.find(b"\n")
            if idx == -1:
                break
            raw_line = bytes(self._buf[:idx])
            del self._buf[: idx + 1]
            if raw_line.endswith(b"\r"):
                raw_line = raw_line[:-1]
            line = raw_line.decode("utf-8", errors="replace")
            frame = self._process_line(line)
            if frame is not None:
                frames.append(frame)
        return frames

    def finish(self) -> list[tuple[str | None, str]]:
        frames: list[tuple[str | None, str]] = []
        if self._buf:
            raw_line = bytes(self._buf)
            self._buf.clear()
            if raw_line.endswith(b"\r"):
                raw_line = raw_line[:-1]
            frame = self._process_line(raw_line.decode("utf-8", errors="replace"))
            if frame is not None:
                frames.append(frame)
        tail = self._flush_frame()
        if tail is not None:
            frames.append(tail)
        return frames

    def _process_line(self, line: str) -> tuple[str | None, str] | None:
        if line == "":
            return self._flush_frame()
        if line.startswith(":"):
            return None
        if line.startswith("event:"):
            self._event_name = line[6:].strip() or None
            return None
        if line.startswith("data:"):
            value = line[5:]
            if value.startswith(" "):
                value = value[1:]
            self._data_lines.append(value)
            return None
        return None

    def _flush_frame(self) -> tuple[str | None, str] | None:
        if not self._data_lines:
            self._event_name = None
            return None
        event_name = self._event_name
        data = "\n".join(self._data_lines)
        self._event_name = None
        self._data_lines = []
        return event_name, data


_ADAPTERS: dict[str, WireAdapter] = {
    "openai_chat": OpenAIChatAdapter(),
    "openai_responses": OpenAIResponsesAdapter(),
    "anthropic_messages": AnthropicMessagesAdapter(),
    "gemini_generate_content": GeminiGenerateContentAdapter(),
}


def adapter_for(protocol: str | None) -> WireAdapter:
    key = str(protocol or "openai_chat")
    if key not in _ADAPTERS:
        raise ProtocolError("不支持的模型协议")
    return _ADAPTERS[key]
