/* 全局顶栏：界面语言下拉框（带国旗）。
 *
 * 顶栏 HTML 在 templates_pawread/base.html，与首页
 * templates_pawread/home.html 保持一致。这里只负责渲染选项、
 * 切换界面语言与开合菜单。
 *
 * 页面没有这个下拉框（例如首页自带 task5.js 的实现）时直接返回。
 */

(function () {
  'use strict';

  const T = window.PawreadI18n;
  if (!T) return;

  const trigger = document.getElementById('headerLangTrigger');
  const menu = document.getElementById('headerLangMenu');
  const options = document.getElementById('headerLangOptions');
  const flag = document.getElementById('headerLangFlag');
  const label = document.getElementById('headerLangLabel');
  const chevron = document.getElementById('headerLangChevron');
  const dropdown = document.getElementById('headerLangDropdown');
  if (!trigger || !menu || !options) return;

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

  const esc = (value) => String(value == null ? '' : value);

  /** 渲染语言选项。 */
  function renderOptions() {
    const current = T.getLang();
    options.innerHTML = HEADER_LANGS.map((item) => {
      const active = item.value === current;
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

  /** 把顶栏按钮同步成当前界面语言。 */
  function syncTrigger() {
    const current = T.getLang();
    const found = HEADER_LANGS.find((item) => item.value === current);
    if (!found) return;
    if (flag) flag.innerHTML = found.flag;
    if (label) label.textContent = found.label;
  }

  /** 开合菜单。 */
  function setOpen(open) {
    menu.classList.toggle('hidden', !open);
    trigger.setAttribute('aria-expanded', open ? 'true' : 'false');
    if (chevron) chevron.style.transform = open ? 'rotate(180deg)' : 'rotate(0deg)';
  }

  trigger.addEventListener('click', (event) => {
    event.stopPropagation();
    setOpen(menu.classList.contains('hidden'));
  });

  options.addEventListener('click', (event) => {
    const opt = event.target.closest('[data-hlang-val]');
    if (!opt) return;
    T.setLang(opt.getAttribute('data-hlang-val'), true);
  });

  document.addEventListener('click', (event) => {
    if (dropdown && !dropdown.contains(event.target)) setOpen(false);
  });

  // **必须等 i18n 初始化完再渲染** —— i18n.js 在 DOMContentLoaded
  // 时才从 localStorage 读出语言，header.js 若在解析阶段就执行，
  // 读到的还是默认的英语，按钮会一直显示 English（页面其余部分
  // 却已经被翻译成用户选的语言）。脚本顺序保证 i18n 的监听先注册、
  // 先执行。
  function start() {
    renderOptions();
    syncTrigger();
  }
  if (document.readyState === 'loading') {
    document.addEventListener('DOMContentLoaded', start);
  } else {
    start();
  }
  // 不刷新页面的语言切换也要同步按钮与选中态。
  window.addEventListener('pawread:langchange', () => {
    renderOptions();
    syncTrigger();
  });
  window.PawreadHeaderBound = true;
})();
