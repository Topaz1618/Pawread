(function () {
  'use strict';

  const API = {
    offer: '/api/welcome/offer',
    claim: '/api/welcome/claim',
    pendingAction: '/api/welcome/pending-action',
    consumable: '/api/welcome/consumable',
    quota: '/api/quota',
    outOfTokenTemplate: '/design/outoftoken1'
  };

  function postJson(url, body) {
    return fetch(url, {
      method: 'POST',
      credentials: 'same-origin',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(body || {})
    }).then(response => response.json().then(data => {
      if (!response.ok || (data && data.error_code)) {
        const error = new Error((data && data.error_code) || ('HTTP ' + response.status));
        error.data = data;
        error.status = response.status;
        throw error;
      }
      return data;
    }));
  }

  function getJson(url) {
    return fetch(url, { credentials: 'same-origin' })
      .then(response => response.json().then(data => {
        if (!response.ok || (data && data.error_code)) {
          const error = new Error((data && data.error_code) || ('HTTP ' + response.status));
          error.data = data;
          error.status = response.status;
          throw error;
        }
        return data;
      }));
  }

  function titleFromArticle(article) {
    if (!article) return '';
    if (article.dataset.bookTitle) return article.dataset.bookTitle;
    const heading = article.querySelector('h3');
    return heading ? heading.textContent.trim() : '';
  }

  const LOCAL_CLAIM_KEY = 'pawread:welcome:claim';

  function readLocalClaimState() {
    try {
      const raw = localStorage.getItem(LOCAL_CLAIM_KEY);
      if (!raw) return null;
      const value = JSON.parse(raw);
      return value && typeof value === 'object' ? value : null;
    } catch (e) {
      return null;
    }
  }

  function writeLocalClaimState(state) {
    try {
      localStorage.setItem(LOCAL_CLAIM_KEY, JSON.stringify(state));
    } catch (e) { /* localStorage 不可用时只保留服务端流程 */ }
  }

  function padNumber(value) {
    return String(value).padStart(2, '0');
  }

  function switchWelcomeState(state) {
    const before = document.getElementById('claimBeforeState');
    const after = document.getElementById('claimAfterState');
    const expired = document.getElementById('claimExpiredState');
    if (!before || !after || !expired) {
      experimentLog('welcome_state_switch_skipped', {
        state, hasBefore: !!before, hasAfter: !!after, hasExpired: !!expired
      });
      return false;
    }
    const previous = before.classList.contains('hidden')
      ? (after.classList.contains('hidden') ? (expired.classList.contains('hidden') ? 'none' : 'expired') : 'after')
      : 'before';
    experimentLog('welcome_state_switch_start', {
      requested: state,
      previous,
      beforeHidden: before.classList.contains('hidden'),
      afterHidden: after.classList.contains('hidden'),
      expiredHidden: expired.classList.contains('hidden')
    });
    if (previous === state) {
      experimentLog('welcome_state_unchanged', { state });
      if (typeof window.showState === 'function') window.showState(state);
      return true;
    }
    const isAfter = state === 'after';
    const isExpired = state === 'expired';
    before.classList.toggle('hidden', isAfter || isExpired);
    before.classList.toggle('flex', !isAfter && !isExpired);
    after.classList.toggle('hidden', !isAfter || isExpired);
    after.classList.toggle('flex', isAfter);
    expired.classList.toggle('hidden', !isExpired);
    expired.classList.toggle('flex', isExpired);
    if (isAfter || isExpired) {
      const target = isExpired ? expired : after;
      target.classList.remove('animate-claim-in');
      void target.offsetWidth;
      target.classList.add('animate-claim-in');
    }
    experimentLog('welcome_state_changed', { from: previous, to: state });
    if (typeof window.showState === 'function') {
      experimentLog('welcome_design_showstate_call', { state });
      window.showState(state);
    } else {
      experimentLog('welcome_design_showstate_missing', { state });
    }
    experimentLog('welcome_state_switch_done', {
      state,
      beforeHidden: before.classList.contains('hidden'),
      afterHidden: after.classList.contains('hidden'),
      expiredHidden: expired.classList.contains('hidden')
    });
    return true;
  }

  function experimentLog(event, fields) {
    const safeFields = fields || {};
    const text = Object.keys(safeFields)
      .map(key => `${key}=${typeof safeFields[key] === 'object'
        ? JSON.stringify(safeFields[key]) : safeFields[key]}`)
      .join(' ');
    if (typeof pawreadLog === 'function') pawreadLog(event, text ? { detail: text } : {});
    if (window.console && typeof console.log === 'function') {
      console.log(`[pawread][welcome] ${new Date().toISOString()} ${event}${text ? ' ' + text : ''}`);
    }
  }

  function trackEvent(eventName, extra) {
    if (window.PawreadExperiment && typeof window.PawreadExperiment.trackWithAssignment === 'function') {
      window.PawreadExperiment.trackWithAssignment(eventName, extra);
    }
  }

  function applyWelcomeState(serverState) {
    if (!serverState) return;
    const state = readLocalClaimState() || {};
    experimentLog('welcome_state_from_server', {
      claim_state: serverState.claim_state,
      expires_at: serverState.expires_at
    });
    if (serverState.claim_state === 'expired' || (state.claim_state === 'expired' && serverState.claim_state === 'unclaimed')) {
      state.claim_state = 'expired';
      state.usable_until = 0;
      writeLocalClaimState(state);
      experimentLog('welcome_state_expired_applied', {
        source: serverState.claim_state === 'expired' ? 'server' : 'local_countdown',
        server_claim_state: serverState.claim_state
      });
      switchWelcomeState('expired');
      return;
    }
    if (serverState.claim_state === 'claimed') {
      state.claim_state = 'claimed';
      if (serverState.expires_at) {
        const expiresMs = Number(serverState.expires_at) * 1000;
        state.usable_until = expiresMs;
        if (expiresMs <= Date.now()) {
          applyWelcomeState({ claim_state: 'expired' });
          return;
        }
      }
      if (serverState.token_amount) state.token_amount = serverState.token_amount;
      writeLocalClaimState(state);
      switchWelcomeState('after');
      const amount = document.getElementById('claimedTokenAmount');
      if (amount && state.token_amount) amount.textContent = Number(state.token_amount).toLocaleString();
    }
  }

  function restoreClaimState() {
    getJson('/api/welcome/state').then(applyWelcomeState).catch(() => {
      const state = readLocalClaimState();
      if (!state) return;
      if (state.usable_until && Number(state.usable_until) <= Date.now()) {
        state.claim_state = 'expired';
        writeLocalClaimState(state);
        switchWelcomeState('expired');
      } else if (state.claim_state === 'claimed') {
        switchWelcomeState('after');
        const amount = document.getElementById('claimedTokenAmount');
        if (amount && state.token_amount) amount.textContent = Number(state.token_amount).toLocaleString();
      }
    });
  }

  let variantBInterval = null;
  let variantBFastInterval = null;

  // 首次开始时才生成截止时间并持久化；之后刷新只恢复，不续期。
  // 已过期的截止时间同样原样返回：过期是持久状态，不能重开窗口。
  function ensureCountdownExpiresAt(variant) {
    const state = readLocalClaimState();
    if (state && state.countdown_expires_at
        && (state.countdown_variant || 'A') === variant) {
      return Number(state.countdown_expires_at);
    }
    // B 组是 20 分钟倒计时，A 组沿用页面默认的 1 小时。
    const durationSeconds = variant === 'B' ? 20 * 60 : 3600;
    const expiresAt = Date.now() + durationSeconds * 1000;
    writeLocalClaimState(Object.assign({}, state || {}, {
      claim_state: (state && state.claim_state) || 'unclaimed',
      countdown_variant: variant,
      countdown_expires_at: expiresAt
    }));
    return expiresAt;
  }

  function renderVariantBCountdown(container, expiresAt) {
    const minutes = container.querySelector('#cdMinutes');
    const seconds = container.querySelector('#cdSeconds');
    let fast = container.querySelector('#cdFast');
    if (!minutes || !seconds) return;
    if (!fast) {
      fast = document.createElement('span');
      fast.id = 'cdFast';
      fast.className = 'font-headline-xl text-[22px] font-bold text-obsidian tabular-nums';
      fast.textContent = '00';
      // 顺序必须是「分 : 秒 : 第三位」，插到第二个冒号后面，而不是紧贴秒数。
      const secondColon = container.querySelector('#cdSecondColon');
      if (secondColon) {
        secondColon.insertAdjacentElement('afterend', fast);
      } else {
        seconds.insertAdjacentElement('afterend', fast);
      }
    }
    let expiryNotified = false;
    function expireCountdown() {
      if (expiryNotified) return;
      expiryNotified = true;
      const current = readLocalClaimState() || {};
      current.claim_state = 'expired';
      current.usable_until = 0;
      current.countdown_expires_at = expiresAt;
      writeLocalClaimState(current);
      experimentLog('welcome_countdown_expired', {
        expiresAt,
        claim_state: current.claim_state
      });
      switchWelcomeState('expired');
    }
    function render() {
      const remainingMs = Math.max(0, expiresAt - Date.now());
      experimentLog('ab_countdown_render', {
        remaining_ms: remainingMs,
        expiresAt,
        expired: remainingMs <= 0
      });
      minutes.textContent = padNumber(Math.floor(remainingMs / 60000));
      seconds.textContent = padNumber(Math.floor(remainingMs % 60000 / 1000));
      if (remainingMs <= 0) expireCountdown();
    }
    if (variantBInterval) clearInterval(variantBInterval);
    if (variantBFastInterval) clearInterval(variantBFastInterval);
    render();
    variantBInterval = setInterval(render, 1000);
    // 第三位是装饰数字，每 100ms 更新、每次减 6，不参与真实倒计时。
    // 初始显示 00，第一次更新后从 99 开始滚动。
    let fastValue = 0;
    variantBFastInterval = setInterval(() => {
      fastValue -= 6;
      if (fastValue < 1) fastValue = 99;
      fast.textContent = padNumber(fastValue);
    }, 100);
  }

  function restoreCountdownVariantB() {
    const container = document.querySelector('#claimBeforeState');
    if (!container || !container.querySelector('#cdFast')) return;
    const expiresAt = ensureCountdownExpiresAt('B');
    experimentLog('ab_countdown_variant_b_restored', { expiresAt });
    renderVariantBCountdown(container, expiresAt);
  }

  function initCountdownVariantB() {
    const hours = document.getElementById('cdHours');
    const minutes = document.getElementById('cdMinutes');
    const seconds = document.getElementById('cdSeconds');
    if (hours && minutes && seconds) {
      if (window.PawreadDesignCountdown && typeof window.PawreadDesignCountdown.stop === 'function') {
        window.PawreadDesignCountdown.stop();
      }
      experimentLog('ab_countdown_variant_b_start', { reason: 'remove_hours_node' });
      const hourColon = document.getElementById('cdHourColon');
      hours.remove();
      if (hourColon) hourColon.remove();
      let secondColon = document.getElementById('cdSecondColon');
      if (!secondColon) {
        secondColon = document.createElement('span');
        secondColon.id = 'cdSecondColon';
        secondColon.className = 'text-[17px] font-semibold text-rose-accent';
        secondColon.textContent = ':';
        seconds.insertAdjacentElement('afterend', secondColon);
      }
      renderVariantBCountdown(seconds.closest('#claimBeforeState') || document, ensureCountdownExpiresAt('B'));
      return;
    }
    restoreCountdownVariantB();
  }

  function renderWelcomeTokenAmount(amount) {
    if (!amount) return;
    const formatted = Number(amount).toLocaleString();
    // 只替换明确的 token 金额节点；倒计时和其他装饰数字共用同一批字体 class，
    // 不能按 class 批量替换，否则会把 00:59:42 改坏。
    [
      '#claimBeforeState [data-welcome-token-amount]',
      '#claimExpiredState [data-welcome-token-amount]',
      '#claimedTokenAmount'
    ].forEach(selector => {
      document.querySelectorAll(selector).forEach(el => { el.textContent = formatted; });
    });
    document.querySelectorAll('[data-i18n="welcome.claimButton"]').forEach(el => {
      const text = translate('welcome.claimButton')
        .replace(/20[,\s]?000/g, formatted)
        .replace(/20\s?000/g, formatted);
      el.textContent = text;
    });
  }

  function hydrateWelcomeOffer() {
    getJson('/api/welcome/offer').then(data => {
      renderWelcomeTokenAmount(data.token_amount);
      if (window.PawreadExperiment && typeof window.PawreadExperiment.render === 'function') {
        window.PawreadExperiment.render();
      }
    }).catch(() => {});
    restoreClaimState();
  }

  function initCountdown() {
    // A 组保持当前内联倒计时；这里只负责恢复本地领取状态和埋点。
    hydrateWelcomeOffer();
  }

  function claimWelcomeTokens() {
    return postJson(API.claim, {});
  }

  function capturePendingAction(action) {
    return postJson(API.pendingAction, Object.assign({
      kind: 'book_generate',
      source: 'token_landing'
    }, action || {}));
  }

  function goToLibrary(action, targetBook) {
    console.log('[pawread][welcome] goToLibrary:start', {
      action,
      targetBook,
      href: window.location.href
    });
    return capturePendingAction(action).catch((error) => {
      console.warn('[pawread][welcome] goToLibrary:pendingActionFailed', error);
    }).then(() => {
      const params = new URLSearchParams();
      if (targetBook && targetBook.title) params.set('book_title', targetBook.title);
      const query = params.toString();
      const url = query ? '/library?' + query : '/library';
      console.log('[pawread][welcome] goToLibrary:navigate', url);
      window.location.href = url;
    });
  }

  function handleLoginRequired(action) {
    return capturePendingAction(action)
      .catch(() => {})
      .then(() => {
        const next = encodeURIComponent(window.location.pathname + window.location.search || '/library');
        window.location.href = '/login?next=' + next;
      });
  }

  function restorePendingAction(onAction) {
    return getJson(API.consumable).then(data => {
      if (data.action && typeof onAction === 'function') onAction(data.action);
      return data.action || null;
    }).catch(() => null);
  }

  function translate(key, vars) {
    return window.PawreadI18n && typeof window.PawreadI18n.t === 'function'
      ? window.PawreadI18n.t(key, vars)
      : key;
  }

  function renderHeaderQuota() {
    const card = document.getElementById('headerTokenCard');
    const target = document.getElementById('headerTokenBalance');
    if (!card || !target) return;
    getJson(API.quota).then(data => {
      const tokens = Math.max(0, Number(data.user_tokens || 0));
      const limit = Math.max(0, Number(data.user_limit_tokens || 0));
      if (tokens <= 0) {
        card.hidden = true;
        return;
      }
      card.hidden = false;
      target.textContent = tokens.toLocaleString();
      const progress = document.getElementById('headerTokenProgress');
      if (progress) {
        const percent = limit > 0 ? Math.max(0, Math.min(100, tokens / limit * 100)) : 100;
        progress.style.width = percent + '%';
      }
    }).catch(() => { card.hidden = true; });
  }

  function showOutOfTokenModal(source) {
    let overlay = document.getElementById('outOfTokenModalOverlay');
    if (overlay) {
      overlay.hidden = false;
      trackEvent('out_of_token_modal_view', { source: source || 'quota' });
      return;
    }
    return fetch(API.outOfTokenTemplate, { credentials: 'same-origin' })
      .then(response => response.text())
      .then(html => {
        overlay = document.createElement('div');
        overlay.id = 'outOfTokenModalOverlay';
        overlay.style.position = 'fixed';
        overlay.style.inset = '0';
        overlay.style.zIndex = '9999';
        overlay.style.display = 'flex';
        overlay.style.alignItems = 'center';
        overlay.style.justifyContent = 'center';
        overlay.style.background = 'rgba(22, 28, 39, 0.35)';
        overlay.innerHTML = html;
        document.body.appendChild(overlay);
        bindOutOfTokenModal(overlay, source);
        if (window.PawreadI18n && typeof window.PawreadI18n.applyDom === 'function') {
          window.PawreadI18n.applyDom(overlay);
        }
        renderOutOfTokenBalance(overlay);
      })
      .catch(() => {});
  }

  function renderOutOfTokenBalance(overlay) {
    const target = overlay.querySelector('#outOfTokenBalance');
    if (!target) return;
    getJson(API.quota).then(data => {
      const tokens = Math.max(0, Number(data.user_tokens || 0));
      const suffix = translate('welcome.tokensSuffix');
      target.textContent = tokens.toLocaleString() + suffix;
    }).catch(() => {});
  }

  async function copyTextToClipboard(text) {
    if (navigator.clipboard && window.isSecureContext) {
      try {
        await navigator.clipboard.writeText(text);
        return true;
      } catch (error) {
        if (window.console && typeof console.log === 'function') {
          console.log('[pawread][clipboard]', error);
        }
      }
    }
    const textArea = document.createElement('textarea');
    textArea.value = text;
    textArea.setAttribute('readonly', '');
    textArea.style.position = 'fixed';
    textArea.style.opacity = '0';
    document.body.appendChild(textArea);
    textArea.select();
    let copied = false;
    try {
      copied = document.execCommand('copy');
    } catch (error) {
      if (window.console && typeof console.log === 'function') {
        console.log('[pawread][clipboard_fallback]', error);
      }
    }
    document.body.removeChild(textArea);
    return copied;
  }

  function inviteUrl() {
    if (window.location && window.location.origin) {
      return window.location.origin + '/';
    }
    return window.location.href;
  }

  function bindOutOfTokenModal(overlay, source) {
    const close = overlay.querySelector('#closeModalBtn');
    if (close && !close.dataset.welcomeBound) {
      close.dataset.welcomeBound = '1';
      close.addEventListener('click', () => {
        overlay.remove();
        trackEvent('out_of_token_modal_close', { source: source || 'quota' });
      });
    }
    const rows = overlay.querySelectorAll('.provider-row');
    rows.forEach(row => {
      if (row.dataset.welcomeBound) return;
      row.dataset.welcomeBound = '1';
      row.addEventListener('click', () => {
        rows.forEach(candidate => {
          candidate.setAttribute('aria-checked', 'false');
          candidate.classList.remove('bg-[#fdf2f8]/80');
          candidate.classList.add('hover:bg-[#fdf2f8]/60');
          candidate.querySelector('.radio-outer').className =
            'radio-outer w-4 h-4 rounded-full bg-black/[0.07] group-hover:bg-black/[0.12] flex items-center justify-center shrink-0 transition-all';
          candidate.querySelector('.radio-inner').classList.add('hidden');
          candidate.querySelector('.radio-inner').classList.remove('bg-white');
          const label = candidate.querySelector('span:last-child');
          label.classList.remove('font-medium', 'text-obsidian');
          label.classList.add('font-normal', 'text-on-surface');
        });
        row.setAttribute('aria-checked', 'true');
        row.classList.add('bg-[#fdf2f8]/80');
        row.classList.remove('hover:bg-[#fdf2f8]/60');
        row.querySelector('.radio-outer').className =
          'radio-outer w-4 h-4 rounded-full bg-obsidian flex items-center justify-center shrink-0 transition-all';
        row.querySelector('.radio-inner').classList.remove('hidden');
        row.querySelector('.radio-inner').classList.add('bg-white');
        const label = row.querySelector('span:last-child');
        label.classList.add('font-medium', 'text-obsidian');
        label.classList.remove('font-normal', 'text-on-surface');
        trackEvent('provider_preference_click', {
          provider_name: row.getAttribute('data-provider')
        });
      });
    });
    const submitBtn = overlay.querySelector('#submitPrefBtn');
    const submitLabel = overlay.querySelector('#submitPrefLabel');
    if (submitBtn && submitLabel && !submitBtn.dataset.welcomeBound) {
      submitBtn.dataset.welcomeBound = '1';
      submitBtn.addEventListener('click', () => {
        const selected = overlay.querySelector('.provider-row[aria-checked="true"]');
        const provider = selected ? selected.getAttribute('data-provider') : 'Google Gemini';
        submitLabel.textContent = translate('outoftoken.preferenceSaved', { provider });
        trackEvent('provider_preference_submit', { provider_name: provider });
      });
    }
    const inviteBtn = overlay.querySelector('#inviteBtn');
    const inviteLabel = overlay.querySelector('#inviteLabel');
    const inviteIcon = overlay.querySelector('#inviteIcon');
    if (inviteBtn && inviteLabel && inviteIcon && !inviteBtn.dataset.welcomeBound) {
      inviteBtn.dataset.welcomeBound = '1';
      inviteBtn.addEventListener('click', async () => {
        const url = inviteUrl();
        const copied = await copyTextToClipboard(url);
        if (!copied) {
          trackEvent('invite_click', { copied: false, copy_method: 'clipboard_failed' });
          return;
        }
        inviteLabel.textContent = translate('outoftoken.inviteCopied');
        inviteIcon.textContent = 'check';
        setTimeout(() => {
          inviteLabel.textContent = translate('outoftoken.inviteButton');
          inviteIcon.textContent = 'person_add';
        }, 2200);
        trackEvent('invite_click', { copied: true, copy_method: 'clipboard' });
      });
    }
  }

  function bindTokenPage(assignment) {
    const claimBtn = document.getElementById('claimBtn');
    if (claimBtn && !claimBtn.dataset.welcomeBound) {
      claimBtn.dataset.welcomeBound = '1';
      trackEvent('welcome_page_view', {
        experiment: 'AB2', variant: assignment.cta
      });
      trackEvent('welcome_page_view', {
        experiment: 'AB1', variant: assignment.countdown
      });
      claimBtn.addEventListener('click', () => {
        trackEvent('claim_click', {
          experiment: 'AB1', variant: assignment.countdown
        });
        claimWelcomeTokens().then(data => {
          const current = readLocalClaimState() || {};
          const expiresAt = ensureCountdownExpiresAt(assignment.countdown);
          const usableDays = Number(data.usable_days || 7);
          writeLocalClaimState({
            claim_state: 'claimed',
            token_amount: data.token_amount || 20000,
            usable_until: Date.now() + usableDays * 24 * 60 * 60 * 1000,
            claimed_at: Date.now(),
            countdown_expires_at: expiresAt
          });
          renderWelcomeTokenAmount(data.token_amount);
          trackEvent('claim_success', {
            experiment: 'AB1', variant: assignment.countdown
          });
          switchWelcomeState('after');
        }).catch(() => {});
      });
    }
    const startBtn = document.getElementById('startCreatingNotesBtn');
    if (startBtn) {
      startBtn.addEventListener('click', () => {
        trackEvent('start_creating_notes_click', {
          experiment: 'AB2', variant: assignment.cta
        });
        if (assignment.cta === 'B') {
          goToLibrary({ kind: 'welcome_start_cta' });
          return;
        }
        const bookSection = document.getElementById('bookSelectionSection');
        if (bookSection) {
          bookSection.scrollIntoView({ behavior: 'smooth', block: 'start' });
        }
      });
    }
    const exploreBtn = document.getElementById('explorePublicBooksBtn');
    if (exploreBtn) {
      exploreBtn.addEventListener('click', () => {
        trackEvent('book_card_click', {
          experiment: 'AB2', variant: assignment.cta,
          book_title: 'Explore public books'
        });
        goToLibrary({ kind: 'explore_public_books' });
      });
    }
    const homeBtn = document.getElementById('goBackHomeBtn');
    if (homeBtn) {
      homeBtn.addEventListener('click', () => { window.location.href = '/'; });
    }
    const browseBtn = document.getElementById('browsePublicLibraryBtn');
    if (browseBtn) {
      browseBtn.addEventListener('click', () => { window.location.href = '/library'; });
    }
    const plansBtn = document.getElementById('getTokensViewPlansBtn');
    if (plansBtn) {
      plansBtn.addEventListener('click', () => { window.location.href = '/profile'; });
    }
    document.querySelectorAll('.book-item').forEach(item => {
      item.addEventListener('click', () => {
        const title = titleFromArticle(item);
        console.log('[pawread][welcome] bookItem:click', {
          title,
          datasetTitle: item.dataset.bookTitle || '',
          heading: item.querySelector('h3')?.textContent?.trim() || ''
        });
        trackEvent('book_card_click', {
          experiment: 'AB2', variant: assignment.cta,
          book_title: title
        });
        goToLibrary({
          kind: 'book_generate',
          book_title: title,
          source: 'token_landing_book_card'
        }, { title });
      });
    });
  }

  window.PawreadWelcome = {
    initCountdown,
    initCountdownVariantB,
    restoreCountdownVariantB,
    trackEvent,
    claimWelcomeTokens,
    capturePendingAction,
    handleLoginRequired,
    restorePendingAction,
    renderHeaderQuota,
    showOutOfTokenModal,
    restoreClaimState
  };

  if (document.getElementById('claimBtn')) {
    experimentLog('welcome_init_start', {
      path: window.location ? window.location.pathname : '',
      hasClaimBtn: true
    });
    initCountdown();
    const experiment = window.PawreadExperiment;
    if (experiment && typeof experiment.getAssignment === 'function') {
      trackEvent('welcome_page_view', { experiment: 'AB1', variant: 'AUTO' });
      experimentLog('ab_render_trigger_start', { source: 'claim_page' });
      experiment.getAssignment().then(assignment => {
        experimentLog('ab_render_trigger_assignment', { assignment });
        trackEvent('ab_render_start', { assignment });
        bindTokenPage(assignment);
        if (assignment.countdown === 'B') initCountdownVariantB();
        trackEvent('ab_render_done', { assignment });
      });
    } else {
      const fallback = { countdown: 'A', cta: 'A', login: 'A' };
      experimentLog('ab_render_trigger_fallback', { assignment: fallback });
      bindTokenPage(fallback);
    }
  }
  if (document.getElementById('headerTokenCard')) renderHeaderQuota();

  (function restoreAfterLogin() {
    const params = new URLSearchParams(window.location.search);
    if (!params.has('welcome_pending')) return;
    if (window.location.pathname !== '/library') return;
    if (window.PawreadWelcome && typeof window.PawreadWelcome.restorePendingAction === 'function') {
      window.PawreadWelcome.restorePendingAction(action => {
        if (!action || action.kind !== 'book_generate' || !action.book_id) return;
        const language = action.note_language || 'en';
        postJson(`/api/books/${action.book_id}/notes`, { language })
          .then(data => {
            const code = data && data.error_code;
            if (code) {
              const err = new Error(String(code));
              err.data = data;
              throw err;
            }
            if (window.PawreadExperiment) {
              window.PawreadExperiment.track('job_created', {
                experiment: 'AB3',
                variant: action.variant || 'B',
                book_id: action.book_id,
                book_title: action.book_title || '',
                language,
                source: 'login_callback'
              });
            }
          })
          .catch(() => {});
      });
    }
  })();
})();
