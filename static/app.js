const $=s=>document.querySelector(s), $$=s=>[...document.querySelectorAll(s)];
const esc=s=>String(s??'').replace(/[&<>"']/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
const compactText=(value,limit=50)=>{const text=String(value??'').replace(/\s+/g,' ').trim();return text.length>limit?text.slice(0,limit)+'…':text};
/* B2：轻量、安全的 Markdown 渲染（聊天正文、知识百科、搜索结果共用）。
   先把行内代码取出来，再整体转义，然后只在转义后的文字上加格式——原文里的任何 HTML 都只会按文字显示。
   支持：标题、加粗/斜体/删除线、行内代码、可横向滚动的代码块、有序/无序（含嵌套、任务勾选）列表、引用、分割线、简单表格、http(s) 链接。 */
function renderInlineMarkdown(text){
  /* 占位符用 \u0000 包住序号；链接文字里可能已经含行内代码的占位符，所以还原时要把嵌套的一并换回，原文里的 \u0000 先剔掉 */
  const slots=[],keep=html=>'\u0000'+(slots.push(html)-1)+'\u0000',restore=v=>v.replace(/\u0000(\d+)\u0000/g,(_,index)=>slots[Number(index)]??'');
  const emph=v=>v.replace(/\*\*([^*\n]+?)\*\*/g,'<strong>$1</strong>').replace(/(^|[^\w])__([^_\n]+?)__(?!\w)/g,'$1<strong>$2</strong>')
    .replace(/(^|[^*\w])\*(?!\s)([^*\n]+?)\*(?![*\w])/g,'$1<em>$2</em>').replace(/~~([^~\n]+?)~~/g,'<del>$1</del>');
  let s=String(text??'').replace(/\u0000/g,'').replace(/`([^`\n]+)`/g,(_,code)=>keep('<code>'+esc(code)+'</code>'));
  s=esc(s);
  s=s.replace(/\[([^\]\n]+)\]\((https?:\/\/[^\s)\u0000]+)\)/g,(_,label,url)=>keep(`<a href="${url}" target="_blank" rel="noopener noreferrer">${restore(emph(label))}</a>`));
  return restore(emph(s));
}
const MD_LIST=/^(\s*)([-*+]|\d{1,3}[.)])\s+(.*)$/,MD_FENCE=/^\s{0,3}(`{3,}|~{3,})(.*)$/,MD_HR=/^\s{0,3}([-*_])(?:\s*\1){2,}\s*$/,MD_HEADING=/^\s{0,3}(#{1,6})\s+(.+?)\s*#*\s*$/,MD_QUOTE=/^\s{0,3}>/;
const MD_TABLE_RULE=/^\s*\|?\s*:?-{2,}:?\s*(?:\|\s*:?-{2,}:?\s*)*\|?\s*$/;
function mdStartsBlock(line){return MD_FENCE.test(line)||MD_HR.test(line)||MD_HEADING.test(line)||MD_QUOTE.test(line)||MD_LIST.test(line)}
function mdInlineLines(text){return String(text).split('\n').map(renderInlineMarkdown).join('<br>')}
function mdList(lines,start){
  const first=lines[start].match(MD_LIST),indent=first[1].length,ordered=/\d/.test(first[2]),from=ordered?parseInt(first[2],10):1,items=[];let i=start;
  while(i<lines.length){
    const m=lines[i].match(MD_LIST);
    if(!m){
      if(lines[i].trim()&&/^\s+\S/.test(lines[i])&&items.length&&!MD_FENCE.test(lines[i])){items[items.length-1].text+='\n'+lines[i].trim();i++;continue}
      if(!lines[i].trim()&&i+1<lines.length&&(lines[i+1].match(MD_LIST)?.[1].length??-1)>=indent){i++;continue}
      break;
    }
    const level=m[1].length;
    if(level<indent)break;
    if(level>indent){const [html,next]=mdList(lines,i);if(items.length)items[items.length-1].sub+=html;else items.push({text:'',sub:html});i=next;continue}
    if(/\d/.test(m[2])!==ordered)break;
    items.push({text:m[3],sub:''});i++;
  }
  const tag=ordered?'ol':'ul';
  const item=it=>{const task=it.text.match(/^\[([ xX])\]\s+([\s\S]*)$/);return task?`<li class="md-task"><input type="checkbox" disabled${task[1].trim()?' checked':''}> ${mdInlineLines(task[2])}${it.sub}</li>`:`<li>${mdInlineLines(it.text)}${it.sub}</li>`};
  return [`<${tag}${ordered&&from!==1?` start="${from}"`:''}>${items.map(item).join('')}</${tag}>`,i];
}
function renderRichMarkdown(value,{headingOffset=0}={}){
  const lines=String(value??'').replace(/\r\n?/g,'\n').split('\n'),out=[];let i=0,pendingLevel=0;
  while(i<lines.length){
    const line=lines[i];
    const fence=line.match(MD_FENCE);
    if(fence){const mark=fence[1],lang=fence[2].trim().split(/\s+/)[0]||'',body=[];i++;while(i<lines.length&&!lines[i].trim().startsWith(mark)){body.push(lines[i]);i++}i++;
      out.push(`<pre class="md-code"${lang?` data-lang="${esc(lang)}"`:''}><code>${esc(body.join('\n'))}</code></pre>`);continue}
    if(!line.trim()){i++;continue}
    if(MD_HR.test(line)){out.push('<hr>');i++;continue}
    const heading=line.match(MD_HEADING);
    if(heading){const raw=heading[1].length,level=Math.min(6,raw+headingOffset),gap=mdIsPendingHeading(heading[2]);if(pendingLevel&&raw<=pendingLevel){out.push('</div>');pendingLevel=0}if(gap&&!pendingLevel){out.push('<div class="md-pending-section" role="group" aria-label="待确认">');pendingLevel=raw}out.push(`<h${level}${gap?' class="md-pending-title"':''}>${renderInlineMarkdown(heading[2])}</h${level}>`);i++;continue}
    if(MD_QUOTE.test(line)){const quote=[];while(i<lines.length&&lines[i].trim()&&MD_QUOTE.test(lines[i])){quote.push(lines[i].replace(/^\s{0,3}>\s?/,''));i++}out.push(`<blockquote>${renderRichMarkdown(quote.join('\n'),{headingOffset})}</blockquote>`);continue}
    if(line.includes('|')&&i+1<lines.length&&MD_TABLE_RULE.test(lines[i+1])&&lines[i+1].includes('-')){
      const cells=row=>row.trim().replace(/^\|/,'').replace(/\|$/,'').split('|').map(cell=>cell.trim());
      const head=cells(line),rows=[];i+=2;while(i<lines.length&&lines[i].trim()&&lines[i].includes('|')){rows.push(cells(lines[i]));i++}
      out.push(`<div class="md-table"><table><thead><tr>${head.map(c=>`<th>${renderInlineMarkdown(c)}</th>`).join('')}</tr></thead><tbody>${rows.map(r=>`<tr>${r.map(c=>`<td>${renderInlineMarkdown(c)}</td>`).join('')}</tr>`).join('')}</tbody></table></div>`);continue}
    if(MD_LIST.test(line)){const [html,next]=mdList(lines,i);out.push(html);i=next;continue}
    const para=[];
    while(i<lines.length&&lines[i].trim()&&(para.length===0||!mdStartsBlock(lines[i]))){para.push(lines[i].trim());i++}
    out.push('<p>'+para.map(renderInlineMarkdown).join('<br>')+'</p>');
  }
  if(pendingLevel)out.push('</div>');
  return out.join('');
}
/* 「## 待确认」章节：整理时留白的缺口，渲染时单独圈出来 */
function mdIsPendingHeading(text){return /^待确认/.test(String(text||'').replace(/[*_`~]/g,'').trim())}
function renderSafeMarkdown(value){return renderRichMarkdown(value,{headingOffset:2})}
const productLabel=s=>String(s??'')==='Knowledge Bridge'?'界渡':String(s??'');
const PREF_KEY='knowledgeBridge.ui.preferences.v1';
const defaultPrefs={username:'我',backgroundImage:null,avatar:null,theme:'graphite'};
let prefs=loadPrefs(), mapData=[], mapView=null, mapSelected=null, graphData=null, mapChart=null, graphChart=null, graphNodes=[], graphLinks=[], graphFocus=null, graphDrag=null, toastTimer=null;
let mapReady=false,graphReady=false,mapDataVersion='',graphDataVersion='',mapLoadPromise=null,graphLoadPromise=null;
let memoryStatus=null,memoryDocs=null,memoryProject=null,memoryProjectsSignature='',memoryCandidates=[],memoryCandidate=null,memoryDocKey='stable_core',projectDiffToken=null,rawSessionView=null,selectedExtractionSessions=new Set(),manualExtractionSignature='',weightCurrentClient='',governanceProjectFocus=null,candidateOpenSequence=0,candidatePreviewSequence=0,candidateWriteSequence=0;
let workspaceRuntime=null;let activePage='overview';const pageScrollState=new Map(),detailsState=new Map();let pageNavigationSequence=0;let navigationCleanup=()=>{};
const copyRegistry=new Map(); let copySeq=0;
let protectionStatus=null,protectionCsrf='',protectionCsrfAt=0,protectionRecoveryKey='',protectionBusy=false;
let knowledgeBaseStatePromise=null,knowledgeBaseStateAt=0;
let ownerReturnToAccess=false;
let clientAccessState=null,clientAccessSelected='',clientPairingId='',clientPairingSecret='',clientPairingPreview='',clientPairingKind='pairing',clientAccessAction=null;
let knowledgeObjectState=null,knowledgeObjectFilter='all',knowledgeObjectSelected=new Set(),knowledgeObjectPreview=null,knowledgeObjectJob=null;
let knowledgeImportDraft='';
const getCache=new Map(),getInflight=new Map(),pageControllers=new Map();let archiveListSequence=0,archiveDetailSequence=0;
const objectReadCache=new Map(),archiveReadCache=new Map();
function detailCacheKey(...parts){return JSON.stringify([workspaceRuntime?.workspace_id||knowledgeObjectState?.workspace_id||'',...parts])}
function rememberDetail(cache,key,value){cache.delete(key);cache.set(key,value);while(cache.size>8)cache.delete(cache.keys().next().value)}
const volatileApiPrefixes=['/api/butler','/api/hermes-archive','/api/codex-archive','/api/protection','/api/client-access','/api/local-ai','/api/lifecycle','/api/knowledge-objects','/api/document'];

function archiveCompletenessLabel(item){if(['完整','complete'].includes(item.completeness))return '已保存，历史是否齐全尚待检查';if(['completed_with_issues','partial'].includes(item.completeness))return '已保存，有内容待核对';if(item.completeness!=='附件有缺失')return item.completeness;const groups=item.attachment_references?.by_kind;if(!groups)return '文件引用待核对';if((groups.uploaded?.unavailable||0)>0)return '部分上传文件尚未取得原件';if((groups.legacy_reference?.unavailable||0)>0)return '文件引用待核对';if((groups.text_reference?.unavailable||0)>0)return '文件引用待核对';if((groups.delivery_link?.unavailable||0)>0)return '部分交付文件尚未取得原件';return '文件引用待核对'}
function attachmentReferenceLines(item){
  const stats=item.attachment_references;
  if(!stats)return [`文件引用：${item.attachment_count||0} 次${item.missing_attachment_count?'，'+item.missing_attachment_count+' 次未取得原件':''}`];
  const names={uploaded:'上传文件',delivery_link:'交付文件',text_reference:'正文中的文件引用',legacy_reference:'旧文件引用'};
  const lines=Object.entries(stats.by_kind||{}).map(([kind,row])=>`${names[kind]||'文件引用'}：${row.references} 次引用，${row.unavailable?row.unavailable+' 次未取得原件':row.references+' 次已有原件记录'}`);
  if(stats.unavailable_references)lines.push(`未取得原件的引用涉及 ${stats.unique_unavailable_sources} 个不同路径或链接`);
  return lines.length?lines:['没有文件引用'];
}
function archiveFileSummary(item){
  const stats=item.attachment_references;
  const count=Number(stats?.reference_count??item.attachment_count??0).toLocaleString('zh-CN');
  const unavailable=Number(stats?.unavailable_references??item.missing_attachment_count??0).toLocaleString('zh-CN');
  return `<span class="archive-file-summary" title="${esc(attachmentReferenceLines(item).join(' · '))}">文件引用 ${count} 次 · 未取得原件 ${unavailable} 次</span>`;
}
function missingReferenceLabel(row){const ref=String(row.source_reference||row.reference||'');return ref.startsWith('delivery:')?'交付文件 · 尚未从记录的位置取得原件':ref.startsWith('...')||ref.startsWith('…')?'正文引用 · 定位器不完整':'文件引用 · 原件未定位，需核对来源'}
function loadPrefs(){try{return {...defaultPrefs,...JSON.parse(localStorage.getItem(PREF_KEY)||'{}')}}catch{return {...defaultPrefs}}}
function savePrefs(){localStorage.setItem(PREF_KEY,JSON.stringify(prefs))}
function applyPrefs(){const name=(prefs.username||defaultPrefs.username).trim()||defaultPrefs.username;$('#displayName').textContent=name;$('#displayName').title=name;document.documentElement.dataset.theme=prefs.theme||'graphite'}
function requestKey(url){const parsed=new URL(url,location.origin);parsed.searchParams.delete('t');return parsed.pathname+(parsed.searchParams.size?'?'+parsed.searchParams.toString():'')}
function isRequestCancelled(error){return error?.name==='AbortError'||error?.requestCancelled===true}
function abortPageRequests(page){for(const controller of pageControllers.get(page)||[])controller.abort();pageControllers.delete(page)}
async function api(url,{ttl=15000,force=false,scope=activePage}={}){const key=requestKey(url),volatile=volatileApiPrefixes.some(prefix=>key.startsWith(prefix));if(volatile){ttl=0;force=true;getCache.delete(key)}const cached=getCache.get(key);if(!force&&cached&&Date.now()-cached.at<ttl)return cached.value;if(getInflight.has(key)){const pending=getInflight.get(key);if(!pending.requestController?.signal.aborted)return pending;getInflight.delete(key)}const controller=new AbortController(),controllers=pageControllers.get(scope)||new Set();controllers.add(controller);pageControllers.set(scope,controllers);const promise=fetch(url,{signal:AbortSignal.any?AbortSignal.any([controller.signal,AbortSignal.timeout(30000)]):controller.signal,cache:volatile?'no-store':'default'}).then(async r=>{if(!r.ok)throw Object.assign(Error(await r.text()),{status:r.status});const value=await r.json();if(!volatile&&ttl>0&&!String(r.headers.get('cache-control')||'').includes('no-store'))getCache.set(key,{at:Date.now(),value});return value}).catch(error=>{if(controller.signal.aborted)throw Object.assign(new Error('页面请求已取消'),{name:'AbortError',requestCancelled:true});throw error}).finally(()=>{if(getInflight.get(key)===promise)getInflight.delete(key);controllers.delete(controller)});promise.requestController=controller;getInflight.set(key,promise);return promise}
function invalidateGet(prefix=''){knowledgeBaseStatePromise=null;objectReadCache.clear();archiveReadCache.clear();for(const key of getCache.keys())if(!prefix||key.startsWith(prefix))getCache.delete(key)}
/* POST 前不再每次都阻塞重拉 /api/protection/status：手里的安全令牌 45 秒内直接用；
   服务端判定令牌失效（401/403/419）时才刷新一次令牌并重试，且只在令牌确实换了时重试，避免重复执行。 */
const CSRF_FRESH_MS=45000;
async function apiPost(url,body,{retried=false}={}){
  const release=retried?null:actionButtonBusy();
  try{return await apiPostOnce(url,body,retried)}finally{release?.()}
}
async function apiPostOnce(url,body,retried){
  const headers={'content-type':'application/json','x-jiedu-local-action':'1'},guarded=url.startsWith('/api/');
  if(guarded){if(!protectionCsrf||Date.now()-protectionCsrfAt>CSRF_FRESH_MS)await loadProtectionStatus({quiet:true});headers['x-jiedu-csrf']=protectionCsrf}
  const r=await fetch(url,{method:'POST',headers,body:JSON.stringify(body)});
  if(!r.ok){
    const text=await r.text();
    if(guarded&&!retried&&[401,403,419].includes(r.status)){const before=protectionCsrf;protectionCsrfAt=0;await loadProtectionStatus({quiet:true});if(protectionCsrf&&protectionCsrf!==before)return apiPost(url,body,{retried:true})}
    throw Object.assign(Error(text),{status:r.status});
  }
  invalidateAfterPost(url);if(/^\/api\/(memory|original-archives)(\/|$)/.test(url))organizeReadEpoch++;return r.json()}
/* 全站点击反馈：同一个操作按钮 450ms 内的重复点击直接忽略（防连点）；
   它触发的保存请求进行中，按钮标为「处理中」并暂时不接受点击，请求结束自动恢复。 */
let lastActionButton=null,lastActionAt=0;
const ACTION_BUTTON='button.primary,button.secondary,button.execute,button.copy-button,button.danger,button.danger-button,.dialog-actions button';
document.addEventListener('click',event=>{const button=event.target.closest?.('button');if(!button||!button.matches(ACTION_BUTTON)||button.matches('[aria-pressed],[aria-expanded],[role=tab],[data-allow-repeat],[data-suggestion-page],#sourcePrevious,#sourceNextParagraph'))return;const now=performance.now();if(button===lastActionButton&&now-lastActionAt<450){event.preventDefault();event.stopImmediatePropagation();return}lastActionButton=button;lastActionAt=now},true);
function actionButtonBusy(){
  const button=lastActionButton;if(!button||!button.isConnected||performance.now()-lastActionAt>1500)return null;
  button.dataset.pending=String((Number(button.dataset.pending)||0)+1);button.setAttribute('aria-busy','true');
  const timer=setTimeout(()=>{if(button.dataset.pending)button.classList.add('is-loading')},160);
  return ()=>{clearTimeout(timer);const left=(Number(button.dataset.pending)||1)-1;if(left>0){button.dataset.pending=String(left);return}delete button.dataset.pending;button.removeAttribute('aria-busy');button.classList.remove('is-loading')};
}
/* 只清和这次操作有关的缓存：管家、连接、保护这类接口本来就不缓存，点一下不该把全站缓存一刀切清空 */
const narrowPostScopes=[['/api/butler',[]],['/api/client-access',[]],['/api/protection',[]],['/api/local-ai',[]],['/api/ai-chat',['/api/ai-chat']],['/api/bridge/settings',['/api/bridge']],['/api/update-notice',['/api/update-notice']],['/api/local-chat-collectors',['/api/local-chat-collectors','/api/session-archives','/api/sessions','/api/live-acceptance']],['/api/hermes-archive',['/api/session-archives','/api/sessions','/api/live-acceptance']],['/api/codex-archive',['/api/session-archives','/api/sessions','/api/live-acceptance']]];
function invalidateAfterPost(url){
  const key=requestKey(url),hit=narrowPostScopes.find(([prefix])=>key.startsWith(prefix));
  if(!hit){invalidateGet();return}
  for(const prefix of hit[1])for(const cached of [...getCache.keys()])if(cached.startsWith(prefix))getCache.delete(cached);
  if(/archive|collectors/.test(hit[0]))archiveReadCache.clear();
}
function showToast(message){const modal=document.querySelector('dialog[open]');if(modal){let feedback=modal.querySelector('.dialog-feedback');if(!feedback){feedback=document.createElement('p');feedback.className='dialog-feedback';feedback.setAttribute('role','status');feedback.setAttribute('aria-live','polite');(modal.querySelector('.pair-flow-form')||modal).append(feedback)}feedback.textContent=message;}const t=$('#toast');t.textContent=message;t.classList.add('show');clearTimeout(toastTimer);toastTimer=setTimeout(()=>t.classList.remove('show'),1600)}
function confirmWorkspaceAction(title,path,impact){
  return new Promise(resolve=>{
    const dialog=document.createElement('dialog');dialog.className='wide-dialog';
    dialog.innerHTML=`<form method="dialog"><h2>${esc(title)}</h2><p>目标文件夹</p><pre class="selectable">${esc(path)}</pre><p>${esc(impact)}</p><div class="dialog-actions"><button value="cancel" class="secondary">取消，不执行</button><button value="confirm" class="primary">确认${esc(title)}</button></div></form>`;
    dialog.addEventListener('close',()=>{const accepted=dialog.returnValue==='confirm';dialog.remove();resolve(accepted)},{once:true});
    document.body.append(dialog);dialog.showModal();
  });
}
function copyId(value){const id=`copy-${++copySeq}`;copyRegistry.set(id,String(value??''));return id}
async function copyText(value){try{try{await navigator.clipboard.writeText(value)}catch{const ta=document.createElement('textarea');ta.value=value;ta.style.position='fixed';ta.style.opacity='0';(document.querySelector('dialog[open]')||document.body).append(ta);ta.select();try{if(!document.execCommand('copy'))throw Error('copy failed')}finally{ta.remove()}}showToast('已复制到剪贴板');return true}catch{showToast('复制未完成，请检查浏览器的剪贴板权限');return false}}
document.addEventListener('click',e=>{const b=e.target.closest('[data-copy-id]');if(b){e.stopPropagation();copyText(copyRegistry.get(b.dataset.copyId)||'')}});

const BRAND_SEQUENCE_KEY='jiedu.brandSequence.seen';
function finishBrandSequence(){const sequence=$('#brandSequence');if(!sequence||sequence.classList.contains('leaving')||sequence.classList.contains('done')||document.body.classList.contains('brand-info-open'))return;sequence.classList.add('leaving');localStorage.setItem(BRAND_SEQUENCE_KEY,'1');setTimeout(()=>sequence.classList.add('done'),820)}
function showBrandInfo(id){const page=$(id);if(!page)return;document.body.classList.add('brand-info-open');page.hidden=false;requestAnimationFrame(()=>page.classList.add('active'));history.pushState({jieduInfo:id},'',id==='#aboutJiedu'?'#about-jiedu':'#use-jiedu')}
function closeBrandInfo({useHistory=true}={}){const active=$('.brand-info-page.active');if(!active)return;active.classList.remove('active');document.body.classList.remove('brand-info-open');setTimeout(()=>active.hidden=true,360);if(useHistory&&location.hash)history.back()}
function syncBrandInfoFromLocation(){const id=location.hash==='#about-jiedu'?'#aboutJiedu':location.hash==='#use-jiedu'?'#jieduGuide':'';$$('.brand-info-page').forEach(page=>{const show=id&&`#${page.id}`===id;page.hidden=!show;page.classList.toggle('active',!!show)});document.body.classList.toggle('brand-info-open',!!id)}
function initBrandSequence(){const sequence=$('#brandSequence');if(!sequence)return;const seen=sessionStorage.getItem(BRAND_SEQUENCE_KEY)==='1';sequence.classList.toggle('sequence-returning',seen);if(seen)$('#sequenceStatus').textContent='跨域边界保持在线';sequence.addEventListener('click',e=>{if(!e.target.closest('.sequence-links'))finishBrandSequence()});$('#openAboutJiedu')?.addEventListener('click',e=>{e.preventDefault();e.stopPropagation();showBrandInfo('#aboutJiedu')});$('#openJieduGuide')?.addEventListener('click',e=>{e.preventDefault();e.stopPropagation();showBrandInfo('#jieduGuide')});$$('[data-close-brand-info]').forEach(button=>button.addEventListener('click',()=>closeBrandInfo()));window.addEventListener('popstate',()=>syncBrandInfoFromLocation());document.addEventListener('keydown',e=>{if(e.key==='Escape'&&document.body.classList.contains('brand-info-open')){e.preventDefault();closeBrandInfo();return}if(e.key==='Enter'&&!sequence.classList.contains('done')&&!document.body.classList.contains('brand-info-open')&&!/INPUT|TEXTAREA|BUTTON|SELECT/.test(e.target.tagName)){e.preventDefault();finishBrandSequence()}});syncBrandInfoFromLocation()}
$('#enterJiedu')?.addEventListener('click',finishBrandSequence);
initBrandSequence();
if(localStorage.getItem(BRAND_SEQUENCE_KEY)==='1'||sessionStorage.getItem(BRAND_SEQUENCE_KEY)==='1')$('#brandSequence')?.classList.add('done');
const FIRST_RUN_KEY='jiedu.firstRunGuide.completed.v1.';
function firstRunSourceSummary(status,clientStatus){
  const sources=status?.sources||[],codex=sources.find(x=>x.id==='codex'),hermes=sources.find(x=>x.id==='hermes');
  const clients=clientStatus?.clients||[],codexClient=clients.find(x=>x.id==='codex'),hermesClient=clients.find(x=>x.id==='hermes');
  const codexFound=codexClient?.installed===true||(codexClient?.installed==null&&codex?.detected),hermesFound=hermesClient?.installed===true||(hermesClient?.installed==null&&hermes?.detected);
  const found=[codexFound?'ChatGPT 工作（Codex）':null,hermesFound?'Hermes':null].filter(Boolean);
  const label=found.length===2?'两种客户端均已发现，请分别配置':found.length===1?`仅发现 ${found[0]}，只配置该客户端`:'未发现 Codex 或 Hermes；先说明安装或来源状态，不创建假连接';
  const configured=[[codex,codexClient,codexFound,'Codex'],[hermes,hermesClient,hermesFound,'Hermes']].filter(row=>row[2]).map(([source,client,,name])=>`${name}：${client?client.configured?'已配置，还要实际读一次':'还没配置连接':'连接设置待确认'}；后台归档${source?source.configured?'已开启':'未开启':'状态待核验'}`).join('；');
  return status||clientStatus?`${label}${configured?'。'+configured:''}`:'暂时读不到 AI 的状态，请让 AI 在本机检查安装和设置';
}
function firstRunSourcePaths(status){
  const paths=(status?.sources||[]).filter(source=>['codex','hermes'].includes(source.id)).flatMap(source=>(source.locations||[]).filter(location=>location.detected&&location.readable).map(location=>`${source.id==='codex'?'Codex':'Hermes'} ${location.kind}：${location.path||location.root||''}`).filter(line=>!line.endsWith('：')));
  return paths.length?paths.join('；'):'当前接口未提供可分享的来源路径，请由界渡本机探测，不硬编码其他机器路径';
}
function firstRunPrompt(health,base,sources,clients){
  const workspace=base?.vault_path||health?.workspace_root||'尚未选定（请先引导我选择或连接工作区）';
  const endpoint=location.origin;
  return `请作为我的本机智能体，使用界渡产品已有的正式配置流程协助连接，并逐项报告真实结果。不要在我的电脑上改界渡源码、打补丁、重新构建或反复排障。若发现产品版本缺陷，只记录简短的无密钥错误和复现步骤，停止受影响步骤并交给开发处理。以下只包含可分享的本机位置，不包含配对密钥或知识正文。\n\n本机界渡控制台：${endpoint}\n当前工作区：${workspace}\n工作区 ID：${health?.workspace_id||'尚未建立'}\n本机来源初步检测：${firstRunSourceSummary(sources,clients)}\n本机已发现来源路径：${firstRunSourcePaths(sources)}\n界渡安装目录：${health?.program_root||health?.installation_path||'未由接口提供，请核对本机运行中进程/启动器的实际位置'}。不要根据本提示词猜测，也不要把工作区误当成安装目录。\n\n1. 自动检测本机是否安装 ChatGPT 工作（Codex）和 Hermes。只检测到 Hermes 就仅配置 Hermes；两者都存在就分别配置两者。不要把 ChatGPT 云端普通聊天当作本机 Codex 已受支持。若都未检测到，说明原因和下一步，不创建虚假的客户端。\n2. 核对界渡真实安装目录、控制台地址、工作区路径和工作区 ID。工作区未建立时，先让我在界渡选择或连接，不擅自新建或覆盖。仅通过正式流程配置实际安装的 AI 客户端，先备份原配置；不重置既有身份、配对、权限、归档游标或用户明确限制，不重复生成已有连接。需要配对秘密时通过界渡正式配对流程取得，切勿把秘密写进报告。\n3. 将已检测的客户端接入界渡 MCP，并做一次真实知识读取验证：读取已授权的本机资料或正式知识，记录成功或失败及原因。确认默认普通读取权限适用；受保护知识、删除、导出及正式知识写入须遵守原有限制。配置文件存在或复制提示词成功都不算验证成功。\n4. 检查当前工作区的检索索引状态；若缺失，仅使用界渡正式的建立索引操作并核对实际搜索结果。不要直接改动正式知识正文。\n5. 检查界渡后台自动归档：分别报告 Codex 与 Hermes 的历史补齐和新消息持续监听状态、已检查/已归档/失败缺失/排除范围。只处理本机可读且获授权的来源，保留旧资料、附件引用、已有游标及排除设置，不重新初始化或覆盖原始档案。AI 客户端 MCP 配置与界渡后台采集是两项独立工作，不把知识读取成功误报为聊天归档成功。\n6. 如果修改客户端配置需要重启 ChatGPT 工作（Codex）或 Hermes，明确告诉我需要重启哪个客户端，再在重启后复测真实 MCP 读取。最后逐项列出已完成、未完成、需要我决定的事项和证据。未经我确认，不自动修改正式知识。`;
}
async function showFirstRunGuide(health,{installedFresh=false}={}){
  const key=FIRST_RUN_KEY+(health.workspace_id||'unselected');
  if(!installedFresh)try{if(localStorage.getItem(key)==='1')return}catch{if(sessionStorage.getItem(key)==='1')return}
  const guide=$('#firstRunGuide'),prompt=$('#firstRunPrompt'),state=$('#firstRunCopyState'),enter=$('#firstRunEnter'),manual=$('#firstRunManualWrap'),check=$('#firstRunManualConfirm');
  if(!guide)return;
  $('#firstRunCopy').disabled=true;$('#firstRunSelect').disabled=true;
  enter.disabled=true;manual.hidden=true;check.checked=false;state.textContent='先复制这段话再进入。发给你的 AI 后，它会帮你完成连接。';
  $('#brandSequence')?.classList.add('done');guide.hidden=false;document.body.classList.add('first-run-open');$('.sidebar').inert=true;document.querySelector('body>main').inert=true;
  const [baseResult,sourceResult,clientResult]=await Promise.allSettled([api('/api/knowledge-base?t='+Date.now(),{ttl:0,force:true,scope:'health'}),api('/api/local-sources/status?t='+Date.now(),{ttl:0,force:true,scope:'health'}),api('/api/local-ai/status?t='+Date.now(),{ttl:0,force:true,scope:'health'})]);
  const base=baseResult.status==='fulfilled'?baseResult.value:null,sources=sourceResult.status==='fulfilled'?sourceResult.value:null,clients=clientResult.status==='fulfilled'?clientResult.value:null;
  const path=base?.vault_path||health.workspace_root||'尚未选定';
  $('#firstRunWorkspace').textContent=`本机工作区：${path}\n控制台：${location.origin}\n${firstRunSourceSummary(sources,clients)}`;
  prompt.value=firstRunPrompt(health,base,sources,clients);
  $('#firstRunCopy').disabled=false;$('#firstRunSelect').disabled=false;
  $('#firstRunCopy').onclick=async()=>{const ok=await copyText(prompt.value);if(ok){enter.disabled=false;manual.hidden=true;check.checked=false;state.textContent='已复制，发给你的 AI 就行。进入界渡后，可以在「连接 AI」里看连上没有。'}else{manual.hidden=false;state.textContent='浏览器未能复制。点击“手动选择全文”，复制后勾选确认，即可进入。'}};
  $('#firstRunSelect').onclick=()=>{prompt.focus();prompt.select();manual.hidden=false;state.textContent='全文已选中。请按 Ctrl+C 手动复制，再勾选下方确认。'};
  check.onchange=()=>{if(check.checked)enter.disabled=false;else enter.disabled=true};
  enter.onclick=async()=>{if(enter.disabled)return;enter.disabled=true;let saved=true;if(installedFresh)try{await apiPost('/api/update-notice/onboarding-complete',{})}catch{saved=false;showToast('进入界渡；首次提示状态暂时未保存，下次启动会再提醒。')}if(saved)try{localStorage.setItem(key,'1')}catch{sessionStorage.setItem(key,'1')}guide.hidden=true;document.body.classList.remove('first-run-open');$('.sidebar').inert=false;document.querySelector('body>main').inert=false;$('#brandSequence')?.classList.add('done')};
  $('#firstRunCopy').focus({preventScroll:true});
}
function initTaskShell(){const workspace=document.createElement('section');workspace.id='workspace';workspace.className='page';workspace.innerHTML=`<div class="access-hub workspace-hub"><p class="connection-gate-note">在这里新建、连接或切换知识库。导入资料请去「知识」页。</p><section class="initialization-console"><div class="memory-section-head"><div><h2>知识库状态</h2><p>先选好知识库，就能开始保存资料；搜索准备和连接 AI 可以之后再弄。</p></div></div><div id="initializationCenter"></div></section><section class="knowledge-base-console"><div class="memory-section-head"><div><h2>本地知识库</h2><p>新建一个知识库，或者直接用你已有的文件夹 / Obsidian 库。</p></div><div class="section-head-actions"><button id="auditKnowledgeBase" class="copy-button">刷新知识库</button><button id="refreshKnowledgeBase" class="copy-button">刷新状态</button></div></div><div id="knowledgeBaseStatus"></div></section></div>`;$('#overview').before(workspace);const entry=document.createElement('button');entry.dataset.page='workspace';entry.innerHTML='<i></i><span>知识库</span>';$('.sidebar nav').append(entry);const archiveHub=$('#archivesHub');if(archiveHub){const progress=document.createElement('section');progress.id='archiveProgress';progress.className='archive-progress-overview';progress.setAttribute('aria-label','自动保存进度');progress.innerHTML='<h2>自动归档进度</h2><p>正在读取各个 AI 的聊天保存进度…</p>';archiveHub.prepend(progress)}['rawSessionList','codexArchiveStatus','hermesArchiveStatus'].forEach(id=>{const section=document.getElementById(id)?.closest('.raw-session-console');if(section&&archiveHub){if(id==='rawSessionList')archiveHub.append(section);else{const fold=document.createElement('details');fold.className='archive-diagnostics';fold.innerHTML='<summary>'+ (id==='codexArchiveStatus'?'Codex 聊天自动保存':'Hermes 聊天自动保存')+'</summary>';archiveHub.append(fold);fold.append(section)}}});const knowledgeActions=$('.knowledge-object-actions');if(knowledgeActions&&!$('#openKnowledgeSearch')){const button=document.createElement('button');button.id='openKnowledgeSearch';button.className='secondary';button.type='button';button.textContent='搜索本机资料';button.onclick=()=>openKnowledgeSearch('workspace');knowledgeActions.prepend(button)}}
initTaskShell();
/* r46：旧的 Codex / Hermes 归档诊断折叠栏由故障排查页取代，直接移除，不再隐藏保留、也不再后台请求 */
document.querySelectorAll('#archivesHub > .archive-diagnostics').forEach(detail=>detail.remove());
/* r46：设置页的「服务维护与诊断」整段已从 index.html 删除 */

function initBrandParallax(){const sequence=$('#brandSequence');if(!sequence||matchMedia('(prefers-reduced-motion: reduce)').matches)return;let frame=0,targetX=0,targetY=0,currentX=0,currentY=0;const paint=()=>{frame=0;currentX+=(targetX-currentX)*.11;currentY+=(targetY-currentY)*.11;const set=(name,value)=>sequence.style.setProperty(name,`${value.toFixed(2)}px`);set('--space-x',currentX*-.45);set('--space-y',currentY*-.45);set('--private-x',currentX*.28);set('--private-y',currentY*.24);set('--agent-x',currentX*.38);set('--agent-y',currentY*.3);set('--gateway-x',currentX*.62);set('--gateway-y',currentY*.52);if(Math.abs(targetX-currentX)>.03||Math.abs(targetY-currentY)>.03)frame=requestAnimationFrame(paint)};const move=e=>{targetX=(e.clientX/innerWidth-.5)*4;targetY=(e.clientY/innerHeight-.5)*3;if(!frame)frame=requestAnimationFrame(paint)};const reset=()=>{targetX=0;targetY=0;if(!frame)frame=requestAnimationFrame(paint)};sequence.addEventListener('pointermove',move,{passive:true});sequence.addEventListener('pointerleave',reset,{passive:true})}
initBrandParallax();

const pages={
  butler:['Local Butler','管家','在本机查阅资料，继续对话并核对出处'],
  workspace:['Workspace','知识库','先选一个普通文件夹，连好后就能导入资料'],
  overview:['Local Knowledge Bridge','首页','搜索、导入和回看已保存的资料'],
  files:['Knowledge','知识','浏览资料、导入原件与查看待整理内容'],
  archives:['Conversation Archive','聊天记录','和 AI 聊过的原文都在这里'],
  search:['Knowledge Search','搜索资料','输入问题，查看出处与原文'],
  map:['Knowledge Map','知识地图','意思相近的知识会挨在一起']
  ,memory:['Organize','整理知识','交给 AI 整理，你确认后再保存']
  ,wiki:['Knowledge Wiki','知识百科','按项目和主题看知识，随时能找回原话']
  ,access:['AI Connections','连接 AI','连上你的 AI，管好它能读什么、聊天怎么保存']
  ,protection:['Settings','设置','密码保护、外观和本机设置']
  ,troubleshooting:['Troubleshooting','故障排查','聊天保存和界渡运行出问题时来这里']
  ,weight:['Context Refresh','提醒 AI 重温背景','聊久了让 AI 重新读一遍你的背景']
};
/* ---------- 设置页：外观 / 首页外部智能域 / 数据位置（卡片静态写在 index.html，这里只负责状态） ---------- */
let settingsAiWarn={t:0,msg:''},settingsBound=false;
function syncSettingsLook(){let mode='light';try{mode=localStorage.getItem('jiedu.themeMode')||'light'}catch(e){}$$('#studioLook .look-tile').forEach(b=>b.setAttribute('aria-checked',String(b.dataset.mode===mode)))}
function syncSettingsAi(warning){
  if(warning)settingsAiWarn={t:Date.now(),msg:warning};const warn=Date.now()-settingsAiWarn.t<2600?settingsAiWarn.msg:'';if(warning)setTimeout(()=>syncSettingsAi(),2700);
  const S=window.jieduAiState,card=$('#studioHomeAi');if(!S||!card)return;const {pick}=S.homePrefs(),sel=S.homeSelection(),list=S.list||[];
  const box=$('#aiPick'),on=new Set(sel.shown.map(a=>a.key));
  const html=list.map(a=>`<button type="button" class="ai-chip" data-ai-pick="${esc(a.key)}" data-state="${esc(a.state)}" aria-pressed="${on.has(a.key)}" title="${esc(a.label)} · ${esc(a.statusLabel)}"><i></i>${esc(a.label)}</button>`).join('');
  if(box.dataset.html!==html){box.innerHTML=html;box.dataset.html=html}
  box.classList.toggle('auto',!pick);$('#aiPickReset').hidden=!pick;
  const restN=sel.rest.length,tail=restN?`，其余 ${restN} 个合并为「其余 ${restN} 个」`:'';
  const note=$('#aiPickNote'),text=warn||(pick?`首页显示你选的 ${sel.shown.length} 个${tail}。`:`自动优先显示已连接和需处理的 AI，共 ${sel.shown.length} 个${tail}。点标签可指定首页显示的连接。`);
  if(note.textContent!==text)note.textContent=text;note.classList.toggle('warn',!!warn);
}
function bindSettingsCards(){
  if(settingsBound)return;settingsBound=true;
  $('#studioLook')?.addEventListener('click',event=>{const tile=event.target.closest('.look-tile');if(tile){window.jieduStudio?.setMode(tile.dataset.mode);syncSettingsLook()}});
  $('#studioHomeAi')?.addEventListener('click',event=>{const S=window.jieduAiState;if(!S)return;
    const chip=event.target.closest('[data-ai-pick]');
    if(chip){const key=chip.dataset.aiPick,{pick}=S.homePrefs();let current=pick||S.homeSelection().shown.map(a=>a.key);
      if(current.includes(key)){if(current.length<=1){chip.classList.remove('nope');void chip.offsetWidth;chip.classList.add('nope');return syncSettingsAi('至少保留 1 个；想交给系统自动挑，点「恢复默认自动排序」')}current=current.filter(x=>x!==key)}
      else current=[...current,key];
      settingsAiWarn.t=0;S.setHomePrefs({pick:S.order.filter(x=>current.includes(x))});return syncSettingsAi()}
    if(event.target.closest('#aiPickReset')){settingsAiWarn.t=0;S.setHomePrefs({pick:null});syncSettingsAi()}});
  $('#studioData')?.addEventListener('click',event=>{const b=event.target.closest('[data-go]');if(b)switchPage(b.dataset.go)});
  addEventListener('jiedu:ai-state',()=>syncSettingsAi());
}
function refreshSettingsCards(){
  bindSettingsCards();syncSettingsLook();syncSettingsAi();
  const path=$('#studioDataPath');
  if(path&&!path.dataset.req){path.dataset.req='1';fetch('/api/knowledge-base').then(r=>r.json()).then(d=>{path.textContent=d.vault_path||d.selected_workspace_path||'尚未连接知识库';path.title=path.textContent}).catch(()=>{path.textContent='暂时读不到';delete path.dataset.req})}
}
/* 顶栏吸顶：页面滚动后加一层轻阴影 */
function syncTopbarStuck(){const stuck=(document.scrollingElement||document.documentElement).scrollTop>4;$$('.topbar').forEach(t=>t.classList.toggle('is-stuck',stuck))}
addEventListener('scroll',syncTopbarStuck,{passive:true});addEventListener('resize',syncTopbarStuck);
function switchPage(name){
  if(workspaceRuntime&&!workspaceRuntime.workspace_ready&&name!=='workspace'){name='workspace';showToast('请先选好知识库，再导入资料')}
  const alreadyActive=document.querySelector('.page.active');if(alreadyActive?.id===name&&alreadyActive.dataset.navigationReady==='true'){window.closeWorkspaceNavigation?.();return}
  navigationCleanup();const navigation=++pageNavigationSequence;
  if(name!=='butler')window.leaveButler?.();
  document.body.classList.toggle('butler-open',name==='butler');
  sessionStorage.setItem('jiedu.activePage',name);
  const outgoing=document.querySelector('.page.active')?.id||activePage;pageScrollState.set(outgoing,window.scrollY);
  if(outgoing==='access'&&name!=='access')pauseClientAccessRefresh();
  if(outgoing!==name){clearPageFeedback(outgoing);abortPageRequests(outgoing)}
  document.querySelectorAll(`#${outgoing} details`).forEach((node,index)=>detailsState.set(`${outgoing}:${node.className}:${index}`,node.open));
  $$('.sidebar nav button,.page').forEach(x=>x.classList.remove('active'));
  $(`.sidebar nav button[data-page="${name==='wiki'?(outgoing==='memory'?'memory':'files'):name}"]`)?.classList.add('active');$(`#${name}`)?.classList.add('active');
  activePage=name;$(`#${name}`).dataset.navigationReady='true';window.closeWorkspaceNavigation?.();
  let pageLoad=Promise.resolve();
  [$('#eyebrow').textContent,$('#title').textContent,$('#subtitle').textContent]=pages[name];
  if(name==='workspace')pageLoad=withPageFeedback('workspace','正在读取知识库…',()=>Promise.all([loadInitializationCenter(),loadKnowledgeBase()]));
  /* 首页由 home-studio.js 在切入时自行刷新 */
  if(name==='map')loadMap();
  if(name==='butler')window.loadButler?.();
  if(name==='memory'){pageLoad=withPageFeedback('memory','正在读取整理建议…',()=>loadMemoryHubBounded());window.jieduOrganizeRules?.load?.();if($('#organizeWikiRecords')?.open){mountWikiHub('memory');loadKnowledgeWiki()}}
  if(name==='wiki'){mountWikiHub('wiki');const back=$('#backToOrganize');if(back)back.hidden=outgoing!=='memory';pageLoad=loadKnowledgeWiki()}
  if(name==='archives')pageLoad=loadArchivesHub();
  if(name==='files')pageLoad=withPageFeedback('files','正在读取知识资料…',()=>loadFiles());
  if(name==='protection'){loadProtectionStatus();if(typeof refreshSettingsCards==='function')refreshSettingsCards()}
  if(name==='troubleshooting')pageLoad=Promise.resolve(window.jieduDiag?.load()).catch(()=>{});
  if(name==='access')pageLoad=withPageFeedback('access','正在读取 AI 连接…',()=>loadProtectionStatus({quiet:true}).then(()=>loadClientAccessControl()));
  if(name==='weight')pageLoad=withPageFeedback('weight','正在读取会话刷新状态…',()=>loadWeightHub().then(patchWeightProductCopy));
  const page=$(`#${name}`),originalDetails=new Set(page.querySelectorAll('details'));let userInteracted=false,initialScroll=null;
  /* 切页后：补齐本页新出现的玻璃下拉框，并把「正在读取…」占位换成微光条（原 pages-studio.js 的全树观察） */
  window.jieduUi?.queueSkeletons?.(40);Promise.resolve(pageLoad).catch(()=>{}).finally(()=>{if(activePage!==name)return;window.jieduUi?.enhanceSelects?.(page);window.jieduUi?.syncSelects?.(page);window.jieduUi?.queueSkeletons?.(60)});
  const markInteraction=()=>{userInteracted=true};
  const recordToggle=event=>{if(!userInteracted||!originalDetails.has(event.target))return;const nodes=[...page.querySelectorAll('details')],index=nodes.indexOf(event.target);if(index>=0)detailsState.set(`${name}:${event.target.className}:${index}`,event.target.open)};
  for(const type of ['pointerdown','keydown','wheel'])document.addEventListener(type,markInteraction,{capture:true,passive:true});page.addEventListener('toggle',recordToggle,true);
  const cleanup=()=>{for(const type of ['pointerdown','keydown','wheel'])document.removeEventListener(type,markInteraction,true);page.removeEventListener('toggle',recordToggle,true)};navigationCleanup=cleanup;
  const restore=(afterLoad=false)=>{
    if(activePage!==name||navigation!==pageNavigationSequence)return;
    page.querySelectorAll('details').forEach((node,index)=>{if(afterLoad&&originalDetails.has(node))return;const key=`${name}:${node.className}:${index}`;if(detailsState.has(key))node.open=detailsState.get(key)});
    if(!afterLoad||(!userInteracted&&initialScroll!==null&&Math.abs(window.scrollY-initialScroll)<2))window.scrollTo({top:pageScrollState.get(name)||0,behavior:'instant'});
    if(!afterLoad)initialScroll=window.scrollY;if(name==='map')mapChart?.resize();
  };
  requestAnimationFrame(()=>restore());Promise.resolve(pageLoad).then(()=>{if(activePage===name&&navigation===pageNavigationSequence)requestAnimationFrame(()=>{restore(true);cleanup()})},cleanup);

}
$$('.sidebar nav button[data-page]').forEach(b=>b.addEventListener('click',()=>switchPage(b.dataset.page)));
initKnowledgeListControls();refreshSettingsCards();window.jieduAiState?.refresh?.();syncTopbarStuck();
function mountWikiHub(target){const hub=$('#wikiHub'),container=target==='memory'?$('#organizeWikiHost'):$('#wiki');if(hub&&container&&hub.parentElement!==container)container.append(hub)}
$('#organizeWikiRecords')?.addEventListener('toggle',event=>{if(event.target.open&&activePage==='memory'){mountWikiHub('memory');loadKnowledgeWiki()}else if(!event.target.open){clearTimeout(wikiRefreshTimer);mountWikiHub('wiki')}});
$('#backToOrganize')?.addEventListener('click',()=>{switchPage('memory');$('#organizeWikiRecords').open=true});
/* r1226：「知识」页顶部「资料档案 / 知识百科」视图切换（#files ⇄ #wiki，两页各放一份静态切换条） */
document.addEventListener('click',event=>{const b=event.target.closest?.('[data-knowledge-view]');if(b&&b.getAttribute('aria-pressed')!=='true')switchPage(b.dataset.knowledgeView)});
/* r46：旧故障排查「重新检查」按钮已移除 */
async function openStartingPath(kind){
  closeBrandInfo({useHistory:false});history.replaceState({},'',location.pathname);finishBrandSequence();
  if(kind==='chats'){switchPage('access');return}
  switchPage('workspace');await Promise.all([loadKnowledgeBase(),loadInitializationCenter()]);
  if(kind==='new')$('#workspaceCreateNew')?.click();else $('#workspaceChooseExisting')?.click();
}
$$('[data-start-path]').forEach(button=>button.addEventListener('click',()=>openStartingPath(button.dataset.startPath)));
$$('[data-guide-page]').forEach(button=>button.addEventListener('click',()=>{
  closeBrandInfo({useHistory:false});history.replaceState({},'',location.pathname);finishBrandSequence();
  const page=button.dataset.guidePage;
  if(page==='search')openKnowledgeSearch('formal');else if(page==='import'){switchPage('files');$('#openKnowledgeImport')?.click()}else switchPage(page);
}));
$$('[data-home-action]').forEach(button=>button.addEventListener('click',()=>{const action=button.dataset.homeAction;if(action==='workspace-search')openKnowledgeSearch('workspace');else if(action==='search')openKnowledgeSearch('formal');else if(action==='import'){switchPage('files');setTimeout(()=>$('#openKnowledgeImport')?.click(),0)}else if(action==='guide'){switchPage('butler');$('#butlerProductHelp')?.click()}else switchPage(action)}));

function protectionMessage(error,fallback='操作未完成'){
  const raw=String(error?.message||'').trim();try{const parsed=JSON.parse(raw),detail=parsed.detail||parsed.message;if(typeof detail==='string')return detail;if(detail&&typeof detail==='object')return detail.message||detail.reason||detail.status||fallback;return parsed.error==='workspace_not_initialized'?'请先选好知识库，再导入资料':fallback}catch{return raw&&raw!=='[object Object]'?raw:fallback}
}
async function protectionPost(url,body={}){
  const response=await fetch(url,{method:'POST',headers:{'content-type':'application/json','x-jiedu-csrf':protectionCsrf},body:JSON.stringify(body)});
  if(!response.ok)throw Error(await response.text());
  const data=await response.json();
  if(data?.csrf_token){protectionCsrf=data.csrf_token;protectionCsrfAt=Date.now()}
  if(/\/(unlock|enable|disable|initialize|lock|device-custody|manual-mode)/.test(url))invalidateGet();
  return data;
}
let localSessionPromise=null,localSessionRetryAt=0;
async function readProtectionSession(){
  if(localSessionPromise)return localSessionPromise;
  localSessionPromise=(async()=>{
    let data=await api('/api/protection/status?t='+Date.now(),{ttl:0,force:true,scope:'protection-session'});
    if(data.storage_enabled!==false&&data.access_mode==='device'&&!data.owner_session_active&&Date.now()>=localSessionRetryAt){
      const response=await fetch('/api/protection/device-session',{method:'POST',headers:{'content-type':'application/json','x-jiedu-csrf':data.csrf_token},body:'{}'});
      if(response.ok){data=await response.json();localSessionRetryAt=0}else{localSessionRetryAt=Date.now()+10000;data.local_session_error='本机身份核验未完成，请确认使用当前 Windows 账户直接打开界渡。'}
    }
    return data;
  })();
  try{return await localSessionPromise}finally{localSessionPromise=null}
}
function renderDeviceProtection(data){
  const boundary=data.exit_recovery?'<p>旧密文保留。退出期间产生的普通副本请按上方提示核对。</p>':'<p>资料继续加密保存，平时用这台电脑的 Windows 账户自动解锁；换电脑或换账户时，用备用钥匙打开。</p><details class="connection-technical"><summary>技术详情</summary><p>如果有程序完全控制了这个 Windows 账户，或者在界渡解锁时读取它的内存，加密挡不住。</p></details>';
  const recovery='<details class="recovery-unlock"><summary>改用备用钥匙完成迁移</summary><form id="unlockRecoveryForm" class="protection-form"><label>备用钥匙<textarea id="protectionRecoveryInput" rows="3" autocomplete="off" required></textarea></label><p id="protectionRecoveryError" role="alert"></p><button class="secondary" type="submit">恢复并托管到本机</button></form></details>';
  let body=`<div class="protection-step"><span>设备模式</span><h3>${data.owner_session_active?'当前 Windows 账户已确认':'正在确认本机身份'}</h3><p>平时看资料、管连接、确认知识都不用输密码。刷新或重启后会自动认出这台电脑。</p></div>`;
  if(data.local_session_error)body+=`<p role="alert">${esc(data.local_session_error)}</p>`;
  if(data.state==='locked')body+=`<section><h4>旧密文的一次迁移</h4><p>需要你输一次旧密码或备用钥匙，之后重启就会自动解锁。平时的管理功能已经可以用了。</p>${data.device_error?`<p role="alert">${esc(data.device_error)}</p>`:''}<form id="unlockProtectionForm" class="protection-form"><label>旧口令<input id="protectionPassphrase" type="password" autocomplete="current-password" required></label><p id="protectionFormError" role="alert"></p><button class="execute" type="submit">解密并完成设备托管</button></form>${recovery}</section>`;
  else if(data.state==='not_configured')body+='<p>尚未启用受保护存储，不影响普通知识和连接管理。</p><button id="initializeDevice" class="secondary" type="button">开启密码保护并生成备用钥匙</button>';
  else if(data.state==='unlocked')body+=`<p>受保护数据可用，共 ${data.protected_object_count??'—'} 个对象。${data.device_enrolled?'设备托管已验证。':'设备托管尚未完成。'}</p>${data.device_error?`<p role="alert">${esc(data.device_error)}</p><button id="enableDevice" class="secondary">重试设备托管</button>`:''}${protectionCancelMarkup(data)}<details><summary>可选：改为每次使用密码</summary><p>开启后，每次打开界渡都要输密码或备用钥匙，不再自动解锁。</p><form id="manualModeForm" class="protection-form"><label>设置手动锁密码<input id="manualPassphrase" type="password" minlength="12" autocomplete="new-password" required></label><label>再次输入<input id="manualConfirmation" type="password" minlength="12" autocomplete="new-password" required></label><p id="manualModeError" role="alert"></p><button class="secondary" type="submit">改为密码解锁</button></form></details>`;
  else body+='<p role="alert">受保护存储需要修复。原密文保持不变，普通管理仍可使用。</p>';
  $('#protectionSummary').textContent='平时用这台电脑的 Windows 账户自动解锁，不用每次输密码。';
  $('#protectionPanel').innerHTML=protectionShell(body+boundary);bindProtectionForms();
}
function protectionButtonBusy(button,busy,label){if(!button)return;button.disabled=busy;button.dataset.idleLabel??=button.textContent;button.textContent=busy?label:button.dataset.idleLabel}
function protectionStatusLabel(state){return ({not_configured:'未配置',locked:'已锁定',unlocked:'已解锁',error:'需要处理'})[state]||'状态未知'}
function protectionAutoLockText(seconds){if(seconds===0)return '关闭（普通模式）';if(seconds==null)return '—';if(seconds<60)return `${seconds} 秒`;return `${Math.ceil(seconds/60)} 分钟`}
function protectionShell(inner){return `<div class="protection-card">${inner}</div>`}
function bindProtectionForms(){
  $('#enableExistingProtection')?.addEventListener('click',async event=>{const button=event.currentTarget;protectionButtonBusy(button,true,'正在恢复入口…');try{protectionStatus=await protectionPost('/api/protection/enable-existing',{});renderProtection();showToast('已找回之前的加密设置，请用原来的密码或备用钥匙解锁')}catch(error){if(isRequestCancelled(error))return;showToast(protectionMessage(error,'已有加密配置未改变'));protectionButtonBusy(button,false,'')}});
  $('#enableProtectionForm')?.addEventListener('submit',async event=>{event.preventDefault();if(protectionBusy)return;const form=event.currentTarget,pass=$('#enableProtectionPassphrase').value,confirmation=$('#enableProtectionConfirmation').value,button=event.submitter;if(pass!==confirmation){$('#enableProtectionError').textContent='两次输入的密码不一样';$('#enableProtectionConfirmation').focus();return}protectionBusy=true;protectionButtonBusy(button,true,'正在启用…');$('#enableProtectionError').textContent='正在生成加密钥匙和备用钥匙，请稍候。';try{const data=await protectionPost('/api/protection/enable',{passphrase:pass,confirmation});protectionStatus=data;protectionCsrf=data.csrf_token;protectionCsrfAt=Date.now();protectionRecoveryKey=data.recovery_key||'';form.reset();renderProtection()}catch(error){if(isRequestCancelled(error))return;const message=protectionMessage(error,'启用未完成，普通使用状态没有变化');await loadProtectionStatus({quiet:true});if($('#enableProtectionError'))$('#enableProtectionError').textContent=message}finally{protectionBusy=false;protectionButtonBusy(button,false,'')}});
  $('#disableProtectionForm')?.addEventListener('submit',async event=>{event.preventDefault();if(!confirm('关闭密码保护？受保护资料将先逐份校验并恢复为普通文件，旧密文保留为恢复副本。'))return;const button=event.submitter;protectionButtonBusy(button,true,'正在核验并恢复资料…');try{const data=await protectionPost('/api/protection/disable',{current_passphrase:$('#disableCurrentPassphrase').value});protectionStatus=data;protectionCsrf=data.csrf_token;protectionCsrfAt=Date.now();protectionRecoveryKey='';renderProtection();await loadFiles();showToast(`密码保护已关闭；${data.exit?.exported||0} 份资料已恢复为普通文件`)}catch(error){if(isRequestCancelled(error))return;$('#disableProtectionError').textContent=protectionMessage(error,'关闭未完成；原密文保持可恢复');protectionButtonBusy(button,false,'')}});
  $('#initializeDevice')?.addEventListener('click',async()=>{try{const data=await protectionPost('/api/protection/device-initialize',{});protectionStatus=data;protectionCsrf=data.csrf_token;protectionCsrfAt=Date.now();protectionRecoveryKey=data.recovery_key||'';renderProtection()}catch(error){if(isRequestCancelled(error))return;showToast(protectionMessage(error,'设备加密未启用'))}});
  $('#enableDevice')?.addEventListener('click',async()=>{try{await protectionPost('/api/protection/device-custody',{});localSessionRetryAt=0;await loadProtectionStatus();showToast('已恢复设备模式')}catch(error){if(isRequestCancelled(error))return;showToast(protectionMessage(error,'设备托管未完成'))}});
  $('#manualModeForm')?.addEventListener('submit',async event=>{event.preventDefault();protectionBusy=true;try{await protectionPost('/api/protection/manual-mode',{passphrase:$('#manualPassphrase').value,confirmation:$('#manualConfirmation').value});event.target.reset();protectionBusy=false;await loadProtectionStatus();showToast('额外手动锁已启用')}catch(error){if(isRequestCancelled(error))return;$('#manualModeError').textContent=protectionMessage(error,'设置未完成')}finally{protectionBusy=false}});

  $('#initializeProtectionForm')?.addEventListener('submit',async event=>{event.preventDefault();if(protectionBusy)return;const form=event.currentTarget,pass=$('#protectionNewPassphrase').value,confirmation=$('#protectionNewPassphraseConfirm').value,button=event.submitter;if(pass!==confirmation){$('#protectionFormError').textContent='两次输入的密码不一样';$('#protectionNewPassphraseConfirm').focus();return}protectionBusy=true;protectionButtonBusy(button,true,'正在开启密码保护…');$('#protectionFormError').textContent='正在生成加密钥匙和备用钥匙，请稍候。';try{const data=await protectionPost('/api/protection/initialize',{passphrase:pass,confirmation});protectionStatus=data;protectionCsrf=data.csrf_token;protectionCsrfAt=Date.now();protectionRecoveryKey=data.recovery_key||'';form.reset();renderProtection()}catch(error){if(isRequestCancelled(error))return;const message=protectionMessage(error,'初始化未完成，原有数据没有变化');await loadProtectionStatus({quiet:true});if($('#protectionFormError'))$('#protectionFormError').textContent=message}finally{protectionBusy=false;protectionButtonBusy(button,false,'')}});
  $('#unlockProtectionForm')?.addEventListener('submit',async event=>{event.preventDefault();if(protectionBusy)return;const form=event.currentTarget,button=event.submitter;protectionBusy=true;protectionButtonBusy(button,true,'正在解锁…');$('#protectionFormError').textContent='正在验证，请稍候。';try{const data=await protectionPost('/api/protection/unlock/password',{passphrase:$('#protectionPassphrase').value});protectionStatus=data;protectionCsrf=data.csrf_token;protectionCsrfAt=Date.now();form.reset();renderProtection();if(ownerReturnToAccess){ownerReturnToAccess=false;switchPage('access');setTimeout(()=>{const details=$('.pending-confirmations');if(details)details.open=true;const target=details?.querySelector('[data-approve-request]')||details;if(target){target.scrollIntoView({block:'center'});target.focus?.({preventScroll:true})}},120)}}catch(error){if(isRequestCancelled(error))return;const message=protectionMessage(error,'无法解锁，请稍后重试');await loadProtectionStatus({quiet:true});if($('#protectionFormError'))$('#protectionFormError').textContent=message}finally{protectionBusy=false;protectionButtonBusy(button,false,'')}});
  $('#unlockRecoveryForm')?.addEventListener('submit',async event=>{event.preventDefault();if(protectionBusy)return;const form=event.currentTarget,button=event.submitter;protectionBusy=true;protectionButtonBusy(button,true,'正在用备用钥匙解锁…');$('#protectionRecoveryError').textContent='正在验证，请稍候。';try{const data=await protectionPost('/api/protection/unlock/recovery',{recovery_key:$('#protectionRecoveryInput').value.trim()});protectionStatus=data;protectionCsrf=data.csrf_token;protectionCsrfAt=Date.now();form.reset();renderProtection()}catch(error){if(isRequestCancelled(error))return;const message=protectionMessage(error,'无法解锁，请稍后重试');await loadProtectionStatus({quiet:true});if($('#protectionRecoveryError'))$('#protectionRecoveryError').textContent=message}finally{protectionBusy=false;protectionButtonBusy(button,false,'')}});
  $('#copyRecoveryKey')?.addEventListener('click',()=>copyText(protectionRecoveryKey));
  $('#saveRecoveryKey')?.addEventListener('click',()=>{const blob=new Blob([`界渡备用钥匙\n\n${protectionRecoveryKey}\n\n请把它存在电脑以外的安全地方。密码和这把备用钥匙都丢了的话，受保护的资料就找不回来了。\n`],{type:'text/plain;charset=utf-8'}),url=URL.createObjectURL(blob),link=document.createElement('a');link.href=url;link.download='界渡-备用钥匙.txt';link.click();setTimeout(()=>URL.revokeObjectURL(url),1000);showToast('恢复文件已下载，请移到安全位置')});
  $('#finishRecovery')?.addEventListener('click',async event=>{const button=event.currentTarget;protectionButtonBusy(button,true,'正在确认…');try{protectionStatus=await protectionPost('/api/protection/recovery-acknowledgement',{});protectionRecoveryKey='';renderProtection();showToast('已确认备用钥匙存好了')}catch(error){if(isRequestCancelled(error))return;showToast(protectionMessage(error,'确认未完成'));protectionButtonBusy(button,false,'')}});
  $('#confirmPreviousRecovery')?.addEventListener('click',async event=>{const button=event.currentTarget;protectionButtonBusy(button,true,'正在记录…');try{protectionStatus=await protectionPost('/api/protection/recovery-acknowledgement',{});renderProtection();showToast('已记下：备用钥匙已存好')}catch(error){if(isRequestCancelled(error))return;showToast(protectionMessage(error,'确认未完成'));protectionButtonBusy(button,false,'')}});
  $('#lockProtection')?.addEventListener('click',async event=>{protectionButtonBusy(event.currentTarget,true,'正在锁定…');try{await protectionPost('/api/protection/lock',{});protectionRecoveryKey='';await loadProtectionStatus({quiet:true});showToast('已上锁')}catch(error){if(isRequestCancelled(error))return;showToast(protectionMessage(error,'锁定未完成'));protectionButtonBusy(event.currentTarget,false,'')}});
  $('#changeProtectionPassphrase')?.addEventListener('submit',async event=>{event.preventDefault();const newPass=$('#changedPassphrase').value,confirmation=$('#changedPassphraseConfirm').value;if(newPass!==confirmation){$('#changePassphraseError').textContent='两次输入的新密码不一样';return}const button=event.submitter;protectionButtonBusy(button,true,'正在修改…');try{await protectionPost('/api/protection/change-passphrase',{current_passphrase:$('#currentPassphrase').value,new_passphrase:newPass,confirmation});event.currentTarget.reset();$('#changePassphraseError').textContent='密码改好了，受保护的资料不用重新加密。';showToast('密码已修改')}catch(error){if(isRequestCancelled(error))return;$('#changePassphraseError').textContent=protectionMessage(error,'密码没改成功')}finally{protectionButtonBusy(button,false,'')}});
  $('#protectionAutoLock')?.addEventListener('change',async event=>{event.target.disabled=true;try{protectionStatus=await protectionPost('/api/protection/auto-lock',{seconds:Number(event.target.value)});renderProtection();showToast('自动锁定时间已更新')}catch(error){if(isRequestCancelled(error))return;showToast(protectionMessage(error,'自动锁定设置未保存'));event.target.disabled=false}});
}
function renderProtection(){
  if(protectionStatus){let notice=$('#protectionExitRecovery');if(!notice){notice=document.createElement('section');notice.id='protectionExitRecovery';notice.className='protection-warning';notice.setAttribute('role','alert');$('#protectionPanel').before(notice)}const recovery=protectionStatus.exit_recovery;notice.hidden=!recovery;notice.innerHTML=recovery?`<h3>退出保护需要处理</h3><p>${esc(recovery.message)}</p><details><summary>恢复记录位置</summary><code>${esc(recovery.journal)}</code></details>`:'';}
  const data=protectionStatus;if(!data)return;const state=data.state,stateNode=$('#protectionState'),panel=$('#protectionPanel');stateNode.textContent=data.access_mode==='device'?(state==='locked'?'旧密钥待迁移':state==='unlocked'?'设备保护可用':'设备模式'):protectionStatusLabel(state);stateNode.className=`protection-state state-${state}`;panel.setAttribute('aria-busy','false');
  $('#protectionSummary').textContent=state==='not_configured'?'受保护存储尚未启用。公开文件仍可被同权限程序直接读取。':state==='locked'?'密码保护已上锁，受保护的资料暂时打不开。':state==='unlocked'?'密码保护在界渡这次运行期间有效；已有的公开资料还没加密。':'密码保护的设置出了问题，为安全起见，受保护的操作先全部关闭了。';
  if(data.storage_enabled===false){
    $('#protectionHeading').textContent='本机设置';$('.protection-kicker').textContent='本机运行';
    stateNode.textContent='普通模式';stateNode.className='protection-state state-unlocked';
    $('#protectionSummary').textContent='默认无需密码；需要时可自行设置，取消后还能重新设置新密码。';
    panel.innerHTML=protectionShell('<div class="protection-step"><span>当前模式</span><h3>打开即可使用</h3><p>看知识、管连接、保存和整理聊天都不用密码。已有的知识文件不会被移动或删除。</p></div><details class="advanced-protection"><summary>需要时设置密码保护</summary><p>设置的是一份新密码，不要求记住以前的密码。只保护以后明确放入保护区的内容；取消后恢复普通模式。</p><form id="enableProtectionForm" class="protection-form"><label>新密码<input id="enableProtectionPassphrase" type="password" minlength="12" maxlength="1024" autocomplete="new-password" required><small>至少 12 个字符。</small></label><label>再次输入<input id="enableProtectionConfirmation" type="password" minlength="12" maxlength="1024" autocomplete="new-password" required></label><p id="enableProtectionError" class="form-feedback" role="alert"></p><button class="execute" type="submit">设置新密码</button></form></details>');
    $('#protectionSummary').textContent='普通模式已开启，打开即可使用。需要时可以在下方设置密码。';
    $('.protection-truth').hidden=true;bindProtectionForms();return;
  }
  if(protectionRecoveryKey){panel.innerHTML=protectionShell(`<div class="protection-step"><span>仅显示一次</span><h3>保存备用钥匙</h3><p>先把备用钥匙复制或下载到安全的地方，再点下面的按钮确认。界渡只记下你确认的时间，不会保存备用钥匙本身。</p></div><code class="recovery-key" id="recoveryKeyValue">${esc(protectionRecoveryKey)}</code><div class="protection-actions"><button id="copyRecoveryKey" class="secondary" type="button">复制备用钥匙</button><button id="saveRecoveryKey" class="secondary" type="button">下载恢复文件</button></div><button id="finishRecovery" class="execute recovery-finish" type="button">我已安全保存，继续</button>`);bindProtectionForms();return}
  if(data.access_mode==='device'){renderDeviceProtection(data);return}
  if(state==='not_configured'){panel.innerHTML=protectionShell(`<div class="protection-step"><span>第 1 步</span><h3>启用受保护存储</h3><p>界渡会给你的知识库生成一把加密钥匙，再用你的密码和一把「备用钥匙」分别锁好。已有的文件不会被移动或加密。</p></div><form id="initializeProtectionForm" class="protection-form"><label>设置密码<input id="protectionNewPassphrase" type="password" minlength="12" maxlength="1024" autocomplete="new-password" required><small>至少 12 个字符。界渡不会保存你的密码。</small></label><label>再输一次密码<input id="protectionNewPassphraseConfirm" type="password" minlength="12" maxlength="1024" autocomplete="new-password" required></label><p class="protection-warning">密码忘了、备用钥匙也丢了的话，受保护的资料就找不回来了。</p><p id="protectionFormError" class="form-feedback" role="alert"></p><button class="execute" type="submit">启用受保护存储</button></form>`)}
  else if(state==='locked'){const ack=data.recovery_acknowledgement_status==='not_recorded'?'<p class="recovery-record-note">没找到你之前确认保存备用钥匙的记录（备用钥匙本身不一定丢了）。</p>':'';panel.innerHTML=protectionShell(`<div class="protection-step locked-summary"><span>已配置 · 当前锁定</span><h3>输入密码解锁</h3><p>受保护的资料暂时打不开。解锁后，在界渡这次运行期间都能用；退出、重启或手动上锁后需要重新解锁。</p></div>${ack}<form id="unlockProtectionForm" class="protection-form"><label>密码<input id="protectionPassphrase" type="password" maxlength="1024" autocomplete="current-password" required autofocus></label><p id="protectionFormError" class="form-feedback" role="alert"></p><button class="execute" type="submit">解锁</button></form><details class="recovery-unlock"><summary>改用备用钥匙</summary><form id="unlockRecoveryForm" class="protection-form"><label>备用钥匙<textarea id="protectionRecoveryInput" rows="3" maxlength="2048" autocomplete="off" spellcheck="false" required></textarea></label><p id="protectionRecoveryError" class="form-feedback" role="alert"></p><button class="secondary" type="submit">用备用钥匙解锁</button></form></details>`)}
  else if(state==='unlocked'){const options=[0,900,1800,3600],current=Number(data.auto_lock_seconds),values=options.includes(current)?options:[current,...options],owner=data.owner_session_active,ack=data.recovery_acknowledgement_status==='not_recorded'&&owner?'<section class="recovery-record-note"><b>确认备用钥匙已存好</b><p>没找到之前的确认记录（备用钥匙本身不一定丢了）。</p><button id="confirmPreviousRecovery" class="secondary" type="button">我确认备用钥匙已经存好了</button></section>':'';panel.innerHTML=protectionShell(`<div class="protection-unlocked-head"><div><span>密码保护已开启</span><h3>当前可用</h3><p>重新启动界渡后需要输入你设置的密码；受保护对象 <b>${data.protected_object_count??'读取中'}</b> 个，普通知识仍按原位置使用。</p></div>${data.browser_session_active?'<button id="lockProtection" class="danger-button" type="button">立即锁定</button>':''}</div>${protectionCancelMarkup(data)}${ack}${owner?`<details class="advanced-protection"><summary>高级安全选项</summary><div class="protection-session-grid"><label>闲置自动锁定<select id="protectionAutoLock">${[...new Set(values)].sort((a,b)=>a-b).map(value=>`<option value="${value}" ${value===current?'selected':''}>${protectionAutoLockText(value)}</option>`).join('')}</select></label></div></details><details class="change-passphrase"><summary>修改密码</summary><form id="changeProtectionPassphrase" class="protection-form"><label>当前密码<input id="currentPassphrase" type="password" maxlength="1024" autocomplete="current-password" required></label><label>新密码<input id="changedPassphrase" type="password" minlength="12" maxlength="1024" autocomplete="new-password" required></label><label>再次输入<input id="changedPassphraseConfirm" type="password" minlength="12" maxlength="1024" autocomplete="new-password" required></label><p id="changePassphraseError" class="form-feedback" role="alert"></p><button class="secondary" type="submit">修改密码</button></form></details>`:''}`);window.jieduUi?.enhanceSelects?.(panel);}
  else panel.innerHTML=protectionShell(`<div class="protection-step"><span>失败关闭</span><h3>密码保护暂时不可用</h3><p>受保护的资料没有被解密，已有的公开文件也没动。请先别删知识库，看看读取记录再处理。</p></div>`);
  panel.insertAdjacentHTML('beforeend','<p class="protection-lifecycle-note">关掉这个页面，界渡仍在后台运行，也不会自动上锁。想马上锁住，就点「立即上锁」；退出或重启界渡也会上锁。</p>');
  bindProtectionForms();
}
function resetExpiredView(){const labels={reader:'从左侧选择资料查看正文。',fileList:'正在重新读取资料…',results:'输入关键词搜索资料。',rawSessionDetail:'选择一段对话查看档案。',knowledgeObjectDialogBody:'请重新打开资料。'};for(const [id,label] of Object.entries(labels)){const node=$('#'+id);if(node?.textContent==='访问会话已结束，请重新确认身份')node.textContent=label}}
function clearProtectedView(){knowledgeReadSequence++;invalidateGet();copyRegistry.clear();archiveListCache.clear();archiveSourcesMemo=null;knowledgeObjectState=null;knowledgeObjectPreview=null;knowledgeObjectJob=null;memoryDocs=null;memoryCandidates=[];rawSessionView=null;for(const page of [...pageControllers.keys()])if(!['protection-session','health'].includes(page))abortPageRequests(page);for(const id of ['reader','fileList','results','rawSessionDetail','knowledgeObjectDialogBody']){const node=$('#'+id);if(node)node.textContent='访问会话已结束，请重新确认身份';}$('#knowledgeObjectDialog')?.close();}
/* B2：保护状态 20 秒核对一次就够；窗口回到前台、或 apiPost 发现令牌过期时会立即刷新 */
setInterval(()=>{if(!document.hidden&&!protectionBusy)loadProtectionStatus({quiet:true})},20000);
document.addEventListener('visibilitychange',()=>{if(!document.hidden&&!protectionBusy)loadProtectionStatus({quiet:true})});
async function loadProtectionStatus({quiet=false}={}){if(quiet&&protectionBusy)return;if(!quiet){$('#protectionPanel').setAttribute('aria-busy','true')}try{const previous=protectionStatus,data=await readProtectionSession();if(quiet&&protectionBusy)return;protectionStatus=data;protectionCsrf=data.csrf_token||'';protectionCsrfAt=Date.now();if(previous&&!previous.browser_session_active&&data.browser_session_active)resetExpiredView();if(activePage==='access'&&previous?.owner_session_active!==data.owner_session_active)renderClientAccess();if(previous?.browser_session_active&&!data.browser_session_active)clearProtectedView();if(quiet&&protectionRecoveryKey){return}if(quiet&&previous?.storage_enabled===data.storage_enabled&&previous?.access_mode===data.access_mode&&previous?.device_enrolled===data.device_enrolled&&previous?.state===data.state&&previous?.owner_session_active===data.owner_session_active&&previous?.auto_lock_seconds===data.auto_lock_seconds&&previous?.recovery_acknowledgement_status===data.recovery_acknowledgement_status&&previous?.device_error===data.device_error&&JSON.stringify(previous?.exit_recovery)===JSON.stringify(data.exit_recovery)){const remaining=$('#autoLockRemaining');if(remaining)remaining.textContent=protectionAutoLockText(data.auto_lock_remaining_seconds);return}renderProtection()}catch(error){if(isRequestCancelled(error))return;if(isRequestCancelled(error))return;if(isIdentityError(error)&&protectionStatus?.browser_session_active){clearProtectedView();protectionStatus={...protectionStatus,browser_session_active:false,owner_session_active:false};}if(!quiet){$('#protectionState').textContent='无法读取';$('#protectionPanel').innerHTML=protectionShell(`<div class="protection-step"><h3>暂时无法读取保护状态</h3><p>${esc(protectionMessage(error,'请稍后重试'))}</p><button id="retryProtection" class="secondary">重新读取</button></div>`);$('#retryProtection').onclick=()=>loadProtectionStatus()}}}
window.addEventListener('beforeunload',event=>{if(protectionRecoveryKey){event.preventDefault();event.returnValue='备用钥匙只显示这一次，请确认已经存好。'}});

function openProfile(){const d=$('#profileDialog');$('#username').value=prefs.username||'';d.showModal();requestAnimationFrame(()=>{$('#username').focus();$('#username').select()})}
$('#editProfile').addEventListener('click',openProfile);$('#editProfileIcon').addEventListener('click',openProfile);
$('#profileForm').addEventListener('submit',e=>{e.preventDefault();if(e.submitter?.value==='cancel')return $('#profileDialog').close();const value=$('#username').value.trim()||defaultPrefs.username;prefs={...prefs,username:value};savePrefs();applyPrefs();$('#profileDialog').close();showToast('身份名称已保存')});
$('#username').addEventListener('keydown',e=>{if(e.key==='Escape')$('#profileDialog').close()});

/* r46：旧首页看板（数字动画 / 图层条 / 遥测闪光 / renderOverview）已由 home-studio.js 取代，整段删除；
   保留 loadOverview 作为兼容入口（工作区操作后仍会调用），只让新首页立即刷新一次。 */
function loadOverview(opts){return Promise.resolve(window.jieduStudio?.refresh?.(opts))}
function formatTime(v){if(v==null||String(v).trim()==='')return '时间未记录';const date=new Date(v);if(!Number.isFinite(date.getTime()))return String(v);const p=n=>String(n).padStart(2,'0');return `${date.getFullYear()}年${date.getMonth()+1}月${date.getDate()}日 ${p(date.getHours())}:${p(date.getMinutes())}`}
function syncSelectTitle(select){const option=select?.selectedOptions?.[0];if(select&&option)select.title=option.textContent.trim()}
document.addEventListener('mouseover',e=>{if(e.target.matches?.('select'))syncSelectTitle(e.target)});
document.addEventListener('focusin',e=>{if(e.target.matches?.('select'))syncSelectTitle(e.target)});
document.addEventListener('change',e=>{if(e.target.matches?.('select'))syncSelectTitle(e.target)});
function compactWeightDetails(){const root=$('#weightSession'),facts=root?.querySelector('.weight-session-facts'),details=root?.querySelector('.session-technical');if(!facts||!details||details.querySelector('.weight-technical-facts'))return;const technical=[...facts.children].slice(3);if(!technical.length)return;const box=document.createElement('div');box.className='weight-technical-facts';technical.forEach(x=>box.append(x));details.prepend(box)}
const weightRoot=$('#weightSession');if(weightRoot)new MutationObserver(()=>queueMicrotask(compactWeightDetails)).observe(weightRoot,{childList:true,subtree:true});

function knowledgePolicyLabel(value){return ({open:'普通文件',protected:'受保护',pending:'仅登记，未保存'})[value]||value}
function renderKnowledgeObjectMetrics(data){let notice=$('#knowledgeExitRecovery');if(!notice){notice=document.createElement('section');notice.id='knowledgeExitRecovery';notice.className='protection-warning';notice.setAttribute('role','alert');$('#knowledgeObjectMetrics').before(notice)}notice.hidden=!data.exit_recovery;notice.textContent=data.exit_recovery?.message||'';const counts=data.counts||{},off=data.storage_enabled===false,protectedValue=counts.protected==null?'已锁定':String(counts.protected);$('.knowledge-object-hub').dataset.protectionOff=String(off);$('[data-object-filter=open]').textContent=off?'资料':'公开';$('[data-object-filter=pending]').textContent='待保存';$('#knowledgeObjectMetrics').innerHTML=`<div><span>资料</span><strong>${counts.open??0}</strong><small>本机普通文件</small></div>${off?'':`<div class="protected"><span>受保护</span><strong>${esc(protectedValue)}</strong><small>${data.protected_metadata_visible?'已解锁':'名称与路径未显示'}</small></div>`}<div class="pending"><span>待保存</span><strong>${counts.pending??0}</strong><small>仅登记来源，原件尚未保存</small></div>`}
/* ---------- 知识列表：目录折叠 / 文件名筛选 / 空阅读区（原 pages-studio.js 的 DOM 观察补丁，改为渲染时直接输出） ---------- */
const knowledgeFolded=new Set();let knowledgeNameQuery='';
function knowledgeParentHtml(path){const rest=String(path||'').replace(/\\/g,'/').split('/').slice(0,-1).slice(1).join(' / ');return `<small class="file-parent"${rest?'':' hidden'}>${esc(rest)}</small>`}
function applyKnowledgeNameFilter(){
  const list=$('#fileList');if(!list)return;const q=knowledgeNameQuery.toLowerCase();let shown=0;
  list.querySelectorAll('.file-group').forEach(g=>{let n=0;g.querySelectorAll('.knowledge-object-row').forEach(row=>{const hit=!q||row.textContent.toLowerCase().includes(q);row.hidden=!hit;if(hit)n++});g.hidden=Boolean(q&&!n);g.classList.toggle('collapsed',q?false:knowledgeFolded.has(g.querySelector('[data-fold]')?.dataset.fold||''));shown+=n});
  let none=list.querySelector('.kfilter-none');
  if(q&&!shown){if(!none){none=document.createElement('div');none.className='kfilter-none';list.append(none)}none.innerHTML=`<span>没有叫「${esc(knowledgeNameQuery)}」的资料</span><button type="button" class="copy-button" data-full-search>在全文里搜</button>`}
  else none?.remove();
}
function knowledgeFolderTiles(){return $$('#fileList .file-group-title').map(t=>{const raw=t.querySelector('b')?.textContent.trim()||'',n=t.querySelector('span')?.textContent.trim()||'';const m=raw.match(/^(\d+)_(.*)$/);return {raw,no:m?m[1]:'',name:m?m[2]:raw,n,el:t}})}
/* 阅读区空状态：带上「按目录浏览」入口；只在阅读区还空着时重画 */
function paintKnowledgeReaderEmpty(){
  const box=$('#reader>.empty');if(!box)return;const tiles=knowledgeFolderTiles(),sig=tiles.map(t=>t.raw+t.n).join('|');if(box.dataset.folders===sig)return;box.dataset.folders=sig;box.classList.add('studio-empty');
  box.innerHTML=`<div class="se-orb"><i class="se-ico se-book"></i></div><span>选一份资料开始阅读</span><p>正文、来源和保存状态会显示在这里</p>`+(tiles.length?`<div class="se-label">按目录浏览</div><div class="se-folders">${tiles.slice(0,8).map((t,i)=>`<button type="button" class="se-folder" data-i="${i}"><small>${esc(t.no)}</small><b>${esc(t.name)}</b><em>${esc(t.n)} 份</em></button>`).join('')}</div>`:'')+`<div class="se-actions"><button type="button" class="secondary" data-act="search">搜索本机资料</button><button type="button" class="primary" data-act="import">导入资料</button></div>`;
}
/* 聊天记录右侧空状态：没有任何会话时引导去连接 AI，否则提示在左边选一场 */
function paintArchiveDetailEmpty(){
  const box=$('#rawSessionDetail>.empty');if(!box)return;const sig=/没有找到会话/.test($('#archives')?.textContent||'')?'none':'some';if(box.dataset.archiveEmpty===sig)return;box.dataset.archiveEmpty=sig;box.classList.add('studio-empty');
  box.innerHTML=`<div class="se-orb"><i class="se-ico se-chat"></i></div>`+(sig==='none'?`<span>还没有保存的聊天</span><p>连上 AI 后，聊过的内容会自动保存到这里</p>`:`<span>选一场对话看看原文</span><p>在左边点一场对话，聊天原文和能取到的附件会显示在这里</p>`)+`<div class="se-actions"><button type="button" class="secondary" data-act="sources">管理来源</button><button type="button" class="primary" data-act="access">去连接 AI</button></div>`;
}
function initKnowledgeListControls(){
  const list=$('#fileList'),input=$('#knowledgeNameFilter');
  list?.addEventListener('click',event=>{const head=event.target.closest('[data-fold]');if(head){const g=head.closest('.file-group');g.classList.toggle('collapsed');g.classList.contains('collapsed')?knowledgeFolded.add(head.dataset.fold):knowledgeFolded.delete(head.dataset.fold);return}
    if(event.target.closest('[data-full-search]')){openKnowledgeSearch('workspace');setTimeout(()=>{const box=$('#sharedQueryInput');if(box){box.value=knowledgeNameQuery;box.dispatchEvent(new Event('input',{bubbles:true}))}},80)}});
  list?.addEventListener('keydown',event=>{const head=event.target.closest?.('[data-fold]');if(head&&(event.key==='Enter'||event.key===' ')){event.preventDefault();head.click()}});
  let timer=0;input?.addEventListener('input',()=>{clearTimeout(timer);timer=setTimeout(()=>{knowledgeNameQuery=input.value.trim();applyKnowledgeNameFilter()},120)});
  document.addEventListener('click',event=>{const folder=event.target.closest('.se-folder');if(folder){const tile=knowledgeFolderTiles()[Number(folder.dataset.i)];if(tile){const g=tile.el.closest('.file-group');if(g?.classList.contains('collapsed'))tile.el.click();tile.el.scrollIntoView({behavior:'smooth',block:'start'});tile.el.classList.remove('se-flash');void tile.el.offsetWidth;tile.el.classList.add('se-flash')}return}
    const act=event.target.closest('.studio-empty [data-act]')?.dataset.act;if(!act)return;
    if(act==='search')$('#openKnowledgeSearch')?.click();else if(act==='import')$('#openKnowledgeImport')?.click();else if(act==='sources')$('#openArchiveSources')?.click();else if(act==='access')switchPage('access')});
}
/* ---------- 知识阅读器：Markdown 排版 / 原文切换（只读展示，全部转义） ---------- */
function readerInlineMarkdown(t){
  return esc(t).replace(/`([^`]+)`/g,'<code>$1</code>').replace(/\*\*([^*]+)\*\*/g,'<strong>$1</strong>').replace(/(^|[^*])\*([^*\s][^*]*)\*/g,'$1<em>$2</em>')
    .replace(/\[\[([^\]|]+)(?:\|([^\]]+))?\]\]/g,(_,a,b)=>`<span class="md-ref" title="${a}">${b||a}</span>`).replace(/\[([^\]]+)\]\(([^)]+)\)/g,'<span class="md-ref" title="$2">$1</span>');
}
function renderReaderMarkdown(src){
  const lines=String(src||'').replace(/\r\n?/g,'\n').split('\n'),out=[];let i=0,para=[],list=null;
  const inline=readerInlineMarkdown;
  const flushPara=()=>{if(para.length){out.push(`<p>${inline(para.join(' '))}</p>`);para=[]}};
  const flushList=()=>{if(list){out.push(`<${list.tag}>${list.items.map(x=>`<li>${inline(x)}</li>`).join('')}</${list.tag}>`);list=null}};
  const flush=()=>{flushPara();flushList()};
  if(lines[0]?.trim()==='---'){const end=lines.indexOf('---',1);if(end>0){out.push(`<div class="md-front">${lines.slice(1,end).map(l=>`<span>${esc(l)}</span>`).join('')}</div>`);i=end+1}}
  for(;i<lines.length;i++){
    const l=lines[i],t=l.trim();
    if(/^```/.test(t)){flush();const buf=[];i++;while(i<lines.length&&!/^```/.test(lines[i].trim()))buf.push(lines[i++]);out.push(`<pre class="md-code">${esc(buf.join('\n'))}</pre>`);continue}
    if(!t){flush();continue}
    let m;
    if((m=t.match(/^(#{1,6})\s+(.*)$/))){flush();const n=Math.min(m[1].length,4);out.push(`<h${n}>${inline(m[2])}</h${n}>`);continue}
    if(/^(-{3,}|\*{3,}|_{3,})$/.test(t)){flush();out.push('<hr>');continue}
    if(/^\|.*\|$/.test(t)){flush();const rows=[];while(i<lines.length&&/^\|.*\|$/.test(lines[i].trim()))rows.push(lines[i++].trim());i--;
      const cells=r=>r.slice(1,-1).split('|').map(c=>c.trim());const body=rows.filter(r=>!/^\|[\s:|-]+\|$/.test(r));
      out.push(`<div class="md-table"><table>${body.map((r,k)=>`<tr>${cells(r).map(c=>k===0&&rows[1]&&/^\|[\s:|-]+\|$/.test(rows[1])?`<th>${inline(c)}</th>`:`<td>${inline(c)}</td>`).join('')}</tr>`).join('')}</table></div>`);continue}
    if((m=t.match(/^>\s?(.*)$/))){flush();const buf=[m[1]];while(i+1<lines.length&&/^>\s?/.test(lines[i+1].trim()))buf.push(lines[++i].trim().replace(/^>\s?/,''));out.push(`<blockquote>${inline(buf.join(' '))}</blockquote>`);continue}
    if((m=t.match(/^[-*+]\s+(?:\[( |x|X)\]\s+)?(.*)$/))){flushPara();if(!list||list.tag!=='ul'){flushList();list={tag:'ul',items:[]}}list.items.push((m[1]?(m[1]===' '?'☐ ':'☑ '):'')+m[2]);continue}
    if((m=t.match(/^\d+[.)、]\s+(.*)$/))){flushPara();if(!list||list.tag!=='ol'){flushList();list={tag:'ol',items:[]}}list.items.push(m[1]);continue}
    if(list&&/^\s{2,}\S/.test(l)){list.items[list.items.length-1]+=' '+t;continue}
    flushList();para.push(t);
  }
  flush();return out.join('');
}
let knowledgeReaderMode='pretty';
function enhanceKnowledgeReader(){
  const chunk=$('#reader .chunk');if(!chunk||chunk.dataset.enhanced)return;const pre=chunk.querySelector(':scope>pre');if(!pre)return;chunk.dataset.enhanced='1';
  const view=document.createElement('div');view.className='md-view selectable';view.innerHTML=renderReaderMarkdown(pre.textContent);pre.after(view);
  const head=chunk.querySelector('.chunk-head');
  if(head){const seg=document.createElement('div');seg.className='reader-mode';seg.setAttribute('role','group');seg.setAttribute('aria-label','阅读方式');
    seg.innerHTML='<button type="button" data-mode="pretty">排版</button><button type="button" data-mode="raw">原文</button>';head.prepend(seg);
    seg.addEventListener('click',e=>{const b=e.target.closest('[data-mode]');if(!b)return;knowledgeReaderMode=b.dataset.mode;apply()})}
  const apply=()=>{chunk.classList.toggle('raw-mode',knowledgeReaderMode==='raw');chunk.querySelectorAll('.reader-mode button').forEach(b=>b.classList.toggle('on',b.dataset.mode===knowledgeReaderMode))};apply();
  const title=$('#reader .doc-title');if(title)title.textContent=title.textContent.replace(/\.md$/i,'');
}
function renderKnowledgeObjectList(){const data=knowledgeObjectState;if(!data)return;const encryptionOff=data.storage_enabled===false;$('#previewKnowledgeMigration').hidden=encryptionOff;$('[data-object-filter=protected]').hidden=encryptionOff;if(encryptionOff&&knowledgeObjectFilter==='protected')knowledgeObjectFilter='all';$('.knowledge-object-toolbar p').textContent=encryptionOff?'本机已保存的普通文件，以及尚未保存的来源登记。':'公开、受保护与待确认资料使用同一套对象目录。';const rows=(data.items||[]).filter(x=>(knowledgeObjectFilter==='all'||x.policy===knowledgeObjectFilter)&&!/^[_.]/.test(String(x.logical_path||'').split('/')[0])),groups={};rows.forEach(item=>{const layer=item.logical_path?.split('/')[0]||'待确认';(groups[layer]??=[]).push(item)});const locked=data.storage_enabled!==false&&data.protection_state!=='unlocked'&&(knowledgeObjectFilter==='all'||knowledgeObjectFilter==='protected')?`<section class="knowledge-locked-row"><div><b>受保护内容已锁定</b><small>${esc(data.locked_message||'解锁后可查看')}</small></div><button type="button" class="copy-button" data-go-protection>前往解锁</button></section>`:'';$('#fileCount').textContent=`${rows.length} 份资料`;$('#fileList').innerHTML=Object.entries(groups).map(([layer,items])=>`<section class="file-group${knowledgeFolded.has(layer)&&!knowledgeNameQuery?' collapsed':''}"><div class="file-group-title" data-fold="${esc(layer)}" role="button" tabindex="0" title="点一下折叠 / 展开"><i class="fold-caret" aria-hidden="true"></i><b>${esc(layer)}</b><span>${items.length}</span></div>${items.map(item=>`<article class="file knowledge-object-row" data-object-id="${esc(item.entry_id)}"><label class="knowledge-object-select" title="选择公开对象用于迁移"><input type="checkbox" data-migration-path="${esc(item.logical_path||'')}" ${item.policy==='open'?'':'disabled'} ${knowledgeObjectSelected.has(item.logical_path)?'checked':''}><span></span></label><div class="knowledge-object-main" role="button" tabindex="0" aria-label="打开 ${esc(item.logical_path||item.title)}"><div class="file-path" title="${esc(item.logical_path||'')}">${esc(String(item.title||item.logical_path||'').replace(/\.md$/i,''))}</div>${knowledgeParentHtml(item.logical_path)}<small>${esc(String(item.summary||'').replace(/(\d+)\s*(?:字节|bytes?)/gi,(_,n)=>Number(n)<1024?n+' B':(Number(n)/1024).toFixed(1)+' KB'))}</small></div><span class="knowledge-policy ${esc(item.policy)}">${esc(knowledgePolicyLabel(item.policy))}</span></article>`).join('')}</section>`).join('')+locked||'<div class="empty compact"><span>当前筛选没有资料</span><p>可切换存储状态筛选。</p></div>';$$('[data-object-id]').forEach(row=>row.addEventListener('click',event=>{if(event.target.closest('input,label'))return;openKnowledgeObject(row.dataset.objectId,row)}));$$('.knowledge-object-main').forEach(node=>node.onkeydown=event=>{if(event.key==='Enter'||event.key===' '){event.preventDefault();node.click()}});$$('[data-migration-path]').forEach(box=>box.onchange=()=>{box.checked?knowledgeObjectSelected.add(box.dataset.migrationPath):knowledgeObjectSelected.delete(box.dataset.migrationPath);$('#previewKnowledgeMigration').disabled=!knowledgeObjectSelected.size});$$('[data-go-protection]').forEach(button=>button.onclick=()=>switchPage('protection'));$('#previewKnowledgeMigration').disabled=!knowledgeObjectSelected.size;applyKnowledgeNameFilter();paintKnowledgeReaderEmpty()}
let knowledgeFilesSequence=0;
/* B2-r4：知识列表首帧——有上次的快照（只含公开资料）就先原样画出来并标记「正在核对」，没有才放贴合列表的骨架；
   真实数据回来后整体替换。快照只存渲染列表必需的字段，受保护 / 待确认的条目一概不写进本地存储。 */
function knowledgeFilesSnapshot(data){if(!data||!Array.isArray(data.items))return;const items=data.items.filter(x=>x.policy==='open').slice(0,200).map(({entry_id,logical_path,title,policy,summary})=>({entry_id,logical_path,title,policy,summary}));firstFrameSave('files',{workspace_id:data.workspace_id||null,storage_enabled:data.storage_enabled,protection_state:data.protection_state==='unlocked'?'locked':data.protection_state,counts:data.counts||{},items})}
async function loadFiles(){const sequence=++knowledgeFilesSequence,navigation=pageNavigationSequence,list=$('#fileList');let fromSnapshot=false;try{if(!knowledgeObjectState){const snap=firstFrameRead('files');if(snap?.items?.length){knowledgeObjectState={...snap,_snapshot:true};fromSnapshot=true;renderKnowledgeObjectMetrics(knowledgeObjectState);renderKnowledgeObjectList();list?.classList.add('is-syncing')}else if(list)list.innerHTML=skeletonList(7,{label:'正在读取资料…',variant:'is-files'})}else if(knowledgeObjectState._snapshot)list?.classList.add('is-syncing');const data=await api('/api/knowledge-objects?t='+Date.now());if(sequence!==knowledgeFilesSequence||navigation!==pageNavigationSequence||activePage!=='files')return;knowledgeObjectState=data;list?.classList.remove('is-syncing');renderKnowledgeObjectMetrics(data);renderKnowledgeObjectList();knowledgeFilesSnapshot(data);await restoreKnowledgeJob()}catch(error){list?.classList.remove('is-syncing');if(fromSnapshot&&knowledgeObjectState?._snapshot){knowledgeObjectState=null}if(sequence!==knowledgeFilesSequence||navigation!==pageNavigationSequence||activePage!=='files')return;if(isRequestCancelled(error))return;if(error.name==='AbortError')return;$('#fileList').innerHTML=`<div class="empty compact"><p>${esc(protectionMessage(error,'资料读取失败，请重试'))}</p><button data-retry-files>重试</button></div>`;$('#fileList [data-retry-files]').onclick=loadFiles}}
let knowledgeReadSequence=0;
async function openKnowledgeObject(id,node,cursor=null,history=[]){
  const sequence=++knowledgeReadSequence,host=$('#reader'),key=detailCacheKey(id,cursor);
  abortPageRequests('object-reader');$$('[data-object-id]').forEach(x=>x.classList.toggle('selected',x.dataset.objectId===id));
  host.classList.remove('switching');host.setAttribute('aria-busy','true');
  const cached=objectReadCache.get(key);
  if(cached){renderKnowledgeObject(cached,id,node,cursor,history,sequence);host.insertAdjacentHTML('afterbegin','<p class="detail-refresh-note" role="status">已显示上次读取的这一页，正在核对最新内容…</p>')}
  else host.innerHTML=loadingState('正在读取：'+(knowledgeObjectState?.items?.find(x=>x.entry_id===id)?.title||'所选资料'));
  try{
    const d=await api('/api/knowledge-objects/'+encodeURIComponent(id)+'?t='+Date.now()+(cursor?'&cursor='+encodeURIComponent(cursor):''),{ttl:0,force:true,scope:'object-reader'});
    if(sequence!==knowledgeReadSequence)return;
    if(d.policy==='open'&&!d.registration_only)rememberDetail(objectReadCache,key,d);else objectReadCache.delete(key);
    renderKnowledgeObject(d,id,node,cursor,history,sequence);
  }catch(error){if(isRequestCancelled(error))return;
    if(sequence!==knowledgeReadSequence)return;objectReadCache.delete(key);
    host.innerHTML=errorState('所选资料读取失败',error);host.querySelector('[data-async-retry]')?.addEventListener('click',()=>openKnowledgeObject(id,node));
  }finally{if(sequence===knowledgeReadSequence)host.setAttribute('aria-busy','false')}
}
/* Phase 3：正式 Markdown 文档顶部的实体信息条（已有更新版本 / 别名 / 关联 / 历史版本）。
   数据来自已缓存的百科索引；索引还没读过就安静地读一次，读到后再补上，没有数据不占高度。 */
function injectKnowledgeReaderMeta(path,sequence){
  if(typeof knowledgeReaderMetaHtml!=='function'||typeof knowledgeMdPath!=='function'||!knowledgeMdPath(path))return;
  const paint=()=>{if(sequence!==knowledgeReadSequence)return;const reader=$('#reader');if(!reader||reader.querySelector('.kn-reader-meta'))return;
    const html=knowledgeReaderMetaHtml(path);if(!html)return;const head=reader.querySelector(':scope>.reader-head');
    if(head)head.insertAdjacentHTML('afterend',html);else reader.insertAdjacentHTML('afterbegin',html);
    bindKnowledgeReaderMeta(reader.querySelector('.kn-reader-meta'))};
  if(typeof wikiIndexPages==='function'&&wikiIndexPages())paint();else if(typeof ensureWikiIndex==='function')ensureWikiIndex().then(paint);
}
/* 在「知识」主阅读器里打开某个知识页（排版好的全文），找不到对应条目时退回原文弹窗 */
let knowledgeOpenSequence=0;
async function openKnowledgeInReader(path){
  const clean=String(path||'').replace(/\\/g,'/'),seq=++knowledgeOpenSequence;
  const find=()=>(knowledgeObjectState?.items||[]).find(x=>String(x.logical_path||'').replace(/\\/g,'/')===clean);
  if(activePage!=='files')switchPage('files');
  let item=find();
  for(let i=0;!item&&i<40&&(!knowledgeObjectState||knowledgeObjectState._snapshot);i++){await new Promise(r=>setTimeout(r,100));if(seq!==knowledgeOpenSequence||activePage!=='files')return;item=find()}
  if(seq!==knowledgeOpenSequence||activePage!=='files')return;
  if(!item){openRetrievedSource(path,null,null,[],{kind:'knowledge'});return}
  const row=[...document.querySelectorAll('[data-object-id]')].find(n=>n.dataset.objectId===item.entry_id)||null;
  row?.scrollIntoView({block:'nearest'});
  openKnowledgeObject(item.entry_id,row);
  if(matchMedia('(max-width: 980px)').matches)$('#reader')?.scrollIntoView({behavior:'smooth',block:'start'});
}
function renderKnowledgeObject(d,id,node,cursor,history,sequence){
    if(d.registration_only||d.policy==='pending'){
      $('#reader').innerHTML='<div class="reader-head"><h2>'+esc(d.title||'来源登记')+'</h2></div><p>仅登记了来源，原件尚未保存到知识库，因此暂时不能在这里阅读。</p><p>原件仍在原文件夹；重新扫描并选择“普通收件箱”后才能保存和阅读。</p><button id="savePendingSource" class="primary">选择保存方式</button>';
      $('#savePendingSource').onclick=()=>{knowledgeImportDraft=d.source_directory||'';$('#openKnowledgeImport').click()};
      return;
    }
    const conversion=d.conversion||d.source?.conversion;
    const related=(d.derived_entry_ids||[]).map(entry=>'<button type="button" class="copy-button" data-related-object="'+esc(entry)+'">看识别出的文字</button>').join('')+
      (d.source_entry_id?'<button type="button" class="copy-button" data-related-object="'+esc(d.source_entry_id)+'">查看来源原件</button>':'');
    $('#reader').innerHTML='<div class="reader-head"><div><span class="knowledge-policy '+esc(d.policy)+'">'+esc(knowledgePolicyLabel(d.policy))+'</span><h2 class="doc-title">'+esc(d.title||d.logical_path)+'</h2><div class="reader-summary">'+esc(d.logical_path||'')+'</div></div><button id="copyObjectPath" class="copy-button">复制逻辑路径</button></div>'+
      '<p>'+esc(conversion?.reason||({converted:'已识别出文字，原文件不变',source_markdown:'Markdown 原件可直接阅读',unsupported:'只存了原文件，还没识别出文字',needs_ocr:'需要 OCR，本轮未识别扫描内容',failed:'转换失败，原件已保留',size_limit:'原件已保存，超过内存转换预算'})[conversion?.status]||'')+'</p><div>'+related+'</div>'+
      
      (d.content!=null?'<article class="chunk"><div class="chunk-head"><h3>正文</h3><button id="copyObjectPage" class="copy-button">复制本页正文</button></div><p class="reader-summary">'+(d.complete?(d.offset?'已读到末尾':'已显示全部正文'):'还有后续正文，可继续阅读')+'</p><pre>'+esc(d.content)+'</pre><div><button id="objectReadPrevious" class="copy-button" '+(!history.length?'disabled':'')+'>上一页</button><button id="objectReadNext" class="copy-button" '+(!d.next_cursor?'disabled':'')+'>继续阅读</button><button id="objectReadRestart" class="copy-button">从头阅读</button></div></article>':
       '<div class="empty compact"><span>'+ (d.binary?'原件已保存':'等待确认')+'</span><p>这个原文件不是纯文字，可以点上面打开识别出的文字。</p></div>')+
      '<details><summary>来源与版本</summary><p>正文按来源字节位置续读，每页最多 64 KiB，对象读取上限 64 MiB。</p><p>'+esc(d.encoding||'')+' · 字节 '+d.offset+'–'+(d.offset+d.returned_bytes)+' / '+d.total_bytes+'</p><p>'+esc(d.source_sha256||d.sha256||'按文件身份与更新时间识别版本')+'</p><p>'+esc(d.version||'')+'</p></details>';
    $('#copyObjectPath').onclick=()=>copyText(d.logical_path||'');
    enhanceKnowledgeReader();
    injectKnowledgeReaderMeta(d.logical_path,sequence);
    if(conversion?.metadata?.automatic_ocr){
      $('#reader').insertAdjacentHTML('afterbegin','<p class="knowledge-source-safety" role="note">'+esc(conversion.metadata.warning)+'</p>');
    }
    const originalId=d.source_entry_id||id;
    if(conversion?.requires_ocr || /\.(pdf|png|jpe?g|bmp|webp|tiff?)$/i.test(d.logical_path||'')){
      $('#reader').insertAdjacentHTML('beforeend','<section class="chunk"><h3>回原件核对</h3><p>预览仅缩放显示原页，原件保持不变。</p><label>原件页码 <input id="ocrOriginalPage" type="number" min="1" max="20" value="1" style="width:5rem"></label> <button id="ocrOriginalView" class="copy-button">查看原件这一页</button><div id="ocrOriginalPanel"></div></section>');
      $('#ocrOriginalView').onclick=async()=>{
        const panel=$('#ocrOriginalPanel'),number=Number($('#ocrOriginalPage').value);
        panel.textContent='正在本机生成原页预览…';
        try{
          const preview=await api('/api/knowledge-objects/'+encodeURIComponent(originalId)+'/preview?page='+number,{ttl:0,force:true,scope:'object-reader'});
          if(sequence!==knowledgeReadSequence)return;
          panel.innerHTML='<p>原件第 '+preview.page+' / '+preview.pages_total+' 页</p><img alt="原件第 '+preview.page+' 页预览" style="max-width:100%;height:auto" src="data:image/png;base64,'+preview.image_base64+'">';
        }catch(error){if(isRequestCancelled(error))return;if(sequence===knowledgeReadSequence)panel.textContent=protectionMessage(error,'暂时无法预览原件');}
      };
    }
    $('#copyObjectPage')?.addEventListener('click',()=>copyText(d.content||''));
    $('#objectReadNext')?.addEventListener('click',()=>openKnowledgeObject(id,node,d.next_cursor,[...history,cursor]));
    $('#objectReadPrevious')?.addEventListener('click',()=>openKnowledgeObject(id,node,history.at(-1),history.slice(0,-1)));
    $('#objectReadRestart')?.addEventListener('click',()=>openKnowledgeObject(id,node));
    $$('[data-related-object]').forEach(button=>button.onclick=()=>openKnowledgeObject(button.dataset.relatedObject));
}
function knowledgePreviewRows(preview,editable=false){return `<div class="knowledge-preview-summary">${preview.kind==='migration'?`<div><span>对象</span><strong>${preview.object_count}</strong></div>`:`<div><span>文件</span><strong>${preview.items.length}</strong></div>`}<div><span>总大小</span><strong>${Number(preview.total_bytes||0).toLocaleString('zh-CN')} B</strong></div><div><span>文件保存冲突</span><strong>${preview.conflicts||0}</strong></div></div><p class="import-content-note">这里只检查文件保存；内容重复、前后更正和 AI 猜测尚未整理。</p><div class="knowledge-preview-list">${preview.items.map(row=>{const conversion=row.conversion,conversionText=conversion?conversion.status==='source_markdown'?'原生 Markdown':conversion.status==='ready'?`${conversion.requires_ocr?'本地 OCR · 待检查内容':conversion.converter==='anydoc'?'支持此格式 · 待转换校验':'文本格式 · 待读取校验'}`:conversion.reason||'只保留原件':'';return `<article class="${row.conflict||row.reason?'has-conflict':''}"><div><b>${esc(row.relative_path||row.logical_path)}</b><small>${esc(row.conflict||row.reason||conversionText||row.estimated_target||'可以执行')}</small></div>${editable?`<select data-import-override="${esc(row.relative_path)}" aria-label="${esc(row.relative_path)} 存储策略"><option value="inherit" ${row.decided_by!=='item'?'selected':''}>继承本次默认</option><option value="open" ${row.decided_by==='item'&&row.policy==='open'?'selected':''}>普通文件（本机保存）</option>${protectionStatus?.storage_enabled===false?'':`<option value="protected" ${row.decided_by==='item'&&row.policy==='protected'?'selected':''}>受保护</option>`}<option value="pending" ${row.decided_by==='item'&&row.policy==='pending'?'selected':''}>仅登记，暂不保存</option></select>`:`<span class="knowledge-policy ${esc(row.policy||'protected')}">${esc(knowledgePolicyLabel(row.policy||'protected'))}</span>`}</article>`}).join('')}</div>`}
function renderKnowledgeImportStart(){knowledgeObjectPreview=null;$('#knowledgeObjectDialog .dialog-actions .secondary').textContent='取消';$('#knowledgeObjectDialogKicker').textContent='先选择，再扫描';$('#knowledgeObjectDialogTitle').textContent='导入混合资料';$('#knowledgeObjectDialogBody').innerHTML=`<div class="knowledge-import-intro"><b>先看清文件，再决定去向</b><p>选一个文件夹。看文件的时候不会复制或修改任何东西。</p></div><label>外部资料文件夹<div class="knowledge-path-picker"><input id="knowledgeImportPath" placeholder="选择包含 Word、PDF、表格或文本的文件夹"><button id="chooseKnowledgeImportPath" type="button" class="secondary">选择文件夹</button></div></label>`;const primary=$('#knowledgeObjectDialogPrimary');primary.textContent='扫描文件';primary.disabled=false;primary.onclick=()=>previewKnowledgeImport({},protectionStatus?.storage_enabled===false?'open':null);$('#knowledgeImportPath').value=knowledgeImportDraft;$('#chooseKnowledgeImportPath').onclick=async()=>{const picked=await apiPost('/api/knowledge-base/select-folder',{});if(picked.selected)$('#knowledgeImportPath').value=picked.selected}}
async function previewKnowledgeImport(overrides={},requestedPolicy=null){const button=$('#knowledgeObjectDialogPrimary'),path=$('#knowledgeImportPath')?.value||knowledgeObjectPreview?.source_root;let default_policy=requestedPolicy||$('#knowledgeImportPolicy')?.value||knowledgeObjectPreview?.default_policy||(protectionStatus?.storage_enabled===false?'open':protectionStatus?.storage_enabled===true?'pending':null);if(!path)return $('#knowledgeImportPath')?.focus();knowledgeImportDraft=path;button.disabled=true;button.textContent='正在扫描并识别格式…';$('#knowledgeObjectDialogError').textContent='';try{knowledgeObjectPreview=await apiPost('/api/knowledge-objects/import/preview',{path,default_policy,overrides});default_policy=knowledgeObjectPreview.default_policy;$('#knowledgeObjectDialogBody').innerHTML=`<div class="knowledge-import-intro safe"><b>扫描完成 · 原文件尚未变化</b><p>来源：${esc(knowledgeObjectPreview.source_root)}</p><p>会存到：99_收件箱 / 导入</p><p>选择普通文件会复制并保存原件，在本机生成可读正文；图片和扫描版 PDF 在本机识别，不上传原件；自动结果需要核对。</p></div><label>本次默认去向<select id="knowledgeImportPolicy"><option value="pending" ${default_policy==='pending'?'selected':''}>仅登记来源（不复制原件）</option><option value="open" ${default_policy==='open'?'selected':''}>普通收件箱（本机保存，推荐）</option>${protectionStatus?.storage_enabled===false?'':`<option value="protected" ${default_policy==='protected'?'selected':''}>受保护</option>`}</select><small>普通保存不会上传或公开到网络；仅登记不会保存原件。仍可逐项选择。</small></label>${knowledgePreviewRows(knowledgeObjectPreview,true)}<details><summary>执行边界</summary><p>普通项先复制原件，再本地转换；受保护项加密保存；仅登记项只记录来源，尚不能在知识库阅读，之后需重新扫描并选择保存方式。</p></details>`;window.jieduUi?.enhanceSelects?.($('#knowledgeObjectDialogBody'));const rePreview=async()=>{const next={};$$('[data-import-override]').forEach(node=>{if(node.value!=='inherit')next[node.dataset.importOverride]=node.value});await previewKnowledgeImport(next,$('#knowledgeImportPolicy').value)};$('#knowledgeImportPolicy').onchange=rePreview;$$('[data-import-override]').forEach(select=>select.onchange=rePreview);button.textContent=knowledgeObjectPreview.items.every(row=>row.policy==='pending')?'确认仅登记来源':'确认并保存资料';button.disabled=Boolean(knowledgeObjectPreview.conflicts);button.onclick=()=>startKnowledgeObjectJob('import')}catch(error){if(isRequestCancelled(error))return;$('#knowledgeObjectDialogError').textContent=protectionMessage(error,'无法生成导入预览');button.textContent='重新扫描';button.disabled=false;if([401,403,423].includes(error.status)){button.textContent='前往确认身份';button.onclick=()=>{$('#knowledgeObjectDialog').close();switchPage('protection');showToast('确认身份后返回知识 → 导入资料；已保留本次文件夹路径')};$('#knowledgeObjectDialogError').textContent+='。请刷新页面重新核验本机连接，普通导入不需要设置保护口令。'}}}
async function previewKnowledgeMigration(){const dialog=$('#knowledgeObjectDialog'),button=$('#knowledgeObjectDialogPrimary');dialog.showModal();$('#knowledgeObjectDialogKicker').textContent='Owner 最终确认前预览';$('#knowledgeObjectDialogTitle').textContent='迁移到受保护存储';$('#knowledgeObjectDialogBody').innerHTML='<div class="knowledge-job-progress"><span></span><b>正在检查这些资料能不能加密…</b></div>';$('#knowledgeObjectDialogError').textContent='';button.disabled=true;try{knowledgeObjectPreview=await apiPost('/api/knowledge-objects/migration/preview',{paths:[...knowledgeObjectSelected]});$('#knowledgeObjectDialogBody').innerHTML=`<div class="knowledge-import-intro"><b>公开源会保留到最后一步</b><p>执行顺序：${knowledgeObjectPreview.execution_order.map(esc).join(' → ')}</p></div>${knowledgePreviewRows(knowledgeObjectPreview)}${knowledgeObjectPreview.needs_unlock?'<button type="button" class="secondary" data-go-protection>先去解锁</button>':''}`;$('#knowledgeObjectDialogBody [data-go-protection]')?.addEventListener('click',()=>{dialog.close();switchPage('protection')});button.textContent='确认加密这些资料';button.disabled=Boolean(knowledgeObjectPreview.conflicts||knowledgeObjectPreview.needs_unlock);button.onclick=()=>startKnowledgeObjectJob('migration')}catch(error){if(isRequestCancelled(error))return;$('#knowledgeObjectDialogError').textContent=protectionMessage(error,'无法生成迁移预览');button.textContent='关闭';button.disabled=false;button.onclick=()=>dialog.close()}}
async function startKnowledgeObjectJob(kind){const button=$('#knowledgeObjectDialogPrimary');button.disabled=true;button.textContent=kind==='migration'?'正在建立安全迁移任务…':'正在建立导入任务…';try{await loadProtectionStatus({quiet:true});knowledgeObjectJob=await protectionPost('/api/knowledge-objects/jobs/'+kind,{preview_id:knowledgeObjectPreview.preview_id});showKnowledgeJob()}catch(error){if(isRequestCancelled(error))return;$('#knowledgeObjectDialogError').textContent=protectionMessage(error,'任务未能启动，请重试或重新扫描资料');button.disabled=false;button.textContent='重试';button.onclick=()=>startKnowledgeObjectJob(kind)}}
function knowledgeResultLinks(items){return items.map(row=>'<article class="knowledge-result"><b>'+esc(row.protected?(row.display_title||'受保护文档'):row.relative_path)+'</b><p>'+esc(row.reason||({converted:'已转换',source_markdown:'Markdown 原件可直接阅读',already_imported:'已存在，未重复创建',unsupported:'仅保留原件',needs_ocr:'需要 OCR',failed:'转换失败，原件已保留',size_limit:'原件保留，超过转换预算'})[row.status]||row.status)+'</p><div>'+
  (row.derived_entry_id?'<button type="button" class="copy-button" data-result-object="'+esc(row.derived_entry_id)+'">看识别出的文字</button>':'')+
  (row.original_entry_id?'<button type="button" class="copy-button" data-result-object="'+esc(row.original_entry_id)+'">查看原件与来源关系</button>':'')+
  (row.status==='failed'?'<p>原文件还在。请用原来的软件打开看看，修好或另存一份后再导入。</p>':'')+
  (row.derived_path?'<button type="button" class="copy-button" data-result-document="'+esc(row.derived_path)+'">打开转换文档</button>':'')+
  (row.original_path?'<a class="copy-button" href="/api/document/original?path='+encodeURIComponent(row.original_path)+'" download>打开／下载原件</a>':'')+'</div></article>').join('')}
function bindKnowledgeResults(){ $$('[data-result-document]').forEach(button=>button.onclick=()=>openRetrievedSource(button.dataset.resultDocument)); $$('[data-result-object]').forEach(button=>button.onclick=()=>{$('#knowledgeObjectDialog').close();switchPage('files');openKnowledgeObject(button.dataset.resultObject)}); }
function showKnowledgeJob(){const dialog=$('#knowledgeObjectDialog');$('#knowledgeObjectDialogKicker').textContent='本机任务与执行结果';$('#knowledgeObjectDialogTitle').textContent='导入任务';$('#knowledgeObjectDialogError').textContent='';renderKnowledgeJob();if(!dialog.open)dialog.showModal();pollKnowledgeObjectJob()}
function knowledgeJobSummary(job,warnings=0){
  if(job.status!=='completed')return {title:job.message||'正在执行',summary:'正在按所选方式处理。外部源文件仍在原位置。'};
  const counts=job.result?.counts||{},open=Number(counts.open||0),protectedCount=Number(counts.protected||0),pending=Number(counts.pending||0);
  if(job.kind!=='import')return {title:'任务完成',summary:job.message||'请查看实际处理结果。'};
  const parts=['外部源文件仍在原位置。'];
  if(open)parts.push(`${open} 份原件已保存到本机普通收件箱，可在知识页查看；未上传到网络。`);
  if(protectedCount)parts.push(`${protectedCount} 份原件已加密保存到保护区，解锁后可阅读。`);
  if(pending)parts.push(`${pending} 份仅登记来源，原件尚未保存；需重新扫描并选择保存方式。`);
  return {title:pending&&!open&&!protectedCount?'来源登记完成，尚未保存原件':pending?'资料处理完成，部分仅登记':warnings?'导入完成，部分结果需核对':'导入完成',summary:parts.join('')};
}
function renderKnowledgeJob(){
  $('#knowledgeObjectDialog .dialog-actions .secondary').textContent='关闭窗口';const job=knowledgeObjectJob;if(!job)return;
  const running=['queued','running'].includes(job.status),total=Math.max(1,Number(job.total||1)),percent=Math.round(Math.min(total,Number(job.completed||0))/total*100),items=job.result?.conversion?.items||[],warnings=items.filter(row=>['needs_ocr','failed','unsupported','converter_unavailable','size_limit','partial','empty','ocr_unavailable'].includes(row.status)).length,message=knowledgeJobSummary(job,warnings);
  $('#knowledgeObjectDialogBody').innerHTML=`<div class="knowledge-job-progress" role="status"><span style="--progress:${percent}%"></span><b>${esc(message.title)}</b><small>${percent}%</small></div><p class="knowledge-source-safety">${esc(message.summary)}</p>${job.kind==='import'?'<details><summary>转换与识别说明</summary><p>保存后，能识别的文件会提取出文字，识别不了的只存原文件。图片和扫描版 PDF 会在本机识别文字，可能有错，重要内容请对照原文件。</p></details>':''}${job.pages_total!=null?`<p role="status">${running?'当前文件':'最后处理文件'}页数：${job.pages_completed||0} / ${job.pages_total}</p>`:''}${knowledgeResultLinks(items)}${running?'<button id="cancelKnowledgeJob" type="button" class="secondary">安全取消</button><p>可以关闭此窗口，任务继续在本机执行；返回知识页可查看进度。</p>':''}`;
  const primary=$('#knowledgeObjectDialogPrimary');primary.hidden=false;primary.disabled=false;primary.textContent=running?'后台继续':'返回知识';primary.onclick=()=>{$('#knowledgeObjectDialog').close();invalidateGet('/api/knowledge-objects');loadFiles()};
  $('#cancelKnowledgeJob')?.addEventListener('click',async()=>{await protectionPost('/api/knowledge-objects/jobs/'+job.job_id+'/cancel',{});$('#cancelKnowledgeJob').disabled=true;$('#cancelKnowledgeJob').textContent='正在安全取消…'});bindKnowledgeResults();if(!running&&job.status!=='completed')$('#knowledgeObjectDialogError').textContent=job.message||'任务未完成，源文件已保留';
}
let knowledgeJobPolling=false;
async function pollKnowledgeObjectJob(){if(knowledgeJobPolling)return;knowledgeJobPolling=true;try{while(knowledgeObjectJob&&['queued','running'].includes(knowledgeObjectJob.status)){await new Promise(resolve=>setTimeout(resolve,350));try{knowledgeObjectJob=await api('/api/knowledge-objects/jobs/'+knowledgeObjectJob.job_id,{ttl:0,force:true,scope:'knowledge-job'});if($('#knowledgeObjectDialog').open&&$('#knowledgeObjectDialogTitle').textContent==='导入任务')renderKnowledgeJob();}catch(error){if(isRequestCancelled(error))return;if($('#knowledgeObjectDialog').open)$('#knowledgeObjectDialogError').textContent=protectionMessage(error,'暂时无法读取任务进度');break}}}finally{knowledgeJobPolling=false;if(activePage==='files')restoreKnowledgeJob()}}
async function restoreKnowledgeJob(){let host=$('#recentKnowledgeJobs');if(!host){host=document.createElement('section');host.id='recentKnowledgeJobs';host.className='knowledge-base-console';$('.knowledge-object-header')?.after(host);if(!host.isConnected)$('#files').prepend(host)}try{const data=await api('/api/knowledge-objects/jobs',{ttl:0,force:true,scope:'knowledge-job'});host.style.display=data.items.length?'':'none';host.innerHTML=data.items.length?'<h2>最近导入与迁移</h2>'+data.items.map(row=>`<button type="button" class="copy-button" data-reopen-job="${esc(row.job_id)}">${esc(formatTime(row.created_at))} · ${esc(({completed:'已完成',running:'进行中',queued:'排队中',failed:'失败',cancelled:'已取消',interrupted:'已中断'})[row.status]||row.status)}</button>`).join('')+'<button type="button" id="searchImportedInbox" class="copy-button">搜索收件箱导入资料</button>':'';$$('[data-reopen-job]').forEach(button=>button.onclick=()=>{knowledgeObjectJob=data.items.find(row=>row.job_id===button.dataset.reopenJob);showKnowledgeJob()});$('#searchImportedInbox')?.addEventListener('click',()=>openKnowledgeSearch('inbox'))}catch(error){if(isRequestCancelled(error))return;host.style.display='';const identity=isIdentityError(error);host.innerHTML=`<p>${identity?'本机浏览身份需要重新确认':'导入记录暂时无法读取'}</p><button type="button" class="copy-button">${identity?'前往设置':'重新读取'}</button>`;host.querySelector('button').onclick=()=>identity?switchPage('protection'):restoreKnowledgeJob()}}
$$('[data-object-filter]').forEach(button=>button.onclick=()=>{knowledgeObjectFilter=button.dataset.objectFilter;$$('[data-object-filter]').forEach(x=>x.classList.toggle('active',x===button));renderKnowledgeObjectList()});$('#openKnowledgeImport').onclick=()=>{const dialog=$('#knowledgeObjectDialog');renderKnowledgeImportStart();$('#knowledgeObjectDialogError').textContent='';$('#knowledgeObjectDialogPrimary').hidden=false;dialog.showModal()};$('#previewKnowledgeMigration').onclick=previewKnowledgeMigration;

let aiChatBusy=false;
async function loadAIChatStatus(force=false){
  const state=$('#aiChatProviderState'),button=$('#askAIChat'),hint=$('#aiChatHint');if(!state||!button)return;
  try{const [d,p]=await Promise.all([api('/api/ai-chat/status?t='+Date.now()),api('/api/memory/provider?t='+Date.now())]);state.textContent=d.ready?`${d.model||'AI模型'} · 已就绪`:'尚未配置AI模型';state.classList.toggle('ready',!!d.ready);button.disabled=!d.ready||aiChatBusy;hint.textContent=d.ready?'可以直接提问；本次回答不会修改知识文件。':'展开“AI模型配置”并保存可用模型后即可发送。';const box=$('#aiChatProviderConfig');if(box&&(force||!box.dataset.loaded)){const c=p.config||{};$('#aiChatProvider').value='openai-compatible';$('#aiChatModel').value=c.model||'';$('#aiChatEndpoint').value=c.base_url||'';$('#aiChatApiKey').value='';$('#aiChatApiKey').placeholder=c.api_key_secret_ref?'密钥已安全保存，留空保持不变':'输入API Key';box.dataset.loaded='1';$('#aiChatConnectionResult').textContent=d.ready?`已保存 · ${d.model}`:'尚未测试连接'}}
  catch(e){if(isRequestCancelled(e))return;state.textContent='模型状态读取失败';button.disabled=true;hint.textContent=e.message||'暂时无法读取AI模型配置。'}
}
function renderAIChatResult(d){
  const project=d.project||{},usage=d.usage||{},audit=d.bridge_audit||{},sources=d.sources||[];
  const tokenText=usage.total_tokens!=null?`${Number(usage.total_tokens).toLocaleString('zh-CN')} Token`:'模型没告诉我们用了多少字数额度';
  $('#aiChatResult').classList.remove('is-empty');
  $('#aiChatResult').innerHTML=`<article class="ai-chat-answer"><span>回答</span><div>${esc(d.answer).replace(/\n/g,'<br>')}</div></article><div class="ai-chat-facts"><div><span>当前项目状态</span><b>${esc(project.name||'未识别具体项目')}</b><small>${esc(project.status||project.summary||'本次按知识问题回答')}</small></div><div><span>知识引用</span><b>${sources.length} 项</b><small>${esc(d.model||'已配置模型')}</small></div><div><span>调用用量</span><b>${esc(tokenText)}</b><small>回答生成调用</small></div><div><span>写入状态</span><b>还没保存到知识库</b><small>修改还需要你确认</small></div></div><details class="ai-chat-evidence"><summary>查看使用的知识与来源</summary><div>${sources.length?sources.map(x=>`<article><b>${esc(x.title||x.path||'知识来源')}</b><code title="${esc(x.path||'')}">${esc(x.path||'路径未提供')}</code><p>${esc(x.excerpt||'')}</p></article>`).join(''):'<p class="muted">这次没有找到相关段落。</p>'}</div></details><details class="ai-chat-evidence"><summary>查看调用记录</summary><div class="ai-chat-audit"><span>知识步骤</span><b>${esc((audit.tools||['context_state','knowledge_search']).join(' → '))}</b><span>请求时间</span><b>${esc(formatTime(audit.requested_at||audit.timestamp))}</b><span>Provider / Model</span><b>${esc(`${d.provider||'—'} / ${d.model||'—'}`)}</b><span>上下文权限</span><b>${d.permissions?.read_allowed?'允许读取':'读取被拒绝'}</b></div></details>`;
}
async function askAIChat(){
  if(aiChatBusy)return;const input=$('#aiChatQuestion'),button=$('#askAIChat'),question=input.value.trim();if(!question){input.focus();showToast('请输入问题');return}
  aiChatBusy=true;button.disabled=true;button.textContent='正在读取知识…';$('#aiChatProviderState').textContent='正在生成回答';$('#aiChatResult').classList.add('is-empty');$('#aiChatResult').innerHTML='<div class="memory-test-empty"><span>界渡正在读取知识</span><p>正在组合当前状态、相关知识与权限信息…</p></div>';
  try{const d=await apiPost('/api/ai-chat/query',{question});renderAIChatResult(d);$('#aiChatProviderState').textContent=`${d.model||'AI模型'} · 回答完成`}catch(e){if(isRequestCancelled(e))return;$('#aiChatResult').innerHTML=`<div class="memory-test-empty error"><span>暂时无法回答</span><p>${esc(e.message||'AI调用失败')}</p></div>`;$('#aiChatProviderState').textContent='调用失败'}finally{aiChatBusy=false;button.textContent='发送问题';await loadAIChatStatus()}
}
$('#askAIChat')?.addEventListener('click',askAIChat);$('#aiChatQuestion')?.addEventListener('keydown',e=>{if(e.key==='Enter'&&(e.ctrlKey||e.metaKey)&&!e.isComposing){e.preventDefault();askAIChat()}});
async function saveAIChatProvider(){const button=$('#saveAIChatProvider'),model=$('#aiChatModel').value.trim(),endpoint=$('#aiChatEndpoint').value.trim(),api_key=$('#aiChatApiKey').value;if(!model||!endpoint||(!api_key&&!$('#aiChatApiKey').placeholder.includes('已安全保存'))){$('#aiChatConnectionResult').textContent='请完整填写模型、接口和API Key';return}button.disabled=true;button.textContent='正在保存…';try{await apiPost('/api/ai-chat/provider',{provider:$('#aiChatProvider').value,model,endpoint,api_key});$('#aiChatConnectionResult').textContent=`配置已保存 · ${model}`;$('#aiChatApiKey').value='';$('#aiChatProviderConfig').dataset.loaded='';await loadAIChatStatus(true);showToast('AI配置已安全保存')}catch(e){if(isRequestCancelled(e))return;$('#aiChatConnectionResult').textContent=e.message||'配置保存失败'}finally{button.disabled=false;button.textContent='保存配置'}}
async function testAIChatProvider(){const button=$('#testAIChatProvider');button.disabled=true;button.textContent='正在连接…';$('#aiChatConnectionResult').textContent='正在请求已配置模型…';try{const d=await apiPost('/api/ai-chat/test',{});$('#aiChatConnectionResult').textContent=`连接成功 · ${d.model}`;$('#aiChatProviderState').textContent=`${d.model} · 已连接`;showToast(`模型 ${d.model} 连接成功`)}catch(e){if(isRequestCancelled(e))return;$('#aiChatConnectionResult').textContent=`连接失败 · ${e.message||'请检查配置'}`}finally{button.disabled=false;button.textContent='测试连接'}}
$('#saveAIChatProvider')?.addEventListener('click',saveAIChatProvider);$('#testAIChatProvider')?.addEventListener('click',testAIChatProvider);

/* r46：「桥接状态」页（ai-chat）无入口，loadBridgeStatus 已删除 */

const queryInput=$('#sharedQueryInput'),clearQuery=$('#sharedClearQuery'),go=$('#sharedQuerySubmit'),queryPanelState={answer:{value:'',status:'等待问题'},diagnostic:{value:'',status:'等待查询'}};let activeMemoryTestTab='diagnostic';
function renderQueryPanel(config){queryInput.placeholder=config.placeholder;queryInput.value=queryPanelState[config.id].value;$('#diagnosticQueryControls').hidden=!config.diagnostic;go.innerHTML=`${config.button} <kbd>↵</kbd>`;$('#sharedQueryHint').textContent=config.hint;$('#sharedQueryState').textContent=queryPanelState[config.id].status;clearQuery.classList.toggle('visible',queryInput.value.length>0)}
const queryPanelConfigs={answer:{id:'answer',placeholder:'输入一个关于自己、项目或历史的问题…',button:'测试记忆',hint:'优先使用正式高层记忆，必要时才进入历史取证',diagnostic:false},diagnostic:{id:'diagnostic',placeholder:'输入关键词或自然语言问题…',button:'查找出处',hint:'选择范围，查找出处，展开阅读原文',diagnostic:true}};
function setQueryPanelState(tab,value){queryPanelState[tab].status=value;if(activeMemoryTestTab===tab)$('#sharedQueryState').textContent=value}
function switchMemoryTestTab(tab,button){queryPanelState[activeMemoryTestTab].value=queryInput.value;activeMemoryTestTab=tab;sessionStorage.setItem('jiedu-retrieval-tab',tab);$$('[data-memory-test-tab]').forEach(x=>x.classList.toggle('active',x===button));$('#memoryAnswerPanel').classList.toggle('active',tab==='answer');$('#retrievalDiagnosticPanel').classList.toggle('active',tab==='diagnostic');renderQueryPanel(queryPanelConfigs[tab])}
$$('[data-memory-test-tab]').forEach(button=>button.addEventListener('click',()=>switchMemoryTestTab(button.dataset.memoryTestTab,button)));
function setQueryBusy(busy){$('#sharedQueryPanel .query-shell').classList.toggle('query-loading',busy);go.disabled=busy;go.setAttribute('aria-busy',String(busy))}
queryInput.addEventListener('input',()=>{queryPanelState[activeMemoryTestTab].value=queryInput.value;clearQuery.classList.toggle('visible',queryInput.value.length>0)});queryInput.addEventListener('keydown',e=>{if(e.key==='Enter'&&!e.isComposing&&!go.disabled){e.preventDefault();activeMemoryTestTab==='answer'?runMemoryTest():doSearch()}else if(e.key==='Escape'&&queryInput.value){queryInput.value='';queryPanelState[activeMemoryTestTab].value='';clearQuery.classList.remove('visible')}});clearQuery.addEventListener('click',()=>{queryInput.value='';queryPanelState[activeMemoryTestTab].value='';clearQuery.classList.remove('visible');queryInput.focus()});go.addEventListener('click',()=>{if(!go.disabled)(activeMemoryTestTab==='answer'?runMemoryTest():doSearch())});switchMemoryTestTab(activeMemoryTestTab,$('[data-memory-test-tab="'+activeMemoryTestTab+'"]'));
function syncKnowledgeSearchScope(){const scope=$('#searchScope').value;$('#subtitle').textContent=scope==='workspace'?'在知识库的全部资料里找':scope==='inbox'?'查找尚未确认的资料':scope==='evidence'?'查找原始聊天和资料依据':'查找已整理的知识与出处'}
$('#searchScope').addEventListener('change',syncKnowledgeSearchScope);
function openKnowledgeSearch(scope='formal'){switchPage('search');switchMemoryTestTab('diagnostic',$('[data-memory-test-tab=diagnostic]'));$('#searchScope').value=scope;$('#mode').value=scope==='inbox'?'keyword':'hybrid';$('#title').textContent=scope==='workspace'?'搜索本机资料':'搜索知识';syncKnowledgeSearchScope();queryInput.focus()}
function sourceOcrScore(text){
  const score=text.match(/^位置\/引擎分数：`(\{[^\r\n]+\})`(?:\r?\n)?$/);
  if(!score)return false;
  try{const value=JSON.parse(score[1]);return Object.keys(value).every(k=>['quad','score'].includes(k))&&Array.isArray(value.quad)&&value.quad.length===4&&value.quad.every(p=>Array.isArray(p)&&p.length===2&&p.every(Number.isFinite))&&(value.score===null||Number.isFinite(value.score))}catch(_){return false}
}
function sourceOcrLabels(text){return text.replace(/(第 \d+ 页) · recognized/g,'$1 · 已识别（待核对）').replace(/(?:### )?区域 (\d+) · ocr/g,'识别片段 $1').replace(/^识别状态：converted(?=；|\r?$)/m,'识别状态：识别完成')}
function searchResultPresentation(r){
  if(r.verification!=='ocr_unverified')return {title:r.document_title,section:r.section_title,content:r.content};
  return {title:sourceOcrLabels(String(r.document_title||'')),section:sourceOcrLabels(String(r.section_title||'')),content:sourceOcrLabels(String(r.content||'').split(/\r?\n/).filter(line=>!sourceOcrScore(line)).join('\n'))};
}
async function doSearch(){
  syncKnowledgeSearchScope();
  const q=queryInput.value.trim(),m=$('#mode').value,scope=$('#searchScope').value,limit=Number($('#resultLimit').value),seq=knowledgeReadSequence,folder=$('#searchFolder')?.value.trim()||'';if(!q)return queryInput.focus();
  $('#search').classList.add('searching');setQueryBusy(true);setQueryPanelState('diagnostic','正在定位出处…');$('#results').innerHTML='<div class="empty compact" role="status"><span>正在定位出处…</span><p>按所选范围读取本地资料</p></div>';
  try{
    const query=new URLSearchParams({q,mode:m,scope,limit:String(limit),excerpt_budget:'6000'});if(folder)query.set('folder',folder);
    const response=await api('/api/search?'+query.toString(),{force:true});if(seq!==knowledgeReadSequence)return;const data=response.results||[];copyRegistry.clear();
    const methodNames={keyword:'按字词搜',vector:'按意思搜',hybrid:'智能搜索'},effective=response.effective_mode||m;
    setQueryPanelState('diagnostic',`找到 ${data.length} 处出处 · ${methodNames[effective]||'搜索'}`);
    const telemetry=$('#searchTelemetry');telemetry.hidden=false;
    telemetry.innerHTML=`<p>${response.scan?.complete===false?'本次只搜索了部分资料，可缩小目录后继续查找。':response.fallback_reason?esc(response.fallback_reason):'打开来源，核对完整上下文。'}</p><details><summary>搜索范围与处理详情</summary><p>${esc(response.notice||'检索用于定位出处。')}</p><p>请求：${esc(methodNames[m])} · 实际：${esc(methodNames[effective])} · ${esc(response.fallback_reason||'按所选方式完成')} · 已扫描 ${response.scan?.files||0} 个文件 · 展示 ${response.budgets?.returned_characters||0} 字符 · ${response.elapsed_ms||0} ms</p><p>向量模型：${esc(response.retrieval_backend?.model?.state||'未使用')} · 索引：${response.retrieval_backend?.index_freshness?.fresh===false?'待同步':response.retrieval_backend?.vector_index_available?'可用':'本范围未建立'}</p></details>`;
    $('#results').innerHTML=data.length?data.map((r,i)=>{
      const bodyCopy=copyId(r.content+(r.excerpt_truncated?'\n[这段没显示完，点开出处继续看]':'')),position=r.position||{},status=r.verification==='ocr_unverified'?'OCR 待核对':r.scope==='workspace'?'全部资料 · 还没确认的也在内':r.scope==='inbox'?'待你确认':r.scope==='evidence'?'聊天原文':'已确认的知识',display=searchResultPresentation(r);
      return `<article class="result"><div class="result-rank">${String(i+1).padStart(2,'0')}</div><div class="result-main"><div class="result-head"><h2 class="result-title">${esc(display.title)} <span class="result-section">/ ${esc(display.section)}</span></h2>${r.canonical_redirect===true?'<span class="kn-badge-latest" title="你搜到的是旧记录，这里先给你看它的最新版本">最新状态</span>':''}</div>${typeof knowledgeSupersededHtml==='function'?knowledgeSupersededHtml(r.superseded_by):''}<p class="result-meta">${esc(status)} · 第 ${position.line_start||'?'}–${position.line_end||'?'} 行${r.temporal_status==='historical_explicit'?' · 明确标记为历史内容':''}${r.document_date?' · 文档标注 '+esc(r.document_date):''}</p><p class="result-body">${esc(display.content)}${r.excerpt_truncated?'…（没显示完，可以展开）':''}</p>${typeof knowledgeRelatedHtml==='function'?knowledgeRelatedHtml(r.related):''}<div class="result-actions"><button class="copy-button" data-copy-id="${bodyCopy}">复制这段</button><button class="copy-button" data-search-hit="${i}">展开命中与后文</button><button class="copy-button" data-search-start="${i}">从来源开头阅读</button></div><details><summary>来源与版本</summary><p>${esc(r.source_path)}</p><small>${esc(r.version||'版本未知')}</small></details></div></article>`;
    }).join('')+(response.results_truncated&&limit<50?'<div class="show-more-row"><button id="showMoreResults" class="copy-button">显示更多出处</button></div>':''):'<div class="empty compact"><span>本次范围未找到有支持的匹配</span><p>换个关键词、项目名试试，或者缩小文件夹范围；想查聊天里的原话，把范围换成「聊天原文」。</p></div>';
    const readerExtras=r=>({superseded_by:r.superseded_by??null,related:r.related??null});
    $$('[data-search-hit]').forEach(b=>b.onclick=()=>{const r=data[Number(b.dataset.searchHit)];openRetrievedSource(r.source_path,searchHitChunk(r),null,[],readerExtras(r))});
    $$('[data-search-start]').forEach(b=>b.onclick=()=>{const r=data[Number(b.dataset.searchStart)];openRetrievedSource(r.source_path,null,null,[],readerExtras(r))});
    if(typeof bindKnowledgeLinks==='function')bindKnowledgeLinks($('#results'));
    $('#showMoreResults')?.addEventListener('click',()=>{$('#resultLimit').value=limit===10?'20':'50';doSearch()});
  }catch(error){if(isRequestCancelled(error))return;setQueryPanelState('diagnostic','没搜成功');$('#results').innerHTML=`<div class="empty compact"><span>这次没搜成功</span><p>请确认界渡正在运行，再试一次。</p><details><summary>查看详情</summary><p>${esc(error.message)}</p></details></div>`}finally{$('#search').classList.remove('searching');setQueryBusy(false)}
}
function sourceReadingNotice(d){const progress=d.next_cursor?'正在查看原文的一部分，可继续阅读。':Number(d.offset)>0?'已读到末尾；本次显示末尾部分，前文可返回继续查看。':'已读到末尾。';const special=String(d.notice||'').replace('这里只显示了命中的一段，需要的话可以从头读全文。','').trim();return progress+(d.read_started_at_hit?' 本次从引用位置开始，可点“从头阅读前文”查看前面的内容。':'')+(special?' '+special:'')}
let sourceReaderCleanup=null;
function sourceParagraphMarkup(d){
  const generated=d.generated_metadata,verified=generated?.verification==='registered_import_metadata',content=String(verified?d.display_content??d.content:d.content||'');
  return content.split(/\n\s*\n/).filter(Boolean).map(text=>{
    if(verified&&generated.ocr_presentation){
      if(sourceOcrScore(text))return `<details class="source-ocr-details"><summary>识别位置与引擎分数</summary><pre>${esc(text)}</pre></details>`;
      text=sourceOcrLabels(text);
    }
    return `<p class="source-paragraph" tabindex="-1">${esc(text)}</p>`;
  }).join('');
}
/* 「展开命中与后文」：置顶的最新状态页（canonical_redirect）或不是标准段落 ID（p1- 开头）的命中，直接打开整页，避免拿无效 ID 去请求而 404 */
function searchHitChunk(r){const id=typeof r?.chunk_id==='string'?r.chunk_id:'';return r?.canonical_redirect===true||!id.startsWith('p1-')?null:id}
async function openRetrievedSource(path,chunkId=null,cursor=null,history=[],options={}){
  const knowledgePage=options.kind==='knowledge';
  sourceReaderCleanup?.();const seq=++knowledgeReadSequence,dialog=$('#knowledgeObjectDialog');
  $('#knowledgeObjectDialogKicker').textContent=knowledgePage?'已保存的知识页 · 当前版本':'可追溯来源';$('#knowledgeObjectDialogTitle').textContent=path.split('/').pop();$('#knowledgeObjectDialogError').textContent='';
  const primary=$('#knowledgeObjectDialogPrimary');primary.hidden=false;primary.disabled=false;primary.textContent='关闭';primary.onclick=()=>dialog.close();
  $('#knowledgeObjectDialogBody').innerHTML=`<p id="sourceReadNotice" class="knowledge-source-safety">正在读取来源…</p><div class="source-reader-nav"><button type="button" id="sourcePrevious" class="copy-button">上一段</button><button type="button" id="sourceNextParagraph" class="copy-button">下一段</button>${chunkId||cursor?'<button type="button" id="sourceBeginning" class="copy-button">查看完整会话开头</button>':''}</div><div id="sourceReadingPages"></div><div id="sourceReaderSentinel"><button type="button" id="sourceContinue" class="copy-button">继续阅读</button><p id="sourceReaderProgress" role="status"></p></div><details><summary>来源详情</summary><p>${esc(path)}</p><p>正文按需加载，只保留邻近阅读窗口；原始档案不变。</p><div id="sourceGeneratedMetadata"></div></details>`;
  {const notice=typeof knowledgeReaderNotice==='function'?knowledgeReaderNotice(path,options):'';if(notice){$('#knowledgeObjectDialogBody').insertAdjacentHTML('afterbegin',notice);bindKnowledgeLinks($('#knowledgeObjectDialogBody'))}}
  if(!dialog.open)dialog.showModal();let next=cursor,busy=false,ended=false,autoBudget=2,index=0,previousCursors=[...history].slice(-64),loaded=[];
  const pages=$('#sourceReadingPages'),sentinel=$('#sourceReaderSentinel');
  async function load(){
    if(busy||ended||seq!==knowledgeReadSequence||!dialog.open)return;busy=true;$('#sourceContinue').disabled=true;$('#sourceReaderProgress').textContent='正在续载…';
    const requested=next;
    try{
      const query=new URLSearchParams({path,page_bytes:'8192'});if(chunkId)query.set('chunk_id',chunkId);if(requested)query.set('cursor',requested);
      const d=await api('/api/document?'+query.toString(),{force:true,ttl:0,scope:'source-reader'});if(seq!==knowledgeReadSequence||!dialog.open)return;
      const generated=d.generated_metadata;if(generated?.verification==='registered_import_metadata'){$('#knowledgeObjectDialogTitle').textContent=generated.title;$('#sourceGeneratedMetadata').innerHTML=`<p>原文件：${esc(generated.original_path)}</p><a class="copy-button" href="/api/document/original?path=${encodeURIComponent(generated.original_path)}" download>打开／下载原件</a><p>正文从派生文件第 ${Number(generated.body_line_start)} 行开始显示；引用位置与分页仍按完整文件计算。自动转换正文需要核对。</p><pre>${esc(generated.header)}</pre>`}
      const section=document.createElement('section');section.className='source-reading-page';section.innerHTML=sourceParagraphMarkup(d);pages.append(section);loaded.push({node:section,cursor:requested,history:[...previousCursors]});
      if(loaded.length>6){const old=loaded.shift(),height=old.node.getBoundingClientRect().height;old.node.remove();dialog.scrollTop=Math.max(0,dialog.scrollTop-height);index=0}
      previousCursors.push(requested);previousCursors=previousCursors.slice(-64);next=d.next_cursor;ended=!next;
      $('#sourceReadNotice').textContent=chunkId?'从已定位的来源附近阅读；继续滚动可查看后文。':knowledgePage?'正在阅读知识页当前版本；后续修改可能与这条旧建议不同。':'文档按需续载，继续滚动即可阅读后文。';
      $('#sourceReaderProgress').textContent=ended?'已到来源末尾':'滚动到下方会继续加载';$('#sourceContinue').hidden=ended;
    }catch(error){if(isRequestCancelled(error))return;if(seq!==knowledgeReadSequence)return;$('#knowledgeObjectDialogError').textContent=protectionMessage(error,knowledgePage?'知识页已不存在或当前不可读取，请核对路径与权限。':'来源变化或访问失效，请重新核对。');$('#sourceReaderProgress').textContent='续载暂停，可重试。';autoBudget=0}
    finally{busy=false;if(seq===knowledgeReadSequence)$('#sourceContinue').disabled=false}
  }
  const observer=new IntersectionObserver(entries=>{if(entries.some(e=>e.isIntersecting)&&autoBudget>0){autoBudget--;load()}},{root:dialog,rootMargin:'240px'});
  const interact=()=>{autoBudget=2;if(sentinel.getBoundingClientRect().top<dialog.getBoundingClientRect().bottom+240)load()};
  dialog.addEventListener('wheel',interact,{passive:true});dialog.addEventListener('touchmove',interact,{passive:true});
  sourceReaderCleanup=()=>{observer.disconnect();dialog.removeEventListener('wheel',interact);dialog.removeEventListener('touchmove',interact)};dialog.addEventListener('close',sourceReaderCleanup,{once:true});
  $('#sourceContinue').onclick=()=>{autoBudget=2;load()};$('#sourceBeginning')?.addEventListener('click',()=>openRetrievedSource(path,null,null,[],options));
  const move=async delta=>{let paragraphs=[...pages.querySelectorAll('.source-paragraph')];if(delta>0&&index>=paragraphs.length-1&&!ended){await load();paragraphs=[...pages.querySelectorAll('.source-paragraph')]};if(delta<0&&index===0&&loaded[0]?.history.length){const h=loaded[0].history;return openRetrievedSource(path,chunkId,h[h.length-1],h.slice(0,-1),options)}index=Math.max(0,Math.min(paragraphs.length-1,index+delta));paragraphs[index]?.focus({preventScroll:true});paragraphs[index]?.scrollIntoView({block:'start',behavior:'auto'})};
  $('#sourcePrevious').onclick=()=>move(-1);$('#sourceNextParagraph').onclick=()=>move(1);await load();if(seq===knowledgeReadSequence)observer.observe(sentinel);
}

async function toggleMessageContext(button){const panel=button.closest('.result-main').querySelector('.context-panel');if(!panel.hidden){panel.hidden=true;button.textContent='查看上下文';return}const d=await api('/api/search/context/'+button.dataset.messageContext);panel.innerHTML=d.messages.map(x=>`<div class="context-message ${x.is_core?'core':''}"><b>${x.is_core?'核心命中 · ':''}原始消息 ${esc(x.message_id)} · ${esc(x.role==='SYSTEM'?'系统通知':x.role==='USER'?'用户':'AI助手')}</b><p>${esc(x.content)}</p></div>`).join('');panel.hidden=false;button.textContent='收起上下文'}

const layerColors=['#9db7c8','#b8a37d','#8994a8','#7f9b99'];
function colorFor(value){let n=0;for(const c of String(value||''))n=(n*31+c.charCodeAt(0))>>>0;return layerColors[n%layerColors.length]}
let vectorPoints=[],vectorViewport={scale:1,tx:0,ty:0,minScale:.04,maxScale:120},vectorHover=null,vectorDrag=null,vectorMoved=false,vectorFrame=0;
function mapMatches(x,filter){if(filter==='all')return true;if(filter==='raw_chat')return x.source_type==='raw_chat';if(filter==='current')return x.knowledge_layer==='01_当前状态';if(filter==='project')return x.knowledge_layer==='02_项目';if(filter==='system')return x.knowledge_layer==='00_系统';return x.source_type!=='raw_chat'&&!['00_系统','01_当前状态','02_项目'].includes(x.knowledge_layer)}
function vectorScreen(p){return {x:p.x*vectorViewport.scale+vectorViewport.tx,y:p.y*vectorViewport.scale+vectorViewport.ty}}
function vectorEventPoint(e){const r=$('#vectorCanvas').getBoundingClientRect();return{x:e.clientX-r.left,y:e.clientY-r.top}}
function scheduleVectorDraw(){if(!vectorFrame)vectorFrame=requestAnimationFrame(()=>{vectorFrame=0;drawVectorMap()})}
function resizeVectorCanvas(){const c=$('#vectorCanvas'),r=c.getBoundingClientRect(),dpr=window.devicePixelRatio||1,w=Math.max(1,Math.round(r.width*dpr)),h=Math.max(1,Math.round(r.height*dpr));if(c.width!==w||c.height!==h){c.width=w;c.height=h}scheduleVectorDraw()}
function drawVectorMap(){const c=$('#vectorCanvas'),ctx=c.getContext('2d'),r=c.getBoundingClientRect(),dpr=window.devicePixelRatio||1;ctx.setTransform(dpr,0,0,dpr,0,0);ctx.clearRect(0,0,r.width,r.height);const zoom=vectorViewport.scale/vectorViewport.minScale,level=zoom<2?'far':zoom<7?'mid':'near',radius=level==='far'?1.25:level==='mid'?2.1:3,alpha=level==='far'?.2:level==='mid'?.45:.76;for(const p of vectorPoints){const s=vectorScreen(p);if(s.x<-12||s.y<-12||s.x>r.width+12||s.y>r.height+12)continue;ctx.globalAlpha=alpha;ctx.fillStyle=colorFor(p.knowledge_layer);ctx.beginPath();ctx.arc(s.x,s.y,radius,0,Math.PI*2);ctx.fill()}ctx.globalAlpha=1;const hovered=vectorPoints.find(p=>p.chunk_id===vectorHover),selected=vectorPoints.find(p=>p.chunk_id===mapSelected);if(hovered)drawVectorRing(ctx,vectorScreen(hovered),6,'#d9f1f7',1);if(selected)drawVectorRing(ctx,vectorScreen(selected),9,'#fff0bd',2);$('#mapZoom').textContent=`${zoom.toFixed(1)}×`}
function drawVectorRing(ctx,p,r,color,width){ctx.strokeStyle=color;ctx.lineWidth=width;ctx.beginPath();ctx.arc(p.x,p.y,r,0,Math.PI*2);ctx.stroke()}
function hitVector(point){let best=null,bestD=10*10;for(const p of vectorPoints){const s=vectorScreen(p),d=(s.x-point.x)**2+(s.y-point.y)**2;if(d<=bestD){best=p;bestD=d}}return best}
function fitVectorMap(){if(!vectorPoints.length)return;const c=$('#vectorCanvas'),r=c.getBoundingClientRect();if(r.width<120||r.height<120)return;const xs=vectorPoints.map(p=>p.x),ys=vectorPoints.map(p=>p.y),minX=Math.min(...xs),maxX=Math.max(...xs),minY=Math.min(...ys),maxY=Math.max(...ys),padding=42,scale=Math.min((r.width-padding*2)/Math.max(1,maxX-minX),(r.height-padding*2)/Math.max(1,maxY-minY));vectorViewport.minScale=scale;vectorViewport.scale=scale;vectorViewport.tx=r.width/2-(minX+maxX)/2*scale;vectorViewport.ty=r.height/2-(minY+maxY)/2*scale;scheduleVectorDraw()}
function centerSelected(){const p=vectorPoints.find(x=>x.chunk_id===mapSelected);if(!p)return;const r=$('#vectorCanvas').getBoundingClientRect();vectorViewport.tx=r.width/2-p.x*vectorViewport.scale;vectorViewport.ty=r.height/2-p.y*vectorViewport.scale;scheduleVectorDraw()}
function renderMap({fit=false}={}){vectorPoints=mapData.filter(x=>mapMatches(x,$('#layerFilter').value));$('#mapCount').textContent=`当前显示 ${vectorPoints.length} / 总 ${mapData.length}`;resizeVectorCanvas();if(fit)fitVectorMap();else scheduleVectorDraw()}
function visualDataVersion(){const lastOverview=window.jieduStudio?.overview||null;return lastOverview?`${lastOverview.vector_count}|${lastOverview.file_count}|${lastOverview.last_sync||''}`:'loaded'}
async function loadMap(){const version=visualDataVersion();if(mapReady&&mapDataVersion===version){if(mapData.length){resizeVectorCanvas();renderMap({fit:vectorViewport.minScale<=.04})}return}if(mapLoadPromise)return mapLoadPromise;const loading=$('#mapLoading');loading.hidden=false;mapLoadPromise=(async()=>{try{const response=await api('/api/map');mapData=Array.isArray(response)?response:(response.points||[]);if(response.status==='projection_missing'){const count=Number(response.vector_count||0);$('#mapCount').textContent=count?`${count} 段内容`:'还差一步「搜索准备」';loading.innerHTML=count?`<span>已有 ${count} 段内容，还没生成知识地图</span><button id="generateMapProjection" type="button" class="copy-button">生成知识地图</button>`:'<span>知识库还差一步「搜索准备」</span>';if(count)$('#generateMapProjection').onclick=()=>generateMapProjection(count);mapReady=true;mapDataVersion=version;return}renderMap({fit:vectorViewport.minScale<=.04});mapReady=true;mapDataVersion=version}finally{if(mapData.length)loading.hidden=true;mapLoadPromise=null}})();return mapLoadPromise}
async function generateMapProjection(count){if(!confirm(`生成知识地图\n会把 ${count} 段内容按意思摆到一张地图上，可能要等一会儿。`))return;const button=$('#generateMapProjection');button.disabled=true;button.textContent='正在生成知识地图…';try{const result=await apiPost('/api/map/generate',{owner_confirmed:true});showToast(result.source==='historical_projection'?'已恢复之前的知识地图':'知识地图已生成');mapReady=false;mapDataVersion=null;await loadMap()}catch(e){if(isRequestCancelled(e))return;showToast(e.message||'空间投影生成失败');button.disabled=false;button.textContent='生成空间投影'}}
const vectorCanvas=$('#vectorCanvas'),vectorTooltip=$('#vectorTooltip');
vectorCanvas.addEventListener('pointerdown',e=>{vectorCanvas.setPointerCapture(e.pointerId);vectorDrag={x:e.clientX,y:e.clientY,tx:vectorViewport.tx,ty:vectorViewport.ty};vectorMoved=false});
vectorCanvas.addEventListener('pointermove',e=>{const point=vectorEventPoint(e);if(vectorDrag){const dx=e.clientX-vectorDrag.x,dy=e.clientY-vectorDrag.y;if(Math.abs(dx)+Math.abs(dy)>3)vectorMoved=true;vectorViewport.tx=vectorDrag.tx+dx;vectorViewport.ty=vectorDrag.ty+dy;vectorTooltip.hidden=true;scheduleVectorDraw();return}const p=hitVector(point);vectorHover=p?.chunk_id||null;vectorTooltip.hidden=!p;if(p){vectorTooltip.style.left=`${Math.min(point.x+14,vectorCanvas.clientWidth-270)}px`;vectorTooltip.style.top=`${Math.max(8,point.y-20)}px`;vectorTooltip.innerHTML=`<b>${esc(p.document_title)}</b><span>${esc(p.message_id?`原始消息 ${p.message_id} · ${p.role}`:p.section_title)}</span><small>${esc(p.source_path)}</small>`}scheduleVectorDraw()});
vectorCanvas.addEventListener('pointerleave',()=>{if(!vectorDrag){vectorHover=null;vectorTooltip.hidden=true;scheduleVectorDraw()}});
vectorCanvas.addEventListener('pointerup',e=>{vectorCanvas.releasePointerCapture(e.pointerId);vectorDrag=null;if(vectorMoved)return;const p=hitVector(vectorEventPoint(e));mapSelected=p?.chunk_id||null;$('#returnSelected').hidden=!p;if(p)showMapInspector(p);else{$('#map').querySelector('.visual-shell').classList.remove('inspector-open');vectorTooltip.hidden=true}scheduleVectorDraw()});
vectorCanvas.addEventListener('wheel',e=>{e.preventDefault();const point=vectorEventPoint(e),old=vectorViewport.scale,factor=Math.exp(-e.deltaY*.0015),next=Math.max(vectorViewport.minScale*.65,Math.min(vectorViewport.minScale*120,old*factor)),ratio=next/old;vectorViewport.tx=point.x-(point.x-vectorViewport.tx)*ratio;vectorViewport.ty=point.y-(point.y-vectorViewport.ty)*ratio;vectorViewport.scale=next;scheduleVectorDraw()},{passive:false});
vectorCanvas.addEventListener('dblclick',e=>{e.preventDefault();fitVectorMap()});
$('#layerFilter').addEventListener('change',()=>renderMap({fit:true}));$('#fitMap').addEventListener('click',fitVectorMap);$('#returnSelected').addEventListener('click',centerSelected);new ResizeObserver(resizeVectorCanvas).observe($('#mapChart'));
function showMapInspector(d){
  const shell=$('#map').querySelector('.visual-shell'),before={...vectorViewport};shell.classList.add('inspector-open');const bodyCopy=copyId(d.content),idCopy=copyId(d.chunk_id);
  $('#mapInspector').innerHTML=`<div class="inspector-card"><button class="inspector-close" aria-label="关闭节点详情">×</button><span class="inspector-kicker">知识段落</span><h2>${esc(d.document_title)}</h2><div class="inspector-section">${esc(d.message_id?`原始消息 ${d.message_id} · ${d.role}`:d.section_title)}</div><div class="inspector-grid"><label>来自</label><span>${esc(d.source_path)}</span>${d.project?`<label>项目</label><span>${esc(d.project)}</span>`:''}</div><details class="connection-technical"><summary>技术详情</summary><div class="inspector-grid"><label>来源类型</label><span>${esc(d.source_type||'vault_document')}</span><label>消息编号</label><span>${esc(d.message_id||'—')}</span><label>角色</label><span>${esc(d.role||'—')}</span><label>标准化文件</label><span>${esc(d.standardized_file||'—')}</span><label>原始来源</label><span>${esc(d.raw_source||'—')}</span></div></details><div class="inspector-content">${esc(d.content)}</div><div id="similarMemories"></div><div class="inspector-actions"><button id="findSimilar" class="copy-button">看看意思相近的</button>&nbsp;<button class="copy-button" data-copy-id="${idCopy}">复制 ID</button>&nbsp;<button class="copy-button" data-copy-id="${bodyCopy}">复制正文</button></div></div>`;
  $('#mapInspector .inspector-close').addEventListener('click',()=>{shell.classList.remove('inspector-open');requestAnimationFrame(()=>{resizeVectorCanvas();scheduleVectorDraw()})});
  $('#findSimilar').addEventListener('click',async()=>{const rows=await api('/api/map/similar/'+encodeURIComponent(d.chunk_id));$('#similarMemories').innerHTML=`<div class="candidate-evidence">${rows.map(x=>`${esc(x.message_id?`原始消息 ${x.message_id}`:x.document_title)} · ${Number(x.similarity).toFixed(4)}`).join('<br>')}</div>`});
  vectorViewport=before;requestAnimationFrame(()=>{resizeVectorCanvas();scheduleVectorDraw()});
}

/* r46：「知识关系图」页（graph）无入口，连同 ECharts（约 1MB）一并删除 */

const memoryLayerNames={l0:'聊天原文',stable_core:'核心背景',live_context:'当前进展',bootstrap:'AI 开场读到的',mcp:'AI 读取方式',memory_writer:'自动保存到知识库'};
const memoryInterfaceCopy={
  memory_bootstrap:{title:'启动时读取我的背景',description:'让新的AI读取用户画像、协作规则、项目总表和当前状态。'},
  get_project_state:{title:'读取项目当前状态',description:'让AI查看指定项目现在做到哪里。'},
  search_memory:{title:'搜索长期记忆',description:'允许AI从完整知识财富中检索相关历史。'},
  get_raw_message:{title:'查看原始聊天',description:'可以让 AI 查到最原始的聊天和资料。'},
  save_raw_conversation:{title:'保存原始聊天',description:'可以保存新的聊天原文，不会改动已有资料。'},
  create_candidate:{title:'创建整理建议',description:'可以从聊天原文里整理出建议，交给你确认。'},
  submit_review:{title:'提交人工审核',description:'可以接受、修改或拒绝建议；接受后还要再确认一次才会保存。'},
  modify_profile:{title:'修改用户画像',description:'正式高层写入权限，当前禁止。'},
  modify_project_state:{title:'修改项目状态',description:'直接改项目资料，目前不允许。'},
  modify_collaboration_rule:{title:'修改协作规则',description:'正式协作规则写入权限，当前禁止。'},
  modify_ai_failure:{title:'修改AI错误教训',description:'正式错误教训写入权限，当前禁止。'},
  delete_memory:{title:'删除长期记忆',description:'删除真实长期记忆，当前禁止。'}
};
const memoryCallNames={memory_bootstrap:'启动记忆',get_project_state:'项目状态',search_memory:'混合检索',get_raw_message:'原始聊天',链路:'记忆链路'};
function statusClass(value){return ['就绪','已启用','进行中'].includes(value)?'ready':['草稿'].includes(value)?'draft':['未启用','未就绪'].includes(value)?'offline':'neutral'}
let organizeReadEpoch=0;
const organizeLoads=new Map();
function organizeRead(url,epoch=organizeReadEpoch){const target=new URL(url,location.origin);target.searchParams.set('view_revision',String(epoch));return api(target.pathname+target.search,{ttl:0,force:true,scope:'organize-shared'})}
function onceOrganize(key,loader){const epoch=organizeReadEpoch,identity=epoch+':'+key;if(organizeLoads.has(identity))return organizeLoads.get(identity);const promise=Promise.resolve().then(()=>loader(epoch)).finally(()=>{if(organizeLoads.get(identity)===promise)organizeLoads.delete(identity)});organizeLoads.set(identity,promise);return promise}
function loadMemoryHub(){return onceOrganize('hub',async epoch=>{
  $('#organizeLoadState')?.remove();
  const sections=[['整理建议',loadMemoryCandidates],['原始来源',loadOriginalArchives],['整理的资料',loadManualExtraction],['持续更新',loadContinuousTasks]];
  const results=await Promise.allSettled(sections.map(([,loader])=>loader()));
  if(epoch!==organizeReadEpoch)return;
  const failed=results.map((result,index)=>result.status==='rejected'&&result.reason?.name!=='AbortError'?sections[index][0]:null).filter(Boolean);
  if(failed.length)throw Object.assign(Error(failed.join('、')+'读取失败；已显示的内容仍可查看，请重试。'),{partial:true});
})}
// The page indicator owns its timeout. Keep this promise alive so late success
// clears the warning instead of leaving a permanently rejected Promise.race.
function loadMemoryHubBounded(){return loadMemoryHub()}
let archiveProgressTimer=null;
function archiveProgressLine(history,title){
  const known=history.known_total==null?null:Math.max(0,Number(history.known_total)||0),checked=history.checked==null?null:Math.max(0,Number(history.checked)||0);
  const unit=history.unit==='files'?'份来源文件':'条来源记录',archivedUnit=history.unit==='files'?'条消息':'条记录';
  const count=value=>value==null?'待确认':Math.max(0,Number(value)||0);
  const percent=known>0&&checked!=null?Math.min(100,Math.floor(checked/known*100)):null;
  return `<div class="archive-progress-line"><label>${esc(title)} · 已检查 ${count(checked)} / ${known===null?'可读总量待确定':known} ${unit}${percent===null?'':` · 检查进度 ${percent}%`}${history.total_is_dynamic?' · 来源总量可能变化':''}${known===null?'<progress aria-label="历史检查进度，总量待确定"></progress>':`<progress max="${Math.max(known,1)}" value="${Math.min(checked||0,Math.max(known,1))}" aria-label="历史检查进度"></progress>`}</label><div class="archive-progress-counts"><span>已归档 <b>${count(history.archived)}</b> ${archivedUnit}</span><span>失败或来源缺失 <b>${count(history.failed_missing)}</b> ${unit}</span><span>排除 <b>${count(history.excluded)}</b> ${unit}</span><span>待核对 <b>${count(history.needs_review)}</b> ${unit}</span></div>${history.last_error?`<p role="status">最近错误：${esc(compactText(history.last_error,100))}</p>`:''}</div>`;
}
function archiveProgressCard(name,source){
  const history=source?.history||{},live=source?.live||{};
  const label={running:'正在补齐',watching:'持续监听',waiting:'等待首次同步',complete:'本批已检查',completed:'本批已检查',completed_with_issues:'已检查，仍有待核对内容',completed_with_review:'已检查，仍有待核对记录',paused:'已暂停',error:'需要检查',not_started:'尚未开始',not_connected:'等待接入'};
  const parts=source?.detected===false?'':history.by_source?.length?history.by_source.map(row=>archiveProgressLine(row,row.source==='jsonl'?'会话日志':row.source?.startsWith('sqlite')?'SQLite 历史':'历史来源')).join(''):archiveProgressLine(history,'历史补齐');
  return `<article class="archive-progress-card"><div class="archive-progress-head"><h3>${name}</h3><span>${esc(label[history.status]||history.status||'状态待核对')}</span></div>${!source?.detected?'<p>本机尚未发现该来源。</p>':!source.readable?'<p>已发现来源，但暂不可读。</p>':''}${parts}${parts?'<p>这是已经检查过的比例，不一定都存成功了。</p>':''}${source?.review_events?`<p role="status">仍有 ${Number(source.review_events)} 份内容没认出来，暂时没存下来。</p>`:''}${source?.last_error?`<p role="status">最近错误：${esc(compactText(source.last_error,100))}</p>`:''}<p>新消息监听：${esc(label[live.status]||live.status||'状态待核对')}${live.last_message_at?` · 最近消息 ${esc(formatTime(live.last_message_at))}`:''}${live.saved_messages!=null?` · 已保存 ${Number(live.saved_messages)||0} 条`:''}</p></article>`;
}
/* B2：聊天记录页的来源显示名与「过程记录」。
   Cursor、DSH 等 7 个来源除了标准问答，还另存了 AI 干活时的过程记录（以前叫「进度原文」）。
   以前点这些来源会先弹一个拦路弹窗；现在点任何来源都直接筛选会话列表，过程记录收进对话右上角，点开才读。 */
const ARCHIVE_SOURCE_NAMES={codex:'Codex',chatgpt:'ChatGPT Web',hermes:'Hermes',dsh:'DSH',claude:'Claude',cursor:'Cursor',workbuddy:'WorkBuddy',opencode:'OpenCode',zcode:'ZCode',doubao:'豆包',kimi:'Kimi Work',antigravity:'Antigravity'};
const archiveSourceName=id=>ARCHIVE_SOURCE_NAMES[id]||id||'未知来源';
const PROGRESS_SOURCES=new Set(['cursor','dsh','antigravity','workbuddy','opencode','zcode','kimi']);
function sessionStepsPanel(session){
  if(!PROGRESS_SOURCES.has(session.client))return '';
  const sourceSession=session.source_session_id||session.session_id||'';
  return `<details class="raw-progress" data-progress-source="${esc(session.client)}" data-progress-session="${esc(sourceSession)}"><summary>过程记录</summary><div class="raw-progress-body"></div></details>`;
}
/* 过程记录是个小浮层：点外面或按 Esc 收起 */
document.addEventListener('click',event=>{const open=document.querySelector('#archives .raw-progress[open]');if(open&&!open.contains(event.target))open.open=false});
document.addEventListener('keydown',event=>{if(event.key!=='Escape')return;const open=document.querySelector('#archives .raw-progress[open]');if(open){open.open=false;open.querySelector('summary')?.focus()}});
async function loadSessionStepsPanel(panel){
  if(panel.dataset.loaded)return;panel.dataset.loaded='1';
  const body=panel.querySelector('.raw-progress-body'),source=panel.dataset.progressSource,session=panel.dataset.progressSession;
  body.innerHTML='<p class="raw-progress-note" role="status"><i class="raw-progress-spin" aria-hidden="true"></i>正在读取过程记录…</p>';
  try{
    const detail=await api(`/api/local-chat-collectors/${encodeURIComponent(source)}/conversations/${encodeURIComponent(session)}?t=${Date.now()}`,{ttl:0,force:true,scope:'archive-detail'});
    if(!panel.isConnected)return;
    const steps=(detail.messages||[]).filter(x=>!['user','assistant'].includes(String(x.role||'').toLowerCase()));
    body.innerHTML=steps.length?`<p class="raw-progress-note">AI 回答之前的思路和操作过程，共 ${steps.length} 条${detail.progress_has_more?'（只显示了一部分）':''}。只供回看，不会存成线索。</p>${steps.map(x=>`<article class="raw-progress-step"><small>${esc(formatTime(x.timestamp))}</small><div class="md-body">${renderRichMarkdown(x.text||'')}</div></article>`).join('')}`:'<p class="raw-progress-note">这场对话没有额外的过程记录。</p>';
  }catch(error){
    if(isRequestCancelled(error)){delete panel.dataset.loaded;return}
    delete panel.dataset.loaded;
    body.innerHTML=`<p class="raw-progress-note">${error?.status===404?'这场对话没有单独保存过程记录。':'暂时读不到过程记录。'}</p>${error?.status===404?'':'<button type="button" class="copy-button" data-progress-retry>重试</button>'}`;
    body.querySelector('[data-progress-retry]')?.addEventListener('click',()=>loadSessionStepsPanel(panel));
  }
}
async function openCursorCollection(){
  const [status,found]=await Promise.all([
    api('/api/local-chat-collectors/cursor/status?t='+Date.now(),{ttl:0,force:true}),
    api('/api/local-chat-collectors/cursor/discover?t='+Date.now(),{ttl:0,force:true})]);
  const dialog=document.createElement('dialog');dialog.className='wide-dialog';
  const sessions=found.sessions||[];
  dialog.innerHTML=`<div class="dialog-head"><h2>Cursor 保存哪些聊天</h2><button type="button" class="icon-button" data-close aria-label="关闭">×</button></div><p>仅在 Cursor 已完成真实连接与读取验证后启用。来源只读；只把用户正文和成功结束的最终答复放进标准档案。进度原文单独可查，附件尚未真实验证。</p><p>当前：${status.ever_configured?status.enabled?'已启用':'已暂停':'等待你接入'} · 已发现 ${sessions.length} 个本机会话。</p><label><input type="radio" name="cursor-policy" value="selected" checked>只保存勾选的对话</label><label><input type="radio" name="cursor-policy" value="all">全部本机可读会话及以后新增会话</label><div class="original-archive-list">${sessions.map(x=>`<label><input type="checkbox" data-cursor-session="${esc(x.session_id)}" ${status.selected_session_ids?.includes(x.session_id)?'checked':''}>${esc(x.session_id)}</label>`).join('')||'<p>尚无可读转录会话。</p>'}</div><p id="cursorCollectionFeedback" role="status"></p><div class="dialog-actions"><button type="button" class="secondary" data-pause>暂停保存</button><button type="button" class="primary" data-confirm>确认范围并启用</button></div>`;
  const submit=async policy=>{const selected=[...dialog.querySelectorAll('[data-cursor-session]:checked')].map(x=>x.dataset.cursorSession),feedback=dialog.querySelector('#cursorCollectionFeedback');feedback.textContent='正在保存…';try{await apiPost('/api/local-chat-collectors/cursor/configure',{policy,selected_session_ids:selected,owner_confirmed:true});feedback.textContent=policy==='paused'?'已暂停，已存的聊天和保存进度都还在。':'范围已确认，下一次检查时开始保存。';await loadArchiveProgress()}catch(error){feedback.textContent=protectionMessage(error,'设置未生效')}};
  dialog.querySelector('[data-confirm]').onclick=()=>submit(dialog.querySelector('input[name="cursor-policy"]:checked').value);
  dialog.querySelector('[data-pause]').onclick=()=>submit('paused');
  dialog.querySelector('[data-close]').onclick=()=>dialog.close();
  dialog.addEventListener('close',()=>dialog.remove(),{once:true});document.body.append(dialog);dialog.showModal();
}
/* 来源条两端：还有内容可滚时才显示渐隐边，滚到头就收起 */
function syncChipEdges(el){const max=el.scrollWidth-el.clientWidth;el.classList.toggle('fade-start',el.scrollLeft>4);el.classList.toggle('fade-end',max-el.scrollLeft>4)}
addEventListener('resize',()=>{const chips=document.querySelector('#archives .arc-chips');if(chips)syncChipEdges(chips)},{passive:true});
/* B2-r3：聊天记录页零等待——来源条与对话列表的会话内缓存（外加一份很小的首屏缓存放在 localStorage，重启后第一屏也不用等） */
const ARCHIVE_SOURCES_KEY='jiedu.archives.sources.v1',ARCHIVE_FIRST_LIST_KEY='jiedu.archives.firstList.v1',ARCHIVE_SNAP_MAX_AGE=24*3600*1000;
let archiveSourcesMemo=null,archiveProgressDeferTimer=0,archiveProgressSequence=0;
const archiveSnapWsId=()=>workspaceRuntime?.workspace_id||knowledgeObjectState?.workspace_id||'';
function archiveSourcesCached(){if(archiveSourcesMemo)return archiveSourcesMemo;try{const c=JSON.parse(localStorage.getItem(ARCHIVE_SOURCES_KEY)||'null'),ws=archiveSnapWsId();if(c?.status?.sources&&Date.now()-Number(c.at||0)<=ARCHIVE_SNAP_MAX_AGE&&(!ws||!c.ws||c.ws===ws))return archiveSourcesMemo=c.status}catch(e){}return null}
function archiveSourcesRemember(status){archiveSourcesMemo=status;try{localStorage.setItem(ARCHIVE_SOURCES_KEY,JSON.stringify({at:Date.now(),ws:archiveSnapWsId(),status:{generated_at:status.generated_at,hidden_client_types:status.hidden_client_types,sources:(status.sources||[]).map(({id,source_id,participating,configured,enabled,paused,detected,source_detected,readable,last_error,issue_severity,unified_status,unified_label,unified_hint,connection_mode,mcp_connected,local_collector_active,live,history})=>({id,source_id,participating,configured,enabled,paused,detected,source_detected,readable,last_error,issue_severity,unified_status,unified_label,unified_hint,connection_mode,mcp_connected,local_collector_active,live:live&&{status:live.status,last_message_at:live.last_message_at,saved_messages:live.saved_messages},history:history&&{status:history.status,archived:history.archived,by_source:(history.by_source||[]).map(r=>({archived:r.archived}))}}))}}))}catch(e){}}
function paintArchiveProgress(host,status){
    hiddenClientTypes=new Set(status.hidden_client_types||[]);
    const names=ARCHIVE_SOURCE_NAMES;
    const order=['codex','hermes','cursor','dsh','claude','workbuddy','opencode','zcode','doubao','kimi','antigravity'];
    const rows=order.map(id=>status.sources?.find(source=>source.id===id)).filter(source=>source&&!hiddenClientTypes.has(source.id));
    const saved=source=>source.history?.by_source?.length?source.history.by_source.reduce((sum,row)=>sum+(Number(row.archived)||0),0):Math.max(Number(source.history?.archived)||0,Number(source.live?.saved_messages)||0);
    const participating=source=>Boolean(source.participating??source.configured);
    const visible=rows.filter(source=>participating(source)||saved(source)>0);
    /* B2：来源状态只说三态——已连接 / 未连接 / 需处理（优先用后端 unified_* 字段，旧后台按同样规则兜底） */
    /* B2-r2：与首页、连接 AI、故障排查同一份综合状态（MCP 连接 + 本机自动保存） */
    const unified=source=>window.jieduAiState?.toolState?window.jieduAiState.toolState(source.id,source):{state:participating(source)&&!source.paused?'ok':'off',label:participating(source)&&!source.paused?'已连接':'未连接',hint:''};
    const tone=source=>({ok:'ok',warn:'warn'})[unified(source).state]||'idle';
    const chipNote=source=>{const u=unified(source);return u.state==='ok'&&source.live?.last_message_at?'最近 '+formatTime(source.live.last_message_at):u.hint};
    const total=visible.reduce((sum,source)=>sum+saved(source),0);
    const chip=source=>{const u=unified(source);return `<div class="arc-chip ${tone(source)} ${archiveListState.client===source.id?'is-on':''}" title="${esc(u.label+(u.hint?' · '+u.hint:''))}"><button type="button" class="arc-chip-main" data-archive-view="${esc(source.id)}" aria-pressed="${archiveListState.client===source.id}"><i class="arc-dot"></i><b>${esc(names[source.id]||source.id)}</b><span>${saved(source).toLocaleString('zh-CN')}</span><small>${esc(u.label)}${chipNote(source)?' · '+esc(chipNote(source)):''}</small></button>${u.state==='warn'?`<button type="button" class="arc-chip-fix" data-archive-manage="${esc(source.id)}">去处理</button>`:''}</div>`};
    const html=`<div class="arc-sources"><div class="arc-chips"><div class="arc-chip all ${archiveListState.client==='all'?'is-on':''}"><button type="button" class="arc-chip-main" data-archive-view="all" aria-pressed="${archiveListState.client==='all'}"><b>全部来源</b><span>${total.toLocaleString('zh-CN')}</span><small>条已保存消息</small></button></div>${visible.map(chip).join('')||'<p class="arc-none">还没有保存过聊天</p>'}</div><div class="arc-tools"><button id="refreshArchiveProgress" type="button" class="copy-button arc-icon" title="刷新 · 状态更新于 ${esc(formatTime(status.generated_at))}" aria-label="刷新"><svg viewBox="0 0 24 24" width="16" height="16" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round"><path d="M20 11a8 8 0 1 0-2.3 5.7"/><path d="M20 4v7h-7"/></svg></button><button type="button" id="openArchiveSources" class="copy-button">管理来源</button><button type="button" id="openOfficialExport" class="copy-button">导入 ChatGPT / Claude 导出包</button></div></div>`;
    /* 数据没变就不重建：只更新刷新按钮上的时间；用户正在点按时也先不重绘，下一轮再说，避免吞点击 */
    const renderSig=html.replace(/title="刷新 · 状态更新于 [^"]*"/,'');const refreshTitle='刷新 · 状态更新于 '+formatTime(status.generated_at);
    if(host.dataset.renderSig===renderSig&&host.querySelector('#refreshArchiveProgress')){host.querySelector('#refreshArchiveProgress').title=refreshTitle;return}
    if(host.dataset.renderSig&&window.jieduUserBusy?.(host)){clearTimeout(archiveProgressDeferTimer);archiveProgressDeferTimer=setTimeout(()=>{if(activePage==='archives'&&archiveSourcesMemo)paintArchiveProgress(host,archiveSourcesMemo)},750);return}
    clearTimeout(archiveProgressDeferTimer);
    const keepScroll=host.querySelector('.arc-chips')?.scrollLeft||0;
    host.dataset.renderSig=renderSig;host.innerHTML=html;
    const chips=host.querySelector('.arc-chips');if(chips){chips.scrollLeft=keepScroll;syncChipEdges(chips);chips.addEventListener('scroll',()=>syncChipEdges(chips),{passive:true});
      /* 鼠标滚轮竖着滚时也能横向浏览来源条 */
      chips.addEventListener('wheel',event=>{if(Math.abs(event.deltaY)>Math.abs(event.deltaX)&&chips.scrollWidth>chips.clientWidth){chips.scrollLeft+=event.deltaY;event.preventDefault()}},{passive:false})}
    host.querySelector('#refreshArchiveProgress').onclick=event=>{const b=event.currentTarget;b.disabled=true;b.setAttribute('aria-busy','true');host.dataset.renderSig='';loadArchiveProgress({manual:true}).then(()=>showToast('聊天保存状态已刷新')).finally(()=>{if(b.isConnected){b.disabled=false;b.removeAttribute('aria-busy')}})};
    host.querySelector('#openArchiveSources').onclick=()=>switchPage('access');host.querySelector('#openOfficialExport').onclick=openOfficialExportDialog;
    host.querySelectorAll('[data-archive-view]').forEach(button=>button.onclick=()=>{
      const id=button.dataset.archiveView;if(archiveListState.client===id&&!$('#rawSessionList')?.classList.contains('is-refreshing'))return;
      archiveListState.client=id;archiveListState.offset=0;host.dataset.renderSig='';
      host.querySelectorAll('.arc-chip').forEach(c=>{const on=c.querySelector('[data-archive-view]')?.dataset.archiveView===id;c.classList.toggle('is-on',on);c.querySelector('[data-archive-view]')?.setAttribute('aria-pressed',String(on))});
      button.closest('.arc-chip')?.scrollIntoView({behavior:'smooth',block:'nearest',inline:'nearest'});loadRawSessions();
    });
    host.querySelectorAll('[data-archive-manage]').forEach(button=>button.onclick=()=>{
      const id=button.dataset.archiveManage;
      if(['codex','hermes'].includes(id)){
        switchPage('troubleshooting');window.jieduDiag?.select(id);
      }else{switchPage('access');setTimeout(()=>document.getElementById('local-chat-'+id)?.scrollIntoView({behavior:'smooth',block:'center'}),0)}
    });
}
async function loadArchiveProgress(options={}){
  const host=$('#archiveProgress');if(!host)return;clearTimeout(archiveProgressTimer);
  if(document.hidden&&host.dataset.renderSig){if(activePage==='archives')archiveProgressTimer=setTimeout(loadArchiveProgress,60000);return}
  const sequence=++archiveProgressSequence;
  try{
    /* 手动刷新带 refresh=1，绕过后端短缓存；顺带让共享连接状态也强制核对一次，四个页面同时更新 */
    const manual=options?.manual===true;if(manual)window.jieduAiState?.refresh({force:true});else if(window.jieduAiState&&!window.jieduAiState.ready)window.jieduAiState.refresh();
    /* B2-r3：来源条先用上一次的结果（本次会话内存，或上次打开时存下的首屏缓存）立刻画出来，再静默对一遍新数据 */
    if(!host.dataset.renderSig){const cached=archiveSourcesCached();if(cached)paintArchiveProgress(host,cached)}
    const status=await api('/api/local-sources/status?t='+Date.now()+(manual?'&refresh=1':''),{ttl:0,force:true});
    if(sequence!==archiveProgressSequence||activePage!=='archives')return;
    archiveSourcesRemember(status);paintArchiveProgress(host,status);
  }catch(error){if(sequence!==archiveProgressSequence)return;if(!isRequestCancelled(error)&&!host.dataset.renderSig){host.innerHTML='<div class="arc-sources arc-error"><p role="status">暂时读不到聊天来源的情况，已保存的聊天不受影响。</p><button id="refreshArchiveProgress" type="button" class="copy-button">重试</button></div>';host.querySelector('#refreshArchiveProgress')?.addEventListener('click',()=>loadArchiveProgress({manual:true}))}}
  finally{clearTimeout(archiveProgressTimer);if(activePage==='archives')archiveProgressTimer=setTimeout(loadArchiveProgress,document.hidden?60000:18000)}
}
async function loadArchivesHub(){const list=$('#rawSessionList'),bar=$('#archiveProgress');if(bar&&!bar.dataset.renderSig){const c=archiveSourcesCached();if(c)paintArchiveProgress(bar,c)}if(list&&!list.children.length){const key=archiveListKey(),cached=archiveCachedList(key);if(cached){renderRawSessionList(list,cached,key);list.classList.add('is-syncing')}else list.innerHTML=loadingState('正在读取聊天记录…')}try{const visibility=await api('/api/client-access/visibility?t='+Date.now(),{ttl:0,force:true});hiddenClientTypes=new Set(visibility.hidden_client_types||[]);await Promise.all([loadRawSessions(),loadArchiveProgress()])}catch(e){if(isRequestCancelled(e))return;if(e.name==='AbortError')return;if(list){list.classList.remove('is-syncing','is-refreshing');list.setAttribute('aria-busy','false');if(!list.dataset.listSig){list.dataset.listSig='';list.dataset.listKey='';list.innerHTML=errorState(isIdentityError(e)?'本机读取身份失效':'聊天记录暂时无法读取',e);list.querySelector('[data-async-retry]')?.addEventListener('click',loadArchivesHub)}}showToast(protectionMessage(e,'聊天记录读取失败'))}}
/* 导入 ChatGPT / Claude 官方导出包：先扫描预览，再确认导入。
   文件走表单上传（字段 file），超大导出包改填本机路径（JSON）；换了文件或路径就清掉旧预览，避免两步之间错配。 */
const OFFICIAL_EXPORT_API='/api/original-archives/official-export/',OFFICIAL_EXPORT_NAMES={chatgpt:'ChatGPT',claude:'Claude'};
const officialExport={mode:'file',file:null,path:'',preview:null,platform:'auto',busy:'',controller:null};
const officialCount=value=>Array.isArray(value)?value.length:Math.max(0,Number(value)||0);
const officialTotal=d=>officialCount(d?.session_count)||officialCount(d?.new_sessions)+officialCount(d?.existing_sessions);
const OFFICIAL_STAGE_NAMES={read:'读取',parse:'解析',scan:'扫描',session:'保存对话',sessions:'保存对话',conversation:'保存对话',message:'保存消息',messages:'保存消息',attachment:'保存附件',attachments:'保存附件',convert:'提取文字',conversion:'提取文字',ocr:'识别图片文字',dedupe:'查重',archive:'保存',import:'导入',save:'保存'};
const officialPath=value=>String(value??'').trim().replace(/^["'“”]+|["'“”]+$/g,'').trim();
/* 失败条目只拼出人能看懂的一句话：哪个对话/附件、在哪一步、为什么；绝不把原始 JSON 摆到主界面 */
function officialErrorText(item){
  if(item==null)return '';if(typeof item!=='object')return String(item);
  const pick=value=>typeof value==='string'||typeof value==='number'?String(value).trim():'';
  const name=pick(item.title)||pick(item.attachment)||pick(item.name)||'',stage=OFFICIAL_STAGE_NAMES[String(item.stage||'').toLowerCase()]||'';
  const reason=pick(item.error)||pick(item.message)||pick(item.reason)||pick(item.detail)||'原因没有说明';
  const label=[name?`「${name}」`:'',stage?stage+'时':''].filter(Boolean).join('');
  return label?`${label}：${reason}`:reason;
}
const officialList=value=>(Array.isArray(value)?value:value?[value]:[]).map(officialErrorText).filter(Boolean);
async function officialExportRequest(step,convert,signal){
  const url=OFFICIAL_EXPORT_API+step,platform=step==='import'?officialExport.platform:'auto';
  const send=async()=>{
    if(!protectionCsrf||Date.now()-protectionCsrfAt>CSRF_FRESH_MS)await loadProtectionStatus({quiet:true});
    const headers={'x-jiedu-local-action':'1','x-jiedu-csrf':protectionCsrf};let body;
    /* 表单上传不手动写 Content-Type，交给浏览器带上分隔符 */
    if(officialExport.mode==='file'){body=new FormData();body.append('file',officialExport.file,officialExport.file.name);body.append('platform',platform);body.append('convert_attachments',convert?'true':'false')}
    else{headers['content-type']='application/json';body=JSON.stringify({path:officialExport.path,platform,convert_attachments:convert})}
    return fetch(url,{method:'POST',headers,body,signal});
  };
  let response=await send();
  if([401,403,419].includes(response.status)){const before=protectionCsrf;protectionCsrfAt=0;await loadProtectionStatus({quiet:true});if(protectionCsrf&&protectionCsrf!==before)response=await send()}
  if(!response.ok)throw Object.assign(Error(await response.text()),{status:response.status});
  /* 预览只读不动缓存；真正导入后才清聊天记录相关缓存 */
  if(step==='import'){invalidateAfterPost(url);organizeReadEpoch++;archiveListCache.clear()}return response.json();
}
function officialExportDialog(){
  let dialog=$('#officialExportDialog');if(dialog)return dialog;
  dialog=document.createElement('dialog');dialog.id='officialExportDialog';dialog.className='wide-dialog official-export-dialog';dialog.setAttribute('aria-labelledby','officialExportTitle');
  dialog.innerHTML=`<form method="dialog" novalidate><div class="dialog-head"><div><small>聊天记录</small><h2 id="officialExportTitle">导入 ChatGPT / Claude 导出包</h2></div><button type="button" class="icon-button" data-official-close aria-label="关闭">×</button></div>
<div class="official-export-body"><p class="official-export-intro">在 ChatGPT 或 Claude 的设置里申请「导出数据」，把收到的 .zip 原样交给界渡就行。先扫描看看里面有什么，确认后再导入；已经存过的对话会自动跳过，不会重复。</p>
<div id="officialExportDrop" class="manual-dropzone official-export-drop" tabindex="0" role="button" aria-label="选择或拖入导出包"><b id="officialExportFileName">把导出的 .zip 拖到这里</b><span>也可以</span><button type="button" class="copy-button" id="officialExportChoose">选择文件</button><input type="file" id="officialExportFile" accept=".zip,application/zip" hidden></div>
<label id="officialExportPathWrap" class="official-export-path" hidden>导出包在这台电脑上的位置<input id="officialExportPath" spellcheck="false" autocomplete="off" placeholder="例如 D:\\下载\\chatgpt-export.zip"></label>
<button type="button" id="officialExportMode" class="official-export-mode">导出包太大？改填本机路径</button>
<div id="officialExportStatus" class="official-export-status" role="status" aria-live="polite"></div>
<div id="officialExportPreview" class="official-export-preview"></div>
<label id="officialExportConvertWrap" class="official-export-convert" hidden><input type="checkbox" id="officialExportConvert"><span>顺手提取文档和图片里的文字<small>会多花一些时间，不勾也能导入，以后可以再做</small></span></label></div>
<div class="dialog-actions"><button type="button" class="secondary" data-official-close>关闭</button><button type="button" id="officialExportScan" class="copy-button">扫描预览</button><button type="button" id="officialExportImport" class="primary" disabled>确认导入</button></div></form>`;
  document.body.append(dialog);
  const input=dialog.querySelector('#officialExportFile'),drop=dialog.querySelector('#officialExportDrop');
  dialog.querySelector('#officialExportChoose').onclick=event=>{event.stopPropagation();input.click()};
  drop.addEventListener('click',event=>{if(event.target===drop||event.target.closest('#officialExportFileName,span'))input.click()});
  drop.addEventListener('keydown',event=>{if(event.target!==drop||(event.key!=='Enter'&&event.key!==' '))return;event.preventDefault();if(officialExport.busy)return;input.click()});
  input.addEventListener('change',()=>{if(input.files?.[0])officialExportPick(input.files[0]);input.value=''});
  ['dragenter','dragover'].forEach(name=>drop.addEventListener(name,event=>{event.preventDefault();if(!officialExport.busy)drop.classList.add('active')}));
  ['dragleave','drop'].forEach(name=>drop.addEventListener(name,event=>{event.preventDefault();drop.classList.remove('active')}));
  drop.addEventListener('drop',event=>{if(!officialExport.busy&&event.dataTransfer?.files?.[0])officialExportPick(event.dataTransfer.files[0])});
  const pathInput=dialog.querySelector('#officialExportPath');
  pathInput.addEventListener('input',()=>{officialExport.path=officialPath(pathInput.value);officialExportReset()});
  /* 兼容 Windows「复制文件地址」带的双引号；回车直接扫描，不会误关弹层 */
  pathInput.addEventListener('blur',()=>{if(pathInput.value!==officialExport.path)pathInput.value=officialExport.path});
  pathInput.addEventListener('keydown',event=>{if(event.key!=='Enter'||event.isComposing)return;event.preventDefault();pathInput.value=officialExport.path;if(!officialExport.busy&&officialExport.path)officialExportScan()});
  dialog.querySelector('form').addEventListener('submit',event=>event.preventDefault());
  dialog.querySelectorAll('[data-official-close]').forEach(button=>button.addEventListener('click',()=>{if(officialExport.busy!=='import')dialog.close()}));
  dialog.querySelector('#officialExportMode').onclick=()=>officialExportSetMode(officialExport.mode==='file'?'path':'file');
  dialog.querySelector('#officialExportScan').onclick=officialExportScan;
  dialog.querySelector('#officialExportImport').onclick=officialExportImport;
  dialog.addEventListener('cancel',event=>{if(officialExport.busy==='import'){event.preventDefault();officialExportStatus('正在导入，完成前请先别关闭这个窗口。')}});
  dialog.addEventListener('close',()=>officialExport.controller?.abort());
  return dialog;
}
function openOfficialExportDialog(){
  const dialog=officialExportDialog();if(dialog.open)return;
  if(!officialExport.busy){officialExportReset({quiet:true});officialExportStatus('')}
  officialExportSync();dialog.showModal();dialog.querySelector(officialExport.mode==='file'?'#officialExportDrop':'#officialExportPath')?.focus();
}
function officialExportStatus(text,{tone='',html=''}={}){const host=$('#officialExportStatus');if(!host)return;host.className='official-export-status'+(tone?' is-'+tone:'');if(html)host.innerHTML=html;else host.textContent=text}
function officialExportReset({quiet=false}={}){
  const had=!!(officialExport.preview||$('#officialExportPreview')?.childElementCount);officialExport.preview=null;officialExport.platform='auto';
  const preview=$('#officialExportPreview');if(preview)preview.innerHTML='';
  const convert=$('#officialExportConvert');if(convert)convert.checked=false;
  if(had&&!quiet)officialExportStatus('换了导出包，请重新扫描预览。');
  officialExportSync();return had;
}
function officialExportPick(file){
  officialExport.file=file;$('#officialExportFileName').textContent=file.name;const had=officialExportReset({quiet:true});
  if(!/\.zip$/i.test(file.name))officialExportStatus('请选择 .zip 格式的导出包（从 ChatGPT 或 Claude 下载到的原始文件）。',{tone:'warn'});
  else officialExportStatus(had?'换了导出包，请重新扫描预览。':'已选好，点「扫描预览」看看里面有什么。');
}
function officialExportSetMode(mode){
  if(officialExport.busy)return;officialExport.mode=mode;officialExportReset({quiet:true});officialExportStatus(mode==='path'?'填好导出包在电脑上的完整位置，再点「扫描预览」。':'');
  officialExportSync();$(mode==='path'?'#officialExportPath':'#officialExportDrop')?.focus();
}
function officialExportSync(){
  const dialog=$('#officialExportDialog');if(!dialog)return;const path=officialExport.mode==='path',busy=!!officialExport.busy;
  dialog.querySelector('#officialExportDrop').hidden=path;dialog.querySelector('#officialExportPathWrap').hidden=!path;
  dialog.querySelector('#officialExportMode').textContent=path?'改回直接选文件':'导出包太大？改填本机路径';
  const ready=path?!!officialExport.path:!!officialExport.file&&/\.zip$/i.test(officialExport.file.name);
  dialog.querySelector('#officialExportScan').disabled=busy||!ready;
  dialog.querySelector('#officialExportImport').disabled=busy||!officialExport.preview||!officialTotal(officialExport.preview);
  dialog.querySelector('#officialExportConvertWrap').hidden=!officialExport.preview;
  dialog.querySelectorAll('#officialExportMode,#officialExportChoose,#officialExportPath,#officialExportConvert').forEach(node=>node.disabled=busy);
  dialog.querySelectorAll('[data-official-close]').forEach(node=>node.disabled=officialExport.busy==='import');
  dialog.querySelector('#officialExportDrop').classList.toggle('is-busy',busy);dialog.setAttribute('aria-busy',String(busy));
}
function officialExportFailure(error,step){
  if(error?.name==='AbortError')return;
  const status=error?.status;
  if(status===413&&officialExport.mode==='file'){officialExportStatus('',{tone:'warn',html:'<b>这个导出包太大，没法直接上传。</b><span>不用解压，改填它在这台电脑上的位置就行。</span><button type="button" class="copy-button" id="officialExportUsePath">改填本机路径</button>'});$('#officialExportUsePath').onclick=()=>officialExportSetMode('path');return}
  if(status===404||status===405){officialExportStatus('',{tone:'warn',html:'<b>这个版本的界渡还不能导入官方导出包。</b><span>把界渡更新到最新版后再试；已经存好的聊天不受影响。</span>'});return}
  const raw=String(error?.message||'').trim();
  officialExportStatus('',{tone:'error',html:`<b>${esc(step==='import'?'导入没有完成':'扫描没有完成')}</b><span>${esc(protectionMessage(error,'请稍后重试'))}</span>${raw?`<details class="connection-technical"><summary>查看详情</summary><pre>${esc((status?'HTTP '+status+'\n':'')+raw.slice(0,2000))}</pre></details>`:''}`});
}
function officialStat(label,value,note=''){return `<div><dt>${esc(label)}</dt><dd>${esc(String(value))}</dd>${note?`<small>${esc(note)}</small>`:''}</div>`}
function renderOfficialPreview(d){
  const name=OFFICIAL_EXPORT_NAMES[d.platform]||'暂未识别',sessions=Array.isArray(d.sessions)?d.sessions:[],missing=officialCount(d.missing_attachments),dup=officialCount(d.duplicate_titles),warnings=officialList(d.warnings);
  const total=officialCount(d.attachment_count),matched=d.matched_attachments==null?total-missing:officialCount(d.matched_attachments);
  const shown=sessions.slice(0,200),all=Math.max(officialTotal(d),sessions.length),truncated=Boolean(d.sessions_truncated||officialTotal(d)>sessions.length||sessions.length>200);
  const notes=[missing?`有 ${missing} 个附件在导出包里找不到，导入后会标成缺失，聊天文字不受影响。`:'',dup?`有 ${dup} 个对话标题重名，会按内容分别保存，不会互相覆盖。`:'',...warnings].filter(Boolean);
  const row=s=>{const title=s?.title||s?.name||'未命名对话',exists=Boolean(s?.already_imported||s?.existing||s?.exists||s?.status==='existing'||s?.deduplicated),count=s?.message_count;return `<li><span>${esc(title)}</span><small>${count!=null?esc(String(count))+' 条消息':''}${exists?(count!=null?' · ':'')+'已存过':''}</small></li>`};
  $('#officialExportPreview').innerHTML=`<section class="official-export-summary" aria-label="扫描结果"><h3>扫描结果 · ${esc(name)}</h3><dl class="official-export-stats">${officialStat('新对话',officialCount(d.new_sessions))}${officialStat('已存过（会跳过）',officialCount(d.existing_sessions))}${officialStat('消息',officialCount(d.message_count))}${officialStat('能一起保存的附件',total?`${matched} / ${total}`:'0')}</dl>${notes.length?`<ul class="official-export-notes">${notes.map(n=>`<li>${esc(n)}</li>`).join('')}</ul>`:''}${shown.length?`<details class="official-export-sessions"><summary>${truncated?`查看对话清单（前 ${shown.length} / 共 ${all}）`:`查看对话清单（${shown.length}）`}</summary><ul>${shown.map(row).join('')}</ul>${truncated?`<p class="official-export-truncated">只列出了前 ${shown.length} 个，${all>shown.length?`其余 ${all-shown.length} 个`:'其余的'}对话导入时也会一并处理。</p>`:''}</details>`:''}<details class="connection-technical"><summary>技术详情</summary><p>识别结果：${esc(d.platform||'auto')} · 对话总数 ${esc(String(officialTotal(d)))}</p>${d.archive_sha256?`<p>导出包校验值（SHA-256）：<code>${esc(d.archive_sha256)}</code></p>`:''}</details></section>`;
}
/* converted_attachments 是对象 {enabled, attempted, converted, needs_ocr, unsupported, failed, skipped}；没勾选（enabled 为假）就不显示这张卡 */
function officialConvertedStat(conv){
  if(typeof conv==='number')return conv>0?officialStat('提取了文字的附件',conv):'';
  if(!conv||typeof conv!=='object'||!conv.enabled)return '';
  const n=key=>officialCount(conv[key]),parts=[n('needs_ocr')?`${n('needs_ocr')} 张图片等待文字识别`:'',n('failed')?`${n('failed')} 个未能提取`:'',n('skipped')?`${n('skipped')} 个之前已提取过`:'',n('unsupported')?`${n('unsupported')} 个格式暂不支持`:''].filter(Boolean);
  return officialStat('提取了文字的附件',n('converted'),parts.join('，'));
}
function renderOfficialResult(d){
  const errors=officialList(d.errors),name=OFFICIAL_EXPORT_NAMES[d.platform]||'';
  $('#officialExportPreview').innerHTML=`<section class="official-export-summary is-result" aria-label="导入结果"><h3>导入完成${name?' · 来自 '+esc(name):''}</h3><dl class="official-export-stats">${officialStat('新存下的对话',officialCount(d.sessions_imported),officialCount(d.sessions_deduplicated)?`另有 ${officialCount(d.sessions_deduplicated)} 个已存过，已跳过`:'')}${officialStat('保存的消息',officialCount(d.messages_saved),officialCount(d.messages_deduplicated)?`${officialCount(d.messages_deduplicated)} 条重复已跳过`:'')}${officialStat('保存的附件',officialCount(d.attachments_saved),officialCount(d.attachments_deduplicated)?`${officialCount(d.attachments_deduplicated)} 个已有`:'')}${officialStat('缺失的附件',officialCount(d.attachments_missing))}${officialConvertedStat(d.converted_attachments)}</dl>${errors.length?`<details class="official-export-errors" open><summary>有 ${errors.length} 处没导入成功</summary><ul>${errors.slice(0,100).map(e=>`<li>${esc(e)}</li>`).join('')}</ul></details>`:''}<p class="official-export-next">在「聊天记录」里就能看到这些对话的原文。</p></section>`;
}
async function officialExportScan(){
  if(officialExport.busy)return;officialExport.controller?.abort();const controller=new AbortController();officialExport.controller=controller;
  const source=officialExport.mode==='file'?officialExport.file:officialExport.path;
  officialExport.busy='preview';officialExport.preview=null;$('#officialExportPreview').innerHTML='';officialExportSync();officialExportStatus('正在扫描导出包…文件大的话需要一会儿。');
  try{
    const d=await officialExportRequest('preview',!!$('#officialExportConvert')?.checked,controller.signal);
    if(controller.signal.aborted||source!==(officialExport.mode==='file'?officialExport.file:officialExport.path))return;
    officialExport.preview=d;officialExport.platform=OFFICIAL_EXPORT_NAMES[d.platform]?d.platform:'auto';renderOfficialPreview(d);
    const fresh=officialCount(d.new_sessions);
    officialExportStatus(!officialTotal(d)?'这个导出包里没有找到可导入的对话。':fresh?`扫描完成，可以导入 ${fresh} 个新对话。`:'里面的对话都已经存过了，导入时会全部跳过。',{tone:officialTotal(d)?'ok':'warn'});
  }catch(error){if(officialExport.controller===controller)officialExportFailure(error,'preview')}
  finally{if(officialExport.controller===controller){officialExport.controller=null;officialExport.busy=''}officialExportSync()}
}
async function officialExportImport(){
  if(officialExport.busy||!officialExport.preview)return;const controller=new AbortController();officialExport.controller=controller;
  officialExport.busy='import';officialExportSync();officialExportStatus('正在导入…请不要关闭这个窗口。');
  try{
    const d=await officialExportRequest('import',!!$('#officialExportConvert')?.checked,controller.signal);
    officialExport.preview=null;renderOfficialResult(d);const failed=officialList(d.errors).length;
    officialExportStatus(failed?`导入完成，但有 ${failed} 处没导入成功，详情见下方；其余内容已经存好。`:'导入完成。',{tone:failed?'warn':'ok'});
    const convert=$('#officialExportConvert');if(convert)convert.checked=false;
    if(activePage==='archives'){const bar=$('#archiveProgress');if(bar)bar.dataset.renderSig='';archiveListState.offset=0;loadRawSessions();loadArchiveProgress({manual:true})}
  }catch(error){if(officialExport.controller===controller)officialExportFailure(error,'import')}
  finally{if(officialExport.controller===controller){officialExport.controller=null;officialExport.busy=''}officialExportSync()}
}
let clientConfigPreview=null,clientConfigSequence=0,clientAccessLoadSequence=0;
let localAIState=null;
let weightCurrentSession=null;
function clientActions(x){
  if(!['hermes','codex','other'].includes(x.id))return `<button class="copy-button" data-custom-config="${x.id}">${x.id==='chatgpt'?'查看接入要求':'查看连接配置'}</button><button class="copy-button" data-local-test="${x.id}">${x.id==='chatgpt'?'检查连接':'测试连接'}</button><button class="copy-button" data-local-permission="${x.id}">查看权限</button>`;
  if(x.id==='other')return '<button class="copy-button" data-start-pair>添加自定义连接</button><button class="copy-button" data-local-permission="other">查看权限</button>';
  if(x.authenticated_client_id){
    const label=x.config_state==='配置失效'||['paired_not_seen','configuration_failed'].includes(x.identity_status)?'修复连接':'安全重配连接';
    return `<button class="copy-button" data-secure-repair="${esc(x.authenticated_client_id)}">${label}</button>${x.configured?`<button class="copy-button" data-local-test="${x.id}">测试本机连接</button>`:''}<button class="copy-button" data-local-permission="${x.id}">查看权限</button>`;
  }
  const primary=x.config_state==='未配置'?'安装连接':x.config_state==='配置失效'?'修复连接':'重新配置';
  return `<button class="copy-button" data-config-preview="${x.id}">${primary}</button>${x.configured?`<button class="copy-button" data-local-test="${x.id}">测试本机连接</button><button class="copy-button" data-config-remove="${x.id}">断开界渡</button>`:''}<button class="copy-button" data-config-detail="${x.id}">查看配置</button><button class="copy-button" data-local-permission="${x.id}">查看权限</button>`;
}
function bridgeServiceMarkup(x){const d=x?.chatgpt_diagnostics||{},rawState=d.mcp_server_status||'',bridgeState=['ready','running','已就绪','运行中'].includes(rawState)?'界渡桥接运行中':rawState||'等待本地服务';return `<div class="ai-bridge-summary"><div><span>状态</span><b>${esc(bridgeState)}</b></div><div><span>最近请求</span><b>${d.bridge_last_call?esc(formatTime(d.bridge_last_call)):'暂无请求'}</b></div><div><span>调用工具</span><b>${esc(d.bridge_last_tool||'暂无调用')}</b></div><div><span>最近来源</span><b>${esc(d.bridge_last_source||'暂无来源')}</b></div><div><span>最近结果</span><b>${esc(d.bridge_last_result||'暂无数据')}</b></div><div><span>读取记录</span><b>${Number(d.bridge_request_count||0)} 次</b></div></div><p class="bridge-source-note"><b>说明：</b>让 AI 能读你的知识。支持 ChatGPT、Hermes、Codex 和其他 AI；只有 AI 真的来读时才会记录。</p>`}
async function openClientConfig(client,action='install'){
  const sequence=++clientConfigSequence,dialog=$('#clientConfigDialog'),button=$('#confirmClientConfig');clientConfigPreview=null;
  $('#clientConfigTitle').textContent=(action==='remove'?'断开连接预览':'连接配置预览')+' · '+client;$('#clientConfigPath').textContent='';$('#clientConfigDiff').textContent='正在检查这个 AI 的设置…';button.disabled=true;button.onclick=confirmClientConfig;if(!dialog.open)dialog.showModal();
  try{const preview=await apiPost(`/api/local-ai/config/${client}/preview`,{action});if(sequence!==clientConfigSequence||!dialog.open)return;clientConfigPreview=preview;$('#clientConfigPath').textContent=preview.target_path;$('#clientConfigDiff').textContent=preview.diff;button.textContent=action==='remove'?'确认断开':'确认并应用';button.disabled=false}
  catch(e){if(isRequestCancelled(e))return;if(sequence!==clientConfigSequence||!dialog.open)return;$('#clientConfigDiff').textContent='配置读取失败：'+e.message;button.textContent='重新读取';button.disabled=false;button.onclick=()=>openClientConfig(client,action)}
}

async function loadLocalAI(options={}){
 const bridgeHost=$('#aiBridgeService'),securityHost=$('#localAISecurity'),clientsHost=$('#localAIClients');
 const bridgeDetailsOpen=bridgeHost?.querySelector('details')?.open||false;
 const d=await api('/api/local-ai/status?t='+Date.now()),s=d.security;localAIState=d;
 const bridge=d.clients.find(x=>x.id==='chatgpt'),clients=d.clients.filter(x=>x.id!=='chatgpt');
 if(options.poll&&bridgeHost){bridgeHost.innerHTML=bridgeServiceMarkup(bridge)}
 if(options.poll&&!bridge&&clientsHost){const cards=$$('#localAIClients .local-ai-client');if(cards.length===clients.length){clients.forEach((x,i)=>{const defs=cards[i].querySelectorAll('dd');const values=[x.config_state,x.mcp_call_count??0,x.last_mcp_tool||'暂无调用',formatTime(x.last_mcp_call),x.last_mcp_outcome||'暂无数据',x.id,JSON.stringify(x.last_mcp_parameters||{}),x.last_error||'无'];values.forEach((v,n)=>patchText(defs[n],String(v))) });return}
 }
 if(securityHost)securityHost.innerHTML=[['知识数据',s.knowledge_data],['连接方式',s.mcp_listen],['控制台监听',s.console_listen],['公网访问',s.public_access],['远程MCP',s.remote_mcp],['云端同步',s.cloud_sync]].map(x=>`<div><span>${x[0]}</span><b>${esc(x[1])}</b><small>${['知识数据','公网访问','远程MCP','云端同步'].includes(x[0])?'安全策略锁定':''}</small></div>`).join('');
 if(bridgeHost)bridgeHost.innerHTML=bridgeServiceMarkup(bridge);
 if(bridgeDetailsOpen)bridgeHost?.querySelector('details')?.setAttribute('open','');
 if(!clientsHost)return;
 clientsHost.innerHTML=clients.map(x=>`<article class="local-ai-client"><div><span class="client-state ${x.status.includes('可以访问')?'ready':x.status.includes('阻止')?'blocked':''}">${esc(x.status)}</span><h3>${esc(x.client)}</h3><small>${esc(x.connection)} · ${esc(x.permission)}</small>${x.config_path?`<code class="client-config-path selectable">${esc(x.config_path)}</code>`:''}${x.identity_upgrade_available?'<small class="identity-upgrade-note">现有连接能用，也可以升级一下连接设置。</small>':''}</div><label class="client-access-switch"><span><b>允许访问界渡</b><small>连上了，还要开放读取权限才能用</small></span><input type="checkbox" data-client-access="${x.id}" ${x.client_access?'checked':''}><i></i></label>${x.id==='hermes'?`<label class="client-mode-control"><span>知识访问模式</span><select data-knowledge-mode="hermes"><option value="normal" ${x.knowledge_access_mode==='normal'?'selected':''}>标准权限</option><option value="bridge_only" ${x.knowledge_access_mode==='bridge_only'?'selected':''}>严格工具权限</option></select><small>${x.knowledge_access_mode==='bridge_only'?'管的是 AI 通过界渡能做什么。':'按标准界渡工具权限访问。'}</small></label>`:''}<dl><dt>配置状态</dt><dd>${esc(x.config_state)}</dd><dt>读取次数</dt><dd>${x.mcp_call_count??0}</dd><dt>最近用过的功能</dt><dd>${esc(x.last_mcp_tool||'暂无调用')}</dd><dt>最近一次读取</dt><dd>${esc(formatTime(x.last_mcp_call))}</dd><dt>最近结果</dt><dd>${esc(x.last_mcp_outcome||'暂无数据')}</dd><dt>client_id</dt><dd>${esc(x.id)}</dd><dt>参数摘要</dt><dd>${esc(JSON.stringify(x.last_mcp_parameters||{}))}</dd><dt>最近错误</dt><dd>${esc(x.last_error||'无')}</dd></dl>${x.current_session?`<dl><dt>完整记忆</dt><dd>${x.session_adapter?.status==='error'?'异常':'运行中'}</dd><dt>当前会话</dt><dd>${esc(x.current_session.session_title||fallbackSessionName(x.current_session))}</dd><dt>消息</dt><dd>用户 ${x.current_session.user_message_count} / AI ${x.current_session.assistant_message_count}</dd><dt>当前轮数</dt><dd>${x.current_session.display_turn_count}</dd><dt>Token</dt><dd>${x.current_session.token_kind==='actual'?'真实':x.current_session.token_kind==='estimated'?'估算':'不可用'}</dd><dt>最近同步</dt><dd>${esc(formatTime(x.session_adapter?.last_sync))}</dd><dt>L0原始会话</dt><dd>${esc(x.current_session.raw_archive_status)}</dd></dl>`:''}${x.connected&&!d.master_enabled?'<p class="connection-gate-note">连接已建立，但当前无法读取长期记忆。</p>':''}<div class="client-actions">${clientActions(x)}</div></article>`).join('');window.jieduUi?.enhanceSelects?.(clientsHost);
 $$('[data-client-access]').forEach(el=>el.onchange=async()=>{el.disabled=true;try{await apiPost('/api/local-ai/permission/'+el.dataset.clientAccess,{enabled:el.checked});showToast(el.checked?'已允许这个 AI 读取':'已关掉这个 AI 的读取');await loadLocalAI()}catch(e){if(isRequestCancelled(e))return;el.checked=!el.checked;showToast('权限没保存成功，请重试')}finally{el.disabled=false}});
 $$('[data-knowledge-mode]').forEach(el=>el.onchange=async()=>{el.disabled=true;try{await apiPost('/api/bridge/settings',{update:{clients:{[el.dataset.knowledgeMode]:{knowledge_access_mode:el.value}}},check_port:false});showToast(el.value==='bridge_only'?'已切换：这个 AI 只能通过界渡读资料':'已切换为普通模式');await loadLocalAI()}catch(e){if(isRequestCancelled(e))return;showToast('读取方式没保存成功，请重试')}finally{el.disabled=false}});
 $$('[data-config-preview]').forEach(el=>el.onclick=()=>openClientConfig(el.dataset.configPreview));$$('[data-config-remove]').forEach(el=>el.onclick=()=>openClientConfig(el.dataset.configRemove,'remove'));$$('[data-config-detail]').forEach(el=>el.onclick=()=>openClientConfig(el.dataset.configDetail));
 $$('[data-secure-repair]').forEach(el=>el.onclick=async()=>{const internalId=el.dataset.secureRepair;switchPage('access');clientAccessSelected=internalId;await loadClientAccessControl();if(clientAccessState?.registered?.some(row=>row.internal_id===internalId))openClientAction('rotate',internalId);else showToast('请在 AI 列表里选中这个连接再试一次')});
 $$('[data-start-pair]').forEach(el=>el.onclick=()=>{switchPage('access');$('#pairClient').click()});
 $$('[data-local-test]').forEach(el=>el.onclick=async()=>{el.disabled=true;try{const x=await apiPost('/api/local-ai/test/'+el.dataset.localTest,{});showToast(x.message);await loadLocalAI()}finally{el.disabled=false}});
 $$('[data-local-permission]').forEach(el=>el.onclick=()=>openClientPermissions(clients.find(x=>x.id===el.dataset.localPermission),d.master_enabled));
 $$('[data-custom-config]').forEach(el=>el.onclick=async()=>{try{const d=await api('/api/local-ai/custom-clients/'+encodeURIComponent(el.dataset.customConfig)+'/config');let dialog=$('#manualPackageDialog');if(!dialog){dialog=document.createElement('dialog');dialog.id='manualPackageDialog';dialog.className='wide-dialog';document.body.append(dialog)}const adapter=!!d.adapter_endpoint;dialog.innerHTML=`<div class="dialog-head"><div><small>${adapter?'本地适配配置':'本机连接设置'}</small><h2>${esc(d.name)}${adapter?'连接配置':''}</h2></div><button class="icon-button" aria-label="关闭">×</button></div>${adapter?'<p class="chatgpt-connection-warning">ChatGPT 网页版暂时连不上本机的界渡，这里的设置先留着以后用。</p>':''}<pre class="custom-client-config selectable">${esc(JSON.stringify(d,null,2))}</pre><div class="dialog-actions"><button class="copy-button" data-copy-custom>${adapter?'复制连接配置':'复制配置'}</button></div>`;dialog.querySelector('.icon-button').onclick=()=>dialog.close();dialog.querySelector('[data-copy-custom]').onclick=()=>copyText(JSON.stringify(d,null,2));dialog.showModal()}catch(e){if(isRequestCancelled(e))return;showToast(e.message)}});
}
function openClientPermissions(x,master){$('#clientPermissionTitle').textContent=x.client+' · 工具权限';$('#clientPermissionHint').textContent=!master?'被总开关阻止。以下设定会保留，但当前不生效。':!x.client_access?'这个 AI 现在不能读取，下面的设置暂时不起作用。':'这个 AI 已经能读取了，还可以按功能单独设置。';const names={memory_bootstrap:'启动记忆',get_project_state:'项目状态',search_memory:'长期记忆搜索',get_raw_message:'原始聊天',save_raw_conversation:'保存原始聊天',create_candidate:'创建建议',submit_review:'提交审核',modify_profile:'修改用户画像',modify_project_state:'修改项目状态',modify_collaboration_rule:'修改协作规则',modify_ai_failure:'修改AI错误教训',delete_memory:'删除长期记忆'};$('#clientToolPermissions').innerHTML=Object.entries(x.tool_permissions).map(([name,on])=>`<label class="client-access-switch"><span><b>${esc(names[name]||name)}</b><small>${esc(name)}</small></span><input type="checkbox" data-client-tool="${esc(name)}" ${on?'checked':''}><i></i></label>`).join('');$$('[data-client-tool]').forEach(el=>el.onchange=async()=>{el.disabled=true;try{await apiPost('/api/local-ai/permission/'+x.id,{enabled:el.checked,tool:el.dataset.clientTool});showToast(el.checked?'该能力已授权':'该能力已关闭')}catch(e){if(isRequestCancelled(e))return;el.checked=!el.checked;showToast('工具权限保存失败')}finally{el.disabled=false}});$('#clientPermissionDialog').showModal()}
$('#copyClientConfig').onclick=async()=>{if(clientConfigPreview){await copyText(clientConfigPreview.config);showToast('配置已复制')}};
async function confirmClientConfig(){if(!clientConfigPreview)return;const button=$('#confirmClientConfig');button.disabled=true;try{const result=await apiPost(`/api/local-ai/config/${clientConfigPreview.client}/apply`,{token:clientConfigPreview.token});$('#clientConfigDialog').close();showToast(result.connection_test?.connected?'配置已备份、写入并通过连接测试':'配置已写入，连接测试未通过');await loadLocalAI()}catch(e){if(isRequestCancelled(e))return;showToast('配置应用失败，原配置已保留或回滚')}finally{button.disabled=false}};
$('#confirmClientConfig').onclick=confirmClientConfig;
function weightSwitch(id,label,checked,disabled=false,note=''){return `<label class="setting-switch ${disabled?'is-disabled':''}"><span><b>${label}</b>${note?`<small>${note}</small>`:''}</span><input id="${id}" type="checkbox" ${checked?'checked':''} ${disabled?'disabled':''}><i aria-hidden="true"></i></label>`}
function patchWeightProductCopy(){const hint=$('#weightHint'),meta=$('#corePreviewMeta');if(hint&&hint.dataset.core!=='off')hint.textContent='只对当前选中的 AI 和对话生效，会把你的核心背景完整地再给它一遍；如果它不支持主动推送，会在它下次读取时生效。';if(meta)meta.textContent=meta.textContent.replace('四份正式母档完整机械组合','核心背景全文')}
function humanizeTerms(root){if(!root)return;const walker=document.createTreeWalker(root,NodeFilter.SHOW_TEXT);let node;while((node=walker.nextNode()))node.nodeValue=node.nodeValue.replace(/等待ChatGPT处理/g,'等待外部AI处理').replace(/人工 ChatGPT/g,'手动整理').replace(/Owner（知识库主人 \/ 最终确认人）/g,'你').replace(/Owner(?!（)/g,'你').replace(/Candidate(?!（)/g,'待确认知识').replace(/Writer(?!（)/g,'正式写入机制').replace(/Undo(?!（)/g,'撤销写入')}
async function loadWeightHub(options={}){try{const [hermes,codex,other,settings,core]=await Promise.all([api('/api/sessions?client_id=hermes&t='+Date.now()),api('/api/sessions?client_id=codex&t='+Date.now()),api('/api/sessions?client_id=other&t='+Date.now()),api('/api/bridge/settings?t='+Date.now()),api('/api/memory/core-bootstrap?t='+Date.now())]);const sessions=[...hermes,...codex,...other],clients=[...new Set(sessions.map(x=>x.client_id))];weightCurrentClient=$('#weightClientSelect')?.value||weightCurrentClient||clients[0]||'';if(!clients.includes(weightCurrentClient))weightCurrentClient=clients[0]||'';const clientSessions=sessions.filter(x=>x.client_id===weightCurrentClient),selected=weightCurrentSession?.client_id===weightCurrentClient?weightCurrentSession.session_id:'';weightCurrentSession=clientSessions.find(x=>x.session_id===selected)||clientSessions[0]||null;const s=weightCurrentSession,w=settings.weight_boost,next=s?.reminder?.turns_since==null?'不可用':`${Math.max(0,w.turn_threshold-s.reminder.turns_since)}轮`,recent=clientSessions.slice(0,5),extra=clientSessions.slice(5);const controls=`<div class="weight-client-controls"><label><span>客户端</span><span class="select-shell"><select id="weightClientSelect">${clients.map(x=>`<option value="${esc(x)}" ${x===weightCurrentClient?'selected':''}>${esc(x==='hermes'?'Hermes':x)}</option>`).join('')}</select></span></label><div class="weight-session-cards" aria-label="会话选择">${recent.map(x=>`<button type="button" data-weight-session="${esc(x.session_id)}" class="${x.session_id===s?.session_id?'selected':''}"><b>${esc(x.session_title||fallbackSessionName(x))}</b><small>${x.display_turn_count??'—'}轮</small></button>`).join('')||'<span>这个 AI 还没有同步过对话</span>'}${extra.length?`<label class="weight-more-sessions"><span>更多会话</span><select id="weightMoreSessions"><option value="">选择会话</option>${extra.map(x=>`<option value="${esc(x.session_id)}">${esc(x.session_title||fallbackSessionName(x))} · ${x.display_turn_count??'—'}轮</option>`).join('')}</select></label>`:''}</div></div>`;const tokenText=s?.token_kind==='actual'?`已用约 ${Number(s.display_tokens||0).toLocaleString('zh-CN')} 字数额度`:s?.token_kind==='estimated'?`估计已用约 ${Number(s.display_tokens||0).toLocaleString('zh-CN')} 字数额度`:'字数额度：暂时看不到';const values=[s?.client_id||'暂无会话',s?.session_title||fallbackSessionName(s),s?.turn_count_available?s.display_turn_count:'不可用',tokenText,core.ready===false?core.status||'尚未配置核心背景':'核心背景已就绪',formatTime(s?.core_read_at||s?.last_bootstrap_at),formatTime(s?.last_weight_boost_at),next];const labels=['当前 AI','当前会话','当前轮数','字数额度','正式Core状态','上次Core读取','上次提醒重温','距下次提醒'];if(!options.poll||!$('#weightClientSelect')){$('#weightSession').innerHTML=controls+`<div class="weight-session-facts">${labels.map((label,i)=>`<div data-live-field="${i}"><span>${label}</span><strong>${esc(values[i])}</strong></div>`).join('')}</div>`+(s?`<details class="session-technical"><summary>技术详情</summary><code class="selectable">${esc(s.session_id)}</code><small>${s.client_id==='hermes'?'能读到完整的核心背景，但界渡没法主动推给它；它下次读取时生效':'还不确定这个 AI 能否接收界渡主动推送'}</small></details>`:'');$('#weightClientSelect')?.addEventListener('change',e=>{weightCurrentClient=e.target.value;weightCurrentSession=null;loadWeightHub()});$('#weightMoreSessions')?.addEventListener('change',e=>{if(!e.target.value)return;weightCurrentSession=sessions.find(x=>x.session_id===e.target.value);loadWeightHub()});$$('[data-weight-session]').forEach(b=>b.onclick=()=>{weightCurrentSession=sessions.find(x=>x.session_id===b.dataset.weightSession);loadWeightHub()})}else $$('#weightSession [data-live-field]').forEach((cell,i)=>patchText(cell.querySelector('strong'),String(values[i])));const coreOk=core.ready!==false;$('#weightState').textContent=coreOk?'核心背景已就绪':(core.status||'尚未配置核心背景');$('#weightState').dataset.core=coreOk?'ready':'off';$('#boostWeight').disabled=!s||!coreOk;$('#boostWeight').title=!coreOk?'请先到「知识库」勾选核心背景文件':s?'只对当前选中的对话生效':'请先选一个对话';$('#weightHint').dataset.core=coreOk?'ready':'off';$('#weightHint').textContent=coreOk?'只对当前选中的对话生效，会把你的核心背景完整地再给它一遍；如果它不支持主动推送，会在它下次读取时生效。':'还没有核心背景（'+(core.message||'还没选核心背景文件')+'）。到「知识库」里勾选几份核心背景文件，这里就能用了。';$('#corePreviewMeta').textContent=coreOk?`${core.version} · 核心背景全文`:'尚未生成';$('#corePreviewText').textContent=coreOk?core.content:'配置核心背景文件后，这里会显示将要重新提供给 AI 的完整内容。';if(!options.poll&&!hasDirtyForm('#weightSettings'))renderWeightSettings(w)}catch(e){if(isRequestCancelled(e))return;if(!options.poll)showToast('暂时读不到这个对话的状态')}}
function patchText(node,value){if(node&&node.textContent!==value){node.textContent=value;window.jieduUi?.settleSkeleton?.(node);node.classList.add('live-sync-mark','changed');setTimeout(()=>node.classList.remove('changed'),500)}}
function hasDirtyForm(scope){const root=$(scope);return !!root?.querySelector('input:focus,textarea:focus,select:focus')}
function fallbackSessionName(s){return s?`Hermes · ${formatTime(s.started_at)}`:'暂无会话'}
function visibleRawMessages(session,limit=4){return session.messages.slice(-Math.min(limit,session.messages.length))}
function renderWeightSettings(w){const standard=[10,20,30,50].includes(w.turn_threshold);$('#weightCadence').textContent=`每 ${w.turn_threshold} 轮提醒一次`;$('#weightSettings').innerHTML=`<div class="cadence-panel"><div class="cadence-control"><span>每</span><input id="weightCustom" aria-label="提醒轮数" type="number" min="5" max="999" step="1" value="${w.turn_threshold}"><span>轮提醒一次</span></div><div class="cadence-presets">${[10,20,30,50].map(n=>`<button class="${w.turn_threshold===n?'active':''}" data-weight-preset="${n}">${n}</button>`).join('')}<button class="${standard?'':'active'}" data-weight-custom>自定义</button></div></div><div class="weight-switches">${weightSwitch('weightReminders','提醒我',w.reminders)}${weightSwitch('weightMemoryReminder','核心背景更新后提醒',w.memory_update_reminder)}${weightSwitch('weightAutomatic','自动提醒重温',w.automatic)}<div class="owner-capability-note"><b>自动提升状态</b><br>${w.formal_core_enabled?'已配置':'已配置 · 等待正式核心背景'}</div></div>`;$$('[data-weight-preset]').forEach(b=>b.onclick=()=>{$('#weightCustom').value=b.dataset.weightPreset;saveWeightSettings()});$('[data-weight-custom]').onclick=()=>{$('#weightCustom').focus();$('#weightCustom').select()};$('#weightCustom').onchange=saveWeightSettings;$('#weightCustom').onkeydown=e=>{if(e.key==='Enter'){e.preventDefault();saveWeightSettings()}};['weightReminders','weightMemoryReminder','weightAutomatic'].forEach(id=>$('#'+id).onchange=async()=>{if(id==='weightAutomatic'&&$('#'+id).checked&&!confirm('开启自动提醒需要你确认。核心背景还没确认前，只会先记下设置。')){$('#'+id).checked=false;return}await saveWeightSettings()})}
async function saveWeightSettings(){const value=Number($('#weightCustom').value);if(!Number.isInteger(value)||value<5||value>999){showToast('请输入5到999之间的整数轮数');return}await apiPost('/api/bridge/settings',{update:{weight_boost:{turn_threshold:value,reminders:$('#weightReminders').checked,project_switch_reminder:false,memory_update_reminder:$('#weightMemoryReminder').checked,automatic:$('#weightAutomatic').checked}},check_port:false});showToast('提醒设置已保存');await loadWeightHub()}
$('#refreshWeight').onclick=()=>loadWeightHub().then(patchWeightProductCopy);$('#boostWeight').onclick=async()=>{if(!weightCurrentSession)return;const d=await apiPost('/api/sessions/'+encodeURIComponent(weightCurrentSession.session_id)+'/refresh',{});showToast(d.message||'已提醒 AI 重温背景');if(d.status==='formal_core_pending')document.querySelector('.core-preview')?.setAttribute('open','');await loadWeightHub();patchWeightProductCopy()};
$('#refreshLocalAI')?.addEventListener('click',()=>loadLocalAI().then(()=>showToast('已刷新本地连接状态')));
/* r46：旧「服务维护与诊断」的启动器状态 / 重启 / 关闭已随旧诊断栏移除（故障排查页统一显示本机服务） */
$('#createLocalAIClient')?.addEventListener('click',()=>{$('#customClientName').value='';$('#customClientId').value='';$('#customClientDialog').showModal();requestAnimationFrame(()=>$('#customClientName').focus())});
$$('[data-close-custom-client]').forEach(button=>button.addEventListener('click',()=>$('#customClientDialog').close()));
$('#customClientForm').addEventListener('submit',async e=>{e.preventDefault();try{await apiPost('/api/local-ai/custom-clients',{name:$('#customClientName').value.trim(),client_id:$('#customClientId').value.trim()});$('#customClientDialog').close();showToast('已添加，默认还不能读取，需要你打开');await loadLocalAI()}catch(err){showToast(err.message||'没添加成功，请重试')}});
function renderMemoryStatus(){
  $('#memoryLayers').innerHTML=Object.entries(memoryStatus.layers).map(([key,item])=>{const shown=key==='memory_writer'?'尚未开放':item.status==='未启用'?'关闭':item.status;return `<div class="memory-layer"><i class="${statusClass(item.status)}"></i><div><b>${memoryLayerNames[key]}</b><small>${esc(shown)}</small></div></div>`}).join('');
  const m=memoryStatus.metrics,metrics=[['原始消息',m.message_count??'暂无数据'],['记忆切片',m.chunk_count??'暂无数据'],['向量索引',m.vector_count??'暂无数据'],['正式项目',m.project_count??'暂无数据'],['启动记忆字符',m.bootstrap_characters??'暂无数据'],['字数额度（估算）',m.bootstrap_estimated_tokens??'暂无数据']];
  $('#memoryMetrics').innerHTML=metrics.map(x=>`<div><span>${x[0]}</span><strong>${x[1]}</strong></div>`).join('');$('#pendingMemoryCount').textContent=memoryStatus.pending_memory.count;
}
function rawRoleLabel(role,client){const r=String(role||'').toLowerCase();if(r==='user')return '你';if(r==='system')return '系统通知';if(r==='tool')return '工具';if(r==='assistant'){const c=String(client||'').toLowerCase();return c==='hermes'?'Hermes':c==='codex'?'Codex':c.includes('chatgpt')?'ChatGPT':c==='claude'?'Claude':c?archiveSourceName(c):'AI'}return String(role||'消息')}
function archiveTitleOnly(x){const t=String(x.display_title||x.session_title||'').trim();return t||formatTime(x.started_at)}
function archiveDisplayName(x){const raw=String(x.client||x.source||'Local').toLowerCase(),client=raw==='hermes'?'Hermes':raw==='codex'?'Codex':raw.includes('chatgpt')?'ChatGPT':'本地';const title=String(x.display_title||x.session_title||'').trim();return title?`${client}/${title}`:`${client}/${formatTime(x.started_at)}`}
async function openRawSessionWithState(id,node,before=null,includeAttachments=false,{quiet=false}={}){
  const sequence=++archiveDetailSequence,host=$('#rawSessionDetail');abortPageRequests('archive-detail');rawSessionView=null;
  $$('[data-raw-session]').forEach(x=>x.classList.toggle('active',x.dataset.rawSession===id));
  if(host){host.setAttribute('aria-busy','true');if(!quiet||!host.querySelector('.raw-conversation'))host.innerHTML=loadingState('正在读取：'+(node?.querySelector('b')?.textContent||'所选对话'))}
  try{await openRawSessionPage(id,node,before,includeAttachments,sequence)}catch(error){if(isRequestCancelled(error))return;
    if(sequence!==archiveDetailSequence)return;
    if(host){host.innerHTML=errorState('对话内容读取失败',error);host.querySelector('[data-async-retry]')?.addEventListener('click',()=>openRawSessionWithState(id,node,before,includeAttachments))}
  }finally{if(sequence===archiveDetailSequence)host?.setAttribute('aria-busy','false')}
}

const archiveListState={offset:0,limit:25,client:'all',status:'all',query:''};let archiveSearchTimer=null;
const archiveListCache=new Map();
const archiveListKey=()=>{const v=archiveListState;return JSON.stringify([v.client,v.status,v.query,v.offset,v.limit])};
const archiveDefaultView=()=>{const v=archiveListState;return v.client==='all'&&v.status==='all'&&!v.query&&v.offset===0};
function archiveCachedList(key){if(archiveListCache.has(key))return archiveListCache.get(key);if(archiveDefaultView()){try{const c=JSON.parse(localStorage.getItem(ARCHIVE_FIRST_LIST_KEY)||'null'),ws=archiveSnapWsId();if(c?.key===key&&c.data?.items&&Date.now()-Number(c.at||0)<=ARCHIVE_SNAP_MAX_AGE&&(!ws||!c.ws||c.ws===ws))return c.data}catch(e){}}return null}
function archiveRememberList(key,data){archiveListCache.delete(key);archiveListCache.set(key,data);if(archiveListCache.size>24)archiveListCache.delete(archiveListCache.keys().next().value);
  if(archiveDefaultView()){try{localStorage.setItem(ARCHIVE_FIRST_LIST_KEY,JSON.stringify({key,at:Date.now(),ws:archiveSnapWsId(),data:{items:(data.items||[]).map(({session_id,source_session_id,display_title,session_title,client,source,updated_at,started_at,message_count})=>({session_id,source_session_id,display_title,session_title,client,source,updated_at,started_at,message_count})),total:data.total,has_more:data.has_more}}))}catch(e){}}}
const archiveRowSig=row=>row?[row.updated_at,row.message_count].join('|'):'',archiveSeenRows=new Map();
/* 有缓存：立刻原样显示，顶部只走一条很细的后台更新线（不变暗、照常可点）；没有缓存但有旧列表（切到没看过的来源）：旧列表轻微变淡；什么都没有才放骨架屏。
   新数据和正在显示的一模一样就不动 DOM；变了才平滑替换。 */
async function loadRawSessions(){
  const selected=rawSessionView;
  const sequence=++archiveListSequence,host=$('#rawSessionList'),key=archiveListKey(),cached=archiveCachedList(key);
  if(host){host.setAttribute('aria-busy','true');host.classList.remove('is-refreshing','is-syncing');
    if(cached){renderRawSessionList(host,cached,key);host.classList.add('is-syncing')}
    else if(host.dataset.listSig)host.classList.add('is-refreshing');
    else host.innerHTML=loadingState('正在读取聊天记录…')}
  const params=new URLSearchParams({offset:String(archiveListState.offset),limit:String(archiveListState.limit),client:archiveListState.client,status:archiveListState.status,query:archiveListState.query,t:String(Date.now())});
  try{
    const data=await api('/api/session-archives?'+params.toString(),{ttl:0,force:true});if(sequence!==archiveListSequence||activePage!=='archives')return;
    archiveRememberList(key,data);
    renderRawSessionList(host,data,key);
    /* 只有正在看的这场对话本身有新消息时才刷新右侧，并且是静默刷新（保留原内容，顶部一条细线），不再每次回到页面都重播骨架屏 */
    const rows=data.items||[],current=selected?rows.find(row=>row.session_id===selected.id||row.source_session_id===selected.id):null,seenBefore=current?archiveSeenRows.get(current.session_id):undefined;
    rows.forEach(row=>archiveSeenRows.set(row.session_id,archiveRowSig(row)));
    if(current&&rawSessionView===selected&&sequence===archiveListSequence&&seenBefore!==undefined&&seenBefore!==archiveRowSig(current)){const detail=$('#rawSessionDetail'),scroll=detail?.scrollTop||0;openRawSessionWithState(current.session_id,null,selected.before??null,selected.includeAttachments||false,{quiet:true}).then(()=>{if(detail&&rawSessionView?.id===current.session_id)detail.scrollTop=scroll})}
  }catch(error){if(isRequestCancelled(error))return;if(sequence!==archiveListSequence||error.name==='AbortError')return;if(host&&!host.dataset.listSig){host.dataset.listSig='';host.dataset.listKey='';host.innerHTML=errorState('对话列表读取失败',error);host.querySelector('[data-async-retry]')?.addEventListener('click',loadRawSessions)}else if(host){showToast('对话列表暂时没刷新成功，先显示上次的内容')}}finally{if(sequence===archiveListSequence){host?.setAttribute('aria-busy','false');host?.classList.remove('is-refreshing','is-syncing')}}
}
function renderRawSessionList(host,data,key){
    const rows=data.items||[],controls=`<div class="archive-list-controls"><label class="archive-query-field"><span>搜索对话</span><input id="archiveQuery" type="search" value="${esc(archiveListState.query)}" placeholder="搜索标题或会话编号"></label><label class="archive-filter-field"><span>来源</span><select id="archiveClientFilter"><option value="all">全部来源</option><option value="codex">Codex</option><option value="chatgpt">ChatGPT Web</option><option value="hermes">Hermes</option><option value="dsh">DSH</option><option value="claude">Claude</option><option value="cursor">Cursor</option><option value="workbuddy">WorkBuddy</option><option value="opencode">OpenCode</option><option value="zcode">ZCode</option><option value="doubao">豆包</option>${hiddenClientTypes.has('kimi')?'':'<option value="kimi">Kimi Work</option>'}${hiddenClientTypes.has('antigravity')?'':'<option value="antigravity">Antigravity</option>'}</select></label><label class="archive-filter-field"><span>状态</span><select id="archiveStatusFilter"><option value="all">全部状态</option><option value="complete">已保存</option><option value="attention">需处理</option></select></label><span class="archive-result-count">${data.total||0} 个会话</span></div>`;
    const items=rows.map(x=>`<button type="button" data-raw-session="${esc(x.session_id)}" title="打开 ${esc(archiveDisplayName(x))}" aria-label="打开会话 ${esc(archiveDisplayName(x))}"><b>${esc(archiveTitleOnly(x))}</b><small>${esc(archiveSourceName(x.client))} · ${esc(formatTime(x.updated_at||x.started_at))}</small><span class="archive-message-count">${Number(x.message_count||0).toLocaleString('zh-CN')} 条</span></button>`).join('')||'<div class="memory-test-empty"><span>没有找到会话</span><p>换个关键词或来源试试</p></div>';
    const start=data.total?archiveListState.offset+1:0,pages=`<div class="archive-list-pages"><button id="archivePrev" type="button" class="copy-button" ${archiveListState.offset===0?'disabled':''}>上一页</button><span>${start}–${Math.min(archiveListState.offset+archiveListState.limit,data.total||0)} / ${data.total||0}</span><button id="archiveNext" type="button" class="copy-button" ${data.has_more?'':'disabled'}>下一页</button></div>`;
    const sig=controls+'<div class="archive-session-items">'+items+'</div>'+pages;
    if(host.dataset.listSig===sig&&host.dataset.listKey===key)return false;
    const priorScroll=host.dataset.listKey===key?host.querySelector('.archive-session-items')?.scrollTop||0:0,priorFocus=host.contains(document.activeElement)?document.activeElement.id:'',priorSelection=priorFocus==='archiveQuery'?[document.activeElement.selectionStart,document.activeElement.selectionEnd]:null;
    host.innerHTML=sig;host.dataset.listSig=sig;host.dataset.listKey=key;$('#archiveClientFilter').value=archiveListState.client;$('#archiveStatusFilter').value=archiveListState.status;host.querySelector('.archive-session-items').scrollTop=priorScroll;if(priorFocus){const focus=document.getElementById(priorFocus);focus?.focus({preventScroll:true});if(priorSelection&&focus?.type==='search'){try{focus.setSelectionRange(...priorSelection)}catch{}}}
    $('#archiveQuery').oninput=e=>{clearTimeout(archiveSearchTimer);archiveSearchTimer=setTimeout(()=>{archiveListState.query=e.target.value.trim();archiveListState.offset=0;loadRawSessions()},250)};
    $('#archiveClientFilter').onchange=e=>{archiveListState.client=e.target.value;archiveListState.offset=0;syncArchiveChips(archiveListState.client);loadRawSessions()};$('#archiveStatusFilter').onchange=e=>{archiveListState.status=e.target.value;archiveListState.offset=0;loadRawSessions()};
    $('#archivePrev').onclick=()=>{archiveListState.offset=Math.max(0,archiveListState.offset-archiveListState.limit);loadRawSessions()};$('#archiveNext').onclick=()=>{archiveListState.offset+=archiveListState.limit;loadRawSessions()};$$('[data-raw-session]').forEach(b=>b.onclick=()=>openRawSessionWithState(b.dataset.rawSession,b));
    const view=rawSessionView;if(view)host.querySelectorAll('[data-raw-session]').forEach(x=>x.classList.toggle('active',x.dataset.rawSession===view.id||rows.find(r=>r.session_id===x.dataset.rawSession)?.source_session_id===view.id));
    window.jieduUi?.enhanceSelects(host);paintArchiveDetailEmpty();
    return true;
}
function syncArchiveChips(id){const bar=$('#archiveProgress');if(!bar)return;bar.dataset.renderSig='';bar.querySelectorAll('.arc-chip').forEach(c=>{const b=c.querySelector('[data-archive-view]'),on=b?.dataset.archiveView===id;c.classList.toggle('is-on',on);b?.setAttribute('aria-pressed',String(on))})}
$('#refreshCodexArchive')?.addEventListener('click',loadCodexArchiveStatus);
/* B2：聊天记录页的状态轮询放缓到 18 秒；窗口回到前台时立即补一次 */
document.addEventListener('visibilitychange',()=>{if(document.hidden||activePage!=='archives')return;loadArchiveProgress();if(typeof loadCodexArchiveStatus==='function'){clearTimeout(codexArchiveTimer);loadCodexArchiveStatus()}});
/* B2-r2：共享连接状态一变（任何页面触发的核对），当前停留的聊天记录页 / 连接 AI 页立刻跟着重绘，四页状态不会一新一旧 */
window.addEventListener('jiedu:ai-state',()=>{
  if(activePage==='archives'){const host=$('#archiveProgress');if(host?.dataset.renderSig&&!window.jieduUserBusy?.(host)){host.dataset.renderSig='';loadArchiveProgress()}}
  else if(activePage==='access'&&clientAccessState&&!window.jieduUserBusy?.($('#clientAccessControl'))){const view=captureClientAccessView();renderClientAccess();restoreClientAccessView(view)}
});
async function openHermesHistoryConfirm(trigger){
  let dialog=$('#hermesHistoryConfirm');if(!dialog){dialog=document.createElement('dialog');dialog.id='hermesHistoryConfirm';dialog.className='hermes-history-confirm';dialog.setAttribute('aria-labelledby','hermesHistoryConfirmTitle');dialog.innerHTML='<h2 id="hermesHistoryConfirmTitle">导入 Hermes 现存历史？</h2><p>把这台电脑上已有的聊天读一遍存下来，原文件不会动，也不会自动整理成知识。</p><p>已经删掉的聊天找不回来；补存以前的聊天可以随时暂停。</p><p id="hermesHistoryConfirmFeedback" role="status"></p><div class="hermes-history-confirm-actions"><button type="button" id="hermesHistoryCancel" class="secondary">取消</button><button type="button" id="hermesHistoryCommit" class="primary">确认导入历史</button></div>';document.body.append(dialog)}
  const cancel=$('#hermesHistoryCancel'),commit=$('#hermesHistoryCommit'),feedback=$('#hermesHistoryConfirmFeedback');let busy=false;feedback.textContent='';cancel.disabled=false;commit.disabled=false;commit.textContent='确认导入历史';
  cancel.onclick=()=>dialog.close();dialog.oncancel=event=>{if(busy)event.preventDefault()};dialog.onclose=()=>{if(trigger?.isConnected)trigger.focus({preventScroll:true})};
  commit.onclick=async()=>{if(busy)return;busy=true;commit.disabled=true;cancel.disabled=true;commit.textContent='正在确认…';try{await apiPost('/api/hermes-archive/history',{action:'start',owner_confirmed:true});dialog.close();await loadHermesArchiveStatus();showToast('历史任务已提交，可刷新查看进度')}catch(error){feedback.textContent=protectionMessage(error,'历史导入未开始，请重试。')}finally{busy=false;commit.disabled=false;cancel.disabled=false;commit.textContent='确认导入历史'}};
  dialog.showModal();requestAnimationFrame(()=>cancel.focus());
}
async function loadHermesArchiveStatus(){
  const box=$('#hermesArchiveStatus');if(!box)return;
  try{
    const [status,page]=await Promise.all([api('/api/session-archives/status?summary=true&t='+Date.now(),{ttl:0,force:true}),api('/api/session-archives?client=hermes&limit=100&offset=0&t='+Date.now(),{ttl:0,force:true})]);
    const adapter=status.adapter||{},lastSync=Date.parse(adapter.last_live_sync||adapter.last_sync||''),fresh=Number.isFinite(lastSync)&&Date.now()-lastSync<120000&&Date.now()>=lastSync;
    const hardError=adapter.last_error&&!window.jieduAiState?.softIssue?.(adapter.last_error);
    const running=status.archive_enabled&&['watching','running'].includes(adapter.status)&&adapter.worker_alive!==false&&!hardError&&fresh;
    const state=hardError?'异常，需检查':!status.archive_enabled||adapter.status==='paused'?'已暂停':running?'正在自动归档':'等待同步或需要检查';
    const history=adapter.history||{},historyLabels={running:running?'正在导入历史':'排上队了，马上开始保存',paused:'历史导入已暂停',error:'历史导入需重试',complete:adapter.pending_projection_count?'读完了 · 还在保存中':'源扫描完成'};
    const rows=page.items||[],latest=rows[0],missing=rows.reduce((sum,row)=>sum+Number(row.missing_attachment_count||0),0);
    box.innerHTML=`<div class="knowledge-base-summary"><div><span>本机采集</span><strong>${esc(state)}</strong></div><div><span>最近同步</span><strong>${adapter.last_sync?esc(formatTime(adapter.last_sync)):'尚无记录'}</strong></div><div><span>已保存会话</span><strong>${Number(page.total||0)} 个</strong></div><div><span>最近会话</span><strong>${latest?`${Number(latest.message_count||0)} 条消息 / ${Number(latest.attachment_count||0)} 个附件`:'暂无记录'}</strong></div><div><span>不可读文件引用（含正文引用）</span><strong>${page.has_more?`至少 ${missing}`:missing} 个</strong></div><div><span>最近错误</span><strong>${esc(adapter.last_error||'无')}</strong></div></div><div class="hermes-archive-actions"><button id="showHermesSessions" type="button" class="primary">查看 Hermes 会话</button><small>这里显示的是聊天自动保存的情况；AI 读知识的连接在「连接 AI」里单独管。</small></div>`;
    const historyHost=document.createElement('section');historyHost.className='hermes-history-panel';historyHost.innerHTML=`<h3>Hermes 历史对话</h3><p>${esc(historyLabels[history.status]||'尚未导入已有历史')} · ${running?'正在自动保存新聊天':adapter.last_error?'保存聊天出了点问题，看看最近的错误':!status.archive_enabled||adapter.status==='paused'?'新聊天的自动保存已暂停':'还不确定自动保存在运行，看看最近一次同步的时间'}。</p>${history.started_at?`<p>已检查 ${history.processed_rows||0} 条来源记录 / 启动时 ${history.source_rows_at_start||0} 条；包含内部记录，已排除 ${history.excluded_rows||0} 条，忽略内部/非活动记录 ${history.ignored_rows||0} 条；来源会话缺失 ${history.orphan_rows||0} 条，扫描时已消失 ${history.missing_rows||0} 条。${adapter.pending_projection_count?`仍有 ${adapter.pending_projection_count} 场对话还在整理中。`:''}核对截止 ID ${history.upper_id||0}。更早已经删掉的聊天找不回来。</p>`:'<p>第一次连上只会保存之后的新聊天。想补存以前的，点「补存以前的聊天」——只读取，不改原文件，也不会自动整理成知识。</p>'}${history.last_error?`<p role="alert">${esc(history.last_error)}</p>`:''}<button type="button" id="hermesHistoryAction" class="copy-button">${history.status==='running'?'暂停历史导入':history.status==='paused'||history.status==='error'?'继续历史导入':'导入现存历史'}</button><button type="button" id="refreshHermesHistory" class="copy-button">刷新进度</button>`;box.append(historyHost);
    $('#hermesHistoryAction').onclick=async event=>{const action=history.status==='running'?'pause':history.status==='paused'||history.status==='error'?'resume':'start';if(action==='start'){openHermesHistoryConfirm(event.currentTarget);return}event.currentTarget.disabled=true;try{await apiPost('/api/hermes-archive/history',{action,owner_confirmed:true});await loadHermesArchiveStatus();showToast(action==='pause'?'历史导入已暂停，进度保留':'历史任务已恢复，可刷新查看进度')}catch(error){event.currentTarget.disabled=false;showToast(protectionMessage(error,'历史导入未开始'))}};
    $('#refreshHermesHistory').onclick=()=>Promise.all([loadHermesArchiveStatus(),loadRawSessions()]);
    $('#showHermesSessions').onclick=async()=>{archiveListState.client='hermes';archiveListState.status='all';archiveListState.query='';archiveListState.offset=0;$('#rawSessionDetail').innerHTML='<div class="empty compact"><span>Hermes 会话</span><p>在左边选一场对话，查看聊天原文和附件。</p></div>';paintArchiveDetailEmpty();await loadRawSessions();$('#rawSessionList')?.scrollIntoView({behavior:'smooth',block:'start'})};
  }catch(error){if(isRequestCancelled(error))return;if(isRequestCancelled(error))return;box.innerHTML=errorState('暂时读不到 Hermes 的保存情况',error);box.querySelector('[data-async-retry]')?.addEventListener('click',loadHermesArchiveStatus)}
}
$('#refreshHermesArchive')?.addEventListener('click',loadHermesArchiveStatus);

function ownerCapability(name,title,description,on,risky=false,available=true){if(!available)return `<div class="interface-row"><div class="interface-copy"><b>${title}</b><small>${description}</small></div><div class="owner-capability-note">待实现 / 依赖项未就绪</div></div>`;return `<div class="interface-row"><div class="interface-copy"><b>${title}</b><small>${description}</small>${risky?'<em class="interface-effect-note">高风险能力，首次开启需要Owner二次确认。</em>':''}</div><button class="switch ${on?'on':''}" data-interface="${name}" data-risky="${risky}" aria-pressed="${on}"><i></i><span>${on?'开启':'关闭'}</span></button></div>`}
function renderAccessPermissions(){const state=memoryStatus.interfaces;$('#memoryReadInterfaces').innerHTML=`<div class="interface-master-notice ${state.mcp_enabled?'active':''}">${state.mcp_enabled?'AI记忆访问总开关已开启。':'AI当前无法访问你的长期记忆。'}</div><div class="interface-row master"><div><b>AI记忆访问总开关</b><small>这个 AI 还需要你单独开放读取权限。</small></div><button class="switch ${state.mcp_enabled?'on':''}" data-interface="mcp" aria-pressed="${state.mcp_enabled}"><i></i><span>${state.mcp_enabled?'允许AI访问':'关闭'}</span></button></div><p class="permission-drilldown-note">想细调它能做什么，点对应 AI 卡片上的「查看权限」。</p>`;$('#memoryWriteInterfaces').innerHTML=ownerCapability('save_raw_conversation','自动保存聊天原文','真实归档能力；关闭停止新增，历史档案不删除。',state.interfaces.save_raw_conversation.enabled)+ownerCapability('create_candidate','自动整理出建议','可以用；建议要你确认后才算数。',state.interfaces.create_candidate.enabled)+ownerCapability('memory_writer','正式记忆自动应用','保存到知识库前，必须先看改动对比，再由你确认。',state.memory_writer_enabled,true,true);$$('#access .switch:not(:disabled)').forEach(btn=>btn.onclick=()=>toggleMemoryInterface(btn))}
const clientPermissionGroups=[
  {scope:'workspace',label:'本机资料',note:'知识库里的普通笔记，不只是已确认的知识',operations:[['search','搜索'],['read','读取原文'],['context','获取上下文']]},
  {scope:'formal',label:'正式知识',note:'已确认的系统、项目和长期知识',operations:[['search','搜索'],['read','读取原文'],['context','获取上下文'],['submit_candidate','提交整理建议']]},
  {scope:'evidence',label:'原始证据',note:'原始对话和附件，不等于正式事实',operations:[['search','搜索'],['read','读取原文'],['raw_archive','保存聊天原文']]},
  {scope:'inbox',label:'待确认内容',note:'尚未归类或尚未确认的资料；保存需要独立授权',operations:[['search','搜索'],['read','读取原文'],['context','获取上下文'],['save_inbox','明确保存消息线索']]},
  {scope:'protected',label:'受保护知识',note:'要先解锁，并且权限也允许，才能读',operations:[['search','搜索'],['read_protected','读取受保护对象'],['export_protected','导出'],['delete','删除'],['migrate','迁移']]}
];
const clientDecisionLabels={deny:'拒绝',ask:'每次询问',allow:'允许'};
const clientStatusLabels={legacy_unverified:'仅声明身份 · 未验证',awaiting_configuration:'连接设置待确认 · 读取情况见下方',configuration_failed:'认证失败 · 请核对配置',paired_not_seen:'配置已保存 · 等待连接',authenticated:'身份认证通过 · 尚未验证读取',read_verified:'实际读取已验证',revoked:'已撤销'};
function clientAccessErrorMessage(payload,status){let detail=payload?.detail??payload;if(Array.isArray(detail)){const first=detail[0]||{};return first.msg?`填写内容有误：${first.msg}`:'填写内容有误，请检查相关字段'}if(detail&&typeof detail==='object')return detail.message||detail.reason||detail.status||`请求未完成（${status}）`;if(typeof detail==='string'&&detail.trim())return detail.trim();return `请求未完成（${status}），请重试`}
async function clientAccessPost(url,body={}){
  ++clientAccessMutationDepth;++clientAccessLoadSequence;
  try{const response=await fetch(url,{method:'POST',headers:{'content-type':'application/json','x-jiedu-csrf':protectionCsrf},body:JSON.stringify(body)});let payload=null;try{payload=await response.json()}catch(_){payload=null}if(!response.ok){const error=Error(clientAccessErrorMessage(payload,response.status));error.status=response.status;throw error}return payload}
  finally{--clientAccessMutationDepth;scheduleClientAccessRefresh()}
}
function clientPolicyValue(client,scope,operation,selector={}){const rows=(client.policies||[]).filter(item=>item.scope===scope&&item.operation===operation),canonical=JSON.stringify(selector||{}),row=rows.find(item=>JSON.stringify(item.selector||{})===canonical)||rows.find(item=>JSON.stringify(item.selector||{})==='{}');if(row)return row.decision;const fallback=(clientAccessState?.default_policies||[]).find(item=>item.scope===scope&&item.operation===operation);return fallback?.decision||'deny'}
function clientSelector(){const kind=$('#clientScopeKind')?.value||'all',value=$('#clientScopeValue')?.value.trim()||'';return kind==='all'?{}:(value?{[`${kind}_id`]:value}:{});}
function clientRecentRead(client){return window.jieduAiState.recentRead(client)}
function clientConfigurationLabel(client){return window.jieduAiState.configurationLabel(client)}
/* B2-r2：页面上显示的状态 = MCP 连接 + 本机聊天自动保存的综合三态（与首页、聊天记录、故障排查同一份）；
   判断 MCP 本身是否读通、是否已经接入时用 accessMcpLabel / unifiedClient，不受自动保存影响 */
function accessConnectionState(client,legacy,kind){return window.jieduAiState.unifiedTool(client,legacy,kind)}
function accessConnectionLabel(client,legacy,kind){return accessConnectionState(client,legacy,kind).label}
/* 连接卡片配色直接取结构化状态（unified_status / connection_mode 归一后的 state），不再从中文文字反推 */
function accessToneOf(state){return state==='ok'||state==='warn'||state==='local'?state:'idle'}
function accessMcpLabel(client,legacy,kind){return window.jieduAiState.unifiedClient(client,legacy,kind).label}
function clientReadLabel(client){return window.jieduAiState.connection(client).label}
function clientReadEvidence(client){if(client.connection_read_verified&&accessMcpLabel(client)==='已连接'&&!clientRecentRead(client))return '已通过当前配置读取验证。上次成功读取：'+formatTime(client.last_read_at)+'。';return clientRecentRead(client)?'最近成功读取：'+formatTime(client.last_read_at)+'（不代表实时在线）。':client.last_read_at?'历史成功读取：'+formatTime(client.last_read_at)+'。仅保留为历史记录，当前读取尚未验证。':'还没成功读过一次。装好、配好不算，真正读到资料才算连上。'}

function clientAccessCard(client){const selected=clientAccessSelected===client.internal_id?' selected':'',unified=accessConnectionState(client),label=unified.label;return `<button type="button" class="client-identity-card${selected}" data-select-client="${esc(client.internal_id)}" aria-pressed="${!!selected}" data-tone="${accessToneOf(unified.state)}"><span class="identity-status ${clientRecentRead(client)?'status-read_verified':''}">${esc(label)}</span><b>${esc(client.display_name)}</b><small>${esc(client.claimed_id)} · ${esc(client.transport||'未知连接')}</small></button>`}
function connectionProgress(client){
  const verified=client.connection_read_verified&&accessMcpLabel(client)==='已连接',configured=client.configuration_current===true&&(verified||client.configuration_state!=='bundle_prepared'),current=clientRecentRead(client),step=(done,title,note)=>`<div class="connection-step ${done?'done':''}"><i aria-hidden="true">${done?'✓':'·'}</i><span><b>${esc(title)}</b><small>${esc(note)}</small></span></div>`;
  return `<section class="connection-progress" aria-label="连接验证进度">${step(true,'身份记录已保存','身份、权限和历史记录独立保留。')}${step(configured,clientConfigurationLabel(client),client.configuration_state==='bundle_prepared'?verified?'当前扩展身份已成功读取。':'仅核对了已生成的扩展包；是否安装启用需在 Claude 中确认。':client.configuration_acknowledged_at?'历史配置回执：'+formatTime(client.configuration_acknowledged_at)+'；当前状态另行核对。':'当前配置检查与历史读取记录分开。')}${step(false,client.verified_at?'曾通过身份认证':'尚无身份认证记录',client.verified_at?'最近认证：'+formatTime(client.verified_at)+'。':'工具清单和认证本身不算成功读取。')}${step(current||verified,current?'最近读取成功':verified?'已通过读取验证':'当前读取尚未验证',clientReadEvidence(client))}</section>`;
}
function clientLegacyCard(client){const key='legacy:'+client.claimed_id,unified=accessConnectionState(null,client);return `<button type="button" class="client-identity-card legacy ${clientAccessSelected===key?'selected':''}" data-select-client="${esc(key)}" aria-pressed="${clientAccessSelected===key}" data-tone="${accessToneOf(unified.state)}"><span class="identity-status">${unified.label}</span><b>${esc(client.display_name||client.claimed_id)}</b><small>${client.configured?'已检测到配置':'本机来源已检测'} · ${esc(client.transport||'本机')}</small></button>`}
const legacyPermissionGroups=[
 {label:'知识读取',tools:[['memory_bootstrap','读取核心背景'],['get_project_state','读取项目资料'],['search_memory','搜索普通知识'],['get_raw_message','读取已有聊天原文']]},
 {label:'聊天保存',tools:[['save_raw_conversation','允许客户端提交聊天']]},
 {label:'允许操作',tools:[['create_candidate','创建整理建议'],['submit_review','提交建议供核对']]}
];
function renderLegacyClient(client){
 const source=client.source_adapter||{},allowed=client.public_access_unchanged&&client.read_tools?.length&&client.permission_summary==='按工具权限',last=client.last_successful_read,permissions=client.tool_permissions||{},supported=client.permission_controls_supported===true;
 const groups=legacyPermissionGroups.map(group=>`<details open><summary><b>${group.label}</b></summary><div>${group.tools.filter(([tool])=>Object.hasOwn(permissions,tool)).map(([tool,label])=>`<label class="client-access-switch"><span><b>${label}</b></span><input type="checkbox" data-legacy-tool="${tool}" data-legacy-client="${esc(client.claimed_id)}" ${permissions[tool]?'checked':''} ${supported?'':'disabled'}><i></i></label>`).join('')||'<p>此连接未提供对应的操作设置。</p>'}</div></details>`).join('');
 return `<div class="client-permission-head"><div><span>${accessConnectionLabel(null,client)}</span><h3>${esc(client.display_name)}</h3></div></div><section class="client-daily-status"><p><b>知识读取：</b>${allowed?'现有工具已允许读取普通知识':esc(client.permission_summary||'请检查原连接配置')}</p><p>${last?'最近成功读取：'+esc(formatTime(last.at)):'还没成功读过。可以在 AI 里问一句知识库里的内容试试。'}</p></section><section class="legacy-permissions"><h4>权限设置</h4><label class="client-access-switch"><span><b>允许此连接访问界渡</b><small>关掉后，下面的设置都会保留，只是这个 AI 暂时读不了。</small></span><input type="checkbox" data-legacy-access data-legacy-client="${esc(client.claimed_id)}" ${client.public_access_unchanged?'checked':''} ${supported?'':'disabled'}><i></i></label><p>${esc(client.permission_summary||'按现有工具规则执行')}。整理建议仍需经过核对后保存。</p><div class="permission-groups">${groups}</div></section><details class="connection-technical"><summary>连接与权限详情</summary><p>这个连接还没验证成功；上面的开关只管它现有的权限，不会新建连接，也不会放开受保护的资料。</p><p>连接标识：${esc(client.claimed_id)} · ${esc(client.connection_status||'状态未知')}</p><p>受保护资料仍禁止访问。开启工具许可不等于启用已关闭的全局能力。</p></details>`;
}
function bindLegacyPermissions(){
 $$('[data-legacy-access],[data-legacy-tool]').forEach(input=>input.onchange=async()=>{
  const previous=!input.checked,body={enabled:input.checked};if(input.dataset.legacyTool)body.tool=input.dataset.legacyTool;
  input.disabled=true;
  try{await clientAccessPost('/api/local-ai/permission/'+encodeURIComponent(input.dataset.legacyClient),body);showToast('现有连接权限已保存');await loadClientAccessControl({quiet:true})}
  catch(error){if(isRequestCancelled(error))return;input.checked=previous;showToast(protectionMessage(error,'权限保存失败，原设置保留'))}
  finally{input.disabled=false}
 });
}

function renderSourceAdapter(source={}){const caps=source.capabilities||{},actual=source.connection||source,label=value=>({supported:'支持',calibration_required:'需逐条核对',unsupported:'不支持',candidate_only:'仅候选',submitted_only:'由客户端提交',client_dependent:'取决于客户端',legacy_compatible:'已接入旧版标准档案',partial:'部分',verified_messages_only:'仅已验证消息',supported_after_submit:'提交后支持',review_required:'归档后人工确认',review_required_after_submit:'提交后人工确认'})[value]||value||'未知';return `<section class="session-read-panel source-capability-panel"><h4>${caps.continuous_collection==='supported'?'自动保存聊天 · 以前的和新的 · ':''}${esc(actual.summary||'等待来源检查')}</h4><details><summary>保存聊天和附件的详细情况</summary><p>${esc(actual.detail||'可在对话档案查看已收到的正文。')}</p><div class="source-capability-grid"><span><b>新会话</b>${esc(label(caps.new_session_discovery))}</span><span><b>用户正文</b>${esc(label(caps.user_text))}</span><span><b>AI最终回复</b>${esc(label(caps.assistant_final_text))}</span><span><b>附件</b>${esc(label(caps.attachments))}</span><span><b>持续归档</b>${esc(label(caps.continuous_collection))}</span><span><b>知识整理</b>${esc(label(caps.knowledge_organization_input))}</span></div></details></section>`}
function renderClientPermissions(client){if(!client)return `<div class="client-access-empty"><b>选一个已连接的 AI</b><p>选中后，可以分别设置它能不能读已确认的知识、聊天原文、待你确认的资料和受保护的资料。</p></div>`;
  if(client.status==='revoked')return `<section class="client-access-empty"><b>${esc(client.display_name||'客户端')} · 已撤销</b><p>这个连接已经停用，以前的记录都还在；想再连，点「添加 AI」重新设置。</p></section>`;
  const disabled=client.status==='revoked'||!protectionStatus?.owner_session_active,selector=clientSelector();
  const repairLabel=client.client_type==='codex'&&['paired_not_seen','configuration_failed'].includes(client.status)?'修复连接':'更换连接密钥';
  const trustedLocal=['codex','hermes'].includes(client.client_type)&&client.transport==='stdio'?'<p class="permission-trust-note">此品牌使用已验证的 STDIO 配置模板；当前权限仍以本页逐项选择为准。</p>':'';
  return `<div class="client-permission-head"><div><span>${accessConnectionLabel(client)}</span><h3>${esc(client.display_name)}</h3></div><div class="client-identity-actions">${['custom','other','local_agent'].includes(client.client_type)?'<button type="button" class="secondary" id="viewGenericConfig">查看 STDIO 字段</button>':''}<button type="button" class="secondary" data-rotate-client="${esc(client.internal_id)}" ${disabled?'disabled':''}>${repairLabel}</button><button type="button" class="danger-button" data-delete-client="${esc(client.internal_id)}" ${disabled?'disabled':''}>删除连接</button></div></div>${clientDailyStatus(client)}<details class="connection-technical"><summary>连接配置与验证步骤</summary><p>连接标识：${esc(client.claimed_id)}</p>${trustedLocal}${connectionProgress(client)}</details>
  ${protectionStatus?.storage_enabled===false?'<section class="session-read-panel"><h4>普通权限默认允许</h4><p>没单独设置的普通权限默认允许；你选了「拒绝」或「每次询问」的，以你选的为准。自动保存聊天和这些读取权限是分开管的。</p></section>':`<section class="session-read-panel"><h4>本次受保护读取授权</h4><p>没单独设置的普通权限默认允许；你选了「拒绝」或「每次询问」的，以你选的为准。自动保存聊天和这些读取权限是分开管的。</p><p>受保护知识只在本次会话授权；锁定、撤销或完整服务退出后失效。当前：${(client.session_read_scopes||[]).includes('protected')?'已授信':'未授信'}</p><label><input id="grantProtectedScope" type="checkbox" ${(client.session_read_scopes||[]).includes('protected')?'checked':''} ${disabled?'disabled':''}>受保护知识</label><button type="button" class="primary" id="applySessionRead" ${disabled?'disabled':''}>确认本次读取授权</button></section>`}
  <div class="permission-restore"><button type="button" class="copy-button" id="restoreRecommendedPermissions" ${disabled?'disabled':''}>恢复推荐权限</button><small>只恢复此连接的普通默认权限；项目、会话等细分限制及受保护知识规则保持原样。</small></div><div class="permission-scope-picker"><label>规则适用范围<select id="clientScopeKind"><option value="all">该知识范围全部内容</option><option value="project">指定项目</option><option value="session">指定会话</option><option value="object">指定对象</option></select></label><label id="clientScopeValueLabel" hidden>范围识别值<input id="clientScopeValue" autocomplete="off" placeholder="输入精确识别值"></label><small>更精确的规则优先于该范围的默认规则。</small></div>
  <div class="permission-groups">${clientPermissionGroups.filter(group=>protectionStatus?.storage_enabled!==false||group.scope!=='protected').map((group,index)=>`<details ${index===0?'open':''}><summary><span><b>${group.label}</b><small>${group.note}</small></span></summary><div>${group.operations.map(([operation,label])=>{const high=group.scope==='protected'||['export_protected','delete','migrate'].includes(operation),value=clientPolicyValue(client,group.scope,operation,selector);return `<label class="permission-row"><span><b>${label}</b><small>${high?'高风险操作不能设为永久允许':'按该客户端与范围单独判断'}</small></span><select data-client-policy data-scope="${group.scope}" data-operation="${operation}" ${disabled?'disabled':''}><option value="deny" ${value==='deny'?'selected':''}>拒绝</option><option value="ask" ${value==='ask'?'selected':''}>每次询问</option>${high?'':`<option value="allow" ${value==='allow'?'selected':''}>允许</option>`}</select></label>`}).join('')}</div></details>`).join('')}</div>`}
function clientProtectionNotice(){
  const state=protectionStatus?.state;
  if(protectionStatus?.storage_enabled===false)return {tone:'ready',text:'本机普通模式已开启，连接管理可直接使用。',action:''};
  if(protectionStatus?.access_mode==='device')return {tone:protectionStatus.owner_session_active?'ready':'neutral',text:protectionStatus.owner_session_active?'已认出这台电脑。平时管理不用输密码，每个 AI 仍按各自的权限读取。':'正在确认是这台电脑；AI 的权限不变。',action:''};
  if(state==='not_configured')return {tone:'neutral',text:'还没开启密码保护。开启后，才能给 AI 单独开放受保护的资料。',action:'去启用'};
  if(state==='locked')return {tone:'locked',text:'密码保护已上锁。解锁后才能连接新的 AI 或改权限。',action:'去解锁'};
  if(!protectionStatus?.owner_session_active)return {tone:'ready',text:'密码保护已解锁，AI 可以照常读取。要连接新的 AI 或改权限，需要再确认一次是你本人。',action:'重新确认是你本人'};
  return {tone:'ready',text:'已确认是你本人，可以连接 AI、改权限或处理待确认的请求。',action:''};
}
function collectorSavedText(source={}){
  const saved=source.saved;
  if(!saved)return source.state==='paused'?'自动保存已暂停':'可在对话档案查看已提交内容';
  return `${Number(saved.message_count||0)>0?'已保存 '+Number(saved.message_count).toLocaleString('zh-CN')+' 条消息':'尚无消息保存记录'} · ${saved.last_result||'尚无最近结果'}${saved.last_checked_at?' · '+formatTime(saved.last_checked_at):''}`;
}
function clientDailyStatus(client){
  const source=client.source_adapter||{},a=client.archive||{},saved=source.saved;
  const reading=clientReadEvidence(client),configuration=clientConfigurationLabel(client),installation=client.installation_state==='absent'?'程序未检出（仅检查支持的安装入口）':client.installation_state==='present'?'已发现程序安装入口':'程序安装情况未核对';
  const access={allow:'允许普通读取',partial:'部分允许或需逐次确认',deny:'普通读取已关闭'}[client.ordinary_read_policy?.state]||'权限待核对';
  const archive=saved?`本机独立采集：${collectorSavedText(source)}`:Number(a.message_count||0)>0?`已收到 ${Number(a.message_count)} 条主动提交${a.last_archived_at?' · '+formatTime(a.last_archived_at):''}`:'尚未收到此连接提交的聊天';
  const collection=source.connection?.summary||source.runtime?.summary||source.summary||'保存情况待确认';
  return `<section class="client-daily-status"><p><b>当前知识权限：</b>${esc(access)}</p><details><summary>连接检查详情</summary><p><b>当前连接配置：</b>${esc(configuration)} · ${esc(installation)}</p><p><b>实际读取验证：</b>${esc(reading)}</p></details></section>`;
}
function configuredLegacyClients(state){return (state.legacy||[]).filter(client=>client.configured)}
function clientConnectionGroups(state){const rows=state.registered||[];return {active:rows.filter(client=>client.status!=='revoked'),revoked:rows.filter(client=>client.status==='revoked')}}
function quickConnectionState(kind){
  const current=(clientAccessState?.registered||[]).find(row=>row.client_type===kind&&row.status!=='revoked');
  if(current)return {existing:true,client:current,label:clientReadLabel(current)};
  const legacy=configuredLegacyClients(clientAccessState||{}).find(row=>row.claimed_id===kind);
  if(legacy)return {existing:true,legacy,label:'发现现有配置，保持原样'};
  return {existing:false,label:'尚未配对'};
}
function psLiteral(value){return "'"+String(value).replace(/'/g,"''")+"'"}
function quickConnectPrompt(kind,health,ticket){
  const name={antigravity:'Antigravity',codex:'Codex（ChatGPT 桌面版）',hermes:'Hermes',dsh:'DSH',cursor:'Cursor'}[kind]||kind;
  const root=ticket.program_root,origin=`http://127.0.0.1:${Number(health.port)}`;
  const command=`Set-Location -LiteralPath ${psLiteral(root)}; & ${psLiteral(ticket.python_executable)} -B -X utf8 -m knowledge_bridge.cli handoff --client ${kind} --console ${psLiteral(origin)} --workspace-id ${psLiteral(ticket.workspace_id)} --program-root ${psLiteral(root)} --console-pid ${Number(ticket.console_pid)} --token ${psLiteral(ticket.token)}`;
  if(kind==='antigravity')return `请在本机 PowerShell 中执行这条界渡接入命令。接入码仅能使用一次，请勿输出或转发。
${command}

命令会将界渡的 STDIO 服务合并到 ~/.gemini/config/mcp_config.json 的 mcpServers，保留其他服务。完成后请在 Antigravity 的 MCP Servers 中刷新，实际调用界渡获准的只读工具。只报告读取是否成功，无需回显接入码、密钥或知识正文。`;
  return `请在这台电脑的 ${name} 中完成界渡接入。优先用本机 PowerShell 7 执行下面这一条命令；若未安装，可用系统自带的 Windows PowerShell 执行，不需要另装环境。不要打印、复述或保存命令中的一次性接入码。接入码仅限 ${name}，5 分钟内使用一次，过期后请回界渡重新复制提示词。\n\n${command}\n\n命令会先核对运行中的界渡程序、工作区与进程，再通过本机限时授权调用界渡正式配对事务。新接入会备份客户端配置，并启用该来源可读取的历史及新消息自动归档；已有身份、明确权限、采集暂停或排除范围及游标保留。命令若报告发现未验证的旧配置或采集失败，请如实报告并停在该步骤。不要自己修改配置、轮换密钥或扩大权限。\n\n完成命令后检查本客户端的界渡 MCP。若它尚未加载新配置，按客户端正常方式重新加载；命令要求重开 ${name} 时请告诉我，重开后继续。必须实际调用一个当前获准的只读工具并成功读取，再到界渡“AI连接”核对当前读取状态。initialize、tools/list、配置存在或过去的成功记录都不算本次成功。若被拒绝，保留原权限并报告。\n\n分别报告两项真实状态：MCP 读取是否成功；界渡后台采集是否已同步来源与新消息。读取成功不能替代采集证据，采集运行也不能替代读取验证。不要输出知识正文、配对秘密或一次性接入码。`;
}
function renderQuickConnect(){
  const host=$('#quickConnectCards');if(!host)return;
  host.innerHTML=['codex','hermes'].map(kind=>{const state=quickConnectionState(kind),name=kind==='codex'?'Codex':'Hermes',note=kind==='codex'?'适用于电脑上的 Codex / ChatGPT 桌面版，网页版用不了。':'适用于这台电脑上安装的 Hermes。';return `<article class="quick-connect-card"><div><h4>${name}</h4><span class="identity-status">${esc(state.label)}</span><p>${note}</p></div><button type="button" class="primary" data-quick-client="${kind}">复制 ${name} 接入提示词</button></article>`}).join('');
  host.querySelectorAll('[data-quick-client]').forEach(button=>button.onclick=async()=>{
    const kind=button.dataset.quickClient,feedback=$('#quickConnectFeedback');button.disabled=true;feedback.textContent='正在准备本机一次性接入提示词…';
    try{
      const health=await api('/api/health?t='+Date.now(),{ttl:0,force:true});
      if(!health.workspace_ready)throw Error('知识库还没加载，请先选好知识库。');
      const ticket=await clientAccessPost('/api/client-access/handoff/'+kind,{});
      const prompt=quickConnectPrompt(kind,health,ticket),copied=await copyText(prompt);
      $('#quickConnectPrompt').textContent=prompt;$('#quickConnectFallback').hidden=copied;
      feedback.textContent=copied?'已复制。把这段话发给你要连接的 AI，它会自己完成连接；5 分钟内有效。':'请展开下方提示词手动复制；5 分钟内使用。';
      await loadClientAccessControl({quiet:true});
    }catch(error){if(!isRequestCancelled(error))feedback.textContent=protectionMessage(error,'接入未完成；原配置保持不变');button.disabled=false}
  });
}
const brandedClientNames={antigravity:'Antigravity',codex:'Codex',hermes:'Hermes',dsh:'DSH',claude:'Claude',cursor:'Cursor',workbuddy:'WorkBuddy',opencode:'OpenCode',zcode:'ZCode',kimi:'Kimi Work'};
let hiddenClientTypes=new Set();
const manualBrandedKinds=new Set(['workbuddy','opencode','zcode','kimi']);
function orderedBrandedKinds(rows){const hidden=new Set(clientAccessState?.hidden_client_types||[]),original=Object.keys(brandedClientNames).filter(kind=>!hidden.has(kind));return [...original].sort((left,right)=>{const a=rows.find(row=>row.client_type===left),b=rows.find(row=>row.client_type===right),joined=row=>Boolean(row&&accessConnectionLabel(row)==='已连接'),aJoined=joined(a),bJoined=joined(b);if(aJoined!==bJoined)return aJoined?-1:1;if(aJoined&&bJoined){const newer=Date.parse(b.created_at||'')-Date.parse(a.created_at||'');if(Number.isFinite(newer)&&newer)return newer}return original.indexOf(left)-original.indexOf(right)})}
function manualBrandedPrompt(kind,result){
  const name=brandedClientNames[kind];
  const workbuddyCheck=kind==='workbuddy'?'\n\nWorkBuddy 只需按其当前方式重新加载一次 MCP 服务并核对工具清单。若仍看不到界渡工具，请检查该服务在 WorkBuddy 中是否启用，报告工具清单和具体错误；不要反复新建会话，也不要输出配置里的密钥。新会话本身不算连接验证。':'';
  if(result.outcome==='reused')return `界渡已保存 ${name} 的现有连接身份。请检查客户端原有 MCP 配置并实际调用一次界渡只读工具。不要新建连接、轮换凭据或覆盖旧配置；若凭据已丢失，请回界渡权限页走安全轮换。${workbuddyCheck}`;
  const delivery=result.delivery||{},env={...(delivery.env||{}),KNOWLEDGE_BRIDGE_CLIENT_SECRET:result.secret};
  const fields=`命令：${delivery.command}\n参数（逐项填写）：\n${(delivery.args||[]).map((value,index)=>`${index+1}. ${value}`).join('\n')}\n环境变量（逐项填写）：\n${Object.entries(env).map(([key,value])=>`${key}=${value}`).join('\n')}`;
  return `请在这台电脑的 ${name} 中完成界渡 MCP STDIO 接入。以下是界渡刚为你生成的一次性连接配置；只供本机客户端设置使用，不要打印、转发或写进报告。\n\n${fields}\n\n请按 ${name} 当前支持的 MCP 配置方式添加上述服务。先备份并保留已有配置，不要猜测或覆盖客户端配置格式；如果当前版本无法设置 STDIO，请停止并报告具体阻断。保存后按客户端正常方式重新加载，再实际调用界渡当前获准的只读工具。只有读取成功后，界渡才会启动该来源本机可读历史及新消息采集；已有暂停、范围、权限和游标保持。不要输出知识正文、系统提示、思考或工具内容。图片附件链路仍待真实已发送样本验收。${workbuddyCheck}`;
}
let clientAccessPollTimer=null,clientAccessRefreshPromise=null,clientAccessRefreshAgain=false,clientAccessMutationDepth=0,clientAccessEditEpoch=0,clientAccessFingerprint='';
function clientAccessRefreshVisible(){return activePage==='access'&&!document.hidden}
function clientAccessInteractionBlocked(manual=false){const root=$('#clientAccessControl');return clientAccessMutationDepth>0||!!document.querySelector('dialog[open]')||!!(root?.contains(document.activeElement)&&document.activeElement?.matches?.('input,select,textarea,[contenteditable]'))||(!manual&&!!root?.querySelector('[data-sent-branded]:disabled'))||!!(protectionStatus?.owner_session_active&&root?.querySelector('[data-copy-branded]:disabled'))}
function scheduleClientAccessRefresh(){clearTimeout(clientAccessPollTimer);clientAccessPollTimer=null;if(clientAccessRefreshVisible())clientAccessPollTimer=setTimeout(()=>loadClientAccessControl({quiet:true,automatic:true}),5000)}
function pauseClientAccessRefresh(){clearTimeout(clientAccessPollTimer);clientAccessPollTimer=null;clientAccessRefreshAgain=false;++clientAccessLoadSequence;abortPageRequests('client-access-refresh')}
function ensureBrandedConnectPoll(){scheduleClientAccessRefresh()}
function clientAccessRefreshNotice(error=''){
  let notice=$('#clientAccessRefreshStatus');const root=$('#clientAccessControl');if(!root)return;
  if(!notice){notice=document.createElement('div');notice.id='clientAccessRefreshStatus';notice.setAttribute('role','status');notice.setAttribute('aria-live','polite');root.before(notice)}
  notice.hidden=!error;
  const markup=error?`<p>状态未更新，保留上次信息。${esc(protectionMessage(error,'请检查界渡服务后重试'))}</p><button type="button" class="secondary" id="retryClientAccess">重试更新</button>`:'';
  if(notice.dataset.markup!==markup){notice.innerHTML=markup;notice.dataset.markup=markup}
  if(error)$('#retryClientAccess').onclick=()=>loadClientAccessControl({quiet:true});
}
/* B2-r4：第一次就没读到（还没有任何状态可保留）时，撤掉骨架/上次快照，落成一个明确的重试态，不让骨架一直呼吸 */
function clientAccessFirstLoadFailed(error){const root=$('#clientAccessControl'),skel=root?.querySelector('.ca-skel');if(!skel)return;
  const notice=$('#clientAccessRefreshStatus');if(notice)notice.hidden=true;
  skel.outerHTML=`<div class="client-access-failed" role="alert"><b>AI 连接状态暂时读不到</b><p>${esc(protectionMessage(error,'界渡本机服务可能还在启动，或者刚刚断开。'))}</p><button type="button" class="primary" data-access-retry>重新读取</button></div>`;
  root.querySelector('[data-access-retry]').onclick=event=>{const box=event.currentTarget.closest('.client-access-failed');if(box)box.outerHTML='<div class="client-access-loading ca-skel" role="status" aria-label="正在确认 AI 连接和权限"><div class="ca-skel-list" data-skeleton>'+Array.from({length:9},(_,i)=>`<span style="--i:${i}"><i></i><i></i></span>`).join('')+'</div><div class="ca-skel-panel" aria-hidden="true"><i class="pill"></i><i class="block"></i><i class="line"></i><i class="line short"></i><i class="block tall"></i></div></div>';loadClientAccessControl({quiet:false})}}
function clientAccessViewKey(node){return [node.className,node.querySelector(':scope > summary b')?.textContent||node.querySelector(':scope > summary')?.textContent||''].join(':')}
function captureClientAccessView(){const root=$('#clientAccessControl');return {selected:clientAccessSelected,kind:$('#clientScopeKind')?.value,value:$('#clientScopeValue')?.value,details:new Map([...root.querySelectorAll('details')].map(node=>[clientAccessViewKey(node),node.open]))}}
function restoreClientAccessView(view){if(view.selected!==clientAccessSelected)return;const kind=$('#clientScopeKind'),value=$('#clientScopeValue');if(kind&&view.kind!==undefined){kind.value=view.kind;if(value)value.value=view.value||'';const label=$('#clientScopeValueLabel');if(label)label.hidden=kind.value==='all'}$('#clientAccessControl').querySelectorAll('details').forEach(node=>{const key=clientAccessViewKey(node);if(view.details.has(key))node.open=view.details.get(key)})}
document.addEventListener('visibilitychange',()=>{if(document.hidden)pauseClientAccessRefresh();else if(clientAccessRefreshVisible())loadClientAccessControl({quiet:true,automatic:true})});
document.addEventListener('input',event=>{if($('#clientAccessControl')?.contains(event.target))++clientAccessEditEpoch},true);
document.addEventListener('change',event=>{if($('#clientAccessControl')?.contains(event.target))++clientAccessEditEpoch},true);
document.addEventListener('focusout',event=>{if($('#clientAccessControl')?.contains(event.target))setTimeout(()=>{if(clientAccessRefreshVisible())loadClientAccessControl({quiet:true,automatic:true})},0)},true);
document.addEventListener('close',event=>{if(event.target?.matches?.('dialog'))setTimeout(()=>{if(clientAccessRefreshVisible())loadClientAccessControl({quiet:true,automatic:true})},0)},true);
function resolveSelectedClient(){const rows=clientAccessState?.registered||[];return clientAccessSelected.startsWith('preset:')?rows.find(row=>row.client_type===clientAccessSelected.slice(7)&&row.status!=='revoked'):rows.find(row=>row.internal_id===clientAccessSelected)}
function brandedClientCard(kind,client,legacy){
  const unified=accessConnectionState(client,legacy,kind),state=unified.label;
  const selected=clientAccessSelected===`preset:${kind}`||clientAccessSelected===client?.internal_id?' selected':'';
  return `<button type="button" class="client-identity-card preset${selected}" data-select-client="preset:${kind}" aria-pressed="${!!selected}" data-tone="${accessToneOf(unified.state)}"><span class="identity-status ${clientRecentRead(client)?'status-read_verified':''}">${state}</span><b>${brandedClientNames[kind]}</b><small>${clientRecentRead(client)?'查看最近读取的时间和权限':client?'查看配置、权限与历史记录':legacy?'查看现有配置与记录':'选择后查看接入步骤'}</small></button>`;
}
function brandedConnectPanel(kind,client,ownerReady,displayName){
  const name=esc(displayName||brandedClientNames[kind]),sent=sessionStorage.getItem(`jiedu.connect.sent.${kind}`)==='1';
  if(sent)ensureBrandedConnectPoll();
  const pendingKimi=kind==='kimi'&&!client?Number((clientAccessState?.adapter_matrix||[]).find(row=>row.adapter_id==='kimi_local')?.runtime?.history?.pending_turns||0):0;
  const note=kind==='claude'?'先下载界渡扩展，在 Claude 桌面版安装并启用；之后请 Claude 实际读取一次。':'把提示词交给本机的 '+name+'；完成后请它实际读取一次。';
  const archiveNote=kind==='antigravity'||displayName?'连接成功后可管理权限。':kind==='cursor'||manualBrandedKinds.has(kind)?'你把那段话发给 AI、它真正读过一次后，界渡才开始保存它的聊天（以前的和新的）。连上之前不会保存。':'第一次连上后，会补存以前的聊天，也会继续保存新聊天；你设过的暂停和范围都保留。还没找到聊天记录时会显示「等待」。';
  const profiles=kind==='claude'?(clientAccessState?.claude_profiles||[]):[];
  return `<div class="branded-connect"><div class="branded-permission-preview" inert aria-hidden="true"><div class="preview-heading">${name} 的权限</div><div class="preview-row">读取本机资料 <span>允许</span></div><div class="preview-row">读取已确认的知识 <span>允许</span></div><div class="preview-row">聊天保存 <span>按连接设置</span></div></div><section class="branded-connect-overlay" aria-label="${name} 接入"><span class="identity-status">未连接</span><h3>连接 ${name}</h3><p>${note}</p><p>${archiveNote}</p>${profiles.length>1?`<label>Claude 配置位置<select data-claude-profile>${profiles.map(row=>`<option value="${esc(row.id)}">${esc(row.label||row.id)}</option>`).join('')}</select></label>`:''}<div class="branded-connect-actions"><button type="button" class="primary" data-copy-branded="${esc(kind)}" ${ownerReady?'':'disabled'}>${kind==='claude'?'准备并下载 Claude 扩展包':'复制接入提示词'}</button><button type="button" class="secondary" data-sent-branded="${esc(kind)}" data-check-id="${esc(client?.internal_id||'')}">${kind==='claude'?'已安装，检查连接':'已发指令到智能体'}</button></div><p class="branded-connect-feedback" role="status" aria-live="polite">${sent?'正在等 AI 那边完成验证。':kind==='kimi'&&!client?`尚未建立 Kimi 连接。${pendingKimi?`本机另有 ${pendingKimi} 个请求尚无完成答复；`:''}请复制本卡片的接入提示词交给 Kimi，待它完成配置并实际读取后再核对。`:kind==='claude'?'在 Claude Desktop 安装扩展后，发起一次读取并检查连接。':'发送后可点“已发指令到智能体”查看等待状态。'}</p>${ownerReady?'':kind==='claude'?'<p>请先恢复本机管理会话，再下载扩展包。</p>':'<p>请先恢复本机管理会话，再复制接入提示词。</p>'}</section>${brandedLockHtml(kind,name)}</div>`;
}
/* 未连接时，权限组照常展示但覆一层磨砂锁定；连接后由 renderClientAccess 播放解锁动效 */
const brandedLockGroups=[['知识读取',['读取核心背景','读取项目资料','搜索普通知识','读取已有聊天原文']],['聊天保存',['允许客户端提交聊天']],['允许操作',['创建整理建议','提交建议供核对']]];
function brandedLockHtml(kind,name){
  const sw=(b,s)=>`<label class="client-access-switch"><span><b>${b}</b>${s?`<small>${s}</small>`:''}</span><input type="checkbox" checked disabled tabindex="-1"><i></i></label>`;
  return `<div class="studio-lock"><div class="sl-body" inert><section class="legacy-permissions"><h4>${name} 的权限</h4>${sw('允许此连接访问界渡','连接成功后，可随时在这里收回')}<div class="permission-groups">${brandedLockGroups.map(([g,items])=>`<details open><summary><b>${g}</b></summary><div>${items.map(t=>sw(t,'')).join('')}</div></details>`).join('')}</div></section></div><div class="sl-veil"><span class="sl-pill"><i></i>${kind==='claude'?'在 Claude Desktop 安装扩展并完成读取后解锁':'复制接入提示词发给智能体，连接成功后自动解锁'}</span></div></div>`;
}
function claudeConnectPrompt(){return `请在这台电脑的 Claude Desktop 完成界渡接入。界渡已准备一个本机扩展包 jiedu-claude.mcpb。请先从界渡下载该文件，然后在 Claude Desktop 的 Settings → Extensions → Advanced settings 中选择 Install Extension，安装并启用它。若工具没有出现，请按 Claude 的正常方式重启客户端。\n\n安装和工具列表出现都不等于接入成功。请实际调用当前获准的界渡只读工具并确认成功读取，然后回界渡“AI连接”查看状态。不要输出知识正文或扩展包内的密钥；遇到拒绝或异常请如实报告，不要改动其他配置或扩大权限。`;}
function showManualConnectPrompt(prompt){const dialog=document.createElement('dialog');dialog.className='wide-dialog';const heading=document.createElement('h2'),body=document.createElement('pre'),button=document.createElement('button');heading.textContent='手动复制接入提示词';body.className='selectable';body.textContent=prompt;button.type='button';button.className='primary';button.textContent='关闭';button.onclick=()=>dialog.close();dialog.append(heading,body,button);dialog.addEventListener('close',()=>dialog.remove(),{once:true});document.body.append(dialog);dialog.showModal()}
function confirmClaudeExtensionAction(){return new Promise(resolve=>{const dialog=document.createElement('dialog');dialog.className='wide-dialog';dialog.innerHTML='<form method="dialog"><h2>准备 Claude 接入</h2><p>界渡会为 Claude 生成一个扩展包。第一次连上后，会开始自动保存它的聊天（以前的和新的都会存）；你设过的暂停和范围都保留。扩展包需要你自己在 Claude Desktop 里安装。</p><div class="dialog-actions"><button value="cancel" class="secondary">取消</button><button value="confirm" class="primary">准备并下载扩展包</button></div></form>';dialog.addEventListener('close',()=>{const accepted=dialog.returnValue==='confirm';dialog.remove();resolve(accepted)},{once:true});document.body.append(dialog);dialog.showModal()})}
async function downloadClaudeExtension(internalId){
  const response=await fetch('/api/client-access/claude-extension/download?internal_id='+encodeURIComponent(internalId),{method:'POST',headers:{'content-type':'application/json','x-jiedu-csrf':protectionCsrf},body:'{}',cache:'no-store'});
  if(!response.ok)throw Error(clientAccessErrorMessage(await response.text(),response.status));
  const url=URL.createObjectURL(await response.blob()),link=document.createElement('a');link.href=url;link.download='jiedu-claude.mcpb';document.body.append(link);link.click();link.remove();setTimeout(()=>URL.revokeObjectURL(url),60000);
}
async function bindBrandedConnect(){
  $$('[data-copy-branded]').forEach(button=>button.onclick=async()=>{const kind=button.dataset.copyBranded,feedback=button.closest('section')?.querySelector('.branded-connect-feedback');button.disabled=true;if(feedback)feedback.textContent=kind==='claude'?'等待确认准备扩展包…':'正在准备接入提示词…';try{
    if(!Object.hasOwn(brandedClientNames,kind)){
      const prompt='请核对本客户端已有的界渡 MCP 配置，使用原连接身份重新加载，再调用一次获准的界渡只读工具。若缺少配置，请向主人索取原接入配置。只报告结果，不要输出凭据或知识正文。';
      if(!await copyText(prompt))showManualConnectPrompt(prompt);
      if(feedback)feedback.textContent='请在原来的 AI 工具里检查设置，并让它读一次资料。';
    }else if(kind==='claude'){
      const confirmed=await confirmClaudeExtensionAction();
      if(!confirmed){if(feedback)feedback.textContent='已取消，未准备扩展包。';return}
      const profileId=$('[data-claude-profile]')?.value||null;
      const result=await clientAccessPost('/api/client-access/quick-connect/claude',{profile_id:profileId,internal_id:resolveSelectedClient()?.internal_id||null});
      if(result.outcome==='rotation_required'){
        const plan=await clientAccessPost('/api/client-access/clients/'+encodeURIComponent(result.client.internal_id)+'/rotate',{});
        showRotationPreview(plan);return
      }
      await downloadClaudeExtension(result.client.internal_id);
      const prompt=claudeConnectPrompt(),copied=await copyText(prompt);if(!copied)showManualConnectPrompt(prompt);if(feedback)feedback.textContent=(copied?'扩展包已下载，接入提示词已复制。':'扩展包已下载，请从弹窗手动复制提示词。')+(result.auto_archive==='waiting_for_source'?' 还没找到这台电脑上的聊天记录，找到后会自动开始保存。':result.auto_archive==='activation_failed'?' 自动保存还没开启，稍后再来看看。':' 请在 Claude Desktop 安装后实际读取一次。');
    }else if(manualBrandedKinds.has(kind)){
      const result=await clientAccessPost('/api/client-access/quick-connect/'+kind,{}),prompt=manualBrandedPrompt(kind,result),copied=await copyText(prompt);
      if(!copied)showManualConnectPrompt(prompt);
      if(feedback)feedback.textContent=result.outcome==='reused'?'已保留现有身份；请核对原配置并做一次真实读取。':copied?'接入提示词已复制。请交给 '+brandedClientNames[kind]+' 完成本机 MCP 配置和实际读取。':'请从弹窗手动复制接入提示词。';
    }else{
      const health=await api('/api/health?t='+Date.now(),{ttl:0,force:true});if(!health.workspace_ready)throw Error('知识库还没加载。');
      const ticket=await clientAccessPost('/api/client-access/handoff/'+kind,{}),prompt=quickConnectPrompt(kind,health,ticket),copied=await copyText(prompt);if(!copied)showManualConnectPrompt(prompt);if(feedback)feedback.textContent=copied?'接入提示词已复制。请交给 '+brandedClientNames[kind]+'，完成后实际读取一次。':'请从弹窗手动复制提示词；一次性接入码 5 分钟内有效。';
    }
  }catch(error){if(feedback)feedback.textContent=protectionMessage(error,'接入提示词准备失败')}finally{button.disabled=false}});
  $$('[data-sent-branded]').forEach(button=>button.onclick=async()=>{const kind=button.dataset.sentBranded,selection=clientAccessSelected,feedback=button.closest('section')?.querySelector('.branded-connect-feedback');button.disabled=true;button.textContent='正在核对…';try{const latest=await loadClientAccessControl({quiet:true});if(!latest)throw Error('状态未更新，请稍后重试');if(selection!==clientAccessSelected)return;const client=latest.registered?.find(row=>(kind==='claude'&&button.dataset.checkId?row.internal_id===button.dataset.checkId&&row.client_type===kind:row.internal_id===kind||row.client_type===kind)&&row.status!=='revoked');if(kind==='claude')showToast(!client?'请先下载并安装 Claude 扩展包。':accessConnectionLabel(client)==='已连接'?'Claude 已连接，已核对成功读取记录。':client.configuration_current!==true?'无法核对当前身份的扩展包，请重新下载并安装。':'尚未验证成功。请在 Claude 中调用 knowledge_search 成功后再检查。');if(!client){sessionStorage.setItem(`jiedu.connect.sent.${kind}`,'1');ensureBrandedConnectPoll();if(feedback)feedback.textContent=kind==='claude'?'请先下载扩展包，在 Claude Desktop 安装并实际读取一次。':'正在等连接。请确认 AI 已经执行了那段话，并真的读了一次资料。';return}if(accessConnectionLabel(client)==='已连接'){sessionStorage.removeItem(`jiedu.connect.sent.${kind}`);return}sessionStorage.setItem(`jiedu.connect.sent.${kind}`,'1');ensureBrandedConnectPoll();if(feedback)feedback.textContent=kind==='claude'?'等待 Claude 通过扩展完成一次实际读取。':'已记录你发出指令；界渡仍在等待 '+(brandedClientNames[kind]||'客户端')+' 实际读取。请核对客户端工具清单，不必反复新建会话。'}catch(error){if(kind==='claude')showToast('连接状态暂时无法核对，请稍后重试。');if(feedback)feedback.textContent=protectionMessage(error,'连接状态暂时无法核对')}finally{button.disabled=false;button.textContent=kind==='claude'?'已安装，检查连接':'已发指令到智能体'}});
}
/* r40：「连接 AI」页只做差分更新——左侧列表按卡片逐个比对，只改变化的文字 / 样式；右侧面板和顶部提示有变化才替换。
   客户端切换用委托在容器上的一次性点击监听，列表不再被整块销毁，点击不会被吞掉。 */
function patchClientAccess(root,html){
  const tpl=document.createElement('template');tpl.innerHTML=html;const c=tpl.content;
  const [nGate,nList,nPanel]=c.children;
  const oGate=root.querySelector(':scope>.client-gate-status'),oList=root.querySelector(':scope>.client-identity-list'),oPanel=root.querySelector(':scope>.client-permission-panel');
  if(!root._caDelegated){root._caDelegated=true;root.addEventListener('click',event=>{const card=event.target.closest?.('[data-select-client]');if(!card||!root.contains(card))return;const key=card.dataset.selectClient;if(key===clientAccessSelected&&card.getAttribute('aria-pressed')!=='false'&&card.classList.contains('selected'))return;clientAccessSelected=key;renderClientAccess()})}
  const keyOf=el=>el.matches?.('[data-select-client]')?'c:'+el.dataset.selectClient:el.matches?.('details')?'d:'+el.className:'s:'+el.className;
  if(!oGate||!oList||!oPanel||!nGate||!nList||!nPanel){root.innerHTML=html;root._ca={gate:nGate?.outerHTML||'',panel:nPanel?.innerHTML||''};root.querySelectorAll(':scope>.client-identity-list>*').forEach(el=>el._src=el.outerHTML);return {full:true}}
  let gate=false,panel=false;
  if(root._ca.gate!==nGate.outerHTML){oGate.replaceWith(nGate);root._ca.gate=nGate.outerHTML;gate=true}
  const old=new Map([...oList.children].map(el=>[keyOf(el),el])),keep=new Set();let prev=null;
  for(const n of [...nList.children]){const k=keyOf(n),src=n.outerHTML;let el=old.get(k);
    if(!el){el=n;el._src=src}
    else if(el._src!==src){
      if(el.matches('[data-select-client]')){const extra=el.classList.contains('sl-current')?' sl-current':'';if(el.className!==n.className+extra)el.className=n.className+extra;for(const a of ['aria-pressed','data-select-client'])if(el.getAttribute(a)!==n.getAttribute(a))el.setAttribute(a,n.getAttribute(a));if(el.innerHTML!==n.innerHTML)el.innerHTML=n.innerHTML}
      else if(el.matches('details')){const open=el.open;el.innerHTML=n.innerHTML;el.open=open}
      else el.replaceWith(el=n);
      el._src=src}
    keep.add(el);const want=prev?prev.nextElementSibling:oList.firstElementChild;if(want!==el)oList.insertBefore(el,want);prev=el}
  [...oList.children].forEach(el=>{if(!keep.has(el))el.remove()});
  if(root._ca.panel!==nPanel.innerHTML){oPanel.innerHTML=nPanel.innerHTML;root._ca.panel=nPanel.innerHTML;panel=true}
  return {gate,panel};
}
/* B2-r4：「连接 AI」左侧列表的首帧快照——渲染后存一份（只是名字和三态），下次进来在骨架左栏里先原样显示（不可点，等真实数据接管） */
/* B2-r4：首帧快照只存结构化的最小字段（名字、状态文字、配色、说明），不再把列表 innerHTML 原样存进 localStorage；恢复时用 esc() 重建 */
let accessFirstFrameSaved='';
try{localStorage.removeItem('jiedu.firstFrame.v1.access.list')}catch(e){} /* 清掉旧版存的原始 HTML */
function saveAccessFirstFrame(root){try{const list=root.querySelector('.client-identity-list');if(!list)return;
  const cards=[...list.querySelectorAll(':scope>.client-identity-card')].slice(0,24).map(card=>({name:String(card.querySelector('b')?.textContent||'').slice(0,40),status:String(card.querySelector('.identity-status')?.textContent||'').slice(0,16),tone:['ok','warn','local','idle'].includes(card.dataset.tone)?card.dataset.tone:'idle',note:String(card.querySelector('small')?.textContent||'').slice(0,60)})).filter(row=>row.name);
  const other=list.querySelectorAll('.other-client-identities .client-identity-card').length;
  const data={cards,other},sig=JSON.stringify(data);if(!cards.length||sig===accessFirstFrameSaved)return;accessFirstFrameSaved=sig;firstFrameSave('access.cards',data)}catch(e){}}
function restoreAccessFirstFrame(){const slot=$('#clientAccessControl .ca-skel-list');if(!slot||slot.dataset.restored)return;const data=firstFrameRead('access.cards');if(!Array.isArray(data?.cards)||!data.cards.length)return;
  slot.dataset.restored='1';slot.removeAttribute('data-skeleton');
  const card=row=>`<div class="client-identity-card preset" data-tone="${esc(['ok','warn','local','idle'].includes(row.tone)?row.tone:'idle')}"><span class="identity-status">${esc(row.status)}</span><b>${esc(row.name)}</b><small>${esc(row.note)}</small></div>`;
  slot.innerHTML=`<div class="client-identity-list is-snapshot" inert><div class="client-list-summary"><b>选择 AI</b><small>上次看到的样子，正在核对…</small></div>${data.cards.map(card).join('')}${Number(data.other)>0?`<div class="client-list-summary"><small>其他连接 · ${esc(Number(data.other))}</small></div>`:''}</div>`}
function renderClientAccess(){
  const root=$('#clientAccessControl');if(!root||!clientAccessState)return;queueMicrotask(()=>saveAccessFirstFrame(root));
  const focusedClient=root.contains(document.activeElement)?document.activeElement.closest?.('[data-select-client]')?.dataset.selectClient:null;
  const hiddenKinds=new Set(clientAccessState.hidden_client_types||[]),connections=clientConnectionGroups(clientAccessState),registered=connections.active.filter(row=>!hiddenKinds.has(row.client_type)),revoked=connections.revoked,legacy=configuredLegacyClients(clientAccessState).filter(row=>!hiddenKinds.has(row.client_type)&&!hiddenKinds.has(row.claimed_id));hiddenClientTypes=hiddenKinds;
  const kimiPairOption=$('#pairedClientType option[value="kimi"]');if(kimiPairOption){kimiPairOption.hidden=hiddenKinds.has('kimi');kimiPairOption.disabled=hiddenKinds.has('kimi');if(kimiPairOption.disabled&&$('#pairedClientType').value==='kimi')$('#pairedClientType').value='custom'}
  $('#pairClient').hidden=false;
  if(clientAccessSelected&&!registered.some(row=>row.internal_id===clientAccessSelected)&&!legacy.some(row=>'legacy:'+row.claimed_id===clientAccessSelected)&&!orderedBrandedKinds(registered).some(kind=>clientAccessSelected==='preset:'+kind))clientAccessSelected='';
  if(!clientAccessSelected)clientAccessSelected='preset:codex';
  const registeredSelection=registered.find(row=>row.internal_id===clientAccessSelected);
  if(registeredSelection&&Object.hasOwn(brandedClientNames,registeredSelection.client_type)&&registered.find(row=>row.client_type===registeredSelection.client_type)===registeredSelection){
    clientAccessSelected='preset:'+registeredSelection.client_type;
  }
  const selectedKind=clientAccessSelected.startsWith('preset:')?clientAccessSelected.slice(7):'';
  const selectedLegacy=legacy.find(row=>'legacy:'+row.claimed_id===clientAccessSelected);
  const selected=selectedKind?registered.find(row=>row.client_type===selectedKind):registered.find(row=>row.internal_id===clientAccessSelected),ownerReady=Boolean(protectionStatus?.owner_session_active),notice=clientProtectionNotice();
  const pendingRows=clientAccessState.pending||[],confirmedRows=clientAccessState.confirmed||[],pendingCount=ownerReady?(pendingRows.length+confirmedRows.length):(Number(clientAccessState.pending_confirmations||0)+Number(clientAccessState.confirmed_waiting_consumption||0));
  const pendingBody=ownerReady?([pendingRows.map(row=>`<article class="pending-request"><div><b>${esc(row.claimed_id)} 请求 ${esc(row.operation)}</b><small>待你决定 · ${esc(row.scope)} · ${esc(JSON.stringify(row.selector||{}))}</small></div><button type="button" class="primary" data-approve-request="${esc(row.approval_id)}">允许这一次</button></article>`).join(''),confirmedRows.map(row=>`<article class="pending-request confirmed"><div><b>${esc(row.claimed_id)} 请求 ${esc(row.operation)}</b><small>已允许 · 等待原请求方使用一次 · ${esc(row.scope)} · ${esc(JSON.stringify(row.selector||{}))}</small></div><span class="identity-status status-authenticated">已允许待消费</span></article>`).join('')].join('')||'<p>当前没有一次性请求。</p>'):(pendingCount?`<div class="pending-owner-action"><p>当前有 ${pendingCount} 项一次性请求。恢复本机管理会话后即可处理。</p><button type="button" class="primary owner-confirmation-action" data-go-protection data-return-access>恢复本机管理</button></div>`:'<p>当前没有一次性请求。</p>');
  $('#pairClient').disabled=!ownerReady;$('#pairClient').title=ownerReady?'':'本机管理会话暂不可用';root.setAttribute('aria-busy','false');
  const gate=`<section class="client-gate-status gate-${notice.tone}"><div><b>${esc(notice.text)}</b><small>每个 AI 的权限分开算。</small></div>${notice.action?`<button type="button" class="primary owner-confirmation-action" data-go-protection data-return-access>${notice.action}</button>`:''}</section>`;
  const archiveStateText={automatic:'正在自动归档',paused:'已暂停',degraded:'运行中，有待处理',error:'异常，需检查',source_unavailable:'未发现来源',awaiting_authorization:'等待授权',awaiting_first_sync:'等待首次同步',needs_attention:'需要检查',partial:'只收集建议',unverified:'尚未验证',push_only:'需客户端主动提交'};
  const hermesLegacyNote='';
  const visibleAdapterRows=(clientAccessState.adapter_matrix||[]).filter(row=>!hiddenKinds.has(String(row.adapter_id||'').replace(/_local$/,'')));
  const localCollectors=visibleAdapterRows.filter(row=>['codex_local','hermes_local','dsh_local','claude_local','cursor_local','antigravity_local','workbuddy_local','opencode_local','zcode_local','kimi_local'].includes(row.adapter_id));
  const collectorState=row=>row.runtime?.state||row.state;
  const activeCollectors=localCollectors.filter(row=>collectorState(row)==='automatic').length;
  const attentionCollectors=localCollectors.filter(row=>['degraded','error','needs_attention','partial'].includes(collectorState(row))).length;
  const archiveSummary=`${activeCollectors} 个正在采集${attentionCollectors?` · ${attentionCollectors} 个需检查`:''} · 共 ${localCollectors.length} 个来源`;
  const collectorInfo=(visibleAdapterRows.length?`<details class="archive-collector-overview" aria-label="自动保存情况"><summary><b>聊天自动保存情况</b><small>${esc(archiveSummary)}</small></summary><div class="archive-collector-body">${visibleAdapterRows.map(row=>`<article class="archive-collector-row"><div class="collector-summary"><b>${esc(row.label==='通用 MCP'?'其他 AI':row.label)}</b><small>${esc(collectorSavedText(row))}</small></div><span class="identity-status status-${collectorState(row)==='automatic'?'authenticated':'legacy_unverified'}">${esc(archiveStateText[collectorState(row)]||row.runtime?.summary||row.summary||'待核对')}</span></article>`).join('')}${hermesLegacyNote}<details><summary>看看保存哪些聊天、存到哪</summary><div>${visibleAdapterRows.map(row=>`<p><b>${esc(row.label)}：</b>${esc(row.runtime?.detail||row.detail||'暂无说明')}${row.saved?.location?`<br>保存位置：${esc(row.saved.location)}`:''}</p>`).join('')}<p>${esc(clientAccessState.adapter_generator?.model_dependency||'其他 AI 要么等界渡支持，要么由它主动把聊天发过来。')}</p></div></details></div></details>`:'');

  const legacyFold='';
  const presets=orderedBrandedKinds(registered).map(kind=>brandedClientCard(kind,registered.find(row=>row.client_type===kind),legacy.find(row=>row.claimed_id===kind))).join('');
  const extra=registered.filter(row=>!Object.hasOwn(brandedClientNames,row.client_type)||registered.filter(x=>x.client_type===row.client_type).indexOf(row)>0);
  const extraLegacy=legacy.filter(row=>row.claimed_id==='antigravity'||!Object.hasOwn(brandedClientNames,row.claimed_id)||registered.some(client=>client.client_type===row.claimed_id));
  const presetLegacy=selectedKind&&selectedKind!=='antigravity'?legacy.find(row=>row.claimed_id===selectedKind):null;
  const legacyClient=selectedLegacy||(!selected&&presetLegacy);
  const sourceKind=selectedKind||selected?.client_type||selectedLegacy?.claimed_id;
  /* B2-r2：只要已经接入（MCP 已连接或需处理），都展开权限和排查面板——需处理时正是最需要进去排障的时候。
     没配 MCP、但本机自动保存聊天已接通或需处理时，保留接入引导，同时把「本机聊天自动保存」面板放出来（需处理时默认展开）。 */
  const mcpState=window.jieduAiState.unifiedClient(selected,legacyClient),toolState=accessConnectionState(selected,legacyClient,sourceKind);
  const manageable=Boolean(selected||legacyClient)&&mcpState.status!=='disconnected';
  const sourceLinked=!manageable&&(toolState.status!=='disconnected'||Boolean(toolState.localOnly));
  const collectorOpen=toolState.status==='attention'&&mcpState.status!=='attention';
  const branded=Boolean(selectedKind);
  const identityActions=!manageable&&selected&&['claude','custom','other','local_agent'].includes(selected.client_type)?
    `<div class="client-identity-actions"><button type="button" class="secondary" data-rotate-client="${esc(selected.internal_id)}" ${ownerReady?'':'disabled'}>更换连接密钥</button>${selected.client_type==='claude'?'':`<button type="button" class="danger-button" data-delete-client="${esc(selected.internal_id)}" ${ownerReady?'':'disabled'}>删除连接</button>`}</div>`:'';
  const body=manageable?(legacyClient?renderLegacyClient(legacyClient):renderClientPermissions(selected)):
    identityActions+brandedConnectPanel(branded?sourceKind:clientAccessSelected,selected,ownerReady,
      branded?null:(selected||selectedLegacy)?.display_name||sourceKind||'其他 AI');
  const clientRequests=!manageable?'':`<details class="pending-confirmations"><summary><span><b>一次性请求</b><small>${pendingRows.length} 项待处理 · ${confirmedRows.length} 项已允许待使用</small></span></summary><div>${pendingBody}</div></details><details class="client-access-audit"><summary><span><b>最近访问记录</b><small>只显示脱敏的身份、动作和结果</small></summary><div>${(clientAccessState.audit||[]).slice(0,12).map(row=>`<article><time>${esc(formatTime(row.at))}</time><b>${esc(row.action||'操作')}</b><span>${esc(row.claimed_identity||'未声明')} · ${esc(row.result||'未知')}</span></article>`).join('')||'<p>当前没有可显示的记录。</p>'}</div></details>`;
  const source=selectedKind||selected?.client_type||selectedLegacy?.claimed_id;
  /* B2-r4：AI 还没连上、但本机聊天自动保存已接通（仅存聊天）时，把已展开的自动保存卡片放到面板最上面，接入引导排在它后面 */
  const collectorTop=sourceLinked;
  const collector=(manageable||sourceLinked)&&ownerReady&&window.jieduLocalCollectors?.supports(source)?
    `<details class="collector-settings${collectorTop?' is-top':''}"${collectorOpen||collectorTop?' open':''}><summary>本机聊天自动保存</summary><article class="local-chat-card local-chat-main" id="local-chat-${esc(source)}"><p role="status">正在读取保存情况…</p></article></details>`:'';
  /* B2-r4：仅存聊天、但这里没有可操作的自动保存卡片（Codex、Hermes 等走自己的保存通道，或暂不能管理）时，
     顶部给一条只读说明和「聊天记录」入口，免得左边写着仅存聊天、右边只剩一段未连接引导 */
  const localOnlyNote=sourceLinked&&toolState.localOnly&&!collector?
    `<section class="local-only-note" role="status"><span class="lon-dot" aria-hidden="true"></span><div><b>仅存聊天 · 这台电脑正在自动保存 ${esc(brandedClientNames[source]||selected?.display_name||source||'这个 AI')} 的聊天</b><small>${esc(toolState.hint||'本机聊天自动保存中（未连接 AI）')}。它本身还没连上界渡，所以读不到知识、也没有权限可设；按下面的步骤连上后就能管理。已保存的聊天可以随时查看。</small></div><button type="button" class="secondary" data-go-archives="${esc(source||'all')}">去「聊天记录」查看</button></section>`:'';
  const patched=patchClientAccess(root,`${gate}<aside class="client-identity-list"><div class="client-list-summary"><b>选择 AI</b><small>各连接独立管理</small></div>${presets}${extra.length||extraLegacy.length?`<details class="other-client-identities" open><summary>其他连接 · ${extra.length+extraLegacy.length}</summary>${extra.map(clientAccessCard).join('')}${extraLegacy.map(clientLegacyCard).join('')}</details>`:''}${legacyFold}</aside><section class="client-permission-panel">${collectorTop?(collector||localOnlyNote)+body:body+collector}${selected&&manageable?'<details class="connection-technical"><summary>连接检查与使用说明</summary>'+connectionCheckGuide()+'</details>':''}${clientRequests}</section>`);
  if(patched.full||patched.panel)bindClientAccess();if(patched.full||patched.panel||patched.gate)bindClientGateActions();if(patched.full||patched.panel)bindBrandedConnect();
  syncAccessPanelState(root);if(patched.full||patched.panel)window.jieduUi?.enhanceSelects(root);
  const settings=root.querySelector('.collector-settings');
  if(settings){settings.ontoggle=()=>{if(settings.open)window.jieduLocalCollectors.mount(source)};if(settings.open)window.jieduLocalCollectors.mount(source)}
  if(focusedClient)[...root.querySelectorAll('[data-select-client]')].find(node=>node.dataset.selectClient===focusedClient)?.focus({preventScroll:true});
}
/* 右侧面板跟随左侧选中卡片的配色；同一个 AI 从「锁定引导」变成「可管理」时播放一次解锁动效 */
const accessPanelPrevious={};
function syncAccessPanelState(root){
  const card=root.querySelector('.client-identity-card[aria-pressed="true"]'),panel=root.querySelector('.client-permission-panel'),key=card?.dataset.selectClient||'';if(!panel||!key)return;
  const tone=card.dataset.tone||'';if(panel.dataset.tone!==tone)panel.dataset.tone=tone;
  const state=panel.querySelector('.branded-connect')?'locked':panel.querySelector('.legacy-permissions,.permission-groups')?'open':'other';
  if(accessPanelPrevious[key]==='locked'&&state==='open'){panel.classList.remove('sl-unlock');void panel.offsetWidth;panel.classList.add('sl-unlock');setTimeout(()=>panel.classList.remove('sl-unlock'),1200)}
  accessPanelPrevious[key]=state;
}
function bindClientGateActions(){$('#viewGenericConfig')?.addEventListener('click',async()=>{try{const selected=resolveSelectedClient()?.internal_id,delivery=await api('/api/client-access/clients/'+selected+'/stdio-config',{ttl:0,force:true});if(selected===clientAccessSelected)showGenericDelivery(delivery)}catch(error){if(isRequestCancelled(error))return;showToast(protectionMessage(error,'请先确认是你本人'))}});$$('[data-go-protection]').forEach(button=>button.onclick=()=>{ownerReturnToAccess=button.hasAttribute('data-return-access');switchPage('protection');requestAnimationFrame(()=>$('#protectionPassphrase')?.focus());showToast(protectionStatus?.state==='locked'?'请先解锁':'请完成 Owner 确认')});$$('[data-start-pair]').forEach(button=>button.onclick=()=>$('#pairClient').click())}
function bindClientAccess(){bindLegacyPermissions();$('#restoreRecommendedPermissions')?.addEventListener('click',async event=>{const button=event.currentTarget,id=resolveSelectedClient()?.internal_id;button.disabled=true;try{await clientAccessPost(`/api/client-access/clients/${encodeURIComponent(id)}/restore-recommended`,{});await loadClientAccessControl({quiet:true});showToast('已恢复此连接的推荐普通权限；细分限制保留')}catch(error){button.disabled=false;showToast(protectionMessage(error,'推荐权限未恢复'))}});$('#enableCodexAutoArchive')?.addEventListener('click',event=>{const button=event.currentTarget;openCodexAllConfirm(button,async()=>{await apiPost('/api/codex-archive/configure',{policy:'all',owner_confirmed:true});await loadClientAccessControl({quiet:true});showToast('界渡正在后台保存以前的和新的聊天')})});$$('[data-view-saved-chats]').forEach(button=>button.onclick=()=>switchPage('archives'));$('#bindArchiveSource')?.addEventListener('click',async()=>{try{if(!$('#archiveSourceKey').value)throw new Error('请先选择来源产品');if($('#archiveSourceKey').value==='custom'&&!$('#archiveProductName').value.trim())throw new Error('请填写实际产品名称');await clientAccessPost('/api/client-access/clients/'+resolveSelectedClient().internal_id+'/archive-source',{source_key:$('#archiveSourceKey').value,product_family:$('#archiveProductName').value});await loadClientAccessControl();showToast('已登记来源；收到消息后才算MCP显式推送归档')}catch(error){if(isRequestCancelled(error))return;showToast(protectionMessage(error,'来源登记失败'))}});$('#applySessionRead')?.addEventListener('click',async()=>{const scopes=[];if($('#grantProtectedScope')?.checked)scopes.push('protected');try{await clientAccessPost('/api/client-access/clients/'+resolveSelectedClient().internal_id+'/session-read',{scopes});await loadClientAccessControl();showToast(scopes.length?'本次受保护读取授权已生效':'本次受保护读取授权已撤销')}catch(error){if(isRequestCancelled(error))return;showToast(protectionMessage(error,'授权未完成，请确认管理身份'))}});$('#clientScopeKind')?.addEventListener('change',event=>{const label=$('#clientScopeValueLabel');label.hidden=event.target.value==='all';$('#clientScopeValue').value='';});$$('[data-client-policy]').forEach(select=>select.onchange=async()=>{const selected=resolveSelectedClient();if(!selected){showToast('连接状态已变化，请重新更新');return}const previous=clientPolicyValue(selected,select.dataset.scope,select.dataset.operation,clientSelector());select.disabled=true;try{await clientAccessPost(`/api/client-access/clients/${selected.internal_id}/policy`,{scope:select.dataset.scope,operation:select.dataset.operation,decision:select.value,selector:clientSelector()});showToast(`权限已设为“${clientDecisionLabels[select.value]}”`);await loadClientAccessControl({quiet:true})}catch(error){if(isRequestCancelled(error))return;select.value=previous;showToast(protectionMessage(error,'权限保存失败'))}finally{select.disabled=false}});$$('[data-approve-request]').forEach(button=>button.onclick=async()=>{button.disabled=true;button.textContent='正在确认…';try{await clientAccessPost('/api/client-access/confirmations/approve',{approval_id:button.dataset.approveRequest});showToast('本次请求已允许，等待原请求方使用一次');await loadClientAccessControl({quiet:true})}catch(error){if(isRequestCancelled(error))return;showToast(protectionMessage(error,'确认失败'));button.disabled=false;button.textContent='允许这一次'}});$$('[data-rotate-client]').forEach(button=>button.onclick=()=>openClientAction('rotate',button.dataset.rotateClient));$$('[data-delete-client]').forEach(button=>button.onclick=()=>openClientAction('delete',button.dataset.deleteClient))}
function openClientAction(action,internalId){const client=clientAccessState.registered.find(row=>row.internal_id===internalId),repair=action==='rotate'&&client?.client_type==='codex'&&['paired_not_seen','configuration_failed'].includes(client.status),restart=client?.client_type==='codex'?'Codex 完成后需手动重启。':'AI 下次连接时生效。';clientAccessAction={action,internalId};$('#clientActionTitle').textContent=repair?'修复 Codex 连接':action==='rotate'?'准备换连接密码':'删除连接';$('#clientActionMessage').textContent=action==='rotate'?`为“${client.display_name}”生成不含秘密的预览；确认后安全重写启动配置并更新当前身份密钥，保留原身份、权限和归档来源，不会新增客户端。${restart}此步不会改动配置或身份。`:`“${client.display_name||brandedClientNames[client.client_type]||'这个 AI'}”将从连接列表移除，旧的连接密码立即失效；已保存的聊天和知识都保留，之后可以重新添加。`;if(action==='rotate'&&['custom','other','local_agent'].includes(client.client_type))$('#clientActionMessage').textContent='先看一下要改什么。确认后旧的连接密码马上失效，请把新密码填回原来的 AI 工具里；连接和权限都会保留。';if(action==='rotate'&&client.client_type==='claude'){$('#clientActionTitle').textContent='给 Claude 换一个连接密码';$('#clientActionMessage').textContent='确认后会重新生成扩展包，旧的连接密码失效；权限和聊天保存设置都会保留。请在 Claude Desktop 里装上新的扩展包。'}$('#confirmClientAction').textContent=action==='rotate'?'生成安全预览':'删除连接';$('#clientActionDialog').querySelector('.dialog-feedback')?.remove();$('#clientActionPauseCollector')?.remove();
  /* B2-r4：支持本机聊天自动保存的 AI，删除连接时默认一并暂停自动保存（已保存的聊天原文不动） */
  if(action==='delete'&&client&&clientCollectorActive(client.client_type,client))$('#clientActionMessage').insertAdjacentHTML('afterend','<label class="client-action-option" id="clientActionPauseCollector"><input type="checkbox" checked><span><b>同时暂停本机聊天自动保存（已保存的聊天原文保留）</b><small>不勾选的话，删除连接后这台电脑仍会继续保存它的新聊天，左侧会显示「仅存聊天」。</small></span></label>');
  $('#clientActionDialog').showModal()}
const pairingPolicyLabels={workspace:'本机资料',formal:'正式知识',evidence:'原始会话与附件',inbox:'收件箱',protected:'受保护知识',search:'搜索',read:'读取',context:'获取上下文',submit_candidate:'提交知识修改建议',raw_archive:'保存聊天原文',save_inbox:'明确保存消息线索',read_protected:'读取',export_protected:'导出',delete:'删除',migrate:'迁移',allow:'允许',ask:'每次询问',deny:'拒绝'};
const CLIENT_READ_CHECK_PROMPT='请检查当前客户端是否已经连接界渡：只使用实际可用的界渡工具，不读取或展示配置文件、环境变量、密钥或配对秘密。先核验连接身份，再在已允许的正式知识范围内搜索“界渡”，最多返回3条标题和来源路径；如果允许读取，打开其中1条并给出一句基于原文的摘要。工具不存在、认证失败、权限不足或没有结果时，请如实说明具体是哪一步未完成，提示我检查连接或重新打开客户端后再试，不要声称读过内容。不要改配置、增加权限、写入知识、提交整理建议或保存聊天。此次只读检查不代表自动归档已验证。';
function connectionCheckGuide(pending=false){const steps=`<ol><li>先确认并保存连接配置。</li><li>保存好后，请在 AI 工具里重新连接一次。Hermes 要先保存当前任务，完全退出再重新打开，然后开一个新对话。</li><li>重新连好后，把检查连接的那段话发给 AI，再回来看看读成功没有。</li></ol>`;if(pending)return `<section class="session-read-panel connection-check-guide"><h3>保存后怎么做</h3>${steps}<p>当前只是预览，请先点击底部确认。保存成功后才提供检查提示词；现在无需发送验证请求。</p></section>`;return `<section class="session-read-panel connection-check-guide"><h3>保存设置 → AI 重新连接 → 试读一次</h3>${steps}<p>设置保存好只是第一步。如果 AI 里看不到界渡，请检查连接有没有打开并重连一次。这段话不含连接密码，只会检查能不能读资料。</p><pre class="selectable">${esc(CLIENT_READ_CHECK_PROMPT)}</pre><button type="button" class="secondary" data-copy-connection-check>复制连接检查提示词</button></section>`}

document.addEventListener('click',event=>{const button=event.target.closest?.('[data-go-archives]');if(!button)return;const id=button.dataset.goArchives||'all';archiveListState.client=id;archiveListState.offset=0;switchPage('archives');requestAnimationFrame(()=>syncArchiveChips(id))});
document.addEventListener('click',async event=>{const button=event.target.closest?.('[data-copy-connection-check]');if(button)button.textContent=await copyText(CLIENT_READ_CHECK_PROMPT)?'已复制检查提示词':'复制未完成，请重试'});
let genericDeliveryClient='',genericDeliverySecret='',genericDeliveryCopied=false,genericDeliveryAcknowledge=true;
function showClientSetupComplete(result){
 genericDeliveryClient=result.client?.internal_id||'';genericDeliverySecret='';genericDeliveryAcknowledge=false;
 $('#genericDeliveryTitle').textContent='配置已保存，下一步验证连接';$('#genericDeliveryStep').textContent='第 3 步 / 共 3 步 · 检查连接';
 $('#genericDeliveryBody').innerHTML=(result.auto_archive==='enabled'?'<p>自动保存已开启：界渡会在后台补存以前的聊天，并继续保存新聊天，不需要你让 AI 做什么。</p>':result.auto_archive==='waiting_for_source'?'<p>这台电脑上还没找到它的聊天记录；一出现，界渡会自动开始保存。</p>':result.collection_warning?'<p role="alert">'+esc(result.collection_warning)+'</p>':'')+connectionCheckGuide();$('#genericDeliveryError').textContent='';$('#copyGenericSecret').hidden=true;
 $('#genericConfigured').textContent='返回查看验证状态';$('#genericDeliveryDialog').querySelector('.dialog-feedback')?.remove();$('#genericDeliveryDialog').showModal();
}

function applyPairingPreset(){$('#pairedProductFamily').required=$('#pairedClientType').value==='custom';$('#pairProductLabel').hidden=$('#pairedClientType').value!=='custom';const type=$('#pairedClientType').value,preset=(clientAccessState?.pairing_presets||[]).find(x=>x.id===type),fallback={codex:{display_name:'我的 Codex',suggested_claimed_id:'codex'},hermes:{display_name:'我的 Hermes',suggested_claimed_id:'hermes'},custom:{display_name:'我的 AI',suggested_claimed_id:'custom_ai'}}[type],value=preset||fallback;$('#pairedClientName').value=value.display_name;$('#pairedClientId').value=value.suggested_claimed_id;$('#pairedClientTransport').value=value.transport||'stdio';const capability=(clientAccessState?.adapter_matrix||[]).find(row=>row.adapter_id===({codex:'codex_local',hermes:'hermes_local',cursor:'cursor_local',workbuddy:'workbuddy_local',opencode:'opencode_local',zcode:'zcode_local',kimi:'kimi_local',doubao_work:'doubao_work_local'}[type]||'generic_mcp_push'));const supported=capability?.capabilities?.continuous_collection==='supported';$('#pairAcquisitionNote').textContent=supported?'自动保存聊天：以前的和新的都会存。现在：'+(capability.summary||'等待检查')+'；首次添加后会自动启用可访问历史，旧暂停设置保持不变。':'这个 AI 还不支持自动保存聊天。可以让它主动发过来，或者从原来的软件导出后在「知识」里导入。';$('#pairPresetNote').textContent=preset?.template_note||'自动填写名称和连接标识；确认前不会创建身份。';$$('[data-pair-permission]').forEach(select=>{select.disabled=false})}
$('#pairedClientType').addEventListener('change',applyPairingPreset);
function showGenericDelivery(result,secret=''){
  genericDeliveryCopied=false;const d=result.delivery;genericDeliveryClient=result.client.internal_id;genericDeliverySecret=secret;genericDeliveryAcknowledge=true;$('#genericDeliveryTitle').textContent='复制连接设置并启用';$('#genericDeliveryStep').textContent='第 3 步 / 共 3 步 · 填到 AI 工具里';$('#genericConfigured').textContent='填好了，回去看看连上没有';
  $('#genericDeliveryError').textContent='';
  const field=(label,value)=>'<div class="pairing-config-summary"><div><b>'+esc(label)+'</b><code class="selectable">'+esc(value)+'</code></div></div>';
  $('#genericDeliveryBody').innerHTML='<p><b>现在去客户端添加 MCP 服务，选择 STDIO</b> · 将下方命令、参数和环境变量逐项填入；连接密钥用底部按钮复制。保存并启用后发起一次读取，再返回界渡查看验证状态。</p>'+field('命令',d.command)+d.args.map((x,i)=>field('参数 '+(i+1),x)).join('')+'<h3>环境变量：每项分别填写</h3>'+Object.entries(d.env).map(([key,value])=>field(key,key==='KNOWLEDGE_BRIDGE_CLIENT_SECRET'?'密钥默认隐藏；点击底部“复制连接密钥”':value)).join('')+(secret?'<p>连接密码只在这一次能复制，请先填到 AI 工具里再关闭。</p>':'<p>连接密码不会再显示。如果丢了，到这个 AI 的权限页换一个新的就行。</p>')+'<p>'+esc(d.instructions)+'</p><p>无需 cwd。参数是列表中的独立一项，不要把路径按空格拆开。关闭或刷新后清除本页秘密。</p>';
  $('#genericDeliveryBody').insertAdjacentHTML('beforeend',connectionCheckGuide());
  $('#copyGenericSecret').hidden=!secret;$('#copyGenericSecret').textContent='复制连接密钥';$('#copyGenericSecret').onclick=async()=>{
    const secretToCopy=genericDeliverySecret;
    if(!secretToCopy)return;
    const copied=await copyText(secretToCopy);
    if(genericDeliverySecret!==secretToCopy)return;
    if(copied){genericDeliveryCopied=true;$('#copyGenericSecret').textContent='已复制连接密钥';return}
    const fallback=$('#genericManualCopy');
    fallback.hidden=false;
    const input=fallback.querySelector('textarea');
    input.value=secretToCopy;input.focus();input.select();
  };
  $('#genericDeliveryDialog').querySelector('.dialog-feedback')?.remove();$('#genericDeliveryDialog').showModal();
}
function canLeaveGenericDelivery(){
  return !genericDeliverySecret||genericDeliveryCopied||window.confirm('你还没复制连接密码。关掉后就看不到了，只能换一个新的。确定要关闭吗？');
}
function clearGenericDelivery(){
  genericDeliverySecret='';genericDeliveryClient='';genericDeliveryCopied=false;
  const fallback=$('#genericManualCopy');fallback.querySelector('textarea').value='';fallback.hidden=true;
  $('#genericDeliveryBody').textContent='';
}
function closeGenericDelivery(){
  if(!$('#genericConfigured').disabled&&canLeaveGenericDelivery()){clearGenericDelivery();$('#genericDeliveryDialog').close()}
}
$('#genericDeliveryDialog').addEventListener('close',()=>{if(!$('#genericDeliveryDialog').open)clearGenericDelivery()});
$('#genericDeliveryDialog').addEventListener('cancel',event=>{event.preventDefault();closeGenericDelivery()});
$('#genericDeliveryDialog form').addEventListener('submit',event=>{event.preventDefault();closeGenericDelivery()});
$('#closeGenericDelivery').onclick=closeGenericDelivery;
$('#genericConfigured').onclick=async event=>{
  if(!canLeaveGenericDelivery())return;
  const button=event.currentTarget;button.disabled=true;
  try{
    if(genericDeliveryAcknowledge)await clientAccessPost('/api/client-access/clients/'+encodeURIComponent(genericDeliveryClient)+'/configuration-ready',{});
    clearGenericDelivery();$('#genericDeliveryDialog').close();await loadClientAccessControl();showToast('请看看 AI 那边连上没有、读成功没有');
  }catch(error){if(!isRequestCancelled(error))$('#genericDeliveryError').textContent=protectionMessage(error,'未能保存，请重试')}
  finally{button.disabled=false}
};
window.addEventListener('beforeunload',event=>{if(genericDeliverySecret&&!genericDeliveryCopied){event.preventDefault();event.returnValue=''}});
window.addEventListener('pagehide',()=>{clearGenericDelivery();if($('#genericDeliveryDialog').open)$('#genericDeliveryDialog').close()});
function showClientSecret(pairing){$('#clientSecretDialog').classList.toggle('manual-pairing',!!pairing.manual_configuration);const client=pairing.client||{},config=pairing.config||{};clientPairingKind='pairing';clientPairingId=pairing.pairing_id||'';clientPairingSecret=pairing.secret||'';clientPairingPreview=config.diff||'';$('#clientSecretIntro').textContent='现在还什么都没改。点确认后，界渡才会写入设置并保存权限。';$('.pairing-secret-advanced').hidden=false;$('#clientSecretTitle').textContent=`${client.display_name||'客户端'} · 确认连接设置`;$('#clientSecretValue').textContent=clientPairingSecret;$('#clientPairingPath').textContent=config.target_path||'—';$('#clientPairingRollback').textContent=`${config.rollback||'应用失败时自动回滚'} 备份位置：${config.backup_directory||'—'}`;$('#clientPairingRestart').textContent=config.restart_required?'保存好后，请在 AI 工具里重新连接一次；界渡不会帮你关掉正在进行的任务。':'应用后，AI 下次连接时生效。';$('#clientPairingPreview').textContent=clientPairingPreview;$('#clientPairingPolicies').innerHTML=(pairing.initial_policies||[]).map(row=>`<div><span>${esc(pairingPolicyLabels[row.scope]||row.scope)} · ${esc(pairingPolicyLabels[row.operation]||row.operation)}</span><b>${esc(pairingPolicyLabels[row.decision]||row.decision)}</b></div>`).join('')+`<p>归档产品：${esc(pairing.archive_source?.product_family||'待选择')}。${pairing.archive_source?.source_key==='codex'?'确认后，界渡会在后台补存以前的聊天，并继续保存新聊天；暂停设置保持不变。':'这台电脑上的聊天由界渡在后台保存；AI 主动发过来的另外计数。'}</p><p>${esc(pairing.raw_archive_note||'')}</p>`;$('#clientPairingError').textContent='';$('#finishClientSecret').textContent='确认连接';$('#finishClientSecret').disabled=false;if(pairing.manual_configuration){$('#clientSecretValue').textContent='';$('.pairing-secret-advanced').hidden=true;$('#clientSecretIntro').textContent='看一下下面的读取范围。点底部「确认并获取连接设置」后，第 3 步会给你要填到 AI 工具里的内容。现在还什么都没改。';$('#finishClientSecret').textContent='确认并获取连接配置';$('#clientPairingPolicies').parentElement.open=true;}$('#clientPairingNextSteps').innerHTML=connectionCheckGuide(true);$('#clientSecretDialog').querySelector('.dialog-feedback')?.remove();$('#clientSecretDialog').showModal()}
function showRotationPreview(rotation){$('#clientSecretDialog').classList.toggle('manual-pairing',!!rotation.manual_configuration);const client=rotation.client||{},config=rotation.config||{};clientPairingKind='rotation';clientPairingId=rotation.rotation_id||'';clientPairingSecret='';clientPairingPreview=config.diff||'';$('#clientSecretIntro').textContent=rotation.extension_replacement?(config.diff+' 请在 Claude Desktop 安装新包并实际读取一次。'):rotation.manual_configuration?'确认后会生成新的连接密码，旧的马上失效。把新密码填到 AI 工具里，再让它读一次试试。':'这是换连接密码前的最后确认。确认后会更新 AI 工具的设置；万一失败，会自动还原成原来的样子。';$('.pairing-secret-advanced').hidden=true;$('#clientSecretTitle').textContent=`${client.display_name||'客户端'} · 换连接密码`;$('#clientSecretValue').textContent='';$('#clientPairingPath').textContent=config.target_path||'—';$('#clientPairingRollback').textContent=`${config.rollback||'写入失败时自动恢复'} 备份位置：${config.backup_directory||'—'}`;$('#clientPairingRestart').textContent=rotation.extension_replacement?'请在 Claude Desktop 安装下载的新扩展包。':rotation.restart_required?'安全写入后需要 Owner 手动重启 Codex；当前任务不会被自动关闭。':'保存后，AI 下次连接时生效。';$('#clientPairingPreview').textContent=clientPairingPreview;$('#clientPairingPolicies').innerHTML=`<p><b>轮换原因：</b>${esc(rotation.reason||'换连接密码')}</p><p><b>任务影响：</b>${esc(rotation.task_impact||'')}</p><p>只是给现有连接换密码，不会多出一个连接；换好后旧密码失效。</p>`;$('#clientPairingError').textContent='';$('#finishClientSecret').textContent=rotation.extension_replacement?'确认并下载新扩展包':'允许轮换并应用配置';$('#finishClientSecret').disabled=false;$('#clientSecretDialog').querySelector('.dialog-feedback')?.remove();$('#clientSecretDialog').showModal()}
async function cancelClientPairing(){if($('#finishClientSecret').disabled)return;const pairingId=clientPairingId,kind=clientPairingKind;clientPairingId='';clientPairingSecret='';clientPairingPreview='';clientPairingKind='pairing';$('#clientSecretValue').textContent='';$('#clientPairingPreview').textContent='';if(pairingId){const collection=kind==='rotation'?'rotations':'pairings';try{await clientAccessPost(`/api/client-access/${collection}/${encodeURIComponent(pairingId)}/cancel`,{})}catch(_){}}if($('#clientSecretDialog').open)$('#clientSecretDialog').close()}
function loadClientAccessControl({quiet=false,automatic=false}={}){
  if(!clientAccessRefreshVisible()){return Promise.resolve()}
  if(automatic&&clientAccessInteractionBlocked()){scheduleClientAccessRefresh();return Promise.resolve()}
  if(clientAccessRefreshPromise){if(!automatic){clientAccessRefreshAgain=true;++clientAccessLoadSequence}return clientAccessRefreshPromise}
  clearTimeout(clientAccessPollTimer);clientAccessPollTimer=null;
  clientAccessRefreshPromise=(async()=>{
    let latest=null,manual=!automatic;
    do{
      if(clientAccessRefreshAgain)manual=true;
      clientAccessRefreshAgain=false;
      const sequence=++clientAccessLoadSequence,navigation=pageNavigationSequence,edit=clientAccessEditEpoch,started=performance.now(),stamp=Date.now();
      const current=()=>sequence===clientAccessLoadSequence&&navigation===pageNavigationSequence&&clientAccessRefreshVisible();
      const options={ttl:0,force:true,scope:'client-access-refresh'};
      try{
        const [status,protection]=await Promise.all([api('/api/client-access/status?t='+stamp,options),manual?readProtectionSession():api('/api/protection/status?t='+stamp,options)]);
        if(!current())continue;
        let pending=[],confirmed=[],audit=[];
        if(protection.owner_session_active){const [requests,events]=await Promise.all([api('/api/client-access/confirmations?t='+stamp,options),api('/api/client-access/audit?t='+stamp,options)]);pending=requests.pending||[];confirmed=requests.confirmed||[];audit=events.events||[]}
        if(!current())continue;latest=status;
        if(clientAccessInteractionBlocked(manual)||edit!==clientAccessEditEpoch){
          // An explicit save/refresh may update evidence without replacing the editor.
          if(manual){clientAccessState={...status,pending,confirmed,audit,latency_ms:Math.round(performance.now()-started)};protectionStatus=protection;protectionCsrf=protection.csrf_token||'';protectionCsrfAt=Date.now()}
          continue;
        }
        const fingerprint=window.jieduAiState.signature([status,pending,confirmed,audit,protection.state,protection.storage_enabled,protection.access_mode,protection.owner_session_active,protection.local_session_error]);
        protectionStatus=protection;protectionCsrf=protection.csrf_token||'';protectionCsrfAt=Date.now();
        if(fingerprint!==clientAccessFingerprint||!clientAccessState){const view=captureClientAccessView();clientAccessState={...status,pending,confirmed,audit,latency_ms:Math.round(performance.now()-started)};renderClientAccess();restoreClientAccessView(view);clientAccessFingerprint=fingerprint}
        for(const kind of Object.keys(brandedClientNames)){const client=status.registered?.find(row=>row.client_type===kind&&row.status!=='revoked');if(!client||accessMcpLabel(client)==='已连接')sessionStorage.removeItem(`jiedu.connect.sent.${kind}`)}
        clientAccessRefreshNotice();$('#clientAccessControl')?.setAttribute('aria-busy','false');
      }catch(error){if(current()&&!isRequestCancelled(error)){clientAccessRefreshNotice(error);if(!clientAccessState&&typeof clientAccessFirstLoadFailed==='function')clientAccessFirstLoadFailed(error);$('#clientAccessControl')?.setAttribute('aria-busy','false')}}
    }while(clientAccessRefreshAgain&&clientAccessRefreshVisible()&&!clientAccessMutationDepth);
    return latest;
  })().finally(()=>{clientAccessRefreshPromise=null;scheduleClientAccessRefresh()});
  return clientAccessRefreshPromise;
}
$('#pairClient')?.addEventListener('click',()=>{if(!protectionStatus?.owner_session_active){switchPage('protection');showToast('正在重新核验当前 Windows 账户');return}$('#pairClientForm').reset();applyPairingPreset();$('#genericReadChoices').hidden=false;$('#pairClientError').textContent='';$('#pairClientDialog').showModal();requestAnimationFrame(()=>$('#pairedClientType').focus())});
$$('[data-close-pair]').forEach(button=>button.onclick=()=>$('#pairClientDialog').close());
const pairingIdInput=$('#pairedClientId');
function showPairingIdError(message){
  pairingIdInput.closest('details').open=true;
  $('#pairClientError').textContent=message;
  pairingIdInput.focus();pairingIdInput.select();
}
pairingIdInput.addEventListener('invalid',()=>showPairingIdError('连接标识须为 2 至 64 位，以小写字母或数字开头，仅可包含小写字母、数字、下划线和连字符，例如 my_ai。'));
$('#pairClientForm')?.addEventListener('submit',async event=>{event.preventDefault();const button=event.submitter;protectionButtonBusy(button,true,'正在生成预览…');try{const pairing=await clientAccessPost('/api/client-access/clients',{claimed_id:$('#pairedClientId').value.trim(),display_name:$('#pairedClientName').value.trim(),client_type:$('#pairedClientType').value,transport:$('#pairedClientTransport').value,product_family:$('#pairedClientType').value==='custom'?($('#pairedProductFamily').value.trim()||'自定义AI'):null,read_policies:Object.fromEntries($$('[data-pair-permission]').map(x=>[x.dataset.pairPermission,x.value]))});$('#pairClientDialog').close();showClientSecret(pairing)}catch(error){if(isRequestCancelled(error))return;const message=protectionMessage(error,'连接设置还没生成');if(/已经配对|身份格式无效|连接标识/.test(message))showPairingIdError(message);else $('#pairClientError').textContent=message}finally{protectionButtonBusy(button,false,'')}});
$('#copyClientSecret')?.addEventListener('click',()=>copyText(clientPairingSecret));$('#cancelClientPairing')?.addEventListener('click',cancelClientPairing);$('#cancelClientPairingIcon')?.addEventListener('click',cancelClientPairing);$('#clientSecretDialog')?.addEventListener('cancel',event=>{event.preventDefault();cancelClientPairing()});
$('#finishClientSecret')?.addEventListener('click',async event=>{const button=event.currentTarget;if(!clientPairingId)return;const transactionId=clientPairingId,kind=clientPairingKind,collection=kind==='rotation'?'rotations':'pairings';protectionButtonBusy(button,true,'正在应用…');$('#clientPairingError').textContent='';try{const result=await clientAccessPost(`/api/client-access/${collection}/${encodeURIComponent(transactionId)}/commit`,{});const deliverySecret=result.secret||clientPairingSecret;clientPairingId='';clientPairingSecret='';clientPairingPreview='';clientPairingKind='pairing';$('#clientSecretValue').textContent='';$('#clientPairingPreview').textContent='';$('#clientSecretDialog').close();clientAccessSelected=result.client?.internal_id||'';if(kind==='rotation'&&result.extension_ready){try{await downloadClaudeExtension(result.client.internal_id);showToast('新扩展包已下载，请在 Claude Desktop 安装后实际读取一次。')}catch(error){showToast('新扩展包已保存，请在 Claude 接入卡重新下载。')}await loadClientAccessControl({quiet:true});return}if(result.manual_configuration)showGenericDelivery(result,deliverySecret);else showClientSetupComplete(result);await loadClientAccessControl({quiet:true});showToast(result.manual_configuration?'请把这次的连接密码填到 AI 工具里':result.restart_required?(kind==='rotation'?'连接密码已更换；请你手动重启一下 Codex':'配置已保存；重启 Codex 后等待认证和读取验证'):(kind==='rotation'?'连接密码已更换':'设置已保存，等 AI 真正读一次就算连好了'))}catch(error){if(isRequestCancelled(error))return;$('#clientPairingError').textContent=protectionMessage(error,kind==='rotation'?'还不确定换没换好，刷新后检查一下扩展包和连接密码':'没连接成功，所有改动都已还原')}finally{protectionButtonBusy(button,false,'')}});
function clientSourceOf(kind){return (window.jieduAiState?.sources?.sources||[]).find(row=>(row.id||row.source_id)===kind)||null}
/* 只有这台电脑此刻确实在自动保存它的聊天，删除连接时才给「同时暂停」的选项；优先用后端的 local_collector_active，旧后台按来源状态兜底 */
function clientCollectorActive(kind,client){
  if(!kind)return false;const src=clientSourceOf(kind);
  if(typeof src?.local_collector_active==='boolean')return src.local_collector_active;
  if(typeof client?.local_collector_active==='boolean')return client.local_collector_active;
  return Boolean(src)&&window.jieduAiState?.unifiedSource?.(src)?.status==='connected';
}
function deleteClientFeedback(result,pauseAsked){
  const warn=result?.collector_warning?String(result.collector_warning).trim():'';
  const tail=result?.configuration_warning?` ${result.configuration_warning}`:'';
  if(pauseAsked===null)return (result?.configuration_warning||'连接已删除；已保存的聊天和知识都还在');
  if(result?.collector_paused)return '连接已删除，本机聊天自动保存也已暂停；已保存的聊天原文都还在。'+tail;
  if(pauseAsked)return `连接已删除，但本机聊天自动保存没能暂停${warn?'：'+warn:''}。可以在这个 AI 的「本机聊天自动保存」里手动暂停。`+tail;
  return (warn?`连接已删除。${warn}`:'连接已删除；这台电脑仍在自动保存它的新聊天（左侧显示「仅存聊天」），已保存的聊天和知识都还在。')+tail;
}
$('#confirmClientAction')?.addEventListener('click',async event=>{const button=event.currentTarget;if(!clientAccessAction)return;const {action,internalId}=clientAccessAction;protectionButtonBusy(button,true,action==='rotate'?'正在生成安全预览…':'正在处理…');const pauseBox=action==='delete'?$('#clientActionPauseCollector input'):null,pauseAsked=Boolean(pauseBox?.checked);try{const result=await clientAccessPost(`/api/client-access/clients/${internalId}/${action}`,pauseBox?{pause_collector:pauseAsked}:{});$('#clientActionDialog').close();clientAccessAction=null;if(action==='rotate')showRotationPreview(result);else{/* 先强制刷新共享状态（含 /api/local-sources/status），再重绘本页，避免提示“已暂停”后左侧仍停在「仅存聊天」 */try{await window.jieduAiState?.refresh?.({force:true})}catch(_){}await loadClientAccessControl({quiet:true});showToast(deleteClientFeedback(result,pauseBox?pauseAsked:null))}}catch(error){if(isRequestCancelled(error))return;showToast(protectionMessage(error,'操作失败'))}finally{protectionButtonBusy(button,false,'')}});
window.addEventListener('beforeunload',()=>{clientPairingId='';clientPairingSecret='';clientPairingPreview=''});

/* r46：loadAccessHub（旧服务维护诊断）已删除，设置页不再后台请求 */
let providerFormDirty=false,providerRenderedSignature='';
function revealOrganizationTool(id){const tools=$('#organizationTools'),panel=$('#'+id);if(tools)tools.open=true;if(panel){panel.open=true;panel.scrollIntoView({behavior:'instant',block:'start'})}}
function openOrganizationSettings(){revealOrganizationTool('organizeProviderSettings');$('#providerType')?.focus({preventScroll:true})}
$('#configureOrganization').onclick=openOrganizationSettings;
function renderProviderConfig(provider){
  const c=provider.config,apiMode=c.provider_type==='openai-compatible';providerFormDirty=false;providerRenderedSignature=JSON.stringify(c);
  $('#providerSummary').textContent=apiMode?'手动调用自己的模型':c.provider_type==='manual-chatgpt'?'交给外部AI整理，无需配置模型接口':'尚未选择整理方式';
  $('#providerStatus').innerHTML=`<p>这里配置界渡直接调用你提供的模型接口。交给外部 AI 定时整理时不用配置这里；保存不会开启每日任务，生成的建议仍需你核对后写入。</p><div class="provider-config-grid"><label>整理方式<select id="providerType"><option value="disabled">暂不设置</option><option value="manual-chatgpt">交给外部AI（手动导入）</option><option value="openai-compatible">连接自己的模型（手动运行）</option></select></label><label class="api-provider-field" ${apiMode?'':'hidden'}>接口地址<input id="providerBaseUrl" value="${esc(c.base_url||'')}" placeholder="兼容接口地址"></label><label class="api-provider-field" ${apiMode?'':'hidden'}>模型名称<input id="providerModel" value="${esc(c.model||'')}" placeholder="服务商提供的模型名"></label><label class="api-provider-field" ${apiMode?'':'hidden'}>密钥安全引用<input id="providerSecretRef" placeholder="${c.credential_present?'已保存，留空保留':'env:变量名 或 wincred:凭据名'}"><small>密钥请放在这台电脑的环境变量或系统凭据管理器里，不要直接填在这里。</small></label><label class="api-provider-field" ${apiMode?'':'hidden'}>超时（秒）<input id="providerTimeout" type="number" min="1" max="600" value="${c.timeout}"></label><label class="api-provider-field" ${apiMode?'':'hidden'}>最大输入字符<input id="providerMaxInput" type="number" min="100" max="1000000" value="${c.max_input}"></label><label class="api-provider-field provider-prompt" ${apiMode?'':'hidden'}>整理指令<textarea id="providerPrompt">${esc(c.extraction_prompt||provider.default_prompt)}</textarea><button id="restoreProviderPrompt" type="button" class="copy-button">恢复默认</button></label></div><div class="provider-actions"><label class="provider-enabled api-provider-field" ${apiMode?'':'hidden'}><input id="providerEnabled" type="checkbox" ${c.enabled?'checked':''}> 允许手动调用当前模型</label><button id="saveProvider" class="copy-button">保存整理方式</button><button id="testOrganizationProvider" class="copy-button" ${apiMode&&c.enabled?'':'disabled'}>测试已保存的连接</button></div><p>测试会向已保存的接口发送一条简短消息，可能产生服务商费用，不发送知识库正文。保存本身不发起模型请求。</p><p id="organizationProviderResult" role="status"></p>`;window.jieduUi?.enhanceSelects?.($('#providerStatus'));
  $('#providerType').value=['disabled','manual-chatgpt','openai-compatible'].includes(c.provider_type)?c.provider_type:'disabled';
  $('#providerType').onchange=()=>{providerFormDirty=true;$$('.api-provider-field').forEach(x=>x.hidden=$('#providerType').value!=='openai-compatible');$('#testOrganizationProvider').disabled=true};
  $('#providerStatus').querySelectorAll('input,textarea').forEach(x=>x.addEventListener('input',()=>{providerFormDirty=true;$('#testOrganizationProvider').disabled=true}));
  $('#restoreProviderPrompt').onclick=()=>{providerFormDirty=true;$('#providerPrompt').value=provider.default_prompt;$('#testOrganizationProvider').disabled=true};
  $('#saveProvider').onclick=saveProviderConfig;
  $('#testOrganizationProvider').onclick=async()=>{const button=$('#testOrganizationProvider'),result=$('#organizationProviderResult');button.disabled=true;result.textContent='正在测试已保存的模型连接…';try{const d=await apiPost('/api/ai-chat/test',{});result.textContent=d.ok?'连接成功；只验证接口可用，尚未开启界渡内置每日自动整理。':'连接未通过'}catch(e){if(isRequestCancelled(e))return;result.textContent=protectionMessage(e,'连接测试未完成')}finally{button.disabled=false}};
}
async function saveProviderConfig(){
  const update={provider_type:$('#providerType').value,base_url:$('#providerBaseUrl').value.trim(),model:$('#providerModel').value.trim(),timeout:Number($('#providerTimeout').value),max_input:Number($('#providerMaxInput').value),extraction_prompt:$('#providerPrompt').value.trim(),enabled:$('#providerType').value==='openai-compatible'&&$('#providerEnabled').checked};
  const reference=$('#providerSecretRef').value.trim();if(reference)update.api_key_secret_ref=reference;
  try{const provider=await apiPost('/api/memory/provider',{update});renderProviderConfig(provider);$('#organizationProviderResult').textContent='整理方式已保存；界渡内置每日自动整理仍未启用。';manualExtractionSignature='';await loadManualExtraction()}catch(e){if(isRequestCancelled(e))return;$('#organizationProviderResult').textContent=protectionMessage(e,'配置校验失败')}
}

async function runAutomaticExtraction(force=false){const session_ids=[...selectedExtractionSessions];if(!session_ids.length)return showToast('请先选要整理的对话');const button=$('#runAutomaticExtraction');if(button)button.disabled=true;try{const d=await apiPost('/api/memory/automatic-extraction',{session_ids,force});showToast(`AI提炼完成，新增 ${d.import.imported} 条待确认知识`);await Promise.all([loadMemoryCandidates(),loadManualExtraction()])}catch(e){if(isRequestCancelled(e))return;showToast(e.message||'AI 自动整理没成功')}finally{if(button)button.disabled=false}}
function renderWorkspaceIndexState(d){
  const x=d.workspace_index||{},host=$('#knowledgeBaseStatus'),summary=host?.querySelector('.knowledge-base-summary');if(!summary)return;
  const ready=!!(x.ready&&x.fresh),message=ready?`${Number(x.file_count)||0} 份文件 · ${Number(x.chunk_count)||0} 段`:d.index_state==='stale'?'资料有变动，搜索准备需要更新':'尚未建立';
  summary.insertAdjacentHTML('beforeend',`<div><span>本机资料检索</span><strong>${esc(message)}</strong><small>${x.vector_ready&&x.vector_fresh?`语义向量 ${Number(x.vector_count)||0} 个`:'按意思搜还没准备好；按字词搜的情况见上方'}</small></div>`);
  const task=x.task;if(task&&['queued','running'].includes(task.status)){
    const progress=document.createElement('p');progress.id='workspaceIndexProgress';progress.className='connection-gate-note';progress.setAttribute('role','status');progress.textContent=`正在建立本机资料语义索引：${Number(task.embedded_chunks)||0} / ${Number(task.total_chunks)||'总量待确定'} 段`;summary.after(progress);startWorkspaceIndexPoll(task.task_id,task.workspace_id);
  }else if(task&&['failed','source_changed','interrupted','index_busy'].includes(task.status)){
    const notice=document.createElement('p');notice.id='workspaceIndexProgress';notice.className='connection-gate-note';notice.textContent='上次「按意思搜」没准备完；按字词搜照常可用。';summary.after(notice);
  }
}let workspaceIndexPollingTask='';
function startWorkspaceIndexPoll(taskId,workspaceId){
  if(!taskId||workspaceIndexPollingTask===taskId)return;
  workspaceIndexPollingTask=taskId;
  (async()=>{try{
    for(let tries=0;tries<180&&workspaceIndexPollingTask===taskId;tries++){
      const task=await api('/api/knowledge-base/index-tasks/'+encodeURIComponent(taskId)+'?t='+Date.now(),{ttl:0,force:true,scope:'workspace-index'});
      if(workspaceId&&task.workspace_id&&task.workspace_id!==workspaceId)break;
      const host=$('#workspaceIndexProgress');
      if(host){const done=Number(task.embedded_chunks)||0,total=Number(task.total_chunks)||0;host.textContent=['queued','running'].includes(task.status)?`正在准备「按意思搜」：${done} / ${total||'—'} 段`:task.status==='rebuilt'?'「按意思搜」准备好了，正在确认最新情况。':`「按意思搜」的准备${task.status==='interrupted'?'中断了':'还没完成'}；按字词搜照常可用。`}
      if(!['queued','running'].includes(task.status)){
        const state=await api('/api/knowledge-base?t='+Date.now(),{ttl:0,force:true,scope:'workspace-index'});
        if(task.status==='rebuilt'&&state.workspace_index?.vector_ready&&state.workspace_index?.vector_fresh)showToast('搜索准备好了，按字词和按意思都能搜');
        else showToast('按字词搜可以用了；按意思搜还没准备好，去知识库状态看看');
        await loadKnowledgeBase();if(activePage==='overview')await loadOverview();break;
      }
      await new Promise(resolve=>setTimeout(resolve,2000));
    }
  }catch(error){if(!isRequestCancelled(error)){const host=$('#workspaceIndexProgress');if(host)host.textContent='暂时看不到「按意思搜」的准备进度，刷新知识库看看。'}}finally{if(workspaceIndexPollingTask===taskId)workspaceIndexPollingTask=''}})();
}
/* 同一时刻（1.2 秒内）多处要知识库状态时只发一次请求；任何保存操作后 invalidateGet 会让下一次重新拉取 */
function knowledgeBaseState(){const now=Date.now();if(knowledgeBaseStatePromise&&now-knowledgeBaseStateAt<1200)return knowledgeBaseStatePromise;knowledgeBaseStateAt=now;const request=api('/api/knowledge-base?t='+now);knowledgeBaseStatePromise=request;request.catch(()=>{if(knowledgeBaseStatePromise===request)knowledgeBaseStatePromise=null});return request}
async function loadKnowledgeBase(){try{const d=await knowledgeBaseState(),selected=new Set(d.core_files||[]),coreOptions=[...new Set([...(d.core_files||[]),...(d.available_core_files||[])])].filter(path=>!path.split('/').some(part=>part.startsWith('.'))).sort((a,b)=>Number(selected.has(b))-Number(selected.has(a))||a.localeCompare(b,'zh-CN'));$('#knowledgeBaseStatus').innerHTML=`<div class="knowledge-base-state"><span>当前知识库</span><b>${esc(d.state_label)}</b><small>这里看的是知识库有没有连好、能不能搜。</small></div><div class="knowledge-base-summary"><div><span>已选择的文件夹</span><b>${d.configured?esc(d.name):'尚未选择'}</b><code class="selectable" title="${esc(d.vault_path)}">${d.configured?esc(d.vault_path):'—'}</code></div><div><span>Markdown文件</span><strong>${d.configured?d.markdown_count:'—'}</strong></div><div><span>核心背景（可选）</span><strong>${d.core_files.length} 份</strong></div></div>${d.restart_required?'<p class="connection-gate-note">知识库位置已保存，重启一次界渡就能切换过去。</p>':''}<div class="knowledge-base-actions"><label>本地知识库路径<input id="knowledgeBasePath" value="${d.configured?esc(d.vault_path):''}" title="${d.configured?esc(d.vault_path):''}" placeholder="选一个放笔记的文件夹"></label><button id="chooseKnowledgeBase" class="copy-button">选择文件夹</button><button id="connectKnowledgeBase" class="primary">连接知识库</button>${d.restart_required?'<button id="restartForKnowledgeBase" class="execute">立即重启并加载</button>':''}${d.connected&&(!d.indexed||d.index_state==='stale'||(d.workspace_index?.ready&&!d.workspace_index?.vector_ready))?'<button id="buildKnowledgeIndex" class="execute">让资料能被搜到</button>':''}</div><details class="knowledge-base-create" ${!d.configured?'open':''}><summary>新建知识库</summary><label>新知识库的位置<input id="newKnowledgeBasePath" placeholder="例如 D:\\MyKnowledge"></label><button id="chooseNewKnowledgeBase" type="button" class="copy-button">选择空文件夹</button><button id="createKnowledgeBase" class="copy-button">新建知识库</button><small>只会新建缺少的文件夹，不会覆盖已有文件；之后可以自己调整。</small></details><details class="knowledge-core-config"><summary>核心背景 · 已选 ${d.core_files.length} 份</summary><p>你勾选的文件就是「核心背景」——AI 一开场会先读这些，了解你是谁、怎么合作。可以先不选，以后再设。</p><label class="core-file-search">查找文件<input id="coreFileSearch" type="search" placeholder="输入文件名或所在文件夹"></label><div class="core-file-options">${coreOptions.map(path=>`<label title="${esc(path)}"><input type="checkbox" value="${esc(path)}" ${selected.has(path)?'checked':''}><span>${esc(path)}</span></label>`).join('')}</div><button id="saveCoreFiles" class="copy-button">保存核心背景</button></details><details class="studio-drawer" data-k="startup"><summary>新会话启动与提示词</summary><div class="startup-instruction"><div><b>开新对话时</b><span>能自动读取的 AI 不用你操作；其他 AI 可以复制这段开场指令发给它。</span></div><button id="copyStartupInstruction" class="copy-button">复制开场指令</button></div></details><p class="hash-truth">文件校验（SHA-256）只用来发现文件有没有变化，不会阻止这台电脑上的其他程序打开文件。</p>`;renderWorkspaceIndexState(d);if(d.connected){const host=$('#knowledgeBaseStatus'),actions=host.querySelector('.knowledge-base-actions'),create=host.querySelector('.knowledge-base-create'),fold=document.createElement('details');fold.className='knowledge-workspace-switch';fold.innerHTML='<summary>切换或创建知识库</summary>';actions.before(fold);for(const id of ['restartForKnowledgeBase','buildKnowledgeIndex']){const button=document.getElementById(id);if(button)fold.before(button)}fold.append(actions,create)}const hash=$('#knowledgeBaseStatus .hash-truth');if(hash){const diag=document.createElement('details');diag.className='connection-technical';diag.innerHTML='<summary>技术详情</summary>';hash.before(diag);diag.append(hash)};$('#chooseKnowledgeBase').onclick=async()=>{const picked=await apiPost('/api/knowledge-base/select-folder',{});if(picked.selected){$('#knowledgeBasePath').value=picked.selected;$('#knowledgeBasePath').title=picked.selected}};$('#connectKnowledgeBase').onclick=async()=>{const target=$('#knowledgeBasePath').value.trim();if(!target)return $('#knowledgeBasePath').focus();if(d.connected===true){if(!await confirmWorkspaceAction('切换知识库',target,'管家正在回答时会先等它说完（最多约 10 秒），然后直接切过去，一般不用重启。两边文件夹里的资料都不会被移动或删除。'))return;return startWorkspaceSwitch(target)}if(!await confirmWorkspaceAction('连接知识库',target,'界渡会在这个文件夹里放一个小标记，并补上缺少的空文件夹；已有的笔记和附件不会被移动或覆盖。连好后需要重启一次。'))return;await apiPost('/api/knowledge-base/connect',{path:$('#knowledgeBasePath').value,core_files:[],owner_confirmed:true});showToast('知识库位置已保存，重启一次就能用');await loadKnowledgeBase()};$('#restartForKnowledgeBase')?.addEventListener('click',async()=>{if(!await confirmWorkspaceAction('重启并加载',d.restart_target_path||d.vault_path,'界渡会重启一下，页面稍后自动回来。'))return;const button=$('#restartForKnowledgeBase');button.disabled=true;button.textContent='正在重启…';try{await apiPost('/api/lifecycle/restart',{owner_confirmed:true});showToast('界渡正在重启，页面会自动恢复');const deadline=Date.now()+60000;while(Date.now()<deadline){await new Promise(resolve=>setTimeout(resolve,1000));try{const health=await api('/api/health?t='+Date.now());if(health.workspace_ready&&health.workspace_id===d.workspace_id){location.reload();return}}catch(_){}}throw new Error('还没重启完。设置已经保存，可以再点一次重启。')}catch(e){if(isRequestCancelled(e))return;showToast(e.message||'重启没成功；设置已保存，可以再试一次');button.disabled=false;button.textContent='重新尝试重启并加载'}});$('#buildKnowledgeIndex')?.addEventListener('click',async()=>{if(!confirm('界渡会把知识库里的笔记过一遍，让它们能被搜到。全程在本机完成，要开始吗？'))return;const button=$('#buildKnowledgeIndex');button.disabled=true;button.textContent='正在做搜索准备…';try{const result=await apiPost('/api/knowledge-base/build-index',{owner_confirmed:true});if(result.status==='indexing'&&result.task_id){showToast('已经可以按字词搜了；按意思搜还在后台准备');await loadKnowledgeBase();startWorkspaceIndexPoll(result.task_id,result.workspace_id);return}if(result.status!=='indexed'||!result.knowledge_base?.workspace_index?.vector_ready||!result.knowledge_base?.workspace_index?.vector_fresh){const reason={empty_corpus:'知识库里还没有可以搜索的笔记。',source_changed:'准备过程中资料有变动，刷新后再试一次。',index_busy:'搜索准备正在进行，稍后刷新看看。',degraded:'已经可以按字词搜了，按意思搜还没准备好。'}[result.status]||'搜索准备没完成，去知识库状态里看看。';showToast(reason);await loadKnowledgeBase();return}showToast('搜索准备好了，按字词和按意思都能搜');await Promise.all([loadKnowledgeBase(),loadOverview()])}catch(e){if(isRequestCancelled(e))return;showToast('搜索准备没成功，请重试')}finally{button.disabled=false}});$('#chooseNewKnowledgeBase').onclick=async()=>{const picked=await apiPost('/api/knowledge-base/select-folder',{});if(picked.selected)$('#newKnowledgeBasePath').value=picked.selected};$('#createKnowledgeBase').onclick=async()=>{const target=$('#newKnowledgeBasePath').value.trim();if(!target)return $('#newKnowledgeBasePath').focus();if(!await confirmWorkspaceAction('新建知识库',target,'只会新建缺少的文件夹和说明，不会覆盖已有文件。完成后重启一次。'))return;await apiPost('/api/knowledge-base/initialize',{path:$('#newKnowledgeBasePath').value,core_files:[],owner_confirmed:true});showToast('新知识库建好了，重启一次就能用');await loadKnowledgeBase()};$('#coreFileSearch').oninput=event=>{const query=event.target.value.trim().toLocaleLowerCase();$$('.core-file-options label').forEach(label=>label.hidden=!!query&&!label.textContent.toLocaleLowerCase().includes(query))};$('#saveCoreFiles').onclick=async()=>{const core_files=$$('.core-file-options input:checked').map(x=>x.value);await apiPost('/api/knowledge-base/core-files',{core_files});showToast('核心背景已保存');await loadKnowledgeBase()};$('#copyStartupInstruction').onclick=async()=>{const x=await api('/api/knowledge-base/startup-instruction');copyText(x.instruction)};return d}catch(e){if(isRequestCancelled(e))return;$('#knowledgeBaseStatus').innerHTML=`<div class="memory-test-empty"><span>暂时读不到知识库状态</span><p>请确认界渡正在运行，然后刷新。</p><details class="connection-technical"><summary>查看详情</summary><p>${esc(e.message)}</p></details></div>`}}
async function loadInitializationCenter(){
  const host=$('#initializationCenter');if(!host)return;
  try{
    const d=await knowledgeBaseState();let aiConnected=false;
    if(d.initialized||d.configured){try{const ai=await api('/api/local-ai/status?t='+Date.now());aiConnected=(ai.clients||[]).some(x=>x.connected)}catch(_){}}
    const steps=[['选择知识库',d.initialized||d.configured],['保存资料',d.content_markdown_count>0]];
    const emptySpace=d.initialized&&d.content_markdown_count===0;if(!d.connected||emptySpace)$('#homeOnboarding').open=true;
    host.innerHTML=`${emptySpace?'<div class="initialization-welcome"><b>欢迎使用界渡</b><span>空知识空间已经准备完成，等待你导入自己的真实资料。</span></div>':''}<div class="initialization-status"><b>${d.initialized?'已初始化':d.configured?'已连接现有知识库':'未初始化'}</b><span>${d.configured?esc(d.vault_path):'先选择保存资料的位置，或连接已有文件夹。'}</span></div><div class="workspace-start-actions"><button type="button" id="workspaceChooseExisting" class="primary" ${d.connected?'hidden':''}>${d.configured?'切换知识库':'连接已有文件夹'}</button><button type="button" id="workspaceCreateNew" class="copy-button" ${d.connected?'hidden':''}>创建新知识库</button><button type="button" id="workspaceImport" class="copy-button" ${d.connected?'':'disabled'}>导入资料</button></div><p class="workspace-optional-note">AI 连接和智能整理都可以稍后进行；未连接 AI 也能先保存原资料。</p><ol class="initialization-steps">${steps.map(([label,done],i)=>`<li class="${done?'done':''}"><i>${done?'✓':i+1}</i><span>${label}</span></li>`).join('')}</ol><details class="import-diagnostic"><summary>导入前检查（可选）</summary><p>这里只统计文件，不会导入。需要保存资料，请点击上方“导入资料”；原文件不会被移动或删除。</p><div class="diagnostic-picker"><input id="diagnosticPath" placeholder="选择待诊断资料目录"><button id="chooseDiagnosticPath" class="copy-button">选择目录</button><button id="runImportDiagnostic" class="copy-button">开始诊断</button></div><div id="importDiagnosticResult" class="import-diagnostic-result">尚未扫描</div></details>`;
    $('#workspaceChooseExisting').onclick=()=>{$('.knowledge-workspace-switch')?.setAttribute('open','');$('#knowledgeBasePath')?.focus();$('#knowledgeBaseStatus')?.scrollIntoView({behavior:'smooth',block:'start'})};$('#workspaceCreateNew').onclick=()=>{$('.knowledge-workspace-switch')?.setAttribute('open','');const details=$('.knowledge-base-create');if(details){details.open=true;details.scrollIntoView({behavior:'smooth',block:'start'});$('#newKnowledgeBasePath')?.focus()}};$('#workspaceImport').onclick=()=>{switchPage('files');setTimeout(()=>$('#openKnowledgeImport')?.click(),0)};
    $('#chooseDiagnosticPath').onclick=async()=>{const picked=await apiPost('/api/knowledge-base/select-folder',{});if(picked.selected)$('#diagnosticPath').value=picked.selected};
    $('#runImportDiagnostic').onclick=async()=>{const path=$('#diagnosticPath').value.trim();if(!path)return showToast('请先选择资料目录');const button=$('#runImportDiagnostic');button.disabled=true;try{const x=await apiPost('/api/knowledge-base/import-diagnostic',{path});$('#importDiagnosticResult').innerHTML=`<b>${x.file_count} 个文件</b><span>类型：${Object.entries(x.types).map(([k,v])=>`${esc(k)} ${v}`).join(' · ')||'暂无数据'}</span><span>重复文件组：${x.duplicate_group_count}</span><span>无法判断：${x.unknown_files.length}</span><span>AI分类：${esc(x.classification.status)} · 任何分类都需人工确认</span>`}catch(e){if(isRequestCancelled(e))return;showToast(e.message||'诊断失败')}finally{button.disabled=false}};
  }catch(e){if(isRequestCancelled(e))return;host.innerHTML='<div class="memory-test-empty"><span>初始化状态暂不可用</span></div>'}
}
function renderGovernanceProject(project){
 const changes=project.change_candidates||[],savedIntro=project.project_intro||'',migration=/^本文件保留旧链接/.test(savedIntro),intro=migration?'':savedIntro,sources=project.related_sources||[];
 return `<article class="${esc(project.kind)}"><b>${esc(project.project)}</b><p>${intro?esc(intro):'可查看与此项目关联的对话。'}</p><small>${Number(project.related_source_count||0)} 场关联对话${changes.length?' · '+changes.length+' 条项目建议可核对':''}</small><button type="button" class="copy-button" data-review-project="${esc(project.project)}" aria-expanded="false">${changes.length?'查看项目与建议':'查看关联对话'}</button><div data-project-conversations hidden><p>${sources.length<Number(project.related_source_count||0)?'最近 '+sources.length+' 场关联对话':'已保存的关联对话'}</p>${sources.map(source=>`<article><b>${esc(archiveDisplayName(source))}</b><small>${esc(formatTime(source.updated_at))}</small><button type="button" class="copy-button" data-governance-source="${esc(source.session_id)}">打开对话</button></article>`).join('')||'<p>当前没有可打开的关联对话。</p>'}${changes.map(change=>`<article><b>${esc(change.title)}</b><button type="button" class="copy-button" data-governance-candidate="${esc(change.candidate_id)}">查看整理建议</button></article>`).join('')}</div><details class="connection-technical"><summary>关联判断详情</summary><p>${esc(project.reason||'按已保存的会话内容定位项目关联。')}</p>${migration?'<p>'+esc(savedIntro)+'</p>':intro?'<p>简介摘自已保存的项目总览。</p>':''}</details></article>`;
}
function bindGovernanceProjects(){
 $$('[data-review-project]').forEach(button=>button.onclick=()=>{const panel=button.nextElementSibling;panel.hidden=!panel.hidden;button.setAttribute('aria-expanded',String(!panel.hidden))});
 $$('[data-governance-source]').forEach(button=>button.onclick=async()=>{switchPage('archives');await openRawSessionWithState(button.dataset.governanceSource,null);$('#rawSessionDetail')?.scrollIntoView({behavior:'smooth',block:'start'})});
 $$('[data-governance-candidate]').forEach(button=>button.onclick=async()=>{switchPage('memory');await openMemoryCandidate(button.dataset.governanceCandidate,null);$('#candidateReviewPanel')?.scrollIntoView({behavior:'smooth',block:'start'})});
}
async function loadKnowledgeGovernance(){
  if(!$('#knowledgeGovernance'))return;
  try{
    const d=await api('/api/knowledge-governance?t='+Date.now()),labels={chatgpt:'ChatGPT',hermes:'Hermes',codex:'Codex'},suggestions=d.project_change_suggestions||[];
    $('#knowledgeGovernance').innerHTML=`<div class="governance-controls"><div><b>原始会话来源</b><small>查看已保存的聊天；有新知识或项目变化时，可到整理中心核对建议。</small><div class="governance-source-summary">${Object.entries(labels).map(([key,label])=>`<span><b>${label}</b><small>${d.archive_counts[key]||0}场原始会话</small></span>`).join('')}</div></div><div class="owner-trust-control"><b>核对后保存</b><small>打开整理建议，核对正文、来源和保存位置，再点击确认保存。</small></div></div><details class="project-change-suggestions"><summary>项目与相关对话 · ${suggestions.length} 个项目</summary><p>按项目回看已保存的知识和相关对话。</p>${suggestions.length?suggestions.map(renderGovernanceProject).join(''):'<p>还没有可展示的项目关联对话。</p>'}</details>`;
    bindGovernanceProjects();
  }catch(e){if(isRequestCancelled(e))return;$('#knowledgeGovernance').innerHTML=`<div class="memory-test-empty"><span>治理状态读取失败</span><p>${esc(e.message)}</p></div>`}
}

function renderKnowledgeLifecycle(d){const host=$('#knowledgeBaseStatus');if(!host)return;host.querySelector('.knowledge-lifecycle')?.remove();host.querySelector('.knowledge-structure')?.remove();host.insertAdjacentHTML('beforeend',`<details class="knowledge-structure"><summary>文件夹和搜索准备 · ${d.structure.length} 个顶层项</summary><p>索引：${esc(d.index_label)}；语义索引：${esc(d.vector_label)}。</p><div>${d.structure.map(x=>`<span title="${esc(x.name)}"><b>${esc(x.name)}</b><small>${x.kind==='folder'?`${x.markdown_count} 份 Markdown`:'Markdown 文件'}</small></span>`).join('')||'<p>当前目录内没有可展示的 Markdown 结构。</p>'}</div></details>`);$('#auditKnowledgeBase').textContent='刷新知识库'}
const loadKnowledgeBaseContent=loadKnowledgeBase;
loadKnowledgeBase=async function(){const d=await loadKnowledgeBaseContent();if(d)renderKnowledgeLifecycle(d);return d};
/* Wave 2 · 待处理大文件（>50 MiB）冷仓确认卡：只展示文件名、体积、来源、会话标题等安全字段；
   没有待处理或接口不可用（旧后台 404、网络异常）时整块隐藏，不占位也不报错。 */
let largeAttachmentSeq=0;
const largeAttachmentSources={chatgpt:'ChatGPT',chatgpt_web:'ChatGPT 网页版',claude:'Claude',codex:'Codex',hermes:'Hermes',cursor:'Cursor',doubao:'豆包',doubao_work:'豆包工作版',kimi:'Kimi',antigravity:'Antigravity',opencode:'OpenCode',workbuddy:'WorkBuddy',dsh:'DSH',zcode:'ZCode'};
function formatFileSize(bytes){const n=Number(bytes);if(!Number.isFinite(n)||n<0)return '';const units=['B','KB','MB','GB','TB'];let v=n,i=0;while(v>=1024&&i<units.length-1){v/=1024;i++}return (i?v.toFixed(v>=100?0:1).replace(/\.0$/,''):String(v))+' '+units[i]}
async function renderLargeAttachmentQueue(epoch=organizeReadEpoch){
  const host=$('#largeAttachmentQueue');if(!host)return;const seq=++largeAttachmentSeq;
  let d;try{d=await api('/api/original-archives/large-attachments?status=pending&t='+Date.now(),{ttl:0,force:true,scope:'organize-shared'})}catch(e){if(isRequestCancelled(e)||seq!==largeAttachmentSeq||epoch!==organizeReadEpoch)return;host.hidden=true;host.replaceChildren();return}
  if(seq!==largeAttachmentSeq||epoch!==organizeReadEpoch)return;
  const items=(Array.isArray(d?.items)?d.items:[]).filter(x=>x?.item_id&&(x.status||'pending')==='pending'),pending=Number(d?.counts?.pending??items.length)||0;
  if(!pending||!items.length){host.hidden=true;host.replaceChildren();return}
  const limit=formatFileSize(d.default_limit_bytes||items[0].limit_bytes||52428800);
  host.innerHTML=`<header><b>${pending} 个大文件等你决定</b><small>超过 ${esc(limit)} 的附件没有直接存进来。「归入冷仓」会把原件单独收好；「仅留引用」只记下文件名，原件留在原处。</small></header><ul>${items.map(x=>{const key=String(x.source_key||'').toLowerCase(),meta=[formatFileSize(x.size_bytes),largeAttachmentSources[key]||x.source_key,x.session_title?compactText(x.session_title,40):''].filter(Boolean).map(esc).join(' · ');return `<li class="large-attachment-row" data-large-item="${esc(x.item_id)}"><div><b title="${esc(x.original_name||'')}">${esc(compactText(x.original_name||'未命名文件',60))}</b><small>${meta}</small></div><div class="large-attachment-actions"><button type="button" class="copy-button" data-large-action="confirm">归入冷仓</button><button type="button" class="copy-button" data-large-action="ignore">仅留引用</button></div></li>`}).join('')}</ul>${items.length<pending?`<p class="large-attachment-more">还有 ${pending-items.length} 个，处理完上面这些会接着显示。</p>`:''}`;
  /* 整理页会在运行时重排板块（prompt-workflow.js 把建议、高级工具挪到指引后面），这里每次显示前都贴回「高级与手动操作」上方 */
  const tools=$('#organizationTools');if(tools&&tools.parentElement===host.parentElement&&host.nextElementSibling!==tools)tools.before(host);
  host.hidden=false;
  host.querySelectorAll('[data-large-action]').forEach(button=>button.onclick=()=>resolveLargeAttachment(button));
}
async function resolveLargeAttachment(button){
  const row=button.closest('[data-large-item]');if(!row||row.dataset.busy)return;const id=row.dataset.largeItem,action=button.dataset.largeAction;
  row.dataset.busy='1';row.querySelectorAll('button').forEach(b=>b.disabled=true);button.textContent=action==='confirm'?'正在归入…':'正在处理…';
  try{await apiPost('/api/original-archives/large-attachments/'+encodeURIComponent(id)+'/'+(action==='confirm'?'confirm':'ignore'),{});showToast(action==='confirm'?'已归入冷仓':'已改为只留引用');manualExtractionSignature='';await loadOriginalArchives()}
  catch(e){if(isRequestCancelled(e))return;const reason=compactText(protectionMessage(e,''),120);
    if(e.status===409||e.status===404){showToast(reason||'这个文件的情况有变化，列表已更新');manualExtractionSignature='';await loadOriginalArchives().catch(()=>{})}
    else showToast(reason||(e.status===400?'这个文件现在没法这样处理':'没处理成功，请稍后再试'))}
  finally{if(row.isConnected){delete row.dataset.busy;row.querySelectorAll('button').forEach(b=>b.disabled=false);row.querySelector('[data-large-action="confirm"]').textContent='归入冷仓';row.querySelector('[data-large-action="ignore"]').textContent='仅留引用'}}
}
/* Wave 2 · 知识库热切换：POST /api/knowledge-base/switch → 每 400ms 轮询阶段（总上限 90 秒）；
   后台 status 只有 running / completed / failed：失败时 phase 为 IDLE、失败阶段在 failed_phase，回滚中 phase 为 ROLLBACK，回滚结果看 rolled_back。
   管家忙到超时弹出「取消当前回答并切换 / 先不切」；冷启动未加载回退到「保存位置 + 重启」；便携独立目录不支持热切换。 */
const WORKSPACE_SWITCH_PHASES=[['VALIDATE','核对新知识库'],['PREPARE','准备打开'],['DRAIN','等管家说完'],['QUIESCE','暂停后台整理'],['COMMIT','切换过去'],['RETIRE','收好旧知识库']];
const WORKSPACE_SWITCH_DONE=new Set(['completed','failed']),WORKSPACE_SWITCH_LIMIT_MS=90000;
const WORKSPACE_PORTABLE_TEXT='便携独立目录模式绑定当前程序目录，不支持运行期热切换到其他文件夹；导入资料请使用「知识」页。';
let workspaceSwitchRun=0;
function workspaceSwitchLabel(x){return typeof x==='string'?x:String(x?.name||x?.path||x?.vault_path||'')}
function workspaceSwitchText(x){if(x==null)return '';if(typeof x==='string')return x;return String(x.message||x.label||x.display_name||x.name||x.client_type||x.code||'')}
function workspaceSwitchDetail(error){try{const parsed=JSON.parse(String(error?.message||'')),detail=parsed?.detail;return detail&&typeof detail==='object'?detail:{error:parsed?.error||'',message:typeof detail==='string'?detail:parsed?.message||''}}catch{return {error:'',message:String(error?.message||'')}}}
function workspaceSwitchClients(list){const names=window.jieduAiState?.names||{},seen=new Set();for(const x of Array.isArray(list)?list:[]){const type=typeof x==='string'?x:x?.client_type,label=typeof x==='string'?(names[x]||brandedClientNames[x]||x):(x?.display_name||names[type]||brandedClientNames[type]||x?.claimed_id||type||'');if(label)seen.add(String(label))}return [...seen]}
function workspaceSwitchDialog(){
  const dialog=$('#workspaceSwitchDialog');if(!dialog.dataset.bound){dialog.dataset.bound='1';
    $('#workspaceSwitchKeep').onclick=()=>{workspaceSwitchRun++;dialog.close();showToast('好的，先不切换')};
    $('#workspaceSwitchCancelAnswer').onclick=()=>{const path=dialog.dataset.path;if(path)startWorkspaceSwitch(path,'cancel')};
    /* 等你决定时关掉弹窗 = 先不切；切换途中关掉只是收起，结果出来会提示 */
    dialog.addEventListener('close',()=>{if(dialog.dataset.state==='waiting')workspaceSwitchRun++;$('#workspaceSwitchBusy').hidden=true;$('#workspaceSwitchFooter').hidden=false});
  }return dialog;
}
function renderWorkspaceSwitch(op,{title,status,tone}={}){
  const dialog=workspaceSwitchDialog(),raw=String(op?.phase||'').toUpperCase(),failedPhase=String(op?.failed_phase||'').toUpperCase(),phase=['IDLE','ROLLBACK'].includes(raw)&&failedPhase?failedPhase:raw,index=WORKSPACE_SWITCH_PHASES.findIndex(([key])=>key===phase),state=String(op?.status||'');
  const broken=state==='failed'||raw==='ROLLBACK';
  if(title)$('#workspaceSwitchTitle').textContent=title;
  $('#workspaceSwitchPhases').innerHTML=WORKSPACE_SWITCH_PHASES.map(([key,label],i)=>{const done=state==='completed'||index>i,current=!done&&index===i;return `<li class="${done?'done':current?(broken?'failed':'current'):''}" data-phase="${key}"><i aria-hidden="true">${done?'✓':i+1}</i><span>${label}</span></li>`}).join('');
  const line=$('#workspaceSwitchStatus');line.textContent=status||'';line.dataset.tone=tone||'';
  dialog.dataset.state=state||'starting';
}
function workspaceSwitchNotes(op){
  const notes=[],warnings=(Array.isArray(op?.warnings)?op.warnings:[]).map(workspaceSwitchText).filter(Boolean),clients=workspaceSwitchClients(op?.reconnect_clients);
  if(warnings.length)notes.push(`<section class="workspace-switch-note warn"><b>需要留意</b><ul>${warnings.map(x=>`<li>${esc(x)}</li>`).join('')}</ul></section>`);
  if(clients.length)notes.push(`<section class="workspace-switch-note"><b>这些 AI 需要重新连一次</b><p>${clients.map(esc).join('、')}</p><p class="workspace-switch-hint">去「连接 AI」里点一下重新连接，它们才会读新知识库。</p></section>`);
  if(op?.requires_unlock)notes.push(op.rolled_back?'<section class="workspace-switch-note warn"><b>原知识库已重新上锁</b><p>解锁后才能继续查看原来的资料。</p><button type="button" class="copy-button" data-switch-go="protection">去解锁</button></section>':'<section class="workspace-switch-note warn"><b>新知识库有密码保护</b><p>先解锁，才能看到里面的资料。</p><button type="button" class="copy-button" data-switch-go="protection">去解锁</button></section>');
  if(op?.restart_required)notes.push('<section class="workspace-switch-note warn"><b>还需要重启一次界渡</b><p>位置已经记下了，重启后就会打开新知识库。</p><button type="button" class="copy-button" data-switch-go="restart">去重启</button></section>');
  return notes.join('');
}
function showWorkspaceSwitchResult(html){
  const box=$('#workspaceSwitchResult');box.innerHTML=html;box.hidden=!html;
  box.querySelectorAll('[data-switch-go]').forEach(button=>button.onclick=()=>{$('#workspaceSwitchDialog').close();if(button.dataset.switchGo==='protection')switchPage('protection');else{switchPage('workspace');setTimeout(()=>{const restart=$('#restartForKnowledgeBase');restart?restart.scrollIntoView({behavior:'smooth',block:'center'}):$('#knowledgeBaseStatus')?.scrollIntoView({behavior:'smooth',block:'start'})},0)}});
}
/* 切库后：先换新库的本机会话与安全令牌，再读健康态；B 库上锁时不碰需要浏览会话的接口，免得一串 403 横幅 */
function resetWorkspaceViews(){
  /* 两个都没加密码的库互切时 clearProtectedView 不会触发，这里把上一个库的列表缓存、选中状态和只读内容一起清掉 */
  window.ButlerControls?.resetWorkspace?.();window.resetButlerWorkspace?.();window.jieduAiState?.resetWorkspace?.();
  knowledgeReadSequence++;candidateOpenSequence++;candidatePreviewSequence++;candidateWriteSequence++;largeAttachmentSeq++;
  abortPageRequests('candidate-detail');
  archiveListCache.clear();archiveSeenRows.clear();archiveSourcesMemo=null;memoryDocs=null;memoryCandidates=[];memoryCandidate=null;candidateSelectionId=null;candidateDetailRefreshing=false;suggestionView.mode='list';reorganizationSelection.clear();memoryProject=null;memoryProjectsSignature='';manualExtractionSignature='';rawSessionView=null;knowledgeObjectState=null;copyRegistry.clear();
  const reviewPanel=$('#candidateReviewPanel');if(reviewPanel)reviewPanel.hidden=true;
  const pendingList=$('#pendingMemoryList');if(pendingList)pendingList.hidden=false;
  const largeQueue=$('#largeAttachmentQueue');if(largeQueue){largeQueue.hidden=true;largeQueue.replaceChildren()}
  for(const id of ['reader','fileList','results','rawSessionDetail','rawSessionList','archiveProgress','pendingMemoryDetail','memoryProjectDetail']){const node=$('#'+id);if(!node)continue;delete node.dataset.listSig;delete node.dataset.listKey;delete node.dataset.renderSig;if(id!=='archiveProgress')node.replaceChildren()}
}
async function refreshAfterWorkspaceSwitch(op){
  resetWorkspaceViews();invalidateGet();knowledgeBaseStatePromise=null;organizeReadEpoch++;
  protectionCsrf='';protectionCsrfAt=0;localSessionRetryAt=0;
  await loadProtectionStatus({quiet:true}).catch(()=>{});
  workspaceRuntime=await api('/api/health?t='+Date.now(),{ttl:0,force:true,scope:'health'}).catch(()=>workspaceRuntime);
  await Promise.resolve(window.jieduAiState?.checkHealth?.()).catch(()=>{});
  const dataPath=$('#studioDataPath');if(dataPath)delete dataPath.dataset.req;refreshSettingsCards();
  const locked=Boolean(op?.requires_unlock||(protectionStatus?.storage_enabled!==false&&!protectionStatus?.browser_session_active));
  const jobs=[loadKnowledgeBase(),loadInitializationCenter(),loadOverview({skipAi:locked})];
  if(!locked)jobs.push(Promise.resolve(window.jieduAiState?.refresh?.({force:true})),Promise.resolve(window.ButlerControls?.load?.()),Promise.resolve(window.loadButler?.()));
  await Promise.allSettled(jobs);
}
function workspaceSwitchSaveLocation(path,run,{title,status}){
  renderWorkspaceSwitch({phase:'VALIDATE',status:'running'},{title,status});
  return apiPost('/api/knowledge-base/connect',{path,core_files:[],owner_confirmed:true}).then(async()=>{if(run!==workspaceSwitchRun)return;renderWorkspaceSwitch({phase:'VALIDATE',status:'completed'},{title:'位置已保存，重启后生效',status:'知识库位置已保存，重启一次界渡就能切换过去。',tone:'ok'});workspaceSwitchClosedNotice('知识库位置已保存，重启一次就能切换过去');showWorkspaceSwitchResult('<section class="workspace-switch-note"><b>还差一步</b><p>点「去重启」，界渡会重启并打开新知识库。</p><button type="button" class="copy-button" data-switch-go="restart">去重启</button></section>');invalidateGet();knowledgeBaseStatePromise=null;await loadKnowledgeBase()})
    .catch(e=>{if(run!==workspaceSwitchRun||isRequestCancelled(e))return;renderWorkspaceSwitch({phase:'VALIDATE',status:'failed'},{title:'没能保存新位置',status:compactText(protectionMessage(e,'没能保存知识库位置，请重试'),120),tone:'danger'});workspaceSwitchClosedNotice('没能保存新的知识库位置，请重试')});
}
async function startWorkspaceSwitch(path,onBusy='wait'){
  const run=++workspaceSwitchRun,dialog=workspaceSwitchDialog();dialog.dataset.path=path;$('#workspaceSwitchBusy').hidden=true;$('#workspaceSwitchFooter').hidden=false;showWorkspaceSwitchResult('');$('#workspaceSwitchTarget').textContent=path;
  renderWorkspaceSwitch({phase:'VALIDATE',status:'running'},{title:onBusy==='cancel'?'正在停下管家并切换':'正在切换知识库',status:onBusy==='cancel'?'正在停下管家当前的回答…':'正在核对新知识库…'});if(!dialog.open)dialog.showModal();
  let start;
  try{start=await apiPost('/api/knowledge-base/switch',{path,owner_confirmed:true,on_busy:onBusy})}
  catch(e){if(run!==workspaceSwitchRun||isRequestCancelled(e))return;return workspaceSwitchRejected(e,path,run)}
  if(run!==workspaceSwitchRun)return;
  if(start?.same_workspace&&start.status==='completed')return finishWorkspaceSwitch(start,path,run);
  if(!start?.operation_id){renderWorkspaceSwitch({phase:'VALIDATE',status:'failed'},{title:'没能开始切换',status:'后台没有返回切换编号，请稍后再试。',tone:'danger'});workspaceSwitchClosedNotice('没能开始切换知识库，请稍后再试');return}
  if(start.same_workspace)renderWorkspaceSwitch(start,{status:'这就是当前在用的知识库，正在核对一遍…'});
  const deadline=Date.now()+WORKSPACE_SWITCH_LIMIT_MS;let failures=0,op=start;
  while(run===workspaceSwitchRun){
    await new Promise(resolve=>setTimeout(resolve,400));if(run!==workspaceSwitchRun)return;
    if(Date.now()>deadline){renderWorkspaceSwitch(op,{title:'切换比平时久',status:'已经等了 90 秒还没结束，切换可能还在后台进行。稍后刷新「知识库」页看看结果。',tone:'danger'});workspaceSwitchClosedNotice('切换比平时久，稍后到「知识库」页看看结果');return}
    try{const next=await api('/api/knowledge-base/switch/'+encodeURIComponent(start.operation_id)+'?t='+Date.now(),{ttl:0,force:true,scope:'workspace-switch'});if(run!==workspaceSwitchRun)return;op=next;failures=0}
    catch(e){if(run!==workspaceSwitchRun)return;const code=Number(e?.status)||0,retry=!code||[408,429,502,503,504].includes(code)||isRequestCancelled(e);
      if(retry&&++failures<25){renderWorkspaceSwitch(op,{status:'正在等界渡回应…'});continue}
      renderWorkspaceSwitch(op,{title:'暂时读不到切换进度',status:code===404?'找不到这次切换的记录，可能界渡刚重启过。稍后刷新「知识库」页看看结果。':'切换可能还在后台进行。稍后刷新「知识库」页看看结果。',tone:'danger'});workspaceSwitchClosedNotice('暂时读不到切换进度，稍后到「知识库」页看看');return}
    const status=String(op?.status||''),raw=String(op?.phase||'').toUpperCase();
    if(!WORKSPACE_SWITCH_DONE.has(status)){const label=WORKSPACE_SWITCH_PHASES.find(([key])=>key===raw)?.[1];renderWorkspaceSwitch(op,{status:raw==='ROLLBACK'?'正在退回原知识库…':label?label+'…':'正在切换…',tone:raw==='ROLLBACK'?'danger':''});continue}
    return finishWorkspaceSwitch(op,path,run);
  }
}
function workspaceSwitchClosedNotice(message){if(!$('#workspaceSwitchDialog').open)showToast(message)}
async function workspaceSwitchRejected(error,path,run){
  const detail=workspaceSwitchDetail(error),code=String(detail.error||detail.code||'').toLowerCase(),reason=workspaceSwitchText(detail.message||detail.reason||'');
  if(code==='portable_mode_unsupported'||/便携独立目录/.test(reason)){renderWorkspaceSwitch({phase:'VALIDATE',status:'failed'},{title:'这种运行方式不能切换',status:WORKSPACE_PORTABLE_TEXT,tone:'danger'});workspaceSwitchClosedNotice('便携独立目录模式不能热切换知识库');return}
  if(error.status===409&&(/cold|not_loaded|unloaded|not_ready|not_initialized|no_workspace|restart/.test(code)||/尚未加载工作区|未初始化|先完成初始化或连接|重启并加载/.test(reason)))
    return workspaceSwitchSaveLocation(path,run,{title:'改用保存位置的方式',status:'界渡还没加载知识库，先把新位置记下来…'});
  const owner=workspaceSwitchText(detail.holder?.owner||detail.holder);
  const conflict=error.status===409?(owner?`「${owner}」正在进行，等它结束再试。`:/update/.test(code)?'界渡正在更新，等更新完再切换。':'已经有一次切换或维护在进行，等它结束再试。'):'';
  const message=compactText(reason,120)||conflict||compactText(protectionMessage(error,'切换没开始，请稍后再试'),120);
  renderWorkspaceSwitch({phase:'VALIDATE',status:'failed'},{title:'现在没法切换',status:message,tone:'danger'});workspaceSwitchClosedNotice('现在没法切换：'+compactText(message,40));
}
async function finishWorkspaceSwitch(op,path,run){
  const dialog=$('#workspaceSwitchDialog'),status=String(op.status||''),code=String(op.error_code||'');
  if(status==='completed'){
    const to=workspaceSwitchLabel(op.to)||path;
    renderWorkspaceSwitch(op,{title:op.same_workspace?'已经在用这个知识库':'已切换到新知识库',status:op.same_workspace?'这就是当前在用的知识库，没有需要切换的。':'现在打开的是：'+to,tone:'ok'});
    showWorkspaceSwitchResult(workspaceSwitchNotes(op));if(!op.same_workspace)await refreshAfterWorkspaceSwitch(op);
    if(run===workspaceSwitchRun&&!dialog.open)showToast(op.same_workspace?'已经在用这个知识库':'知识库已切换');return;
  }
  if(code==='butler_busy_timeout'){
    const busy=op.busy_butler||op.detail?.busy_butler||{},waited=Math.round(Number(busy.waited_seconds)||10),count=Number(busy.active_count)||1,canCancel=busy.can_cancel!==false;
    renderWorkspaceSwitch({...op,status:'waiting'},{title:'管家还在回答',status:'',tone:''});
    $('#workspaceSwitchBusyText').textContent=`管家${count>1?`有 ${count} 个回答`:''}还没说完${busy.stage?'（'+busy.stage+'）':''}，已经等了 ${waited} 秒。切换要先停下它；不急的话，可以等它答完再切。`;
    $('#workspaceSwitchBusyMeta').textContent=[busy.state&&'状态 '+busy.state,busy.running_job_id&&'回答编号 '+busy.running_job_id,busy.session_id&&'对话编号 '+busy.session_id].filter(Boolean).join(' · ')||'没有更多信息';
    const cancel=$('#workspaceSwitchCancelAnswer');cancel.disabled=!canCancel;cancel.title=canCancel?'':'这个回答现在停不下来，稍后再试';
    $('#workspaceSwitchBusyNote').hidden=canCancel;$('#workspaceSwitchBusy').hidden=false;$('#workspaceSwitchFooter').hidden=true;
    if(!dialog.open)dialog.showModal();(canCancel?cancel:$('#workspaceSwitchKeep')).focus();return;
  }
  const reason=workspaceSwitchText(op.error)||workspaceSwitchText(op.message)||'切换没完成，原来的知识库保持不变。';
  renderWorkspaceSwitch(op,{title:op.rolled_back?'切换没完成，已退回原知识库':'切换没完成',status:compactText(reason,160),tone:'danger'});
  const plainFolder=code==='invalid_target'&&/不是已初始化/.test(reason);
  showWorkspaceSwitchResult((plainFolder?'<section class="workspace-switch-note"><b>这是一个普通文件夹</b><p>它还不是界渡知识库。可以把它初始化并保存为新的知识库位置，重启一次后切过去；已有的笔记和附件不会被移动或覆盖。</p><button type="button" class="copy-button" data-switch-init>初始化并保存为新知识库位置（需重启）</button></section>':'')+workspaceSwitchNotes({requires_unlock:op.requires_unlock,restart_required:op.restart_required,warnings:op.warnings,rolled_back:op.rolled_back})+(code?`<details class="connection-technical"><summary>技术详情</summary><p>${esc(code)}</p></details>`:''));
  $('#workspaceSwitchResult [data-switch-init]')?.addEventListener('click',async()=>{if(!await confirmWorkspaceAction('初始化并保存',path,'界渡会在这个文件夹里放一个小标记，并补上缺少的空文件夹；已有的笔记和附件不会被移动或覆盖。保存后需要重启一次才会切过去。'))return;if(run!==workspaceSwitchRun)return;showWorkspaceSwitchResult('');await workspaceSwitchSaveLocation(path,run,{title:'正在保存新位置',status:'正在初始化并保存知识库位置…'})});
  if(!dialog.open)showToast(op.rolled_back?'切换没完成，已退回原知识库':'切换没完成：'+compactText(reason,40));
  if(op.requires_unlock||op.restart_required)await refreshAfterWorkspaceSwitch(op);
}
$('#refreshKnowledgeBase').onclick=()=>loadKnowledgeBase().then(()=>showToast('知识库状态已刷新'));
$('#auditKnowledgeBase').onclick=async()=>{await apiPost('/api/knowledge-base/audit',{});showToast('知识库扫描结果已刷新');await loadKnowledgeBase()};
/* r46：旧「本机连接设置」读取 / 保存已随旧诊断栏移除 */

async function openRawSessionPage(id,node,before=null,includeAttachments=false,sequence=archiveDetailSequence){
  const key=detailCacheKey(id,before,includeAttachments),cached=archiveReadCache.get(key),host=$('#rawSessionDetail');
  if(cached&&sequence===archiveDetailSequence){renderRawSessionPage(cached,id,node,before,includeAttachments,sequence);host.insertAdjacentHTML('afterbegin','<p class="detail-refresh-note" role="status">已显示上次读取的这段对话，正在核对最新内容…</p>');host.querySelectorAll('[data-save-inbox-message]').forEach(button=>button.disabled=true)}
  const query=new URLSearchParams({limit:'12'});if(before!=null)query.set('before',String(before));if(includeAttachments)query.set('include_attachments','true');
  const x=await api('/api/session-archives/'+encodeURIComponent(id)+'?'+query.toString(),{force:true,scope:'archive-detail'});
  if(sequence!==archiveDetailSequence)return;rememberDetail(archiveReadCache,key,x);renderRawSessionPage(x,id,node,before,includeAttachments,sequence);
}
function rawMessageCanSaveClue(message){return ['user','assistant'].includes(String(message.role||'').toLowerCase())&&(message.provenance||{}).knowledge_eligible!==false}
function rawSystemTask(message,text){
  const role=String(message.role||'').toLowerCase();
  const provenance=message.provenance||{};
  if(['system','developer','tool'].includes(role))return true;
  if(message.automation_id||provenance.automation_id||
    ['legacy_heartbeat','system_notice','internal_message_channel','internal_message_recipient'].includes(provenance.display_semantics))return true;
  const start=text.trimStart();
  return /^(?:<(?:(?:system|automation|scheduled)[-_](?:prompt|task|instructions|reminder)|instructions|automation_id|heartbeat)(?=[\s>/])|(?:heartbeat|automation_id|instructions)\s*(?::|=)|\{\s*"(?:heartbeat|automation_id|instructions)"\s*:)/i.test(start);
}

function rawMessageMarkup(message,session,includeAttachments){
  const text=String(message.original_text??message.content??'');
  const role=String(message.role||'message').toLowerCase();
  const label=rawRoleLabel(message.role,session.client);
  const system=rawSystemTask(message,text);
  const attachments=(message.attachments||[]).map(file=>{
    const stored=file.archived_path||file.stored_path;
    if(['mapped','available'].includes(file.status)&&stored){
      const href=`/api/session-attachment/${encodeURIComponent(session.session_id)}/${encodeURIComponent(stored.split(/[\\/]/).pop())}`;
      return `<a class="raw-attachment-card" href="${href}" target="_blank" rel="noopener"><span><b>${esc(file.original_name)}</b><small>${esc(file.mime||'附件')}</small></span></a>`;
    }
    return `<div class="raw-attachment-card missing"><span><b>${esc(file.original_name||file.reference||'附件')}</b><small>${esc(missingReferenceLabel(file))}</small></span></div>`;
  }).join('');
  const body=`${system?`<pre class="selectable">${esc(text)}</pre>`:`<div class="md-body selectable">${renderRichMarkdown(text)}</div>`}${!system&&rawMessageCanSaveClue(message)?
    `<button type="button" class="copy-button" data-save-inbox-message="${esc(message.message_id||'')}" data-save-inbox-session="${esc(session.session_id||'')}">存为线索</button>`:''}${attachments||
    (!includeAttachments&&message.attachment_count?`<button type="button" class="copy-button load-raw-attachments">加载本页 ${esc(message.attachment_count)} 个文件/引用</button>`:'')}`;
  if(system){
    const source=role==='developer'?'开发者指令':['assistant','tool'].includes(role)?label:'';
    return `<details class="msg msg-system-task"><summary>系统任务${source?' · '+esc(source):''}</summary><div class="raw-message-body">${body}</div></details>`;
  }
  return `<section class="msg msg-${esc(role)}"><b>${esc(label)}</b>${body}</section>`;
}

function renderRawSessionPage(x,id,node,before,includeAttachments,sequence){
  if(sequence!==archiveDetailSequence)return;
  rawSessionView={id,before,includeAttachments};
  $$('[data-raw-session]').forEach(b=>b.classList.toggle('active',b.dataset.rawSession===id));
  const page=x.page||{},total=Number(page.total??x.message_count??0);
  const controls=`<div class="raw-history-controls"><span>${total?`第 ${Number(page.start||0)+1}–${page.end||0} 条 / 共 ${total} 条`:'没有消息'}</span>${page.has_earlier?'<button id="loadEarlierRaw" class="copy-button">加载更早消息</button>':''}${Number(page.end||0)<total?'<button id="loadNewerRaw" class="copy-button">查看较新消息</button><button id="loadLatestRaw" class="copy-button">回到最新</button>':''}${!includeAttachments&&x.attachment_count?'<button id="loadRawAttachments" class="copy-button">加载本页文件/引用</button>':''}</div>`;
  const projects=(x.related_projects||[]).map(esc).join('、');
  const titleNote=x.title_origin==='content_inferred'?`<p>显示标题由首条有效用户内容推定。原名为 ${esc(x.original_title||'未命名')}。</p>`:'';
  const source=archiveSourceName(x.client);
  const host=$('#rawSessionDetail');
  host.innerHTML=`<div class="candidate-head"><div class="raw-head-main"><h3>${esc(x.display_title||x.session_title||fallbackSessionName(x))}</h3><small>${esc(source)} · ${esc(formatTime(x.updated_at||x.started_at))}</small>
    <div class="archive-detail-summary">${archiveFileSummary(x)}</div></div>${sessionStepsPanel(x)}</div>${controls}
    <div class="raw-conversation">${(x.messages||[]).map(m=>rawMessageMarkup(m,x,includeAttachments)).join('')}</div>
    <details class="raw-advanced"><summary>高级详情</summary>${titleNote}${projects?`<p>推定关联项目 · ${projects}</p>`:''}
    <p>${esc(archiveCompletenessLabel(x)||'')}</p><p>会话 ID · ${esc(x.session_id||'未知')}</p></details>`;
  $('#loadEarlierRaw')?.addEventListener('click',()=>openRawSessionWithState(id,node,page.next_before,false));
  $('#loadNewerRaw')?.addEventListener('click',()=>openRawSessionWithState(id,node,Math.min(total,Number(page.end)+Number(page.limit||12)),includeAttachments));
  $('#loadLatestRaw')?.addEventListener('click',()=>openRawSessionWithState(id,node,null,includeAttachments));
  $('#loadRawAttachments')?.addEventListener('click',()=>openRawSessionWithState(id,node,before,true));
  host.querySelectorAll('.load-raw-attachments').forEach(button=>button.onclick=()=>openRawSessionWithState(id,node,before,true));
  host.querySelector('.raw-progress')?.addEventListener('toggle',event=>{if(event.currentTarget.open)loadSessionStepsPanel(event.currentTarget)});
  host.querySelectorAll('[data-save-inbox-message]').forEach(button=>button.onclick=async()=>{
    button.disabled=true;
    try{
      await clientAccessPost('/api/inbox/save-message',{session_key:button.dataset.saveInboxSession,message_id:button.dataset.saveInboxMessage});
      button.textContent='已保存线索';showToast('已保存到99_收件箱，原文与附件仍在原会话');
    }catch(error){
      if(isRequestCancelled(error))return;
      button.disabled=false;showToast(protectionMessage(error,'没保存成功，请先确认是你本人'));
    }
  });
}


function renderMemoryAwareness(data){
  const k=data.known,source=k.sources||{};$('#awarenessStatus').textContent=data.bootstrap.status;$('#awarenessStatus').className=`memory-state ${statusClass(data.bootstrap.status)}`;
  const list=(title,items,key)=>{const first=(items||[]).slice(0,5),more=(items||[]).slice(5);return `<section class="awareness-block"><h3>${title}</h3>${first.length?`<ul>${first.map(x=>`<li>${esc(x)}</li>`).join('')}</ul>`:'<p>暂无已确认内容</p>'}${more.length?`<details class="awareness-more"><summary><span class="when-closed">展开全部 · ${items.length}条</span><span class="when-open">收起</span></summary><ul>${more.map(x=>`<li>${esc(x)}</li>`).join('')}</ul></details>`:''}<details class="awareness-source"><summary>证据与来源</summary>${esc(source[key]||data.bootstrap.source)}</details></section>`};
  $('#memoryKnown').innerHTML=list('用户画像',k.user_profile,'user_profile')+list('AI协作规则',k.collaboration_rules,'collaboration_rules')+list('关键纠错',k.ai_lessons,'ai_lessons')+list('知识库原则',k.knowledge_principles,'knowledge_principles');
  $('#memoryUnknown').innerHTML=data.unknown.length?data.unknown.map(x=>`<div class="memory-gap"><b>${esc(x.type)}</b><span>${esc(x.detail)}</span></div>`).join(''):'<div class="memory-test-empty"><span>当前没有可确认的缺口</span></div>';
}
async function loadAttachmentStatus(){
  const d=await api('/api/memory/attachments?t='+Date.now());
  const metrics=[['图片引用',d.reference_count],['已映射',d.mapped_reference_count],['未映射',d.missing_reference_count],['附件文件',d.attachment_file_count]];
  $('#attachmentMetrics').innerHTML=metrics.map(x=>`<div><span>${x[0]}</span><strong>${x[1]}</strong></div>`).join('');
}
function candidateStatusText(x){
  if(x.status==='reorganized')return '已更新 · 历史建议';
  if(x.status==='pending')return '待审核';
  if(x.status==='approved_staging')return x.write_reverted_at?'已撤销写入':'历史暂存 · 待写入';
  if(x.status==='written')return '已写入';
  if(x.status==='less_often')return '以后少提';
  return '已拒绝 · 未写入';
}
function candidateRenewalLabel(c){const state=c.reorganization_state;return state?.status==='needs_attention'?'AI 接着整理时出了问题，需处理':state?.status==='running'?'已领取 · 等 AI 接着整理':'等 AI 接着整理'}
function candidateAppendNotice(c){return c.readiness?.state==='reviewable'&&Number(c.readiness?.append_pending_bytes)>0?'<p class="detail-refresh-note" role="status">这条建议已核对的原文未变。后续新增聊天将在下一轮整理，不包含在这条建议中。</p>':''}
function candidateRecoveryMessage(c){return c.readiness?.code==='source_version_changed'?'来源后来新增或变化；AI 会核对当前内容并更新建议，旧建议保留。':c.readiness?.code==='authorization_revision_expired'?'授权已变化；AI 需要按当前权限重新领取并读取。':c.readiness?.message||'状态尚未确认；旧建议保留。'}
function candidateGroups(rows){
  return {pending:rows.filter(x=>x.status==='pending'),staging:rows.filter(x=>x.status==='approved_staging'),written:rows.filter(x=>x.status==='written'),rejected:rows.filter(x=>x.status==='rejected'||x.status==='less_often')};
}
function candidateDisplayGroups(rows){
  const seen=new Set(),groups=new Map();
  for(const x of rows){if(seen.has(x.candidate_id))continue;seen.add(x.candidate_id);
    const p=x.provenance||{},c=p.continuity||{},target=String(p.target_path||'').replace(/\\/g,'/'),parts=target.split('/');
    const targetProject=parts[0]==='02_项目'&&parts.length>2&&parts[1]&&!parts.includes('..')?parts[1]:'';
    const project=targetProject||c.project||x.project||p.project||'',label=project||(parts.at(-1)||'待确定目标').replace(/\.md$/i,'');
    const groupKey=JSON.stringify(project?['project',project]:['target',target]);if(!groups.has(groupKey))groups.set(groupKey,{project,label,targets:new Set(),items:new Map()});groups.get(groupKey).targets.add(target);
    const key=c.merge_key?JSON.stringify(['merge',target,c.merge_key,x.status]):JSON.stringify(['candidate',x.candidate_id]);
    const items=groups.get(groupKey).items;if(!items.has(key))items.set(key,{key,records:[]});items.get(key).records.push(x);
  }
  return [...groups.values()].map(g=>({...g,targets:[...g.targets],items:[...g.items.values()]}));
}
function candidateRoleLabels(candidate){const labels={user_decision:'用户决定',plan:'计划',planner_restatement:'计划复述',independent_verification:'独立验证声明',execution_report:'执行报告',accepted:'验收声明（非独立验证）'};return [...new Set((candidate.provenance?.continuity?.source_roles||[]).map(x=>labels[x.kind]||x.kind).filter(Boolean))]}
function candidateBodyText(content){return String(content||'').replace(/^\uFEFF/,'').replace(/^---\s*\r?\n[\s\S]*?\r?\n(?:---|\.\.\.)[ \t]*(?:\r?\n|$)/,'')}
function candidateExcerpt(content,limit=160){
  const plain=candidateBodyText(content).split(/\r?\n/).filter(line=>!/^\s{0,3}(?:#{1,6}\s|```|~~~|[-*_=]{3,}\s*$)/.test(line)&&!/^\s*\|?\s*:?-{3,}:?\s*(?:\|\s*:?-{3,}:?\s*)+\|?\s*$/.test(line))
    .map(line=>line.replace(/^\s{0,3}(?:>\s?)+/,'').replace(/^\s*(?:[-+*]|\d+[.)])\s+(?:\[[ xX]\]\s*)?/,'')).join(' ')
    .replace(/!\[([^\]]*)\]\([^)]*\)/g,'$1').replace(/\[([^\]]+)\]\([^)]*\)/g,'$1').replace(/\[\[([^\]|]+)(?:\|([^\]]+))?\]\]/g,(_,path,label)=>label||path)
    .replace(/(\*\*|__|~~)(\S(?:.*?\S)?)\1/g,'$2').replace(/(^|\s)[*_]([^*_]+)[*_](?=\s|[，。！？,.!?]|$)/g,'$1$2').replace(/`([^`]+)`/g,'$1').replace(/\s+/g,' ').trim();
  return plain.length>limit?plain.slice(0,limit)+'…':plain;
}
function candidateIdentity(c){const group=candidateDisplayGroups([c])[0];return {key:JSON.stringify(group.project?['project',group.project]:['target',group.targets[0]]),label:group.label,project:group.project}}
function candidateReadableTitle(c){const path=String(c.provenance?.target_path||'').replace(/\\/g,'/'),file=path.split('/').pop();return file?file.replace(/\.md$/i,''):candidateBodyText(c.content).match(/^#\s+(.+)$/m)?.[1]||c.title||'尚未确定保存位置'}
function candidatePage(rows,filter='all',page=0,size=6){const items=filter==='all'?rows:rows.filter(c=>candidateIdentity(c).key===filter),pages=Math.max(1,Math.ceil(items.length/size)),current=Math.max(0,Math.min(page,pages-1));return {items:items.slice(current*size,(current+1)*size),total:items.length,page:current,pages}}
function candidateQueues(rows){const active=rows.filter(x=>['pending','approved_staging'].includes(x.status));return {pending:active.filter(x=>x.readiness?.state==='reviewable'),reorganize:active.filter(x=>x.readiness?.state==='needs_reorganization'),unknown:active.filter(x=>!['reviewable','needs_reorganization'].includes(x.readiness?.state)),history:rows.filter(x=>!['pending','approved_staging'].includes(x.status))}}
const suggestionView={tab:'pending',filter:'all',page:0,mode:'list'},reorganizationSelection=new Set();
let reorganizationSequence=0;
async function prepareReorganization(ids=[...reorganizationSelection]){
  if(!ids.length)return showToast('请先选择要重新整理的旧建议');if(ids.length>32)return showToast('一次最多选择32条，请按项目分批');
  const request=++reorganizationSequence;let dialog=$('#reorganizationDialog');if(!dialog){dialog=document.createElement('dialog');dialog.id='reorganizationDialog';dialog.className='wide-dialog';document.body.append(dialog);dialog.addEventListener('close',()=>{reorganizationSequence++})}
  dialog.innerHTML='<div class="dialog-head"><h2>准备更新指令</h2><button class="icon-button" aria-label="关闭">×</button></div><p role="status">正在核对所选建议与来源…</p>';dialog.querySelector('button').onclick=()=>dialog.close();if(!dialog.open)dialog.showModal();
  try{const d=await apiPost('/api/memory/reorganization-instructions',{candidate_ids:ids});if(request!==reorganizationSequence)return;
    dialog.innerHTML=`<div class="dialog-head"><h2>准备更新 ${Number(d.selected_count)} 条建议</h2><button class="icon-button" aria-label="关闭">×</button></div><ol class="reorganization-steps"><li>复制指令</li><li>交给已连接界渡的 AI 执行</li><li>回来刷新，核对新建议</li></ol><p>准备指令不会启动 AI 或保存知识页。</p>${d.warnings?.length?`<details><summary>所选来源的核对说明</summary><p>${d.warnings.map(esc).join('<br>')}</p></details>`:''}<details class="reorganization-content"><summary>查看指令内容</summary><textarea id="reorganizationInstruction" readonly aria-label="交给已连接AI的更新指令"></textarea></details><p id="reorganizationFeedback" role="status">指令已准备，尚未复制。</p><div class="row-actions"><button id="copyReorganizationInstruction" type="button" class="primary">复制指令</button><button id="refreshReorganizationResults" type="button">刷新结果</button></div>`;
    dialog.querySelector('.icon-button').onclick=()=>dialog.close();$('#reorganizationInstruction').value=d.instruction;$('#copyReorganizationInstruction').onclick=async()=>{if(await copyText(d.instruction))$('#reorganizationFeedback').textContent='已复制，等待你交给 AI 执行。'};$('#refreshReorganizationResults').onclick=async()=>{const button=$('#refreshReorganizationResults');button.disabled=true;try{await loadMemoryCandidates();if(request===reorganizationSequence)$('#reorganizationFeedback').textContent='结果已刷新；请关闭此窗口，核对新建议。'}catch(e){if(request===reorganizationSequence)$('#reorganizationFeedback').textContent='刷新未完成：'+protectionMessage(e,'请重试。')}finally{button.disabled=false}};
  }catch(error){if(isRequestCancelled(error))return;if(request!==reorganizationSequence)return;dialog.querySelector('[role=status]').textContent='指令未生成：'+protectionMessage(error,'请刷新建议状态后重试。')}
}
function showSuggestionDetail(){suggestionView.mode='detail';$('#pendingMemoryList').hidden=true;const panel=$('#candidateReviewPanel');panel.hidden=false;panel.open=true;$('#suggestionWorkspace')?.scrollIntoView({behavior:'instant',block:'start'});$('#backToSuggestions')?.focus({preventScroll:true})}
function backToSuggestionList(){candidateOpenSequence++;candidatePreviewSequence++;candidateWriteSequence++;candidateSelectionId=null;candidateDetailRefreshing=false;memoryCandidate=null;abortPageRequests('candidate-detail');suggestionView.mode='list';$('#candidateReviewPanel').hidden=true;$('#pendingMemoryList').hidden=false;renderCandidateLists();$('#suggestionWorkspace')?.scrollIntoView({behavior:'instant',block:'start'});$('#suggestionFilter')?.focus({preventScroll:true})}
$('#backToSuggestions')?.addEventListener('click',backToSuggestionList);
function renderCandidateLists(){
  const queues=candidateQueues(memoryCandidates),processed=queues.history,written=processed.filter(c=>c.status==='written').length,rejected=processed.filter(c=>c.status==='rejected').length,other=processed.length-written-rejected;
  $('#pendingMemoryCount').textContent=queues.pending.length;$('#pendingMemoryCount').classList.remove('is-stale');firstFrameSave('memory.pending',{pending:queues.pending.length});
  patchText($('#suggestionCountNote'),queues.pending.length?'可开始核对；保存前仍会检查版本和冲突':'当前没有已通过初步检查的建议');
  const rows=queues[suggestionView.tab]||[],identities=[...new Map(rows.map(c=>{const id=candidateIdentity(c);return [id.key,id]})).values()];
  for(const id of reorganizationSelection)if(![...queues.reorganize,...queues.unknown].some(c=>c.candidate_id===id&&c.readiness?.can_prepare_reorganization!==false))reorganizationSelection.delete(id);
  if(suggestionView.filter!=='all'&&!identities.some(x=>x.key===suggestionView.filter))suggestionView.filter='all';
  const page=candidatePage(rows,suggestionView.filter,suggestionView.page);suggestionView.page=page.page;
  const recovering=['reorganize','unknown'].includes(suggestionView.tab);
  const card=c=>{const identity=candidateIdentity(c);if(recovering)return `<article class="suggestion-card"><div class="suggestion-card-heading"><span>${identity.project?'项目':'资料'} · ${esc(identity.label)}</span><time>生成于 ${esc(formatTime(c.created_at))}</time></div><h3>${esc(candidateReadableTitle(c))}</h3><p class="suggestion-readiness">${esc(candidateRecoveryMessage(c))}</p><div class="suggestion-card-foot"><span>${esc(candidateRenewalLabel(c))}</span><button type="button" class="copy-button" data-candidate="${esc(c.candidate_id)}">查看旧建议</button></div></article>`;const excerpt=candidateExcerpt(c.content);return `<article class="suggestion-card"><div class="suggestion-card-heading"><span>${identity.project?'项目':'资料'} · ${esc(identity.label)}</span><time>生成于 ${esc(formatTime(c.created_at))}</time></div><h3>${esc(candidateReadableTitle(c))}</h3>${candidateUserEvidenceNotice(c,{compact:true})}${candidateAppendNotice(c)}<small class="suggestion-excerpt-label">建议内容节选</small><p>${esc(excerpt||'这条建议没有可展示的正文节选，可打开查看完整内容。')}</p><div class="suggestion-card-foot"><span>${c.readiness?.state==='reviewable'?'待核对，尚未保存':c.status==='pending'?'可用状态未确认':esc(candidateStatusText(c))}</span><button type="button" class="copy-button" data-candidate="${esc(c.candidate_id)}">查看这条建议</button></div></article>`};
  const claimed=queues.reorganize.filter(c=>c.reorganization_state?.status).length;
  const recoveryRunSummary=suggestionView.tab==='reorganize'?`<p class="suggestion-total-summary">${claimed} 条已领取${claimed?'，需按当前状态接续':''} · ${queues.reorganize.length-claimed} 条待后续领取。仅完成真实更新后，新的建议才会进入你的核对列表。</p>`:'';
  const recoveryIntro=suggestionView.tab==='pending'&&queues.reorganize.length?`<div class="suggestion-recovery-notice"><b>${queues.reorganize.length} 条旧建议等待 AI 更新</b><p>这些不算在你现在要确认的建议里。AI 接着整理、核对过变化后，新的建议才会交给你；不会自动存进知识库。</p><button type="button" class="copy-button" data-suggestion-tab="reorganize">查看更新状态</button></div>`:'';
  const recoveryActions=recovering?`<details class="suggestion-recovery-actions"><summary>高级备用：手动导出更新指令</summary><p>已连接的整理 AI 领取 Wiki 任务时会自动接续待更新建议。此处仅供手动交接，导出不会执行任务。</p><div><button type="button" class="copy-button" id="selectRecoveryPage">${suggestionView.filter==='all'?'选择当前页':'选择此项目 / 资料'}</button><span id="reorganizationSelectedCount">已选 ${reorganizationSelection.size} 条</span><button type="button" class="copy-button" id="clearRecoverySelection">清空选择</button><button type="button" class="primary" id="prepareReorganization" ${reorganizationSelection.size?'':'disabled'}>导出更新指令</button></div></details>`:'';
  $('#pendingMemoryList').innerHTML=`<p class="suggestion-total-summary">待你核对 ${queues.pending.length} 条 · 等 AI 更新 ${queues.reorganize.length} 条${queues.unknown.length?` · 状态待确认 ${queues.unknown.length} 条`:''}</p><div class="suggestion-toolbar"><div class="suggestion-tabs" aria-label="建议记录"><button type="button" data-suggestion-tab="pending" aria-pressed="${suggestionView.tab==='pending'}">待你核对 · ${queues.pending.length}</button><button type="button" data-suggestion-tab="reorganize" aria-pressed="${suggestionView.tab==='reorganize'}">等 AI 更新 · ${queues.reorganize.length}</button>${queues.unknown.length?`<button type="button" data-suggestion-tab="unknown" aria-pressed="${suggestionView.tab==='unknown'}">状态待确认 · ${queues.unknown.length}</button>`:''}<button type="button" data-suggestion-tab="history" aria-pressed="${suggestionView.tab==='history'}">历史记录 · <span id="processedMemoryCount">${processed.length}</span>（已写入 ${written} · 已拒绝 ${rejected}${other?` · 其他 ${other}`:''}）</button></div><label for="suggestionFilter">项目 / 资料<select id="suggestionFilter"><option value="all">全部项目与资料</option>${identities.map(id=>`<option value="${esc(id.key)}" ${id.key===suggestionView.filter?'selected':''}>${esc(id.label)}</option>`).join('')}</select></label></div>${recoveryRunSummary}${recoveryIntro}${recoveryActions}<div class="suggestion-cards">${page.items.map(card).join('')||`<div class="suggestions-empty"><b>${suggestionView.tab==='pending'?'暂无可继续核对的新建议':'这个分类下没有记录'}</b><p>${suggestionView.tab==='pending'&&queues.unknown.length?'部分建议的可用状态尚未确认，请查看“状态待确认”或刷新。':'原始资料仍可搜索；旧建议和已写入记录不会被删除。'}</p></div>`}</div><div class="suggestion-pagination">${page.total?`<span>共 ${page.total} 条 · 第 ${page.page+1} / ${page.pages} 页</span>`:''}${page.pages>1?`<button type="button" class="copy-button" data-suggestion-page="-1" ${page.page===0?'disabled':''}>上一页</button><button type="button" class="copy-button" data-suggestion-page="1" ${page.page===page.pages-1?'disabled':''}>下一页</button>`:''}</div>`;window.jieduUi?.enhanceSelects?.($('#pendingMemoryList'));
  $('#suggestionFilter').onchange=e=>{suggestionView.filter=e.target.value;suggestionView.page=0;reorganizationSelection.clear();renderCandidateLists();$('#suggestionFilter').focus()};
  $$('#pendingMemoryList [data-suggestion-tab]').forEach(b=>b.onclick=()=>{suggestionView.tab=b.dataset.suggestionTab;suggestionView.filter='all';suggestionView.page=0;reorganizationSelection.clear();renderCandidateLists()});
  $$('#pendingMemoryList [data-reorganize-id]').forEach(input=>input.onchange=()=>{if(input.checked)reorganizationSelection.add(input.dataset.reorganizeId);else reorganizationSelection.delete(input.dataset.reorganizeId);$('#reorganizationSelectedCount').textContent=`已选 ${reorganizationSelection.size} 条`;$('#prepareReorganization').disabled=!reorganizationSelection.size});
  $('#selectRecoveryPage')?.addEventListener('click',()=>{const chosen=suggestionView.filter==='all'?page.items:rows.filter(c=>candidateIdentity(c).key===suggestionView.filter);for(const c of chosen)if(c.readiness?.can_prepare_reorganization!==false)reorganizationSelection.add(c.candidate_id);renderCandidateLists()});
  $('#clearRecoverySelection')?.addEventListener('click',()=>{reorganizationSelection.clear();renderCandidateLists()});$('#prepareReorganization')?.addEventListener('click',()=>prepareReorganization());
  $$('#pendingMemoryList [data-suggestion-page]').forEach(b=>b.onclick=()=>{suggestionView.page+=Number(b.dataset.suggestionPage);renderCandidateLists();$('#suggestionWorkspace')?.scrollIntoView({behavior:'instant',block:'start'})});
  $$('#pendingMemoryList [data-candidate]').forEach(b=>b.onclick=()=>openMemoryCandidate(b.dataset.candidate,b));
  if(memoryCandidate&&memoryCandidates.some(x=>x.candidate_id===memoryCandidate.candidate_id)){
    const fresh=memoryCandidates.find(x=>x.candidate_id===memoryCandidate.candidate_id),preview=candidateVersionKey(fresh)===candidateVersionKey(memoryCandidate)?memoryCandidate._preview:null;
    memoryCandidate={...fresh,_preview:preview};renderCandidateDetail({refreshing:candidateDetailRefreshing});
  }else if(!candidateSelectionId){memoryCandidate=null;$('#pendingMemoryDetail').innerHTML='<div class="memory-test-empty"><span>选择一条建议，核对内容与原文</span></div>'}
  $$('#pendingMemoryList [data-candidate]').forEach(x=>x.classList.toggle('active',x.dataset.candidate===candidateSelectionId));
}
let continuousLoadSequence=0;
function loadContinuousTasks(){return onceOrganize('continuous',epoch=>renderContinuousTasks(epoch))}
async function renderContinuousTasks(epoch){
  const host=$('#continuousTasks');if(!host)return;
  const sequence=++continuousLoadSequence;host.textContent='正在读取任务状态…';const timer=setTimeout(()=>{if(epoch!==organizeReadEpoch||sequence!==continuousLoadSequence)return;host.innerHTML='<p role="status">读取超过15秒，仍在等待本机服务。其他已显示内容可继续查看。</p>'},15000);
  try{
    const d=await organizeRead('/api/memory/continuous',epoch),labels={pending:'等待读取',reading:'正在交付资料',awaiting_review:'等待审核',partial:'部分已写入',written:'已写入',conflict:'有冲突待核对',failed:'处理失败',stale:'来源已变化'};
    if(sequence!==continuousLoadSequence||epoch!==organizeReadEpoch)return;
    host.innerHTML=`<p class="organize-automation-note">外部 AI 整理的阅读进度见下方来源列表。需要临时整理其他资料时，可手动选择或配置模型接口。</p><details class="continuous-details"><summary>来源检查与整理运行记录</summary><p>${d.policy.enabled?(d.policy.automatic?'已启用限定自动应用策略':'已启用限定任务登记，结果等待审核'):'自动整理未启用'} · 尚未接入推理模型</p><p>内置检查时间：${d.last_checked?esc(formatTime(d.last_checked)):'尚无记录'}。</p>${d.intake_failure?`<p role="alert">${esc(d.intake_failure)}</p>`:''}<button class="copy-button" id="refreshContinuousTasks">刷新任务状态</button>${d.tasks.length?d.tasks.map(t=>`<details><summary>${esc(t.source_path)} · ${esc(labels[t.status]||t.status)}${t.source_current?'':' · 当前依据需重新核对'}</summary><p>来源交付：${Number(t.coverage.source_bytes_delivered)} / ${Number(t.coverage.total_bytes)} 字节。</p><p>最近写入核对：${t.last_verified?esc(formatTime(t.last_verified.at))+'；'+esc(t.last_verified.coverage):'尚无记录'}。只包括上面列出的资料。</p>${t.failure?`<p>${esc(t.failure)}</p>`:''}${Object.entries(t.targets).map(([path,r])=>`<p>${esc(path)} · ${esc(labels[r.status]||r.status)}${r.failure?'：'+esc(r.failure):''}${r.candidate_id?` <button class="copy-button" data-continuous-candidate="${esc(r.candidate_id)}">查看建议和改动</button>`:''}</p>`).join('')}<details><summary>技术详情</summary><p>来源版本：${esc(t.source_version)}</p><p>任务：${esc(t.task_id)}</p>${Object.values(t.targets).filter(r=>r.version).map(r=>`<p>写入版本：${esc(r.version)}</p>`).join('')}</details></details>`).join(''):'<p>暂无内置持续更新任务。</p>'}</details>`;
    $('#refreshContinuousTasks').onclick=loadContinuousTasks;
    host.querySelectorAll('[data-continuous-candidate]').forEach(b=>b.onclick=()=>{openMemoryCandidate(b.dataset.continuousCandidate,null,true);$('#candidateReviewPanel').open=true;$('#candidateReviewPanel').scrollIntoView({behavior:'smooth',block:'nearest'})});
  }catch(e){if(isRequestCancelled(e))return;if(sequence!==continuousLoadSequence||epoch!==organizeReadEpoch)return;host.innerHTML=`<p role="alert">持续更新状态暂不可读取：${esc(e.message||'请稍后重试')}</p><button id="refreshContinuousTasks" class="copy-button" type="button">重新读取</button>`;$('#refreshContinuousTasks').onclick=loadContinuousTasks}finally{clearTimeout(timer)}
}
function loadMemoryCandidates(options={}){return onceOrganize('candidates',async epoch=>{
  /* B2-r4：首屏不再是光秃秃的「— 条待核对」——有上次的数量就先显示它（标记正在核对），列表先放贴合建议卡片的骨架 */
  const list=$('#pendingMemoryList'),count=$('#pendingMemoryCount');
  if(list&&!list.children.length){list.innerHTML=skeletonList(3,{label:'正在读取整理建议…',variant:'is-cards'});const snap=firstFrameRead('memory.pending');if(count&&!count.textContent.trim()&&snap&&Number.isFinite(Number(snap.pending))){count.textContent=String(snap.pending);count.classList.add('is-stale');patchText($('#suggestionCountNote'),'上次看到的数量，正在核对最新…')}}
  let rows;try{rows=await organizeRead('/api/memory/candidates',epoch);if(!Array.isArray(rows))throw Object.assign(Error('整理建议的返回格式不对'),{status:502})}catch(error){if(list?.querySelector('[data-skeleton]')&&error?.name!=='AbortError')list.innerHTML='<div class="empty compact" role="status"><span>整理建议暂时读不到</span><p>已经保存的知识不受影响，稍后点页面上方的「重试」再看。</p></div>';
    /* B2-r4：首次读取失败时数量位不再一直呼吸：没有快照就写明确占位，有快照就保留旧数并说明 */
    if(error?.name!=='AbortError'&&count){if(!count.textContent.trim()){count.textContent='–';count.classList.add('is-failed');patchText($('#suggestionCountNote'),'数量暂时读不到，稍后重试')}else if(count.classList.contains('is-stale'))patchText($('#suggestionCountNote'),'这是上次看到的数量，最新数量暂时读不到')}
    throw error}
  if(epoch!==organizeReadEpoch)return;
  const changed=JSON.stringify(rows.map(x=>[x.candidate_id,x.status,x.updated_at,x.readiness]))!==JSON.stringify(memoryCandidates.map(x=>[x.candidate_id,x.status,x.updated_at,x.readiness]));
  $('#pendingMemoryCount')?.classList.remove('is-failed');patchText($('#pendingMemoryCount'),String(candidateQueues(rows).pending.length));
  if(!options.poll||changed&&!hasDirtyForm('#pendingMemoryDetail')){memoryCandidates=rows;renderCandidateLists()}
})}
function pollMemoryHub(){return onceOrganize('poll',async epoch=>{
  const acceptance=organizeRead('/api/live-acceptance',epoch).then(data=>{if(epoch!==organizeReadEpoch)return;const notice=$('#attachmentAcceptanceNotice');if(notice){const pending=data.attachment.status!=='通过';notice.hidden=!pending;notice.textContent=pending?'附件保存：还没实际测过':'附件保存：已测过'}});
  await Promise.all([loadMemoryCandidates({poll:true}),loadManualExtraction({poll:true}),acceptance]);
})}
function loadOriginalArchives(){return onceOrganize('originals',epoch=>Promise.all([renderOriginalArchives(epoch),renderLargeAttachmentQueue(epoch)]))}
async function renderOriginalArchives(epoch){

  const host=$('#originalArchiveManager');if(!host)return;
  try{
    const d=await organizeRead('/api/original-archives',epoch);if(epoch!==organizeReadEpoch)return;const labels={chatgpt:'ChatGPT',hermes:'Hermes',codex:'Codex'};
    const rows=d.records.map(x=>`<article class="original-archive-row" title="${esc(x.relative_path)}"><div><b>${esc(compactText(x.title||x.relative_path,50))}</b><small>${esc(labels[x.source]||x.source)} · ${esc(formatTime(x.updated_at))} · ${x.message_count} 条</small></div><span class="archive-source-file">${esc(compactText(x.relative_path,50))}</span><span class="memory-state ${x.status==='待提炼'?'ready':x.status==='未处理'?'draft':''}">${esc(x.status)}</span><div class="archive-row-actions">${x.status!=='待提炼'?`<button type="button" class="copy-button" data-archive-state="待提炼" data-archive-session="${esc(x.session_id)}">加入待整理</button>`:''}${x.status==='未处理'?`<button type="button" class="copy-button" data-archive-state="已归档" data-archive-session="${esc(x.session_id)}">仅保存</button>`:''}${['待提炼','已提炼'].includes(x.status)?`<button type="button" class="copy-button" data-archive-state="已归档" data-archive-session="${esc(x.session_id)}">归档</button>`:''}</div></article>`).join('');
    host.innerHTML=`<div class="original-archive-toolbar"><span>支持 ChatGPT/、Hermes/、Codex/ 来源目录，也兼容 ChatGPT_xxx.md 等文件名。</span><button type="button" id="refreshOriginalArchives" class="copy-button">刷新扫描</button></div><details class="original-archive-panel" ${d.records.length?'open':''}><summary><span><b>原始档案列表</b><small>仅展示90_原始档案的只读扫描登记</small></span><strong>${d.count}</strong></summary><div class="original-archive-list">${rows||'<div class="pending-empty">还没有你手动放进来的聊天文件；自动保存的聊天在「聊天记录」里。</div>'}</div><p class="archive-scan-meta">最近扫描：${esc(formatTime(d.last_scan_at))} · 原文件不会被改动、覆盖或删除。</p></details>`;
    $('#refreshOriginalArchives').onclick=async()=>{const button=$('#refreshOriginalArchives');button.disabled=true;button.textContent='正在扫描…';try{const result=await apiPost('/api/original-archives/refresh',{});manualExtractionSignature='';await Promise.all([loadOriginalArchives(),loadManualExtraction()]);showToast(`扫描完成 · 识别 ${result.count} 场原始会话`)}catch(e){if(isRequestCancelled(e))return;showToast(e.message||'原始档案扫描失败')}finally{button.disabled=false}};
    $$('[data-archive-session]').forEach(button=>button.onclick=async()=>{button.disabled=true;try{await apiPost('/api/original-archives/'+encodeURIComponent(button.dataset.archiveSession)+'/state',{status:button.dataset.archiveState});manualExtractionSignature='';await Promise.all([loadOriginalArchives(),loadManualExtraction()]);showToast(button.dataset.archiveState==='待提炼'?'已加入待整理':button.dataset.archiveState==='已归档'?'已标记归档':'母档保持仅保存')}catch(e){if(isRequestCancelled(e))return;showToast(e.message||'原始档案状态更新失败')}finally{button.disabled=false}});
  }catch(e){if(isRequestCancelled(e))return;if(epoch!==organizeReadEpoch||e.name==='AbortError')return;host.innerHTML=`<div class="memory-test-empty"><span>原始档案扫描失败</span><p>${esc(e.message)}</p></div>`}
}
const manualChatGPTInstruction='请按照提炼包内的界渡记忆协议处理这批记忆，并返回 KB_MEMORY_CANDIDATES_V1 JSON 文件。你只能提出待确认知识，不要直接替我修改正式知识。';
function loadManualExtraction(options={}){return onceOrganize('manual',epoch=>renderManualExtraction(options,epoch))}
async function renderManualExtraction(options,epoch){
  const [d,p]=await Promise.all([organizeRead('/api/memory/manual-extraction',epoch),organizeRead('/api/memory/provider',epoch)]);if(epoch!==organizeReadEpoch)return;
  patchText($('#organizeAutomationState'),p.config.provider_type==='openai-compatible'&&p.config.enabled&&!p.error?'已配置':'未配置');
  $('#extractionModeSummary').textContent=`${d.pending_session_count} 场待处理 · ${d.reviewed_session_count||0} 场已处理记录 · ${d.deferred_session_count} 场用户暂缓`;
  if(!providerFormDirty&&providerRenderedSignature!==JSON.stringify(p.config)&&!hasDirtyForm('#providerStatus'))renderProviderConfig(p);
  if(document.activeElement?.id==='manualJsonPaste'||options.poll&&$('#manualJsonPaste')?.value.trim())return;
  const signature=JSON.stringify([p.config,d.current_node_status,d.pending_sessions,d.deferred_sessions,d.reviewed_sessions,d.excluded_sessions,d.review_sync,d.packages]);if(options.poll&&signature===manualExtractionSignature)return;
  const hosts=[$('#manualExtraction'),$('#externalManualWorkbench')],opened=new Set(hosts.flatMap(h=>[...h.querySelectorAll('details[open]')].map(x=>x.querySelector('summary')?.textContent)));
  const pendingIds=new Set(d.pending_sessions.map(s=>s.session_id));selectedExtractionSessions=new Set([...selectedExtractionSessions].filter(id=>pendingIds.has(id)));
  const chosen=d.pending_sessions.filter(s=>selectedExtractionSessions.has(s.session_id)),automatic=p.config.provider_type==='openai-compatible',latest=d.latest_package;
  const card=(s,group='pending')=>{const selectable=group==='pending',held=group==='deferred';return `<article class="extraction-session-card ${selectedExtractionSessions.has(s.session_id)?'selected':''}"><${selectable?'label':'div class="reviewed-source-heading"'}>${selectable?`<input type="checkbox" data-extraction-session="${esc(s.session_id)}" ${selectedExtractionSessions.has(s.session_id)?'checked':''}>`:''}<span><strong>${esc(compactText(s.session_title||s.session_id,64))}</strong><small>${esc(s.client_id||'未知的 AI')} · ${s.message_count} 条消息</small></span><span class="session-card-state">${s.snapshot_label?esc(s.snapshot_label)+' · ':''}${esc(held?'用户暂缓':s.review_label||'还没有完成记录')}</span></${selectable?'label':'div'}><div class="session-card-actions"><details><summary>阅读记录与原文摘要</summary><p>${esc(s.review_label||'还没有完成记录')}${s.reviewed_at?' · '+esc(formatTime(s.reviewed_at)):''}</p>${s.review_exception?`<p>待核对：${esc(s.review_exception)}</p>`:''}<p>${esc(s.preview||'暂无正文预览')}</p></details>${s.snapshot_kind==='historical'?`<button type="button" class="copy-button" data-history-source="${esc(s.session_id)}">查看历史原文</button>`:''}${selectable||held?`<button type="button" class="copy-button" data-${held?'restore':'defer'}-session="${esc(s.session_id)}">${held?'恢复手动选择':'暂缓这份资料'}</button>`:''}</div></article>`};
  const reviewed=d.reviewed_sessions||[],excluded=d.excluded_sessions||[],sync=d.review_sync||{};
  const counts={no_change:reviewed.filter(s=>s.review_state==='no_change').length,organized:reviewed.filter(s=>s.review_state==='organized').length};
  $('#manualExtraction').innerHTML=`<p class="review-sync-status">${sync.state==='available'?`外部整理阅读记录 · ${esc(sync.reviewer||'已登记')}${sync.updated_at?' · 更新于 '+esc(formatTime(sync.updated_at)):''}`:'还没收到 AI 读资料的完成记录'}</p><div class="extraction-session-list"><div class="extraction-list-title"><b>未处理或需要续读</b><span>${d.pending_session_count} 场</span></div>${d.pending_sessions.map(x=>card(x)).join('')||'<p>当前没有待续读来源。</p>'}</div><details class="deferred-extraction-pool"><summary>已处理记录 · ${reviewed.length} 场（无新建议 ${counts.no_change} · 建议已保存 ${counts.organized}）</summary><div class="deferred-session-list">${reviewed.map(x=>card(x,'reviewed')).join('')||'<p>暂无可核验的完整阅读记录。</p>'}</div></details><details class="deferred-extraction-pool"><summary>用户主动暂缓 · ${d.deferred_session_count} 场</summary><div class="deferred-session-list">${d.deferred_sessions.map(x=>card(x,'deferred')).join('')||'<p>尚未主动暂缓资料。</p>'}</div></details>${excluded.length?`<details class="deferred-extraction-pool"><summary>本轮无需整理 · ${excluded.length} 场</summary><div class="deferred-session-list">${excluded.map(x=>card(x,'excluded')).join('')}</div></details>`:''}<div id="extractionSelection" class="extraction-selection"><b>${chosen.length?`已选 ${chosen.length} 场 · ${chosen.reduce((n,x)=>n+x.message_count,0)} 条消息`:'可手动选择资料，交给 AI 生成整理建议'}</b><span>建议核对后保存到知识页。</span></div><div class="manual-actions">${automatic?`<button id="runAutomaticExtraction" class="execute" ${chosen.length&&p.config.enabled?'':'disabled'}>用已配置模型生成建议</button>`:''}<button id="openExternalAITools" class="copy-button">交给外部AI整理</button><button id="manualConfigureProvider" class="copy-button">设置整理方式</button></div>${automatic?'<p>手动运行会发送所选正文到你配置的模型接口，可能产生服务商费用。</p>':''}`;
  const history=d.packages.map(x=>`<button class="manual-history-row" data-package="${esc(x.package_id)}"><span><b>${esc(x.session_title||'历史整理')}</b><small>${esc(formatTime(x.created_at))} · ${x.message_count} 条消息</small></span><span>候选 ${x.candidate_count||0} · ${esc(x.status)}</span></button>`).join('');
  $('#externalManualWorkbench').innerHTML=`<p>先在「资料读到哪了 · 手动挑选」里勾选资料，再下载整理资料包交给 AI。导入它返回的结果后，会变成等你确认的建议。</p><div class="manual-actions"><button id="selectManualSources" class="copy-button">选择资料</button><button id="generateManualPackage" class="execute" ${chosen.length?'':'disabled'}>生成并下载整理资料包</button><button id="importManualResult" class="copy-button">导入外部AI返回结果</button>${latest?'<button id="viewManualPackage" class="copy-button">查看最近的整理资料包</button><button id="copyManualInstruction" class="copy-button">复制交给AI的指令</button>':''}</div>${latest&&!latest.result_imported?'<p class="manual-next">最近的整理资料包还在等 AI 返回结果；拿到结果文件后在这里导入。</p>':''}<div id="manualDropzone" class="manual-dropzone" tabindex="0">把 AI 返回的结果文件拖到这里，或点击选择<button id="chooseManualResult" class="copy-button">选择JSON文件</button><details><summary>粘贴JSON文本</summary><textarea id="manualJsonPaste" aria-label="AI 返回的结果（JSON）" placeholder="KB_MEMORY_CANDIDATES_V1 JSON"></textarea><button id="importManualPaste" class="copy-button">校验并导入</button></details></div><details class="manual-history"><summary>整理资料包和导入记录 · ${d.packages.length}</summary>${history||'<p>还没有整理记录。</p>'}</details>`;
  $$('[data-extraction-session]').forEach(x=>x.onclick=()=>{x.checked?selectedExtractionSessions.add(x.dataset.extractionSession):selectedExtractionSessions.delete(x.dataset.extractionSession);manualExtractionSignature='';loadManualExtraction()});
  $$('[data-history-source]').forEach(button=>button.onclick=async()=>{switchPage('archives');await openRawSessionWithState(button.dataset.historySource,null)});
  $('#openExternalAITools').onclick=()=>revealOrganizationTool('externalAITools');
  $('#selectManualSources').onclick=()=>revealOrganizationTool('manualSourcesPanel');
  $('#manualConfigureProvider').onclick=openOrganizationSettings;
  $('#generateManualPackage').onclick=()=>generateManualPackage(false);$('#importManualResult').onclick=()=>$('#manualResultFile').click();$('#chooseManualResult').onclick=()=>$('#manualResultFile').click();$('#runAutomaticExtraction')?.addEventListener('click',()=>runAutomaticExtraction(false));
  if(latest){$('#viewManualPackage').onclick=()=>showManualPackage(latest.package_id);$('#copyManualInstruction').onclick=()=>copyText(manualChatGPTInstruction)}
  const drop=$('#manualDropzone');['dragenter','dragover'].forEach(name=>drop.addEventListener(name,e=>{e.preventDefault();drop.classList.add('active')}));['dragleave','drop'].forEach(name=>drop.addEventListener(name,e=>{e.preventDefault();drop.classList.remove('active')}));drop.addEventListener('drop',e=>importManualFile(e.dataTransfer.files?.[0]));$('#importManualPaste').onclick=()=>importManualPayload($('#manualJsonPaste').value);
  $$('.manual-history-row').forEach(b=>b.onclick=()=>showManualPackage(b.dataset.package));hosts.forEach(h=>humanizeTerms(h));hosts.forEach(h=>h.querySelectorAll('details').forEach(x=>{if(opened.has(x.querySelector('summary')?.textContent))x.open=true}));manualExtractionSignature=signature;
}
async function generateManualPackage(force){try{const session_ids=[...selectedExtractionSessions];if(!session_ids.length)throw Error('请先选要整理的对话');const d=await apiPost('/api/memory/manual-extraction/packages',{force,session_ids});const link=document.createElement('a');link.href=`/api/memory/manual-extraction/packages/${encodeURIComponent(d.package_id)}/download`;link.download='';document.body.append(link);link.click();link.remove();showToast('整理资料包已生成，正在下载');await loadManualExtraction()}catch(e){if(isRequestCancelled(e))return;showToast(e.message||'整理资料包没生成成功')}}
async function changeExtractionSessionState(sessionId,state){
  try{
    await apiPost('/api/memory/manual-extraction/sessions/'+encodeURIComponent(sessionId)+'/state',{state});
    if(state==='deferred')selectedExtractionSessions.delete(sessionId);
    manualExtractionSignature='';
    await loadManualExtraction();
    showToast(state==='deferred'?'已设为暂不整理 · 原始档案保持不变':'已放回可选来源');
  }catch(e){if(isRequestCancelled(e))return;showToast(e.message||'对话的整理状态没更新成功')}
}
document.addEventListener('click',e=>{const defer=e.target.closest?.('[data-defer-session]'),restore=e.target.closest?.('[data-restore-session]');if(defer){e.preventDefault();changeExtractionSessionState(defer.dataset.deferSession,'deferred')}else if(restore){e.preventDefault();changeExtractionSessionState(restore.dataset.restoreSession,'pending')}});
async function showManualPackage(id){try{const d=await api('/api/memory/manual-extraction/packages/'+encodeURIComponent(id));let dialog=$('#manualPackageDialog');if(!dialog){dialog=document.createElement('dialog');dialog.id='manualPackageDialog';dialog.className='wide-dialog';document.body.append(dialog)}dialog.innerHTML=`<div class="dialog-head"><div><small>${esc(d.package_id)}</small><h2>整理资料包内容</h2></div><button class="icon-button" aria-label="关闭">×</button></div><pre class="candidate-diff manual-package-content">${esc(d.content)}</pre>`;dialog.querySelector('button').onclick=()=>dialog.close();dialog.showModal()}catch(e){if(isRequestCancelled(e))return;showToast(e.message)}}
async function importManualPayload(text){try{const payload=typeof text==='string'?JSON.parse(text):text,d=await apiPost('/api/memory/manual-extraction/import',{payload});await Promise.all([loadMemoryCandidates(),loadManualExtraction()]);showToast(`已导入 ${d.imported} 条整理建议`);const button=document.createElement('button');button.className='copy-button enter-review';button.textContent='进入审核';button.onclick=()=>{backToSuggestionList();suggestionView.tab='pending';suggestionView.filter='all';suggestionView.page=0;renderCandidateLists();$('#pendingMemoryList [data-candidate]')?.click()};$('#manualExtraction .manual-next')?.remove();$('#externalManualWorkbench .manual-actions').append(button)}catch(err){showToast(err.message||'AI 返回的结果格式不对，没能导入')}}
async function importManualFile(file){if(!file)return;await importManualPayload(await file.text())}
$('#manualResultFile').onchange=async e=>{try{await importManualFile(e.target.files?.[0])}finally{e.target.value=''}};
let candidateSelectionId=null,candidateDetailRefreshing=false;
async function openMemoryCandidate(id,node,openPanel=true){
  const request=++candidateOpenSequence;candidatePreviewSequence++;candidateWriteSequence++;
  candidateSelectionId=id;candidateDetailRefreshing=true;memoryCandidate=null;abortPageRequests('candidate-detail');
  const host=$('#pendingMemoryDetail'),panel=$('#candidateReviewPanel');
  $$('#pendingMemoryList [data-candidate]').forEach(x=>x.classList.toggle('active',x.dataset.candidate===id));
  if(panel&&openPanel){panel.open=true;showSuggestionDetail()}
  const title=memoryCandidates.find(x=>x.candidate_id===id)?.title||node?.querySelector('b')?.textContent||'所选建议';
  if(host){host.setAttribute('aria-busy','true');const cached=memoryCandidates.find(x=>x.candidate_id===id);if(cached&&typeof cached.content==='string'){memoryCandidate={...cached,_preview:null};renderCandidateDetail({refreshing:true})}else host.innerHTML=loadingState('正在读取：'+title)}
  try{
    const candidate=await api('/api/memory/candidates/'+encodeURIComponent(id),{ttl:0,force:true,scope:'candidate-detail'});
    if(request!==candidateOpenSequence||candidateSelectionId!==id)return;
    candidateDetailRefreshing=false;memoryCandidate=candidate;renderCandidateDetail();
  }catch(error){if(isRequestCancelled(error))return;
    if(request!==candidateOpenSequence||candidateSelectionId!==id)return;
    candidateDetailRefreshing=false;memoryCandidate=null;if(host){host.innerHTML=errorState('所选建议读取失败',error);host.querySelector('[data-async-retry]')?.addEventListener('click',()=>openMemoryCandidate(id,node,openPanel))}
  }finally{if(request===candidateOpenSequence)host?.setAttribute('aria-busy','false')}
}
/* r41：加载统一为原位呼吸灰条，文字只给读屏 */
/* B2-r4：全站统一的「贴合版面」骨架与按知识库隔离的轻首帧快照。
   skeletonList：n 行列表占位（标题条 + 说明条，宽度错落、原位呼吸），只用于「还在读取」；后端真的返回 0 条时由各页面显示友好空态。
   firstFrame：每个页面只存一小份「上一次看到的样子」（数量、列表的必要字段），按 workspace_id 分开存，7 天过期；
   切换知识库或数据不属于当前知识库时一律不用。受保护的资料不写进快照。 */
function skeletonList(n=5,{label='正在读取…',variant=''}={}){return `<div class="jd-skel-list ${variant}" role="status" aria-label="${esc(label)}" data-skeleton>`+Array.from({length:n},(_,i)=>`<div class="jd-skel-item" style="--i:${i}"><i></i><i></i></div>`).join('')+'</div>'}
const FIRST_FRAME_PREFIX='jiedu.firstFrame.v1.',FIRST_FRAME_MAX_AGE=7*24*3600*1000;
function firstFrameWorkspace(){return workspaceRuntime?.workspace_id||window.jieduAiState?.status?.workspace_id||knowledgeObjectState?.workspace_id||''}
function firstFrameSave(name,data){try{const ws=firstFrameWorkspace();if(!ws)return;localStorage.setItem(FIRST_FRAME_PREFIX+name,JSON.stringify({ws,at:Date.now(),data}))}catch(e){}}
function firstFrameRead(name){try{const c=JSON.parse(localStorage.getItem(FIRST_FRAME_PREFIX+name)||'null'),ws=firstFrameWorkspace();if(!c||Date.now()-Number(c.at||0)>FIRST_FRAME_MAX_AGE)return null;if(!ws||!c.ws||c.ws!==ws)return null;return c.data??null}catch(e){return null}}
function loadingState(text='正在读取…'){return `<div class="async-state loading jd-skel" role="status" aria-label="${esc(text)}"><i></i><i></i><i></i><i></i></div>`}
function errorState(title,error,retryLabel='重新读取'){return `<div class="async-state error" role="alert"><b>${esc(title)}</b><p>${esc(protectionMessage(error,'请稍后重试'))}</p><button type="button" class="copy-button" data-async-retry>${retryLabel}</button></div>`}
const pageFeedbackRuns=new Map();
/* r47：页面级读取反馈只在出错时才出现——读取中不再预先插入隐藏的提示节点，也没有延时器；
   失败（或整理页读取超过 15 秒）时才在页面顶部原位插入一条提示，读取完成后自动移除。 */
function clearPageFeedback(pageName){const run=pageFeedbackRuns.get(pageName);if(!run)return;run.cancelled=true;clearTimeout(run.timeout);run.state?.remove();run.page.setAttribute('aria-busy','false');pageFeedbackRuns.delete(pageName)}
async function withPageFeedback(pageName,text,loader){
  const page=$(`#${pageName}`);if(!page)return loader();clearPageFeedback(pageName);
  const run={page,state:null,cancelled:false};pageFeedbackRuns.set(pageName,run);
  const current=()=>!run.cancelled&&pageFeedbackRuns.get(pageName)===run&&activePage===pageName;
  const dropState=()=>{run.state?.remove();run.state=null};
  const failure=error=>{if(!current())return;if(!run.state){run.state=document.createElement('div');run.state.className='page-async-state failed';page.prepend(run.state)}run.state.innerHTML=errorState(error?.partial?(error.pending?'部分内容仍在读取':'部分内容读取失败'):`${pages[pageName]?.[1]||'页面'}暂时无法读取`,error);run.state.querySelector('[data-async-retry]')?.addEventListener('click',()=>withPageFeedback(pageName,text,loader));page.setAttribute('aria-busy','false')};
  page.setAttribute('aria-busy','true');
  run.timeout=pageName==='memory'?setTimeout(()=>failure(Object.assign(Error('读取超过15秒。已显示内容可继续查看；读取完成后此提示会自动消失。'),{partial:true,pending:true})),15000):null;
  try{await loader();if(current()){page.dataset.loaded='true';dropState()}}catch(error){if(isRequestCancelled(error)){if(current())dropState();return}failure(error)}finally{clearTimeout(run.timeout);if(pageFeedbackRuns.get(pageName)===run){page.setAttribute('aria-busy','false');if(!run.state)pageFeedbackRuns.delete(pageName)}}
}
function isIdentityError(error){return [401,403].includes(Number(error?.status))&&/Owner|主人|身份|会话/.test(String(error?.message||''))}
function candidateVersionKey(c){return c?`${c.candidate_id}|${c.updated_at||c.created_at||''}|${c.content||''}|${c.status||''}`:''}
function candidateResponseIsCurrent(request,currentRequest,current,candidateId,version){return request===currentRequest&&current?.candidate_id===candidateId&&candidateVersionKey(current)===version}
function renderCandidateDetail({refreshing=false}={}){
  const c=memoryCandidate;if(!c)return;
  if(c.status==='pending')renderPendingCandidate(refreshing);else if(c.status==='approved_staging'){renderStagingCandidate();if(!refreshing)loadCandidateWriterPreview()}else if(c.status==='written')renderWrittenCandidate();else renderRejectedCandidate();
  if(c.status!=='pending'){
    const head=$('#pendingMemoryDetail .candidate-head');if(head)head.outerHTML=candidateReadingHeader(c);
    const body=$('#pendingMemoryDetail .candidate-body');if(body){body.classList.add('candidate-markdown','suggestion-full-content');body.innerHTML=renderSafeMarkdown(candidateBodyText(c.content));body.setAttribute('tabindex','0');body.setAttribute('aria-label','建议完整正文')}
    const summary=$('#pendingMemoryDetail .candidate-summary');if(summary){const details=document.createElement('details');details.className='candidate-technical';details.innerHTML='<summary>处理详情</summary>';summary.before(details);details.append(summary)}
  }
  if(c.status==='approved_staging'&&c.write_reverted_at)$('#pendingMemoryDetail').insertAdjacentHTML('afterbegin','<p class="detail-refresh-note" role="status">已撤销本次写入，目标已恢复到写入前状态。再次写入前需重新核对实际改动。</p>');
  if(refreshing){$('#pendingMemoryDetail').insertAdjacentHTML('afterbegin','<p class="detail-refresh-note" role="status">已显示这条建议，正在核对最新版本；核对完成后可操作。</p>');$('#pendingMemoryDetail').querySelectorAll('.candidate-actions button, #refreshCandidateDiff').forEach(button=>button.disabled=true)}
  if(c.status==='reorganized')$('#pendingMemoryDetail').insertAdjacentHTML('afterbegin',`<p class="detail-refresh-note" role="status">${c.reorganization?.outcome==='unchanged_verified'?'目标已包含当前结果，读取与字节一致性已核验。':'已产生关联的新待审核建议；这条旧建议作为历史保留。'} 正式写入仍需用户确认。</p>`);
  const roles=candidateRoleLabels(c);if(roles.length)$('#pendingMemoryDetail .candidate-technical')?.insertAdjacentHTML('beforeend',`<p class="candidate-source-roles"><b>来源标注：${roles.map(esc).join('、')}</b><span>这是整理时给原文标的角色，仅供参考。</span></p>`);
}
function candidateReadingHeader(c){const id=candidateIdentity(c),status=c.status==='approved_staging'&&c.write_reverted_at?'已撤销写入':['pending','approved_staging'].includes(c.status)?(c.readiness?.state==='needs_reorganization'?candidateRenewalLabel(c):c.readiness?.state==='reviewable'?'待核对':'状态未确认'):candidateStatusText(c);return `<div class="candidate-head"><div><span class="suggestion-identity">${id.project?'项目':'资料'} · ${esc(id.label)}</span><h3>${esc(candidateReadableTitle(c))}</h3></div><span class="memory-state">${esc(status)}</span></div><dl class="candidate-reading-meta"><dt>${c.status==='written'?'已保存到':'拟保存到'}</dt><dd>${esc(c.provenance?.target_path||'尚未确定保存位置')}</dd><dt>建议生成于</dt><dd>${esc(formatTime(c.created_at))}</dd></dl>${candidateUserEvidenceNotice(c)}`}
function candidateLacksUserEvidence(c){const p=c?.provenance||{};return p.has_user_evidence===false&&!!p.user_evidence_warning}
function candidateUserEvidenceNotice(c,{compact=false}={}){if(!candidateLacksUserEvidence(c))return '';const badge='<span class="candidate-evidence-badge"><i aria-hidden="true"></i>仅 AI 提议 · 待核对你的原话</span>';return compact?`<div class="candidate-evidence-flag is-compact">${badge}</div>`:`<div class="candidate-evidence-flag" role="note">${badge}<p>这条建议来自聊天，但没找到你本人说过的原话作依据，可能只是 AI 的推测。保存前点「查看来源」核对一下；拿不准的内容可以先放进「待确认」。</p></div>`}
function candidateTechnicalDetails(c){return `<details class="candidate-technical"><summary>来源与整理记录</summary><p>整理时记录的标题：${esc(c.title)}</p>${candidateLacksUserEvidence(c)?`<p>原话核对标记：<code>${esc(c.provenance.user_evidence_warning)}</code></p>`:''}<pre class="candidate-evidence">${esc(JSON.stringify({candidate_id:c.candidate_id,type:c.type,provider:c.provider,submission:c.submission,provenance:c.provenance,evidence:c.evidence},null,2))}</pre></details>`}
function renderPendingCandidate(refreshing=false){
  const c=memoryCandidate;if(!c)return;
  if(c.readiness?.state==='needs_reorganization'){
    $('#pendingMemoryDetail').innerHTML=`${candidateReadingHeader(c)}<p class="detail-refresh-note" role="status">${esc(candidateRecoveryMessage(c))} 这条旧建议留在记录中；AI 接着整理后，新建议才交给你核对。</p><div class="candidate-actions candidate-reading-actions"><button id="candidateSource" class="copy-button">查看来源</button></div><h4>旧建议正文</h4><div class="candidate-body candidate-markdown suggestion-full-content" tabindex="0" aria-label="旧建议完整正文">${renderSafeMarkdown(candidateBodyText(c.content))}</div><details class="candidate-other-actions"><summary>旧建议管理（高级）</summary><p>原档案和历史记录会保留。</p><div class="candidate-actions"><button id="candidateReject" class="secondary">拒绝旧建议</button><button id="candidateLess" class="secondary">以后少提此类</button>${c.readiness.can_prepare_reorganization?'<button id="candidateReorganize" type="button" class="copy-button">导出手动更新指令</button>':''}</div></details>${candidateTechnicalDetails(c)}`;
    $('#candidateSource').addEventListener('click',showCandidateSource);
    $('#candidateReject').addEventListener('click',()=>reviewCandidate('reject'));
    $('#candidateLess').addEventListener('click',()=>reviewCandidate('less_often'));
    $('#candidateReorganize')?.addEventListener('click',()=>prepareReorganization([c.candidate_id]));
    return;
  }
  $('#pendingMemoryDetail').innerHTML=`${candidateReadingHeader(c)}${candidateAppendNotice(c)}<p class="candidate-reading-promise">查看不会保存；确认保存才修改知识页。保存前会核对原文和目标文件，成功后保留备份。</p><p id="candidateSaveState" class="candidate-save-state" role="status">正在核对这条建议是否仍可保存…</p><div class="candidate-actions candidate-reading-actions"><button id="candidateSource" class="copy-button">查看来源</button><button id="candidateConfirmWrite" class="primary" disabled>确认保存到知识页</button></div><h4>建议正文</h4><div class="candidate-body candidate-markdown suggestion-full-content" tabindex="0" aria-label="建议完整正文">${renderSafeMarkdown(candidateBodyText(c.content))}</div><details class="candidate-diff-panel"><summary>保存前核对实际改动</summary><pre id="candidateDiff" class="candidate-diff">正在核对目标文件与来源版本…</pre><button id="refreshCandidateDiff" class="copy-button" type="button">重新核对</button></details><details class="candidate-other-actions"><summary>修改或处理这条建议</summary><p>不想保留可拒绝，原始资料不会删除。需要重新整理时，请到工具中选择当前资料，再发起整理。</p><textarea id="candidateEdit" class="candidate-edit" hidden>${esc(c.content)}</textarea><div class="candidate-actions"><button id="candidateEditToggle" class="copy-button">修改建议</button><button id="candidateSaveEdit" class="copy-button" hidden>保存修改并更新差异</button><button id="candidateRetract" class="copy-button">打开整理工具</button><button id="candidateReject" class="secondary">拒绝</button><button id="candidateLess" class="secondary">以后少提此类</button></div></details>${candidateTechnicalDetails(c)}`;
  humanizeTerms($('#pendingMemoryDetail'));
  $('#candidateSource').addEventListener('click',showCandidateSource);
  $('#candidateEditToggle').addEventListener('click',()=>{const edit=$('#candidateEdit'),save=$('#candidateSaveEdit');edit.hidden=false;save.hidden=false;edit.focus()});
  if(c.readiness?.state==='needs_reorganization'&&c.readiness.can_prepare_reorganization){$('#candidateSource').insertAdjacentHTML('afterend','<details><summary>高级备用：手动交接</summary><button id="candidateReorganize" type="button" class="copy-button">导出这条建议的更新指令</button></details>');$('#candidateReorganize').onclick=()=>prepareReorganization([c.candidate_id])}
  $('#candidateEdit').addEventListener('input',()=>{memoryCandidate={...memoryCandidate,_preview:null};candidatePreviewSequence++;$('#candidateConfirmWrite').disabled=true;$('#candidateDiff').textContent='内容已修改。请先保存修改并查看更新后的实际差异。'});
  $('#candidateSaveEdit').addEventListener('click',saveCandidateEditAndPreview);
  $('#candidateRetract').addEventListener('click',()=>{revealOrganizationTool('manualSourcesPanel');showToast('已打开工具，请选择当前资料再发起整理；旧建议保留')});$('#candidateReject').addEventListener('click',()=>reviewCandidate('reject'));$('#candidateLess').addEventListener('click',()=>reviewCandidate('less_often'));$('#candidateConfirmWrite').addEventListener('click',confirmCandidateWrite);$('#refreshCandidateDiff').addEventListener('click',loadCandidateWriterPreview);if(!refreshing)loadCandidateWriterPreview();
}
function protectionCancelMarkup(data){const count=Number(data.protected_object_count||0);return `<section class="protection-cancel"><h4>关闭密码保护</h4><p>${count?`关闭前会用当前密码核验，并把 ${count} 份受保护资料逐份恢复为普通文件、校验完整性；旧密文保留为恢复副本。若有同名冲突，将停止，不覆盖现有资料。`:'输入当前密码后返回普通模式；以后可以再次设置。'}</p><form id="disableProtectionForm" class="protection-form"><label>当前密码<input id="disableCurrentPassphrase" type="password" autocomplete="current-password" required></label><p id="disableProtectionError" role="alert"></p><button class="secondary" type="submit">关闭密码保护</button></form></section>`}
function renderStagingCandidate(){
  const c=memoryCandidate;if(!c)return;const evidence=JSON.stringify(c.evidence,null,2);
  const target=c.provenance?.target_path||'待确认';
  const sourceSession=c.provenance?.source_session_ids?.join('、')||c.evidence?.map(x=>x.source_path||x.session_id).filter(Boolean).join('、')||'来源会话见证据';
  $('#pendingMemoryDetail').innerHTML=`<div class="candidate-head"><div><h3>已接受 · 待看改动</h3><div class="candidate-meta">${esc(c.title)}</div></div><span class="memory-state">已接受 · 待写入</span></div><p class="candidate-body">${esc(c.content)}</p><dl class="candidate-summary"><dt>目标正式文件</dt><dd>${esc(target)}</dd><dt>来源会话</dt><dd>${esc(sourceSession)}</dd><dt>修改动作</dt><dd>${esc(({create:'创建知识页',update:'更新整页',supersede:'取代旧版',append:'追加内容'})[c.provenance?.proposed_action]||'待核对')}</dd><dt>核对状态</dt><dd>${esc(({none:'未声明冲突，仍需核对',possible:'可能冲突',confirmed:'已发现冲突'})[c.provenance?.conflict_status]||'未记录')} ${esc((c.provenance?.uncertainties||[]).join('；'))}</dd></dl><details><summary>证据与开发信息</summary><div class="candidate-evidence">${esc(evidence)}</div><small>${esc(c.candidate_id)} · ${esc(c.provider)}</small></details><pre id="candidateDiff" class="candidate-diff" hidden></pre><div class="candidate-action-help"><span><b>改动对比</b>：显示正式文件写入前后的真实差异，此时尚未写入。</span><span><b>最终确认</b>：只有点击“最终确认写入”后，正式写入机制才会执行并自动备份。</span></div><div class="candidate-actions"><button id="candidateSource" class="copy-button">查看来源</button><button id="refreshCandidateDiff" class="copy-button">刷新改动对比</button><button id="candidateConfirmWrite" class="primary" disabled>最终确认写入知识库</button></div>`;
  humanizeTerms($('#pendingMemoryDetail'));
  $('#candidateSource').addEventListener('click',showCandidateSource);
  $('#refreshCandidateDiff').addEventListener('click',loadCandidateWriterPreview);
  $('#candidateConfirmWrite').addEventListener('click',confirmCandidateWrite);
}
async function loadCandidateWriterPreview(){
  const c=memoryCandidate;if(!c||!['pending','approved_staging'].includes(c.status))return;
  const box=$('#candidateDiff');if(!box)return;
  const candidateId=c.candidate_id,version=candidateVersionKey(c),request=++candidatePreviewSequence;
  box.textContent='正在核对目标文件与来源，生成实际改动…';box.hidden=false;memoryCandidate={...memoryCandidate,_preview:null};
  const state=$('#candidateSaveState');if(state)state.textContent='正在核对这条建议是否仍可保存…';
  const button=$('#candidateConfirmWrite');if(button)button.disabled=true;
  if(c.readiness?.state==='needs_reorganization'){box.textContent=c.readiness.message;if(state)state.textContent='这条旧建议不能直接保存。'+c.readiness.message+(c.readiness.can_prepare_reorganization?' 等待下次整理领取后更新；来源或权限问题仍需处理。':'');return}
  try{
    const preview=await apiPost('/api/memory/candidates/'+encodeURIComponent(candidateId)+'/writer-preview',{});
    if(!candidateResponseIsCurrent(request,candidatePreviewSequence,memoryCandidate,candidateId,version)||$('#candidateDiff')!==box)return;
    memoryCandidate={...memoryCandidate,_preview:preview};
    box.textContent=preview.diff||'（目标文件当前内容与拟写入内容无差异）';
    if(state)state.textContent='核对完成。请阅读建议和实际改动，再决定是否保存。';
    if(button)button.disabled=false;
  }catch(e){if(isRequestCancelled(e))return;if(candidateResponseIsCurrent(request,candidatePreviewSequence,memoryCandidate,candidateId,version)&&$('#candidateDiff')===box){const message=protectionMessage(e,'暂时无法完成核对');box.textContent='未能生成实际改动：'+message;if(state)state.textContent=/过期|版本|授权|来源.*变化/.test(message)?'这条旧建议暂时不能保存：整理时的来源或授权版本已变化。请依据最新资料重新整理后，再查看新建议。这不表示建议内容已被证实错误；当前仍可阅读建议和原文。':'暂时未能完成保存前的核对。你仍可阅读建议；可展开“保存前核对实际改动”后重试。';if(button)button.disabled=true}}
}
async function saveCandidateEditAndPreview(){
  const c=memoryCandidate,edit=$('#candidateEdit'),button=$('#candidateSaveEdit');if(!c||!edit||edit.hidden)return;
  const content=edit.value.trim();if(!content)return showToast('建议内容不能为空');
  if(content===c.content){showToast('内容没有变化');return}
  const candidateId=c.candidate_id,request=++candidateWriteSequence;button.disabled=true;candidatePreviewSequence++;
  try{
    const updated=await apiPost('/api/memory/candidates/'+encodeURIComponent(candidateId)+'/edit',{changes:{content}});
    if(request!==candidateWriteSequence||memoryCandidate?.candidate_id!==candidateId)return;
    memoryCandidate={...updated,_preview:null};renderCandidateDetail();showToast('修改已保存；请核对更新后的实际差异，再确认写入');
  }catch(e){if(isRequestCancelled(e))return;if(request===candidateWriteSequence&&memoryCandidate?.candidate_id===candidateId){showToast('修改未保存：'+e.message);button.disabled=false}}
}
function renderWrittenCandidate(){
  const c=memoryCandidate;if(!c)return;const evidence=JSON.stringify(c.evidence,null,2);
  const target=c.provenance?.target_path||'待确认';
  const diff=c._preview?c._preview.diff:'';
  $('#pendingMemoryDetail').innerHTML=`<div class="candidate-head"><div><h3>已保存到知识库</h3><div class="candidate-meta">${esc(c.title)}</div></div><span class="memory-state written">已写入</span></div><p class="candidate-body">${esc(c.content)}</p><dl class="candidate-summary"><dt>目标文件</dt><dd>${esc(target)}</dd><dt>写入版本</dt><dd class="technical">${esc(c.writer_version||'—')}</dd><dt>修改动作</dt><dd>${esc(({create:'创建知识页',update:'更新整页',supersede:'取代旧版',append:'追加内容'})[c.provenance?.proposed_action]||'待核对')}</dd><dt>核对状态</dt><dd>${esc(({none:'未声明冲突，仍需核对',possible:'可能冲突',confirmed:'已发现冲突'})[c.provenance?.conflict_status]||'未记录')} ${esc((c.provenance?.uncertainties||[]).join('；'))}</dd></dl><pre id="candidateDiff" class="candidate-diff" ${diff?'':'hidden'}>${esc(diff)}</pre><details><summary>证据与开发信息</summary><div class="candidate-evidence">${esc(evidence)}</div><small>${esc(c.candidate_id)} · ${esc(c.provider)}</small></details><div class="candidate-action-help"><span><b>已写入</b>：内容已正式写入目标文件，原文件已备份并记录版本。</span><span><b>撤销写入</b>：目标未被后续修改时，可恢复本次写入前版本；这不是全库快照。</span></div><div class="candidate-actions"><button id="candidateSource" class="copy-button">查看来源</button><button id="candidateOpenSavedPage" class="primary">打开知识页</button><button id="candidateUndoWrite" class="secondary">撤销写入</button></div>`;
  humanizeTerms($('#pendingMemoryDetail'));
  $('#candidateSource').addEventListener('click',showCandidateSource);
  $('#candidateOpenSavedPage').addEventListener('click',()=>{if(!c.provenance?.target_path)return showToast('这条记录未保存知识页路径，无法打开。');openRetrievedSource(c.provenance.target_path,null,null,[],{kind:'knowledge'})});
  $('#candidateUndoWrite').addEventListener('click',undoCandidateWrite);
}
function renderRejectedCandidate(){
  const c=memoryCandidate;if(!c)return;const evidence=JSON.stringify(c.evidence,null,2);
  $('#pendingMemoryDetail').innerHTML=`<div class="candidate-head"><div><h3>已拒绝 · 未写入</h3><div class="candidate-meta">${esc(c.title)}</div></div><span class="memory-state rejected">已拒绝</span></div><p class="candidate-body">${esc(c.content)}</p><dl class="candidate-summary"><dt>修改动作</dt><dd>${esc(({create:'创建知识页',update:'更新整页',supersede:'取代旧版',append:'追加内容'})[c.provenance?.proposed_action]||'待核对')}</dd><dt>核对状态</dt><dd>${esc(({none:'未声明冲突，仍需核对',possible:'可能冲突',confirmed:'已发现冲突'})[c.provenance?.conflict_status]||'未记录')} ${esc((c.provenance?.uncertainties||[]).join('；'))}</dd></dl><details><summary>证据与开发信息</summary><div class="candidate-evidence">${esc(evidence)}</div><small>${esc(c.candidate_id)} · ${esc(c.provider)}</small></details><pre id="candidateDiff" class="candidate-diff" hidden></pre><div class="candidate-action-help"><span>${c.status==='reorganized'?(c.reorganization?.outcome==='unchanged_verified'?'<b>已核对</b>：本次核对无需修改知识页。':'<b>历史建议</b>：旧版已保留为历史，后续请核对新版建议。'):'<b>已终止</b>：这条建议不会被保存。'}</span></div><div class="candidate-actions"><button id="candidateSource" class="copy-button">查看来源</button></div>`;
  humanizeTerms($('#pendingMemoryDetail'));
  $('#candidateSource').addEventListener('click',showCandidateSource);
}
async function confirmCandidateWrite(){
  const c=memoryCandidate;if(!c||!['pending','approved_staging'].includes(c.status))return;
  const edit=$('#candidateEdit');
  if(edit&&!edit.hidden&&edit.value.trim()!==c.content)return showToast('请先保存修改并核对更新后的实际差异');
  if(!c._preview)return showToast('请先等待实际改动生成');
  const needsReview=(c.conflicts?.length||c.provenance?.uncertainties?.length||(c.provenance?.conflict_status&&c.provenance.conflict_status!=='none'));
  if(needsReview&&!confirm('这条建议里有冲突或不确定的地方。看过出处和改动对比后，仍然要保存吗？'))return;
  const candidateId=c.candidate_id,version=candidateVersionKey(c),request=++candidateWriteSequence,button=$('#candidateConfirmWrite');if(button)button.disabled=true;
  try{
    const r=await apiPost('/api/memory/candidates/'+encodeURIComponent(candidateId)+'/writer-apply',{preview:c._preview,owner_confirmed:true,review_uncertainties:!!needsReview});
    showToast('已保存到知识库');
    if(candidateResponseIsCurrent(request,candidateWriteSequence,memoryCandidate,candidateId,version))memoryCandidate={...memoryCandidate,status:'written',writer_version:r.version};
    await loadMemoryCandidates();
  }catch(e){if(isRequestCancelled(e))return;showToast('保存没成功：'+e.message)}finally{if(request===candidateWriteSequence&&memoryCandidate?.candidate_id===candidateId&&$('#candidateConfirmWrite')===button&&button)button.disabled=false}
}
let candidateUndoPending=false;
async function undoCandidateWrite(){
  const c=memoryCandidate;if(candidateUndoPending||!c||c.status!=='written'||!c.writer_version)return;
  const candidateId=c.candidate_id,version=c.writer_version,candidateKey=candidateVersionKey(c),button=$('#candidateUndoWrite'),request=++candidateWriteSequence;
  candidateUndoPending=true;if(button)button.disabled=true;
  try{
    const accepted=await new Promise(resolve=>{const dialog=document.createElement('dialog');dialog.id='candidateUndoConfirm';dialog.className='wide-dialog';dialog.setAttribute('aria-labelledby','candidateUndoConfirmTitle');dialog.innerHTML=`<form method="dialog"><h2 id="candidateUndoConfirmTitle">撤回这次修改？</h2><p>这个文件会回到保存之前的样子。如果之后它又被改过，会先停下来等你看一眼。</p><p>要还原的文件</p><pre>${esc(c.provenance?.target_path||'')}</pre><div class="dialog-actions"><button value="cancel" class="secondary">先不撤回</button><button value="confirm" class="primary">撤回这次修改</button></div></form>`;dialog.addEventListener('close',()=>{const yes=dialog.returnValue==='confirm';dialog.remove();resolve(yes)},{once:true});document.body.append(dialog);dialog.showModal();dialog.querySelector('[value=cancel]').focus()});
    if(!accepted)return;
    if(!candidateResponseIsCurrent(request,candidateWriteSequence,memoryCandidate,candidateId,candidateKey)||memoryCandidate.status!=='written'||memoryCandidate.writer_version!==version){showToast('这条建议刚刚有变化，请重新打开看看');return}
    const r=await apiPost('/api/memory/candidates/'+encodeURIComponent(candidateId)+'/writer-undo',{owner_confirmed:true,writer_version:version});
    showToast('已撤回这次修改');
    if(candidateResponseIsCurrent(request,candidateWriteSequence,memoryCandidate,candidateId,candidateKey)&&memoryCandidate.writer_version===version){memoryCandidate={...memoryCandidate,status:'approved_staging',writer_version:null,write_reverted_at:new Date().toISOString(),reverted_writer_version:version,_preview:null};renderCandidateDetail()}await loadMemoryCandidates();
  }catch(e){if(isRequestCancelled(e))return;showToast('撤回没成功：'+e.message)}finally{candidateUndoPending=false;if($('#candidateUndoWrite')===button&&button)button.disabled=false}
}
async function showCandidateSource(){
  const evidence=memoryCandidate.evidence?.[0]||{},button=$('#candidateSource');let panel=$('#candidateSourcePanel');
  if(!panel&&button){panel=document.createElement('section');panel.id='candidateSourcePanel';panel.className='candidate-source-panel';button.closest('.candidate-actions')?.after(panel)}
  if(panel){panel.hidden=false;panel.innerHTML='<h4>来源原话</h4><p role="status">正在读取原始消息…</p>';panel.scrollIntoView({behavior:'smooth',block:'nearest'})}
  if(evidence.source_path&&evidence.version){if(panel)panel.hidden=true;await openRetrievedSource(evidence.source_path,`p1-${evidence.version}-${evidence.byte_start||0}`);return}
  if(evidence.message_id&&/^\d{6}$/.test(evidence.message_id)){try{const raw=await api('/api/memory/raw-messages/'+evidence.message_id);if(panel){panel.innerHTML=`<h4>来源原话</h4><p>${esc(raw.source||'原始聊天')} · ${esc(raw.role==='user'?'用户':raw.role||'消息')} · ${esc(raw.message_id)}</p><blockquote>${esc(raw.content||'')}</blockquote>`;panel.scrollIntoView({behavior:'smooth',block:'nearest'})}return}catch{}}
  if(panel)panel.innerHTML=`<h4>来源记录</h4><p>暂时无法定位到具体原话；可核对下方记录。</p><pre>${esc(JSON.stringify({evidence:memoryCandidate.evidence,provenance:memoryCandidate.provenance},null,2))}</pre>`;
}
async function previewCandidateDiff(){
  const edit=$('#candidateEdit'),box=$('#candidateDiff');box.hidden=false;
  box.textContent=!edit.hidden&&edit.value.trim()!==memoryCandidate.content?`--- 原来的建议\n+++ 你改过的\n- ${memoryCandidate.content}\n+ ${edit.value.trim()}`:'这条建议你没改过。接受后会先给你看改动对比，确认了才真正保存。';
}
async function reviewCandidate(decision){
  const edit=$('#candidateEdit');if(!edit.hidden&&edit.value.trim()!==memoryCandidate.content)memoryCandidate=await apiPost('/api/memory/candidates/'+encodeURIComponent(memoryCandidate.candidate_id)+'/edit',{changes:{content:edit.value.trim()}});
  const id=memoryCandidate.candidate_id;
  await apiPost('/api/memory/candidates/'+encodeURIComponent(id)+'/review',{decision});
  if(decision==='accept')showToast('已接受 · 看过改动对比、最后确认后才会保存到知识库');
  else showToast(decision==='reject'?'已拒绝这条建议，不会保存':'已记下，以后少提这类建议');
  await loadMemoryCandidates();
  if(decision==='accept'&&memoryCandidates.some(x=>x.candidate_id===id))await openMemoryCandidate(id,null);
}
async function toggleMemoryInterface(button){
  const enabled=button.getAttribute('aria-pressed')!=='true';button.disabled=true;
  try{let owner_confirmed=false;if(enabled&&button.dataset.risky==='true'){owner_confirmed=confirm('开启后，AI 可能自动改动你的长期知识。\n建议还是由你来确认。\n每次修改都会留记录，能看改动对比，也能撤回。');if(!owner_confirmed)return}await apiPost('/api/memory/interfaces/'+encodeURIComponent(button.dataset.interface),{enabled,owner_confirmed});memoryStatus=await api('/api/memory/status?t='+Date.now());if($('#access').classList.contains('active'))renderAccessPermissions();if($('#memory').classList.contains('active'))renderMemoryStatus();showToast(`接口已${enabled?'启用':'停用'}`)}catch(e){if(isRequestCancelled(e))return;showToast('接口状态修改失败')}finally{button.disabled=false}
}
function renderMemoryDocument(){
  const doc=memoryDocs?.[memoryDocKey];if(!doc)return;
  $$('.memory-tabs button').forEach(x=>x.classList.toggle('active',x.dataset.memoryDoc===memoryDocKey));
  $('#memoryDocMeta').innerHTML=`<span class="memory-state ${statusClass(doc.status)}">${esc(doc.status)}</span><span>${doc.characters} 字符</span><span>约 ${doc.estimated_tokens} Token</span><span>${esc(formatTime(doc.updated_at))}</span><span class="technical selectable">${esc(doc.source)}</span>`;
  $('#memoryDocBody').textContent=doc.content||'暂无数据';
}
$$('.memory-tabs button').forEach(b=>b.addEventListener('click',()=>{memoryDocKey=b.dataset.memoryDoc;renderMemoryDocument()}));
$('#refreshMemory').addEventListener('click',async()=>{memoryDocs=await api('/api/memory/bootstrap?t='+Date.now());memoryStatus=await api('/api/memory/status?t='+Date.now());renderMemoryDocument();renderMemoryStatus();showToast('已读取磁盘上的最新草稿')});
$('#copyMemoryDoc').addEventListener('click',()=>copyText(memoryDocs?.[memoryDocKey]?.content||''));
$('#showMemorySource').addEventListener('click',()=>{const doc=memoryDocs?.[memoryDocKey];if(doc){$('#memoryDocMeta').classList.add('source-focus');copyText(doc.source);setTimeout(()=>$('#memoryDocMeta').classList.remove('source-focus'),900)}});
async function loadMemoryProjects(){
  const rows=await api('/api/memory/projects?t='+Date.now());
  const signature=JSON.stringify(rows.map(x=>[x.project,x.status,x.summary,x.updated_at]));if(signature===memoryProjectsSignature)return;memoryProjectsSignature=signature;
  const selectedProject=memoryProject?.project;
  $('#memoryProjectList').innerHTML=rows.map(x=>`<button data-project="${esc(x.project)}"><div><b>${esc(productLabel(x.project))}</b><small>${esc(x.summary)}</small></div><span class="project-status">${esc(x.status)}</span></button>`).join('')||'<div class="memory-test-empty"><span>暂无项目</span></div>';
  $$('#memoryProjectList button').forEach(b=>b.addEventListener('click',()=>openMemoryProject(b.dataset.project,b)));
  if(!rows.length){memoryProject=null;$('#memoryProjectDetail').innerHTML='<div class="empty compact"><span>暂无项目</span><p>创建真实项目档案后将在这里显示。</p></div>';return}
  const chosen=rows.find(x=>x.project===selectedProject)||rows[0];await openMemoryProject(chosen.project,$(`#memoryProjectList button[data-project="${CSS.escape(chosen.project)}"]`));
}
async function openMemoryProject(name,node){
  const [project,governance]=await Promise.all([api('/api/memory/projects/'+encodeURIComponent(name)),api('/api/knowledge-governance?t='+Date.now())]);memoryProject=project;$$('#memoryProjectList button').forEach(x=>x.classList.toggle('active',x===node));
  const d=memoryProject;$('#memoryProjectDetail').innerHTML=`<div class="project-detail-head"><div><span>${esc(d.status)}</span><h2>${esc(d.project)}</h2><p>${esc(d.summary)}</p></div><button id="editProjectState" class="copy-button">编辑当前状态</button></div><div class="project-facts"><div><label>当前已实现</label><p>${esc(d.implemented)}</p></div><div><label>当前未完成</label><p>${esc(d.unfinished)}</p></div><div><label>当前阻塞</label><p>${esc(d.blocked)}</p></div><div><label>下一步</label><p>${esc(d.next_step)}</p></div></div><div class="project-source"><span>更新时间：${esc(d.updated_at||'暂无数据')}</span><button class="copy-button" data-copy-id="${copyId(d.source)}">${esc(d.source)}</button><button class="copy-button" data-copy-id="${copyId(d.overview_source)}">${esc(d.overview_source)}</button></div><details><summary>查看项目总览原文</summary><pre class="selectable">${esc(d.overview)}</pre></details>`;
  const suggestion=(governance.project_change_suggestions||[]).find(x=>x.project===name),focus=governanceProjectFocus?.project===name?governanceProjectFocus:suggestion;if(focus)$('#memoryProjectDetail').insertAdjacentHTML('beforeend',`<details id="projectGovernanceSources" class="project-change-suggestions" open><summary>${focus.kind==='verified_change'?'状态变化建议':'相关来源'} · ${focus.related_source_count}</summary><article><b>${esc(focus.status)}</b><span>${esc(focus.reason)}</span><small>当前状态文件：${esc(focus.current_state_path)}</small></article>${(focus.change_candidates||[]).map(x=>`<article><b>${esc(x.title)}</b><span>${esc(compactText(x.content,220))}</span><small>拟更新：${esc(x.target_path||focus.current_state_path)}</small><button class="copy-button" data-open-governance-candidate="${esc(x.candidate_id)}">查看建议和改动</button></article>`).join('')}${(focus.related_sources||[]).map(x=>`<article><b>${esc(archiveDisplayName(x))}</b><span>只是相关的资料，不表示状态变了</span><small class="technical" title="${esc(x.session_id)}">${esc(x.message_id?'消息 '+x.message_id:x.session_id)}</small></article>`).join('')}<p class="governance-safety">相关来源不会自动修改项目状态。</p></details>`);
  $('#editProjectState').addEventListener('click',openProjectEditor);
  $$('[data-open-governance-candidate]').forEach(button=>button.onclick=async()=>{await openMemoryCandidate(button.dataset.openGovernanceCandidate,null);$('#candidateReviewPanel')?.scrollIntoView({behavior:'smooth',block:'start'})});
}
function openProjectEditor(){projectDiffToken=null;$('#projectEditTitle').textContent=`编辑 ${memoryProject.project}`;$('#projectEditContent').value=memoryProject.current_state;$('#projectDiff').hidden=true;$('#confirmProjectSave').disabled=true;$('#projectEditDialog').showModal()}
$('#previewProjectDiff').addEventListener('click',async()=>{try{const d=await apiPost('/api/memory/projects/'+encodeURIComponent(memoryProject.project)+'/preview',{content:$('#projectEditContent').value});projectDiffToken=d.token;$('#projectDiff').hidden=false;$('#projectDiff').textContent=d.changed?d.diff:'没有内容变化';$('#confirmProjectSave').disabled=!d.changed}catch(e){if(isRequestCancelled(e))return;showToast('改动对比没生成出来')}});
$('#confirmProjectSave').addEventListener('click',async()=>{if(!projectDiffToken)return;try{await apiPost('/api/memory/projects/'+encodeURIComponent(memoryProject.project)+'/confirm',{token:projectDiffToken});$('#projectEditDialog').close();memoryProject=null;await loadMemoryHub();showToast('已备份并保存项目状态')}catch(e){if(isRequestCancelled(e))return;showToast('保存没成功，请重新看一遍改动对比')}});
async function runMemoryTest(){
  const q=queryInput.value.trim();if(!q)return queryInput.focus();const box=$('#memoryTestResult');setQueryBusy(true);setQueryPanelState('answer','正在测试');box.classList.add('is-empty');box.innerHTML='<div class="memory-test-empty"><span>正在判断需要读取的记忆</span><p>已确认的知识不够用时，才会去翻以前的聊天</p></div>';
  try{const d=await api('/api/memory/test?q='+encodeURIComponent(q)),raw=d.raw_message,evidence=[...(d.results||[])];box.classList.remove('is-empty');const projectEvidence=d.project?`<article><b>${esc(d.project.project)} · ${esc(d.project.status)}</b><span>${esc(d.project.source)}</span><p>${esc(d.project.summary)}</p></article>`:'';const resultEvidence=evidence.slice(0,5).map(x=>`<article><b>${esc(x.document_title)} / ${esc(String(x.section_title).replace(/^MESSAGE\s+/,'原始消息 '))}</b><span>${esc(x.message_id?`原始消息 ${x.message_id} · ${x.role}`:x.source_path)}</span><p>${esc(x.content.slice(0,420))}</p></article>`).join('');const rawEvidence=raw?`<article><b>原始消息 ${esc(raw.message_id)} · ${esc(raw.role)}</b><span>${esc(raw.source)}</span><p>${esc(raw.content)}</p></article>`:'';box.innerHTML=`<article class="memory-answer"><span>回答</span><p>${esc(d.answer)}</p></article><details class="memory-chain-details"><summary>查看本次记忆链 <small>总耗时 ${esc(d.timings.total)} ms</small></summary><div class="chain-steps">${d.calls.map(x=>`<div class="chain-step ${x.status==='成功'?'ok':x.status==='失败'?'bad':'skip'}"><i></i><div><b>${esc(memoryCallNames[x.interface]||x.interface)}</b><small>${esc(x.status)}${x.hit?` · ${esc(x.hit)}`:''}${x.hit_count!=null?` · ${x.hit_count}条`:''}${x.duration_ms!=null?` · ${esc(x.duration_ms)} ms`:''}</small></div></div>`).join('')}</div><div class="memory-source-summary">使用来源：${(d.sources||[]).map(esc).join('、')||'无额外文件'}<br>项目状态：${d.project?'已调用':'未调用'} · 混合检索：${d.calls.some(x=>x.interface==='search_memory'&&x.status==='成功')?'已调用':'未调用'} · L0：${raw?'已进入':'未进入'}</div></details><details class="memory-evidence-details"><summary>查看检索证据</summary><div class="chain-hit">${projectEvidence}${resultEvidence}${rawEvidence||(!projectEvidence&&!resultEvidence?'<p>本次由正式Core直接回答，没有下探检索证据。</p>':'')}</div></details>`;setQueryPanelState('answer',`完成 · 链路 ${d.timings.total} ms`)}catch(e){if(isRequestCancelled(e))return;box.classList.add('is-empty');box.innerHTML=`<div class="memory-test-empty"><span>链路未完成</span><p>${esc(e.message)}</p></div>`;setQueryPanelState('answer','测试失败')}finally{setQueryBusy(false)}
}

window.addEventListener('resize',()=>resizeVectorCanvas());
applyPrefs();(async()=>{try{workspaceRuntime=await api('/api/health',{ttl:0,force:true,scope:'health'});restoreAccessFirstFrame();let installNotice;try{installNotice=await api('/api/update-notice',{ttl:0,force:true,scope:'health'})}catch{installNotice={state:'unconfirmed',message:'安装状态暂时无法读取，请稍后重试。'}}if(installNotice.state==='ready'&&installNotice.show_first_run)await showFirstRunGuide(workspaceRuntime,{installedFresh:true});else if(installNotice.state==='not_installed')await showFirstRunGuide(workspaceRuntime);await window.jieduUpdateNotice?.initialize(workspaceRuntime,installNotice);await loadProtectionStatus({quiet:true});const requestedPage=new URLSearchParams(location.search).get('page'),availablePage=requestedPage&&document.getElementById(requestedPage)&&(requestedPage==='wiki'||document.querySelector(`.sidebar nav button[data-page="${CSS.escape(requestedPage)}"]`))?requestedPage:null;switchPage(workspaceRuntime.workspace_ready?(availablePage||sessionStorage.getItem('jiedu.activePage')||'overview'):'workspace');document.body.classList.remove('first-run-pending')}catch(error){if(isRequestCancelled(error))return;$('#status').textContent='连接失败';showToast('服务暂时不可用，请检查界渡是否运行');document.body.classList.remove('first-run-pending')}})();
let healthTimer=null;
/* r46：右上角运行状态直接订阅 client-state.js（同一次 /api/health 结果、同一条「连续失败 2 次才算中断」规则）；
   这里只负责定时触发检查和更新测试环境横幅。 */
function refreshHealth(){if(!document.hidden)window.jieduAiState?.checkHealth()}
window.addEventListener('jiedu:health',e=>{const h=e.detail?.health||{},st=window.jieduAiState.serviceState(h),box=$('.system-status');$('#status').textContent=st.text;if(box)box.dataset.health=st.state;if(h.environment){const banner=$('#testEnvironmentBanner');if(banner)banner.hidden=h.environment!=='isolated_test';document.body.classList.toggle('isolated-test',h.environment==='isolated_test')}});
function scheduleHealth(){clearInterval(healthTimer);if(!document.hidden)healthTimer=setInterval(refreshHealth,30000)}
document.addEventListener('visibilitychange',()=>{scheduleHealth();if(!document.hidden)refreshHealth()});scheduleHealth();refreshHealth();

function renderArchiveConnection(client){const a=client.archive||{},policy=clientPolicyValue(client,'evidence','raw_archive'),doubao=a.source_key==='doubao_work',independent=['codex_local','hermes_local','dsh_local','claude_local','cursor_local','antigravity_local','workbuddy_local','opencode_local','zcode_local','kimi_local'].includes(client.source_adapter?.adapter_id);return `<section class="session-read-panel"><h4>${doubao?'豆包本机候选采集':'当前连接主动提交的聊天'}</h4>${!a.bound?'<label>产品来源<select id="archiveSourceKey"><option value="">请选择实际产品</option><option value="doubao_work">豆包工作版</option><option value="chatgpt_web">ChatGPT Web</option><option value="codex">Codex</option><option value="hermes">Hermes</option><option value="custom">其他产品</option></select></label><label>其他产品名称<input id="archiveProductName" placeholder="例如：Claude"></label><button type="button" id="bindArchiveSource">登记此连接的推送来源</button>':''}<p>追加权限：${esc(clientDecisionLabels[policy]||policy)} · ${esc(a.collection_status||'还没设置从哪保存聊天')}</p><p>${doubao?'建议存放位置':'显式提交位置'}：${esc(a.archive_path||'需要选择产品来源')}</p><p>覆盖：${esc(a.history_coverage||'未知')} · 最近一次：${a.last_archived_at?formatTime(a.last_archived_at):'尚无记录'}</p><p>${doubao?'豆包的保存已暂停，已存的内容都还在。':independent?'这里只算这个 AI 主动发过来的聊天。界渡自动保存的聊天，数量请看「聊天记录」。':'这里只算这个 AI 主动发过来的聊天。自动保存的聊天请看「聊天记录」。'}</p></section>`}







