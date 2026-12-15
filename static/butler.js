(() => {
  let selected='',stream=null,epoch=0,job=null,submitting=false,composing=false,imeUntil=0,follow=true,elapsedTimer=null;
  let settingsLoaded=false,sessionRows=[],creatingSession=null;
  let sourceURL='',sourceCursor=null,sourceEpoch=0;
  const completedJobs=new Set(),knownJobs=new Map();
  const thoughts=new Map(),translations=new Map();
  const nodes=new Map(),drafts=new Map(),terminal=new Set(['completed','failed','canceled','interrupted']);
  const memoryKey=()=>`jiedu.butler.session.${workspaceRuntime?.workspace_id||'local'}`;
  const inputDrafts=new Map();
  const draftKey=(sid=selected)=>memoryKey()+'.draft.'+(sid||'new');
  function inputDraft(key=draftKey()){if(!inputDrafts.has(key)){let text='';try{text=sessionStorage.getItem(key)||''}catch(_){}inputDrafts.set(key,{text,revision:0})}return inputDrafts.get(key)}
  function saveInputDraft(key,text,revision=null){const old=inputDraft(key),row={text,revision:revision??old.revision+1};inputDrafts.set(key,row);try{sessionStorage.setItem(key,text)}catch(_){}return row}
  function restoreInputDraft(){const input=$('#butlerQuestion');input.value=inputDraft().text;resizeInput();renderAttachmentDrafts();busy()}
  function clearSubmittedDraft(ticket){const row=inputDraft(ticket.key);if(row.revision!==ticket.revision||row.text!==ticket.text)return;saveInputDraft(ticket.key,'');if(draftKey()===ticket.key){$('#butlerQuestion').value='';resizeInput();busy()}}

  function newSessionPending(){return creatingSession?.key===draftKey()&&creatingSession.workspace===memoryKey()&&creatingSession.version===epoch}

  const box=$('#butlerMessages'),reading=$('#butlerReading'),errorText=e=>protectionMessage(e,'暂时无法完成，请重试');
  function button(text,action,cls='butler-text-button'){const b=document.createElement('button');b.type='button';b.className=cls;b.textContent=text;b.onclick=action;return b;}
  const iconNames=new Set(['arrow-up','stop','ellipsis-horizontal','bars-3','x-mark','plus','adjustments-horizontal','arrow-left','chevron-down','clock','book-open','light-bulb','pencil-square','arrow-down','document-text','trash','clipboard-document','paper-clip']);
  function icon(name){const span=document.createElement('span');span.className='butler-icon';span.setAttribute('aria-hidden','true');if(iconNames.has(name))span.style.maskImage=`url('/static/vendor/heroicons/${name}.svg')`;return span;}
  document.querySelectorAll('#butler [data-butler-icon]').forEach(node=>{const name=node.dataset.butlerIcon;if(node.tagName==='SPAN'){node.style.maskImage=`url('/static/vendor/heroicons/${name}.svg')`;node.setAttribute('aria-hidden','true')}else node.replaceChildren(icon(name))});
  const imageDrafts=new Map(),MAX_IMAGES=4,MAX_IMAGE_BYTES=8*1024*1024,MAX_IMAGE_TOTAL=16*1024*1024;
  let imageSessionPromise=null,imageRestoreSequence=0;
  const imageRestoreRequests=new Map(),imageDraftInfo=new Map(),imageRemovedIds=new Map();
  function attachmentRows(key=draftKey()){if(!imageDrafts.has(key))imageDrafts.set(key,[]);return imageDrafts.get(key)}
  function imageName(row){return row.file?.name||row.metadata?.filename||'图片'}
  function imageBytes(row){return Number(row.file?.size??row.metadata?.bytes)||0}
  function imageRestoring(key=draftKey()){return imageRestoreRequests.has(key)}
  function imageLocked(){return submitting||!!(job&&!terminal.has(job.state))}
  function imageMutationLocked(key=draftKey()){return imageLocked()||imageRestoring(key)||(key===draftKey()&&newSessionPending())}
  function rememberRemovedImage(key,id){if(!id)return;if(!imageRemovedIds.has(key))imageRemovedIds.set(key,new Set());imageRemovedIds.get(key).add(id)}
  function releaseImagePreview(row){if(row.preview?.startsWith('blob:'))URL.revokeObjectURL(row.preview)}
  function visionSupported(){return window.ButlerControls?.visionSupported?.()===true}
  const imagePreview=document.createElement('dialog');imagePreview.id='butlerImagePreview';imagePreview.className='butler-dialog';imagePreview.setAttribute('aria-label','图片预览');
  imagePreview.innerHTML='<form method="dialog" class="butler-dialog-head"><h2 id="butlerPreviewName">图片预览</h2><button class="butler-icon-button" aria-label="关闭图片预览"></button></form><img id="butlerPreviewImage" alt="">';imagePreview.querySelector('button').append(icon('x-mark'));$('#butler').append(imagePreview);
  imagePreview.addEventListener('close',()=>$('#butlerPreviewImage').removeAttribute('src'));
  function showImage(url,name){const img=$('#butlerPreviewImage');img.src=url;img.alt=name||'已选择的图片';$('#butlerPreviewName').textContent=name||'图片预览';if(!imagePreview.open)imagePreview.showModal()}
  function storedImageURL(value){try{const url=new URL(value,location.origin);return url.origin===location.origin&&url.pathname.startsWith('/api/butler/sessions/')?url.pathname+url.search:null}catch(_){return null}}
  function imageControls(){
    const rows=attachmentRows(),locked=imageMutationLocked(),supported=visionSupported(),help=$('#butlerAttachmentHelp'),info=imageDraftInfo.get(draftKey());
    $('#butlerAttach').disabled=locked||!supported;$('#butlerImageInput').disabled=locked||!supported;
    $('#butlerAttach').title=supported?'添加图片 · 界渡应用上限：4张、每张8 MiB、总计16 MiB':'当前模型未确认支持图片；请选择支持图片的外部模型';
    for(const b of $('#butlerAttachmentDrafts').querySelectorAll('[data-image-mutation]'))b.disabled=locked;
    const notes=[];
    if(imageRestoring())notes.push('正在恢复本对话未发送的图片…');
    else if(info?.error)notes.push('图片草稿读取失败，请重新打开本对话或刷新后重试。');
    if(rows.length)notes.push(rows.some(r=>r.state==='failed')?'图片上传失败，请重试或移除。':rows.some(r=>r.state==='uploading')?'正在上传图片，完成后即可发送。':!supported?'当前模型不支持这些图片，请切换模型或移除图片。':!$('#butlerQuestion').value.trim()?'只发送图片时，管家将描述图片内容。':'按原图发送，不自动OCR。');
    if(info?.extraCount)notes.push(`另有 ${info.extraCount} 个附件的状态暂未确认，原件已保留并计入容量，不能自动发送。`);
    if(rows.length||info?.extraCount)notes.push(`界渡应用上限：4张、每张8 MiB、总计16 MiB。未发送的图片草稿保留${info?.retentionHours||24}小时，已发送原图不受此规则影响。`);
    help.textContent=notes.join(' ');
    help.hidden=!help.textContent;
  }
  function renderAttachmentDrafts(){
    const host=$('#butlerAttachmentDrafts');host.replaceChildren();const rows=attachmentRows();host.hidden=!rows.length;
    for(const row of rows){
      const card=document.createElement('div');card.className='butler-attachment-card';card.dataset.state=row.state;
      const filename=imageName(row),thumb=button('',()=>showImage(row.preview,filename),'butler-attachment-thumb');thumb.setAttribute('aria-label','预览 '+filename);const img=document.createElement('img');img.src=row.preview;img.alt=filename;thumb.append(img);
      const copy=document.createElement('div');copy.className='butler-attachment-copy';const name=document.createElement('strong');name.textContent=filename;name.title=filename;const status=document.createElement('small');status.textContent=row.state==='uploading'?'正在上传…':row.state==='removing'?'正在移除…':row.state==='failed'?(row.file?'上传失败':'请重新选择原图'):`${(imageBytes(row)/1024/1024).toFixed(1)} MiB · 已上传`;if(row.error)status.title=row.error;copy.append(name,status);
      if(row.state==='failed'&&row.file){const retry=button('重试上传',()=>uploadImage(row,row.key));retry.dataset.imageMutation='true';copy.append(retry)}
      const remove=button('',()=>removeImage(row,row.key),'butler-attachment-remove');remove.append(icon('x-mark'));remove.dataset.imageMutation='true';remove.setAttribute('aria-label','移除 '+filename);remove.title='移除图片';remove.disabled=imageMutationLocked();card.append(thumb,copy,remove);host.append(card);
    }imageControls();
  }
  function forgetImage(row,key){const rows=attachmentRows(key),index=rows.indexOf(row);if(index>=0)rows.splice(index,1);releaseImagePreview(row);if(draftKey()===key){renderAttachmentDrafts();busy()}}
  async function restoreAttachmentDrafts(sid){
    if(!sid)return;const key=draftKey(sid),workspace=memoryKey(),version=++imageRestoreSequence,startRows=new Set(attachmentRows(key)),pendingRows=new Set([...startRows].filter(row=>row.state!=='ready'));
    imageRestoreRequests.set(key,version);if(draftKey()===key){renderAttachmentDrafts();busy()}
    const current=()=>imageRestoreRequests.get(key)===version&&memoryKey()===workspace&&selected===sid&&activePage==='butler';
    try{
      const data=await api(`/api/butler/sessions/${sid}/attachments`,{ttl:0,force:true});if(!current())return;
      if(!Array.isArray(data.attachments))throw Error('图片草稿返回格式无效');
      const rows=attachmentRows(key),byId=new Map(rows.filter(row=>row.metadata?.id).map(row=>[row.metadata.id,row])),removed=imageRemovedIds.get(key)||new Set(),listed=[],seen=new Set();
      for(const metadata of data.attachments){
        const preview=storedImageURL(metadata?.url);if(!metadata?.id||metadata.session!==sid||!preview||!Number.isFinite(metadata.bytes)||metadata.bytes<=0||metadata.bytes>MAX_IMAGE_BYTES||seen.has(metadata.id))continue;
        seen.add(metadata.id);if(removed.has(metadata.id))continue;const old=byId.get(metadata.id);if(old?.cancelled||old?.state==='removing')continue;
        listed.push(old?Object.assign(old,{metadata}):{file:null,key,sid,metadata,preview,state:'ready',error:'',cancelled:false});
      }
      const keep=new Set(listed);for(const row of rows)if(!startRows.has(row)||pendingRows.has(row)||row.state!=='ready')keep.add(row);
      for(const row of rows)if(!keep.has(row))releaseImagePreview(row);imageDrafts.set(key,[...keep]);
      const count=Math.max(0,Number(data.quota?.count)||0),bytes=Math.max(0,Number(data.quota?.bytes)||0),knownBytes=data.attachments.filter(meta=>seen.has(meta?.id)).reduce((n,meta)=>n+(Number(meta.bytes)||0),0);
      imageDraftInfo.set(key,{extraCount:Math.max(Number(data.retained_unknown?.count)||0,count-seen.size),extraBytes:Math.max(Number(data.retained_unknown?.bytes)||0,bytes-knownBytes),retentionHours:Number(data.retention_hours)||24,error:false});
    }catch(error){if(current()&&error.name!=='AbortError')imageDraftInfo.set(key,{...imageDraftInfo.get(key),error:true})}
    finally{if(imageRestoreRequests.get(key)===version)imageRestoreRequests.delete(key);if(memoryKey()===workspace&&draftKey()===key&&activePage==='butler'){renderAttachmentDrafts();busy()}}
  }
  async function removeImage(row,key){
    if(imageMutationLocked(key))return;row.cancelled=true;row.controller?.abort();
    if(row.metadata){row.state='removing';if(draftKey()===key)renderAttachmentDrafts();try{await apiPost(`/api/butler/sessions/${row.sid}/attachments/${row.metadata.id}/remove`,{})}catch(error){row.cancelled=false;row.state='ready';feedback(errorText(error));if(draftKey()===key)renderAttachmentDrafts();return}}
    rememberRemovedImage(key,row.metadata?.id);forgetImage(row,key);
  }
  async function uploadImage(row,key){
    if(row.cancelled||imageMutationLocked(key))return;if(!row.file){feedback('这张图片没有可重传的本机文件，请移除后重新选择原图。');return}row.state='uploading';row.error='';row.controller=new AbortController();if(draftKey()===key){renderAttachmentDrafts();busy()}
    try{
      await loadProtectionStatus({quiet:true});
      const response=await fetch(`/api/butler/sessions/${row.sid}/attachments?filename=${encodeURIComponent(row.file.name)}`,{method:'POST',headers:{'content-type':row.file.type||'application/octet-stream','x-jiedu-local-action':'1','x-jiedu-csrf':protectionCsrf},body:row.file,signal:row.controller.signal});
      if(!response.ok)throw Object.assign(Error(await response.text()),{status:response.status});
      row.metadata=await response.json();if(!row.metadata?.id||!storedImageURL(row.metadata.url))throw Error('图片上传未返回可用预览，请重试');
      if(row.cancelled){await apiPost(`/api/butler/sessions/${row.sid}/attachments/${row.metadata.id}/remove`,{});return}
      for(const other of [...attachmentRows(key)])if(other!==row&&other.metadata?.id===row.metadata.id)forgetImage(other,key);
      row.state='ready';
    }catch(error){if(!row.cancelled){row.state='failed';row.error=errorText(error)}}
    finally{row.controller=null;if(draftKey()===key){renderAttachmentDrafts();busy()}}
  }
  async function ensureImageSession(){
    if(selected)return selected;if(imageSessionPromise)return imageSessionPromise;
    const origin=draftKey(),workspace=memoryKey();imageSessionPromise=(async()=>{const item=await apiPost('/api/butler/sessions',{});if(memoryKey()!==workspace||draftKey()!==origin)throw Error('对话已切换，请在当前对话重新添加图片');select(item.id,true);return item.id})().finally(()=>imageSessionPromise=null);return imageSessionPromise;
  }
  async function addImages(files){
    if(newSessionPending()){feedback('正在创建新对话，请稍候添加图片。');return}
    if(imageRestoring()){feedback('正在恢复图片草稿，请稍候。');return}
    if(imageLocked()){feedback('发送和生成期间不能更改图片。');return}
    if(!visionSupported()){feedback('当前模型未确认支持图片；请先选择支持图片的外部模型。');return}
    const inputs=Array.from(files||[]);if(!inputs.length)return;
    if(inputs.some(file=>!['image/png','image/jpeg','image/gif','image/webp'].includes(file.type))){feedback('仅支持 PNG、JPEG、GIF 和 WebP 图片。');return}
    if(inputs.some(file=>!file.size||file.size>MAX_IMAGE_BYTES)){feedback('每张图片须大于0且不超过8 MiB。');return}
    const workspace=memoryKey(),origin=draftKey();
    try{const sid=await ensureImageSession();if(memoryKey()!==workspace||selected!==sid)throw Error('对话已切换，请重新添加图片');const key=draftKey(sid),rows=attachmentRows(key),info=imageDraftInfo.get(key);if(imageRestoring(key))throw Error('正在恢复图片草稿，请稍候。');if(rows.length+(info?.extraCount||0)+inputs.length>MAX_IMAGES)throw Error('本对话未发送的图片最多4张，请先发送或移除已有草稿。');if(rows.reduce((n,row)=>n+imageBytes(row),0)+(info?.extraBytes||0)+inputs.reduce((n,file)=>n+file.size,0)>MAX_IMAGE_TOTAL)throw Error('本对话未发送的图片总计不能超过16 MiB。');for(const file of inputs){const row={file,key,sid,preview:URL.createObjectURL(file),state:'uploading',metadata:null,error:'',cancelled:false};rows.push(row);uploadImage(row,key)}renderAttachmentDrafts();busy()}
    catch(error){if(memoryKey()===workspace)feedback(errorText(error))}
  }
  function clearSentImages(key,ids){for(const id of ids)rememberRemovedImage(key,id);for(const row of [...attachmentRows(key)])if(ids.includes(row.metadata?.id))forgetImage(row,key)}
  function messageImages(message){
    if(!Array.isArray(message.attachments)||!message.attachments.length)return null;const gallery=document.createElement('div');gallery.className='butler-message-images';
    for(const item of message.attachments){const url=storedImageURL(item.url);if(!url)continue;const name=item.filename||'已发送图片',b=button('',()=>showImage(url,name),'butler-message-image');b.setAttribute('aria-label','查看图片 '+name);const img=document.createElement('img');img.src=url;img.alt=name;img.loading='lazy';img.referrerPolicy='no-referrer';b.append(img);gallery.append(b)}return gallery.children.length?gallery:null;
  }
  $('#butlerAttach').onclick=()=>$('#butlerImageInput').click();
  $('#butlerImageInput').onchange=event=>{addImages(event.target.files);event.target.value=''};
  $('#butlerQuestion').addEventListener('paste',event=>{const files=[...event.clipboardData?.items||[]].filter(item=>item.kind==='file'&&item.type.startsWith('image/')).map(item=>item.getAsFile()).filter(Boolean);if(files.length){event.preventDefault();addImages(files)}});
  $('#butlerForm').addEventListener('dragover',event=>{if(![...event.dataTransfer.types].includes('Files'))return;event.preventDefault();event.dataTransfer.dropEffect=imageMutationLocked()||!visionSupported()?'none':'copy';$('#butlerForm').classList.add('is-dragging')});
  $('#butlerForm').addEventListener('dragleave',event=>{if(!$('#butlerForm').contains(event.relatedTarget))$('#butlerForm').classList.remove('is-dragging')});
  $('#butlerForm').addEventListener('drop',event=>{event.preventDefault();$('#butlerForm').classList.remove('is-dragging');addImages(event.dataTransfer.files)});
  document.addEventListener('butler-model-state',()=>{imageControls();busy()});

  /* 对话列表三种形态：≥1280 内嵌窄栏（可收起，记住偏好）；900–1279 左侧浮层；<900 全屏抽屉。后两种共用抽屉逻辑，只是样式不同。 */
  const HISTORY_COLLAPSED_KEY='jiedu.butler.historyCollapsed';
  const mobile=matchMedia('(max-width:1279px)');let drawerOpen=false,menuSession='',sidebarCollapsed=false,pendingDraft='';
  try{sidebarCollapsed=localStorage.getItem(HISTORY_COLLAPSED_KEY)==='1'}catch(_){}
  function rememberCollapsed(value){sidebarCollapsed=value;try{localStorage.setItem(HISTORY_COLLAPSED_KEY,value?'1':'0')}catch(_){}}
  function drawer(open,restoreFocus=true){if(!open)document.querySelectorAll('#butler [popover]').forEach(p=>{if(p.matches(':popover-open'))p.hidePopover()});drawerOpen=open&&mobile.matches;$('#butler').classList.toggle('drawer-open',drawerOpen);$('#butlerDrawerBackdrop').hidden=!drawerOpen;$('#butlerMenuButton').setAttribute('aria-expanded',String(drawerOpen));$('#butlerSidebar').inert=mobile.matches&&!drawerOpen;$('#butlerSidebar').setAttribute('aria-hidden',String(mobile.matches&&!drawerOpen));$('#butler .butler-chat').inert=drawerOpen;sidebar();if(drawerOpen)$('#butlerCloseSidebar').focus();else if(restoreFocus&&mobile.matches)$('#butlerMenuButton').focus();}
  function sidebar(){const hidden=!mobile.matches&&sidebarCollapsed;$('#butler').classList.toggle('sidebar-collapsed',hidden);$('#butlerSidebar').inert=hidden||(mobile.matches&&!drawerOpen);$('#butlerSidebar').setAttribute('aria-hidden',String(hidden||(mobile.matches&&!drawerOpen)));$('#butlerMenuButton').hidden=!mobile.matches&&!hidden;$('#butlerMenuButton').setAttribute('aria-expanded',String(mobile.matches?drawerOpen:!hidden));}
  $('#butlerCollapseSidebar').onclick=()=>{rememberCollapsed(true);sidebar();$('#butlerMenuButton').focus()};$('#butlerMenuButton').onclick=()=>{if(mobile.matches)drawer(true);else{rememberCollapsed(false);sidebar();$('#butlerCollapseSidebar').focus()}};$('#butlerCloseSidebar').onclick=()=>drawer(false);$('#butlerDrawerBackdrop').onclick=()=>drawer(false);mobile.addEventListener('change',()=>{drawer(false,false);sidebar();resizeInput()});drawer(false,false);sidebar();
  document.addEventListener('keydown',e=>{if(!drawerOpen)return;if(e.key==='Escape'){e.preventDefault();drawer(false)}if(e.key==='Tab'){const items=[...$('#butlerSidebar').querySelectorAll('button:not([disabled])')].filter(x=>x.offsetParent!==null),first=items[0],last=items.at(-1);if(e.shiftKey&&document.activeElement===first){e.preventDefault();last.focus()}else if(!e.shiftKey&&document.activeElement===last){e.preventDefault();first.focus()}}});
  $('#butlerBack').onclick=()=>{drawer(false,false);switchPage('overview')};$('#butlerSettingsButton').onclick=()=>{$('#butlerSettingsDialog').showModal();window.ButlerControls?.selectPage('models');window.ButlerControls?.load()};
  /* 顶栏「更多」：界渡能做什么、已归档对话（原侧栏底部入口，ID 与处理函数不变） */
  const moreMenu=$('#butlerMoreMenu'),moreButton=$('#butlerMoreButton');
  moreButton.onclick=()=>popup(moreMenu,moreButton);
  moreMenu.addEventListener('toggle',event=>moreButton.setAttribute('aria-expanded',String(event.newState==='open')));
  moreMenu.addEventListener('click',event=>{if(event.target.closest('button')&&moreMenu.matches(':popover-open'))moreMenu.hidePopover()});
  const menuArrows=menu=>menu.addEventListener('keydown',event=>{if(!['ArrowDown','ArrowUp'].includes(event.key))return;const items=[...menu.querySelectorAll('button:not([hidden]):not(:disabled)')],index=items.indexOf(document.activeElement);if(!items.length)return;event.preventDefault();items[(index+(event.key==='ArrowUp'?-1:1)+items.length)%items.length].focus()});menuArrows(moreMenu);
  /* 检索范围：输入区「查：…」按钮 + 三档说明弹层；真值仍是设置里的 #butlerScope */
  const scopeMenu=$('#butlerScopeSwitch'),scopeButton=$('#butlerScopeButton');
  function syncScopeSwitch(){const select=$('#butlerScope');if(!select)return;for(const b of scopeMenu.querySelectorAll('button[data-scope]')){b.setAttribute('aria-pressed',String(b.dataset.scope===select.value));b.disabled=select.disabled}$('#butlerScopeLabel').textContent=scopeMenu.querySelector(`button[data-scope="${select.value}"] b`)?.textContent||'';scopeButton.disabled=select.disabled}
  for(const b of scopeMenu.querySelectorAll('button[data-scope]'))b.onclick=()=>{const select=$('#butlerScope');if(scopeMenu.matches(':popover-open'))scopeMenu.hidePopover();scopeButton.focus();if(select.disabled||select.value===b.dataset.scope)return;select.value=b.dataset.scope;select.dispatchEvent(new Event('change',{bubbles:true}));syncScopeSwitch()};
  scopeButton.onclick=()=>popup(scopeMenu,scopeButton,true);menuArrows(scopeMenu);scopeMenu.addEventListener('keydown',event=>{if(event.key==='Escape')scopeButton.focus()});scopeMenu.addEventListener('toggle',event=>scopeButton.setAttribute('aria-expanded',String(event.newState==='open')));
  $('#butlerScope').addEventListener('change',syncScopeSwitch);syncScopeSwitch();
  function popup(pop,anchor,above=false){if(pop.matches(':popover-open')){pop.hidePopover();return}const rect=anchor.getBoundingClientRect();pop.showPopover();pop.style.left=Math.max(12,Math.min(innerWidth-pop.offsetWidth-12,rect.right-pop.offsetWidth))+'px';pop.style.top=Math.max(12,Math.min(innerHeight-pop.offsetHeight-12,above?rect.top-pop.offsetHeight-8:rect.bottom+6))+'px';(pop.querySelector('button[aria-pressed=true]')||pop.querySelector('button'))?.focus();}
  function choiceLabels(){const on=$('#butlerThinking').getAttribute('aria-pressed')==='true';const label=$('#butlerThinking').querySelector('span:last-child');if(label)label.textContent='深度思考 · '+(on?'开':'关');$('#butlerThinking').setAttribute('aria-label','深度思考'+(on?'已开启':'已关闭'));$('#butlerThinking').title=on?'深度思考已开启':'深度思考已关闭';window.ButlerControls?.runtime();}
  $('#butlerDeleteSession').onclick=()=>{$('#butlerSessionMenu').hidePopover();trash(menuSession)};
  function feedback(text){$('#butlerRunStatus').hidden=false;$('#butlerProgress').textContent=text;}
  function sourceLabel(source){
    if(source.kind==='product_catalog')return '界渡能力目录';
    if(source.kind==='product_topic')return String(source.content||'').split('\n')[0].split(' · ')[0].trim()||'产品主题说明';
    return source.source_path.split('/').pop();
  }
  function displayText(text,sources=[]){
    const known=new Map(sources.map(s=>[s.id,sourceLabel(s)]));
    return String(text||'').replace(/\[(S\d+)\]/g,(_,id)=>known.has(id)?`〔${known.get(id)}〕`:'〔来源待核对〕').replaceAll('[运行快照]','（依据本次运行记录）').replaceAll('本轮运行快照','查询时的运行状态');
  }
  function unmatchedCitations(text,sources=[]){
    const known=new Set(sources.map(source=>source.id));
    const prose=String(text||'').replace(/```[\s\S]*?(?:```|$)/g,'').replace(/`[^`\n]*`/g,'');
    const markers=[...prose.matchAll(/\[(S\d+|\d+)\](?!\()/g)].map(match=>match[1]);
    return [...new Set(markers.filter(marker=>!known.has(marker)))];
  }
  function citationNote(message){
    const unmatched=unmatchedCitations(message.content,message.sources);if(!unmatched.length)return null;
    const note=document.createElement('p');note.className='butler-output-notice';note.textContent='引用未能匹配：'+unmatched.map(value=>'['+value+']').join('、')+'。这些标记没有对应本轮来源，请从来源中核对；回答原文已保留。';return note;
  }
  /* 出处：回答里的〔文件名〕只换外观不改文字（复制出来仍是原样）；回答下方列出被引用的出处小卡，点开就是原文对照 */
  const CITE_MARK=/〔[^〔〕\n]{1,120}〕/g;
  function decorateCitations(root){const walker=document.createTreeWalker(root,NodeFilter.SHOW_TEXT,{acceptNode:n=>n.parentElement?.closest('code,pre,.butler-cite')?NodeFilter.FILTER_REJECT:n.nodeValue.includes('〔')?NodeFilter.FILTER_ACCEPT:NodeFilter.FILTER_SKIP});const targets=[];while(walker.nextNode())targets.push(walker.currentNode);for(const text of targets){const value=text.nodeValue,parts=[];let last=0;for(const match of value.matchAll(CITE_MARK)){if(match.index>last)parts.push(document.createTextNode(value.slice(last,match.index)));const mark=document.createElement('span');mark.className='butler-cite';const open=document.createElement('span'),close=document.createElement('span');open.className=close.className='butler-cite-mark';open.textContent='〔';close.textContent='〕';mark.title='出处：'+match[0].slice(1,-1);mark.append(open,match[0].slice(1,-1),close);parts.push(mark);last=match.index+match[0].length}if(!parts.length)continue;if(last<value.length)parts.push(document.createTextNode(value.slice(last)));text.replaceWith(...parts)}}
  function sourceChips(message){
    const cited=new Set([...String(message.content||'').matchAll(/\[(S\d+)\]/g)].map(m=>m[1])),seen=new Set(),items=[];
    for(const source of message.sources||[]){const key=source.source_path||source.id;if(!cited.has(source.id)||seen.has(key))continue;seen.add(key);items.push(source)}
    if(!items.length)return null;const wrap=document.createElement('div');wrap.className='butler-source-chips';wrap.setAttribute('role','group');wrap.setAttribute('aria-label','回答引用的出处');
    for(const source of items.slice(0,4)){const product=String(source.kind||'').startsWith('product_'),path=String(source.source_path||''),folders=path.split('/').slice(0,-1);const b=button('',()=>openSource(message.job,source.id),'butler-source-chip');const name=document.createElement('span');name.className='butler-source-name';name.textContent=sourceLabel(source);const where=document.createElement('span');where.className='butler-source-where';where.textContent=product?'界渡功能说明':folders.at(-1)||'本机资料';b.append(icon('document-text'),name,where);b.title='对照原文：'+(product?sourceLabel(source):path);wrap.append(b)}
    if(items.length>4){const more=button('另 '+(items.length-4)+' 处出处',()=>openEvidence(message),'butler-source-chip butler-source-more');wrap.append(more)}
    return wrap;
  }
  function scrollLatest(){box.scrollTop=box.scrollHeight;follow=true;$('#butlerLatest').hidden=true;}
  function changed(){if(follow)scrollLatest();else $('#butlerLatest').hidden=false;}
  box.addEventListener('scroll',()=>{follow=box.scrollHeight-box.scrollTop-box.clientHeight<64;$('#butlerLatest').hidden=follow});
  $('#butlerLatest').onclick=scrollLatest;
  function saveChoices(){if(window.ButlerControls?.thinkingMode()==='switchable')window.ButlerThinkingPreference=$('#butlerThinking').getAttribute('aria-pressed')==='true';localStorage.setItem(memoryKey()+'.generation',JSON.stringify({thinking:window.ButlerThinkingPreference===true}));}
  $('#butlerThinking').onclick=()=>{if(window.ButlerControls?.thinkingMode()!=='switchable')return;const enabled=$('#butlerThinking').getAttribute('aria-pressed')!=='true';$('#butlerThinking').setAttribute('aria-pressed',String(enabled));saveChoices();choiceLabels()};
  function loadChoices(){if(settingsLoaded)return;settingsLoaded=true;resizeInput();busy();let choice={};try{choice=JSON.parse(localStorage.getItem(memoryKey()+'.generation')||'{}')||{}}catch(_){}window.ButlerThinkingPreference=typeof choice.thinking==='boolean'?choice.thinking:true;$('#butlerThinking').setAttribute('aria-pressed',String(window.ButlerThinkingPreference));choiceLabels();}
  function syncEmptyState(){const state=window.ButlerControls?.modelStatus?.()||'loading',none=state==='unconfigured';const picker=$('#butlerChooseModel');if(picker)picker.dataset.modelState=state;for(const host of document.querySelectorAll('#butler .butler-welcome,#butler .butler-empty')){host.dataset.modelState=state;const h=host.querySelector('h3'),p=host.querySelector('p');if(h)h.textContent=state==='loading'?'正在读取模型与对话…':state==='error'?'模型状态读取失败':none?'先选择模型':'今天想聊些什么？';if(state!=='loading')for(const node of [h,p])if(node)window.jieduUi?.settleSkeleton?.(node);if(p)p.textContent=state==='loading'?'读取完成后显示已有模型与历史对话。':state==='error'?'请重试读取；已有配置与历史记录仍保留。':none?'下载到本机，或接入你已有的大模型API。历史对话和设置仍可使用。':'从一句提问开始，把想法与知识连起来。';let b=host.querySelector('[data-choose-empty-model]');if(!b){b=button('选择模型',()=>$('#butlerChooseModel').click());b.dataset.chooseEmptyModel='true';host.append(b)}b.textContent=state==='error'?'重试读取':'选择模型';b.hidden=!(none||state==='error')}busy()}

  document.addEventListener('butler-model-state',syncEmptyState);
  function busy(){const active=job&&!terminal.has(job.state),images=attachmentRows();$('#butlerSend').disabled=submitting||!!active||newSessionPending()||imageRestoring()||(!$('#butlerQuestion').value.trim()&&!images.length)||images.some(row=>row.state!=='ready')||(images.length&&!visionSupported())||window.ButlerControls?.canChat()!==true;imageControls();$('#butlerSend').hidden=!!active;$('#butlerScope').disabled=!!active;syncScopeSwitch();$('#butlerThinking').disabled=submitting||!!active||window.ButlerControls?.thinkingMode()!=='switchable';$('#butlerCancel').hidden=!active;$('#butlerNew').disabled=newSessionPending();$('#butlerNew').setAttribute('aria-busy',String(newSessionPending()));}
  function currentJob(value){if(!value)return value;const old=knownJobs.get(value.id);if(old&&Date.parse(old.updated)>Date.parse(value.updated))return old;value={...value,reasoning_started_at:value.reasoning_started_at||old?.reasoning_started_at,reasoning_finished_at:value.reasoning_finished_at||old?.reasoning_finished_at};knownJobs.set(value.id,value);return value;}
  const recovering=new Set();
  async function answerDirectly(id){
    if(recovering.has(id))return;recovering.add(id);
    try{await apiPost(`/api/butler/jobs/${id}/answer-directly`,{});showToast('仅本轮跳过思考，原记录已保留');await refreshConversation()}
    catch(e){feedback(errorText(e))}finally{recovering.delete(id);if(job)renderJob(job)}
  }
  function updateRecovery(article,id){
    let host=article.querySelector('.butler-recovery-result');if(!host){host=document.createElement('div');host.className='butler-recovery-result';article.append(host)}
    host.replaceChildren();const child=[...knownJobs.values()].filter(j=>j.parent_job===id&&j.requested?.operation==='direct_answer').sort((a,b)=>Date.parse(b.created)-Date.parse(a.created))[0];
    if(child&&!terminal.has(child.state)){host.textContent='正在直接回答 · 原思考已保留';return}
    if(child?.state==='completed'&&child.stage==='已完成'){host.textContent='已直接回答，请查看下方回答。';return}
    host.append(recoveryButton(id));
  }
  function recoveryButton(id){const b=button('跳过思考并回答',async()=>{b.disabled=true;try{await answerDirectly(id)}finally{b.disabled=false}});b.title='只影响本轮；思考和生成长度偏好保持';return b;}
  $('#butlerAnswerDirectly').onclick=()=>job&&answerDirectly(job.id);
  const productGroups=[
    {id:'read',title:'查找与导入资料',note:'导入、搜索、阅读原文',topics:['objects','conversion','ocr','search','overview','analysis'],page:'files'},
    {id:'archive',title:'保存与回看对话',note:'自动保存、按来源回看',topics:['codex','hermes','sources','paused'],page:'archives'},
    {id:'organize',title:'整理与积累知识',note:'整理建议、版本撤销',topics:['candidates','undo','projects','continuous','wiki','packages'],page:'memory'},
    {id:'ai',title:'使用与连接 AI',note:'管家、模型、权限',topics:['butler','hermes_chat','provider','access','core'],page:'access'},
    {id:'workspace',title:'管理知识库',note:'文件夹、密码、更新',topics:['workspace','protection','export','resources','package','software_update','unfinished'],page:'workspace'}
  ];
  const productRoutes={objects:['files','打开知识资料'],conversion:['files','前往知识 · 导入资料'],ocr:['files','前往知识 · 导入资料'],search:['files','打开知识资料'],overview:['overview','查看首页'],analysis:['map','查看知识地图'],codex:['archives','查看聊天记录'],hermes:['archives','查看聊天记录'],sources:['archives','查看聊天记录'],paused:['archives','查看已存的聊天'],candidates:['memory','打开整理知识'],undo:['memory','打开整理知识'],projects:['memory','打开整理知识'],continuous:['memory','打开整理知识'],wiki:['wiki','打开知识百科'],packages:['memory','打开整理知识'],butler:['butler','回到管家问答'],provider:['butler','回到管家问答'],access:['access','打开 AI 连接'],core:['weight','提醒 AI 重温背景'],workspace:['workspace','打开知识库'],protection:['protection','打开设置'],export:['protection','查看保护设置'],resources:['overview','查看首页搜索情况'],package:['protection','打开设置'],unfinished:['workspace','查看知识库']};
  const productTitles={objects:'导入与浏览资料',conversion:'把文档转成可阅读文字',ocr:'识别图片与 PDF 中的文字',search:'查找资料与查看出处',codex:'保存与回看 Codex 对话',hermes:'保存与回看 Hermes 对话',sources:'接收其他 AI 的对话',paused:'已暂停的自动归档',core:'让 AI 了解你的背景',candidates:'把对话与资料整理成知识',undo:'查看版本与撤销改动',continuous:'让 AI 持续整理资料',packages:'交给外部 AI 整理',analysis:'知识关系分析',provider:'选择外部模型服务'};
  /* 给人看的功能说明：一句话说清能做什么、怎么用。后台目录的复核标记只留给管家模型使用。 */
  const productCopy={"workspace": {"t": "知识库与搬家", "s": "你的资料就放在一个普通文件夹里，界渡负责认出它、管好它。", "u": "在「知识库」选一个文件夹，先看一眼再新建或连接；整个文件夹搬了位置，回来重新连接一次就行。", "n": "搬家前先看预览里的冲突提示；目前还不能一键还原整个知识库。"}, "overview": {"t": "首页总览", "s": "打开就能看到有多少资料能被搜到、最近新增了什么、各个 AI 连没连上。", "u": "直接看首页；想找东西按 Ctrl K，输入关键词或页面名就能跳过去。", "n": "首页的大数字是能被搜到的段落数，一篇长文会拆成好几段，所以会比文件数多。"}, "objects": {"t": "导入与浏览资料", "s": "把 Word、PDF、表格、文本等资料导进来，在「知识」页像文件夹一样浏览。", "u": "「知识」→「导入资料」，选一个文件夹，先扫描看清楚有哪些文件，再开始导入，过程中随时可以取消。", "n": "导入失败或格式不支持的文件，原件也会留着，并写明原因。"}, "conversion": {"t": "把文档转成可阅读文字", "s": "导入的 Word、表格、网页等文档，会在你的电脑上转成能读、能搜的文字。", "u": "导入后自动转换；在「知识」页打开就能读，随时可以回到原件对照。", "n": "排版复杂、带公式或图片的文档，转出来可能和原件有出入，以原件为准。"}, "ocr": {"t": "识别图片和 PDF 里的字", "s": "截图、照片、扫描版 PDF 里的字，也能在本机识别出来，文件不会上传。", "u": "和普通资料一样从「知识」→「导入资料」放进来，识别好后打开就能看到文字，还能对照原图。", "n": "手写、表格、公式可能认不准；单个文件最多 20 页。"}, "search": {"t": "查找资料与查看出处", "s": "按「已确认的知识」「聊天原文」「待你确认」分开搜，每条结果都能点开看原文和前后文。", "u": "在搜索框输入问题或关键词，选好范围，点开结果继续往下读原文。", "n": ""}, "codex": {"t": "保存与回看 Codex 对话", "s": "自动把你和 Codex 的对话存到本机，旧历史分批补齐，新消息随时跟上。", "u": "在「聊天记录」回看对话；保存进度、暂停和继续在「故障排查」里。", "n": "源头已经删掉的记录和附件没法补回来。"}, "hermes": {"t": "保存与回看 Hermes 对话", "s": "自动保存 Hermes 里你能看到的对话，后补的附件和改过的消息也会跟上。", "u": "先在「连接 AI」确认 Hermes 已连上，再到「聊天记录」查看。", "n": "存下来的聊天是原始记录，不会自动变成「已确认的知识」。"}, "sources": {"t": "接收其他 AI 的对话", "s": "Codex、Hermes、Claude、Cursor 等常用 AI 都有现成的接入方式，聊过的内容可以存进界渡。", "u": "在「连接 AI」选中这个 AI，按提示连好；之后到「聊天记录」按来源查看。", "n": "连上之后，以前的聊天要慢慢补存，进度看每个来源下面的显示。"}, "paused": {"t": "豆包与 ChatGPT 的保存范围", "s": "豆包工作版能保存本机缓存里核对过的对话；ChatGPT 网页聊天要由客户端主动发过来才会保存。", "u": "在「连接 AI」查看这两个来源的状态，是否正在保存以页面显示为准。", "n": "没核对过的缓存、没发过来的网页聊天，都不算已保存。"}, "access": {"t": "连接 AI 与权限", "s": "每个接入的 AI 能读什么、能不能存聊天、能不能动手操作，都可以单独开关。", "u": "在「连接 AI」添加一个 AI，检查设置后应用，再按需要打开或关闭各项权限。", "n": "收回权限不会删掉它以前留下的聊天记录。"}, "core": {"t": "让 AI 了解你的背景", "s": "挑几份关于你的核心资料，新接入的 AI 一开始就能读到，不用每次重新介绍自己。", "u": "「知识库」→「核心背景」，勾选文件后保存；开新对话时，AI 会按权限先读这些。", "n": "这只是背景，不是全部记忆；聊天记录也不会自动变成你的画像。"}, "candidates": {"t": "把对话与资料整理成知识", "s": "AI 先给出整理建议，你看过、点头之后，才会真正写进知识库。", "u": "在「整理知识」→「待你核对的建议」里逐条打开，对照来源和改动，确认后保存。", "n": "收到建议还没保存；有出处的内容也要你看一眼再确认。"}, "undo": {"t": "查看版本与撤销改动", "s": "每次写入都留有版本，写错了可以撤回，不会冲掉你后来自己改的内容。", "u": "在对应的写入记录里查看版本，先看撤销预览，再确认撤销。", "n": "撤销针对的是单次写入，不能把整个知识库退回到某一天。"}, "projects": {"t": "项目与相关对话", "s": "每个项目都能一键找到和它有关的历史对话。", "u": "打开项目卡片，展开关联列表，点进去就是原始对话。", "n": "找到关联只是线索，项目进展要你确认后才会更新。"}, "continuous": {"t": "让 AI 持续整理资料", "s": "在你划定的范围内，外部 AI 分批把资料完整读一遍，并记住读到了哪里。", "u": "先划定允许整理的范围，再让外部 AI 领取任务；进度在「整理知识」里查看。", "n": "读完不等于理解对了，整理结果仍需你核对。"}, "wiki": {"t": "知识 Wiki 与每日整理", "s": "沿着现有的知识目录，把资料一步步整理成有出处可查的 Wiki。", "u": "在知识 Wiki 页查看批次、待处理和进度，可随时暂停或继续。", "n": "每天自动整理需要另外设定时任务，开启 Wiki 不会自动安排。"}, "butler": {"t": "管家能帮你做什么", "s": "管家可以用本机模型、外部服务或本机 Hermes 回答问题，也能在你允许后帮你操作界渡。", "u": "在管家「设置」里选好模型和可用资料；需要它动手时打开工具，并把每项操作设为禁止、每次确认或允许。", "n": "没打开或没授权的事，它不会去做；外部模型可能按用量收费。"}, "protection": {"t": "密码保护", "s": "默认像普通文件夹一样直接用；需要时，可以给资料加上密码保护。", "u": "「设置」→「需要时设置密码保护」，设好新密码即可启用，之后按需解锁或锁定。", "n": "导出的明文和外部原件不在保护范围内。"}, "export": {"t": "打开原件与解除保护", "s": "有权限时可以直接打开原件；不再需要保护时，可以把加密资料还原成普通文件。", "u": "在「知识」里打开原件；解除保护在「设置」里进行，过程中会提示同名冲突。", "n": "这不是恢复已删除的资料，也不会上传到任何地方。"}, "resources": {"t": "后台做搜索准备", "s": "新资料会在后台慢慢做好搜索准备；你在聊天时，它会自动让路不抢资源。", "u": "首页能看到搜索准备的进度；需要时可以手动重做或取消。", "n": "搜索准备还没跟上时，最新的资料可能暂时搜不到。"}, "package": {"t": "启动与运行", "s": "程序和运行需要的文件都集中放好，用界渡自己的入口启动和关闭。", "u": "平时从界渡入口打开；遇到问题到「故障排查」查看运行状态，也可以在那里重启。", "n": ""}, "unfinished": {"t": "还没做完的功能", "s": "一键还原整个知识库、任意格式无损转换、所有 AI 全部历史自动保存、无人值守整理全库，目前都还没做完。", "u": "碰到这类需求先缩小范围，原件和已有的恢复记录都会保留。", "n": ""}, "packages": {"t": "交给外部 AI 整理", "s": "把选中的对话打成整理包，交给任意 AI 处理，再把结果导回来变成整理建议。", "u": "「整理知识」→「交给外部 AI 整理」：选资料、生成并下载整理包；拿到结果后点「导入外部 AI 返回结果」。", "n": "整理包导出后就离开了你的电脑，发给谁由你决定；导回来的结果仍需你核对。"}, "provider": {"t": "选择外部模型服务", "s": "管家可以接入兼容的外部模型服务，地址和密钥单独填写、单独保存。", "u": "管家「设置」→「模型」→「外部服务」：选服务商、填地址和密钥，读取可选模型后保存。", "n": "网页搜索默认关闭，需要单独开启；外部服务可能按用量收费。"}, "analysis": {"t": "知识关系分析", "s": "可以看看哪些资料意思相近，帮你发现关联。", "u": "目前还没有完整的入口，只适合需要时辅助查看。", "n": "相似和连线只是线索，不能当作事实。"}, "hermes_chat": {"t": "用本机 Hermes 聊天", "s": "电脑上装好了 Hermes，就能直接让它在管家里回答问题。", "u": "管家「设置」→「模型」→「Hermes」→「检测并使用」，然后回到管家提问。", "n": "不会带上 Hermes 原来的会话和记忆；Hermes 用的模型服务可能收费。"}, "software_update": {"t": "安装与检查更新", "s": "Windows 版有安装包，装好后可以在设置里检查更新。", "u": "「设置」→「关于界渡与更新」→「检查更新」。", "n": "安装包暂时没有微软发布者签名，安装时 Windows 可能提示「未知发布者」。"}};
  let productData=null,productGroup='read',productRequest=0;
  const productOpen=new Set();
  function renderProductHelp(){
    if(!productData)return;
    const query=$('#butlerProductSearch').value.trim().toLocaleLowerCase(),group=productGroups.find(g=>g.id===productGroup)||productGroups[0];
    const topics=productData.topics.filter(t=>(query||group.topics.includes(t.id))&&(!query||[productCopy[t.id]?.t,productCopy[t.id]?.s,productCopy[t.id]?.u,productCopy[t.id]?.n,productTitles[t.id],t.title].join(' ').toLocaleLowerCase().includes(query)));
    const navigation=$('#butlerProductGroups');if(!navigation.children.length)navigation.replaceChildren(...productGroups.map(g=>{const b=button('',()=>{productGroup=g.id;$('#butlerProductSearch').value='';renderProductHelp();$('#butlerProductTopics').scrollTop=0});b.className='product-help-group';b.dataset.group=g.id;b.setAttribute('aria-current',g.id===productGroup&&!query?'true':'false');const title=document.createElement('strong'),note=document.createElement('small');title.textContent=g.title;note.textContent=g.note;b.append(title,note);return b}));for(const b of navigation.children)b.setAttribute('aria-current',b.dataset.group===productGroup&&!query?'true':'false');
    $('#butlerProductGroupTitle').textContent=query?'搜索结果':group.title;
    $('#butlerProductCount').textContent=query?`${topics.length} 项结果 · 全部 ${productData.topics.length} 项功能`:`${topics.length} 项功能`;
    const host=$('#butlerProductTopics');host.replaceChildren();
    if(!topics.length){const p=document.createElement('p');p.className='product-help-empty';p.textContent='没有找到相关功能。试试“搜索”“对话”或“知识”。';host.append(p);return}
    for(const topic of topics){
      const copy=productCopy[topic.id]||{t:productTitles[topic.id]||topic.title,s:topic.needs_recheck?'':topic.summary,u:topic.needs_recheck?'':topic.usage,n:''};
      const friendly=copy.t;const details=document.createElement('details');details.className='product-help-topic';details.dataset.topic=topic.id;details.open=productOpen.has(topic.id);
      const summary=document.createElement('summary');summary.setAttribute('aria-label',friendly+(details.open?'，收起用法':'，展开用法'));
      const text=document.createElement('span'),title=document.createElement('strong'),short=document.createElement('span');text.className='product-help-topic-text';title.textContent=friendly;short.textContent=copy.s;text.append(title,short);summary.append(text);
      if(topic.id==='unfinished'){const status=document.createElement('span');status.className='product-help-status unfinished';status.textContent='未完成';summary.append(status)}
      const arrow=document.createElement('span');arrow.className='product-help-chevron';arrow.setAttribute('aria-hidden','true');summary.append(arrow);details.append(summary);
      const body=document.createElement('div');body.className='product-help-topic-body';
      for(const [label,value,cls] of [['怎么用',copy.u,'how'],['留意',copy.n,'note']]){if(!value)continue;const row=document.createElement('div');row.className='product-help-row '+cls;const h=document.createElement('h4'),p=document.createElement('p');h.textContent=label;p.textContent=value;row.append(h,p);body.append(row)}
      const route=productRoutes[topic.id]||({hermes_chat:['butler','回到管家'],software_update:['protection','打开设置']})[topic.id];if(route)body.append(button(route[1]+' →',()=>{$('#butlerProductDialog').close();switchPage(route[0])},'product-help-entry'));
      details.append(body);
      details.addEventListener('toggle',()=>{summary.setAttribute('aria-label',friendly+(details.open?'，收起用法':'，展开用法'));if(details.isConnected)details.open?productOpen.add(topic.id):productOpen.delete(topic.id)});host.append(details);
    }
  }
  $('#butlerProductSearch').addEventListener('input',()=>{renderProductHelp();$('#butlerProductTopics').scrollTop=0});
  $('#butlerProductHelp').onclick=async()=>{
    drawer(false,false);const dialog=$('#butlerProductDialog'),host=$('#butlerProductTopics'),request=++productRequest;dialog.showModal();
    if(!productData){host.textContent='正在读取功能说明…';host.setAttribute('aria-busy','true')}
    try{const data=await api('/api/butler/product-help');if(request!==productRequest||!dialog.open)return;const changed=JSON.stringify(productData)!==JSON.stringify(data);productData=data;if(changed||!host.querySelector('details'))renderProductHelp()}catch(e){if(request===productRequest&&dialog.open&&!isRequestCancelled(e)){host.textContent=errorText(e)}}finally{if(request===productRequest)host.setAttribute('aria-busy','false')}
  };
  function renderJob(value){
    job=currentJob(value)||null;window.ButlerControls?.job(job);if(job?.kind==='translation')renderTranslation(job);busy();$('#butlerRunStatus').hidden=!(job&&(!terminal.has(job.state)||job.state==='failed'));
    const recover=!!job?.recovery_available;$('#butlerRecoveryBar').hidden=!recover;$('#butlerAnswerDirectly').disabled=!!job&&recovering.has(job.id);$('#butlerRecoveryNote').textContent=job?.reasoning_notice||'尚未形成答案。可只在本轮跳过思考，原记录保留。';
    $('#butlerProgress').textContent=job?(job.stage+(job.error?'：'+job.error:'')):'准备就绪';
    $('#butlerStepList').replaceChildren(...(job?.steps||[]).map(s=>{const li=document.createElement('li');li.textContent=s.label;return li}));
    $('#butlerJobSnapshot').hidden=!job?.details?.budget;$('#butlerJobSnapshot').onclick=()=>job&&openSnapshot(job.id);
    for(const article of nodes.values())if(article.dataset.recoveryJob)article.querySelector('.butler-recovery-result')?.toggleAttribute('hidden',article.dataset.recoveryJob===job?.id);
    if(job&&terminal.has(job.state)&&job.state!=='completed')syncDraft(job);
    const tick=()=>{$('#butlerElapsed').textContent=job?' · '+Math.max(0,Math.round(((terminal.has(job.state)?Date.parse(job.updated):Date.now())-Date.parse(job.created))/1000))+'秒':'';for(const d of drafts.values())if(d.thought)thoughtLabel(d.thought,currentJob(knownJobs.get(d.id))||{state:'running'})};
    clearInterval(elapsedTimer);tick();if(job&&!terminal.has(job.state))elapsedTimer=setInterval(tick,1000);
  }
  function actionButton(label,name,action){const b=button('',action,'butler-message-action');b.append(icon(name));b.title=label;b.setAttribute('aria-label',label);return b;}
  async function copyMessage(text){try{await navigator.clipboard.writeText(text);showToast('已复制')}catch(_){showToast('复制未成功，请选中文字复制')}}
  function resizeInput(){const input=$('#butlerQuestion');input.style.height='0px';input.style.height=Math.max(60,Math.min(180,Math.max(60,innerHeight*.25),input.scrollHeight))+'px';input.style.overflowY=input.scrollHeight>input.clientHeight?'auto':'hidden';}
  function rememberDraft(){saveInputDraft(draftKey(),$('#butlerQuestion').value);resizeInput();busy();}
  function editQuestion(text){const input=$('#butlerQuestion');if(input.value.trim()&&input.value!==text){pendingDraft={key:draftKey(),text};$('#butlerDraftPreview').textContent=text;$('#butlerDraftDialog').showModal();return}input.value=text;rememberDraft();input.focus();}
  $('#butlerKeepDraft').onclick=()=>{$('#butlerDraftDialog').close();$('#butlerQuestion').focus()};
  $('#butlerAppendDraft').onclick=()=>{if(!pendingDraft||pendingDraft.key!==draftKey()){$('#butlerDraftDialog').close();return}const input=$('#butlerQuestion'),combined=input.value+'\n\n'+pendingDraft.text;if(combined.length>input.maxLength){showToast('追加后超过输入上限，现有草稿已保留');return}input.value=combined;rememberDraft();$('#butlerDraftDialog').close();input.focus();showToast('已追加到草稿，尚未发送')};
  function sourcesPanel(message){
    const wrap=document.createElement('div');wrap.className='butler-message-actions';
    if(message.content)wrap.append(actionButton(message.role==='user'?'复制提问':'复制回答','clipboard-document',()=>copyMessage(message.content)));
    if(message.role==='user'){wrap.append(actionButton('编辑提问','pencil-square',()=>editQuestion(message.content)));return wrap}
    if(message.sources.length){const count=new Set(message.sources.map(s=>s.source_path)).size;const b=button('',()=>openEvidence(message));b.title='查看回答来源';b.append(icon('book-open'),document.createTextNode('来源 · '+count));wrap.append(b)}
    wrap.append(actionButton('本轮详情','ellipsis-horizontal',()=>openEvidence(message,true)));return wrap;
  }
  function openEvidence(message,detailsOnly=false){
    $('#butlerEvidenceTitle').textContent=detailsOnly?'本轮详情':'回答来源';const host=$('#butlerEvidenceBody');host.replaceChildren();
    if(!detailsOnly){const ids=new Set([...message.content.matchAll(/\[(S\d+)\]/g)].map(m=>m[1]));for(const [label,items] of [['回答标注的引用',message.sources.filter(s=>ids.has(s.id))],['这次搜到的相关资料（不一定都用在回答里）',message.sources.filter(s=>!ids.has(s.id))]]){if(!items.length)continue;const h=document.createElement('h3');h.textContent=label;host.append(h);for(const source of items){const filename=sourceLabel(source),siblings=message.sources.filter(x=>x.source_path===source.source_path),ambiguous=new Set(message.sources.filter(x=>sourceLabel(x)===filename).map(x=>x.source_path)).size>1;const b=button((ambiguous&&!source.kind?.startsWith('product_')?source.source_path:filename)+(siblings.length>1?` · 片段${siblings.findIndex(x=>x.id===source.id)+1}/${siblings.length}`:''),()=>openSource(message.job,source.id),'butler-source-link');b.title=filename+' · '+(source.version||'');host.append(b)}}}
    const unmatched=citationNote(message);if(unmatched)host.append(unmatched);
    const info=generationInfo(message);if(info){info.open=true;host.append(info)}
    host.append(button('查看当时的运行记录',()=>openSnapshot(message.job)));
    if(message.reasoning){const explanation=document.createElement('p');explanation.textContent='中文概述由原记录对应的模型按需生成，并非原始思考全文，可能简化或误解内容。原始思考未完成时，概述只帮助理解已生成部分；完整原文保留在下面。';host.append(explanation);const details=document.createElement('details');const summary=document.createElement('summary');summary.textContent='查看思考原文';const pre=document.createElement('pre');pre.textContent=message.reasoning;details.append(summary,pre);host.append(details)}
    $('#butlerEvidenceDialog').showModal();
  }
  function answerMarkdown(text){
    const inline=value=>esc(value).replace(/`([^`\n]+)`|\*\*([^*\n]+)\*\*/g,(_,code,bold)=>code!==undefined?'<code>'+code+'</code>':'<strong>'+bold+'</strong>');
    const output=[];let list=[],kind='',listStart=1,paragraph=[],code=null;
    const flushParagraph=()=>{if(paragraph.length){output.push('<p>'+inline(paragraph.join('\n'))+'</p>');paragraph=[]}};
    const flushList=()=>{if(list.length){output.push('<'+kind+(kind==='ol'?' start="'+listStart+'"':'')+'>'+list.map(x=>'<li>'+inline(x)+'</li>').join('')+'</'+kind+'>');list=[];kind=''}};
    for(const raw of String(text||'').replace(/\r\n/g,'\n').split('\n')){const line=raw.trim();if(line.startsWith('```')){flushParagraph();flushList();if(code===null)code=[];else{output.push('<pre><code>'+esc(code.join('\n'))+'</code></pre>');code=null}continue}if(code!==null){code.push(raw);continue}if(!line){flushParagraph();flushList();continue}const heading=line.match(/^(#{1,4})\s+(.+)$/),bullet=line.match(/^([-*]|\d+[.)])\s+(.+)$/);if(heading){flushParagraph();flushList();output.push('<h4>'+inline(heading[2])+'</h4>')}else if(bullet){flushParagraph();const next=/\d/.test(bullet[1])?'ol':'ul';if(kind&&kind!==next)flushList();if(!list.length)listStart=parseInt(bullet[1],10)||1;kind=next;list.push(bullet[2])}else{flushList();paragraph.push(line)}}flushParagraph();flushList();if(code!==null)output.push('<pre><code>'+esc(code.join('\n'))+'</code></pre>');return output.join('');
  }
  function thoughtLabel(thought,value={}){const ended=value.reasoning_finished_at,stopped=['canceled','failed','interrupted'].includes(value.state)||(value.finish_reason==='length'&&!value.content),active=value.state==='running'&&!ended;const label=active?'正在思考':stopped?'思考已停止':'已思考';const start=Date.parse(value.reasoning_started_at),end=ended?Date.parse(ended):active?Date.now():NaN;thought.label.textContent=label+(Number.isFinite(start)&&Number.isFinite(end)?' · '+Math.max(0,Math.round((end-start)/1000))+'秒':'');}
  function thoughtNode(text,value={},open=false){const details=document.createElement('details');details.className='butler-thought';details.open=false;const summary=document.createElement('summary'),label=document.createElement('span');summary.append(icon('light-bulb'),label);const content=document.createElement('div');content.className='butler-thought-content';content.textContent=text;details.append(summary,content);const thought={details,content,label,summary,rawText:text};details.addEventListener('toggle',()=>{if(details.open)content.textContent=thought.rawText});thoughtLabel(thought,value);originalNote(thought,text);const parent=value.job||value.id;if(parent){thoughts.set(parent,thought);const tools=document.createElement('div');tools.className='butler-translation-tools';const translate=button('中文概述',async()=>{translate.disabled=true;try{await apiPost(`/api/butler/jobs/${parent}/translate`,{});await refreshConversation()}catch(e){feedback(errorText(e))}finally{translate.disabled=!!translations.get(parent)&&!terminal.has(translations.get(parent).state)}});translate.disabled=['running','queued'].includes(value.state);thought.translate=translate;const translated=document.createElement('div');translated.className='butler-translation';translated.hidden=true;thought.translated=translated;translate.onclick=((action)=>event=>{event.preventDefault();event.stopPropagation();details.open=true;action()})(translate.onclick);tools.append(translate);summary.append(tools);content.before(translated);if(translations.has(parent))renderTranslation(translations.get(parent))}return thought;}
  function originalNote(thought,text){thought.details.querySelector('.butler-thought-original')?.remove();if(!text)return;const latin=(text.match(/[A-Za-z]/g)||[]).length,han=(text.match(/[\u4e00-\u9fff]/g)||[]).length;const note=document.createElement('small');note.className='butler-thought-original';note.textContent='模型思考原文 · '+(latin>Math.max(30,han*2)?'以英文为主，未翻译':han>latin*2?'以中文为主':'混合语言')+'。可按需生成中文概述。';(thought.originalDisclosure||thought.details).append(note)}
  function renderTranslation(value){
    const previous=translations.get(value.parent_job);if(previous&&previous.id!==value.id&&(!value.created||Date.parse(previous.created)>Date.parse(value.created)))return;const same=previous?.id===value.id?previous:null;value={...same,...value,preview:value.preview??same?.preview??''};translations.set(value.parent_job,value);const thought=thoughts.get(value.parent_job);if(!thought)return;
    if(!thought.originalDisclosure){const raw=document.createElement('details'),summary=document.createElement('summary');raw.className='butler-original-disclosure';summary.textContent='查看思考原文';thought.content.replaceWith(raw);raw.append(summary,thought.content);const original=thought.details.querySelector('.butler-thought-original');if(original)raw.append(original);thought.originalDisclosure=raw}
    thought.translated.hidden=false;thought.translated.replaceChildren();const label=document.createElement('b');label.textContent='中文概述 · 非原文';label.title='按需生成的中文概述，并非原始思考全文；可能有偏差，请核对原文';const note=document.createElement('p');const budget=value.details?.budget||{};note.textContent=(budget.original_incomplete?'原始思考未完成。':'')+(budget.excerpt?`概述范围 · 原文前${budget.translated_characters}字 / 共${budget.source_characters}字。`:'')+(value.state==='completed'?(value.finish_reason==='length'?'概述未完成：已达到生成额度上限。':''):terminal.has(value.state)?'概述已停止，下面的内容没写完。'+(value.error||''):'正在生成中文概述…');const body=document.createElement('div'),obsolete=value.requested?.translation_format_version!==3;if(obsolete)note.textContent='旧版中文说明未通过质量核验，请生成中文概述。历史记录已保留。';else body.innerHTML=answerMarkdown(value.preview||'');note.hidden=!note.textContent;thought.translated.append(label,note,body);thought.translate.disabled=!terminal.has(value.state);thought.translate.textContent=!obsolete&&value.state==='completed'&&value.finish_reason==='stop'?'中文概述':'生成中文概述';
  }
  function generationInfo(value){const requested=value.requested||{},effective=value.effective||{};if(!Object.keys(requested).length)return null;const details=document.createElement('details');details.className='butler-generation-info';const summary=document.createElement('summary');summary.textContent='本轮设置';const p=document.createElement('p');p.textContent=effective.provider==='hermes'?'通过本机 Hermes 生成；思考和输出额度由 Hermes 管理，界渡的本机模型上限不应用于本轮。':`思考${requested.thinking?'开启':'关闭'}。`+(effective.model_used===false?'本轮直接读取运行状态，未使用模型。':effective.output_limit_source==='service_default'?'输出长度由服务决定。':effective.max_output_tokens?`这次最多能生成 ${effective.max_output_tokens} 字数额度，思考和回答一起算。`:'尚未开始模型生成。');details.append(summary,p);return details;}
  function messageNode(message){
    if(nodes.has(message.id))return;
    
    if(message.role==='assistant'){completedJobs.add(message.job);drafts.get(message.job)?.article.remove();drafts.delete(message.job);}
    const article=document.createElement('article');article.className='butler-message '+message.role;article.dataset.messageId=message.id;
    const who=document.createElement('b');who.textContent=message.role==='user'?'你':'管家';const body=document.createElement('div');body.className='butler-message-body';
    if(message.role==='user')body.textContent=message.content;else{body.innerHTML=answerMarkdown(displayText(message.content,message.sources));decorateCitations(body)}article.append(who);if(message.reasoning)article.append(thoughtNode(message.reasoning,{...message,state:'completed'},false).details);const images=messageImages(message);if(images)article.append(images);article.append(body);if(message.role==='user')article.append(sourcesPanel(message));
    if(message.role==='assistant'){const unmatched=citationNote(message);if(unmatched)article.append(unmatched);if(message.requested?.operation==='direct_answer'){const note=document.createElement('p');note.className='butler-output-notice';note.textContent='本轮已按你的选择跳过思考，长期偏好保持。';article.append(note)}if(message.reasoning_notice&&message.content){const note=document.createElement('p');note.className='butler-output-notice';note.textContent=message.reasoning_notice;article.append(note)}if(!message.content&&message.requested?.thinking){article.dataset.recoveryJob=message.job;updateRecovery(article,message.job);}if(message.output_notice&&message.content){const notice=document.createElement('p');notice.className='butler-output-notice';notice.textContent=message.output_notice;article.append(notice)}const chips=sourceChips(message);if(chips)article.append(chips);article.append(sourcesPanel(message));}reading.append(article);nodes.set(message.id,article);
  }
  function ensureDraft(id){
    let draft=drafts.get(id);if(draft)return draft;
    flushSwap();setEmptyView(false);
    const article=document.createElement('article');article.className='butler-message streaming';const b=document.createElement('b');b.textContent='管家';const body=document.createElement('div');body.className='butler-message-body';const notice=document.createElement('p');notice.className='butler-output-notice';article.append(b,body,notice);reading.append(article);draft={id,article,body,notice,text:'',reasoning:'',thought:null};drafts.set(id,draft);return draft;
  }
  function updateDraft(draft,channel,text){
    if(channel==='reasoning'){draft.reasoning=text;if(!draft.thought){draft.thought=thoughtNode('',{...knownJobs.get(draft.id),state:'running'},false);draft.body.before(draft.thought.details)}draft.thought.rawText=text;if(draft.thought.details.open)draft.thought.content.textContent=text;thoughtLabel(draft.thought,knownJobs.get(draft.id)||{state:'running'});}
    else {draft.text=text;if(draft.answerFrame==null)draft.answerFrame=requestAnimationFrame(()=>{draft.answerFrame=null;if(drafts.get(draft.id)!==draft)return;draft.body.innerHTML=answerMarkdown(displayText(draft.text).slice(0,65536));decorateCitations(draft.body);if(draft.text.length>65536)draft.body.append(document.createTextNode('（内容较长，完整原文保存在本轮记录。）'));changed()});}
  }
  function delta(data){
    if(data.kind==='translation'){const current=translations.get(data.parent_job),existing=current?.id===data.id?current:knownJobs.get(data.id);if(!existing){refreshConversation();return}if(current&&current.id!==data.id&&Date.parse(current.created)>Date.parse(existing.created))return;const previous=existing.preview||'';if([...previous].length!==data.offset){refreshConversation();return}renderTranslation({...existing,...data,preview:previous+data.text});changed();return}
    if(completedJobs.has(data.id))return;
    if(data.reasoning_started_at||data.reasoning_finished_at){const existing=knownJobs.get(data.id)||{id:data.id,state:'running'};knownJobs.set(data.id,{...existing,reasoning_started_at:data.reasoning_started_at||existing.reasoning_started_at,reasoning_finished_at:data.reasoning_finished_at||existing.reasoning_finished_at})}
    const draft=ensureDraft(data.id),channel=data.channel||'answer',previous=channel==='reasoning'?draft.reasoning:draft.text;
    if([...previous].length!==data.offset){refreshConversation();return;}
    updateDraft(draft,channel,previous+data.text);if(channel==='reasoning')changed();
  }
  function syncDraft(value){
    if(value?.kind==='translation'){renderTranslation(value);return}
    value=currentJob(value);if(value&&completedJobs.has(value.id))return;
    if(!value||value.state==='completed'||!(value.preview||value.reasoning||drafts.has(value.id)))return;
    const draft=ensureDraft(value.id);
    for(const [channel,text] of [['answer',value.preview],['reasoning',value.reasoning]]){const old=channel==='reasoning'?draft.reasoning:draft.text;if(text&&[...text].length>=[...old].length)updateDraft(draft,channel,text)}
    draft.notice.textContent=value.preview&&terminal.has(value.state)?'已停止生成，下面的内容没写完。':'';
    
    if(draft.thought){thoughtLabel(draft.thought,value);if(terminal.has(value.state)&&!draft.stopped){draft.thought.details.open=false;draft.stopped=true}if(draft.thought.translate)draft.thought.translate.disabled=!terminal.has(value.state);}
    if(terminal.has(value.state)&&!draft.info){draft.info=button('本轮详情',()=>openEvidence({...value,job:value.id,content:value.preview||'',sources:[]},true));draft.info.className='butler-message-actions';draft.article.append(draft.info)}
  }
  /* 空对话才展示欢迎光核；有消息时类名与 hidden 双保险隐藏，避免任何样式层再把它顶出来遮挡正文 */
  function setEmptyView(empty){const chat=$('#butler .butler-chat');if(chat)chat.classList.toggle('is-empty',!!empty);const welcome=$('#butler .butler-welcome');if(welcome){welcome.hidden=!empty;welcome.setAttribute('aria-hidden',empty?'false':'true')}}
  let pendingSwap=false,swapTimer=0;
  function flushSwap(){clearTimeout(swapTimer);if(!pendingSwap)return;pendingSwap=false;reading.classList.remove('is-switching');reading.replaceChildren()}
  function renderConversation(data,reset=false){
    flushSwap();
    if(reset){reading.replaceChildren();nodes.clear();drafts.clear();completedJobs.clear();knownJobs.clear();thoughts.clear();translations.clear();follow=true;}
    $('#butlerConversationTitle').textContent=data.session.title||'新对话';
    for(const value of data.jobs)currentJob(value);
    for(const m of data.messages){messageNode(m);if(m.role==='user'){const run=data.jobs.find(j=>j.id===m.job);if(run&&terminal.has(run.state)&&run.state!=='completed')syncDraft(run)}}
    for(const article of nodes.values())if(article.dataset.recoveryJob)updateRecovery(article,article.dataset.recoveryJob);
    for(const translation of [...data.jobs].reverse())if(translation.kind==='translation')renderTranslation(translation);
    setEmptyView(!data.messages.length);
    const latest=data.jobs.find(j=>!terminal.has(j.state))||data.jobs[0];renderJob(latest);syncDraft(latest);
    box.querySelector('.butler-empty')?.remove();syncEmptyState();changed();
  }
  async function refreshConversation(){const sid=selected,version=epoch;try{if(sid){const data=await api('/api/butler/sessions/'+sid);if(version===epoch&&sid===selected)renderConversation(data)}}catch(e){if(version===epoch)feedback(errorText(e))}}
  /* B2-r4：对话列表的首帧快照（按知识库分开存，只存 id / 标题 / 时间）与骨架 */
  const sessionsSnapshot=rows=>{try{if(typeof firstFrameSave==='function')firstFrameSave('butler.sessions',(rows||[]).slice(0,40).map(({id,title,updated,created})=>({id,title,updated,created})))}catch(_){}};
  function paintSessionsPlaceholder(){const c=$('#butlerSessions');if(!c||c.dataset.loaded)return;const snap=typeof firstFrameRead==='function'?firstFrameRead('butler.sessions'):null;
    if(Array.isArray(snap)&&snap.length){renderSessions(snap,{snapshot:true});return}
    if(!c.children.length&&typeof skeletonList==='function')c.innerHTML=skeletonList(6,{label:'正在读取对话…',variant:'is-butler'})}
  /* B2-r4：首次读取失败时，骨架和同步扫光都要退出——没有快照就落成一句可重试的空态，有快照就保留上次的列表 */
  function settleSessionsAfterError(){const c=$('#butlerSessions');if(!c)return;c.classList.remove('is-syncing');c.removeAttribute('aria-busy');
    if(c.querySelector('[data-skeleton]')||!c.children.length){c.innerHTML='<div class="butler-sessions-failed" role="status"><p>对话列表暂时读不到</p><button type="button" class="secondary" data-butler-retry>重新读取</button></div>';c.querySelector('[data-butler-retry]').onclick=()=>window.loadButler?.()}}
  function renderSessions(rows,{snapshot=false}={}){sessionRows=rows;
    const container=$('#butlerSessions');container.replaceChildren();container.classList.toggle('is-syncing',snapshot);if(!snapshot){container.dataset.loaded='1';sessionsSnapshot(rows)}
    let lastGroup='';const today=new Date();today.setHours(0,0,0,0);const yesterday=new Date(today);yesterday.setDate(today.getDate()-1);
    for(const s of rows){const stamp=new Date(s.updated||s.created),group=stamp>=today?'今天':stamp>=yesterday?'昨天':'更早';if(group!==lastGroup){const heading=document.createElement('h3');heading.className='butler-session-group';heading.textContent=group;container.append(heading);lastGroup=group}const row=document.createElement('div');row.className='butler-session-row';const open=button('',()=>select(s.id),'butler-session-open');const label=document.createElement('span');label.className='butler-session-title';label.textContent=s.title;open.append(label);open.title=s.title;if(s.id===selected){open.setAttribute('aria-current','true');$('#butlerConversationTitle').textContent=s.title}const more=button('',()=>{menuSession=s.id;popup($('#butlerSessionMenu'),more)},'butler-session-more');more.append(icon('ellipsis-horizontal'));more.setAttribute('aria-label','对话“'+s.title+'”的更多操作');more.setAttribute('aria-haspopup','menu');row.append(open,more);container.append(row);}

  }
  async function updateSessions(){const version=epoch;try{const data=await api('/api/butler/sessions');if(version===epoch)renderSessions(data.sessions)}catch(e){feedback(errorText(e))}}
  function runtime(value){window.ButlerControls?.runtime(value);busy();}
  function connect(){
    stream?.close();const version=++epoch,sid=selected;stream=new EventSource('/api/butler/events?sid='+encodeURIComponent(sid));
    const handle=(name,fn)=>stream.addEventListener(name,event=>{if(version!==epoch)return;try{fn(JSON.parse(event.data))}catch(e){feedback(errorText(e))}});
    handle('snapshot',data=>{renderSessions(data.sessions);runtime(data.runtime);if(data.conversation)renderConversation(data.conversation);else{flushSwap();if(!nodes.size){if(!reading.children.length)setEmptyView(true);renderJob(null)}}});
    handle('delta',delta);handle('job',renderJob);handle('tool_activity',data=>{window.ButlerControls?.activity(data);refreshConversation()});handle('refresh',()=>refreshConversation());handle('runtime',runtime);
    handle('session_changed',()=>updateSessions());handle('session_restored',()=>updateSessions());
    handle('sessions_changed',()=>{if(selected)api('/api/butler/sessions/'+selected).catch(()=>select(''));updateSessions()});
    handle('session_deleted',data=>{if(data.id===selected)select('');else updateSessions()});
    handle('unavailable',data=>{stream.close();flushSwap();feedback(data.message);busy()});
    stream.onerror=()=>{if(version!==epoch)return;flushSwap();$('#butlerModel').textContent='连接中断，正在恢复…'};
  }
  function select(sid,transfer=false){drawer(false,false);const previous=draftKey(),row=inputDraft(previous);if($('#butlerQuestion').value!==row.text)saveInputDraft(previous,$('#butlerQuestion').value);const carry=transfer?{...inputDraft(previous)}:null;selected=sid;if(carry){saveInputDraft(draftKey(),carry.text,carry.revision);saveInputDraft(previous,'')}pendingDraft=null;if($('#butlerDraftDialog').open)$('#butlerDraftDialog').close();restoreInputDraft();window.ButlerControls?.setSession(sid);if(!transfer)restoreAttachmentDrafts(sid);const listed=sid?sessionRows.find(s=>s.id===sid):null;$('#butlerConversationTitle').textContent=listed?.title||'新对话';if(listed&&reading.children.length){pendingSwap=true;reading.classList.add('is-switching');clearTimeout(swapTimer);swapTimer=setTimeout(flushSwap,8000)}else{pendingSwap=false;reading.classList.remove('is-switching');reading.replaceChildren();setEmptyView(true)}localStorage.setItem(memoryKey(),sid);nodes.clear();drafts.clear();completedJobs.clear();knownJobs.clear();thoughts.clear();translations.clear();renderJob(null);syncEmptyState();follow=true;connect();}
  async function trash(sid){try{await apiPost(`/api/butler/sessions/${sid}/archive`,{});if(selected===sid)select('');await updateSessions();showToast('已归档对话，可从已归档对话中恢复')}catch(e){feedback(errorText(e))}}
  async function trashList(){const data=await api('/api/butler/sessions?deleted=true',{ttl:0,force:true});const c=$('#butlerTrashList');c.replaceChildren();if(!data.sessions.length)c.textContent='暂无已归档对话。';for(const s of data.sessions){const row=document.createElement('div');row.className='butler-session-row archive-conversation-row';const title=document.createElement('span');title.textContent=s.title;const actions=document.createElement('div');actions.className='row-actions';actions.append(button('取消归档',async()=>{try{await apiPost(`/api/butler/sessions/${s.id}/unarchive`,{});await trashList();await updateSessions();showToast('已取消归档')}catch(e){showToast(errorText(e))}}),button('永久删除…',()=>confirmDelete(s)));row.append(title,actions);c.append(row);}}
  const deleteDialog=document.createElement('dialog');deleteDialog.className='butler-dialog';deleteDialog.id='butlerDeleteConfirm';deleteDialog.innerHTML='<h2>删除这段对话？</h2><p id="butlerDeleteObject"></p><p class="delete-note">消息和运行记录将永久删除，无法恢复。独立原始档案保留。</p><p id="butlerDeleteError" role="alert"></p><div class="delete-actions"><button id="butlerDeleteCancel" type="button">取消</button><button id="butlerDeleteCommit" type="button" class="danger-button">删除</button></div>';$('#butler').append(deleteDialog);let deletion=null,deleteBusy=false;
  function confirmDelete(item){if(deleteBusy)return;deletion={id:item.id,title:item.title};$('#butlerDeleteObject').textContent=item.title;$('#butlerDeleteError').textContent='';$('#butlerDeleteCommit').disabled=false;$('#butlerDeleteCancel').disabled=false;deleteDialog.showModal();$('#butlerDeleteCancel').focus()}
  $('#butlerDeleteCancel').onclick=()=>{if(!deleteBusy)deleteDialog.close()};
  deleteDialog.addEventListener('cancel',e=>{if(deleteBusy)e.preventDefault()});
  $('#butlerDeleteCommit').onclick=async()=>{if(deleteBusy||!deletion)return;const target={...deletion},b=$('#butlerDeleteCommit'),cancel=$('#butlerDeleteCancel');deleteBusy=true;b.disabled=true;cancel.disabled=true;try{await apiPost(`/api/butler/sessions/${target.id}/delete`,{confirmed:true,expected_title:target.title});deleteDialog.close();if(selected===target.id)select('');await updateSessions();if($('#butlerTrashDialog').open)await trashList();showToast('已删除这段对话')}catch(e){$('#butlerDeleteError').textContent=errorText(e)}finally{deleteBusy=false;b.disabled=false;cancel.disabled=false}};
  $('#butlerPermanentDeleteSession').onclick=()=>{$('#butlerSessionMenu').hidePopover();const item=sessionRows.find(s=>s.id===menuSession);if(item)confirmDelete(item)};
  $('#butlerTrash').onclick=()=>{$('#butlerTrashDialog').showModal();trashList().catch(e=>{$('#butlerTrashList').textContent=errorText(e)})};
  $('#butlerNew').onclick=async()=>{
    if(newSessionPending())return;const ticket={key:draftKey(),workspace:memoryKey(),version:epoch,revision:inputDraft().revision,text:$('#butlerQuestion').value};creatingSession=ticket;busy();
    try{const s=await apiPost('/api/butler/sessions',{});if(creatingSession!==ticket||!newSessionPending())return;const edited=inputDraft(ticket.key).revision!==ticket.revision||$('#butlerQuestion').value!==ticket.text;select(s.id,edited);$('#butlerQuestion').focus()}
    catch(e){if(creatingSession===ticket&&newSessionPending())feedback(errorText(e))}finally{if(creatingSession===ticket){creatingSession=null;busy()}}
  };
  $('#butlerForm').onsubmit=async e=>{
    e.preventDefault();const question=$('#butlerQuestion').value.trim();if(newSessionPending()){feedback('正在创建新对话，输入已保留，请稍候再发送。');return}if(imageRestoring()){feedback('正在恢复图片草稿，请稍候。');return}if(window.ButlerControls?.canChat()!==true){const state=window.ButlerControls?.modelStatus?.();feedback(state==='loading'?'正在读取模型，请稍候。':state==='error'?'模型读取失败，请点击模型入口重试。':'请先选择已配置的模型；历史对话与设置仍可使用');$('#butlerChooseModel').focus();return}const imageRows=attachmentRows();if((!question&&!imageRows.length)||submitting||composing||(job&&!terminal.has(job.state)))return;if(imageRows.some(row=>row.state!=='ready')){feedback('请等待图片上传完成；失败图片请重试或移除。');return}if(imageRows.length&&!visionSupported()){feedback('当前模型不支持这些图片，请切换模型或移除图片。');return}const imageIds=imageRows.map(row=>row.metadata.id);
    const ticket={key:draftKey(),...inputDraft()},requestSession=selected,requestWorkspace=memoryKey();
    const thinking=$('#butlerThinking').getAttribute('aria-pressed')==='true';
    submitting=true;busy();feedback('正在保存请求…');
    try{let sid=requestSession;if(!sid){sid=(await apiPost('/api/butler/sessions',{})).id;if(memoryKey()!==requestWorkspace)return;if(selected===requestSession){select(sid,true);ticket.key=draftKey(sid)}}await apiPost(`/api/butler/sessions/${sid}/ask`,{question,attachments:imageIds,thinking,tools_enabled:window.ButlerControls?.toolsEnabled()===true,scope:$('#butlerScope').value,username:prefs.username==='我'?'':prefs.username||''});clearSentImages(ticket.key,imageIds);clearSubmittedDraft(ticket);if(memoryKey()===requestWorkspace&&sid===selected){await refreshConversation();follow=true;scrollLatest()}}
    catch(error){feedback(errorText(error))}finally{submitting=false;busy();}
  };
  const input=$('#butlerQuestion');input.addEventListener('input',rememberDraft);input.addEventListener('compositionstart',()=>{composing=true});input.addEventListener('compositionend',()=>{composing=false;imeUntil=performance.now()+80});
  input.addEventListener('keydown',e=>{if(e.key!=='Enter'||e.shiftKey)return;if(e.isComposing||composing||e.keyCode===229||performance.now()<imeUntil)return;e.preventDefault();if(!e.repeat)$('#butlerForm').requestSubmit()});
  $('#butlerCancel').onclick=async()=>{if(!job)return;const b=$('#butlerCancel');b.disabled=true;try{await apiPost(`/api/butler/jobs/${job.id}/cancel`,{});await refreshConversation()}catch(e){feedback(errorText(e))}finally{b.disabled=false}};
  async function readSource(append=false){const version=sourceEpoch,url=sourceURL;const data=await api(url+(sourceCursor?'?cursor='+encodeURIComponent(sourceCursor):''));if(version!==sourceEpoch)return;$('#butlerSourceTitle').textContent=sourceLabel(data.sent);$('#butlerSentSource').textContent=data.sent.content||'本轮正文因长度限制省略';$('#butlerSourceNote').textContent=`记录版本：${data.sent.version}。${data.version_changed?'原文已变化，下面是当前版本。':'这是这次回答用到的段落，不是全文。'}${data.error||''}`;$('#butlerCurrentSource').textContent=(append?$('#butlerCurrentSource').textContent:'')+(data.current?.content||data.current?.text||'');sourceCursor=data.current?.next_cursor||null;$('#butlerSourceNext').hidden=!sourceCursor;}
  async function openSource(jid,id){sourceEpoch++;sourceURL=`/api/butler/jobs/${jid}/sources/${id}`;sourceCursor=null;$('#butlerSourceTitle').textContent='正在读取来源';$('#butlerSentSource').textContent='';$('#butlerCurrentSource').textContent='';$('#butlerSourceNote').textContent='';$('#butlerSourceNext').hidden=true;$('#butlerSource').showModal();try{await readSource()}catch(e){$('#butlerSourceNote').textContent=errorText(e)}}
  $('#butlerSourceNext').onclick=async()=>{const b=$('#butlerSourceNext');b.disabled=true;try{await readSource(true)}catch(e){$('#butlerSourceNote').textContent=errorText(e)}finally{b.disabled=false}};
  async function openSnapshot(jid){$('#butlerSnapshotBody').textContent='正在读取保存的记录…';$('#butlerSnapshot').showModal();try{const data=await api(`/api/butler/jobs/${jid}/snapshot`),s=data.snapshot;const rows=[['记录时间',s.captured_at],['管家模型',s.local_model?.model],['模型状态',s.local_model?.state],['向量模型',s.vector_model?.state],['搜索准备待处理',s.evidence_queue?.pending],['最近一次搜索准备',s.evidence_queue?.last_result],['Hermes最近检查',s.hermes?.last_live_sync||s.hermes?.last_sync],['本轮检索',data.retrieval?.effective_mode],['检索说明',data.retrieval?.fallback_reason||'无'],['产品目录版本',data.retrieval?.catalog_version],['输入用量（字数额度）',data.budget?.input_tokens],['历史消息',data.budget?.history_messages]];$('#butlerSnapshotBody').innerHTML='<dl>'+rows.map(([k,v])=>`<dt>${esc(k)}</dt><dd>${esc(v??'未记录')}</dd>`).join('')+'</dl>'}catch(e){$('#butlerSnapshotBody').textContent=errorText(e)}}
  window.leaveButler=()=>{flushSwap();drawer(false,false);document.querySelectorAll('#butler [popover]').forEach(p=>{if(p.matches(':popover-open'))p.hidePopover()});imageRestoreRequests.clear();epoch++;stream?.close();stream=null;clearInterval(elapsedTimer)};
  window.loadButler=async()=>{if(activePage!=='butler')return;loadChoices();if(stream)return;paintSessionsPlaceholder();try{const version=epoch;const data=await api('/api/butler/sessions');if(activePage!=='butler'||version!==epoch)return;const stored=selected||localStorage.getItem(memoryKey());selected=data.sessions.some(s=>s.id===stored)?stored:data.sessions[0]?.id||'';renderSessions(data.sessions);try{const legacy=sessionStorage.getItem(memoryKey()+'.draft');if(legacy!==null){if(stored===selected&&sessionStorage.getItem(draftKey())===null)saveInputDraft(draftKey(),legacy);sessionStorage.removeItem(memoryKey()+'.draft')}}catch(_){}restoreInputDraft();window.ButlerControls?.setSession(selected);restoreAttachmentDrafts(selected);await window.ButlerControls?.load();connect()}catch(e){settleSessionsAfterError();feedback(errorText(e))}};
  if(activePage==='butler')window.loadButler();
})();
