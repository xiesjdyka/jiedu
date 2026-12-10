/* 界渡 · 无边框桌面壳的一体化标题栏
   只在桌面壳声明 data-desktop-frame="custom"（或注入了 window.__jieduDesktopWindow.frame === 'custom'）时出现；
   普通浏览器、旧版桌面壳里什么都不做，--desktop-tb-h 保持 0px，页面布局完全不变。
   契约：window.__jieduDesktopWindow = { frame, minimize(), toggleMaximize(), isMaximized(), close(), startDragging() }
   其中 isMaximized() 可能同步返回布尔值，也可能返回 Promise，这里两种都接。 */
(() => {
  'use strict';
  const root = document.documentElement;
  const api = () => window.__jieduDesktopWindow || null;
  const isCustom = () => root.dataset.desktopFrame === 'custom' || api()?.frame === 'custom';
  const call = (name) => { try { const fn = api()?.[name]; return typeof fn === 'function' ? fn.call(api()) : undefined; } catch (e) { return undefined; } };

  const ICON = {
    min: '<svg viewBox="0 0 10 10" aria-hidden="true"><path d="M0 5.5h10"/></svg>',
    max: '<svg viewBox="0 0 10 10" aria-hidden="true"><rect x=".5" y=".5" width="9" height="9" rx=".6"/></svg>',
    restore: '<svg viewBox="0 0 10 10" aria-hidden="true"><rect x=".5" y="2.5" width="7" height="7" rx=".6"/><path d="M2.5 2.5V1.1c0-.33.27-.6.6-.6h6.3c.33 0 .6.27.6.6v6.3c0 .33-.27.6-.6.6H7.5"/></svg>',
    close: '<svg viewBox="0 0 10 10" aria-hidden="true"><path d="M.6.6l8.8 8.8M9.4.6L.6 9.4"/></svg>'
  };

  let bar = null, maxTimer = 0, lastToggle = 0;

  function setMaximized(value) {
    if (!bar) return;
    const max = Boolean(value), btn = bar.querySelector('[data-dtb="max"]');
    root.toggleAttribute('data-desktop-maximized', max);
    if (btn && btn.dataset.state !== String(max)) {
      btn.dataset.state = String(max);
      btn.innerHTML = max ? ICON.restore : ICON.max;
      const label = max ? '向下还原' : '最大化';
      btn.setAttribute('aria-label', label); btn.title = label;
    }
  }
  function syncMaximized() {
    clearTimeout(maxTimer);
    maxTimer = setTimeout(() => {
      const r = call('isMaximized');
      if (r && typeof r.then === 'function') r.then(setMaximized, () => {}); else if (r !== undefined) setMaximized(r);
    }, 60);
  }
  function toggleMaximize() {
    const now = Date.now(); if (now - lastToggle < 350) return; lastToggle = now;
    const r = call('toggleMaximize');
    if (r && typeof r.then === 'function') r.then(syncMaximized, syncMaximized); else syncMaximized();
  }

  function build() {
    if (bar || !document.body) return;
    root.dataset.desktopFrame = 'custom';
    bar = document.createElement('div');
    bar.className = 'desktop-titlebar';
    bar.id = 'desktopTitlebar';
    bar.setAttribute('aria-label', '界渡窗口');
    bar.innerHTML =
      '<div class="dtb-brand" data-dtb-drag><img src="/static/brand/jiedu-32.png" alt="" width="15" height="15" draggable="false"><span>界渡</span></div>' +
      '<div class="dtb-drag" data-dtb-drag></div>' +
      '<div class="dtb-controls">' +
        '<button type="button" class="dtb-btn" data-dtb="min" aria-label="最小化" title="最小化">' + ICON.min + '</button>' +
        '<button type="button" class="dtb-btn" data-dtb="max" data-state="false" aria-label="最大化" title="最大化">' + ICON.max + '</button>' +
        '<button type="button" class="dtb-btn is-close" data-dtb="close" aria-label="关闭（界渡会收到右下角托盘继续运行）" title="关闭（收到托盘，聊天照常保存）">' + ICON.close + '</button>' +
      '</div>';
    document.body.prepend(bar);

    /* 拖动区：按住左键拖窗口；第二次按下（双击）切换最大化 / 还原。
       有些系统里 startDragging 会吃掉 dblclick，所以用 mousedown 的 detail 判断双击，dblclick 只做兜底。 */
    bar.addEventListener('mousedown', (e) => {
      if (e.button !== 0 || !e.target.closest('[data-dtb-drag]')) return;
      e.preventDefault();
      if (e.detail >= 2) { toggleMaximize(); return; }
      call('startDragging');
    });
    bar.addEventListener('dblclick', (e) => { if (e.target.closest('[data-dtb-drag]')) toggleMaximize(); });
    bar.addEventListener('click', (e) => {
      const btn = e.target.closest('[data-dtb]'); if (!btn) return;
      const act = btn.dataset.dtb;
      if (act === 'min') call('minimize');
      else if (act === 'max') toggleMaximize();
      else if (act === 'close') call('close');
    });
    /* 双击按钮本身不触发最大化 */
    bar.querySelector('.dtb-controls').addEventListener('mousedown', (e) => e.stopPropagation());
    window.addEventListener('resize', syncMaximized, { passive: true });
    window.addEventListener('focus', syncMaximized);
    syncMaximized();
  }

  function init() { if (isCustom()) build(); }
  if (document.readyState === 'loading') document.addEventListener('DOMContentLoaded', init, { once: true }); else init();
  /* 桌面壳若稍晚才注入属性或接口，也能补上 */
  new MutationObserver(() => { if (!bar && isCustom() && document.body) build(); })
    .observe(root, { attributes: true, attributeFilter: ['data-desktop-frame'] });
  window.addEventListener('load', init, { once: true });
})();
