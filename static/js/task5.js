/* task5 首页：输入 + 文件上传 + 任务卡列表
 *
 * 职责：
 *  - 输入区：书名文本 + 本地文件（拖拽 / 选择）
 *  - 提交：一个「生成笔记」按钮，自己分辨走书名还是走文件
 *  - 任务列表：真实后端任务，WebSocket 推进状态
 *
 * **样式全部在 templates/task5.html 里** —— 这个文件只管行为。
 * 页面结构照抄 task5.html 的 markup，状态样式表见 STATE_STYLE。
 *
 * 依赖：/static/js/common.js（api / esc / toast / subscribeJobs）
 *      /static/js/i18n.js（window.PawreadI18n）
 */

(function () {
  'use strict';

  const T = window.PawreadI18n;
  const t = T.t;

  /* ---------------------------------------------------------- 常量 */

  /** 允许的文件扩展名 —— 与后端 pawread/web/upload.py 的
   * `ALLOWED_EXTENSIONS` 一致。 */
  const ALLOWED_EXTENSIONS = ['.pdf', '.epub', '.txt', '.text', '.md', '.mp4', '.mov', '.webm', '.mkv', '.avi', '.m4v'];

  /** 视频扩展名 —— 与后端 `VIDEO_EXTENSIONS` 一致，任务卡据此分流三段进度。 */
  const VIDEO_EXTENSIONS = ['.mp4', '.mov', '.webm', '.mkv', '.avi', '.m4v'];

  /** 书籍单文件大小上限。200 MB —— 与后端 `MAX_UPLOAD_BYTES` 一致。 */
  const MAX_FILE_BYTES = 200 * 1024 * 1024;

  /** 视频单文件大小上限。500 MB —— 与后端 `MAX_VIDEO_UPLOAD_BYTES` 一致。 */
  const MAX_VIDEO_FILE_BYTES = 500 * 1024 * 1024;

  /** 按扩展名取单文件上限：视频 500 MB，书籍 200 MB。 */
  function maxBytesForFile(file) {
    const name = (file && file.name || '').toLowerCase();
    const dot = name.lastIndexOf('.');
    const suffix = dot >= 0 ? name.slice(dot) : '';
    return VIDEO_EXTENSIONS.indexOf(suffix) >= 0 ? MAX_VIDEO_FILE_BYTES : MAX_FILE_BYTES;
  }

  /** 一次最多上传的文件数 —— 与后端 `MAX_UPLOAD_FILES` 一致。 */
  const MAX_FILES = 10;

  /** 分片大小。20 MB —— 与后端 `SLICE_BYTES` 一致。 */
  const SLICE_BYTES = 20 * 1024 * 1024;

  /** 一次最多提交多少本书 —— 与后端 `MAX_BATCH` 一致。 */
  const MAX_BATCH = 100;

  /* ---------------------------------------------------------- 状态样式 */

  /** 状态 → 图标、状态胶囊、圆点颜色、所属筛选分组。
   *
   * 分组名与模板里的 `data-filter` 一致：
   * `recent` / `active` / `available` / `noted` / `error` / `all`。 */
  const STATE_STYLE = {
    pending: {
      icon: 'schedule', group: 'active',
      pill: 'bg-[#fdf2f8] border-pink-200 text-[#9d5b74]', dot: 'bg-[#9d5b74]',
    },
    uploading: {
      icon: 'cloud_upload', group: 'active',
      pill: 'bg-[#fdf2f8] border-pink-200 text-[#9d5b74]', dot: 'bg-[#9d5b74]',
    },
    searching: {
      icon: 'manage_search', group: 'active',
      pill: 'bg-[#fdf2f8] border-pink-200 text-[#9d5b74]', dot: 'bg-[#9d5b74]',
    },
    downloading: {
      icon: 'download', group: 'active',
      pill: 'bg-[#fdf2f8] border-pink-200 text-[#9d5b74]', dot: 'bg-[#9d5b74]',
    },
    verifying: {
      icon: 'fact_check', group: 'active',
      pill: 'bg-[#fdf2f8] border-pink-200 text-[#9d5b74]', dot: 'bg-[#9d5b74]',
    },
    verified: {
      icon: 'verified', group: 'active',
      pill: 'bg-[#fdf2f8] border-pink-200 text-[#9d5b74]', dot: 'bg-[#9d5b74]',
    },
    transcribing: {
      icon: 'subtitles', group: 'active',
      pill: 'bg-[#fdf2f8] border-pink-200 text-[#9d5b74]', dot: 'bg-[#9d5b74]',
    },
    transcribed: {
      icon: 'subtitles', group: 'active',
      pill: 'bg-[#fdf2f8] border-pink-200 text-[#9d5b74]', dot: 'bg-[#9d5b74]',
    },
    noting: {
      icon: 'auto_stories', group: 'active',
      pill: 'bg-[#fdf2f8] border-pink-200 text-[#9d5b74]', dot: 'bg-[#9d5b74]',
    },
    available: {
      icon: 'auto_awesome', group: 'available',
      pill: 'bg-amber-50 border-amber-200 text-amber-700', dot: 'bg-amber-500',
    },
    noted: {
      icon: 'task_alt', group: 'noted',
      pill: 'bg-emerald-50 border-emerald-200 text-emerald-700', dot: 'bg-emerald-600',
    },
    unavailable: {
      icon: 'block', group: 'error',
      pill: 'bg-surface-container-high text-on-surface-variant', dot: 'bg-outline',
    },
    failed: {
      icon: 'restart_alt', group: 'error',
      pill: 'bg-surface-container-high text-on-surface-variant', dot: 'bg-outline',
    },
    cancelled: {
      icon: 'pause_circle', group: 'error',
      pill: 'bg-surface-container-high text-on-surface-variant', dot: 'bg-outline',
    },
    paused: {
      icon: 'pause_circle', group: 'error',
      pill: 'bg-surface-container-high text-on-surface-variant', dot: 'bg-outline',
    },
    interrupted: {
      icon: 'cloud_off', group: 'error',
      pill: 'bg-surface-container-high text-on-surface-variant', dot: 'bg-outline',
    },
  };

  /** 笔记生成阶段的状态 —— 这些状态下第二段进度条才有意义。 */
  const NOTE_STATES = ['noting', 'noted'];

  /** 已经走到获取资源完成的状态 —— 第一段进度条走满。 */
  const ACQUIRE_DONE_STATES = ['verified', 'noting', 'noted', 'available'];

  /**
   * 来源名 → 翻译键。
   *
   * **后端写的是中文来源名** —— 卡片要按界面语言显示。
   * 只有这两种是固定文案，其余是各下载站的名字，原样显示。
   */
  const SOURCE_LABEL_KEYS = {
    '用户上传': 'job.source.userUpload',
    '本地已有': 'job.source.localExisting',
  };

  /* ---------------------------------------------------------- DOM */

  const dropBox = document.getElementById('ingestDropBox');
  const dropOverlay = document.getElementById('dropOverlay');
  const fileListEl = document.getElementById('attachedFileList');
  const fileInput = document.getElementById('uploadFileInput');
  const triggerBtn = document.getElementById('uploadTriggerBtn');
  const titleInput = document.getElementById('titleInput');
  const visibilityBtn = document.getElementById('visibilityBtn');
  const visibilityIcon = document.getElementById('visibilityIcon');
  const visibilityLabel = document.getElementById('visibilityLabel');
  const langSelect = document.getElementById('uploadLanguage');
  const submitBtn = document.getElementById('submitBtn');
  const countHint = document.getElementById('countHint');
  const taskList = document.getElementById('taskList');
  const taskSection = document.getElementById('taskSection');

  /** 是否已登录：未登录不发起提交（后端同样返回 401）。 */
  function isLoggedIn() {
    return Boolean(window.PAWREAD_CURRENT_USER_ID
      || (taskSection && taskSection.dataset.currentUserId)
      || document.getElementById('userMenuButton'));
  }
  const taskCountBadge = document.getElementById('taskCountBadge');
  const filterStrip = document.getElementById('filterStrip');
  const langDropdown = document.getElementById('langDropdown');
  const langTriggerBtn = document.getElementById('langTriggerBtn');
  const langSelectedLabel = document.getElementById('langSelectedLabel');
  const langChevron = document.getElementById('langChevron');
  const langMenu = document.getElementById('langMenu');
  const langOptionsEl = document.getElementById('langOptions');
  const noteModeDropdown = document.getElementById('noteModeDropdown');
  const noteModeTriggerBtn = document.getElementById('noteModeTriggerBtn');
  const noteModeMenu = document.getElementById('noteModeMenu');
  const noteModeInput = document.getElementById('noteModeInput');
  const noteModeSelectedLabel = document.getElementById('noteModeSelectedLabel');

  // 顶栏的「界面语言」下拉框 —— 与输入区的「笔记语言」是两回事。
  const headerLangDropdown = document.getElementById('headerLangDropdown');
  const headerLangTrigger = document.getElementById('headerLangTrigger');
  const headerLangFlag = document.getElementById('headerLangFlag');
  const headerLangLabel = document.getElementById('headerLangLabel');
  const headerLangChevron = document.getElementById('headerLangChevron');
  const headerLangMenu = document.getElementById('headerLangMenu');
  const headerLangOptions = document.getElementById('headerLangOptions');

  /** 界面语言的国旗 SVG。 */
  const HEADER_LANG_FLAGS = {
    cn: '<svg viewBox="0 0 24 18" class="w-full h-full"><rect width="24" height="18" fill="#DE2910"/><polygon points="4.5,2.2 5.1,4 7,4 5.5,5.1 6,6.9 4.5,5.8 3,6.9 3.5,5.1 2,4 3.9,4" fill="#FFDE00"/><circle cx="8.8" cy="2.1" r="0.6" fill="#FFDE00"/><circle cx="10.2" cy="3.6" r="0.6" fill="#FFDE00"/><circle cx="10.2" cy="5.6" r="0.6" fill="#FFDE00"/><circle cx="8.8" cy="7.1" r="0.6" fill="#FFDE00"/></svg>',
    en: '<svg viewBox="0 0 24 18" class="w-full h-full"><rect width="24" height="18" fill="#FFFFFF"/><rect width="24" height="2" y="0" fill="#B22234"/><rect width="24" height="2" y="4" fill="#B22234"/><rect width="24" height="2" y="8" fill="#B22234"/><rect width="24" height="2" y="12" fill="#B22234"/><rect width="24" height="2" y="16" fill="#B22234"/><rect width="11" height="10" fill="#3C3B6E"/></svg>',
    es: '<svg viewBox="0 0 24 18" class="w-full h-full"><rect width="24" height="18" fill="#AA151B"/><rect width="24" height="9" y="4.5" fill="#F1BF00"/></svg>',
    de: '<svg viewBox="0 0 24 18" class="w-full h-full"><rect width="24" height="6" y="0" fill="#000000"/><rect width="24" height="6" y="6" fill="#DD0000"/><rect width="24" height="6" y="12" fill="#FFCE00"/></svg>',
    ja: '<svg viewBox="0 0 24 18" class="w-full h-full"><rect width="24" height="18" fill="#FFFFFF"/><circle cx="12" cy="9" r="5" fill="#BC002D"/></svg>',
    ko: '<svg viewBox="0 0 24 18" class="w-full h-full"><rect width="24" height="18" fill="#FFFFFF"/><circle cx="12" cy="9" r="4.5" fill="#CD2E3A"/><path d="M7.5 9a4.5 4.5 0 0 0 9 0 2.25 2.25 0 0 1-4.5 0 2.25 2.25 0 0 0-4.5 0z" fill="#0047A0"/></svg>',
    fr: '<svg viewBox="0 0 24 18" class="w-full h-full"><rect width="8" height="18" x="0" fill="#002395"/><rect width="8" height="18" x="8" fill="#FFFFFF"/><rect width="8" height="18" x="16" fill="#ED2939"/></svg>',
  };

  /** 界面语言的可选项。 */
  const HEADER_LANGS = [
    { value: 'cn', flag: HEADER_LANG_FLAGS.cn, label: '简体中文' },
    { value: 'en', flag: HEADER_LANG_FLAGS.en, label: 'English' },
    { value: 'es', flag: HEADER_LANG_FLAGS.es, label: 'Español' },
    { value: 'de', flag: HEADER_LANG_FLAGS.de, label: 'Deutsch' },
    { value: 'ja', flag: HEADER_LANG_FLAGS.ja, label: '日本語' },
    { value: 'ko', flag: HEADER_LANG_FLAGS.ko, label: '한국어' },
    { value: 'fr', flag: HEADER_LANG_FLAGS.fr, label: 'Français' },
  ];

  /** 当前界面语言 —— 跟着页面的 i18n 语言走。 */
  let currentHeaderLang = T.getLang();

  /* ---------------------------------------------------------- 状态 */

  /** 待上传的文件列表。每个文件一项，用户可以在提交前移除。 */
  let pendingFiles = [];

  /** 后端任务表：task_id → 任务字典。 */
  const tasks = new Map();

  /** 「最近任务」的时间窗：48 小时（毫秒）。 */
  const RECENT_WINDOW_MS = 48 * 60 * 60 * 1000;

  /** 还没真正结束、藏掉会让用户错过待办的状态分组。 */
  const UNFINISHED_GROUPS = ['active', 'available'];

  /** 当前筛选分组。默认看最近任务，不把历史任务一直堆在首页。 */
  let currentFilter = 'recent';

  /** 上传是否正在跑 —— 防止重复点。 */
  let uploading = false;

  /**
   * 正在重新上传的任务 id —— 空字符串表示不是重传。
   *
   * **用户点「手动上传」时记住是哪一个任务** —— 选完文件后
   * 要把文件挂回这个任务，而不是新建一个任务。新建的话同一本书
   * 在列表里会有两张卡片，用户不知道该点哪一张。
   */
  let reuploadTaskId = '';

  /* ---------------------------------------------------------- 工具 */

  /** HTML 转义。 */
  function esc(text) {
    const div = document.createElement('div');
    div.textContent = text == null ? '' : String(text);
    return div.innerHTML;
  }

  /** 字节数显示成人看得懂的单位。 */
  function fmtBytes(bytes) {
    const n = Number(bytes) || 0;
    if (!n) return 'N/A';
    if (n < 1024) return `${n} B`;
    if (n < 1024 * 1024) return `${Math.round(n / 1024)} KB`;
    return `${(n / 1024 / 1024).toFixed(1)} MB`;
  }

  /**
   * 时间戳 → 「Dec 04, 2025 • 05:40 PM UTC」。
   *
   * **日期与时间按当前界面语言格式化** —— 用 `Intl` 的
   * `zh-CN` / `ja-JP` / `ko-KR` 等区域，
   * 数字与月份名会跟着界面语言走。
   *
   * @param {number} stamp Unix 时间戳（秒）。
   * @returns {string} 本地化的时间文本。
   */
  function fmtTime(stamp) {
    if (!stamp) return '';
    const d = new Date(Number(stamp) * 1000);
    if (Number.isNaN(d.getTime())) return '';
    // 界面语言代码 → `Intl` 区域代码。
    const localeMap = {
      cn: 'zh-CN', en: 'en-US', es: 'es-ES', de: 'de-DE',
      ja: 'ja-JP', ko: 'ko-KR', fr: 'fr-FR',
    };
    const locale = localeMap[T.getLang()] || 'en-US';
    const date = d.toLocaleDateString(locale, {
      month: 'short', day: '2-digit', year: 'numeric', timeZone: 'UTC',
    });
    const time = d.toLocaleTimeString(locale, {
      hour: '2-digit', minute: '2-digit', timeZone: 'UTC',
    });
    return `${date} • ${time} UTC`;
  }

  /** 笔记语言代码 → 可读名称。 */
  function langLabel(code) {
    const found = LANG_ITEMS.find((item) => item.value === code);
    return found ? found.label : (code || '');
  }

  /**
   * 笔记语言代码 → 当前界面语言的译名。
   *
   * **与 `langLabel` 分开**：`langLabel` 是下拉框里的语言自称
   * （「Deutsch」永远是 Deutsch），提示语里要的是界面语言的说法
   * （英文界面写「German」）。没有译名时退回代码本身。
   *
   * @param {string} code 语言代码，如 `de`。
   * @returns {string} 译名。
   */
  function langNameTranslated(code) {
    if (!code) return '';
    const key = `noteLang.${code}`;
    const text = t(key);
    return text === key ? code : text;
  }

  /**
   * 重复任务的提示 —— 一条一个，说清是哪本书、哪种语言。
   *
   * **不用「{n} 个文件已存在同语言任务」这种汇总话术**：
   * 用户需要知道具体是哪本书被跳过，才有下一步可做。
   *
   * @param {Array<{title: string, note_language: string}>} skipped 后端跳过的条目。
   */
  function reportDuplicateTasks(skipped) {
    (skipped || []).forEach((entry) => {
      toast(t('t5.toastDuplicateTask', {
        title: entry.title || '',
        lang: langNameTranslated(entry.note_language),
      }), true);
    });
  }

  /**
   * 来源标签 → 可读名称。
   *
   * **后端写的是中文来源名** —— 「用户上传」「本地已有」，
   * 还有各个下载站的名字。已知的两种走 i18n，
   * 其余（站点名）原样显示。
   *
   * @param {string} source 来源名。
   * @returns {string} 可读名称。
   */
  function sourceLabel(source) {
    if (!source) return '';
    const key = SOURCE_LABEL_KEYS[source];
    return key ? t(key) : source;
  }

  /* ---------------------------------------------------------- 文件校验 */

  /**
   * 校验一个文件能不能传。
   *
   * @param {File} file 浏览器选中的文件。
   * @returns {string} 空字符串表示没问题；否则是错误原因。
   */
  function validateFile(file) {
    const name = file.name || '';
    const dot = name.lastIndexOf('.');
    const suffix = dot >= 0 ? name.slice(dot).toLowerCase() : '';
    if (ALLOWED_EXTENSIONS.indexOf(suffix) < 0) {
      return t('t5.toastBadType', { name: name, type: suffix || 'N/A' });
    }
    if (!file.size) {
      return t('t5.toastEmptyFile', { name: name });
    }
    const limit = maxBytesForFile(file);
    if (file.size > limit) {
      return t('t5.toastTooLarge', {
        name: name, max: Math.round(limit / 1024 / 1024),
      });
    }
    return '';
  }

  /* ---------------------------------------------------------- 文件列表 */

  /** 更新底部计数。 */
  function updateCount() {
    const len = titleInput.value.trim().length;
    const parts = [];
    if (pendingFiles.length) {
      parts.push(t('t5.countFiles', { n: pendingFiles.length }));
    }
    if (len) parts.push(t('t5.countChars', { n: len }));
    countHint.textContent = parts.length ? parts.join(' · ') : '0';
  }

  /** 渲染待上传文件列表。 */
  function renderFiles() {
    if (!pendingFiles.length) {
      fileListEl.classList.add('hidden');
      fileListEl.innerHTML = '';
      updateCount();
      return;
    }
    fileListEl.classList.remove('hidden');
    fileListEl.innerHTML = pendingFiles.map((f) => `
      <div class="inline-flex items-center gap-2 pl-2.5 pr-1.5 py-1 rounded-full bg-white border border-pink-100 text-on-surface shadow-[0_1px_4px_rgba(0,0,0,0.03)] max-w-full">
        <span class="material-symbols-outlined text-[15px] text-[#9d5b74] shrink-0">description</span>
        <span class="font-label-sm text-label-sm font-semibold truncate max-w-[180px]">${esc(f.name)}</span>
        <span class="px-1.5 py-0.5 rounded bg-pink-50 text-[#9d5b74] font-mono text-[10px] font-semibold uppercase shrink-0">${esc(f.ext)}</span>
        <span class="font-label-sm text-[11px] text-neutral-400 tabular-nums shrink-0">${esc(fmtBytes(f.size))}</span>
        <button type="button" data-remove="${esc(f.id)}" title="${esc(t('t5.removeFile'))}"
                class="w-5 h-5 rounded-full hover:bg-pink-50 flex items-center justify-center text-neutral-400 hover:text-neutral-800 transition-colors cursor-pointer">
          <span class="material-symbols-outlined text-[14px]">close</span>
        </button>
      </div>`).join('');
    updateCount();
  }

  /** 把一批文件加进待上传列表。 */
  function addFiles(fileList) {
    const incoming = Array.from(fileList || []);
    if (!incoming.length) return;

    const errors = [];
    incoming.forEach((file) => {
      const reason = validateFile(file);
      if (reason) {
        errors.push(reason);
        return;
      }
      // 同一个文件不重复加。
      const duplicated = pendingFiles.some(
        (item) => item.name === file.name && item.size === file.size);
      if (duplicated) {
        errors.push(t('t5.toastDuplicate', { name: file.name }));
        return;
      }
      const dot = file.name.lastIndexOf('.');
      pendingFiles.push({
        id: 'f-' + Math.random().toString(36).slice(2, 8),
        file: file,
        name: file.name,
        size: file.size,
        ext: (dot >= 0 ? file.name.slice(dot + 1) : 'FILE').toUpperCase(),
      });
    });

    if (pendingFiles.length > MAX_FILES) {
      pendingFiles = pendingFiles.slice(0, MAX_FILES);
      errors.push(t('t5.toastTooMany', { max: MAX_FILES }));
    }

    renderFiles();
    if (errors.length) toast(errors.join(t('common.listSep')), true);
  }

  /* ---------------------------------------------------------- 语言下拉 */

  /**
   * 笔记语言下拉的可选项。
   *
   * **只保留效果验证过的语言** —— 2026-12-08 用
   * `reader/generate_note.txt` 跑过多语言对比测试，7 种语言全部
   * 按目标语言输出、零判 SKIP。
   *
   * **与后端 `SUPPORTED_NOTE_LANGUAGES` 一致** ——
   * 用户选不到的语言不该被后端接受。
   *
   * 界面语言（读界面用什么语言）仍然是 7 种，
   * 只有「笔记用什么语言写」这一项收窄。
   */
  const LANG_ITEMS = [
    { value: '', label: '' },          // 标签在渲染时按当前语言填
    { value: 'zh', label: '中文（简体）' },
    { value: 'en', label: 'English' },
    { value: 'es', label: 'Español' },
    { value: 'de', label: 'Deutsch' },
    { value: 'ja', label: '日本語' },
    { value: 'ko', label: '한국어' },
    { value: 'fr', label: 'Français' },
  ];

  /**
   * 语言下拉里的「自动语言」选项文案 —— 跟着界面语言走。
   *
   * **文案取自 i18n 表的 `t5.langAuto`** —— 界面语言支持 7 种，
   * i18n 表里 7 种语言都有这一条。少一个语言，
   * 切到那种语言时下拉里就会显示 `undefined`。
   */
  const AUTO_LANG_LABEL_KEY = 't5.langAuto';

  /** 画语言选项。 */
  function renderLangOptions() {
    const cur = langSelect.value;
    langOptionsEl.innerHTML = LANG_ITEMS.map((item) => {
      const active = item.value === cur;
      const label = item.value === '' ? t(AUTO_LANG_LABEL_KEY) : item.label;
      return `
        <button type="button" role="option" aria-selected="${active}" data-lang-val="${item.value}" data-lang-label="${esc(label)}"
          class="w-full px-2.5 py-1.5 rounded-xl text-left font-label-sm text-[12.5px] flex items-center justify-between gap-2 transition-colors cursor-pointer ${active ? 'bg-pink-50/90 text-[#9d5b74] font-semibold' : 'text-neutral-700 hover:bg-pink-50/50 hover:text-neutral-900'}">
          <span>${esc(label)}</span>
          ${active ? '<span class="material-symbols-outlined text-[15px] text-[#9d5b74]">check</span>' : ''}
        </button>`;
    }).join('');
  }

  /**
   * 把「笔记语言」按钮上的文字同步成当前选中的语言。
   *
   * **按钮文字与隐藏域必须一致** —— 隐藏域的值是真正
   * 提交给后端的 `note_language`，按钮上显示的是给人看的。
   * 两者不一致的话，用户以为选的是英文，实际发出去的是中文。
   */
  function syncLangLabel() {
    const current = langOptionsEl.querySelector(
      `[data-lang-val="${langSelect.value}"]`);
    if (current) {
      langSelectedLabel.textContent = current.getAttribute('data-lang-label');
    }
  }

  /** 开合语言菜单。 */
  function setLangMenuOpen(open) {
    langMenu.classList.toggle('hidden', !open);
    langTriggerBtn.setAttribute('aria-expanded', open ? 'true' : 'false');
    langChevron.style.transform = open ? 'rotate(180deg)' : 'rotate(0deg)';
    langTriggerBtn.classList.toggle('border-pink-300', open);
    langTriggerBtn.classList.toggle('bg-white', open);
  }

  /* ------------------------------------------- 顶栏界面语言（带国旗） */

  /** 渲染顶栏界面语言选项。 */
  function renderHeaderLangOptions() {
    headerLangOptions.innerHTML = HEADER_LANGS.map((item) => {
      const active = item.value === currentHeaderLang;
      return `
        <button type="button" role="option" aria-selected="${active}" data-hlang-val="${item.value}"
          class="w-full px-2.5 py-1.5 rounded-xl text-left font-label-sm text-[12.5px] flex items-center justify-between gap-2 transition-colors cursor-pointer ${active ? 'bg-pink-50/90 text-[#9d5b74] font-semibold' : 'text-neutral-700 hover:bg-pink-50/50 hover:text-neutral-900'}">
          <span class="inline-flex items-center gap-2.5">
            <span class="inline-flex items-center justify-center w-4 h-3 rounded-[2px] overflow-hidden ring-1 ring-black/10 shrink-0">${item.flag}</span>
            <span>${esc(item.label)}</span>
          </span>
          ${active ? '<span class="material-symbols-outlined text-[15px] text-[#9d5b74]">check</span>' : ''}
        </button>`;
    }).join('');
  }

  /** 开合顶栏界面语言菜单。 */
  function setHeaderLangMenuOpen(open) {
    headerLangMenu.classList.toggle('hidden', !open);
    headerLangTrigger.setAttribute('aria-expanded', open ? 'true' : 'false');
    headerLangChevron.style.transform = open ? 'rotate(180deg)' : 'rotate(0deg)';
    headerLangTrigger.classList.toggle('border-pink-300', open);
    headerLangTrigger.classList.toggle('bg-white', open);
  }

  /** 把顶栏的语言按钮同步成页面当前的界面语言。 */
  function syncHeaderLang() {
    currentHeaderLang = T.getLang();
    const found = HEADER_LANGS.find((item) => item.value === currentHeaderLang);
    if (found) {
      headerLangFlag.innerHTML = found.flag;
      headerLangLabel.textContent = found.label;
    }
    renderHeaderLangOptions();
  }

  /* ---------------------------------------------------------- 任务渲染 */

  /**
   * 任务的说明文字 —— 按当前界面语言渲染。
   *
   * **后端给的是「翻译键 + 参数」** —— 它不该写死中文文案，
   * 否则切语言后卡片还是中文。翻译键找不到时退回后端的中文原文。
   *
   * **翻译键缺失时按状态兜底** —— 早于翻译键机制写入的
   * 历史任务，Redis 里没有 `detail_key`，只剩中文原文。
   * 那时用 `stateDetail.<状态>` 这组键兜底，
   * 这样旧任务切语言也不会露出中文。
   *
   * @param {object} job 任务。
   * @param {string} key 翻译键。
   * @param {object} params 插值参数。
   * @param {string} fallback 后端给的中文原文。
   * @returns {string} 说明文字。
   */
  function resolveDetail(key, params, fallback, state) {
    // 旧任务的中文 {reason} 参数不直接展示 —— 重新按代码本地化。
    if (key === 'job.detail.noNotesWithReason' && params
        && /[\u4e00-\u9fff]/.test(String(params.reason || ''))) {
      const m = String(params.reason).match(/(\d+)\s*\u5b57\u7b26/);
      if (m) return t('job.detail.noNotesTooShort', { chars: m[1] });
      return t('job.detail.noNotes') || fallback || '';
    }
    if (!key) {
      // 没有翻译键 —— 先按状态兜底，再退回后端原文。
      const byState = state ? t('stateDetail.' + state) : '';
      if (byState) return byState;
      return fallback || '';
    }
    if (key === 'job.detail.uploadFailed' && params) {
      const code = params.reason_code || params.reason || '';
      if (code && !/[\u4e00-\u9fff]/.test(String(code))) {
        const reasonText = t('error.' + code);
        if (reasonText && reasonText !== 'error.' + code) {
          return t('job.detail.uploadFailed', { reason: reasonText }) || reasonText;
        }
      }
      return t('error.4009') || fallback || '';
    }
    const translated = t(key, params || {});
    return translated || fallback || '';
  }

  /** 阶段的详情文字 —— 折叠区第一段用。
   *
   * **阶段一与阶段二的说明文字要分开** —— 阶段一说的是
   * 「下载并校验通过」，阶段二说的是「正在处理第 7/30 块」。
   * 共用一个字段的话，两段文字会一模一样。
   *
   * @param {object} job 任务。
   * @returns {string} 说明文字。
   */
  function stage1Text(job) {
    return resolveDetail(job.stage1_detail_key, job.stage1_detail_params,
                         job.stage1_detail || job.detail || '', job.state);
  }

  /** 任务的笔记阶段文字 —— 折叠区第二段用。
   *
   * @param {object} job 任务。
   * @returns {string} 说明文字。
   */
  function stage2Text(job) {
    if (job.stage2_detail_key) {
      return resolveDetail(job.stage2_detail_key, job.stage2_detail_params,
                           job.stage2_detail || '', job.state);
    }
    if (job.state === 'noted') {
      return t('t5.noteDone', { id: job.note_id || 'N/A' });
    }
    if (job.state === 'available') {
      return t('t5.noteWaitingConfirm');
    }
    if (job.state === 'cancelled' || job.state === 'paused' ||
        job.state === 'interrupted') {
      return t('t5.noteCancelled');
    }
    if (job.state === 'noting') {
      return resolveDetail(job.detail_key, job.detail_params, job.detail || '',
                           job.state);
    }
    return '';
  }

  /** 第一段进度（获取资源）的百分比。
   *
   * **中止不是清零** —— 阶段一已经拿到的书还在，
   * 进度条要停在它停下的地方。
   *
   * @param {object} job 任务。
   * @returns {number} 0-100。
   */
  function stage1Percent(job) {
    if (typeof job.stage1_progress === 'number') {
      return job.stage1_progress;
    }
    if (ACQUIRE_DONE_STATES.indexOf(job.state) >= 0) return 100;
    return Number(job.progress) || 0;
  }

  /** 第二段进度（生成笔记）的百分比。
   *
   * @param {object} job 任务。
   * @returns {number} 0-100。
   */
  function stage2Percent(job) {
    if (typeof job.stage2_progress === 'number') {
      return job.stage2_progress;
    }
    if (job.state === 'noted') return 100;
    if (job.state === 'noting') return Number(job.progress) || 0;
    return 0;
  }

  /** 是否是视频任务 —— `video_id` 是权威信号；老任务没有它时看扩展名兜底。 */
  function isVideoJob(job) {
    if (job.video_id) return true;
    const name = String(job.upload_filename || job.title || '').toLowerCase();
    const dot = name.lastIndexOf('.');
    return dot >= 0 && VIDEO_EXTENSIONS.indexOf(name.slice(dot)) >= 0;
  }

  /** 字幕阶段（视频任务中间段，内部 `stage3_progress`）的百分比。 */
  function stage3Percent(job) {
    if (typeof job.stage3_progress === 'number') return job.stage3_progress;
    if (job.state === 'transcribed' || job.state === 'noting' || job.state === 'noted') return 100;
    if (job.state === 'transcribing') return Number(job.overall_progress || job.progress) || 0;
    return 0;
  }

  /** 字幕阶段说明文字。 */
  function stage3Text(job) {
    if (job.stage3_detail_key) {
      return resolveDetail(job.stage3_detail_key, job.stage3_detail_params,
                           job.stage3_detail || '', job.state);
    }
    return '';
  }

  /** 笔记下载地址 —— 视频笔记与书籍笔记是两张表、两个接口。 */
  function noteDownloadHref(job) {
    if (isVideoJob(job) && (job.video_note_id || job.note_id)) {
      return `/api/video-notes/${encodeURIComponent(job.video_note_id || job.note_id)}?download=1`;
    }
    return job.note_id ? `/api/download/note/${encodeURIComponent(job.note_id)}` : '';
  }

  /** 状态胶囊。 */
  function renderPill(state) {
    const s = STATE_STYLE[state] || STATE_STYLE.pending;
    return `<span class="pill ${s.pill}"><span class="w-1.5 h-1.5 rounded-full ${s.dot}"></span>${esc(t('state.' + state) || state)}</span>`;
  }

  /**
   * 卡片头部的动作按钮。
   *
   * 每个按钮对应后端一个真实接口：
   *  - 中止 → `/api/jobs/<id>/cancel`
   *  - 继续 → `/api/jobs/<id>/resume`
   *  - 删除 → `/api/jobs/<id>/delete`
   *  - 确认使用 → `/api/jobs/<id>/confirm`
   *  - 手动上传 → 前端打开文件选择框
   *  - 重试 → `/api/jobs/<id>/resume`（失败的���务重新入队）
   */
  function renderHeaderActions(job) {
    const s = job.state;
    const id = esc(job.task_id);
    const title = esc(displayTitle(job.title));
    const btns = [];

    if (['uploading', 'searching', 'downloading', 'verifying', 'transcribing', 'noting'].indexOf(s) >= 0) {
      // ★ 上传中断待续传的任务 —— 给「继续上传」。
      // ★ 浏览器刷新后拿不到 `File` 对象（它不跨页面存活），
      // ★ 所以还是要用户重新选一次文件；但服务端按 `task_id`
      // ★ 记得已收到哪几片，只补缺的那几片。
      if (s === 'uploading' && job.detail_key === 'job.detail.uploadIncomplete') {
        btns.push(`<button type="button" data-action="manual-upload" data-id="${id}" data-title="${title}" class="px-3.5 py-1.5 rounded-full bg-obsidian text-white hover:bg-[#1f2937] text-[12px] font-semibold shadow-sm transition-all cursor-pointer">${esc(t('t5.actionContinueUpload'))}</button>`);
      }
      btns.push(`<button type="button" data-action="cancel" data-id="${id}" data-title="${title}" class="px-3 py-1.5 rounded-full text-on-surface-variant hover:text-on-surface hover:bg-surface-container-low text-[12px] font-semibold transition-all cursor-pointer">${esc(t('t5.actionCancel'))}</button>`);
    } else if (s === 'paused' || s === 'interrupted' || s === 'cancelled') {
      btns.push(`<button type="button" data-action="resume" data-id="${id}" data-title="${title}" class="px-3.5 py-1.5 rounded-full bg-obsidian text-white hover:bg-[#1f2937] text-[12px] font-semibold shadow-sm transition-all cursor-pointer">${esc(t('t5.actionResume'))}</button>`);
    } else if (s === 'available') {
      btns.push(`<button type="button" data-action="confirm" data-id="${id}" data-title="${title}" class="px-3.5 py-1.5 rounded-full bg-obsidian text-white hover:bg-[#1f2937] text-[12px] font-semibold shadow-sm transition-all cursor-pointer">${esc(t('t5.actionConfirmUse'))}</button>`);
    } else if (s === 'unavailable' || s === 'failed') {
      // ★ 只有上传来源的任务才给「手动上传」——
      // ★ 检索失败的任务传文件跟它没关系，重新传也挂不回去
      // ★ （后端按来源判定），给了按钮只会让用户白忙一场。
      if (job.origin === 'upload') {
        btns.push(`<button type="button" data-action="manual-upload" data-id="${id}" data-title="${title}" class="px-3 py-1.5 rounded-full text-on-surface-variant hover:text-rose-accent hover:bg-rose-soft text-[12px] font-semibold transition-all cursor-pointer">${esc(t('t5.actionManualUpload'))}</button>`);
      }
      btns.push(`<button type="button" data-action="retry" data-id="${id}" data-title="${title}" class="px-3.5 py-1.5 rounded-full bg-obsidian text-white hover:bg-[#1f2937] text-[12px] font-semibold shadow-sm transition-all cursor-pointer">${esc(t('t5.actionRetry'))}</button>`);
    } else if (s === 'noted') {
      if (isVideoJob(job) && job.video_id) {
        const vhref = `/videonotes/${encodeURIComponent(job.video_id)}${job.task_id ? `?task_id=${encodeURIComponent(job.task_id)}` : ''}`;
        btns.push(`<a href="${vhref}" class="px-4 py-1.5 rounded-full bg-obsidian text-white hover:bg-[#1f2937] text-[12px] font-semibold shadow-sm transition-all flex items-center gap-1 cursor-pointer"><span>${esc(t('t5.actionViewNote'))}</span><span class="material-symbols-outlined text-[14px]">north_east</span></a>`);
      }
      // **优先用 `book_id`** —— `book_slug` 是旧字段，书名不同写法
      // 会生成同一个 slug，两条 book 的链接无法区分，打开的是
      // 哪一本要靠后端打分猜。`book_id` 是主键，指向确定。
      const slug = job.book_id ? String(job.book_id) : (job.book_slug || '');
      if (slug && !isVideoJob(job)) {
        // 带上 task_id —— 阅读页据此直接显示这条任务的版本，
        // 而不是按语言猜一个。
        const href = `/pawnotes/${encodeURIComponent(slug)}${job.task_id ? `?task_id=${encodeURIComponent(job.task_id)}` : ''}`;
        btns.push(`<a href="${href}" class="px-4 py-1.5 rounded-full bg-obsidian text-white hover:bg-[#1f2937] text-[12px] font-semibold shadow-sm transition-all flex items-center gap-1 cursor-pointer"><span>${esc(t('t5.actionViewNote'))}</span><span class="material-symbols-outlined text-[14px]">north_east</span></a>`);
      }
      const dlHref = noteDownloadHref(job);
      if (dlHref) {
        btns.push(`<a href="${dlHref}" class="px-3 py-1.5 rounded-full text-on-surface-variant hover:text-on-surface hover:bg-surface-container-low text-[12px] font-semibold transition-all cursor-pointer">${esc(t('t5.actionDownloadNote'))}</a>`);
      }
    }

    btns.push(`<button type="button" data-action="delete" data-id="${id}" data-title="${title}" title="${esc(t('t5.actionDelete'))}" class="w-8 h-8 rounded-full text-on-surface-variant/60 hover:text-crimson-ink hover:bg-crimson-soft flex items-center justify-center transition-colors cursor-pointer"><span class="material-symbols-outlined text-[17px]">delete_outline</span></button>`);
    btns.push(`<button type="button" data-toggle-card="${id}" title="${esc(t('t5.actionToggle'))}" class="w-8 h-8 rounded-full bg-rose-soft/80 hover:bg-rose-soft flex items-center justify-center text-on-surface transition-colors cursor-pointer"><span class="task-chevron material-symbols-outlined text-[18px]">keyboard_arrow_down</span></button>`);
    return btns.join('');
  }

  /**
   * 卡片右下角的「查看笔记」按钮。
   *
   * **生成中也能点** —— 用户想看到已经写出来的部分，
   * 阅读页会显示流式更新的笔记与进度。
   *
   * @param {object} job 任务。
   * @returns {string} 按钮 HTML；没有 `book_id` 时返回空字符串。
   */
  function renderViewNoteButton(job) {
    if (isVideoJob(job) && job.video_id) {
      const vhref = `/videonotes/${encodeURIComponent(job.video_id)}${job.task_id ? `?task_id=${encodeURIComponent(job.task_id)}` : ''}`;
      return `
      <div class="flex justify-end pt-1">
        <a href="${vhref}" class="inline-flex items-center gap-1.5 px-4 py-1.5 rounded-full bg-obsidian text-white hover:bg-[#1f2937] text-[12px] font-semibold shadow-sm transition-all cursor-pointer">
          <span>${esc(t('t5.actionViewNote'))}</span>
          <span class="material-symbols-outlined text-[14px]">north_east</span>
        </a>
      </div>`;
    }
    // 优先 `book_id` —— slug 不唯一，两条 book 可能生成同一个链接。
    const slug = job.book_id ? String(job.book_id) : (job.book_slug || '');
    if (!slug) return '';
    // 带上 task_id —— 阅读页据此直接显示这条任务的版本。
    const href = `/pawnotes/${encodeURIComponent(slug)}${job.task_id ? `?task_id=${encodeURIComponent(job.task_id)}` : ''}`;
    return `
      <div class="flex justify-end pt-1">
        <a href="${href}" class="inline-flex items-center gap-1.5 px-4 py-1.5 rounded-full bg-obsidian text-white hover:bg-[#1f2937] text-[12px] font-semibold shadow-sm transition-all cursor-pointer">
          <span>${esc(t('t5.actionViewNote'))}</span>
          <span class="material-symbols-outlined text-[14px]">north_east</span>
        </a>
      </div>`;
  }

  /** 渲染一张任务卡。 */
  function renderCard(job) {
    const s = STATE_STYLE[job.state] || STATE_STYLE.pending;
    const shortId = String(job.task_id || '').slice(0, 12);
    // 来源前面不加分隔点，与 jobcard 保持一致。
    const sourcePart = job.source
      ? `<span class="flex items-center gap-0.5"><span class="material-symbols-outlined text-[14px]">lock</span>${esc(sourceLabel(job.source))}</span>`
      : '';
    const noteLang = job.note_language || '';
    const open = job.isOpen ? ' is-open' : '';
    const percent = Number(job.overall_progress || job.progress) || 0;
    const stage1 = stage1Percent(job);
    const stage2 = stage2Percent(job);
    const stage3 = stage3Percent(job);
    const s1 = stage1Text(job);
    const s2 = stage2Text(job);
    const s3 = stage3Text(job);
    const isVideo = isVideoJob(job);
    const stageBar = (label, val, text, barClass, pctClass) => `
            <div class="flex flex-col gap-1.5">
              <div class="flex items-center justify-between gap-2">
                <span class="text-[13px] font-semibold text-on-surface">${esc(label)}</span>
                <span class="text-[12px] font-semibold ${pctClass} tabular-nums">${val}%</span>
              </div>
              <div class="w-full h-1 rounded-full bg-surface-container-low overflow-hidden">
                <div class="h-full rounded-full ${barClass} transition-all" style="width:${val}%"></div>
              </div>
              ${text ? `<p class="text-[13px] text-on-surface-variant leading-relaxed mt-0.5">${esc(text)}</p>` : ''}
            </div>`;

    return `
    <div class="task-card order-card rounded-lg bg-surface-container-lowest/80 backdrop-blur-2xl border border-pink-100/80 shadow-[0_12px_32px_-8px_rgba(244,162,140,0.08)] hover:shadow-[0_18px_40px_-10px_rgba(244,162,140,0.16)] transition-all flex flex-col group${open}" data-task-id="${esc(job.task_id)}">
      <div class="flex items-start gap-space-md flex-wrap sm:flex-nowrap p-space-lg pb-space-md">
        <div class="w-12 h-12 rounded-full bg-pink-100/70 border border-pink-200/60 flex items-center justify-center shrink-0 text-[#9d5b74] group-hover:scale-105 transition-transform">
          <span class="material-symbols-outlined text-[24px]">${s.icon}</span>
        </div>
        <div class="flex flex-col min-w-0 flex-1 gap-1">
          <div class="flex items-center gap-space-xs min-w-0">
            <span class="font-headline-sm text-headline-sm text-on-surface font-semibold min-w-[10rem] max-w-[22rem] flex-1 basis-0 truncate" title="${esc(displayTitle(job.title))}">${esc(displayTitle(job.title))}</span>
            ${job.author ? `<span class="px-space-xs py-0.5 rounded-full bg-pink-50 border border-pink-200/80 text-[#9d5b74] font-label-sm text-label-sm font-semibold shrink-0">${esc(job.author)}</span>` : ''}
            ${renderPill(job.state)}
          </div>
          <div class="flex items-center gap-space-sm text-on-surface-variant font-label-md text-label-md flex-wrap">
            <span class="font-mono text-[#9d5b74] font-medium">${esc(shortId)}</span><span>•</span><span>${esc(t('t5.noteLangShort', { lang: langLabel(noteLang) || noteLang }))}</span>${job.created_at ? `<span>•</span><span>${esc(fmtTime(job.created_at))}</span>` : ''}${sourcePart}
          </div>
          <div class="font-body-md text-body-md text-on-surface-variant mt-0.5">${esc(resolveDetail(job.detail_key, job.detail_params, job.detail || job.error || '', job.state))}</div>
        </div>
        <div class="flex items-center justify-between sm:justify-end gap-3 shrink-0">
          <div class="flex items-center gap-2.5 min-w-[96px]">
            <div class="w-16 h-1 rounded-full bg-surface-container-high/70 overflow-hidden">
              <div class="h-full rounded-full bg-[#db2777] transition-all" style="width:${percent}%"></div>
            </div>
            <span class="text-[12px] font-semibold text-on-surface tabular-nums w-9 text-right">${percent}%</span>
          </div>
          <div class="flex items-center gap-1">${renderHeaderActions(job)}</div>
        </div>
      </div>

      <div class="task-drawer">
        <div>
          <div class="px-5 pb-5 pt-3 border-t border-pink-100/50 flex flex-col gap-4">
            ${isVideo ? stageBar(t('video.stageUpload'), stage1, s1, 'bg-gradient-to-r from-[#f472b6] to-[#c084fc]', 'text-rose-accent')
              : stageBar(t('t5.stageAcquire'), stage1, s1, 'bg-gradient-to-r from-[#f472b6] to-[#c084fc]', 'text-rose-accent')}

            ${isVideo ? `<div class="pt-3 border-t border-purple-100/50">${stageBar(t('video.stageTranscribe'), stage3, s3, 'bg-gradient-to-r from-[#c084fc] to-[#818cf8]', 'text-violet-accent')}</div>` : ''}

            <div class="pt-3 border-t border-purple-100/50">
              ${stageBar(isVideo ? t('video.stageNote') : t('t5.stageNote'), stage2, s2, 'bg-obsidian', 'text-violet-accent')}
            </div>

            ${renderViewNoteButton(job)}
          </div>
        </div>
      </div>
    </div>`;
  }

  /** 任务属于哪个筛选分组。 */
  function groupOf(job) {
    return (STATE_STYLE[job.state] || STATE_STYLE.pending).group;
  }

  /**
   * 判断任务是否属于「最近任务」：48 小时内创建；仍在处理或待确认的老任务不隐藏。
   *
   * @param {object} job 任务。
   * @param {number} nowMs 当前时间（毫秒）。
   * @returns {boolean} 是否计入最近任务。
   */
  function isRecentTask(job, nowMs) {
    if (UNFINISHED_GROUPS.indexOf(groupOf(job)) >= 0) return true;
    const createdMs = Number(job.created_at) * 1000;
    if (!createdMs) return true;
    return nowMs - createdMs <= RECENT_WINDOW_MS;
  }

  /** 统计各筛选分组的任务数。 */
  function countGroups() {
    const nowMs = Date.now();
    const counts = { all: tasks.size, recent: 0, active: 0, available: 0, noted: 0, error: 0 };
    tasks.forEach((job) => {
      const group = groupOf(job);
      if (counts[group] !== undefined) counts[group] += 1;
      if (isRecentTask(job, nowMs)) counts.recent += 1;
    });
    return counts;
  }

  /** 渲染任务列表。
   *
   * **没有任务就不渲染整个任务区** —— 标题、汇总条、卡片列表
   * 一起隐藏。任务区只在真的有任务时出现（任何状态都算，
   * 失败与已中止的任务也算任务）。
   */
  function renderTaskList() {
    if (!window.PAWREAD_CURRENT_USER_ID
      && !(taskSection && taskSection.dataset.currentUserId)
      && !document.getElementById('userMenuButton')) {
      if (taskSection) taskSection.classList.add('hidden');
      if (taskList) taskList.innerHTML = '';
      return;
    }
    const counts = countGroups();

    // 一个任务都没有 —— 整个任务区不渲染。
    if (!counts.all) {
      if (taskSection) taskSection.classList.add('hidden');
      taskList.innerHTML = '';
      return;
    }
    if (taskSection) taskSection.classList.remove('hidden');

    document.getElementById('countRecent').textContent = String(counts.recent);
    document.getElementById('countActive').textContent = String(counts.active);
    document.getElementById('countAvailable').textContent = String(counts.available);
    document.getElementById('countNoted').textContent = String(counts.noted);
    document.getElementById('countError').textContent = String(counts.error);
    document.getElementById('countAll').textContent = String(counts.all);
    taskCountBadge.textContent = String(counts.all);

    // 最新创建的任务排最上面；创建时间缺失时按原插入顺序靠后排。
    const allJobs = Array.from(tasks.values()).sort((a, b) => {
      const aTime = Number(a.created_at) || 0;
      const bTime = Number(b.created_at) || 0;
      return bTime - aTime;
    });
    const nowMs = Date.now();
    let visible;
    if (currentFilter === 'all') {
      visible = allJobs;
    } else if (currentFilter === 'recent') {
      visible = allJobs.filter((job) => isRecentTask(job, nowMs));
    } else {
      visible = allJobs.filter((job) => groupOf(job) === currentFilter);
    }

    // 筛选后没有匹配的任务 —— 只留空态提示，不恢复整个任务区。
    if (!visible.length) {
      taskList.innerHTML = `
        <div class="p-space-lg rounded-lg bg-surface-container-lowest/80 backdrop-blur-2xl border border-pink-100/80 shadow-[0_12px_32px_-8px_rgba(244,162,140,0.08)]">
          <div class="text-center py-space-xl">
            <div class="w-12 h-12 mx-auto rounded-full bg-pink-50 border border-pink-200/60 flex items-center justify-center mb-space-md">
              <span class="material-symbols-outlined text-outline text-[24px]">inbox</span>
            </div>
            <div class="font-headline-sm text-headline-sm text-on-surface">${esc(t('t5.empty'))}</div>
            <div class="font-body-md text-body-md text-on-surface-variant mt-1">${esc(t('t5.emptyHint'))}</div>
          </div>
        </div>`;
      return;
    }

    taskList.innerHTML = visible.map(renderCard).join('');
  }

  /** 处理单个任务更新。
   *
   * ★ 只在状态或进度真的变了的时候记 —— 每块的进度推送都记的话，
   * ★ 一本书十几分钟能刷几百条，日志会被冲掉。
   *
   * @param {object} job 任务。
   * @returns {void}
   */
  function upsert(job) {
    if (!job || !job.task_id) return;
    if (job.detail_key === 'job.detail.freeQuotaExhausted'
        && window.PawreadWelcome && typeof window.PawreadWelcome.showOutOfTokenModal === 'function') {
      window.PawreadWelcome.showOutOfTokenModal();
    }
    const previous = tasks.get(job.task_id);
    // 保留用户手动展开/收起的状态。
    if (previous) job.isOpen = previous.isOpen;
    tasks.set(job.task_id, job);
    // ★ 状态变了才记 —— 中止之后卡片还显示「正在处理」的问题，
    // ★ 靠这条日志能看出前端收到的最后一个状态是什么。
    if (!previous || previous.state !== job.state
        || previous.stage2_progress !== job.stage2_progress
        || previous.stage3_progress !== job.stage3_progress
        || previous.progress !== job.progress
        || previous.overall_progress !== job.overall_progress) {
      pawreadLog('task_upsert', {
        task: job.task_id,
        state: job.state,
        prev_state: previous ? previous.state : 'null',
        progress: job.progress,
        stage1: job.stage1_progress,
        stage2: job.stage2_progress,
        stage2_detail: job.stage2_detail,
      });
    }
    renderTaskList();
  }

  /** 处理全量快照。
   *
   * @param {Array} list 任务列表。
   * @returns {void}
   */
  function replaceAll(list) {
    tasks.clear();
    (list || []).forEach((job) => {
      if (job && job.task_id) tasks.set(job.task_id, job);
    });
    pawreadLog('task_snapshot', { count: tasks.size });
    renderTaskList();
  }

  /* ---------------------------------------------------------- 提交 */

  /** 解析输入框里的书名 —— 每行一本。 */
  function parseTitles() {
    return titleInput.value
      .split('\n')
      .map((line) => line.trim())
      .filter((line) => line.length > 0);
  }

  /** 当前可见性。 */
  function currentVisibility() {
    return visibilityBtn.getAttribute('data-value') === 'public' ? 'public' : 'private';
  }

  /** 当前笔记详细程度；隐藏字段由下拉框写入。 */
  function currentNoteDepth() {
    return noteModeInput && noteModeInput.value === 'full' ? 'full' : 'key';
  }

  /** 提交书名 —— 走后端检索流程。 */
  async function submitTitles(titles) {
    const payload = await api('/api/ingest', {
      method: 'POST',
      body: {
        titles: titles,
        note_language: langSelect.value || '',
        note_depth: currentNoteDepth(),
        visibility: currentVisibility(),
      },
    });
    (payload.jobs || []).forEach(upsert);
    reportDuplicateTasks(payload.skipped);
    if ((payload.jobs || []).length) {
      toast(t('t5.toastSubmitted', { n: payload.jobs.length }));
    }
    titleInput.value = '';
    updateCount();
  }

  /**
   * 上传一个文件 —— 分片逐片传。
   *
   * 断点续传靠 `init` 返回的 `received_slices`：已经收到的片直接跳过。
   *
   * @param {object} item 待上传文件项，含 `file` 与 `taskId`。
   * @returns {Promise<boolean>} 是否成功。
   */
  async function uploadFile(item) {
    const file = item.file;

    let info;
    const initStarted = Date.now();
    try {
      info = await api('/api/upload/init', {
        method: 'POST',
        body: {
          filename: file.name,
          file_bytes: file.size,
          task_id: item.taskId,
        },
      });
    } catch (e) {
      await reportUploadFailed(item, e);
      return false;
    }
    pawreadLog('upload_init', { task: item.taskId, file: file.name,
      bytes: file.size, ms: Date.now() - initStarted,
      upload_id: info.upload_id, total_slices: info.total_slices });

    const sliceBytes = info.slice_bytes || SLICE_BYTES;
    const totalSlices = info.total_slices || 1;
    const received = new Set(info.received_slices || []);
    const uploadStarted = Date.now();

    for (let index = 0; index < totalSlices; index += 1) {
      if (received.has(index)) continue;
      const start = index * sliceBytes;
      const end = Math.min(file.size, start + sliceBytes);
      try {
        await api(`/api/upload/chunk?upload_id=${encodeURIComponent(info.upload_id)}&slice_index=${index}`, {
          method: 'POST',
          body: file.slice(start, end),
          raw: true,
        });
      } catch (e) {
        await reportUploadFailed(item, e);
        return false;
      }
    }
    pawreadLog('upload_slices_done', { task: item.taskId,
      upload_id: info.upload_id, total_slices: totalSlices,
      skipped: received.size, ms: Date.now() - uploadStarted });

    // 合并分片 —— 文件挂到任务上，由 worker 接着生成笔记。
    const completeStarted = Date.now();
    try {
      await api('/api/upload/complete', {
        method: 'POST',
        body: {
          upload_id: info.upload_id,
          visibility: currentVisibility(),
          note_language: langSelect.value || '',
          note_depth: currentNoteDepth(),
        },
      });
      pawreadLog('upload_complete', { task: item.taskId,
        upload_id: info.upload_id, ms: Date.now() - completeStarted });
      return true;
    } catch (e) {
      await reportUploadFailed(item, e);
      return false;
    }
  }

  /**
   * 重新上传一个文件到**已有的任务**。
   *
   * **挂回原任务，不新建任务** —— 用户点「手动上传」时选的文件
   * 是给那个任务补的。新建任务的话，同一本书在列表里会有两张
   * 卡片，用户不知道该点哪一张。
   *
   * **分片可能还在** —— 后端按 `task_id` 反查上传登记，
   * 找到活的就续用，`init` 会把已收到的分片原样返回，
   * 这里只补缺的那几片。
   *
   * @param {string} taskId 要重传的任务 id。
   * @param {File} file 用户选的文件。
   * @returns {Promise<void>} 无。
   */
  async function startReupload(taskId, file) {
    const reason = validateFile(file);
    if (reason) {
      toast(reason, true);
      return;
    }
    const item = { file: file, name: file.name, size: file.size, taskId: taskId };
    const ok = await uploadFile(item);
    // ★ 用完就清 —— 下次再选文件时不该再挂到这个任务上。
    reuploadTaskId = '';
    if (ok) {
      toast(t('t5.toastReuploadDone'));
    } else {
      toast(t('t5.toastUploadFailed', { reason: file.name }), true);
    }
  }

  /** 把上传失败标到任务上。 */
  async function reportUploadFailed(item, reason) {
    if (!item.taskId) return;
    try {
      await api(`/api/tasks/${encodeURIComponent(item.taskId)}/upload-failed`, {
        method: 'POST',
        body: { reason: (reason && reason.errorCode) || 'uploadFailed' },
      });
    } catch (e) {
      // 标不上去也不影响用户看到任务上的失败状态。
    }
  }

  /**
   * 走一遍完整上传流程：建任务 → 分片上传 → 合并。
   *
   * **任务先建** —— 用户点「生成笔记」的那一刻任务就出现在列表里，
   * 状态是「上传中」。上传失败能标到任务上。
   */
  async function submitFiles() {
    const items = pendingFiles.map((f) => ({
      file: f.file,
      name: f.name,
      size: f.size,
      taskId: '',
    }));

    let created;
    try {
      created = await api('/api/tasks/upload', {
        method: 'POST',
        body: {
          files: items.map((item) => ({
            filename: item.name,
            file_bytes: item.size,
          })),
          visibility: currentVisibility(),
          note_language: langSelect.value || '',
          note_depth: currentNoteDepth(),
        },
      });
    } catch (e) {
      toast(t('t5.toastUploadFailed', { reason: e.message }), true);
      return;
    }

    // 有重复时后端只给部分文件建任务，所以按文件名对应，
    // 不能按下标 —— 否则后面的任务 id 会错位挂到别的文件上。
    (created.tasks || []).forEach((task) => {
      const item = items.find((entry) => entry.name === task.upload_filename);
      if (item) item.taskId = task.task_id;
    });
    // 任务已经建好了 —— 立刻出现在列表里。
    (created.tasks || []).forEach(upsert);
    // 已有的重复任务不重传，从这一批里去掉。
    const toUpload = items.filter((item) => item.taskId);
    const skippedItems = items.filter((item) => !item.taskId);

    const results = await Promise.all(toUpload.map(uploadFile));
    const failed = results.filter((ok) => !ok).length;
    const total = items.length;

    pendingFiles = [];
    renderFiles();

    if (failed) {
      toast(t('t5.toastUploadPartial', { done: total - failed, total: total }), true);
    } else if (skippedItems.length) {
      // 有文件因为同书同语言已有任务被跳过 —— 逐条说明是哪本书。
      reportDuplicateTasks(skippedItems.map((item) => ({
        title: item.name.replace(/\.[^.]+$/, ''),
        note_language: langSelect.value || '',
      })));
    } else {
      toast(t('t5.toastUploadAllDone', { total: total }));
    }
  }

  /** 提交按钮的总入口 —— 自己分辨走哪条路。 */
  async function handleSubmit() {
    if (uploading) return;

    const titles = parseTitles();
    const hasFiles = pendingFiles.length > 0;

    if (!titles.length && !hasFiles) {
      toast(t('t5.toastNeedInput'), true);
      return;
    }

    if (!isLoggedIn()) {
      if (window.PawreadWelcome && typeof window.PawreadWelcome.handleLoginRequired === 'function') {
        window.PawreadWelcome.handleLoginRequired({
          kind: 'book_generate', source: 'home_submit'
        });
        return;
      }
      toast(t('error.1001'), true);
      return;
    }

    // 书名与文件只能选一种 —— 让用户先去掉另一个。
    if (titles.length && hasFiles) {
      toast(t('t5.toastConflict'), true);
      return;
    }

    if (titles.length > MAX_BATCH) {
      toast(t('ingest.maxBooks'), true);
      return;
    }

    submitBtn.disabled = true;
    try {
      if (hasFiles) {
        uploading = true;
        await submitFiles();
        uploading = false;
      } else {
        await submitTitles(titles);
      }
    } catch (e) {
      toast(e.message, true);
    } finally {
      uploading = false;
      submitBtn.disabled = false;
      updateCount();
    }
  }

  /* ---------------------------------------------------------- 任务动作 */

  /**
   * 打后端接口并把返回的错误抛出来。
   *
   * ★ 每次动作都要记 —— 「点了中止没反应」这个问题，
   * ★ 只有在确认请求真的发出去了、发出去了多久、
   * ★ 后端返回了什么之后，才能分辨是前端没发还是后端没处理。
   *
   * @param {string} taskId 任务 id。
   * @param {string} action 动作名。
   * @param {object} [body] 请求体。
   * @returns {Promise<any>} 后端返回。
   */
  async function postJobAction(taskId, action, body) {
    const started = Date.now();
    pawreadLog('job_action_start', { task: taskId, action });
    try {
      const result = await api(`/api/jobs/${encodeURIComponent(taskId)}/${action}`, {
        method: 'POST',
        body: body || {},
      });
      pawreadLog('job_action_done', { task: taskId, action,
        ms: Date.now() - started, ok: true });
      return result;
    } catch (e) {
      pawreadLog('job_action_failed', { task: taskId, action,
        ms: Date.now() - started, ok: false,
        error: String(e && e.message || e) });
      throw e;
    }
  }


  /* ---------------------------------------------------------- 事件绑定 */

  // 输入与文件。
  titleInput.addEventListener('input', updateCount);
  triggerBtn.addEventListener('click', () => fileInput.click());
  fileInput.addEventListener('change', (event) => {
    // ★ 重传时直接开始上传 —— 文件是给某一个任务选的，
    // ★ 放进「待上传」列表再等用户点一次提交是多余的。
    if (reuploadTaskId) {
      const files = Array.from(event.target.files || []);
      event.target.value = '';
      if (files.length) {
        startReupload(reuploadTaskId, files[0]);
      }
      return;
    }
    addFiles(event.target.files);
    event.target.value = '';
  });

  fileListEl.addEventListener('click', (event) => {
    const btn = event.target.closest('[data-remove]');
    if (!btn) return;
    const id = btn.getAttribute('data-remove');
    pendingFiles = pendingFiles.filter((f) => f.id !== id);
    renderFiles();
  });

  // 拖拽上传。
  ['dragenter', 'dragover'].forEach((name) => {
    dropBox.addEventListener(name, (event) => {
      event.preventDefault();
      dropOverlay.classList.remove('hidden');
      dropOverlay.classList.add('flex');
    });
  });
  ['dragleave', 'drop'].forEach((name) => {
    dropBox.addEventListener(name, (event) => {
      event.preventDefault();
      if (name === 'dragleave' && dropBox.contains(event.relatedTarget)) return;
      dropOverlay.classList.add('hidden');
      dropOverlay.classList.remove('flex');
      if (name === 'drop' && event.dataTransfer && event.dataTransfer.files.length) {
        addFiles(event.dataTransfer.files);
      }
    });
  });

  // 可见性切换。
  visibilityBtn.addEventListener('click', () => {
    const isPrivate = visibilityBtn.getAttribute('data-value') === 'private';
    visibilityBtn.setAttribute('data-value', isPrivate ? 'public' : 'private');
    visibilityIcon.textContent = isPrivate ? 'public' : 'lock';
    visibilityLabel.textContent = isPrivate ? t('t5.visibilityPublic') : t('t5.visibilityPrivate');
  });

  // 语言下拉。
  langTriggerBtn.addEventListener('click', (event) => {
    event.stopPropagation();
    setHeaderLangMenuOpen(false);
    setLangMenuOpen(langMenu.classList.contains('hidden'));
  });
  langOptionsEl.addEventListener('click', (event) => {
    const opt = event.target.closest('[data-lang-val]');
    if (!opt) return;
    langSelect.value = opt.getAttribute('data-lang-val');
    langSelectedLabel.textContent = opt.getAttribute('data-lang-label');
    renderLangOptions();
    setLangMenuOpen(false);
  });

  /** 把笔记深度按钮文字和选项文案同步成当前界面语言。 */
  function syncNoteMode() {
    if (!noteModeMenu) return;
    if (noteModeSelectedLabel) {
      noteModeSelectedLabel.textContent = t(
        noteModeInput && noteModeInput.value === 'full'
          ? 't5.noteDepthFull' : 't5.noteDepthKey');
    }
    noteModeMenu.querySelectorAll('.note-mode-option').forEach((item) => {
      const mode = item.getAttribute('data-mode');
      const labelEl = item.querySelector('[data-i18n]');
      if (labelEl && labelEl.dataset.i18n) labelEl.textContent = t(labelEl.dataset.i18n);
      const hintEl = item.querySelector('span[data-i18n] + div span');
      if (hintEl && hintEl.dataset.i18n) hintEl.textContent = t(hintEl.dataset.i18n);
      item.setAttribute('data-label', t(mode === 'full' ? 't5.noteDepthFull' : 't5.noteDepthKey'));
    });
  }

  // 笔记深度下拉：纯前端交互，选择结果写进 hidden input。
  if (noteModeTriggerBtn && noteModeMenu) {
    noteModeTriggerBtn.addEventListener('click', (event) => {
      event.stopPropagation();
      setLangMenuOpen(false);
      setHeaderLangMenuOpen(false);
      const open = noteModeMenu.classList.contains('hidden');
      noteModeMenu.classList.toggle('hidden', !open);
      noteModeMenu.classList.toggle('flex', open);
      noteModeTriggerBtn.setAttribute('aria-expanded', open ? 'true' : 'false');
    });
    noteModeMenu.addEventListener('click', (event) => {
      const opt = event.target.closest('.note-mode-option');
      if (!opt) return;
      if (noteModeInput) noteModeInput.value = opt.getAttribute('data-mode') || 'key';
      syncNoteMode();
      noteModeMenu.querySelectorAll('.note-mode-option').forEach((item) => {
        const active = item === opt;
        item.setAttribute('aria-selected', active ? 'true' : 'false');
        item.classList.toggle('bg-[#fdf2f8]/90', active);
        const check = item.querySelector('.mode-check');
        if (check) {
          check.classList.toggle('opacity-100', active);
          check.classList.toggle('opacity-0', !active);
        }
      });
      noteModeMenu.classList.add('hidden');
      noteModeMenu.classList.remove('flex');
      noteModeTriggerBtn.setAttribute('aria-expanded', 'false');
    });
  }

  // 顶栏界面语言下拉。
  headerLangTrigger.addEventListener('click', (event) => {
    event.stopPropagation();
    setLangMenuOpen(false);
    setHeaderLangMenuOpen(headerLangMenu.classList.contains('hidden'));
  });
  headerLangOptions.addEventListener('click', (event) => {
    const opt = event.target.closest('[data-hlang-val]');
    if (!opt) return;
    const value = opt.getAttribute('data-hlang-val');
    const found = HEADER_LANGS.find((item) => item.value === value);
    if (found) {
      currentHeaderLang = found.value;
      headerLangFlag.innerHTML = found.flag;
      headerLangLabel.textContent = found.label;
      renderHeaderLangOptions();
      // 顶栏的「界面语言」就是整页的语言 —— 切过去。
      // 不刷新页面：页面上的文案由 `pawread:langchange` 事件重画。
      T.setLang(found.value, false);
      syncHeaderLang();
    }
    setHeaderLangMenuOpen(false);
  });

  document.addEventListener('click', (event) => {
    if (!langDropdown.contains(event.target)) setLangMenuOpen(false);
    if (!headerLangDropdown.contains(event.target)) setHeaderLangMenuOpen(false);
    if (noteModeDropdown && noteModeMenu && !noteModeDropdown.contains(event.target)) {
      noteModeMenu.classList.add('hidden');
      noteModeMenu.classList.remove('flex');
      if (noteModeTriggerBtn) noteModeTriggerBtn.setAttribute('aria-expanded', 'false');
    }
  });
  document.addEventListener('keydown', (event) => {
    if (event.key === 'Escape') {
      setLangMenuOpen(false);
      setHeaderLangMenuOpen(false);
      if (noteModeMenu && noteModeTriggerBtn) {
        noteModeMenu.classList.add('hidden');
        noteModeMenu.classList.remove('flex');
        noteModeTriggerBtn.setAttribute('aria-expanded', 'false');
      }
    }
  });

  // 提交。
  submitBtn.addEventListener('click', handleSubmit);
  titleInput.addEventListener('keydown', (event) => {
    if (event.key === 'Enter' && !event.shiftKey) {
      event.preventDefault();
      handleSubmit();
    }
  });

  // 筛选条。
  filterStrip.addEventListener('click', (event) => {
    const pill = event.target.closest('[data-filter]');
    if (!pill) return;
    currentFilter = pill.getAttribute('data-filter');
    filterStrip.querySelectorAll('[data-filter]').forEach((el) => {
      el.classList.toggle('is-active', el === pill);
    });
    renderTaskList();
  });

  // 任务卡上的动作 —— 事件委托。
  document.addEventListener('click', async (event) => {
    const toggle = event.target.closest('[data-toggle-card]');
    if (toggle) {
      const id = toggle.getAttribute('data-toggle-card');
      const card = toggle.closest('.task-card');
      const open = card.classList.toggle('is-open');
      const job = tasks.get(id);
      if (job) job.isOpen = open;
      return;
    }

    const actionBtn = event.target.closest('[data-action]');
    if (!actionBtn) return;
    const action = actionBtn.getAttribute('data-action');
    const id = actionBtn.getAttribute('data-id');
    const title = actionBtn.getAttribute('data-title') || '';
    actionBtn.disabled = true;

    try {
      if (action === 'delete') {
        // 不可撤销的操作要用页面自己的提示做二次确认 ——
        // 浏览器原生的 `window.confirm` 会打断页面的视觉。
        const confirmed = await toastConfirm(
          t('t5.toastConfirmDelete', { title: title }),
          t('t5.toastConfirmDeleteOk'),
          t('t5.toastConfirmDeleteCancel'),
          t('t5.toastConfirmDeleteTitle'));
        if (!confirmed) return;
        await postJobAction(id, 'delete');
        tasks.delete(id);
        renderTaskList();
        toast(t('t5.toastRemoved', { title: title }));
      } else if (action === 'cancel') {
        await postJobAction(id, 'cancel');
        toast(t('t5.toastCancelled', { title: title }));
      } else if (action === 'resume') {
        await postJobAction(id, 'resume');
        toast(t('t5.toastResumed', { title: title }));
      } else if (action === 'retry') {
        await postJobAction(id, 'resume');
        toast(t('t5.toastRetrying', { title: title }));
      } else if (action === 'confirm') {
        await postJobAction(id, 'confirm');
        toast(t('ingest.confirmed'));
      } else if (action === 'manual-upload') {
        // ★ 记住是哪个任务 —— 选完文件要挂回它，不能新建任务。
        reuploadTaskId = id;
        toast(t('t5.toastManualUpload'));
        fileInput.click();
      }
    } catch (e) {
      toast(e.message, true);
    } finally {
      actionBtn.disabled = false;
    }
  });

  /* ---------------------------------------------------------- 初始化 */

  renderHeaderLangOptions();
  syncHeaderLang();
  renderLangOptions();
  // 按钮文字跟着隐藏域的初值走 —— 模板里写死的文字可能与它不一致。
  syncLangLabel();
  syncNoteMode();
  renderFiles();
  renderTaskList();

  // 未登录不渲染、也不订阅任务：任务是私有数据。
  const loggedIn = Boolean(document.getElementById('userMenuButton'));
  if (!loggedIn) {
    tasks.clear();
    if (taskSection) taskSection.classList.add('hidden');
    if (taskList) taskList.innerHTML = '';
  } else {
    // 订阅后端任务 —— WebSocket 推进状态。
    subscribeJobs(replaceAll, upsert);
  }

  // 语言切换后要重画受影响的文案。
  window.addEventListener('pawread:langchange', () => {
    syncHeaderLang();
    renderLangOptions();
    // 「笔记语言」按钮上的当前选项也要跟着重画 ——
    // 「自动语言」的文案跟着界面语言走。
    syncLangLabel();
    syncNoteMode();
    renderFiles();
    renderTaskList();
  });
})();
