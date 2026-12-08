/* ============================================================
   真实任务适配层
   ---------------------------------------------------------
   把后端 `/api/jobs` 返回的任务字典，转成 task4.html
   卡片需要的结构。

   **字段只来自后端** —— 不在前端编造来源、字节数或
   章节信息。后端给什么就显示什么；后端没给的，
   显示「未知」而不是猜一个值。

   **状态到步骤的映射** —— 后端只给一个状态字符串，
   卡片要画四个步骤（检索/下载/校验/写入）的各自状态。
   映射规则按状态机的前进顺序推导，不猜具体数量。
   ============================================================ */

/* 阶段一的四个步骤，按状态机的先后顺序。 */
const ACQUIRE_STEPS = [
  { key: 'search',   label: '检索资源' },
  { key: 'download', label: '下载文件' },
  { key: 'verify',   label: '校验内容' },
  { key: 'persist',  label: '写入书库' },
];

/* 上传路径的三个步骤。 */
const UPLOAD_STEPS = [
  { key: 'upload',  label: '上传文件' },
  { key: 'merge',   label: '合并分片' },
  { key: 'persist', label: '写入书库' },
];

/**
 * 按状态推导各步骤的状态。
 *
 * 规则：状态越靠后，前面的步骤就是 done；当前状态对应的步骤
 * 是 active；还没到的步骤是 waiting。检索路径里「命中公共库」
 * 跳过下载与校验，那两步记 skipped。
 *
 * @param {string} state 后端任务状态。
 * @param {string} mode  'search' 或 'upload'。
 * @return {Array} 步骤数组。
 */
function deriveSteps(state, mode) {
  const steps = mode === 'upload' ? UPLOAD_STEPS : ACQUIRE_STEPS;

  /* 步骤索引 —— 状态走到哪一步。 */
  const reachedBy = {
    pending:     0,
    uploading:   0,
    searching:   0,
    downloading: 1,
    verifying:   2,
    verified:    3,
    available:   3,
    noting:      3,
    noted:       3,
    cancelled:   3,
    failed:      3,
    unavailable: 1,
    download_failed: 1,
  };

  /* 终态任务：整条链都算走完了，除了失败点。 */
  const finished = ['verified', 'available', 'noting', 'noted', 'cancelled'];
  const failedAt = { unavailable: 1, download_failed: 1, failed: 3 };

  if (finished.indexOf(state) >= 0) {
    return steps.map((step, index) => ({
      key: step.key,
      label: step.label,
      state: 'done',
      note: '',
    }));
  }

  if (Object.prototype.hasOwnProperty.call(failedAt, state)) {
    const at = failedAt[state];
    return steps.map((step, index) => ({
      key: step.key,
      label: step.label,
      state: index < at ? 'done' : (index === at ? 'failed' : 'waiting'),
      note: '',
    }));
  }

  const at = Object.prototype.hasOwnProperty.call(reachedBy, state) ? reachedBy[state] : 0;
  return steps.map((step, index) => ({
    key: step.key,
    label: step.label,
    state: index < at ? 'done' : (index === at ? 'active' : 'waiting'),
    note: '',
  }));
}

/**
 * 阶段归属。
 *
 * @param {string} state 后端任务状态。
 * @return {string} 'acquire' 或 'note'。
 */
function stageOfState(state) {
  if (state === 'noting' || state === 'noted') return 'note';
  return 'acquire';
}

/**
 * 把后端任务字典转成卡片结构。
 *
 * @param {Object} job 后端 `/api/jobs` 里的任务。
 * @return {Object} 卡片结构。
 */
function adaptJob(job) {
  const state = job.state || 'pending';
  const isUpload = state === 'uploading' || !!job.upload_filename;
  const mode = isUpload ? 'upload' : 'search';
  const steps = deriveSteps(state, mode);

  /* 来源信息 —— 后端给了就显示，没给就留空数组。 */
  const sources = [];
  if (job.source) {
    sources.push({
      site: job.source,
      title: job.title || '',
      kind: '',
      bytes: job.bytes || 0,
      status: 'winner',
      sourceUrl: job.source_url || '',
    });
  }

  const verified = job.version_id
    ? {
      versionLabel: job.source || '已选版本',
      fileFormat: '',
      fileBytes: job.bytes || 0,
      license: job.license || '',
    }
    : null;

  return {
    task_id: job.task_id,
    title: job.title || '(未命名)',
    author: job.author || '',
    note_language: job.note_language || 'cn',
    visibility: job.visibility || 'private',
    state: state,
    stage: stageOfState(state),
    progress: Number(job.progress) || 0,
    detail: job.detail || '',
    error: job.error || '',
    stage1Text: job.detail || '',
    stage2Text: job.note_id
      ? `笔记已落库（note_id=${job.note_id}）。`
      : '等待第一阶段完成后进入笔记生成。',
    bytes: Number(job.bytes) || 0,
    created_at: Number(job.created_at) || 0,
    source: job.source || '',
    license: job.license || '',
    book_id: job.book_id || 0,
    note_id: job.note_id || 0,
    acquire: {
      mode: mode,
      steps: steps,
      sources: sources,
      verified: verified,
      upload: isUpload ? {
        filename: job.upload_filename || '',
        fileBytes: job.upload_bytes || 0,
        sentBytes: job.bytes || 0,
        totalSlices: 0,
        sentSlices: 0,
        sliceBytes: 0,
      } : null,
    },
    confirm: null,
    note: null,
  };
}
