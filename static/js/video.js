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

  // 页面启动顺序说明：下面这些函数会在脚本末尾同步调用，
  // 因此所有顶层可变状态必须集中在最前面声明。之前只提前了
  // `activeCard` / `segmentRenderTimer`，脚本又在 Stage 初始化时
  // 先撞上 `growFrame` 的暂时性死区，导致 renderNote/loadNote/button
  // 绑定全部没跑到，右侧继续显示模板假数据。
  const cards = [];
  let followLatest = true;
  let expectedScrollTop = null;
  let locateUntil = 0;
  let activeCard = null;
  let segmentRenderTimer = null;
  const segmentQueue = [];
  let segmentTimer = null;
  const stageCard = document.getElementById('stageCard');
  let stage2Value = 0;
  let stage3Value = 0;
  let lastJobState = '';
  let currentNoteMarkdown = '';
  let growFrame = null;
  // 流式增量按任务分开存：{task_id: {chunk_index: text}}。
  // 切换任务只是换当前面板看哪一份，切走那份继续在后台累积，
  // 切回时原样重画，不丢失、也不串话（内容按 task_id 归位）。
  const noteChunksByTask = {};
  let noteFrame = null;
  function chunksForTask(taskId) {
    return taskId ? (noteChunksByTask[taskId] || null) : null;
  }
  function clearNoteChunks(taskId) {
    if (taskId) {
      delete noteChunksByTask[taskId];
    } else {
      Object.keys(noteChunksByTask).forEach((key) => delete noteChunksByTask[key]);
    }
    if (noteFrame !== null && typeof cancelAnimationFrame === 'function') {
      cancelAnimationFrame(noteFrame);
    }
    noteFrame = null;
  }
  function hasCurrentNoteChunks() {
    const chunks = chunksForTask(watchedTaskId);
    return Boolean(chunks && Object.keys(chunks).length > 0);
  }
  function currentNoteChunksText() {
    const chunks = chunksForTask(watchedTaskId);
    if (!chunks) return '';
    return Object.keys(chunks).map(Number).sort((a, b) => a - b)
      .map((index) => chunks[index]).join('\n');
  }
  // 首页任务卡跳来时 URL 带 ?task_id=；直接打开 /videonotes/<id> 时
  // 用页面初始条目里的第一个任务。两者都没有才留空，由首个 WS
  // 快照绑定，避免进度消息因「不是当前任务」被 onJob 丢弃。
  const initialTaskId = new URLSearchParams(location.search).get('task_id') || '';
  const initialNoteTask = ((info && info.notes) || []).find((entry) => entry && entry.task_id);
  let watchedTaskId = initialTaskId || (initialNoteTask && initialNoteTask.task_id) || '';
  // 每个任务的最新 WebSocket 状态都留一份，切换下拉项时才能立刻
  // 渲染那一项自己的进度，而不是继续显示上一次选中的任务。
  const taskStates = {};
  let currentNoteId = Number(info && info.note_id) || 0;
  let currentTaskId = watchedTaskId;
  // 与 pawnotes 页 pollLive 同一套：选中条目生成中时每 3 秒按选中条目重拉，
  // 完成或切走就停。序号递增丢弃过期响应（来回切换时先发的请求后回不能覆盖）。
  let noteLoadSequence = 0;
  let notePollTimer = null;
  function stopNotePoll() {
    if (notePollTimer !== null) { clearTimeout(notePollTimer); notePollTimer = null; }
  }
  function scheduleNotePoll(sequence, taskId) {
    stopNotePoll();
    notePollTimer = setTimeout(() => {
      notePollTimer = null;
      if (sequence !== noteLoadSequence || taskId !== watchedTaskId) return;
      // 任务行刚建时 note_id 还没同步进条目：从任务状态补上再拉。
      const state = taskStates[watchedTaskId];
      const stateNoteId = state && Number(state.note_id || state.video_note_id);
      if (stateNoteId && !Number(info.note_id)) {
        info.note_id = stateNoteId;
        currentNoteId = stateNoteId;
      }
      loadNote();
    }, 3000);
  }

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

  /**
   * 提示「新建语言笔记任务」的提交结果。
   *
   * 成功才提示创建；冲突由错误分支按统一错误码提示。
   * @param {object} payload `/transcribe` 的成功响应体。
   */
  function notifySubmitResult(payload) {
    if (typeof toast === 'function') toast(tr('video.taskCreated'));
  }

  /* ---------------------------------------------------------- 元数据胶囊 */

  // 设计稿里是演示值，这里换成真实的格式、大小、时长。
  const metaDate = document.getElementById('metaDate');

  /**
   * 解析后端时间。
   *
   * **MySQL 返回的是 `2026-12-13 10:20:30`（空格分隔）**，
   * Safari 对它的解析结果是 `Invalid Date`，必须先换成 ISO 的 `T`。
   * @param {string} value 后端时间字符串。
   * @returns {Date|null} 解析结果；无效时返回 null。
   */
  function parseServerTime(value) {
    if (!value) return null;
    const text = String(value).trim().replace(' ', 'T');
    const parsed = new Date(text);
    return Number.isNaN(parsed.getTime()) ? null : parsed;
  }

  /**
   * 渲染任务创建时间。
   *
   * 优先用当前笔记的创建时间（用户关心的是「这份笔记什么时候做的」），
   * 没有笔记时退回视频的上传时间。
   * @param {object} [note] 视频笔记记录。
   */
  function renderMetaDate(note) {
    if (!metaDate) return;
    const created = parseServerTime(note && note.created_time)
      || parseServerTime(info.created_time)
      || new Date();
    metaDate.textContent = created.toLocaleDateString();
  }

  renderMetaDate(null);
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
  //: 上一次程序滚动到的位置。
  //:
  //: **必须区分「程序滚」与「用户滚」**：跟随字幕时的滚动本身也会
  //: 触发 `scroll` 事件，之前把它当作用户滚动，于是一次滚动就把
  //: `followLatest` 关掉，后续再也不跟了。这里记下目标位置，
  //: 事件回来时若位置与目标一致，就是自己滚的，不改变跟随状态。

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
    // 同语种时译文与原文相同，只渲染一行，避免看起来像双份字幕。
    const translatedText = (segment.translated_text || '').trim();
    if (translatedText && translatedText !== (segment.text || '').trim()) {
      const translation = document.createElement('p');
      translation.dataset.translation = '1';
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
  //: 逐条渲染已落盘字幕的定时器句柄。`renderSegments` 会先清掉旧定时器。
  //: 这两项必须在首次 `renderSegments` 调用前声明，否则 TDZ 报错会让
  //: 整个 video.js 初始化中断，右侧笔记面板和按钮绑定都跑不到。

  /**
   * 清空字幕区并渲染给定的字幕。
   * @param {object[]} items 字幕段。
   */
  function renderSegments(items) {
    if (!list) return;
    if (segmentRenderTimer !== null) {
      clearInterval(segmentRenderTimer);
      segmentRenderTimer = null;
    }
    list.innerHTML = '';
    cards.length = 0;
    activeCard = null;
    // **已有字幕也逐个渲染**：用户明确要求「一条一条渲染，
    // 不是整块」。`items` 来自页面快照或重连补拉，如果一次
    // forEach 全部 append，用户看到的是整屏同时出现。
    const queue = Array.isArray(items) ? items.slice() : [];
    const renderOne = () => {
      const segment = queue.shift();
      if (!segment) {
        clearInterval(segmentRenderTimer);
        segmentRenderTimer = null;
        return;
      }
      appendSegment(segment);
    };
    if (queue.length) {
      renderOne();
      segmentRenderTimer = setInterval(renderOne, 90);
    }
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
  } else if (list && segments.length > 0) {
    // **已有字幕就渲染**：打开一个有字幕的视频时，左栏不该是空的
    // 挂着「点击提取字幕」的提示。增量消息按段序号去重追加，
    // 不会与这里的初始渲染重复。
    list.querySelectorAll('[data-demo-card]').forEach((card) => card.remove());
    renderSegments(segments);
  } else if (list) {
    // **没有真实字幕时不冒充有**：删掉演示字幕卡，
    // 只保留空态提示，避免假的句子和「当前播放」标签误导用户。
    list.querySelectorAll('[data-demo-card]').forEach((card) => card.remove());
  }

  //: 实时字幕队列：WS 到达的每条字幕按顺序显示，页面切后台时不会堆在一起。

  /**
   * 把一条字幕放进逐条渲染队列。
   * @param {object} segment 字幕段。
   */
  function enqueueSegment(segment) {
    segmentQueue.push(segment);
    if (segmentTimer !== null) return;
    segmentTimer = setInterval(() => {
      const next = segmentQueue.shift();
      if (!next) {
        clearInterval(segmentTimer);
        segmentTimer = null;
        return;
      }
      appendSegment(next);
    }, 90);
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
  const trigger = document.getElementById('startChineseNoteBtn');
  // 临时暂停/恢复按钮：跟随当前 watchedTaskId 的任务状态切换文案。
  const pauseResumeBtn = document.getElementById('pauseResumeVideoBtn');
  const pauseResumeBtnIcon = document.getElementById('pauseResumeVideoBtnIcon');
  const pauseResumeBtnLabel = document.getElementById('pauseResumeVideoBtnLabel');
  const PAUSABLE_STATES = ['pending', 'searching', 'downloading', 'verifying',
    'verified', 'transcribing', 'noting'];
  const RESUMABLE_STATES = ['paused', 'interrupted', 'failed', 'cancelled'];

  /**
   * 按当前任务状态刷新暂停/恢复按钮。
   * 可暂停阶段显示「暂停」，已暂停/失败显示「恢复」，其余禁用。
   * @param {object} job 当前跟随的任务状态（无任务时为 null）。
   */
  function syncPauseResumeButton(job) {
    if (!pauseResumeBtn) return;
    const state = (job && job.task_id === watchedTaskId) ? (job.state || '') : '';
    if (PAUSABLE_STATES.includes(state)) {
      pauseResumeBtn.disabled = false;
      pauseResumeBtn.dataset.action = 'pause';
      if (pauseResumeBtnLabel) pauseResumeBtnLabel.textContent = tr('video.pauseTask');
      if (pauseResumeBtnIcon) pauseResumeBtnIcon.textContent = 'pause';
    } else if (RESUMABLE_STATES.includes(state)) {
      pauseResumeBtn.disabled = false;
      pauseResumeBtn.dataset.action = 'resume';
      if (pauseResumeBtnLabel) pauseResumeBtnLabel.textContent = tr('video.resumeTask');
      if (pauseResumeBtnIcon) pauseResumeBtnIcon.textContent = 'play_arrow';
    } else {
      pauseResumeBtn.disabled = true;
      pauseResumeBtn.dataset.action = '';
      if (pauseResumeBtnLabel) pauseResumeBtnLabel.textContent = tr('video.pauseTask');
      if (pauseResumeBtnIcon) pauseResumeBtnIcon.textContent = 'pause';
    }
  }

  //: 进度卡本体与最新进度值。
  //: 最近一次任务状态，决定进度卡能否隐藏。

  /**
   * 三层都完成且任务成功时隐藏进度卡。
   *
   * **失败时不隐藏**：失败终态里 Stage 3 也会被写成 100%，
   * 只看百分比会把失败原因一起藏掉。
   */
  function updateStageCardVisibility() {
    if (!stageCard) return;
    const done = stage2Value >= 100 && stage3Value >= 100
      && lastJobState === 'noted';
    const wasHidden = stageCard.classList.contains('hidden');
    stageCard.classList.toggle('hidden', done);
    // 进度卡出现/消失都改变了笔记的可用高度。
    if (wasHidden !== done) scheduleGrowNotesPanel();
  }

  // 打开一个已有笔记的视频时三层其实都完成了：直接隐藏进度卡。
  // **必须在 syncProgress 之前设**：首次同步就会按它决定可见性，
  // 否则要等下一次进度消息才收起。
  if (info.has_note) {
    lastJobState = 'noted';
    stage2Value = 100;
    stage3Value = 100;
    if (stage2PctEl) stage2PctEl.textContent = '100%';
    if (stage2Bar) stage2Bar.style.width = '100%';
    if (stage3PctEl) stage3PctEl.textContent = '100%';
    if (stage3Bar) stage3Bar.style.width = '100%';
    // 直接改的是进度值，没走 setStage，可见性要手动同步。
    updateStageCardVisibility();
  }

  /**
   * 渲染任务进度与笔记语言胶囊。
   * @param {object} [job] 任务字典。
   */
  function renderMetaTask(job) {
    const metaTask = document.getElementById('metaTask');
    if (!metaTask) return;
    const language = (job && job.note_language) || info.note_language || 'cn';
    const languageLabel = language === 'en' ? 'English'
      : language === 'cn' ? '中文' : language;
    const state = job ? (job.state || '') : '';
    const progress = job ? Math.round(job.overall_progress ?? job.progress ?? 0) : 0;
    // 状态码来自后端，直接显示会在英文界面露出 `transcribing` 这样的原文。
    const stateLabel = state ? tr(`state.${state}`) : '';
    metaTask.textContent = state
      ? `${stateLabel} · ${progress}% · ${languageLabel}`
      : `${languageLabel}`;
  }

  /**
   * 设置 Stage 2（提取字幕）的进度。
   * @param {number} percent 0-100。
   * @param {string} [detail] 说明文字。
   */
  function setStage2(percent, detail, detailKey, detailParams) {
    const value = Math.max(0, Math.min(100, Math.round(percent || 0)));
    stage2Value = value;
    if (stage2PctEl) stage2PctEl.textContent = `${value}%`;
    if (stage2Bar) stage2Bar.style.width = `${value}%`;
    const text = detailText(detailKey, detailParams, detail);
    if (stage2Detail && text) stage2Detail.textContent = text;
    updateStageCardVisibility();
  }

  /**
   * 设置 Stage 3（生成笔记）的进度。
   * @param {number} percent 0-100。
   * @param {string} [detail] 说明文字。
   */
  function setStage3(percent, detail, detailKey, detailParams) {
    const value = Math.max(0, Math.min(100, Math.round(percent || 0)));
    stage3Value = value;
    if (stage3PctEl) stage3PctEl.textContent = `${value}%`;
    if (stage3Bar) stage3Bar.style.width = `${value}%`;
    const text = detailText(detailKey, detailParams, detail);
    if (stage3Detail && text) stage3Detail.textContent = text;
    updateStageCardVisibility();
  }

  //: 当前跟随的任务 id。新建任务后跟随新任务；切换下拉条目后跟随该条目。
  //: 空串表示没有选中任务，此时进度卡保持空态，不被其他任务覆盖。
  //: 已渲染的字幕段序号集合。实时消息是增量的，用它去重；
  //: 初始已渲染的字幕也算进去，否则重连后的重发会重复追加。
  const renderedIndexes = new Set(
    segments.map((segment) => Number(segment.segment_index))
      .filter((index) => Number.isFinite(index) && index >= 0));
  //: 已记录的任务状态，只在变化时打日志，避免每条推送都刷屏。
  const lastLogged = { state: '', stage2: -1, stage3: -1 };
  //: 已提示过终态的任务 -> 状态。同一条任务只提示一次。
  const notifiedStates = {};

  /**
   * 任务进入终态时提示一次。
   *
   * **只有状态真的变了才提示**：WS 重连会重发快照，
   * 每条都弹会让用户以为任务反复结束。
   * @param {object} job 任务字典。
   */
  function notifyTerminalState(job) {
    const terminal = ['noted', 'failed', 'cancelled'];
    if (!terminal.includes(job.state)) return;
    if (notifiedStates[job.task_id] === job.state) return;
    notifiedStates[job.task_id] = job.state;
    if (typeof toast !== 'function') return;
    if (job.state === 'noted') {
      toast(tr('video.done'));
    } else if (job.state === 'cancelled') {
      toast(tr('reader.versionCancelled'));
    } else {
      const detail = detailText(job.detail_key, job.detail_params,
        job.detail || '');
      toast(detail || tr('reader.versionFailed'), true);
    }
  }

  function storeJobState(job) {
    if (!job || !job.task_id) return;
    taskStates[job.task_id] = Object.assign({}, taskStates[job.task_id], job);
  }

  function renderTaskProgress(job) {
    lastJobState = (job && job.state) || '';
    renderMetaTask(job);
    syncPauseResumeButton(job);
    if (!job) {
      setStage2(0, '');
      setStage3(0, '');
      return;
    }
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
    }
  }

  function onJob(job) {
    if (!job) return;
    const sameVideo = Number(job.video_id) === Number(info.mysql_id);
    if (sameVideo) {
      // 所有任务的状态都保留，下拉框选中哪一项就渲染哪一项，
      // 其他任务的 WebSocket 消息只更新列表，不覆盖进度卡。
      storeJobState(job);
      syncRunningLangOption(job);
      notifyTerminalState(job);
    }
    if (!watchedTaskId || job.task_id !== watchedTaskId) return;
    if (job.state === 'noted') {
      // 完成回填：任务此时才有正式笔记行。把 note_id 同步到
      // info/currentNoteId，否则 loadNote 找不到笔记、页面空白。
      const jobNoteId = Number(job.note_id || job.video_note_id) || 0;
      if (jobNoteId) {
        info.note_id = jobNoteId;
        currentNoteId = jobNoteId;
        (info.notes || []).forEach((entry) => {
          if (entry.task_id === job.task_id) entry.id = jobNoteId;
        });
      }
      renderTaskProgress(taskStates[watchedTaskId]);
      clearNoteChunks(job.task_id);
      loadNote();
      return;
    }
    renderTaskProgress(taskStates[watchedTaskId]);
  }

  //: 全部字幕（初始 + 增量），复制字幕按钮的数据来源。
  const transcriptSegments = Array.isArray(segments) ? segments.slice() : [];

  /**
   * 从后端拉一次全量字幕并补渲染。
   *
   * **不能只依赖 WS 增量**：页面打开时已经落盘的字幕不会再推一遍，
   * 错过初始快照就什么都没有。这里按段序号去重，只补没渲染过的。
   * @returns {Promise<void>}
   */
  async function loadTranscript() {
    if (directRender) return;   // 直接渲染模式已经有初始字幕
    try {
      const response = await fetch(
        `/api/videos/${info.mysql_id}/transcript`);
      pawreadLog('transcript_fetch', { status: response.status });
      if (!response.ok) return;
      const payload = await response.json().catch(() => ({}));
      // **补拉的字幕也逐条入队**，与页面初始化和实时增量同一节奏。
      (payload.segments || []).forEach((segment) => {
        const index = Number(segment.segment_index ?? -1);
        if (index >= 0 && renderedIndexes.has(index)) return;
        enqueueSegment(segment);
        if (index >= 0) renderedIndexes.add(index);
        transcriptSegments.push(segment);
      });
    } catch (error) {
      pawreadLog('transcript_fetch_error', { message: String(error) });
    }
  }

  /**
   * 处理增量字幕。
   *
   * 后端约定：一条 WS 消息只带一条字幕或一个译文，不使用数组。
   * 这里按 `segment` / `translation` 单字段处理，不再遍历批量字段。
   * @param {object} message `{task_id, video_id, segment?, translation?}`。
   */
  function onTranscript(message) {
    if (!message || directRender) return;   // 直接渲染模式不追加增量
    // **字幕是视频级的内容，不按任务过滤**：同一视频的所有语言任务
    // 共用同一条转录，切到别的任务时字幕区保持不动、继续追加。
    if (message.video_id != null && Number(message.video_id) !== Number(info.mysql_id)) return;
    // 单条字幕：去重后进入逐条渲染队列，数组只是本地队列，不是 WS 批量。
    const segment = message.segment;
    if (segment) {
      pawreadLog('transcript', {
        task: message.task_id,
        segment: segment.segment_index,
      });
      const index = Number(segment.segment_index ?? -1);
      if (index >= 0 && !renderedIndexes.has(index)) {
        enqueueSegment(segment);
        renderedIndexes.add(index);
        transcriptSegments.push(segment);
      }
    }
    // 单条译文：找到对应卡片追加第二行，不新建卡片。
    const item = message.translation;
    if (item && list && item.translated_text) {
      const card = list.querySelector(
        `[data-segment-index="${item.segment_index}"]`);
      // 同语种译文与原文相同：不追加第二行，避免双份字幕。
      const originalText = (card && card.querySelector('p')
        ? card.querySelector('p').textContent : '').trim();
      if (card && item.translated_text.trim()
          && item.translated_text.trim() !== originalText) {
        let translation = card.querySelector('[data-translation]');
        if (!translation) {
          translation = document.createElement('p');
          translation.dataset.translation = '1';
          translation.className = 'text-[13px] leading-relaxed text-outline';
          card.append(translation);
        }
        translation.textContent = item.translated_text;
      }
    }
  }

  /* ---------------------------------------------------------- 笔记面板 */

  //: 当前笔记的 Markdown 原文，复制按钮的数据来源。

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
      try {
        const html = window.marked.parse(markdown);
        return window.DOMPurify ? window.DOMPurify.sanitize(html) : html;
      } catch (e) { /* fallthrough */ }
    }
    const div = document.createElement('div');
    div.textContent = markdown;
    return div.innerHTML.replace(/\n/g, '<br>');
  }

  /**
   * 用真实笔记替换右栏内容；没有笔记时显示空态。
   *
   * 结构化笔记显示全文。
   * @param {string} markdown 笔记 Markdown；空串表示没有笔记。
   */

  /**
   * 按当前折叠状态重算每个节点的显隐。
   *
   * **为什么不逐个 toggle**：h3 在 h2 折叠区里时，若只按 h3 自己的
   * 状态强制显隐，会把 h2 已藏的内容放出来。改成顺排一遍：
   * h2 标题本身不被上一段 h2 藏住，h3 标题只受当前 h2 管，
   * 正文受它前面最近的 h2 与 h3 双重管（任一折叠即隐藏）。
   *
   * @param {HTMLElement} container 笔记容器。
   */
  function refreshMarkdownCollapse(container) {
    const md = container.querySelector('.md');
    if (!md) return;
    let h2Collapsed = false;
    let h3Collapsed = false;
    Array.from(md.children).forEach((node) => {
      if (node.tagName === 'H1') {
        h2Collapsed = false;
        h3Collapsed = false;
        node.classList.remove('md-collapsed-hidden');
      } else if (node.tagName === 'H2') {
        h2Collapsed = node.classList.contains('md-collapsed');
        h3Collapsed = false;
        node.classList.remove('md-collapsed-hidden');
      } else if (node.tagName === 'H3') {
        node.classList.toggle('md-collapsed-hidden', h2Collapsed);
        h3Collapsed = node.classList.contains('md-collapsed');
      } else {
        node.classList.toggle('md-collapsed-hidden', h2Collapsed || h3Collapsed);
      }
    });
  }

  /**
   * 给 Markdown 的 h2/h3 章节绑定收起/展开。
   * 点击 h2 折叠到下一个 h1/h2 之前；点击 h3 折叠到下一个 h1/h2/h3
   * 之前；再次点击展开。嵌套显隐统一走 refreshMarkdownCollapse。
   * 流式追加时重新渲染会重绑，默认展开。
   * @param {HTMLElement} container 笔记容器。
   */
  function bindMarkdownCollapse(container) {
    if (!container) return;
    container.querySelectorAll('.md h2, .md h3').forEach((heading) => {
      heading.classList.add('md-collapsible');
      heading.setAttribute('role', 'button');
      heading.setAttribute('tabindex', '0');
      heading.setAttribute('aria-expanded', 'true');
      const toggle = () => {
        const collapsed = heading.classList.toggle('md-collapsed');
        heading.setAttribute('aria-expanded', String(!collapsed));
        refreshMarkdownCollapse(container);
        scheduleGrowNotesPanel();
      };
      heading.addEventListener('click', toggle);
      heading.addEventListener('keydown', (event) => {
        if (event.key === 'Enter' || event.key === ' ') { event.preventDefault(); toggle(); }
      });
    });
  }

  function renderNote(markdown) {
    // 复制按钮读这里：渲染之后原文仍然是一份完整的 Markdown。
    currentNoteMarkdown = markdown || '';
    const notes = document.getElementById('panelNotes');
    if (notes) {
      notes.innerHTML = markdown
        ? `<div class="md">${renderMarkdown(markdown)}</div>` : '';
      notes.dataset.placeholder = '0';
      bindMarkdownCollapse(notes);
    }
    scheduleGrowNotesPanel();
  }

  /* ------------------------------------------------------ 笔记区高度动画 */

  //: 一帧内多次内容变化只处理一次。

  /**
   * 计算笔记容器的高度并应用。
   *
   * 笔记区在进度卡上面，高度随内容实际高度渐进增长，把进度卡逐步推向底部；
   * 内容高度达到卡片可用高度后封顶并在笔记区内部滚动（卡片有最大高度，
   * 不被内容撑高）。任务完成、进度卡隐藏时笔记区占满整张卡片。
   */
  //: 笔记区是否跟随底部（GPT 式输出）：用户在底部时新内容自动贴底，
  //: 用户主动上翻看旧内容时不拽走；滚回底部后恢复跟随。
  let notesStickToBottom = true;

  function growNotesPanel() {
    growFrame = null;
    const notes = document.getElementById('panelNotes');
    if (!notes) return;
    // 没内容时高度 0 并隐藏，进度卡看着在最上方。
    if (notes.textContent.trim() === '') {
      notes.style.display = 'none';
      notes.style.flex = '0 0 0px';
      notes.style.maxHeight = '0px';
      return;
    }
    notes.style.display = '';
    const stageVisible = stageCard
      && !stageCard.classList.contains('hidden');
    if (!stageVisible) {
      // 进度卡已隐藏：笔记区占满整张卡片，内部滚动、贴底跟随输出。
      notes.style.flex = '1 1 0%';
      notes.style.maxHeight = '';
      if (notesStickToBottom) {
        notes.scrollTop = notes.scrollHeight;
      }
      return;
    }
    // 1) 先按 flex 占满剩余空间，量出「真正可用」的高度：
    //    卡片高度减去页签、进度卡、间距、内边距，比手算稳。
    notes.style.flex = '1 1 0%';
    notes.style.maxHeight = 'none';
    const available = notes.clientHeight;
    // 2) 再放开高度，量内容的自然高度（不受当前裁剪影响）。
    notes.style.flex = '0 0 auto';
    const contentHeight = notes.scrollHeight;
    // 3) 高度 = min(内容高度, 可用高度)：内容少时按实际高度长，
    //    进度卡随笔记区增高被逐步推到底部；内容多时封顶内部滚动。
    notes.style.maxHeight = `${Math.min(contentHeight, available)}px`;
    if (notesStickToBottom) {
      notes.scrollTop = notes.scrollHeight;
    }
  }

  /**
   * 下一帧再量一次。
   *
   * **流式输出每帧都在变**：直接调会持续强制重排，
   * 合并到一帧一次才不卡。
   */
  function scheduleGrowNotesPanel() {
    if (growFrame !== null) return;
    growFrame = requestAnimationFrame(growNotesPanel);
  }

  // 页签切换等页面内脚本也能触发重算（见 templates/video.html）。
  window.pawreadNotesRelayout = scheduleGrowNotesPanel;

  // 窗口大小变化时可用高度也变。
  window.addEventListener('resize', scheduleGrowNotesPanel);

  // 卡片本身的高度变化（左栏变高、窗口变化）要重算。
  // **只观察卡片，不观察笔记容器**：回调里会改容器高度，
  // 观察自己被观察的元素会形成重排循环。
  if (typeof ResizeObserver !== 'undefined') {
    const notesElement = document.getElementById('panelNotes');
    if (notesElement) {
      notesElement.addEventListener('scroll', () => {
        notesStickToBottom = isScrolledToBottom(notesElement);
      }, { passive: true });
    }
    const cardElement = notesElement && notesElement.closest('section');
    if (cardElement) {
      new ResizeObserver(scheduleGrowNotesPanel).observe(cardElement);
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
    const sequence = ++noteLoadSequence;
    const requestedTaskId = watchedTaskId;
    const requestedNoteId = Number(info.note_id) || 0;
    if (!info || !requestedNoteId) {
      // **没有可读笔记时不要用空态盖掉正在流式输出的内容**：
      // 任务条目可能还没有笔记行，但流式增量已经在面板里了。
      if (!hasCurrentNoteChunks()) {
        currentNoteMarkdown = '';
        renderNote('');
      }
      const runningState = requestedTaskId && taskStates[requestedTaskId];
      if (runningState && !['noted', 'failed', 'cancelled', 'paused', 'interrupted']
        .includes(runningState.state || '')) {
        scheduleNotePoll(sequence, requestedTaskId);
      }
      return;
    }
    // 元数据胶囊跟着当前笔记走：创建时间是这份笔记的，不是视频的。
    renderMetaDate((info.notes || []).find(
      (note) => Number(note.id) === requestedNoteId) || null);
    try {
      const response = await fetch(`/api/video-notes/${requestedNoteId}`);
      pawreadLog('note_fetch', { note: requestedNoteId, status: response.status });
      if (sequence !== noteLoadSequence || requestedTaskId !== watchedTaskId
        || requestedNoteId !== Number(info.note_id) || requestedNoteId !== currentNoteId) {
        // 请求过程中用户又切了条目：这次响应已经过期，不能覆盖新条目。
        return;
      }
      if (response.status === 409) {
        // 进行中的任务（同 pawnotes 的 live 轮询）：先画该任务已收到的流式
        // 增量；还没有增量时面板保持空态，不保留上一条笔记（会串语言）。
        // 继续轮询，直到任务完成拿到正文或用户切走。
        currentNoteMarkdown = '';
        renderNote('');
        if (hasCurrentNoteChunks()) paintNoteStream();
        const pollState = requestedTaskId && taskStates[requestedTaskId];
        if (!pollState || !['noted', 'failed', 'cancelled', 'paused', 'interrupted']
          .includes(pollState.state || '')) {
          scheduleNotePoll(sequence, requestedTaskId);
        }
        return;
      }
      if (response.status === 404) {
        // **笔记已不存在**（被重置或删除）：把 id 归零并清空当前面板，
        // 否则每次刷新都继续请求同一个死 id，且面板残留上一条笔记。
        pawreadLog('note_gone', { note: requestedNoteId });
        info.note_id = 0;
        currentNoteId = 0;
        if (!hasCurrentNoteChunks()) renderNote('');
        return;
      }
      if (!response.ok) {
        // 请求失败时保留上一份渲染结果，避免白屏。
        return;
      }
      const markdown = await response.text();
      if (sequence !== noteLoadSequence) return;
      stopNotePoll();
      currentNoteMarkdown = markdown;
      renderNote(markdown);
    } catch (error) {
      if (sequence !== noteLoadSequence) return;
      pawreadLog('note_fetch_error', { message: String(error) });
      if (!hasCurrentNoteChunks()) renderNote('');
    }
  }

  /**
   * 复制文本到剪贴板。
   *
   * **非安全上下文（http、旧浏览器）没有 `navigator.clipboard`**，
   * 这时退回隐藏 textarea + execCommand，而不是静默失败。
   * @param {string} text 要复制的文本。
   * @returns {Promise<boolean>} 是否成功。
   */
  async function copyText(text) {
    if (navigator.clipboard && window.isSecureContext) {
      try {
        await navigator.clipboard.writeText(text);
        return true;
      } catch (error) {
        pawreadLog('clipboard_error', { message: String(error) });
      }
    }
    const area = document.createElement('textarea');
    area.value = text;
    area.setAttribute('readonly', '');
    area.style.position = 'fixed';
    area.style.opacity = '0';
    document.body.appendChild(area);
    area.select();
    let copied = false;
    try {
      copied = document.execCommand('copy');
    } catch (error) {
      pawreadLog('clipboard_fallback_error', { message: String(error) });
    }
    document.body.removeChild(area);
    return copied;
  }

  /**
   * 按钮点击后短暂换成对勾图标，给出明确反馈。
   * @param {HTMLElement} button 按钮。
   * @param {boolean} ok 是否成功。
   */
  function flashButton(button, ok) {
    const icon = button.querySelector('.material-symbols-outlined');
    if (!icon) return;
    const original = icon.textContent;
    icon.textContent = ok ? 'check' : 'error';
    setTimeout(() => { icon.textContent = original; }, 1500);
  }

  //: 复制笔记按钮：复制当前笔记的 Markdown 原文。
  const exportBtn = document.getElementById('exportNoteBtn');
  if (exportBtn) {
    exportBtn.addEventListener('click', async () => {
      // 流式期间还没有服务端文件，用已经收到的块拼出原文。
      const streamed = currentNoteChunksText();
      let text = currentNoteMarkdown || streamed;
      // **切过笔记后内存里可能是空的**：按当前选中的笔记再取一次，
      // 而不是直接报「没有笔记」。
      if (!text.trim() && info.note_id) {
        const response = await fetch(`/api/video-notes/${info.note_id}`);
        if (response.ok) text = await response.text();
      }
      if (!text.trim()) {
        if (typeof toast === 'function') toast(tr('reader.noNote'), true);
        return;
      }
      const ok = await copyText(text);
      flashButton(exportBtn, ok);
      if (typeof toast === 'function') {
        toast(ok ? tr('video.copied') : tr('video.copyFailed'), !ok);
      }
    });
  }

  //: 复制字幕按钮：把全部字幕按「时间戳 文本」逐行复制。
  const copySubtitlesBtn = document.getElementById('copySubtitlesBtn');
  if (copySubtitlesBtn) {
    copySubtitlesBtn.addEventListener('click', async () => {
      if (transcriptSegments.length === 0) {
        if (typeof toast === 'function') toast(tr('video.noSubtitles'), true);
        return;
      }
      const text = transcriptSegments.map((segment) => {
        const start = formatTime(segment.start_ms || 0);
        const end = formatTime(segment.end_ms || 0);
        // 实时消息里的译文字段可能叫 translated_text 或 translation。
        const translation = segment.translated_text || segment.translation;
        const translated = translation ? `\n  ${translation}` : '';
        return `[${start} → ${end}] ${segment.text || ''}${translated}`;
      }).join('\n');
      const ok = await copyText(text);
      flashButton(copySubtitlesBtn, ok);
      if (typeof toast === 'function') {
        toast(ok ? tr('video.copied') : tr('video.copyFailed'), !ok);
      }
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

  function paintNoteStream() {
    noteFrame = null;
    const chunks = chunksForTask(watchedTaskId);
    if (!chunks || !Object.keys(chunks).length) return;
    const notes = document.getElementById('panelNotes');
    if (!notes) return;
    const ordered = Object.keys(chunks).map(Number).sort((a, b) => a - b);
    const html = ordered.map((index) => {
      const body = renderMarkdownStreaming(chunks[index]);
      return `<div class="md" data-stream-chunk="${index}">${body}</div>`;
    }).join('');
    const wasAtBottom = notesStickToBottom || isScrolledToBottom(notes);
    notes.innerHTML = html;
    notes.dataset.placeholder = '0';
    notesStickToBottom = wasAtBottom;
    // 新内容在进度卡上面往上长；跟随底部时自动定位到最新输出（见 growNotesPanel）。
    scheduleGrowNotesPanel();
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
    if (!message || !message.text || !message.task_id) return;
    // **所有任务的增量都按 task_id 存下**：切走的任务在后台继续
    // 生成，增量不能丢；只是面板只画当前 watchedTaskId 那一份。
    const index = Number(message.chunk_index || 0);
    const chunks = noteChunksByTask[message.task_id]
      || (noteChunksByTask[message.task_id] = {});
    chunks[index] = (chunks[index] || '') + message.text;
    if (message.task_id !== watchedTaskId) return;
    if (noteFrame === null) noteFrame = requestAnimationFrame(paintNoteStream);
  }

  if (typeof subscribeJobs === 'function') {
    // 连接（含断线重连）后服务端先推一次全量快照。
    // **必须处理它**：断线期间错过的进度只在快照里有，
    // 丢掉的话重连后进度条会一直停在断线前的位置。
    subscribeJobs((jobs) => {
      const mine = (jobs || []).filter((job) => Number(job.video_id) === Number(info.mysql_id));
      // 全量快照里包含所有语言的任务：每条都要存下来，否则点击
      // 下拉项时没有那一项的进度可以渲染。
      mine.forEach((job) => {
        storeJobState(job);
        syncRunningLangOption(job);
      });
      let selected = mine.find((job) => job.task_id === watchedTaskId);
      if (!selected && !watchedTaskId && mine.length) {
        // 页面刚打开、尚未选中任何任务时默认跟随首条：没有笔记、
        // 任务正在跑时 watchedTaskId 为空，若不绑定，后续增量会
        // 被 onJob 以「不是当前任务」丢弃，Stage 2 永停 0%。
        watchedTaskId = mine[0].task_id;
        currentTaskId = watchedTaskId;
        selected = mine[0];
      }
      if (selected) onJob(selected);
    }, onJob, onTranscript, onNoteDelta);
  }

  // 生成模式的按钮：真实触发 ASR 任务。样例模式下由样例重放接管。
  if (trigger && !useSample) {
    trigger.addEventListener('click', async () => {
      // 这个按钮固定生成中文笔记；字幕提取只是任务内部的共享阶段。
      const noteLanguage = 'zh';
      trigger.disabled = true;
      pawreadLog('chinese_note_click', { video: info.mysql_id,
        language: noteLanguage });
      setStage2(0, tr('video.waiting'));
      setStage3(0, tr('video.waiting'));
      try {
        const response = await fetch(`/api/videos/${info.mysql_id}/transcribe`, {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({ note_language: noteLanguage }),
        });
        const payload = await response.json().catch(() => ({}));
        pawreadLog('chinese_note_response', {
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
        watchedTaskId = payload.task_id || watchedTaskId;
        if (payload.task_id) currentTaskId = payload.task_id;
        // 切到新任务就清掉上一语言的已完成笔记：新任务还没有 note_id，
        // 若不清，面板会残留英文笔记直到中文任务完成。
        if (payload.task_id) {
          currentNoteId = 0;
          info.note_id = 0;
          info.note_language = noteLanguage;
          currentNoteMarkdown = '';
          if (!hasCurrentNoteChunks()) renderNote('');
        }
        // 后端对同一用户同一视频同一语言只保留一个未终结任务：
        // 返回的可能是已有任务，先把它同步进下拉框再提示。
        if (payload.task_id) syncRunningLangOption({
          task_id: payload.task_id,
          video_id: info.mysql_id,
          note_language: noteLanguage,
          state: payload.state || 'pending',
          progress: 0,
          owner_id: (info.user && info.user.id) || 0,
          is_mine: true,
        });
        notifySubmitResult(payload);
      } catch (error) {
        pawreadLog('chinese_note_error', { message: String(error) });
        if (typeof toast === 'function') toast(String(error), true);
        trigger.disabled = false;
      }
    });
  }

  // 固定生成英文笔记。
  // **字幕会被后端复用**：同一视频的字幕只提取一次，换语言只重做
  // 翻译与笔记阶段，不会重跑 ASR。
  const englishBtn = document.getElementById('startEnglishNoteBtn');
  if (englishBtn) {
    englishBtn.addEventListener('click', async () => {
      englishBtn.disabled = true;
      pawreadLog('english_note_click', { video: info.mysql_id,
        language: 'en' });
      try {
        const response = await fetch(`/api/videos/${info.mysql_id}/transcribe`, {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({ note_language: 'en' }),
        });
        const payload = await response.json().catch(() => ({}));
        pawreadLog('english_note_response', {
          status: response.status, task: payload.task_id || '',
          error: payload.error_code || '', video: info.mysql_id,
        });
        if (!response.ok) {
          const text = (window.PawreadI18n && window.PawreadI18n.errorText)
            ? window.PawreadI18n.errorText(payload, response.status)
            : (payload.error_code || `HTTP ${response.status}`);
          if (typeof toast === 'function') toast(text, true);
          return;
        }
        watchedTaskId = payload.task_id || watchedTaskId;
        if (payload.task_id) {
          currentTaskId = payload.task_id;
          currentNoteId = 0;
          info.note_id = 0;
          info.note_language = payload.note_language || 'en';
          currentNoteMarkdown = '';
          if (!hasCurrentNoteChunks()) renderNote('');
          syncRunningLangOption({
            task_id: payload.task_id,
            video_id: info.mysql_id,
            note_language: payload.note_language || 'en',
            state: payload.state || 'pending',
            progress: 0,
            owner_id: (info.user && info.user.id) || 0,
            is_mine: true,
          });
        }
        notifySubmitResult(payload);
      } finally {
        englishBtn.disabled = false;
      }
    });
  }

  renderMetaTask(null);

  // 切换界面语言后，下拉框里的文案（状态、计数）要按新语言重画。
  window.addEventListener('pawread:langchange', () => {
    renderLangOptions();
    syncPauseResumeButton(taskStates[watchedTaskId]);
  });

  /* ------------------------------------------------ 语言与任务版本下拉框 */

  //: 语言代码 -> 下拉框里显示的短名。
  const LANGUAGE_LABELS = {
    cn: '简体中文', zh: '简体中文', en: 'English', ja: '日本語',
    ko: '한국어', de: 'Deutsch', es: 'Español', fr: 'Français',
  };
  const langItems = document.getElementById('langTaskItems');
  const langShort = document.getElementById('langTriggerShort');
  const langStatus = document.getElementById('langTriggerStatus');
  const langRing = document.getElementById('langTriggerRing');
  const langRingArc = document.getElementById('langTriggerRingArc');
  const langTriggerMeta = document.getElementById('langTriggerMeta');
  //: 当前选中的条目 key（笔记 id 或任务 id；空串表示没有可切换的条目）。

  /**
   * 条目的唯一键：有自己的笔记用 `note:<id>`，纯任务用 `task:<id>`。
   * @param {object} note 下拉框条目。
   * @returns {string} 键。
   */
  function entryKey(note) {
    if (note.task_id) return `task:${note.task_id}`;
    return note.id ? `note:${note.id}` : '';
  }

  /**
   * 把一条笔记/任务渲染成下拉框里的一个条目。
   *
   * **进行中的任务也可以点**：切过去只换右栏的笔记内容与头部，
   * 左栏字幕是视频级的共享内容，不随条目切换。
   * @param {object} note 笔记条目（PAWREAD_VIDEO.notes 的一项）。
   * @returns {HTMLElement} 条目按钮。
   */

  /**
   * 条目状态文案（与 pawnotes 页 reader.js 的 versionStatusText 同一套口径）。
   * 运行中带百分比；完成/失败/中止/暂停/中断各显示对应文案，不带百分比；
   * 其余（pending 等）显示等待中。
   * @param {object} note 条目。
   * @returns {string} 状态文案。
   */
  function langStatusText(note) {
    if (!note) return '';
    const percent = Math.max(0, Math.min(100, Number(note.progress) || 0));
    const state = note.state || note.status || '';
    if (note.status === 'running' || ['pending','searching','downloading','verifying','verified','transcribing','noting'].includes(state)) {
      return tr('reader.versionRunning', { percent });
    }
    if (state === 'complete' || state === 'noted' || note.status === 'complete') {
      return tr('reader.versionDone');
    }
    if (state === 'failed' || note.status === 'failed') return tr('reader.versionFailed');
    if (state === 'cancelled' || note.status === 'cancelled') return tr('reader.versionCancelled');
    if (state === 'paused' || note.status === 'paused') return tr('state.paused');
    if (state === 'interrupted' || note.status === 'interrupted') return tr('state.interrupted');
    return tr('reader.versionPending');
  }
  function langIsRunning(note) {
    if (!note) return false;
    const state = note.state || note.status || '';
    return note.status === 'running'
      || ['pending','searching','downloading','verifying','verified','transcribing','noting'].includes(state);
  }

  function buildLangOption(note) {
    const done = note.status === 'complete';
    const running = note.status === 'running';
    const key = entryKey(note);
    const button = document.createElement('button');
    button.type = 'button';
    button.dataset.langOption = key;
    button.dataset.noteId = String(note.id || 0);
    if (note.task_id) button.dataset.taskId = note.task_id;
    const selected = key === entryKey({ id: currentNoteId, task_id: currentTaskId })
      || (Number(note.id) === currentNoteId && !note.task_id);
    const percent = Math.max(0, Math.min(100, Number(note.progress) || 0));
    const languageLabel = LANGUAGE_LABELS[note.language] || note.language;
    const isPublic = note.visibility === 'public';
    const owner = note.is_mine ? tr('reader.versionMine')
      : (note.owner_id ? `#${note.owner_id}` : 'Pawread');
    const time = note.completed_time || note.created_time || '';
    const timeText = time ? String(time).slice(0, 16) : '';

    button.className = 'w-full flex flex-col gap-2 px-3 py-2.5 rounded-xl '
      + 'text-left transition-colors cursor-pointer '
      + (selected ? 'bg-[#fdf2f8]/85' : 'hover:bg-[#faf5ff]/80');
    const statusIcon = running ? ''
      : (done
        ? '<span class="material-symbols-outlined text-[13px] text-emerald-600">check_circle</span>'
        : ((note.state === 'failed' || note.status === 'failed')
          ? '<span class="material-symbols-outlined text-[13px] text-crimson-ink">error</span>'
          : '<span class="material-symbols-outlined text-[13px] text-on-surface-variant">block</span>'));
    const statusHtml = running
      ? `<span class="text-[11.5px] font-semibold text-mauve-accent tabular-nums shrink-0">${tr('reader.versionRunning', { percent })}</span>`
      : `<span class="inline-flex items-center gap-1 text-[11.5px] font-medium text-on-surface tabular-nums shrink-0">${statusIcon}<span>${langStatusText(note)}</span></span>`;
    const progressHtml = running
      ? `<div class="h-1 w-full rounded-full bg-mauve-accent/15 overflow-hidden">
          <div class="h-full rounded-full bg-gradient-to-r from-[#d946ef] to-mauve-accent" style="width:${percent}%"></div>
        </div>`
      : '';
    button.innerHTML = `
      <div class="flex items-center justify-between gap-2 w-full">
        <div class="flex items-center gap-1.5 min-w-0">
          <span class="px-2 py-0.5 rounded-md bg-white text-[11px] font-semibold text-on-surface shadow-[0_1px_2px_rgba(0,0,0,0.05)] shrink-0">${languageLabel}</span>
          <span class="inline-flex items-center gap-0.5 text-[11.5px] text-ink-muted shrink-0">
            <span class="material-symbols-outlined text-[13px]">${isPublic ? 'public' : 'lock'}</span>
            <span>${isPublic ? tr('reader.versionPublic') : tr('reader.versionPrivate')}</span>
          </span>
          <span class="text-ink-muted text-[11px]">·</span>
          <span class="text-[12px] font-semibold text-on-surface shrink-0 truncate">${owner}</span>
        </div>
        ${statusHtml}
      </div>
      ${progressHtml}
      <div class="flex items-center justify-between text-[11px] text-ink-muted w-full">
        <span>${note.is_mine ? tr('reader.versionMyTask') : tr('reader.versionCommunity')} · ${languageLabel}</span>
        <span class="tabular-nums">${timeText}</span>
      </div>`;
    return button;
  }

  /**
   * 用 WS 的任务事件同步下拉框条目。
   *
   * **按任务 id 就地更新**：任务在后台推进、新任务刚创建时页面不会
   */
  function normalizeLang(value) {
    const code = String(value || '').trim().toLowerCase();
    return ['cn', 'zh-cn', 'zh-hans'].includes(code) ? 'zh' : code;
  }

  /**
   * 用 WS / 提交响应同步下拉框。
   *
   * 与后端 `resolve_accessible_video` 同一条规则：只保留当前用户
   * 自己的任务，同视频同语言只有一个条目，进行中的覆盖已完成的。
   * 别人的任务不进入下拉框；字幕仍是视频级共享内容。
   */
  function syncRunningLangOption(job) {
    if (!Array.isArray(info.notes)) return;
    const currentOwner = Number((info.user && info.user.id) || 0);
    const jobOwner = Number(job.owner_id) || 0;
    // 未登录时后端 owner 是 0；已登录时只接受自己的任务。
    if (currentOwner ? jobOwner !== currentOwner : jobOwner !== 0) return;
    const entries = info.notes;
    const language = normalizeLang(job.note_language || job.language);
    if (!language) return;
    const existing = entries.findIndex((note) => normalizeLang(note.language)
      === language && (note.task_id || note.id));
    // 下拉框显示综合进度（overall_progress），跨阶段连续、不回退；
    // 旧快照没有该字段时按后端权重从阶段进度折算。
    let progress = job.overall_progress;
    if (progress == null) {
      const stage3Value = job.stage3_progress;
      const stage2Value = job.stage2_progress || 0;
      if (job.state === 'noted') progress = 100;
      else if (stage3Value != null && (stage3Value >= 100 || stage2Value > 0)) {
        progress = Math.min(99, 60 + Math.floor(39 * stage2Value / 100));
      } else if (stage3Value != null) {
        progress = Math.min(59, 5 + Math.floor(55 * stage3Value / 100));
      } else progress = job.progress;
    }
    progress = Number(progress) || 0;
    // 与创建规则相反：只有取消/删除才让条目从下拉框消失。
    const terminal = ['cancelled', 'unavailable']
      .includes(job.state || '');
    const jobIsComplete = job.state === 'noted';
    const jobIsRunning = !terminal && !jobIsComplete
      && !['paused', 'interrupted', 'failed'].includes(job.state || '');
    const entry = existing >= 0 ? entries[existing] : {
      id: Number(job.note_id || job.video_note_id) || 0,
      language,
      visibility: 'private',
      owner_id: currentOwner,
      is_mine: true,
      contributor_id: currentOwner,
      created_time: '',
      completed_time: '',
    };
    entry.language = language;
    const jobNoteId = Number(job.note_id || job.video_note_id) || 0;
    if (jobNoteId) entry.id = jobNoteId;
    entry.task_id = job.task_id || entry.task_id || '';
    entry.state = job.state || entry.state || '';
    entry.detail_key = job.detail_key || entry.detail_key || '';
    entry.is_mine = true;
    entry.status = jobIsComplete ? 'complete'
      : (jobIsRunning ? 'running' : (job.state || entry.status || 'pending'));
    entry.progress = jobIsComplete ? 100 : progress;
    if (existing < 0) entries.unshift(entry);
    renderLangOptions();
  }

  /**
   * 重绘下拉条目并同步触发器上的语言/状态。
   */
  function renderLangOptions() {
    const notes = Array.isArray(info.notes) ? info.notes : [];
    const countLabel = document.getElementById('langTaskCount');
    if (countLabel) {
      countLabel.textContent = tr('reader.versionsAvailable',
        { count: notes.length });
    }
    if (langItems) {
      langItems.innerHTML = '';
      if (notes.length === 0) {
        const empty = document.createElement('p');
        empty.className = 'px-3 py-4 text-[12px] text-ink-muted';
        empty.textContent = tr('reader.versionNoVersions');
        langItems.appendChild(empty);
      } else {
        notes.forEach((note) => langItems.appendChild(buildLangOption(note)));
      }
    }
    const current = notes.find((note) => note.task_id
      && note.task_id === currentTaskId)
      || notes.find((note) => Number(note.id) === currentNoteId)
      || notes[0] || null;
    if (langShort) {
      langShort.textContent = current
        ? (LANGUAGE_LABELS[current.language] || current.language)
        : tr('video.noNotes');
    }
    // 与 pawnotes 页一致：仅运行中显示圆环+百分比；完成/暂停/取消等隐藏整块状态区。
    const runningNow = langIsRunning(current);
    if (langTriggerMeta) {
      langTriggerMeta.classList.toggle('hidden', !runningNow);
      langTriggerMeta.classList.toggle('contents', runningNow);
    }
    if (langStatus) {
      langStatus.textContent = runningNow ? langStatusText(current) : '';
    }
    if (langRing) langRing.classList.toggle('hidden', !runningNow);
    if (langRingArc && runningNow) {
      const percent = Math.max(0, Math.min(100, Number(current.progress) || 0));
      langRingArc.setAttribute('stroke-dashoffset', String(37.7 * (1 - percent / 100)));
    }
    if (typeof window.pawreadBindLangOptions === 'function') {
      window.pawreadBindLangOptions();
    }
  }

  /**
   * 切换到某一版笔记/任务。
   *
   * **只换右栏**：笔记 Markdown、Notes 头部（语言与状态）。
   * 左栏字幕属于视频的转录，切换任务时保持不动。
   * @param {number} noteId 笔记 id（0 表示纯任务）。
   * @param {HTMLElement} optionButton 被点的条目。
   * @param {string} taskId 任务 id（纯任务条目才有）。
   */
  window.pawreadSelectNote = function (noteId, optionButton, taskId) {
    currentNoteId = Number(noteId) || 0;
    currentTaskId = taskId || '';
    const note = (info.notes || []).find((entry) => {
      if (taskId && entry.task_id === taskId) return true;
      if (taskId) return false;
      // 没有 task_id 的纯笔记条目按 note id 精确匹配。
      return !entry.task_id && Number(entry.id) === currentNoteId;
    });
    // **切到任务条目时以任务的笔记为准**：没有笔记时清空 note_id，
    // 否则会接着去拉上一个条目的笔记，甚至是一个已删除的 id。
    info.note_id = note && note.id ? Number(note.id) : 0;
    if (note) info.note_language = note.language;
    // **进度卡只跟随选中的任务**：纯笔记条目没有 task_id 时也要
    // 停止跟随旧任务，不能让别的任务的 WS 消息覆盖当前条目。
    watchedTaskId = taskId || (note && note.task_id) || '';
    stopNotePoll();
    // 切换只换面板数据源：旧任务的流式内容保留在 noteChunksByTask，
    // 切回时重画；目标任务若有已收增量先画出来，loadNote 的 409
    // 分支会保持同一份内容，不白屏、不串话。
    if (noteFrame !== null && typeof cancelAnimationFrame === 'function') {
      cancelAnimationFrame(noteFrame);
    }
    noteFrame = null;
    currentNoteMarkdown = '';
    if (hasCurrentNoteChunks()) {
      if (noteFrame === null) noteFrame = requestAnimationFrame(paintNoteStream);
    } else {
      // 没有该条目的流式增量：立刻清空右栏，别残留上一条语言的笔记；
      // 已保存笔记由下面的 loadNote 按选中条目拉到后渲染。
      renderNote('');
    }
    // 选中任务后立即展示该任务自己的进度，不等下一条 WebSocket 消息。
    renderTaskProgress(taskStates[watchedTaskId]);
    // 已保存笔记在 loadNote 成功后替换；运行中任务没有已保存笔记时
    // 面板保持空态，等流式增量到达，不要显示上一条的笔记。
    if (optionButton) optionButton.blur();
    renderLangOptions();
    loadNote();
  };

  renderLangOptions();

  /* ---------------------------------------------- 临时：暂停/恢复按钮 */

  if (pauseResumeBtn) {
    pauseResumeBtn.addEventListener('click', async () => {
      const taskId = watchedTaskId;
      const action = pauseResumeBtn.dataset.action || '';
      if (!taskId || pauseResumeBtn.disabled) return;
      if (action !== 'pause' && action !== 'resume') return;
      pauseResumeBtn.disabled = true;
      pawreadLog('video_task_pause_resume_click', {
        task: taskId, action, video: info.mysql_id,
      });
      // 后端没有 /pause 接口：暂停走 /cancel（写 Redis 取消标记 + 取消在途 LLM），
      // 恢复走 /resume。拼错路径会直接 404，任务不会停。
      const endpoint = action === 'pause' ? 'cancel' : 'resume';
      try {
        const response = await fetch(`/api/jobs/${encodeURIComponent(taskId)}/${endpoint}`, {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: '{}',
        });
        const payload = await response.json().catch(() => ({}));
        pawreadLog('video_task_pause_resume_response', {
          status: response.status, task: payload.task_id || taskId,
          error: payload.error_code || '', action,
        });
        if (!response.ok) {
          const text = (window.PawreadI18n && window.PawreadI18n.errorText)
            ? window.PawreadI18n.errorText(payload, response.status)
            : (payload.error_code || `HTTP ${response.status}`);
          if (typeof toast === 'function') toast(text, true);
          syncPauseResumeButton(taskStates[taskId]);
          return;
        }
        if (typeof toast === 'function') {
          toast(tr(action === 'pause' ? 'video.taskPaused' : 'video.taskResumed'));
        }
        // 状态最终以 WS 广播为准；这里先按动作乐观切换，避免按钮文案停在旧动作。
        const current = taskStates[taskId] || {};
        syncPauseResumeButton({
          ...current,
          task_id: taskId,
          state: action === 'pause' ? 'paused' : 'pending',
        });
      } catch (error) {
        pawreadLog('video_task_pause_resume_error', { message: String(error) });
        if (typeof toast === 'function') toast(String(error), true);
        syncPauseResumeButton(taskStates[taskId]);
      }
    });
  }

  /* ---------------------------------------------- 临时：还原任务状态按钮 */

  const resetBtn = document.getElementById('resetVideoStateBtn');
  if (resetBtn) {
    resetBtn.addEventListener('click', async () => {
      if (resetBtn.disabled) return;
      resetBtn.disabled = true;
      pawreadLog('video_state_reset_click', { video: info.mysql_id });
      try {
        const response = await fetch(
          `/api/videos/${info.mysql_id}/reset-state`, { method: 'POST' });
        const payload = await response.json().catch(() => ({}));
        pawreadLog('video_state_reset_response', {
          status: response.status, video: info.mysql_id,
          error: payload.error_code || '',
        });
        if (!response.ok) {
          if (typeof toast === 'function') {
            toast(payload.error_code || `HTTP ${response.status}`, true);
          }
          return;
        }
        if (typeof toast === 'function') toast(tr('video.resetDone'));
        // 服务端已经删掉任务和笔记；先清掉本页缓存，避免 reload 前
        // 旧的 WebSocket 状态又把「running」画回来。
        watchedTaskId = '';
        currentTaskId = '';
        syncPauseResumeButton(null);
        currentNoteId = 0;
        info.notes = [];
        info.note_id = 0;
        clearNoteChunks();
        Object.keys(taskStates).forEach((key) => delete taskStates[key]);
        lastJobState = '';
        stage2Value = 0;
        stage3Value = 0;
        if (typeof renderLangOptions === 'function') renderLangOptions();
        if (typeof renderNote === 'function') renderNote('');
        setStage2(0, tr('video.waiting'));
        setStage3(0, tr('video.waiting'));
        setTimeout(() => location.reload(), 600);
      } finally {
        resetBtn.disabled = false;
      }
    });
  }

  // 所有依赖（cards、activeCard 等）都已初始化，这里再做首次同步。
  syncProgress();
  loadNote();
  // 已有字幕全量补渲染一次，之后靠 WS 增量追加。
  loadTranscript();
})();
