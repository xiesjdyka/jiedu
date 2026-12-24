"""Bounded, read-only passage retrieval. Scores locate sources, not answer truth."""
import codecs,hashlib,math,re,time
from collections import Counter
from pathlib import Path
from .redaction import redact_secrets

STOP={'什么','怎么','如何','是否','哪些','多少','为何','为什么','现在','时候','一个','这个','那个','可以','需要','之后','之前','了吗','的是','的旧','哪天','一天','哪一','是谁','采用','还是'}
MAX_SCAN_BYTES=16*1024*1024
MAX_FILE_BYTES=2*1024*1024
MAX_FILES=256


def _spread_order(items):
    """Order tokens so short prefixes always cover tail, head, and interior clauses."""
    count=len(items)
    if count<=2:
        return list(items)
    picked=[];seen=set()
    def _take(idx):
        if 0<=idx<count and idx not in seen:
            seen.add(idx);picked.append(idx)
    _take(count-1);_take(0)
    queue=[(0,count-1)]
    while queue and len(picked)<count:
        next_queue=[]
        for lo,hi in queue:
            if hi-lo<=1:continue
            mid=(lo+hi)//2
            _take(mid)
            next_queue.append((mid,hi))
            next_queue.append((lo,mid))
        queue=next_queue
    return [items[i] for i in picked]


def _split_terms(query):
    """Extract Latin/numeric tokens and CJK n-grams with whole-token stop-word downgrade."""
    latin=list(dict.fromkeys(re.findall(r'[a-z0-9]+(?:[._+-][a-z0-9]+)*',query.casefold())))
    strong_by_n={4:[],3:[],2:[]};soft=[]
    runs=re.findall(r'[\u3400-\u9fff]+',query)
    for run in runs:
        if run in STOP:
            soft.append(run)
            continue
        for n in (4,3,2):
            for i in range(len(run)-n+1):
                gram=run[i:i+n]
                if gram in STOP:
                    soft.append(gram)
                else:
                    strong_by_n[n].append(gram)
    buckets=[
        _spread_order(latin),
        _spread_order(list(dict.fromkeys(strong_by_n[4]))),
        _spread_order(list(dict.fromkeys(strong_by_n[3]))),
        _spread_order(list(dict.fromkeys(strong_by_n[2]))),
    ]
    strong=[]
    max_len=max((len(b) for b in buckets),default=0)
    for i in range(max_len):
        for b in buckets:
            if i<len(b):
                strong.append(b[i])
    strong=list(dict.fromkeys(strong))
    soft=list(dict.fromkeys(soft))
    if not strong and not soft:
        soft=list(dict.fromkeys(run for run in runs if run))
    return strong,soft


def terms(query):
    strong,soft=_split_terms(query)
    return (strong or soft)[:160]


def _norm_for_vector(text):
    return re.sub(r'\s+','',redact_secrets(text)).casefold()


def _vector_matches(match_texts,v_norm):
    if not v_norm:
        return False
    for part in match_texts:
        if not part:
            continue
        if part in v_norm:
            return True
        if len(v_norm)>=24 and v_norm in part:
            return True
    return False

def file_version(stat):
    return hashlib.sha256(str((stat.st_dev,stat.st_ino,stat.st_size,stat.st_mtime_ns,stat.st_ctime_ns)).encode()).hexdigest()

def _passage_identity(text):
    # Export wrappers are not a second piece of evidence. Strip only known
    # leading metadata; retain the returned text and every source coordinate.
    lines=text.splitlines()
    while lines and (not lines[0].strip() or re.match(r'^\s*(?:[-*]\s*)?(?:timestamp|attachment_refs|attachment_status)\s*:',lines[0],re.I)):
        lines.pop(0)
    return re.sub(r'\s+','','\n'.join(lines)).casefold()

_METADATA_KEYS=frozenset({
    'project','updated','date','status','source_path','source_sha256','source_entry_id','jiedu_derived',
    'document_role','valid_from','valid_until','superseded_by','supersedes','source_version',
})


def metadata(text):
    from .knowledge_entities import parse_frontmatter
    raw_meta,body=parse_frontmatter(text)
    begin=len(text)-len(body) if (raw_meta or body!=text) else 0
    meta={}
    for key in _METADATA_KEYS:
        if key not in raw_meta:continue
        value=raw_meta[key]
        if isinstance(value,str):meta[key]=value
        elif isinstance(value,list):
            if value:meta[key]=', '.join(str(item) for item in value)
        elif isinstance(value,dict):
            if value:meta[key]=str(value)
        elif value is not None:meta[key]=str(value)
    return meta,begin

def _paragraph_passages(text,begin=0):
    headings=[];offset=0;line_no=1;pending=[];start=begin;start_line=1;message_id=None;message_role=None;message_order=-1
    def row(end):return {'text':text[start:end].strip(),'start':start,'end':end,'line_start':start_line,'line_end':line_no-1,
                         'section_title':' / '.join(h[1] for h in headings),'message_id':message_id,
                         'message_role':message_role,'message_order':message_order}
    for line in text.splitlines(keepends=True):
        heading=re.match(r'^(#{1,6})\s+(.+)',line)
        if offset>=begin:
            # Raw conversations are message records. Blank lines inside one message
            # are formatting, not independent retrieval units.
            if heading or (not line.strip() and message_id is None) or (message_id is not None and pending and offset-start>=1400):
                if pending:yield row(offset);pending=[]
            if heading:
                depth=len(heading[1]);headings=[h for h in headings if h[0]<depth]+[(depth,heading[2].strip())]
                message=re.fullmatch(r'MESSAGE\s+([^｜|\s]+)\s*[｜|]\s*(USER|ASSISTANT)',heading[2].strip(),re.I)
                if message:
                    message_id=message.group(1);message_role=message.group(2).upper();message_order+=1
                else:
                    legacy=re.fullmatch(r'(USER|ASSISTANT|SYSTEM)',heading[2].strip(),re.I)
                    if legacy:
                        message_order+=1;message_id=f'legacy-{message_order+1:06d}';message_role=legacy.group(1).upper()
            elif line.strip():
                # Extremely long single lines are split into bounded passages.
                if not pending:start=offset;start_line=line_no
                pending.append(line)
                if message_id is not None and len(line)>1800:
                    if offset>start:yield row(offset)
                    for part in range(0,len(line),1220):
                        yield {'text':line[part:part+1400].strip(),'start':offset+part,'end':offset+min(part+1400,len(line)),
                               'line_start':line_no,'line_end':line_no,'section_title':' / '.join(h[1] for h in headings),
                               'message_id':message_id,'message_role':message_role,'message_order':message_order}
                    pending=[]
        offset+=len(line);line_no+=1
    if pending:yield row(offset)


def passages(text,begin=0):
    """Keep Markdown premises, quotations and their consequence in one read unit.

    Blank lines are layout, not sentence boundaries. Units may exceed the excerpt
    budget; callers must then expose truncation and continue the pinned source.
    No inferred context crosses a heading, separator or raw-message identity.
    """
    pending=None
    for part in _paragraph_passages(text,begin):
        separator=bool(re.fullmatch(r'\s*(?:-{3,}|\*{3,}|_{3,})\s*',part['text']))
        same=bool(pending and not part.get('message_id') and not pending.get('message_id')
                  and pending['section_title']==part['section_title']
                  and not re.search(r'(?m)^\s*(?:#{1,6}\s|[-*_]{3,}\s*$)',text[pending['end']:part['start']]))
        previous=(pending or {}).get('text','').rstrip()
        # Include quoted premises/lists after a colon, incomplete sentences,
        # and explicit continuations even if an earlier block has punctuation.
        unfinished=bool(previous and not re.search(r'[。！？.!?；;][”’"\')）\]]*$',previous))
        continuation=bool(re.match(r'\s*(?:[>\s]*)?(?:才|就|否则|那么|但|然而|因此|所以|除非|并不|也不|而不|而是|方可|then\b|otherwise\b|but\b|unless\b)',part['text'],re.I))
        if same and not separator and (unfinished or continuation):
            pending={**pending,'end':part['end'],'line_end':part['line_end'],
                     'text':text[pending['start']:part['end']].strip(),
                     '_match_texts':pending.get('_match_texts',[pending['text']])+[part['text']]}
        else:
            if pending:yield pending
            pending=None if separator else part
    if pending:yield pending

def _window_context(row,source_passages,remaining):
    if remaining<=0:return None,0
    if row.get('message_id'):
        grouped=[]
        for passage in source_passages:
            if not passage.get('message_id'):continue
            if grouped and grouped[-1]['message_id']==passage['message_id']:
                grouped[-1]['parts'].append(passage)
            else:grouped.append({'message_id':passage['message_id'],'role':passage.get('message_role'),'order':passage.get('message_order',-1),'parts':[passage]})
        index=next((i for i,item in enumerate(grouped) if item['message_id']==row['message_id']),None)
        if index is None:return None,0
        window=grouped[max(0,index-1):min(len(grouped),index+3)];messages=[];used=0;truncated=0
        for item in window:
            body='\n\n'.join(part['text'] for part in item['parts']).strip();keep=min(len(body),900,max(0,remaining-used))
            if keep<=0:break
            first,last=item['parts'][0],item['parts'][-1]
            messages.append({'message_id':item['message_id'],'role':item['role'],'message_order':item['order'],
                             'content':body[:keep],'content_truncated':keep<len(body),'is_hit':item['message_id']==row['message_id'],
                             'position':{'line_start':first['line_start'],'line_end':last['line_end']}})
            used+=keep;truncated+=max(0,len(body)-keep)
        return {'kind':'message_window','messages':messages,'window':{'before':1,'after':2},
                'omitted':{'messages_outside_window':max(0,len(grouped)-len(window)),'characters_due_to_budget':truncated}},used
    index=next((i for i,item in enumerate(source_passages) if item['start']==row.get('start')),None)
    if index is None:return None,0
    window=source_passages[max(0,index-1):min(len(source_passages),index+2)];sections=[];used=0;truncated=0
    for item in window:
        body=item['text'];keep=min(len(body),500,max(0,remaining-used))
        if keep<=0:break
        sections.append({'section_title':item['section_title'],'content':body[:keep],'content_truncated':keep<len(body),
                         'is_hit':item['start']==row.get('start'),'position':{'line_start':item['line_start'],'line_end':item['line_end']}})
        used+=keep;truncated+=max(0,len(body)-keep)
    return {'kind':'section_window','sections':sections,'window':{'before':1,'after':1},
            'omitted':{'passages_outside_window':max(0,len(source_passages)-len(window)),'characters_due_to_budget':truncated}},used

def project_prefixes(project, project_entity, routing):
    if not project:
        return ()
    if not project_entity:
        return ('02_项目/'+project,)
    return (*routing.get('expanded_paths',[]), *routing.get('one_hop_paths',[]),
            '02_项目/'+project_entity['name'], '02_项目/'+project)


def matches_path(relative, folder, prefixes):
    if folder and not relative.startswith(folder+'/'):
        return False
    return not prefixes or any(relative==p or relative.startswith(p.rstrip('/')+'/') for p in prefixes)


_STRUCTURED_MSG_HEADING_RE = re.compile(r'MESSAGE\s+[^｜|\s]+\s*[｜|]\s*(?:USER|ASSISTANT)', re.I)
_STRUCTURED_ROLE_HEADING_RE = re.compile(r'(?:USER|ASSISTANT|SYSTEM)', re.I)


def _strip_structured_section(section_title: str) -> str:
    """Remove trailing/structural chat message header segments so template words cannot trigger exemption."""
    if not section_title:
        return ''
    kept = []
    for part in section_title.split(' / '):
        stripped = part.strip()
        if not stripped:
            continue
        if _STRUCTURED_MSG_HEADING_RE.fullmatch(stripped) or _STRUCTURED_ROLE_HEADING_RE.fullmatch(stripped):
            continue
        kept.append(stripped)
    return ' / '.join(kept)


def _short_shell_exempt(query: str, body_folded: str, section_folded: str, title_folded: str) -> bool:
    """Exempt short shells from 0.35x downweighting when a >=4-char query phrase matches verbatim."""
    q = (query or '').strip().casefold()
    if len(q) >= 4 and (q in body_folded or q in section_folded or q in title_folded):
        return True
    for phrase in re.findall(r'[\u3400-\u9fff0-9a-z._+-]+', q):
        if len(phrase) >= 4 and (phrase in body_folded or phrase in section_folded or phrase in title_folded):
            return True
    return False


def _evidence_is_short_shell(context, path: Path, relative: str, shell_by_path: dict | None) -> bool:
    if shell_by_path is not None and relative in shell_by_path:
        return bool(shell_by_path[relative])
    if path.name.casefold() != 'conversation.md':
        return False
    try:
        import json as _json
        from .knowledge_wiki import _is_short_shell, _locate_session_metadata
        located = _locate_session_metadata(context, path)
        if not located:
            return False
        manifest_path, messages_path = located
        manifest = _json.loads(manifest_path.read_text('utf-8-sig'))
        if not isinstance(manifest, dict):
            return False
        return bool(_is_short_shell(path, manifest, messages_path))
    except (OSError, ValueError, UnicodeError):
        return False


def search(query,scope,context,files,*,limit=10,candidate_budget=80,excerpt_budget=6000,folder=None,project=None,source_type=None,vector_hits=(),requested_mode='keyword',entities=None,as_of=None,index_meta=None,dirty_paths=None,shell_by_path=None):
    started=time.perf_counter();query=query.strip()
    if not query or len(query)>500:raise ValueError('查询须为 1–500 个字符')
    if folder:
        folder=folder.replace('\\','/').strip('/')
        if any(p in {'','..','.'} for p in folder.split('/')) or ':' in folder:raise ValueError('目录筛选必须是工作区内相对目录')
    if project and any(c in project for c in '/\\'):raise ValueError('项目筛选只接受项目名')
    from .knowledge_entities import KnowledgeEntities, normalize_as_of_date, resolve_temporal_status
    effective_as_of=normalize_as_of_date(as_of)
    if entities is None:
        entities=KnowledgeEntities(context)
    routing=entities.expand_routing(project=project,query=query) if scope=='formal' else {'matched_entity':None,'expanded_aliases':[],'expanded_paths':[],'one_hop_paths':[],'triggered_paths':[],'triggered_docs':[],'suppressed_triggers':[]}
    project_entity=entities.resolve(name=project) if project and scope=='formal' else None
    prefixes=project_prefixes(project,project_entity,routing) if scope=='formal' else ()
    base_qt=terms(query)
    alias_qt=[]
    if scope=='formal' and routing.get('expanded_aliases'):
        for alias in routing['expanded_aliases']:
            for t in terms(alias):
                if t not in base_qt and t not in alias_qt:alias_qt.append(t)
    qt=list(dict.fromkeys(base_qt+alias_qt))
    one_hop_paths=list(routing.get('one_hop_paths') or []) if scope=='formal' else []
    triggered_by_path={item['path']:item for item in (routing.get('triggered_docs') or []) if item.get('path')} if scope=='formal' else {}
    def _in_one_hop(rel_path:str)->bool:
        return bool(one_hop_paths and any(rel_path==p or rel_path.startswith(p.rstrip('/')+'/') for p in one_hop_paths))
    resolved_root=context.root.resolve()
    vector_by_path={}
    for idx,v in enumerate(vector_hits,1):
        sp=v.get('source_path')
        if not sp:continue
        v_norm=_norm_for_vector(v.get('content','') or '')
        if v_norm:vector_by_path.setdefault(sp,[]).append((idx,v_norm))
    scan_files=list(files)
    if scope=='formal' and (triggered_by_path or one_hop_paths):
        def _priority_key(item_path):
            try:
                rel_p=item_path.resolve().relative_to(resolved_root).as_posix()
            except (OSError,ValueError):
                return 2
            if rel_p in triggered_by_path:return 0
            if _in_one_hop(rel_p):return 1
            return 2
        scan_files.sort(key=_priority_key)
    documents=[];skipped=Counter();bytes_read=0;file_count=0;rows=[];source_passages={}
    dirty_set=set(dirty_paths or ());dirty_scanned_set=set()
    for path in scan_files:
        try:
            relative=path.resolve().relative_to(resolved_root).as_posix()
            first=relative.split('/')[0]
            if path.is_symlink():continue
            if scope=='workspace':
                from .search_scopes import RESERVED_ROOTS, EXCLUDED_PARTS
                if first.casefold() in {name.casefold() for name in RESERVED_ROOTS}:continue
                if any(part.startswith('.') or part.casefold() in EXCLUDED_PARTS for part in relative.split('/')[:-1]):continue
            elif first not in ({'00_系统','01_当前状态','02_项目','03_知识'} if scope=='formal' else {'90_原始档案'} if scope=='evidence' else {'99_收件箱'}):continue
            if not matches_path(relative,folder,prefixes):continue
            if file_count>=MAX_FILES or bytes_read>=MAX_SCAN_BYTES or time.perf_counter()-started>3:
                skipped['scan_budget']+=1;break
            stat=path.stat();version=file_version(stat)
            with path.open('rb') as handle:raw=handle.read(min(MAX_FILE_BYTES,MAX_SCAN_BYTES-bytes_read))
            bytes_read+=len(raw);file_count+=1
            if relative in dirty_set:dirty_scanned_set.add(relative)
            if file_version(path.stat())!=version:skipped['changed_during_scan']+=1;continue
            partial=len(raw)<stat.st_size
            if partial:skipped['file_byte_budget']+=1
            text=codecs.getincrementaldecoder('utf-8')(errors='strict').decode(raw,final=not partial);meta,begin=metadata(text)
            parsed=list(passages(text,begin));source_passages[relative]=parsed
            has_messages=any(item.get('message_id') for item in parsed)
            kind='derived_document' if meta.get('jiedu_derived')=='true' else 'raw_chat' if scope=='evidence' and has_messages else 'source_document' if scope in {'evidence','workspace'} else 'vault_document'
            if source_type and source_type not in {kind,'formal_core' if relative.startswith('00_系统/') else kind}:continue
            is_short_shell=_evidence_is_short_shell(context,path,relative,shell_by_path) if scope=='evidence' else False
            session_shape=('short_shell' if is_short_shell else 'normal' if (kind=='raw_chat' or path.name.casefold()=='conversation.md') else 'document') if scope=='evidence' else None
            doc_terms=set();seen=set();fallback_seen=set();doc_rows=[];fallback_candidates=[];previous_char=0;previous_byte=0
            digest=hashlib.sha256(raw).hexdigest() if not partial else None
            doc_cond=entities.evaluate_document_conditions(relative,query) if scope=='formal' else None
            has_conditions=bool(doc_cond and (doc_cond['triggers'] or doc_cond['applies_when'] or doc_cond['not_when']))
            excluded_by_not_when=bool(doc_cond and doc_cond['excluded_by_not_when'])
            is_one_hop=(scope=='formal') and _in_one_hop(relative)
            trigger_info=triggered_by_path.get(relative) if scope=='formal' else None
            trigger_active=bool(trigger_info and not excluded_by_not_when)
            cond_fields=({'triggers':doc_cond['triggers'],'applies_when':doc_cond['applies_when'],'not_when':doc_cond['not_when'],
                          'condition_match':{'status':doc_cond['status'],'matched_triggers':doc_cond['matched_triggers'],
                                             'matched_applies_when':doc_cond['matched_applies_when'],
                                             'matched_not_when':doc_cond['matched_not_when'],
                                             'excluded_by_not_when':excluded_by_not_when}}
                         if has_conditions else {})
            def _build_row(p_item,present_terms,folded_body,vec_rank,b_start,b_end):
                sec=p_item['section_title']
                declared_role=meta.get('document_role','');known_roles={'current_snapshot','live_state','historical_record','dated_review','source','evidence','stable_definition'}
                role=declared_role if declared_role in known_roles else 'source' if scope in {'evidence','workspace'} else declared_role
                temporal=resolve_temporal_status(meta,declared_role=role,scope=scope,section_title=sec,as_of=effective_as_of)
                dates=re.findall(r'20\d{2}-\d{2}-\d{2}',sec)
                vector_hit=vector_hits[vec_rank-1] if vec_rank else {}
                shell_fields=({'session_shape':session_shape} if session_shape is not None else {})
                exempt_sec=_strip_structured_section(sec).casefold()
                exempt_title='' if path.name.casefold()=='conversation.md' else path.stem.casefold()
                shell_exempt=bool(is_short_shell and _short_shell_exempt(query,folded_body,exempt_sec,exempt_title))
                return {**p_item,'role':p_item.get('message_role'),'source_path':relative,'document_title':path.stem,'title':path.stem,'scope':scope,'project':meta.get('project') or (Path(relative).parts[1] if relative.startswith('02_项目/') else None),'source_type':kind,'version':version,'source_version':vector_hit.get('source_version') or digest,'session_id':vector_hit.get('session_id'),'sha256':digest,'chunk_id':f'p1-{version}-{b_start}','position':{'byte_start':b_start,'byte_end':b_end,'line_start':p_item['line_start'],'line_end':p_item['line_end']},'document_date':meta.get('updated') or meta.get('date'),'section_dates':dates,'document_role':role or None,'validity':{k:meta.get(k) for k in ('valid_from','valid_until','superseded_by','supersedes','source_version') if meta.get(k)},'temporal_status':temporal,'source':{k:v for k,v in meta.items() if k.startswith('source_')},'verification':'ocr_unverified' if kind=='derived_document' and ('OCR' in text[:begin+1500] or 'ocr' in text[:begin+1500]) else 'unconfirmed_inbox' if scope=='inbox' else 'raw_evidence' if scope in {'evidence','workspace'} else 'source_statement',**cond_fields,**shell_fields,'_present':present_terms,'_folded':folded_body,'_vector_rank':vec_rank,'_one_hop':is_one_hop,'_trigger_active':trigger_active,'_matched_triggers':list(trigger_info.get('matched_triggers') or []) if trigger_active else [],'_matched_applies_when':list(doc_cond['matched_applies_when']) if doc_cond else [],'_excluded_by_not_when':excluded_by_not_when,'_short_shell':is_short_shell,'_shell_exempt':shell_exempt}
            for p in parsed:
                body=p['text'];folded=body.casefold();section=p['section_title'];searchable=folded+' '+section.casefold()
                present=[t for t in qt if t in searchable]
                normalized=re.sub(r'\s+','',body).casefold()
                # Existing vectors may be redacted or split across long paragraphs/messages.
                # Normalize both sides with identical secret redaction and whitespace removal,
                # then relocate bidirectionally (requiring >=24 chars for reverse containment).
                path_vectors=vector_by_path.get(relative)
                if path_vectors:
                    raw_parts=list(p.get('_match_texts',(body,)))
                    if len(raw_parts)>1:raw_parts.append(body)
                    match_texts=list(dict.fromkeys(m for m in (_norm_for_vector(part) for part in raw_parts) if m))
                    vector_rank=next((rank for rank,v_norm in path_vectors if _vector_matches(match_texts,v_norm)),None)
                else:
                    vector_rank=None
                if not present and not vector_rank:
                    if (is_one_hop or trigger_active) and not excluded_by_not_when and not (vector_hits and requested_mode=='vector') and normalized not in fallback_seen and len(fallback_candidates)<2:
                        fallback_seen.add(normalized)
                        fallback_candidates.append((p,folded))
                    continue
                if normalized in seen:continue
                if vector_hits and requested_mode=='vector' and not vector_rank:continue
                seen.add(normalized);doc_terms.update(present)
                byte_start=previous_byte+len(text[previous_char:p['start']].encode('utf-8'));byte_end=byte_start+len(text[p['start']:p['end']].encode('utf-8'))
                previous_char=p['start'];previous_byte=byte_start
                doc_rows.append(_build_row(p,present,folded,vector_rank,byte_start,byte_end))
            if not doc_rows and fallback_candidates:
                for p,folded in fallback_candidates:
                    byte_start=len(text[:p['start']].encode('utf-8'))
                    byte_end=byte_start+len(text[p['start']:p['end']].encode('utf-8'))
                    doc_rows.append(_build_row(p,[],folded,None,byte_start,byte_end))
            documents.append(doc_terms);rows.extend(doc_rows)
        except (OSError,ValueError,UnicodeError):skipped['unreadable_or_encoding']+=1
    df=Counter(t for r in rows for t in set(r['_present']));n=max(1,len(rows));project_names={r['project'] for r in rows if r.get('project')}
    named=[p for p in project_names if p in query]
    expanded_aliases=list(routing.get('expanded_aliases') or []) if scope=='formal' else []
    if scope=='formal' and routing.get('matched_entity'):
        mname=routing['matched_entity'].get('name')
        if mname and mname in project_names and mname not in named:
            named.append(mname)
    named_tokens=list(dict.fromkeys([*named,*expanded_aliases]))
    stripped_named=query
    for token in sorted(named_tokens,key=len,reverse=True):
        stripped_named=stripped_named.replace(token,' ')
    residual_strong,_=_split_terms(stripped_named)
    project_only=bool(named) and (not any(not any(term in name for name in named_tokens) for term in base_qt) or not residual_strong)
    historic=bool(re.search(r'以前|当时|旧方案|历史方案|历史决定|最初|早期|20\d{2}-\d{2}-\d{2}',query))
    current_intent=bool(re.search('现在|目前|最新|当前',query)) and not historic
    alias_set=set(alias_qt)
    rows=[r for r in rows if (not named or not r.get('project') or r['project'] in named or _in_one_hop(r['source_path']) or r.get('_trigger_active'))
          and (r['_vector_rank'] or (project_only and r.get('project') in named) or
               _in_one_hop(r['source_path']) or r.get('_trigger_active') or
               any(t in r['_folded'] and (t in alias_set or not any(t in p for p in named)) for t in r['_present']))]
    for r in rows:
        matched=r['_present'];body=r['_folded'];section=r['section_title'].casefold()
        score=sum((math.log(1+(n-df[t]+.5)/(df[t]+.5)))*(1+math.log(1+min(body.count(t),3)) if t in body else .45)*(len(t)**.7) for t in matched)
        score/=1+max(0,len(body)-300)/1800
        if query.casefold() in body:score+=8
        if named and r.get('project') not in named:score*=.2
        if r.get('_trigger_active'):
            score+=1.2+0.3*min(len(r.get('_matched_triggers') or []),4)+(0.8 if r.get('_matched_applies_when') else 0.0)
        elif not matched and r.get('_one_hop') and not r.get('_excluded_by_not_when'):
            score=max(score,0.45)
        if not r.get('_trigger_active') and r.get('_matched_applies_when') and not r.get('_excluded_by_not_when'):
            score*=1.15
        if r.get('_excluded_by_not_when'):
            score*=.25
        if r['temporal_status']=='current_authoritative':score*=.72 if historic else 1.65
        elif r['temporal_status']=='historical_explicit':score*=1.35 if historic else .48
        if historic and any(d in query for d in r['section_dates']):score*=1.4
        if not historic and re.search('最新|当前|已确认',section):score*=1.15
        if r.get('_short_shell') and not r.get('_shell_exempt'):
            score*=.35
        # A vector row may have been embedded with bounded neighboring context.
        # Keep the semantic rank, but also reward evidence present in the text
        # we actually return so a short adjacent boilerplate message cannot
        # outrank an exact current decision merely because its neighbor matched.
        r['_lexical_score']=score
        if r['_vector_rank']:
            vec_boost=(100/(20+r['_vector_rank']))*(.25 if r.get('_excluded_by_not_when') else 1.0)
            if r.get('_short_shell') and not r.get('_shell_exempt'):
                vec_boost*=.35
            score+=vec_boost
        r['score']=round(score,6);r['match_count']=r['score'];r['matched_terms']=matched[:20]
    if requested_mode=='hybrid' and any(r['_vector_rank'] for r in rows):
        # Fuse ranks, not incomparable raw lexical scores and semantic ranks.
        # Preserve temporal weighting, not_when exclusion, and short-shell downweighting under RRF.
        lexical=sorted((r for r in rows if r['_lexical_score']>0),key=lambda r:-r['_lexical_score'])
        for rank,r in enumerate(lexical,1):r['_lexical_rank']=rank
        for r in rows:
            fused=sum(1/(60+rank) for rank in (r.get('_lexical_rank'),r['_vector_rank']) if rank)
            if r['temporal_status']=='current_authoritative':fused*=.6 if historic else 1.15
            elif r['temporal_status']=='historical_explicit':fused*=1.15 if historic else .6
            if r.get('_excluded_by_not_when'):fused*=.25
            if r.get('_short_shell') and not r.get('_shell_exempt'):fused*=.35
            r['score']=round(fused,8)
            r['match_count']=r['score']
    rows.sort(key=lambda r:(bool(current_intent and r['temporal_status']=='historical_explicit'),bool(r.get('_excluded_by_not_when')),-r['score'],r['source_path'],r['start']))
    # Reserve guaranteed slots (at most min(2, limit - 1), lowest rank #2) for active
    # non-excluded trigger cards so RRF or many same-topic notes never drown them out,
    # while never displacing rank #1 or letting many trigger cards fill all results.
    trigger_quota=min(2,max(0,limit-1))
    if trigger_quota>0 and len(rows)>1:
        top_row=rows[0]
        top_identity=_passage_identity(top_row['text'])
        guaranteed_paths=set()
        if top_row.get('_trigger_active') and not top_row.get('_excluded_by_not_when'):
            guaranteed_paths.add(top_row['source_path'])
        promoted=[];promoted_ids=set();promoted_identities={top_identity}
        for r in rows[1:]:
            if len(guaranteed_paths)>=trigger_quota:break
            if (r.get('_trigger_active') and not r.get('_excluded_by_not_when')
                    and not (current_intent and r['temporal_status']=='historical_explicit')
                    and r['source_path'] not in guaranteed_paths):
                ident=_passage_identity(r['text'])
                if ident in promoted_identities:continue
                guaranteed_paths.add(r['source_path']);promoted_identities.add(ident)
                promoted.append(r);promoted_ids.add(id(r))
        if promoted:
            rows=[top_row,*promoted,*(r for r in rows[1:] if id(r) not in promoted_ids)]
    # Candidate computation and returned body are separately bounded.
    candidates=rows[:max(limit,min(200,candidate_budget))];selected=[];selected_rows=[];seen={};per_file=Counter();used=0
    for r in candidates:
        key=_passage_identity(r['text'])
        if key in seen:
            sources=seen[key].setdefault('duplicate_sources',[])
            if len(sources)<5:sources.append({'source_path':r['source_path'],'chunk_id':r['chunk_id'],'message_id':r.get('message_id')})
            continue
        if per_file[r['source_path']]>=2 or len(selected)>=limit or used>=excerpt_budget:continue
        text=r['text'];keep=min(len(text),1200,excerpt_budget-used)
        if keep<=0:break
        per_file[r['source_path']]+=1
        out={k:v for k,v in r.items() if not k.startswith('_') and k not in {'text','start','end','line_start','line_end'}}
        out.update(content=text[:keep],excerpt=text[:keep],excerpt_truncated=keep<len(text),rank=len(selected)+1,search_method='keyword',
                   support={'status':'candidate_only','answer_supported':False,'basis':'search_match_requires_source_read'},
                   read={'source_path':r['source_path'],'chunk_id':r['chunk_id'],'page_bytes':8192})
        selected.append(out);selected_rows.append(r);seen[key]=out;used+=keep
    context_limit=min(4000,max(0,excerpt_budget));context_used=0;context_candidates=0
    for out,row in zip(selected,selected_rows):
        window,window_used=_window_context(row,source_passages.get(row['source_path'],[]),context_limit-context_used)
        if window:
            out['context']=window;context_used+=window_used
            context_candidates+=len(window.get('messages',window.get('sections',[])))
    scan_payload={'files':file_count,'bytes':bytes_read,'complete':not skipped,'limits':{'files':MAX_FILES,'bytes':MAX_SCAN_BYTES,'bytes_per_file':MAX_FILE_BYTES,'seconds':3},'omitted':dict(skipped)}
    if isinstance(index_meta,dict):
        if index_meta.get('used'):
            dirty_scanned=len(dirty_scanned_set)
            dirty_skipped=max(0,len(dirty_set)-dirty_scanned)
            if dirty_skipped>0:
                skipped['scan_budget']=max(skipped.get('scan_budget',0),dirty_skipped)
                scan_payload['omitted']=dict(skipped)
                scan_payload['complete']=False
            if index_meta.get('truncated'):
                skipped['fts_scan_cap']=max(skipped.get('fts_scan_cap',0),1)
                scan_payload['omitted']=dict(skipped)
                scan_payload['complete']=False
            idx_info={'state':index_meta.get('state','ready'),'covered':int(index_meta.get('covered',0)),'dirty_scanned':dirty_scanned,'dirty_skipped':dirty_skipped}
            if index_meta.get('truncated'):
                idx_info['truncated']=True
            scan_payload['index']=idx_info
        else:
            total_unindexed=int(index_meta.get('total',len(scan_files)))
            dirty_skipped=max(0,total_unindexed-file_count) if skipped.get('scan_budget') else 0
            idx_info={'state':index_meta.get('state','missing'),'covered':0,'dirty_scanned':file_count,'dirty_skipped':dirty_skipped}
            if index_meta.get('fallback_reason'):
                idx_info['fallback_reason']=index_meta['fallback_reason']
            scan_payload['index']=idx_info
    return {'query':query,'scope':scope,'results':selected,'returned':len(selected),'matched_files':len({r['source_path'] for r in rows}),'matched_passages':len(rows),'vector_matched_passages':sum(bool(r['_vector_rank']) for r in rows),'context_passages':context_candidates,'candidate_count':len(candidates),'boundary':'explicit','vector_used':False,'answer_supported':False,'answer_status':'candidates_require_reading' if selected else 'no_supported_match_in_scanned_content','scan':scan_payload,'budgets':{'candidate_limit':candidate_budget,'result_limit':limit,'excerpt_characters_limit':excerpt_budget,'returned_characters':used,'context_characters_limit':context_limit,'context_returned_characters':context_used},'notice':'检索只定位候选出处，不代表答案已确认或完成历史审查；请展开正文核对时间与来源。','elapsed_ms':round((time.perf_counter()-started)*1000,3)}
