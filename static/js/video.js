/**
 * 视频笔记工作台的运行时绑定。
 *
 * **职责**：把 `templates/video.html` 里的静态占位内容换成真实数据，
 * 并让播放器真正能播、进度条能拖、字幕能跟随高亮。
 *
 * **样式不动**：这里只替换元素与文本，不新增或修改任何 class，
 * 页面外观仍然由原设计稿决定。
 *
 * 数据由服务端注入：`window.PAWREAD_VIDEO = {video, segments, notFound, user}`。
 * `video` 为 null 时（没有指定视频）保持设计稿原样。
 */
(function () {
  'use strict';

  const data = window.PAWREAD_VIDEO || {};
  const info = data.video;

  /* ---------------------------------------------------------- 顶栏账号区 */

  /**
   * 按登录态填充顶栏：登录时显示头像与菜单，未登录时显示登录按钮。
   */
  function bindHeaderAccount() {
    const wrap = document.getElementById('userMenuWrap');
    const signIn = document.getElementById('headerSignIn');
    const user = data.user;
    if (!user) {
      if (wrap) wrap.hidden = true;
      if (signIn) signIn.hidden = false;
      return;
    }
    if (signIn) signIn.hidden = true;
    if (!wrap) return;
    wrap.hidden = false;
    const name = user.name || user.email || '';
    const avatar = data.avatar || {};
    const button = document.getElementById('userMenuButton');
    if (button) button.setAttribute('aria-label', name);
    const image = document.getElementById('userMenuAvatarImage');
    const initial = document.getElementById('userMenuAvatarInitial');
    if (user.picture && image) {
      image.src = user.picture;
      image.alt = name;
      image.hidden = false;
      if (initial) initial.hidden = true;
    } else if (initial) {
      initial.textContent = avatar.initial || (name[0] || '?').toUpperCase();
      initial.style.background = avatar.bg || '#fce7f3';
      initial.style.color = avatar.fg || '#9d5b74';
      initial.hidden = false;
      if (image) image.hidden = true;
    }
    const profileText = document.getElementById('userMenuProfileText');
    if (profileText) profileText.textContent = user.email || name;
  }

  bindHeaderAccount();

  if (!info) return;

  /* ------------------------------------------------------------------ 工具 */

  /**
   * 毫秒转 `mm:ss`（超过一小时为 `h:mm:ss`）。
   * @param {number} ms 毫秒。
   * @returns {string} 时间文本。
   */
  function formatTime(ms) {
    const total = Math.max(0, Math.floor((ms || 0) / 1000));
    const h = Math.floor(total / 3600);
    const m = Math.floor((total % 3600) / 60);
    const s = total % 60;
    const mm = String(m).padStart(2, '0');
    const ss = String(s).padStart(2, '0');
    return h > 0 ? `${h}:${mm}:${ss}` : `${mm}:${ss}`;
  }

  const T = window.PawreadI18n;
  /**
   * 取当前界面语言的文案。
   * @param {string} key 翻译键。
   * @param {object} [params] 插值参数。
   * @returns {string} 文案；页面没引入 i18n 时退回键名。
   */
  function tr(key, params) {
    return T ? T.t(key, params) : key;
  }

  /**
   * 把后端给的「翻译键 + 参数」渲染成当前界面语言的说明文字。
   *
   * **后端只写键，不写死文案**：`stage3_detail` 等字段里是中文原文，
   * 直接显示会在英文/西语界面里露出中文。这里优先按
   * `*_detail_key` 翻译，键缺失时才退回后端原文。
   *
   * @param {string} key 翻译键。
   * @param {object} [params] 插值参数。
   * @param {string} [fallback] 后端原文兜底。
   * @returns {string} 说明文字。
   */
  function detailText(key, params, fallback) {
    if (!key) return fallback || '';
    const text = tr(key, params || {});
    return text && text !== key ? text : (fallback || '');
  }

  /* ---------------------------------------------------------- 元数据胶囊 */

  // 设计稿里是演示值，这里换成真实的格式、大小、时长。
  const metaDate = document.getElementById('metaDate');
  if (metaDate) {
    const created = info.created_time ? new Date(info.created_time) : new Date();
    metaDate.textContent = created.toLocaleDateString();
  }
  const metaMedia = document.getElementById('metaMedia');
  if (metaMedia) {
    const bytes = Number(info.file_bytes) || 0;
    const size = bytes >= 1024 * 1024 * 1024
      ? `${(bytes / 1024 / 1024 / 1024).toFixed(2)} GB`
      : bytes >= 1024 * 1024
        ? `${(bytes / 1024 / 1024).toFixed(0)} MB`
        : `${Math.max(1, Math.round(bytes / 1024))} KB`;
    const parts = [info.file_format || '', size];
    if (info.duration_ms) parts.push(formatTime(info.duration_ms));
    metaMedia.textContent = parts.filter(Boolean).join(' · ');
  }

  /* ------------------------------------------------------------ 播放器替换 */

  // 播放器卡片是带 aspect-video 的那个深色容器。
  // 页面刷新后可能已经有播放器（重复执行本脚本），先复用而不是再建一个。
  const playerCard = document.querySelector('div.aspect-video');
  if (!playerCard) return;
  let player = playerCard.querySelector('video');
  if (!player) {
    const placeholder = playerCard.querySelector('img');
    if (!placeholder) return;
    player = document.createElement('video');
    player.id = 'videoPlayer';
    player.className = 'w-full h-full object-contain bg-black';
    player.src = `/api/videos/${info.mysql_id}/stream`;
    player.preload = 'metadata';
    player.playsInline = true;
    // 原生控件作为兜底 —— 设计稿的控制条只是装饰层，
    // 不接原生控件的话拖动、音量、全屏在真实视频上都不可用。
    player.controls = true;
    placeholder.replaceWith(player);
  }

  // 画中画是设计稿里的装饰，真实视频上会挡住画面。
  const pip = playerCard.querySelector('div.absolute.left-4.bottom-14');
  if (pip) pip.hidden = true;

  /* ------------------------------------------------------------ 控制条绑定 */

  const playBtn = document.getElementById('playPauseBtn');
  const timeNow = playerCard.querySelector('span.tabular-nums.font-medium');
  const timeLeft = playerCard.querySelector('span.tabular-nums.text-white\\/80');
  const bar = playerCard.querySelector('div.h-1\\.5');
  const barFill = bar ? bar.querySelector('div') : null;
  const buttons = playerCard.querySelectorAll('button[title]');

  /**
   * 按 title 找控制按钮。
   * @param {string} needle 标题里的关键字。
   * @returns {HTMLButtonElement|null} 命中的按钮。
   */
  function findButton(needle) {
    for (const btn of buttons) {
      if ((btn.getAttribute('title') || '').includes(needle)) return btn;
    }
    return null;
  }

  /**
   * 同步播放按钮的图标。
   */
  function syncPlayIcon() {
    if (!playBtn) return;
    const icon = player.paused ? 'play_arrow' : 'pause';
    playBtn.innerHTML =
      `<span class="material-symbols-outlined text-[20px]">${icon}</span>`;
  }

  /**
   * 同步时间与进度条。
   */
  function syncProgress() {
    const durationMs = (player.duration || 0) * 1000;
    const currentMs = (player.currentTime || 0) * 1000;
    if (timeNow) timeNow.textContent = formatTime(currentMs);
    if (timeLeft) timeLeft.textContent = '-' + formatTime(durationMs - currentMs);
    if (barFill && durationMs > 0) {
      barFill.style.width = `${(currentMs / durationMs) * 100}%`;
    }
    highlightSubtitle(currentMs);
  }

  if (playBtn) {
    playBtn.addEventListener('click', () => {
      if (player.paused) player.play(); else player.pause();
    });
  }
  const back10 = findButton('后退');
  if (back10) {
    back10.addEventListener('click', () => {
      player.currentTime = Math.max(0, player.currentTime - 10);
    });
  }
  const forward10 = findButton('前进');
  if (forward10) {
    forward10.addEventListener('click', () => {
      player.currentTime = Math.min(player.duration || Infinity,
        player.currentTime + 10);
    });
  }
  const volumeBtn = findButton('音量');
  if (volumeBtn) {
    volumeBtn.addEventListener('click', () => {
      player.muted = !player.muted;
      volumeBtn.innerHTML =
        `<span class="material-symbols-outlined text-[17px]">`
        + `${player.muted ? 'volume_off' : 'volume_up'}</span>`;
    });
  }
  const rateLabel = playerCard.querySelector('span.text-\\[11px\\].font-medium');
  const RATES = [1, 1.25, 1.5, 2];
  if (rateLabel) {
    rateLabel.style.cursor = 'pointer';
    rateLabel.addEventListener('click', () => {
      const next = RATES[(RATES.indexOf(player.playbackRate) + 1) % RATES.length];
      player.playbackRate = next;
      rateLabel.textContent = `${next}x`;
    });
  }
  const fullBtn = findButton('全屏');
  if (fullBtn) {
    fullBtn.addEventListener('click', () => {
      if (document.fullscreenElement) document.exitFullscreen();
      else playerCard.requestFullscreen();
    });
  }
  if (bar) {
    bar.addEventListener('click', (event) => {
      const rect = bar.getBoundingClientRect();
      if (!player.duration) return;
      const ratio = (event.clientX - rect.left) / rect.width;
      player.currentTime = Math.min(player.duration,
        Math.max(0, ratio) * player.duration);
    });
  }

  player.addEventListener('play', syncPlayIcon);
  player.addEventListener('pause', syncPlayIcon);
  player.addEventListener('timeupdate', syncProgress);
  player.addEventListener('loadedmetadata', syncProgress);
  player.addEventListener('seeked', () => {
    // 拖动进度条：强制重新定位。activeCard 不清掉的话，
    // 拖到同一句周围时 highlightSubtitle 会因「没变」提前返回，
    // 列表就停在原位不动。
    activeCard = null;
    syncProgress();
  });
  // **首次同步放到文件末尾**：`syncProgress` 会调 `highlightSubtitle`，
  // 它读的 `cards` 是后面才初始化的 `const`。在这里调用会撞上暂时性
  // 死区（ReferenceError: Cannot access 'cards' before initialization）。
  syncPlayIcon();

  /* -------------------------------------------------------- 字幕列表数据化 */

  // 字幕列表是 #panelTranscript 下直接子级的 `flex flex-col gap-2` 容器。
  const transcriptPanel = document.getElementById('panelTranscript');
  const list = transcriptPanel
    ? transcriptPanel.querySelector(':scope > div.flex.flex-col.gap-2')
    : null;
  const segments = Array.isArray(data.segments) ? data.segments : [];

  //: 每张字幕卡片对应的起止时间，用于高亮。
  const cards = [];

  //: 字幕卡的普通态 / 当前播放态。两套 class 来自设计稿，
  //: 只在这两个常量里维护，避免高亮逻辑散落多处。
  const CARD_IDLE = 'flex flex-col gap-1.5 p-3.5 rounded-2xl '
    + 'hover:bg-white/60 transition-all cursor-pointer';
  const CARD_ACTIVE = 'flex flex-col gap-1.5 p-4 rounded-2xl bg-white '
    + 'shadow-[0_14px_34px_-10px_rgba(157,91,116,0.18),'
    + '0_2px_8px_rgba(22,28,39,0.04)] cursor-pointer';
  //: 时间胶囊的普通态 / 当前播放态。
  const TIME_IDLE = 'px-2.5 py-0.5 rounded-full bg-white/80 text-[11px] '
    + 'font-medium text-mauve-accent tabular-nums '
    + 'shadow-[0_1px_4px_rgba(0,0,0,0.03)]';
  const TIME_ACTIVE = 'inline-flex items-center gap-1.5 px-2.5 py-0.5 '
    + 'rounded-full bg-obsidian text-white text-[11px] font-semibold '
    + 'tabular-nums shadow-sm';

  //: 是否跟随最新字幕自动滚动。
  //:
  //: **用户往上翻时必须停下**：正在回看旧字幕时被新字幕拽走，
  //: 是这类面板最烦人的行为。只有滚回底部才恢复跟随。
  let followLatest = true;
  //: 上一次程序滚动到的位置。
  //:
  //: **必须区分「程序滚」与「用户滚」**：跟随字幕时的滚动本身也会
  //: 触发 `scroll` 事件，之前把它当作用户滚动，于是一次滚动就把
  //: `followLatest` 关掉，后续再也不跟了。这里记下目标位置，
  //: 事件回来时若位置与目标一致，就是自己滚的，不改变跟随状态。
  let expectedScrollTop = null;

  /**
   * 判断滚动区是否已经到底部附近。
   * @param {number} [slack] 允许的误差（像素）。
   * @returns {boolean} 是否在底部。
   */
  function isNearBottom(slack = 24) {
    if (!list) return true;
    return list.scrollHeight - list.scrollTop - list.clientHeight <= slack;
  }

  /**
   * 程序控制字幕区滚动到指定位置。
   *
   * @param {number} top 目标 scrollTop。
   */
  function scrollListTo(top) {
    if (!list) return;
    const limit = Math.max(0, list.scrollHeight - list.clientHeight);
    const target = Math.max(0, Math.min(top, limit));
    if (Math.abs(target - list.scrollTop) < 1) return;
    expectedScrollTop = target;
    list.scrollTop = target;
  }

  /**
   * 让某张字幕卡停在可视区的第二行并上滚。
   *
   * **上一句只露一截**：目标卡停在第二行，顶部偏移 = 卡高 − 露出高度，
   * 上面那句因此只露出底部一小段，提示「还有内容」又不抢当前句的视觉。
   *
   * **不加底部留白**：以前为了让最后一条也能停在第二行，会在列表底部
   * 补一大块 `padding-bottom`，结果最后一条字幕下面空出半屏。
   * 最后一条滚不到第二行就贴在底部即可，空白不要。
   *
   * 只滚动字幕区，不动整页位置。
   * @param {HTMLElement} card 目标卡片。
   */
  function followCard(card) {
    if (!list || !followLatest) return;
    //: 上一句露出的高度（像素）。
    const PEEK = 48;
    const headroom = Math.max(0, (card.offsetHeight || 0) - PEEK);
    list.style.paddingBottom = '0px';
    const delta = card.getBoundingClientRect().top
      - list.getBoundingClientRect().top - headroom;
    scrollListTo(list.scrollTop + delta);
  }

  // 手动滚动（滚轮、触摸、拖滚动条）时接管：离开底部就不再自动跟随，
  // 回到底部恢复跟随。`scroll` 事件对三种方式都生效。
  if (list) {
    list.addEventListener('scroll', () => {
      if (expectedScrollTop !== null
          && Math.abs(list.scrollTop - expectedScrollTop) <= 2) {
        expectedScrollTop = null;    // 自己滚的，不改跟随状态
        return;
      }
      expectedScrollTop = null;
      // 定位窗口内：滚动是定位的中间态（平滑/分帧推进），
      // 不能当成用户上翻而关掉跟随。
      if (performance.now() < locateUntil) return;
      followLatest = isNearBottom();
    }, { passive: true });
  }

  /**
   * 造一张字幕卡片。
   *
   * **结构固定，只换文字**：头部是说话人 + 时间胶囊，
   * 时间胶囊带「当前播放」的高亮样式开关（`setCardActive`），
   * 正文是字幕文字。
   * @param {object} segment 含 `start_ms`、`end_ms`、`text`、`speaker`。
   * @returns {HTMLElement|null} 卡片。
   */
  function buildSegmentCard(segment) {
    if (!list) return null;
    const card = document.createElement('div');
    card.className = CARD_IDLE;
    const head = document.createElement('div');
    head.className = 'flex items-center justify-between text-[12px]';
    const who = document.createElement('div');
    who.className = 'flex items-center gap-2';
    const dot = document.createElement('span');
    dot.className = 'w-5 h-5 rounded-full bg-[#fce7f3] inline-flex '
      + 'items-center justify-center text-[10px] font-bold text-mauve-accent';
    dot.textContent = 'P';
    const name = document.createElement('span');
    name.className = 'font-semibold text-on-surface';
    name.textContent = segment.speaker || 'Pawread';
    who.append(dot, name);
    // 时间胶囊：普通态是白底淡粉字；当前播放时换成黑底白字 + 呼吸点。
    const time = document.createElement('span');
    time.className = TIME_IDLE;
    time.textContent = formatTime(segment.start_ms);
    head.append(who, time);
    const text = document.createElement('p');
    text.className = 'text-[13.5px] leading-relaxed text-on-surface-variant';
    text.textContent = segment.text;
    card.append(head, text);
    // 双语字幕：译文单独一行、弱化颜色，原文仍是主行。
    if (segment.translated_text) {
      const translation = document.createElement('p');
      translation.className = 'text-[13px] leading-relaxed text-outline';
      translation.textContent = segment.translated_text;
      card.append(translation);
    }
    card.addEventListener('click', () => {
      player.currentTime = (segment.start_ms || 0) / 1000;
      player.play();
    });
    return card;
  }

  /**
   * 往列表里追加一段字幕，并登记高亮区间。
   * @param {object} segment 字幕段。
   */
  function appendSegment(segment) {
    const card = buildSegmentCard(segment);
    if (!card || !list) return;
    if (segment.segment_index != null) {
      card.dataset.segmentIndex = String(segment.segment_index);
    }
    // 第一条真实字幕到达时收起空态提示与演示卡。
    const hint = document.getElementById('subtitleHint');
    if (hint) hint.hidden = true;
    list.querySelectorAll('[data-demo-card]').forEach((demo) => demo.remove());
    // 按开始时间插入：并发/重连时到达顺序不一定与时间轴一致，
    // 直接 append 会让卡片和播放位置对不上。
    const start = segment.start_ms || 0;
    const next = cards.find((entry) => entry.start > start);
    if (next) {
      list.insertBefore(card, next.el);
      cards.splice(cards.indexOf(next), 0,
        { el: card, start, end: segment.end_ms || start });
    } else {
      list.appendChild(card);
      cards.push({ el: card, start, end: segment.end_ms || start });
    }
    // **新字幕到达即上滚**（用户翻看旧字幕时不打扰）。
    followCard(card);
  }

  //: 样例字幕（`?demo=sample` 模式）。
  //:
  //: **只在前端用**：不写库、不建任务，用来验证字幕列表、
  //: 高亮、随播放滚动这些组件本身是否正常。真实字幕请用
  //: `?demo=1`，它直接渲染数据库里已有的片段。
  const SAMPLE_SEGMENTS = [
    { start_ms: 0, end_ms: 5000, speaker: 'Pawread', text: '这是样例模式的字幕：不经过 ASR，用来验证字幕列表与高亮是否正常工作。' },
    { start_ms: 5000, end_ms: 11000, speaker: 'Pawread', text: '第二句样例字幕。播放视频时，当前这句会变成黑底时间胶囊并停在第二行。' },
    { start_ms: 11000, end_ms: 17000, speaker: 'Pawread', text: '点任意一条可以跳转到对应位置，往上翻看旧字幕时自动跟随会暂停。' },
    { start_ms: 17000, end_ms: 23000, speaker: 'Pawread', text: '滚回底部后恢复跟随。这就是样例模式要验证的行为。' },
  ];

  //: 当前高亮的卡片。
  //:
  //: **必须在 `renderSegments` 之前声明**：后者会把 `activeCard` 清零，
  //: 声明在后面的 `let` 在首次渲染时还在暂时性死区里，会抛
  //: `ReferenceError: Cannot access 'activeCard' before initialization`。
  let activeCard = null;

  /**
   * 清空字幕区并渲染给定的字幕。
   * @param {object[]} items 字幕段。
   */
  function renderSegments(items) {
    if (!list) return;
    list.innerHTML = '';
    cards.length = 0;
    activeCard = null;
    items.forEach(appendSegment);
    // 渲染完停在最新一句（第二行），而不是从头开始。
    if (cards.length) followCard(cards[cards.length - 1].el);
  }

  //: 是否重放样例字幕，可由 URL `?demo=sample` 打开。
  //: **两种测试模式**：
  //: - 直接渲染模式（`?demo=1`）：渲染数据库里已有的真实字幕，
  //:   不建任务，用来单独验证字幕列表、高亮、滚动这些组件；
  //: - 样例模式（`?demo=sample`）：没有真实字幕数据时也能验证组件，
  //:   渲染内置的样例句子；
  //: - 生成模式（默认）：点「提取字幕」走真实 ASR，验证整条链路。
  const demoMode = new URLSearchParams(location.search).get('demo');
  const useSample = demoMode === 'sample';
  const directRender = demoMode === '1';

  if (useSample) {
    renderSegments(SAMPLE_SEGMENTS);
    // 样例模式不跑真实任务：按钮只用来重放样例字幕。
    if (trigger) {
      trigger.addEventListener('click', () => renderSegments(SAMPLE_SEGMENTS));
    }
  } else if (directRender && list) {
    // **直接渲染模式只看已有数据**：有就渲染，没有就保持空态，
    // 不建任务、不随 WebSocket 增量追加 —— 否则它就退化成
    // 生成模式，没法单独验证组件。
    list.querySelectorAll('[data-demo-card]').forEach((card) => card.remove());
    if (segments.length > 0) renderSegments(segments);
  } else if (list && segments.length > 0) {
    // **生成模式不预渲染旧字幕**：这个页面的默认用途是验证
    // 「提取字幕」整条链路，先摆一版旧数据会让人分不清哪些是
    // 本次生成的。要单独看已有字幕请用 `?demo=1`。
    list.querySelectorAll('[data-demo-card]').forEach((card) => card.remove());
  } else if (list) {
    // **没有真实字幕时不冒充有**：删掉演示字幕卡，
    // 只保留空态提示，避免假的句子和「当前播放」标签误导用户。
    list.querySelectorAll('[data-demo-card]').forEach((card) => card.remove());
  }

  /**
   * 把一个元素标成「当前播放」或恢复普通态。
   *
   * **时间胶囊也一起换**：当前播放的那句用黑底白字 + 呼吸点，
   * 与设计稿里的高亮卡一致，否则用户看不出哪句在播。
   * @param {HTMLElement} card 字幕卡。
   * @param {boolean} active 是否当前播放。
   */
  function setCardActive(card, active) {
    card.className = active ? CARD_ACTIVE : CARD_IDLE;
    const pill = card.querySelector('span.tabular-nums');
    if (!pill) return;
    if (active) {
      pill.className = TIME_ACTIVE;
      pill.innerHTML = '<span class="w-1.5 h-1.5 rounded-full '
        + 'bg-[#fce7f3] animate-pulse"></span><span></span>';
      pill.lastChild.textContent = formatTime(cards.find(
        (entry) => entry.el === card)?.start || 0) + ' · ' + tr('video.nowPlaying');
    } else {
      pill.className = TIME_IDLE;
      pill.textContent = formatTime(cards.find(
        (entry) => entry.el === card)?.start || 0);
    }
  }

  /**
   * 按播放时间高亮对应字幕。
   * @param {number} currentMs 当前播放位置（毫秒）。
   */
  function highlightSubtitle(currentMs) {
    const hit = cards.find((card) => currentMs >= card.start
      && currentMs < card.end);
    if (!hit || hit.el === activeCard) return;
    if (activeCard) setCardActive(activeCard, false);
    setCardActive(hit.el, true);
    activeCard = hit.el;
    // 当前播放的那句也停在第二行，与实时字幕的位置一致。
    // 用户正在往上翻看旧字幕时不打断。
    locateCard(hit.el);
  }

  /* ------------------------------------------------- 实时进度与字幕（WebSocket） */

  /* 两种滚动要分开：
     - 结构变化（有新卡片到达、列表重排）时，字幕是追加在下面的，
       应当跟到最新一句；
     - 播放时间变化（播放、拖动进度条）只做高亮定位，
       **不能**强行拉回最新一句，否则用户拖回去看旧字幕会被拽走。

     另外拖动进度条期间 `timeupdate` 会连续触发，程序滚动与
     `scroll` 事件的回声之间需要一个「定位窗口」：窗口内一律以
     最新一次定位目标为准，不把程序滚动误判成用户上翻。 */
  let locateUntil = 0;

  /**
   * 把当前播放的那句定位到可视区第二行（上一条露出 PEEK 像素）。
   *
   * 与 `followCard` 的区别：这里无视 `followLatest` 的「跟随最新」开关，
   * 因为定位是用户主动操作（拖动进度条、点击字幕）的结果，
   * 必须响应；定位完成后重新打开跟随。
   * @param {HTMLElement} card 目标卡片。
   */
  function locateCard(card) {
    if (!list || !card) return;
    const PEEK = 48;
    const headroom = Math.max(0, (card.offsetHeight || 0) - PEEK);
    // 不留底部空白：最后一条贴在底部就是它该在的位置。
    list.style.paddingBottom = '0px';
    const delta = card.getBoundingClientRect().top
      - list.getBoundingClientRect().top - headroom;
    locateUntil = performance.now() + 400;
    followLatest = true;
    scrollListTo(list.scrollTop + delta);
  }

  const stage2PctEl = document.getElementById('stage2Pct');
  const stage2Bar = document.getElementById('stage2Bar');
  const stage2Detail = document.getElementById('stage2Detail');
  const stage3PctEl = document.getElementById('stage3Pct');
  const stage3Bar = document.getElementById('stage3Bar');
  const stage3Detail = document.getElementById('stage3Detail');
  const trigger = document.getElementById('startTranscribeBtn');

  /**
   * 设置 Stage 2（提取字幕）的进度。
   * @param {number} percent 0-100。
   * @param {string} [detail] 说明文字。
   */
  function setStage2(percent, detail, detailKey, detailParams) {
    const value = Math.max(0, Math.min(100, Math.round(percent || 0)));
    if (stage2PctEl) stage2PctEl.textContent = `${value}%`;
    if (stage2Bar) stage2Bar.style.width = `${value}%`;
    const text = detailText(detailKey, detailParams, detail);
    if (stage2Detail && text) stage2Detail.textContent = text;
  }

  /**
   * 设置 Stage 3（生成笔记）的进度。
   * @param {number} percent 0-100。
   * @param {string} [detail] 说明文字。
   */
  function setStage3(percent, detail, detailKey, detailParams) {
    const value = Math.max(0, Math.min(100, Math.round(percent || 0)));
    if (stage3PctEl) stage3PctEl.textContent = `${value}%`;
    if (stage3Bar) stage3Bar.style.width = `${value}%`;
    const text = detailText(detailKey, detailParams, detail);
    if (stage3Detail && text) stage3Detail.textContent = text;
  }

  //: 本次页面关注的任务 id。触发后只跟随这一个任务的消息。
  let watchedTaskId = null;
  //: 已渲染的段数，实时消息是增量的，用来去重。
  //: **生成模式从 0 起**：旧字幕不预渲染，本次任务从头追加。
  let renderedSegments = directRender ? segments.length : 0;

  /**
   * 处理单条任务进度。
   * @param {object} job 任务字典。
   */
  //: 已记录的进度值，只在变化时打日志，避免每条推送都刷屏。
  const lastLogged = { state: '', stage2: -1, stage3: -1 };

  function onJob(job) {
    if (!job || (watchedTaskId && job.task_id !== watchedTaskId)) return;
    if (!watchedTaskId && job.video_id !== info.mysql_id) return;
    if (!watchedTaskId) watchedTaskId = job.task_id;
    if (job.state !== lastLogged.state || job.stage3_progress !== lastLogged.stage3
      || job.stage2_progress !== lastLogged.stage2) {
      pawreadLog('job_update', {
        task: job.task_id, state: job.state,
        stage2: job.stage3_progress, stage3: job.stage2_progress,
      });
      lastLogged.state = job.state;
      lastLogged.stage2 = job.stage3_progress;
      lastLogged.stage3 = job.stage2_progress;
    }
    // 后端字段与界面阶段号有一处错位：
    // `stage3_progress` 是「提取字幕」，`stage2_progress` 是「生成笔记」。
    if (job.stage3_progress != null) {
      setStage2(job.stage3_progress, job.stage3_detail || '',
        job.stage3_detail_key, job.stage3_detail_params);
    }
    if (job.stage2_progress != null) {
      setStage3(job.stage2_progress, job.stage2_detail || '',
        job.stage2_detail_key, job.stage2_detail_params);
    }
    if (job.state === 'failed' && trigger) {
      trigger.disabled = false;
      // **失败说明写到它所属的阶段，进度不动**：笔记阶段的进度在
      // `stage2_progress`，字幕阶段的在 `stage3_progress`。
      // 之前无条件写到 Stage 2 并把进度归零，笔记失败时会盖掉
      // 已经 100% 的字幕进度，看着像字幕也没跑完。
      const detailArgs = [job.detail || '', job.detail_key, job.detail_params];
      if ((job.stage2_progress || 0) > 0) {
        setStage3(Number(stage3PctEl
          ? stage3PctEl.textContent.replace('%', '') : 0), ...detailArgs);
      } else {
        setStage2(Number(stage2PctEl
          ? stage2PctEl.textContent.replace('%', '') : 0), ...detailArgs);
      }
    }
    if (job.state === 'noted') {
      setStage2(100, tr('video.done'));
      setStage3(100, tr('video.done'));
      if (trigger) trigger.disabled = false;
      // 流式内容作废：最终 Markdown 以服务端文件为准。
      Object.keys(noteChunks).forEach((key) => delete noteChunks[key]);
      // 笔记刚生成完：立刻拉一次，不用刷新页面。
      loadNote();
    }
  }

  /**
   * 处理增量字幕。
   * @param {object} message `{task_id, video_id, segments}`。
   */
  function onTranscript(message) {
    if (!message || directRender) return;   // 直接渲染模式不追加增量
    if (watchedTaskId && message.task_id !== watchedTaskId) return;
    if (!watchedTaskId && message.video_id !== info.mysql_id) return;
    if (!watchedTaskId) watchedTaskId = message.task_id;
    pawreadLog('transcript', {
      task: message.task_id,
      segments: (message.segments || []).length,
    });
    const incoming = Array.isArray(message.segments) ? message.segments : [];
    incoming.forEach((segment, offset) => {
      // 断线重连后服务端可能重发，按序号去重。
      if (segment.segment_index != null
        && segment.segment_index < renderedSegments) return;
      appendSegment(segment);
      renderedSegments += 1;
    });
    // 译文是后补的：找到对应卡片追加第二行，不新建卡片。
    (message.translations || []).forEach((item) => {
      if (!list) return;
      const card = list.querySelector(
        `[data-segment-index="${item.segment_index}"]`);
      if (!card || !item.translated_text) return;
      let translation = card.querySelector('[data-translation]');
      if (!translation) {
        translation = document.createElement('p');
        translation.dataset.translation = '1';
        translation.className = 'text-[13px] leading-relaxed text-outline';
        card.append(translation);
      }
      translation.textContent = item.translated_text;
    });
  }

  /* ---------------------------------------------------------- 笔记面板 */

  /**
   * 把 Markdown 渲染成 HTML。
   *
   * **优先用 marked**（页面加载了 `/static/vendor/marked.min.js`），
   * 没有时退回转义纯文本，至少不会把 Markdown 符号原样漏出来。
   * @param {string} markdown 原文。
   * @returns {string} HTML。
   */
  function renderMarkdown(markdown) {
    if (window.marked) {
      try { return window.marked.parse(markdown); } catch (e) { /* fallthrough */ }
    }
    const div = document.createElement('div');
    div.textContent = markdown;
    return div.innerHTML.replace(/\n/g, '<br>');
  }

  /**
   * 用真实笔记替换右栏内容；没有笔记时显示空态。
   *
   * **两个页签各一份**：结构化笔记显示全文，TLDR 取笔记开头的
   * 引语/首段作为速览。
   * @param {string} markdown 笔记 Markdown；空串表示没有笔记。
   */
  function renderNote(markdown) {
    const empty = `<p class="text-[13.5px] text-ink-muted px-1">${
      tr('reader.noNote')}</p>`;
    const notes = document.getElementById('panelNotes');
    if (notes) {
      notes.innerHTML = markdown
        ? `<div class="md">${renderMarkdown(markdown)}</div>` : empty;
      notes.dataset.placeholder = '0';
    }
    const tldr = document.getElementById('panelTldr');
    if (tldr) {
      tldr.innerHTML = markdown
        ? `<div class="md">${renderMarkdown(markdown)}</div>` : empty;
      tldr.dataset.placeholder = '0';
    }
  }

  /**
   * 拉取当前视频的笔记并渲染。
   *
   * **没有笔记时显示空态，而不是设计稿里的假内容**：
   * 409（还没生成完）、404（没有权限）和没有 note_id 都走空态。
   * @returns {Promise<void>}
   */
  async function loadNote() {
    if (!info || !info.note_id) {
      renderNote('');
      return;
    }
    try {
      const response = await fetch(`/api/video-notes/${info.note_id}`);
      pawreadLog('note_fetch', { note: info.note_id, status: response.status });
      renderNote(response.ok ? await response.text() : '');
    } catch (error) {
      pawreadLog('note_fetch_error', { message: String(error) });
      renderNote('');
    }
  }

  //: 导出按钮：下载 Markdown 原文（服务端加 attachment 头）。
  const exportBtn = document.getElementById('exportNoteBtn');
  if (exportBtn) {
    exportBtn.addEventListener('click', () => {
      if (!info || !info.note_id) return;
      location.href = `/api/video-notes/${info.note_id}?download=1`;
    });
  }

  /**
   * 流式安全的 Markdown 渲染。
   *
   * **流式期间不能整篇解析**：增量到达时 markdown 是不完整的
   * （代码块没闭合、`**` 只有一半），marked 整篇解析会闪烁或丢字。
   * 这里逐行扫描，记住「当前是否在代码块里」，未闭合的代码块
   * 一直按代码块渲染，闭合后自然接上。
   *
   * 思路参考 Pawrune 的 `static/js/chat_stream.js`。
   * @param {string} text 累计到此刻的 Markdown。
   * @returns {string} HTML。
   */
  function renderMarkdownStreaming(text) {
    if (!text) return '';
    const lines = String(text).split('\n');
    let html = '';
    let inCode = false;
    let codeBuffer = '';
    //: 打开的列表层级栈：每层是 'ul' / 'ol'。
    const listStack = [];
    let paragraph = [];

    function flushParagraph() {
      if (paragraph.length) {
        html += '<p>' + inline(paragraph.join('\n')).replace(/\n/g, '<br>')
          + '</p>';
        paragraph = [];
      }
    }
    function closeLists(toDepth = 0) {
      // 每层列表的 <li> 与列表标签一起收，保证嵌套是合法的
      // <li> 子项 <ul>…</ul> </li> 结构。
      while (listStack.length > toDepth) {
        html += '</li></' + listStack.pop() + '>';
      }
    }
    function closeItem() {
      // 同层下一个条目之前先收上一条的 <li>，
      // 否则连续条目会嵌进上一条里面。
      if (listStack.length) html += '</li>';
    }

    for (const line of lines) {
      const fence = line.match(/^\s*```(.*)$/);
      if (fence) {
        if (inCode) {
          html += '<pre><code>' + escapeHtml(codeBuffer) + '</code></pre>';
          codeBuffer = '';
          inCode = false;
        } else {
          flushParagraph(); closeLists(); inCode = true;
        }
        continue;
      }
      if (inCode) { codeBuffer += line + '\n'; continue; }
      if (!line.trim()) { flushParagraph(); closeLists(); continue; }

      const heading = line.match(/^(#{1,6})\s+(.*)$/);
      if (heading) {
        flushParagraph(); closeLists();
        const level = Math.min(heading[1].length + 1, 5);
        html += '<h' + level + '>' + inline(heading[2]) + '</h' + level + '>';
        continue;
      }
      if (/^\s*(-{3,}|\*{3,}|_{3,})\s*$/.test(line)) {
        flushParagraph(); closeLists(); html += '<hr>'; continue;
      }
      const quote = line.match(/^\s*>\s?(.*)$/);
      if (quote) {
        flushParagraph(); closeLists();
        html += '<blockquote>' + inline(quote[1]) + '</blockquote>';
        continue;
      }
      const ul = line.match(/^(\s*)[-*+]\s+(.*)$/);
      const ol = line.match(/^(\s*)(\d+)[.)]\s+(.*)$/);
      if (ul || ol) {
        flushParagraph();
        const want = ul ? 'ul' : 'ol';
        const lead = (ul ? ul[1] : ol[1]).replace(/\t/g, '    ');
        // 两个空格（或一个 tab）算一层缩进。
        const depth = Math.min(6, Math.floor(lead.length / 2) + 1);
        // 先收掉比目标更深的层级（每层连同它的 <li>）。
        closeLists(depth);
        if (listStack.length < depth) {
          // 缩进变深：在上一条 <li> 里开子列表。
          html += '<' + want + '>';
          listStack.push(want);
        } else if (listStack[listStack.length - 1] !== want) {
          // 同层换了列表类型：收掉旧列表再开新的。
          html += '</li></' + listStack.pop() + '>';
          html += '<' + want + '>';
          listStack.push(want);
        } else {
          // 同一列表的下一条：只收上一条的 <li>。
          closeItem();
        }
        html += '<li>' + inline(ul ? ul[2] : ol[3]);
        continue;
      }
      closeLists();
      paragraph.push(line);
    }
    // 未闭合的代码块照样渲染 —— 流式中途的正常状态。
    if (inCode) html += '<pre><code>' + escapeHtml(codeBuffer) + '</code></pre>';
    flushParagraph();
    closeLists();
    return html;
  }

  function escapeHtml(text) {
    return String(text).replace(/&/g, '&amp;').replace(/</g, '&lt;')
      .replace(/>/g, '&gt;').replace(/"/g, '&quot;');
  }

  /** 行内标记：先抽出代码，再渲染粗体/斜体/链接。 */
  function inline(text) {
    let out = escapeHtml(text);
    const codes = [];
    out = out.replace(/`([^`]+)`/g, (_, code) => {
      codes.push(code);
      return '%%CODE' + (codes.length - 1) + '%%';
    });
    out = out.replace(/\*\*([^*]+)\*\*/g, '<strong>$1</strong>');
    out = out.replace(/\*([^*]+)\*/g, '<em>$1</em>');
    out = out.replace(/\[([^\]]+)\]\((https?:\/\/[^)\s]+)\)/g,
      '<a href="$2" target="_blank" rel="noopener noreferrer">$1</a>');
    return out.replace(/%%CODE(\d+)%%/g, (_, i) => '<code>' + codes[Number(i)] + '</code>');
  }

  /* ---- 笔记流式状态 ----
     **按块序号分别累积**：块是并发跑的，增量会交错到达。
     每一帧最多重渲染一次（requestAnimationFrame），否则每个
     token 都重排整段 DOM，长笔记会卡。 */
  const noteChunks = {};
  let noteFrame = null;

  function paintNoteStream() {
    noteFrame = null;
    const notes = document.getElementById('panelNotes');
    if (!notes) return;
    const ordered = Object.keys(noteChunks).map(Number).sort((a, b) => a - b);
    const html = ordered.map((index) => {
      const body = renderMarkdownStreaming(noteChunks[index]);
      return `<div class="md" data-stream-chunk="${index}">${body}</div>`;
    }).join('');
    const wasAtBottom = isScrolledToBottom(notes);
    notes.innerHTML = html;
    notes.dataset.placeholder = '0';
    if (wasAtBottom) notes.scrollTop = notes.scrollHeight;
  }

  function isScrolledToBottom(node) {
    return node.scrollHeight - node.scrollTop - node.clientHeight < 40;
  }

  /**
   * 处理笔记增量。
   * @param {object} message `{task_id, video_id, chunk_index, text}`。
   */
  function onNoteDelta(message) {
    if (!message || !message.text) return;
    if (watchedTaskId && message.task_id !== watchedTaskId) return;
    const index = Number(message.chunk_index || 0);
    noteChunks[index] = (noteChunks[index] || '') + message.text;
    if (noteFrame === null) noteFrame = requestAnimationFrame(paintNoteStream);
  }

  if (typeof subscribeJobs === 'function') {
    // 连接（含断线重连）后服务端先推一次全量快照。
    // **必须处理它**：断线期间错过的进度只在快照里有，
    // 丢掉的话重连后进度条会一直停在断线前的位置。
    subscribeJobs((jobs) => {
      const mine = (jobs || []).filter((job) => job.video_id === info.mysql_id);
      if (mine.length === 0) return;
      // 同一视频可能有多个语言版本的任务，取最新的一条。
      mine.sort((a, b) => (b.created_at || 0) - (a.created_at || 0));
      onJob(mine[0]);
    }, onJob, onTranscript, onNoteDelta);
  }

  // 生成模式的按钮：真实触发 ASR 任务。样例模式下由样例重放接管。
  if (trigger && !useSample) {
    trigger.addEventListener('click', async () => {
      trigger.disabled = true;
      pawreadLog('transcribe_click', { video: info.mysql_id,
        language: info.note_language || 'cn' });
      setStage2(0, tr('video.waiting'));
      setStage3(0, tr('video.waiting'));
      try {
        const response = await fetch(`/api/videos/${info.mysql_id}/transcribe`, {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({ note_language: info.note_language || 'cn' }),
        });
        const payload = await response.json().catch(() => ({}));
        pawreadLog('transcribe_response', {
          status: response.status, task: payload.task_id || '',
          error: payload.error_code || '', video: info.mysql_id,
        });
        if (!response.ok) {
          const text = (window.PawreadI18n && window.PawreadI18n.errorText)
            ? window.PawreadI18n.errorText(payload, response.status)
            : (payload.error_code || `HTTP ${response.status}`);
          if (typeof toast === 'function') toast(text, true);
          // **失败也要写在进度区**：否则 Stage 2 一直停在
          // 「Waiting to start」，看不出点击到底有没有生效。
          setStage2(0, text);
          trigger.disabled = false;
          return;
        }
        watchedTaskId = payload.task_id || null;
        if (typeof toast === 'function') toast(tr('video.working'));
      } catch (error) {
        pawreadLog('transcribe_error', { message: String(error) });
        if (typeof toast === 'function') toast(String(error), true);
        trigger.disabled = false;
      }
    });
  }

  // 所有依赖（cards、activeCard 等）都已初始化，这里再做首次同步。
  syncProgress();
  loadNote();
})();
