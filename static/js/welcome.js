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

  function initCountdown() {
    const hours = document.getElementById('cdHours');
    const minutes = document.getElementById('cdMinutes');
    const seconds = document.getElementById('cdSeconds');
    if (!hours || !minutes || !seconds) return;
    getJson(API.offer).then(data => {
      let remaining = Number(data.countdown_seconds || 0);
      function render() {
        const h = Math.floor(remaining / 3600);
        const m = Math.floor((remaining % 3600) / 60);
        const s = remaining % 60;
        hours.textContent = String(h).padStart(2, '0');
        minutes.textContent = String(m).padStart(2, '0');
        seconds.textContent = String(s).padStart(2, '0');
      }
      render();
      setInterval(() => {
        if (remaining > 0) { remaining -= 1; render(); }
      }, 1000);
    }).catch(() => {});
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

  function showOutOfTokenModal() {
    let overlay = document.getElementById('outOfTokenModalOverlay');
    if (overlay) { overlay.hidden = false; return; }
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
        close.addEventListener('click', () => { overlay.hidden = true; });
        overlay.appendChild(close);
        document.body.appendChild(overlay);
        if (window.PawreadI18n && typeof window.PawreadI18n.applyDom === 'function') {
          window.PawreadI18n.applyDom(overlay);
        }
      })
      .catch(() => {});
  }

  function bindTokenPage() {
    const claimBtn = document.getElementById('claimBtn');
    if (claimBtn && !claimBtn.dataset.welcomeBound) {
      claimBtn.dataset.welcomeBound = '1';
      claimBtn.addEventListener('click', () => {
        claimWelcomeTokens().catch(() => {});
      });
      getJson('/api/welcome/state').then(data => {
        if (data.claim_state === 'claimed' && typeof window.showState === 'function') {
          window.showState('after');
        }
      }).catch(() => {});
    }
    const startBtn = document.getElementById('startCreatingNotesBtn');
    if (startBtn) {
      startBtn.addEventListener('click', () => goToLibrary({
        kind: 'book_generate', book_title: 'Public library selection'
      }));
    }
    const exploreBtn = document.getElementById('explorePublicBooksBtn');
    if (exploreBtn) {
      exploreBtn.addEventListener('click', () => goToLibrary({
        kind: 'explore_public_books'
      }));
    }
    const uploadBtn = document.getElementById('uploadOwnBookBtn');
    if (uploadBtn) {
      uploadBtn.addEventListener('click', () => goToLibrary({
        kind: 'upload_book'
      }));
    }
    document.querySelectorAll('.book-item').forEach(item => {
      item.addEventListener('click', () => {
        const title = titleFromArticle(item);
        console.log('[pawread][welcome] bookItem:click', {
          title,
          datasetTitle: item.dataset.bookTitle || '',
          heading: item.querySelector('h3')?.textContent?.trim() || ''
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
    claimWelcomeTokens,
    capturePendingAction,
    handleLoginRequired,
    restorePendingAction,
    renderHeaderQuota,
    showOutOfTokenModal
  };

  if (document.getElementById('claimBtn')) {
    initCountdown();
    bindTokenPage();
  }
  if (document.getElementById('headerTokenBalance')) renderHeaderQuota();
})();
