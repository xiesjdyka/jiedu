let wikiRequestSequence=0,wikiRefreshTimer=null,wikiViewGroup='',wikiData=null,wikiRenderSignature='';
async function wikiCompatibilityStatus(d){
  // Older running backends expose associated IDs, never their pending count.
  // Read the actual queue; a failed lookup is unknown, not zero pending.
  if(!d.candidate_summary){
    const ids=new Set(d.candidate_ids||[]);
    try{
      const rows=ids.size?await api('/api/memory/candidates',{ttl:0,force:true,scope:'wiki'}):[];
      if(!Array.isArray(rows))throw Error('candidate state unavailable');
      const replaced=new Set(rows.filter(r=>r.status==='written').flatMap(r=>r.supersedes||[]));
      d.candidate_summary={pending:0,saved:0};
      for(const r of rows){if(!ids.has(r.candidate_id)||replaced.has(r.candidate_id))continue;if(['pending','approved_staging'].includes(r.status))d.candidate_summary.pending++;if(r.status==='written')d.candidate_summary.saved++}
    }catch(e){d.candidate_summary={unavailable:true}}
  }
  if(d.phase==='needs_update'&&['unprocessed','reading','read_complete'].some(k=>(d.counts?.[k]||0)>0)){
    const age=Date.now()-Date.parse(d.last_activity_at||'');
    if(Number.isFinite(age))d.phase=age<=300000?'running':'waiting_for_ai';
    d.next_round_changed_sources=d.next_round_changed_sources||d.counts?.stale||0;
  }
  return d;
}

/* ---------- 页面分层：当前状态置顶，历史与演进收进可展开区 ----------
   后端新字段 page_role 可选；旧后台没有时，标题里写着「当前状态 / 最新状态」的页当作当前状态，其余都按普通知识展示。 */
const WIKI_HISTORY_ROLES=new Set(['evolution_log','historical_record']);
function wikiHasRoles(pages){return (pages||[]).some(p=>p&&p.page_role)}
function wikiRole(page,hasRoles){if(page.page_role)return page.page_role;if(!hasRoles&&/当前状态|最新状态|现状/.test(page.title||''))return 'live_state';return 'knowledge'}
function wikiSplitPages(pages,hasRoles){
  const live=[],main=[],history=[];
  for(const p of pages||[]){const role=wikiRole(p,hasRoles);if(role==='live_state')live.push(p);else if(WIKI_HISTORY_ROLES.has(role))history.push(p);else main.push(p)}
  // 演进记录在前、旧记录在后，同类保持后端给的顺序
  history.sort((a,b)=>(wikiRole(a,hasRoles)==='evolution_log'?0:1)-(wikiRole(b,hasRoles)==='evolution_log'?0:1));
  return {live,main,history};
}
/* ---------- B2 · Phase 2：知识关联脉络与替代提示（百科、搜索结果、阅读区共用） ----------
   related: [{name,path,relation,relation_label,basis,note}]   superseded_by: {path,title,reason}|null
   字段缺失或为空时一律返回空字符串，界面不留空壳。 */
const KNOWLEDGE_RELATION_LABELS={depends_on:'依赖',uses:'用到',used_by:'被用于',part_of:'属于',contains:'包含',related:'相关',related_to:'相关',successor:'后续',predecessor:'前身',renamed_from:'曾用名',tool:'工具',topic:'专题',project:'项目'};
const knowledgeMdPath=path=>typeof path==='string'&&/\.md$/i.test(path.trim());
/* 百科分组 key 是「kind · group」；related 里给的 group 可能只有名字，也可能是完整 key */
/* ===================== Phase 3 · 整理规则 / 活跃对话冷却 =====================
   GET /api/wiki/status → policy{auto_merge_low_risk,cooldown_hours,filter_short_shells}（顶层也镜像）、
   cooling_down_count、cooling_down[]、skipped_short_shells_count、recent_auto_merges_count。
   旧后台没有这些字段时一律返回 null / 0，界面不显示对应控件。 */
const WIKI_POLICY_KEYS=['auto_merge_low_risk','cooldown_hours','filter_short_shells'];
function wikiPolicyOf(d){
  if(!d||typeof d!=='object')return null;
  const src=d.policy&&typeof d.policy==='object'?d.policy:d;
  if(!WIKI_POLICY_KEYS.some(k=>Object.prototype.hasOwnProperty.call(src,k)))return null;
  const hours=Number(src.cooldown_hours);
  return {auto_merge_low_risk:src.auto_merge_low_risk===true,cooldown_hours:Number.isFinite(hours)?Math.max(0,Math.min(168,Math.round(hours))):24,filter_short_shells:src.filter_short_shells!==false};
}
function wikiCoolingOf(d){
  const list=(Array.isArray(d?.cooling_down)?d.cooling_down:[]).filter(x=>x&&typeof x==='object').slice(0,30);
  const n=Number(d?.cooling_down_count);
  return {count:Number.isFinite(n)&&n>=0?Math.round(n):list.length,list};
}
function wikiCountOf(d,key){const n=Number(d?.[key]);return Number.isFinite(n)&&n>0?Math.round(n):0}
function wikiRemainingText(row){
  let sec=Number(row?.remaining_seconds);
  if(!Number.isFinite(sec)&&row?.cooldown_until){const until=Date.parse(row.cooldown_until);if(Number.isFinite(until))sec=(until-Date.now())/1000}
  if(!Number.isFinite(sec))return '静置中';
  if(sec<=60)return '马上可以整理';
  const h=Math.floor(sec/3600),m=Math.ceil((sec%3600)/60);
  return h>=1?`还要静置 ${h} 小时${m&&h<6&&m<60?` ${m} 分`:''}`:`还要静置 ${Math.max(1,m)} 分钟`;
}
function wikiCooldownLabel(hours){return hours>0?`对话停下 ${hours} 小时后再整理`:'不等待，对话保存后就可以整理'}
/* 冷却中的对话清单：标题、最后活跃、剩余时间；所有字段都转义 */
function wikiCoolingListHtml(cooling,{hours}={}){
  const {count,list}=cooling;
  if(!list.length)return `<p class="wiki-cooling-empty">${count?`有 ${count} 场对话还在静置，名单暂时取不到。`:'现在没有正在静置的对话。'}</p>`;
  const rows=list.map(row=>{const title=String(row.title||'').trim()||String(row.source_path||'').split(/[\\/]/).pop()||'未命名对话';
    return `<li><span class="wcl-dot" aria-hidden="true"></span><span class="wcl-main"><b title="${esc(title)}">${esc(title)}</b><small>${row.last_active_at?`最后活跃 ${esc(formatTime(row.last_active_at))}`:'最近还在聊'}</small></span><em>${esc(wikiRemainingText(row))}</em></li>`}).join('');
  return `<ol class="wiki-cooling-list">${rows}</ol>${count>list.length?`<p class="wiki-cooling-more">还有 ${count-list.length} 场没列出来</p>`:''}<p class="wiki-cooling-note">${hours>0?`这些对话最近还在聊，停下 ${hours} 小时后才会交给 AI 整理，免得半路的想法被抢先提炼。`:'冷却已关闭，新对话保存后就会进入整理。'}</p>`;
}
/* ===================== Ontology：别名 / 取代旧版本 / 关联跳转 ===================== */
function wikiAliasesOf(page){
  const raw=[...(Array.isArray(page?.entity?.aliases)?page.entity.aliases:[]),...(Array.isArray(page?.aliases)?page.aliases:[])];
  const seen=new Set(),own=String(page?.entity?.name||page?.entity_name||page?.group||'').trim();
  return raw.map(a=>typeof a==='string'?a:(a&&(a.name||a.alias))||'').map(a=>String(a).trim()).filter(a=>a&&a!==own&&!seen.has(a)&&seen.add(a)).slice(0,12);
}
function knowledgeAliasesHtml(aliases,label='也叫'){
  return aliases?.length?`<div class="kn-aliases"><span class="kn-aliases-title">${esc(label)}</span>${aliases.map(a=>`<span class="kn-alias">${esc(a)}</span>`).join('')}</div>`:'';
}
function wikiSupersedesOf(page){
  const raw=page?.supersedes;const list=Array.isArray(raw)?raw:raw?[raw]:[];
  return list.map(x=>typeof x==='string'?{path:x}:x).filter(x=>x&&typeof x==='object'&&(x.path||x.title)).slice(0,8);
}
function knowledgeSupersedesHtml(list){
  if(!list?.length)return '';
  const chip=x=>{const name=x.title||String(x.path).split(/[\\/]/).pop().replace(/\.md$/i,'');
    return knowledgeMdPath(x.path)?`<button type="button" class="kn-related-chip is-old" data-kn-open="${esc(x.path)}" title="${esc(x.reason||'打开被取代的旧版本')}"><b>${esc(name)}</b><span class="kn-arrow" aria-hidden="true">↗</span></button>`:`<span class="kn-related-chip is-static is-old"><b>${esc(name)}</b></span>`};
  return `<nav class="kn-related kn-supersedes" aria-label="这一页取代的旧版本"><span class="kn-related-title">取代了旧版本</span><div class="kn-related-list">${list.map(chip).join('')}</div></nav>`;
}
/* 关联跳转：目标是百科里已有的页面 → 切到它所在的分组并定位；在「知识」阅读器里 → 直接在主阅读器打开排版好的全文；都不是才退回原文弹窗 */
function wikiPageByPath(path){const pages=typeof wikiData!=='undefined'&&wikiData?.pages||wikiIndexState.data?.pages||[];const clean=String(path||'').replace(/\\/g,'/');return pages.find(p=>String(p.path||'').replace(/\\/g,'/')===clean)||null}
let wikiPendingFocus='';
function knowledgeOpenTarget(path,{context=''}={}){
  const page=wikiPageByPath(path);
  if(context!=='reader'&&page&&page.kind&&page.group&&(typeof wikiPageVisible!=='function'||wikiPageVisible()||context==='wiki')){
    const key=`${page.kind} · ${page.group}`;wikiPendingFocus=page.path;
    if(wikiPageVisible()&&wikiData){wikiViewGroup=key;wikiRenderSignature='';renderKnowledgeWiki(wikiData)}else{wikiPendingGroup={group:page.group,kind:page.kind};switchPage('wiki')}
    return;
  }
  if(typeof openKnowledgeInReader==='function'){openKnowledgeInReader(path);return}
  openRetrievedSource(path,null,null,[],{kind:'knowledge'});
}
function wikiFocusPendingEntry(host){
  if(!wikiPendingFocus)return;const path=wikiPendingFocus;wikiPendingFocus='';
  const el=[...host.querySelectorAll('[data-wiki-entry-path]')].find(n=>n.dataset.wikiEntryPath===path);if(!el)return;
  const history=el.closest('details');if(history&&!history.open)history.open=true;
  requestAnimationFrame(()=>{el.scrollIntoView({behavior:matchMedia('(prefers-reduced-motion: reduce)').matches?'auto':'smooth',block:'center'});el.classList.remove('is-flash');void el.offsetWidth;el.classList.add('is-flash');setTimeout(()=>el.classList.remove('is-flash'),1800)});
}
/* 知识阅读器用的轻量索引：百科页面已加载就直接用，没有就安静地读一次（60 秒内不重复读） */
const wikiIndexState={data:null,at:0,promise:null};
function wikiIndexPages(){return (typeof wikiData!=='undefined'&&wikiData?.pages)||wikiIndexState.data?.pages||null}
function ensureWikiIndex(){
  if(wikiIndexPages()&&Date.now()-wikiIndexState.at<60000)return Promise.resolve(wikiIndexPages());
  if(wikiIndexState.promise)return wikiIndexState.promise;
  wikiIndexState.promise=api('/api/wiki/status',{ttl:60000,scope:'wiki-index'}).then(d=>{wikiIndexState.data=d&&typeof d==='object'?d:null;wikiIndexState.at=Date.now();return wikiIndexPages()}).catch(()=>null).finally(()=>{wikiIndexState.promise=null});
  return wikiIndexState.promise;
}
/* 「知识」阅读器顶部的实体信息条：有数据才出现，没有就不占高度 */
function knowledgeReaderMetaHtml(path){
  if(!knowledgeMdPath(path))return '';
  const page=wikiPageByPath(path);if(!page)return '';
  const aliases=wikiAliasesOf(page),supersedes=wikiSupersedesOf(page),sup=page.superseded_by&&typeof page.superseded_by==='object'&&(page.superseded_by.path||page.superseded_by.title)?page.superseded_by:null;
  const related=(Array.isArray(page.related)?page.related:[]).filter(r=>r&&(r.name||r.path||r.group));
  const hasVersions=page.version_count!==0;
  if(!sup&&!aliases.length&&!supersedes.length&&!related.length&&!hasVersions&&!page.group)return '';
  const supLine=sup?`<div class="krm-superseded" role="note"><span aria-hidden="true">↻</span><span><b>已有更新版本</b>${sup.title?`：${esc(sup.title)}`:''}${sup.reason?`<small>${esc(sup.reason)}</small>`:''}</span>${knowledgeMdPath(sup.path)?`<button type="button" class="krm-go" data-kn-open="${esc(sup.path)}">看新版本 <span aria-hidden="true">→</span></button>`:''}</div>`:'';
  const tools=`<div class="krm-tools">${page.group?`<button type="button" class="krm-link" data-kn-group="${esc(page.group)}"${page.kind?` data-kn-kind="${esc(page.kind)}"`:''}>在百科里看「${esc(page.group)}」</button>`:''}${hasVersions?`<button type="button" class="krm-link" data-krm-versions="${esc(page.path)}" data-krm-title="${esc(page.title||'')}"><span aria-hidden="true">⟲</span> 历史版本${Number(page.version_count)>0?` · ${Number(page.version_count)}`:''}</button>`:''}</div>`;
  return `<section class="kn-reader-meta" aria-label="这一页的关联信息" data-krm-path="${esc(page.path)}">${supLine}<div class="krm-row">${knowledgeAliasesHtml(aliases)}${knowledgeRelatedHtml(related,'关联')}${knowledgeSupersedesHtml(supersedes)}${tools}</div></section>`;
}
function bindKnowledgeReaderMeta(root){
  root?.querySelectorAll('[data-krm-versions]').forEach(b=>{if(b.dataset.krmBound)return;b.dataset.krmBound='1';b.addEventListener('click',()=>openWikiVersions(b.dataset.krmVersions,b.dataset.krmTitle))});
  root?.querySelectorAll('[data-kn-open],[data-kn-group]').forEach(b=>{if(b.dataset.knBound)return;b.dataset.knBound='1';b.addEventListener('click',event=>{event.preventDefault();event.stopPropagation();
    if(b.dataset.knGroup){openKnowledgeGroup(b.dataset.knGroup,b.dataset.knKind||'');return}
    knowledgeOpenTarget(b.dataset.knOpen,{context:'reader'})})});
}
function knowledgeGroupKey(group,kind){
  const pages=wikiIndexPages()||[],name=String(group||'').trim();
  const hit=pages.find(p=>(p.group===name||`${p.kind} · ${p.group}`===name)&&(!kind||p.kind===kind))||pages.find(p=>p.group===name||`${p.kind} · ${p.group}`===name);
  return hit?`${hit.kind} · ${hit.group}`:'';
}
/* 百科数据还没加载时先当作可点（点开后再核对）；已加载且找不到这个分组，就渲染成静态标签 */
function knowledgeGroupKnown(group,kind){return !wikiIndexPages()||!!knowledgeGroupKey(group,kind)}
let wikiPendingGroup=null;
function openKnowledgeGroup(group,kind){
  wikiPendingGroup={group,kind};
  if(wikiPageVisible()&&wikiData){wikiRenderSignature='';renderKnowledgeWiki(wikiData);window.scrollTo({top:0,behavior:'smooth'})}
  else switchPage('wiki');
}
function knowledgeRelatedHtml(related,title='相关项目与工具'){
  const list=(Array.isArray(related)?related:[]).filter(r=>r&&(r.name||r.path||r.group));
  if(!list.length)return '';
  const chip=r=>{const label=r.relation_label||KNOWLEDGE_RELATION_LABELS[r.relation]||'';const tip=[r.note,r.basis].filter(Boolean).join(' · ');
    const name=r.name||String(r.path).split(/[\\/]/).pop().replace(/\.md$/i,'');
    const inner=`${label?`<em>${esc(label)}</em>`:''}<b>${esc(name)}</b>`;
    /* B2-r2：只有明确的 .md 页面才去打开原文；没有单独页面但带 group 的，点进百科对应分组；两者都没有就是温和的静态标签 */
    const group=!knowledgeMdPath(r.path)&&typeof r.group==='string'&&r.group.trim()&&knowledgeGroupKnown(r.group,r.kind)?r.group.trim():'';
    return knowledgeMdPath(r.path)?`<button type="button" class="kn-related-chip" data-kn-open="${esc(r.path)}"${tip?` title="${esc(tip)}"`:''}>${inner}<span class="kn-arrow" aria-hidden="true">↗</span></button>`:
      group?`<button type="button" class="kn-related-chip" data-kn-group="${esc(group)}"${r.kind?` data-kn-kind="${esc(r.kind)}"`:''} title="${esc(tip?tip+' · ':'')}还没有单独的页面，到百科里看这个分组">${inner}<span class="kn-arrow" aria-hidden="true">→</span></button>`:
      `<span class="kn-related-chip is-static"${tip?` title="${esc(tip)}"`:''}>${inner}</span>`};
  return `<nav class="kn-related" aria-label="${esc(title)}"><span class="kn-related-title">${esc(title)}</span><div class="kn-related-list">${list.map(chip).join('')}</div></nav>`;
}
function knowledgeSupersededHtml(sup){
  if(!sup||typeof sup!=='object'||!(sup.path||sup.title))return '';
  return `<div class="kn-superseded" role="note"><span class="kn-superseded-icon" aria-hidden="true">↻</span><div class="kn-superseded-text"><strong>这条内容已有更新版本</strong><p>${sup.reason?esc(sup.reason):'下面是以前的记录，保留着方便回看。'}${sup.title?`<span class="kn-superseded-title">新版本：${esc(sup.title)}</span>`:''}</p></div>${sup.path?`<button type="button" class="kn-superseded-go" data-kn-open="${esc(sup.path)}">看新版本 <span aria-hidden="true">→</span></button>`:''}</div>`;
}
function bindKnowledgeLinks(root){root?.querySelectorAll('[data-kn-open],[data-kn-group]').forEach(b=>{if(b.dataset.knBound)return;b.dataset.knBound='1';b.addEventListener('click',event=>{event.preventDefault();event.stopPropagation();
  if(b.dataset.knGroup){b.closest('dialog[open]')?.close();openKnowledgeGroup(b.dataset.knGroup,b.dataset.knKind||'');return}
  const inDialog=b.closest('dialog[open]');if(inDialog){inDialog.close();knowledgeOpenTarget(b.dataset.knOpen,{context:'reader'});return}
  knowledgeOpenTarget(b.dataset.knOpen,{context:b.closest('#wikiHub')?'wiki':''})})})}
/* 阅读区顶部：从调用方传入的字段，或已加载的百科数据里找这一页的替代 / 关联信息 */
function knowledgeReaderNotice(path,options={}){
  const page=(typeof wikiData!=='undefined'&&wikiData?.pages||[]).find(p=>p.path===path);
  const sup=options.superseded_by!==undefined?options.superseded_by:page?.superseded_by,related=options.related!==undefined?options.related:page?.related;
  const html=knowledgeSupersededHtml(sup)+knowledgeRelatedHtml(related);
  return html?`<div class="kn-reader-notice">${html}</div>`:'';
}
const wikiPlain=text=>String(text||'').replace(/^[#>*\-\s]+/gm,'').replace(/\s+/g,' ').trim();

function renderKnowledgeWiki(d){
  if(wikiPendingGroup&&d){const {group,kind}=wikiPendingGroup;wikiPendingGroup=null;const key=knowledgeGroupKey(group,kind);
    if(key)wikiViewGroup=key;else if(typeof showToast==='function')showToast('百科里暂时还没有「'+group+'」这个分组。')}
  const signature=JSON.stringify([d,wikiViewGroup]);if(signature===wikiRenderSignature&&$('#wikiHub').dataset.loaded==='true'&&$('#wikiHub').querySelector('button'))return;wikiRenderSignature=signature;
  const host=$('#wikiHub'),connected=(d.connected_clients||[]).length>0;
  const started=!!(d.started_at||d.enabled||(d.jobs||[]).length),counts=d.counts||{},done=(counts.processed||0)+(counts.skipped||0),total=Object.values(counts).reduce((a,b)=>a+b,0),schedule=d.schedule||{},suggestions=d.candidate_summary||{};
  const manualRecovery=d.enabled&&d.phase!=='running'&&schedule.recovery?.available;
  const openDetails=new Set([...host.querySelectorAll('details[open][data-wiki-detail]')].map(n=>n.dataset.wikiDetail));
  const focused=host.contains(document.activeElement)?document.activeElement.id:'';
  const scrollKeep=window.scrollY;
  const labels={paused:'百科整理已暂停',running:'正在整理',waiting_for_ai:'等 AI 接着整理',failed:'整理遇到问题',needs_update:'有新内容等着整理',up_to_date:'这批资料都看过了',disabled:'还没开始'};
  const hasRoles=wikiHasRoles(d.pages);
  const groups=new Map();for(const page of d.pages||[]){const key=page.kind+' · '+page.group;if(!groups.has(key))groups.set(key,[]);groups.get(key).push(page)}
  if(!groups.has(wikiViewGroup))wikiViewGroup='';
  const copyButton=(label,primary=false)=>`<button id="wikiCopy" class="${primary?'primary':'secondary'}" type="button">${label}</button>`;
  const detail=`<details class="wiki-run-details" data-wiki-detail="run"><summary>整理详情</summary><div><p>${counts.reading||0} 份正在读 · ${counts.read_complete||0} 份正在整理 · ${counts.failed||0} 份没读成功</p><p>每日整理：${esc(schedule.label||'还没安排')}</p>${schedule.last_started_at?`<p>这一轮开始于 ${esc(formatTime(schedule.last_started_at))}</p>`:''}${schedule.last_success_at?`<p>上次完成于 ${esc(formatTime(schedule.last_success_at))}</p>`:''}<p>${esc(schedule.failure||schedule.execution_notice||'每日整理还没安排')}</p>${d.reason?`<p>${esc(d.reason)}</p>`:''}<p>上次读资料的时间：${esc(d.review_receipt?.updated_at?formatTime(d.review_receipt.updated_at):'暂无')}</p><p>读完资料还不等于已经存进知识库。这里只算本轮百科的整理建议，其余建议在「整理知识」里确认后保存。</p>${d.enabled&&!['failed','waiting_for_ai','needs_update'].includes(d.phase)?copyButton('复制「继续整理」指令'):''}</div></details>`;
  if(!started){
    host.innerHTML=`<section class="wiki-welcome"><span class="access-kicker">让知识慢慢攒起来</span><h2>把零散经验，整理成随时能用的知识</h2><p>让 AI 按项目和主题整理你已有的资料，每条知识都能找回出处。</p><ol class="wiki-steps"><li class="${connected?'complete':''}"><span>1</span><div><strong>连接 AI</strong><small>${connected?'已连好，可以开始':'先在「连接 AI」里连好'}</small></div></li><li><span>2</span><div><strong>把指令发给 AI</strong><small>AI 会开始整理</small></div></li><li><span>3</span><div><strong>回来看知识</strong><small>按项目浏览，随时看原话</small></div></li></ol>${connected?copyButton('复制开始指令',true):'<button id="wikiConnect" class="primary" type="button">去连接 AI</button>'}<p id="wikiActionFeedback" role="status"></p><p class="wiki-footnote">原来的资料仍在「知识」页。</p></section>`;
  }else{
    let daily=schedule.next_expected_at?'下次更新 '+formatTime(schedule.next_expected_at):schedule.last_success_at?'最近更新 '+formatTime(schedule.last_success_at):schedule.arrangement==='arranged'?'已安排每日更新':'还没安排每日更新';
    if(!d.enabled)daily='恢复整理后继续更新';
    const recover=['paused','failed','waiting_for_ai','needs_update'].includes(d.phase),dailyIssue=d.enabled&&d.phase!=='running'&&['interrupted','failed','missing_receipt','unverified'].includes(schedule.execution_state);
    const nextSteps={paused:'只暂停了百科整理，聊天保存和搜索照常可用，进度都还在。恢复后等 AI 接着处理。',failed:'把「继续整理」指令发给 AI，让它看看哪些资料没读成功，再试一次。',waiting_for_ai:'把「继续整理」指令发给 AI，它会从上次停下的地方接着整理。',needs_update:'资料有更新，把「继续整理」指令发给 AI 就能处理新内容。'};
    const recovery=manualRecovery?`<div class="wiki-recovery" role="status"><p>${schedule.execution_state==='interrupted'?'这次自动整理中途停了':'这次自动整理还没确认做完'}，进度都还在。把补跑指令发给原来那个 AI，它会接着整理。</p>${copyButton('复制补跑指令')}</div>`:recover?`<div class="wiki-recovery" role="status"><p>${esc(nextSteps[d.phase])}</p>${d.phase==='paused'?'<button id="wikiResume" class="primary" type="button">恢复百科整理</button>':copyButton('复制「继续整理」指令')}</div>`:dailyIssue?`<div class="wiki-recovery" role="status"><p>今天的整理还没做完。把「继续整理」指令发给 AI，它会检查后接着整理。</p>${copyButton('复制「继续整理」指令')}</div>`:'';
    /* Phase 3：自动合流 / 冷却 / 最近自动更新，后台没给就不显示 */
    const policy=wikiPolicyOf(d),cooling=wikiCoolingOf(d),autoMerged=wikiCountOf(d,'recent_auto_merges_count');
    const phase3Bar=(policy?.auto_merge_low_risk?'<span class="wiki-policy-flag"><i aria-hidden="true"></i>低风险更新自动合流已开</span>':'')+(autoMerged?`<button id="wikiAutoMerges" class="wiki-text-button" type="button">最近自动更新 ${autoMerged} 次</button>`:'');
    const phase3Cooling=cooling.count>0?`<details class="wiki-cooling" data-wiki-detail="cooling"><summary><span class="wiki-cooling-badge"><i aria-hidden="true"></i>${cooling.count} 场活跃对话静置中</span><small>${esc(wikiCooldownLabel(policy?.cooldown_hours??24))}</small></summary>${wikiCoolingListHtml(cooling,{hours:policy?.cooldown_hours??24})}</details>`:'';
    // Keep a single copy action when a daily warning is shown.
    const details=manualRecovery||(dailyIssue&&!recover)?detail.replace(copyButton('复制「继续整理」指令'),''):detail;
    host.innerHTML=`<div class="wiki-statusbar"><span><i aria-hidden="true"></i>${esc(labels[d.phase]||'整理中')}${total?' · 已看过 '+done+'/'+total+' 份资料':''}</span><span>${esc(daily)}</span>${d.next_round_changed_sources?`<span>${d.next_round_changed_sources} 份改动留到下一轮</span>`:''}<button id="wikiRefresh" class="wiki-text-button" type="button">刷新</button>${d.enabled?'<button id="wikiPause" class="wiki-text-button" type="button">暂停百科整理</button>':''}${suggestions.pending?`<button id="wikiReview" class="wiki-text-button" type="button">本轮有 ${suggestions.pending} 条等你确认</button>`:''}${suggestions.saved?`<span>本轮已保存 ${suggestions.saved} 条</span>`:''}${suggestions.unavailable?'<span>建议数量稍后刷新</span>':''}${phase3Bar}</div>${phase3Cooling}${recovery}<div id="wikiCollection"></div>${details}<p id="wikiActionFeedback" role="status"></p>`;
    const collection=$('#wikiCollection');
    const versionButton=p=>p.version_count===0?'':`<button class="wiki-version-button" data-wiki-versions="${esc(p.path)}" data-wiki-title="${esc(p.title)}" type="button"><span aria-hidden="true">⟲</span>版本历史${Number(p.version_count)>0?` · ${Number(p.version_count)}`:''}</button>`;
    const pageRow=(p,variant='')=>`<article class="wiki-entry${variant?' is-'+variant:''}" data-wiki-entry-path="${esc(p.path)}">${variant==='live'?'<span class="wiki-live-badge"><i aria-hidden="true"></i>当前状态 · 以这页为准</span>':''}${knowledgeSupersededHtml(p.superseded_by)}<h3>${esc(p.title)}</h3><small>${esc(p.temporal_label||'记录时间待确认')}</small><div class="wiki-entry-body md-body">${renderSafeMarkdown(p.body_preview||'')}</div>${knowledgeRelatedHtml(p.related)}${knowledgeSupersedesHtml(wikiSupersedesOf(p))}<div class="wiki-entry-actions"><button class="wiki-document" data-wiki-path="${esc(p.path)}" type="button">${p.body_truncated?'读全文':'打开这一页'}</button>${versionButton(p)}</div>${p.sources?.length?`<details data-wiki-detail="${esc(p.path)}"><summary>看原话 · ${p.sources.length} 处</summary>${p.sources.map(s=>`<div class="wiki-citation"><blockquote>${esc(s.quote||'这条旧记录没存原话')}</blockquote><button class="wiki-source-link" data-wiki-entry="${esc(p.path)}" data-wiki-source="${esc(s.source_id||'')}" data-wiki-fallback="${esc(s.path)}" type="button">查看原话和前后文</button></div>`).join('')}</details>`:'<small>还没有关联的聊天原文</small>'}</article>`;
    const entityHeader=e=>e?`<section class="wiki-entity-summary">${knowledgeSupersededHtml(e.superseded_by)}<strong>${esc(e.status||'最近状态待确认')}</strong>${knowledgeAliasesHtml(wikiAliasesOf({entity:e}),'也叫')}<p>${e.status_basis==='owner_confirmed'?'你在 '+esc(e.confirmed_at)+' 确认过':'这是从过去的资料里整理出来的，最新进展以你确认为准。'}</p>${e.relationship_note?`<p>${esc(e.relationship_note)}</p>`:''}${knowledgeRelatedHtml(e.related,'这个项目关联的')}${e.phases?.length?`<details><summary>以前的名字和阶段</summary>${e.phases.map(p=>`<p>${esc(p.name||p.label||p.title||p.path||'')} · ${esc(p.description||p.note||'')}</p>`).join('')}</details>`:''}</section>`:'';
    if(wikiViewGroup){
      const pages=groups.get(wikiViewGroup),daily=pages[0].group==='日常事项',split=wikiSplitPages(pages,hasRoles);
      const rows=(list,variant)=>list.map(p=>(daily?`<h3 class="wiki-daily-name">${esc(p.entity_name||p.title)}</h3>`:'')+pageRow(p,variant)).join('');
      const historyKey='history:'+wikiViewGroup;
      collection.innerHTML=`<div class="wiki-group-heading"><button id="wikiBack" class="wiki-text-button nav-back-button" type="button"><span class="nav-back-arrow" aria-hidden="true">←</span>返回项目与主题</button><h2>${esc(wikiViewGroup.split(' · ').slice(1).join(' · '))}</h2><p>${split.live.length+split.main.length} 篇知识${split.history.length?` · ${split.history.length} 条历史记录`:''}</p></div>${daily?'':entityHeader(pages[0].entity)}${split.live.length?`<section class="wiki-live" aria-label="当前状态">${rows(split.live,'live')}</section>`:''}${split.main.length?`<div class="wiki-entries">${rows(split.main,'')}</div>`:''}${split.history.length?`<details class="wiki-history" data-wiki-detail="${esc(historyKey)}"><summary><span class="wiki-history-title">历史与演进</span><small>${split.history.length} 条 · 以前的阶段、改名和旧记录</small></summary><div class="wiki-entries">${rows(split.history,'history')}</div></details>`:''}`;
      $('#wikiBack').onclick=()=>{wikiViewGroup='';renderKnowledgeWiki(wikiData)};
    }else{
      const card=([key,pages])=>{const split=wikiSplitPages(pages,hasRoles),live=split.live[0],daily=pages[0].group==='日常事项';const line=live?compactText(wikiPlain(live.body_preview)||live.title,64):daily?'零散事项与以前的记录':pages[0].entity?.status||'最近状态待确认';return `<button class="wiki-group-card${live?' has-live':''}" data-wiki-group="${esc(key)}" type="button"><small>${esc(pages[0].kind)}${live?'<em class="wiki-live-dot">当前状态</em>':''}</small><strong>${esc(pages[0].group)}</strong><span>${esc(line)}</span><span>${split.live.length+split.main.length} 篇知识${split.history.length?` · ${split.history.length} 条历史`:''} <b aria-hidden="true">→</b></span></button>`};
      const recent=(d.pages||[]).filter(p=>!WIKI_HISTORY_ROLES.has(wikiRole(p,hasRoles)));
      const recentLink=p=>`<button class="wiki-recent-link" data-wiki-path="${esc(p.path)}" type="button"><span>${esc(p.title)}</span><small>${esc(p.group)}</small></button>`;
      collection.innerHTML=`<div class="wiki-collection-heading"><h2>项目与主题</h2><span>${groups.size} 个分类 · ${recent.length} 篇知识</span></div>${groups.size?`<div class="wiki-group-grid">${[...groups].map(card).join('')}</div>`:'<div class="wiki-empty"><h3>第一批知识正在攒</h3><p>整理好并保存后，会按项目和主题出现在这里。</p></div>'}${recent.length?`<section class="wiki-recent"><h3>最近的知识</h3><div>${recent.slice(0,3).map(recentLink).join('')}</div>${recent.length>3?`<details data-wiki-detail="recent"><summary>展开更多</summary>${recent.slice(3,10).map(recentLink).join('')}</details>`:''}</section>`:''}`;
      host.querySelectorAll('[data-wiki-group]').forEach(b=>b.onclick=()=>{wikiViewGroup=b.dataset.wikiGroup;renderKnowledgeWiki(wikiData);window.scrollTo({top:0,behavior:'smooth'})});
    }
    host.querySelectorAll('[data-wiki-source]').forEach(b=>b.onclick=()=>openWikiEvidence(b.dataset.wikiEntry,b.dataset.wikiSource,b.dataset.wikiFallback));
    host.querySelectorAll('[data-wiki-path]').forEach(b=>b.onclick=()=>openRetrievedSource(b.dataset.wikiPath));
    host.querySelectorAll('[data-wiki-versions]').forEach(b=>b.onclick=()=>openWikiVersions(b.dataset.wikiVersions,b.dataset.wikiTitle));
    bindKnowledgeLinks(host);
  }
  host.dataset.loaded='true';host.querySelectorAll('details[data-wiki-detail]').forEach(n=>{n.open=openDetails.has(n.dataset.wikiDetail)});
  $('#wikiAutoMerges')?.addEventListener('click',()=>{switchPage('memory');setTimeout(()=>document.getElementById('autoMergeTimeline')?.scrollIntoView({behavior:'smooth',block:'start'}),260)});
  wikiFocusPendingEntry(host);
  $('#wikiConnect')?.addEventListener('click',()=>switchPage('access'));$('#wikiReview')?.addEventListener('click',()=>switchPage('memory'));$('#wikiRefresh')?.addEventListener('click',event=>{const b=event.currentTarget;b.disabled=true;b.textContent='正在刷新…';wikiRenderSignature='';loadKnowledgeWiki(true).finally(()=>{if(b.isConnected){b.disabled=false;b.textContent='刷新'}})});
  $('#wikiCopy')?.addEventListener('click',async()=>{try{if(!await copyText(manualRecovery?schedule.recovery.instructions:d.instructions))throw Error('copy failed');$('#wikiActionFeedback').textContent=manualRecovery?'已复制，发给原来那个 AI 就能接着整理。':started?'已复制，发给 AI 就能继续。':'已复制，发给已连接的 AI 就能开始。'}catch(e){$('#wikiActionFeedback').textContent='没复制成功，再试一次。'}});
  $('#wikiPause')?.addEventListener('click',async event=>{const b=event.currentTarget;b.disabled=true;b.textContent='正在暂停…';try{await apiPost('/api/wiki/pause',{});await loadKnowledgeWiki(true)}catch(e){$('#wikiActionFeedback').textContent='暂停没成功，刷新后再试一次。';if(b.isConnected){b.disabled=false;b.textContent='暂停百科整理'}}});
  $('#wikiResume')?.addEventListener('click',async event=>{const b=event.currentTarget;b.disabled=true;b.textContent='正在恢复…';try{await apiPost('/api/wiki/resume',{});await loadKnowledgeWiki(true)}catch(e){$('#wikiActionFeedback').textContent='恢复没成功，刷新后再试一次。';if(b.isConnected){b.disabled=false;b.textContent='恢复百科整理'}}});
  if(focused)document.getElementById(focused)?.focus({preventScroll:true});
  if(Math.abs(window.scrollY-scrollKeep)>2)window.scrollTo(0,scrollKeep);
}
function wikiPageVisible(){return activePage==='wiki'||activePage==='memory'&&$('#organizeWikiRecords')?.open&&$('#wikiHub')?.closest('#organizeWikiRecords')}
/* 轮询避让：窗口在后台、弹窗/抽屉开着、或用户刚点过鼠标/正在选文字时，推迟这次刷新，避免重绘吞掉点击 */
function wikiShouldDeferPoll(){return document.hidden||!!document.querySelector('dialog[open]')||(window.jieduUserBusy?.($('#wikiHub'))??false)}
async function loadKnowledgeWiki(forceRefresh=false){
  clearTimeout(wikiRefreshTimer);const sequence=++wikiRequestSequence,navigation=pageNavigationSequence,host=$('#wikiHub');
  if(!host.dataset.loaded)host.innerHTML='<p class="wiki-loading" role="status">正在加载…</p>';
  try{const raw=await api(forceRefresh?'/api/wiki/status?refresh=1':'/api/wiki/status',{ttl:0,force:true,scope:'wiki'});if(sequence!==wikiRequestSequence||navigation!==pageNavigationSequence||!wikiPageVisible())return;const d=await wikiCompatibilityStatus(raw);if(sequence!==wikiRequestSequence||navigation!==pageNavigationSequence||!wikiPageVisible())return;wikiData=d;renderKnowledgeWiki(d);wikiRefreshTimer=setTimeout(function poll(){if(!wikiPageVisible())return;if(wikiShouldDeferPoll()){wikiRefreshTimer=setTimeout(poll,document.hidden?30000:4000);return}loadKnowledgeWiki(false)},15000)}
  catch(e){if(sequence!==wikiRequestSequence||navigation!==pageNavigationSequence||!wikiPageVisible()||e.name==='AbortError')return;wikiRenderSignature='';host.innerHTML=`<section class="wiki-welcome" role="alert"><h2>${e.status===404?'知识百科要等后台更新':'暂时连不上知识百科'}</h2><p>${e.status===404?'后台更新到新版后，刷新这一页就能用。':'请确认界渡正在运行，然后重试。已有的知识都还在。'}</p><button id="wikiRetry" class="secondary" type="button">重试</button></section>`;$('#wikiRetry').onclick=()=>loadKnowledgeWiki(true)}
}
if(!window.__wikiVisibilityBound){window.__wikiVisibilityBound=true;document.addEventListener('visibilitychange',()=>{if(!document.hidden&&wikiPageVisible()&&wikiData){clearTimeout(wikiRefreshTimer);wikiRefreshTimer=setTimeout(loadKnowledgeWiki,400)}})}

async function openWikiEvidence(entry,sourceId,path,reverify=false){
  sourceReaderCleanup?.();const seq=++knowledgeReadSequence,dialog=$('#knowledgeObjectDialog');
  $('#knowledgeObjectDialogKicker').textContent='知识出处';$('#knowledgeObjectDialogTitle').textContent='原话和前后文';$('#knowledgeObjectDialogError').textContent='';
  const primary=$('#knowledgeObjectDialogPrimary');primary.hidden=false;primary.disabled=false;primary.textContent='关闭';primary.onclick=()=>dialog.close();
  $('#knowledgeObjectDialogBody').textContent=reverify?'正在现在的聊天原文里重新找这句话…':'正在找这句话的原文…';if(!dialog.open)dialog.showModal();
  try{
    const endpoint=reverify?'/api/wiki/evidence/reverify?':'/api/wiki/evidence?';
    const d=sourceId?await api(endpoint+new URLSearchParams({entry_path:entry,source_id:sourceId}),{ttl:0,force:true,scope:'wiki-evidence'}):{located:false,reason:'这条旧记录没存原话的位置。',source_path:path};
    if(seq!==knowledgeReadSequence||!dialog.open)return;
    const current=d.verification==='current_reverification';
    const notice=current?(d.located?'已在现在的聊天原文里重新找到这句话。':'在现在的聊天原文里没找到这句话：'+(d.reason||'位置待确认')):d.located?'找到了，下面是这条知识依据的原话。':d.reason||'原话的位置待确认';
    $('#knowledgeObjectDialogBody').innerHTML=`<p class="knowledge-source-safety" role="status">${esc(notice)}</p><blockquote class="wiki-evidence-quote">${esc(d.quote||'这条旧记录没存原话')}</blockquote>${d.located?`<details class="wiki-evidence-context"><summary>展开这条消息和前后文</summary><div>${esc(d.core||d.quote)}</div>${d.before?`<details><summary>前面的内容</summary><p>${esc(d.before)}</p></details>`:''}${d.after?`<details><summary>后面的内容</summary><p>${esc(d.after)}</p></details>`:''}<small>只显示附近的几段。</small></details>`:''}${!d.located&&d.quote&&sourceId?`<button id="wikiReverify" class="secondary" type="button">${current?'再找一次':'在现在的聊天原文里重新找'}</button><p class="knowledge-source-safety">只是重新找这句话在哪，不会改动知识内容。</p>`:''}<button id="wikiWholeConversation" class="secondary" type="button">打开完整对话</button><details><summary>技术详情</summary><p>${esc(d.source_path||path)}</p>${d.message_id?`<p>消息：${esc(d.message_id)}</p>`:''}${current&&d.located?`<p>核对时间：${esc(formatTime(d.checked_at))}</p><p>引文校验：${esc(d.quote_sha256)}</p><p>消息正文校验：${esc(d.message_content_sha256)}</p>`:''}</details>`;
    $('#wikiWholeConversation').onclick=()=>openRetrievedSource(d.source_path||path);
    $('#wikiReverify')?.addEventListener('click',()=>openWikiEvidence(entry,sourceId,path,true));
  }catch(e){if(seq===knowledgeReadSequence)$('#knowledgeObjectDialogError').textContent=reverify&&e.status===404?'当前后台还不支持重新查找，原话引用和完整对话仍可查看。':'暂时找不到这句话的原文，刷新后再试一次。'}
}

/* ===================== 版本历史抽屉 =====================
   列表：GET /api/memory/writer/versions?target_path=&limit=50
   详情：GET /api/memory/writer/versions/<version>（diff + evidence）
   撤回：POST /api/memory/writer/versions/<version>/undo（仅 can_undo===true 时出现）
   旧后台没有这些接口（404）时给出「升级后可用」的说明，不报错。 */
let wikiVersionSeq=0,wikiVersionState={path:'',title:''};
const WIKI_VERSION_ACTIONS={create:'新建这一页',created:'新建这一页',append:'补充内容',insert:'补充内容',add:'补充内容',patch_section:'更新章节',supersede:'替换旧版本',replace:'改写内容',rewrite:'改写内容',update:'更新内容',edit:'更新内容',merge:'合并内容',delete:'删掉一段',remove:'删掉一段',undo:'撤回修改',revert:'撤回修改',restore:'恢复内容'};
const WIKI_VERSION_REVERTED=new Set(['undone','reverted','rolled_back','undo']);
function wikiVersionAction(v){const key=String(v?.action||'').toLowerCase();return WIKI_VERSION_ACTIONS[key]||(v?.existed===false?'新建这一页':'修改内容')}
function wikiTechDetails(rows){const list=rows.filter(([,value])=>value!==undefined&&value!==null&&value!=='');return list.length?`<details class="wiki-tech"><summary>技术详情</summary><dl>${list.map(([k,v])=>`<dt>${esc(k)}</dt><dd>${esc(typeof v==='object'?JSON.stringify(v):v)}</dd>`).join('')}</dl></details>`:''}
function wikiVersionDrawer(){
  let dialog=$('#wikiVersionDrawer');if(dialog)return dialog;
  dialog=document.createElement('dialog');dialog.id='wikiVersionDrawer';dialog.className='wiki-drawer';dialog.setAttribute('aria-labelledby','wikiVersionTitle');
  dialog.innerHTML=`<header class="wiki-drawer-head"><div><span class="wiki-drawer-kicker">版本历史</span><h2 id="wikiVersionTitle"></h2></div><button type="button" class="wiki-drawer-close" aria-label="关闭版本历史">×</button></header><div class="wiki-drawer-body" id="wikiVersionBody" aria-live="polite"></div>`;
  dialog.querySelector('.wiki-drawer-close').onclick=closeWikiVersions;
  dialog.addEventListener('cancel',event=>{event.preventDefault();closeWikiVersions()});
  dialog.addEventListener('click',event=>{if(event.target!==dialog)return;const r=dialog.getBoundingClientRect();if(event.clientX<r.left||event.clientX>r.right||event.clientY<r.top||event.clientY>r.bottom)closeWikiVersions()});
  dialog.addEventListener('click',event=>{
    const fold=event.target.closest('[data-diff-fold]');if(fold){const hidden=fold.nextElementSibling;if(hidden){hidden.hidden=false;fold.remove()}return}
    const back=event.target.closest('[data-version-back]');if(back){renderWikiVersionList();return}
    const item=event.target.closest('[data-version]');if(item){renderWikiVersionDetail(item.dataset.version);return}
    const source=event.target.closest('[data-open-source]');if(source){closeWikiVersions();openRetrievedSource(source.dataset.openSource);return}
    const retry=event.target.closest('[data-version-retry]');if(retry){retry.dataset.versionRetry==='list'?renderWikiVersionList():renderWikiVersionDetail(retry.dataset.versionRetry);return}
    if(event.target.closest('[data-drawer-close]'))closeWikiVersions();
  });
  dialog.addEventListener('change',event=>{if(event.target.id==='wikiDiffChangedOnly')dialog.querySelector('.wiki-diff')?.classList.toggle('changed-only',event.target.checked)});
  document.body.append(dialog);return dialog;
}
function openWikiVersions(path,title){
  const dialog=wikiVersionDrawer();wikiVersionState={path,title:title||''};
  $('#wikiVersionTitle').textContent=title||'这一页';
  if(!dialog.open){dialog.classList.remove('is-closing');dialog.showModal()}
  renderWikiVersionList();
}
/* 从「最近自动更新」直接打开某一次修改的改动对比；返回键回到这一页的全部修改记录 */
function openWikiVersionDetail(path,title,version){
  const dialog=wikiVersionDrawer();wikiVersionState={path:path||'',title:title||''};
  $('#wikiVersionTitle').textContent=title||'这一页';
  if(!dialog.open){dialog.classList.remove('is-closing');dialog.showModal()}
  renderWikiVersionDetail(version);
}
/* 撤回失败的原因：后台给了人话就原样展示（例如你在自动更新后手动改过这页），否则按状态码给一句 */
function wikiUndoErrorText(e){
  if(e?.status===404)return '当前后台还不支持在这里撤回，更新后台后可用。';
  const detail=typeof protectionMessage==='function'?protectionMessage(e,''):'';
  const plain=detail&&!/^\s*[{\[]/.test(detail)&&detail.length<240?detail:'';
  if(e?.status===409||e?.status===400)return plain||'这一页在那次修改之后又被改过，为了不覆盖你的改动，暂时不能直接撤回。';
  return plain?`撤回没成功：${plain}`:'撤回没成功，稍后再试一次。';
}
function closeWikiVersions(){
  const dialog=$('#wikiVersionDrawer');if(!dialog?.open||dialog.classList.contains('is-closing'))return;wikiVersionSeq++;
  if(matchMedia('(prefers-reduced-motion: reduce)').matches){dialog.close();return}
  dialog.classList.add('is-closing');setTimeout(()=>{dialog.classList.remove('is-closing');if(dialog.open)dialog.close()},220);
}
function wikiDrawerLoading(text){return `<div class="wiki-drawer-loading" role="status"><i aria-hidden="true"></i><span>${esc(text)}</span></div>`}
function wikiDrawerError(e,retryKey,{notFound}={}){
  if(e?.status===404&&notFound)return notFound;
  return `<div class="wiki-drawer-empty" role="alert"><h3>暂时读不到</h3><p>请确认界渡正在运行，稍后再试。知识内容不受影响。</p><button class="secondary" type="button" data-version-retry="${esc(retryKey)}">重试</button>${wikiTechDetails([['错误',String(e?.message||e||'').slice(0,600)],['状态码',e?.status]])}</div>`;
}
const WIKI_VERSION_UPGRADE=`<div class="wiki-drawer-empty"><span class="wiki-drawer-icon" aria-hidden="true">⟲</span><h3>更新后台后就能看版本历史</h3><p>你现在用的界渡后台还没有这个功能。更新到新版后，这里会列出这一页每次改了什么、改了哪几行，以及依据的聊天原文。</p><p class="wiki-muted">现有的知识和原话引用都不受影响。</p><button class="secondary" type="button" data-drawer-close>知道了</button></div>`;
function wikiMiniDiff(text){
  const lines=String(text||'').replace(/\r\n/g,'\n').split('\n').filter(l=>/^[+-]/.test(l)&&!/^(\+\+\+|---)(\s|$)/.test(l)).slice(0,3);
  if(!lines.length){const plain=compactText(text,90);return plain?`<span class="wiki-mini-diff"><span class="ctx">${esc(plain)}</span></span>`:''}
  return `<span class="wiki-mini-diff">${lines.map(l=>`<span class="${l[0]==='+'?'add':'del'}">${l[0]==='+'?'+':'−'} ${esc(compactText(l.slice(1),80)||' ')}</span>`).join('')}</span>`;
}
async function renderWikiVersionList(){
  const {path}=wikiVersionState,seq=++wikiVersionSeq,body=$('#wikiVersionBody'),dialog=$('#wikiVersionDrawer');if(!body)return;
  body.innerHTML=wikiDrawerLoading('正在读取修改记录…');
  try{
    const r=await api('/api/memory/writer/versions?'+new URLSearchParams({target_path:path,limit:'50'}),{ttl:0,force:true,scope:'wiki-versions'});
    if(seq!==wikiVersionSeq||!dialog.open)return;
    const rows=Array.isArray(r?.versions)?r.versions:[];
    if(!rows.length){body.innerHTML=`<div class="wiki-drawer-empty"><span class="wiki-drawer-icon" aria-hidden="true">✦</span><h3>还没有修改记录</h3><p>这一页还没有经过界渡保存过修改。以后每次通过「保存到知识库」改动它，都会记在这里。</p>${wikiTechDetails([['文件',r?.target_path||path]])}</div>`;return}
    const total=Number(r.total)||rows.length;
    body.innerHTML=`<p class="wiki-version-summary">一共改过 ${total} 次${total>rows.length?`，这里显示最近 ${rows.length} 次`:''}。点开任意一次，就能看到改了哪几行。</p><ol class="wiki-version-list">${rows.map((v,i)=>{const reverted=WIKI_VERSION_REVERTED.has(String(v.state||'').toLowerCase());return `<li class="${reverted?'is-reverted':''}"><button class="wiki-version-item" data-version="${esc(v.version)}" type="button"><span class="wiki-version-dot" aria-hidden="true"></span><span class="wiki-version-main"><span class="wiki-version-line"><strong>${esc(wikiVersionAction(v))}</strong>${v.section?`<span class="wiki-version-section">${esc(compactText(v.section,28))}</span>`:''}${i===0&&!reverted?'<em class="wiki-version-tag">最新</em>':''}${reverted?'<em class="wiki-version-tag is-muted">已撤回</em>':''}</span><small>${esc(formatTime(v.at||v.applied_at))}${v.evidence_count?` · 依据 ${Number(v.evidence_count)} 处原话`:''}</small>${v.reason?`<span class="wiki-version-reason">${esc(compactText(v.reason,96))}</span>`:''}${v.diff_preview?wikiMiniDiff(v.diff_preview):''}</span><span class="wiki-version-chevron" aria-hidden="true">›</span></button></li>`}).join('')}</ol>${wikiTechDetails([['文件',r.target_path||path]])}`;
  }catch(e){if(seq!==wikiVersionSeq||isRequestCancelled(e))return;body.innerHTML=wikiDrawerError(e,'list',{notFound:WIKI_VERSION_UPGRADE})}
}
function wikiDiffRows(diff){
  const lines=String(diff||'').replace(/\r\n/g,'\n').split('\n');if(lines.length&&lines[lines.length-1]==='')lines.pop();
  const rows=[];let oldNo=1,newNo=1;
  for(const line of lines){
    if(/^(---|\+\+\+)(\s|$)/.test(line)||/^(diff|index) /.test(line)||line.startsWith('\\'))continue;
    const hunk=line.match(/^@@ -(\d+)(?:,\d+)? \+(\d+)(?:,\d+)? @@\s?(.*)$/);
    if(hunk){oldNo=+hunk[1];newNo=+hunk[2];rows.push({t:'hunk',text:hunk[3]||''});continue}
    if(line[0]==='+')rows.push({t:'add',a:'',b:newNo++,text:line.slice(1)});
    else if(line[0]==='-')rows.push({t:'del',a:oldNo++,b:'',text:line.slice(1)});
    else rows.push({t:'ctx',a:oldNo++,b:newNo++,text:line[0]===' '?line.slice(1):line});
  }
  // 成对的「删一行、加一行」只高亮中间真正变了的字
  for(let i=0;i<rows.length;){
    if(rows[i].t!=='del'){i++;continue}
    let j=i;while(j<rows.length&&rows[j].t==='del')j++;let k=j;while(k<rows.length&&rows[k].t==='add')k++;
    const pairs=Math.min(j-i,k-j);
    for(let n=0;n<pairs;n++){const a=rows[i+n],b=rows[j+n],x=a.text,y=b.text;let p=0;while(p<x.length&&p<y.length&&x[p]===y[p])p++;let s=0;while(s<x.length-p&&s<y.length-p&&x[x.length-1-s]===y[y.length-1-s])s++;
      if(p+s>0&&(x.length-p-s)<x.length*.8&&(y.length-p-s)<y.length*.8){const wrap=t=>esc(t.slice(0,p))+(t.length-p-s>0?'<mark>'+esc(t.slice(p,t.length-s))+'</mark>':'')+esc(t.slice(t.length-s));a.html=wrap(x);b.html=wrap(y)}}
    i=Math.max(k,i+1);
  }
  return rows;
}
function renderWikiDiff(diff){
  const rows=wikiDiffRows(diff);
  if(!rows.some(r=>r.t==='add'||r.t==='del'))return {html:`<p class="wiki-diff-empty">这次修改没有可以逐行对比的文字。</p>`,added:0,removed:0};
  const row=r=>r.t==='hunk'?`<div class="wiki-diff-row is-hunk"><span class="ln"></span><span class="ln"></span><span class="mk"></span><code>${r.text?esc(r.text):'⋯'}</code></div>`:`<div class="wiki-diff-row is-${r.t}"><span class="ln">${r.a}</span><span class="ln">${r.b}</span><span class="mk" aria-hidden="true">${r.t==='add'?'+':r.t==='del'?'−':''}</span><code>${r.html??(esc(r.text)||'&nbsp;')}</code></div>`;
  const out=[];let i=0;
  while(i<rows.length){
    if(rows[i].t!=='ctx'){out.push(row(rows[i]));i++;continue}
    let j=i;while(j<rows.length&&rows[j].t==='ctx')j++;const run=rows.slice(i,j);
    if(run.length>8){out.push(...run.slice(0,3).map(row));out.push(`<button class="wiki-diff-fold" type="button" data-diff-fold>展开 ${run.length-6} 行没改动的内容</button><div class="wiki-diff-hidden" hidden>${run.slice(3,-3).map(row).join('')}</div>`);out.push(...run.slice(-3).map(row))}
    else out.push(...run.map(row));
    i=j;
  }
  return {html:`<div class="wiki-diff" aria-label="改动对比">${out.join('')}</div>`,added:rows.filter(r=>r.t==='add').length,removed:rows.filter(r=>r.t==='del').length};
}
function wikiEvidenceItem(item){
  const o=typeof item==='string'?{quote:item}:(item||{});
  const quote=o.quote||o.text||o.excerpt||o.content||'';const source=o.source_path||o.path||'';
  const label=o.title||o.source_title||o.session_title||(source?String(source).split(/[\\/]/).pop():'')||'聊天原文';
  const time=o.at||o.timestamp||o.created_at;
  return `<figure class="wiki-evidence-item"><blockquote>${quote?esc(quote):'这条依据没存原话'}</blockquote><figcaption><span>${esc(label)}${time?' · '+esc(formatTime(time)):''}</span>${source?`<button class="wiki-text-link" type="button" data-open-source="${esc(source)}">打开完整对话</button>`:''}</figcaption></figure>`;
}
async function renderWikiVersionDetail(version){
  const seq=++wikiVersionSeq,body=$('#wikiVersionBody'),dialog=$('#wikiVersionDrawer');if(!body)return;
  body.innerHTML=`<button class="wiki-drawer-back" type="button" data-version-back>← 全部修改记录</button>`+wikiDrawerLoading('正在打开这次修改…');
  try{
    const v=await api('/api/memory/writer/versions/'+encodeURIComponent(version),{ttl:0,force:true,scope:'wiki-versions'});
    if(seq!==wikiVersionSeq||!dialog.open)return;
    const asSecondary=!!(v.secondary&&v.secondary.target===wikiVersionState.path&&v.target!==wikiVersionState.path);
    const diff=renderWikiDiff(asSecondary?v.secondary.diff:v.diff),evidence=Array.isArray(v.evidence)?v.evidence:[],reverted=WIKI_VERSION_REVERTED.has(String(v.state||'').toLowerCase());
    body.innerHTML=`<button class="wiki-drawer-back" type="button" data-version-back>← 全部修改记录</button>
<section class="wiki-version-head"><div class="wiki-version-line"><strong>${esc(wikiVersionAction(v))}</strong>${v.section?`<span class="wiki-version-section">${esc(v.section)}</span>`:''}${reverted?'<em class="wiki-version-tag is-muted">已撤回</em>':''}</div><small>${esc(formatTime(v.at||v.applied_at))}${v.existed===false?' · 这次新建了这一页':''}</small>${v.reason?`<p>${esc(v.reason)}</p>`:''}</section>
<section class="wiki-diff-block"><div class="wiki-diff-head"><h3>改动对比</h3>${diff.added||diff.removed?`<span class="wiki-diff-stat"><b class="add">+${diff.added}</b><b class="del">−${diff.removed}</b></span><label class="wiki-diff-toggle"><input type="checkbox" id="wikiDiffChangedOnly">只看改动</label>`:''}</div>${diff.html}</section>
${evidence.length?`<section class="wiki-version-evidence"><h3>依据的聊天原文</h3>${evidence.map(wikiEvidenceItem).join('')}</section>`:Number(v.evidence_count)>0?`<p class="wiki-muted">这次修改依据了 ${Number(v.evidence_count)} 处原话，暂时取不到内容。</p>`:''}
${v.can_undo===true?`<section class="wiki-version-undo"><div><strong>不想要这次修改？</strong><p>撤回后，这一页会回到这次修改之前的样子。</p></div><button id="wikiVersionUndo" class="secondary" type="button">撤回这次修改</button></section>`:''}
${wikiTechDetails([['版本号',v.version||version],['文件',asSecondary?v.secondary.target:(v.target||wikiVersionState.path)],['联动文件',asSecondary?v.target:v.secondary?.target],['整理建议编号',v.candidate_id],['状态',v.state],['动作',v.action]])}`;
    $('#wikiVersionUndo')?.addEventListener('click',event=>undoWikiVersion(v,event.currentTarget));
  }catch(e){if(seq!==wikiVersionSeq||isRequestCancelled(e))return;body.innerHTML=`<button class="wiki-drawer-back" type="button" data-version-back>← 全部修改记录</button>`+wikiDrawerError(e,version,{notFound:`<div class="wiki-drawer-empty"><h3>打不开这次修改的详情</h3><p>可能这条记录已经被清理，或者后台还是旧版本。更新后台后就能看到完整的改动对比。</p></div>`})}
}
function wikiConfirm(title,text,confirmLabel){
  return new Promise(resolve=>{const d=document.createElement('dialog');d.className='wiki-confirm';d.innerHTML=`<form method="dialog"><h2>${esc(title)}</h2><p>${esc(text)}</p><div class="dialog-actions"><button value="cancel" class="secondary">先不撤回</button><button value="confirm" class="primary">${esc(confirmLabel)}</button></div></form>`;d.addEventListener('close',()=>{const yes=d.returnValue==='confirm';d.remove();resolve(yes)},{once:true});document.body.append(d);d.showModal();d.querySelector('[value=cancel]').focus()});
}
let wikiUndoPending=false;
async function undoWikiVersion(v,button){
  if(wikiUndoPending||!v?.version)return;
  const yes=await wikiConfirm('撤回这次修改？',`「${wikiVersionState.title||'这一页'}」会回到 ${formatTime(v.at||v.applied_at)} 这次修改之前的样子。`,'撤回这次修改');
  if(!yes)return;
  wikiUndoPending=true;button.disabled=true;button.setAttribute('aria-busy','true');button.textContent='正在撤回…';
  try{
    await apiPost('/api/memory/writer/versions/'+encodeURIComponent(v.version)+'/undo',{owner_confirmed:true,writer_version:v.version});
    showToast('已撤回这次修改');wikiRenderSignature='';wikiIndexState.at=0;if(wikiPageVisible())loadKnowledgeWiki();renderWikiVersionList();window.jieduOrganizeRules?.refresh?.();
  }catch(e){
    if(isRequestCancelled(e))return;
    const msg=wikiUndoErrorText(e);
    if(button.isConnected){button.disabled=false;button.removeAttribute('aria-busy');button.textContent='撤回这次修改';const box=button.closest('.wiki-version-undo');box?.querySelector('.wiki-undo-error')?.remove();box?.insertAdjacentHTML('beforeend',`<p class="wiki-undo-error" role="alert">${esc(msg)}</p>`)}else showToast(msg);
  }finally{wikiUndoPending=false}
}
