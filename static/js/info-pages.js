(function () {
  'use strict';

  function currentTitle() {
    var title = document.querySelector('title[data-page-title]');
    if (!title) return null;

    var key = title.getAttribute('data-page-i18n');
    var text = key && window.PawreadI18n ? window.PawreadI18n.t(key) : '';
    if (!text || text === key) text = title.getAttribute('data-page-title') || '';
    return text.indexOf('Pawread') === -1 ? text + ' — Pawread' : text;
  }

  function syncTitle() {
    var title = document.querySelector('title[data-page-title]');
    if (!title) return;
    var next = currentTitle();
    if (next && title.textContent !== next) title.textContent = next;
  }

  syncTitle();
  document.addEventListener('pawread:langchange', syncTitle);
})();
