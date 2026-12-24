"""Knowledge Wiki status, policy, auto-merges, evidence and external organizer routes."""
from pathlib import Path
from typing import Literal
import base64
import hashlib
import json
import re
import sqlite3
from functools import wraps

from fastapi import Body, HTTPException, Query, Request
from fastapi.responses import FileResponse, JSONResponse, Response, StreamingResponse
from pydantic import BaseModel, Field, SecretStr, StrictBool, StrictInt

from ..protected_storage import ProtectedIntegrityError
from ..storage import StorageUnavailableError
from . import OwnerConfirmRequest

def api_knowledge_wiki_guide(request:Request):
    from .. import web as w
    w._owner_read(request)
    from ..prompt_templates import (
        knowledge_wiki_guide,
        daily_organization_prompt,
        daily_schedule_setup_prompt,
        project_audit_merge_prompt,
        inbox_organize_prompt,
    )
    context=w.active_workspace(required=True)
    project_audit=project_audit_merge_prompt(context)
    return {'guide':knowledge_wiki_guide(),'workspace_id':context.workspace_id,'workspace_root':str(context.root),
            'daily_prompt':daily_organization_prompt(context),
            'schedule_setup_prompt':daily_schedule_setup_prompt(context),
            'project_audit_prompt':project_audit['combined'],
            'project_audit_prompts':{'stage1':project_audit['stage1'],'stage2':project_audit['stage2']},
            'inbox_organize_prompt':inbox_organize_prompt(context)}


def _organization_auth_revision(client,scopes):
    from .. import web as w
    registry=w.app.state.client_registry;permissions=w.app.state.client_permissions;manager=w.app.state.protection_control
    row=next((r for r in registry.list_clients() if r['internal_id']==client),None)
    if not row or row['status']=='revoked':raise PermissionError('来源客户端已撤销，请重新授权并重新提交候选')
    revision={'client':client,'created_at':row['created_at'],'rotated_at':row['rotated_at'],'rules':permissions.policies(client)}
    return hashlib.sha256(json.dumps(revision,sort_keys=True).encode()).hexdigest()


def _build_wiki_status_snapshot(ws):
    from .. import web as w
    from ..knowledge_wiki import KnowledgeWiki
    from ..memory_pipeline import in_workspace
    with in_workspace(ws):
        service=KnowledgeWiki(ws)
        candidates=w.list_candidates()
        result=service.status(candidates=candidates)
        registry=getattr(w.app.state,'client_registry',None)
        result['connected_clients']=[{'name':r['display_name'],'id':r['internal_id']} for r in (registry.list_clients() if registry else []) if r['status'] in {'authenticated','read_verified'}]
        result['pages']=service.pages(candidates)
        return result


def api_wiki_status(request:Request,refresh:int=0):
    from .. import web as w
    w._owner_read(request)
    ws=w.active_workspace()
    ws_key=str(ws.root.resolve())
    return w._WIKI_SNAPSHOT.get(ws_key,lambda:w._build_wiki_status_snapshot(ws),force_refresh=bool(refresh))


class WikiPolicyRequest(BaseModel):
    auto_merge_low_risk: StrictBool | None = None
    cooldown_hours: StrictInt | None = Field(default=None, ge=0, le=168)
    filter_short_shells: StrictBool | None = None


def api_wiki_policy(request:Request,payload:WikiPolicyRequest):
    from .. import web as w
    w._same_origin(request);w._owner(request,refresh=True)
    from ..knowledge_wiki import KnowledgeWiki
    try:
        policy=KnowledgeWiki(w.active_workspace()).set_policy(
            auto_merge_low_risk=payload.auto_merge_low_risk,
            cooldown_hours=payload.cooldown_hours,
            filter_short_shells=payload.filter_short_shells,
        )
    except ValueError as exc:raise HTTPException(400,str(exc))
    w._WIKI_SNAPSHOT.invalidate()
    return {'ok':True,'policy':policy}


def api_wiki_auto_merges(request:Request,limit:int=20):
    from .. import web as w
    w._owner_read(request)
    from ..production_writer import writer
    from ..knowledge_wiki import KnowledgeWiki
    try:
        listing=writer('production').list_versions(target_path=None,limit=limit,auto_merged=True)
        policy=KnowledgeWiki(w.active_workspace()).policy()
        return {'versions':listing['versions'],'count':listing['total'],'policy':policy}
    except PermissionError as e:raise HTTPException(403,str(e))
    except ValueError as e:raise HTTPException(400,str(e))


def api_wiki_pause(request:Request):
    from .. import web as w
    w._same_origin(request);w._owner(request)
    from ..knowledge_wiki import KnowledgeWiki
    res=KnowledgeWiki(w.active_workspace()).pause()
    w._WIKI_SNAPSHOT.invalidate()
    return res


def api_wiki_resume(request:Request):
    from .. import web as w
    w._same_origin(request);w._owner(request)
    from ..knowledge_wiki import KnowledgeWiki
    try:
        res=KnowledgeWiki(w.active_workspace()).resume()
        w._WIKI_SNAPSHOT.invalidate()
        return res
    except ValueError as exc:raise HTTPException(409,str(exc))


def _wiki_saved_source(entry_path,source_id):
    from .. import web as w
    from ..knowledge_wiki import KnowledgeWiki
    context=w.active_workspace();target=w.resolve_document_target(context,entry_path)
    if target.scope!=w.KnowledgeScope.FORMAL:raise ValueError('知识条目必须来自正式知识')
    candidates=w.list_candidates();pages=KnowledgeWiki(context).pages(candidates)
    page=next((p for p in pages if p['path']==target.relative_path),None)
    source=next((s for s in (page or {}).get('sources',[]) if s['source_id']==source_id),None)
    if not source:raise ValueError('来源关联不存在，请刷新条目')
    return context,source,candidates


def api_wiki_evidence(request:Request,entry_path:str,source_id:str):
    from .. import web as w
    w._owner_read(request)
    from ..wiki_reading import evidence_context
    try:
        context,source,candidates=w._wiki_saved_source(entry_path,source_id)
        result=evidence_context(context,source,candidates);w._owner_read(request);return result
    except (ValueError,OSError,KeyError) as exc:raise HTTPException(409,str(exc))


def api_wiki_evidence_reverify(request:Request,entry_path:str,source_id:str):
    from .. import web as w
    w._owner_read(request)
    from ..wiki_reverification import reverify_current
    try:
        context,source,candidates=w._wiki_saved_source(entry_path,source_id)
        result=reverify_current(context,source,candidates);w._owner_read(request);return result
    except (ValueError,OSError,KeyError) as exc:raise HTTPException(409,str(exc))


def api_external_wiki(action:str,request:Request,payload:dict):
    from .. import web as w
    from ..knowledge_wiki import KnowledgeWiki
    registry,permissions=w._client_services(request);manager=w._protection_manager(request)
    with manager._lock,permissions._lock,registry._lock:
        identity=w._http_client_identity(request)
        service=KnowledgeWiki(w.active_workspace())
        def authorize(path,*,historical=False):
            if (w.active_workspace().root/path).is_file():
                target=w.resolve_document_target(w.active_workspace(),path);scope,selector=target.scope,target.selector
            elif Path(path).parts[:1]==('90_原始档案',):
                if not historical:raise ValueError('原始档案来源不存在，请核对迁移记录或恢复原来源')
                scope,selector=w.KnowledgeScope.EVIDENCE,{'document_path':path,'chunk_id':''}
            else:
                from ..writer_core import Writer
                target=Writer(w.active_workspace().root,w.active_workspace().versions/'formal-memory').target(path)
                if target.relative_to(w.active_workspace().root).parts[0]=='99_收件箱':raise ValueError('更新建议的目标必须为正式知识')
                scope,selector=w.KnowledgeScope.FORMAL,{'document_path':path,'chunk_id':''}
            decision=permissions.authorize(identity,scope,'read',selector,protection_session=manager.protection_session_id)
            if decision.outcome.value!='allow':raise HTTPException(403,'当前客户端尚未获准读取 Wiki 整理来源')
        def authorize_renewal(path):
            authorize(path,historical=True)
        try:
            if action in {'daily-start','daily-finish'}:
                from ..wiki_daily_runs import WikiDailyRuns
                daily=WikiDailyRuns(w.active_workspace())
                allowed={'heartbeat_turn_id'} if action=='daily-start' else {'run_id','outcome','reason'}
                if set(payload)-allowed:raise ValueError('每日运行时间、任务关联与完成依据只能由服务端生成')
                from ..candidate_reorganization import CandidateReorganization
                renew=CandidateReorganization(w.active_workspace())
                if action=='daily-start':
                    result=daily.start(identity.internal_id,authorize,payload.get('heartbeat_turn_id'))
                    if result.get('status')=='running' and isinstance(result.get('job'),dict):result['job']=renew.attach(result['job'],identity.internal_id,authorize_renewal,w._candidate_readiness,w._organization_auth_revision(identity.internal_id,[]),run_id=result['run']['run_id'])
                    return result
                if payload['outcome']=='succeeded':renew.verify_run_completed(identity.internal_id,payload['run_id'],authorize_renewal,w._organization_auth_revision(identity.internal_id,[]))
                return daily.finish(identity.internal_id,authorize,payload['run_id'],payload['outcome'],payload.get('reason',''))
            if action=='start':
                if set(payload)-{'new_batch'} or type(payload.get('new_batch',False)) is not bool:raise ValueError('只接受明确开始下一轮的 new_batch 布尔值')
                from ..candidate_reorganization import CandidateReorganization
                renewal=CandidateReorganization(w.active_workspace());revision=w._organization_auth_revision(identity.internal_id,[])
                if payload.get('new_batch',False):
                    refreshed=renewal.refresh_pending(identity.internal_id,authorize_renewal,w._candidate_readiness,revision)
                    if refreshed is not None:return refreshed
                result=service.claim(identity.internal_id,authorize,new_batch=payload.get('new_batch',False),close_legacy=payload.get('new_batch',False))
                return renewal.attach(result,identity.internal_id,authorize_renewal,w._candidate_readiness,revision,new_batch=payload.get('new_batch',False))
            if payload:raise ValueError('此入口不接受客户端伪造状态、进度或调度回执')
            if action=='status':
                for req_scope in (w.KnowledgeScope.FORMAL,w.KnowledgeScope.EVIDENCE):
                    decision=permissions.authorize(identity,req_scope,'read',None,protection_session=manager.protection_session_id)
                    if decision.outcome.value!='allow':
                        raise HTTPException(403,'当前客户端尚未获准查看 Wiki 状态与来源清单')
                status=service.status()
                # Provider status contains only its own jobs, never other-client IDs.
                mine={r['job_id'] for r in service.load().get('jobs',[]) if r['client']==identity.internal_id}
                status['jobs']=[r for r in status['jobs'] if r['job_id'] in mine]
                status['workspace_id']=service.context.workspace_id
                status['workspace_root']=str(service.context.root)
                return status
            raise ValueError('未知 Wiki 操作')
        except PermissionError:raise HTTPException(403,'当前身份不是已绑定的每日整理客户端')
        except (OSError,ValueError,KeyError,TypeError,sqlite3.Error) as exc:raise HTTPException(409,str(exc) if isinstance(exc,ValueError) else 'Wiki 任务或调度记录暂不可用，成果已保留')


def api_external_organizer(action:str,request:Request,payload:dict):
    from .. import web as w
    from ..organizer import Organizer,submit,reject_protected
    registry,permissions=w._client_services(request);manager=w._protection_manager(request)
    # All external organization goes through the same authenticated Console gate.
    with manager._lock,permissions._lock,registry._lock:
        identity=w._http_client_identity(request);client=identity.internal_id
        service=Organizer(w.active_workspace())
        def allow(scope,operation,selector=None):
            if scope=='protected':raise HTTPException(403,'受保护来源暂不支持公开整理写链')
            decision=permissions.authorize(identity,scope,operation,selector,protection_session=manager.protection_session_id)
            if decision.outcome.value=='ask':raise HTTPException(428,{'status':'owner_confirmation_required','scope':scope,'operation':operation})
            if decision.outcome.value!='allow':raise HTTPException(403,'当前客户端没有此项权限')
        try:
            if len(json.dumps(payload).encode())>512*1024:raise ValueError('单次整理请求超过 512 KiB')
            reject_protected(payload)
            if action=='submit':
                from ..knowledge_wiki import KnowledgeWiki
                wiki=KnowledgeWiki(w.active_workspace())
                if payload.get('job_id') and wiki.owns_job(payload['job_id']) and not wiki.load().get('enabled'):
                    raise ValueError('知识 Wiki 已暂停；请实际重新领取后接续')
                if any(key in payload for key in ('authorization','read_receipt','delivered_authorization_revision')):raise ValueError('授权及读取回执只能由服务端生成，请实际读取来源后提交')
                digest=hashlib.sha256(json.dumps(payload,sort_keys=True).encode()).hexdigest()
                allow('formal','submit_candidate',{'request_digest':digest})
                scopes=set()
                for ev in payload.get('evidence') or []:
                    target=w.resolve_document_target(w.active_workspace(),ev.get('source_path',''));allow(target.scope.value,'read',target.selector)
                    scopes.add(target.scope.value)
                client_row=next((r for r in registry.list_clients() if r['internal_id']==client),None)
                authorization={'scopes':sorted(scopes),'revision':w._organization_auth_revision(client,scopes),'rotated_at':(client_row or {}).get('rotated_at')}
                if payload.get('job_id'):
                    bound=service.load(payload['job_id'],client)
                    if bound.get('reorganization_job_schema'):
                        for row in bound['sources']:
                            document=w.resolve_document_target(w.active_workspace(),row['source_path']);allow(document.scope.value,'read',document.selector)
                        allow('formal','read',{'document_path':bound['target_path'],'chunk_id':''})
                prior=[c for c in w.list_candidates() if c.get('status') in {'pending','approved_staging'} and (c.get('provenance') or {}).get('client_id')==client and (c.get('provenance') or {}).get('target_path')==payload['target_path']]
                def _prior_auth_expired(cand):
                    try:w._validate_external_candidate_authorization(cand);return False
                    except (w.CandidateAuthorizationError,PermissionError,ValueError):return True
                if any(_prior_auth_expired(c) for c in prior):
                    service.require_current_delivery(client,authorization['revision'],payload.get('evidence'),payload['target_path'])
                submit_result=submit(w.active_workspace(),client,payload['target_path'],payload['proposed_content'],payload['reason'],payload.get('evidence'),authorization=authorization,**{k:payload[k] for k in ['action','expected_target_hash','request_id','conflict_status','uncertainties','job_id','section','expected_section_hash','archive_previous_to','merge_key'] if k in payload})
                if isinstance(submit_result,dict) and submit_result.get('candidate_id') and submit_result.get('status')=='pending':
                    cid=submit_result['candidate_id']
                    if wiki.policy().get('auto_merge_low_risk'):
                        from ..knowledge_wiki import evaluate_auto_merge_risk
                        from ..memory_pipeline import candidate_transaction
                        with candidate_transaction():
                            meta=None
                            try:
                                c=w.candidate_source(cid)
                                allowed,_risk_reason=evaluate_auto_merge_risk(w.active_workspace(),c,validate_evidence=w._validate_candidate_evidence)
                                if allowed:
                                    p=c.get('provenance') or {}
                                    extra_ctx={
                                        'authorization_kind':'low_risk_auto_merge',
                                        'risk_level':'low',
                                        'section':p.get('section'),
                                        'candidate_id':cid,
                                        'reason':p.get('reason') or c.get('title'),
                                    }
                                    preview=w._candidate_preview(c,extra_context=extra_ctx)
                                    meta=w.production_apply(preview,True,'production',validate=lambda _:w._validate_candidate_evidence(c))
                            except w.WriterCommitError as exc:
                                w._WIKI_SNAPSHOT.invalidate()
                                raise HTTPException(500,str(exc)) from exc
                            except Exception:
                                meta=None
                            if meta is not None:
                                try:
                                    w.review_candidate(cid,'accept')
                                    w.mark_candidate_written(cid,meta['version'])
                                    w.update_review_state(cid)
                                except Exception as exc:
                                    raise HTTPException(500,f'自动合流已写入版本 {meta["version"]}，但候选状态同步失败：{exc}') from exc
                                finally:
                                    w._WIKI_SNAPSHOT.invalidate()
                                submit_result=dict(
                                    submit_result,
                                    status='written',
                                    auto_merged=True,
                                    writer_version=meta['version'],
                                    formal_write_performed=True,
                                )
                                if meta.get('audit_pending'):
                                    submit_result['audit_pending']=True
                return submit_result
            if action=='start':
                allow(payload['scope'],'search',{'folder':payload['folder']});allow(payload['scope'],'read',{'folder':payload['folder']})
                def source_allowed(path):
                    target=w.resolve_document_target(w.active_workspace(),path);allow(target.scope.value,'read',target.selector)
                return service.start(client,payload['scope'],payload['folder'],payload['request_id'],source_allowed)
            job=service.load(payload['job_id'],client)
            if not job.get('reorganization_job_schema'):allow(job['scope'],'read',{'folder':job['folder']})
            else:allow('formal','read',{'document_path':job['target_path'],'chunk_id':''})
            from ..knowledge_wiki import KnowledgeWiki
            wiki=KnowledgeWiki(w.active_workspace())
            if wiki.owns_job(payload['job_id']) and action in {'read','finish'}:
                if not wiki.load().get('enabled'):raise ValueError('知识 Wiki 已暂停；请实际重新领取后接续')
                if action=='finish':
                    row=next((r for r in job['sources'] if r['source_path']==payload.get('source_path')),None)
                    if not row or row['offset']!=row['total_bytes']:raise ValueError('Wiki 来源正文尚未读完，不能登记处理完成')
            if action in {'read','finish'}:
                target=w.resolve_document_target(w.active_workspace(),payload.get('source_path',''));allow(target.scope.value,'read',target.selector)
            if action=='status':
                for row in job['sources']:
                    document=w.resolve_document_target(w.active_workspace(),row['source_path']);allow(document.scope.value,'read',document.selector)
                return service.status(client,payload['job_id'],payload.get('offset',0),payload.get('limit',25))
            if action=='read':return service.read(client,payload['job_id'],payload['source_path'],payload.get('offset',0),payload.get('page_bytes',8192),authorization_revision=w._organization_auth_revision(client,[job['scope']]))
            if action=='finish':return service.finish_source(client,payload['job_id'],payload['source_path'],payload['outcome'])
            if action=='result':
                candidate=w.candidate_source(payload['candidate_id'])
                if (candidate.get('provenance') or {}).get('client_id')!=client:raise HTTPException(403,'候选不属于当前客户端')
                for ev in candidate.get('evidence',[]):
                    allow(ev['scope'],'read',{'document_path':ev['source_path'],'chunk_id':''})
                result={k:candidate.get(k) for k in ['candidate_id','status','writer_version','provenance','evidence']}
                if candidate.get('writer_version'):
                    from ..production_writer import writer
                    manifest=writer('production').versions/candidate['writer_version']/'manifest.json'
                    meta=json.loads(manifest.read_text('utf-8'));target=writer('production').target(meta['target'])
                    result['write_result']={k:meta.get(k) for k in ['version','target','before_hash','after_hash','state']}
                    result['write_result']['current_target_matches_written']=target.is_file() and hashlib.sha256(target.read_bytes()).hexdigest()==meta['after_hash']
                return result
            raise ValueError('整理操作无效')
        except PermissionError:raise HTTPException(403,'受保护来源不能进入公开整理链，或任务不属于当前客户端')
        except (ValueError,KeyError,OSError) as exc:raise HTTPException(409,str(exc) if isinstance(exc,ValueError) else '来源、任务或参数无效')


def register(w):
    w.app.get('/api/wiki/guide')(api_knowledge_wiki_guide)
    w.app.get('/api/wiki/status')(api_wiki_status)
    w.app.post('/api/wiki/policy')(api_wiki_policy)
    w.app.get('/api/wiki/auto-merges')(api_wiki_auto_merges)
    w.app.post('/api/wiki/pause')(api_wiki_pause)
    w.app.post('/api/wiki/resume')(api_wiki_resume)
    w.app.get('/api/wiki/evidence')(api_wiki_evidence)
    w.app.get('/api/wiki/evidence/reverify')(api_wiki_evidence_reverify)
    w.app.post('/api/client-access/wiki/{action}')(api_external_wiki)
    w.app.post('/api/client-access/organizer/{action}')(api_external_organizer)
    for _name, _obj in (
        ("api_knowledge_wiki_guide", api_knowledge_wiki_guide),
        ("_organization_auth_revision", _organization_auth_revision),
        ("_build_wiki_status_snapshot", _build_wiki_status_snapshot),
        ("api_wiki_status", api_wiki_status),
        ("WikiPolicyRequest", WikiPolicyRequest),
        ("api_wiki_policy", api_wiki_policy),
        ("api_wiki_auto_merges", api_wiki_auto_merges),
        ("api_wiki_pause", api_wiki_pause),
        ("api_wiki_resume", api_wiki_resume),
        ("_wiki_saved_source", _wiki_saved_source),
        ("api_wiki_evidence", api_wiki_evidence),
        ("api_wiki_evidence_reverify", api_wiki_evidence_reverify),
        ("api_external_wiki", api_external_wiki),
        ("api_external_organizer", api_external_organizer),
    ):
        setattr(w, _name, _obj)
