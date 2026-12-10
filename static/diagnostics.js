/* 界渡 · 故障排查页（第 41 轮）
 * 顶部总览栏 + 重新检查 / 状态卡片网格（首张本机服务，后接各 AI，可按状态筛选）/ 点卡片联动的诊断详情。
 * 所有状态只读 client-state.js：本机服务与右上角「界渡已运行」同一份结果同一句话；AI 状态与首页、「连接 AI」页同源。 */
(function(){
  'use strict';
  const $=(s,r=document)=>r.querySelector(s);
  const esc=v=>String(v??'').replace(/[&<>"]/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;'}[c]));
  const p2=n=>String(n).padStart(2,'0');
  const fullTime=v=>{const d=new Date(v);if(!v||isNaN(d))return '';return `${d.getFullYear()}年${d.getMonth()+1}月${d.getDate()}日 ${p2(d.getHours())}:${p2(d.getMinutes())}`};
  const S=()=>window.jieduAiState;
  /* B2：状态统一三态——已连接 / 未连接 / 需处理（本机服务连不上也算需处理） */
  const FILTERS=[['all','全部'],['ok','已连接'],['warn','需处理'],['off','未连接']];
  const groupOf=st=>st==='down'||st==='warn'?'warn':st==='ok'?'ok':'off';
  let filter='all',selected='service',busy=false,mounted=false,lastGrid='',lastDetail='',lastBar='';

  const HIST={not_started:'还没开始',running:'正在补存',in_progress:'正在补存',completed:'已经补完',done:'已经补完',failed:'补存没成功',partial:'补了一部分',unknown:'暂时看不出来'};
  const LIVE={paused:'已暂停',stale:'等下一次同步',not_connected:'没有开启',running:'正在自动保存',active:'正在自动保存',automatic:'正在自动保存',watching:'正在自动保存',degraded:'在保存，有几处要看看',error:'保存出错了'};

  function srcOf(k){return (S()?.sources?.sources||[]).find(x=>(x.id||x.source_id)===k)||null}
  function clientOf(k){return (S()?.status?.registered||[]).find(r=>r.client_type===k&&r.status!=='revoked')||null}
  function legacyOf(k){return (S()?.status?.legacy||[]).find(r=>r.configured&&(r.claimed_id===k||r.client_type===k))||null}

  function aiCards(){return (S()?.list||[]).map(a=>{const c=clientOf(a.key);
    const state=a.state==='ok'||a.state==='warn'?a.state:'off';
    const sub=state==='ok'&&c?.last_read_at?'最近读取 '+fullTime(c.last_read_at):a.hint;
    return {key:a.key,name:a.label,state,label:a.statusLabel,sub,group:groupOf(state)}})}
  function serviceCard(){const st=S()?.serviceState(S()?.health)||{state:'warn',text:'正在连接',note:''};return {key:'service',name:'本机服务',state:st.state,label:st.text,sub:st.note,group:groupOf(st.state),service:true}}

  function cardHtml(c){return `<button type="button" class="diag-card${c.service?' is-service':''}" data-key="${c.key}" data-tone="${c.state==='down'?'down':c.state}" aria-pressed="${c.key===selected}"${filter!=='all'&&c.group!==filter?' hidden':''}>
    <span class="dc-top"><b>${esc(c.name)}</b><em class="dc-pill">${esc(c.label)}</em></span><small>${esc(c.sub)}</small></button>`}
  /* r47：骨架统一用全站 .jd-skel / .jd-bar 写法 */
  const skelCards=()=>Array.from({length:10},()=>`<div class="diag-card is-skel jd-skel" aria-hidden="true"><i></i><i></i></div>`).join('');

  function rows(list){return `<dl class="dd-rows">${list.filter(Boolean).map(([k,v])=>`<div><dt>${esc(k)}</dt><dd>${v}</dd></div>`).join('')}</dl>`}
  function detailHtml(cards){const c=cards.find(x=>x.key===selected)||cards[0];if(!c)return '';
    const head=`<div class="dd-head" data-tone="${c.state==='down'?'down':c.state}"><span class="dd-dot"></span><div><small>${c.service?'本机':'AI 工具'}</small><h3>${esc(c.name)}</h3></div><em class="dc-pill">${esc(c.label)}</em></div>`;
    if(c.service){const h=S()?.health||{},vm=h.vector_model||{};
      return head+rows([
        ['运行状态',esc(c.label+(c.sub?'：'+c.sub:''))],
        ['控制台地址',`<code>${esc(location.origin)}</code>`],
        h.workspace_root&&['知识库位置',`<code>${esc(h.workspace_root)}</code>`],
        ['AI 连接入口',h.mcp==='ready'?'正常':h.mcp?'还没准备好':'正在确认'],
        ['按意思搜',vm.actual_vector_recall_ready?'可以用了':vm.installation_state==='missing'?'还没装好，目前先按字词搜':'还在准备，目前先按字词搜']
      ])+`<p class="dd-note">这里的状态与右上角「${esc(c.label)}」来自同一次检查。</p>`}
    const k=c.key,cl=clientOf(k),lg=legacyOf(k),src=srcOf(k),live=src?.live||{},hist=src?.history||{};
    const conn=c.sub;
    const conf=cl?S().configurationLabel(cl):lg?'有旧配置':'还没有配置';
    const inst=cl?.installation_state==='present'||src?.detected?'本机已发现':cl?.installation_state==='absent'?'本机没有找到程序':'本机没有发现';
    /* B2-r3：真正的问题放「需要注意」，跳过旧缓存、等稳定快照这类局部提示放「小提示」，不把这个 AI 标黄 */
    const notes=src?(S().sourceNotes?S().sourceNotes(src):{hard:[...(src.source_issues||[]),...(src.last_error?[src.last_error]:[])],soft:[]}):{hard:[],soft:[]};
    const issues=notes.hard.filter(x=>x!==src?.last_error).length,hardError=c.state!=='ok'&&notes.hard.includes(src?.last_error);
    const softList=[...notes.soft,...(c.state==='ok'&&notes.hard.includes(src?.last_error)?[String(src.last_error)]:[])].filter(Boolean);
    const archive=src?(LIVE[live.status]||'暂时看不出来')+(Number(live.saved_messages)>0?` · 已保存 ${Number(live.saved_messages).toLocaleString('zh-CN')} 条消息`:'')+(live.last_message_at?` · 最近一条 ${fullTime(live.last_message_at)}`:''):'这个 AI 暂时不支持自动保存聊天';
    const act=c.state==='ok'?'查看权限':c.state==='warn'?'去处理':'去连接';
    return head+rows([
      ['连接状态',esc(conn)],
      ['最近读取',esc(cl?.last_read_at?fullTime(cl.last_read_at):'还没有读取记录')],
      ['连接配置',esc(conf)],
      ['程序',esc(inst)],
      src&&['本机聊天记录',src.readable?'可以读取':src.detected?'找到了，但读不到':'没有找到'],
      src&&['聊天自动保存',esc(archive)],
      src&&['补存以前的聊天',esc(HIST[hist.status]||'暂时看不出来')],
      (issues||hardError)&&['需要注意',esc(issues?`有 ${issues} 处记录要核对，去「聊天记录」看看`:'最近一次保存出错了，点「重新检查」再试一次')],
      softList.length&&['小提示',esc(softList[0]+(softList.length>1?` 等 ${softList.length} 条，不影响新聊天保存`:'（不影响新聊天保存）'))]
    ])+`<div class="dd-actions"><button type="button" class="primary" data-go-access="${k}">${act}</button></div>`}

  function barHtml(cards){const svc=cards[0],ais=cards.slice(1),n=g=>ais.filter(x=>x.group===g).length,tone=svc.state!=='ok'||n('warn')?'warn':'ok';
    const title=svc.state!=='ok'?svc.label:n('warn')?`${n('warn')} 个 AI 需处理`:'一切正常';
    const sub=`本机服务${svc.state==='ok'?'正常':svc.label} · ${n('ok')} 个已连接 · ${n('warn')} 个需处理 · ${n('off')} 个未连接`;
    return {tone,title,sub,filters:FILTERS.map(([f,t])=>{const cnt=f==='all'?cards.length:cards.filter(x=>x.group===f).length;return `<button type="button" class="diag-chip" data-filter="${f}" aria-pressed="${filter===f}">${t}<span aria-label="${cnt} 项">${cnt}</span></button>`}).join('')}}

  function render(){const root=$('#diagRoot');if(!root)return;const ready=S()?.ready&&S()?.health;
    const grid=$('#diagGrid',root),detail=$('#diagDetail',root);
    if(!ready){if(!grid.querySelector('.is-skel'))grid.innerHTML=skelCards();detail.classList.add('is-loading');return}
    const cards=[serviceCard(),...aiCards()];if(!cards.some(c=>c.key===selected))selected='service';
    const b=barHtml(cards),barSig=JSON.stringify(b);
    if(barSig!==lastBar){lastBar=barSig;const bar=$('#diagBar',root);bar.dataset.tone=b.tone;$('#diagTitle',root).textContent=b.title;$('#diagSub',root).textContent=b.sub;$('#diagFilters',root).innerHTML=b.filters}
    const checked=$('#diagAt',root),checkedText=S().healthAt?'最近检查 '+fullTime(Math.max(S().healthAt,S().at||0)):'';
    if(checked.textContent!==checkedText)checked.textContent=checkedText;
    const g=cards.map(cardHtml).join('');if(g!==lastGrid){lastGrid=g;grid.innerHTML=g}
    const d=detailHtml(cards);if(d!==lastDetail){lastDetail=d;detail.innerHTML=d}detail.classList.remove('is-loading');
    const empty=!cards.some(c=>filter==='all'||c.group===filter);$('#diagEmpty',root).hidden=!empty}

  async function recheck(){if(busy)return;busy=true;const btn=$('#diagRecheck');if(btn){btn.disabled=true;btn.textContent='正在检查…'}
    try{await S()?.refreshAll()}finally{busy=false;if(btn){btn.disabled=false;btn.textContent='重新检查'}render()}}

  function mount(){if(mounted)return;const page=$('#troubleshooting');if(!page)return;mounted=true;
    const root=document.createElement('div');root.id='diagRoot';root.className='diag';
    root.innerHTML=`<section class="diag-bar" id="diagBar" aria-live="polite"><span class="db-dot" aria-hidden="true"></span><div class="db-text"><b id="diagTitle"><i class="jd-bar db-bar"></i></b><small id="diagSub"><i class="jd-bar db-bar short"></i></small></div><div class="db-side"><small id="diagAt"></small><button type="button" class="primary" id="diagRecheck">重新检查</button></div></section>
      <div class="diag-filters" id="diagFilters" role="group" aria-label="按状态筛选"></div>
      <div class="diag-body"><div><div class="diag-grid" id="diagGrid">${skelCards()}</div><p class="diag-empty" id="diagEmpty" hidden>这个分类下暂时没有项目</p></div><aside class="diag-detail is-loading" id="diagDetail" aria-live="polite"><div class="dd-skel jd-skel" aria-hidden="true"><i></i><i></i><i></i><i></i><i></i></div></aside></div>`;
    page.prepend(root);
    root.addEventListener('click',e=>{const card=e.target.closest('.diag-card[data-key]');if(card){selected=card.dataset.key;lastGrid='';render();if(matchMedia('(max-width:1100px)').matches)$('#diagDetail').scrollIntoView({behavior:'smooth',block:'start'});return}
      const chip=e.target.closest('[data-filter]');if(chip){filter=chip.dataset.filter;lastBar='';lastGrid='';render();return}
      if(e.target.closest('#diagRecheck'))return recheck();
      const go=e.target.closest('[data-go-access]');if(go){const k=go.dataset.goAccess;try{clientAccessSelected='preset:'+k}catch(_){}window.switchPage?.('access')}});
    ['jiedu:ai-state','jiedu:ai-data','jiedu:health'].forEach(ev=>addEventListener(ev,()=>{if($('#troubleshooting.active'))render()}));
    render()}

  window.jieduDiag={load(){mount();render();return recheck()},select(k){mount();selected=k;filter='all';lastBar='';lastGrid='';render()}};
  if(document.readyState==='loading')document.addEventListener('DOMContentLoaded',mount);else mount();
})();
