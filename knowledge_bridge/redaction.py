"""Fixed-shape recursive redaction for configuration, diagnostics and audits."""
from __future__ import annotations

import re
from typing import Any

REDACTED = "<sensitive-value-hidden>"
_SENSITIVE_KEYS = (
    "secret", "password", "passphrase", "authorization", "cookie", "csrf",
    "approval_token", "recovery_key", "access_token", "refresh_token",
)
_CLIENT_SECRET = re.compile(r"jiedu-client-v1\.[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+")
_AUTH_HEADER = re.compile(r"(?i)(?:Bearer|JieduClient)\s+[A-Za-z0-9._~+/:=-]+")
_ENV_SECRET_LINE = re.compile(
    r"(?im)^(\s*(?:KNOWLEDGE_BRIDGE_CLIENT_SECRET|AUTHORIZATION|COOKIE|X-JIEDU-CSRF)\s*[=:]\s*).*$"
)
_KV_SECRET_KEYS = (
    r"api[_ -]?key|access[_ -]?token|refresh[_ -]?token|"
    r"client[_ -]?secret|auth[_ -]?token|password|passwd|token|secret"
)
_KV_SECRET_KEY_EXPR = (
    rf"(?:\"(?:{_KV_SECRET_KEYS})\"|'(?:{_KV_SECRET_KEYS})'|\b(?:{_KV_SECRET_KEYS})\b)"
)
SECRET_PATTERNS = [
    re.compile(r"(?i)(authorization\s*:\s*(?:bearer|basic)\s+)[^\s]+"),
    re.compile(
        r"(?i)"
        rf"({_KV_SECRET_KEY_EXPR}\s*(?<![=!<>:])[:=](?!=)\s*)"
        r"(?:\[REDACTED\]|<sensitive-value-hidden>|\"(?:\\[^\r\n]|[^\"\\\r\n])*\"|'(?:\\[^\r\n]|[^'\\\r\n])*'|[^\s,;)\]}]+)"
    ),
    re.compile(r"-----BEGIN (?:RSA |EC |OPENSSH )?PRIVATE KEY-----[\s\S]*?-----END (?:RSA |EC |OPENSSH )?PRIVATE KEY-----"),
]
_SEARCH_AUTH_HEADER = re.compile(
    r"(?i)(authorization\s*:\s*(?:bearer|basic|jieduclient|token|apikey)\s+)(\[REDACTED\]|<sensitive-value-hidden>|[^\s\"'`,;，。；！？）】》」』]+)"
)
_SEARCH_JIEDU_AUTH = re.compile(
    r"(?i)(JieduClient\s+)(\[REDACTED\]|<sensitive-value-hidden>|[^\s\"'`,;，。；！？）】》」』]+:[^\s\"'`,;，。；！？）】》」』]+)"
)
_SEARCH_COOKIE_HEADER = re.compile(
    r"(?im)^(\s*COOKIE\s*:\s*)([A-Za-z0-9_.-]+\s*=\s*[^\s;\r\n]+(?:\s*;\s*[A-Za-z0-9_.-]+\s*=\s*[^\s;\r\n]+)*)\s*$"
)
_SEARCH_ENV_SECRET_LINE = re.compile(
    r"(?im)^(\s*(?:export\s+)?(?:KNOWLEDGE_BRIDGE_CLIENT_SECRET|OPENAI_API_KEY|ANTHROPIC_API_KEY|GEMINI_API_KEY|AWS_SECRET_ACCESS_KEY|X-JIEDU-CSRF)\s*(?<![=!<>:])[:=](?!=)\s*)(\[REDACTED\]|<sensitive-value-hidden>|\"(?:\\[^\r\n]|[^\"\\\r\n])*\"|'(?:\\[^\r\n]|[^'\\\r\n])*'|[^\s\r\n\u3400-\u9fff]+)\s*$"
)
_SEARCH_HIGH_CONFIDENCE_TOKEN = re.compile(
    r"\b(?:sk-(?:proj-|ant-)?[A-Za-z0-9_-]{20,}|gh[pousr]_[A-Za-z0-9]{20,}|github_pat_[A-Za-z0-9_]{20,}|AIza[0-9A-Za-z_-]{30,}|AKIA[0-9A-Z]{16})\b"
)
_SEARCH_KV_SECRET = re.compile(
    r"(?i)"
    rf"({_KV_SECRET_KEY_EXPR}"
    r"\s*(?<![=!<>:])[:=](?!=)\s*)"
    r"(\[REDACTED\]|<sensitive-value-hidden>|[A-Za-z_][A-Za-z0-9_.]*\[[^\]\r\n]*\]"
    r"|\$\{[^\s\r\n}]*\}|\"(?:\\[^\r\n]|[^\"\\\r\n])*\"|'(?:\\[^\r\n]|[^'\\\r\n])*'|[^\s,;)\]}，。；！？）】》」』]+)"
)
_ANGLE_PLACEHOLDER_RE = re.compile(r"^[A-Za-z]{1,48}(?:[-_][A-Za-z]{1,48})*$")
_ANGLE_PLACEHOLDER_WORDS = frozenset({
    "your", "the", "api", "app", "auth", "access", "refresh", "bearer", "basic", "csrf",
    "client", "server", "user", "owner", "account", "service", "bot", "mcp",
    "secret", "password", "passwd", "passphrase", "token", "key", "credential",
    "value", "val", "id", "name", "code",
    "placeholder", "example", "sample", "dummy", "fake", "test", "demo", "mock",
    "redacted", "hidden", "masked", "sensitive", "omitted",
    "here", "none", "null", "empty", "unset", "todo", "tbd", "xxx",
    "replace", "insert", "enter", "env", "var",
    "openai", "anthropic", "gemini", "claude", "github", "aws", "jiedu",
})
_ENV_VAR_REF_RE = re.compile(r"^(?:\$[A-Za-z_][A-Za-z0-9_]*|\$\{[A-Za-z_][A-Za-z0-9_]*\})$")
_NON_SECRET_CODE_TOKENS = frozenset({
    "str", "int", "float", "bool", "bytes", "dict", "list", "set", "tuple", "frozenset",
    "any", "object", "none", "null", "true", "false", "undefined",
    "string", "number", "boolean", "optional", "union", "annotated", "...",
})
_NON_SECRET_GENERIC_TYPES = frozenset({
    "list", "dict", "set", "tuple", "frozenset", "type",
    "sequence", "mapping", "mutablemapping", "mutablesequence", "mutableset",
    "iterable", "iterator", "asynciterable", "asynciterator",
    "callable", "literal", "classvar", "final", "annotated", "optional", "union",
    "collection", "abstractset", "deque", "defaultdict", "counter", "ordereddict",
    "array", "record", "promise", "readonly", "partial", "required", "pick", "omit", "map",
})
_NON_SECRET_CODE_EXPR = re.compile(
    r"^(?:(?:os\.getenv|getenv|field|Field|Header|Query|Body|Cookie|Depends)\(|(?:os\.environ|process\.env|env)(?:\.|\[))"
)


def sensitive_key(key: object) -> bool:
    folded = str(key).casefold()
    return any(marker in folded for marker in _SENSITIVE_KEYS)


def redact_secrets(text: str) -> str:
    """Apply canonical secret-pattern redaction shared by core indexing and passage relocation."""
    for pattern in SECRET_PATTERNS:
        text = pattern.sub(lambda m: (m.group(1) if m.lastindex else "") + "[REDACTED]", text)
    return text


def _is_non_secret_placeholder(raw_value: str) -> bool:
    value = raw_value.strip()
    if not value:
        return True
    quoted = len(value) >= 2 and value[0] == value[-1] and value[0] in {'"', "'"}
    inner = value[1:-1].strip() if quoted else value
    if not inner or inner in {"[REDACTED]", REDACTED}:
        return True
    if inner.startswith("<") and inner.endswith(">"):
        body = inner[1:-1]
        if (
            body
            and len(body) <= 48
            and _ANGLE_PLACEHOLDER_RE.fullmatch(body)
            and all(tok.casefold() in _ANGLE_PLACEHOLDER_WORDS for tok in re.split(r"[-_]", body))
        ):
            return True
        return False
    if inner.startswith(("${", "$")) and not quoted:
        return bool(_ENV_VAR_REF_RE.fullmatch(inner))
    if not quoted:
        if "[" in value:
            base = value.split("[", 1)[0].strip()
            leaf = base.rsplit(".", 1)[-1].casefold()
            if leaf in _NON_SECRET_GENERIC_TYPES:
                return True
        parts = [p.strip().casefold() for p in value.split("|") if p.strip()]
        if parts and all(part in _NON_SECRET_CODE_TOKENS for part in parts):
            return True
        if _NON_SECRET_CODE_EXPR.match(value):
            return True
    return False


def redact_search_text(value: object) -> str:
    """Precision redaction for external MCP search snippets.

    Masks real secrets/credentials/tokens while preserving normal paths,
    ordinary prose, and non-sensitive code snippets (e.g. == comparisons,
    generic type annotations, or env-var lookups). Strictly idempotent.
    """
    text = str(value)
    text = SECRET_PATTERNS[2].sub("[REDACTED]", text)
    text = _CLIENT_SECRET.sub("[REDACTED]", text)
    text = _SEARCH_JIEDU_AUTH.sub(
        lambda m: m.group(0) if _is_non_secret_placeholder(m.group(2)) else m.group(1) + "[REDACTED]",
        text,
    )
    text = _SEARCH_AUTH_HEADER.sub(
        lambda m: m.group(0) if _is_non_secret_placeholder(m.group(2)) else m.group(1) + "[REDACTED]",
        text,
    )
    text = _SEARCH_COOKIE_HEADER.sub(lambda m: m.group(1) + "[REDACTED]", text)
    text = _SEARCH_ENV_SECRET_LINE.sub(
        lambda m: m.group(0) if _is_non_secret_placeholder(m.group(2)) else m.group(1) + "[REDACTED]",
        text,
    )
    text = _SEARCH_HIGH_CONFIDENCE_TOKEN.sub("[REDACTED]", text)
    text = _SEARCH_KV_SECRET.sub(
        lambda m: m.group(0) if _is_non_secret_placeholder(m.group(2)) else m.group(1) + "[REDACTED]",
        text,
    )
    return text


_SEARCH_ITEM_TEXT_FIELDS = (
    "content", "excerpt", "snippet", "text",
    "title", "document_title", "section_title",
)
_SEARCH_CONTEXT_ENTRY_TEXT_FIELDS = (
    "content", "section_title", "title", "document_title",
)


def _redact_context_entry(entry: Any) -> Any:
    if not isinstance(entry, dict):
        return entry
    out = None
    for field in _SEARCH_CONTEXT_ENTRY_TEXT_FIELDS:
        if isinstance(entry.get(field), str):
            if out is None:
                out = dict(entry)
            out[field] = redact_search_text(entry[field])
    return out if out is not None else entry


def _redact_search_item(item: Any) -> Any:
    if not isinstance(item, dict):
        return item
    out = dict(item)
    for field in _SEARCH_ITEM_TEXT_FIELDS:
        if isinstance(out.get(field), str):
            out[field] = redact_search_text(out[field])
    context = out.get("context")
    if isinstance(context, dict):
        ctx = dict(context)
        for key in ("messages", "sections"):
            entries = ctx.get(key)
            if isinstance(entries, list):
                ctx[key] = [_redact_context_entry(entry) for entry in entries]
        out["context"] = ctx
    neighbors = out.get("neighbor_context")
    if isinstance(neighbors, list):
        out["neighbor_context"] = [_redact_context_entry(entry) for entry in neighbors]
    return out


def redact_search_result(payload: Any) -> Any:
    """Redact only text payload fields of external MCP search/state results."""
    if isinstance(payload, list):
        return [_redact_search_item(item) for item in payload]
    if not isinstance(payload, dict):
        return payload
    out = dict(payload)
    if isinstance(out.get("results"), list):
        out["results"] = [_redact_search_item(item) for item in out["results"]]
    if isinstance(out.get("items"), list):
        out["items"] = [_redact_search_item(item) for item in out["items"]]
    for field in _SEARCH_ITEM_TEXT_FIELDS:
        if isinstance(out.get(field), str):
            out[field] = redact_search_text(out[field])
    return out


def redact_text(value: object) -> str:
    text = str(value)
    text = _CLIENT_SECRET.sub(REDACTED, text)
    text = _AUTH_HEADER.sub(REDACTED, text)
    text = _ENV_SECRET_LINE.sub(lambda match: match.group(1) + REDACTED, text)
    return text


def redact(value: Any) -> Any:
    if isinstance(value, dict):
        return {str(key): REDACTED if sensitive_key(key) else redact(item)
                for key, item in value.items()}
    if isinstance(value, list):
        return [redact(item) for item in value]
    if isinstance(value, tuple):
        return tuple(redact(item) for item in value)
    if isinstance(value, str):
        return redact_text(value)
    return value
