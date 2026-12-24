/* 界渡 · AI 客户端连接状态的唯一来源（第 39 轮）
 * 首页双盘、设置页胶囊标签、「连接 AI」页客户端卡片都从这里取状态，判定规则只写这一份。
 * 数据：/api/client-access/status（「连接 AI」页同一个接口）+ /api/local-sources/status（本机已发现 + 自动保存聊天状态，和 MCP 连接合成每个工具的综合三态）。
 * 任何地方读到这两个接口（「连接 AI」页 5 秒轮询、首页刷新、这里自己的轮询），都会在同一刻广播 jiedu:ai-state，
 * 订阅方立即重绘，所以两边不会出现一边新一边旧。 */
(function(){
  'use strict';
  const NAMES={antigravity:'Antigravity',codex:'Codex',hermes:'Hermes',dsh:'DSH',claude:'Claude',cursor:'Cursor',workbuddy:'WorkBuddy',opencode:'OpenCode',zcode:'ZCode',kimi:'Kimi Work'};
  const ORDER=Object.keys(NAMES);
  const CONFIG_LABEL={bundle_prepared:'扩展包已准备',disabled:'配置已停用',unreadable:'配置无法核对',invalid:'配置格式需检查',missing:'配置未检出',mismatch:'配置不匹配'};
  const REPAIR_STATES=new Set(['disabled','unreadable','invalid','mismatch']);
  function configurationLabel(client){
    return CONFIG_LABEL[client.configuration_state]||(client.configuration_present===false?'配置未检出':
      client.configuration_current===true?'配置有效':client.configuration_current===false?'配置需检查':'配置待核对');
  }
  function connection(client,legacy,source){
    const result=(state,label,hint)=>({state,label,hint});
    if(client?.status==='revoked')return result('off','已撤销','该连接已撤销');
    if(client?.installation_state==='absent')return result('off','未接入','本机没有找到程序');
    if(!client)return legacy?.configured?result('warn','需处理','发现旧连接，需要重新接入'):
      result('off','未接入',source?.detected?'本机已发现，还没有配置':'本机没有发现');
    const config=configurationLabel(client);
    if(client.configuration_present===false||client.configuration_state==='missing')return result('off','未接入',config);
    if(REPAIR_STATES.has(client.configuration_state)||client.status==='configuration_failed'||
        (client.configuration_current===false&&client.configuration_present===true))return result('warn','需处理',config);
    if(['antigravity','claude'].includes(client.client_type)&&client.configuration_current===true&&(client.connection_read_verified===true||client.read_verification_current===true))return result('ok','已连接','已通过当前配置读取验证');
    if(client.configuration_state==='bundle_prepared')return result('idle',config,'在客户端安装并启用扩展后，请实际读取一次');
    if(client.read_verification_current===true&&client.configuration_current!==false)return result('ok','最近读取成功','当前权限下已验证实际读取');
    return result('idle',config,client.configuration_current===true?'已配置，等待第一次读取验证':'等待核对连接配置');
  }
  function isConnected(client,legacy,kind=client?.client_type){
    const evidence=connection(client,legacy);
    if(kind==='antigravity'||kind==='claude')return !!client&&client.configuration_current===true&&
      (evidence.state==='ok')&&(client.connection_read_verified===true||client.read_verification_current===true);
    /* 旧连接记录只有在程序还在、配置也还在时才算连着；卸载了软件的历史记录一律不算 */
    if(!client)return !!legacy?.configured&&legacy.public_access_unchanged!==false&&legacy.installation_state!=='absent'&&legacy.configuration_present!==false;
    return evidence.state==='ok'||(evidence.state==='idle'&&client.configuration_current===true&&client.configuration_state!=='bundle_prepared');
  }
  function recentRead(client){return client?.read_verification_current===true&&connection(client).state==='ok'}
  /* B2：全站连接 / 来源状态统一成三态——已连接 / 未连接 / 需处理。
     后端返回 unified_status / unified_label / unified_hint 时直接用；旧后台没有这些字段时按同样的三态兜底：
     正常连上 → 已连接；没接上（包括暂停、本机没找到）→ 未连接；只有真出错（配置损坏、保存出错）才算需处理。 */
  const UNIFIED={connected:{state:'ok',label:'已连接'},disconnected:{state:'off',label:'未连接'},attention:{state:'warn',label:'需处理'}};
  /* B2-r4：后端 compute_unified_status 新增 connection_mode（mcp_and_local / mcp_only / local_only / none）。
     local_only = AI 本身没连上界渡、只有本机聊天自动保存在跑：诚实地标成中性的「仅存聊天」，
     状态仍按「未连接」算（不计入已连接、不解锁权限面板），绝不显示绿色「已连接」。 */
  const LOCAL_ONLY_HINT='本机聊天自动保存中（未连接 AI）';
  const localOnly=hint=>({status:'disconnected',state:'local',label:'仅存聊天',hint:hint||LOCAL_ONLY_HINT,localOnly:true});
  function connectionMode(item){if(!item)return '';if(item.connection_mode)return String(item.connection_mode);if(item.mcp_connected===false&&item.local_collector_active===true)return 'local_only';return ''}
  function unifiedFrom(item){
    const u=item&&UNIFIED[item.unified_status];if(!u)return null;
    if(item.unified_status!=='attention'&&(connectionMode(item)==='local_only'||/仅保存聊天|仅存聊天/.test(item.unified_label||'')))return localOnly(item.unified_hint);
    return {status:item.unified_status,state:u.state,label:item.unified_label||u.label,hint:item.unified_hint||''};
  }
  const make=(status,hint)=>({status,state:UNIFIED[status].state,label:UNIFIED[status].label,hint:hint||''});
  const BROKEN_CONFIG=new Set(['invalid','unreadable']);
  function unifiedClient(client,legacy,kind=client?.client_type){
    const direct=unifiedFrom(client);if(direct)return direct;
    const evidence=connection(client,legacy);
    if(isConnected(client,legacy,kind))return make('connected',client?(recentRead(client)&&client.last_read_at?'最近读取成功':'连接设置正常'):'现有连接可用');
    /* 软件已经卸载、或连接已删除的旧记录：就是未连接，不因为残留的坏配置被标成需处理 */
    if(client&&(client.installation_state==='absent'||client.status==='revoked'))return make('disconnected',client.status==='revoked'?'这个连接已删除':'这台电脑上没找到这个软件');
    if(client&&(client.status==='configuration_failed'||BROKEN_CONFIG.has(client.configuration_state)))return make('attention',evidence.hint||'连接设置出了问题，需要重新连接');
    return make('disconnected',client?.status==='revoked'?'这个连接已删除':evidence.hint);
  }
  /* B2-r3：本机自动保存里的「局部提示」（跳过几条读不出的旧缓存、等来源写完再读稳定快照……）不算故障，
     只在「本机聊天自动保存」那一栏温和地提一句；真正的保存出错才让整个工具变成需处理。 */
  const EXPLICIT_SOFT_TEXT=/等待稳定快照|原归档保留|有来源尚未核验|仅已确认可读|其余正常消息已保留|已先跳过|部分源消息需核对|来源有改写或分叉/;
  const FATAL_HARD_TEXT=/statecorrupterror|malformed|permissionerror|traceback|数据库损坏|无法打开数据库|崩溃|已停止/i;
  const SOFT_TEXT=/跳过|等待|稳定|快照|旧缓存|稍后|暂缓|不完整|部分|skip|wait|snapshot|stale|pending|partial/i;
  const SOFT_LEVEL=new Set(['info','notice','hint','note','partial','skipped','waiting','pending','debug','soft']);
  const HARD_LEVEL=new Set(['error','critical','fatal','failed','failure','hard']);
  const HARD_TEXT=/失败|错误|出错|拒绝|无法|损坏|被锁|权限|error|fail|denied|locked|corrupt|permission/i;
  const issueText=x=>typeof x==='string'?x:String(x?.message||x?.detail||x?.reason||x?.summary||x?.code||'');
  /* 「全部读不出来」和「格式升级了」是真故障：哪怕同一句里还带着「原归档保留」「旧缓存」这类温和字眼，也不能当小提示。
     只有部分读不出来（部分 / 其余 / 仅已确认可读）时不算，照旧温和提示；「均」常用来说其中一部分，同样先看有没有这些字眼。 */
  const ALL_UNREADABLE_TEXT=/(?:全部|所有|均)[^，。；;]{0,12}(?:不可读|读不出|无法读取|无法解码|解码失败)/;
  const FORMAT_CHANGED_TEXT=/(?:版本|格式)[^，。；;]{0,8}(?:已升级|已变更|已变化|不兼容|不受支持|不支持)/;
  const NOT_ALL_TEXT=/并非全部|并非所有|不是全部/,PARTIAL_TEXT=/部分|其余|仅已确认可读/;
  const unreadableText=text=>{if(NOT_ALL_TEXT.test(text))return false;const partial=PARTIAL_TEXT.test(text);return ALL_UNREADABLE_TEXT.test(text)&&!(partial&&text.includes('均'))||FORMAT_CHANGED_TEXT.test(text)&&!partial};
  /* 来源当前一条都读不出来时返回一句原因，否则返回空串。计数在单卡接口里放在 history 下，两处都认；没给会话列表就不猜。 */
  function unreadableReason(source){
    if(!source)return '';
    const errors=Number(source.current_decode_errors??source.history?.current_decode_errors)||0,none=Array.isArray(source.current_session_ids)&&!source.current_session_ids.length;
    if(errors>0&&none)return `本机 ${errors} 条聊天缓存全部读不出来，可能是软件升级后换了格式`;
    const texts=[source.last_error,...(Array.isArray(source.source_issues)?source.source_issues:[])].map(x=>x?issueText(x):'');
    return texts.some(unreadableText)?'本机聊天缓存读不出来，可能是软件升级后换了格式':'';
  }
  function softIssue(x){
    if(!x)return true;
    if(unreadableText(issueText(x)))return false;
    if(typeof x==='object'){const level=String(x.severity||x.level||x.kind||'').toLowerCase();if(SOFT_LEVEL.has(level))return true;if(HARD_LEVEL.has(level))return false}
    const text=issueText(x);
    if(FATAL_HARD_TEXT.test(text))return false;
    if(EXPLICIT_SOFT_TEXT.test(text))return true;
    return SOFT_TEXT.test(text)&&!HARD_TEXT.test(text);
  }
  function sourceNotes(source){
    const issues=Array.isArray(source?.source_issues)?source.source_issues:[];
    const hard=[],soft=[];
    issues.forEach(x=>{if(softIssue(x)){const t=issueText(x);if(t)soft.push(t)}else hard.push(x)});
    const unreadable=unreadableReason(source);
    if(unreadable)hard.push(unreadable);
    if(source?.last_error){
      const errIsSoft=!unreadableText(issueText(source.last_error))&&(source.issue_severity==='soft'||(source.issue_severity!=='hard'&&softIssue(source.last_error)));
      if(errIsSoft)soft.push(issueText(source.last_error));else hard.push(source.last_error);
    }
    return {hard,soft:soft.filter(Boolean)};
  }
  function unifiedSource(source){
    const participating=Boolean(source&&(source.participating??source.configured??source.enabled)),unreadable=unreadableReason(source);
    /* 当前一条都读不出来：后台若按「旧缓存」归成温和提示，这里也要如实标成需处理 */
    if(unreadable&&participating&&!source.paused&&source.detected!==false&&source.source_detected!==false)return make('attention',unreadable);
    const direct=unifiedFrom(source);if(direct)return direct;
    if(!source)return make('disconnected','还没开始自动保存');
    /* 只有真正的错误才算需处理：保存报错（不是局部提示）、补存或实时保存明确失败；「读不到正文」单独出现时多半是在等来源写完，不算 */
    const broken=Boolean((source.last_error&&!softIssue(source.last_error))||source.history?.status==='error'||source.history?.status==='failed'||source.live?.status==='error');
    if(participating&&!source.paused&&broken)return make('attention','保存聊天时出了点问题');
    if(participating&&!source.paused&&source.detected!==false&&source.source_detected!==false)return make('connected','正在自动保存新聊天');
    return make('disconnected',source.paused?'已暂停保存新聊天，存好的都还在':source.detected===false||source.source_detected===false?'这台电脑上没找到它':'还没开始自动保存');
  }
  /* B2-r2：同一个工具在首页、聊天记录、连接 AI、故障排查四处只用这一份综合状态——
     MCP 连接（unifiedClient）和本机聊天自动保存（unifiedSource）合在一起看：任一边需处理 → 需处理；
     任一边已接通 → 已连接（没配 MCP、只开了自动保存聊天也算）；两边都没接上 → 未连接。 */
  function sourceOf(key,src){return ((src||sources)?.sources||[]).find(x=>(x.id||x.source_id)===key)||null}
  function mergeUnified(c,s){
    if(c.status==='attention')return c;
    if(s?.status==='attention')return s;
    if(c.status==='connected')return c;
    /* MCP 没连上、只有本机自动保存在跑：中性「仅存聊天」，不再抬成已连接 */
    if(c.localOnly)return c;
    if(s?.localOnly)return s;
    if(s?.status==='connected')return localOnly();
    return c;
  }
  function unifiedTool(client,legacy,kind=client?.client_type||legacy?.claimed_id,src){
    const source=kind?sourceOf(kind,src):null;
    let s=source?unifiedSource(source):null;
    /* 程序已经卸载（旧注册记录）：本机自动保存的兜底推算不能把它抬成已连接；后端明确给出的统一状态照用 */
    if(s&&(s.status==='connected'||s.localOnly)&&!source.unified_status&&(client?.installation_state==='absent'||source.detected===false||source.source_detected===false))s=null;
    return mergeUnified(unifiedClient(client,legacy,kind),s);
  }
  /* 后端标为需处理（unified_status）的记录照常参与；同一工具有多条时优先用没撤销的那条，只剩撤销记录时也交给统一规则判断，不再直接当成"没有" */
  const pickClient=(rows,key)=>rows.find(r=>r.client_type===key&&r.status!=='revoked')||rows.find(r=>r.client_type===key&&r.unified_status)||rows.find(r=>r.client_type===key)||null;
  function derive(status,sources){
    const hidden=new Set(status?.hidden_client_types||[]);
    const reg=status?.registered||[];
    const legacy=(status?.legacy||[]).filter(r=>r.configured||r.unified_status);
    const src=new Map((sources?.sources||[]).map(x=>[x.id||x.source_id,x]));
    return ORDER.filter(k=>!hidden.has(k)).map((key,i)=>{
      const client=pickClient(reg,key),leg=legacy.find(r=>r.claimed_id===key),found=!!src.get(key)?.detected;
      const evidence=connection(client,leg,{detected:found}),u=unifiedTool(client,leg,key,sources);
      return {key,label:NAMES[key],state:u.state,statusLabel:u.label,unified:u.status,
        hint:u.hint||evidence.hint,detected:found||!!client||!!leg,order:i};
    });
  }
  /* 首页外部智能域展示规则（首页与设置页共用）：上限 3–8 / 全部（默认 5）；可指定具体客户端，未指定=自动 */
  /* r40：去掉数量上限。自动模式按状态取前 5 个；手动模式就显示用户点选的那几个，其余全部合并 */
  const RANK={ok:0,warn:1,local:2,idle:3,off:4},AUTO_COUNT=5,PICK_KEY='jiedu.home.aiPick';
  const ls=k=>{try{return localStorage.getItem(k)}catch(e){return null}};
  function homePrefs(){let pick=null;try{const p=JSON.parse(ls(PICK_KEY)||'null');if(Array.isArray(p)&&p.length)pick=p.filter(k=>NAMES[k])}catch(e){}return {pick:pick&&pick.length?pick:null,auto:AUTO_COUNT}}
  const rankOf=st=>RANK[st]??RANK.off;
  function rankSort(l){return [...l].sort((a,b)=>rankOf(a.state)-rankOf(b.state)||a.order-b.order)}
  function homeSelection(l){const {pick}=homePrefs(),s=rankSort(l||list),shown=pick?s.filter(a=>pick.includes(a.key)):s.slice(0,AUTO_COUNT);return {shown,rest:s.filter(a=>!shown.includes(a)),pick}}
  function setHomePrefs({pick}={}){try{if(pick!==undefined){if(pick===null)localStorage.removeItem(PICK_KEY);else localStorage.setItem(PICK_KEY,JSON.stringify(pick))}}catch(e){}window.dispatchEvent(new CustomEvent('jiedu:home-ai-show'))}
  let status=null,sources=null,list=[],sig='',stamp=0,inflight=null;
  function signature(value){
    return JSON.stringify(value,(_,item)=>{
      if(!item||typeof item!=='object'||Array.isArray(item))return item;
      return Object.fromEntries(Object.keys(item).sort().map(key=>[key,item[key]]));
    });
  }
  /* r40：请求按发出顺序编号，只采用比已采用的更新的结果；慢回来的旧结果直接丢弃，不会把新状态冲回去 */
  let reqSeq=0;const applied={};
  function accept(pt,seq,d){
    if(seq<=(applied[pt]||0))return;
    applied[pt]=seq;stamp=Date.now();
    if(pt==='/api/client-access/status')status=d;else sources=d;
    publish();
  }
  /* r41：本机服务状态也从这里出——右上角「界渡已运行」和故障排查页的本机服务卡用同一份 /api/health 结果、同一句文案 */
  let health=null,healthAt=0,healthSeq=0,healthSignature='';
  function serviceState(h){if(!h)return {state:'warn',text:'正在连接',note:'正在确认本机服务'};
    if(h.status==='down')return {state:'down',text:'连接中断',note:'连续两次连不上本机服务'};
    if(h.status==='ready')return {state:'ok',text:'界渡已运行',note:h.workspace_ready===false?'服务在运行，工作区还没加载':'本机服务和工作区都正常'};
    return {state:'warn',text:'需要检查',note:h.message||'本机服务有部分功能没有就绪'}}
  let healthFails=0;
  /* 与右上角同一条规则：连续失败 2 次才算中断，一次偶发失败保持原状态 */
  function setHealth(seq,d,err){
    if(seq<healthSeq)return;
    healthSeq=seq;
    if(err){if(++healthFails<2)return;health={status:'down'}}else{healthFails=0;health=d}
    healthAt=Date.now();
    const next=signature([serviceState(health),health?.workspace_root,health?.mcp,
      health?.vector_model?.actual_vector_recall_ready,health?.vector_model?.installation_state]);
    if(next!==healthSignature){
      healthSignature=next;
      window.dispatchEvent(new CustomEvent('jiedu:health',{detail:{health,at:healthAt}}));
    }
  }
  function publish(){
    if(!status)return;
    const next=derive(status,sources),s=signature(next);
    const detail=signature([
      (status.registered||[]).map(row=>[row.internal_id,row.client_type,row.status,row.last_read_at,row.configuration_state,row.configuration_current,row.installation_state]),
      (sources?.sources||[]).map(row=>[row.id||row.source_id,row.detected,row.readable,row.last_error,
        row.live?.status,row.live?.saved_messages,row.live?.last_message_at,row.history?.status,row.source_issues?.length])
    ]);
    if(s!==sig){sig=s;list=next;window.dispatchEvent(new CustomEvent('jiedu:ai-state',{detail:{list,at:stamp}}))}
    if(detail!==detailSignature){detailSignature=detail;window.dispatchEvent(new CustomEvent('jiedu:ai-data',{detail:{at:stamp}}))}
  }
  let detailSignature='';
  const path=u=>{try{return new URL(u,location.href).pathname}catch(e){return ''}};
  const raw=window.fetch.bind(window);
  window.fetch=function(input,init){
    const p=raw(input,init),url=typeof input==='string'?input:input instanceof URL?input.href:input?.url||'',pt=path(url),m=String(init?.method||(input instanceof Request?input.method:'GET')).toUpperCase();
    const isHealth=pt==='/api/health';
    if(m!=='GET'||(!isHealth&&pt!=='/api/client-access/status'&&pt!=='/api/local-sources/status'))return p;
    const seq=++reqSeq;
    return p.then(async response=>{
      if(response.ok){
        const data=await response.clone().json().catch(()=>null);
        if(data){if(isHealth)setHealth(seq,data);else accept(pt,seq,data)}
      }else if(isHealth)setHealth(seq,null,true);
      return response;
    },error=>{
      if(isHealth&&error?.name!=='AbortError')setHealth(seq,null,true);
      throw error;
    });
  };
  /* r46：所有请求都带超时（modern-web-guidance · js：AbortSignal.timeout），挂住的请求到点自动放弃，
     不会让 inflight 永远卡住、状态从此停更。 */
  const T=ms=>({cache:'no-store',signal:AbortSignal.timeout(ms)});
  function checkHealth(){return fetch('/api/health?t='+Date.now(),T(8000)).then(r=>r.ok?r.json():null).catch(()=>null)}
  /* force：用户手动「重新检查」或刚改过开关时传 true，请求带 refresh=1 绕过后端短缓存；已有自动请求在路上时，等它回来再补一次强制请求 */
  function refresh(options={}){
    const force=options===true||options?.force===true,skipSources=options?.skipSources===true;
    if(inflight)return force?inflight.then(()=>refresh({force:true,skipSources})):inflight;
    const q='?t='+Date.now()+(force?'&refresh=1':'');
    /* 请求完成时，上面的 fetch 包装已采用最新状态。 */
    /* skipSources：知识库上锁时本机来源接口需要浏览会话，不去碰它（免得 403），只看连接状态 */
    const req=Promise.allSettled([fetch('/api/client-access/status'+q,T(10000)),...(skipSources?[]:[fetch('/api/local-sources/status'+q,T(10000))])])
      .then(()=>list).finally(()=>{if(inflight===req)inflight=null});
    inflight=req;
    return req;
  }
  /* 交互避让（全站共用）：刚按下鼠标/键盘（700ms 内）、正在拖选文字、或焦点在输入框里，就算用户正在操作。
     轮询拿到新数据后先问一句，忙就推迟重绘，避免 innerHTML 重建把用户的这次点击吞掉。scope 传入时只看这个区域。 */
  let lastInputAt=0;
  const nowMs=()=>typeof performance!=='undefined'&&performance.now?performance.now():Date.now();
  if(typeof addEventListener==='function')for(const type of ['pointerdown','keydown'])addEventListener(type,()=>{lastInputAt=nowMs()},{capture:true,passive:true});
  window.jieduUserBusy=function(scope){
    if(nowMs()-lastInputAt<700)return true;
    const selection=typeof document!=='undefined'?document.getSelection?.():null;if(selection&&!selection.isCollapsed&&selection.anchorNode&&(!scope||scope.contains(selection.anchorNode)))return true;
    const active=typeof document!=='undefined'?document.activeElement:null;if(active&&active.matches?.('input:not([type=checkbox]):not([type=radio]):not([type=range]),textarea,select,[contenteditable="true"]')&&(!scope||scope.contains(active)))return true;
    return false;
  };
  /* B2：首页 / 设置 / 故障排查可见时 18 秒核对一次（原 4 秒）；窗口回到前台立即核对；「连接 AI」页由它自己的轮询带动（同一个接口，经上面的 fetch 广播） */
  setInterval(()=>{if((typeof document!=='undefined'&&document.hidden)||nowMs()-lastInputAt<700)return;const a=typeof document!=='undefined'?document.querySelector?.('.page.active')?.id:null;if(a==='overview'||a==='protection'||a==='troubleshooting')refresh()},18000);
  if(typeof document!=='undefined'&&document.addEventListener)document.addEventListener('visibilitychange',()=>{if(!document.hidden)refresh()});
  /* 故障排查「重新检查」：服务健康 + 连接状态 + 本机来源一起拉一遍 */
  function refreshAll(){return Promise.all([checkHealth(),refresh({force:true})]).then(()=>list)}
  /* 热切换知识库：丢掉上一个库的连接与来源状态；在途的旧响应编号一律作废，不会晚到混进新库 */
  function resetWorkspace(){const cut=++reqSeq;applied['/api/client-access/status']=cut;applied['/api/local-sources/status']=cut;inflight=null;status=null;sources=null;list=[];sig='';detailSignature='';stamp=0;window.dispatchEvent(new CustomEvent('jiedu:ai-state',{detail:{list,at:stamp}}))}
  window.jieduAiState={names:NAMES,order:ORDER,connection,isConnected,connectionMode,localOnly,unifiedClient,unifiedSource,unifiedFrom,unifiedTool,mergeUnified,softIssue,unreadableReason,sourceNotes,configurationLabel,signature,recentRead,derive,refresh,refreshAll,resetWorkspace,checkHealth,serviceState,get health(){return health},get healthAt(){return healthAt},get status(){return status},get sources(){return sources},homePrefs,homeSelection,setHomePrefs,get list(){return list},get ready(){return !!status},get at(){return stamp},of:k=>list.find(a=>a.key===k),toolState:(key,source)=>{const st=status||{},leg=(st.legacy||[]).find(r=>(r.configured||r.unified_status)&&r.claimed_id===key)||null;return unifiedTool(pickClient(st.registered||[],key),leg,key,source?{sources:[source]}:null)}};
})();
