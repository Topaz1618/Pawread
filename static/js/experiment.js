/* Pawread Welcome 实验分组与埋点。
 *
 * 职责很窄：
 * 1. 获取并缓存 visitor 的 A/B 分组。
 * 2. 提供 track(eventName, extra) 把事件写到后端 Redis Stream。
 * 3. 不参与页面业务逻辑，不改动任何 DOM。
 */
(function () {
  'use strict';

  const ASSIGNMENT_STORAGE_KEY = 'pawread:ab:assignment';
  const ASSIGN_URL = '/api/welcome/ab/assign';
  const EVENT_URL = '/api/welcome/ab/event';
  const PAGE_LOADED_AT = Date.now();

  let assignmentPromise = null;

  function experimentLog(event, fields) {
    const safeFields = fields || {};
    const text = Object.keys(safeFields)
      .map(key => `${key}=${typeof safeFields[key] === 'object'
        ? JSON.stringify(safeFields[key]) : safeFields[key]}`)
      .join(' ');
    if (typeof pawreadLog === 'function') pawreadLog(event, text ? { detail: text } : {});
    if (window.console && typeof console.log === 'function') {
      console.log(`[pawread][ab] ${new Date().toISOString()} ${event}${text ? ' ' + text : ''}`);
    }
  }

  function defaultAssignment() {
    return { countdown: 'A', cta: 'A', login: 'A' };
  }

  function readCachedAssignment() {
    try {
      const raw = sessionStorage.getItem(ASSIGNMENT_STORAGE_KEY);
      if (!raw) return null;
      const value = JSON.parse(raw);
      if (!value || !value.countdown || !value.cta || !value.login) return null;
      return value;
    } catch (e) {
      return null;
    }
  }

  async function getAssignment() {
    const cached = readCachedAssignment();
    if (cached) {
      experimentLog('ab_assignment_from_cache', cached);
      return cached;
    }
    if (assignmentPromise) return assignmentPromise;
    experimentLog('ab_assignment_request_start', { url: ASSIGN_URL });
    assignmentPromise = fetch(ASSIGN_URL, {
      method: 'POST',
      credentials: 'same-origin',
      headers: { 'Content-Type': 'application/json' },
      body: '{}'
    })
      .then(response => response.json())
      .then(data => {
        const value = data && data.assignment
          ? data.assignment
          : defaultAssignment();
        try {
          sessionStorage.setItem(ASSIGNMENT_STORAGE_KEY, JSON.stringify(value));
        } catch (e) { /* 存储不可用时仍使用本次返回的分组 */ }
        experimentLog('ab_assignment_request_done', {
          visitor_id: data && data.visitor_id,
          assignment: value
        });
        return value;
      })
      .catch(error => {
        const fallback = defaultAssignment();
        experimentLog('ab_assignment_request_failed', {
          error: String(error), fallback
        });
        return fallback;
      });
    return assignmentPromise;
  }

  function eventId() {
    if (window.crypto && typeof window.crypto.randomUUID === 'function') {
      return crypto.randomUUID();
    }
    return 'ab-' + Date.now() + '-' + Math.random().toString(16).slice(2);
  }

  function buildPayload(eventName, extra) {
    return {
      event_id: eventId(),
      event_name: eventName,
      page_path: location.pathname,
      client_time: new Date().toISOString(),
      elapsed_ms: Date.now() - PAGE_LOADED_AT,
      extra: extra || {}
    };
  }

  function sendWithFetch(payload) {
    fetch(EVENT_URL, {
      method: 'POST',
      credentials: 'same-origin',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(payload),
      keepalive: true
    }).catch(() => {});
  }

  function track(eventName, extra) {
    const payload = buildPayload(eventName, extra);
    const body = JSON.stringify(payload);
    if (navigator.sendBeacon) {
      try {
        const blob = new Blob([body], { type: 'application/json' });
        if (navigator.sendBeacon(EVENT_URL, blob)) return;
      } catch (e) { /* 退化到 fetch */ }
    }
    sendWithFetch(payload);
  }

  function trackWithAssignment(eventName, extra) {
    getAssignment().then(assignment => {
      const fields = Object.assign({}, extra || {});
      if (fields.variant === 'AUTO' && fields.experiment) {
        const field = { AB1: 'countdown', AB2: 'cta', AB3: 'login' }[fields.experiment];
        fields.variant = field ? assignment[field] || 'A' : 'A';
      }
      track(eventName, fields);
      return assignment;
    }).catch(() => track(eventName, extra));
  }

  function setCachedAssignment(assignment) {
    try {
      sessionStorage.setItem(ASSIGNMENT_STORAGE_KEY, JSON.stringify(assignment));
    } catch (e) { /* 存储不可用时仍使用内存分组 */ }
  }

  function setAssignmentForTest(assignment) {
    const parsed = parseAssignmentForTest(assignment);
    if (!parsed) return Promise.reject(new Error('assignment must contain countdown, cta and login with A or B'));
    setCachedAssignment(parsed);
    assignmentPromise = Promise.resolve(parsed);
    experimentLog('ab_test_assignment_set', parsed);
    return fetch('/api/test/ab-assignment', {
      method: 'POST',
      credentials: 'same-origin',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ assignment: parsed })
    }).then(response => response.json()).then(data => {
      if (!data || !data.ok) throw new Error((data && data.error_code) || 'assignment API failed');
      experimentLog('ab_test_assignment_synced', data);
      return parsed;
    }).catch(error => {
      experimentLog('ab_test_assignment_sync_failed', { error: String(error) });
      return parsed;
    });
  }

  function resetAssignmentForTest() {
    try {
      sessionStorage.removeItem(ASSIGNMENT_STORAGE_KEY);
    } catch (e) { /* ignore */ }
    assignmentPromise = null;
    experimentLog('ab_test_assignment_reset', {});
    return getAssignment();
  }

  function parseAssignmentForTest(value) {
    if (!value || typeof value !== 'object') return null;
    const parsed = {};
    for (const field of ['countdown', 'cta', 'login']) {
      const variant = String(value[field] || '').toUpperCase();
      if (variant !== 'A' && variant !== 'B') return null;
      parsed[field] = variant;
    }
    return parsed;
  }

  window.PawreadExperiment = {
    getAssignment,
    defaultAssignment,
    track,
    trackWithAssignment,
    setAssignmentForTest,
    resetAssignmentForTest
  };
})();
