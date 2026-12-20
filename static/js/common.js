/* Pawread 前端公共部分
 *
 * 原生 ES6+，无框架、无构建步骤。
 */

/* ---------------------------------------------------------------- 日志 */

/** 页面加载时刻。用来算「距页面加载多久」。
 *
 * 有了它，前端日志也有 `elapsed_ms`，与后端日志的 `elapsed_ms`
 * 语义一致 —— 后端记「这个任务跑了多久」，前端记「这个页面开了多久」。
 */
const PAGE_LOADED_AT = Date.now();

/**
 * 写一条前端日志。
 *
 * **格式与后端一致** —— `[pawread] <ISO 时间戳> <事件名> key=value ...`。
 * 两边格式一样，才能用同一条 grep 命令过滤。
 *
 * **为什么要带时间戳与耗时** —— 前端的三个问题（滚动位置不对、
 * 进度被覆盖、请求慢）全靠时间顺序和间隔才能定位。没有时间戳，
 * 「保存的进度从 5% 变成 0%」这类问题只能靠猜。
 *
 * @param {string} event 事件名
 * @param {object} [fields] 补充字段
 * @returns {void}
 */
function pawreadLog(event, fields = {}) {
  const parts = [`[pawread] ${new Date().toISOString()} ${event}`];
  const elapsed = Date.now() - PAGE_LOADED_AT;
  parts.push(`elapsed_ms=${elapsed}`);
  for (const key of Object.keys(fields)) {
    parts.push(`${key}=${fields[key]}`);
  }
  console.log(parts.join(' '));
}

/* ---------------------------------------------------------------- 工具 */

/** 发 JSON 请求。
 *
 * @param {string} url 地址
 * @param {object} [opts] 选项，body 会自动 JSON 化
 * @param {any} [opts.body] 请求体
 * @param {boolean} [opts.raw] 为 true 时 body 原样发送（用于二进制分片）
 * @param {string} [opts.contentType] raw 模式下的 Content-Type
 * @returns {Promise<any>} 解析后的响应体
 */
async function api(url, opts = {}) {
  const init = { method: opts.method || 'GET', headers: {} };
  if (opts.body !== undefined) {
    if (opts.raw) {
      // 二进制分片 —— 原样发送，不做 JSON 化。
      init.body = opts.body;
      init.headers['Content-Type'] = opts.contentType || 'application/octet-stream';
    } else {
      init.headers['Content-Type'] = 'application/json';
      init.body = JSON.stringify(opts.body);
    }
  }
  // ★ 记请求耗时 —— 「页面卡住」的判断全靠它。
  // ★ 后端在事件循环被占死时，页面表现为「请求一直不回来」，
  // ★ 前端有这条日志就能证明是后端没响应，不是前端逻辑死循环。
  const started = Date.now();
  const method = init.method;
  let res;
  try {
    res = await fetch(url, init);
  } catch (e) {
    pawreadLog('api_error', { method, url, ms: Date.now() - started,
      error: String(e && e.message || e) });
    throw e;
  }
  const ms = Date.now() - started;
  let data = null;
  try { data = await res.json(); } catch (e) { /* 非 JSON 响应 */ }
  if (!res.ok) {
    // 失败原因用后端的 `error` 字段 —— 它是给用户看的文案，
    // 已经按请求的语言给过了。这里只在前端兜底，
    // 用 HTTP 状态码，不写死某一种语言。
    const msg = window.PawreadI18n ? window.PawreadI18n.errorText(data, res.status) : ((data && data.error) || `HTTP ${res.status}`);
    pawreadLog('api_failed', { method, url, ms, status: res.status,
      error: msg });
    const err = new Error(msg);
    err.errorCode = (data && data.error_code) || '';
    err.errorParams = (data && data.error_params) || {};
    err.status = res.status;
    if (err.errorCode === '7002' && window.PawreadWelcome && typeof window.PawreadWelcome.showOutOfTokenModal === 'function') {
      window.PawreadWelcome.showOutOfTokenModal();
    }
    throw err;
  }
  pawreadLog('api_done', { method, url, ms, status: res.status });
  return data;
}

/** HTML 转义。
 *
 * @param {string} s 原始字符串
 * @returns {string} 转义后的字符串
 */
function esc(s) {
  return String(s == null ? '' : s).replace(/[&<>"']/g, c => ({
    '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;',
  }[c]));
}

/**
 * 把书名整理成给人看的样子。
 *
 * **书名是名字，不是唯一标识** —— 数据库里的 `title` 来自上传文件名，
 * 空格被替换成了下划线（`Never_Split_the_Difference`）。标识一律用
 * `book.id`，所以显示时把下划线换回空格即可，不必改库里的值：
 * 判重、slug、任务锁仍然依赖原始标题。
 *
 * 中文书的标题没有下划线，处理后原样返回；连续下划线合并成一个空格，
 * 首尾空白去掉。
 *
 * @param {string} title 原始书名。
 * @returns {string} 显示用书名。
 */
function displayTitle(title) {
  return String(title == null ? '' : title)
    .replace(/_+/g, ' ')
    .replace(/\s+/g, ' ')
    .trim();
}

/**
 * 弹一条普通提示并安排自动消失。
 *
 * - 右侧有关闭按钮，点击立即移除；
 * - 鼠标悬停时暂停计时，移开后继续；
 * - 同一时刻最多显示 {@link MAX_VISIBLE_TOASTS} 条，超出时先移除最早的。
 *
 * @param {HTMLElement} host 提示容器（`#toastHost`）。
 * @param {HTMLElement} el 提示元素，样式已由 `toast()` 设好。
 * @param {string} msg 文字。
 */
function showTransientToast(host, el, msg) {
  const visible = Array.from(host.children);
  while (visible.length >= MAX_VISIBLE_TOASTS) {
    visible.shift().remove();
  }

  const messageEl = document.createElement('span');
  messageEl.className = 'block min-w-0 break-words';
  // 文案可能带受控 HTML 链接（例如生成中的 View progress）。
  // 这里只允许 <a>，避免把任意 i18n 文案当成 HTML 注入。
  if (/<a\b/i.test(msg)) {
    const template = document.createElement('template');
    template.innerHTML = msg;
    Array.from(template.content.querySelectorAll('a')).forEach(link => {
      link.setAttribute('target', '_blank');
      link.setAttribute('rel', 'noopener noreferrer');
    });
    messageEl.appendChild(template.content);
  } else {
    messageEl.textContent = msg;
  }

  const closeBtn = document.createElement('button');
  closeBtn.type = 'button';
  closeBtn.className = 'absolute top-1 right-1 w-5 h-5 rounded flex items-center justify-center opacity-60 hover:opacity-100 transition-opacity cursor-pointer';
  closeBtn.setAttribute('aria-label',
    window.PawreadI18n ? window.PawreadI18n.t('common.close') : 'Close');
  closeBtn.innerHTML = '<span class="material-symbols-outlined text-[15px]">close</span>';

  el.appendChild(messageEl);
  el.appendChild(closeBtn);
  host.appendChild(el);

  // **悬停暂停** —— 剩余时间随暂停与恢复累积，
  // 不用「清掉定时器再重开一整个时长」，否则悬停一会儿就多等一轮。
  let remainingMs = TOAST_DURATION_MS;
  let startedAt = Date.now();
  let timer = setTimeout(dismiss, remainingMs);

  function dismiss() {
    clearTimeout(timer);
    el.removeEventListener('mouseenter', pause);
    el.removeEventListener('mouseleave', resume);
    el.remove();
  }

  function pause() {
    clearTimeout(timer);
    remainingMs -= Date.now() - startedAt;
  }

  function resume() {
    if (remainingMs <= 0) {
      dismiss();
      return;
    }
    startedAt = Date.now();
    timer = setTimeout(dismiss, remainingMs);
  }

  closeBtn.addEventListener('click', dismiss);
  el.addEventListener('mouseenter', pause);
  el.addEventListener('mouseleave', resume);
}

/** 普通提示的显示时长（毫秒）。 */
const TOAST_DURATION_MS = 4000;

/** 同一时刻最多并排显示的提示条数。 */
const MAX_VISIBLE_TOASTS = 3;

/** 弹一条提示。
 *
 * @param {string} msg 文字
 * @param {boolean} [isErr] 是否错误样式
 * @param {object} [options] 附加选项
 * @param {string} [options.confirmText] 确认按钮文字。给了就显示确认按钮。
 * @param {string} [options.cancelText] 取消按钮文字。默认取 i18n 表的 `common.cancel`。
 * @returns {Promise<boolean>|undefined} 带确认按钮时返回 Promise ——
 *   用户点确认 resolve true，点取消或超时 resolve false。
 */
function toast(msg, isErr, options) {
  const host = document.getElementById('toastHost');
  if (!host) return undefined;
  const el = document.createElement('div');
  // 成功和错误都用同一套粉底样式，不用黑底。
  el.className = 'relative rounded py-2 pl-3.5 pr-8 bg-red-50 text-red-700 border border-red-200/70 shadow-lg';

  // 没有确认按钮 —— 就是一条普通提示：文字 + 错号关闭按钮，4 秒自动消失。
  if (!options || !options.confirmText) {
    el.setAttribute('role', isErr ? 'alert' : 'status');
    showTransientToast(host, el, msg);
    return undefined;
  }

  // 带确认按钮 —— 居中弹窗，样式与书库页删除确认弹窗一致。
  return new Promise((resolve) => {
    const overlay = document.createElement('div');
    overlay.className = 'fixed inset-0 z-[90] bg-black/30 backdrop-blur-sm flex items-center justify-center p-4';

    const card = document.createElement('div');
    card.className = 'w-full max-w-sm rounded-2xl bg-white/95 backdrop-blur-xl shadow-[0_24px_60px_rgba(22,28,39,0.18)] border border-black/[0.06] p-5 flex flex-col gap-3';

    const titleEl = document.createElement('h3');
    titleEl.className = 'text-[16px] font-medium text-on-surface';
    titleEl.textContent = options.titleText || msg;

    const messageEl = document.createElement('p');
    messageEl.className = 'text-[13px] leading-relaxed text-on-surface-variant';
    messageEl.textContent = options.titleText ? msg : '';

    const actions = document.createElement('div');
    actions.className = 'flex items-center justify-end gap-2 pt-2';

    const cancelBtn = document.createElement('button');
    cancelBtn.type = 'button';
    cancelBtn.className = 'h-9 px-4 rounded-full bg-black/[0.04] hover:bg-black/[0.07] text-[13px] text-on-surface transition-colors';
    // 默认文案取自 i18n 表 —— 不写死中文。
    cancelBtn.textContent = options.cancelText
      || (window.PawreadI18n ? window.PawreadI18n.t('common.cancel') : 'Cancel');

    const confirmBtn = document.createElement('button');
    confirmBtn.type = 'button';
    confirmBtn.className = 'h-9 px-5 rounded-full bg-obsidian hover:bg-obsidian/85 text-[13px] font-medium text-white transition-colors cursor-pointer';
    confirmBtn.textContent = options.confirmText;

    let settled = false;
    function settle(result) {
      if (settled) return;
      settled = true;
      document.removeEventListener('keydown', onKey);
      overlay.remove();
      resolve(result);
    }

    function onKey(e) {
      if (e.key === 'Escape') settle(false);
    }

    cancelBtn.addEventListener('click', () => settle(false));
    confirmBtn.addEventListener('click', () => settle(true));
    overlay.addEventListener('click', (e) => {
      if (e.target === overlay) settle(false);
    });
    document.addEventListener('keydown', onKey);

    if (!options.titleText) {
      // 未传标题时，整条消息作标题，并隐藏空的消息段。
      messageEl.classList.add('hidden');
    }
    actions.appendChild(cancelBtn);
    actions.appendChild(confirmBtn);
    card.appendChild(titleEl);
    card.appendChild(messageEl);
    card.appendChild(actions);
    overlay.appendChild(card);
    document.body.appendChild(overlay);
    confirmBtn.focus();
  });
}

/**
 * 弹一条需要确认的提示。
 *
 * **删除这类不可撤销的操作用它** —— 浏览器原生的
 * `window.confirm` 会打断整个页面的视觉，也不符合页面风格。
 *
 * @param {string} msg 消息段文字；传了 titleText 时作正文，否则作标题。
 * @param {string} confirmText 确认按钮文字
 * @param {string} [cancelText] 取消按钮文字
 * @param {string} [titleText] 标题段文字。给了就与 msg 分成标题加正文两段。
 * @returns {Promise<boolean>} 用户确认返回 true
 */
function toastConfirm(msg, confirmText, cancelText, titleText) {
  return toast(msg, false, {
    confirmText: confirmText,
    cancelText: cancelText,
    titleText: titleText,
  });
}

/* ---------------------------------------------------------------- 队列订阅 */

/**
 * 订阅任务进度。
 *
 * WebSocket 断了会自动重连，重连后先拉一次快照对齐。
 *
 * @param {function} onSnapshot 全量快照回调
 * @param {function} onJob 单个任务回调
 * @param {function} [onTranscript] 字幕增量回调（视频页用）
 */
function subscribeJobs(onSnapshot, onJob, onTranscript, onNoteDelta) {
  // 未登录不订阅：任务是私有数据，前端也不渲染任务区。
  // 登录态信号：顶栏头像按钮只有登录后才渲染（base/home/profile/reader）。
  let loggedIn;
  if (typeof window.PAWREAD_CURRENT_USER_ID !== 'undefined') {
    loggedIn = Boolean(window.PAWREAD_CURRENT_USER_ID);
  } else if (document.querySelector('[data-current-user-id]')) {
    loggedIn = Boolean(document.querySelector('[data-current-user-id]').dataset.currentUserId);
  } else if (window.PAWREAD_VIDEO && typeof window.PAWREAD_VIDEO === 'object' && 'user' in window.PAWREAD_VIDEO) {
    loggedIn = Boolean(window.PAWREAD_VIDEO.user);
  } else {
    const btn = document.getElementById('userMenuButton');
    loggedIn = Boolean(btn && btn.offsetParent !== null);
  }
  if (!loggedIn) {
    pawreadLog('ws_skip_anonymous', {});
    return;
  }
  let ws = null;
  let retry = 1000;

  function connect() {
    const proto = location.protocol === 'https:' ? 'wss' : 'ws';
    ws = new WebSocket(`${proto}://${location.host}/ws/jobs`);

    ws.onopen = () => {
      retry = 1000;
      pawreadLog('ws_open', {});
    };

    ws.onmessage = (ev) => {
      let msg;
      try { msg = JSON.parse(ev.data); } catch (e) { return; }
      if (msg.type === 'snapshot') {
        pawreadLog('ws_snapshot', { jobs: (msg.jobs || []).length });
        onSnapshot(msg.jobs || []);
      } else if (msg.type === 'job') {
        const job = msg.job || {};
        // ★ 只记状态变化 —— 每个块的进度推送都记的话，
        // ★ 一本书十几分钟能刷几百条，日志会被冲掉。
        pawreadLog('ws_job', {
          task: job.task_id, state: job.state,
          progress: job.progress, stage2: job.stage2_progress,
        });
        onJob(job);
      } else if (msg.type === 'transcript') {
        // 视频字幕的增量推送：与任务进度复用同一条连接，
        // 只是消息内容不同。没有订阅者的页面忽略它。
        if (typeof onTranscript === 'function') onTranscript(msg);
      } else if (msg.type === 'note_delta') {
        // 笔记的流式增量：按块序号归位，由页面自己决定怎么渲染。
        if (typeof onNoteDelta === 'function') onNoteDelta(msg);
      }
    };

    ws.onclose = () => {
      // ★ 断线要记 —— 断了之后前端不再收到任何状态更新，
      // ★ 卡片上的进度会一直停在最后一次收到的值。
      pawreadLog('ws_close', { retry_ms: retry });
      setTimeout(connect, retry);
      retry = Math.min(retry * 2, 15000);
    };

    ws.onerror = () => { try { ws.close(); } catch (e) { /* 已关闭 */ } };
  }

  connect();
}

/* ---------------------------------------------------------------- 账号下拉 */

/**
 * 绑定顶栏账号头像下拉菜单。
 *
 * 未登录时页面上没有这个按钮，函数直接返回。
 */
function bindUserMenu() {
  const btn = document.getElementById('userMenuButton');
  const menu = document.getElementById('userMenu');
  if (!btn || !menu) return;
  const wrap = document.getElementById('userMenuWrap') || btn.parentElement;
  const debug = !!(window.location && /[?&]debug=menu/.test(window.location.search));

  function logMenu(event, fields) {
    if (debug) pawreadLog(event, fields || {});
  }

  function open() {
    menu.classList.remove('hidden');
    menu.classList.add('user-menu-open');
    menu.style.removeProperty('display');
    btn.setAttribute('aria-expanded', 'true');
    logMenu('user_menu_open', { source: 'button' });
  }
  function close(source) {
    menu.classList.add('hidden');
    menu.classList.remove('user-menu-open');
    menu.style.display = 'none';
    btn.setAttribute('aria-expanded', 'false');
    logMenu('user_menu_close', { source: source || 'init' });
  }
  function toggle() {
    const isOpen = !menu.classList.contains('hidden') && menu.style.display !== 'none';
    logMenu('user_menu_toggle', { before: isOpen ? 'open' : 'closed' });
    if (isOpen) close('button'); else open();
  }
  close('init');

  btn.addEventListener('click', (e) => {
    e.stopPropagation();
    toggle();
  });
  document.addEventListener('click', (e) => {
    if (!btn.contains(e.target) && !menu.contains(e.target)) close('outside_click');
  });
  document.addEventListener('keydown', (e) => {
    if (e.key === 'Escape') close('escape');
  });
  if (wrap) {
    wrap.addEventListener('mouseenter', () => {
      if (debug) pawreadLog('user_menu_wrap_mouseenter', {});
    });
  }
}

if (document.readyState === 'loading') {
  document.addEventListener('DOMContentLoaded', bindUserMenu);
} else {
  bindUserMenu();
}
