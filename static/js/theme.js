/* SINGULARITY Theme Controller — Dark-first default with Light Theme parity */
(function () {
  var STORAGE_KEY = 'alienxfile_theme';
  var LEGACY_KEY = 'alienxfile_dark';

  function getPreferredTheme() {
    try {
      var saved = localStorage.getItem(STORAGE_KEY);
      if (saved === 'light' || saved === 'dark') return saved;
      var legacy = localStorage.getItem(LEGACY_KEY);
      if (legacy === 'false') return 'light';
      if (legacy === 'true') return 'dark';
    } catch (_) {}
    return 'dark';
  }

  function applyTheme(theme) {
    var resolved = theme === 'light' ? 'light' : 'dark';
    document.documentElement.setAttribute('data-theme', resolved);
    if (document.body) {
      document.body.classList.toggle('dark', resolved === 'dark');
      document.body.classList.toggle('light', resolved === 'light');
    }
    var btn = document.getElementById('darkToggle');
    if (btn) {
      btn.setAttribute('aria-pressed', resolved === 'dark' ? 'true' : 'false');
      btn.setAttribute('aria-label', resolved === 'dark' ? 'Switch to light theme' : 'Switch to dark theme');
      btn.dataset.themeState = resolved;
      var label = btn.querySelector('.theme-label');
      if (label) label.textContent = resolved === 'dark' ? 'Light' : 'Dark';
    }
    window.dispatchEvent(new CustomEvent('alienx:theme', { detail: { theme: resolved } }));
  }

  function toggleTheme() {
    var current = document.documentElement.getAttribute('data-theme') || 'dark';
    var next = current === 'dark' ? 'light' : 'dark';
    try {
      localStorage.setItem(STORAGE_KEY, next);
      localStorage.setItem(LEGACY_KEY, next === 'dark' ? 'true' : 'false');
    } catch (_) {}
    applyTheme(next);
  }

  applyTheme(getPreferredTheme());

  document.addEventListener('DOMContentLoaded', function () {
    applyTheme(getPreferredTheme());
    var btn = document.getElementById('darkToggle');
    if (btn) {
      btn.addEventListener('click', toggleTheme);
    }
    if ('serviceWorker' in navigator) {
      navigator.serviceWorker.register('/sw.js').catch(function () {});
    }
  });

  window.AlienXTheme = { apply: applyTheme, toggle: toggleTheme, get: getPreferredTheme };
})();
