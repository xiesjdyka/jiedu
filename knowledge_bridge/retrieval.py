"""One scoped passage contract for UI, MCP and direct clients."""
import json
import time
from pathlib import Path
from .passage_search import file_version, matches_path, project_prefixes
from .search_scopes import EXCLUDED_PARTS, search_scope
from .workspace import active_workspace

MODES={'keyword','vector','hybrid'}
SCOPES={'formal','evidence','inbox','workspace'}
FORMAL_PREFIXES=('00_系统/','01_当前状态/','02_项目/','03_知识/')

MODEL_READY_WAIT_SECONDS = 5.0

def _lookup_entity_doc(entities, target):
    getter = getattr(entities, 'get_document', None)
    if callable(getter):
        return getter(target)
    docs = getattr(entities, 'documents', None) or {}
    doc = docs.get(target)
    if doc is not None:
        return doc
    cf = str(target).casefold()
    for key, value in docs.items():
        if str(key).casefold() == cf:
            return value
    return None


def _latest_replacement(entities, source, folder, prefixes):
    """Return the final edge only for a complete, in-scope, acyclic chain."""
    seen = {str(source['path']).casefold()}
    edge = source['superseded_by']
    while edge:
        target = edge['path']
        target_cf = str(target).casefold()
        if target_cf in seen or not matches_path(target, folder, prefixes):
            return None
        if any(part.casefold() in EXCLUDED_PARTS for part in Path(target).parts[:-1]):
            return None
        doc = _lookup_entity_doc(entities, target)
        if not doc:
            return None
        canonical_path = doc.get('path') or target
        if not matches_path(canonical_path, folder, prefixes):
            return None
        if not doc['superseded_by']:
            if canonical_path != target:
                return {**edge, 'path': canonical_path, 'title': doc.get('title') or edge.get('title')}
            return edge
        seen.add(target_cf)
        seen.add(str(canonical_path).casefold())
        edge = doc['superseded_by']

def query_model_status(core):
    """Wake on actual search; bounded cold-start wait, never on status polling."""
    current=core.local_model_status()
    if current['state'] not in {'available_unloaded','loading'}:return current
    deadline=time.monotonic()+MODEL_READY_WAIT_SECONDS
    core.start_model_warmup()
    while True:
        current=core.local_model_status()
        if current['state'] not in {'available_unloaded','loading'}:return current
        remaining=deadline-time.monotonic()
        if remaining<=0:return current
        time.sleep(min(.1,remaining))

class DirectoryRetrievalContext:
    def __init__(self,root):
        self.root=Path(root).resolve();self.formal_roots=tuple(self.root/n for n in ('00_系统','01_当前状态','02_项目','03_知识'))
        self.raw_archive=self.root/'90_原始档案';self.inbox=self.root/'99_收件箱';self.initialized=True
        self.workspace_id=None
    @property
    def indices(self):return self.root/'.jiedu'/'index'
    @property
    def queues(self):return self.root/'.jiedu'/'queue'
    def relative(self,path):return Path(path).resolve().relative_to(self.root).as_posix()
    def index_root(self,scope):return self.root/'.jiedu'/'index'/scope

class RetrievalService:
    def __init__(self,context=None,*,vector_backend=True,vector_backend_reason=None):
        self.context=context or active_workspace();self.vector_backend=vector_backend;self.vector_backend_reason=vector_backend_reason
        if not self.context.initialized:raise ValueError('检索需要已初始化工作区')
    @classmethod
    def for_root(cls,root):return cls(DirectoryRetrievalContext(root),vector_backend=False)
    def search(self,query,*,mode='hybrid',scope='formal',limit=10,source_type=None,folder=None,project=None,include_context=True,candidate_budget=80,excerpt_budget=6000,as_of=None):
        if mode not in MODES or scope not in SCOPES:raise ValueError('无效检索模式或范围')
        limit=max(1,min(int(limit),50));candidate_budget=max(limit,min(200,int(candidate_budget)));excerpt_budget=max(256,min(12000,int(excerpt_budget)))
        from .knowledge_entities import (
            KnowledgeEntities, _RETROSPECTIVE_HISTORY_QUERY_RE,
            evaluate_validity_window, normalize_as_of_date, parse_frontmatter, resolve_temporal_status,
        )
        effective_as_of=normalize_as_of_date(as_of)
        entities=KnowledgeEntities(self.context)
        vector=[];reason=None;embedding_ran=False;model_state=None;freshness=None
        if mode!='keyword':
            if scope=='inbox':reason='收件箱使用本地段落检索'
            elif not self.vector_backend:reason=self.vector_backend_reason or '该目录调用未连接向量索引'
            else:
                from . import core
                backend=core
                if scope=='evidence':
                    from . import evidence_index as backend
                elif scope=='workspace':
                    from . import workspace_vector as backend
                model_state=(query_model_status(core) if Path(core.VAULT).resolve()==self.context.root.resolve()
                             else core.local_model_status())
                if Path(core.VAULT).resolve()!=self.context.root.resolve():reason='向量索引工作区不匹配'
                elif model_state.get('installation_state')=='extension_missing':reason='未安装语义搜索增强包，当前使用全文段落检索'
                elif model_state['state']=='unavailable':reason='本机没有完整的向量模型缓存，已回退段落检索'
                elif model_state['state'] in {'available_unloaded','loading'}:
                    reason='本机向量模型仍在加载，本次先返回关键词结果；加载完成后的查询会自动使用语义检索，闲置10分钟后释放内存'
                elif model_state['state']=='load_failed':reason='本机向量模型加载失败，已回退段落检索'
                elif core.model_busy():reason='后台索引或其他请求占用共享向量模型，本次使用段落检索；未等待后台索引完成'
                else:
                    freshness=(backend.index_freshness() if scope=='formal' else
                               backend.status(self.context) if scope=='workspace' else backend.freshness(self.context))
                    try:
                        active_table=backend.table(self.context) if scope in {'evidence','workspace'} else backend.table()
                    except ImportError:
                        active_table=None
                    if scope=='evidence' and active_table is not None and not freshness['fresh']:
                        backend.start_sync(self.context,operation='console_query_evidence_incremental')
                    if active_table is None:reason=('正式' if scope=='formal' else '本机资料' if scope=='workspace' else '证据')+'向量索引尚未建立'
                    elif scope=='formal' and not freshness['fresh']:reason='正式向量索引不是当前版本，已回退段落检索；请先完成增量同步'
                    elif scope=='workspace' and not freshness['ready']:reason='本机资料向量索引不是当前版本，已回退关键词检索；请更新索引'
                    else:
                        try:
                            query_vector=core.embed([query],local_only=True,lock_timeout=.1)[0];embedding_ran=True
                            vector=(core._vector_rows(query,query_vector,candidate_budget,source_type,folder,project,entities=entities)
                                    if scope=='formal' else backend.vector_rows(query_vector,candidate_budget,self.context,source_type,folder,project))
                            model_state=core.local_model_status()
                        except core.ModelBusyError:
                            model_state=core.local_model_status();reason='后台索引或其他请求占用共享向量模型，本次使用段落检索；模型等待已限制为100毫秒'
                        except Exception:
                            model_state=core.local_model_status();reason='本地向量模型加载或检索失败，已回退段落检索'
        result=search_scope(query,scope,limit,self.context,candidate_budget=candidate_budget,excerpt_budget=excerpt_budget,folder=folder,project=project,source_type=source_type,vector_hits=vector,requested_mode=mode,entities=entities,as_of=effective_as_of)
        routing=entities.expand_routing(project=project,query=query) if scope=='formal' else {'matched_entity':None,'expanded_aliases':[],'expanded_paths':[],'one_hop_paths':[],'triggered_paths':[],'triggered_docs':[],'suppressed_triggers':[]}
        project_entity=entities.resolve(name=project) if project else None
        entity=project_entity or entities.mentioned(query)
        if scope=='formal' and entity:result['entity_context']=entities.public(entity)
        prefixes=project_prefixes(project,project_entity,routing)
        folder=folder.replace('\\','/').strip('/') if folder else None
        remaining=excerpt_budget
        superseded_redirects=[]
        pinned_rows=[]
        pinned_paths=set()
        pinned_paths_ci=set()
        retrospective_history=bool(_RETROSPECTIVE_HISTORY_QUERY_RE.search(query))
        for row in result.get('results',[]):
            src_path=row.get('source_path')
            matched=entities.resolve(path=src_path)
            if matched:
                row['entity_context']=entities.public(matched)
                row['historical_project']=row.get('project');row['project']=matched['name']
            if scope=='formal' and src_path:
                doc_info=entities.document_info(src_path)
                row['page_role']=doc_info['page_role']
                row['superseded_by']=doc_info['superseded_by']
                row['canonical_redirect']=False
                row['related']=doc_info['related']
                doc_cond=entities.evaluate_document_conditions(src_path,query)
                if doc_cond['triggers'] or doc_cond['applies_when'] or doc_cond['not_when']:
                    row['triggers']=doc_cond['triggers']
                    row['applies_when']=doc_cond['applies_when']
                    row['not_when']=doc_cond['not_when']
                    row['condition_match']={
                        'status':doc_cond['status'],
                        'matched_triggers':doc_cond['matched_triggers'],
                        'matched_applies_when':doc_cond['matched_applies_when'],
                        'matched_not_when':doc_cond['matched_not_when'],
                        'excluded_by_not_when':doc_cond['excluded_by_not_when'],
                    }
                if doc_info.get('superseded_by'):
                    row['temporal_status']='historical_explicit'
                    if retrospective_history:continue
                    sup=_latest_replacement(entities,doc_info,folder,prefixes)
                    if not sup:continue
                    target_p=sup['path']
                    target_p_ci=target_p.casefold()
                    if remaining and target_p_ci not in pinned_paths_ci:
                        abs_target=(self.context.root/target_p).resolve()
                        if self.context.root.resolve() in abs_target.parents and abs_target.is_file():
                            try:
                                st=abs_target.stat()
                                target_ver=file_version(st)
                                raw_bytes=abs_target.read_bytes()
                                if file_version(abs_target.stat())!=target_ver:continue
                                raw_target=raw_bytes.decode('utf-8-sig')
                                meta,target_body=parse_frontmatter(raw_target)
                                if meta.get('superseded_by') or meta.get('被取代'):continue
                                if evaluate_validity_window(meta.get('valid_from'),meta.get('valid_until'),as_of=effective_as_of)!='active':continue
                                kind='derived_document' if meta.get('jiedu_derived')=='true' else 'vault_document'
                                if source_type and source_type!=kind and not (source_type=='formal_core' and target_p.startswith('00_系统/')):continue
                                clean_body=target_body.strip()
                                excerpt=clean_body[:min(1200,remaining)]
                                if not excerpt:continue
                                target_doc=entities.document_info(target_p)
                                target_ent=entities.resolve(path=target_p)
                                target_cond=entities.evaluate_document_conditions(target_p,query)
                                if target_cond['excluded_by_not_when']:continue
                                target_cond_fields=(
                                    {
                                        'triggers':target_cond['triggers'],
                                        'applies_when':target_cond['applies_when'],
                                        'not_when':target_cond['not_when'],
                                        'condition_match':{
                                            'status':target_cond['status'],
                                            'matched_triggers':target_cond['matched_triggers'],
                                            'matched_applies_when':target_cond['matched_applies_when'],
                                            'matched_not_when':target_cond['matched_not_when'],
                                            'excluded_by_not_when':target_cond['excluded_by_not_when'],
                                        },
                                    }
                                    if (target_cond['triggers'] or target_cond['applies_when'] or target_cond['not_when'])
                                    else {}
                                )
                                byte_start=len(raw_bytes)-len(target_body.lstrip().encode('utf-8'))
                                line_start=raw_bytes.count(b'\n',0,byte_start)+1
                                target_chunk_id=f'p1-{target_ver}-{byte_start}'
                                import hashlib as _hl
                                target_sha=_hl.sha256(raw_bytes).hexdigest()
                                top_score=float(row.get('score') or 1.0)+1.0
                                pinned_rows.append({
                                    'source_path':target_p,
                                    'scope':'formal',
                                    'document_title':target_doc['title'] or abs_target.stem,
                                    'title':target_doc['title'] or abs_target.stem,
                                    'section_title':'最新替代页摘要',
                                    'chunk_id':target_chunk_id,
                                    'version':target_ver,
                                    'sha256':target_sha,
                                    'position':{'byte_start':byte_start,'byte_end':byte_start+len(excerpt.encode('utf-8')),
                                                'line_start':line_start,'line_end':line_start+excerpt.count('\n')},
                                    'content':excerpt,
                                    'excerpt':excerpt,
                                    'excerpt_truncated':len(clean_body)>len(excerpt),
                                    'rank':1,
                                    'score':round(top_score,6),
                                    'match_count':round(top_score,6),
                                    'matched_terms':list(row.get('matched_terms') or []),
                                    'knowledge_layer':Path(target_p).parts[0] if Path(target_p).parts else '03_知识',
                                    'project':target_ent['name'] if target_ent else (Path(target_p).parts[1] if len(Path(target_p).parts)>1 and Path(target_p).parts[0]=='02_项目' else ''),
                                    'source_type':kind,
                                    'document_role':target_doc.get('document_role'),
                                    'temporal_status':resolve_temporal_status(meta,declared_role=meta.get('document_role') or target_doc.get('document_role'),scope='formal',has_superseded_by=bool(target_doc.get('superseded_by')),as_of=effective_as_of),
                                    'verification':'source_statement',
                                    'support':{'status':'candidate_only','answer_supported':False,'basis':'canonical_redirect_requires_source_read'},
                                    'read':{'source_path':target_p,'chunk_id':target_chunk_id,'page_bytes':8192},
                                    'page_role':target_doc['page_role'],
                                    'superseded_by':target_doc['superseded_by'],
                                    'canonical_redirect':True,
                                    'redirected_from':src_path,
                                    'related':target_doc['related'],
                                    **target_cond_fields,
                                    **({'entity_context':entities.public(target_ent)} if target_ent else {}),
                                })
                                pinned_paths.add(target_p)
                                pinned_paths_ci.add(target_p_ci)
                                remaining-=len(excerpt)
                            except (OSError,UnicodeError):
                                pass
                    if target_p_ci in pinned_paths_ci:
                        superseded_redirects.append({'from_path':src_path,'to_path':target_p,'title':sup.get('title'),'reason':sup.get('reason')})
        if pinned_rows:
            existing_non_dup=[r for r in result.get('results',[]) if str(r.get('source_path') or '').casefold() not in pinned_paths_ci]
            combined=list(pinned_rows)
            for item in existing_non_dup:
                if not remaining or len(combined)>=limit:break
                if len(item['content'])>remaining:
                    excerpt=item['content'][:remaining]
                    item.update(content=excerpt,excerpt=excerpt,excerpt_truncated=True)
                remaining-=len(item['content'])
                combined.append(item)
            for idx,item in enumerate(combined,1):
                item['rank']=idx
            result['results']=combined
            result['returned']=len(combined)
            result['candidate_count']=max(int(result.get('candidate_count') or 0),len(combined))
        one_hop_paths=[p for p in routing.get('one_hop_paths',[]) if matches_path(p,folder,prefixes)]
        triggered_paths=[p for p in routing.get('triggered_paths',[]) if matches_path(p,folder,prefixes)]
        triggered_docs=[d for d in routing.get('triggered_docs',[]) if matches_path(d.get('path',''),folder,prefixes)]
        suppressed_triggers=[d for d in routing.get('suppressed_triggers',[]) if matches_path(d.get('path',''),folder,prefixes)]
        result['ontology_routing']={
            'matched_entity':routing.get('matched_entity'),
            'expanded_aliases':routing.get('expanded_aliases',[]),
            'expanded_paths':routing.get('expanded_paths',[]),
            'one_hop_paths':one_hop_paths,
            'triggered_paths':triggered_paths,
            'triggered_docs':triggered_docs,
            'suppressed_triggers':suppressed_triggers,
            'superseded_redirects':superseded_redirects,
        }
        effective=mode if vector and result.get('vector_matched_passages') else 'keyword'
        if vector and effective=='keyword':reason='向量候选未定位到当前版本正文，已使用段落检索'
        result.update(requested_mode=mode,effective_mode=effective,vector_used=effective!='keyword',embedding_used=embedding_ran,fallback_reason=reason,
                      retrieval_backend={"scope":scope,"vector_index_available":scope in {'formal','evidence','workspace'} and self.vector_backend,
                                         "model":model_state,"index_freshness":freshness,
                                         "passage_index":(result.get('scan') or {}).get('index'),
                                         "attachments":"只检索已生成且在所选范围内的可读派生文本"})
        for row in result['results']:row.update(search_method=effective,fallback_reason=reason)
        if scope=='evidence' and freshness and not freshness.get('fresh'):
            result['freshness_note']='活动归档增量正在后台合并；本次向量候选仍以当前原文再定位，已变化的旧片段不会直接返回。'
        result['observability']={'keyword_candidates':result['matched_passages'],'vector_candidates':len(vector),'context_candidates':result.get('context_passages',0),'hybrid_candidates':result['candidate_count'],'deduplicated_candidates':result['candidate_count'],'returned':result['returned'],'requested_limit':limit}
        result['budgets']['response_bytes_limit']=65536
        result['results_truncated']=len(result['results'])<result['candidate_count']
        while len(json.dumps(result,ensure_ascii=False).encode('utf-8'))>65000 and result['results']:
            result['results'].pop();result['results_truncated']=True
        result['returned']=len(result['results']);result['observability']['returned']=result['returned']
        result['budgets']['returned_characters']=sum(len(r['content']) for r in result['results'])
        result['budgets']['context_returned_characters']=sum(len(item.get('content','')) for row in result['results'] for item in row.get('context',{}).get('messages',row.get('context',{}).get('sections',[])))
        result['observability']['context_candidates']=sum(len(row.get('context',{}).get('messages',row.get('context',{}).get('sections',[]))) for row in result['results'])
        result['budgets']['serialized_bytes_before_size_field']=len(json.dumps(result,ensure_ascii=False).encode('utf-8'))
        return result

def retrieve(query,**kwargs):return RetrievalService().search(query,**kwargs)
