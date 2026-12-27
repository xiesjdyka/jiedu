(() => {
  let selected='',stream=null,epoch=0,job=null,submitting=false,composing=false,imeUntil=0,follow=true,elapsedTimer=null;
  let settingsLoaded=false,sessionRows=[],creatingSession=null;
  let sourceURL='',sourceCursor=null,sourceEpoch=0;
  /* 只在换知识库时递增：弹窗里的异步回调用它判断自己是否还属于当前库（epoch 在同一个库里切对话也会变，不能拿来用） */
  let workspaceGeneration=0;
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
  /* 附件分两类：图片沿用原路径；文档一律按 application/octet-stream 上传，由后台读出文字（返回项带 kind/format/extract）。 */
  const IMAGE_TYPES=new Set(['image/png','image/jpeg','image/gif','image/webp']),IMAGE_EXTENSIONS=new Set(['png','jpg','jpeg','gif','webp']);
  const DOCUMENT_EXTENSIONS=new Set('md markdown txt text log csv tsv json jsonl yaml yml toml ini cfg conf xml html htm css scss sql py js mjs cjs ts tsx jsx vue java kt go rs c h cc cpp hpp cs php rb swift lua r sh bat cmd ps1 pdf docx xlsx pptx'.split(' '));
  const SECRET_EXTENSIONS=new Set(['env','pem','key','pfx','p12']),ATTACHMENT_LIMIT='最多 4 个，每个不超过 8 MB，合计不超过 16 MB。';
  const EXTRACT_TRIES=90;let documentSupport=null,extractTimer=0,extractTries=0;
  const fileExtension=name=>/\.([^.\\/]+)$/.exec(String(name||''))?.[1].toLowerCase()||'';
  function fileKind(file){const extension=fileExtension(file.name);if(IMAGE_TYPES.has(file.type)||(!file.type&&IMAGE_EXTENSIONS.has(extension)))return 'image';if(SECRET_EXTENSIONS.has(extension)||/^\.env(\.|$)/i.test(file.name))return 'secret';return DOCUMENT_EXTENSIONS.has(extension)?'document':''}
  const isDocument=row=>row.metadata?.kind==='document'||row.kind==='document',extractState=row=>isDocument(row)&&row.state==='ready'?row.metadata?.extract?.state||'':'';
  const countText=n=>n>=10000?(n/10000).toFixed(1).replace(/\.0$/,'')+' 万字':Number(n).toLocaleString('zh-CN')+' 字';
  const nameList=rows=>rows.map(imageName).join('、');
  let imageSessionPromise=null,imageRestoreSequence=0;
  const imageRestoreRequests=new Map(),imageDraftInfo=new Map(),imageRemovedIds=new Map();
  function attachmentRows(key=draftKey()){if(!imageDrafts.has(key))imageDrafts.set(key,[]);return imageDrafts.get(key)}
  function imageName(row){return row.file?.name||row.metadata?.filename||(isDocument(row)?'文档':'图片')}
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
  /* 附件现在能不能发：返回 null，或一句原因（images=true 时给「移除图片」按钮） */
  function attachmentIssue(rows=attachmentRows()){
    if(!rows.length)return null;const documents=rows.filter(isDocument),images=rows.filter(row=>!isDocument(row)),failed=rows.filter(row=>row.state==='failed'),unread=documents.filter(row=>extractState(row)==='failed');
    if(failed.length)return {text:nameList(failed)+' 没传上去，请重试或移除。'};
    if(rows.some(row=>row.state==='uploading'))return {text:'正在保存附件，完成后就能发送。'};
    if(rows.some(row=>row.state!=='ready'))return {text:'正在处理附件，请稍候。'};
    if(images.length&&!visionSupported())return {text:'当前模型看不了图片（'+nameList(images)+'）。换一个能看图的模型，或者移除图片'+(documents.length?'；文档会留着，移除后照样能发。':'。'),images:true};
    if(unread.length)return {text:nameList(unread)+' 没读出文字，请移除后再发送。'};
    if(documents.some(row=>extractState(row)==='pending'))return {text:extractTries>=EXTRACT_TRIES?'文档读取比平时久。可以再等等，或者先移除它。':'正在读取文档里的文字，读完就能发送。'};
    if(documents.length&&!$('#butlerQuestion').value.trim())return {text:'写一句想让管家拿这些文件做什么，再发送。'};
    return null;
  }
  /* 密码保护开着时提醒：附件暂存是明文。只看前端已有的保护状态，不另发请求；上锁时状态仍在，照样能判断 */
  function attachmentPrivacy(){const note=$('#butlerAttachmentPrivacy'),state=typeof protectionStatus==='undefined'?null:protectionStatus;if(note)note.hidden=!(state?.storage_enabled===true&&state.state!=='not_configured')}
  window.addEventListener('jiedu:protection',attachmentPrivacy);
  function imageControls(){
    attachmentPrivacy();
    const rows=attachmentRows(),locked=imageMutationLocked(),supported=visionSupported(),help=$('#butlerAttachmentHelp'),info=imageDraftInfo.get(draftKey());
    const unavailable=!supported&&documentSupport===false&&window.ButlerControls?.modernContract?.()!==true;
    $('#butlerAttach').disabled=locked||unavailable;$('#butlerImageInput').disabled=locked||unavailable;
    $('#butlerAttach').title=unavailable?'当前模型看不了图片，这个版本的界渡也还不能读取文档':'添加图片或文档 · '+ATTACHMENT_LIMIT;
    for(const b of $('#butlerAttachmentDrafts').querySelectorAll('[data-image-mutation]'))b.disabled=locked;
    const route=window.ButlerControls?.destination?.()||'选好模型后再决定交给谁';
    for(const line of $('#butlerAttachmentDrafts').querySelectorAll('.butler-attachment-route'))if(line.textContent!==route){line.textContent=route;line.title=route}
    for(const card of $('#butlerAttachmentDrafts').querySelectorAll('[data-kind=image]'))card.toggleAttribute('data-blocked',!supported);
    const notes=[],issue=attachmentIssue(rows),documents=rows.filter(isDocument);
    if(imageRestoring())notes.push('正在恢复本对话没发出去的附件…');
    else if(info?.error)notes.push('没能读到之前的附件，请重新打开本对话或刷新后重试。');
    if(issue)notes.push(issue.text);
    else if(documents.length)notes.push('管家会读文档里的文字；内容太长时只带上一部分。');
    else if(rows.length)notes.push($('#butlerQuestion').value.trim()?'图片按原图发送。':'只发图片时，管家会描述图片内容。');
    if(info?.extraCount)notes.push(`另有 ${info.extraCount} 个附件暂时核对不了，原件已保留并计入数量，不会自动发送。`);
    if(rows.length||info?.extraCount)notes.push(ATTACHMENT_LIMIT+`没发出去的附件保留 ${info?.retentionHours||24} 小时。`);
    const text=notes.join(' '),signature=text+(issue?.images?'|images':'');
    if(help.dataset.signature!==signature){help.dataset.signature=signature;help.textContent=text;if(issue?.images){const clear=button('移除图片',removeBlockedImages);clear.dataset.imageMutation='true';help.append(' ',clear)}}
    help.querySelectorAll('button').forEach(b=>{b.disabled=locked});
    help.hidden=!text;
  }
  async function removeBlockedImages(){const key=draftKey();for(const row of attachmentRows(key).filter(row=>!isDocument(row)))await removeImage(row,key);if(draftKey()===key)$('#butlerQuestion').focus()}
  function attachmentStatus(row){
    if(row.state==='uploading')return '正在保存…';if(row.state==='removing')return '正在移除…';
    if(row.state==='failed')return row.file?'没传上去':'请重新选择原文件';
    if(!isDocument(row)){const bytes=imageBytes(row);return (bytes>=104858?(bytes/1048576).toFixed(1)+' MB':Math.max(1,Math.round(bytes/1024))+' KB')+' · 已添加'}
    const extract=row.metadata?.extract||{},format=String(row.metadata?.format||fileExtension(imageName(row))||'文档').toUpperCase(),chars=Number(extract.chars)||0;
    const states={pending:'正在读取文字…',ready:'已读取'+(chars?' '+countText(chars):''),partial:chars?'只读到 '+countText(chars):'只读到一部分',failed:'没读出文字'};
    return format+' · '+(states[extract.state]||'已添加');
  }
  /* 后台给的原因是中文就直接说；是代码就只放进悬停提示，界面上说人话 */
  function extractReason(row){
    const extract=row.metadata?.extract||{},reason=String(extract.reason||'').trim();if(!['partial','failed'].includes(extractState(row)))return '';
    if(/[一-鿿]/.test(reason))return reason;return extract.state==='partial'?'内容太长，后面的没有读进来':'可能是扫描件、加密文件或文件已损坏';
  }
  function renderAttachmentDrafts(){
    const host=$('#butlerAttachmentDrafts');host.replaceChildren();const rows=attachmentRows();host.hidden=!rows.length;
    for(const row of rows){
      const card=document.createElement('div'),documentRow=isDocument(row);card.className='butler-attachment-card';card.dataset.state=row.state;card.dataset.kind=documentRow?'document':'image';if(extractState(row))card.dataset.extract=extractState(row);
      const filename=imageName(row);let thumb;
      if(documentRow){thumb=document.createElement('span');thumb.className='butler-attachment-thumb';thumb.setAttribute('aria-hidden','true');thumb.append(icon('document-text'))}
      else{thumb=button('',()=>showImage(row.preview,filename),'butler-attachment-thumb');thumb.setAttribute('aria-label','预览 '+filename);const img=document.createElement('img');img.src=row.preview;img.alt=filename;thumb.append(img)}
      const copy=document.createElement('div');copy.className='butler-attachment-copy';const name=document.createElement('strong');name.textContent=filename;name.title=filename;const status=document.createElement('small');status.textContent=attachmentStatus(row);if(row.error)status.title=row.error;copy.append(name,status);
      const reason=row.state==='failed'?row.error:extractReason(row);if(reason){const why=document.createElement('span');why.className='butler-attachment-reason';why.textContent=reason;why.title=row.metadata?.extract?.reason||reason;copy.append(why);if(/OCR/i.test(reason)&&window.jieduExtensions?.has?.('ocr')!==true){const jump=button('安装离线 OCR 识别包',null);jump.dataset.extOpen='ocr';copy.append(jump)}}
      if(row.state==='failed'&&row.file){const retry=button('重试',()=>uploadImage(row,row.key));retry.dataset.imageMutation='true';copy.append(retry)}
      if(extractState(row)==='pending'&&extractTries>=EXTRACT_TRIES)copy.append(button('再查一次',()=>{pollExtracts(true);renderAttachmentDrafts()}));
      const remove=button('',()=>removeImage(row,row.key),'butler-attachment-remove');remove.append(icon('x-mark'));remove.dataset.imageMutation='true';const verb=row.state==='uploading'||extractState(row)==='pending'?'取消并移除 ':'移除 ';remove.setAttribute('aria-label',verb+filename);remove.title=verb.trim();remove.disabled=imageMutationLocked();
      const route=document.createElement('p');route.className='butler-attachment-route';card.append(thumb,copy,remove,route);host.append(card);
    }imageControls();
  }
  function readDraftContract(data){if(data&&typeof data==='object')documentSupport=data.document_budget!=null||data.attachments?.some(item=>item?.kind==='document')?true:documentSupport===true}
  /* 文档文字由后台慢慢读：只在本对话还有「正在读取」的文档时轮询，离开或切换对话即停 */
  function pollExtracts(reset=false){
    clearTimeout(extractTimer);if(reset)extractTries=0;const sid=selected,key=draftKey(),workspace=memoryKey();
    const current=()=>selected===sid&&memoryKey()===workspace&&activePage==='butler',waiting=()=>attachmentRows(key).some(row=>extractState(row)==='pending');
    if(!sid||!current()||!waiting())return;if(extractTries>=EXTRACT_TRIES){renderAttachmentDrafts();return}
    extractTimer=setTimeout(async()=>{if(!current()||!waiting())return;extractTries++;
      try{const data=await api(`/api/butler/sessions/${sid}/attachments`,{ttl:0,force:true});if(!current())return;let changed=false;for(const metadata of data.attachments||[]){const row=attachmentRows(key).find(item=>item.metadata?.id===metadata?.id);if(!row||metadata.kind!=='document')continue;const before=JSON.stringify(row.metadata.extract||null);row.metadata=metadata;changed||=before!==JSON.stringify(metadata.extract||null)}if(changed){renderAttachmentDrafts();busy()}}catch(_){}
      if(current())pollExtracts()},Math.min(4000,900+extractTries*250));
  }
  function forgetImage(row,key){const rows=attachmentRows(key),index=rows.indexOf(row);if(index>=0)rows.splice(index,1);releaseImagePreview(row);if(draftKey()===key){renderAttachmentDrafts();busy()}}
  async function restoreAttachmentDrafts(sid){
    if(!sid)return;const key=draftKey(sid),workspace=memoryKey(),version=++imageRestoreSequence,startRows=new Set(attachmentRows(key)),pendingRows=new Set([...startRows].filter(row=>row.state!=='ready'));
    imageRestoreRequests.set(key,version);if(draftKey()===key){renderAttachmentDrafts();busy()}
    const current=()=>imageRestoreRequests.get(key)===version&&memoryKey()===workspace&&selected===sid&&activePage==='butler';
    try{
      const data=await api(`/api/butler/sessions/${sid}/attachments`,{ttl:0,force:true});if(!current())return;
      if(!Array.isArray(data.attachments))throw Error('附件草稿返回格式无效');readDraftContract(data);
      const rows=attachmentRows(key),byId=new Map(rows.filter(row=>row.metadata?.id).map(row=>[row.metadata.id,row])),removed=imageRemovedIds.get(key)||new Set(),listed=[],seen=new Set();
      for(const metadata of data.attachments){
        const preview=storedImageURL(metadata?.url);if(!metadata?.id||metadata.session!==sid||(!preview&&metadata.kind!=='document')||!Number.isFinite(metadata.bytes)||metadata.bytes<=0||metadata.bytes>MAX_IMAGE_BYTES||seen.has(metadata.id))continue;
        seen.add(metadata.id);if(removed.has(metadata.id))continue;const old=byId.get(metadata.id);if(old?.cancelled||old?.state==='removing')continue;
        listed.push(old?Object.assign(old,{metadata}):{file:null,key,sid,metadata,preview:metadata.kind==='document'?'':preview,state:'ready',error:'',cancelled:false});
      }
      const keep=new Set(listed);for(const row of rows)if(!startRows.has(row)||pendingRows.has(row)||row.state!=='ready')keep.add(row);
      for(const row of rows)if(!keep.has(row))releaseImagePreview(row);imageDrafts.set(key,[...keep]);
      const count=Math.max(0,Number(data.quota?.count)||0),bytes=Math.max(0,Number(data.quota?.bytes)||0),knownBytes=data.attachments.filter(meta=>seen.has(meta?.id)).reduce((n,meta)=>n+(Number(meta.bytes)||0),0);
      imageDraftInfo.set(key,{extraCount:Math.max(Number(data.retained_unknown?.count)||0,count-seen.size),extraBytes:Math.max(Number(data.retained_unknown?.bytes)||0,bytes-knownBytes),retentionHours:Number(data.retention_hours)||24,error:false});
    }catch(error){if(current()&&error.name!=='AbortError')imageDraftInfo.set(key,{...imageDraftInfo.get(key),error:true})}
    finally{if(imageRestoreRequests.get(key)===version)imageRestoreRequests.delete(key);if(memoryKey()===workspace&&draftKey()===key&&activePage==='butler'){renderAttachmentDrafts();busy();pollExtracts(true)}}
  }
  async function removeImage(row,key){
    if(imageMutationLocked(key))return;row.cancelled=true;row.controller?.abort();
    if(row.metadata){row.state='removing';if(draftKey()===key)renderAttachmentDrafts();try{await apiPost(`/api/butler/sessions/${row.sid}/attachments/${row.metadata.id}/remove`,{})}catch(error){row.cancelled=false;row.state='ready';feedback(errorText(error));if(draftKey()===key)renderAttachmentDrafts();return}}
    rememberRemovedImage(key,row.metadata?.id);forgetImage(row,key);
  }
  async function uploadImage(row,key){
    if(row.cancelled||imageMutationLocked(key))return;if(!row.file){feedback('这个附件没有可重传的本机文件，请移除后重新选择。');return}const documentRow=row.kind==='document';row.state='uploading';row.error='';row.controller=new AbortController();if(draftKey()===key){renderAttachmentDrafts();busy()}
    try{
      await loadProtectionStatus({quiet:true});
      if(documentRow&&documentSupport===null)try{readDraftContract(await api(`/api/butler/sessions/${row.sid}/attachments`,{ttl:0,force:true}))}catch(_){}
      if(row.cancelled)return;
      const response=await fetch(`/api/butler/sessions/${row.sid}/attachments?filename=${encodeURIComponent(row.file.name)}`,{method:'POST',headers:{'content-type':documentRow?'application/octet-stream':row.file.type||'application/octet-stream','x-jiedu-local-action':'1','x-jiedu-csrf':protectionCsrf},body:row.file,signal:row.controller.signal});
      if(!response.ok)throw Object.assign(Error(await response.text()),{status:response.status});
      row.metadata=await response.json();if(!row.metadata?.id||(!isDocument(row)&&!storedImageURL(row.metadata.url)))throw Error(documentRow?'文档没有保存成功，请重试':'图片上传未返回可用预览，请重试');
      if(documentRow)documentSupport=true;
      if(row.cancelled){await apiPost(`/api/butler/sessions/${row.sid}/attachments/${row.metadata.id}/remove`,{});return}
      for(const other of [...attachmentRows(key)])if(other!==row&&other.metadata?.id===row.metadata.id)forgetImage(other,key);
      row.state='ready';
    }catch(error){if(!row.cancelled){if(documentRow&&documentSupport!==true&&[400,404,405,415,422].includes(error.status)){row.cancelled=true;forgetImage(row,key);feedback('这个版本的界渡还不能读取文档，已跳过「'+row.file.name+'」。图片和其他附件不受影响。');return}row.state='failed';row.error=errorText(error)}}
    finally{row.controller=null;if(draftKey()===key){renderAttachmentDrafts();busy();pollExtracts(true)}}
  }
  async function ensureImageSession(){
    if(selected)return selected;if(imageSessionPromise)return imageSessionPromise;
    const origin=draftKey(),workspace=memoryKey();imageSessionPromise=(async()=>{const item=await apiPost('/api/butler/sessions',{});if(memoryKey()!==workspace||draftKey()!==origin)throw Error('对话已切换，请在当前对话重新添加附件');select(item.id,true);return item.id})().finally(()=>imageSessionPromise=null);return imageSessionPromise;
  }
  async function addAttachments(files,folders=0){
    if(newSessionPending()){feedback('正在创建新对话，请稍候再添加附件。');return}
    if(imageRestoring()){feedback('正在恢复附件草稿，请稍候。');return}
    if(imageLocked()){feedback('发送和生成期间不能更改附件。');return}
    const all=Array.from(files||[]),inputs=[],skipped=[];
    for(const file of all){const kind=fileKind(file);if(kind==='secret')skipped.push(file.name+'（可能存着密码或密钥，不会读取）');else if(!kind)skipped.push(file.name+'（暂不支持这种格式）');else if(!file.size)skipped.push(file.name+'（空文件）');else if(file.size>MAX_IMAGE_BYTES)skipped.push(file.name+'（超过 8 MB）');else inputs.push({file,kind})}
    if(folders)skipped.push('文件夹（请选里面的文件）');
    const note=skipped.length?'没有添加：'+skipped.join('、')+'。':'';if(!inputs.length){if(note)feedback(note);return}
    const workspace=memoryKey();
    try{const sid=await ensureImageSession();if(memoryKey()!==workspace||selected!==sid)throw Error('对话已切换，请重新添加附件');const key=draftKey(sid),rows=attachmentRows(key),info=imageDraftInfo.get(key);if(imageRestoring(key))throw Error('正在恢复附件草稿，请稍候。');if(rows.length+(info?.extraCount||0)+inputs.length>MAX_IMAGES)throw Error('一次最多带 4 个附件，请先发送或移除已有的。');if(rows.reduce((n,row)=>n+imageBytes(row),0)+(info?.extraBytes||0)+inputs.reduce((n,item)=>n+item.file.size,0)>MAX_IMAGE_TOTAL)throw Error('附件合计不能超过 16 MB。');for(const {file,kind} of inputs){const row={file,kind,key,sid,preview:kind==='image'?URL.createObjectURL(file):'',state:'uploading',metadata:null,error:'',cancelled:false};rows.push(row);uploadImage(row,key)}renderAttachmentDrafts();busy();if(note)feedback(note)}
    catch(error){if(memoryKey()===workspace)feedback(errorText(error))}
  }
  function clearSentImages(key,ids){for(const id of ids)rememberRemovedImage(key,id);for(const row of [...attachmentRows(key)])if(ids.includes(row.metadata?.id))forgetImage(row,key)}
  function messageImages(message){
    if(!Array.isArray(message.attachments)||!message.attachments.length)return null;const gallery=document.createElement('div');gallery.className='butler-message-images';
    for(const item of message.attachments){if(item.kind==='document'){const chip=document.createElement('span'),label=document.createElement('span'),format=document.createElement('small');chip.className='butler-message-file';label.textContent=item.filename||'文档';format.textContent=String(item.format||fileExtension(item.filename)||'文档').toUpperCase();chip.title=label.textContent;chip.append(icon('document-text'),label,format);gallery.append(chip);continue}const url=storedImageURL(item.url);if(!url)continue;const name=item.filename||'已发送图片',b=button('',()=>showImage(url,name),'butler-message-image');b.setAttribute('aria-label','查看图片 '+name);const img=document.createElement('img');img.src=url;img.alt=name;img.loading='lazy';img.referrerPolicy='no-referrer';b.append(img);gallery.append(b)}return gallery.children.length?gallery:null;
  }
  $('#butlerAttach').onclick=()=>$('#butlerImageInput').click();
  $('#butlerImageInput').onchange=event=>{const files=[...event.target.files];event.target.value='';addAttachments(files)};
  /* 粘贴：剪贴板里有文字就按文字粘贴；只有文件（或文字只是文件名）时才当附件 */
  $('#butlerQuestion').addEventListener('paste',event=>{const data=event.clipboardData,files=[...data?.items||[]].filter(item=>item.kind==='file').map(item=>item.getAsFile()).filter(Boolean);if(!files.length)return;const text=(data.getData('text/plain')||'').trim(),names=files.map(file=>file.name);if(text&&!text.split(/\r?\n/).every(line=>names.includes(line.trim())))return;event.preventDefault();if($('#butlerAttach').disabled&&!imageMutationLocked()){feedback($('#butlerAttach').title);return}addAttachments(files)});
  /* 拖放：整个管家页都能接文件；弹窗打开时交给全站兜底（workspace-shell.js）拦下 */
  const butlerView=$('#butler'),dragElement=event=>event.target?.nodeType===1?event.target:event.target?.parentElement;
  const acceptsDrop=event=>[...event.dataTransfer?.types||[]].includes('Files')&&!dragElement(event)?.closest('dialog')&&!document.querySelector('dialog[open]');
  /* 拖拽中途按 Esc 取消时，个别宿主不发 dragleave：拖拽期间没有鼠标移动事件，收到一次就说明拖拽已结束 */
  const endDropHint=()=>showDropHint(false);
  function showDropHint(on){$('#butlerForm').classList.toggle('is-dragging',on);if(on)document.addEventListener('mousemove',endDropHint,{once:true,capture:true});else document.removeEventListener('mousemove',endDropHint,true)}
  for(const type of ['dragenter','dragover'])butlerView.addEventListener(type,event=>{if(!acceptsDrop(event))return;event.preventDefault();const ready=!$('#butlerAttach').disabled;event.dataTransfer.dropEffect=ready?'copy':'none';showDropHint(ready)});
  butlerView.addEventListener('dragleave',event=>{if(!butlerView.contains(event.relatedTarget))showDropHint(false)});
  butlerView.addEventListener('drop',event=>{showDropHint(false);if(!acceptsDrop(event))return;event.preventDefault();let folders=0;const items=[...event.dataTransfer.items||[]].filter(item=>item.kind==='file'),files=items.length?items.flatMap(item=>{if(item.webkitGetAsEntry?.()?.isDirectory){folders++;return []}return item.getAsFile()||[]}):[...event.dataTransfer.files];if($('#butlerAttach').disabled&&!imageMutationLocked()){feedback($('#butlerAttach').title);return}addAttachments(files,folders)});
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
  $('#butlerThinking').onclick=()=>{if(window.ButlerControls?.openEffortMenu?.())return;if(window.ButlerControls?.thinkingMode()!=='switchable')return;const enabled=$('#butlerThinking').getAttribute('aria-pressed')!=='true';$('#butlerThinking').setAttribute('aria-pressed',String(enabled));saveChoices();choiceLabels()};
  document.addEventListener('butler-effort-change',()=>{saveChoices();busy()});
  function loadChoices(){if(settingsLoaded)return;settingsLoaded=true;resizeInput();busy();let choice={};try{choice=JSON.parse(localStorage.getItem(memoryKey()+'.generation')||'{}')||{}}catch(_){}window.ButlerThinkingPreference=typeof choice.thinking==='boolean'?choice.thinking:true;$('#butlerThinking').setAttribute('aria-pressed',String(window.ButlerThinkingPreference));choiceLabels();}
  function syncEmptyState(){const state=window.ButlerControls?.modelStatus?.()||'loading',none=state==='unconfigured';const picker=$('#butlerChooseModel');if(picker)picker.dataset.modelState=state;for(const host of document.querySelectorAll('#butler .butler-welcome,#butler .butler-empty')){host.dataset.modelState=state;const h=host.querySelector('h3'),p=host.querySelector('p');if(h)h.textContent=state==='loading'?'正在读取模型与对话…':state==='error'?'模型状态读取失败':none?'先选择模型':'今天想聊些什么？';if(state!=='loading')for(const node of [h,p])if(node)window.jieduUi?.settleSkeleton?.(node);if(p)p.textContent=state==='loading'?'读取完成后显示已有模型与历史对话。':state==='error'?'请重试读取；已有配置与历史记录仍保留。':none?'下载到本机，或接入你已有的大模型API。历史对话和设置仍可使用。':'从一句提问开始，把想法与知识连起来。';let b=host.querySelector('[data-choose-empty-model]');if(!b){b=button('选择模型',()=>$('#butlerChooseModel').click());b.dataset.chooseEmptyModel='true';host.append(b)}b.textContent=state==='error'?'重试读取':'选择模型';b.hidden=!(none||state==='error')}busy()}

  document.addEventListener('butler-model-state',syncEmptyState);
  function busy(){const active=job&&!terminal.has(job.state),images=attachmentRows();$('#butlerSend').disabled=submitting||!!active||newSessionPending()||imageRestoring()||(!$('#butlerQuestion').value.trim()&&!images.length)||!!attachmentIssue(images)||window.ButlerControls?.canChat()!==true;imageControls();$('#butlerSend').hidden=!!active;$('#butlerScope').disabled=!!active;syncScopeSwitch();$('#butlerThinking').disabled=submitting||!!active||(window.ButlerControls?.thinkingMode()!=='switchable'&&window.ButlerControls?.thinkingControl?.()!=='levels');$('#butlerCancel').hidden=!active;$('#butlerNew').disabled=newSessionPending();$('#butlerNew').setAttribute('aria-busy',String(newSessionPending()));}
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
  /* 产品说明以后台目录（schema v2）为唯一来源：分组读 groups，文字读 topics[].display；单个字段缺失时才退回 title/summary/usage。 */
  let productData=null,productGroup='read',productRequest=0;
  const productOpen=new Set();
  const pageExists=page=>typeof page==='string'&&document.getElementById(page)?.classList.contains('page');
  function productGroupList(){const rows=Array.isArray(productData?.groups)?productData.groups.filter(g=>g?.id):[];return rows.length?rows.map(g=>({id:String(g.id),title:g.title||g.label||String(g.id),note:g.note||g.description||''})):[{id:'all',title:'全部功能',note:''}]}
  function productRoute(route){const page=Array.isArray(route)?route[0]:route?.page,label=(Array.isArray(route)?route[1]:route?.label)||'打开';return pageExists(page)?[page,label]:null}
  function productView(topic){
    const d=topic.display&&typeof topic.display==='object'?topic.display:{};
    return {title:d.title||topic.title||topic.id,what:d.what||topic.summary||'',how:d.how||topic.usage||'',note:d.note||'',group:d.group||'',route:productRoute(d.route),changed:topic.needs_recheck===true||['drifted','missing'].includes(topic.evidence_state)};
  }
  function renderProductHelp(){
    if(!productData)return;
    const query=$('#butlerProductSearch').value.trim().toLocaleLowerCase(),groups=productGroupList(),group=groups.find(g=>g.id===productGroup)||groups[0];productGroup=group.id;
    /* 没有归到任何分组的主题放进最后一组，不会悄悄消失 */
    const rows=(Array.isArray(productData.topics)?productData.topics:[]).filter(t=>t?.id).map(topic=>{const view=productView(topic);if(!groups.some(g=>g.id===view.group))view.group=groups.at(-1).id;return {topic,view}});
    const topics=rows.filter(({topic,view})=>query?[view.title,view.what,view.how,view.note,topic.title].join(' ').toLocaleLowerCase().includes(query):view.group===group.id);
    const navigation=$('#butlerProductGroups'),signature=JSON.stringify(groups.map(g=>[g.id,g.title,g.note]));if(navigation.dataset.signature!==signature){navigation.dataset.signature=signature;navigation.replaceChildren(...groups.map(g=>{const b=button('',()=>{productGroup=g.id;$('#butlerProductSearch').value='';renderProductHelp();$('#butlerProductTopics').scrollTop=0});b.className='product-help-group';b.dataset.group=g.id;const title=document.createElement('strong'),note=document.createElement('small');title.textContent=g.title;note.textContent=g.note;b.append(title,note);return b}))}for(const b of navigation.children)b.setAttribute('aria-current',b.dataset.group===productGroup&&!query?'true':'false');
    $('#butlerProductGroupTitle').textContent=query?'搜索结果':group.title;
    $('#butlerProductCount').textContent=query?`${topics.length} 项结果 · 全部 ${rows.length} 项功能`:`${topics.length} 项功能`;
    const host=$('#butlerProductTopics');host.replaceChildren();
    if(!topics.length){const p=document.createElement('p');p.className='product-help-empty';p.textContent='没有找到相关功能。试试“搜索”“对话”或“知识”。';host.append(p);return}
    for(const {topic,view} of topics){
      const friendly=view.title;const details=document.createElement('details');details.className='product-help-topic';details.dataset.topic=topic.id;if(topic.evidence_state)details.dataset.evidence=topic.evidence_state;details.open=productOpen.has(topic.id);
      const summary=document.createElement('summary');summary.setAttribute('aria-label',friendly+(details.open?'，收起用法':'，展开用法'));
      const text=document.createElement('span'),title=document.createElement('strong'),short=document.createElement('span');text.className='product-help-topic-text';title.textContent=friendly;short.textContent=view.what;text.append(title,short);summary.append(text);
      if(topic.id==='unfinished'){const status=document.createElement('span');status.className='product-help-status unfinished';status.textContent='未完成';summary.append(status)}
      const arrow=document.createElement('span');arrow.className='product-help-chevron';arrow.setAttribute('aria-hidden','true');summary.append(arrow);details.append(summary);
      const body=document.createElement('div');body.className='product-help-topic-body';
      for(const [label,value,cls] of [['怎么用',view.how,'how'],['留意',view.note,'note'],['更新',view.changed?'这条说明写好后，对应功能又有改动；细节以页面上看到的为准。':'','note']]){if(!value)continue;const row=document.createElement('div');row.className='product-help-row '+cls;const h=document.createElement('h4'),p=document.createElement('p');h.textContent=label;p.textContent=value;row.append(h,p);body.append(row)}
      if(view.route)body.append(button(view.route[1]+' →',()=>{$('#butlerProductDialog').close();switchPage(view.route[0])},'product-help-entry'));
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
  function generationInfo(value){const requested=value.requested||{},effective=value.effective||{};if(!Object.keys(requested).length)return null;const details=document.createElement('details');details.className='butler-generation-info';const summary=document.createElement('summary');summary.textContent='本轮设置';const p=document.createElement('p');p.textContent=effective.provider==='hermes'?'通过本机 Hermes 生成；思考和输出额度由 Hermes 管理，界渡的本机模型上限不应用于本轮。':`思考${requested.thinking?'开启':'关闭'}${({low:'（低）',medium:'（中）',high:'（高）'})[effective.effort||requested.effort]||''}。`+(effective.effort_note?effective.effort_note+(/[。！？]$/.test(effective.effort_note)?'':'。'):'')+(effective.model_used===false?'本轮直接读取运行状态，未使用模型。':effective.output_limit_source==='service_default'?'输出长度由服务决定。':effective.max_output_tokens?`这次最多能生成 ${effective.max_output_tokens} 字数额度，思考和回答一起算。`:'尚未开始模型生成。');details.append(summary,p);return details;}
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
  /* 切换知识库：后台排空事件流时会先发 workspace_switching，之后 /api/butler/events 会回 503（排空中）或 403（新库上锁）。
     浏览器的 EventSource 收到非 200 会永久停在 CLOSED，不再自动重连，所以这里主动关掉旧流，低频探测新库可用后再整页重载管家。 */
  let workspaceSwitchingUntil=0,reconnectTimer=0,loadedWorkspace='';
  function dropStream(){stream?.close();stream=null}
  function scheduleRecover(){
    clearTimeout(reconnectTimer);if(activePage!=='butler'){reconnectTimer=0;return}
    if(!workspaceSwitchingUntil)workspaceSwitchingUntil=Date.now()+90000;
    if(Date.now()>workspaceSwitchingUntil){reconnectTimer=0;workspaceSwitchingUntil=0;$('#butlerModel').textContent='连接中断，离开再回到管家页可重试';return}
    const version=epoch;
    reconnectTimer=setTimeout(async()=>{reconnectTimer=0;if(version!==epoch||activePage!=='butler'||stream)return;
      try{await api('/api/butler/sessions',{ttl:0,force:true});if(version!==epoch||activePage!=='butler'||stream)return;
        workspaceRuntime=await api('/api/health?t='+Date.now(),{ttl:0,force:true,scope:'health'});if(version!==epoch||activePage!=='butler'||stream)return;
        workspaceSwitchingUntil=0;window.loadButler()}
      catch(e){if(version!==epoch)return;if([401,403].includes(e?.status)){workspaceSwitchingUntil=0;$('#butlerModel').textContent='知识库已上锁，解锁后回来就能继续';return}scheduleRecover()}},3000);
  }
  function connect(){
    clearTimeout(reconnectTimer);reconnectTimer=0;stream?.close();const version=++epoch,sid=selected;stream=new EventSource('/api/butler/events?sid='+encodeURIComponent(sid));
    const handle=(name,fn)=>stream.addEventListener(name,event=>{if(version!==epoch)return;try{fn(JSON.parse(event.data))}catch(e){feedback(errorText(e))}});
    handle('snapshot',data=>{renderSessions(data.sessions);runtime(data.runtime);if(data.conversation)renderConversation(data.conversation);else{flushSwap();if(!nodes.size){if(!reading.children.length)setEmptyView(true);renderJob(null)}}});
    handle('delta',delta);handle('job',renderJob);handle('tool_activity',data=>{window.ButlerControls?.activity(data);refreshConversation()});handle('refresh',()=>refreshConversation());handle('runtime',runtime);
    handle('session_changed',()=>updateSessions());handle('session_restored',()=>updateSessions());
    /* 只有后台明确说这段对话已不存在（400 / 404）才清空；排空中 503、上锁 401/403、断网或取消都保留当前对话和事件流 */
    handle('sessions_changed',()=>{const sid=selected;if(sid)api('/api/butler/sessions/'+sid).catch(e=>{if(version===epoch&&sid===selected&&[400,404].includes(e?.status))select('')});updateSessions()});
    handle('session_deleted',data=>{if(data.id===selected)select('');else updateSessions()});
    handle('unavailable',data=>{dropStream();flushSwap();feedback(data.message);busy()});
    /* 切换知识库时后台会先排空事件流：这段时间断开属于正常收口，不提示「连接中断」；新库的快照到达后恢复 */
    stream.addEventListener('workspace_switching',()=>{if(version!==epoch)return;dropStream();workspaceSwitchingUntil=Date.now()+90000;flushSwap();$('#butlerModel').textContent='正在切换知识库…';scheduleRecover()});
    stream.addEventListener('snapshot',()=>{if(version===epoch)workspaceSwitchingUntil=0});
    stream.onerror=()=>{if(version!==epoch)return;flushSwap();const closed=stream?.readyState===EventSource.CLOSED,switching=Date.now()<workspaceSwitchingUntil;if(closed)stream=null;$('#butlerModel').textContent=switching?'正在切换知识库…':'连接中断，正在恢复…';if(closed)scheduleRecover()};
  }
  function select(sid,transfer=false){drawer(false,false);const previous=draftKey(),row=inputDraft(previous);if($('#butlerQuestion').value!==row.text)saveInputDraft(previous,$('#butlerQuestion').value);const carry=transfer?{...inputDraft(previous)}:null;selected=sid;if(carry){saveInputDraft(draftKey(),carry.text,carry.revision);saveInputDraft(previous,'')}pendingDraft=null;if($('#butlerDraftDialog').open)$('#butlerDraftDialog').close();restoreInputDraft();window.ButlerControls?.setSession(sid);if(!transfer)restoreAttachmentDrafts(sid);const listed=sid?sessionRows.find(s=>s.id===sid):null;$('#butlerConversationTitle').textContent=listed?.title||'新对话';if(listed&&reading.children.length){pendingSwap=true;reading.classList.add('is-switching');clearTimeout(swapTimer);swapTimer=setTimeout(flushSwap,8000)}else{pendingSwap=false;reading.classList.remove('is-switching');reading.replaceChildren();setEmptyView(true)}localStorage.setItem(memoryKey(),sid);nodes.clear();drafts.clear();completedJobs.clear();knownJobs.clear();thoughts.clear();translations.clear();renderJob(null);syncEmptyState();follow=true;connect();}
  async function trash(sid){try{await apiPost(`/api/butler/sessions/${sid}/archive`,{});if(selected===sid)select('');await updateSessions();showToast('已归档对话，可从已归档对话中恢复')}catch(e){feedback(errorText(e))}}
  async function trashList(){const generation=workspaceGeneration,data=await api('/api/butler/sessions?deleted=true',{ttl:0,force:true});if(generation!==workspaceGeneration)return;const c=$('#butlerTrashList');c.replaceChildren();if(!data.sessions.length)c.textContent='暂无已归档对话。';for(const s of data.sessions){const row=document.createElement('div');row.className='butler-session-row archive-conversation-row';const title=document.createElement('span');title.textContent=s.title;const actions=document.createElement('div');actions.className='row-actions';actions.append(button('取消归档',async()=>{const current=()=>generation===workspaceGeneration;if(!current())return;try{await apiPost(`/api/butler/sessions/${s.id}/unarchive`,{});if(!current())return;await trashList();if(!current())return;await updateSessions();if(current())showToast('已取消归档')}catch(e){if(current())showToast(errorText(e))}}),button('永久删除…',()=>confirmDelete(s)));row.append(title,actions);c.append(row);}}
  const deleteDialog=document.createElement('dialog');deleteDialog.className='butler-dialog';deleteDialog.id='butlerDeleteConfirm';deleteDialog.innerHTML='<h2>删除这段对话？</h2><p id="butlerDeleteObject"></p><p class="delete-note">消息和运行记录将永久删除，无法恢复。独立原始档案保留。</p><p id="butlerDeleteError" role="alert"></p><div class="delete-actions"><button id="butlerDeleteCancel" type="button">取消</button><button id="butlerDeleteCommit" type="button" class="danger-button">删除</button></div>';$('#butler').append(deleteDialog);let deletion=null,deleteBusy=false;
  function confirmDelete(item){if(deleteBusy)return;deletion={id:item.id,title:item.title};$('#butlerDeleteObject').textContent=item.title;$('#butlerDeleteError').textContent='';$('#butlerDeleteCommit').disabled=false;$('#butlerDeleteCancel').disabled=false;deleteDialog.showModal();$('#butlerDeleteCancel').focus()}
  $('#butlerDeleteCancel').onclick=()=>{if(!deleteBusy)deleteDialog.close()};
  deleteDialog.addEventListener('cancel',e=>{if(deleteBusy)e.preventDefault()});
  $('#butlerDeleteCommit').onclick=async()=>{if(deleteBusy||!deletion)return;const target={...deletion},generation=workspaceGeneration,current=()=>generation===workspaceGeneration,b=$('#butlerDeleteCommit'),cancel=$('#butlerDeleteCancel');deleteBusy=true;b.disabled=true;cancel.disabled=true;try{await apiPost(`/api/butler/sessions/${target.id}/delete`,{confirmed:true,expected_title:target.title});if(!current())return;deleteDialog.close();if(selected===target.id)select('');await updateSessions();if(current()&&$('#butlerTrashDialog').open)await trashList();if(current())showToast('已删除这段对话')}catch(e){if(current())$('#butlerDeleteError').textContent=errorText(e)}finally{if(!current())return;deleteBusy=false;b.disabled=false;cancel.disabled=false}};
  $('#butlerPermanentDeleteSession').onclick=()=>{$('#butlerSessionMenu').hidePopover();const item=sessionRows.find(s=>s.id===menuSession);if(item)confirmDelete(item)};
  $('#butlerTrash').onclick=()=>{$('#butlerTrashDialog').showModal();const generation=workspaceGeneration;trashList().catch(e=>{if(generation===workspaceGeneration)$('#butlerTrashList').textContent=errorText(e)})};
  $('#butlerNew').onclick=async()=>{
    if(newSessionPending())return;const ticket={key:draftKey(),workspace:memoryKey(),version:epoch,revision:inputDraft().revision,text:$('#butlerQuestion').value};creatingSession=ticket;busy();
    try{const s=await apiPost('/api/butler/sessions',{});if(creatingSession!==ticket||!newSessionPending())return;const edited=inputDraft(ticket.key).revision!==ticket.revision||$('#butlerQuestion').value!==ticket.text;select(s.id,edited);$('#butlerQuestion').focus()}
    catch(e){if(creatingSession===ticket&&newSessionPending())feedback(errorText(e))}finally{if(creatingSession===ticket){creatingSession=null;busy()}}
  };
  $('#butlerForm').onsubmit=async e=>{
    e.preventDefault();const question=$('#butlerQuestion').value.trim();if(newSessionPending()){feedback('正在创建新对话，输入已保留，请稍候再发送。');return}if(imageRestoring()){feedback('正在恢复附件草稿，请稍候。');return}if(window.ButlerControls?.canChat()!==true){const state=window.ButlerControls?.modelStatus?.();feedback(state==='loading'?'正在读取模型，请稍候。':state==='error'?'模型读取失败，请点击模型入口重试。':'请先选择已配置的模型；历史对话与设置仍可使用');$('#butlerChooseModel').focus();return}const imageRows=attachmentRows();if((!question&&!imageRows.length)||submitting||composing||(job&&!terminal.has(job.state)))return;const issue=imageRows.length?attachmentIssue(imageRows):null;if(issue){feedback(issue.text);return}const imageIds=imageRows.map(row=>row.metadata.id);
    const ticket={key:draftKey(),...inputDraft()},requestSession=selected,requestWorkspace=memoryKey();
    const thinking=$('#butlerThinking').getAttribute('aria-pressed')==='true';
    submitting=true;busy();feedback('正在保存请求…');
    try{let sid=requestSession;if(!sid){sid=(await apiPost('/api/butler/sessions',{})).id;if(memoryKey()!==requestWorkspace)return;if(selected===requestSession){select(sid,true);ticket.key=draftKey(sid)}}await apiPost(`/api/butler/sessions/${sid}/ask`,{question,attachments:imageIds,thinking,thinking_effort:window.ButlerControls?.thinkingEffort?.(),tools_enabled:window.ButlerControls?.toolsEnabled()===true,scope:$('#butlerScope').value,username:prefs.username==='我'?'':prefs.username||''});clearSentImages(ticket.key,imageIds);clearSubmittedDraft(ticket);if(memoryKey()===requestWorkspace&&sid===selected){await refreshConversation();follow=true;scrollLatest()}}
    catch(error){feedback(errorText(error))}finally{submitting=false;busy();}
  };
  const input=$('#butlerQuestion');input.addEventListener('input',rememberDraft);input.addEventListener('compositionstart',()=>{composing=true});input.addEventListener('compositionend',()=>{composing=false;imeUntil=performance.now()+80});
  input.addEventListener('keydown',e=>{if(e.key!=='Enter'||e.shiftKey)return;if(e.isComposing||composing||e.keyCode===229||performance.now()<imeUntil)return;e.preventDefault();if(!e.repeat)$('#butlerForm').requestSubmit()});
  $('#butlerCancel').onclick=async()=>{if(!job)return;const b=$('#butlerCancel');b.disabled=true;try{await apiPost(`/api/butler/jobs/${job.id}/cancel`,{});await refreshConversation()}catch(e){feedback(errorText(e))}finally{b.disabled=false}};
  async function readSource(append=false){const version=sourceEpoch,url=sourceURL;const data=await api(url+(sourceCursor?'?cursor='+encodeURIComponent(sourceCursor):''));if(version!==sourceEpoch)return;$('#butlerSourceTitle').textContent=sourceLabel(data.sent);$('#butlerSentSource').textContent=data.sent.content||'本轮正文因长度限制省略';$('#butlerSourceNote').textContent=`记录版本：${data.sent.version}。${data.version_changed?'原文已变化，下面是当前版本。':'这是这次回答用到的段落，不是全文。'}${data.error||''}`;$('#butlerCurrentSource').textContent=(append?$('#butlerCurrentSource').textContent:'')+(data.current?.content||data.current?.text||'');sourceCursor=data.current?.next_cursor||null;$('#butlerSourceNext').hidden=!sourceCursor;}
  async function openSource(jid,id){sourceEpoch++;sourceURL=`/api/butler/jobs/${jid}/sources/${id}`;sourceCursor=null;$('#butlerSourceTitle').textContent='正在读取来源';$('#butlerSentSource').textContent='';$('#butlerCurrentSource').textContent='';$('#butlerSourceNote').textContent='';$('#butlerSourceNext').hidden=true;$('#butlerSourceNext').disabled=false;$('#butlerSource').showModal();const version=sourceEpoch;try{await readSource()}catch(e){if(version===sourceEpoch)$('#butlerSourceNote').textContent=errorText(e)}}
  $('#butlerSourceNext').onclick=async()=>{const b=$('#butlerSourceNext'),version=sourceEpoch;b.disabled=true;try{await readSource(true)}catch(e){if(version===sourceEpoch)$('#butlerSourceNote').textContent=errorText(e)}finally{if(version===sourceEpoch)b.disabled=false}};
  async function openSnapshot(jid){const generation=workspaceGeneration;$('#butlerSnapshotBody').textContent='正在读取保存的记录…';$('#butlerSnapshot').showModal();try{const data=await api(`/api/butler/jobs/${jid}/snapshot`),s=data.snapshot;if(generation!==workspaceGeneration)return;const rows=[['记录时间',s.captured_at],['管家模型',s.local_model?.model],['模型状态',s.local_model?.state],['向量模型',s.vector_model?.state],['搜索准备待处理',s.evidence_queue?.pending],['最近一次搜索准备',s.evidence_queue?.last_result],['Hermes最近检查',s.hermes?.last_live_sync||s.hermes?.last_sync],['本轮检索',data.retrieval?.effective_mode],['检索说明',data.retrieval?.fallback_reason||'无'],['产品目录版本',data.retrieval?.catalog_version],['输入用量（字数额度）',data.budget?.input_tokens],['历史消息',data.budget?.history_messages]];$('#butlerSnapshotBody').innerHTML='<dl>'+rows.map(([k,v])=>`<dt>${esc(k)}</dt><dd>${esc(v??'未记录')}</dd>`).join('')+'</dl>'}catch(e){if(generation===workspaceGeneration)$('#butlerSnapshotBody').textContent=errorText(e)}}
  window.leaveButler=()=>{clearTimeout(reconnectTimer);reconnectTimer=0;workspaceSwitchingUntil=0;flushSwap();drawer(false,false);document.querySelectorAll('#butler [popover]').forEach(p=>{if(p.matches(':popover-open'))p.hidePopover()});imageRestoreRequests.clear();clearTimeout(extractTimer);epoch++;stream?.close();stream=null;clearInterval(elapsedTimer)};
  /* 热切换知识库后清空上一个库留下的一切：事件流、消息节点、草稿、附件、会话列表，避免 A 库对话残留或与 B 库拼在一起 */
  window.resetButlerWorkspace=()=>{
    clearTimeout(reconnectTimer);reconnectTimer=0;epoch++;dropStream();workspaceSwitchingUntil=0;loadedWorkspace='';
    clearTimeout(extractTimer);clearInterval(elapsedTimer);clearTimeout(swapTimer);pendingSwap=false;reading.classList.remove('is-switching');
    imageRestoreRequests.clear();for(const rows of imageDrafts.values())rows.forEach(row=>{row.cancelled=true;row.controller?.abort?.();releaseImagePreview(row)});imageDrafts.clear();imageDraftInfo.clear();imageRemovedIds.clear();imageSessionPromise=null;inputDrafts.clear();creatingSession=null;
    selected='';sessionRows=[];job=null;submitting=false;follow=true;nodes.clear();drafts.clear();completedJobs.clear();knownJobs.clear();thoughts.clear();translations.clear();reading.replaceChildren();
    settingsLoaded=false;const list=$('#butlerSessions');if(list){delete list.dataset.loaded;list.classList.remove('is-syncing');list.replaceChildren()}
    /* 上一个库打开着的来源、运行记录、归档和删除确认弹窗一并收掉，内容也清空；还没返回的回调按代际作废 */
    workspaceGeneration++;sourceEpoch++;$('#butlerSourceNext').disabled=false;sourceURL='';sourceCursor=null;deletion=null;deleteBusy=false;pendingDraft=null;
    for(const id of ['butlerSource','butlerSnapshot','butlerEvidenceDialog','butlerTrashDialog','butlerDeleteConfirm','butlerDraftDialog','butlerImagePreview']){const dialog=$('#'+id);if(dialog?.open)dialog.close()}
    for(const id of ['butlerSourceTitle','butlerSourceNote','butlerSentSource','butlerCurrentSource','butlerSnapshotBody','butlerEvidenceBody','butlerTrashList','butlerDeleteObject','butlerDeleteError'])$('#'+id)?.replaceChildren();
    $('#butlerQuestion').value='';resizeInput();renderAttachmentDrafts();
    renderJob(null);setEmptyView(true);$('#butlerConversationTitle').textContent='新对话';$('#butlerModel').textContent='正在读取模型…';
  };
  window.loadButler=async()=>{if(activePage!=='butler')return;const workspace=memoryKey();if(loadedWorkspace&&loadedWorkspace!==workspace){window.ButlerControls?.resetWorkspace?.();window.resetButlerWorkspace()}loadedWorkspace=workspace;loadChoices();if(stream&&stream.readyState!==EventSource.CLOSED)return;if(stream)dropStream();paintSessionsPlaceholder();try{const version=epoch;const data=await api('/api/butler/sessions');if(activePage!=='butler'||version!==epoch)return;const stored=selected||localStorage.getItem(memoryKey());selected=data.sessions.some(s=>s.id===stored)?stored:data.sessions[0]?.id||'';renderSessions(data.sessions);try{const legacy=sessionStorage.getItem(memoryKey()+'.draft');if(legacy!==null){if(stored===selected&&sessionStorage.getItem(draftKey())===null)saveInputDraft(draftKey(),legacy);sessionStorage.removeItem(memoryKey()+'.draft')}}catch(_){}restoreInputDraft();window.ButlerControls?.setSession(selected);restoreAttachmentDrafts(selected);await window.ButlerControls?.load();if(activePage!=='butler'||version!==epoch)return;connect()}catch(e){settleSessionsAfterError();feedback(errorText(e))}};
  if(activePage==='butler')window.loadButler();
})();
