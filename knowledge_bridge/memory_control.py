from __future__ import annotations

from contextlib import contextmanager
from contextvars import ContextVar
import difflib
import hashlib
import json
import re
import shutil
import threading
import time
from datetime import datetime, timezone
from pathlib import Path

from ._lazy_paths import lazy_paths
from . import core as _core
from . import workspace as _workspace_mod
from .core import ROOT, overview, search
from .memory_pipeline import list_candidates, build_attachment_manifest
from .workspace import active_workspace, local_path, on_workspace_switch

_ORIG_ACTIVE_WORKSPACE = active_workspace
_OP_SNAPSHOT: ContextVar[dict | None] = ContextVar("jiedu_memory_control_op_snapshot", default=None)


def _resolve_active_workspace():
    if active_workspace is not _ORIG_ACTIVE_WORKSPACE:
        return active_workspace()
    return _workspace_mod.active_workspace()


def _snap_val(key: str, fallback):
    snap = _OP_SNAPSHOT.get()
    if snap is None:
        return fallback()
    if key not in snap:
        snap[key] = fallback()
    return snap[key]


def _snap_workspace():
    return _snap_val("workspace", _resolve_active_workspace)


_paths = lazy_paths(globals(), {
    "VAULT": lambda _g: _snap_val("vault", lambda: _core.VAULT),
    "DRAFT": lambda _g: _snap_val("draft", lambda: _snap_workspace().queues / "memory-draft"),
    "INTERFACE_STATE": lambda _g: _snap_val("interface_state", lambda: local_path("memory_interfaces.json")),
    "BACKUPS": lambda _g: _snap_val("backups", lambda: _snap_workspace().versions / "project-backups"),
    "MANIFEST": lambda g: _snap_val("manifest", lambda: Path(g("VAULT")) / "90_原始档案" / "原始聊天记忆" / "落地项目" / "manifest.json"),
    "RAW_SOURCE": lambda g: _snap_val("raw_source", lambda: Path(g("VAULT")) / "90_原始档案" / "原始聊天记忆" / "落地项目" / "00_原始文件" / "落地项目_RAW_SOURCE.txt"),
    "PROJECT_ROOT": lambda g: _snap_val("project_root", lambda: Path(g("VAULT")) / "02_项目"),
    "STATUS_ROOT": lambda g: _snap_val("status_root", lambda: Path(g("VAULT")) / "01_当前状态"),
})
_p, __getattr__, __dir__ = _paths.get, _paths.module_getattr, _paths.module_dir


@contextmanager
def _operation_snapshot():
    existing = _OP_SNAPSHOT.get()
    if existing is not None:
        yield existing
        return
    snap: dict[str, object] = {}
    token = _OP_SNAPSHOT.set(snap)
    try:
        yield snap
    finally:
        _OP_SNAPSHOT.reset(token)


READ_INTERFACES=("memory_bootstrap","get_project_state","search_memory","get_raw_message")
WRITE_INTERFACES=("save_raw_conversation","create_candidate","submit_review","modify_profile","modify_project_state","modify_collaboration_rule","modify_ai_failure","delete_memory")
INTERFACES=READ_INTERFACES+WRITE_INTERFACES
FORMAL_WRITE_INTERFACES={"modify_profile","modify_project_state","modify_collaboration_rule","modify_ai_failure","delete_memory"}
CLIENT_IDS=("chatgpt","codex","hermes","other")
STATUSES=("已实现","进行中","已决定未开始","仅方向/想法","暂停","否决","被替代","待确认")
_pending_diffs_lock=threading.Lock()
_pending_diffs={}


def _clear_pending_diffs() -> None:
    with _pending_diffs_lock:
        _pending_diffs.clear()


def _on_workspace_switch(_previous, _current, _generation) -> None:
    _clear_pending_diffs()


on_workspace_switch(_on_workspace_switch)


def now(): return datetime.now(timezone.utc).isoformat()


def _default_interface_state():
    safe_tools={name:name not in FORMAL_WRITE_INTERFACES for name in INTERFACES}
    clients={client:{"enabled":client=="chatgpt","tools":dict(safe_tools)} for client in CLIENT_IDS}
    return {"mcp_enabled":False,"memory_writer_enabled":False,"clients":clients,"interfaces":{
      name:{"enabled":name in READ_INTERFACES or name in {"save_raw_conversation","create_candidate","submit_review"},"permission":"只读" if name in READ_INTERFACES else "受控写入","last_called":None,"call_count":0,"last_error":None} for name in INTERFACES}}


def interface_state():
    iface_path=Path(_p("INTERFACE_STATE"))
    if not iface_path.exists(): return _default_interface_state()
    try: data=json.loads(iface_path.read_text("utf-8"))
    except (OSError,ValueError): return _default_interface_state()
    base=_default_interface_state(); base.update({k:v for k,v in data.items() if k!="interfaces"})
    for name in INTERFACES: base["interfaces"][name].update(data.get("interfaces",{}).get(name,{}))
    for client in CLIENT_IDS:
        saved=data.get("clients",{}).get(client,{})
        base["clients"].setdefault(client,{"enabled":False,"tools":{name:name not in FORMAL_WRITE_INTERFACES for name in INTERFACES}})
        base["clients"][client]["enabled"]=bool(saved.get("enabled",base["clients"][client]["enabled"]))
        base["clients"][client]["tools"].update(saved.get("tools",{}))
    for client,saved in data.get("clients",{}).items():
        if client in base["clients"]: continue
        base["clients"][client]={"enabled":bool(saved.get("enabled",True)),"tools":{name:name not in FORMAL_WRITE_INTERFACES for name in INTERFACES}}
        base["clients"][client]["tools"].update(saved.get("tools",{}))
    base["memory_writer_enabled"]=bool(data.get("memory_writer_enabled",False))
    return base


def save_interface_state(data):
    iface_path=Path(_p("INTERFACE_STATE"))
    iface_path.parent.mkdir(parents=True,exist_ok=True)
    iface_path.write_text(json.dumps(data,ensure_ascii=False,indent=2)+"\n","utf-8")


def update_interface(name:str,enabled:bool,owner_confirmed:bool=False):
    with _operation_snapshot():
        data=interface_state()
        if name=="mcp": data["mcp_enabled"]=bool(enabled)
        elif name=="memory_writer":
            if enabled and not owner_confirmed:raise PermissionError("正式记忆自动应用需要Owner二次确认")
            data["memory_writer_enabled"]=bool(enabled)
        elif name in INTERFACES:
            if name in FORMAL_WRITE_INTERFACES and enabled and not owner_confirmed:raise PermissionError("高风险正式写入能力需要Owner二次确认")
            data["interfaces"][name]["enabled"]=bool(enabled)
        else: raise ValueError("未知记忆接口")
        save_interface_state(data); return data

def owner_capabilities():
    with _operation_snapshot():
        data=interface_state()
        from .provider_config import status as provider_status
        provider=provider_status()
        return {"raw_archive":{"enabled":data["interfaces"]["save_raw_conversation"]["enabled"],"available":True,"production_ready":True},"candidate_extraction":{"enabled":data["interfaces"]["create_candidate"]["enabled"],"available":True,"provider":provider,"status":"权限已开放 · "+("尚未配置生产提炼器" if provider["state"]=="未配置" else provider["state"])},"manual_writer":{"available":True,"requires_review":True,"requires_diff":True,"requires_confirmation":True,"versioned":True,"undo":True},"automatic_writer":{"enabled":data["memory_writer_enabled"],"available":True,"provider_ready":provider["state"]=="已配置","status":"已授权 · 等待生产提炼器" if data["memory_writer_enabled"] and provider["state"]!="已配置" else "关闭" if not data["memory_writer_enabled"] else "已就绪","requires_confirmation":True},"weight_boost":{"available":True,"formal_core":False,"test_mode":True,"status":"权限已开放 · 正式核心背景待确认"}}


def update_client_permission(client_id:str,enabled:bool,tool:str|None=None):
    if not re.fullmatch(r"[a-z0-9][a-z0-9_-]{1,63}",client_id): raise ValueError("客户端ID格式无效")
    with _operation_snapshot():
        data=interface_state()
        data["clients"].setdefault(client_id,{"enabled":False,"tools":{name:True for name in INTERFACES}})
        if tool is None: data["clients"][client_id]["enabled"]=bool(enabled)
        elif tool in INTERFACES: data["clients"][client_id]["tools"][tool]=bool(enabled)
        else: raise ValueError("未知记忆接口")
        save_interface_state(data); return data


def record_call(name:str,error:str|None=None):
    with _operation_snapshot():
        data=interface_state(); item=data["interfaces"].get(name)
        if item:
            item["last_called"]=now(); item["call_count"]=int(item.get("call_count",0))+1; item["last_error"]=error
            save_interface_state(data)


def require_interface(name:str,require_mcp:bool=False,client_id:str|None=None):
    with _operation_snapshot():
        data=interface_state()
        if require_mcp and data["mcp_enabled"]:
            client_id=client_id or "other"; client=data["clients"].get(client_id)
            if not client or not client.get("enabled"):
                record_call(name,f"客户端 {client_id} 访问关闭"); raise PermissionError(f"客户端 {client_id} 访问关闭")
            if not client.get("tools",{}).get(name,False):
                record_call(name,"该能力未授权"); raise PermissionError("该能力未授权")
        if require_mcp and not data["mcp_enabled"]:
            record_call(name,"MCP记忆接口总开关未启用"); raise PermissionError("MCP记忆接口总开关未启用")
        if not data["interfaces"].get(name,{}).get("enabled"):
            record_call(name,f"接口 {name} 已停用"); raise PermissionError(f"接口 {name} 已停用")


def _file_info(path:Path):
    if not path.exists(): return {"status":"未就绪","characters":0,"estimated_tokens":0,"updated_at":None,"source":str(path),"content":""}
    text=path.read_text("utf-8")
    return {"status":"草稿","characters":len(text),"estimated_tokens":round(len(text)*.85),"updated_at":datetime.fromtimestamp(path.stat().st_mtime,timezone.utc).isoformat(),"source":str(path),"content":text}


def bootstrap_documents():
    from .core_bootstrap import read_status
    core,_=read_status()
    formal={"status":core["status"] if core["ready"] else "未初始化",
            "characters":core["characters"],"estimated_tokens":core["estimated_tokens"],
            "updated_at":core["compiled_at"],"source":"、".join(x["path"] for x in core["source_files"]) or core["message"],
            "content":core["content"],"version":core["version"]}
    return {"stable_core":formal,"live_context":{"status":"不属于Core","characters":0,"estimated_tokens":0,"updated_at":None,"source":"项目状态按需读取","content":""},"bootstrap":formal}


def projects():
    with _operation_snapshot():
        result=[]
        project_root=Path(_p("PROJECT_ROOT"))
        if not project_root.exists(): return result
        for state_path in sorted(project_root.glob("*/当前状态.md")):
            if _frontmatter(state_path.read_text('utf-8')).get('document_role') == '旧路径兼容指引':
                continue
            detail=project_detail(state_path.parent.name)
            result.append({k:detail[k] for k in ("project","status","summary","updated_at","source")})
        return result


def _field(text:str,name:str):
    match=re.search(rf"(?m)^-\s*{re.escape(name)}[：:]\s*(.*?)\s*$",text)
    return match.group(1).strip() if match else "暂无数据"


def _frontmatter(text:str):
    result={}; match=re.match(r"\A---\s*\n(.*?)\n---\s*\n",text,re.S)
    if match:
        for line in match.group(1).splitlines():
            if ":" in line:
                key,value=line.split(":",1); result[key.strip()]=value.strip().strip("\"'")
    return result


def _active_vault_root()->Path:
    if _paths.is_overridden("VAULT"):
        return Path(_p("VAULT")).resolve()
    ws=_snap_workspace()
    return (ws.root if ws.initialized else Path(_p("VAULT"))).resolve()


def _resolve_entity_state_path(vault:Path,project:str,entity:dict)->Path|None:
    """Resolve only a real live project state page under `02_项目/`."""
    projects_root=(vault/"02_项目").resolve()
    candidates=[]
    canonical=entity.get("canonical_state")
    if isinstance(canonical,str) and canonical.startswith("02_项目/"):
        candidates.append(vault/canonical)
    name=str(entity.get("name") or project)
    candidates.append(vault/"02_项目"/name/"当前状态.md")
    if project!=name:
        candidates.append(vault/"02_项目"/project/"当前状态.md")
    for p in entity.get("paths") or []:
        if not isinstance(p,str) or not p.startswith("02_项目/"):
            continue
        candidate=vault/p
        if candidate.is_dir():
            candidates.append(candidate/"当前状态.md")
        elif candidate.is_file() and candidate.name=="当前状态.md":
            candidates.append(candidate)
    for path in candidates:
        try:
            rp=path.resolve()
            if projects_root in rp.parents and rp.is_file() and rp.suffix.lower()==".md":
                return rp
        except OSError:
            continue
    return None


def project_detail(project:str):
    from .knowledge_entities import KnowledgeEntities
    with _operation_snapshot():
        ws=_snap_workspace()
        vault=_active_vault_root()
        entities=KnowledgeEntities(ws)
        entity=entities.detail(project)
        if entity:
            state_path=_resolve_entity_state_path(vault,project,entity)
            if state_path and state_path.is_file():
                overview_path=state_path.parent/"项目总览.md"
                overview_text=overview_path.read_text("utf-8-sig") if overview_path.exists() else (entity.get("overview") or "")
                state_text=state_path.read_text("utf-8-sig")
                fm=_frontmatter(state_text)
                owner_confirmed=entity.get("status_basis")=="owner_confirmed"
                status=entity["status"] if owner_confirmed else fm.get("status",_field(state_text,"状态"))
                summary=entity["summary"] if owner_confirmed else fm.get("summary",_field(state_text,"当前状态"))
                return {
                    **entity,
                    "project":entity.get("name") or project,
                    "status":status,
                    "summary":summary,
                    "overview":overview_text,
                    "current_state":state_text,
                    "implemented":_field(state_text,"当前已实现"),
                    "unfinished":_field(state_text,"当前未完成"),
                    "blocked":_field(state_text,"当前阻塞"),
                    "next_step":_field(state_text,"下一步"),
                    "updated_at":fm.get("updated") or datetime.fromtimestamp(state_path.stat().st_mtime,timezone.utc).isoformat(),
                    "source":state_path.relative_to(vault).as_posix(),
                    "overview_source":overview_path.relative_to(vault).as_posix() if overview_path.exists() else entity.get("overview_source"),
                    "entity_projection":False,
                }
            return entity
        projects_root=(vault/"02_项目").resolve()
        folder=(projects_root/project).resolve()
        if folder.parent!=projects_root or not folder.exists(): raise ValueError("项目不存在")
        overview_path=folder/"项目总览.md"; state_path=folder/"当前状态.md"
        overview_text=overview_path.read_text("utf-8-sig") if overview_path.exists() else ""
        state_text=state_path.read_text("utf-8-sig") if state_path.exists() else ""
        fm=_frontmatter(state_text); status=fm.get("status",_field(state_text,"状态")); summary=fm.get("summary",_field(state_text,"当前状态"))
        return {"project":project,"status":status,"summary":summary,"overview":overview_text,"current_state":state_text,
          "implemented":_field(state_text,"当前已实现"),"unfinished":_field(state_text,"当前未完成"),"blocked":_field(state_text,"当前阻塞"),"next_step":_field(state_text,"下一步"),
          "updated_at":fm.get("updated") or (datetime.fromtimestamp(state_path.stat().st_mtime,timezone.utc).isoformat() if state_path.exists() else None),
          "source":state_path.relative_to(vault).as_posix(),"overview_source":overview_path.relative_to(vault).as_posix()}


def preview_project_update(project:str,new_text:str):
    with _operation_snapshot():
        detail=project_detail(project)
        if detail.get('entity_projection'):raise ValueError('这是统一事项的元数据视图；请通过原知识页的审核写入修改历史正文，不覆盖事项映射')
        ws=_snap_workspace()
        vault=_active_vault_root()
        projects_root=(vault/"02_项目").resolve()
        path=(vault/detail["source"]).resolve()
        if projects_root not in path.parents or not path.is_file():
            raise ValueError('仅允许编辑 02_项目/ 下的项目状态页')
        old=path.read_text("utf-8-sig"); new_text=new_text.replace("\r\n","\n").rstrip()+"\n"
        token=hashlib.sha256((project+old+new_text+now()).encode()).hexdigest()[:24]
        diff="\n".join(difflib.unified_diff(old.splitlines(),new_text.splitlines(),fromfile="当前版本",tofile="拟保存版本",lineterm=""))
        entry={"project":project,"path":path,"vault":vault,"workspace_id":ws.workspace_id if ws.initialized else None,"old_hash":hashlib.sha256(old.encode()).hexdigest(),"new_text":new_text}
        with _pending_diffs_lock:
            _pending_diffs[token]=entry
        return {"token":token,"changed":old!=new_text,"diff":diff}


def confirm_project_update(token:str):
    with _operation_snapshot():
        with _pending_diffs_lock:
            item=_pending_diffs.pop(token,None)
        if not item: raise ValueError("Diff确认已失效，请重新预览")
        current_ws=_snap_workspace()
        current_ws_id=current_ws.workspace_id if current_ws.initialized else None
        expected_ws_id=item.get("workspace_id")
        current_vault=_active_vault_root()
        if (expected_ws_id is not None and current_ws_id!=expected_ws_id) or (
            item.get("vault") is not None and Path(item["vault"]).resolve()!=current_vault
        ):
            raise ValueError("工作区已切换，Diff确认已失效，请重新预览")
        current=item["path"].read_text("utf-8-sig")
        if hashlib.sha256(current.encode()).hexdigest()!=item["old_hash"]: raise ValueError("文件已发生变化，请重新预览")
        backups=Path(_p("BACKUPS"))
        backups.mkdir(parents=True,exist_ok=True); stamp=datetime.now().strftime("%Y%m%d-%H%M%S-%f")
        backup=backups/f"{item['project']}-{stamp}-当前状态.md"; shutil.copy2(item["path"],backup)
        item["path"].write_text(item["new_text"],"utf-8")
        vault=item.get("vault") or current_vault
        return {"saved":True,"backup":str(backup),"source":item["path"].relative_to(vault).as_posix()}


def raw_message(message_id:str,session_id:str|None=None):
    message_id=str(message_id).strip()
    from .session_archive import read_message
    try:return read_message(message_id,session_id)
    except ValueError as error:
        if session_id or str(error)!="MESSAGE不存在":raise
    with _operation_snapshot():
        raw_source=Path(_p("RAW_SOURCE"))
        vault=Path(_p("VAULT"))
        if not raw_source.exists(): raise ValueError("MESSAGE不存在")
        # Six-digit numbering belongs only to the legacy flat export. Source IDs
        # in the canonical archive (including Hermes numeric IDs) are exact.
        message_id=message_id.zfill(6) if message_id.isdigit() else message_id
        text=raw_source.read_text("utf-8-sig")
        match=re.search(rf"(?ms)^\[MESSAGE {re.escape(message_id)}\]\s*\n\[(USER|ASSISTANT)\]\s*\n(.*?)(?=^\[MESSAGE \d{{6}}\]|\Z)",text)
        if not match: raise ValueError("MESSAGE不存在")
        images=re.findall(r"\[IMAGE:\s*(IMG_\d{6})\]",match.group(2))
        content=match.group(2).rstrip("\r\n");version=hashlib.sha256(content.encode('utf-8')).hexdigest()
        return {"message_id":message_id,"role":match.group(1),"content":content,"image_refs":images,"source":raw_source.relative_to(vault).as_posix(),"version":version,"source_version":version,"verification":"raw_evidence"}


def memory_status():
    with _operation_snapshot():
        manifest_path=Path(_p("MANIFEST"))
        docs=bootstrap_documents(); ov=overview(); manifest=json.loads(manifest_path.read_text("utf-8")) if manifest_path.exists() else {}
        project_rows=projects(); interfaces=interface_state()
        return {"layers":{
          "l0":{"status":"就绪" if manifest.get("validation",{}).get("source_sha256_unchanged") else "未就绪","message_count":manifest.get("total_messages"),"source":manifest.get("source_file"),"updated_at":datetime.fromtimestamp(manifest_path.stat().st_mtime,timezone.utc).isoformat() if manifest_path.exists() else None},
          "stable_core":{"status":docs["stable_core"]["status"],"updated_at":docs["stable_core"]["updated_at"]},
          "live_context":{"status":docs["live_context"]["status"],"updated_at":docs["live_context"]["updated_at"]},
          "bootstrap":{"status":docs["bootstrap"]["status"],"updated_at":docs["bootstrap"]["updated_at"]},
          "mcp":{"status":"已启用" if interfaces["mcp_enabled"] else "未启用"},
          "memory_writer":{"status":"未启用"}},
          "metrics":{"message_count":manifest.get("total_messages"),"chunk_count":ov["chunk_count"],"vector_count":ov["vector_count"],"project_count":len(project_rows),"bootstrap_characters":docs["bootstrap"]["characters"],"bootstrap_estimated_tokens":docs["bootstrap"]["estimated_tokens"],"updated_at":docs["bootstrap"]["updated_at"]},
          "interfaces":interfaces,"pending_memory":{"count":len(list_candidates("pending")),"status":"自动记忆写入尚未启用"},"attachments":build_attachment_manifest()}


def _meaningful_lines(text:str,limit:int=12):
    lines=[]
    for raw in text.splitlines():
        line=re.sub(r"^\s*(?:[-*]|\d+[.)])\s*","",raw).strip()
        if line and not line.startswith(("#","---",">")) and line not in lines:
            lines.append(line)
        if len(lines)>=limit: break
    return lines


def memory_awareness():
    """Return only facts that already exist in the current memory sources."""
    from .core_bootstrap import read_status
    with _operation_snapshot():
        project_root=Path(_p("PROJECT_ROOT"))
        manifest_path=Path(_p("MANIFEST"))
        core,source_docs=read_status()
        fields={"user_profile":("我的长期画像",60),"collaboration_rules":("AI协作规则",80),
                "ai_lessons":("AI错误与教训",100),"knowledge_principles":("知识库规则",80)}
        bootstrap_source="、".join(source_docs)
        known={"sources":{"bootstrap":bootstrap_source}}
        for key,(stem,limit) in fields.items():
            path=next((name for name in source_docs if Path(name).stem==stem),None)
            known[key]=_meaningful_lines(source_docs[path],limit) if path else []
            known["sources"][key]=path

        gaps=[]
        if not core["ready"]:
            gaps.append({"type":core["status"],"detail":core["message"],"count":0})
        project_rows=projects();pending=[p for p in project_rows if p["status"]=="待确认"]
        if pending: gaps.append({"type":"待确认状态","detail":"、".join(p["project"] for p in pending),"count":len(pending)})
        project_dirs=[p for p in project_root.iterdir() if p.is_dir()] if project_root.exists() else []
        missing=[p.name for p in project_dirs if not (p/"当前状态.md").exists()]
        if missing: gaps.append({"type":"缺少项目当前状态","detail":"、".join(missing),"count":len(missing)})
        manifest=json.loads(manifest_path.read_text("utf-8")) if manifest_path.exists() else {}
        refs=manifest.get("image_refs") or manifest.get("image_numbers") or []
        ref_count=manifest.get("image_reference_count") or manifest.get("total_image_refs") or len(refs)
        attachment_dir=manifest_path.parent/"01_图片附件"
        attachment_count=sum(1 for p in attachment_dir.rglob("*") if p.is_file()) if attachment_dir.exists() else 0
        if ref_count:
            gaps.append({"type":"图片引用尚无视觉理解","detail":f"原始聊天记录了 {ref_count} 个图片引用；附件目录现有 {attachment_count} 个文件，当前系统未执行图片视觉理解。","count":ref_count})
        gaps.append({"type":"自动记忆写入尚未开放","detail":"新记忆不会自动写回知识财富，仍需人工确认流程。","count":0})
        bootstrap={key:core[key] for key in ("ready","reason","message","status","characters")}
        bootstrap.update(source=bootstrap_source,has_content=bool(core["content"]))
        return {"known":known,"unknown":gaps,"bootstrap":bootstrap}


def _timed_call(calls,name,fn):
    started=time.perf_counter(); value=fn(); elapsed=round((time.perf_counter()-started)*1000,1)
    calls.append({"interface":name,"status":"成功","duration_ms":elapsed}); return value


def _route_memory_intent(query:str,project_names:list[str]):
    q=query.lower(); project=next((name for name in project_names if name.lower() in q),None)
    if project:return "project",project
    if any(x in q for x in ("我是谁","我的身份","了解我","长期画像","用户画像")):return "identity",None
    if any(x in q for x in ("怎么和ai","如何和ai","怎样和ai","协作方式","合作方式","ai合作")):return "collaboration",None
    if any(x in q for x in ("死磕","失败路线","连续失败","ai错误","教训")):return "core_lesson",None
    if any(x in q for x in ("以前","当时","后来","过去","为什么决定","为什么放弃","历史")):return "history",None
    return "knowledge",None


def _core_answer(intent:str,query:str):
    """Quote only current configured Core evidence; never ship an owner's biography."""
    from .core_bootstrap import current
    import hashlib
    subjects={"identity":("我的长期画像","用户画像"),
              "collaboration":("AI协作规则","协作规则"),
              "core_lesson":("AI错误与教训","协作教训")}
    wanted,label=subjects.get(intent,("","相关资料"))
    unknown=f"当前已授权的核心资料中没有可确认的{label}，我还不知道。"
    with _operation_snapshot():
        try:
            rows=current().get("source_files",[])
        except (OSError,ValueError):
            return unknown,[]
        root=Path(_p("VAULT")).resolve()
        for item in rows:
            relative=item.get("path","")
            if Path(relative).stem!=wanted:continue
            try:
                path=(root/relative).resolve()
                path.relative_to(root)
                raw=path.read_bytes()
                if hashlib.sha256(raw).hexdigest()!=item.get("sha256"):continue
                text=raw.decode("utf-8-sig")
            except (OSError,ValueError,UnicodeError):continue
            lines=_meaningful_lines(text,12)
            if lines:return f"根据当前已授权的{label}："+"；".join(lines),[relative]
        return unknown,[]


def memory_chain(query:str):
    started=time.perf_counter(); calls=[]; timings={}; results=[]; raw=None; detail=None; sources=[]
    try:
        t=time.perf_counter(); project_names=[x["project"] for x in projects()]; intent,project_name=_route_memory_intent(query,project_names);timings["intent/router"]=round((time.perf_counter()-t)*1000,1)
        calls.append({"interface":"intent/router","status":"成功","hit":intent,"duration_ms":timings["intent/router"]})
        t=time.perf_counter();require_interface("memory_bootstrap");docs=bootstrap_documents();record_call("memory_bootstrap");timings["memory_bootstrap"]=round((time.perf_counter()-t)*1000,1)
        calls.append({"interface":"memory_bootstrap","status":"成功","hit":"正式Core","duration_ms":timings["memory_bootstrap"]})
        if intent in {"identity","collaboration","core_lesson"}:
            t=time.perf_counter();answer,sources=_core_answer(intent,query);timings["final_answer"]=round((time.perf_counter()-t)*1000,1)
            calls.extend([{"interface":"get_project_state","status":"短路","hit":"Core已足够"},{"interface":"search_memory","status":"短路","hit":"Core已足够"},{"interface":"get_raw_message","status":"短路","hit":"未进入L0"}])
        elif intent=="project":
            t=time.perf_counter();require_interface("get_project_state");detail=project_detail(project_name);record_call("get_project_state");timings["get_project_state"]=round((time.perf_counter()-t)*1000,1)
            calls.append({"interface":"get_project_state","status":"成功","hit":project_name,"source":detail["source"],"duration_ms":timings["get_project_state"]})
            calls.extend([{"interface":"search_memory","status":"短路","hit":"正式项目状态已足够"},{"interface":"get_raw_message","status":"短路","hit":"未进入L0"}]);sources=[detail["source"]]
            t=time.perf_counter();answer=f"{project_name}当前状态是“{detail['status']}”。{detail['summary'] or detail['current_state'][:240]}";timings["final_answer"]=round((time.perf_counter()-t)*1000,1)
        else:
            calls.append({"interface":"get_project_state","status":"跳过","hit":"未识别明确项目"})
            t=time.perf_counter();require_interface("search_memory");results=search(query,"hybrid",8);record_call("search_memory");timings["search_memory"]=round((time.perf_counter()-t)*1000,1)
            calls.append({"interface":"search_memory","status":"成功","hit_count":len(results),"top_hit":results[0]["source_path"] if results else None,"duration_ms":timings["search_memory"]})
            raw_hit=next((x for x in results if x.get("message_id")),None)
            if intent=="history" and raw_hit:
                t=time.perf_counter();require_interface("get_raw_message");raw=raw_message(raw_hit["message_id"]);record_call("get_raw_message");timings["get_raw_message"]=round((time.perf_counter()-t)*1000,1)
                calls.append({"interface":"get_raw_message","status":"成功","hit":raw["message_id"],"role":raw["role"],"source":raw["source"],"duration_ms":timings["get_raw_message"]})
            else:calls.append({"interface":"get_raw_message","status":"短路","hit":"当前证据已足够"})
            sources=list(dict.fromkeys(x.get("source_path") for x in results[:3] if x.get("source_path")))
            t=time.perf_counter();answer=("根据现有记忆，"+"；".join(re.sub(r"\s+"," ",x.get("content","")).strip()[:180] for x in results[:2])+"。") if results else "当前正式记忆和检索索引中没有找到足够证据回答这个问题。";timings["final_answer"]=round((time.perf_counter()-t)*1000,1)
        timings["total"]=round((time.perf_counter()-started)*1000,1)
        return {"query":query,"intent":intent,"answer":answer,"sources":sources,"bootstrap":{"status":docs["bootstrap"]["status"],"characters":docs["bootstrap"]["characters"]},"project":detail,"results":results,"raw_message":raw,"calls":calls,"timings":timings}
    except Exception as exc:
        if calls:calls.append({"interface":"链路","status":"失败","error":str(exc)})
        raise
