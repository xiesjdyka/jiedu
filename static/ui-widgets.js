/* 界渡 · 跨页通用小组件（1.2.25 起取代 pages-studio.js 里挂在全树上的 MutationObserver）
   1) 玻璃自定义下拉框：显式调用 jieduUi.enhanceSelects(root) 接管 main / dialog 里的原生 <select>；
      已接管的框在 enhanceSelects / syncSelects 时同步文字、禁用与隐藏状态，赋值 value / selectedIndex 时即时同步。
   2) 骨架状态辅助：jieduUi.markSkeletons(root) 把「正在读取…」这类占位文字换成微光条，
      文字被替换后下一次调用（或 patchText 写入）时柔和渐显；不监听 DOM。
   这里不创建任何 MutationObserver，也不轮询。 */
(function(){
'use strict';
const esc=v=>String(v??'').replace(/[&<>"']/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));

/* ===================== 玻璃下拉框 ===================== */
let selPop=null,selOwner=null,selActive=-1;
function selLabel(sel){const o=sel.options[sel.selectedIndex];return o?o.textContent.trim():(sel.getAttribute('placeholder')||'请选择')}
function syncSelect(sel){
  const w=sel.parentElement;if(!w||!w.classList.contains('s-select'))return;
  const b=w.querySelector('.s-select-btn');if(!b)return;const t=selLabel(sel);
  if(b.firstChild.textContent!==t)b.firstChild.textContent=t;
  b.disabled=sel.disabled;w.hidden=sel.hidden||sel.style.display==='none';b.title=t;
}
function enhanceSelect(sel){
  if(sel.dataset.studioSel||sel.multiple||sel.size>1||sel.closest('.s-select'))return;sel.dataset.studioSel='1';
  const full=sel.offsetWidth&&sel.parentElement&&sel.offsetWidth>=sel.parentElement.clientWidth-6;
  const w=document.createElement('span');w.className='s-select'+(full?' full':'');
  sel.before(w);w.append(sel);
  const b=document.createElement('button');b.type='button';b.className='s-select-btn';b.setAttribute('aria-haspopup','listbox');
  b.innerHTML='<span></span><i aria-hidden="true"></i>';
  const lab=sel.id&&document.querySelector(`label[for="${CSS.escape(sel.id)}"]`);
  b.setAttribute('aria-label',(sel.getAttribute('aria-label')||lab?.textContent||sel.closest('label')?.textContent||'选择').trim().slice(0,40));
  w.append(b);syncSelect(sel);
  b.addEventListener('click',e=>{e.stopPropagation();if(sel.disabled)return;selOwner===sel?closeSel():openSel(sel,b)});
  b.addEventListener('keydown',e=>{if(['ArrowDown','ArrowUp'].includes(e.key)){e.preventDefault();openSel(sel,b)}});
  sel.addEventListener('change',()=>syncSelect(sel));
  /* 代码里直接改 value / selectedIndex 不会触发事件：在实例上包一层，赋值后立即同步按钮文字 */
  for(const k of ['value','selectedIndex']){const d=Object.getOwnPropertyDescriptor(HTMLSelectElement.prototype,k);if(d?.set)Object.defineProperty(sel,k,{configurable:true,get(){return d.get.call(this)},set(v){d.set.call(this,v);syncSelect(this)}})}
}
function openSel(sel,btn){
  closeSel();syncSelect(sel);selOwner=sel;const host=btn.closest('dialog[open]')||document.body;
  selPop=document.createElement('div');selPop.className='s-select-pop';selPop.setAttribute('role','listbox');
  const opts=[...sel.options];
  [...sel.children].forEach(ch=>{const add=o=>{const i=opts.indexOf(o);const el=document.createElement('div');el.className='s-opt'+(o.selected?' sel':'')+(o.disabled?' dis':'');el.setAttribute('role','option');el.dataset.i=i;el.innerHTML=`<span>${esc(o.textContent.trim())}</span><i aria-hidden="true"></i>`;selPop.append(el)};
    if(ch.tagName==='OPTGROUP'){selPop.insertAdjacentHTML('beforeend',`<div class="s-group">${esc(ch.label)}</div>`);[...ch.children].forEach(add)}else if(ch.tagName==='OPTION')add(ch)});
  host.append(selPop);
  const r=btn.getBoundingClientRect(),H=Math.min(selPop.scrollHeight,320),below=innerHeight-r.bottom-12;
  const hr=host===document.body?{left:0,top:0}:host.getBoundingClientRect();
  const inDlg=host!==document.body,sx=inDlg?host.scrollLeft:0,sy=inDlg?host.scrollTop:0;selPop.style.position=inDlg?'absolute':'fixed';
  selPop.style.minWidth=Math.max(r.width,160)+'px';selPop.style.left=(r.left-hr.left+sx)+'px';
  selPop.style.top=((below>=H||below>=r.top-12?r.bottom+6:r.top-6-H)-hr.top+sy)+'px';selPop.style.maxHeight=Math.max(140,Math.min(320,below>=H?below:r.top-12))+'px';
  btn.classList.add('open');selActive=sel.selectedIndex;markSel();
  requestAnimationFrame(()=>selPop?.classList.add('in'));
  selPop.addEventListener('click',e=>{const o=e.target.closest('.s-opt');if(!o||o.classList.contains('dis'))return;pickSel(Number(o.dataset.i))});
  selPop.addEventListener('pointermove',e=>{const o=e.target.closest('.s-opt');if(o){selActive=Number(o.dataset.i);markSel(false)}});
}
function markSel(scroll=true){if(!selPop)return;selPop.querySelectorAll('.s-opt').forEach(o=>o.classList.toggle('act',Number(o.dataset.i)===selActive));const a=selPop.querySelector('.s-opt.act');if(a&&scroll)a.scrollIntoView({block:'nearest'})}
function pickSel(i){const sel=selOwner;if(!sel)return;if(sel.selectedIndex!==i){sel.selectedIndex=i;sel.dispatchEvent(new Event('input',{bubbles:true}));sel.dispatchEvent(new Event('change',{bubbles:true}))}syncSelect(sel);const b=sel.parentElement.querySelector('.s-select-btn');closeSel();b?.focus()}
function closeSel(){if(selPop){selPop.remove();selPop=null}if(selOwner)selOwner.parentElement?.querySelector('.s-select-btn')?.classList.remove('open');selOwner=null}
document.addEventListener('click',e=>{if(selPop&&!e.target.closest('.s-select-pop'))closeSel()});
document.addEventListener('keydown',e=>{if(!selPop||!selOwner)return;const opts=[...selOwner.options];
  if(e.key==='Escape'){e.preventDefault();e.stopPropagation();const b=selOwner.parentElement.querySelector('.s-select-btn');closeSel();b?.focus();return}
  if(e.key==='ArrowDown'||e.key==='ArrowUp'){e.preventDefault();let i=selActive;do{i+=e.key==='ArrowDown'?1:-1}while(i>=0&&i<opts.length&&opts[i].disabled);if(i>=0&&i<opts.length){selActive=i;markSel()}}
  if(e.key==='Enter'||e.key===' '){e.preventDefault();if(selActive>=0)pickSel(selActive)}
},true);
addEventListener('resize',closeSel);
document.addEventListener('scroll',e=>{if(selPop&&!e.target.closest?.('.s-select-pop'))closeSel()},true);
/* 只接管主界面和对话框里的下拉框；root 可以是刚渲染出来的容器 */
function enhanceSelects(root=document){
  if(!root?.querySelectorAll)return;
  const list=root===document?root.querySelectorAll('main select, dialog select'):[...(root.matches?.('select')?[root]:[]),...root.querySelectorAll('select')];
  for(const sel of list){if(sel.closest('main,dialog')){enhanceSelect(sel);syncSelect(sel)}}
}
function syncSelects(root=document){root?.querySelectorAll?.('.s-select>select').forEach(syncSelect)}

/* ===================== 骨架状态辅助 ===================== */
const SK_RE=/^(正在读取|正在加载|读取中|加载中|正在获取)/;
const skSet=new Set();
function skKind(e){const r=e.getBoundingClientRect();return /^(SPAN|B|STRONG|SMALL|EM|I)$/.test(e.tagName)&&r.width<180?'pill':'block'}
function settleSkeleton(e){
  if(!skSet.has(e))return;skSet.delete(e);e.classList.remove('sk','sk-pill','sk-block');
  const host=e.isConnected?e.parentElement:e.__skHost;
  if(host&&host.isConnected){host.classList.remove('sk-in');void host.offsetWidth;host.classList.add('sk-in');setTimeout(()=>host.classList.remove('sk-in'),700)}
}
function sweepSkeletons(){for(const e of [...skSet])if(!e.isConnected||!SK_RE.test((e.textContent||'').trim()))settleSkeleton(e)}
/* 扫一遍可见区域：当前页面（首页除外）与打开的对话框；同时把已经换成正文的占位收尾 */
function markSkeletons(root){
  sweepSkeletons();
  const scope=root?[root]:[...document.querySelectorAll('main .page.active:not(#overview), dialog[open]')];
  for(const r of scope){const w=document.createTreeWalker(r,NodeFilter.SHOW_TEXT);let n;
    while((n=w.nextNode())){const t=n.nodeValue.trim();if(!t||t.length>26||!SK_RE.test(t))continue;const e=n.parentElement;
      if(!e||skSet.has(e)||e.children.length||e.closest('button,select,option,.s-select,textarea,pre,label,.studio-health,.lx-enter,.butler-reading,#butlerMessages'))continue;if(!e.offsetParent)continue;
      e.__skHost=e.parentElement;e.classList.add('sk','sk-'+skKind(e));skSet.add(e)}}
}
let skTimer=0;
function queueSkeletons(delay=60){clearTimeout(skTimer);skTimer=setTimeout(()=>markSkeletons(),delay)}

window.jieduUi={enhanceSelects,syncSelects,markSkeletons,queueSkeletons,settleSkeleton};
function start(){enhanceSelects(document);markSkeletons()}
if(document.readyState==='loading')document.addEventListener('DOMContentLoaded',start);else start();
})();
