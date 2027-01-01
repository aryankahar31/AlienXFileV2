/* Browser-local "My Rooms & Requests" history (stored only in this browser) */
(function () {
  'use strict';
  var KEY = 'alienx_my_spaces_v1';

  function load() {
    try {
      var parsed = JSON.parse(localStorage.getItem(KEY) || '[]');
      return Array.isArray(parsed) ? parsed : [];
    } catch (_) {
      return [];
    }
  }

  function persist(list) {
    try {
      localStorage.setItem(KEY, JSON.stringify(list.slice(0, 30)));
    } catch (_) {}
  }

  function save(entry) {
    if (!entry || !entry.code || !entry.kind || !entry.url) return;
    var list = load().filter(function (x) {
      return !(x.kind === entry.kind && x.code === entry.code);
    });
    list.unshift({
      kind: entry.kind,
      code: entry.code,
      name: entry.name || entry.code,
      url: entry.url,
      isManage: Boolean(entry.isManage),
      createdAt: entry.createdAt || new Date().toISOString(),
      expiresAt: entry.expiresAt || null
    });
    persist(list);
  }

  function remove(kind, code) {
    persist(load().filter(function (x) { return !(x.kind === kind && x.code === code); }));
  }

  function clear() {
    try { localStorage.removeItem(KEY); } catch (_) {}
  }

  function fmtDate(iso) {
    var d = new Date(iso);
    if (Number.isNaN(d.getTime())) return '';
    return d.toLocaleString(undefined, { month: 'short', day: 'numeric', hour: 'numeric', minute: '2-digit' });
  }

  function isExpired(iso) {
    if (!iso) return false;
    var t = new Date(iso).getTime();
    return !Number.isNaN(t) && t <= Date.now();
  }

  function render(container) {
    if (!container) return;
    var list = load();
    container.replaceChildren();
    if (!list.length) {
      container.hidden = true;
      return;
    }
    container.hidden = false;

    var head = document.createElement('div');
    head.className = 'spaces-history-head';
    var title = document.createElement('h3');
    title.className = 'history-title';
    title.style.margin = '0';
    title.textContent = 'My Rooms & Requests';
    var clearBtn = document.createElement('button');
    clearBtn.type = 'button';
    clearBtn.className = 'history-clear-btn';
    clearBtn.style.marginTop = '0';
    clearBtn.textContent = 'Clear all';
    clearBtn.addEventListener('click', function () {
      clear();
      render(container);
    });
    head.append(title, clearBtn);

    var warn = document.createElement('p');
    warn.className = 'notice spaces-privacy-warn';
    warn.textContent = 'Saved only in this browser. Manage links are private — anyone with a manage link can view, download, or delete submissions. Clear history on shared devices.';

    var stack = document.createElement('div');
    stack.className = 'spaces-history-list';

    list.forEach(function (item) {
      var expired = isExpired(item.expiresAt);
      var row = document.createElement('div');
      row.className = 'spaces-history-row';

      var info = document.createElement('div');
      info.className = 'spaces-history-info';

      var topLine = document.createElement('div');
      topLine.className = 'spaces-history-top';
      var badge = document.createElement('span');
      badge.className = 'spaces-badge';
      badge.textContent = item.kind === 'room' ? 'Live Room' : (item.isManage ? 'Request · Private Manage' : 'Request');
      var statusBadge = document.createElement('span');
      statusBadge.className = 'spaces-status ' + (expired ? 'is-expired' : 'is-active');
      statusBadge.textContent = expired ? 'Expired' : 'Active';
      topLine.append(badge, statusBadge);

      var nameEl = document.createElement('strong');
      nameEl.className = 'spaces-history-name';
      nameEl.textContent = item.name;

      var meta = document.createElement('small');
      meta.className = 'notice';
      meta.style.margin = '0';
      meta.textContent = 'Created ' + fmtDate(item.createdAt);

      info.append(topLine, nameEl, meta);

      var actions = document.createElement('div');
      actions.className = 'spaces-history-actions';

      var openA = document.createElement('a');
      openA.href = item.url;
      openA.className = 'result-secondary-link';
      openA.textContent = 'Open';

      var copyBtn = document.createElement('button');
      copyBtn.type = 'button';
      copyBtn.className = 'result-secondary-link';
      copyBtn.textContent = 'Copy link';
      copyBtn.addEventListener('click', function () {
        if (!navigator.clipboard) return;
        navigator.clipboard.writeText(item.url).then(function () {
          copyBtn.textContent = 'Copied';
          setTimeout(function () { copyBtn.textContent = 'Copy link'; }, 1500);
        });
      });

      var rmBtn = document.createElement('button');
      rmBtn.type = 'button';
      rmBtn.className = 'result-secondary-link';
      rmBtn.textContent = 'Remove';
      rmBtn.addEventListener('click', function () {
        remove(item.kind, item.code);
        render(container);
      });

      actions.append(openA, copyBtn, rmBtn);
      row.append(info, actions);
      stack.append(row);
    });

    container.append(head, warn, stack);
  }

  window.AlienXSpacesHistory = {
    load: load,
    save: save,
    remove: remove,
    clear: clear,
    render: render
  };
})();
