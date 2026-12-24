"""Lightweight Markdown-driven Ontology compiler & entity/alias projection.

Public knowledge remains plain readable Markdown; JSON sidecars are rebuildable
derived views. Manual v1 `.jiedu/state/knowledge-entities.json` entries with
`owner_instruction` keep highest priority and are never overwritten by automatic
compilation.
"""
from __future__ import annotations

import copy
import hashlib
import json
import os
import re
import threading
import uuid
from datetime import date, datetime, timezone
from pathlib import Path

FORMAL_ROOTS = ('00_系统', '01_当前状态', '02_项目', '03_知识')
VALID_KINDS = {'project', 'tool', 'topic', 'person', 'system', 'daily_item'}
RELATION_LABELS = {
    'uses': '使用工具',
    'depends_on': '依赖',
    'part_of': '属于',
    'replaces': '替代',
    'superseded_by': '已被替代',
    'related_to': '相关',
}
BASIS_PRIORITY = {
    'owner_confirmed': 3,
    'owner_instruction': 3,
    'declared_frontmatter': 2,
    'wikilink': 1,
}

_ONTOLOGY_LOCK = threading.RLock()
_ONTOLOGY_CACHE: dict[str, tuple[tuple, dict]] = {}


def _stat_sig(path: Path):
    try:
        st = path.stat()
        return (st.st_mtime_ns, st.st_size)
    except OSError:
        return None


def safe_formal_path(value) -> str | None:
    """Validate and normalize a relative path within the four formal roots."""
    if not isinstance(value, str):
        return None
    raw = value.strip().strip('"\'').replace('\\', '/')
    if not raw or ':' in raw or raw.startswith('/'):
        return None
    parts = [p for p in raw.split('/') if p]
    if not parts or any(p in {'.', '..'} or p.startswith('.') for p in parts):
        return None
    if parts[0] not in FORMAL_ROOTS:
        return None
    return '/'.join(parts)


_ISO_DATE_RE = re.compile(r'^(\d{4})-(\d{2})-(\d{2})$', re.ASCII)
_CURRENT_DOCUMENT_ROLES = frozenset({'current_snapshot', 'live_state'})
_HISTORICAL_DOCUMENT_ROLES = frozenset({'history', 'historical_record', 'dated_review'})
_HISTORICAL_SECTION_RE = re.compile(r'历史|旧方案|此前|已被.*取代|暂停点')
_RETROSPECTIVE_HISTORY_QUERY_RE = re.compile(r'以前|当时|历史|最初|早期|20\d{2}-\d{2}-\d{2}')


def parse_iso_date(value) -> date | None:
    """Strictly parse a pure YYYY-MM-DD calendar date; return None on invalid input."""
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    if not isinstance(value, str):
        return None
    match = _ISO_DATE_RE.fullmatch(value.strip())
    if not match:
        return None
    try:
        return date(int(match.group(1)), int(match.group(2)), int(match.group(3)))
    except ValueError:
        return None


def normalize_as_of_date(as_of: date | str | None = None) -> date:
    """Validate and resolve optional as_of reference date to a calendar date."""
    if as_of is None:
        return date.today()
    parsed = parse_iso_date(as_of)
    if parsed is None:
        raise ValueError(f'无效的参考日期：{as_of!r}')
    return parsed


def _has_validity_value(value) -> bool:
    if value is None:
        return False
    if isinstance(value, (list, dict)):
        return bool(value)
    if isinstance(value, str):
        return bool(value.strip())
    return True


def evaluate_validity_window(valid_from, valid_until, *, as_of: date | str | None = None) -> str:
    """Evaluate closed pure-date interval [valid_from, valid_until] against query date.

    Returns one of: 'active', 'future', 'expired', 'invalid'.
    """
    query_date = normalize_as_of_date(as_of)

    has_from = _has_validity_value(valid_from)
    has_until = _has_validity_value(valid_until)
    d_from = parse_iso_date(valid_from) if has_from else None
    d_until = parse_iso_date(valid_until) if has_until else None

    if (has_from and d_from is None) or (has_until and d_until is None):
        return 'invalid'
    if d_from is not None and d_until is not None and d_from > d_until:
        return 'invalid'
    if d_from is not None and query_date < d_from:
        return 'future'
    if d_until is not None and query_date > d_until:
        return 'expired'
    return 'active'


def resolve_temporal_status(
    meta: dict | None,
    *,
    declared_role: str | None = None,
    scope: str = 'formal',
    section_title: str = '',
    has_superseded_by: bool = False,
    as_of: date | str | None = None,
) -> str:
    """Unified temporal_status resolver shared by passage_search and retrieval."""
    info = meta if isinstance(meta, dict) else {}
    raw_role = declared_role if declared_role is not None else info.get('document_role') or ''
    role = str(raw_role).strip().casefold()
    if not role and scope in {'evidence', 'workspace'}:
        role = 'source'
    superseded = bool(has_superseded_by or info.get('superseded_by') or info.get('被取代'))
    window = evaluate_validity_window(info.get('valid_from'), info.get('valid_until'), as_of=as_of)

    if window == 'expired':
        return 'historical_explicit'
    if superseded or role in _HISTORICAL_DOCUMENT_ROLES or bool(_HISTORICAL_SECTION_RE.search(section_title or '')):
        return 'historical_explicit'
    if window in {'future', 'invalid'}:
        return 'source_record' if role in {'source', 'evidence'} else 'unspecified'
    if role in _CURRENT_DOCUMENT_ROLES:
        return 'current_authoritative'
    if role in {'source', 'evidence'}:
        return 'source_record'
    return 'unspecified'


def normalize_page_role(relative: str, document_role: str | None) -> str:
    name = Path(relative).name
    role = (document_role or '').strip().casefold()
    if name == '当前状态.md' or role in {'current_snapshot', 'live_state'}:
        return 'live_state'
    if name == '演进历史.md' or role == 'evolution_log':
        return 'evolution_log'
    if role == 'historical_record':
        return 'historical_record'
    return 'knowledge'


def relation_label(relation: str | None) -> str:
    key = str(relation or 'related_to').strip()
    return RELATION_LABELS.get(key, key or '相关')


_STRING_LIST_KEYS = frozenset({
    'triggers', '触发词', '触发条件',
    'applies_when', '适用条件', '适用场景',
    'not_when', '不适用条件', '排除条件', '不适用场景',
    'aliases', '别名',
    'supersedes', '取代',
})


class _QuotedStr(str):
    """String scalar parsed from paired YAML quotes; never re-split on delimiters."""


def _strip_yaml_comment(text: str) -> str:
    """Strip an unquoted trailing YAML comment (# preceded by start or whitespace)."""
    quote: str | None = None
    escaped = False
    for idx, ch in enumerate(text):
        if escaped:
            escaped = False
            continue
        if quote == '"' and ch == '\\':
            escaped = True
            continue
        if quote is not None:
            if ch == quote:
                quote = None
            continue
        if ch in {'"', "'"}:
            quote = ch
        elif ch == '#' and (idx == 0 or text[idx - 1] in {' ', '\t'}):
            return text[:idx].rstrip()
    return text.rstrip()


def _is_quoted_scalar(val: str) -> bool:
    s = val.strip()
    if len(s) < 2 or s[0] not in {'"', "'"}:
        return False
    quote = s[0]
    idx = 1
    while idx < len(s):
        ch = s[idx]
        if quote == '"' and ch == '\\':
            idx += 2
            continue
        if quote == "'" and ch == "'" and idx + 1 < len(s) and s[idx + 1] == "'":
            idx += 2
            continue
        if ch == quote:
            return idx == len(s) - 1
        idx += 1
    return False


def _strip_quotes(val: str) -> str:
    s = val.strip()
    if _is_quoted_scalar(s):
        quote = s[0]
        inner = s[1:-1]
        if quote == '"':
            inner = inner.replace('\\"', '"').replace('\\\\', '\\')
        else:
            inner = inner.replace("''", "'")
        return inner.strip()
    return s


def _parse_inline_dict(text: str) -> dict | None:
    s = _strip_yaml_comment(text).strip()
    if not (s.startswith('{') and s.endswith('}')):
        return None
    inner = s[1:-1].strip()
    if not inner:
        return {}
    out = {}
    for part in inner.split(','):
        if ':' not in part:
            continue
        k, v = part.split(':', 1)
        out[_strip_quotes(k)] = _strip_quotes(v)
    return out


def _parse_inline_list(text: str) -> list:
    s = _strip_yaml_comment(text).strip()
    if not (s.startswith('[') and s.endswith(']')):
        return []
    inner = s[1:-1].strip()
    if not inner:
        return []
    items = []
    buf: list[str] = []
    quote: str | None = None
    escaped = False
    for ch in inner:
        if escaped:
            buf.append(ch)
            escaped = False
            continue
        if quote == '"' and ch == '\\':
            buf.append(ch)
            escaped = True
            continue
        if quote is not None:
            buf.append(ch)
            if ch == quote:
                quote = None
            continue
        if ch in {'"', "'"}:
            quote = ch
            buf.append(ch)
        elif ch == ',':
            v = _strip_quotes(''.join(buf))
            if v:
                items.append(v)
            buf = []
        else:
            buf.append(ch)
    if buf:
        v = _strip_quotes(''.join(buf))
        if v:
            items.append(v)
    return items


def _parse_block_scalar_header(val: str) -> tuple[str, str, int | None] | None:
    """Parse YAML block scalar indicator such as |, |-, |+, >, >-, >+, |2, >-2."""
    if not val or val[0] not in {'|', '>'}:
        return None
    style = val[0]
    chomp = ''
    explicit_indent: int | None = None
    for ch in val[1:]:
        if ch in {'+', '-'} and not chomp:
            chomp = ch
        elif ch in '123456789' and explicit_indent is None:
            explicit_indent = int(ch)
        else:
            return None
    return style, chomp, explicit_indent


def _read_block_scalar(
    lines: list[str],
    idx: int,
    parent_indent: int,
    style: str,
    chomp: str,
    explicit_indent: int | None,
) -> tuple[str, int]:
    """Read a YAML literal (|) or folded (>) block scalar starting at lines[idx]."""
    block_indent: int | None = (parent_indent + explicit_indent) if explicit_indent is not None else None
    if block_indent is None:
        probe = idx
        while probe < len(lines) and not lines[probe].strip():
            probe += 1
        if probe < len(lines):
            first_indent = len(lines[probe]) - len(lines[probe].lstrip(' \t'))
            if first_indent > parent_indent:
                block_indent = first_indent
    if block_indent is None:
        empty_count = 0
        while idx < len(lines) and not lines[idx].strip():
            empty_count += 1
            idx += 1
        return ('\n' * empty_count) if chomp == '+' else '', idx

    collected: list[tuple[str, bool]] = []
    while idx < len(lines):
        line = lines[idx]
        if not line.strip():
            extra = line[block_indent:] if (style == '|' and len(line) > block_indent) else ''
            collected.append((extra, not bool(extra)))
            idx += 1
            continue
        indent = len(line) - len(line.lstrip(' \t'))
        if indent < block_indent:
            break
        collected.append((line[block_indent:], False))
        idx += 1

    trailing_empty = 0
    while trailing_empty < len(collected) and collected[len(collected) - 1 - trailing_empty][1]:
        trailing_empty += 1
    content_lines = collected[:len(collected) - trailing_empty]
    if not content_lines:
        return ('\n' * trailing_empty) if chomp == '+' else '', idx

    if style == '|':
        body_text = '\n'.join(text for text, _ in content_lines)
    else:
        out: list[str] = []
        prev_kind: str | None = None
        empty_count = 0
        for text, is_empty in content_lines:
            if is_empty:
                empty_count += 1
                continue
            cur_kind = 'more' if text.startswith((' ', '\t')) else 'normal'
            if prev_kind is None:
                out.append(('\n' * empty_count) + text)
            elif prev_kind == 'normal' and cur_kind == 'normal':
                out.append((' ' if empty_count == 0 else ('\n' * empty_count)) + text)
            else:
                out.append(('\n' * (empty_count + 1)) + text)
            prev_kind = cur_kind
            empty_count = 0
        body_text = ''.join(out)

    if chomp == '-':
        return body_text, idx
    if chomp == '+':
        return body_text + ('\n' * (1 + trailing_empty)), idx
    return body_text + '\n', idx


def parse_frontmatter(text: str) -> tuple[dict, str]:
    """Lightweight, deterministic YAML frontmatter parser (no PyYAML required)."""
    match = re.match(r'\A\ufeff?---\r?\n(.*?)\r?\n---(?:\r?\n|$)', text, re.S)
    if not match:
        return {}, text
    body = text[match.end():]
    lines = match.group(1).splitlines()
    meta: dict = {}
    idx = 0
    while idx < len(lines):
        raw_line = lines[idx]
        stripped = raw_line.strip()
        if not stripped or stripped.startswith('#'):
            idx += 1
            continue
        if ':' not in raw_line or raw_line.startswith((' ', '\t', '-')):
            idx += 1
            continue
        key, rest = raw_line.split(':', 1)
        key = key.strip()
        val = _strip_yaml_comment(rest).strip()
        idx += 1
        if val:
            block_header = _parse_block_scalar_header(val)
            if block_header is not None:
                style, chomp, explicit_indent = block_header
                scalar, idx = _read_block_scalar(lines, idx, 0, style, chomp, explicit_indent)
                meta[key] = scalar
            elif val.startswith('[') and val.endswith(']'):
                meta[key] = _parse_inline_list(val)
            elif val.startswith('{') and val.endswith('}'):
                meta[key] = _parse_inline_dict(val) or {}
            elif _is_quoted_scalar(val):
                meta[key] = _QuotedStr(_strip_quotes(val))
            else:
                meta[key] = _strip_quotes(val)
            continue
        # Block list / simple list of dicts under key:
        items = []
        while idx < len(lines):
            sub = lines[idx]
            sub_stripped = sub.strip()
            if not sub_stripped or sub_stripped.startswith('#'):
                idx += 1
                continue
            indent = len(sub) - len(sub.lstrip(' \t'))
            if indent == 0 and not sub_stripped.startswith('-'):
                break
            if sub_stripped.startswith('-'):
                after_dash = _strip_yaml_comment(sub_stripped[1:]).strip()
                idx += 1
                item_block = _parse_block_scalar_header(after_dash)
                if item_block is not None:
                    style, chomp, explicit_indent = item_block
                    scalar, idx = _read_block_scalar(lines, idx, indent, style, chomp, explicit_indent)
                    cleaned = scalar.strip() if key in _STRING_LIST_KEYS else scalar
                    if cleaned or key not in _STRING_LIST_KEYS:
                        items.append(cleaned)
                    continue
                if key in _STRING_LIST_KEYS:
                    cleaned = _strip_quotes(after_dash)
                    if cleaned:
                        items.append(cleaned)
                    continue
                if not after_dash:
                    # Dict starting on subsequent indented lines
                    entry = {}
                    while idx < len(lines):
                        nxt = lines[idx]
                        nxt_s = nxt.strip()
                        if not nxt_s or nxt_s.startswith('#'):
                            idx += 1
                            continue
                        nxt_indent = len(nxt) - len(nxt.lstrip(' \t'))
                        if nxt_indent <= indent or nxt_s.startswith('-'):
                            break
                        if ':' in nxt_s:
                            ek, ev = nxt_s.split(':', 1)
                            entry[ek.strip()] = _strip_quotes(_strip_yaml_comment(ev))
                        idx += 1
                    if entry:
                        items.append(entry)
                elif after_dash.startswith('{') and after_dash.endswith('}'):
                    parsed_dict = _parse_inline_dict(after_dash)
                    if parsed_dict:
                        items.append(parsed_dict)
                elif ':' in after_dash and not after_dash.startswith(('"', "'")):
                    ek, ev = after_dash.split(':', 1)
                    entry = {ek.strip(): _strip_quotes(ev)}
                    while idx < len(lines):
                        nxt = lines[idx]
                        nxt_s = nxt.strip()
                        if not nxt_s or nxt_s.startswith('#'):
                            idx += 1
                            continue
                        nxt_indent = len(nxt) - len(nxt.lstrip(' \t'))
                        if nxt_indent <= indent or nxt_s.startswith('-'):
                            break
                        if ':' in nxt_s:
                            nk, nv = nxt_s.split(':', 1)
                            entry[nk.strip()] = _strip_quotes(_strip_yaml_comment(nv))
                        idx += 1
                    items.append(entry)
                else:
                    items.append(_strip_quotes(after_dash))
            else:
                break
        meta[key] = items
    return meta, body


def _pick(meta: dict, *keys):
    for k in keys:
        if k in meta and meta[k] not in (None, ''):
            return meta[k]
    return None


def _as_str_list(value) -> list[str]:
    if value is None:
        return []
    if isinstance(value, list):
        out = []
        for item in value:
            if isinstance(item, str) and item.strip():
                out.append(str(item).strip())
        return out
    if isinstance(value, _QuotedStr):
        text = str(value).strip()
        return [text] if text else []
    if isinstance(value, str):
        return [p.strip() for p in re.split(r'[,，、]', value) if p.strip()]
    return []


def _normalize_str_list(value, *, split_scalar: bool = False) -> list[str]:
    """Normalize YAML scalar/inline-list/block-list into a deduplicated list[str]."""
    raw_items: list[str] = []
    if isinstance(value, list):
        for item in value:
            if isinstance(item, str):
                text = str(item).strip()
                if text:
                    raw_items.append(text)
    elif isinstance(value, _QuotedStr):
        text = str(value).strip()
        if text:
            raw_items.append(text)
    elif isinstance(value, str):
        text = value.strip()
        if text:
            if split_scalar:
                raw_items.extend(p.strip() for p in re.split(r'[,，、]', text) if p.strip())
            else:
                raw_items.append(text)
    deduped: list[str] = []
    seen: set[str] = set()
    for item in raw_items:
        key = item.casefold()
        if key not in seen:
            seen.add(key)
            deduped.append(item)
    return deduped


def _merge_str_lists(*groups: list[str]) -> list[str]:
    out: list[str] = []
    seen: set[str] = set()
    for group in groups:
        for item in group or ():
            if not isinstance(item, str):
                continue
            cleaned = item.strip()
            if not cleaned:
                continue
            key = cleaned.casefold()
            if key not in seen:
                seen.add(key)
                out.append(cleaned)
    return out


def _phrase_matches_query(phrase: str, query: str) -> bool:
    """Deterministic phrase match with ASCII word-boundary protection against false positives."""
    p = str(phrase or '').strip()
    q = str(query or '').strip()
    if len(p) < 2 or not q:
        return False
    prefix = r'(?<![A-Za-z0-9_])' if p[0].isascii() and (p[0].isalnum() or p[0] == '_') else ''
    suffix = r'(?![A-Za-z0-9_])' if p[-1].isascii() and (p[-1].isalnum() or p[-1] == '_') else ''
    if prefix or suffix:
        return bool(re.search(prefix + re.escape(p) + suffix, q, re.IGNORECASE))
    return p.casefold() in q.casefold()


def _infer_kind(relative: str, declared: str | None) -> str:
    if isinstance(declared, str) and declared.strip().casefold() in VALID_KINDS:
        return declared.strip().casefold()
    first = Path(relative).parts[0] if Path(relative).parts else ''
    if first == '02_项目':
        return 'project'
    if first in {'00_系统', '01_当前状态'}:
        return 'system'
    return 'topic'


def _formal_md_files(root: Path) -> list[tuple[Path, str, tuple[int, int]]]:
    rows = []
    resolved_root = root.resolve()
    for top in FORMAL_ROOTS:
        base = root / top
        if not base.is_dir():
            continue
        for path in base.rglob('*.md'):
            if path.is_symlink():
                continue
            try:
                rel = path.resolve().relative_to(resolved_root).as_posix()
            except ValueError:
                continue
            parts = rel.split('/')
            if any(p.startswith('.') for p in parts):
                continue
            sig = _stat_sig(path)
            if sig is None or sig[1] > 1024 * 1024:
                continue
            rows.append((path, rel, sig))
    rows.sort(key=lambda r: r[1])
    return rows


def _merge_edges(existing: list[dict], incoming: list[dict]) -> list[dict]:
    by_key: dict[str, dict] = {}
    for edge in list(existing) + list(incoming):
        if not isinstance(edge, dict):
            continue
        name = str(edge.get('name') or '').strip()
        path = edge.get('path')
        if path is not None and (not isinstance(path, str) or not path.casefold().endswith('.md')):
            path = None
        if not name and not path:
            continue
        key = str(path).casefold() if path else ('name:' + name.casefold())
        prio = BASIS_PRIORITY.get(str(edge.get('basis') or ''), 0)
        prev = by_key.get(key)
        if prev is None or prio > BASIS_PRIORITY.get(str(prev.get('basis') or ''), 0):
            item = {
                'name': name or Path(path).stem,
                'path': path,
                'relation': str(edge.get('relation') or 'related_to'),
                'relation_label': relation_label(edge.get('relation')),
                'basis': str(edge.get('basis') or 'declared_frontmatter'),
                'note': edge.get('note') or None,
            }
            if edge.get('group'):
                item['group'] = edge['group']
            by_key[key] = item
    return list(by_key.values())


class KnowledgeEntities:
    def __init__(self, context):
        self.context = context
        self.root = Path(context.root)
        self.path = self.root / '.jiedu/state/knowledge-entities.json'
        self.ontology_cache_path = self.root / '.jiedu/state/knowledge-ontology.json'
        self.entities: list[dict] = []
        self.documents: dict[str, dict] = {}
        self._load_or_compile()

    def _load_manual_v1(self) -> list[dict]:
        try:
            if not self.path.is_file() or self.path.stat().st_size > 262144:
                return []
            data = json.loads(self.path.read_text('utf-8-sig'))
            if data.get('schema_version') != 1 or data.get('workspace_id') != getattr(self.context, 'workspace_id', None):
                return []
            rows = data.get('entities', [])
            if not isinstance(rows, list) or len(rows) > 500:
                return []
            ids = set()
            aliases = set()
            paths = set()
            valid = []
            for row in rows:
                if not isinstance(row, dict) or not row.get('entity_id') or not row.get('name'):
                    return []
                if row['entity_id'] in ids:
                    return []
                names = [row['name'], *row.get('aliases', [])]
                if any(not isinstance(n, str) or not n or len(n) > 160 for n in names):
                    return []
                if aliases.intersection(n.casefold() for n in names):
                    return []
                for prefix in row.get('paths', []):
                    norm = safe_formal_path(prefix)
                    if not norm or norm in paths:
                        return []
                    paths.add(norm)
                ids.add(row['entity_id'])
                aliases.update(n.casefold() for n in names)
                item = copy.deepcopy(row)
                item['_manual'] = True
                valid.append(item)
            return valid
        except (OSError, ValueError, TypeError, AttributeError):
            return []

    def _compile(self, md_files: list[tuple[Path, str, tuple[int, int]]]) -> dict:
        manual_rows = self._load_manual_v1()
        entities: list[dict] = []
        by_id: dict[str, dict] = {}
        by_name: dict[str, dict] = {}

        for row in manual_rows:
            entry = copy.deepcopy(row)
            entry.setdefault('aliases', [])
            entry.setdefault('paths', [])
            entry.setdefault('phases', [])
            entry.setdefault('supersedes', [])
            entry.setdefault('related', [])
            entry.setdefault('triggers', [])
            entry.setdefault('applies_when', [])
            entry.setdefault('not_when', [])
            entry.setdefault('canonical_state', None)
            entry.setdefault('superseded_by', None)
            # Mark any manual related edges as owner_confirmed
            norm_rel = []
            for rel in entry.get('related') or []:
                if isinstance(rel, dict):
                    t_path = safe_formal_path(rel.get('path') or rel.get('target'))
                    if t_path and not (t_path.casefold().endswith('.md') and (self.root / t_path).is_file()):
                        t_path = None
                    t_name = str(rel.get('name') or (Path(t_path).stem if t_path else rel.get('target') or '')).strip()
                    if t_name or t_path:
                        norm_rel.append({
                            'name': t_name,
                            'path': t_path,
                            'relation': str(rel.get('relation') or 'related_to'),
                            'relation_label': relation_label(rel.get('relation')),
                            'basis': str(rel.get('basis') or 'owner_confirmed'),
                            'note': rel.get('note') or None,
                        })
            entry['related'] = norm_rel
            entities.append(entry)
            by_id[entry['entity_id']] = entry
            for n in [entry['name'], *entry['aliases']]:
                by_name[n.casefold()] = entry

        # Pass 1: parse formal Markdown frontmatter & headings
        parsed_docs: dict[str, dict] = {}
        stem_to_paths: dict[str, list[str]] = {}
        for path, rel, _ in md_files:
            try:
                text = path.read_text('utf-8-sig', errors='replace')
            except OSError:
                continue
            fm, body = parse_frontmatter(text)
            raw_doc_role = _pick(fm, 'document_role', '文档角色')
            if raw_doc_role == '旧路径兼容指引':
                continue
            heading_m = re.search(r'^#\s+(.+)', body, re.M)
            title = heading_m.group(1).strip() if heading_m else path.stem
            page_role = normalize_page_role(rel, raw_doc_role)

            decl_eid = _pick(fm, 'entity_id', '实体ID')
            decl_ename = _pick(fm, 'entity_name', 'name', '实体名', '名称')
            decl_kind = _pick(fm, 'kind', 'type', '类型')
            decl_aliases = _as_str_list(_pick(fm, 'aliases', '别名'))
            decl_canonical = safe_formal_path(_pick(fm, 'canonical_state', '当前状态页'))
            if decl_canonical is None and page_role == 'live_state':
                decl_canonical = rel
            decl_supersedes = [p for p in (safe_formal_path(x) for x in _as_str_list(_pick(fm, 'supersedes', '取代'))) if p and p.casefold() != rel.casefold()]
            decl_sup_by = safe_formal_path(_pick(fm, 'superseded_by', '被取代'))
            if decl_sup_by and decl_sup_by.casefold() == rel.casefold():
                decl_sup_by = None
            decl_sup_reason = _pick(fm, 'superseded_reason', '取代原因')
            raw_related = _pick(fm, 'related', '关联')
            if isinstance(raw_related, str):
                raw_related = [raw_related]
            elif not isinstance(raw_related, list):
                raw_related = []

            is_knowledge_doc = rel.startswith('03_知识/')
            doc_triggers = _normalize_str_list(_pick(fm, 'triggers', '触发词', '触发条件'), split_scalar=True) if is_knowledge_doc else []
            doc_applies_when = _normalize_str_list(_pick(fm, 'applies_when', '适用条件', '适用场景'), split_scalar=False) if is_knowledge_doc else []
            doc_not_when = _normalize_str_list(_pick(fm, 'not_when', '不适用条件', '排除条件', '不适用场景'), split_scalar=False) if is_knowledge_doc else []

            wikilinks = re.findall(r'(?<!!)\[\[([^\]\n]+)\]\]', body)
            doc = {
                'path': rel,
                'title': title,
                'page_role': page_role,
                'document_role': raw_doc_role,
                'canonical_state': decl_canonical,
                'supersedes': decl_supersedes,
                'superseded_by_path': decl_sup_by,
                'superseded_reason': str(decl_sup_reason).strip() if decl_sup_reason else None,
                'raw_related': raw_related,
                'wikilinks': wikilinks,
                'decl_eid': str(decl_eid).strip() if decl_eid else None,
                'decl_ename': str(decl_ename).strip() if decl_ename else None,
                'decl_kind': str(decl_kind).strip() if decl_kind else None,
                'decl_aliases': decl_aliases,
                'triggers': doc_triggers,
                'applies_when': doc_applies_when,
                'not_when': doc_not_when,
                'entity_id': None,
            }
            parsed_docs[rel] = doc
            stem_to_paths.setdefault(path.stem.casefold(), []).append(rel)

        # Pass 2: bind documents to manual or compiled entities
        def find_manual_by_path(rel_path: str) -> dict | None:
            hits = [e for e in entities if any(rel_path == p or rel_path.startswith(p.rstrip('/') + '/') for p in e.get('paths', []))]
            return hits[0] if len(hits) == 1 else None

        for rel, doc in parsed_docs.items():
            parts = Path(rel).parts
            target_entity = None
            if doc['decl_eid'] and doc['decl_eid'] in by_id:
                target_entity = by_id[doc['decl_eid']]
            if target_entity is None and doc['decl_ename'] and doc['decl_ename'].casefold() in by_name:
                target_entity = by_name[doc['decl_ename'].casefold()]
            if target_entity is None:
                target_entity = find_manual_by_path(rel)

            # Create compiled entity when declared in frontmatter or project folder has live_state
            if target_entity is None and (doc['decl_eid'] or doc['decl_ename'] or (parts[0] == '02_项目' and len(parts) >= 3)):
                inferred_name = doc['decl_ename'] or (parts[1] if parts[0] == '02_项目' and len(parts) >= 3 else doc['title'])
                existing_by_name = by_name.get(inferred_name.casefold())
                if existing_by_name is not None:
                    target_entity = existing_by_name
                else:
                    eid = doc['decl_eid'] or ('md-' + hashlib.sha256(f'{parts[0]}:{inferred_name}'.encode('utf-8')).hexdigest()[:16])
                    default_path = f'02_项目/{parts[1]}' if parts[0] == '02_项目' and len(parts) >= 3 else rel
                    target_entity = {
                        'entity_id': eid,
                        'name': inferred_name,
                        'kind': _infer_kind(rel, doc['decl_kind']),
                        'aliases': [],
                        'paths': [default_path],
                        'phases': [],
                        'relationship_note': None,
                        'canonical_state': None,
                        'supersedes': [],
                        'superseded_by': None,
                        'related': [],
                        'triggers': [],
                        'applies_when': [],
                        'not_when': [],
                        '_manual': False,
                        '_source': rel,
                    }
                    entities.append(target_entity)
                    by_id[eid] = target_entity
                    by_name[inferred_name.casefold()] = target_entity

            if target_entity is not None:
                doc['entity_id'] = target_entity['entity_id']
                # Never overwrite manual name/kind/owner_confirmed current_state
                if not target_entity.get('_manual') and doc['decl_kind']:
                    target_entity['kind'] = _infer_kind(rel, doc['decl_kind'])
                # Add non-colliding aliases
                existing_aliases = {n.casefold() for n in [target_entity['name'], *target_entity.get('aliases', [])]}
                for alias in doc['decl_aliases']:
                    cf = alias.casefold()
                    if cf not in existing_aliases and cf not in by_name:
                        target_entity.setdefault('aliases', []).append(alias)
                        existing_aliases.add(cf)
                        by_name[cf] = target_entity
                # Add path if not already covered by an existing prefix
                if not any(rel == p or rel.startswith(p.rstrip('/') + '/') for p in target_entity.get('paths', [])):
                    target_entity.setdefault('paths', []).append(rel)
                if doc['canonical_state'] and not target_entity.get('canonical_state'):
                    target_entity['canonical_state'] = doc['canonical_state']
                if doc['supersedes']:
                    merged_sup = list(dict.fromkeys([*target_entity.get('supersedes', []), *doc['supersedes']]))
                    target_entity['supersedes'] = merged_sup
                if doc['triggers']:
                    target_entity['triggers'] = _merge_str_lists(target_entity.get('triggers', []), doc['triggers'])
                if doc['applies_when']:
                    target_entity['applies_when'] = _merge_str_lists(target_entity.get('applies_when', []), doc['applies_when'])
                if doc['not_when']:
                    target_entity['not_when'] = _merge_str_lists(target_entity.get('not_when', []), doc['not_when'])

        # Helper to resolve a target string (path or entity name/alias or unique stem)
        # Returns (display_name, existing_md_path_or_None, group_name_or_None)
        parsed_docs_ci: dict[str, str] = {}
        for rel_key in parsed_docs:
            parsed_docs_ci.setdefault(rel_key.casefold(), rel_key)

        def _existing_md(cand: str | None) -> str | None:
            if not cand or not cand.casefold().endswith('.md'):
                return None
            if cand in parsed_docs:
                return cand
            ci_hit = parsed_docs_ci.get(cand.casefold())
            if ci_hit:
                return ci_hit
            return cand if (self.root / cand).is_file() else None

        def resolve_ref(raw_ref: str, *, allow_ambiguous_name: bool = False) -> tuple[str | None, str | None, str | None]:
            if not isinstance(raw_ref, str) or not raw_ref.strip():
                return None, None, None
            clean = raw_ref.strip().split('|', 1)[0].split('#', 1)[0].strip()
            if not clean:
                return None, None, None
            # 1. Explicit safe formal path
            cand_path = safe_formal_path(clean)
            if cand_path:
                if cand_path in parsed_docs:
                    return parsed_docs[cand_path]['title'], cand_path, None
                ci_hit = parsed_docs_ci.get(cand_path.casefold())
                if ci_hit:
                    return parsed_docs[ci_hit]['title'], ci_hit, None
                if not cand_path.casefold().endswith('.md'):
                    with_md = cand_path + '.md'
                    if with_md in parsed_docs:
                        return parsed_docs[with_md]['title'], with_md, None
                    ci_md = parsed_docs_ci.get(with_md.casefold())
                    if ci_md:
                        return parsed_docs[ci_md]['title'], ci_md, None
                if cand_path.casefold().endswith('.md') and (self.root / cand_path).is_file():
                    return Path(cand_path).stem, cand_path, None
                # Valid formal prefix matching an entity: only set path if canonical_state is a real .md file
                ent = find_manual_by_path(cand_path)
                if ent:
                    md_path = _existing_md(ent.get('canonical_state'))
                    return ent['name'], md_path, ent['name']
                return None, None, None
            # 2. Exact entity name/alias
            ent = by_name.get(clean.casefold())
            if ent:
                md_path = _existing_md(ent.get('canonical_state'))
                if md_path is None:
                    for ep in ent.get('paths') or []:
                        md_path = _existing_md(ep)
                        if md_path:
                            break
                return ent['name'], md_path, ent['name']
            # 3. Unique formal file stem
            stem_key = clean[:-3].casefold() if clean.casefold().endswith('.md') else clean.casefold()
            hits = stem_to_paths.get(stem_key, [])
            if len(hits) == 1:
                return parsed_docs[hits[0]]['title'], hits[0], None
            return (clean, None, None) if allow_ambiguous_name else (None, None, None)

        # Pass 3: resolve superseded_by, declared related, and [[wikilink]] edges
        documents: dict[str, dict] = {}
        for rel, doc in parsed_docs.items():
            sup_by_obj = None
            if doc['superseded_by_path'] and doc['superseded_by_path'].casefold() != rel.casefold():
                raw_target = doc['superseded_by_path']
                if raw_target in parsed_docs:
                    target_p = raw_target
                else:
                    target_p = parsed_docs_ci.get(raw_target.casefold(), raw_target)
                if target_p.casefold() != rel.casefold():
                    target_doc = parsed_docs.get(target_p)
                    sup_by_obj = {
                        'path': target_p,
                        'title': target_doc['title'] if target_doc else Path(target_p).stem,
                        'reason': doc['superseded_reason'],
                    }

            doc_edges: list[dict] = []
            # Declared frontmatter related
            for item in doc['raw_related']:
                if isinstance(item, str):
                    t_name, t_path, t_group = resolve_ref(item, allow_ambiguous_name=False)
                    if not t_name and not t_path:
                        continue
                    if t_path and t_path == rel:
                        continue
                    edge = {
                        'name': t_name or Path(t_path).stem,
                        'path': t_path,
                        'relation': 'related_to',
                        'relation_label': relation_label('related_to'),
                        'basis': 'declared_frontmatter',
                        'note': None,
                    }
                    if t_group:
                        edge['group'] = t_group
                    doc_edges.append(edge)
                elif isinstance(item, dict):
                    raw_target = item.get('target') or item.get('path') or item.get('name') or ''
                    t_name, t_path, t_group = resolve_ref(str(raw_target), allow_ambiguous_name=False)
                    if not t_name and not t_path:
                        continue
                    if t_path and t_path == rel:
                        continue
                    rel_kind = str(item.get('relation') or 'related_to').strip()
                    basis = str(item.get('basis') or 'declared_frontmatter').strip()
                    if basis not in BASIS_PRIORITY:
                        basis = 'declared_frontmatter'
                    edge = {
                        'name': t_name or Path(t_path).stem,
                        'path': t_path,
                        'relation': rel_kind,
                        'relation_label': relation_label(rel_kind),
                        'basis': basis,
                        'note': str(item.get('note')).strip() if item.get('note') else None,
                    }
                    if t_group:
                        edge['group'] = t_group
                    doc_edges.append(edge)

            # Low-priority [[wikilink]] edges (only uniquely resolved formal targets)
            for link in doc['wikilinks']:
                t_name, t_path, t_group = resolve_ref(link, allow_ambiguous_name=False)
                if not t_name and not t_path:
                    continue
                if t_path and t_path == rel:
                    continue
                edge = {
                    'name': t_name or Path(t_path).stem,
                    'path': t_path,
                    'relation': 'related_to',
                    'relation_label': relation_label('related_to'),
                    'basis': 'wikilink',
                    'note': None,
                }
                if t_group:
                    edge['group'] = t_group
                doc_edges.append(edge)

            merged_doc_edges = _merge_edges([], doc_edges)
            documents[rel] = {
                'path': rel,
                'title': doc['title'],
                'entity_id': doc['entity_id'],
                'page_role': doc['page_role'],
                'document_role': doc['document_role'],
                'canonical_state': doc['canonical_state'],
                'supersedes': doc['supersedes'],
                'superseded_by': sup_by_obj,
                'related': merged_doc_edges,
                'triggers': list(doc['triggers']),
                'applies_when': list(doc['applies_when']),
                'not_when': list(doc['not_when']),
            }

            if doc['entity_id'] and doc['entity_id'] in by_id:
                ent = by_id[doc['entity_id']]
                ent['related'] = _merge_edges(ent.get('related', []), merged_doc_edges)
                # Only a live_state/canonical_state page may declare the entity itself superseded
                if sup_by_obj and doc['page_role'] == 'live_state' and sup_by_obj['path'] != ent.get('canonical_state'):
                    ent['superseded_by'] = sup_by_obj

        return {'entities': entities, 'documents': documents}

    def _load_or_compile(self):
        ws_key = str(self.root.resolve())
        md_files = _formal_md_files(self.root)
        sig = (
            getattr(self.context, 'workspace_id', None),
            _stat_sig(self.path),
            tuple((rel, f_sig) for _, rel, f_sig in md_files),
        )
        with _ONTOLOGY_LOCK:
            hit = _ONTOLOGY_CACHE.get(ws_key)
            if hit and hit[0] == sig:
                self.entities = copy.deepcopy(hit[1]['entities'])
                self.documents = copy.deepcopy(hit[1]['documents'])
                self._sync_documents_ci()
                return
        compiled = self._compile(md_files)
        with _ONTOLOGY_LOCK:
            if len(_ONTOLOGY_CACHE) > 64:
                _ONTOLOGY_CACHE.clear()
            _ONTOLOGY_CACHE[ws_key] = (sig, copy.deepcopy(compiled))
        self.entities = compiled['entities']
        self.documents = compiled['documents']
        self._sync_documents_ci()

    def _sync_documents_ci(self) -> None:
        ci: dict[str, str] = {}
        for rel in self.documents:
            ci.setdefault(rel.casefold(), rel)
        self._documents_ci = ci

    def get_document(self, path: str | None) -> dict | None:
        if not path:
            return None
        norm = safe_formal_path(str(path)) or str(path).replace('\\', '/')
        doc = self.documents.get(norm)
        if doc is not None:
            return doc
        canonical = getattr(self, '_documents_ci', {}).get(norm.casefold())
        if canonical is not None:
            return self.documents.get(canonical)
        return None

    def rebuild(self, *, write_cache: bool = True) -> dict:
        """Deterministically recompile formal Markdown Ontology and optionally write v2 sidecar."""
        ws_key = str(self.root.resolve())
        with _ONTOLOGY_LOCK:
            _ONTOLOGY_CACHE.pop(ws_key, None)
        md_files = _formal_md_files(self.root)
        compiled = self._compile(md_files)
        self.entities = compiled['entities']
        self.documents = compiled['documents']
        self._sync_documents_ci()
        payload = {
            'schema_version': 2,
            'workspace_id': getattr(self.context, 'workspace_id', None),
            'compiled_at': datetime.now(timezone.utc).isoformat(),
            'rebuildable': True,
            'entities': [{k: v for k, v in e.items() if not k.startswith('_')} for e in self.entities],
            'documents': self.documents,
        }
        if write_cache:
            self.ontology_cache_path.parent.mkdir(parents=True, exist_ok=True)
            tmp = self.ontology_cache_path.with_name(f'.{self.ontology_cache_path.name}.{uuid.uuid4().hex}.tmp')
            tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + '\n', 'utf-8')
            os.replace(tmp, self.ontology_cache_path)
        sig = (
            getattr(self.context, 'workspace_id', None),
            _stat_sig(self.path),
            tuple((rel, f_sig) for _, rel, f_sig in md_files),
        )
        with _ONTOLOGY_LOCK:
            _ONTOLOGY_CACHE[ws_key] = (sig, copy.deepcopy(compiled))
        return {'entity_count': len(self.entities), 'document_count': len(self.documents), 'cache_path': str(self.ontology_cache_path)}

    def resolve(self, name=None, path=None):
        if name:
            cf = str(name).casefold()
            rows = [r for r in self.entities if cf in [n.casefold() for n in [r['name'], *r.get('aliases', [])]]]
            if len(rows) == 1:
                return rows[0]
            if len(rows) > 1:
                return None
        if path:
            norm = safe_formal_path(str(path)) or str(path).replace('\\', '/')
            doc = self.get_document(norm)
            if doc and doc.get('entity_id'):
                ent = next((r for r in self.entities if r['entity_id'] == doc['entity_id']), None)
                if ent:
                    return ent
            norm_cf = norm.casefold()
            rows = [r for r in self.entities if any(norm_cf == p.casefold() or norm_cf.startswith(p.rstrip('/').casefold() + '/') for p in r.get('paths', []))]
            return rows[0] if len(rows) == 1 else None
        return None

    def mentioned(self, text):
        text_s = str(text or '')
        if not text_s:
            return None
        rows = [r for r in self.entities if any(n and n in text_s for n in [r['name'], *r.get('aliases', [])])]
        if len(rows) == 1:
            return rows[0]
        if len(rows) > 1:
            # Prefer longest exact alias match
            scored = sorted(
                rows,
                key=lambda r: max((len(n) for n in [r['name'], *r.get('aliases', [])] if n in text_s), default=0),
                reverse=True,
            )
            best_len = max((len(n) for n in [scored[0]['name'], *scored[0].get('aliases', [])] if n in text_s), default=0)
            second_len = max((len(n) for n in [scored[1]['name'], *scored[1].get('aliases', [])] if n in text_s), default=0)
            if best_len > second_len:
                return scored[0]
        return None

    def document_info(self, path: str | None) -> dict:
        norm = safe_formal_path(str(path or '')) or str(path or '').replace('\\', '/')
        doc = self.get_document(norm)
        if doc:
            return copy.deepcopy(doc)
        return {
            'path': norm,
            'title': Path(norm).stem if norm else '',
            'entity_id': None,
            'page_role': normalize_page_role(norm, None) if norm else 'knowledge',
            'document_role': None,
            'canonical_state': None,
            'supersedes': [],
            'superseded_by': None,
            'related': [],
            'triggers': [],
            'applies_when': [],
            'not_when': [],
        }

    def evaluate_document_conditions(self, path: str | None, query: str | None = None) -> dict:
        """Deterministically evaluate optional triggers/applies_when/not_when against query."""
        norm = safe_formal_path(str(path or '')) or str(path or '').replace('\\', '/')
        doc = self.get_document(norm) or {}
        triggers = list(doc.get('triggers') or [])
        applies_when = list(doc.get('applies_when') or [])
        not_when = list(doc.get('not_when') or [])
        q = str(query or '').strip()
        matched_triggers = [t for t in triggers if q and _phrase_matches_query(t, q)]
        matched_applies_when = [c for c in applies_when if q and _phrase_matches_query(c, q)]
        matched_not_when = [c for c in not_when if q and _phrase_matches_query(c, q)]
        excluded = bool(matched_not_when)
        if excluded:
            status = 'excluded_by_not_when'
        elif matched_applies_when:
            status = 'applicable'
        elif matched_triggers:
            status = 'triggered'
        elif triggers or applies_when or not_when:
            status = 'unmatched'
        else:
            status = 'unconditional'
        return {
            'triggers': triggers,
            'applies_when': applies_when,
            'not_when': not_when,
            'matched_triggers': matched_triggers,
            'matched_applies_when': matched_applies_when,
            'matched_not_when': matched_not_when,
            'excluded_by_not_when': excluded,
            'status': status,
        }

    def _evaluate_triggers(self, query: str | None) -> tuple[list[str], list[dict], list[dict]]:
        q = str(query or '').strip()
        if not q:
            return [], [], []
        triggered_paths: list[str] = []
        triggered_docs: list[dict] = []
        suppressed_triggers: list[dict] = []
        for rel in sorted(self.documents.keys()):
            if not rel.startswith('03_知识/'):
                continue
            doc = self.documents[rel]
            if doc.get('superseded_by'):
                continue
            if not doc.get('triggers'):
                continue
            cond = self.evaluate_document_conditions(rel, q)
            if not cond['matched_triggers']:
                continue
            if cond['excluded_by_not_when']:
                suppressed_triggers.append({
                    'path': rel,
                    'title': doc['title'],
                    'matched_triggers': cond['matched_triggers'],
                    'applies_when': cond['applies_when'],
                    'not_when': cond['not_when'],
                    'matched_not_when': cond['matched_not_when'],
                    'excluded_by_not_when': True,
                })
                continue
            triggered_paths.append(rel)
            triggered_docs.append({
                'path': rel,
                'title': doc['title'],
                'matched_triggers': cond['matched_triggers'],
                'applies_when': cond['applies_when'],
                'matched_applies_when': cond['matched_applies_when'],
                'not_when': cond['not_when'],
                'excluded_by_not_when': False,
            })
        return triggered_paths, triggered_docs, suppressed_triggers

    def expand_routing(self, *, project: str | None = None, query: str | None = None) -> dict:
        triggered_paths, triggered_docs, suppressed_triggers = self._evaluate_triggers(query)
        entity = (self.resolve(name=project) if project else None) or (self.mentioned(query) if query else None)
        if not entity:
            return {
                'matched_entity': None,
                'expanded_aliases': [],
                'expanded_paths': [],
                'one_hop_paths': [],
                'triggered_paths': triggered_paths,
                'triggered_docs': triggered_docs,
                'suppressed_triggers': suppressed_triggers,
            }
        aliases = list(dict.fromkeys([entity['name'], *entity.get('aliases', [])]))
        paths = list(dict.fromkeys(p for p in entity.get('paths', []) if p))
        if entity.get('canonical_state') and entity['canonical_state'] not in paths:
            paths.append(entity['canonical_state'])
        one_hop = []
        for edge in entity.get('related') or []:
            ep = edge.get('path')
            if ep and ep not in paths and ep not in one_hop:
                one_hop.append(ep)
        return {
            'matched_entity': {
                'entity_id': entity['entity_id'],
                'name': entity['name'],
                'kind': entity.get('kind', 'project'),
                'canonical_state': entity.get('canonical_state'),
            },
            'expanded_aliases': aliases,
            'expanded_paths': paths,
            'one_hop_paths': one_hop,
            'triggered_paths': triggered_paths,
            'triggered_docs': triggered_docs,
            'suppressed_triggers': suppressed_triggers,
        }

    def public(self, row):
        current = row.get('current_state') or {}
        confirmed = current.get('basis') == 'owner_instruction' and bool(current.get('confirmed_at')) and bool(current.get('source_reference'))
        return {
            'entity_id': row['entity_id'],
            'name': row['name'],
            'kind': row.get('kind', 'project'),
            'aliases': list(row.get('aliases', [])),
            'paths': list(row.get('paths', [])),
            'phases': list(row.get('phases', [])),
            'relationship_note': row.get('relationship_note'),
            'status': current.get('text') if confirmed else '最近状态待核实',
            'status_basis': 'owner_confirmed' if confirmed else 'unknown',
            'confirmed_at': current.get('confirmed_at') if confirmed else None,
            'state_source': current.get('source_reference') if confirmed else None,
            'source': '.jiedu/state/knowledge-entities.json' if row.get('_manual') else (row.get('canonical_state') or row.get('_source') or '.jiedu/state/knowledge-ontology.json'),
            'canonical_state': row.get('canonical_state'),
            'superseded_by': copy.deepcopy(row.get('superseded_by')),
            'supersedes': list(row.get('supersedes', [])),
            'related': copy.deepcopy(row.get('related', [])),
            'triggers': list(row.get('triggers', [])),
            'applies_when': list(row.get('applies_when', [])),
            'not_when': list(row.get('not_when', [])),
        }

    def detail(self, name):
        row = self.resolve(name=name)
        if not row:
            return None
        result = self.public(row)
        return {
            **result,
            'project': row['name'],
            'requested_name': name,
            'summary': result['status'],
            'current_state': result['status'],
            'overview': row.get('relationship_note') or '',
            'overview_source': result['source'],
            'updated_at': result['confirmed_at'],
            'entity_projection': True,
            'historical_paths': list(row.get('paths', [])),
            'implemented': None,
            'unfinished': None,
            'blocked': None,
            'next_step': None,
        }


def facts(text):
    """Declared historical date only; mtime and updated are never event dates."""
    meta, body = parse_frontmatter(text)
    date = meta.get('valid_from') or meta.get('date')
    if not isinstance(date, str) or not re.fullmatch(r'\d{4}-\d{2}-\d{2}(?:T.*)?', date):
        date = None
    doc_role = meta.get('document_role')
    if not isinstance(doc_role, str):
        doc_role = None
    return {
        'fact_date': date,
        'document_role': doc_role,
        'temporal_label': '历史记录 · ' + date[:10] if date else '记录时间待核实',
        'body': body.strip(),
    }
