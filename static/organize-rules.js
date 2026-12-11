/* 界渡 Phase 3 · 整理知识页的「整理规则」与「最近自动更新」
   - 规则条：低风险局部更新自动合流（开关）、活跃对话冷却（关 / 12 / 24 / 48 小时）、正在静置的对话徽标。
     读：GET /api/wiki/status 里的 policy / cooling_down*；写：POST /api/wiki/policy。
   - 时间轴：GET /api/wiki/auto-merges?limit=20；看改动复用百科的版本抽屉，撤销走
     POST /api/memory/writer/versions/{version}/undo，失败时把后台给的原因原样告诉你。
   旧后台没有这些字段或接口（404）时，对应区块整块不显示，不报错。所有动态字段都经 esc()。 */
(function(){
  const COOLDOWN_CHOICES=[0,12,24,48];
  const state={status:null,policy:null,saving:false,merges:null,mergesError:null,mergesLoading:false,mergesSupported:true,seq:0,mergeSeq:0,undoing:new Set(),errors:new Map()};
  const $=s=>document.querySelector(s);
  const escape=v=>typeof esc==='function'?esc(v):String(v??'').replace(/[&<>"']/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
  const when=v=>typeof formatTime==='function'?formatTime(v):String(v||'');
  function ago(v){
    const t=Date.parse(v);if(!Number.isFinite(t))return v?when(v):'时间未记录';
    const s=Math.max(0,(Date.now()-t)/1000);
    if(s<60)return '刚刚';if(s<3600)return `${Math.floor(s/60)} 分钟前`;if(s<86400)return `${Math.floor(s/3600)} 小时前`;if(s<86400*7)return `${Math.floor(s/86400)} 天前`;
    return when(v);
  }

  /* ---------- 挂载点 ---------- */
  function ensureHosts(){
    const section=$('#memory .organize-suggestions');if(!section)return null;
    let bar=$('#organizeRules');
    if(!bar){bar=document.createElement('div');bar.id='organizeRules';bar.className='organize-rules';bar.hidden=true;bar.setAttribute('aria-label','整理规则');
      const head=section.querySelector('.memory-section-head');head?head.after(bar):section.prepend(bar);
      bar.addEventListener('change',onBarChange);bar.addEventListener('click',onBarClick)}
    let timeline=$('#autoMergeTimeline');
    if(!timeline){timeline=document.createElement('section');timeline.id='autoMergeTimeline';timeline.className='auto-merge-timeline';timeline.hidden=true;timeline.setAttribute('aria-labelledby','autoMergeTitle');
      section.append(timeline);timeline.addEventListener('click',onTimelineClick)}
    return {bar,timeline};
  }

  /* ---------- 规则条 ---------- */
  function renderBar(){
    const hosts=ensureHosts();if(!hosts)return;const {bar}=hosts,policy=state.policy;
    if(!policy){bar.hidden=true;bar.innerHTML='';return}
    const cooling=typeof wikiCoolingOf==='function'?wikiCoolingOf(state.status):{count:0,list:[]};
    const skipped=typeof wikiCountOf==='function'?wikiCountOf(state.status,'skipped_short_shells_count'):0;
    const hours=policy.cooldown_hours,choices=COOLDOWN_CHOICES.includes(hours)?COOLDOWN_CHOICES:[...COOLDOWN_CHOICES,hours].sort((a,b)=>a-b);
    const openList=bar.querySelector('.organize-cooling')?.open===true;
    const busy=state.saving?' aria-busy="true"':'';
    const err=state.errors.get('policy');
    bar.hidden=false;bar.classList.toggle('is-saving',state.saving);
    bar.innerHTML=`<div class="or-row">
  <span class="or-kicker">整理规则</span>
  <label class="or-switch" title="只自动补全已有页面里的个别章节，并留好备份">
    <input type="checkbox" role="switch" data-or-auto${policy.auto_merge_low_risk?' checked':''}${state.saving?' disabled':''}${busy}>
    <span class="or-track" aria-hidden="true"><i></i></span>
    <span class="or-label">低风险局部更新自动合流</span>
  </label>
  <span class="or-sep" aria-hidden="true"></span>
  <div class="or-cooldown" role="radiogroup" aria-label="活跃对话冷却" title="对话最近还在聊时先静置一段时间，再交给 AI 整理">
    <span class="or-label">活跃对话冷却</span>
    <span class="or-seg">${choices.map(h=>`<button type="button" role="radio" aria-checked="${h===hours}" data-or-hours="${h}"${state.saving?' disabled':''}>${h?`${h} 小时`:'不等'}</button>`).join('')}</span>
  </div>
  ${cooling.count>0?`<button type="button" class="or-cooling-badge" data-or-cooling aria-expanded="${openList}"><i aria-hidden="true"></i>${cooling.count} 场活跃对话静置中</button>`:''}
</div>
<p class="or-note">${policy.auto_merge_low_risk?'已开启：只给已有页面补全个别章节的小改动会自动保存并留备份，可在下方撤回；新建、改写、系统规则和有冲突的仍等你拍板。':'开启后，只给已有页面补全个别章节的小改动会自动保存并留备份；新建、改写、系统规则和有冲突的仍等你拍板。'}<span class="or-note-sub"> ${hours>0?`冷却：对话停下 ${hours} 小时后才整理，免得抢跑还在聊的内容`:'冷却已关闭'}${skipped&&policy.filter_short_shells?` · 已跳过 ${skipped} 段只有寒暄的短对话`:''}。</span></p>
${err?`<p class="or-error" role="alert">${escape(err)}</p>`:''}
${cooling.count>0?`<details class="organize-cooling"${openList?' open':''}><summary class="sr-only">正在静置的对话</summary>${typeof wikiCoolingListHtml==='function'?wikiCoolingListHtml(cooling,{hours}):''}</details>`:''}`;
  }
  function onBarClick(event){
    const badge=event.target.closest('[data-or-cooling]');
    if(badge){const box=$('#organizeRules .organize-cooling');if(box){box.open=!box.open;badge.setAttribute('aria-expanded',String(box.open))}return}
    const seg=event.target.closest('[data-or-hours]');
    if(seg&&!seg.disabled){const hours=Number(seg.dataset.orHours);if(state.policy&&hours!==state.policy.cooldown_hours)savePolicy({cooldown_hours:hours})}
  }
  function onBarChange(event){
    if(event.target.matches('[data-or-auto]'))savePolicy({auto_merge_low_risk:event.target.checked});
  }
  async function savePolicy(patch){
    if(state.saving||!state.policy)return;
    const before={...state.policy};let ok=false;state.saving=true;state.errors.delete('policy');state.policy={...state.policy,...patch};renderBar();
    try{
      const r=await apiPost('/api/wiki/policy',patch);
      const next=typeof wikiPolicyOf==='function'?wikiPolicyOf(r?.policy?{policy:r.policy}:r):null;
      state.policy=next||state.policy;
      if(state.status)state.status={...state.status,policy:{...(state.status.policy||{}),...state.policy},...state.policy};
      if(typeof showToast==='function')showToast('auto_merge_low_risk' in patch?(state.policy.auto_merge_low_risk?'已开启低风险局部更新自动合流':'已关闭自动合流，所有建议都会等你确认'):(state.policy.cooldown_hours?`活跃对话会先静置 ${state.policy.cooldown_hours} 小时再整理`:'已关闭冷却，对话保存后就可以整理'));
      if(typeof wikiRenderSignature!=='undefined')wikiRenderSignature='';
      ok=true;
    }catch(e){
      if(typeof isRequestCancelled==='function'&&isRequestCancelled(e))return;
      state.policy=before;
      const reason=typeof protectionMessage==='function'?protectionMessage(e,''):'';
      state.errors.set('policy',e?.status===404?'当前后台还不支持修改整理规则，更新后台后可用。':`规则没改成功${reason&&!/^\s*[{[]/.test(reason)&&reason.length<200?'：'+reason:'，稍后再试一次'}。`);
    }finally{state.saving=false;renderBar();if(ok){renderTimeline();loadStatus()}}
  }

  /* ---------- 最近自动更新 ---------- */
  /* 后端版本列表用 target / at，也兼容 target_path / applied_at / title */
  const mergePath=v=>String(v?.target_path||v?.target||'');
  const mergeAt=v=>String(v?.applied_at||v?.at||'');
  function mergeTitle(v){
    const own=String(v?.title||'').trim();if(own)return own;
    const path=mergePath(v);
    const page=path&&typeof wikiPageByPath==='function'?wikiPageByPath(path):null;
    return String(page?.title||'').trim()||path.split(/[\\/]/).pop().replace(/\.md$/i,'')||'这一页';
  }
  function renderTimeline(){
    const hosts=ensureHosts();if(!hosts)return;const {timeline}=hosts;
    if(!state.mergesSupported){timeline.hidden=true;timeline.innerHTML='';return}
    const head=(meta='')=>`<header class="amt-head"><h3 id="autoMergeTitle">最近自动更新</h3>${meta}</header>`;
    timeline.hidden=false;timeline.classList.remove('is-empty');
    if(state.mergesLoading&&!state.merges){timeline.innerHTML=head()+(typeof skeletonList==='function'?skeletonList(3,{label:'正在读取最近的自动更新…',variant:'is-timeline'}):'<p role="status">正在读取…</p>');return}
    if(state.mergesError&&!state.merges){timeline.innerHTML=head()+`<div class="amt-failed" role="alert"><p>最近的自动更新暂时读不到，已保存的知识不受影响。</p><button type="button" class="secondary" data-amt-retry>重新读取</button></div>`;return}
    const rows=Array.isArray(state.merges)?state.merges:[];
    if(!rows.length){timeline.classList.add('is-empty');timeline.innerHTML=`<p class="amt-empty"><span>最近自动更新</span>${state.policy?.auto_merge_low_risk?'还没有自动保存过修改。之后的小改动会记在这里，随时能撤回。':'还没有自动更新。打开上面的「低风险局部更新自动合流」后，补章节这类小改动会记在这里，随时能撤回。'}</p>`;return}
    const live=rows.filter(v=>!v.undone).length;
    timeline.innerHTML=head(`<span class="amt-meta">最近 ${rows.length} 次${live!==rows.length?` · ${rows.length-live} 次已撤回`:''} · 每次都留了备份</span>`)+
      `<ol class="amt-list">${rows.map(v=>{const id=String(v.version||''),undone=v.undone===true,err=state.errors.get('undo:'+id),busy=state.undoing.has(id);
        return `<li class="amt-item${undone?' is-undone':''}" data-amt-version="${escape(id)}">
  <span class="amt-dot" aria-hidden="true"></span>
  <div class="amt-main">
    <div class="amt-line"><b class="amt-title" title="${escape(mergePath(v))}">${escape(mergeTitle(v))}</b>${v.section?`<span class="amt-section">${escape(v.section)}</span>`:''}${undone?'<em class="amt-tag">已撤回</em>':''}</div>
    ${v.summary||v.reason?`<p class="amt-summary">${escape(v.summary||v.reason)}${v.summary&&v.reason&&v.reason!==v.summary?`<small>${escape(v.reason)}</small>`:''}</p>`:''}
    <time datetime="${escape(mergeAt(v))}" title="${escape(when(mergeAt(v)))}">${escape(ago(mergeAt(v)))}</time>
    ${err?`<p class="amt-error" role="alert">${escape(err)}</p>`:''}
  </div>
  <div class="amt-actions">
    <button type="button" class="amt-btn" data-amt-diff="${escape(id)}"${id?'':' disabled'}>看改动</button>
    ${!undone&&v.can_undo===true?`<button type="button" class="amt-btn is-undo" data-amt-undo="${escape(id)}"${busy?' disabled aria-busy="true"':''}>${busy?'正在撤回…':'撤销'}</button>`:''}
  </div>
</li>`}).join('')}</ol>`;
  }
  async function loadMerges(){
    const seq=++state.mergeSeq;state.mergesLoading=true;state.mergesError=null;if(!state.merges)renderTimeline();
    try{
      const r=await api('/api/wiki/auto-merges?limit=20',{ttl:0,force:true,scope:'organize-rules'});
      if(seq!==state.mergeSeq)return;
      state.merges=(Array.isArray(r?.versions)?r.versions:[]).filter(v=>v&&typeof v==='object').slice(0,20);state.mergesSupported=true;
      const p=typeof wikiPolicyOf==='function'&&r?.policy?wikiPolicyOf({policy:r.policy}):null;if(p&&!state.saving&&!state.policy){state.policy=p;renderBar()}
    }catch(e){
      if(seq!==state.mergeSeq||(typeof isRequestCancelled==='function'&&isRequestCancelled(e)))return;
      if(e?.status===404){state.mergesSupported=false}else state.mergesError=e;
    }finally{if(seq===state.mergeSeq){state.mergesLoading=false;renderTimeline()}}
  }
  function findMerge(id){return (state.merges||[]).find(v=>String(v.version)===id)}
  async function undoMerge(id,button){
    const v=findMerge(id);if(!v||state.undoing.has(id))return;
    const ok=typeof wikiConfirm==='function'?await wikiConfirm('撤回这次自动更新？',`「${mergeTitle(v)}」${v.section?`的「${v.section}」`:''}会回到 ${mergeAt(v)?when(mergeAt(v)):'那次'} 自动更新之前的样子。`,'撤回这次修改'):window.confirm('撤回这次自动更新？');
    if(!ok)return;
    state.undoing.add(id);state.errors.delete('undo:'+id);renderTimeline();
    try{
      await apiPost('/api/memory/writer/versions/'+encodeURIComponent(id)+'/undo',{owner_confirmed:true,writer_version:id});
      v.undone=true;v.can_undo=false;
      if(typeof showToast==='function')showToast(`已撤回「${mergeTitle(v)}」的这次自动更新`);
      if(typeof wikiRenderSignature!=='undefined')wikiRenderSignature='';
      if(typeof wikiPageVisible==='function'&&wikiPageVisible()&&typeof loadKnowledgeWiki==='function')loadKnowledgeWiki(true);
      if(typeof wikiIndexState!=='undefined')wikiIndexState.at=0;
      if(typeof window.loadMemoryCandidates==='function')window.loadMemoryCandidates();else if(typeof loadMemoryCandidates==='function')loadMemoryCandidates();
      loadStatus();loadMerges();
    }catch(e){
      if(typeof isRequestCancelled==='function'&&isRequestCancelled(e))return;
      state.errors.set('undo:'+id,typeof wikiUndoErrorText==='function'?wikiUndoErrorText(e):'撤回没成功，稍后再试一次。');
    }finally{state.undoing.delete(id);renderTimeline()}
  }
  function onTimelineClick(event){
    const diff=event.target.closest('[data-amt-diff]');
    if(diff){const v=findMerge(diff.dataset.amtDiff);if(v&&typeof openWikiVersionDetail==='function')openWikiVersionDetail(mergePath(v),mergeTitle(v),String(v.version));return}
    const undo=event.target.closest('[data-amt-undo]');if(undo&&!undo.disabled){undoMerge(undo.dataset.amtUndo,undo);return}
    if(event.target.closest('[data-amt-retry]'))loadMerges();
  }

  /* ---------- 读状态 ---------- */
  async function loadStatus(){
    const seq=++state.seq;
    try{
      const d=await api('/api/wiki/status',{ttl:0,force:true,scope:'organize-rules'});
      if(seq!==state.seq)return;
      state.status=d&&typeof d==='object'?d:null;
      if(!state.saving)state.policy=typeof wikiPolicyOf==='function'?wikiPolicyOf(state.status):null;
      /* 同一份百科状态顺手喂给共享索引：时间轴的页面标题、阅读器信息条都能直接用 */
      if(state.status&&Array.isArray(state.status.pages)&&typeof wikiIndexState!=='undefined'){wikiIndexState.data=state.status;wikiIndexState.at=Date.now()}
      if(state.merges)renderTimeline();
    }catch(e){
      if(seq!==state.seq||(typeof isRequestCancelled==='function'&&isRequestCancelled(e)))return;
      /* 规则条只是辅助信息：读不到就先不显示，不打扰主流程 */
      if(!state.policy)state.status=null;
    }finally{if(seq===state.seq)renderBar()}
  }
  function load(){if(!ensureHosts())return;loadStatus();loadMerges()}
  window.jieduOrganizeRules={load,refresh:load};
})();
