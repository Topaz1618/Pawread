/* 操作页：提交书单 + 实时队列 + 任务过滤 + 上传
 *
 * 布局与样式严格照抄 templates/orders.html：
 *  - 工具条 = orders.html 的 Filter & Search Toolbar
 *  - 列表项 = orders.html 的 order-card
 * 这里只负责生成 DOM 与数据绑定。
 *
 * 卡片渲染在 jobcard.js —— 状态样式、双进度条、动作按钮都在那边。
 */

(function () {
  'use strict';

  const T = window.PawreadI18n;
  const t = T.t;
  const Card = window.PawreadJobCard;

  const input = document.getElementById('titleInput');
  const submitBtn = document.getElementById('submitBtn');
  const countHint = document.getElementById('countHint');
  const queueList = document.getElementById('queueList');
  const queueFilters = document.getElementById('queueFilters');
  const queueSearch = document.getElementById('queueSearch');
  const paginationCountText = document.getElementById('paginationCountText');
  const uploadPanel = document.getElementById('uploadPanel');
  const uploadFileInput = document.getElementById('uploadFileInput');
  const uploadVisibility = document.getElementById('uploadVisibility');
  const uploadLanguage = document.getElementById('uploadLanguage');
  const noteModeInput = document.getElementById('noteModeInput');
  const uploadStatus = document.getElementById('uploadStatus');
  const uploadProgressBar = document.getElementById('uploadProgressBar');
  const uploadProgressText = document.getElementById('uploadProgressText');
  const uploadStartBtn = document.getElementById('uploadStartBtn');
  const uploadCloseBtn = document.getElementById('uploadCloseBtn');

  /** 当前笔记详细程度；隐藏字段由下拉框写入。 */
  function currentNoteDepth() {
    return noteModeInput && noteModeInput.value === 'full' ? 'full' : 'key';
  }

  /** 是否已登录：未登录不发起提交（后端同样返回 401）。 */
  function isLoggedIn() {
    const marked = document.querySelector('[data-current-user-id]');
    return Boolean(window.PAWREAD_CURRENT_USER_ID
      || (marked && marked.dataset.currentUserId)
      || document.getElementById('userMenuButton'));
  }

  /** 当前任务表：task_id → job。 */
  const jobs = new Map();

  /** 任务过滤条件。 */
  const filter = {
    states: new Set(),
    keyword: '',
  };

  /** 过滤分组 —— 与书单页的分组一致。 */
  const STATE_GROUPS = [
    { key: 'all',         i18n: 'group.all' },
    { key: 'active',      i18n: 'group.active' },
    { key: 'noted',       i18n: 'group.noted' },
    { key: 'unavailable', i18n: 'group.unavailable' },
    { key: 'failed',      i18n: 'group.failed' },
    { key: 'pending',     i18n: 'group.pending' },
  ];

  /** 判断状态属于哪一组。 */
  function stateGroup(state) {
    if (state === 'noted' || state === 'available') return 'noted';
    if (state === 'failed') return 'failed';
    if (state === 'unavailable') return 'unavailable';
    if (state === 'pending') return 'pending';
    return 'active';
  }

  /** 过滤按钮样式 —— 与 templates/orders.html 的 filter-btn 一致。
   *
   * 未选中态不填充背景，只靠 hover 变色；
   * 选中态是纯黑胶囊。
   */
  const CHIP_ACTIVE = 'bg-[#000000] text-white font-semibold shadow-sm';
  const CHIP_OFF = 'text-on-surface-variant hover:bg-pink-50/70 hover:text-black';

  /** 解析输入框里的书名。 */
  function parseTitles() {
    return input.value
      .split('\n')
      .map(s => s.trim())
      .filter(s => s.length > 0);
  }

  /** 更新计数与按钮状态。
   *
   * 按钮外观始终是纯黑（不因空输入降透明度），
   * 空输入时点击由下面的 `if (!titles.length) return;` 拦下。
   */
  function updateCount() {
    const n = parseTitles().length;
    countHint.textContent = t('ingest.count', { n });
    submitBtn.disabled = n === 0;
  }

  /** 画过滤条 —— 与 orders.html 的 statusFilterGroup 一致。 */
  function renderFilters() {
    if (!queueFilters) return;
    const all = Array.from(jobs.values());
    queueFilters.innerHTML = '';
    STATE_GROUPS.forEach((g) => {
      const n = g.key === 'all'
        ? all.length
        : all.filter(j => stateGroup(j.state) === g.key).length;
      if (g.key !== 'all' && !n) return;
      const on = g.key === 'all'
        ? filter.states.size === 0
        : filter.states.has(g.key);
      const chip = document.createElement('button');
      chip.type = 'button';
      chip.className = `filter-btn px-space-md py-2 rounded-full font-label-lg text-label-lg transition-all whitespace-nowrap ${on ? CHIP_ACTIVE : CHIP_OFF}`;
      chip.innerHTML = `${esc(t(g.i18n))} (${n})`;
      chip.dataset.state = g.key;
      chip.addEventListener('click', () => {
        if (g.key === 'all') {
          filter.states.clear();
        } else if (filter.states.has(g.key)) {
          filter.states.delete(g.key);
        } else {
          filter.states.add(g.key);
        }
        renderFilters();
        render();
      });
      queueFilters.appendChild(chip);
    });
  }

  /** 应用过滤。 */
  function visible() {
    const all = Array.from(jobs.values());
    return all.filter(j => {
      if (filter.states.size && !filter.states.has(stateGroup(j.state))) return false;
      if (filter.keyword) {
        const kw = filter.keyword.toLowerCase();
        const hay = `${j.title || ''} ${j.task_id || ''}`.toLowerCase();
        if (!hay.includes(kw)) return false;
      }
      return true;
    });
  }

  /** 渲染队列 —— order-card 结构。 */
  function render() {
    const list = visible();

    if (!list.length) {
      queueList.innerHTML = `
        <div class="p-space-lg rounded-lg bg-surface-container-lowest/80 backdrop-blur-2xl border border-pink-100/80 shadow-[0_12px_32px_-8px_rgba(244,162,140,0.08)]">
          <div class="text-center py-space-xl">
            <div class="w-12 h-12 mx-auto rounded-full bg-pink-50 border border-pink-200/60 flex items-center justify-center mb-space-md">
              <span class="material-symbols-outlined text-outline text-[24px]">inbox</span>
            </div>
            <div class="font-headline-sm text-headline-sm text-on-surface">${esc(t('ingest.empty'))}</div>
            <div class="font-body-md text-body-md text-on-surface-variant mt-1">${esc(t('ingest.emptyHint'))}</div>
          </div>
        </div>`;
      if (paginationCountText) {
        paginationCountText.innerHTML = `Showing <strong>0</strong> of <strong>0</strong> tasks`;
      }
      return;
    }

    queueList.innerHTML = list.map(Card.renderCard).join('');

    if (paginationCountText) {
      paginationCountText.innerHTML =
        `Showing <strong>${list.length}</strong> of <strong>${jobs.size}</strong> tasks`;
    }
  }

  /** 处理单个任务更新。 */
  function upsert(job) {
    if (!job || !job.task_id) return;
    if (job.detail_key === 'job.detail.freeQuotaExhausted'
        && window.PawreadWelcome && typeof window.PawreadWelcome.showOutOfTokenModal === 'function') {
      window.PawreadWelcome.showOutOfTokenModal();
    }
    jobs.set(job.task_id, job);
    renderFilters();
    render();
  }

  /** 处理全量快照。 */
  function replaceAll(list) {
    jobs.clear();
    (list || []).forEach(j => {
      if (j && j.task_id) jobs.set(j.task_id, j);
    });
    renderFilters();
    render();
  }

  /* ---------------------------------------------------------- 上传 */

  /** 书籍单文件大小上限。200 MB。 */
  const MAX_FILE_BYTES = 200 * 1024 * 1024;

  /** 视频单文件大小上限。500 MB。 */
  const MAX_VIDEO_FILE_BYTES = 500 * 1024 * 1024;

  const VIDEO_EXTENSIONS = ['.mp4', '.mov', '.webm', '.mkv', '.avi', '.m4v'];

  /** 按扩展名取单文件上限：视频 500 MB，书籍 200 MB。 */
  function maxBytesForFile(file) {
    const name = (file && file.name || '').toLowerCase();
    const dot = name.lastIndexOf('.');
    const suffix = dot >= 0 ? name.slice(dot) : '';
    return VIDEO_EXTENSIONS.indexOf(suffix) >= 0 ? MAX_VIDEO_FILE_BYTES : MAX_FILE_BYTES;
  }

  /** 一次最多上传的文件数。 */
  const MAX_FILES = 10;

  /** 允许的文件扩展名。 */
  const ALLOWED_EXTENSIONS = ['.pdf', '.epub', '.txt', '.text', '.md', '.mp4', '.mov', '.webm', '.mkv', '.avi', '.m4v'];

  /**
   * 上传队列里的一项。
   *
   * `taskId` 在建任务时拿到 —— **任务先建，文件后传**，
   * 上传失败能标到任务上。
   */
  function makeUploadItem(file) {
    return {
      file: file,
      filename: file.name,
      fileBytes: file.size,
      taskId: '',
      uploadId: '',
      sliceBytes: 20 * 1024 * 1024,
      totalSlices: 0,
      sent: 0,
      state: 'waiting',
      error: '',
    };
  }

  /** 上传队列。 */
  const upload = {
    items: [],
    running: false,
  };

  /** 显示上传面板。 */
  function openUploadPanel() {
    if (!uploadPanel) return;
    uploadPanel.classList.remove('hidden');
    uploadPanel.scrollIntoView({ behavior: 'smooth', block: 'center' });
  }

  /** 隐藏上传面板。 */
  function closeUploadPanel() {
    if (!uploadPanel) return;
    uploadPanel.classList.add('hidden');
    if (uploadFileInput) uploadFileInput.value = '';
    upload.items = [];
    upload.running = false;
    renderUploadList();
  }

  /** 设置上传状态文字。 */
  function setUploadStatus(text) {
    if (uploadStatus) uploadStatus.textContent = text || '';
  }

  /** 设置上传进度（整体）。 */
  function setUploadProgress(percent) {
    const value = Math.max(0, Math.min(100, percent || 0));
    if (uploadProgressBar) uploadProgressBar.style.width = `${value}%`;
    if (uploadProgressText) uploadProgressText.textContent = `${Math.round(value)}%`;
  }

  /** 把字节数显示成人看得懂的单位。 */
  function formatBytes(bytes) {
    const n = Number(bytes) || 0;
    if (n < 1024) return `${n} B`;
    if (n < 1024 * 1024) return `${(n / 1024).toFixed(1)} KB`;
    return `${(n / 1024 / 1024).toFixed(1)} MB`;
  }

  /**
   * 校验一个文件能不能传。
   *
   * Returns:
     * 空字符串表示没问题；否则是错误原因。
     */
  function validateFile(file) {
    const name = file.name || '';
    const dot = name.lastIndexOf('.');
    const suffix = dot >= 0 ? name.slice(dot).toLowerCase() : '';
    if (ALLOWED_EXTENSIONS.indexOf(suffix) < 0) {
      return t('upload.badType', { name: name, type: suffix || 'N/A' });
    }
    if (!file.size) {
      return t('upload.emptyFile', { name: name });
    }
    const limit = maxBytesForFile(file);
    if (file.size > limit) {
      return t('upload.tooLarge', {
        name: name,
        max: Math.round(limit / 1024 / 1024),
      });
    }
    return '';
  }

  /** 渲染上传文件列表 —— 每行一个文件，带独立进度条。 */
  function renderUploadList() {
    const box = document.getElementById('uploadFileList');
    if (!box) return;
    if (!upload.items.length) {
      box.innerHTML = '';
      return;
    }
    box.innerHTML = upload.items.map((item, index) => {
      let percent = item.totalSlices
        ? Math.round(100 * item.sent / item.totalSlices)
        : 0;
      let color = 'bg-[#9d5b74]';
      let statusText = t('upload.waiting');
      if (item.state === 'uploading') {
        statusText = t('upload.sending', { n: item.sent + 1, total: item.totalSlices || 1 });
      } else if (item.state === 'merging') {
        statusText = t('upload.merging');
        color = 'bg-amber-500';
      } else if (item.state === 'done') {
        statusText = t('upload.done');
        percent = 100;
        color = 'bg-emerald-500';
      } else if (item.state === 'failed') {
        statusText = t('upload.failed', { reason: item.error || '' });
        color = 'bg-red-500';
      }
      return `
        <div class="flex flex-col gap-1 rounded-lg border border-pink-100/70 bg-white/70 px-space-md py-space-sm" data-index="${index}">
          <div class="flex items-center justify-between gap-space-sm">
            <span class="font-body-md text-body-md text-on-surface truncate">${esc(item.filename)}</span>
            <span class="font-label-sm text-label-sm text-on-surface-variant tabular-nums shrink-0">${esc(formatBytes(item.fileBytes))}</span>
          </div>
          <div class="h-1.5 rounded-full bg-zinc-200/70 overflow-hidden">
            <div class="h-full rounded-full ${color} transition-all duration-300" style="width:${percent}%"></div>
          </div>
          <div class="font-label-sm text-label-sm text-on-surface-variant truncate">${esc(statusText)}</div>
        </div>`;
    }).join('');
  }

  /** 把一批文件加进上传队列。 */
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
      const duplicated = upload.items.some(
        (item) => item.filename === file.name && item.fileBytes === file.size);
      if (duplicated) return;
      upload.items.push(makeUploadItem(file));
    });

    // 超过上限就把多出来的丢掉。
    if (upload.items.length > MAX_FILES) {
      upload.items = upload.items.slice(0, MAX_FILES);
      errors.push(t('upload.tooMany', { max: MAX_FILES }));
    }

    upload.items.forEach((item, index) => {
      item.index = index;
    });

    renderUploadList();
    if (errors.length) {
      toast(errors.join('；'), true);
    }
  }

  /**
   * 上传一个文件 —— 分片逐片传。
   *
   * 断点续传靠 `init` 返回的 `received_slices`：
   * 已经收到的片直接跳过。
   */
  async function uploadFile(item) {
    const file = item.file;
    item.state = 'uploading';
    item.sent = 0;
    renderUploadList();

    let info;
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
      item.state = 'failed';
      item.error = e.message;
      renderUploadList();
      await reportUploadFailed(item, e);
      return false;
    }

    item.uploadId = info.upload_id;
    item.sliceBytes = info.slice_bytes || item.sliceBytes;
    item.totalSlices = info.total_slices || 1;

    const received = new Set(info.received_slices || []);
    for (let index = 0; index < item.totalSlices; index += 1) {
      if (received.has(index)) {
        item.sent += 1;
        renderUploadList();
        continue;
      }
      const start = index * item.sliceBytes;
      const end = Math.min(file.size, start + item.sliceBytes);
      const blob = file.slice(start, end);
      renderUploadList();
      try {
        await api(`/api/upload/chunk?upload_id=${encodeURIComponent(item.uploadId)}&slice_index=${index}`, {
          method: 'POST',
          body: blob,
          raw: true,
        });
      } catch (e) {
        item.state = 'failed';
        item.error = e.message;
        renderUploadList();
        await reportUploadFailed(item, e);
        return false;
      }
      item.sent += 1;
      renderUploadList();
    }

    // 合并分片 —— 文件挂到任务上，由 worker 接着生成笔记。
    item.state = 'merging';
    renderUploadList();
    try {
      await api('/api/upload/complete', {
        method: 'POST',
        body: {
          upload_id: item.uploadId,
          visibility: uploadVisibility ? uploadVisibility.value : 'private',
          note_language: uploadLanguage ? uploadLanguage.value : '',
          note_depth: currentNoteDepth(),
        },
      });
      item.state = 'done';
      renderUploadList();
      return true;
    } catch (e) {
      item.state = 'failed';
      item.error = e.message;
      renderUploadList();
      await reportUploadFailed(item, e);
      return false;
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
      // 标不上去也不影响用户看到面板里的错误。
    }
  }

  /**
   * 走一遍完整流程：建任务 → 上传。
   *
   * **任务先建** —— 用户点「确认开始」时任务就出现在列表里，
   * 状态是「上传中」。传完了才开始生成笔记。
   */
  async function startUploads() {
    if (!isLoggedIn()) {
      if (window.PawreadWelcome && typeof window.PawreadWelcome.handleLoginRequired === 'function') {
        window.PawreadWelcome.handleLoginRequired({
          kind: 'upload_book', source: 'ingest_upload'
        });
        return;
      }
      toast(t('error.1001'), true);
      return;
    }
    if (!upload.items.length) {
      toast(t('upload.noFile'), true);
      return;
    }
    if (upload.running) return;
    upload.running = true;

    // 第一步：建任务。
    let created;
    try {
      created = await api('/api/tasks/upload', {
        method: 'POST',
        body: {
          files: upload.items.map((item) => ({
            filename: item.filename,
            file_bytes: item.fileBytes,
          })),
          visibility: uploadVisibility ? uploadVisibility.value : 'private',
          note_language: uploadLanguage ? uploadLanguage.value : '',
          note_depth: currentNoteDepth(),
        },
      });
    } catch (e) {
      upload.running = false;
      toast(t('upload.failed', { reason: e.message }), true);
      return;
    }

    const taskIds = created.task_ids || [];
    upload.items.forEach((item, index) => {
      item.taskId = taskIds[index] || '';
    });
    // 任务已经建好了 —— 立刻出现在队列里。
    (created.tasks || []).forEach(upsert);

    // 第二步：逐个上传。**并行传，串行等结果**。
    const results = await Promise.all(upload.items.map((item) => uploadFile(item)));

    const failed = results.filter((ok) => !ok).length;
    upload.running = false;

    const total = upload.items.length;
    setUploadStatus(
      failed
        ? t('upload.partialDone', { done: total - failed, total: total })
        : t('upload.allDone', { total: total })
    );
    setUploadProgress(100);
    toast(failed ? t('upload.partialDone', { done: total - failed, total: total })
                 : t('upload.allDone', { total: total }), !!failed);
  }

  /* ---------------------------------------------------------- 交互 */

  input.addEventListener('input', updateCount);
  updateCount();

  queueSearch.addEventListener('input', () => {
    filter.keyword = queueSearch.value.trim();
    render();
  });

  // Enter 提交，Shift+Enter 换行
  input.addEventListener('keydown', ev => {
    if (ev.key === 'Enter' && !ev.shiftKey) {
      ev.preventDefault();
      if (!submitBtn.disabled) submitBtn.click();
    }
  });

  submitBtn.addEventListener('click', async () => {
    if (!isLoggedIn()) {
      toast(t('error.1001'), true);
      return;
    }
    const titles = parseTitles();
    if (!titles.length) return;
    if (titles.length > 100) {
      toast(t('ingest.maxBooks'), true);
      return;
    }
    submitBtn.disabled = true;
    try {
      const payload = await api('/api/ingest', {
        method: 'POST',
        body: { titles },
      });
      // 重复任务逐条提示 —— 说清是哪本书、哪种语言被跳过。
      (payload.skipped || []).forEach((entry) => {
        const langKey = `noteLang.${entry.note_language}`;
        const langName = t(langKey);
        toast(t('t5.toastDuplicateTask', {
          title: entry.title || '',
          lang: langName === langKey ? (entry.note_language || '') : langName,
        }), true);
      });
      if ((payload.jobs || []).length) {
        toast(t('ingest.submitted', { n: payload.jobs.length }));
      }
      input.value = '';
      updateCount();
    } catch (e) {
      toast(e.message, true);
    } finally {
      submitBtn.disabled = false;
      updateCount();
    }
  });

  // 队列里的动作按钮 —— 事件委托。
  queueList.addEventListener('click', async ev => {
    const button = ev.target.closest('[data-action]');
    if (!button) return;
    const action = button.dataset.action;

    if (action === 'confirm') {
      const taskId = button.dataset.taskId;
      button.disabled = true;
      try {
        await api(`/api/jobs/${encodeURIComponent(taskId)}/confirm`, {
          method: 'POST',
          body: {},
        });
        toast(t('ingest.confirmed'));
      } catch (e) {
        toast(e.message, true);
        button.disabled = false;
      }
    } else if (action === 'cancel') {
      // 中止 —— 已完成的块保留，之后可以继续。
      const taskId = button.dataset.taskId;
      button.disabled = true;
      try {
        await api(`/api/jobs/${encodeURIComponent(taskId)}/cancel`, {
          method: 'POST',
          body: {},
        });
        toast(t('ingest.taskCancelled'));
      } catch (e) {
        toast(e.message, true);
        button.disabled = false;
      }
    } else if (action === 'resume') {
      // 继续 —— 从断点接着跑。
      const taskId = button.dataset.taskId;
      button.disabled = true;
      try {
        await api(`/api/jobs/${encodeURIComponent(taskId)}/resume`, {
          method: 'POST',
          body: {},
        });
        toast(t('ingest.taskResumed'));
      } catch (e) {
        toast(e.message, true);
        button.disabled = false;
      }
    } else if (action === 'delete') {
      // 删除 —— 不可逆，要先确认（与书库页同款居中弹窗）。
      const taskId = button.dataset.taskId;
      const confirmed = await toastConfirm(
        t('ingest.confirmDeleteTask'),
        t('t5.toastConfirmDeleteOk'),
        t('t5.toastConfirmDeleteCancel'),
        t('t5.toastConfirmDeleteTitle'));
      if (!confirmed) return;
      button.disabled = true;
      try {
        await api(`/api/jobs/${encodeURIComponent(taskId)}/delete`, {
          method: 'POST',
          body: {},
        });
        toast(t('ingest.taskDeleted'));
      } catch (e) {
        toast(e.message, true);
        button.disabled = false;
      }
    } else if (action === 'upload') {
      openUploadPanel();
    }
  });

  // 上传面板。
  if (uploadCloseBtn) {
    uploadCloseBtn.addEventListener('click', closeUploadPanel);
  }
  if (uploadFileInput) {
    uploadFileInput.addEventListener('change', () => {
      addFiles(uploadFileInput.files);
    });
  }
  if (uploadStartBtn) {
    uploadStartBtn.addEventListener('click', startUploads);
  }

  // 拖拽上传。
  const dropZone = document.getElementById('uploadDropZone');
  if (dropZone) {
    ['dragenter', 'dragover'].forEach((name) => {
      dropZone.addEventListener(name, (ev) => {
        ev.preventDefault();
        ev.stopPropagation();
        dropZone.classList.add('border-[#9d5b74]', 'bg-pink-50/60');
      });
    });
    ['dragleave', 'drop'].forEach((name) => {
      dropZone.addEventListener(name, (ev) => {
        ev.preventDefault();
        ev.stopPropagation();
        dropZone.classList.remove('border-[#9d5b74]', 'bg-pink-50/60');
      });
    });
    dropZone.addEventListener('drop', (ev) => {
      const dt = ev.dataTransfer;
      if (!dt) return;
      addFiles(dt.files);
    });
  }

  subscribeJobs(replaceAll, upsert);
})();
