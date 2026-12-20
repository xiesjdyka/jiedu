/* Shared dialog and small-screen navigation behavior. */
(() => {
  const sidebar=document.querySelector('body>.sidebar');
  const bar=document.createElement('div');bar.className='mobile-workspace-bar';
  bar.innerHTML='<span>界渡</span><button type="button" aria-expanded="false" aria-controls="workspaceNavigation">菜单</button>';
  sidebar.id='workspaceNavigation';sidebar.before(bar);
  const toggle=bar.querySelector('button'),shade=document.createElement('button');shade.type='button';shade.className='workspace-navigation-shade';shade.setAttribute('aria-label','关闭导航');sidebar.before(shade);
  const media=matchMedia('(max-width: 768px)');let navOpen=false;
  function syncDrawer(){sidebar.inert=media.matches&&!navOpen;if(sidebar.inert)sidebar.setAttribute('aria-hidden','true');else sidebar.removeAttribute('aria-hidden')}
  function closeNavigation({returnFocus=true}={}){const wasOpen=navOpen;navOpen=false;document.body.classList.remove('mobile-nav-open');toggle.setAttribute('aria-expanded','false');sidebar.removeAttribute('role');sidebar.removeAttribute('aria-modal');document.querySelector('body>main').inert=false;syncDrawer();if(wasOpen&&returnFocus)toggle.focus({preventScroll:true})}
  function openNavigation(){navOpen=true;syncDrawer();document.body.classList.add('mobile-nav-open');toggle.setAttribute('aria-expanded','true');sidebar.setAttribute('role','dialog');sidebar.setAttribute('aria-modal','true');document.querySelector('body>main').inert=true;(sidebar.querySelector('nav button.active')||sidebar.querySelector('button')).focus()}
  toggle.onclick=()=>navOpen?closeNavigation():openNavigation();shade.onclick=()=>closeNavigation();
  window.closeWorkspaceNavigation=()=>closeNavigation();
  media.addEventListener('change',()=>closeNavigation({returnFocus:false}));
  syncDrawer();
  document.addEventListener('keydown',event=>{if(!navOpen)return;if(event.key==='Escape'){event.preventDefault();closeNavigation()}else if(event.key==='Tab'){const items=[toggle,...sidebar.querySelectorAll('button:not(:disabled),a[href]')],first=items[0],last=items.at(-1);if(event.shiftKey&&document.activeElement===first){event.preventDefault();last.focus()}else if(!event.shiftKey&&document.activeElement===last){event.preventDefault();first.focus()}}});
  /* 全站拖放兜底：文件或链接落在没有接手的地方时，拦住浏览器「打开它」的默认动作，避免窗口跳走。
     各投放区在自己的监听里已经 preventDefault，这里在 window 冒泡末端看到后直接放行；
     输入框里拖文字、把链接拖进输入框、原生文件选择框都不受影响。 */
  const dropElement=event=>event.target?.nodeType===1?event.target:event.target?.parentElement;
  function strayDrop(event){
    if(event.defaultPrevented)return false;const types=[...event.dataTransfer?.types||[]],element=dropElement(event);
    if(types.includes('Files'))return !element?.closest('input[type=file]');
    return types.includes('text/uri-list')&&!element?.closest('input,textarea,[contenteditable]');
  }
  /* dragenter 也要拦：刚划进一个新元素就松手时，浏览器来不及发 dragover，会按 dragenter 的默认结果直接打开文件 */
  for(const type of ['dragenter','dragover'])window.addEventListener(type,event=>{if(!strayDrop(event))return;event.preventDefault();event.dataTransfer.dropEffect='none'});
  window.addEventListener('drop',event=>{if(strayDrop(event))event.preventDefault()});
  function normalizeDialog(dialog){
    addDialogHead(dialog);
    // 打开弹窗时焦点先落在标题，按 Tab 才轮到关闭按钮；弹窗自己指定了焦点的不动
    const title=dialog.querySelector('.dialog-head h2,.butler-dialog-head h2');
    if(title&&!dialog.querySelector('[autofocus]')){title.tabIndex=-1;title.autofocus=true}
  }
  function addDialogHead(dialog){
    if(dialog.querySelector(':scope>.dialog-head,:scope>.butler-dialog-head'))return;
    const form=dialog.querySelector(':scope>form[method=dialog]'),heading=dialog.querySelector(':scope>h2');
    if(!form||form.children.length!==1||!heading)return;
    form.classList.add('dialog-head');form.prepend(heading);const close=form.querySelector('button');close.type='submit';close.textContent='×';close.setAttribute('aria-label','关闭'+heading.textContent);
  }
  document.querySelectorAll('dialog').forEach(normalizeDialog);
  new MutationObserver(records=>{for(const record of records)for(const node of record.addedNodes)if(node.nodeType===1){if(node.matches('dialog'))normalizeDialog(node);node.querySelectorAll('dialog').forEach(normalizeDialog)}}).observe(document.body,{childList:true,subtree:true});
})();
