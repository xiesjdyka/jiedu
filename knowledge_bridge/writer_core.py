from __future__ import annotations
import difflib, hashlib, json, os, re, uuid
from datetime import datetime, timezone
from pathlib import Path
from filelock import FileLock

def sha(raw: bytes) -> str: return hashlib.sha256(raw).hexdigest()
def atomic(path,raw):
    path.parent.mkdir(parents=True,exist_ok=True)
    temp=path.with_name(path.name+'.'+uuid.uuid4().hex+'.tmp')
    with temp.open('wb') as stream:stream.write(raw);stream.flush();os.fsync(stream.fileno())
    os.replace(temp,path)
def save(path,data):atomic(path,json.dumps(data,ensure_ascii=False,indent=2).encode())

VERSION_ID_RE=re.compile(r'v_[a-f0-9]{12,32}')
MAX_SECTION_BYTES=131072
PENDING_AUDIT = 'audit.pending.jsonl'

class WriterCommitError(OSError):
    """The document was replaced, but version bookkeeping failed."""

def audit_rows(path: Path):
    try:
        with path.open('rb') as stream:
            for line in stream:
                try:
                    row = json.loads(line)
                except ValueError:
                    continue
                if isinstance(row, dict):
                    yield row
    except FileNotFoundError:
        return

# Match only potential ATX section boundaries and code fences. Keep the
# original offsets so section hashes and untouched CRLF text stay byte-exact.
_SECTION_MARKER = re.compile(
    r'(?m)^ {0,3}(#{1,2}(?=[ \t\r\n]|\Z)|`{3,}|~{3,})([^\r\n]*)(?:\r?\n|\Z)'
)

def _section_headings(text: str):
    # Map lone CRs to LF only for scanning, without shifting source offsets.
    if '\r' in text:
        text = re.sub(r'\r(?!\n)', '\n', text)
    fence = ''
    for match in _SECTION_MARKER.finditer(text):
        marker, tail = match.groups()
        if fence:
            if marker.startswith(fence) and not tail.strip(' \t'):
                fence = ''
            continue
        if marker[0] != '#':
            if marker[0] != '`' or '`' not in tail:
                fence = marker
            continue
        title = tail.rstrip(' \t')
        # Closing hashes are optional and require a preceding space or tab.
        unmarked = title.rstrip('#')
        if unmarked.endswith((' ', '\t')):
            title = unmarked
        yield match.start(), match.end(), marker, title.strip(' \t')
    if fence:
        raise ValueError('代码围栏未闭合，无法确定章节边界')

def _section_bounds(text: str, section: str) -> tuple[int, int]:
    if not isinstance(section,str) or not section.strip() or '\n' in section or '\r' in section:
        raise ValueError('目标章节必须为非空单行二级标题')
    start = end = None
    for line_start, line_end, marker, title in _section_headings(text):
        if start is not None and end is None:
            end = line_start
        if marker == '##' and title == section:
            if start is not None:
                raise ValueError('目标章节不存在或重复')
            start = line_end
    if start is None:
        raise ValueError('目标章节不存在或重复')
    return start, len(text) if end is None else end

def extract_section(text:str,section:str)->str:
    start, end = _section_bounds(text, section)
    return text[start:end].strip()

def section_hash(text:str,section:str)->str:
    return sha(extract_section(text,section).encode('utf-8'))

def section_hash_matches(text:str,section:str,expected:str)->bool:
    start, end = _section_bounds(text, section)
    raw_body = text[start:end]
    return expected in {sha(raw_body.strip().encode('utf-8')),sha(raw_body.encode('utf-8'))}

def replace_section(old:str,section:str,body:str)->str:
    if not isinstance(body,str) or not body.strip():raise ValueError('章节正文不能为空')
    body = body.strip().replace('\r\n', '\n').replace('\r', '\n')
    if any(_section_headings(body)):
        raise ValueError('章节正文不能注入一级或二级标题')
    start, end = _section_bounds(old, section)
    newline = '\r\n' if '\r\n' in old else '\n'
    separator = '' if old[start - 1] in '\r\n' else newline
    return old[:start] + separator + body.replace('\n', newline) + newline * 2 + old[end:]

def _format_evolution_entry(relative_target:str,section:str,old_section:str,reason:str|None,evidence:list[dict],timestamp:str)->str:
    refs=[]
    for ev in evidence or []:
        src=ev.get('source_path') or ''
        if not src:continue
        if isinstance(ev.get('byte_start'),int) and isinstance(ev.get('byte_end'),int):
            refs.append(f'`{src}` ({ev["byte_start"]}..{ev["byte_end"]})')
        else:
            refs.append(f'`{src}`')
    ev_line='、'.join(refs) if refs else '无'
    short_ts=timestamp[:19].replace('T',' ')
    lines=[
        f'## {short_ts} UTC · {section}（来自 `{relative_target}`）',
        '',
        old_section.strip(),
        '',
        f'- 来源目标：`{relative_target}`（章节：`{section}`）',
        f'- 沉淀时间：`{timestamp}`',
    ]
    if reason:lines.append(f'- 变更说明：{reason.strip()}')
    lines.append(f'- 证据引用：{ev_line}')
    return '\n'.join(lines)

class Writer:
    def __init__(self,root:Path,versions:Path):
        self.root=root.resolve();self.versions=versions.resolve()
    def lock(self):
        self.versions.mkdir(parents=True,exist_ok=True)
        return FileLock(str(self.versions/'writer.lock'))
    def target(self,relative):
        p=Path(relative)
        if p.is_absolute() or not p.parts or p.parts[0] not in {'00_系统','01_当前状态','02_项目','03_知识','99_收件箱'} or p.suffix.lower()!='.md' or any(x.startswith('.') or ':' in x for x in p.parts):raise ValueError('目标必须是知识层内的 Markdown 文件')
        path=(self.root/p).resolve()
        if self.root not in path.parents:raise ValueError('目标越界')
        if path.relative_to(self.root).parts[0]!=p.parts[0]:raise ValueError('目标链接不得跨越知识层边界')
        return path
    def preview(self,relative,title,content,evidence=None,supersedes=None,*,action='append',expected_hash=None,context=None,section=None,expected_section_hash=None,archive_previous_to=None):
        from .organizer import reject_protected
        reject_protected(evidence);reject_protected(context or {})
        if archive_previous_to:reject_protected({'archive_previous_to':archive_previous_to})
        with self.lock():
            path=self.target(relative);existed=path.exists();raw=path.read_bytes() if existed else b''
            if action not in {'append','create','update','supersede','patch_section'}:raise ValueError('不支持该写入动作')
            if action=='patch_section':
                if not existed:raise ValueError('更新目标不存在')
                if not isinstance(content,str) or len(content.encode('utf-8'))>MAX_SECTION_BYTES or not content.strip():
                    raise ValueError('章节正文为空或超过 128 KiB')
                old=raw.decode('utf-8-sig')
                if expected_section_hash is not None:
                    if not section_hash_matches(old,section,expected_section_hash):
                        raise ValueError('目标章节已变化，请重新读取后提交候选')
                elif expected_hash is not None and expected_hash!=sha(raw):
                    raise ValueError('目标已变化，请重新读取后提交候选')
                old_section=extract_section(old,section)
                new=replace_section(old,section,content)
            else:
                if expected_hash is not None and expected_hash!=(sha(raw) if existed else 'missing'):raise ValueError('目标已变化，请重新读取后提交候选')
                if action=='create' and existed:raise ValueError('创建目标已存在，请读取后提交更新')
                if action in {'update','supersede'} and not existed:raise ValueError('更新目标不存在')
                old=raw.decode('utf-8-sig');new=old.rstrip()+f'\n\n## {title}\n\n{content}\n' if action=='append' else content
                old_section=''
            secondary=None
            if action=='patch_section' and archive_previous_to:
                sec_path=self.target(archive_previous_to)
                sec_rel=Path(archive_previous_to).as_posix()
                if sec_rel.startswith('99_收件箱/') or sec_rel==Path(relative).as_posix():
                    raise ValueError('演进沉淀目标必须是与主目标不同的正式知识文件')
                if old_section.strip() and old_section.strip()!=content.strip():
                    sec_existed=sec_path.exists();sec_raw=sec_path.read_bytes() if sec_existed else b''
                    sec_old=sec_raw.decode('utf-8-sig') if sec_existed else ''
                    stamp=datetime.now(timezone.utc).isoformat()
                    entry=_format_evolution_entry(Path(relative).as_posix(),section,old_section,(context or {}).get('reason') or title,evidence or [],stamp)
                    sec_new=(sec_old.rstrip()+'\n\n'+entry+'\n') if (sec_existed and sec_old.strip()) else (f'# {sec_path.stem}\n\n'+entry+'\n')
                    secondary={'target':str(sec_path),'relative_target':sec_rel,'original':sec_old,'proposed':sec_new,'before_hash':sha(sec_raw),'existed':sec_existed,'diff':'\n'.join(difflib.unified_diff(sec_old.splitlines(),sec_new.splitlines(),fromfile='old',tofile='new',lineterm=''))}
            item={'preview_id':uuid.uuid4().hex,'target':str(path),'relative_target':Path(relative).as_posix(),'original':old,'proposed':new,'before_hash':sha(raw),'existed':existed,'action':action,'diff':'\n'.join(difflib.unified_diff(old.splitlines(),new.splitlines(),fromfile='old',tofile='new',lineterm='')),'evidence':evidence or [],'supersedes':supersedes or [],'context':context or {}}
            if section is not None:item['section']=section
            if expected_section_hash is not None:item['expected_section_hash']=expected_section_hash
            if archive_previous_to is not None:item['archive_previous_to']=Path(archive_previous_to).as_posix()
            if title:item['reason']=(context or {}).get('reason') or title
            if secondary is not None:item['secondary']=secondary
            save(self.versions/'previews'/(item['preview_id']+'.json'),item)
            return item
    def saved_preview(self,item):
        key=item.get('preview_id','')
        if not re.fullmatch('[a-f0-9]{32}',key):raise ValueError('请重新生成服务端预览')
        saved=json.loads((self.versions/'previews'/(key+'.json')).read_text('utf-8'))
        if item!=saved:raise ValueError('预览被修改，请重新生成')
        return saved
    def apply(self,preview,owner_confirmed=False,validate=None):
        if not owner_confirmed:raise PermissionError('正式写入需要 Owner 确认')
        with self.lock():
            item=self.saved_preview(preview);path=self.target(item['relative_target'])
            self._flush_pending_audit()
            sec=item.get('secondary')
            sec_path=self.target(sec['relative_target']) if sec else None
            version='v_'+item['preview_id'];manifest=self.versions/version/'manifest.json'
            if manifest.exists():
                meta=json.loads(manifest.read_text('utf-8'))
                if meta.get('state')=='undone':raise ValueError('本预览已撤销，请重新提交')
                primary_done=path.exists() and sha(path.read_bytes())==meta['after_hash']
                sec_meta=meta.get('secondary')
                sec_done=(not sec_meta) or (sec_path is not None and sec_path.exists() and sha(sec_path.read_bytes())==sec_meta['after_hash'])
                if primary_done and sec_done:
                    if meta['state']=='prepared':
                        return self._finish_apply(manifest, meta)
                    return meta
                if meta['state']=='applied':raise ValueError('写入已完成，但目标随后发生变化；不会重复覆盖')
            if validate:validate(item)
            existed=path.exists();before=path.read_bytes() if existed else b''
            if existed!=item['existed'] or sha(before)!=item['before_hash']:raise ValueError('预览后目标已变化，请重新读取并生成预览')
            if sec:
                sec_existed=sec_path.exists();sec_before=sec_path.read_bytes() if sec_existed else b''
                if sec_existed!=sec['existed'] or sha(sec_before)!=sec['before_hash']:
                    raise ValueError('预览后演进目标已变化，请重新读取并生成预览')
            backup=self.versions/version/item['relative_target'];atomic(backup,before)
            sec_meta=None
            if sec:
                sec_backup=self.versions/version/sec['relative_target'];atomic(sec_backup,sec_before)
                sec_meta={'target':sec['relative_target'],'before_hash':sha(sec_before),'after_hash':sha(sec['proposed'].encode('utf-8')),'existed':sec_existed,'diff':sec['diff']}
            meta={'version':version,'target':item['relative_target'],'before_hash':sha(before),'after_hash':sha(item['proposed'].encode('utf-8')),'at':datetime.now(timezone.utc).isoformat(),'diff':item['diff'],'evidence':item['evidence'],'existed':existed,'state':'prepared','context':item['context'],'action':item.get('action'),'section':item.get('section'),'reason':item.get('reason')}
            if sec_meta is not None:meta['secondary']=sec_meta
            save(manifest,meta)
            if path.exists()!=existed or (path.exists() and sha(path.read_bytes())!=sha(before)):raise ValueError('写入准备期间目标已变化')
            if sec and (sec_path.exists()!=sec_existed or (sec_path.exists() and sha(sec_path.read_bytes())!=sha(sec_before))):
                raise ValueError('写入准备期间演进目标已变化')
            if validate:validate(item)
            atomic(path,item['proposed'].encode('utf-8'))
            if sec:
                try:
                    atomic(sec_path,sec['proposed'].encode('utf-8'))
                except Exception:
                    if existed:atomic(path,before)
                    else:path.unlink(missing_ok=True)
                    raise
            return self._finish_apply(manifest, meta)

    def _finish_apply(self, manifest, meta):
        meta['state'] = 'applied'
        try:
            save(manifest, meta)
            payload = {'version': meta['version'], 'target': meta['target'],
                       'auto_merged': (meta.get('context') or {}).get('authorization_kind') == 'low_risk_auto_merge'}
            if meta.get('secondary'):
                payload['secondary_target'] = meta['secondary']['target']
            return meta | self._record_audit('apply', payload)
        except Exception as exc:
            raise WriterCommitError(f"已写入版本 {meta['version']}，版本或审计记录保存失败，请核对后再操作") from exc

    def undo(self,version,owner_confirmed=False,validate=None):
        if not owner_confirmed:raise PermissionError('撤销需要 Owner 确认')
        if not VERSION_ID_RE.fullmatch(version):raise ValueError('版本无效')
        with self.lock():
            self._flush_pending_audit()
            manifest=self.versions/version/'manifest.json';meta=json.loads(manifest.read_text('utf-8'));path=self.target(meta['target'])
            sec_meta=meta.get('secondary')
            sec_path=self.target(sec_meta['target']) if sec_meta else None
            if meta.get('state')=='undone':return {'undone':True,'version':version,'target':meta['target'],'restored_hash':meta['before_hash'] if meta['existed'] else None}
            primary_restored=(not meta['existed'] and not path.exists()) or (meta['existed'] and path.exists() and sha(path.read_bytes())==meta['before_hash'])
            sec_restored=(not sec_meta) or ((not sec_meta['existed'] and not sec_path.exists()) or (sec_meta['existed'] and sec_path.exists() and sha(sec_path.read_bytes())==sec_meta['before_hash']))
            if meta.get('state')=='undo_prepared' and primary_restored and sec_restored:
                meta['state']='undone';save(manifest,meta)
                result={'undone':True,'version':version,'target':meta['target'],'restored_hash':meta['before_hash'] if meta['existed'] else None}
                if sec_meta:result['secondary_target']=sec_meta['target']
                return result | self._record_audit('undo', result)
            if meta.get('state')=='undo_prepared' and primary_restored and sec_meta and not sec_restored:
                if not sec_path.exists() or sha(sec_path.read_bytes())!=sec_meta['after_hash']:
                    raise ValueError('写入后演进目标已变化，拒绝覆盖用户修改')
                sec_before=(self.versions/version/sec_meta['target']).read_bytes()
                if sha(sec_before)!=sec_meta['before_hash']:raise ValueError('演进目标版本备份校验失败')
                if validate:validate(meta)
                if sec_meta.get('existed',True):atomic(sec_path,sec_before)
                else:sec_path.unlink(missing_ok=True)
                meta['state']='undone';save(manifest,meta)
                result={'undone':True,'restored_hash':meta['before_hash'] if meta['existed'] else None,'target':meta['target'],'version':version,'secondary_target':sec_meta['target']}
                return result | self._record_audit('undo', result)
            if not path.exists() or sha(path.read_bytes())!=meta['after_hash']:raise ValueError('写入后目标已变化，拒绝覆盖用户修改')
            if sec_meta and (not sec_path.exists() or sha(sec_path.read_bytes())!=sec_meta['after_hash']):
                raise ValueError('写入后演进目标已变化，拒绝覆盖用户修改')
            before=(self.versions/version/meta['target']).read_bytes()
            if sha(before)!=meta['before_hash']:raise ValueError('版本备份校验失败')
            sec_before=None
            if sec_meta:
                sec_before=(self.versions/version/sec_meta['target']).read_bytes()
                if sha(sec_before)!=sec_meta['before_hash']:raise ValueError('演进目标版本备份校验失败')
            if validate:validate(meta)
            meta['state']='undo_prepared';save(manifest,meta)
            if validate:validate(meta)
            if meta.get('existed',True):atomic(path,before)
            else:path.unlink()
            if sec_meta:
                if sec_meta.get('existed',True):atomic(sec_path,sec_before)
                else:sec_path.unlink(missing_ok=True)
            meta['state']='undone';save(manifest,meta)
            result={'undone':True,'restored_hash':sha(before) if meta['existed'] else None,'target':meta['target'],'version':version}
            if sec_meta:result['secondary_target']=sec_meta['target']
            return result | self._record_audit('undo', result)
    def _current_file_hash(self,relative_target:str,cache:dict):
        if relative_target not in cache:
            try:
                p=self.target(relative_target)
                cache[relative_target]=sha(p.read_bytes()) if p.is_file() else None
            except (ValueError,OSError):
                cache[relative_target]=None
        return cache[relative_target]
    def _format_version(self,meta:dict,hash_cache:dict,*,include_detail:bool=False,for_target:str|None=None)->dict:
        from .organizer import reject_protected
        self.target(meta['target'])
        sec_meta=meta.get('secondary')
        if sec_meta:self.target(sec_meta['target'])
        reject_protected({'target':meta.get('target'),'evidence':meta.get('evidence'),'context':meta.get('context'),'secondary_target':sec_meta.get('target') if sec_meta else None})
        ctx=meta.get('context') or {}
        evidence=meta.get('evidence') or []
        as_secondary=bool(for_target and sec_meta and meta.get('target')!=for_target and sec_meta.get('target')==for_target)
        view=sec_meta if as_secondary else meta
        diff=str(view.get('diff') or '')
        can_undo=False
        if meta.get('state')=='applied':
            cur=self._current_file_hash(meta['target'],hash_cache)
            if cur is not None and cur==meta.get('after_hash'):
                if not sec_meta:can_undo=True
                else:
                    sec_cur=self._current_file_hash(sec_meta['target'],hash_cache)
                    can_undo=sec_cur is not None and sec_cur==sec_meta.get('after_hash')
        auth_kind=ctx.get('authorization_kind')
        is_auto_merged=auth_kind=='low_risk_auto_merge'
        is_undone=meta.get('state')=='undone'
        row={
            'version':meta['version'],
            'target':view['target'],
            'target_path':view['target'],
            'at':meta.get('at') or '',
            'applied_at':meta.get('at') or '',
            'state':meta.get('state') or 'unknown',
            'existed':bool(view.get('existed',True)),
            'before_hash':view.get('before_hash') or '',
            'after_hash':view.get('after_hash') or '',
            'undone':is_undone,
            'can_undo':can_undo,
            'auto_merged':is_auto_merged,
            'authorization_kind':auth_kind,
            'candidate_id':ctx.get('candidate_id'),
            'action':meta.get('action') or ctx.get('action'),
            'section':meta.get('section') or ctx.get('section'),
            'reason':meta.get('reason') or ctx.get('reason'),
            'evidence_count':len(evidence),
            'diff_preview':diff[:600],
        }
        if include_detail:
            row['diff']=diff
            row['evidence']=evidence
            if sec_meta:row['secondary']=sec_meta
        return row
    def list_versions(self,target_path=None,limit=50,*,auto_merged:bool|None=None):
        normalized=None
        if target_path is not None and str(target_path).strip():
            self.target(target_path)
            normalized=Path(target_path).as_posix()
        limit=max(1,min(200,int(limit)))
        if not self.versions.is_dir():
            return {'target_path':normalized or '','total':0,'versions':[]}
        metas=[]
        for entry in self.versions.iterdir():
            if not entry.is_dir() or not VERSION_ID_RE.fullmatch(entry.name):continue
            manifest=entry/'manifest.json'
            if not manifest.is_file():continue
            try:
                meta=json.loads(manifest.read_text('utf-8'))
            except (OSError,ValueError):continue
            if normalized:
                sec_target=(meta.get('secondary') or {}).get('target')
                if meta.get('target')!=normalized and sec_target!=normalized:continue
            metas.append(meta)
        metas.sort(key=lambda m:str(m.get('at') or ''),reverse=True)
        hash_cache={}
        formatted=[]
        for meta in metas:
            try:row=self._format_version(meta,hash_cache,include_detail=False,for_target=normalized)
            except (ValueError,PermissionError,KeyError):continue
            if auto_merged is not None and bool(row.get('auto_merged'))!=bool(auto_merged):
                continue
            formatted.append(row)
        return {'target_path':normalized or '','total':len(formatted),'versions':formatted[:limit]}
    def get_version(self,version:str):
        if not isinstance(version,str) or not VERSION_ID_RE.fullmatch(version):
            raise ValueError('版本无效')
        manifest=self.versions/version/'manifest.json'
        if not manifest.is_file():
            raise FileNotFoundError('版本不存在')
        meta=json.loads(manifest.read_text('utf-8'))
        return self._format_version(meta,{},include_detail=True)
    def _record_audit(self, action, payload):
        # All writers flush the previous receipt while holding writer.lock.
        # Keep at most one committed event pending, without rewriting a page.
        try:
            self._audit(action, payload)
        except OSError:
            atomic(self.versions / PENDING_AUDIT, json.dumps({'action': action, **payload}).encode() + b'\n')
            return {'audit_pending': True}
        return {}

    def flush_pending_audit(self):
        with self.lock():
            self._flush_pending_audit()

    def _flush_pending_audit(self):
        pending = self.versions / PENDING_AUDIT
        if not pending.exists():
            return
        event = json.loads(pending.read_text('utf-8'))
        # The original append may have completed before flush/fsync failed.
        path = self.versions / 'audit.jsonl'
        if event in audit_rows(path):
            with path.open('ab') as stream:
                os.fsync(stream.fileno())
        else:
            action = event.pop('action')
            self._audit(action, event)
        pending.unlink()

    def _audit(self, action, payload):
        line = json.dumps({'action': action, **payload}, ensure_ascii=False).encode('utf-8')
        with (self.versions / 'audit.jsonl').open('a+b') as stream:
            # Preserve a torn final record, but never append to its partial JSON.
            if stream.tell():
                stream.seek(-1, os.SEEK_END)
                if stream.read(1) != b'\n':
                    stream.write(b'\n')
            stream.write(line + b'\n')
            stream.flush()
            os.fsync(stream.fileno())
