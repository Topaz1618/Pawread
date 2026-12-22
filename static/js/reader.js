/* 阅读页：侧边栏书单 + 目录 + Markdown 渲染 + 标题折叠
 *
 * 样式全部来自模板的 utility 类名，
 * 这里只负责生成 DOM 与数据绑定。
 */

(function () {
  'use strict';

  const T = window.PawreadI18n;
  const t = T.t;

  const BOOK_ID = window.PAWREAD_BOOK_ID || '';
  // 从任务卡片点进来时 URL 带 `?task_id=`（或 `?note_id=`）——
  // 直接显示那条任务的版本，不再按语言猜。
  const INITIAL_TASK_ID = new URLSearchParams(location.search).get('task_id') || '';
  const INITIAL_NOTE_ID = new URLSearchParams(location.search).get('note_id') || '';
  const mdRoot = document.getElementById('mdRoot');
  // 滚动容器 —— 正文区的滚动发生在这里，
  // 不是 window。侧边栏是 flex 兄弟节点，页面整体不滚。
  const readerMain = document.getElementById('readerScroller')
    || document.getElementById('readerMain') || window;
  const sideList = document.getElementById('sideList');
  const sideToc = document.getElementById('sideToc');
  const readerEmpty = document.getElementById('readerEmpty');

  /* 侧边栏：收起、过滤范围下拉。 */
  const sideBar = document.getElementById('sideBar');
  const sideBrandRow = document.getElementById('sideBrandRow');
  const sideToggle = document.getElementById('sideToggle');
  const sideToggleIcon = document.getElementById('sideToggleIcon');
  const sideOnlineBadge = document.getElementById('sideOnlineBadge');
  const scopeTrigger = document.getElementById('scopeTrigger');
  const scopeMenu = document.getElementById('scopeMenu');
  const scopeOptions = document.getElementById('scopeOptions');
  // 当前范围在浮层里高亮，按钮上不再显示文字 ——
  // 螺丝图标没有空间放标签，选中项在浮层里有 check 标记。

  /* 顶栏界面语言 —— 与 task5 保持一致。 */
  const headerLangDropdown = document.getElementById('headerLangDropdown');
  const headerLangTrigger = document.getElementById('headerLangTrigger');
  const headerLangFlag = document.getElementById('headerLangFlag');
  const headerLangLabel = document.getElementById('headerLangLabel');
  const headerLangChevron = document.getElementById('headerLangChevron');
  const headerLangMenu = document.getElementById('headerLangMenu');
  const headerLangOptions = document.getElementById('headerLangOptions');

  /** 全部书（侧边栏用）。 */
  let books = [];

  /** 当前打开的书籍标识。
   *
   * **与 `BOOK_ID` 分开** —— `BOOK_ID` 是模板注入的初始值，
   * 动态切换书籍后它不会变。选中状态、笔记请求、阅读进度
   * 一律以本变量为准。
   */
  let currentReference = BOOK_ID;

  /** 当前书籍的请求序号。
   *
   * **用来丢弃过期响应** —— 快速连点两本书时，
   * 先发出的请求可能后返回。只认最后一次请求的结果，
   * 避免旧内容盖掉新内容。
   */
  let requestSequence = 0;

  /**
   * 生成期间是否自动跟随到底部。
   *
   * **生成中默认定位到底部** —— 笔记是边生成边写出来的，
   * 最新内容在正文底部。用户在生成期间不用手动翻，就能
   * 看到新产出的部分和实时进度。
   *
   * 用户主动往上翻就关掉这个开关 —— 强制拽回底部会打断阅读。
   *
   * **声明在这里而不是生成进度那一节** —— 滚动监听器
   * （`saveProgress` 的判断）在文件更早的位置就会用到它，
   * `let` 声明之前访问会抛 `ReferenceError`。
   */
  let liveAutoScrolling = false;

  /** 正在加载的书籍标识。加载中不接受重复点击。 */
  let pendingReference = '';

  /* ---------------------------------------------------------- Markdown */

  if (window.marked) {
    window.marked.setOptions({
      gfm: true,
      breaks: false,
      headerIds: false,
      mangle: false,
    });
  }

  /** 渲染 Markdown。
   *
   * @param {string} md Markdown 原文
   * @returns {string} HTML
   */
  function renderMd(md) {
    if (window.marked) {
      const html = window.marked.parse(md);
      return window.DOMPurify ? window.DOMPurify.sanitize(html) : html.replace(/<script[\s\S]*?<\/script>/gi, '').replace(/ on\w+="[^"]*"/gi, '').replace(/ javascript:/gi, '');
    }
    // 没有 marked 时退回最简渲染，至少标题能看
    return '<pre>' + esc(md) + '</pre>';
  }

  /** 目录里的锚点跳转 —— 标题统一生成 id。 */
  function slugifyAnchor(text) {
    return String(text).trim().toLowerCase()
      .replace(/[^\w一-龥]+/g, '-')
      .replace(/^-+|-+$/g, '');
  }

  /** 给渲染后的标题补 id。 */
  function addHeadingIds(root) {
    const seen = {};
    root.querySelectorAll('h1, h2, h3, h4').forEach(h => {
      let id = slugifyAnchor(h.textContent) || 'section';
      if (seen[id]) { seen[id] += 1; id = `${id}-${seen[id]}`; }
      else { seen[id] = 1; }
      h.id = id;
    });
  }

  /* ---------------------------------------------------------- 标题折叠 */

  /** 判断一个节点是不是标题元素。
   *
   * @param {Node} node 节点。
   * @returns {boolean} 是 H1-H6 返回 true。
   */
  function isHeadingNode(node) {
    return node.nodeType === 1 && /^H[1-6]$/.test(node.tagName);
  }

  /** 取标题的层级。
   *
   * @param {HTMLElement} heading 标题元素。
   * @returns {number} 1-6。
   */
  function headingLevel(heading) {
    return Number(heading.tagName.slice(1));
  }

  /**
   * 把标题与其后的内容包成可折叠的章节。
   *
   * **按章节折叠** —— 点标题收起「该标题到下一个同级或更高级
   * 标题之间」的全部内容。收起时内容整体隐藏，
   * 标题自己留着（带一个指示状态的箭头）。
   *
   * **用递归而不是平铺** —— 一个 H2 的章节里可以含 H3 的章节，
   * H3 的章节又要含 H4 的章节。平铺的话收起 H2 会把 H3 的
   * 章节拆散，收起 H3 时它已经不在原来的位置上。
   *
   * @param {Node[]} nodes 同级节点列表。
   * @returns {Node[]} 包装后的节点列表。
   */
  function nestSections(nodes) {
    const result = [];
    let index = 0;

    while (index < nodes.length) {
      const node = nodes[index];
      if (!isHeadingNode(node)) {
        // 普通内容（段落、列表、引用块）—— 原样保留。
        result.push(node);
        index += 1;
        continue;
      }

      const level = headingLevel(node);

      // 章节的终点 —— 下一个同级或更高级的标题。
      let end = index + 1;
      while (end < nodes.length) {
        const candidate = nodes[end];
        if (isHeadingNode(candidate) && headingLevel(candidate) <= level) break;
        end += 1;
      }

      // 章节内部再递归 —— 更深的标题各自成节。
      const inner = nestSections(nodes.slice(index + 1, end));

      const section = document.createElement('div');
      section.className = 'md-section';
      section.setAttribute('data-fold-state', 'open');

      // 标题本身变成可点的。
      node.setAttribute('data-collapsible', 'true');
      node.setAttribute('role', 'button');
      node.setAttribute('tabindex', '0');
      node.setAttribute('aria-expanded', 'true');

      // 标题文字包一层 —— 标题变成 flex 布局，
      // 箭头图标与文字各占一格，文字自己换行。
      const text = document.createElement('span');
      text.className = 'md-heading-text';
      while (node.firstChild) text.appendChild(node.firstChild);
      node.appendChild(text);

      // 箭头图标 —— 折叠时旋转。
      // **图标形状由 CSS 的 `::before` 生成** —— 这里不放文本节点，
      // 文本节点会混进标题的 `textContent`，目录里会多出
      // 「keyboard_arrow_down」这样的脏字。
      const icon = document.createElement('span');
      icon.className = 'material-symbols-outlined';
      icon.setAttribute('data-fold-icon', '');
      icon.setAttribute('aria-hidden', 'true');
      node.insertBefore(icon, text);

      // 内容包一层 —— 收起时整体隐藏。
      const content = document.createElement('div');
      content.setAttribute('data-fold-content', '');
      inner.forEach(child => content.appendChild(child));

      section.appendChild(node);
      section.appendChild(content);

      result.push(section);
      index = end;
    }
    return result;
  }

  /**
   * 把正文里的标题变成可折叠的。
   *
   * @param {HTMLElement} root 正文容器。
   */
  function makeHeadingsCollapsible(root) {
    const nodes = Array.from(root.childNodes);
    if (!nodes.some(isHeadingNode)) return;

    const nested = nestSections(nodes);

    // 清空后按新顺序放回去 —— 包装过程中节点被搬过家，
    // 直接 append 会打乱顺序。
    root.textContent = '';
    nested.forEach(node => root.appendChild(node));
  }

  /**
   * 切换某个标题的折叠状态。
   *
   * @param {HTMLElement} heading 标题元素。
   */
  function toggleHeading(heading) {
    const section = heading.closest('[data-fold-state]');
    if (!section) return;
    const closed = section.getAttribute('data-fold-state') === 'closed';
    section.setAttribute('data-fold-state', closed ? 'open' : 'closed');
    heading.setAttribute('aria-expanded', closed ? 'true' : 'false');
  }

  /**
   * 展开某个标题的全部祖先章节。
   *
   * **点目录跳到折叠着的章节时要用** —— 否则跳过去了，
   * 但那一节是收着的，看不到内容。
   *
   * @param {HTMLElement} heading 目标标题。
   */
  function revealHeading(heading) {
    let node = heading.parentElement;
    while (node && node !== mdRoot) {
      if (node.getAttribute && node.getAttribute('data-fold-state') === 'closed') {
        node.setAttribute('data-fold-state', 'open');
        const h = node.querySelector('[data-collapsible]');
        if (h) h.setAttribute('aria-expanded', 'true');
      }
      node = node.parentElement;
    }
  }

  /* ---------------------------------------------------------- 侧边栏目录 */

  /**
   * 清掉标题里的点线尾巴。
   *
   * 笔记的章节标题是从原书的目录页抄下来的，带一长串点线
   * （「1. Introduction .........」）。进目录里既占地方又没信息量。
   *
   * @param {string} text 标题原文。
   * @returns {string} 去掉尾部点线与空白的标题。
   */
  function cleanHeadingLabel(text) {
    return (text || '').replace(/[.\s·…]{3,}\s*$/, '').trim();
  }

  /**
   * 渲染当前书的目录 —— 按层级缩进。
   *
   * **目录挂在自己那本书的名下** —— 侧边栏是书的列表，
   * 目录是那本书的内部结构，混成两块独立的列表就分不清谁是谁的。
   *
   * @param {HTMLElement} root 正文容器。
   * @returns {string} 目录的 HTML 片段；没有标题时返回空串。
   */
  function renderTocHtml(root) {
    // 收录 H2-H4 —— H1 是书名本身，侧边栏已经用书名占了位。
    const headings = Array.from(root.querySelectorAll('h2, h3, h4'));
    if (!headings.length) return '';

    return headings.map(h => {
      const level = Number(h.tagName.slice(1));
      // 缩进按层级 —— H2 缩进一档，H3 两档，H4 三档。
      const indent = 'pl-' + (level * 2 + 2);
      // **取标题文字专用的那个 span** —— 标题里还有折叠图标，
      // 直接读 `textContent` 会把图标一起带出来。
      const textEl = h.querySelector('.md-heading-text');
      const label = cleanHeadingLabel((textEl || h).textContent);
      if (!label) return '';
      return `<a class="block ${indent} py-1 font-label-sm text-[11.5px] text-on-surface-variant/80 hover:text-on-surface transition-colors leading-snug truncate"
                 href="#${esc(h.id)}" data-toc-target="${esc(h.id)}"
                 title="${esc(label)}">${esc(label)}</a>`;
    }).filter(Boolean).join('');
  }

  /* ---------------------------------------------------------- 侧边栏 */

  /** 当前的书单过滤范围：`all` / `mine` / `public`。 */
  const scopeStorageKey = 'pawread:pawnotes:scope';

  /** 读取用户上次选择的书单范围，非法值统一回退到 All。 */
  function savedScope() {
    try {
      const value = localStorage.getItem(scopeStorageKey);
      if (value === 'all' || value === 'mine' || value === 'public') return value;
    } catch (e) { /* 隐私模式下读不了，用默认值 */ }
    return 'all';
  }

  // 默认展示全部 —— 只要当前用户能读某本书的笔记，它就应该出现在侧边栏。
  let scope = savedScope();

  /** 当前书的目录 HTML 片段。
   *
   * 目录跟着正文一起变 —— 正文渲染完才知道有哪些标题。
   * 渲染侧边栏时直接拼到当前书那一行下面。
   */
  let tocCache = '';

  /** 目录当前是展开还是收起。
   *
   * 点书名可以收起目录 —— 目录可能有几十条，占掉侧栏大半空间，
   * 用户想先看看书单时不该被目录挤走。
   */
  let tocExpanded = true;

  /**
   * 切换当前书目录的展开 / 收起。
   *
   * @param {string} reference 那本书的标识。
   */
  function toggleToc(reference) {
    if (reference !== currentReference) return;
    tocExpanded = !tocExpanded;
    renderSide();
  }

  /** 渲染侧边栏书单 —— 结构照搬 Pawrune 的 `#recentReadingsList`。 */
  function renderSide() {
    // **排序按「我能先读什么」**：
    //   1. 有已完成笔记的；
    //   2. 有进行中任务的（还没内容，但它在跑）；
    //   3. 其余的。
    function rank(book) {
      if (book.has_note) return 0;
      if (book.in_progress_task && book.in_progress_task.task_id) return 1;
      return 2;
    }
    const sorted = books.slice().sort((a, b) => rank(a) - rank(b));
    if (!sorted.length) {
      sideList.innerHTML = `<div class="px-3 py-2 text-xs text-on-surface-variant/70 leading-relaxed">${esc(t('reader.noNote'))}</div>`;
      return;
    }
    sideList.innerHTML = sorted.map(b => {
      // 原书名做主标题（下划线换成空格），作者做副标题
      const title = displayTitle(b.title);
      const sub = b.author
        ? `<span class="block font-label-sm text-[10px] text-on-surface-variant/70 mt-0.5 truncate">${esc(b.author)}</span>`
        : '';
      // 选中态比对的是 `currentReference` —— 动态切换后 `BOOK_ID` 不再准确。
      // **选中态不加圆角也不加阴影** —— 书名是纯文字列表项，
      // 加了阴影像浮起来一块卡片，列表就散了。
      const active = b.reference === currentReference;
      const rowClass = active
        ? 'bg-white text-on-surface font-medium'
        : 'text-on-surface-variant hover:bg-white/70 hover:text-on-surface';
      // 笔记语言 —— 标题是什么语言写的，标出来。
      const langBadge = b.note_language
        ? `<span class="font-label-sm text-[9px] uppercase tracking-wider text-on-surface-variant/60 shrink-0">${esc(b.note_language)}</span>`
        : '';
      // **进行中与已完成分开表达**：
      //   进行中 → 进度百分比，不带「没有笔记」的沙漏；
      //   没笔记也没任务 → 沙漏。
      const task = b.in_progress_task || {};
      let badge = '';
      let progressLine = '';
      if (!b.has_note && task.task_id) {
        const percent = Math.max(0, Math.min(100, Number(task.progress) || 0));
        badge = `<span class="font-label-sm text-[9px] tabular-nums text-[#9d5b74] shrink-0">${percent}%</span>`;
        progressLine = `<span class="block h-0.5 mt-1 rounded-full bg-[#e9d5ff] overflow-hidden"><span class="block h-full bg-[#c084fc]" style="width:${percent}%"></span></span>`;
      } else if (!b.has_note) {
        badge = `<span class="material-symbols-outlined text-[14px] shrink-0 opacity-40" title="${esc(t('reader.noNote'))}">hourglass_empty</span>`;
      }

      // **目录挂在当前这本书的名下** —— 侧边栏是书的列表，
      // 目录是那本书的内部结构。当前书的那一行后面直接接目录，
      // 别的书不挂目录（不然侧边栏会长到没法看）。
      // `tocExpanded` 为假时只渲染标题行 —— 用户手动收起过了。
      const tocHtml = (active && tocExpanded) ? (tocCache || '') : '';

      return `<div class="group" data-book-row="${esc(b.reference)}">
        <div class="flex items-center justify-between px-3 py-2 text-xs transition-all ${rowClass}">
          <a class="flex items-center gap-2 min-w-0 flex-1"
             href="/pawnotes/${encodeURIComponent(b.reference)}"
             data-reference="${esc(b.reference)}">
            <span class="material-symbols-outlined text-[17px] shrink-0 opacity-70">menu_book</span>
            <span class="min-w-0 flex-1">
              <span class="block truncate">${esc(title)}</span>
              ${sub}
              ${progressLine}
            </span>
          </a>
          ${langBadge}
          ${badge}
        </div>
        ${tocHtml ? `<nav class="side-toc flex flex-col gap-0.5 mb-1.5">${tocHtml}</nav>` : ''}
      </div>`;
    }).join('');
  }

  /**
   * 资源分类的滑动按钮。
   *
   * **滑块是绝对定位的白底药丸** —— 位置由实际选中项的
   * `offsetLeft` / `offsetWidth` 算出来，不是写死的百分比。
   * 三个标签的文字长度不一样（全部 / 我的书 / 公共库），
   * 写死百分比会让滑块跟文字对不齐。
   */
  function renderScopeOptions(counts) {
    if (!scopeOptions) return;
    const items = [
      { value: 'all', key: 'reader.scopeAll' },
      { value: 'mine', key: 'reader.scopeMine' },
      { value: 'public', key: 'reader.scopePublic' },
    ];
    scopeOptions.innerHTML = items.map(item => {
      const active = item.value === scope;
      const count = (counts || {})[item.value] ?? 0;
      // 选中项压在**黑色滑块**上，所以文字要翻成白色；
      // 未选中项在白槽上，用中性灰。计数同步换色，避免压在黑块上还是深色。
      return `
        <button type="button" role="tab" aria-selected="${active}" data-scope="${item.value}"
          class="relative z-10 flex-1 flex items-center justify-center gap-1 px-2 py-1 rounded-full font-label text-[12px] transition-colors cursor-pointer ${active ? 'text-white font-semibold' : 'text-ink-muted hover:text-[#161C27]'}">
          <span class="truncate">${esc(t(item.key))}</span>
          <span class="font-label text-[10px] ${active ? 'text-white/70' : 'text-stone-400'}">${esc(String(count))}</span>
        </button>`;
    }).join('');
    // DOM 写完再量 —— 此刻才有真实的 offsetWidth。
    syncScopeThumb(false);
  }

  /**
   * 把滑块移到当前选中项下面。
   *
   * @param {boolean} animated 是否带过渡动画。首次渲染不带。
   */
  function syncScopeThumb(animated) {
    const thumb = document.getElementById('scopeSegmentedThumb');
    const activeBtn = scopeOptions
      ? scopeOptions.querySelector('[data-scope][aria-selected="true"]')
      : null;
    if (!thumb || !activeBtn) return;
    const track = thumb.parentElement;
    const left = activeBtn.offsetLeft;
    const width = activeBtn.offsetWidth;
    if (!animated) {
      thumb.style.transition = 'none';
    }
    thumb.style.left = left + 'px';
    thumb.style.width = width + 'px';
    if (!animated) {
      // 强制回流，让下一帧的过渡从当前位置开始 —— 否则首次会「飞」过去。
      void thumb.offsetWidth;
      thumb.style.transition = '';
    }
  }

  /* ---------------------------------------------------------- 笔记背景色 */

  /**
   * 笔记背景色板。
   *
   * 这些是笔记类应用常见的纸张色 —— 米黄、草绿、纯白、淡紫。
   * 每一项给的是**整个右栏的底色**（顶栏 + 正文），
   * 页面整体的渐变背景只在选「无背景」时才透出来。
   */
  const PAPER_COLORS = [
    { value: 'none', labelKey: 'reader.paperNone', bg: '', dot: 'bg-white border border-black/10' },
    { value: 'cream', labelKey: 'reader.paperCream', bg: '#FDF8F0', dot: 'bg-[#FDF8F0] border border-[#E8DCC8]' },
    { value: 'sage', labelKey: 'reader.paperSage', bg: '#F2F7F2', dot: 'bg-[#F2F7F2] border border-[#D8E4D8]' },
    { value: 'white', labelKey: 'reader.paperWhite', bg: '#FFFFFF', dot: 'bg-white border border-black/10' },
    { value: 'lilac', labelKey: 'reader.paperLilac', bg: '#F7F4FC', dot: 'bg-[#F7F4FC] border border-[#E1D8F0]' },
    { value: 'rose', labelKey: 'reader.paperRose', bg: '#FDF4F5', dot: 'bg-[#FDF4F5] border border-[#F0D8DC]' },
    { value: 'grey', labelKey: 'reader.paperGrey', bg: '#F6F6F7', dot: 'bg-[#F6F6F7] border border-[#E2E2E6]' },
    // 墨黑是深色纸 —— 正文颜色要整体反过来，加 `paper-dark` 类。
    { value: 'ink', labelKey: 'reader.paperInk', bg: '#1E1B2E', dot: 'bg-[#1E1B2E] border border-black/30', dark: true },
  ];

  /** 当前选中的背景色。 */
  let paperColor = 'none';

  /** 渲染背景色选择器。 */
  function renderPaperOptions() {
    const box = document.getElementById('paperOptions');
    if (!box) return;
    box.innerHTML = PAPER_COLORS.map(item => {
      const active = item.value === paperColor;
      return `
        <button type="button" data-paper="${item.value}" title="${esc(t(item.labelKey))}" aria-label="${esc(t(item.labelKey))}"
          class="group relative h-8 rounded-lg ${item.dot} transition-transform hover:scale-110 ${active ? 'ring-2 ring-[#BE185D] ring-offset-1' : ''}">
          ${item.value === 'none'
            ? '<span class="absolute inset-0 flex items-center justify-center"><span class="material-symbols-outlined text-[15px] text-black/25">block</span></span>'
            : ''}
        </button>`;
    }).join('');
  }

  /**
   * 应用背景色。
   *
   * **底色加在 `#readerMain` 上** —— 它铺满整个右栏，
   * **包括顶栏**。顶栏与正文是同一个「纸」，
   * 顶栏自己再叠一层半透明白底就会跟正文差出一道接缝。
   * 加在 `#mdRoot` 上不行 —— 那只包住文字块，文字四周还是原来的渐变白，
   * 看起来像给一段文字打了底色，而不是给「纸」换了个颜色。
   * 侧边栏不在这个容器里，所以不受影响。
   *
   * @param {string} value 背景色的标识。
   */
  function applyPaperColor(value) {
    paperColor = value;
    const item = PAPER_COLORS.find(p => p.value === value);
    const main = document.getElementById('readerMain');
    const paper = document.getElementById('readerPaper');
    if (!main) return;
    main.style.background = item && item.bg ? item.bg : '';
    // 正文容器也跟着 —— 滚动时它的背景要跟纸一致，
    // 否则滚到底会露出下面一层的旧颜色。
    if (paper) paper.style.background = item && item.bg ? item.bg : '';
    // 深色纸要整体翻色 —— 类名给 CSS 里的 `.paper-dark` 规则用。
    // 类名加在 `main` 上，CSS 规则才能选中里面的文字和顶栏。
    main.classList.toggle('paper-dark', !!(item && item.dark));
    try { localStorage.setItem('pawread:paper', value); }
    catch (e) { /* 隐私模式下写不了，忽略 */ }
    renderPaperOptions();
  }

  /** 开合阅读设置浮层。 */
  function setScopeMenuOpen(open) {
    if (!scopeMenu || !scopeTrigger) return;
    scopeMenu.classList.toggle('hidden', !open);
    scopeTrigger.setAttribute('aria-expanded', open ? 'true' : 'false');
    // 浮层刚打开时滑块的位置可能还没量准 —— 重新对一次。
    if (open) syncScopeThumb(true);
  }

  /** 拉一次书单。 */
  function loadSide() {
    return api(`/api/pawnotes/books?scope=${encodeURIComponent(scope)}`)
      .then(data => {
        books = data.books || [];
        renderScopeOptions(data.counts);
        renderSide();
        scheduleSideRefresh();
      })
      .catch(err => {
        // 侧边栏失败不阻塞正文 —— 但要明确告诉用户是接口失败，
        // 否则空列表会被误认为「书库里没有书」。
        books = [];
        scheduleSideRefresh();
        sideList.innerHTML = `<div class="font-body-md text-body-md text-on-surface-variant px-space-sm py-space-sm">
          <div class="text-[#9d5b74]">${esc(err.message || t('reader.loadFailed'))}</div>
          <div class="mt-1 font-label-sm text-label-sm opacity-70">${esc(t('reader.loadFailed'))}</div>
        </div>`;
      });
  }

  /* ---------------------------------------------------------- 侧边栏刷新 */

  //: 侧边栏自动刷新定时器。
  let sideRefreshTimer = null;

  /**
   * 安排下一次书单刷新。
   *
   * **为什么要自动刷新**：任务在后台跑，进度写在 `reading_task` 里。
   * 不刷新的话，侧边栏会一直停在打开页面那一刻的状态：
   * 刚创建的书不出现，进度百分比不动，完成之后也不变。
   *
   * 间隔 15 秒；页面隐藏时跳过这一轮，回来后再拉。
   *
   * @returns {void}
   */
  function scheduleSideRefresh() {
    if (sideRefreshTimer) return;
    sideRefreshTimer = setInterval(() => {
      if (document.hidden) return;
      loadSide();
    }, 15000);
  }

  /* ---------------------------------------------------------- 侧边栏收起 */

  /** 侧边栏是否收起。 */
  let sidebarCollapsed = false;

  /**
   * 收起或展开侧边栏。
   *
   * **就地变窄，不是滑出屏幕** —— 与 Pawrune 的
   * `templates/_archive/stitch/pawrune_chat_v5.html` 同一套做法。
   * 滑出屏幕会让页面位置跳一下，用户看着像卡了。
   *
   * 侧边栏是 flex 兄弟节点，宽度一变主区自己贴过来，
   * 不需要 `padding-left` 之类的偏移。
   */
  function setSidebarCollapsed(collapsed) {
    sidebarCollapsed = collapsed;
    if (!sideBar) return;
    sideBar.setAttribute('data-collapsed', collapsed ? 'true' : 'false');
    sideBar.classList.toggle('w-24', collapsed);
    sideBar.classList.toggle('w-72', !collapsed);
    sideBar.classList.toggle('p-3', collapsed);
    sideBar.classList.toggle('p-5', !collapsed);

    // 收起后只保留顶部操作；整块隐藏列表和账户，避免残留图标与分隔线。
    ['sideBooksSection', 'sideAccountSection'].forEach(id => {
      const section = document.getElementById(id);
      if (section) {
        section.classList.toggle('hidden', collapsed);
        section.classList.toggle('flex', !collapsed);
      }
    });

    // 收起时宽度放不下文字标签 —— 统一隐藏。
    document.querySelectorAll('[data-side-label]').forEach(node => {
      node.classList.toggle('hidden', collapsed);
    });
    // 品牌区在收起时竖排 —— 只剩图标。
    if (sideBrandRow) {
      sideBrandRow.classList.toggle('flex-col', collapsed);
      sideBrandRow.classList.toggle('gap-3', collapsed);
      sideBrandRow.classList.toggle('justify-between', !collapsed);
      sideBrandRow.classList.toggle('justify-center', collapsed);
    }
    // 状态徽章与底部状态胶囊在收起时整块隐藏。
    if (sideOnlineBadge) sideOnlineBadge.classList.toggle('hidden', collapsed);

    // 主按钮在收起时只留图标。
    const backBtn = document.getElementById('sideBackBtn');
    if (backBtn) {
      backBtn.classList.toggle('w-full', !collapsed);
      backBtn.classList.toggle('w-16', collapsed);
      backBtn.classList.toggle('self-center', collapsed);
      backBtn.classList.toggle('px-2', collapsed);
      backBtn.classList.toggle('px-4', !collapsed);
      backBtn.classList.toggle('justify-center', true);
    }

    if (sideToggleIcon) {
      sideToggleIcon.textContent = collapsed ? 'chevron_right' : 'chevron_left';
    }
    if (sideToggle) {
      const label = collapsed
        ? t('reader.expandSidebar') : t('reader.collapseSidebar');
      sideToggle.setAttribute('aria-label', label);
      sideToggle.setAttribute('aria-expanded', collapsed ? 'false' : 'true');
      sideToggle.title = label;
    }
    try { localStorage.setItem('pawread:sidebar', collapsed ? 'collapsed' : 'open'); }
    catch (e) { /* 隐私模式下写不了，忽略 */ }
  }

  /* ---------------------------------------------------------- 阅读位置 */

  /** 顶栏的阅读进度指示器。 */
  const progressRing = document.getElementById('readerProgressRing');
  const progressPercent = document.getElementById('readerProgressPercent');
  const remainingTimeLabel = document.getElementById('readerRemainingTime');
  let estimatedReadingMinutes = 0;

  /** 读进度。
   *
   * @returns {number} 0-1
   */
  function getProgress() {
    try {
      const raw = localStorage.getItem('pawread:progress:' + currentReference);
      return raw ? parseFloat(raw) || 0 : 0;
    } catch (e) { return 0; }
  }

  /** 当前滚动位置对应的进度比例。
   *
   * 滚动发生在正文容器 `#readerScroller` 上，不是 window ——
   * 侧边栏是 flex 兄弟节点，整页不滚。
   *
   * @returns {number} 0-1
   */
  function computeProgress() {
    const max = readerMain.scrollHeight - readerMain.clientHeight;
    if (max <= 0) return readerMain.scrollTop > 0 ? 1 : 0;
    return Math.min(1, Math.max(0, readerMain.scrollTop / max));
  }

  /** 按分钟数格式化剩余阅读时间。 */
  function formatRemainingMinutes(minutes) {
    const value = Math.max(0, Math.ceil(Number(minutes) || 0));
    if (value < 1) return t('reader.remainingLessThanMinute');
    if (value < 60) return t('reader.remainingMinutes', { minutes: value });
    if (value < 24 * 60) {
      const hours = Math.floor(value / 60);
      const restMinutes = value % 60;
      return restMinutes
        ? t('reader.remainingHoursMinutes', { hours, minutes: restMinutes })
        : t('reader.remainingHoursOnly', { hours });
    }
    if (value < 7 * 24 * 60) {
      const days = Math.floor(value / (24 * 60));
      const restHours = Math.floor((value % (24 * 60)) / 60);
      return restHours
        ? t('reader.remainingDaysHours', { days, hours: restHours })
        : t('reader.remainingDaysOnly', { days });
    }
    const weeks = Math.max(1, Math.round(value / (7 * 24 * 60)));
    return t('reader.remainingWeeks', { weeks });
  }

  /** 把进度画到顶栏的环上。 */
  function paintReadingProgress() {
    const p = computeProgress();
    if (progressRing) {
      progressRing.style.setProperty('--progress', (p * 100).toFixed(1) + '%');
    }
    if (progressPercent) {
      progressPercent.textContent = Math.round(p * 100) + '%';
    }
    if (remainingTimeLabel) {
      const minutes = Math.ceil(estimatedReadingMinutes * (1 - p));
      remainingTimeLabel.textContent = formatRemainingMinutes(minutes);
      remainingTimeLabel.title = t('reader.remainingEstimate');
    }
  }

  /** 存进度。
   *
   * ★ 来源要记 —— 「刷新后进度变成 0%」这个问题，
   * ★ 只有知道「这次保存是程序滚动触发的，还是用户滚动触发的」
   * ★ 才能定位。现在两个来源都写同一个地方，事后分不开。
   *
   * @param {string} [source] 来源标记。
   * @returns {void}
   */
  function saveProgress(source) {
    if (!currentReference || programmaticScroll || liveAutoScrolling || pendingReference) return;
    const p = computeProgress();
    try {
      localStorage.setItem('pawread:progress:' + currentReference, String(p));
    } catch (e) { /* 隐私模式下写不了，忽略 */ }
    pawreadLog('save_progress', {
      book: currentReference, progress: p.toFixed(4),
      source: source || 'unknown',
      scrollTop: readerMain.scrollTop,
      scrollHeight: readerMain.scrollHeight,
      clientHeight: readerMain.clientHeight,
    });
    // 后端也存一份，换设备能用
    api(`/api/notes/${encodeURIComponent(currentReference)}/progress`, {
      method: 'POST', body: { progress: p },
    }).catch(() => { /* 存不上不影响阅读 */ });
  }

  let saveTimer = null;
  let programmaticScroll = false;
  let scrollSequence = 0;
  let previousScrollTop = readerMain.scrollTop;

  function positionReader(top) {
    const sequence = ++scrollSequence;
    programmaticScroll = true;
    if (saveTimer) clearTimeout(saveTimer);
    readerMain.scrollTop = top;
    previousScrollTop = readerMain.scrollTop;
    requestAnimationFrame(() => requestAnimationFrame(() => {
      if (sequence === scrollSequence) programmaticScroll = false;
    }));
  }

  // 监听滚动容器本身 —— window 不再滚。
  readerMain.addEventListener('scroll', () => {
    paintReadingProgress();
    const top = readerMain.scrollTop;
    const movedUp = top < previousScrollTop - 2;
    previousScrollTop = top;
    if (programmaticScroll || pendingReference) return;
    if (liveAutoScrolling && movedUp) {
      liveAutoScrolling = false;
      pawreadLog('scroll_bottom_disabled', { reason: 'user_scrolled_up', scroll_top: top });
    }
    // **生成期间的自动滚动不写进度** —— 那是程序把用户拽到底部，
    // 不是用户自己读到的位置。写进去会让生成完成后的定位
    // 直接跳到底部，而不是回到用户原本读的地方。
    if (liveAutoScrolling) {
      pawreadLog('scroll_skip_save', { reason: 'live_auto_scrolling',
        scrollTop: readerMain.scrollTop });
      return;
    }
    if (saveTimer) clearTimeout(saveTimer);
    saveTimer = setTimeout(() => saveProgress('user_scroll'), 800);
  }, { passive: true });

  /** 恢复滚动位置。
   *
   * ★ 三个数都要记 —— 「读到的比例 p」、「请求设置的 scrollTop」、
   * ★ 「设置之后的实际 scrollTop」。
   * ★ 这三个不一致，就是「恢复失败」的证据：
   * ★ 常见情况是设了 scrollTop 但 `scrollHeight` 还没长出来，
   * ★ 浏览器把 scrollTop 夹到了 0。
   *
   * @returns {void}
   */
  function restoreProgress() {
    paintReadingProgress();
    const p = getProgress();
    const maxScroll = readerMain.scrollHeight - readerMain.clientHeight;
    let requested = null;
    if (Number.isFinite(p)) {
      requested = Math.max(0, maxScroll) * Math.min(1, Math.max(0, p));
      positionReader(requested);
    }
    const actual = readerMain.scrollTop;
    paintReadingProgress();
    pawreadLog('restore_progress', {
      book: currentReference,
      stored_progress: p.toFixed(4),
      max_scroll: maxScroll,
      requested_scroll_top: requested === null ? 'null' : Math.round(requested),
      actual_scroll_top: actual,
      scroll_height: readerMain.scrollHeight,
      client_height: readerMain.clientHeight,
      matched: requested === null ? 'skipped' : (Math.abs(actual - requested) < 2),
    });
  }

  /* ---------------------------------------------------------- 快捷键 */

  document.addEventListener('keydown', ev => {
    if (ev.target.matches('input, textarea, select')) return;
    if (ev.key === 'Escape') { location.href = '/library'; }
    if (ev.key === 'j' || ev.key === 'ArrowDown') {
      readerMain.scrollBy({ top: 120, behavior: 'smooth' });
    }
    if (ev.key === 'k' || ev.key === 'ArrowUp') {
      readerMain.scrollBy({ top: -120, behavior: 'smooth' });
    }
  });

  /* ---------------------------------------------------------- 生成进度 */

  const liveProgress = document.getElementById('liveProgress');
  const liveStage1Bar = document.getElementById('liveStage1Bar');
  const liveStage1Percent = document.getElementById('liveStage1Percent');
  const liveStage1Detail = document.getElementById('liveStage1Detail');
  const liveStage2Bar = document.getElementById('liveStage2Bar');
  const liveStage2Percent = document.getElementById('liveStage2Percent');
  const liveStage2Detail = document.getElementById('liveStage2Detail');
  const liveChunkCount = document.getElementById('liveChunkCount');

  /** 轮询计时器。 */
  let liveTimer = null;

  /**
   * 渲染正文。
   *
   * @param {string} md Markdown 原文。
   */
  function renderNote(md) {
    const beforeHeight = readerMain.scrollHeight;
    const beforeTop = readerMain.scrollTop;
    mdRoot.innerHTML = renderMd(md || '');
    // 估算当前已加载正文的阅读时间：中日韩文字按字符计，其余按词计。
    // 这是展示用估算值，不代表用户的实际阅读速度。
    const text = mdRoot.textContent || '';
    const characterCount = (text.match(/[\p{Script=Han}\p{Script=Hiragana}\p{Script=Katakana}\p{Script=Hangul}]/gu) || []).length;
    const wordCount = (text.replace(/[\p{Script=Han}\p{Script=Hiragana}\p{Script=Katakana}\p{Script=Hangul}]/gu, ' ').match(/[\p{L}\p{N}]+/gu) || []).length;
    estimatedReadingMinutes = characterCount / 300 + wordCount / 200;
    addHeadingIds(mdRoot);
    mdRoot.querySelectorAll('img').forEach(img => { img.loading = 'lazy'; });
    mdRoot.querySelectorAll('table').forEach(tb => {
      const wrap = document.createElement('div');
      wrap.style.overflowX = 'auto';
      tb.parentNode.insertBefore(wrap, tb);
      wrap.appendChild(tb);
    });
    // 标题变成可折叠的 —— 必须在表格包装之后，
    // 否则被包进表格的节点会干扰章节划分。
    makeHeadingsCollapsible(mdRoot);
    // 背景色 —— 正文重绘后要重新贴一次（innerHTML 赋值会清掉行内样式）。
    applyPaperColor(paperColor);
    // 目录跟着正文一起更新 —— 目录挂在当前书的名下。
    tocCache = renderTocHtml(mdRoot);
    // 目录重新出来时默认展开 —— 用户收起的是上一本书的目录。
    tocExpanded = true;
    renderSide();
    // Replacing the document can itself dispatch a scroll event.
    positionReader(beforeTop);
    paintReadingProgress();
    // ★ 重绘会让文档变高 —— 「底部」是移动的靶子。
    // ★ 记下高度变化，下一条日志就能解释「为什么贴底贴不准」。
    pawreadLog('render_note', {
      book: currentReference,
      md_chars: (md || '').length,
      height_before: beforeHeight,
      height_after: readerMain.scrollHeight,
      scroll_top_before: beforeTop,
      scroll_top_after: readerMain.scrollTop,
    });
  }

  /**
   * 阶段说明文字 —— 按当前界面语言渲染。
   *
   * **后端给的是「翻译键 + 参数」**，`stageX_detail` 只是中文兜底。
   * 直接显示原文的话，英文界面里这一段就是中文。
   *
   * @param {string} key 翻译键。
   * @param {string} paramsJson 插值参数（JSON 串）。
   * @param {string} fallback 后端给的中文原文。
   * @returns {string} 说明文字。
   */
  function resolveProgressDetail(key, paramsJson, fallback) {
    if (!key) return fallback || '';
    let params = {};
    if (paramsJson) {
      try { params = JSON.parse(paramsJson); } catch (e) { params = {}; }
    }
    const translated = t(key, params);
    return translated && translated !== key ? translated : (fallback || '');
  }

  /**
   * 更新两条进度条。
   *
   * @param {object} data 接口返回的数据。
   */
  function paintProgress(data) {
    if (!liveProgress) return;
    const stage1 = Number(data.stage1_progress) || 0;
    const stage2 = Number(data.stage2_progress) || 0;
    if (liveStage1Bar) liveStage1Bar.style.width = stage1 + '%';
    if (liveStage1Percent) liveStage1Percent.textContent = stage1 + '%';
    if (liveStage2Bar) liveStage2Bar.style.width = stage2 + '%';
    if (liveStage2Percent) liveStage2Percent.textContent = stage2 + '%';
    if (liveStage1Detail) {
      liveStage1Detail.textContent = resolveProgressDetail(
        data.stage1_detail_key, data.stage1_detail_params,
        data.stage1_detail);
    }
    if (liveStage2Detail) {
      liveStage2Detail.textContent = resolveProgressDetail(
        data.stage2_detail_key, data.stage2_detail_params,
        data.stage2_detail);
    }
    if (liveChunkCount) {
      liveChunkCount.textContent = data.total
        ? t('reader.chunksDone', { done: data.finished || 0, total: data.total })
        : '';
    }
  }

  /**
   * 拉一次生成中的笔记与进度。
   *
   * **笔记还在生成时要持续轮询** —— WebSocket 推送的是任务状态，
   * 笔记正文是另一个接口。轮询间隔 3 秒，笔记完成后停。
   */
  async function pollLive() {
    let data;
    const reference = currentReference;
    const sequence = requestSequence;
    const started = Date.now();
    try {
      const params = new URLSearchParams();
      if (selectedVersion.note_id) params.set('note_id', selectedVersion.note_id);
      if (selectedVersion.task_id) params.set('task_id', selectedVersion.task_id);
      // 界面语言 —— 后端按它优先挑同语言的笔记版本。
      if (T.getLang && T.getLang()) params.set('lang', T.getLang());
      const query = params.toString() ? `?${params.toString()}` : '';
      data = await api(`/api/notes/${encodeURIComponent(reference)}/live${query}`);
      if (sequence !== requestSequence || reference !== currentReference) return;
      // 轮询期间后端可能切到另一条（任务刚完成）—— 同样以它为准。
      applyLiveVersion(data);
    } catch (e) {
      if (sequence !== requestSequence || reference !== currentReference) return;
      // 没有正在生成的任务 —— 停掉轮询，回到普通阅读。
      pawreadLog('poll_live_failed', { book: currentReference,
        ms: Date.now() - started, error: String(e && e.message || e) });
      stopLive();
      return;
    }
    paintProgress(data);
    // ★ 每轮都记 —— 「进度条不动」到底是后端没推进，
    // ★ 还是前端没渲染，这一条能分清。
    pawreadLog('poll_live', {
      book: currentReference,
      ms: Date.now() - started,
      live: data.live,
      finished: data.finished,
      total: data.total,
      stage1: data.stage1_progress,
      stage2: data.stage2_progress,
      markdown_len: (data.markdown || '').length,
      scroll_top: readerMain.scrollTop,
      scroll_height: readerMain.scrollHeight,
      distance_from_bottom: readerMain.scrollHeight
        - readerMain.scrollTop - readerMain.clientHeight,
    });
    if (data.markdown) renderNote(data.markdown);
    if (!data.live) {
      // 笔记生成完了 —— 进度条可以撤掉。
      stopLive();
      if (liveProgress) liveProgress.classList.add('hidden');
      // 生成结束 —— 回到用户自己读到的那一页。
      //
      // ★ 这里不能再调 `scrollToTop()` ——
      // ★ `restoreProgress()` 刚把 `scrollTop` 设成保存的位置，
      // ★ `scrollToTop()` 紧接着把它设成 0，触发 scroll 监听。
      // ★ 那一刻 `liveAutoScrolling` 已经是 false，滚动事件就
      // ★ 被当成「用户自己滚的」，防抖 800ms 后把 0 写进
      // ★ localStorage —— 5% 的阅读进度刷新后就变成 0%。
      // ★ 只留 `restoreProgress()`。
      liveAutoScrolling = false;
      pawreadLog('live_finished', { book: currentReference });
      restoreProgress();
    } else {
      // 还在生成 —— 跟着最新产出的内容滚到底部，
      // 用户能一边读一边看进度。
      scrollToBottomIfLive();
    }
  }

  /**
   * 生成期间自动滚到底部。
   *
   * **只在用户没有手动往上滚的时候跟** —— 用户主动往上翻
   * 去看已产出的内容，就不该被强行拽回底部。
   *
   * **怎么判断「用户往上翻了」** —— 看离底部的距离，
   * 但要排除「刚进来、内容还没渲染完」这种情况：
   * 初次进入时正文还没画出来，`scrollHeight` 小得离谱，
   * 距离自然大于阈值，这时如果照「用户翻了」的逻辑处理，
   * 自动跟随就被自己关掉了，进度条在底部永远定位不过去。
   *
   * @returns {void}
   */
  function scrollToBottomIfLive() {
    if (!liveAutoScrolling) {
      pawreadLog('scroll_bottom_skip', { reason: 'auto_scrolling_off' });
      return;
    }
    // 到底了（或已经贴着底）—— 直接贴紧底部。
    const distance = readerMain.scrollHeight
      - readerMain.scrollTop - readerMain.clientHeight;
    if (liveAutoScrolling) {
      positionReader(readerMain.scrollHeight);
      pawreadLog('scroll_bottom_pinned', {
        distance: Math.round(distance),
        scroll_top: readerMain.scrollTop,
        scroll_height: readerMain.scrollHeight,
      });
      return;
    }
  }

  /** 滚到顶部。 */
  function scrollToTop() {
    readerMain.scrollTop = 0;
    paintReadingProgress();
  }


  /** 开始轮询。 */
  function startLive() {
    if (liveTimer) return;
    liveTimer = setInterval(pollLive, 3000);
  }

  /** 停掉轮询。 */
  function stopLive() {
    if (!liveTimer) return;
    clearInterval(liveTimer);
    liveTimer = null;
  }

  /* ---------------------------------------------------------- 书籍切换 */

  /** 显示正文，隐藏空态引导。 */
  function showBody() {
    if (mdRoot) mdRoot.classList.remove('hidden');
    if (readerEmpty) readerEmpty.classList.add('hidden');
  }

  /** 显示空态引导，隐藏正文。 */
  function showEmpty() {
    if (mdRoot) mdRoot.classList.add('hidden');
    if (readerEmpty) readerEmpty.classList.remove('hidden');
    // 没有书就没有目录。
    tocCache = '';
    renderSide();
  }


  /**
   * 打开一本书 —— 拉笔记、渲染正文、同步地址栏。
   *
   * **不整页刷新** —— 侧边栏点击只换右侧内容。
   *
   * @param {string} reference 书籍标识。
   * @param {object} [options] 选项
   * @param {boolean} [options.pushState] 是否写入历史记录。默认 true。
   * @returns {Promise<void>} 加载完成。
   */
  async function openBook(reference, options) {
    const push = !options || options.pushState !== false;
    if (saveTimer) clearTimeout(saveTimer);
    stopLive();

    if (!reference) {
      // 没有选中书籍 —— 回到阅读首页状态。
      currentReference = '';
      selectedVersion = { note_id: '', task_id: '' };
      displayedVersion = { note_id: '', task_id: '', language: '' };
      noteVersions = [];
      renderNoteTaskMenu();
      stopLive();
      showEmpty();
      renderSide();
      if (push) history.pushState({ reference: '' }, '', '/pawnotes');
      return;
    }

    // 已经在加载同一本 —— 忽略重复点击。
    if (pendingReference === reference) return;

    // 序号 +1 —— 本次请求的凭据。响应回来时序号对不上就丢弃。
    requestSequence += 1;
    const sequence = requestSequence;
    pendingReference = reference;
    // 换书了 —— 之前选中的版本属于上一本书，清掉。
    // **首次打开保留 URL 指定的版本**（从任务卡片点进来时带的
    // `task_id` / `note_id`），不能一进来就被清掉。
    // **URL 没带版本时，恢复这本书上次看的版本** —— 刷新后保持不变，
    // 而不是每次都回到界面语言的那条。
    if (reference !== currentReference) {
      if (initialSelectionPending) {
        initialSelectionPending = false;
      } else {
        const saved = loadSavedNoteVersion(reference);
        selectedVersion = saved
          ? { note_id: saved.note_id, task_id: saved.task_id }
          : { note_id: '', task_id: '' };
      }
      noteVersions = [];
      displayedVersion = { note_id: '', task_id: '', language: '' };
      renderNoteTaskMenu();
    }
    currentReference = reference;
    // 换书了 —— 目录重新展开。用户收起的是上一本书的目录。
    tocExpanded = true;
    renderSide();

    try {
      const liveStarted = Date.now();
      const params = new URLSearchParams();
      if (selectedVersion.note_id) params.set('note_id', selectedVersion.note_id);
      if (selectedVersion.task_id) params.set('task_id', selectedVersion.task_id);
      // 界面语言 —— 后端按它优先挑同语言的笔记版本。
      if (T.getLang && T.getLang()) params.set('lang', T.getLang());
      const query = params.toString() ? `?${params.toString()}` : '';
      const data = await api(`/api/notes/${encodeURIComponent(reference)}/live${query}`);
      // 过期响应 —— 用户已经切到别的书了，丢弃。
      if (sequence !== requestSequence) return;

      // 后端实际返回的版本是唯一事实来源 —— 用它校正 header 与本地记录。
      applyLiveVersion(data);

      // ★ 打开这本书时的一切 —— 存下来的进度是多少、
      // ★ 后端说是不是在生成、进度到哪了。
      pawreadLog('open_book', {
        book: reference,
        ms: Date.now() - liveStarted,
        stored_progress: getProgress().toFixed(4),
        live: data.live,
        finished: data.finished,
        total: data.total,
        stage2: data.stage2_progress,
        markdown_len: (data.markdown || '').length,
      });

      if (data.live) {
        // 笔记还在生成 —— 显示进度条并持续轮询。
        showBody();
        if (liveProgress) liveProgress.classList.remove('hidden');
        paintProgress(data);
        if (data.markdown) {
          renderNote(data.markdown);
        } else {
          mdRoot.innerHTML = `<div class="font-body-md text-body-md text-on-surface-variant py-space-lg text-center">${esc(t('reader.livePending'))}</div>`;
        }
        // 生成中 —— 打开自动跟随并立刻定位到底部。
        // 用户从顶部进来，先看到的是已产出的最新内容与进度。
        liveAutoScrolling = true;
        scrollToBottomIfLive();
        startLive();
      } else {
        // 没有正在生成的任务 —— 普通阅读。
        stopLive();
        liveAutoScrolling = false;
        if (liveProgress) liveProgress.classList.add('hidden');
        showBody();
        renderNote(data.markdown || '');
        restoreProgress();
      }

      if (push) {
        history.pushState({ reference }, '',
                          `/pawnotes/${encodeURIComponent(reference)}`);
      }
      // 版本列表跟着当前书刷新。
      loadNoteVersions();
    } catch (e) {
      if (sequence !== requestSequence) return;
      showBody();
      mdRoot.innerHTML = `
        <div class="text-center py-space-xl">
          <div class="w-12 h-12 mx-auto rounded-full bg-pink-50 border border-pink-200/60 flex items-center justify-center mb-space-md">
            <span class="material-symbols-outlined text-[#9d5b74] text-[24px]">error</span>
          </div>
          <div class="font-body-md text-body-md text-on-surface-variant">${esc(e.message)}</div>
          <a class="inline-block mt-space-md px-space-md py-2 rounded-full bg-[#000000] text-white font-label-md text-label-md"
             href="/library">${esc(t('reader.back'))}</a>
        </div>`;
    } finally {
      // 只有最后一次请求能清掉 pending。
      if (sequence === requestSequence) pendingReference = '';
    }
  }

  /* ------------------------------------------- 顶栏界面语言（带国旗） */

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
    { value: 'cn', flag: HEADER_LANG_FLAGS.cn, label: '中文' },
    { value: 'en', flag: HEADER_LANG_FLAGS.en, label: 'English' },
    { value: 'es', flag: HEADER_LANG_FLAGS.es, label: 'Español' },
    { value: 'de', flag: HEADER_LANG_FLAGS.de, label: 'Deutsch' },
    { value: 'ja', flag: HEADER_LANG_FLAGS.ja, label: '日本語' },
    { value: 'ko', flag: HEADER_LANG_FLAGS.ko, label: '한국어' },
    { value: 'fr', flag: HEADER_LANG_FLAGS.fr, label: 'Français' },
  ];

  /** 当前界面语言。 */
  let currentHeaderLang = T.getLang();

  /** 渲染顶栏界面语言选项。 */
  function renderHeaderLangOptions() {
    if (!headerLangOptions) return;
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
    if (!headerLangMenu || !headerLangTrigger) return;
    headerLangMenu.classList.toggle('hidden', !open);
    headerLangTrigger.setAttribute('aria-expanded', open ? 'true' : 'false');
    if (headerLangChevron) {
      headerLangChevron.style.transform = open ? 'rotate(180deg)' : 'rotate(0deg)';
    }
    headerLangTrigger.classList.toggle('border-pink-300', open);
    headerLangTrigger.classList.toggle('bg-white', open);
  }

  /** 把顶栏的语言按钮同步成页面当前的界面语言。 */
  function syncHeaderLang() {
    currentHeaderLang = T.getLang();
    const found = HEADER_LANGS.find((item) => item.value === currentHeaderLang);
    if (found) {
      if (headerLangFlag) headerLangFlag.innerHTML = found.flag;
      if (headerLangLabel) headerLangLabel.textContent = found.label;
    }
    renderHeaderLangOptions();
  }

  // 展示用菜单仅开合，不改变当前笔记语言或任务。
  const noteSelectionMenus = [
    { wrapper: document.getElementById('noteTaskDropdown'),
      trigger: document.getElementById('noteTaskTrigger'),
      menu: document.getElementById('noteTaskMenu') },
  ];

  /* ------------------------------------- 笔记版本下拉框 */

  const noteTaskLabel = document.getElementById('noteTaskLabel');
  const noteTaskMeta = document.getElementById('noteTaskMeta');
  const noteTaskRing = document.getElementById('noteTaskRing');
  const noteTaskMetaWrap = document.getElementById('noteTaskMetaWrap');
  const noteTaskOptions = document.getElementById('noteTaskOptions');
  const noteTaskCount = document.getElementById('noteTaskCount');

  /** 后端返回的版本列表。 */
  let noteVersions = [];
  /** 当前选中的版本 `{ note_id, task_id }`；空表示由后端按语言挑默认。 */
  let selectedVersion = {
    note_id: INITIAL_NOTE_ID,
    task_id: INITIAL_TASK_ID,
  };
  /**
   * 后端最近一次实际返回的版本 `{ note_id, task_id, language }`。
   *
   * 正文由后端挑，下拉框由前端画 —— 只有把后端真实给出的那条
   * 记下来，两边才不会一个显示西语、一个英文。
   */
  let displayedVersion = {
    note_id: '',
    task_id: '',
    language: '',
  };
  /** 首次打开时 URL 指定的版本还没被用掉。 */
  let initialSelectionPending = Boolean(INITIAL_TASK_ID || INITIAL_NOTE_ID);

  /** 每本书记住的笔记版本在 localStorage 里的键。 */
  const NOTE_VERSION_STORAGE_PREFIX = 'pawread:note_version:';

  /**
   * 读某本书上次看的版本。
   *
   * @param {string} reference 书籍标识。
   * @returns {{note_id: string, task_id: string}|null} 没有记录时返回 null。
   */
  function loadSavedNoteVersion(reference) {
    if (!reference) return null;
    try {
      const raw = localStorage.getItem(NOTE_VERSION_STORAGE_PREFIX + reference);
      if (!raw) return null;
      const parsed = JSON.parse(raw);
      if (!parsed || typeof parsed !== 'object') return null;
      return {
        note_id: String(parsed.note_id || ''),
        task_id: String(parsed.task_id || ''),
      };
    } catch (e) {
      // 隐私模式下读不了，或存的不是合法 JSON —— 当作没记录。
      return null;
    }
  }

  /**
   * 记住某本书当前看的版本。
   *
   * @param {string} reference 书籍标识。
   * @param {{note_id: string, task_id: string}} version 版本。
   * @returns {void}
   */
  function saveNoteVersion(reference, version) {
    if (!reference) return;
    const noteId = String((version || {}).note_id || '');
    const taskId = String((version || {}).task_id || '');
    try {
      if (!noteId && !taskId) {
        localStorage.removeItem(NOTE_VERSION_STORAGE_PREFIX + reference);
        return;
      }
      localStorage.setItem(NOTE_VERSION_STORAGE_PREFIX + reference,
        JSON.stringify({ note_id: noteId, task_id: taskId }));
    } catch (e) {
      // 写不进去（隐私模式、配额满）就只影响「刷新后记住」，忽略。
    }
  }

  /**
   * 用后端返回的结果校正当前选中的版本。
   *
   * **后端是唯一事实来源**：本地记住的版本可能已被删除、
   * 设为私密或不属于当前用户，此时后端会回落到别的版本。
   * 前端必须以它实际给出的那条为准，否则 header 与正文会再次错位。
   *
   * @param {object} data `/live` 接口的响应。
   * @returns {void}
   */
  function applyLiveVersion(data) {
    if (!data) return;
    const backendNoteId = String(data.note_id || '');
    const backendTaskId = String(data.task_id || '');
    displayedVersion = {
      note_id: backendNoteId,
      task_id: backendTaskId,
      language: String(data.language || ''),
    };
    const currentNoteId = String(selectedVersion.note_id || '');
    const currentTaskId = String(selectedVersion.task_id || '');
    // 判定「还是同一条」的优先级与 versionMatchesSelection 一致：
    // 有 note_id 比 note_id，否则比 task_id。
    const sameSelection = currentNoteId
      ? Boolean(backendNoteId) && backendNoteId === currentNoteId
      : (Boolean(currentTaskId) && backendTaskId === currentTaskId);
    if (!sameSelection) {
      // 后端给的是另一条（过期、被删、无权限）或什么都没给。
      if (!backendNoteId && !backendTaskId) return;
      selectedVersion = { note_id: backendNoteId, task_id: backendTaskId };
      saveNoteVersion(currentReference, selectedVersion);
      renderNoteTaskMenu();
      return;
    }
    // 还是同一条 —— 只补齐前端缺的字段，不丢已有信息。
    const merged = {
      note_id: backendNoteId || currentNoteId,
      task_id: backendTaskId || currentTaskId,
    };
    if (merged.note_id === currentNoteId && merged.task_id === currentTaskId) {
      return;
    }
    selectedVersion = merged;
    saveNoteVersion(currentReference, selectedVersion);
    renderNoteTaskMenu();
  }
  /** 语言代码对应的显示名。 */
  const NOTE_LANG_NAMES = {
    zh: '中文', cn: '中文', en: 'English', es: 'Español',
    de: 'Deutsch', ja: '日本語', ko: '한국어', fr: 'Français',
  };
  function noteLangName(code) {
    return NOTE_LANG_NAMES[code] || code || 'N/A';
  }
  /**
   * 版本时间文本。
   *
   * 后端给的是 Unix 时间戳（字符串或数字），也可能是空串。
   * 直接显示会露出原始数字，这里按界面语言格式化。
   *
   * @param {string|number} value 时间戳。
   * @returns {string} 本地化文本；空值返回空串。
   */
  function formatVersionTime(value) {
    if (!value) return '';
    const number = Number(value);
    if (!Number.isFinite(number) || number <= 0) return String(value);
    const date = new Date(number * 1000);
    if (Number.isNaN(date.getTime())) return String(value);
    const localeMap = {
      cn: 'zh-CN', en: 'en-US', es: 'es-ES', de: 'de-DE',
      ja: 'ja-JP', ko: 'ko-KR', fr: 'fr-FR',
    };
    const locale = localeMap[T.getLang()] || 'en-US';
    const day = date.toLocaleDateString(locale, {
      month: 'short', day: '2-digit', year: 'numeric',
    });
    const time = date.toLocaleTimeString(locale, {
      hour: '2-digit', minute: '2-digit',
    });
    return `${day} ${time}`;
  }
  /** 版本状态转成一句话。 */
  function versionStatusText(v) {
    if (v.running) return t('reader.versionRunning', { percent: v.progress || 0 });
    if (v.status === 'complete' || v.status === 'noted') return t('reader.versionDone');
    if (v.status === 'paused') {
      return t('reader.versionPaused', { percent: v.progress || 0 });
    }
    if (v.status === 'interrupted') return t('reader.versionInterrupted');
    if (v.status === 'failed') return t('reader.versionFailed');
    if (v.status === 'cancelled') return t('reader.versionCancelled');
    return t('reader.versionPending');
  }
  /**
   * 这一项是不是当前选中的版本。
   *
   * 有 `note_id` 时只认 `note_id`，否则认 `task_id` —— 进行中的版本
   * 只有任务 id。不用「任一匹配」，否则同一个任务的「进行中」与
   * 「已完成」两条会被同时高亮。
   *
   * @param {object} version 版本列表里的一项。
   * @returns {boolean} 是否选中。
   */
  function versionMatchesSelection(version) {
    if (!version) return false;
    if (selectedVersion.note_id) {
      return String(version.note_id || '') === String(selectedVersion.note_id);
    }
    if (selectedVersion.task_id) {
      return String(version.task_id || '') === String(selectedVersion.task_id);
    }
    return false;
  }

  /**
   * 这一项是不是后端实际返回的版本。
   *
   * @param {object} version 版本列表里的一项。
   * @returns {boolean} 是否正在显示。
   */
  function versionMatchesDisplayed(version) {
    if (!version) return false;
    if (displayedVersion.note_id) {
      return String(version.note_id || '') === String(displayedVersion.note_id);
    }
    if (displayedVersion.task_id) {
      return String(version.task_id || '') === String(displayedVersion.task_id);
    }
    return false;
  }

  /** 弹窗里的一项。 */
  function versionOptionHtml(v, index) {
    const active = versionMatchesSelection(v);
    const canManage = Boolean(v.can_manage && v.note_id && !v.running);
    const isPublic = Boolean(v.is_public || String(v.visibility || '') === 'public');
    const isComplete = Boolean(v.is_complete || v.status === 'complete' || v.status === 'noted');
    const badge = isPublic ? t('reader.versionPublic') : t('reader.versionPrivate');
    const icon = isPublic ? 'lock_open' : 'lock';
    const percent = Math.max(0, Math.min(100, Number(v.progress) || 0));
    const taskId = v.task_id ? `<span class="text-[11px] font-mono text-on-surface-variant">#${esc(v.task_id)}</span>` : '';
    const when = formatVersionTime(v.completed_time || v.created_time || '');
    const visibilityControl = canManage
      ? `<button type="button" class="note-visibility-toggle inline-flex items-center gap-0.5 text-[11.5px] ${isPublic ? 'text-rose-accent font-medium' : 'text-on-surface-variant'} hover:text-rose-accent"
              data-version-index="${index}" aria-label="${esc(isPublic ? t('reader.versionMakePrivate') : t('reader.versionMakePublic'))}">
           <span class="material-symbols-outlined text-[13px] ${isPublic ? '' : 'opacity-75'}">${icon}</span>
           <span>${esc(badge)}</span>
         </button>`
      : `<span class="inline-flex items-center gap-0.5 text-[11.5px] ${isPublic ? 'text-rose-accent font-medium' : 'text-on-surface-variant'}">
           <span class="material-symbols-outlined text-[13px] ${isPublic ? '' : 'opacity-75'}">${icon}</span>
           <span>${esc(badge)}</span>
         </span>`;
    const statusControl = canManage && isComplete
      ? `<button type="button" class="note-delete-toggle inline-flex items-center justify-center text-on-surface shrink-0 hover:opacity-70"
              data-version-index="${index}" aria-label="${esc(t('reader.versionDelete'))}" title="${esc(t('reader.versionDelete'))}">
           <span class="material-symbols-outlined text-[13px] text-on-surface">delete</span>
         </button>`
      : `<span class="inline-flex items-center gap-1 text-[11.5px] font-semibold ${v.running ? 'text-rose-accent' : 'text-on-surface'} tabular-nums shrink-0">
           ${v.running ? '' : (isComplete ? '<span class="material-symbols-outlined text-[13px] text-emerald-600">check_circle</span>' : '<span class="material-symbols-outlined text-[13px] text-on-surface-variant">block</span>')}
           ${esc(versionStatusText(v))}
         </span>`;
    const kindLabel = v.running || !isComplete
      ? t('reader.versionTask') : t('reader.versionHistory');
    return `
      <div role="option" data-version-index="${index}" class="note-task-opt flex flex-col gap-1 px-3 py-2.5 text-left transition-all cursor-pointer ${active ? 'bg-rose-soft/80' : 'hover:bg-surface-container-low/80'}">
        <div class="flex items-center justify-between gap-2">
          <div class="flex items-center gap-1.5 min-w-0 flex-wrap">
            <span class="px-1.5 py-0.5 rounded ${active ? 'bg-white' : 'bg-surface-container-low'} text-on-surface text-[10.5px] font-semibold">${esc(noteLangName(v.language))}</span>
            ${visibilityControl}
            ${taskId}
          </div>
          ${statusControl}
        </div>
        ${v.running ? `
        <div class="w-full h-1 rounded-full bg-white/90 overflow-hidden">
          <div class="h-full rounded-full bg-gradient-to-r from-[#f472b6] to-[#c084fc]" style="width:${percent}%"></div>
        </div>` : ''}
        <div class="flex items-center justify-between text-[11px] text-on-surface-variant">
          <span>${esc(kindLabel)}</span>
          <span class="tabular-nums">${esc(when)}</span>
        </div>
      </div>`;
  }
  /** 重画下拉框与触发按钮。 */
  function renderNoteTaskMenu() {
    if (!noteTaskOptions) return;
    noteTaskOptions.innerHTML = noteVersions.length
      ? noteVersions.map(versionOptionHtml).join('')
      : `<div class="px-3 py-2 text-[12px] text-on-surface-variant">${esc(t('reader.versionNoVersions'))}</div>`;
    if (noteTaskCount) {
      noteTaskCount.textContent = t('reader.versionsAvailable', { count: noteVersions.length });
    }
    // 触发按钮显示当前选中的版本。
    // **不再盲取第一条** —— 正文是后端按「URL → 上次选择 → 界面语言」
    // 挑的，下拉框取第一条会和正文错位（一个西语、一个英文）。
    // selectedVersion 没绑定时，用后端实际返回的那条。
    const current = noteVersions.find(versionMatchesSelection)
      || noteVersions.find(versionMatchesDisplayed);
    if (!current) {
      // 列表里没有对应项（还在加载或已不可见）时，
      // 至少显示后端实际返回的语言，而不是空着。
      if (noteTaskLabel && displayedVersion.language) {
        noteTaskLabel.textContent = noteLangName(displayedVersion.language);
        noteTaskLabel.classList.remove('hidden');
      } else if (noteTaskLabel) {
        noteTaskLabel.classList.add('hidden');
      }
      if (noteTaskMetaWrap) { noteTaskMetaWrap.classList.add('hidden'); noteTaskMetaWrap.classList.remove('inline-flex'); }
      return;
    }
    if (noteTaskLabel) {
      noteTaskLabel.textContent = noteLangName(current.language);
      noteTaskLabel.classList.remove('hidden');
    }
    // 仅运行中的版本显示进度圆环与百分比；已完成 / 失败 / 待处理不显示，
    // 避免「Completed 100%」这类静态终态残留在触发按钮上。
    if (noteTaskMetaWrap) {
      if (current.running) {
        noteTaskMetaWrap.classList.remove('hidden');
        noteTaskMetaWrap.classList.add('inline-flex');
      } else {
        noteTaskMetaWrap.classList.add('hidden');
        noteTaskMetaWrap.classList.remove('inline-flex');
      }
    }
    if (current.running) {
      const percent = Math.max(0, Math.min(100, Number(current.progress) || 0));
      if (noteTaskMeta) noteTaskMeta.textContent = versionStatusText(current);
      if (noteTaskRing) {
        noteTaskRing.style.background = `conic-gradient(#BE185D ${percent}%, #FBCFE8 0)`;
      }
    }
  }
  /** 前端判断一份笔记是否完成 —— 与后端的完成态规则保持一致。 */
  function isNoteVersionComplete(version) {
    if (!version) return false;
    if (version.is_complete === true) return true;
    if (version.status === 'complete' || version.status === 'noted') return true;
    const total = Number(version.total) || 0;
    return total > 0 && (Number(version.finished) || 0) >= total;
  }

  /** 拉一次版本列表。 */
  async function loadNoteVersions() {
    if (!currentReference) { noteVersions = []; renderNoteTaskMenu(); return; }
    const sequence = requestSequence;
    try {
      const data = await api(`/api/notes/${encodeURIComponent(currentReference)}/versions`);
      if (sequence !== requestSequence) return;
      noteVersions = data.versions || [];
    } catch (e) {
      if (sequence !== requestSequence) return;
      noteVersions = [];
      pawreadLog('versions_failed', { book: currentReference, error: String(e && e.message || e) });
    }
    renderNoteTaskMenu();
  }

  function closeNoteSelectionMenus() {
    noteSelectionMenus.forEach(({ trigger, menu }) => {
      if (menu) menu.classList.add('hidden');
      if (trigger) trigger.setAttribute('aria-expanded', 'false');
    });
  }
  noteSelectionMenus.forEach(({ trigger, menu }) => {
    if (!trigger || !menu) return;
    trigger.addEventListener('click', () => {
      const open = menu.classList.contains('hidden');
      closeNoteSelectionMenus();
      setHeaderLangMenuOpen(false);
      menu.classList.toggle('hidden', !open);
      trigger.setAttribute('aria-expanded', String(open));
      // 打开时刷新一次版本列表 —— 进度可能刚变过。
      if (open) loadNoteVersions();
    });
  });
  if (noteTaskOptions) {
    noteTaskOptions.addEventListener('click', async event => {
      const versionIndex = event.target.closest('[data-version-index]');
      const version = versionIndex
        ? noteVersions[Number(versionIndex.dataset.versionIndex)] : null;
      if (!version) return;

      // 公开 / 私密、删除是卡片里的独立按钮 —— 不切换当前版本。
      const btn = event.target.closest('button');
      if (btn && btn.classList.contains('note-visibility-toggle')) {
        event.stopPropagation();
        if (!version.can_manage || !version.note_id || version.running) return;
        const isPublic = Boolean(version.is_public
          || version.visibility === 'public');
        const complete = isNoteVersionComplete(version);
        if (!isPublic && !complete) {
          toast(t('reader.versionNotComplete'), true);
          return;
        }
        const label = esc(noteLangName(version.language));
        const confirmed = await toastConfirm(
          isPublic
            ? t('reader.versionMakePrivateMsg', { language: label })
            : t('reader.versionMakePublicMsg', { language: label }),
          t('reader.versionConfirm'), t('common.cancel'),
          isPublic
            ? t('reader.versionMakePrivateTitle')
            : t('reader.versionMakePublicTitle'));
        if (!confirmed) return;
        try {
          const data = await api(
            `/api/notes/${encodeURIComponent(version.note_id)}/visibility`, {
              method: 'POST',
              body: { visibility: isPublic ? 'private' : 'public' },
            });
          const nextVisibility = data.visibility;
          const clickedIndex = Number(versionIndex.dataset.versionIndex);
          if (noteVersions[clickedIndex] === version) {
            version.visibility = nextVisibility;
            version.is_public = nextVisibility === 'public';
          }
          if (selectedVersion.note_id === version.note_id) {
            selectedVersion = { ...selectedVersion,
              visibility: nextVisibility,
              is_public: nextVisibility === 'public' };
          }
          renderNoteTaskMenu();
          toast(t('reader.versionVisibilityUpdated'), false);
        } catch (e) {
          toast(e && e.message ? e.message : t('reader.versionActionFailed'), true);
        }
        return;
      }
      if (btn && btn.classList.contains('note-delete-toggle')) {
        event.stopPropagation();
        if (!version.can_manage || !version.note_id || version.running) return;
        if (!isNoteVersionComplete(version)) {
          toast(t('reader.versionNotComplete'), true);
          return;
        }
        const label = esc(noteLangName(version.language));
        const confirmed = await toastConfirm(
          t('reader.versionDeleteMsg', { language: label }),
          t('reader.versionDelete'), t('common.cancel'),
          t('reader.versionDeleteTitle'));
        if (!confirmed) return;
        try {
          await api(`/api/notes/${encodeURIComponent(version.note_id)}/delete`, {
            method: 'POST',
            body: {},
          });
          noteVersions = noteVersions.filter(v => v !== version);
          if (versionMatchesSelection(version)) {
            selectedVersion = { note_id: '', task_id: '' };
            const remaining = noteVersions[0];
            if (remaining) {
              selectedVersion = {
                note_id: remaining.note_id || '',
                task_id: remaining.task_id || '',
              };
            }
            // 删掉的就是记住的那条 —— 本地记录要跟着更新，
            // 否则刷新后又会指向一个已经不存在的版本。
            saveNoteVersion(currentReference, selectedVersion);
          }
          renderNoteTaskMenu();
          toast(t('reader.versionDeleted'), false);
          if (currentReference) openBook(currentReference, { pushState: false });
        } catch (e) {
          toast(e && e.message ? e.message : t('reader.versionActionFailed'), true);
        }
        return;
      }

      selectedVersion = {
        note_id: version.note_id || '',
        task_id: version.task_id || '',
      };
      // 记住这本书的选择 —— 刷新、换书再回来都保持不变。
      saveNoteVersion(currentReference, selectedVersion);
      renderNoteTaskMenu();
      closeNoteSelectionMenus();
      // 地址栏同步选中的版本 —— 刷新后还是同一版本。
      const params = new URLSearchParams();
      if (selectedVersion.task_id) params.set('task_id', selectedVersion.task_id);
      if (selectedVersion.note_id) params.set('note_id', selectedVersion.note_id);
      const query = params.toString() ? `?${params.toString()}` : '';
      history.replaceState({ reference: currentReference }, '',
                           `/pawnotes/${encodeURIComponent(currentReference)}${query}`);
      // 用选中的版本重新打开当前书。
      openBook(currentReference, { pushState: false });
    });
  }
  document.addEventListener('click', event => {
    if (!noteSelectionMenus.some(({ wrapper }) => wrapper && wrapper.contains(event.target))) {
      closeNoteSelectionMenus();
    }
  });
  document.addEventListener('keydown', event => {
    if (event.key === 'Escape') closeNoteSelectionMenus();
  });

  /* ---------------------------------------------------------- 初始化 */

  // 侧边栏点击 —— 拦截默认跳转，局部加载。
  if (sideList) {
    sideList.addEventListener('click', event => {
      const link = event.target.closest('a[data-reference]');
      if (!link) return;
      // 尊重 Ctrl/Cmd 点击（新标签页打开）与中键点击。
      if (event.metaKey || event.ctrlKey || event.shiftKey || event.altKey) return;
      if (event.button !== 0) return;
      const reference = link.dataset.reference;
      if (!reference || reference === currentReference) return;
      event.preventDefault();
      openBook(reference);
    });
  }

  // 浏览器前进后退 —— 换回对应的书，不写入新的历史记录。
  window.addEventListener('popstate', event => {
    const reference = (event.state && event.state.reference) || '';
    openBook(reference, { pushState: false });
  });

  // 侧边栏收起 / 展开。
  if (sideToggle) {
    sideToggle.addEventListener('click', () => setSidebarCollapsed(!sidebarCollapsed));
  }

  // 阅读设置浮层。
  if (scopeTrigger) {
    scopeTrigger.addEventListener('click', event => {
      event.stopPropagation();
      setHeaderLangMenuOpen(false);
      setScopeMenuOpen(scopeMenu.classList.contains('hidden'));
    });
  }
  if (scopeOptions) {
    scopeOptions.addEventListener('click', event => {
      const btn = event.target.closest('[data-scope]');
      if (!btn) return;
      const value = btn.dataset.scope;
      if (value === scope) {
        // 点了当前项 —— 不重画列表，只把滑块滑回去。
        syncScopeThumb(true);
        return;
      }
      scope = value;
      try { localStorage.setItem(scopeStorageKey, value); }
      catch (e) { /* 隐私模式下写不了，忽略 */ }
      // 滑块先滑过去，书单再刷新 —— 反馈更即时。
      btn.setAttribute('aria-selected', 'true');
      scopeOptions.querySelectorAll('[data-scope]').forEach(other => {
        if (other !== btn) other.setAttribute('aria-selected', 'false');
      });
      syncScopeThumb(true);
      loadSide();
    });
  }

  // 背景色选择。
  const paperOptions = document.getElementById('paperOptions');
  if (paperOptions) {
    paperOptions.addEventListener('click', event => {
      const btn = event.target.closest('[data-paper]');
      if (!btn) return;
      applyPaperColor(btn.dataset.paper);
    });
  }

  // 正文里的标题点击 —— 折叠 / 展开该章节。
  if (mdRoot) {
    mdRoot.addEventListener('click', event => {
      const heading = event.target.closest('[data-collapsible]');
      if (!heading) return;
      // 点标题里的链接不要折叠。
      if (event.target.closest('a')) return;
      toggleHeading(heading);
    });
    // 键盘操作 —— 标题能聚焦，回车与空格都能折叠。
    mdRoot.addEventListener('keydown', event => {
      if (event.key !== 'Enter' && event.key !== ' ') return;
      const heading = event.target.closest('[data-collapsible]');
      if (!heading) return;
      event.preventDefault();
      toggleHeading(heading);
    });
  }

  // 目录点击 —— 跳到对应章节。
  // **目录现在嵌在书单里**（每本书的名下），所以监听 `sideList`。
  if (sideList) {
    sideList.addEventListener('click', event => {
      const link = event.target.closest('[data-toc-target]');
      if (link) {
        event.preventDefault();
        const target = document.getElementById(link.dataset.tocTarget);
        if (!target) return;
        // 目标章节可能是收着的 —— 先展开它与所有祖先。
        revealHeading(target);
        target.scrollIntoView({ behavior: 'smooth', block: 'start' });
        // 跳过去之后把焦点交给标题 —— 键盘用户能接着操作。
        target.setAttribute('tabindex', '-1');
        target.focus({ preventScroll: true });
        return;
      }

      // 点书名 —— 切换这本书的目录开合。
      // **点当前已打开的书：收起目录；点别的书：切书并展开目录。**
      const bookLink = event.target.closest('a[data-reference]');
      if (!bookLink) return;
      const reference = bookLink.dataset.reference;
      const isActive = reference === currentReference;
      if (isActive) {
        // 同一本书再点一次 —— 只收 / 展目录，不重新请求。
        event.preventDefault();
        toggleToc(reference);
      }
    });
  }

  // 顶栏界面语言。
  // **header.js 已经接管了这个下拉框**（它先加载并绑定）。
  // 这里只在没有 header.js 的场合兜底。
  if (headerLangTrigger && !window.PawreadHeaderBound) {
    headerLangTrigger.addEventListener('click', event => {
      event.stopPropagation();
      setScopeMenuOpen(false);
      setHeaderLangMenuOpen(headerLangMenu.classList.contains('hidden'));
    });
  }
  if (headerLangOptions) {
    headerLangOptions.addEventListener('click', event => {
      const opt = event.target.closest('[data-hlang-val]');
      if (!opt) return;
      const value = opt.getAttribute('data-hlang-val');
      const found = HEADER_LANGS.find((item) => item.value === value);
      if (found) {
        currentHeaderLang = found.value;
        if (headerLangFlag) headerLangFlag.innerHTML = found.flag;
        if (headerLangLabel) headerLangLabel.textContent = found.label;
        renderHeaderLangOptions();
        // 顶栏的「界面语言」就是整页的语言 —— 切过去。
        // 不刷新页面：页面上的文案由 `pawread:langchange` 事件重画。
        T.setLang(found.value, false);
        syncHeaderLang();
      }
      setHeaderLangMenuOpen(false);
    });
  }

  // 点空白处收起浮层。
  document.addEventListener('click', event => {
    if (scopeMenu && !scopeMenu.contains(event.target) && !scopeTrigger.contains(event.target)) {
      setScopeMenuOpen(false);
    }
    if (headerLangMenu && !headerLangMenu.contains(event.target)
        && headerLangTrigger && !headerLangTrigger.contains(event.target)) {
      setHeaderLangMenuOpen(false);
    }
  });

  // 切语言后重画受影响的文案。
  window.addEventListener('pawread:langchange', () => {
    paintReadingProgress();
    syncHeaderLang();
    renderScopeOptions();
    renderPaperOptions();
    renderSide();
    // 版本下拉框是 JS 渲染的，也要重画 —— 否则切语言后
    // 里面的状态文案还是上一种语言。
    renderNoteTaskMenu();
  });

  // 侧边栏的收起状态记住 —— 下次进来还是收着的。
  try {
    if (localStorage.getItem('pawread:sidebar') === 'collapsed') {
      setSidebarCollapsed(true);
    }
  } catch (e) { /* 隐私模式下读不了，忽略 */ }

  // 背景色也记住 —— 换一本书还是同一个纸。
  try {
    const savedPaper = localStorage.getItem('pawread:paper');
    if (savedPaper) paperColor = savedPaper;
  } catch (e) { /* 忽略 */ }

  renderHeaderLangOptions();
  syncHeaderLang();
  renderPaperOptions();
  // 先把记住的纸铺上 —— 首页没有正文，`renderNote` 不会被调用。
  applyPaperColor(paperColor);
  loadSide();

  // 首页（没有书籍标识）—— 只显示引导。
  if (!BOOK_ID) {
    showEmpty();
    // 把当前状态写进历史记录 —— 后续前进后退才有基准。
    history.replaceState({ reference: '' }, '', '/pawnotes');
  } else {
    // 有书 —— 写入初始历史记录，popstate 才有依据。
    // 保留 URL 里的 `task_id` / `note_id`，刷新后仍是同一版本。
    const search = location.search || '';
    history.replaceState({ reference: BOOK_ID }, '',
                          `/pawnotes/${encodeURIComponent(BOOK_ID)}${search}`);
    openBook(BOOK_ID, { pushState: false });
  }
})();
