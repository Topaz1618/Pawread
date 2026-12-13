/* 用户中心：模型配置 + 用量记录
 *
 * 数据全部来自真实接口：
 *  - GET  /api/profile        资料、配置（Key 只有掩码）、额度、统计
 *  - POST /api/profile        保存配置 / 只改用户名（编辑资料弹窗）
 *  - POST /api/profile/test-key 验证 Key 并拉模型列表
 *  - GET  /api/profile/usage?range=... 明细
 *
 * 页面未登录时后端只渲染登录引导，脚本不做任何请求。
 */

(function () {
  'use strict';

  const T = window.PawreadI18n;
  const t = (key, params) => (T ? T.t(key, params) : key);

  const body = document.getElementById('profileBody');
  if (!body || body.classList.contains('hidden')) return;

  /* ---------------- 状态 ---------------- */

  /** 各服务商的候选模型（原型给定的默认列表），checked 表示已选中。 */
  const PROVIDER_MODELS = {
    openai: [
      { id: 'gpt-4o-mini', checked: true },
      { id: 'gpt-4o', checked: true },
      { id: 'gpt-4.1-mini', checked: false },
      { id: 'o4-mini', checked: false },
    ],
    deepseek: [
      { id: 'deepseek-chat', checked: true },
      { id: 'deepseek-reasoner', checked: true },
    ],
    anthropic: [
      { id: 'claude-3-5-sonnet', checked: true },
      { id: 'claude-3-5-haiku', checked: true },
    ],
    custom: [
      { id: 'qwen-plus', checked: true },
      { id: 'qwen-max', checked: false },
    ],
  };
  const PROVIDER_NAMES = {
    openai: 'OpenAI', deepseek: 'DeepSeek', anthropic: 'Anthropic',
    custom: '', qwen: '通义千问',
  };

  /** 已保存的配置。 */
  let saved = { provider: '', base_url: '', models: [], api_key_masked: '' };
  /** 当前选中的服务商。 */
  let provider = '';
  /** 当前时间范围。 */
  let range = 'all';
  /** 最近一次资料 / 用量响应，切语言时重画用。 */
  let lastProfile = null;
  let lastUsage = null;

  /* ---------------- 元素 ---------------- */

  const $ = (id) => document.getElementById(id);
  const apiKeyInput = $('apiKeyInput');
  const baseUrlInput = $('baseUrlInput');
  const modelListEl = $('modelList');
  const modelFallbackHint = $('modelFallbackHint');
  const keyFeedback = $('keyFeedback');

  const ACTIVE_BTN = 'provider-btn px-3 py-2 rounded-xl bg-rose-soft/80 border border-pink-200/80 text-on-surface text-[12.5px] font-medium text-left transition-all';
  const IDLE_BTN = 'provider-btn px-3 py-2 rounded-xl bg-[#f8fafc] hover:bg-rose-soft/40 border border-transparent text-on-surface-variant text-[12.5px] font-normal text-left transition-all';

  /* ---------------- 请求 ---------------- */

  async function api(url, options) {
    const response = await fetch(url, Object.assign({
      headers: { 'Content-Type': 'application/json' },
    }, options || {}));
    let data = {};
    try { data = await response.json(); } catch (err) { data = {}; }
    return { ok: response.ok, status: response.status, data };
  }

  /* ---------------- 格式化 ---------------- */

  function fmtNumber(value) {
    return Number(value || 0).toLocaleString();
  }

  function fmtCompact(value) {
    const n = Number(value || 0);
    if (n >= 1e6) return (n / 1e6).toFixed(2) + 'M';
    if (n >= 1e3) return (n / 1e3).toFixed(1) + 'K';
    return String(n);
  }

  function fmtDuration(ms) {
    const total = Math.round(Number(ms || 0) / 1000);
    const minutes = Math.floor(total / 60);
    const seconds = total % 60;
    if (minutes >= 60) {
      return t('profile.durationHourMin', { h: Math.floor(minutes / 60), m: minutes % 60 });
    }
    return minutes
      ? t('profile.durationMinSec', { m: minutes, s: seconds })
      : t('profile.durationSec', { s: seconds });
  }

  function fmtLastActive(value) {
    if (!value) return '';
    const today = new Date().toISOString().slice(0, 10);
    if (value.slice(0, 10) === today) {
      return t('profile.todayAt', { time: value.slice(11, 16) });
    }
    return value.slice(0, 16);
  }

  function providerLabel(key) {
    if (key === 'custom') return t('profile.providerCustom');
    return PROVIDER_NAMES[key] || key || '';
  }

  function langName(code) {
    const names = {
      cn: '中文', zh: '中文', en: 'English', ja: '日本語', ko: '한국어',
      es: 'Español', de: 'Deutsch', fr: 'Français',
    };
    return names[code] || code;
  }

  function candidates() {
    if (!PROVIDER_MODELS[provider]) PROVIDER_MODELS[provider] = [];
    return PROVIDER_MODELS[provider];
  }

  function selectedModels() {
    return candidates().filter((m) => m.checked).map((m) => m.id);
  }

  /* ---------------- 渲染：资料与统计 ---------------- */

  function renderProfile(payload) {
    lastProfile = payload;
    const user = payload.user || {};
    const llm = payload.llm || {};
    const quota = payload.quota || {};
    const usage = payload.usage || {};
    const stats = payload.stats || {};

    saved = llm;
    provider = llm.provider || 'openai';

    $('profileName').textContent = user.username || '';
    $('profileEmail').textContent = user.email || '';
    $('profileJoined').textContent = (user.created_time || '').slice(0, 16);
    $('profileLastActive').textContent = fmtLastActive(stats.last_active || '');
    const avatar = $('profileAvatar');
    avatar.textContent = (user.avatar && user.avatar.initial) || '?';
    avatar.style.background = '';
    avatar.style.color = '';

    /* 统计卡（按原型四卡） */
    const monthTotal = stats.month_total_tokens || 0;
    $('statMonthTokens').textContent = fmtNumber(monthTotal);
    $('statMonthSplit').textContent =
      `${t('profile.inputLabel')} ${fmtCompact(stats.month_prompt_tokens || 0)} · ` +
      `${t('profile.outputLabel')} ${fmtCompact(stats.month_completion_tokens || 0)}`;
    $('statMonthBar').style.width =
      (usage.total_tokens ? Math.min(100, (monthTotal / usage.total_tokens) * 100) : 0) + '%';

    const totalHours = (stats.total_duration_ms || 0) / 3600000;
    $('statTotalHours').textContent =
      totalHours >= 10 ? totalHours.toFixed(1) : totalHours.toFixed(1);
    $('statWeekDuration').textContent =
      t('profile.weekActive', { duration: fmtDuration(stats.week_duration_ms) });
    $('statAvgDuration').textContent =
      t('profile.avgDuration', { duration: fmtDuration(stats.avg_duration_ms) });

    $('statNoteCount').textContent = fmtNumber(stats.note_book_count || payload.note_count || 0);
    $('statPublicNotes').textContent =
      t('profile.publicNotes', { n: fmtNumber(stats.public_note_count || 0) });
    const langs = (stats.note_languages || []).map(langName);
    $('statNoteLanguages').textContent =
      langs.length ? t('profile.noteLanguagesCover', { langs: langs.join(' / ') }) : '';

    /* 计费模式卡 */
    const ownKey = !!llm.has_key;
    const exhausted = !ownKey && !payload.is_admin && ((quota.user_tokens || 0) <= 0 || (quota.global_micro_cny || 0) <= 0);
    const byokText = $('byokStatusText');
    if (byokText) byokText.textContent = ownKey ? t('profile.byokConnected') : t('profile.byokFree');
    $('billingModeTitle').textContent = ownKey ? t('profile.modeOwn') : t('profile.modeFree');
    if (ownKey) {
      const chain = (llm.models || []).slice(0, 2).join(' → ');
      const extra = (llm.models || []).length > 2 ? ` 等 ${(llm.models || []).length} 个` : '';
      $('billingModeDesc').textContent =
        `${providerLabel(provider)}${chain ? ' · ' + chain + extra : ''}`;
      $('billingStatusText').textContent = t('profile.modeOwnHint');
    } else {
      $('billingModeDesc').textContent = t('profile.modeFreeHint');
      $('billingStatusText').textContent = exhausted
        ? t('profile.freeExhaustedStatus') : t('profile.badgeFree');
    }
    const statusWrap = $('billingStatusText').parentElement;
    if (statusWrap) {
      statusWrap.style.color = exhausted ? '#b91c1c' : '#047857';
    }

    /* 服务商高亮 */
    document.querySelectorAll('.provider-btn').forEach((btn) => {
      btn.className = btn.getAttribute('data-provider') === provider ? ACTIVE_BTN : IDLE_BTN;
    });

    /* 已保存的配置回填到候选列表：已保存模型排前面并勾选，其余保留默认候选 */
    if (provider && PROVIDER_MODELS[provider]) {
      const savedModels = Array.isArray(llm.models) ? llm.models : [];
      const rest = PROVIDER_MODELS[provider].filter((m) => !savedModels.includes(m.id));
      PROVIDER_MODELS[provider] = savedModels.map((id) => ({ id, checked: true })).concat(rest);
    }

    /* 已保存的配置回填 */
    const activeProviderBtn = document.querySelector('.provider-btn[data-provider="' + provider + '"]');
    baseUrlInput.value = llm.base_url || (activeProviderBtn ? (activeProviderBtn.getAttribute('data-url') || '') : '');
    apiKeyInput.value = '';
    $('apiKeyMasked').textContent = llm.api_key_masked || '';
    renderModels();
  }

  /* ---------------- 渲染：模型列表 ---------------- */

  function renderModels() {
    const items = candidates();
    const selected = items.filter((m) => m.checked);

    if (selected.length > 1) {
      modelFallbackHint.textContent = t('profile.hintMulti', { n: selected.length });
    } else if (selected.length === 1) {
      modelFallbackHint.textContent = t('profile.hintSingle');
    } else {
      modelFallbackHint.textContent = t('profile.hintNone');
    }

    modelListEl.innerHTML = '';
    if (!items.length) {
      modelListEl.innerHTML =
        `<div class="text-[12px] text-on-surface-variant px-3.5 py-3">${t('profile.modelsEmpty')}</div>`;
      return;
    }

    let rank = 0;
    items.forEach((m, idx) => {
      if (m.checked) rank += 1;
      const row = document.createElement('div');
      row.className = m.checked
        ? 'group flex items-center justify-between gap-2 px-3.5 py-2.5 bg-white/85 hover:bg-white transition-colors'
        : 'group flex items-center justify-between gap-2 px-3.5 py-2.5 hover:bg-white/60 transition-colors';

      const left = document.createElement('button');
      left.type = 'button';
      left.className = 'flex items-center gap-2.5 min-w-0 flex-1 text-left cursor-pointer';
      left.addEventListener('click', () => {
        m.checked = !m.checked;
        renderModels();
      });

      const checkCircle = document.createElement('span');
      checkCircle.className = m.checked
        ? 'w-4 h-4 rounded-full bg-on-surface text-white flex items-center justify-center shrink-0 transition-colors'
        : 'w-4 h-4 rounded-full border border-black/15 bg-white flex items-center justify-center shrink-0 transition-colors';
      if (m.checked) {
        checkCircle.innerHTML = '<span class="material-symbols-outlined text-[11px]">check</span>';
      }

      const nameSpan = document.createElement('span');
      nameSpan.className = m.checked
        ? 'text-[12.5px] font-mono text-on-surface truncate'
        : 'text-[12.5px] font-mono text-on-surface-variant truncate';
      nameSpan.textContent = m.id;

      left.appendChild(checkCircle);
      left.appendChild(nameSpan);
      row.appendChild(left);

      const right = document.createElement('div');
      right.className = 'flex items-center gap-1.5 shrink-0';

      if (m.checked) {
        const rankText = document.createElement('span');
        rankText.className = rank === 1
          ? 'text-[11px] text-rose-accent tabular-nums'
          : 'text-[11px] text-on-surface-variant tabular-nums';
        rankText.textContent = rank === 1
          ? t('profile.rankFirst') : t('profile.rankNext', { n: rank });
        right.appendChild(rankText);

        if (selected.length > 1) {
          const controls = document.createElement('div');
          controls.className = 'flex items-center opacity-40 group-hover:opacity-100 transition-opacity';

          const upBtn = document.createElement('button');
          upBtn.type = 'button';
          upBtn.className = 'w-5 h-5 rounded hover:bg-black/[0.05] text-on-surface-variant hover:text-on-surface flex items-center justify-center cursor-pointer';
          upBtn.innerHTML = '<span class="material-symbols-outlined text-[14px]">keyboard_arrow_up</span>';
          upBtn.addEventListener('click', () => {
            if (idx > 0) { [items[idx - 1], items[idx]] = [items[idx], items[idx - 1]]; renderModels(); }
          });

          const downBtn = document.createElement('button');
          downBtn.type = 'button';
          downBtn.className = 'w-5 h-5 rounded hover:bg-black/[0.05] text-on-surface-variant hover:text-on-surface flex items-center justify-center cursor-pointer';
          downBtn.innerHTML = '<span class="material-symbols-outlined text-[14px]">keyboard_arrow_down</span>';
          downBtn.addEventListener('click', () => {
            if (idx < items.length - 1) { [items[idx + 1], items[idx]] = [items[idx], items[idx + 1]]; renderModels(); }
          });

          controls.appendChild(upBtn);
          controls.appendChild(downBtn);
          right.appendChild(controls);
        }
      }

      row.appendChild(right);
      modelListEl.appendChild(row);
    });
  }

  function feedback(message, ok) {
    const box = keyFeedback;
    const textEl = $('keyFeedbackText');
    if (textEl) textEl.textContent = message;
    box.classList.remove('hidden');
    box.className = 'px-3.5 py-2 rounded-xl text-[12px] ' +
      (ok ? 'bg-[#ecfdf5] text-[#047857]' : 'bg-[#fef2f2] text-[#b91c1c]');
  }

  /* ---------------- 事件：服务商 / Key / 模型 ---------------- */

  document.querySelectorAll('.provider-btn').forEach((btn) => {
    btn.addEventListener('click', () => {
      provider = btn.getAttribute('data-provider') || 'custom';
      const url = btn.getAttribute('data-url') || '';
      if (url) baseUrlInput.value = url;
      document.querySelectorAll('.provider-btn').forEach((other) => {
        other.className = other === btn ? ACTIVE_BTN : IDLE_BTN;
      });
      renderModels();
    });
  });

  $('toggleKeyVis').addEventListener('click', () => {
    const hidden = apiKeyInput.type === 'password';
    apiKeyInput.type = hidden ? 'text' : 'password';
    $('toggleKeyIcon').textContent = hidden ? 'visibility_off' : 'visibility';
  });

  $('addCustomModelBtn').addEventListener('click', () => {
    const input = $('customModelInput');
    const value = input.value.trim();
    if (!value) return;
    const items = candidates();
    if (!items.some((m) => m.id === value)) {
      items.push({ id: value, checked: true });
    }
    input.value = '';
    renderModels();
  });

  $('testKeyBtn').addEventListener('click', async () => {
    const icon = $('testKeyIcon');
    const label = $('testKeyLabel');
    const btn = $('testKeyBtn');
    const skeleton = $('modelLoadingSkeleton');
    btn.disabled = true;
    icon.classList.add('animate-spin');
    label.textContent = t('profile.testing');
    if (skeleton) skeleton.classList.remove('hidden');
    if (modelListEl) modelListEl.classList.add('hidden');
    try {
      const result = await api('/api/profile/test-key', {
        method: 'POST',
        body: JSON.stringify({
          base_url: baseUrlInput.value.trim(),
          api_key: apiKeyInput.value.trim(),
        }),
      });
      if (result.ok && result.data.ok) {
        const fetched = result.data.models || [];
        if (fetched.length) {
          const prevChecked = new Set(selectedModels());
          const list = fetched.map((id) => ({ id, checked: prevChecked.has(id) }));
          if (!list.some((m) => m.checked)) list[0].checked = true;
          PROVIDER_MODELS[provider || 'custom'] = list;
          renderModels();
          feedback(t('profile.testOk', { n: fetched.length }), true);
        } else {
          feedback(t('profile.testOkNoModels'), true);
        }
      } else {
        feedback(result.data && result.data.error_code ? (T && T.errorText ? T.errorText(result.data, result.status || 400) : t('error.' + result.data.error_code, result.data.error_params || {})) : ((result.data && result.data.error) || t('profile.testFail')), false);
      }
    } finally {
      if (skeleton) skeleton.classList.add('hidden');
      if (modelListEl) modelListEl.classList.remove('hidden');
      icon.classList.remove('animate-spin');
      label.textContent = t('profile.testKey');
      btn.disabled = false;
    }
  });

  $('saveKeyBtn').addEventListener('click', async () => {
    const models = selectedModels();
    if (baseUrlInput.value.trim() && !models.length) {
      feedback(t('profile.hintNone'), false);
      return;
    }
    const result = await api('/api/profile', {
      method: 'POST',
      body: JSON.stringify({
        provider,
        base_url: baseUrlInput.value.trim(),
        api_key: apiKeyInput.value.trim(),
        models,
      }),
    });
    if (result.ok) {
      feedback(t('profile.saved'), true);
      renderProfile(result.data);
    } else {
      feedback(result.data && result.data.error_code ? (T && T.errorText ? T.errorText(result.data, result.status || 400) : t('error.' + result.data.error_code, result.data.error_params || {})) : ((result.data && result.data.error) || t('profile.saveFail')), false);
    }
  });

  /* ---------------- 事件：编辑资料（改用户名） ---------------- */

  const editModal = $('editProfileModal');
  function closeEdit() { if (editModal) editModal.classList.add('hidden'); }

  $('editProfileBtn').addEventListener('click', () => {
    $('usernameInput').value = (lastProfile && lastProfile.user && lastProfile.user.username) || '';
    if (editModal) editModal.classList.remove('hidden');
    $('usernameInput').focus();
  });
  $('cancelEditProfileBtn').addEventListener('click', closeEdit);
  if (editModal) {
    editModal.addEventListener('click', (event) => {
      if (event.target === editModal) closeEdit();
    });
  }
  $('saveUsernameBtn').addEventListener('click', async () => {
    const username = $('usernameInput').value.trim();
    if (!username) {
      feedback(t('profile.usernameEmpty'), false);
      return;
    }
    const result = await api('/api/profile', {
      method: 'POST',
      body: JSON.stringify({ username }),
    });
    if (result.ok) {
      closeEdit();
      renderProfile(result.data);
      feedback(t('profile.usernameSaved'), true);
    } else {
      feedback(result.data && result.data.error_code ? (T && T.errorText ? T.errorText(result.data, result.status || 400) : t('error.' + result.data.error_code, result.data.error_params || {})) : ((result.data && result.data.error) || t('profile.saveFail')), false);
    }
  });

  /* ---------------- 用量明细 ---------------- */

  function renderUsage(payload) {
    lastUsage = payload;
    const list = $('usageList');
    const summary = payload.summary || {};
    const items = payload.items || [];
    list.innerHTML = '';

    if (!items.length) {
      const empty = document.createElement('div');
      empty.className = 'py-8 text-center text-[12.5px] text-on-surface-variant';
      empty.textContent = t('profile.usageEmpty');
      list.appendChild(empty);
    }

    items.forEach((item) => {
      const row = document.createElement('div');
      row.className = 'py-3.5 flex flex-col sm:flex-row sm:items-center justify-between gap-2';

      const left = document.createElement('div');
      left.className = 'flex flex-col gap-0.5 min-w-0';
      const titleRow = document.createElement('div');
      titleRow.className = 'flex items-center gap-2 min-w-0';
      const title = document.createElement('span');
      title.className = 'text-[13.5px] font-medium text-on-surface truncate';
      title.textContent = item.title || item.task_id || '-';
      const mode = document.createElement('span');
      mode.className = 'text-[11px] shrink-0 ' +
        (item.used_own_key ? 'text-[#047857]' : 'text-rose-accent');
      mode.textContent = item.used_own_key ? t('profile.rowOwnKey') : t('profile.rowFree');
      titleRow.appendChild(title);
      titleRow.appendChild(mode);

      const meta = document.createElement('div');
      meta.className = 'flex flex-wrap items-center gap-2 text-[11.5px] text-on-surface-variant tabular-nums';
      meta.textContent = [
        item.language ? langName(item.language) : '',
        item.models || '',
        (item.created_time || '').slice(0, 16),
      ].filter(Boolean).join(' · ');
      left.appendChild(titleRow);
      left.appendChild(meta);

      const right = document.createElement('div');
      right.className = 'flex sm:flex-col items-baseline sm:items-end justify-between gap-0.5 shrink-0 tabular-nums';
      const tokens = document.createElement('span');
      tokens.className = 'text-[13px] font-medium text-on-surface';
      tokens.textContent = `${fmtNumber(item.total_tokens || 0)} tokens`;
      const duration = document.createElement('span');
      duration.className = 'text-[11px] text-on-surface-variant';
      duration.textContent = fmtDuration(item.duration_ms);
      right.appendChild(tokens);
      right.appendChild(duration);

      row.appendChild(left);
      row.appendChild(right);
      list.appendChild(row);
    });

    $('usageFooterLeft').textContent = t('profile.usageFooterBooks', {
      tasks: fmtNumber(summary.task_count || 0),
      duration: fmtDuration(summary.duration_ms),
    });
    $('usageFooterRight').textContent =
      `${t('profile.usageTotal')} ${fmtNumber(summary.total_tokens || 0)} tokens`;
  }

  async function loadUsage(nextRange) {
    range = nextRange || range;
    document.querySelectorAll('.range-btn').forEach((btn) => {
      const active = btn.getAttribute('data-range') === range;
      btn.className = 'range-btn px-3 py-1 rounded-full transition-all ' +
        (active ? 'bg-[#161c27] text-white font-medium'
                : 'text-on-surface-variant hover:text-on-surface');
    });
    const result = await api('/api/profile/usage?range=' + encodeURIComponent(range));
    if (result.ok) renderUsage(result.data);
  }

  document.querySelectorAll('.range-btn').forEach((btn) => {
    btn.addEventListener('click', () => loadUsage(btn.getAttribute('data-range')));
  });

  /* ---------------- 初始化 ---------------- */

  window.addEventListener('pawread:langchange', () => {
    if (lastProfile) renderProfile(lastProfile);
    if (lastUsage) renderUsage(lastUsage);
  });

  api('/api/profile').then((result) => {
    if (!result.ok) return;
    renderProfile(result.data);
    loadUsage('all');
  });
})();
