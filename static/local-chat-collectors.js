/* Explicit Owner entry for local conversation collection. */
(() => {
  const antigravity = {id:'antigravity',label:'Antigravity'};
  const sources = [{id:'dsh',label:'DSH'}, {id:'claude',label:'Claude'}, {id:'cursor',label:'Cursor'},
    {id:'workbuddy',label:'WorkBuddy'}, {id:'opencode',label:'OpenCode'},
    {id:'zcode',label:'ZCode'}, {id:'kimi',label:'Kimi Work'}];
  const fourSources = new Set(['antigravity','workbuddy','opencode','zcode','kimi']);
  const safe = value => String(value ?? '').replace(/[&<>"']/g, ch =>
    ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;','\'':'&#39;'}[ch]));
  const url = (id, action) => '/api/local-chat-collectors/' + id + '/' + action;
  const states = new Map();
  const discoveries = new Map();
  const fail = error => {
    const raw = String(error?.message || error || '请求失败');
    try { return JSON.parse(raw).detail || raw; } catch { return raw; }
  };
  const localTime = value => {
    if (!value) return '尚未检查';
    const date = new Date(value);
    return Number.isNaN(date.getTime()) ? '时间待核对' : date.toLocaleString('zh-CN', {month:'numeric',day:'numeric',hour:'2-digit',minute:'2-digit'});
  };
  function sessionLabel(row, status, isAntigravity) {
    const id = String(row.session_id);
    const title = String(row.title ?? '').trim() || '未命名会话 · ' + id.slice(0, 8);
    const result = Object.hasOwn(status.sessions || {}, id) ? status.sessions[id] : null;
    const saved = Number(result?.saved_messages || 0);
    const notes = [];
    if (isAntigravity && !row.source_bytes) notes.push('仅有会话索引，正文暂不可用');
    else if (result?.last_error || result?.unverified_turns) notes.push('有内容待核对');
    else if (result?.pending_turns) notes.push('有回合待完成');
    else if (isAntigravity && !saved) notes.push('发现本地正文，尚未归档');
    if (saved) notes.push('已保存 ' + saved + ' 条消息');
    if (!isAntigravity && !notes.length) notes.push(row.available_messages == null ?
      '已发现本地缓存' : '当前可见 ' + row.available_messages + ' 条缓存消息');
    return '<span class="local-chat-session-text"><b>' + safe(title) + '</b><small>' +
      safe(notes.join(' · ')) + '</small></span>';
  }
  function render(id) {
    const isAntigravity = id === antigravity.id;
    const config = isAntigravity ? antigravity : sources.find(item => item.id === id);
    const status = states.get(id);
    const discovery = discoveries.get(id);
    const card = document.getElementById('local-chat-' + id);
    if (!card) return;
    if (!status) { card.innerHTML = '<p>状态尚未取得。请刷新。</p>'; return; }
    const found = discovery?.sessions || (isAntigravity ? status.discovered_sessions : null) || [];
    const checked = status.history?.archived_messages || 0;
    const enabled = Boolean(status.enabled);
    const wasConnected = Boolean(status.ever_configured);
    const mode = status.policy === 'paused' ? status.resume_policy : status.policy;
    const selectedIds = new Set(status.selected_session_ids || []);
    const profiles = status.available_profiles || [];
    const selectedProfile = discovery?.selected_profile || status.selected_profile || '';
    /* 一条都读不出来（可能是软件升级后换了格式）不能算「跳过几条旧缓存」：明确标成需处理并写出原因 */
    const readUnreadable = window.jieduAiState?.unreadableReason || (() => '');
    const discovered = discovery && { ...discovery, current_session_ids: (discovery.sessions || []).map(row => row.session_id) };
    const unreadable = readUnreadable(discovered || status);
    const unreadableNote = unreadable ? unreadable + '。已经存好的聊天都还在；请先更新界渡，再点「立即检查」，还是不行就到「故障排查」复制诊断信息。' : '';
    const issue = unreadableNote || status.last_error || (discovery?.current_decode_errors ?
      '有 ' + discovery.current_decode_errors + ' 条旧缓存读不出来，已先跳过；能读的聊天照常保存。' : '');
    /* B2-r3：跳过旧缓存、等稳定快照这类局部提示只在这张卡里温和地提一句，不把状态拉成需处理 */
    const softIssue = window.jieduAiState?.softIssue || (() => false);
    const issueSoft = Boolean(issue) && !unreadable && (!status.last_error || status.issue_severity === 'soft' || (status.issue_severity !== 'hard' && softIssue(status.last_error)));
    const hardIssue = Boolean(issue) && !issueSoft;
    const pending = id === 'cursor' || fourSources.has(id) ? (status.history?.pending_turns || 0) : 0;
    const sourceMissing = enabled && status.source_detected === false;
    const lastCheck = Date.parse(status.last_sync_at || '');
    const stale = enabled && Number.isFinite(lastCheck) && Date.now() - lastCheck > 120000;
    const attention = enabled && !sourceMissing && (hardIssue || (status.history?.unverified_turns || 0) > 0 ||
      (status.indexed_without_transcript?.in_scope_count || 0) > 0);
    /* B2-r2：这张子卡只说「本机自动保存聊天」自己的开关态，不拿合并了 MCP 的 unified_label 来盖——
       没开启 / 已暂停 / 本机没找到时如实显示未连接；开着时，只有本卡自己的后端状态（/status）报需处理才显示需处理。 */
    /* B2-r4：AI 本身没连上界渡、只在本机自动保存（local_only）时，这张卡的小标签说「保存中」，不说「已连接」，免得和左侧的「仅存聊天」打架 */
    const sharedMode = window.jieduAiState?.connectionMode?.(status);
    const mcpLocalOnly = sharedMode ? sharedMode === 'local_only' : Boolean(window.jieduAiState?.toolState?.(id)?.localOnly);
    const own = sourceMissing ? { state: 'off', label: '未连接', hint: '这台电脑上没找到它，设置还在' } :
      hardIssue && enabled ? { state: 'warn', label: '需处理', hint: unreadable || '保存聊天时遇到问题' } :
      enabled ? { state: 'ok', label: mcpLocalOnly ? '保存中' : '已连接', hint: stale ? '最近一次检查有点久了' : isAntigravity && !status.last_sync_at ? '等第一次检查' : issueSoft ? '正在自动保存新聊天，有一条小提示' : '正在自动保存新聊天' } :
      { state: 'off', label: '未连接', hint: status.policy === 'paused' || wasConnected ? '已暂停，存好的都还在' : isAntigravity ? '还没授权' : '还没开启自动保存' };
    const backend = window.jieduAiState?.unifiedFrom?.(status);
    const unified = own.state !== 'off' && backend?.status === 'attention' ? { state: 'warn', label: '需处理', hint: unreadable || backend.hint || own.hint } : own;
    const stateLabel = unified.label;
    /* 没开启或已暂停时标签不变，但读不出来的原因照样写在摘要里 */
    const stateHint = [unified.hint || (attention ? '有几条记录要核对' : ''), unified.state === 'off' && !sourceMissing ? unreadable : ''].filter(Boolean).join(' · ');
    const scope = mode === 'all' ? '当前及以后发现的会话' :
      mode === 'selected' && selectedIds.size ? '已选 ' + selectedIds.size + ' 个会话' : '尚未授权';
    const sourceNote = status.source_detected === false ? '未发现本机聊天来源' :
      status.source_readable === false ? (hardIssue ? '来源待核对' : '暂时没有可读的聊天') : '';
    const attachments = status.attachments || {};
    const imageNote = attachments.available || attachments.missing ?
      ' · 图片已保存 ' + Number(attachments.available || 0) + ' 张' +
      (attachments.missing ? '，待核对 ' + Number(attachments.missing) + ' 条引用' : '') : '';
    const description = id === 'dsh' ?
      '仅保存用户正文和已完成的最终答复；思考、工具与系统记录不入档。' :
      id === 'cursor' ?
      '已完成的用户正文和最终答复进入标准档案，进度原文另存。来源移除后原档案和采集范围保留。' :
      id === 'antigravity' ?
      '只读本地聊天。正文里的代码会保留；工具调用、终端输出和内部思考不作为对话正文。归档不需要配置 MCP。' :
      fourSources.has(id) ?
      '真实读取后采集本机可读聊天；只保存已完成轮次的用户正文和最终答复。' :
      '仅覆盖本机当前可读缓存，不能代表云端全部历史。';
    /* 卡片配色直接取本卡结构化状态：保存中（未连 AI）→ local，已连接 → ok，需处理 → warn，其余 → idle */
    card.dataset.tone = unified.state === 'warn' ? 'warn' : unified.state === 'ok' ? (mcpLocalOnly ? 'local' : 'ok') : 'idle';
    card.innerHTML =
      '<div class="local-chat-card-head"><h3>' + config.label + (isAntigravity ? ' 本地聊天' : '') + '</h3><strong>' +
      safe(stateLabel) + '</strong></div>' +
      '<p class="local-chat-summary">' + (stateHint ? safe(stateHint) + ' · ' : '') + '已保存 ' + checked + ' 条消息 · 最近检查 ' + safe(localTime(status.last_sync_at)) +
      (pending ? ' · ' + safe(pending) + ' 个回合未结束' : '') + safe(imageNote) + '</p>' +
      (isAntigravity ? '<p class="local-chat-scope">' + (enabled ? '当前范围' : '保存的范围') + ' · ' +
        safe(scope) + (sourceNote ? ' · ' + safe(sourceNote) : '') + '</p>' : '') +
      '<details class="local-chat-details"><summary>保存范围和要核对的地方</summary><p>' + safe(description) + '</p>' +
      (issue ? '<p class="local-chat-issue' + (issueSoft ? ' is-soft' : '') + '" role="status">' + (issueSoft ? '小提示：' : '') + safe(issue) + '</p>' : '') +
      (unreadable && status.last_error ? '<p class="local-chat-issue is-soft">原始提示：' + safe(status.last_error) + '</p>' : '') +
      (pending ? '<p role="status">' + safe(pending) + ' 个回合仍在生成；最终答复尚未归档。</p>' : '') +
      '<p class="local-chat-boundary">' + safe(status.history_coverage || '') + '</p></details>' +
      (id === 'claude' && profiles.length > 1 ?
        '<label class="local-chat-profile">选择 Claude 本机资料目录<select data-profile><option value="">请选择</option>' +
        profiles.map(profile => '<option value="' + safe(profile.id) + '"' +
          (profile.id === selectedProfile ? ' selected' : '') + '>' +
          safe(profile.label) + '</option>').join('') + '</select></label>' : '') +
      '<div class="local-chat-actions"><button type="button" class="copy-button" data-discover="' + id + '">' +
        (isAntigravity ? '刷新本机会话' : '查看本机会话') + '</button>' +
      (enabled ? '<button type="button" class="copy-button" data-sync="' + id + '">立即检查</button>' +
        '<button type="button" class="copy-button" data-pause="' + id + '">暂停采集</button>' : '') + '</div>' +
      (discovery || isAntigravity ? '<div class="local-chat-choice"><p>' +
        (isAntigravity ? '发现 ' + found.length + ' 个本机会话' : '当前本机可读会话：' + found.length) +
        (discovery?.current_decode_errors ? '；另有 ' + discovery.current_decode_errors + ' 条缓存记录不可读' : '') + '</p>' +
        (found.length ? '<label><input type="radio" name="scope-' + id + '" value="selected"' +
          (mode !== 'all' ? ' checked' : '') + '>只采集勾选会话</label>' +
          '<label><input type="radio" name="scope-' + id + '" value="all"' +
          (mode === 'all' ? ' checked' : '') + '>采集当前及以后发现的本机会话</label>' +
          '<div class="local-chat-session-list">' + found.map(row =>
            '<label><input type="checkbox" data-session-id="' + safe(row.session_id) + '"' +
            (selectedIds.has(row.session_id) ? ' checked' : isAntigravity && !row.source_bytes ? ' disabled' : '') + '>' +
            sessionLabel(row, status, isAntigravity) + '</label>').join('') + '</div>' +
          '<label class="local-chat-confirm"><input type="checkbox" data-owner-confirm>我确认按上述范围保存本机聊天</label>' +
          '<button type="button" class="primary" data-enable="' + id + '">' +
          (enabled ? '更新采集范围' : wasConnected && isAntigravity ? '恢复采集' : '开始归档') + '</button>' : '<p>' + (unreadable ? safe(unreadable) + '，暂时没有可选择的会话。' : '没有可选择的会话。') + '</p>') +
        '</div>' : '') +
      '<p class="local-chat-feedback" role="status"></p>';window.jieduUi?.enhanceSelects?.(card);
    card.querySelector('[data-discover]')?.addEventListener('click', async buttonEvent => {
      const button = buttonEvent.currentTarget; button.disabled = true;
      const profile = card.querySelector('[data-profile]')?.value || selectedProfile;
      if (id === 'claude' && status.source_ambiguous && !profile) {
        card.querySelector('.local-chat-feedback').textContent = '请先选择一个 Claude 资料目录。';
        button.disabled = false; return;
      }
      if (isAntigravity) { await refreshCollector(card,id,true); return; }
      try { discoveries.set(id, await api(url(id,'discover') + '?refresh=1' +
        (profile ? '&profile_id=' + encodeURIComponent(profile) : ''), {force:true,ttl:0})); render(id); }
      catch (error) { card.querySelector('.local-chat-feedback').textContent = fail(error); button.disabled = false; }
    });
    card.querySelector('[data-enable]')?.addEventListener('click', async buttonEvent => {
      const current = buttonEvent.currentTarget.closest('.local-chat-card');
      const confirm = current.querySelector('[data-owner-confirm]');
      const selected = [...current.querySelectorAll('[data-session-id]:checked')]
        .map(node => node.dataset.sessionId);
      const policy = current.querySelector('input[name="scope-' + id + '"]:checked')?.value || 'selected';
      if (!confirm?.checked || (policy === 'selected' && !selected.length)) {
        current.querySelector('.local-chat-feedback').textContent = '请勾选会话并确认归档范围。';
        return;
      }
      const button = buttonEvent.currentTarget; button.disabled = true;
      try {
        states.set(id, await apiPost(url(id,'configure'),
          {policy,selected_session_ids:isAntigravity && policy === 'all' ? [] : selected,profile_id:discovery?.selected_profile || null,
           owner_confirmed:true}));
        syncShared();
        if (card.isConnected) render(id);
      } catch (error) { current.querySelector('.local-chat-feedback').textContent = fail(error); button.disabled = false; }
    });
    card.querySelector('[data-pause]')?.addEventListener('click', async event => {
      const button = event.currentTarget; button.disabled = true;
      try { states.set(id, await apiPost(url(id,'configure'),
        {policy:'paused',selected_session_ids:[],owner_confirmed:true})); syncShared(); if (card.isConnected) render(id); }
      catch (error) { card.querySelector('.local-chat-feedback').textContent = fail(error); button.disabled = false; }
    });
    card.querySelector('[data-sync]')?.addEventListener('click', async event => {
      const button = event.currentTarget; button.disabled = true;
      /* 检查成功就以新状态为准，之前「查看本机会话」的旧结果作废，不留过期的读不出来提示；要看会话再点一次 */
      try { states.set(id, await apiPost(url(id,'sync'),{owner_confirmed:true})); discoveries.delete(id); syncShared(); if (card.isConnected) render(id); }
      catch (error) { card.querySelector('.local-chat-feedback').textContent = fail(error); button.disabled = false; }
    });
  }
  /* 状态变了（开启 / 暂停 / 立即检查）后，让共享连接状态强制核对一次，首页、聊天记录、故障排查跟着更新 */
  const syncShared = () => { try { window.jieduAiState?.refresh?.({force:true}); } catch (e) {} };
  /* manual：用户手动刷新 / 重试时带 refresh=1，绕过后端短缓存 */
  async function refreshCollector(card,id,manual=false) {
    card.setAttribute('aria-busy','true');
    try {
      const status = await api(url(id,'status') + (manual ? '?refresh=1' : ''), {force:true,ttl:0});
      if (!card.isConnected) return;
      states.set(id, status);
      render(id);
    } catch (error) {
      if (!card.isConnected) return;
      const feedback = card.querySelector('.local-chat-feedback');
      if (feedback) {
        feedback.textContent = fail(error);
        card.querySelector('[data-discover]').disabled = false;
      } else {
        card.innerHTML = '<p role="status">' + safe(fail(error)) +
          '</p><button type="button" class="copy-button">重试读取</button>';
        card.querySelector('button').addEventListener('click', event => {
          event.currentTarget.disabled = true;
          refreshCollector(card,id,true);
        });
      }
    } finally {
      card.removeAttribute('aria-busy');
    }
  }
  window.jieduLocalCollectors = {
    supports: id => id === antigravity.id || sources.some(source => source.id === id),
    mount(id) {
      const card = document.getElementById('local-chat-' + id);
      if (!card || card.dataset.mounted) return;
      card.dataset.mounted = 'true';
      discoveries.delete(id);
      refreshCollector(card,id);
    }
  };
})();
