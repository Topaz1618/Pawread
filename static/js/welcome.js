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
    if (!before || !after || !expired) return false;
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
    return true;
  }

  function trackEvent(eventName, extra) {
    if (window.PawreadExperiment && typeof window.PawreadExperiment.trackWithAssignment === 'function') {
      window.PawreadExperiment.trackWithAssignment(eventName, extra);
    }
  }

  function applyWelcomeState(serverState) {
    if (!serverState) return;
    const state = readLocalClaimState() || {};
    if (serverState.claim_state === 'expired') {
      state.claim_state = 'expired';
      state.usable_until = 0;
      writeLocalClaimState(state);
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

  function initCountdownVariantB() {
    const hours = document.getElementById('cdHours');
    const minutes = document.getElementById('cdMinutes');
    const seconds = document.getElementById('cdSeconds');
    if (!hours || !minutes || !seconds) return;
    const state = readLocalClaimState();
    if (!state || !state.countdown_expires_at) {
      const expiresAt = Date.now() + 20 * 60 * 1000;
      writeLocalClaimState(Object.assign({}, state || {}, {
        claim_state: (state && state.claim_state) || 'unclaimed',
        countdown_expires_at: expiresAt
      }));
      state = readLocalClaimState();
    }
    const hourColon = document.getElementById('cdHourColon');
    hours.remove();
    if (hourColon) hourColon.remove();
    const colon = document.createElement('span');
    colon.className = 'text-[17px] font-semibold text-rose-accent';
    colon.textContent = ':';
    seconds.insertAdjacentElement('afterend', colon);
    const fast = document.createElement('span');
    fast.id = 'cdFast';
    fast.className = 'font-headline-xl text-[22px] font-bold text-obsidian tabular-nums';
    fast.textContent = '99';
    colon.insertAdjacentElement('afterend', fast);
    const expiresAt = Number(state.countdown_expires_at);
    function render() {
      const remainingMs = Math.max(0, expiresAt - Date.now());
      minutes.textContent = padNumber(Math.floor(remainingMs / 60000));
      seconds.textContent = padNumber(Math.floor(remainingMs % 60000 / 1000));
    }
    render();
    setInterval(render, 1000);
    // 第三位是装饰数字，每 100ms 更新、每次减 6，不参与真实倒计时。
    let fastValue = 100;
    setInterval(() => {
      fastValue -= 6;
      if (fastValue < 1) fastValue = 99;
      fast.textContent = padNumber(fastValue);
    }, 100);
  }

  function initCountdown() {
    // A 组保持当前内联倒计时；这里只负责恢复本地领取状态和埋点。
    restoreClaimState();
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

  function translate(key) {
    return window.PawreadI18n && typeof window.PawreadI18n.t === 'function'
      ? window.PawreadI18n.t(key)
      : key;
  }

  function renderHeaderQuota() {
    const target = document.getElementById('headerTokenBalance');
    if (!target) return;
    getJson(API.quota).then(data => {
      target.textContent = Number(data.user_tokens || 0).toLocaleString() + translate('welcome.tokensSuffix');
    }).catch(() => { target.textContent = ''; });
  }

  function showOutOfTokenModal(source) {
    let overlay = document.getElementById('outOfTokenModalOverlay');
    if (overlay) {
      overlay.hidden = false;
      trackEvent('out_of_token_modal_view', { source: source || 'quota' });
      return;
    }
    trackEvent('quota_exhausted', { source: source || 'quota' });
    trackEvent('out_of_token_modal_view', { source: source || 'quota' });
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
        const close = document.createElement('button');
        close.type = 'button';
        close.textContent = translate('welcome.close');
        close.setAttribute('aria-label', translate('welcome.close'));
        close.style.position = 'absolute';
        close.style.top = '16px';
        close.style.right = '16px';
        close.addEventListener('click', () => {
          overlay.hidden = true;
          trackEvent('out_of_token_modal_close', { source: source || 'quota' });
        });
        overlay.appendChild(close);
        document.body.appendChild(overlay);
        if (window.PawreadI18n && typeof window.PawreadI18n.applyDom === 'function') {
          window.PawreadI18n.applyDom(overlay);
        }
      })
      .catch(() => {});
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
          const expiresAt = current.countdown_expires_at || (Date.now() + 20 * 60 * 1000);
          writeLocalClaimState({
            claim_state: 'claimed',
            token_amount: data.token_amount || 20000,
            usable_until: Date.now() + 7 * 24 * 60 * 60 * 1000,
            claimed_at: Date.now(),
            countdown_expires_at: expiresAt
          });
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
    trackEvent,
    claimWelcomeTokens,
    capturePendingAction,
    handleLoginRequired,
    restorePendingAction,
    renderHeaderQuota,
    showOutOfTokenModal
  };

  if (document.getElementById('claimBtn')) {
    initCountdown();
    const experiment = window.PawreadExperiment;
    if (experiment && typeof experiment.getAssignment === 'function') {
      experiment.getAssignment().then(assignment => {
        bindTokenPage(assignment);
        if (assignment.countdown === 'B') initCountdownVariantB();
      });
    } else {
      const fallback = { countdown: 'A', cta: 'A', login: 'A' };
      bindTokenPage(fallback);
    }
  }
  if (document.getElementById('headerTokenBalance')) renderHeaderQuota();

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
