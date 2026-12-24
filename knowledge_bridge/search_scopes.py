"""Explicit retrieval boundaries for formal knowledge, evidence, and inbox material."""
from __future__ import annotations

import hashlib
import json
import os
import re
import sqlite3
import stat
import threading
import time
import uuid
from collections import Counter
from contextlib import closing, nullcontext
from datetime import datetime, timezone
from functools import lru_cache
from pathlib import Path

from .workspace import WorkspaceContext, active_workspace, on_workspace_switch
from .attachment_integrity import session_attachment
from .conversation_visibility import EXCLUDED_ROLES, exclusion_aliases, exclusion_reason, _content_digest


SCOPES = {"formal", "evidence", "inbox", "workspace"}
EXCLUDED_PARTS = {".jiedu", ".obsidian", ".git", ".knowledge-bridge", "node_modules", "__pycache__"}
RESERVED_ROOTS = {"00_系统", "01_当前状态", "02_项目", "03_知识", "90_原始档案", "99_收件箱"}
ATTACHMENT_PARTS = {"02_附件", "attachments", "01_图片附件", "00_原始数据", "导入包"}
UNREGISTERED_ATTACHMENT_PARTS = {"02_附件", "attachments", "01_图片附件"}
EVIDENCE_EXCLUDED_ROLES = EXCLUDED_ROLES
_STATUS_CACHE = {}
_STATUS_LOCK = threading.Lock()
_STATUS_TTL_SECONDS = 15.0


def _status_cache_key(context: WorkspaceContext) -> tuple[str | None, str]:
    return (context.workspace_id, str(Path(context.root).resolve()))


def _on_workspace_switch(_previous, _current, _generation) -> None:
    with _STATUS_LOCK:
        _STATUS_CACHE.clear()


on_workspace_switch(_on_workspace_switch)


def is_hidden(path: Path) -> bool:
    if path.name.startswith('.'):
        return True
    try:
        value=path.stat()
        return bool(getattr(value,'st_file_attributes',0) & getattr(stat,'FILE_ATTRIBUTE_HIDDEN',0))
    except OSError:
        return True


def files_for_scope(context: WorkspaceContext, scope: str) -> list[Path]:
    if scope not in SCOPES:
        raise ValueError('无效检索范围')
    if scope == 'workspace':
        rows=[];base=context.root.resolve();reserved={name.casefold() for name in RESERVED_ROOTS}
        for folder,dirs,names in os.walk(base,topdown=True,followlinks=False):
            parent=Path(folder)
            if parent==base:
                dirs[:]=[name for name in dirs if name.casefold() not in reserved]
            dirs[:]=[name for name in dirs if not is_hidden(parent/name) and name.casefold() not in EXCLUDED_PARTS and
                     not (parent/name).is_symlink() and
                     not (hasattr(parent/name,'is_junction') and (parent/name).is_junction()) and
                     (parent/name).resolve().is_relative_to(base)]
            for name in names:
                path=parent/name
                if (is_hidden(path) or path.suffix.casefold()!='.md' or path.is_symlink() or
                    not path.resolve().is_relative_to(base)):
                    continue
                rows.append(path)
        return sorted(rows)
    if scope == "formal":
        roots = list(context.formal_roots)
    elif scope == "evidence":
        return _canonical_evidence_files(context)
    elif scope == "inbox":
        roots = [context.inbox]
    else:
        roots = [context.root]
    rows: list[Path] = []
    for root in roots:
        if not root.exists():
            continue
        for path in root.rglob("*.md"):
            relative_parts = path.relative_to(context.root).parts
            if (not relative_parts or path.is_symlink() or
                any(part.startswith('.') or part.casefold() in EXCLUDED_PARTS for part in relative_parts[:-1]) or
                not path.resolve().is_relative_to(context.root.resolve()) or
                (scope == 'workspace' and relative_parts[0].casefold() in {name.casefold() for name in RESERVED_ROOTS})):
                continue
            if scope == "evidence" and any(part in ATTACHMENT_PARTS for part in relative_parts):
                continue
            rows.append(path)
    return sorted(rows)


def _canonical_evidence_files(context: WorkspaceContext) -> list[Path]:
    """Merge canonical sessions with independent evidence without duplicate projections."""
    return _canonical_evidence_selection(context)[0]


@lru_cache(maxsize=512)
def _ledger_attachment_specs(path_text, signature):
    # Cache only attachment metadata, never full chat bodies. The caller stats
    # the ledger on every scan, including identity, size and nanosecond times.
    path=Path(path_text);specs=[]
    with path.open(encoding='utf-8') as stream:
        for line in stream:
            if not line.strip():continue
            row=json.loads(line);specs.extend(row.get('attachments') or [])
            if path.name=='attachments.jsonl':specs.append(row)
    return tuple(specs)


def _declared_document_role(path: Path) -> str:
    try:
        with path.open('r',encoding='utf-8-sig',errors='replace') as stream:head=stream.read(8192)
    except OSError:return ''
    match=re.match(r'\A---\r?\n(.*?)\r?\n---(?:\r?\n|$)',head,re.S)
    if not match:return ''
    for line in match[1].splitlines():
        key,separator,value=line.partition(':')
        if separator and key.strip() in {'document_role','data_role','archive_kind'}:
            return value.strip().strip('"\'').casefold()
    return ''


@lru_cache(maxsize=4096)
def _cached_file_sha256(path_text: str, dev: int, ino: int, size: int, mtime_ns: int, ctime_ns: int) -> str:
    return hashlib.sha256(Path(path_text).read_bytes()).hexdigest()


@lru_cache(maxsize=4096)
def _cached_manifest_text(path_text: str, dev: int, ino: int, size: int, mtime_ns: int, ctime_ns: int) -> str:
    return Path(path_text).read_text('utf-8')


def _file_sha256_cached(path: Path) -> str:
    st = path.stat()
    return _cached_file_sha256(str(path), st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns, st.st_ctime_ns)


def _fast_relative(path: Path, resolved_root: Path) -> str | None:
    """Compute POSIX path relative to resolved_root without redundant resolve() syscalls."""
    try:
        return path.relative_to(resolved_root).as_posix()
    except ValueError:
        try:
            return path.resolve().relative_to(resolved_root).as_posix()
        except (OSError, ValueError):
            return None


def _canonical_evidence_selection(context: WorkspaceContext) -> tuple[list[Path],dict]:
    """Return selected evidence and auditable reason counts.

    A registered archive contributes one canonical conversation and referenced
    readable attachments. Markdown outside every registered archive remains
    eligible as independent evidence. Exact byte duplicates are selected once.
    """
    root=context.raw_archive
    audit=Counter()
    if not root.exists():return [],{'selected':0,'reasons':{}}
    resolved_ctx_root=context.root.resolve()
    resolved_root=root.resolve()
    chosen={};attachments={};registered_roots=[];manifests=[];excluded_digests=set()
    manifest_paths=[];md_paths=[];dir_files={}
    for folder,dirs,names in os.walk(resolved_root,topdown=True,followlinks=False):
        parent=Path(folder)
        dirs.sort()
        name_set=set(names)
        dir_files[parent]=name_set
        if 'manifest.json' in name_set:
            manifest_paths.append(parent/'manifest.json')
        for name in sorted(names):
            if name.casefold().endswith('.md'):
                md_paths.append(parent/name)
    manifest_paths.sort()
    md_paths.sort()
    for manifest_path in manifest_paths:
        relative=manifest_path.relative_to(resolved_ctx_root)
        if any(part in EXCLUDED_PARTS for part in relative.parts):audit['manifest_hidden']+=1;continue
        try:
            st=manifest_path.stat()
            manifest=json.loads(_cached_manifest_text(str(manifest_path),st.st_dev,st.st_ino,st.st_size,st.st_mtime_ns,st.st_ctime_ns))
        except (OSError,ValueError,UnicodeError):audit['manifest_invalid']+=1;continue
        manifests.append((manifest_path,manifest))
    blocked=exclusion_aliases([row for _,row in manifests],getattr(context,'state',context.root/'.jiedu'/'state'))
    for manifest_path,manifest in manifests:
        metadata=manifest_path.parent;archive=metadata.parent if metadata.name=='03_元数据' else metadata
        registered_roots.append(archive)
        reason=exclusion_reason(manifest,blocked,metadata)
        if reason:
            if reason!='no_public_messages':audit['manifest_explicitly_excluded']+=1
            audit['manifest_excluded_'+reason]+=1
            for path in (archive/'01_对话'/'conversation.md',archive/'02_标准化对话'/'conversation.md',archive/'conversation.md'):
                if 'conversation.md' not in dir_files.get(path.parent,()):continue
                try:
                    st=path.stat();excluded_digests.add(_content_digest(str(path),st.st_size,st.st_mtime_ns))
                except OSError:pass
            continue
        identity=str(manifest.get('session_key') or manifest.get('session_id') or manifest.get('source_session_id') or '')
        if not identity:identity=hashlib.sha256(str(archive.relative_to(resolved_root)).encode('utf-8')).hexdigest()
        candidates=(archive/'01_对话'/'conversation.md',archive/'02_标准化对话'/'conversation.md',archive/'conversation.md')
        conversation=next((path for path in candidates if 'conversation.md' in dir_files.get(path.parent,())),None)
        if conversation:
            priority=candidates.index(conversation);current=chosen.get(identity)
            if current is None or priority<current[0]:
                if current is not None:audit['canonical_identity_replaced']+=1
                chosen[identity]=(priority,conversation)
            else:audit['canonical_identity_duplicate']+=1
        meta_names=dir_files.get(metadata,())
        for ledger_name in ('attachments.jsonl','messages.jsonl'):
            if ledger_name not in meta_names:continue
            ledger=metadata/ledger_name
            try:
                st=ledger.stat()
                specs=_ledger_attachment_specs(str(ledger),(st.st_dev,st.st_ino,st.st_size,st.st_mtime_ns,st.st_ctime_ns))
            except (OSError,ValueError,UnicodeError):continue
            for spec in specs:
                if not isinstance(spec,dict) or str(spec.get('status') or 'available').casefold() not in {'available','mapped'}:continue
                stored=spec.get('archived_path') or spec.get('stored_path')
                if not stored:continue
                candidate=Path(str(stored));candidate=candidate if candidate.is_absolute() else context.root/candidate
                # Only Markdown contributes here. Resolve links when needed,
                # but don't walk Windows filesystem ancestry for every image,
                # video and installer in the attachment ledger on every tick.
                if candidate.suffix.casefold()!='.md' and not candidate.is_symlink():continue
                if not spec.get('archived_path'):
                    stored=session_attachment(context.root,archive,spec).get('stored_path')
                    if not stored:continue
                    candidate=context.root/stored
                try:resolved=candidate.resolve();resolved.relative_to(resolved_root)
                except (OSError,ValueError):continue
                # Plain-text RAW_SOURCE exports are conversation containers and
                # would duplicate the canonical message projection. Markdown
                # attachments are independently readable derived material.
                if resolved.is_file() and resolved.suffix.casefold()=='.md':
                    try:digest=_file_sha256_cached(resolved)
                    except OSError:continue
                    previous=attachments.get(digest)
                    if previous is None or len(str(resolved))<len(str(previous)):attachments[digest]=resolved
    candidates=[]
    for _,path in sorted(chosen.values(),key=lambda item:str(item[1])):candidates.append(('canonical',path))
    for path in sorted(set(attachments.values())):candidates.append(('attachment',path))
    registered_root_set=set(registered_roots)
    for path in md_paths:
        relative=path.relative_to(resolved_ctx_root)
        if any(part in EXCLUDED_PARTS for part in relative.parts):audit['loose_hidden']+=1;continue
        if any(part in UNREGISTERED_ATTACHMENT_PARTS for part in relative.parts):
            audit['unregistered_attachment']+=1;continue
        resolved=path.resolve() if path.is_symlink() else path
        if resolved in registered_root_set or any(parent in registered_root_set for parent in resolved.parents):
            audit['loose_under_registered_archive']+=1;continue
        if _declared_document_role(path) in EVIDENCE_EXCLUDED_ROLES:
            audit['loose_explicitly_excluded']+=1;continue
        candidates.append(('independent',path))
    selected=[];seen_paths=set();seen_digests=set()
    for kind,path in candidates:
        resolved=path.resolve() if path.is_symlink() else path
        if resolved in seen_paths:continue
        try:digest=_file_sha256_cached(path)
        except OSError:audit['unreadable']+=1;continue
        if kind=='independent' and digest in excluded_digests:
            audit['loose_excluded_source_copy']+=1;continue
        if digest in seen_digests:audit['exact_content_duplicate']+=1;continue
        seen_paths.add(resolved);seen_digests.add(digest);selected.append(path);audit['selected_'+kind]+=1
    return sorted(selected),{'selected':len(selected),'registered_archives':len(registered_roots),'reasons':dict(sorted(audit.items()))}


def evidence_selection_status(context: WorkspaceContext | None = None) -> dict:
    """Report selection reasons without exposing evidence contents."""
    context=context or active_workspace();return _canonical_evidence_selection(context)[1]


def _scope_records(context, scope, files, database):
    records = []
    for path in files:
        raw = path.read_bytes()
        text = raw.decode("utf-8-sig", errors="replace")
        if database:
            database.execute('INSERT INTO documents VALUES (?, ?)', (context.relative(path), text[:2*1024*1024]))
        if scope in {'evidence','workspace'}:
            from .passage_search import metadata,passages
            _,begin=metadata(text);chunks=len(list(passages(text,begin)))
        else:chunks = max(1, len([x for x in re.split(r"\n\s*\n", text) if x.strip()])) if text.strip() else 0
        records.append({
            "path": context.relative(path), "sha256": hashlib.sha256(raw).hexdigest(),
            "bytes": len(raw), "chunks": chunks,
            "modified_at": datetime.fromtimestamp(path.stat().st_mtime, timezone.utc).isoformat(),
        })
    return records


def rebuild_scope(scope: str, context: WorkspaceContext | None = None) -> dict:
    context = context or active_workspace()
    files = files_for_scope(context, scope)
    # Take the baseline before reading any content. A later edit to a file
    # already indexed must not make its stale text look current.
    fingerprint = _filesystem_fingerprint(context, files)
    generation = uuid.uuid4().hex if scope == 'workspace' else None
    database_path = context.index_root('workspace') / 'documents.sqlite3'
    temporary_db = database_path.with_name(f'.documents-{generation}.sqlite3') if generation else None
    if temporary_db:
        temporary_db.parent.mkdir(parents=True, exist_ok=True)
    try:
        connection = closing(sqlite3.connect(temporary_db)) if temporary_db else nullcontext()
        with connection as database:
            if database:
                database.execute('CREATE TABLE documents(path TEXT PRIMARY KEY, content TEXT NOT NULL)')
                database.execute('CREATE TABLE metadata(generation TEXT NOT NULL)')
                database.execute('INSERT INTO metadata VALUES (?)', (generation,))
            try:
                records = _scope_records(context, scope, files, database)
            except FileNotFoundError:
                records = None
            if database and records is not None:
                database.commit()
        if records is None or fingerprint != _filesystem_fingerprint(context, files_for_scope(context, scope)):
            with _STATUS_LOCK:_STATUS_CACHE.pop(_status_cache_key(context), None)
            # Report the last published counts, never those of the discarded scan.
            prior = scope_status(context)[scope]
            if not isinstance(prior,dict) or prior.get('workspace_id') != context.workspace_id:
                prior = {'scope':scope, 'workspace_id':context.workspace_id, 'file_count':0,
                         'chunk_count':0, 'files':[], 'layers':{}}
            return prior | {'stable_snapshot': False}
        if temporary_db:
            os.replace(temporary_db, database_path)
    finally:
        if temporary_db:
            temporary_db.unlink(missing_ok=True)
    result = {
        "scope": scope, "workspace_id": context.workspace_id, "format": "jiedu-scope-index-v1",
        "file_count": len(records), "chunk_count": sum(row['chunks'] for row in records),
        "layers": dict(Counter(Path(x["path"]).parts[0] for x in records)),
        "files": records, "rebuilt_at": datetime.now(timezone.utc).isoformat(),
        "filesystem_fingerprint": fingerprint,
        "rebuildable": True,
    }
    if generation:
        result['generation'] = generation
        result['retrieval_mode'] = 'keyword'
        result['vector_count'] = 0
    target = context.index_root(scope) / "manifest.json"
    target.parent.mkdir(parents=True, exist_ok=True)
    temporary = target.with_name(f".{target.name}.{uuid.uuid4().hex}.tmp")
    temporary.write_text(json.dumps(result, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    os.replace(temporary, target)
    with _STATUS_LOCK:_STATUS_CACHE.pop(_status_cache_key(context), None)
    return result | {'stable_snapshot': True}


def workspace_candidates(context: WorkspaceContext, query: str, limit: int = 256) -> list[Path]:
    """Use the Owner-built text index only to choose source files to reread."""
    manifest = scope_status(context)['workspace']
    database_path = context.index_root('workspace') / 'documents.sqlite3'
    if not manifest.get('generation') or not database_path.is_file():
        return []
    from .passage_search import terms
    raw_terms = terms(query)
    words = [word for word in raw_terms if len(word) >= 2][:12]
    if not words and raw_terms:
        words = raw_terms[:12]
    if not words:
        return []
    database=None
    try:
        database=sqlite3.connect(f'file:{database_path.as_posix()}?mode=ro', uri=True)
        try:
            row = database.execute('SELECT generation FROM metadata').fetchone()
            if not row or row[0] != manifest['generation']:
                return []
            predicates = ' + '.join('CASE WHEN instr(lower(content), ?) > 0 THEN 1 ELSE 0 END' for _ in words)
            sql = f'SELECT path, ({predicates}) AS score FROM documents WHERE score > 0 ORDER BY score DESC, path LIMIT ?'
            paths = [path for path, _ in database.execute(sql, (*[word.casefold() for word in words], max(1, int(limit))))]
        finally:
            database.close()
    except (OSError, sqlite3.Error):
        return []
    allowed = {context.relative(path): path for path in files_for_scope(context, 'workspace')}
    return [allowed[path] for path in paths if path in allowed]

def publish_evidence_manifest(context: WorkspaceContext, file_state: dict) -> dict:
    """Publish evidence scope health from an already parsed vector generation."""
    records=[];files=[]
    for relative,state in sorted(file_state.items()):
        path=context.root/relative
        try:
            stat=path.stat();files.append(path)
            records.append({'path':relative,'sha256':state.get('hash'),'bytes':stat.st_size,
                'chunks':int(state.get('chunks') or 0),'modified_at':datetime.fromtimestamp(stat.st_mtime,timezone.utc).isoformat()})
        except OSError:continue
    result={'scope':'evidence','workspace_id':context.workspace_id,'format':'jiedu-scope-index-v1',
        'file_count':len(records),'chunk_count':sum(row['chunks'] for row in records),
        'layers':dict(Counter(Path(row['path']).parts[0] for row in records)),'files':records,
        'rebuilt_at':datetime.now(timezone.utc).isoformat(),'filesystem_fingerprint':_filesystem_fingerprint(context,files),'rebuildable':True}
    target=context.index_root('evidence')/'manifest.json';target.parent.mkdir(parents=True,exist_ok=True)
    temporary=target.with_name(f'.{target.name}.{uuid.uuid4().hex}.tmp')
    temporary.write_text(json.dumps(result,ensure_ascii=False,indent=2)+'\n','utf-8');os.replace(temporary,target)
    with _STATUS_LOCK:_STATUS_CACHE.pop(_status_cache_key(context),None)
    return result


def rebuild_all(context: WorkspaceContext | None = None) -> dict:
    context = context or active_workspace()
    return {scope: rebuild_scope_stable(scope, context) for scope in ("formal", "evidence", "inbox", "workspace")}


def rebuild_scope_stable(scope: str, context: WorkspaceContext | None = None, attempts: int = 4) -> dict:
    """Retry the cheap manifest pass when an archive is appended mid-snapshot."""
    context=context or active_workspace();result={}
    for attempt in range(max(1,int(attempts))):
        result=rebuild_scope(scope,context)
        if result['stable_snapshot']:return result|{'attempts':attempt+1}
    return result|{'stable_snapshot':False,'attempts':max(1,int(attempts))}


def scope_status(context: WorkspaceContext | None = None) -> dict:
    context = context or active_workspace()
    result = {}
    for scope in SCOPES:
        path = context.index_root(scope) / "manifest.json"
        try:
            result[scope] = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            result[scope] = {"scope": scope, "file_count": 0, "chunk_count": 0, "status": "missing"}
    return result


def _filesystem_fingerprint(context: WorkspaceContext, files: list[Path]) -> str:
    rows=[]
    for path in files:
        try:
            stat=path.stat();rows.append((context.relative(path),stat.st_size,stat.st_mtime_ns))
        except OSError:rows.append((context.relative(path),None,None))
    return hashlib.sha256(json.dumps(rows,ensure_ascii=False,separators=(',',':')).encode('utf-8')).hexdigest()


def scope_health(context: WorkspaceContext | None = None, *, max_age_seconds: float = _STATUS_TTL_SECONDS) -> dict:
    """Lightweight manifest freshness with a short cache for status polling."""
    context=context or active_workspace();now=time.monotonic();cache_key=_status_cache_key(context)
    with _STATUS_LOCK:
        cached=_STATUS_CACHE.get(cache_key)
        if cached and 0 <= now-cached['at'] < float(max_age_seconds):
            return cached['value']
    manifests=scope_status(context);result={}
    for scope in ('formal','evidence','inbox','workspace'):
        files=files_for_scope(context,scope);recorded=manifests.get(scope,{})
        fingerprint=_filesystem_fingerprint(context,files)
        fresh=(recorded.get('workspace_id')==context.workspace_id and
               recorded.get('file_count')==len(files) and
               recorded.get('filesystem_fingerprint')==fingerprint)
        result[scope]={"actual_files":len(files),"manifest_files":recorded.get('file_count',0),
                       "manifest_rebuilt_at":recorded.get('rebuilt_at'),"manifest_fresh":fresh,
                       "filesystem_fingerprint":fingerprint,"manifest_fingerprint":recorded.get('filesystem_fingerprint')}
    with _STATUS_LOCK:_STATUS_CACHE[cache_key]={'at':now,'value':result}
    return result


def _formal_compatibility_selection(context, files):
    """Collapse explicit one-target redirect notes only; never match product names."""
    from .passage_search import metadata
    available={}
    for path in files:
        resolved=path.resolve()
        try:relative=resolved.relative_to(context.root.resolve())
        except ValueError:continue
        if not path.is_symlink() and relative.parts[0] in {'00_系统','01_当前状态','02_项目','03_知识'}:available[resolved]=path
    notes={}
    for resolved,path in available.items():
        try:
            if path.stat().st_size>8192:continue
            text=path.read_text('utf-8-sig');meta,begin=metadata(text)
        except (OSError,UnicodeError):continue
        if meta.get('document_role')=='旧路径兼容指引':notes[resolved]=text[begin:]
    redirects={}
    for source,body in notes.items():
        links=re.findall(r'(?<!!)\[\[([^\]\n]+)\]\]',body)
        targets={link.split('|',1)[0].split('#',1)[0].strip() for link in links}
        if len(targets)!=1:continue
        name=next(iter(targets))
        if not name or ':' in name or '\\' in name:continue
        raw=Path(name)
        if raw.is_absolute():continue
        target=(source.parent/raw).with_suffix('.md') if not raw.suffix else source.parent/raw
        target=target.resolve()
        # Only collapse onto an existing, independently readable formal source.
        # Broken targets, chains/cycles and targets outside this scope remain visible.
        if target not in available or target in notes or target==source:continue
        redirects[source]=target
    selected=[path for path in files if path.resolve() not in redirects]
    audit=[{'source_path':context.relative(source),'target_path':context.relative(target)} for source,target in sorted(redirects.items())]
    return selected,audit


def search_scope(query: str, scope: str = "formal", limit: int = 10,
                 context: WorkspaceContext | None = None, **options) -> dict:
    context = context or active_workspace()
    if scope not in SCOPES:raise ValueError('无效检索范围')
    from .passage_search import matches_path, project_prefixes, search
    from .passage_index import recall_candidates
    files=files_for_scope(context,scope)
    redirects=[]
    if scope=='formal' and not any(options.get(key) for key in ('folder','project','source_type')):
        files,redirects=_formal_compatibility_selection(context,files)
    resolved_root=context.root.resolve()
    allowed={}
    for path in files:
        rel=_fast_relative(path,resolved_root)
        if rel is not None:allowed[rel]=path
    semantic=[]
    if scope in {'formal','evidence','workspace'} and options.get('vector_hits'):
        # Reorder only the already selected files. Never add stale, excluded
        # or compatibility-only documents from the vector index.
        semantic=[allowed[row['source_path']] for row in options['vector_hits'] if row.get('source_path') in allowed]

    folder_opt=options.get('folder')
    project_opt=options.get('project')
    norm_folder=None
    valid_filter=True
    if folder_opt:
        cleaned=str(folder_opt).replace('\\','/').strip('/')
        if any(p in {'','..','.'} for p in cleaned.split('/')) or ':' in cleaned:
            valid_filter=False
        else:
            norm_folder=cleaned
    if project_opt and any(c in str(project_opt) for c in '/\\'):
        valid_filter=False

    q_clean=str(query or '').strip()
    valid_query=1<=len(q_clean)<=500
    entities_obj=options.get('entities')
    routing={'expanded_aliases':[],'triggered_paths':[],'one_hop_paths':[]}
    prefixes=()
    if valid_filter and valid_query and scope=='formal':
        if entities_obj is None:
            from .knowledge_entities import KnowledgeEntities
            entities_obj=KnowledgeEntities(context)
        routing=entities_obj.expand_routing(project=project_opt,query=q_clean)
        project_entity=entities_obj.resolve(name=project_opt) if project_opt else None
        prefixes=project_prefixes(project_opt,project_entity,routing)

    source_type_opt=options.get('source_type')
    kind_filter=None
    if valid_filter and (norm_folder or prefixes):
        scoped_files=[p for rel,p in allowed.items() if matches_path(rel,norm_folder,prefixes)]
    else:
        scoped_files=files
    if valid_filter and source_type_opt:
        if source_type_opt=='formal_core':
            scoped_files=[p for p in scoped_files if (_fast_relative(p,resolved_root) or '').startswith('00_系统/')]
        else:
            kind_filter=str(source_type_opt)

    recall=None
    if valid_filter and valid_query:
        recall=recall_candidates(context,scope,q_clean,scoped_files,
                                 extra_terms=routing.get('expanded_aliases') or (),
                                 kind_filter=kind_filter,
                                 folder=norm_folder,
                                 path_prefixes=prefixes,
                                 formal_core=(source_type_opt=='formal_core'))

    call_options=dict(options)
    if entities_obj is not None:
        call_options['entities']=entities_obj

    if recall and recall.get('used'):
        scoped_allowed={}
        for p in scoped_files:
            rel=_fast_relative(p,resolved_root)
            if rel is not None:scoped_allowed[rel]=p
        routing_files=[]
        if scope=='formal':
            trig_set=set(routing.get('triggered_paths') or [])
            one_hops=list(routing.get('one_hop_paths') or [])
            for rel,p in scoped_allowed.items():
                if rel in trig_set or any(rel==hp or rel.startswith(hp.rstrip('/')+'/') for hp in one_hops):
                    routing_files.append(p)
        fts_files=[scoped_allowed[rel] for rel in recall['fts_paths'] if rel in scoped_allowed]
        dirty_files=list(recall['dirty_files'])
        dirty_rel_paths=[]
        for p in dirty_files:
            rel=_fast_relative(p,resolved_root)
            if rel is not None:dirty_rel_paths.append(rel)
        scoped_path_set=set(scoped_allowed.values())
        candidate_files=list(dict.fromkeys([
            *(p for p in semantic if p in scoped_path_set),
            *routing_files,
            *dirty_files,
            *fts_files,
        ]))
        result=search(query,scope,context,candidate_files,limit=max(1,min(int(limit),50)),
                      index_meta=recall,dirty_paths=dirty_rel_paths,
                      shell_by_path=recall.get('shell_by_path'),**call_options)
    else:
        fallback_files=scoped_files if (valid_filter and scope!='workspace') else files
        if scope=='workspace' and valid_query:
            fallback_files=workspace_candidates(context,query)
            if valid_filter and (norm_folder or prefixes):
                scoped_set=set(scoped_files)
                fallback_files=[p for p in fallback_files if p in scoped_set]
        if semantic:
            if valid_filter and (norm_folder or prefixes or source_type_opt=='formal_core'):
                scoped_set=set(scoped_files)
                fallback_files=list(dict.fromkeys([*(p for p in semantic if p in scoped_set),*fallback_files]))
            else:
                fallback_files=list(dict.fromkeys(semantic+fallback_files))
        result=search(query,scope,context,fallback_files,limit=max(1,min(int(limit),50)),
                      index_meta=recall,**call_options)
    if redirects:result['compatibility_redirects']=redirects
    return result
