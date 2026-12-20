/* Pawread 本地状态测试工具。
 *
 * 只用于前端联调。所有操作只改变当前浏览器里的 Cookie、localStorage、
 * sessionStorage 和当前页面 DOM；不会修改数据库。设置 A/B 与领取状态时，
 * 会同步调用测试接口，让后端内存中的访客分组也跟着变化。
 */
(function () {
  'use strict';

  const WELCOME_STORAGE_KEY = 'pawread:welcome:claim';
  const AB_STORAGE_KEY = 'pawread:ab:assignment';
  const TEST_KEYS = [
    'pawread:welcome:claim',
    'pawread:ab:assignment',
    'pawread:design:test',
  ];

  function log(event, fields) {
    const detail = Object.keys(fields || {})
      .map(key => `${key}=${typeof fields[key] === 'object'
        ? JSON.stringify(fields[key]) : fields[key]}`)
      .join(' ');
    const message = `[pawread][test] ${new Date().toISOString()} ${event}${detail ? ' ' + detail : ''}`;
    if (window.console && typeof console.log === 'function') console.log(message);
    if (typeof pawreadLog === 'function') pawreadLog(event, { detail });
  }

  function readClaim() {
    try {
      const raw = localStorage.getItem(WELCOME_STORAGE_KEY);
      const value = raw ? JSON.parse(raw) : null;
      return value && typeof value === 'object' ? value : {};
    } catch (error) {
      return {};
    }
  }

  function writeClaim(state) {
    localStorage.setItem(WELCOME_STORAGE_KEY, JSON.stringify(state));
  }

  function postJson(url, body) {
    return fetch(url, {
      method: 'POST',
      credentials: 'same-origin',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(body || {}),
    }).then(response => response.json().then(data => {
      if (!response.ok || (data && (data.error_code || data.error))) {
        throw Object.assign(new Error((data && data.error_code) || 'HTTP ' + response.status), {
          status: response.status,
          data,
        });
      }
      return data;
    }));
  }

  function getCookie(name) {
    const parts = document.cookie ? document.cookie.split(';') : [];
    for (const part of parts) {
      const [key, ...rest] = part.trim().split('=');
      if (key === name) return decodeURIComponent(rest.join('='));
    }
    return '';
  }

  function report(name, value) {
    log(name, value || {});
    return value;
  }

  function setAssignment(variant) {
    const input = variant || {};
    const parsed = {
      countdown: String(input.countdown || 'A').toUpperCase(),
      cta: String(input.cta || 'A').toUpperCase(),
      login: String(input.login || 'A').toUpperCase(),
    };
    if (!window.PawreadExperiment) {
      return Promise.reject(new Error('PawreadExperiment is not loaded'));
    }
    log('ab_assignment_set_request', parsed);
    return window.PawreadExperiment.setAssignmentForTest(parsed).then(result => {
      log('ab_assignment_set_done', result);
      window.location.reload();
      return result;
    });
  }

  function resetAssignment() {
    log('ab_assignment_reset_request', {});
    const cleared = window.PawreadExperiment
      ? window.PawreadExperiment.resetAssignmentForTest()
      : Promise.resolve(null);
    return cleared.then(result => {
      log('ab_assignment_reset_done', result || {});
      window.location.reload();
      return result;
    });
  }

  function cycleAssignment() {
    const order = { A: 'B', B: 'A' };
    const current = readAssignment() || { countdown: 'A', cta: 'A', login: 'A' };
    const next = {
      countdown: order[current.countdown] || 'B',
      cta: order[current.cta] || 'B',
      login: order[current.login] || 'B',
    };
    return setAssignment(next);
  }

  function readAssignment() {
    try {
      const raw = sessionStorage.getItem(AB_STORAGE_KEY);
      return raw ? JSON.parse(raw) : null;
    } catch (error) {
      return null;
    }
  }

  function setClaimState(state, options) {
    const input = options || {};
    const normalized = String(state || 'unclaimed').toLowerCase();
    if (!['unclaimed', 'claimed', 'expired'].includes(normalized)) {
      return Promise.reject(new Error('state must be unclaimed, claimed or expired'));
    }
    const local = readClaim();
    local.claim_state = normalized;
    if (normalized === 'expired') {
      local.usable_until = 0;
    } else if (input.usable_days) {
      local.usable_until = Date.now() + Number(input.usable_days) * 86400000;
    } else if (!local.usable_until || normalized === 'unclaimed') {
      local.usable_until = Date.now() + 7 * 86400000;
    }
    if (input.token_amount) local.token_amount = Number(input.token_amount);
    if (input.countdown_expires_at) local.countdown_expires_at = Number(input.countdown_expires_at);
    writeClaim(local);
    log('claim_state_local_set', { state: normalized });

    const backend = {
      claim_state: normalized,
      token_amount: input.token_amount || local.token_amount,
      usable_days: input.usable_days || 7,
    };
    if (input.expires_at !== undefined) backend.expires_at = Number(input.expires_at);
    return postJson('/api/test/welcome-state', backend)
      .then(data => {
        log('claim_state_backend_set', data);
        if (window.PawreadWelcome && typeof window.PawreadWelcome.restoreClaimState === 'function') {
          window.PawreadWelcome.restoreClaimState();
        } else if (typeof window.showState === 'function') {
          window.showState(normalized === 'unclaimed' ? 'before' : normalized);
        }
        return data;
      });
  }

  function resetState() {
    localStorage.removeItem(WELCOME_STORAGE_KEY);
    log('claim_state_local_cleared', {});
    return setClaimState('unclaimed');
  }

  function setCountdownRemainingSeconds(seconds) {
    const remaining = Math.max(0, Number(seconds) || 0);
    const expiresAt = Date.now() + remaining * 1000;
    const local = readClaim();
    local.countdown_expires_at = expiresAt;
    writeClaim(local);
    log('countdown_set', { remaining_seconds: remaining, expires_at: expiresAt });
    if (window.PawreadDesignCountdown && typeof window.PawreadDesignCountdown.setRemainingSeconds === 'function') {
      window.PawreadDesignCountdown.setRemainingSeconds(remaining);
    }
    if (window.PawreadWelcome && typeof window.PawreadWelcome.initCountdownVariantB === 'function') {
      const countdown = document.getElementById('cdHours');
      if (countdown) {
        window.PawreadWelcome.initCountdownVariantB();
      } else if (window.PawreadWelcome.restoreCountdownVariantB) {
        window.PawreadWelcome.restoreCountdownVariantB();
      }
    }
    return Promise.resolve({ remaining_seconds: remaining, expires_at: expiresAt });
  }

  function clearStorage() {
    TEST_KEYS.forEach(key => {
      localStorage.removeItem(key);
      sessionStorage.removeItem(key);
    });
    const clearedCookies = [];
    ['pawread_welcome_grant', 'pawread_visitor_id', 'pawread_session', 'pawread_oauth_state', 'pawread_oauth_next']
      .forEach(name => {
        document.cookie = `${name}=; Max-Age=0; Path=/; SameSite=Lax`;
        if (!getCookie(name)) clearedCookies.push(name);
      });
    log('storage_cleared', {
      localStorage_keys: TEST_KEYS,
      sessionStorage_keys: TEST_KEYS,
      cookies: clearedCookies,
    });

    // 访客分组同时存在 sessionStorage、访客 Cookie 和 Redis。
    // 只清 sessionStorage 会在刷新后重新拿到旧的 A 分组；这里同步清掉
    // Redis 中当前访客记录，再让新请求重新随机分组。
    const visitorId = window.__pawreadVisitorIdBeforeClear || '';
    const resetBackend = visitorId
      ? fetch('/api/test/ab-assignment/reset', {
          method: 'POST',
          credentials: 'same-origin',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({ visitor_id: visitorId })
        }).then(response => response.json().catch(() => ({})).then(data => {
          if (!response.ok || !data.ok) {
            throw new Error((data && data.error_code) || 'HTTP ' + response.status);
          }
          log('ab_assignment_backend_reset', data);
          return data;
        })).catch(error => {
          log('ab_assignment_backend_reset_failed', { error: String(error) });
          return null;
        })
      : Promise.resolve(null);

    return resetBackend.then(() => {
      window.location.reload();
      return true;
    });
  }

  function state() {
    return {
      claim: readClaim(),
      assignment: readAssignment(),
      cookies: {
        pawread_welcome_grant: getCookie('pawread_welcome_grant'),
        pawread_visitor_id: getCookie('pawread_visitor_id'),
        pawread_session: getCookie('pawread_session') ? '<present>' : '',
      },
    };
  }

  window.PawreadTest = {
    setAssignment,
    resetAssignment,
    cycleAssignment,
    setClaimState,
    resetState,
    setCountdownRemainingSeconds,
    clearStorage,
    state,
  };

  window.__pawreadVisitorIdBeforeClear = getCookie('pawread_visitor_id');

  log('test_helper_ready', { keys: Object.keys(window.PawreadTest) });
})();
