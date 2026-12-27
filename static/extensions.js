/* 设置 → 可选扩展包：按需下载或卸载「语义搜索增强包」「离线 OCR 识别包」。
   只负责这一张卡片和全站的跳转入口；下载、校验、解压、启用都在后台做，这里按 /api/extensions 的返回值如实展示。
   有任务在跑时每 1.2 秒读一次进度，空闲、离开设置页或窗口不可见时一律不轮询。 */
(() => {
  const page = document.getElementById('protection'), card = document.getElementById('studioExtensions');
  if (!page || !card) return;
  const list = card.querySelector('#extList'), notice = card.querySelector('#extNotice'), foot = card.querySelector('#extFoot');
  const free = card.querySelector('#extFree'), network = card.querySelector('#extNetwork'), refreshButton = card.querySelector('#extRefresh');
  const POLL_MS = 1200, NETWORK_KEY = 'jiedu.extensions.network';
  const RUNNING = new Set(['downloading', 'retrying', 'verifying', 'extracting', 'activating']);
  const STAGES = {downloading: '正在下载', retrying: '网络不稳，正在重试', verifying: '正在校验文件', extracting: '正在解压', activating: '正在启用'};
  const BADGES = {not_installed: ['off', '未安装'], partial: ['warn', '还没装完整'], installed: ['ok', '已安装'], installing: ['run', '正在安装'],
    paused: ['warn', '已暂停'], failed: ['down', '没装成功'], pending_remove: ['warn', '重启后移除']};
  const REMOVE_TEXT = '已停用并标记卸载，重启界渡后自动释放磁盘空间';
  const REUSE_TEXT = '已从上一版本复用模型权重，无需重复下载';
  let data = null, mode = 'idle', problem = '', sequence = 0, timer = 0, busy = '', misses = 0, wasActive = page.classList.contains('active');
  /* 每个扩展包最近一次操作的结果；开始新操作时清掉，失败提示在状态变化后也清掉 */
  const notes = new Map();
  const esc = value => String(value ?? '').replace(/[&<>"']/g, ch => ({'&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;'}[ch]));
  const size = bytes => typeof formatFileSize === 'function' ? formatFileSize(bytes) : Math.round(Number(bytes || 0) / 1048576) + ' MB';
  const amount = value => Math.max(0, Number(value) || 0);
  const clip = (value, limit = 140) => { const text = String(value ?? '').replace(/\s+/g, ' ').trim(); return text.length > limit ? text.slice(0, limit - 1) + '…' : text; };
  const reason = (error, fallback) => clip(typeof protectionMessage === 'function' ? protectionMessage(error, fallback) : fallback);
  const items = () => Array.isArray(data?.extensions) ? data.extensions.filter(row => row?.id) : [];
  const task = () => data?.task && typeof data.task === 'object' ? data.task : null;
  const running = () => RUNNING.has(task()?.state) || items().some(row => row.state === 'installing');
  const onPage = () => page.classList.contains('active');
  const isLocked = error => [401, 403, 423].includes(error?.status);
  const smooth = () => matchMedia('(prefers-reduced-motion: reduce)').matches ? 'instant' : 'smooth';
  try { if (localStorage.getItem(NETWORK_KEY) === 'direct') network.value = 'direct'; } catch (_) {}
  const networkMode = () => network.value === 'direct' ? 'direct' : 'system_proxy';
  function setNetwork(value) { network.value = value; try { localStorage.setItem(NETWORK_KEY, value); } catch (_) {} window.jieduUi?.syncSelects?.(card); }

  /* ---------- 读取与轮询 ---------- */
  function stop() { clearTimeout(timer); timer = 0; }
  function schedule() {
    stop();
    if (mode === 'ready' && running() && !busy && onPage() && !document.hidden) timer = setTimeout(load, misses ? Math.min(6000, POLL_MS * (misses + 1)) : POLL_MS);
  }
  function apply(next) {
    const before = running(), states = new Map(items().map(row => [row.id, row.state]));
    data = next && typeof next === 'object' ? next : {}; mode = 'ready'; problem = ''; misses = 0;
    for (const row of items()) if (notes.get(row.id)?.tone === 'down' && states.get(row.id) !== row.state) notes.delete(row.id);
    render(); schedule();
    /* 模型权重能直接沿用时，点完安装后台可能当场就装好了，中间没有「正在安装」这一步 */
    const landed = items().some(row => row.state === 'installed' && states.has(row.id) && states.get(row.id) !== 'installed');
    if (landed || (before && !running())) settled();
  }
  /* 装好或卸掉以后，搜索、地图、知识库状态都可能变，让别的页面下次进入时重新读 */
  function settled() { try { invalidateGet(); mapReady = false; } catch (_) {} Promise.resolve(window.jieduAiState?.checkHealth?.()).catch(() => {}); }
  function fail(error) {
    if (error?.status === 404) { mode = 'unsupported'; data = null; }
    else if (isLocked(error)) { mode = 'locked'; data = null; }
    else if (data) { misses++; problem = '暂时读不到最新状态' + (running() ? '，正在重试；已经开始的下载不受影响。' : '，请稍后点「刷新清单」。'); }
    else { mode = 'error'; problem = reason(error, '暂时读不到扩展包状态，请稍后重试'); }
    render(); schedule();
  }
  async function load() {
    const run = ++sequence; stop();
    try { const next = await api('/api/extensions', {ttl: 0, force: true, scope: 'extensions'}); if (run === sequence) apply(next); }
    catch (error) { if (run === sequence && !isRequestCancelled(error)) fail(error); }
  }
  /* 会改状态的操作：同一时刻只发一个；发出前作废在路上的读取，免得旧进度盖住新结果 */
  async function act(owner, action, url, body, done) {
    if (busy) return;
    busy = owner + ':' + action; const run = ++sequence; stop(); notes.delete(owner); render();
    try {
      const result = await apiPost(url, body);
      busy = '';
      if (done) done(result); else if (run === sequence) return apply(result);
    } catch (error) {
      busy = '';
      if (isLocked(error)) return fail(error);
      notes.set(owner, {tone: 'down', text: reason(error, '没有成功，请稍后再试')}); render();
    }
    return load();
  }
  const endpoint = (id, action) => '/api/extensions/' + encodeURIComponent(id) + '/' + action;
  function refreshManifest() {
    if (mode !== 'ready' || data?.packaged === false) return load();
    return act('list', 'refresh', '/api/extensions/refresh', {network_mode: networkMode()});
  }

  /* ---------- 展示 ---------- */
  function sizes(row) {
    const parts = [], installed = amount(row.installed_bytes), download = amount(row.download_bytes), left = amount(row.remaining_download_bytes), total = amount(row.install_bytes);
    if (row.version) parts.push('版本 ' + row.version);
    if (['installed', 'pending_remove'].includes(row.state)) { if (installed) parts.push('占用 ' + size(installed)); return parts; }
    if (download) parts.push(left >= download ? '下载 ' + size(download) : left ? `还需下载 ${size(left)}（共 ${size(download)}）` : '文件已齐，无需下载');
    if (total) parts.push('装好后占用 ' + size(total));
    return parts;
  }
  /* 后台的默认说明只是把徽标上的状态再说一遍，不重复显示 */
  const PLAIN = new Set(['未安装', '已就绪', '已安装', ...Object.values(BADGES).map(([, label]) => label)]);
  function said(row) {
    const text = clip(row.message);
    if (PLAIN.has(text.replace(/[。.！!\s]+$/, ''))) return '';
    return row.state === 'partial' && reused(row) && /继承|复用|沿用/.test(text) ? '' : text;
  }
  const reused = row => (row.components || []).some(part => ['inherited_hardlink', 'inherited_copy'].includes(part?.origin));
  function rowNotes(row, current) {
    const out = [], own = notes.get(row.id), left = amount(row.remaining_download_bytes), notReady = row.state === 'installed' && !row.ready, message = said(row);
    if (reused(row) && row.state !== 'pending_remove') out.push(['ok', REUSE_TEXT + (row.state === 'installed' ? '' : left ? `，只需再下载 ${size(left)}` : '，不用再下载')]);
    if (row.state === 'pending_remove' || (row.restart_required && row.state === 'not_installed')) out.push(['warn', REMOVE_TEXT]);
    else if (row.restart_required) out.push(['warn', '已经装好，重启界渡后生效']);
    else if (notReady) out.push(['warn', message || '已安装，但还没准备好使用']);
    else if (row.state === 'failed') out.push(['down', clip(current?.error || message || current?.message) || '安装没有完成，可以重试']);
    else if (message && row.state !== 'installing') out.push(['', message]);
    const need = left + Math.max(0, amount(row.install_bytes) - amount(row.installed_bytes)), space = amount(data.free_bytes);
    if (data.packaged !== false && space && need > space && ['not_installed', 'partial', 'paused', 'failed'].includes(row.state)) out.push(['warn', `磁盘空间可能不够：大约需要 ${size(need)}，现在可用 ${size(space)}`]);
    if (own && !out.some(([, text]) => text === own.text)) out.push([own.tone, own.text]);
    return out;
  }
  function rowButtons(row) {
    const offline = ['unavailable', 'unpublished'].includes(data.manifest_state), other = running() && task()?.extension_id !== row.id;
    const make = (action, label, primary = false, blocked = '') => {
      const why = data.packaged === false ? '只有安装版的界渡能在这里管理扩展包' : blocked;
      return `<button type="button" class="${primary ? 'primary' : 'secondary'}" data-ext-action="${action}"${why || busy ? ' disabled' : ''}${why ? ` title="${esc(why)}"` : ''}${busy === row.id + ':' + action ? ' aria-busy="true"' : ''}>${esc(label)}</button>`;
    };
    const wait = other ? '等另一个扩展包处理完再继续' : '', blocked = wait || (offline ? '还没拿到下载清单' : '');
    switch (row.state) {
      case 'installing': return make('pause', '暂停') + make('cancel', '取消');
      case 'paused': return make('cancel', '取消') + make('install', '继续下载', true, blocked);
      case 'failed': return make('cancel', '取消') + make('retry', '重试', true, blocked);
      case 'partial': return (amount(row.installed_bytes) ? make('uninstall', '清理已有文件', false, wait) : '') + make('install', '继续安装', true, blocked);
      case 'installed': return make('uninstall', '卸载', false, wait);
      case 'pending_remove': return '';
      default: return make('install', '下载并安装', true, blocked);
    }
  }
  function rowHtml(source) {
    const current = task()?.extension_id === source.id ? task() : null, installing = source.state === 'installing' || RUNNING.has(current?.state);
    const row = installing ? {...source, state: 'installing'} : source;
    let [tone, label] = BADGES[row.state] || ['off', '状态待确认'];
    if (row.state === 'installed' && !row.ready) { tone = 'warn'; label = row.restart_required ? '重启后生效' : '还没就绪'; }
    const meta = sizes(row), progress = '<div class="ext-progress"><div class="ext-bar" role="progressbar" aria-label="安装进度" aria-valuemin="0" aria-valuemax="100"><i></i></div><p><span data-ext-stage role="status"></span><span data-ext-count></span></p></div>';
    return `<article class="ext-row" data-ext="${esc(row.id)}"><div class="ext-main"><div class="ext-title"><h3>${esc(row.name || row.id)}</h3><span class="ext-badge" data-tone="${tone}"><i aria-hidden="true"></i>${esc(label)}</span></div>` +
      (row.description ? `<p>${esc(row.description)}</p>` : '') + (meta.length ? `<p class="ext-meta">${meta.map(esc).join(' · ')}</p>` : '') +
      rowNotes(row, current).map(([kind, text]) => `<p class="ext-note" data-tone="${kind}">${esc(text)}</p>`).join('') +
      `</div><div class="ext-actions">${rowButtons(row)}</div>${installing ? progress : ''}</article>`;
  }
  /* 进度数字单独更新，不重建整行：正在点的按钮和键盘焦点不会被每秒的刷新打断 */
  function paintProgress() {
    const current = task();
    for (const node of list.querySelectorAll('.ext-row')) {
      const box = node.querySelector('.ext-progress'); if (!box) continue;
      const own = current?.extension_id === node.dataset.ext ? current : null, total = amount(own?.total), received = amount(own?.received);
      /* 校验、解压、启用阶段后台没给百分比时不拿下载量硬算，否则会一直显示 100% */
      const transfer = ['downloading', 'retrying'].includes(own?.state), raw = own?.percent ?? (total && transfer ? received / total * 100 : null), known = raw !== null && Number.isFinite(Number(raw)), percent = known ? Math.max(0, Math.min(100, Math.round(Number(raw)))) : 0;
      const bar = box.querySelector('.ext-bar'), stage = box.querySelector('[data-ext-stage]'), text = STAGES[own?.state] || '正在准备';
      bar.firstElementChild.style.width = percent + '%';
      if (known) bar.setAttribute('aria-valuenow', String(percent)); else bar.removeAttribute('aria-valuenow');
      if (stage.textContent !== text) stage.textContent = text;
      box.querySelector('[data-ext-count]').textContent = [total && (transfer || known) ? `${size(received)} / ${size(total)}` : '', known ? percent + '%' : ''].filter(Boolean).join(' · ');
    }
  }
  const paint = (host, html) => { if (host.dataset.html === html) return; host.dataset.html = html; host.innerHTML = html; host.hidden = !html; };
  const line = (text, buttons = '') => `<p>${esc(text)}</p>${buttons ? `<div>${buttons}</div>` : ''}`;
  function manifestNotice() {
    if (data.packaged === false) return line('当前不是安装版的界渡，扩展包由运行环境自己管理；这里只显示探测到的状态，不能安装或卸载。');
    if (data.manifest_state === 'cached' && data.manifest_error) return line(`清单这次没有刷新成功，先用着上次保存的。原因：${clip(data.manifest_error)}`);
    const head = {unavailable: '暂时拿不到扩展包的下载清单，现在不能安装。', unpublished: '这个版本的扩展包还没有发布，暂时不能安装。'}[data.manifest_state]; if (!head) return '';
    const why = clip(data.manifest_error), now = networkMode(), button = (value, label) => `<button type="button" class="secondary" data-ext-manifest="${value}"${busy ? ' disabled' : ''}>${label}</button>`;
    return line(head + (why ? '原因：' + why : ''), button(now, '重试') + (now === 'direct' ? button('system_proxy', '改用系统代理再试') : button('direct', '改用直连再试')));
  }
  function render() {
    card.hidden = mode === 'idle' || mode === 'unsupported'; if (card.hidden) return;
    const ready = mode === 'ready', active = document.activeElement, held = list.contains(active) ? [active.closest('.ext-row')?.dataset.ext, active.dataset.extAction] : null;
    refreshButton.disabled = Boolean(busy) || mode === 'locked'; refreshButton.textContent = busy === 'list:refresh' ? '正在刷新…' : '刷新清单';
    network.disabled = mode === 'locked' || data?.packaged === false; window.jieduUi?.syncSelects?.(card);
    free.textContent = ready && amount(data.free_bytes) ? '可用空间 ' + size(data.free_bytes) : '';
    const own = notes.get('list')?.text;
    notice.dataset.tone = ready && data.manifest_state === 'cached' && !problem && !own ? 'soft' : '';
    paint(notice, mode === 'locked' ? line('解锁本机设置后管理可选扩展包', '<button type="button" class="secondary" data-ext-unlock>去解锁</button>') :
      mode === 'error' ? line(problem, '<button type="button" class="secondary" data-ext-reload>重试</button>') : manifestNotice() + (problem ? line(problem) : '') + (own ? line(own) : ''));
    paint(list, ready ? items().map(rowHtml).join('') : ''); paintProgress();
    const checked = new Date(ready && data.manifest_checked_at || NaN), when = Number.isNaN(checked.getTime()) ? '' : checked.toLocaleString('zh-CN', {month: 'numeric', day: 'numeric', hour: '2-digit', minute: '2-digit'});
    paint(foot, !ready || data.packaged === false ? '' : data.manifest_state === 'cached' ? esc(`现在用的是上次保存的清单${when ? `（${when}）` : ''}，联网后点「刷新清单」可以更新。`) : data.manifest_state === 'verified' && when ? esc('清单已核验 · ' + when) : '');
    if (held?.[0] && !list.contains(document.activeElement)) {
      const row = list.querySelector(`.ext-row[data-ext="${CSS.escape(held[0])}"]`);
      (row?.querySelector(`[data-ext-action="${held[1]}"]:not(:disabled)`) || row?.querySelector('button:not(:disabled)'))?.focus({preventScroll: true});
    }
  }

  /* ---------- 操作 ---------- */
  function confirmUninstall(row) {
    return new Promise(resolve => {
      const semantic = row.id === 'semantic', ready = id => (row.components || []).some(part => part?.id === id && part.state === 'installed'), dialog = document.createElement('dialog');
      dialog.className = 'ext-confirm'; dialog.setAttribute('aria-labelledby', 'extConfirmTitle');
      dialog.innerHTML = `<form method="dialog"><h2 id="extConfirmTitle">卸载「${esc(row.name || row.id)}」？</h2><p>${semantic ? '卸载后「按意思搜」会停用，按字词搜照常可用。' : '卸载后不再识别图片和扫描版 PDF 里的字，已经识别好的文字都还在。'}你的资料不受影响，以后随时可以重新安装。</p>` +
        /* 运行时和权重都在，「只卸运行时」才有意义；只剩权重时勾了等于什么都没清 */
        (semantic && ready('semantic_runtime') && ready('bge_m3') ? '<label class="ext-keep"><input type="checkbox" data-keep><span>保留约 2.2 GB 语义模型权重，仅卸运行时<small>以后再装时，这部分不用重新下载</small></span></label>' : '') +
        '<div class="dialog-actions"><button value="cancel" class="secondary">先不卸载</button><button value="confirm" class="danger-button">确认卸载</button></div></form>';
      dialog.addEventListener('close', () => {
        const accepted = dialog.returnValue === 'confirm', keep = Boolean(dialog.querySelector('[data-keep]')?.checked);
        dialog.remove(); resolve(accepted ? {keep} : null);
      }, {once: true});
      document.body.append(dialog); dialog.showModal();
    });
  }
  async function run(id, action) {
    const row = items().find(item => item.id === id); if (!row || busy) return;
    if (action === 'install' || action === 'retry') return act(id, action, endpoint(id, 'install'), {network_mode: networkMode(), restart_failed: action === 'retry'});
    if (action === 'pause' || action === 'cancel') return act(id, action, endpoint(id, action), {});
    if (action !== 'uninstall') return;
    const answer = await confirmUninstall(row); if (!answer) return;
    return act(id, 'uninstall', endpoint(id, 'uninstall'), {owner_confirmed: true, keep_weights: answer.keep}, result => {
      const later = result?.status === 'pending_remove' || result?.restart_required === true, freed = amount(result?.freed_bytes);
      const text = later ? REMOVE_TEXT : '已卸载' + (freed ? `，释放了 ${size(freed)}` : '') + (answer.keep ? '；模型权重已保留' : '');
      notes.set(id, {tone: later ? 'warn' : 'ok', text}); showToast(text); settled();
    });
  }
  card.addEventListener('click', event => {
    const button = event.target.closest('button'); if (!button || button.disabled) return;
    if (button.dataset.extAction) return run(button.closest('.ext-row').dataset.ext, button.dataset.extAction);
    if (button.dataset.extManifest) { setNetwork(button.dataset.extManifest); return refreshManifest(); }
    if (button === refreshButton) return refreshManifest();
    if (button.hasAttribute('data-ext-reload')) return load();
    if (button.hasAttribute('data-ext-unlock')) {
      const panel = document.querySelector('#protectionPanel'); panel?.scrollIntoView({behavior: smooth(), block: 'center'});
      panel?.querySelector('input,button')?.focus({preventScroll: true});
    }
  });
  network.addEventListener('change', () => { setNetwork(networkMode()); render(); });

  /* ---------- 何时读取 ---------- */
  new MutationObserver(() => {
    const active = onPage(); if (active === wasActive) return;
    wasActive = active; if (active) load(); else stop();
  }).observe(page, {attributes: true, attributeFilter: ['class']});
  document.addEventListener('visibilitychange', () => { if (document.hidden) stop(); else if (onPage()) load(); });
  /* 设备模式下的 locked 是「旧密钥待迁移」，不算上锁，以接口返回为准 */
  const lockedNow = () => typeof protectionStatus !== 'undefined' && protectionStatus?.state === 'locked' && protectionStatus.access_mode !== 'device';
  addEventListener('jiedu:protection', () => {
    if (lockedNow()) { if (['ready', 'error'].includes(mode)) { sequence++; fail({status: 423}); } }
    else if (mode === 'locked' && onPage()) load();
  });
  if (wasActive) load();

  /* ---------- 全站入口 ---------- */
  const frame = () => new Promise(resolve => requestAnimationFrame(resolve));
  /* 上面的保护面板读完会改变高度，等它稳定后再滚，免得停在半路 */
  async function panelReady() {
    const until = Date.now() + 1500;
    while (document.querySelector('#protectionPanel')?.getAttribute('aria-busy') === 'true' && Date.now() < until) await new Promise(resolve => setTimeout(resolve, 50));
  }
  async function open() {
    switchPage('protection'); if (!onPage()) return false;
    await Promise.all([load(), panelReady()]); await frame(); await frame();
    if (!onPage()) return false;
    if (card.hidden) { showToast('当前版本还没有可选扩展包，更新界渡后再来看看'); return false; }
    /* 窄窗口下吸顶的有两层，按顶栏实际高度留出位置，标题才不会被压住 */
    const bar = document.querySelector('body > main > .topbar'); if (bar) card.style.scrollMarginTop = Math.round(bar.offsetHeight + (parseFloat(getComputedStyle(bar).top) || 0) + 16) + 'px';
    card.scrollIntoView({behavior: smooth(), block: 'start'}); card.focus({preventScroll: true});
    return true;
  }
  /* 各页的「去安装」按钮都只带 data-ext-open，统一从这里跳转；在弹窗里点的先把弹窗收起来 */
  document.addEventListener('click', event => {
    const button = event.target.closest?.('[data-ext-open]'); if (!button) return;
    button.closest('dialog')?.close(); window.jieduExtensions?.open();
  });
  /* has：已知装好并可用时为 true，已知不可用为 false，还没读过状态时为 null */
  window.jieduExtensions = {open, refresh: load, has: id => { const row = items().find(item => item.id === id); return row ? row.state === 'installed' && row.ready === true : null; }};
})();
