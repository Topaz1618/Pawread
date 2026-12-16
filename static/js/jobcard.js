/* 任务卡片的渲染：状态样式、双进度条、动作按钮
 *
 * 职责：
 *  - 状态 → 图标 / 配色 / 文案
 *  - 两个独立进度条（获取资源 / 生成笔记）
 *  - 按状态给出真实动作：查看笔记、下载、上传入口、确认使用
 *
 * 依赖：window.PawreadI18n
 */

(function () {
  'use strict';

  const t = window.PawreadI18n.t;

  /* ------------------------------------------------------ 状态样式 */

  /** 状态 → 图标与配色（任务卡左侧圆形图标）。 */
  const STATE_STYLE = {
    pending:      { icon: 'schedule',      circle: 'bg-pink-100/70 border-pink-200/60',   text: 'text-[#9d5b74]' },
    uploading:    { icon: 'cloud_upload',  circle: 'bg-pink-100/70 border-pink-200/60',   text: 'text-[#9d5b74]' },
    searching:    { icon: 'manage_search', circle: 'bg-pink-100/70 border-pink-200/60',   text: 'text-[#9d5b74]' },
    downloading:  { icon: 'download',      circle: 'bg-pink-100/70 border-pink-200/60',   text: 'text-[#9d5b74]' },
    verifying:    { icon: 'fact_check',    circle: 'bg-pink-100/70 border-pink-200/60',   text: 'text-[#9d5b74]' },
    verified:     { icon: 'verified',      circle: 'bg-emerald-50 border-emerald-200/70', text: 'text-emerald-700' },
    noting:       { icon: 'auto_stories',  circle: 'bg-pink-100/70 border-pink-200/60',   text: 'text-[#9d5b74]' },
    noted:        { icon: 'task_alt',      circle: 'bg-emerald-50 border-emerald-200/70', text: 'text-emerald-700' },
    available:    { icon: 'auto_awesome',  circle: 'bg-pink-100/70 border-pink-200/60',   text: 'text-[#9d5b74]' },
    unavailable:  { icon: 'block',         circle: 'bg-surface-container-highest border-zinc-200', text: 'text-on-surface-variant' },
    failed:       { icon: 'restart_alt',   circle: 'bg-surface-container-highest border-zinc-200', text: 'text-on-surface-variant' },
    cancelled:    { icon: 'pause_circle',  circle: 'bg-surface-container-highest border-zinc-200', text: 'text-on-surface-variant' },
    paused:       { icon: 'pause_circle',  circle: 'bg-surface-container-highest border-zinc-200', text: 'text-on-surface-variant' },
    interrupted:  { icon: 'cloud_off',     circle: 'bg-surface-container-highest border-zinc-200', text: 'text-on-surface-variant' },
  };

  /** 状态 → 状态胶囊。 */
  const STATE_PILL = {
    pending:      'bg-pink-50 border-pink-200/80 text-[#9d5b74] font-semibold',
    uploading:    'bg-pink-50 border-pink-200/80 text-[#9d5b74] font-semibold',
    searching:    'bg-pink-50 border-pink-200/80 text-[#9d5b74] font-semibold',
    downloading:  'bg-pink-50 border-pink-200/80 text-[#9d5b74] font-semibold',
    verifying:    'bg-pink-50 border-pink-200/80 text-[#9d5b74] font-semibold',
    verified:     'bg-emerald-50 border-emerald-200/70 text-emerald-800 font-semibold',
    noting:       'bg-pink-50 border-pink-200/80 text-[#9d5b74] font-semibold',
    noted:        'bg-emerald-50 border-emerald-200/70 text-emerald-800 font-semibold',
    available:    'bg-pink-50 border-pink-200/80 text-[#9d5b74] font-semibold',
    unavailable:  'bg-surface-container-high text-on-surface-variant font-medium',
    failed:       'bg-surface-container-high text-on-surface-variant font-medium',
    cancelled:    'bg-surface-container-high text-on-surface-variant font-medium',
    paused:       'bg-surface-container-high text-on-surface-variant font-medium',
    interrupted:  'bg-surface-container-high text-on-surface-variant font-medium',
  };

  /** 状态 → 圆点颜色。 */
  const STATE_DOT = {
    pending:      'bg-[#9d5b74]',
    uploading:    'bg-[#9d5b74]',
    searching:    'bg-[#9d5b74]',
    downloading:  'bg-[#9d5b74]',
    verifying:    'bg-[#9d5b74]',
    verified:     'bg-emerald-600',
    noting:       'bg-[#9d5b74]',
    noted:        'bg-emerald-600',
    available:    'bg-[#9d5b74]',
    unavailable:  'bg-outline',
    failed:       'bg-outline',
    cancelled:    'bg-outline',
    paused:       'bg-outline',
    interrupted:  'bg-outline',
  };

  /** 阶段一：获取资源。 */
  const STAGE_ACQUIRE = 'acquire';
  /** 阶段二：生成笔记。 */
  const STAGE_NOTE = 'note';

  /** 处于这两个状态时任务还在跑。 */
  const ACTIVE_STATES = ['uploading', 'searching', 'downloading',
                         'verifying', 'transcribing', 'noting'];

  /** 判断状态属于哪个阶段。 */
  function stageOf(state) {
    if (state === 'noting' || state === 'noted') return STAGE_NOTE;
    return STAGE_ACQUIRE;
  }

  const VIDEO_EXTENSIONS = ['.mp4', '.mov', '.webm', '.mkv', '.avi', '.m4v'];

  /** 是否是视频任务 —— `video_id` 权威，扩展名兜底老任务。 */
  function isVideoJob(job) {
    if (job.video_id) return true;
    const name = String(job.upload_filename || job.title || '').toLowerCase();
    const dot = name.lastIndexOf('.');
    return dot >= 0 && VIDEO_EXTENSIONS.indexOf(name.slice(dot)) >= 0;
  }

  function pctOf(value, fallback) {
    return typeof value === 'number' ? value : (fallback || 0);
  }

  /* ------------------------------------------------------ 进度条 */

  /** 进度条骨架。 */
  function progressBar(label, percent, options) {
    const opts = options || {};
    const value = Math.max(0, Math.min(100, Number(percent) || 0));
    const done = value >= 100;
    const barColor = done ? 'bg-emerald-500' : 'bg-[#9d5b74]';
    const pulse = opts.active && !done ? 'animate-pulse' : '';
    return `
      <div class="flex items-center gap-space-sm">
        <span class="font-label-sm text-label-sm text-on-surface-variant w-16 shrink-0">${label}</span>
        <div class="flex-1 h-1.5 rounded-full bg-zinc-200/70 overflow-hidden">
          <div class="h-full rounded-full ${barColor} ${pulse} transition-all duration-300"
               style="width:${value}%"></div>
        </div>
        <span class="font-label-sm text-label-sm text-on-surface-variant w-10 text-right shrink-0 tabular-nums">${Math.round(value)}%</span>
      </div>`;
  }

  /**
   * 两个独立进度条。
   *
   * 阶段一 `acquire`：检索 → 下载 → 校验
   * 阶段二 `note`：按块生成笔记
   *
   * 两个阶段各有一条进度条 —— 笔记阶段明显比获取资源慢，
   * 混在一条里看不出到底卡在哪一步。
   */
  function renderProgress(job) {
    const stage = stageOf(job.state);
    const progress = Number(job.overall_progress || job.progress) || 0;
    const rows = [];

    if (isVideoJob(job)) {
      const uploadPct = pctOf(job.stage1_progress,
        (job.state === 'uploading' || job.state === 'pending') ? progress : 100);
      const transcribePct = pctOf(job.stage3_progress,
        (job.state === 'transcribed' || job.state === 'noting' || job.state === 'noted') ? 100
        : job.state === 'transcribing' ? progress : 0);
      const notePct = pctOf(job.stage2_progress, job.state === 'noted' ? 100 : 0);
      rows.push(progressBar(t('video.stageUpload') || t('ingest.stageAcquire'), uploadPct, {
        active: job.state === 'uploading' || job.state === 'pending',
      }));
      rows.push(progressBar(t('video.stageTranscribe'), transcribePct, {
        active: job.state === 'transcribing',
      }));
      rows.push(progressBar(t('video.stageNote') || t('ingest.stageNote'), notePct, {
        active: job.state === 'noting',
      }));
      return `<div class="flex flex-col gap-1.5 mt-space-sm w-full xl:w-72">${rows.join('')}</div>`;
    }

    // 进度条一：获取资源。
    const acquirePercent = stage === STAGE_NOTE ? 100 : pctOf(job.stage1_progress, progress);
    const acquireDone = stage === STAGE_NOTE || job.state === 'verified'
      || job.state === 'noted' || job.state === 'available';
    rows.push(progressBar(t('ingest.stageAcquire'), acquirePercent, {
      active: stage === STAGE_ACQUIRE && !acquireDone,
    }));

    // 进度条二：生成笔记。只有进入笔记阶段或已完成才显示。
    if (stage === STAGE_NOTE || job.state === 'noted') {
      const notePercent = pctOf(job.stage2_progress, job.state === 'noted' ? 100 : progress);
      rows.push(progressBar(t('ingest.stageNote'), notePercent, {
        active: job.state === 'noting',
      }));
    }

    return `
      <div class="flex flex-col gap-1.5 mt-space-sm w-full xl:w-72">
        ${rows.join('')}
      </div>`;
  }

  /* ------------------------------------------------------ 动作按钮 */

  /** 按钮样式。 */
  const BTN_PRIMARY =
    'px-space-md py-2 rounded-full bg-[#000000] text-white hover:bg-[#1f2937] font-label-md text-label-md transition-all flex items-center gap-1 shadow-sm';
  const BTN_SECONDARY =
    'px-space-md py-2 rounded-full bg-white/90 border border-pink-200/80 hover:bg-pink-50/50 text-on-surface font-label-md text-label-md transition-all flex items-center gap-1 shadow-sm';

  /**
   * 按状态给出真实动作。
   *
   * `noted` → 「查看笔记」+「下载」两个真动作
   * `available` → 「✓ 使用这本」
   * `unavailable` / `failed` → 「上传书籍」入口
   * 活跃状态 → 「中止」
   * `paused` / `interrupted` / `failed` → 「继续」+「删除」
   */
  function renderActions(job) {
    const buttons = [];

    if (job.state === 'noted') {
      if (isVideoJob(job) && job.video_id) {
        buttons.push(`
          <a class="${BTN_SECONDARY}" href="/videonotes/${encodeURIComponent(job.video_id)}${job.task_id ? `?task_id=${encodeURIComponent(job.task_id)}` : ''}">
            <span class="material-symbols-outlined text-[16px] text-[#9d5b74]">menu_book</span>
            <span>${esc(t('ingest.readNote'))}</span>
          </a>`);
        const vnote = job.video_note_id || job.note_id;
        if (vnote) {
          buttons.push(`
          <a class="${BTN_PRIMARY}" href="/api/video-notes/${encodeURIComponent(vnote)}?download=1">
            <span class="material-symbols-outlined text-[16px]">download</span>
            <span>${esc(t('ingest.downloadNote'))}</span>
          </a>`);
        }
      }
      // 查看笔记 + 下载 —— 两个都是真动作。
      if (job.book_id && !isVideoJob(job)) {
        buttons.push(`
          <a class="${BTN_SECONDARY}" href="/pawnotes/${encodeURIComponent(job.book_id)}${job.task_id ? `?task_id=${encodeURIComponent(job.task_id)}` : ''}">
            <span class="material-symbols-outlined text-[16px] text-[#9d5b74]">menu_book</span>
            <span>${esc(t('ingest.readNote'))}</span>
          </a>`);
      }
      if (job.note_id && !isVideoJob(job)) {
        buttons.push(`
          <a class="${BTN_PRIMARY}" href="/api/download/note/${encodeURIComponent(job.note_id)}">
            <span class="material-symbols-outlined text-[16px]">download</span>
            <span>${esc(t('ingest.downloadNote'))}</span>
          </a>`);
      }
    } else if (job.state === 'available') {
      // 命中公共源 —— 等用户确认，不自动烧 token。
      buttons.push(`
        <button class="${BTN_PRIMARY}" data-action="confirm" data-task-id="${esc(job.task_id)}">
          <span class="material-symbols-outlined text-[16px]">check</span>
          <span>${esc(t('ingest.confirmUse'))}</span>
        </button>`);
    } else if (job.state === 'unavailable' || job.state === 'failed') {
      // 找不到资源 —— 给上传入口。
      buttons.push(`
        <button class="${BTN_PRIMARY}" data-action="upload">
          <span class="material-symbols-outlined text-[16px]">upload_file</span>
          <span>${esc(t('ingest.uploadBook'))}</span>
        </button>`);
    }

    // 活跃状态 —— 允许中止。中止不是失败，之后能继续。
    if (ACTIVE_STATES.indexOf(job.state) >= 0) {
      buttons.push(`
        <button class="${BTN_SECONDARY}" data-action="cancel" data-task-id="${esc(job.task_id)}">
          <span class="material-symbols-outlined text-[16px] text-[#9d5b74]">pause_circle</span>
          <span>${esc(t('ingest.cancelTask'))}</span>
        </button>`);
    }

    // 暂停、被重启打断或失败 —— 可以继续，也可以删掉。
    if (['paused', 'interrupted', 'failed', 'cancelled'].indexOf(job.state) >= 0) {
      buttons.push(`
        <button class="${BTN_PRIMARY}" data-action="resume" data-task-id="${esc(job.task_id)}">
          <span class="material-symbols-outlined text-[16px]">play_arrow</span>
          <span>${esc(t('ingest.resumeTask'))}</span>
        </button>`);
    }

    // 删除 —— 终态与被中止的任务都能删。不可逆。
    if (job.state !== 'pending' || job.detail) {
      buttons.push(`
        <button class="${BTN_SECONDARY}" data-action="delete" data-task-id="${esc(job.task_id)}">
          <span class="material-symbols-outlined text-[16px] text-[#9d5b74]">delete</span>
          <span>${esc(t('ingest.deleteTask'))}</span>
        </button>`);
    }

    if (!buttons.length) return '';

    return `
      <div class="flex items-center gap-space-xs shrink-0 flex-wrap sm:flex-nowrap">
        ${buttons.join('')}
      </div>`;
  }

  /* ------------------------------------------------------ 卡片 */

  /** 转义 HTML 特殊字符。 */
  function esc(text) {
    const div = document.createElement('div');
    div.textContent = text == null ? '' : String(text);
    return div.innerHTML;
  }

  /**
   * 任务的说明文字 —— 按当前界面语言渲染。
   *
   * **后端给的是「翻译键 + 参数」** —— 它不该写死中文文案，
   * 否则切语言后卡片还是中文。翻译键找不到时退回后端的中文原文。
   *
   * **翻译键缺失时按状态兜底** —— 早于翻译键机制写入的
   * 历史任务，Redis 里没有 `detail_key`，只剩中文原文。
   * 那时用 `stateDetail.<状态>` 这组键兜底。
   *
   * @param {object} job 任务。
   * @returns {string} 说明文字。
   */
  function resolveDetail(job) {
    // 旧任务在 Redis 里存的是中文 {reason} 参数 —— 按结构化代码重新本地化，
    // 不能把中文原样拼进英文界面。
    if (job.detail_key === 'job.detail.noNotesWithReason'
        && job.detail_params && /[\u4e00-\u9fff]/.test(String(job.detail_params.reason || ''))) {
      const m = String(job.detail_params.reason).match(/(\d+)\s*\u5b57\u7b26/);
      if (m) return t('job.detail.noNotesTooShort', { chars: m[1] });
      return t('job.detail.noNotes') || job.detail || '';
    }
    const key = job.detail_key;
    if (key === 'job.detail.uploadFailed' && job.detail_params) {
      const code = job.detail_params.reason_code || job.detail_params.reason || '';
      if (code && !/[\u4e00-\u9fff]/.test(String(code))) {
        const reasonText = t('error.' + code);
        if (reasonText && reasonText !== 'error.' + code) {
          return t('job.detail.uploadFailed', { reason: reasonText }) || reasonText;
        }
      }
      return t('error.4009') || job.detail || job.error || '';
    }
    if (key) {
      const translated = t(key, job.detail_params || {});
      if (translated) return translated;
    } else {
      const byState = job.state ? t('stateDetail.' + job.state) : '';
      if (byState) return byState;
    }
    return job.detail || job.error || '';
  }

  /**
   * 渲染一个任务卡片。
   *
   * @param {object} job 任务字典。
   * @returns {string} HTML 字符串。
   */
  function renderCard(job) {
    const state = job.state || 'pending';
    const style = STATE_STYLE[state] || STATE_STYLE.pending;
    const pill = STATE_PILL[state] || STATE_PILL.pending;
    const dot = STATE_DOT[state] || STATE_DOT.pending;
    const label = t('state.' + state) || state;
    const detail = resolveDetail(job);
    const isActive = ACTIVE_STATES.indexOf(state) >= 0;

    // 标题行：书名 + 作者标签 + 状态胶囊。
    const tagPill = job.author
      ? `<span class="px-space-xs py-0.5 rounded-full bg-pink-50 border border-pink-200/80 text-[#9d5b74] font-label-sm text-label-sm font-semibold">${esc(job.author)}</span>`
      : '';
    // 书名最短 10rem、最长 22rem，超出截断加省略号。
    // 只给 max-width 不够：`truncate` 需要元素本身有确定宽度，
    // 弹性行里的行内元素仍会按内容撑开。`min-w-0` + `flex-1` 让它
    // 真正可收缩，胶囊和按钮加 `shrink-0` 不被压缩。
    const titlePills = `
        <span class="font-headline-sm text-headline-sm text-on-surface font-semibold min-w-[10rem] max-w-[22rem] flex-1 basis-0 truncate" title="${esc(displayTitle(job.title))}">${esc(displayTitle(job.title))}</span>
        ${tagPill}
        <span class="px-space-sm py-0.5 rounded-full ${pill} font-label-sm text-label-sm font-semibold flex items-center gap-1 shrink-0"><span class="w-1.5 h-1.5 rounded-full ${dot}"></span> ${esc(label)}</span>`;

    // 元信息行。每项带 `noDot` 表示它前面不要分隔点。
    const meta = [];
    if (job.task_id) {
      meta.push({ html: `<span class="font-mono text-[#9d5b74] font-medium">${esc(job.task_id.slice(0, 12))}</span>` });
    }
    if (job.note_language) {
      meta.push({ html: `<span>${esc(t('ingest.noteLang', { lang: job.note_language }))}</span>` });
    }
    if (job.created_at) {
      const d = new Date(job.created_at * 1000);
      const date = d.toLocaleDateString('en-US', { month: 'short', day: '2-digit', year: 'numeric', timeZone: 'UTC' });
      const time = d.toLocaleTimeString('en-US', { hour: '2-digit', minute: '2-digit', timeZone: 'UTC' });
      meta.push({ html: `<span>${esc(date)} • ${esc(time)} UTC</span>` });
    }
    if (job.license || job.source) {
      // 「来源/授权」前面不加分隔点 —— 它和前面的时间不是同类信息。
      meta.push({
        noDot: true,
        html: `<span class="flex items-center gap-0.5"><span class="material-symbols-outlined text-[14px]">lock</span> ${esc(job.license || job.source)}</span>`,
      });
    }
    const metaHtml = meta.length
      ? meta.map((item, i) => (i && !item.noDot ? '<span>•</span>' : '') + item.html).join('')
      : '';

    // 右侧信息：文件大小或进度。
    const amount = job.bytes
      ? `${(job.bytes / 1048576).toFixed(1)} MB`
      : (isActive ? `${Number(job.overall_progress || job.progress) || 0}%` : t('ingest.noFile'));
    const sub = (detail && detail !== label) ? detail : (job.license || job.source || '');

    const progressHtml = renderProgress(job);
    const actionsHtml = renderActions(job);

    return `
    <div class="order-card p-space-lg rounded-lg bg-surface-container-lowest/80 backdrop-blur-2xl border border-pink-100/80 shadow-[0_12px_32px_-8px_rgba(244,162,140,0.08)] hover:shadow-[0_18px_40px_-10px_rgba(244,162,140,0.16)] transition-all flex flex-col xl:flex-row xl:items-start justify-between gap-space-lg group"
         data-task-id="${esc(job.task_id)}"
         data-query="${esc(((job.title || '') + ' ' + (job.task_id || '')).toLowerCase())}">
      <div class="flex items-start sm:items-center gap-space-md flex-wrap sm:flex-nowrap flex-1 min-w-0">
        <div class="w-12 h-12 rounded-full ${style.circle} flex items-center justify-center shrink-0 ${style.text} group-hover:scale-105 transition-transform">
          <span class="material-symbols-outlined text-[24px]">${style.icon}</span>
        </div>
        <div class="flex flex-col min-w-0 flex-1">
          <div class="flex items-center gap-space-xs min-w-0">
            ${titlePills}
          </div>
          <div class="flex items-center gap-space-sm mt-1 text-on-surface-variant font-label-md text-label-md flex-wrap">
            ${metaHtml}
          </div>
          ${progressHtml}
        </div>
      </div>
      <div class="flex items-center justify-between xl:justify-end gap-space-lg pt-space-sm xl:pt-0 shrink-0">
        <div class="flex flex-col text-left xl:text-right">
          <span class="font-headline-sm text-headline-sm text-on-surface font-bold">${esc(amount)}</span>
          <span class="font-label-sm text-label-sm text-on-surface-variant">${esc(sub)}</span>
        </div>
        ${actionsHtml}
      </div>
    </div>`;
  }

  /* ------------------------------------------------------ 导出 */

  window.PawreadJobCard = {
    renderCard: renderCard,
    renderProgress: renderProgress,
    renderActions: renderActions,
    stageOf: stageOf,
    isVideoJob: isVideoJob,
    STATE_STYLE: STATE_STYLE,
    STATE_PILL: STATE_PILL,
    STATE_DOT: STATE_DOT,
    ACTIVE_STATES: ACTIVE_STATES,
  };
})();
