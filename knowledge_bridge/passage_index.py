"""SQLite FTS5 custom 2-gram recall index for all four retrieval scopes.

Core invariant: FTS5 is strictly a candidate-recall accelerator. Passage text,
scoring, byte coordinates, and answer contracts are always reread and computed
from source files by ``passage_search.search()``.
"""
from __future__ import annotations

import codecs
import hashlib
import json
import logging
import os
import re
import sqlite3
import threading
import time
import uuid
from pathlib import Path
from typing import Iterable, Sequence

from filelock import FileLock

from .index_gate import _atomic_json
from .passage_search import MAX_FILE_BYTES, STOP, _spread_order, file_version, metadata, passages

SCHEMA_VERSION = "passages-fts5-v1"
ANALYZER_VERSION = "cjk-2gram-latin-v1"
SCOPES = ("formal", "evidence", "workspace", "inbox")
FTS_TABLES = {
    "formal": "fts_formal",
    "evidence": "fts_evidence",
    "workspace": "fts_workspace",
    "inbox": "fts_inbox",
}
DEFAULT_FTS_FILE_LIMIT = 64
DEFAULT_READ_TIMEOUT_MS = 200
MAX_FTS_QUERY_CLAUSES = 32
MAX_FTS_PASSAGE_SCAN = 8192

_CJK_RUN_RE = re.compile(r"[\u3400-\u9fff]+")
_LATIN_TOKEN_RE = re.compile(r"[a-z0-9]+(?:[._+-][a-z0-9]+)*")
_LATIN_SPLIT_RE = re.compile(r"[._+-]+")
_COMBINED_TOKEN_RE = re.compile(r"[\u3400-\u9fff]+|[a-z0-9]+(?:[._+-][a-z0-9]+)*")
_STOP_BY_LEN = tuple(sorted(STOP, key=len, reverse=True))
_STOP_SPLIT_RE = re.compile("|".join(re.escape(w) for w in _STOP_BY_LEN)) if _STOP_BY_LEN else None

_SUPPORT_LOCK = threading.Lock()
_FTS5_SUPPORTED_CACHE: tuple[bool, str | None] | None = None
_WRITE_LOCK = threading.RLock()
_LOGGER = logging.getLogger(__name__)


def index_db_path(context) -> Path:
    """Resolve ``<ws>/.jiedu/index/passages-v1.sqlite3`` at runtime without using index_root()."""
    indices = getattr(context, "indices", None)
    base = Path(indices) if indices is not None else Path(context.root) / ".jiedu" / "index"
    return base / "passages-v1.sqlite3"


def queue_path(context) -> Path:
    queues = getattr(context, "queues", None)
    base = Path(queues) if queues is not None else Path(context.root) / ".jiedu" / "queue"
    return base / "passage-updates.json"


def _root_hash(context) -> str:
    return hashlib.sha256(str(Path(context.root).resolve()).encode("utf-8")).hexdigest()[:32]


def _stat_sig(st: os.stat_result) -> str:
    return f"{st.st_dev}:{st.st_ino}:{st.st_size}:{st.st_mtime_ns}:{st.st_ctime_ns}"


def index_engine_mode() -> str:
    """Read ``search.index_engine`` setting (``auto`` or ``off``); env var may override for ops/tests."""
    env = os.environ.get("KNOWLEDGE_BRIDGE_SEARCH_INDEX_ENGINE")
    if env is not None:
        cleaned = env.strip().casefold()
        if cleaned in {"auto", "off"}:
            return cleaned
    try:
        from .bridge_settings import load_settings
        mode = str((load_settings().get("search") or {}).get("index_engine") or "auto").strip().casefold()
        return "off" if mode == "off" else "auto"
    except Exception:
        return "auto"


def fts5_supported() -> tuple[bool, str | None]:
    """Check SQLite >= 3.43 and FTS5 contentless_delete=1 support once per process."""
    global _FTS5_SUPPORTED_CACHE
    with _SUPPORT_LOCK:
        if _FTS5_SUPPORTED_CACHE is not None:
            return _FTS5_SUPPORTED_CACHE
        if sqlite3.sqlite_version_info < (3, 43, 0):
            _FTS5_SUPPORTED_CACHE = (False, "sqlite_version_below_3_43")
            return _FTS5_SUPPORTED_CACHE
        conn = None
        try:
            conn = sqlite3.connect(":memory:")
            conn.execute(
                "CREATE VIRTUAL TABLE _fts_probe USING fts5("
                "title, section, body, content='', contentless_delete=1, "
                "tokenize=\"unicode61 remove_diacritics 0 tokenchars '._+-'\")"
            )
            conn.execute("INSERT INTO _fts_probe(rowid, title, section, body) VALUES (1, 'a', 'b', 'c')")
            conn.execute("DELETE FROM _fts_probe WHERE rowid = 1")
            _FTS5_SUPPORTED_CACHE = (True, None)
        except sqlite3.Error:
            _FTS5_SUPPORTED_CACHE = (False, "sqlite_fts5_unsupported")
        finally:
            if conn is not None:
                conn.close()
        return _FTS5_SUPPORTED_CACHE


def index_tokens(text: str) -> str:
    """Index-side tokenizer: CJK 2-grams + trailing char; Latin/version whole token + split subtokens."""
    if not text:
        return ""
    out: list[str] = []
    for match in _COMBINED_TOKEN_RE.finditer(text.casefold()):
        chunk = match.group(0)
        first = chunk[0]
        if "\u3400" <= first <= "\u9fff":
            length = len(chunk)
            if length == 1:
                out.append(chunk)
            else:
                for i in range(length - 1):
                    out.append(chunk[i:i + 2])
                out.append(chunk[-1])
        else:
            out.append(chunk)
            if any(sep in chunk for sep in "._+-"):
                for part in _LATIN_SPLIT_RE.split(chunk):
                    if part and part != chunk:
                        out.append(part)
    return " ".join(out)


def _fts_quote(token: str) -> str:
    return '"' + token.replace('"', '""') + '"'


def _fts_phrase(tokens: Sequence[str]) -> str:
    return '"' + " ".join(t.replace('"', '""') for t in tokens if t) + '"'


def _cjk_query_clauses(run: str) -> tuple[list[str], list[str], list[str]]:
    """Build query-side CJK FTS5 clauses without trailing single-char suffixes.

    Returns ``(strong_phrases, strong_grams, soft_clauses)``.
    - Length 1: single-char prefix ``"x"*``.
    - Length 2..6: contiguous 2-gram phrase (never split by internal STOP words).
    - Length > 6: keep 2..16 stopword-split phrases for BM25 boosting, AND always
      add 2-grams extracted from the unsplit original ``run`` (filtering STOP when
      strong grams exist). Never emit single-char wildcard ``"x"*`` fragments left
      over from stopword splitting.
    """
    length = len(run)
    if length == 1:
        clause = _fts_quote(run) + "*"
        return ([], [], [clause]) if run in STOP else ([clause], [], [])
    if length <= 6:
        phrase = _fts_phrase([run[i:i + 2] for i in range(length - 1)])
        return ([], [], [phrase]) if run in STOP else ([phrase], [], [])
    strong_phrases: list[str] = []
    strong_grams: list[str] = []
    soft_clauses: list[str] = []
    segments = [seg for seg in (_STOP_SPLIT_RE.split(run) if _STOP_SPLIT_RE else [run]) if seg]
    for seg in segments:
        slen = len(seg)
        if slen < 2:
            # Never emit noisy single-char wildcards ("实"*) from stopword-split remnants.
            continue
        if slen <= 16 and seg not in STOP:
            strong_phrases.append(_fts_phrase([seg[i:i + 2] for i in range(slen - 1)]))
    raw_grams = [run[i:i + 2] for i in range(length - 1)]
    non_stop_grams = list(dict.fromkeys(_fts_quote(g) for g in raw_grams if g not in STOP))
    stop_grams = list(dict.fromkeys(_fts_quote(g) for g in raw_grams if g in STOP))
    if non_stop_grams:
        strong_grams.extend(non_stop_grams)
    if stop_grams:
        soft_clauses.extend(stop_grams)
    if not strong_phrases and not strong_grams and not soft_clauses:
        soft_clauses.extend(list(dict.fromkeys(_fts_quote(g) for g in raw_grams)))
    return strong_phrases, strong_grams, soft_clauses


def build_fts_query(
    query: str,
    *,
    extra_terms: Sequence[str] = (),
    max_clauses: int = MAX_FTS_QUERY_CLAUSES,
) -> dict:
    """Compile a user query into a safe, injection-proof FTS5 MATCH expression.

    Query-side invariants:
    - Never appends trailing single characters for CJK or split subtokens for Latin/versions.
    - Every token/phrase is strictly double-quote escaped so FTS5 operators and
      punctuation (``, *, ^, (), :, -, +, NOT, OR, AND, NEAR``) never raise OperationalError.
    - Stop words are downgraded only: ignored when strong clauses exist, used when
      the query consists solely of stop words.
    """
    strong_latin: list[str] = []
    strong_phrases: list[str] = []
    strong_grams: list[str] = []
    soft_clauses: list[str] = []

    for match in _COMBINED_TOKEN_RE.finditer((query or "").casefold()):
        chunk = match.group(0)
        if "\u3400" <= chunk[0] <= "\u9fff":
            sp, sg, sc = _cjk_query_clauses(chunk)
            strong_phrases.extend(sp)
            strong_grams.extend(sg)
            soft_clauses.extend(sc)
        else:
            strong_latin.append(_fts_quote(chunk))

    alias_clauses: list[str] = []
    for extra in extra_terms or ():
        for match in _COMBINED_TOKEN_RE.finditer(str(extra or "").casefold()):
            chunk = match.group(0)
            if "\u3400" <= chunk[0] <= "\u9fff":
                sp, sg, _ = _cjk_query_clauses(chunk)
                alias_clauses.extend(sp)
                alias_clauses.extend(sg)
            else:
                alias_clauses.append(_fts_quote(chunk))

    buckets = [
        _spread_order(list(dict.fromkeys(strong_latin))),
        _spread_order(list(dict.fromkeys(strong_phrases))),
        _spread_order(list(dict.fromkeys(strong_grams))),
        _spread_order(list(dict.fromkeys(alias_clauses))),
    ]
    strong: list[str] = []
    max_len = max((len(b) for b in buckets), default=0)
    for idx in range(max_len):
        for bucket in buckets:
            if idx < len(bucket):
                strong.append(bucket[idx])
    strong = list(dict.fromkeys(strong))
    soft = _spread_order(list(dict.fromkeys(soft_clauses)))

    cap = max(1, int(max_clauses))
    chosen = strong[:cap] if strong else soft[:cap]
    return {
        "match": " OR ".join(chosen) if chosen else None,
        "clauses": chosen,
        "used_soft_fallback": bool(not strong and chosen),
    }


def _is_safe_plain_path(context, scope: str, path: Path) -> str | None:
    """Return normalized relative posix path only for non-hidden, non-protected, in-scope .md files."""
    if scope not in FTS_TABLES:
        return None
    try:
        if path.is_symlink() or path.suffix.casefold() != ".md":
            return None
        resolved_root = Path(context.root).resolve()
        resolved = path.resolve()
        relative = resolved.relative_to(resolved_root).as_posix()
    except (OSError, ValueError):
        return None
    parts = relative.split("/")
    if not parts:
        return None
    if any(part.casefold() == ".jiedu" or part.casefold() == "protected" and parts[0].casefold() == ".jiedu" for part in parts):
        return None
    if any(part.startswith(".") for part in parts):
        return None
    from .search_scopes import EXCLUDED_PARTS, RESERVED_ROOTS
    if any(part.casefold() in EXCLUDED_PARTS for part in parts[:-1]):
        return None
    first = parts[0]
    if scope == "formal":
        if first not in {"00_系统", "01_当前状态", "02_项目", "03_知识"}:
            return None
    elif scope == "evidence":
        if first != "90_原始档案":
            return None
    elif scope == "inbox":
        if first != "99_收件箱":
            return None
    elif scope == "workspace":
        if first.casefold() in {name.casefold() for name in RESERVED_ROOTS}:
            return None
    return relative


def _scope_for_relative(relative: str) -> str | None:
    if not isinstance(relative, str):
        return None
    raw = relative.replace("\\", "/")
    if not raw or raw.startswith("/") or raw.endswith("/") or ":" in raw or "//" in raw:
        return None
    parts = raw.split("/")
    if not parts or any(part in {"", ".", ".."} or part.startswith(".") for part in parts):
        return None
    from .search_scopes import EXCLUDED_PARTS, RESERVED_ROOTS
    if any(part.casefold() in EXCLUDED_PARTS for part in parts[:-1]):
        return None
    first = parts[0]
    if first in {"00_系统", "01_当前状态", "02_项目", "03_知识"}:
        return "formal"
    if first == "90_原始档案":
        return "evidence"
    if first == "99_收件箱":
        return "inbox"
    if first.casefold() not in {name.casefold() for name in RESERVED_ROOTS}:
        return "workspace"
    return None


def _is_evidence_short_shell(context, path: Path) -> bool:
    try:
        from .knowledge_wiki import _is_short_shell, _locate_session_metadata
        located = _locate_session_metadata(context, path)
        if not located:
            return False
        manifest_path, messages_path = located
        manifest = json.loads(manifest_path.read_text("utf-8-sig"))
        if not isinstance(manifest, dict):
            return False
        return bool(_is_short_shell(path, manifest, messages_path))
    except (OSError, ValueError, UnicodeError):
        return False


def _remove_db_files(db_path: Path) -> None:
    for suffix in ("", "-journal", "-wal", "-shm"):
        candidate = db_path.with_name(db_path.name + suffix)
        try:
            candidate.unlink(missing_ok=True)
        except OSError:
            pass


def _init_schema(conn: sqlite3.Connection, context) -> None:
    conn.execute("PRAGMA journal_mode=DELETE")
    conn.execute("PRAGMA synchronous=NORMAL")
    conn.execute("PRAGMA busy_timeout=2000")
    conn.execute("BEGIN IMMEDIATE")
    try:
        conn.execute(
            "CREATE TABLE IF NOT EXISTS meta("
            "schema TEXT NOT NULL, "
            "analyzer TEXT NOT NULL, "
            "workspace_id TEXT, "
            "root_hash TEXT NOT NULL)"
        )
        conn.execute(
            "CREATE TABLE IF NOT EXISTS files("
            "id INTEGER PRIMARY KEY, "
            "scope TEXT NOT NULL, "
            "path TEXT NOT NULL, "
            "stat_sig TEXT NOT NULL, "
            "sha256 TEXT NOT NULL, "
            "kind TEXT NOT NULL, "
            "shell INTEGER NOT NULL DEFAULT 0, "
            "state TEXT NOT NULL DEFAULT 'ready', "
            "UNIQUE(scope, path))"
        )
        conn.execute("CREATE INDEX IF NOT EXISTS idx_files_scope_state ON files(scope, state)")
        conn.execute(
            "CREATE TABLE IF NOT EXISTS passages("
            "id INTEGER PRIMARY KEY, "
            "file_id INTEGER NOT NULL, "
            "byte_start INTEGER NOT NULL, "
            "byte_end INTEGER NOT NULL, "
            "line_start INTEGER NOT NULL, "
            "message_id TEXT)"
        )
        conn.execute("CREATE INDEX IF NOT EXISTS idx_passages_file_id ON passages(file_id)")
        for table_name in FTS_TABLES.values():
            conn.execute(
                f"CREATE VIRTUAL TABLE IF NOT EXISTS {table_name} USING fts5("
                "title, section, body, content='', contentless_delete=1, "
                "tokenize=\"unicode61 remove_diacritics 0 tokenchars '._+-'\")"
            )
        row = conn.execute("SELECT schema, analyzer, workspace_id, root_hash FROM meta LIMIT 1").fetchone()
        expected_root = _root_hash(context)
        expected_ws = getattr(context, "workspace_id", None)
        if row is None:
            conn.execute(
                "INSERT INTO meta(schema, analyzer, workspace_id, root_hash) VALUES (?, ?, ?, ?)",
                (SCHEMA_VERSION, ANALYZER_VERSION, expected_ws, expected_root),
            )
        conn.execute("COMMIT")
    except Exception:
        try:
            conn.execute("ROLLBACK")
        except sqlite3.Error:
            pass
        raise


def _meta_matches(conn: sqlite3.Connection, context, *, propagate_errors: bool = False) -> bool:
    try:
        row = conn.execute("SELECT schema, analyzer, workspace_id, root_hash FROM meta LIMIT 1").fetchone()
    except sqlite3.Error:
        if propagate_errors:
            raise
        return False
    if not row:
        return False
    schema, analyzer, workspace_id, root_hash = row
    if schema != SCHEMA_VERSION or analyzer != ANALYZER_VERSION:
        return False
    if root_hash != _root_hash(context):
        return False
    expected_ws = getattr(context, "workspace_id", None)
    if expected_ws and workspace_id and workspace_id != expected_ws:
        return False
    return True


_CORRUPT_DB_MARKERS = (
    "not a database",
    "malformed",
    "corrupt",
    "file is encrypted",
    "disk image",
)


def _is_corrupt_db_error(exc: BaseException) -> bool:
    """Return True only when SQLite explicitly signals on-disk corruption, never transient locks."""
    if not isinstance(exc, sqlite3.DatabaseError):
        return False
    msg = str(exc).casefold()
    if any(token in msg for token in ("locked", "busy", "readonly", "unable to open")):
        return False
    return any(marker in msg for marker in _CORRUPT_DB_MARKERS)


def _open_write(context) -> sqlite3.Connection:
    ok, reason = fts5_supported()
    if not ok:
        raise RuntimeError(f"FTS5 unavailable: {reason}")
    db_path = index_db_path(context)
    db_path.parent.mkdir(parents=True, exist_ok=True)
    # Orphan -journal with missing main DB file: remove journal before creating fresh DB.
    if not db_path.exists():
        journal = db_path.with_name(db_path.name + "-journal")
        if journal.exists():
            try:
                journal.unlink(missing_ok=True)
            except OSError:
                pass
    for attempt in range(2):
        conn = None
        try:
            conn = sqlite3.connect(str(db_path), timeout=2.0, isolation_level=None)
            _init_schema(conn, context)
            if not _meta_matches(conn, context, propagate_errors=True):
                conn.close()
                conn = None
                _remove_db_files(db_path)
                continue
            return conn
        except BaseException as exc:
            if conn is not None:
                try:
                    conn.close()
                except sqlite3.Error:
                    pass
            if attempt == 0 and _is_corrupt_db_error(exc):
                _remove_db_files(db_path)
                continue
            raise
    raise sqlite3.DatabaseError("Unable to initialize passage FTS5 database")


def _open_read(context, *, timeout_ms: int = DEFAULT_READ_TIMEOUT_MS) -> tuple[sqlite3.Connection | None, str | None]:
    """Open read-only SQLite connection; never creates a database file if missing."""
    db_path = index_db_path(context)
    if not db_path.is_file():
        return None, "index_missing"
    uri = db_path.resolve().as_uri() + "?mode=ro"
    conn = None
    try:
        conn = sqlite3.connect(uri, uri=True, timeout=max(0.05, float(timeout_ms) / 1000.0))
        conn.execute(f"PRAGMA busy_timeout={max(1, int(timeout_ms))}")
        conn.execute("PRAGMA query_only=ON")
        if not _meta_matches(conn, context, propagate_errors=True):
            conn.close()
            conn = None
            return None, "index_metadata_mismatch"
        return conn, None
    except BaseException as exc:
        if conn is not None:
            try:
                conn.close()
            except sqlite3.Error:
                pass
        if isinstance(exc, sqlite3.OperationalError):
            msg = str(exc).casefold()
            if "locked" in msg or "busy" in msg:
                return None, "read_timeout"
            return None, "sqlite_error"
        if isinstance(exc, sqlite3.Error):
            return None, "sqlite_error"
        raise


def _delete_file_rows_in_tx(conn: sqlite3.Connection, scope: str, file_id: int) -> None:
    fts_table = FTS_TABLES[scope]
    pids = [row[0] for row in conn.execute("SELECT id FROM passages WHERE file_id = ?", (file_id,)).fetchall()]
    for start in range(0, len(pids), 400):
        batch = pids[start:start + 400]
        placeholders = ",".join("?" for _ in batch)
        conn.execute(f"DELETE FROM {fts_table} WHERE rowid IN ({placeholders})", batch)
    conn.execute("DELETE FROM passages WHERE file_id = ?", (file_id,))


def _delete_path_tx(conn: sqlite3.Connection, scope: str, relative: str) -> bool:
    row = conn.execute("SELECT id FROM files WHERE scope = ? AND path = ?", (scope, relative)).fetchone()
    if row is None:
        return False
    file_id = row[0]
    conn.execute("BEGIN IMMEDIATE")
    try:
        _delete_file_rows_in_tx(conn, scope, file_id)
        conn.execute("DELETE FROM files WHERE id = ?", (file_id,))
        conn.execute("COMMIT")
        return True
    except Exception:
        try:
            conn.execute("ROLLBACK")
        except sqlite3.Error:
            pass
        raise


def _index_single_file(conn: sqlite3.Connection, context, scope: str, path: Path) -> str:
    """Index or update one file in a single SQLite transaction (no embed, no IndexWriteGate)."""
    relative = _is_safe_plain_path(context, scope, path)
    if relative is None:
        return "skipped_unsafe"
    try:
        st1 = path.stat()
    except OSError:
        _delete_path_tx(conn, scope, relative)
        return "deleted"
    ver1 = file_version(st1)
    stat_sig = _stat_sig(st1)

    existing = conn.execute(
        "SELECT id, stat_sig, sha256, shell, state FROM files WHERE scope = ? AND path = ?",
        (scope, relative),
    ).fetchone()
    if existing is not None and existing[1] == stat_sig and existing[4] == "ready":
        return "unchanged"

    try:
        with path.open("rb") as handle:
            raw = handle.read(MAX_FILE_BYTES)
        st2 = path.stat()
    except OSError:
        return "unreadable"
    if file_version(st2) != ver1:
        return "changed_during_read"

    digest = hashlib.sha256(raw).hexdigest()
    shell_flag = 1 if (scope == "evidence" and _is_evidence_short_shell(context, path)) else 0

    if existing is not None and existing[2] == digest and existing[3] == shell_flag and existing[4] == "ready":
        conn.execute("BEGIN IMMEDIATE")
        try:
            conn.execute("UPDATE files SET stat_sig = ? WHERE id = ?", (stat_sig, existing[0]))
            conn.execute("COMMIT")
            return "stat_updated"
        except Exception:
            try:
                conn.execute("ROLLBACK")
            except sqlite3.Error:
                pass
            raise

    partial = len(raw) < st1.st_size
    try:
        text = codecs.getincrementaldecoder("utf-8")(errors="strict").decode(raw, final=not partial)
    except UnicodeError:
        if existing is not None:
            _delete_path_tx(conn, scope, relative)
        return "encoding_error"

    meta, begin = metadata(text)
    parsed = list(passages(text, begin))
    has_messages = any(item.get("message_id") for item in parsed)
    kind = (
        "derived_document"
        if meta.get("jiedu_derived") == "true"
        else "raw_chat"
        if scope == "evidence" and has_messages
        else "source_document"
        if scope in {"evidence", "workspace"}
        else "vault_document"
    )
    title_tok = index_tokens(path.stem)
    prepared_rows: list[tuple[int, int, int, str | None, str, str, str]] = []
    previous_char = 0
    previous_byte = 0
    for item in parsed:
        start_c = item["start"]
        end_c = item["end"]
        byte_start = previous_byte + len(text[previous_char:start_c].encode("utf-8"))
        byte_end = byte_start + len(text[start_c:end_c].encode("utf-8"))
        previous_char = start_c
        previous_byte = byte_start
        sec_tok = index_tokens(item.get("section_title") or "")
        body_tok = index_tokens(item.get("text") or "")
        prepared_rows.append(
            (byte_start, byte_end, int(item.get("line_start") or 1), item.get("message_id"), title_tok, sec_tok, body_tok)
        )

    # Re-verify source file identity right before committing so concurrent writes never commit stale passages.
    try:
        if file_version(path.stat()) != ver1:
            return "changed_during_read"
    except OSError:
        return "changed_during_read"

    fts_table = FTS_TABLES[scope]
    conn.execute("BEGIN IMMEDIATE")
    try:
        if existing is not None:
            file_id = existing[0]
            _delete_file_rows_in_tx(conn, scope, file_id)
            conn.execute(
                "UPDATE files SET stat_sig = ?, sha256 = ?, kind = ?, shell = ?, state = 'ready' WHERE id = ?",
                (stat_sig, digest, kind, shell_flag, file_id),
            )
        else:
            cur = conn.execute(
                "INSERT INTO files(scope, path, stat_sig, sha256, kind, shell, state) VALUES (?, ?, ?, ?, ?, ?, 'ready')",
                (scope, relative, stat_sig, digest, kind, shell_flag),
            )
            file_id = int(cur.lastrowid)
        for byte_start, byte_end, line_start, message_id, t_tok, s_tok, b_tok in prepared_rows:
            cur = conn.execute(
                "INSERT INTO passages(file_id, byte_start, byte_end, line_start, message_id) VALUES (?, ?, ?, ?, ?)",
                (file_id, byte_start, byte_end, line_start, message_id),
            )
            pid = int(cur.lastrowid)
            conn.execute(
                f"INSERT INTO {fts_table}(rowid, title, section, body) VALUES (?, ?, ?, ?)",
                (pid, t_tok, s_tok, b_tok),
            )
        conn.execute("COMMIT")
        return "indexed"
    except Exception:
        try:
            conn.execute("ROLLBACK")
        except sqlite3.Error:
            pass
        raise


def reconcile_scope(
    context,
    scope: str,
    *,
    max_files: int | None = None,
    max_seconds: float | None = None,
) -> dict:
    """Reconcile one scope on disk against ``passages-v1.sqlite3`` (Console single writer)."""
    if scope not in FTS_TABLES:
        raise ValueError(f"无效检索范围：{scope}")
    if index_engine_mode() == "off":
        return {"status": "disabled", "scope": scope, "indexed": 0, "deleted": 0, "remaining": 0}
    ok, reason = fts5_supported()
    if not ok:
        return {"status": "unsupported", "reason": reason, "scope": scope, "indexed": 0, "deleted": 0, "remaining": 0}
    from .search_scopes import files_for_scope
    files = files_for_scope(context, scope)
    disk_map: dict[str, Path] = {}
    for path in files:
        rel = _is_safe_plain_path(context, scope, path)
        if rel is not None:
            disk_map[rel] = path

    started = time.monotonic()
    stats = {"indexed": 0, "stat_updated": 0, "unchanged": 0, "deleted": 0, "skipped": 0, "remaining": 0}
    with _WRITE_LOCK:
        conn = _open_write(context)
        try:
            db_rows = conn.execute("SELECT path, stat_sig, state FROM files WHERE scope = ?", (scope,)).fetchall()
            db_map = {row[0]: (row[1], row[2]) for row in db_rows}

            # Remove deleted/renamed/excluded files first so stale entries never linger.
            removed = sorted(set(db_map) - set(disk_map))
            for rel in removed:
                if _delete_path_tx(conn, scope, rel):
                    stats["deleted"] += 1

            processed_writes = 0
            pending_items: list[tuple[str, Path]] = []
            for rel, path in sorted(disk_map.items()):
                try:
                    sig = _stat_sig(path.stat())
                except OSError:
                    continue
                prior = db_map.get(rel)
                if prior is not None and prior[0] == sig and prior[1] == "ready":
                    stats["unchanged"] += 1
                    continue
                pending_items.append((rel, path))

            for idx, (rel, path) in enumerate(pending_items):
                if max_files is not None and processed_writes >= max_files:
                    stats["remaining"] = len(pending_items) - idx
                    break
                if max_seconds is not None and processed_writes > 0 and (time.monotonic() - started) >= max_seconds:
                    stats["remaining"] = len(pending_items) - idx
                    break
                outcome = _index_single_file(conn, context, scope, path)
                if outcome == "indexed":
                    stats["indexed"] += 1
                    processed_writes += 1
                elif outcome == "stat_updated":
                    stats["stat_updated"] += 1
                    processed_writes += 1
                elif outcome == "unchanged":
                    stats["unchanged"] += 1
                elif outcome == "deleted":
                    stats["deleted"] += 1
                else:
                    stats["skipped"] += 1
        finally:
            conn.close()
    return {"status": "partial" if stats["remaining"] else "ready", "scope": scope, **stats}


def reconcile_all(context, *, max_files: int | None = None, max_seconds: float | None = None) -> dict:
    """Reconcile all four scopes under an optional shared file/time budget."""
    started = time.monotonic()
    remaining_files = max_files
    results = {}
    for scope in SCOPES:
        rem_sec = None if max_seconds is None else max(0.05, max_seconds - (time.monotonic() - started))
        if max_seconds is not None and (time.monotonic() - started) >= max_seconds and results:
            results[scope] = {"status": "deferred", "scope": scope}
            continue
        if remaining_files is not None and remaining_files <= 0:
            results[scope] = {"status": "deferred", "scope": scope}
            continue
        res = reconcile_scope(context, scope, max_files=remaining_files, max_seconds=rem_sec)
        results[scope] = res
        if remaining_files is not None:
            remaining_files -= int(res.get("indexed", 0)) + int(res.get("stat_updated", 0))
    return {"status": "ok", "scopes": results}


def _read_queue(path: Path) -> dict:
    try:
        raw = path.read_bytes()
    except FileNotFoundError:
        return {"pending": {}}
    try:
        state = json.loads(raw.decode("utf-8-sig"))
        if not isinstance(state, dict) or not isinstance(state.get("pending", {}), dict):
            raise ValueError("Invalid passage queue")
        return state
    except (ValueError, UnicodeError):
        backup = path.with_name(path.name + ".corrupt-" + uuid.uuid4().hex)
        try:
            backup.write_bytes(raw)
        except OSError:
            pass
        now = time.time()
        state = {"pending": {"*": uuid.uuid4().hex}, "first_change": now, "last_change": now}
        _atomic_json(path, state)
        return state


def enqueue(paths: Iterable[str] | None = None, context=None) -> None:
    """Append changed relative paths to ``queue/passage-updates.json`` (safe for watcher process)."""
    if context is None:
        from .workspace import active_workspace
        context = active_workspace()
    qpath = queue_path(context)
    qpath.parent.mkdir(parents=True, exist_ok=True)
    with FileLock(str(qpath) + ".lock", timeout=5):
        state = _read_queue(qpath)
        now = time.time()
        if not state.get("pending"):
            state["first_change"] = now
        if index_engine_mode() == "off":
            existing_pending = state.get("pending")
            if isinstance(existing_pending, dict) and list(existing_pending.keys()) == ["*"]:
                return
            state["pending"] = {"*": uuid.uuid4().hex}
            state["last_change"] = now
            _atomic_json(qpath, state)
            return
        for item in paths or ["*"]:
            cleaned = str(item).replace("\\", "/").strip("/") if str(item) != "*" else "*"
            if not cleaned:
                continue
            state.setdefault("pending", {})[cleaned] = uuid.uuid4().hex
        state["last_change"] = now
        _atomic_json(qpath, state)


def drain_queue(context=None, *, max_files: int = 64, max_seconds: float = 1.5, force: bool = False) -> dict:
    """Consume ``queue/passage-updates.json`` in Console's existing evidence update worker."""
    if context is None:
        from .workspace import active_workspace
        context = active_workspace()
    if index_engine_mode() == "off":
        return {"status": "disabled"}
    ok, reason = fts5_supported()
    if not ok:
        return {"status": "unsupported", "reason": reason}
    qpath = queue_path(context)
    if not qpath.is_file():
        return {"status": "empty"}
    with FileLock(str(qpath) + ".lock", timeout=5):
        state = _read_queue(qpath)
        pending = dict(state.get("pending", {}))
    if not pending:
        return {"status": "empty"}
    if not force and time.time() - state.get("last_change", 0) < 0.4 and time.time() - state.get("first_change", 0) < 5.0:
        return {"status": "debouncing"}

    if "*" in pending:
        res = reconcile_all(context, max_files=max_files, max_seconds=max_seconds)
        any_remaining = any(
            int(item.get("remaining", 0)) > 0 or item.get("status") == "deferred"
            for item in (res.get("scopes") or {}).values()
            if isinstance(item, dict)
        )
        completed_keys = [] if any_remaining else list(pending.keys())
        with FileLock(str(qpath) + ".lock", timeout=5):
            cur = _read_queue(qpath)
            for key in completed_keys:
                if cur.get("pending", {}).get(key) == pending[key]:
                    cur["pending"].pop(key, None)
            cur["last_attempt"] = time.time()
            _atomic_json(qpath, cur)
        return {**res, "status": "partial" if any_remaining else "reconciled"}

    started = time.monotonic()
    processed = 0
    completed: list[str] = []
    evidence_dirty = False
    with _WRITE_LOCK:
        conn = _open_write(context)
        try:
            for rel, token in list(pending.items()):
                if processed >= max_files or (processed > 0 and (time.monotonic() - started) >= max_seconds):
                    break
                scope = _scope_for_relative(rel)
                if scope is None:
                    completed.append(rel)
                    continue
                if scope == "evidence":
                    # Evidence canonical selection depends on manifests/exclusions/dedup;
                    # reconcile evidence scope safely rather than bypassing selection rules.
                    evidence_dirty = True
                    completed.append(rel)
                    continue
                full = Path(context.root) / rel
                if full.is_file():
                    outcome = _index_single_file(conn, context, scope, full)
                    if outcome != "changed_during_read":
                        completed.append(rel)
                        processed += 1
                else:
                    _delete_path_tx(conn, scope, rel)
                    completed.append(rel)
                    processed += 1
        finally:
            conn.close()

    if evidence_dirty:
        rem_sec = max(0.2, max_seconds - (time.monotonic() - started))
        ev_res = reconcile_scope(context, "evidence", max_files=max(1, max_files - processed), max_seconds=rem_sec)
        if int(ev_res.get("remaining", 0)) > 0:
            completed = [k for k in completed if _scope_for_relative(k) != "evidence"]

    with FileLock(str(qpath) + ".lock", timeout=5):
        cur = _read_queue(qpath)
        for key in completed:
            if cur.get("pending", {}).get(key) == pending.get(key):
                cur["pending"].pop(key, None)
        cur["last_attempt"] = time.time()
        _atomic_json(qpath, cur)
    return {"status": "drained", "processed": processed, "completed": len(completed)}


def recall_candidates(
    context,
    scope: str,
    query: str,
    allowed_files: Sequence[Path],
    *,
    extra_terms: Sequence[str] = (),
    kind_filter: str | None = None,
    folder: str | None = None,
    path_prefixes: Sequence[str] = (),
    formal_core: bool = False,
    fts_limit: int = DEFAULT_FTS_FILE_LIMIT,
    timeout_ms: int = DEFAULT_READ_TIMEOUT_MS,
) -> dict:
    """Recall candidate files from ``passages-v1.sqlite3`` and diff disk stats for dirty files.

    Read-only: never creates or writes to the SQLite file. Any unavailable, disabled,
    timed-out, or corrupted state degrades cleanly with ``used=False`` and a
    structured ``fallback_reason``.
    """
    total = len(allowed_files)
    if scope not in FTS_TABLES:
        return {
            "used": False, "state": "unsupported", "fallback_reason": "invalid_scope",
            "fts_paths": [], "dirty_files": list(allowed_files), "deleted_paths": [],
            "covered": 0, "total": total, "shell_by_path": {},
        }
    if index_engine_mode() == "off":
        return {
            "used": False, "state": "disabled", "fallback_reason": "index_engine_off",
            "fts_paths": [], "dirty_files": list(allowed_files), "deleted_paths": [],
            "covered": 0, "total": total, "shell_by_path": {},
        }
    ok, unsup_reason = fts5_supported()
    if not ok:
        return {
            "used": False, "state": "unsupported", "fallback_reason": unsup_reason,
            "fts_paths": [], "dirty_files": list(allowed_files), "deleted_paths": [],
            "covered": 0, "total": total, "shell_by_path": {},
        }

    conn, open_err = _open_read(context, timeout_ms=timeout_ms)
    if conn is None:
        state = "missing" if open_err == "index_missing" else "timeout" if open_err == "read_timeout" else "error"
        return {
            "used": False, "state": state, "fallback_reason": open_err,
            "fts_paths": [], "dirty_files": list(allowed_files), "deleted_paths": [],
            "covered": 0, "total": total, "shell_by_path": {},
        }

    try:
        resolved_root = Path(context.root).resolve()
        db_rows = conn.execute(
            "SELECT id, path, stat_sig, shell, state FROM files WHERE scope = ?",
            (scope,),
        ).fetchall()
        db_by_path = {row[1]: (int(row[0]), row[2], bool(row[3]), row[4]) for row in db_rows}
        ready_all_count = sum(1 for row in db_rows if row[4] == "ready")

        # If the scope has never been indexed at all while disk has files, degrade cleanly.
        if not db_by_path and total > 0:
            return {
                "used": False, "state": "building", "fallback_reason": "scope_not_indexed",
                "fts_paths": [], "dirty_files": list(allowed_files), "deleted_paths": [],
                "covered": 0, "total": total, "shell_by_path": {},
            }

        allowed_rel_set: set[str] = set()
        dirty_files: list[Path] = []
        shell_by_path: dict[str, bool] = {}
        ready_allowed_ids: list[int] = []
        covered = 0

        for path in allowed_files:
            try:
                try:
                    rel = path.relative_to(resolved_root).as_posix()
                except ValueError:
                    rel = path.resolve().relative_to(resolved_root).as_posix()
                st = path.stat()
            except (OSError, ValueError):
                continue
            allowed_rel_set.add(rel)
            rec = db_by_path.get(rel)
            if rec is not None and rec[3] == "ready" and rec[1] == _stat_sig(st):
                covered += 1
                ready_allowed_ids.append(rec[0])
                if scope == "evidence":
                    shell_by_path[rel] = rec[2]
            else:
                dirty_files.append(path)

        deleted_paths = sorted(set(db_by_path) - allowed_rel_set)
        dirty_rel_set: set[str] = set()
        for p in dirty_files:
            try:
                try:
                    dirty_rel_set.add(p.relative_to(resolved_root).as_posix())
                except ValueError:
                    dirty_rel_set.add(p.resolve().relative_to(resolved_root).as_posix())
            except (OSError, ValueError):
                pass

        compiled = build_fts_query(query, extra_terms=extra_terms)
        match_expr = compiled["match"]
        fts_paths: list[str] = []
        truncated = False
        if match_expr and covered > 0:
            fts_table = FTS_TABLES[scope]
            limit_val = max(1, int(fts_limit))
            scan_cap = max(1, int(MAX_FTS_PASSAGE_SCAN))
            norm_folder = str(folder).replace("\\", "/").strip("/") if folder else ""
            cleaned_prefixes = [
                str(p).replace("\\", "/").rstrip("/")
                for p in (path_prefixes or ())
                if str(p or "").strip()
            ]
            pushdown_clauses: list[str] = []
            pushdown_params: list = []
            if kind_filter:
                pushdown_clauses.append("f.kind = ?")
                pushdown_params.append(str(kind_filter))
            if norm_folder:
                pushdown_clauses.append("(f.path >= ? AND f.path < ?)")
                pushdown_params.extend([norm_folder + "/", norm_folder + "0"])
            if cleaned_prefixes:
                or_parts = []
                for pref in cleaned_prefixes:
                    or_parts.append("(f.path = ? OR (f.path >= ? AND f.path < ?))")
                    pushdown_params.extend([pref, pref + "/", pref + "0"])
                pushdown_clauses.append("(" + " OR ".join(or_parts) + ")")
            if formal_core:
                pushdown_clauses.append("(f.path >= '00_系统/' AND f.path < '00_系统0')")
            is_strict_subset = ready_all_count > 0 and len(ready_allowed_ids) < ready_all_count
            if not (norm_folder or cleaned_prefixes or formal_core) and is_strict_subset and 0 < len(ready_allowed_ids) <= 500:
                placeholders = ",".join("?" for _ in ready_allowed_ids)
                pushdown_clauses.append(f"f.id IN ({placeholders})")
                pushdown_params.extend(ready_allowed_ids)
            has_scope_filter = bool(
                kind_filter or norm_folder or cleaned_prefixes or formal_core or is_strict_subset
            )
            pushdown_sql = (" AND " + " AND ".join(pushdown_clauses)) if pushdown_clauses else ""
            # Push scope/kind/folder/project/formal_core filters BEFORE ORDER BY bm25() LIMIT
            # so noise in unrelated directories can never exhaust MAX_FTS_PASSAGE_SCAN and
            # cause silent zero recall. Use a CTE to expose exact total_scanned on row 1 so
            # early break after target_keep never masks scan-cap truncation.
            sql = (
                f"WITH m AS ("
                f"  SELECT f.id AS file_id, f.path AS path, f.shell AS shell, "
                f"         bm25({fts_table}, 4.0, 2.0, 1.0) AS rank_score "
                f"  FROM {fts_table} "
                f"  JOIN passages p ON p.id = {fts_table}.rowid "
                f"  JOIN files f ON f.id = p.file_id "
                f"  WHERE {fts_table} MATCH ? AND f.scope = ? AND f.state = 'ready'{pushdown_sql} "
                f"  ORDER BY rank_score ASC "
                f"  LIMIT ?"
                f") "
                f"SELECT m.path, m.shell, MIN(m.rank_score) AS best_rank, "
                f"       (SELECT COUNT(*) FROM m) AS total_scanned "
                f"FROM m "
                f"GROUP BY m.file_id "
                f"ORDER BY best_rank ASC, m.path ASC"
            )
            params: list = [match_expr, scope, *pushdown_params, scan_cap + 1]
            cursor = conn.execute(sql, params)
            filtered: list[tuple[str, bool, float]] = []
            target_keep = limit_val + (32 if scope == "evidence" else 0)
            scanned_passages = 0
            while len(filtered) < target_keep:
                batch = cursor.fetchmany(128)
                if not batch:
                    break
                for path_rel, is_shell, rank_score, total_scanned in batch:
                    if not scanned_passages and total_scanned:
                        scanned_passages = int(total_scanned)
                    if path_rel in allowed_rel_set and path_rel not in dirty_rel_set:
                        filtered.append((path_rel, bool(is_shell), float(rank_score)))
                        if len(filtered) >= target_keep:
                            break
            cursor.close()
            hit_scan_cap = scanned_passages > scan_cap
            if hit_scan_cap and (not filtered or (has_scope_filter and len(filtered) < limit_val)):
                return {
                    "used": False,
                    "state": "truncated",
                    "fallback_reason": "fts_scan_cap_truncated",
                    "fts_paths": [],
                    "dirty_files": list(allowed_files),
                    "deleted_paths": deleted_paths,
                    "covered": 0,
                    "total": total,
                    "shell_by_path": {},
                    "truncated": True,
                }
            truncated = hit_scan_cap
            if scope == "evidence" and len(filtered) > limit_val:
                # Keep top normal sessions protected from shell crowding without dropping top raw hits.
                normal_hits = [row[0] for row in filtered if not row[1]]
                shell_hits = [row[0] for row in filtered if row[1]]
                top_raw = [row[0] for row in filtered[: min(16, limit_val)]]
                merged = list(dict.fromkeys([*top_raw, *normal_hits, *shell_hits]))
                fts_paths = merged[:limit_val]
            else:
                fts_paths = [row[0] for row in filtered[:limit_val]]

        index_state = "ready" if not dirty_files else "partial"
        return {
            "used": True,
            "state": index_state,
            "fallback_reason": None,
            "fts_paths": fts_paths,
            "dirty_files": dirty_files,
            "deleted_paths": deleted_paths,
            "covered": covered,
            "total": total,
            "shell_by_path": shell_by_path,
            "truncated": truncated,
        }
    except sqlite3.OperationalError as exc:
        msg = str(exc).casefold()
        is_timeout = "locked" in msg or "busy" in msg
        return {
            "used": False,
            "state": "timeout" if is_timeout else "error",
            "fallback_reason": "read_timeout" if is_timeout else "sqlite_error",
            "fts_paths": [],
            "dirty_files": list(allowed_files),
            "deleted_paths": [],
            "covered": 0,
            "total": total,
            "shell_by_path": {},
        }
    except sqlite3.Error:
        return {
            "used": False,
            "state": "error",
            "fallback_reason": "sqlite_error",
            "fts_paths": [],
            "dirty_files": list(allowed_files),
            "deleted_paths": [],
            "covered": 0,
            "total": total,
            "shell_by_path": {},
        }
    finally:
        conn.close()
