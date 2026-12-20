/* 书库页：三个分类 + 语言筛选 + 卡片/列表视图 + 书籍操作
 *
 * 渲染代码逐行照抄 templates/lib.html 原型的样式与结构，
 * 只把数据来源换成 `GET /api/library`，把按钮动作换成真实 API 调用。
 * 不要在这里重写原型里的 Tailwind class。
 */

(function () {
  'use strict';

  const T = window.PawreadI18n;
  const t = T.t;

  const PAGE_SIZE = 8;

  const LANG_OPTIONS = [
    { code: 'zh', label: '中文' },
    { code: 'en', label: 'English' },
    { code: 'ja', label: '日本語' },
    { code: 'ko', label: '한국어' },
    { code: 'es', label: 'Español' },
    { code: 'de', label: 'Deutsch' },
    { code: 'fr', label: 'Français' },
  ];

  const LANG_LABEL_MAP = Object.fromEntries(LANG_OPTIONS.map(l => [l.code, l.label]));

  // 书籍数据（由 API 返回，字段名与原型保持一致，见 adaptBook）
  let books = [];
  let ownerId = 0;
  let pendingAction = null;

  let state = {
    category: 'public', // public | mine | favorites
    onlyWithNotes: false,
    selectedLangs: [], // empty = all
    viewMode: 'grid', // grid | list
    search: '',
    page: 1,
    openDropdown: null, // e.g. "gen:bk_01"
  };

  // DOM refs
  const categoryTabsEl = document.getElementById('categoryTabs');
  const onlyWithNotesCheckbox = document.getElementById('onlyWithNotesCheckbox');
  const onlyWithNotesVisual = document.getElementById('onlyWithNotesVisual');
  const langFilterWrap = document.getElementById('langFilterWrap');
  const langFilterBtn = document.getElementById('langFilterBtn');
  const langFilterLabel = document.getElementById('langFilterLabel');
  const langFilterDropdown = document.getElementById('langFilterDropdown');
  const langFilterOptions = document.getElementById('langFilterOptions');
  const resetLangFilterBtn = document.getElementById('resetLangFilterBtn');
  const viewGridBtn = document.getElementById('viewGridBtn');
  const viewListBtn = document.getElementById('viewListBtn');
  const searchInput = document.getElementById('searchInput');
  const clearSearchBtn = document.getElementById('clearSearchBtn');
  const booksContainer = document.getElementById('booksContainer');
  const paginationCountText = document.getElementById('paginationCountText');
  const paginationControls = document.getElementById('paginationControls');
  const confirmModal = document.getElementById('confirmModal');
  const confirmStatusPill = document.getElementById('confirmStatusPill');
  const confirmTitle = document.getElementById('confirmTitle');
  const confirmMessage = document.getElementById('confirmMessage');
  const confirmCancelBtn = document.getElementById('confirmCancelBtn');
  const confirmOkBtn = document.getElementById('confirmOkBtn');

  /** 转义 HTML 文本。 */
  function esc(value) {
    return String(value == null ? '' : value)
      .replace(/&/g, '&amp;')
      .replace(/</g, '&lt;')
      .replace(/>/g, '&gt;')
      .replace(/"/g, '&quot;');
  }

  /** 把 API 返回的一本书转换成原型使用的字段名。 */
  function adaptBook(raw) {
    return {
      id: String(raw.mysql_id),
      reference: raw.reference,
      title: raw.title || '',
      author: raw.author || '',
      format: (raw.formats && raw.formats[0]) || 'TXT',
      bookLang: (raw.book_language || '').toUpperCase(),
      pages: raw.pages || 0,
      updatedAt: raw.updated_time || '',
      owner: raw.created_name || '',
      isMine: !!raw.is_mine,
      isUploaded: !!raw.is_uploaded,
      isPublic: !!raw.is_public,
      isVisiblePublic: raw.visibility === 'public',
      isFavorite: !!raw.is_favorite,
      notes: Array.isArray(raw.notes) ? raw.notes : [],
      generatingLang: null,
    };
  }

  document.addEventListener('click', (e) => {
    if (!langFilterWrap.contains(e.target)) {
      langFilterDropdown.classList.add('hidden');
    }
    if (state.openDropdown && !e.target.closest('[data-dropdown-wrap]')) {
      state.openDropdown = null;
      renderBooks();
    }
  });

  // 书库页不自己实现一套提示条 —— 统一走 common.js 的 toast()，
  // 圆角、关闭按钮、悬停暂停、条数上限只在一处维护。
  function showToast(msg, type = 'success') {
    toast(msg, type === 'danger');
  }

  function matchesCategory(book, cat) {
    if (cat === 'mine') return book.isMine;
    if (cat === 'public') return book.isPublic;
    if (cat === 'favorites') return book.isFavorite;
    return true;
  }

  function getFilteredBooks() {
    const q = state.search.trim().toLowerCase();
    return books.filter(b => {
      if (!matchesCategory(b, state.category)) return false;
      if (state.onlyWithNotes && b.notes.length === 0) return false;
      if (state.selectedLangs.length > 0) {
        const hasAnyLang = state.selectedLangs.some(code => b.notes.includes(code));
        if (!hasAnyLang) return false;
      }
      if (q) {
        const langNames = b.notes.map(c => LANG_LABEL_MAP[c] || c).join(' ').toLowerCase();
        const hay = `${b.title} ${b.author} ${b.format} ${langNames}`.toLowerCase();
        if (!hay.includes(q)) return false;
      }
      return true;
    });
  }

  function renderCategoryTabs() {
    const defs = [
      { key: 'public', label: t('library.catPublic'), count: books.filter(b => b.isPublic).length },
      { key: 'mine', label: t('library.catMine'), count: books.filter(b => b.isMine).length },
      { key: 'favorites', label: t('library.catFavorites'), count: books.filter(b => b.isFavorite).length },
    ];
    categoryTabsEl.innerHTML = defs.map(d => {
      const active = state.category === d.key;
      return `
        <button type="button" data-cat="${d.key}" class="inline-flex items-center gap-1.5 h-9 px-4 rounded-full text-[13px] transition-colors whitespace-nowrap ${
          active
            ? 'bg-obsidian text-white shadow-sm'
            : 'bg-white/80 hover:bg-white text-on-surface-variant hover:text-on-surface'
        }">
          <span>${esc(d.label)}</span>
          <span class="text-[11px] tabular-nums px-1.5 py-0.5 rounded-full ${
            active ? 'bg-white/20 text-white' : 'bg-black/[0.05] text-ink-muted'
          }">${d.count}</span>
        </button>
      `;
    }).join('');

    categoryTabsEl.querySelectorAll('button[data-cat]').forEach(btn => {
      btn.addEventListener('click', () => {
        state.category = btn.dataset.cat;
        state.page = 1;
        state.openDropdown = null;
        renderAll();
      });
    });
  }

  function renderFilterControls() {
    const checkIcon = onlyWithNotesVisual.querySelector('span');
    if (state.onlyWithNotes) {
      onlyWithNotesVisual.classList.remove('border-black/20', 'bg-transparent');
      onlyWithNotesVisual.classList.add('border-obsidian', 'bg-obsidian');
      checkIcon.classList.remove('hidden');
    } else {
      onlyWithNotesVisual.classList.add('border-black/20', 'bg-transparent');
      onlyWithNotesVisual.classList.remove('border-obsidian', 'bg-obsidian');
      checkIcon.classList.add('hidden');
    }

    if (state.selectedLangs.length === 0) {
      langFilterLabel.textContent = t('library.langAll');
    } else if (state.selectedLangs.length === 1) {
      langFilterLabel.textContent = t('library.langOne', { lang: LANG_LABEL_MAP[state.selectedLangs[0]] });
    } else {
      langFilterLabel.textContent = t('library.langMany', { n: state.selectedLangs.length });
    }

    langFilterOptions.innerHTML = LANG_OPTIONS.map(opt => {
      const checked = state.selectedLangs.includes(opt.code);
      return `
        <label class="flex items-center justify-between px-2.5 py-2 rounded-xl hover:bg-[#f8fafc] cursor-pointer text-[13px] text-on-surface">
          <div class="flex items-center gap-2.5">
            <span class="w-4 h-4 rounded-full flex items-center justify-center border transition-colors ${
              checked ? 'bg-obsidian border-obsidian text-white' : 'border-black/20 bg-white'
            }">
              ${checked ? '<span class="material-symbols-outlined text-[11px]">check</span>' : ''}
            </span>
            <span>${esc(opt.label)}</span>
          </div>
          <input type="checkbox" class="sr-only" data-lang-opt="${opt.code}" ${checked ? 'checked' : ''}>
        </label>
      `;
    }).join('');

    langFilterOptions.querySelectorAll('input[data-lang-opt]').forEach(inp => {
      inp.addEventListener('change', () => {
        const code = inp.dataset.langOpt;
        if (inp.checked) {
          if (!state.selectedLangs.includes(code)) state.selectedLangs.push(code);
        } else {
          state.selectedLangs = state.selectedLangs.filter(c => c !== code);
        }
        state.page = 1;
        renderAll();
      });
    });

    if (state.viewMode === 'grid') {
      viewGridBtn.className = 'inline-flex items-center gap-1.5 h-7 px-3 rounded-full text-[12px] bg-white text-on-surface shadow-sm transition-colors whitespace-nowrap';
      viewListBtn.className = 'inline-flex items-center gap-1.5 h-7 px-3 rounded-full text-[12px] text-on-surface-variant hover:text-on-surface transition-colors whitespace-nowrap';
    } else {
      viewListBtn.className = 'inline-flex items-center gap-1.5 h-7 px-3 rounded-full text-[12px] bg-white text-on-surface shadow-sm transition-colors whitespace-nowrap';
      viewGridBtn.className = 'inline-flex items-center gap-1.5 h-7 px-3 rounded-full text-[12px] text-on-surface-variant hover:text-on-surface transition-colors whitespace-nowrap';
    }
  }

  function renderNotesBadges(notes, reference) {
    if (!notes || notes.length === 0) {
      return `<span class="inline-flex items-center px-2 py-0.5 rounded-full bg-black/[0.04] text-ink-muted text-[11px]">${esc(t('library.noNotes'))}</span>`;
    }
    return notes.map(code => `
      <a href="/pawnotes/${encodeURIComponent(reference)}?lang=${encodeURIComponent(code)}" class="inline-flex items-center px-2 py-0.5 rounded-full bg-white/80 border border-black/[0.06] text-on-surface text-[11px] hover:bg-white transition-colors">${LANG_LABEL_MAP[code] || code}</a>
    `).join('');
  }

  function renderVisibilityBadge(book) {
    if (!book.isMine) {
      return `<span class="inline-flex items-center gap-1 px-2 py-0.5 rounded-full bg-black/[0.05] text-on-surface-variant text-[11px]"><span class="material-symbols-outlined text-[12px]">public</span>${esc(t('library.publicTag'))}</span>`;
    }
    return `
      <button type="button" data-action="toggle-visibility" data-id="${book.id}" class="inline-flex items-center p-0.5 rounded-full bg-black/[0.045] backdrop-blur-md border border-black/[0.05] text-[10.5px] transition-colors whitespace-nowrap" title="${esc(book.isVisiblePublic ? t('library.switchToPrivate') : t('library.switchToPublic'))}">
        <span class="material-symbols-outlined text-[11.5px] pl-1.5 pr-1 text-on-surface-variant">${book.isVisiblePublic ? 'lock_open' : 'lock'}</span>
        <span class="px-2 py-0.5 rounded-full transition-all ${!book.isVisiblePublic ? 'bg-white/65 backdrop-blur-md border border-white/80 text-on-surface shadow-[0_1px_4px_rgba(22,28,39,0.07)]' : 'border border-transparent text-ink-muted'}">${esc(t('library.privateTag'))}</span>
        <span class="px-2 py-0.5 rounded-full transition-all ${book.isVisiblePublic ? 'bg-white/65 backdrop-blur-md border border-white/80 text-on-surface shadow-[0_1px_4px_rgba(22,28,39,0.07)]' : 'border border-transparent text-ink-muted'}">${esc(t('library.publicTag'))}</span>
      </button>
    `;
  }

  function renderBookActions(book, mode = 'grid') {
    const hasNotes = book.notes.length > 0;
    const isGenOpen = state.openDropdown === `gen:${book.id}`;

    // 1. 查看笔记按钮
    const enterNoteBtn = `
      <button type="button" data-action="enter-note" data-id="${book.id}" data-href="/pawnotes/${encodeURIComponent(book.reference)}" ${!hasNotes ? 'disabled' : ''} class="${mode === 'grid' ? 'flex-1 basis-[132px] justify-center min-w-0' : ''} inline-flex items-center gap-1 h-8 px-3 rounded-full text-[12px] transition-colors ${
        hasNotes
          ? 'bg-obsidian hover:bg-[#1e293b] text-white'
          : 'bg-[#f1f5f9] text-ink-muted cursor-not-allowed'
      }" title="${esc(hasNotes ? t('library.viewNote') : t('library.noNoteYet'))}">
        <span class="material-symbols-outlined text-[14px] shrink-0">menu_book</span>
        <span class="truncate">${esc(t('library.viewNote'))}</span>
      </button>
    `;

    // 2. 生成笔记下拉框
    const genDropdownHtml = isGenOpen ? `
      <div class="absolute ${mode === 'grid' ? 'right-0' : 'left-0'} top-full mt-2 w-56 rounded-2xl bg-white/95 backdrop-blur-xl shadow-[0_16px_40px_rgba(22,28,39,0.16)] border border-black/[0.06] p-2 z-30">
        <div class="px-2.5 py-1.5 text-[11px] text-ink-muted">${esc(t('library.genPickLang'))}</div>
        <div class="h-px bg-black/[0.05] my-1"></div>
        <div class="flex flex-col gap-0.5 max-h-56 overflow-y-auto">
          ${LANG_OPTIONS.map(opt => {
            const exists = book.notes.includes(opt.code);
            const isGeneratingThis = book.generatingLang === opt.code;
            return `
              <div class="flex items-center justify-between px-2.5 py-1.5 rounded-xl hover:bg-[#f8fafc] text-[12.5px]">
                <span class="text-on-surface">${opt.label}</span>
                ${exists
                  ? `<button type="button" disabled class="px-2.5 py-1 rounded-full bg-black/[0.04] text-ink-muted/70 text-[11px] cursor-not-allowed">${esc(t('library.generated'))}</button>`
                  : `<button type="button" data-action="generate-lang" data-id="${book.id}" data-lang="${opt.code}" ${book.generatingLang ? 'disabled' : ''} class="px-2.5 py-1 rounded-full bg-obsidian hover:bg-[#1e293b] text-white text-[11px] transition-colors">${isGeneratingThis ? esc(t('library.generating')) : esc(t('library.generate'))}</button>`
                }
              </div>
            `;
          }).join('')}
        </div>
      </div>
    ` : '';

    const genDropdownBtn = `
      <div class="relative ${mode === 'grid' ? 'flex-1 basis-[132px] min-w-0' : ''}" data-dropdown-wrap>
        <button type="button" data-action="toggle-gen-dropdown" data-id="${book.id}" class="${mode === 'grid' ? 'w-full justify-center min-w-0' : ''} inline-flex items-center gap-1 h-8 px-3 rounded-full bg-white/90 hover:bg-white border border-black/[0.06] text-on-surface text-[12px] transition-colors">
          <span class="truncate">${book.generatingLang ? esc(t('library.generating')) : esc(t('library.generateNote'))}</span>
          <span class="material-symbols-outlined text-[14px] text-on-surface-variant shrink-0">expand_more</span>
        </button>
        ${genDropdownHtml}
      </div>
    `;

    const favBtn = (sizeClass = 'w-6 h-6', iconSize = 'text-[14px]') => `
      <button type="button" data-action="toggle-fav" data-id="${book.id}" class="${sizeClass} rounded-full hover:bg-black/[0.05] inline-flex items-center justify-center transition-colors shrink-0" title="${esc(book.isFavorite ? t('library.unfavorite') : t('library.favorite'))}">
        <span class="material-symbols-outlined ${iconSize} ${book.isFavorite ? 'text-[#e11d48]' : 'text-ink-muted hover:text-on-surface'}" ${book.isFavorite ? 'style="font-variation-settings: \'FILL\' 1;"' : ''}>favorite</span>
      </button>
    `;

    if (mode === 'grid') {
      const deleteBookLink = book.isMine ? `
        <button type="button" data-action="delete-book" data-id="${book.id}" class="inline-flex items-center justify-center text-ink-muted hover:text-[#be123c] transition-colors shrink-0" title="${esc(t('library.deleteBook'))}">
          <span class="material-symbols-outlined text-[13px]">delete_outline</span>
        </button>
      ` : '';

      return `
        <div class="flex flex-col gap-2.5">
          <div class="flex flex-wrap items-center gap-2">
            ${enterNoteBtn}
            ${genDropdownBtn}
          </div>
          <div class="pt-2.5 border-t border-black/[0.06] flex items-center justify-between gap-2">
            <div class="inline-flex items-center gap-1 text-[11.5px] text-ink-muted truncate">
              <span class="material-symbols-outlined text-[13px] text-on-surface-variant/70">person</span>
              <span class="truncate">${esc(book.owner)}</span>
            </div>
            <div class="flex items-center gap-2 shrink-0">
              ${favBtn('w-6 h-6', 'text-[14px]')}
              ${deleteBookLink}
            </div>
          </div>
        </div>
      `;
    }

    // List view inline actions
    const deleteBookBtn = book.isMine ? `
      <button type="button" data-action="delete-book" data-id="${book.id}" class="inline-flex items-center justify-center w-8 h-8 rounded-full bg-white/80 hover:bg-[#fff1f2] border border-black/[0.05] text-on-surface-variant hover:text-[#be123c] transition-colors" title="${esc(t('library.deleteBook'))}">
        <span class="material-symbols-outlined text-[14px]">delete_outline</span>
      </button>
    ` : '';

    return `${enterNoteBtn}${genDropdownBtn}${favBtn('w-8 h-8 bg-white/80 hover:bg-white border border-black/[0.05]', 'text-[15px]')}${deleteBookBtn}`;
  }

  function renderBooks() {
    const filtered = getFilteredBooks();
    const total = filtered.length;
    const totalPages = Math.max(1, Math.ceil(total / PAGE_SIZE));
    if (state.page > totalPages) state.page = totalPages;

    const startIdx = (state.page - 1) * PAGE_SIZE;
    const pageItems = filtered.slice(startIdx, startIdx + PAGE_SIZE);

    if (total === 0) {
      booksContainer.className = 'min-h-[280px] flex items-center justify-center';
      booksContainer.innerHTML = `
        <div class="text-center py-12 px-6 rounded-2xl bg-white/75 backdrop-blur-xl max-w-md w-full shadow-[0_12px_36px_-12px_rgba(22,28,39,0.06)]">
          <div class="w-12 h-12 rounded-2xl bg-rose-soft text-rose-accent flex items-center justify-center mx-auto mb-3">
            <span class="material-symbols-outlined text-[24px]">menu_book</span>
          </div>
          <p class="text-[15px] text-on-surface font-medium">${esc(t('library.emptyTitle'))}</p>
          <p class="text-[13px] text-on-surface-variant mt-1">${esc(t('library.emptyDesc'))}</p>
        </div>
      `;
    } else if (state.viewMode === 'grid') {
      booksContainer.className = 'grid grid-cols-1 sm:grid-cols-2 lg:grid-cols-4 gap-5';
      booksContainer.innerHTML = pageItems.map(book => `
        <article data-book-id="${book.id}" class="relative ${state.openDropdown === `gen:${book.id}` ? 'z-30' : ''} min-h-[348px] rounded-2xl bg-gradient-to-b from-white/92 via-white/75 to-[#fdf2f8]/60 backdrop-blur-2xl border border-white/90 border-l-[3px] border-l-black/[0.04] shadow-[inset_0_1px_0_rgba(255,255,255,0.95),0_4px_20px_rgba(22,28,39,0.025)] transition-all duration-300 ease-[cubic-bezier(0.22,1,0.36,1)] hover:-translate-y-1 hover:shadow-[inset_0_1px_0_rgba(255,255,255,1),0_12px_32px_rgba(22,28,39,0.055)] p-5 flex flex-col justify-between">
          <!-- 顶部：EPUB/PDF + 语言 tag ｜ 权限 + 收藏 -->
          <div class="flex items-center justify-between gap-2">
            <div class="flex items-center gap-1">
              <span class="px-2 py-0.5 rounded-md bg-black/[0.05] text-[10.5px] font-medium text-on-surface-variant tracking-wide">${esc(book.format)}</span>
              <span class="px-2 py-0.5 rounded-md bg-black/[0.05] text-[10.5px] text-on-surface-variant">${esc(book.bookLang)}</span>
            </div>
            <div class="flex items-center gap-1.5">
              ${renderVisibilityBadge(book)}
            </div>
          </div>

          <!-- 中部：书名、作者、页数与「笔记语言」标题+标签 -->
          <div class="my-auto flex flex-col gap-2.5 py-2">
            <div>
              <h3 class="text-[16px] text-on-surface font-medium leading-snug line-clamp-2">${esc(displayTitle(book.title))}</h3>
              <p class="text-[12.5px] text-ink-muted mt-1 truncate">${esc(book.author)}</p>
            </div>
            <div class="text-[11px] text-ink-muted tabular-nums">
              ${book.pages ? `${book.pages} ${esc(t('library.pagesUnit'))} · ` : ''}${esc(book.updatedAt)}
            </div>
            <div class="flex flex-col gap-1.5 pt-1 border-t border-black/[0.05]">
              <div class="text-[11.5px] font-medium text-on-surface">${esc(t('library.noteLanguages'))}</div>
              <div class="flex flex-wrap items-center gap-1">
                ${renderNotesBadges(book.notes, book.reference)}
              </div>
            </div>
          </div>

          <!-- 底部操作区：查看笔记 + 生成笔记 ▾ ｜ 所有者 + 收藏 + 删除书籍 -->
          ${renderBookActions(book, 'grid')}
        </article>
      `).join('');
    } else {
      // 列表视图
      booksContainer.className = 'flex flex-col gap-3.5';
      booksContainer.innerHTML = pageItems.map(book => `
        <article data-book-id="${book.id}" class="relative ${state.openDropdown === `gen:${book.id}` ? 'z-30' : ''} bg-white/85 backdrop-blur-2xl rounded-2xl px-5 py-4 shadow-[0_4px_20px_rgba(22,28,39,0.025)] border border-white/80 transition-all duration-300 ease-[cubic-bezier(0.22,1,0.36,1)] hover:-translate-y-0.5 hover:bg-white/95 hover:shadow-[0_10px_28px_rgba(22,28,39,0.05)] flex flex-col lg:flex-row lg:items-center justify-between gap-4">
          <div class="flex items-start sm:items-center gap-4 min-w-0 flex-1">
            <div class="w-11 h-16 rounded-lg bg-gradient-to-b from-white/95 to-[#fdf2f8]/60 border border-black/[0.06] border-l-[3px] border-l-black/[0.1] flex flex-col items-center justify-center gap-0.5 shrink-0 shadow-sm">
              <span class="text-[10px] font-medium text-on-surface">${esc(book.format)}</span>
              <span class="text-[9.5px] text-ink-muted">${esc(book.bookLang)}</span>
            </div>

            <div class="min-w-0 flex-1 flex flex-col gap-1.5">
              <div class="flex flex-wrap items-center gap-2">
                <h3 class="text-[15px] text-on-surface font-medium truncate">${esc(displayTitle(book.title))}</h3>
                ${renderVisibilityBadge(book)}
              </div>
              <div class="flex flex-wrap items-center gap-x-3 gap-y-1 text-[12px] text-ink-muted tabular-nums">
                ${book.author ? `<span>${esc(book.author)}</span><span>·</span>` : ''}
                <span>${esc(t('library.ownerLabel'))}：${esc(book.owner)}</span>
                ${book.pages ? `<span>·</span><span>${book.pages} ${esc(t('library.pagesUnit'))}</span>` : ''}
                <span>·</span>
                <span>${esc(book.updatedAt)}</span>
              </div>
              <div class="flex flex-wrap items-center gap-1.5 pt-0.5">
                <span class="text-[11.5px] text-ink-muted mr-0.5">${esc(t('library.noteLanguages'))}:</span>
                ${renderNotesBadges(book.notes, book.reference)}
              </div>
            </div>
          </div>

          <div class="flex flex-wrap items-center gap-2 shrink-0">
            ${renderBookActions(book, 'list')}
          </div>
        </article>
      `).join('');
    }

    bindBookActions();
    renderPagination(total, startIdx, pageItems.length, totalPages);
  }

  function renderPagination(total, startIdx, count, totalPages) {
    // 文案表里只放纯文本与插值变量，不放 HTML 标签：
    // 这里用 textContent 写入，避免把翻译字符串当 HTML 解析。
    paginationCountText.textContent = total === 0
      ? t('library.countZero', { total: 0 })
      : t('library.countRange', { from: startIdx + 1, to: startIdx + count, total });

    const prevDisabled = state.page <= 1;
    const nextDisabled = state.page >= totalPages;

    let pagesHtml = `
      <button type="button" data-page="${state.page - 1}" ${prevDisabled ? 'disabled' : ''} class="w-8 h-8 rounded-full flex items-center justify-center transition-colors ${
        prevDisabled ? 'bg-black/[0.04] text-outline/50 cursor-not-allowed' : 'bg-white hover:bg-[#f1f5f9] text-on-surface shadow-sm'
      }">
        <span class="material-symbols-outlined text-[18px]">chevron_left</span>
      </button>
    `;

    for (let p = 1; p <= totalPages; p++) {
      const active = p === state.page;
      pagesHtml += `
        <button type="button" data-page="${p}" class="w-8 h-8 rounded-full text-[12.5px] tabular-nums flex items-center justify-center transition-colors ${
          active ? 'bg-obsidian text-white shadow-sm' : 'bg-white/80 hover:bg-white text-on-surface-variant'
        }">${p}</button>
      `;
    }

    pagesHtml += `
      <button type="button" data-page="${state.page + 1}" ${nextDisabled ? 'disabled' : ''} class="w-8 h-8 rounded-full flex items-center justify-center transition-colors ${
        nextDisabled ? 'bg-black/[0.04] text-outline/50 cursor-not-allowed' : 'bg-white hover:bg-[#f1f5f9] text-on-surface shadow-sm'
      }">
        <span class="material-symbols-outlined text-[18px]">chevron_right</span>
      </button>
    `;

    paginationControls.innerHTML = pagesHtml;
    paginationControls.querySelectorAll('button[data-page]').forEach(btn => {
      btn.addEventListener('click', () => {
        if (btn.disabled) return;
        state.page = Number(btn.dataset.page);
        state.openDropdown = null;
        renderBooks();
        window.scrollTo({ top: 220, behavior: 'smooth' });
      });
    });
  }

  /* ---------------------------------------------------------- 真实数据与操作 */

  /** 请求 JSON。 */
  async function api(url, options) {
    const res = await fetch(url, options);
    const data = await res.json().catch(() => ({}));
    if (!res.ok) { const _e = new Error(window.PawreadI18n ? window.PawreadI18n.errorText(data, res.status) : (data.error || `HTTP ${res.status}`)); _e.errorCode = data.error_code || ''; _e.errorParams = data.error_params || {}; throw _e; }
    return data;
  }

  /** POST JSON。 */
  function postJson(url, body) {
    return api(url, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: body ? JSON.stringify(body) : undefined,
    });
  }

  /** 从服务端重新加载书库。 */
  async function reload() {
    console.log('[pawread][library] reload:start', window.location.href);
    const data = await api('/api/library');
    books = (data.books || []).map(adaptBook);
    ownerId = data.owner_id || 0;
    console.log('[pawread][library] reload:done', {
      count: books.length,
      titles: books.map(b => b.title)
    });
    renderAll();
  }

  function openConfirmModal(actionType, book) {
    pendingAction = { actionType, bookId: book.id };
    const safeTitle = esc(displayTitle(book.title));

    if (actionType === 'toggle-visibility') {
      const targetPublic = !book.isVisiblePublic;
      confirmStatusPill.innerHTML = targetPublic
        ? `<span>${esc(t('library.privateTag'))}</span><span class="text-ink-muted/50">→</span><span class="text-on-surface font-semibold">${esc(t('library.publicTag'))}</span>`
        : `<span>${esc(t('library.publicTag'))}</span><span class="text-ink-muted/50">→</span><span class="text-on-surface font-semibold">${esc(t('library.privateTag'))}</span>`;
      confirmTitle.textContent = targetPublic ? t('library.confirmPublicTitle') : t('library.confirmPrivateTitle');
      confirmMessage.innerHTML = targetPublic
        ? t('library.confirmPublicMsg', { title: `<span class="font-medium text-on-surface">《${safeTitle}》</span>` })
        : t('library.confirmPrivateMsg', { title: `<span class="font-medium text-on-surface">《${safeTitle}》</span>` });
    } else if (actionType === 'delete-book') {
      confirmStatusPill.innerHTML = `<span class="w-1.5 h-1.5 rounded-full bg-on-surface"></span><span>${esc(t('library.transferPill'))}</span>`;
      confirmTitle.textContent = t('library.confirmDeleteTitle');
      confirmMessage.innerHTML = t('library.confirmDeleteMsg', { title: `<span class="font-medium text-on-surface">《${safeTitle}》</span>` });
    }

    confirmOkBtn.className = 'h-9 px-5 rounded-full bg-obsidian hover:bg-obsidian/85 text-[13px] font-medium text-white transition-colors cursor-pointer';
    confirmModal.classList.remove('hidden');
  }

  function closeConfirmModal() {
    confirmModal.classList.add('hidden');
    pendingAction = null;
  }

  confirmCancelBtn.addEventListener('click', closeConfirmModal);
  confirmModal.addEventListener('click', (e) => {
    if (e.target === confirmModal) closeConfirmModal();
  });

  confirmOkBtn.addEventListener('click', async () => {
    if (!pendingAction) return;
    const { actionType, bookId } = pendingAction;
    const book = books.find(b => b.id === bookId);
    closeConfirmModal();
    if (!book) return;

    try {
      if (actionType === 'toggle-visibility') {
        const next = book.isVisiblePublic ? 'private' : 'public';
        await postJson(`/api/books/${bookId}/visibility`, { visibility: next });
        showToast(next === 'public' ? t('library.toastPublic') : t('library.toastPrivate'));
      } else if (actionType === 'delete-book') {
        await postJson(`/api/books/${bookId}/delete`);
        showToast(t('library.toastDeleted'), 'danger');
      }
      await reload();
    } catch (err) {
      showToast(err.message, 'danger');
    }
  });

  function trackEvent(eventName, extra) {
    if (window.PawreadExperiment && typeof window.PawreadExperiment.trackWithAssignment === 'function') {
      window.PawreadExperiment.trackWithAssignment(eventName, extra);
    }
  }

  function loginError(error) {
    const code = error && (error.data && error.data.error_code || error.errorCode || error.code);
    const status = error && error.status;
    return String(code) === '1001' || status === 401;
  }

  function toastLoginRequired() {
    showToast(t('error.1001'), 'danger');
  }

  async function handleGenerateLoginRequired(book, language) {
    trackEvent('login_required_seen', {
      experiment: 'AB3', variant: 'AUTO',
      book_id: book.id, book_title: book.title, language
    });
    const assignment = window.PawreadExperiment && typeof window.PawreadExperiment.getAssignment === 'function'
      ? await window.PawreadExperiment.getAssignment()
      : { login: 'A' };
    if (assignment.login === 'A') {
      toastLoginRequired();
      return;
    }
    trackEvent('login_redirect', {
      experiment: 'AB3', variant: assignment.login,
      book_id: book.id, book_title: book.title, language
    });
    await postJson('/api/welcome/pending-action', {
      kind: 'book_generate',
      book_id: book.id,
      book_title: book.title,
      note_language: language,
      source: 'library_generate',
      variant: assignment.login
    }).catch(() => {});
    window.location.href = '/login?next=' + encodeURIComponent('/library');
  }

  function bindBookActions() {
    booksContainer.querySelectorAll('button[data-action]').forEach(btn => {
      btn.addEventListener('click', async (e) => {
        e.stopPropagation();
        const id = btn.dataset.id;
        const action = btn.dataset.action;
        const book = books.find(b => b.id === id);
        if (!book) return;

        if (action === 'toggle-fav') {
          try {
            const data = await postJson(`/api/books/${id}/favorite`);
            book.isFavorite = !!data.is_favorite;
            showToast(book.isFavorite ? t('library.toastFavorited', { title: displayTitle(book.title) }) : t('library.toastUnfavorited', { title: displayTitle(book.title) }));
            renderAll();
          } catch (err) {
            showToast(err.message, 'danger');
          }
        } else if (action === 'enter-note') {
          if (btn.dataset.href) location.href = btn.dataset.href;
        } else if (action === 'toggle-gen-dropdown') {
          const key = `gen:${id}`;
          state.openDropdown = state.openDropdown === key ? null : key;
          renderBooks();
        } else if (action === 'generate-lang') {
          const langCode = btn.dataset.lang;
          if (!langCode || book.notes.includes(langCode) || book.generatingLang) return;
          book.generatingLang = langCode;
          state.openDropdown = null;
          renderBooks();
          trackEvent('generate_click', {
            experiment: 'AB3', variant: 'AUTO',
            book_id: id, book_title: book.title, language: langCode
          });
          try {
            await postJson(`/api/books/${id}/notes`, { language: langCode });
            showToast(t('library.toastGenerateStarted', { lang: LANG_LABEL_MAP[langCode] || langCode }));
          } catch (err) {
            if (loginError(err)) {
              await handleGenerateLoginRequired(book, langCode);
            } else {
              showToast(err.message, 'danger');
            }
          } finally {
            book.generatingLang = null;
            await reload();
          }
        } else if (action === 'toggle-visibility' || action === 'delete-book') {
          state.openDropdown = null;
          openConfirmModal(action, book);
        }
      });
    });
  }

  // 事件绑定
  onlyWithNotesCheckbox.addEventListener('change', () => {
    state.onlyWithNotes = onlyWithNotesCheckbox.checked;
    state.page = 1;
    renderAll();
  });

  langFilterBtn.addEventListener('click', (e) => {
    e.stopPropagation();
    langFilterDropdown.classList.toggle('hidden');
  });

  resetLangFilterBtn.addEventListener('click', () => {
    state.selectedLangs = [];
    state.page = 1;
    renderAll();
  });

  viewGridBtn.addEventListener('click', () => {
    state.viewMode = 'grid';
    renderAll();
  });

  viewListBtn.addEventListener('click', () => {
    state.viewMode = 'list';
    renderAll();
  });

  searchInput.addEventListener('input', () => {
    state.search = searchInput.value;
    clearSearchBtn.classList.toggle('hidden', !state.search);
    clearSearchBtn.classList.toggle('inline-flex', !!state.search);
    state.page = 1;
    renderBooks();
  });

  clearSearchBtn.addEventListener('click', () => {
    searchInput.value = '';
    state.search = '';
    clearSearchBtn.classList.add('hidden');
    clearSearchBtn.classList.remove('inline-flex');
    state.page = 1;
    renderBooks();
  });

  window.addEventListener('pawread:langchange', () => {
    T.applyDom();
    renderAll();
  });

  function renderAll() {
    renderCategoryTabs();
    renderFilterControls();
    renderBooks();
    revealTargetBook();
  }

  function revealTargetBook() {
    const params = new URLSearchParams(window.location.search);
    const targetId = params.get('book_id');
    const targetTitle = params.get('book_title');
    console.log('[pawread][library] reveal:start', {
      href: window.location.href,
      targetId,
      targetTitle,
      booksCount: books.length
    });
    if (!targetId && !targetTitle) {
      console.log('[pawread][library] reveal:skip-no-param');
      return;
    }

    const normalize = (value) => String(value || '').trim().toLowerCase().replace(/\s+/g, ' ');
    const wantedId = normalize(targetId);
    const wantedTitle = normalize(targetTitle);
    const matchesWanted = (value) => {
      const normalized = normalize(value);
      return (wantedId && normalized === wantedId) ||
        (wantedTitle && normalized === wantedTitle);
    };

    state.category = 'all';
    state.onlyWithNotes = false;
    state.selectedLangs = [];
    state.search = '';
    state.page = 1;
    if (searchInput) searchInput.value = '';
    if (clearSearchBtn) {
      clearSearchBtn.classList.add('hidden');
      clearSearchBtn.classList.remove('inline-flex');
    }

    const target = books.find(b => matchesWanted(b.id) || matchesWanted(b.title));
    console.log('[pawread][library] reveal:target', target ? {
      id: target.id,
      title: target.title
    } : null);

    renderBooks();

    // 目标书可能在第 N 页：先算它在当前筛选结果中的位置，再跳到那一页。
    if (target) {
      const filtered = getFilteredBooks();
      const index = filtered.findIndex(b => normalize(b.id) === normalize(target.id));
      if (index >= 0) {
        state.page = Math.floor(index / PAGE_SIZE) + 1;
        console.log('[pawread][library] reveal:page', {
          index,
          page: state.page,
          total: filtered.length
        });
        renderBooks();
      }
    } else if (wantedTitle) {
      state.search = wantedTitle;
      if (searchInput) searchInput.value = targetTitle;
      if (clearSearchBtn) {
        clearSearchBtn.classList.remove('hidden');
        clearSearchBtn.classList.add('inline-flex');
      }
      console.log('[pawread][library] reveal:fallbackSearch', state.search);
      renderBooks();
    }

    const cards = Array.from(booksContainer.querySelectorAll('article[data-book-id]'));
    console.log('[pawread][library] reveal:cards', {
      count: cards.length,
      cards: cards.map(el => ({
        id: el.dataset.bookId,
        title: el.querySelector('h3')?.textContent?.trim() || ''
      }))
    });

    let card = target
      ? cards.find(el => normalize(el.dataset.bookId) === normalize(target.id))
      : null;
    if (!card && target) {
      const targetTitleNormalized = normalize(target.title);
      card = cards.find(el => normalize(el.querySelector('h3')?.textContent) === targetTitleNormalized);
    }
    console.log('[pawread][library] reveal:matched-card', card ? {
      id: card.dataset.bookId,
      title: card.querySelector('h3')?.textContent?.trim() || ''
    } : null);
    if (!card) {
      console.warn('[pawread][library] reveal:no-card');
      trackEvent('library_target_match_failed', {
        experiment: 'AB2', variant: 'AUTO',
        target_book_title: targetTitle || '', reason: 'no_card'
      });
      return;
    }
    cards.forEach(el => el.classList.remove('library-target-highlight'));
    card.classList.add('library-target-highlight');
    card.scrollIntoView({ behavior: 'smooth', block: 'center' });
    trackEvent('library_target_highlighted', {
      experiment: 'AB2', variant: 'AUTO',
      book_id: card.dataset.bookId, book_title: targetTitle || target.title, matched: true
    });
    console.log('[pawread][library] reveal:highlighted', {
      id: card.dataset.bookId,
      title: card.querySelector('h3')?.textContent?.trim() || ''
    });
  }

  T.applyDom();
  trackEvent('library_page_view', { experiment: 'AB2', variant: 'AUTO' });
  reload().then(() => trackEvent('library_books_loaded', {
    experiment: 'AB2', variant: 'AUTO', count: books.length
  })).catch(e => {
    booksContainer.className = 'min-h-[280px] flex items-center justify-center';
    booksContainer.innerHTML = `
      <div class="text-center py-12 px-6 rounded-2xl bg-white/75 backdrop-blur-xl max-w-md w-full">
        <p class="text-[14px] text-on-surface-variant">${esc(e.message)}</p>
      </div>`;
  });
})();
