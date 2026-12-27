/* 界渡 · 故障排查页（第 41 轮 · r1226 透明化）
 * 顶部总览栏 + 重新检查 / 状态卡片网格（首张本机服务，后接各 AI，可按状态筛选）/ 点卡片联动的诊断详情。
 * 所有状态只读 client-state.js：本机服务与右上角「界渡已运行」同一份结果同一句话；AI 状态与首页、「连接 AI」页同源。
 * r1226：详情拆成「AI 连接」与「聊天自动保存」两块各自标状态；直接展示后端真实 last_error（原文与技术详情折叠）；
 * 重新检查时先尝试 POST /api/local-sources/{id}/retry（后端没有这个接口时静默降级为刷新）；
 * 「复制诊断信息给 AI 排查」生成脱敏纯文本摘要（不含知识库正文、路径中的用户名与任何密钥）。 */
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
  let filter='all',selected='service',busy=false,mounted=false,lastGrid='',lastDetail='',lastBar='',retryUnsupported=false;
  const techOpen=new Set();

  /* r1226：补齐后端真实会返回的补存状态（complete / completed_with_issues / importing / paused / needs_review 等），
     已完成的补存不再错显示成「暂时看不出来」 */
  const HIST={not_started:'还没开始',pending:'等着补存',reading:'正在补存',importing:'正在补存',running:'正在补存',in_progress:'正在补存',
    complete:'已经补完',completed:'已经补完',done:'已经补完',completed_with_issues:'补完了，有几条要核对',needs_review:'补完了，有几条要核对',
    paused:'已暂停',failed:'补存没成功',error:'补存没成功',partial:'补了一部分',unknown:'暂时看不出来'};
  const LIVE={paused:'已暂停',stale:'等下一次同步',not_connected:'没有开启',running:'正在自动保存',active:'正在自动保存',automatic:'正在自动保存',watching:'正在自动保存',degraded:'在保存，有几处要看看',error:'保存出错了'};

  function srcOf(k){return (S()?.sources?.sources||[]).find(x=>(x.id||x.source_id)===k)||null}
  function clientOf(k){return (S()?.status?.registered||[]).find(r=>r.client_type===k&&r.status!=='revoked')||null}
  function legacyOf(k){return (S()?.status?.legacy||[]).find(r=>r.configured&&(r.claimed_id===k||r.client_type===k))||null}
  const issueText=x=>typeof x==='string'?x:String(x?.message||x?.detail||x?.reason||x?.summary||x?.code||(x?JSON.stringify(x):''));

  /* 「AI 连接」与「聊天自动保存」分开判三态。后端的 unified_status 是两边合起来的综合状态，这里不能直接用，
     只看各自的原始字段（后端给了 mcp_connected / local_collector_active 时优先用）。 */
  const BROKEN_CFG=new Set(['invalid','unreadable','disabled','mismatch']);
  const part=(state,hint)=>({state,label:state==='ok'?'已连接':state==='warn'?'需处理':'未连接',hint});
  function connPart(k){const s=S(),cl=clientOf(k),lg=legacyOf(k);if(!s?.connection)return part('off','');
    const ev=s.connection(cl,lg),verified=cl&&(cl.connection_read_verified===true||cl.read_verification_current===true);
    if(cl&&cl.installation_state!=='absent'&&(cl.status==='configuration_failed'||(BROKEN_CFG.has(cl.configuration_state)&&!verified)||(cl.configuration_present===true&&cl.configuration_current===false&&!verified)))
      return part('warn',ev.hint||'连接设置出了问题，需要重新连接');
    const ok=typeof cl?.mcp_connected==='boolean'?cl.mcp_connected:s.isConnected(cl,lg,k);
    if(ok)return part('ok',cl?(verified&&cl.last_read_at?'最近读取成功':'连接设置正常'):'现有连接可用');
    if(!cl&&lg?.configured)return part('warn','发现旧连接，需要重新接入');
    if(cl?.installation_state==='absent')return part('off','这台电脑上没找到这个软件');
    return part('off',cl&&s.connectionMode?.(cl)==='local_only'?'AI 本身还没连上界渡，目前只在自动保存聊天':ev.hint||'还没有连接')}
  function savePart(src){if(!src)return part('off','这个 AI 暂时不支持自动保存聊天');
    const s=S(),soft=x=>s?.softIssue?s.softIssue(x):false;
    const active=typeof src.local_collector_active==='boolean'?src.local_collector_active:Boolean(src.participating??src.configured??src.enabled)&&!src.paused&&src.detected!==false&&src.source_detected!==false;
    const unreadable=s?.unreadableReason?.(src)||'',hard=Boolean(unreadable)||src.issue_severity==='hard'||(src.issue_severity!=='soft'&&src.last_error&&!soft(src.last_error))||['error','failed'].includes(src.history?.status)||src.live?.status==='error';
    if(active&&hard)return part('warn',unreadable||'保存聊天时出了点问题');
    if(active)return part('ok','正在自动保存新聊天');
    return part('off',src.paused?'已暂停保存新聊天，存好的都还在':src.detected===false||src.source_detected===false?'这台电脑上没找到它':'还没开始自动保存')}
  function notesOf(src){return src?(S()?.sourceNotes?S().sourceNotes(src):{hard:[...(src.source_issues||[]),...(src.last_error?[src.last_error]:[])],soft:[]}):{hard:[],soft:[]}}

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
  function section(title,part,body){return `<section class="dd-sec" data-tone="${part.state}"><div class="dd-sec-head"><h4>${esc(title)}</h4><em class="dc-pill">${esc(part.label)}</em></div>${body}</section>`}
  function tech(key,list){const id=selected+':'+key;return `<details class="dd-tech" data-tech="${esc(id)}"${techOpen.has(id)?' open':''}><summary>技术详情</summary>${rows(list)}</details>`}
  const code=v=>`<code>${esc(v)}</code>`;
  const actions=extra=>`<div class="dd-actions">${extra||''}<button type="button" class="secondary" data-diag-copy>复制诊断信息给 AI 排查</button></div>`;

  function serviceDetail(c,head){const h=S()?.health||{},vm=h.vector_model||{};
    return head+rows([
      ['运行状态',esc(c.label+(c.sub?'：'+c.sub:''))],
      ['控制台地址',code(location.origin)],
      h.workspace_root&&['知识库位置',code(h.workspace_root)],
      ['AI 连接入口',h.mcp==='ready'?'正常':h.mcp?'还没准备好':'正在确认'],
      ['按意思搜',vm.actual_vector_recall_ready?'可以用了':vm.installation_state==='extension_missing'?'<span class="ext-hint"><span>未安装语义搜索增强包，当前按字词搜</span><button type="button" class="copy-button" data-ext-open="semantic">前往安装扩展包</button></span>':vm.installation_state==='missing'?'还没装好，目前先按字词搜':'还在准备，目前先按字词搜']
    ])+`<p class="dd-note">这里的状态与右上角「${esc(c.label)}」来自同一次检查。</p>`+
    tech('service',[['MCP 入口',code(h.mcp||'—')],['按意思搜',code(`installation_state=${vm.installation_state||'—'} · ready=${vm.actual_vector_recall_ready===true}`)],(h.version||h.app_version)&&['版本',code(h.version||h.app_version)]])+actions()}

  function detailHtml(cards){const c=cards.find(x=>x.key===selected)||cards[0];if(!c)return '';
    const head=`<div class="dd-head" data-tone="${c.state==='down'?'down':c.state}"><span class="dd-dot"></span><div><small>${c.service?'本机':'AI 工具'}</small><h3>${esc(c.name)}</h3></div><em class="dc-pill">${esc(c.label)}</em></div>`;
    if(c.service)return serviceDetail(c,head);
    const k=c.key,cl=clientOf(k),lg=legacyOf(k),src=srcOf(k),live=src?.live||{},hist=src?.history||{};
    const conn=connPart(k),save=savePart(src);
    const conf=cl?S().configurationLabel(cl):lg?'有旧配置':'还没有配置';
    const inst=cl?.installation_state==='present'||src?.detected?'本机已发现':cl?.installation_state==='absent'?'本机没有找到程序':'本机没有发现';
    const connBody=rows([
      ['连接状态',esc(conn.hint||conn.label)],
      ['最近读取',esc(cl?.last_read_at?fullTime(cl.last_read_at):'还没有读取记录')],
      ['连接配置',esc(conf)],
      ['程序',esc(inst)]
    ])+tech('conn',[
      ['连接方式',code('MCP'+(S()?.connectionMode?.(cl)?' · '+S().connectionMode(cl):''))],
      cl&&['配置状态',code(`configuration_state=${cl.configuration_state??'—'} · current=${cl.configuration_current??'—'}`)],
      cl&&['程序状态',code(`installation_state=${cl.installation_state??'—'}`)],
      cl&&['连接记录',code(`status=${cl.status??'—'}`)],
      !cl&&lg&&['旧连接',code('legacy configured')],
      !cl&&!lg&&['连接记录',code('没有注册记录')]
    ]);
    let saveBody;
    if(!src)saveBody=`<p class="dd-note">${esc(save.hint)}</p>`;
    else{
      /* B2-r3：真正的问题放「出了什么问题」，跳过旧缓存、等稳定快照这类局部提示放「小提示」 */
      const notes=notesOf(src),hardIssues=notes.hard.filter(x=>x!==src.last_error),errHard=!!src.last_error&&notes.hard.includes(src.last_error);
      /* 已经有真问题时，小提示不再补「不影响新聊天保存」，免得同一张卡前后打架 */
      const softList=notes.soft.filter(Boolean),unreadable=S()?.unreadableReason?.(src)||'',calm=!unreadable&&!notes.hard.length&&save.state!=='warn';
      const archive=(LIVE[live.status]||'暂时看不出来')+(Number(live.saved_messages)>0?` · 已保存 ${Number(live.saved_messages).toLocaleString('zh-CN')} 条消息`:'')+(live.last_message_at?` · 最近一条 ${fullTime(live.last_message_at)}`:'');
      const errLine=errHard?`<span class="dd-err-say">最近一次保存出错了，原因如下：</span><span class="dd-err">${esc(issueText(src.last_error))}</span>`:'';
      saveBody=rows([
        ['本机聊天记录',unreadable?'找到了，但全部读不出来':src.readable?'可以读取':src.detected?'找到了，但读不到':'没有找到'],
        ['自动保存',esc(archive)],
        ['补存以前的聊天',esc(HIST[hist.status]||'暂时看不出来')],
        errHard&&['出了什么问题',errLine],
        hardIssues.length&&['需要注意',esc(`有 ${hardIssues.length} 处记录要核对`)+`<span class="dd-err">${esc(issueText(hardIssues[0]))}${hardIssues.length>1?esc(` 等 ${hardIssues.length} 条`):''}</span>`],
        softList.length&&['小提示',esc(softList[0]+(softList.length>1?` 等 ${softList.length} 条${calm?'，不影响新聊天保存':''}`:calm?'（不影响新聊天保存）':''))]
      ])+tech('save',[
        ['来源',code(k)],
        ['读取',code(`detected=${src.detected??'—'} · readable=${src.readable??'—'}`)],
        ['自动保存',code(`live.status=${live.status??'—'}`)],
        ['补存',code(`history.status=${hist.status??'—'}`)],
        src.last_error&&['错误原文',`<pre class="dd-raw">${esc(issueText(src.last_error))}</pre>`],
        (src.source_issues||[]).length&&['全部提示',`<pre class="dd-raw">${esc((src.source_issues||[]).map(issueText).join('\n'))}</pre>`]
      ]);
    }
    const act=c.state==='ok'?'查看权限':c.state==='warn'?'去处理':'去连接';
    const retry=src&&save.state==='warn'?`<button type="button" class="secondary" data-diag-retry="${esc(k)}">重试保存</button>`:'';
    return head+section('AI 连接',conn,connBody)+section('聊天自动保存',save,saveBody)+actions(retry+`<button type="button" class="primary" data-go-access="${esc(k)}">${act}</button>`)}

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

  /* ---------- 重试：优先 POST /api/local-sources/{id}/retry，后端没有这个接口（404/405/501）就只刷新状态，不报错 ---------- */
  const errDetail=e=>{const t=String(e?.message||'');try{const j=JSON.parse(t);return String(j.detail||j.message||t)}catch(_){return t}};
  function toast(msg){if(typeof showToast==='function')showToast(msg)}
  async function retrySource(id){
    if(retryUnsupported||typeof apiPost!=='function')return 'skip';
    try{await apiPost('/api/local-sources/'+encodeURIComponent(id)+'/retry',{});return 'ok'}
    catch(e){if([404,405,501].includes(Number(e?.status))){retryUnsupported=true;return 'skip'}
      if(e?.name==='AbortError')return 'skip';return {error:errDetail(e)||'重试没成功'}}}
  /* 「重新检查」：本机服务正常时，先对当前「聊天自动保存」需处理的来源各试一次重试，再统一刷新 */
  function retryTargets(){const all=(S()?.sources?.sources||[]);
    const warn=all.filter(src=>savePart(src).state==='warn').map(src=>src.id||src.source_id).filter(Boolean);
    return selected!=='service'&&warn.includes(selected)?[selected,...warn.filter(x=>x!==selected)]:warn}
  async function recheck(ids){if(busy)return;busy=true;const btn=$('#diagRecheck');if(btn){btn.disabled=true;btn.textContent='正在检查…'}
    try{const svcOk=S()?.serviceState?.(S()?.health)?.state==='ok';
      const list=svcOk?(ids||retryTargets()).slice(0,8):[];
      const results=[];for(const id of list){const r=await retrySource(id);if(r==='skip'&&retryUnsupported)break;results.push([id,r])}
      const failed=results.filter(([,r])=>r&&r.error);
      if(failed.length){const [id,r]=failed[0],name=S()?.names?.[id]||id;toast(`${name} 重试没成功：${r.error.slice(0,120)}`)}
      await S()?.refreshAll()}
    finally{busy=false;if(btn){btn.disabled=false;btn.textContent='重新检查'}render()}}

  /* ---------- 复制诊断信息：脱敏纯文本，绝不放知识库正文、路径里的用户名或任何密钥 ---------- */
  function redact(v){let t=String(v??'');
    const root=S()?.health?.workspace_root;if(root)t=t.split(String(root)).join('<知识库目录>');
    return t.replace(/([A-Za-z]:[\\\/]+(?:Users|Documents and Settings)[\\\/]+)[^\\\/\s"'<>]+/gi,'$1<用户>')
      .replace(/(\/(?:home|Users)\/)[^\/\s"'<>]+/g,'$1<用户>')
      .replace(/\b(?:sk|pk|rk|ghp|gho|ghs|github_pat|xox[abprs])[-_][A-Za-z0-9_\-]{8,}/g,'<已隐藏密钥>')
      .replace(/\b(bearer)\s+[A-Za-z0-9._~+\/\-]+=*/gi,'$1 <已隐藏>')
      .replace(/((?:api[_-]?key|token|secret|password|passwd|passphrase|csrf|authorization|cookie|pairing[_-]?code|recovery[_-]?key)["']?\s*[:=]\s*)["']?[^\s"',;&]+/gi,'$1<已隐藏>')
      .replace(/\b[A-Za-z0-9+\/_\-]{32,}={0,2}/g,'<已隐藏长串>')
      .replace(/[\w.+-]+@[\w-]+\.[\w.-]+/g,'<邮箱>')}
  const clip=(v,n=600)=>{const t=redact(v).replace(/\s+\n/g,'\n').trim();return t.length>n?t.slice(0,n)+'…（已截断）':t};
  function aiSummary(k,name){const cl=clientOf(k),lg=legacyOf(k),src=srcOf(k),conn=connPart(k),save=savePart(src),live=src?.live||{},hist=src?.history||{},out=[];
    out.push(`### ${name}`,`#### AI 连接（MCP）`,`- 状态：${conn.label}${conn.hint?'（'+conn.hint+'）':''}`,
      `- 连接方式：MCP${S()?.connectionMode?.(cl)?' · '+S().connectionMode(cl):''}`,
      `- 连接配置：${cl?S().configurationLabel(cl)+`（configuration_state=${cl.configuration_state??'—'}，current=${cl.configuration_current??'—'}）`:lg?'有旧配置':'还没有配置'}`,
      `- 程序：installation_state=${cl?.installation_state??'—'}${src?`，本机发现=${src.detected??'—'}`:''}`,
      `- 最近读取：${cl?.last_read_at?fullTime(cl.last_read_at):'还没有读取记录'}`,`#### 聊天自动保存`);
    if(!src){out.push('- 这个 AI 暂时不支持自动保存聊天');return {lines:out,conn,save,cl,src}}
    const notes=notesOf(src);
    out.push(`- 状态：${save.label}${save.hint?'（'+save.hint+'）':''}`,`- 本机聊天记录：detected=${src.detected??'—'}，readable=${src.readable??'—'}`,
      `- 自动保存：${LIVE[live.status]||'暂时看不出来'}（live.status=${live.status??'—'}${Number(live.saved_messages)>0?`，已保存 ${Number(live.saved_messages)} 条`:''}${live.last_message_at?`，最近一条 ${fullTime(live.last_message_at)}`:''}）`,
      `- 补存以前的聊天：${HIST[hist.status]||'暂时看不出来'}（history.status=${hist.status??'—'}）`);
    if(src.last_error)out.push(`- 最近错误原文（${notes.hard.includes(src.last_error)?'按真实错误处理':'按局部提示处理'}）：`,'```',clip(issueText(src.last_error)),'```');
    const issues=(src.source_issues||[]).map(issueText).filter(Boolean);
    if(issues.length)out.push(`- 其他提示（共 ${issues.length} 条，最多列 3 条）：`,...issues.slice(0,3).map(x=>'  - '+clip(x,240)));
    return {lines:out,conn,save,cl,src,notes}}
  function suggestions(svc,info,name){const s=[],h=S()?.health||{};
    if(svc.state!=='ok')s.push('本机服务没有正常响应：确认界渡是否在运行，必要时重启界渡后再点「重新检查」。');
    if(h.mcp&&h.mcp!=='ready')s.push(`AI 连接入口（MCP）还没准备好（mcp=${h.mcp}）：稍等片刻再检查，持续如此请重启界渡。`);
    if(info){const {conn,save,cl,src,notes}=info;
      if(cl?.installation_state==='absent')s.push(`这台电脑上没找到 ${name} 程序：确认是否已安装、是否装在了别的位置。`);
      else if(conn.state==='warn')s.push(`${name} 的连接配置需要处理：去「连接 AI」页重新生成并写入连接配置。`);
      else if(conn.state==='off'&&cl)s.push(`${name} 已登记但还没有读取记录：在 ${name} 里实际调用一次界渡的工具，确认配置被加载。`);
      if(src&&src.detected&&src.readable===false)s.push(`能找到 ${name} 的本机聊天记录但读不到：检查文件是否被 ${name} 占用或缺少读取权限，可先关闭 ${name} 再重试。`);
      if(src?.last_error&&notes?.hard.includes(src.last_error)){const e=issueText(src.last_error);
        if(/lock|锁|占用|busy/i.test(e))s.push(`错误提到文件被锁或被占用：先关闭 ${name}，再点「重试保存」。`);
        else if(/permission|权限|denied|拒绝/i.test(e))s.push('错误提到权限不足：确认界渡与该 AI 由同一个 Windows 账户运行。');
        else if(/corrupt|malformed|损坏|无法打开数据库/i.test(e))s.push(`错误提到数据损坏或格式异常：先备份 ${name} 的本机数据，再确认是否是 ${name} 升级后格式变化。`);
        else s.push('请根据上面的「最近错误原文」排查，可先点「重试保存」看是否复现。')}
      if(save.state==='off'&&src?.paused)s.push('聊天自动保存处于暂停状态：如需继续保存，在「聊天记录」页恢复。');
      if(['failed','error'].includes(src?.history?.status))s.push('补存以前的聊天没成功：可在「聊天记录」页重新发起补存。')}
    if(!s.length)s.push('没有发现明显问题；如仍有异常，请描述具体现象和出现时间。');
    return s}
  function buildReport(){const s=S(),h=s?.health||{},vm=h.vector_model||{},cards=[serviceCard(),...aiCards()],svc=cards[0],ais=cards.slice(1);
    const n=g=>ais.filter(x=>x.group===g).length,out=[];
    out.push('# 界渡故障诊断摘要','（由界渡「故障排查」页生成；已脱敏：不含知识库正文、路径中的用户名、连接密码或任何密钥）','',
      `- 生成时间：${fullTime(Date.now())}`,(h.version||h.app_version)?`- 界渡版本：${redact(h.version||h.app_version)}`:null,
      s?.healthAt?`- 最近一次状态检查：${fullTime(Math.max(s.healthAt,s.at||0))}`:null,'','## 本机服务',
      `- 运行状态：${svc.label}${svc.sub?'（'+redact(svc.sub)+'）':''}`,`- AI 连接入口（MCP）：${h.mcp||'未知'}`,
      `- 按意思搜：${vm.actual_vector_recall_ready?'可用':vm.installation_state==='extension_missing'?'未安装语义搜索增强包，当前按字词搜（installation_state=extension_missing）':`未就绪（installation_state=${vm.installation_state||'—'}）`}`,
      `- 知识库位置：${h.workspace_root?'已设置（路径已隐藏）':'未读取到'}`,'','## 总览',
      `- ${n('ok')} 个已连接 · ${n('warn')} 个需处理 · ${n('off')} 个未连接`);
    const warnList=ais.filter(x=>x.group==='warn');if(warnList.length)out.push(`- 需处理：${warnList.map(x=>x.name).join('、')}`);
    const sel=ais.find(x=>x.key===selected),info=sel?aiSummary(sel.key,sel.name):null;
    if(info)out.push('',`## 当前选中的 AI 工具`,...info.lines);
    const others=warnList.filter(x=>x.key!==selected).slice(0,4);
    if(others.length){out.push('','## 其他需处理的 AI 工具');others.forEach(x=>out.push(...aiSummary(x.key,x.name).lines))}
    out.push('','## 建议排查点',...suggestions(svc,info,sel?.name).map((x,i)=>`${i+1}. ${x}`));
    return out.filter(x=>x!=null).join('\n').replace(/\n{3,}/g,'\n\n')}
  async function copyText(text){
    try{if(navigator.clipboard?.writeText){await navigator.clipboard.writeText(text);return true}}catch(_){}
    try{const ta=document.createElement('textarea');ta.value=text;ta.setAttribute('readonly','');ta.style.cssText='position:fixed;left:-9999px;top:0;opacity:0';document.body.append(ta);ta.select();const ok=document.execCommand('copy');ta.remove();return ok}catch(_){return false}}
  async function copyReport(btn){const text=buildReport(),ok=await copyText(text);
    if(ok){if(btn){const old=btn.textContent;btn.textContent='已复制，可直接粘贴给 AI';btn.disabled=true;setTimeout(()=>{btn.textContent=old;btn.disabled=false},1800)}toast('诊断信息已复制（已脱敏）')}
    else toast('复制没成功：浏览器没有允许写入剪贴板，请稍后再试')}

  function mount(){if(mounted)return;const page=$('#troubleshooting');if(!page)return;mounted=true;
    const root=document.createElement('div');root.id='diagRoot';root.className='diag';
    root.innerHTML=`<section class="diag-bar" id="diagBar" aria-live="polite"><span class="db-dot" aria-hidden="true"></span><div class="db-text"><b id="diagTitle"><i class="jd-bar db-bar"></i></b><small id="diagSub"><i class="jd-bar db-bar short"></i></small></div><div class="db-side"><small id="diagAt"></small><button type="button" class="primary" id="diagRecheck">重新检查</button></div></section>
      <div class="diag-filters" id="diagFilters" role="group" aria-label="按状态筛选"></div>
      <div class="diag-body"><div><div class="diag-grid" id="diagGrid">${skelCards()}</div><p class="diag-empty" id="diagEmpty" hidden>这个分类下暂时没有项目</p></div><aside class="diag-detail is-loading" id="diagDetail" aria-live="polite"><div class="dd-skel jd-skel" aria-hidden="true"><i></i><i></i><i></i><i></i><i></i></div></aside></div>`;
    page.prepend(root);
    root.addEventListener('click',e=>{const card=e.target.closest('.diag-card[data-key]');if(card){selected=card.dataset.key;lastGrid='';render();if(matchMedia('(max-width:1100px)').matches)$('#diagDetail').scrollIntoView({behavior:'smooth',block:'start'});return}
      const chip=e.target.closest('[data-filter]');if(chip){filter=chip.dataset.filter;lastBar='';lastGrid='';render();return}
      if(e.target.closest('#diagRecheck'))return recheck();
      const retry=e.target.closest('[data-diag-retry]');if(retry)return recheck([retry.dataset.diagRetry]);
      const copy=e.target.closest('[data-diag-copy]');if(copy)return copyReport(copy);
      const go=e.target.closest('[data-go-access]');if(go){const k=go.dataset.goAccess;try{clientAccessSelected='preset:'+k}catch(_){}window.switchPage?.('access')}});
    /* 技术详情的展开状态跨重绘保留（toggle 不冒泡，用捕获） */
    root.addEventListener('toggle',e=>{const d=e.target;if(!d?.matches?.('details.dd-tech'))return;const id=d.dataset.tech;if(d.open)techOpen.add(id);else techOpen.delete(id);lastDetail=''},true);
    ['jiedu:ai-state','jiedu:ai-data','jiedu:health'].forEach(ev=>addEventListener(ev,()=>{if($('#troubleshooting.active'))render()}));
    render()}

  window.jieduDiag={load(){mount();render();return recheck([])},select(k){mount();selected=k;filter='all';lastBar='';lastGrid='';render()},report:buildReport};
  if(document.readyState==='loading')document.addEventListener('DOMContentLoaded',mount);else mount();
})();
