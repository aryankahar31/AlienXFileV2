/* Shared multi-file queue widget (picker + drag-and-drop + paste + per-file progress/error/retry/remove) */
(function () {
  'use strict';

  function formatSize(bytes) {
    if (bytes < 1024) return bytes + ' B';
    if (bytes < 1048576) return (bytes / 1024).toFixed(1) + ' KB';
    if (bytes < 1073741824) return (bytes / 1048576).toFixed(1) + ' MB';
    return (bytes / 1073741824).toFixed(2) + ' GB';
  }

  function attach(opts) {
    var dropzone = opts.dropzone;
    var input = opts.input;
    var listEl = opts.listEl;
    var maxBytes = opts.maxBytes || 100 * 1000 * 1000;
    var autoStart = opts.autoStart !== false;
    var items = [];
    var running = false;
    var seq = 0;

    function notifyFavicon(active) {
      if (window.AlienXFavicon) window.AlienXFavicon.setUploading(active);
    }

    function render() {
      if (!listEl) return;
      listEl.replaceChildren();
      items.forEach(function (entry) {
        var row = document.createElement('div');
        row.className = 'mq-item mq-status-' + entry.status;

        var top = document.createElement('div');
        top.className = 'mq-item-top';

        var info = document.createElement('div');
        info.className = 'mq-item-info';
        var nameEl = document.createElement('strong');
        nameEl.className = 'mq-item-name';
        nameEl.textContent = entry.file.name;
        var metaEl = document.createElement('span');
        metaEl.className = 'mq-item-meta';
        metaEl.textContent = formatSize(entry.file.size) + ' · ' + entry.statusText;
        info.append(nameEl, metaEl);

        var actions = document.createElement('div');
        actions.className = 'mq-item-actions';
        if (entry.status === 'error') {
          var retryBtn = document.createElement('button');
          retryBtn.type = 'button';
          retryBtn.className = 'mq-btn';
          retryBtn.textContent = 'Retry';
          retryBtn.addEventListener('click', function () {
            entry.status = 'queued';
            entry.progress = 0;
            entry.error = '';
            entry.statusText = 'Queued';
            render();
            processQueue();
          });
          actions.append(retryBtn);
        }
        var rmBtn = document.createElement('button');
        rmBtn.type = 'button';
        rmBtn.className = 'mq-btn mq-btn-remove';
        rmBtn.textContent = 'Remove';
        rmBtn.setAttribute('aria-label', 'Remove ' + entry.file.name);
        rmBtn.addEventListener('click', function () {
          if (entry.xhr) {
            try { entry.xhr.abort(); } catch (_) {}
          }
          items = items.filter(function (x) { return x.id !== entry.id; });
          render();
          if (opts.onQueueChange) opts.onQueueChange(items);
        });
        actions.append(rmBtn);

        top.append(info, actions);
        row.append(top);

        if (entry.status === 'uploading' || entry.status === 'queued') {
          var prog = document.createElement('progress');
          prog.className = 'mq-progress';
          prog.max = 100;
          prog.value = entry.progress;
          row.append(prog);
        }
        if (entry.error) {
          var err = document.createElement('p');
          err.className = 'mq-error';
          err.textContent = entry.error;
          row.append(err);
        }
        listEl.append(row);
      });
    }

    function addFiles(fileList) {
      var arr = Array.from(fileList || []).filter(Boolean);
      if (!arr.length) return;
      arr.forEach(function (file) {
        seq += 1;
        var entry = {
          id: 'mq_' + seq,
          file: file,
          status: 'queued',
          progress: 0,
          error: '',
          statusText: 'Queued',
          xhr: null
        };
        if (file.size > maxBytes) {
          entry.status = 'error';
          entry.statusText = 'Too large';
          entry.error = 'Exceeds the ' + formatSize(maxBytes) + ' per-file limit.';
        }
        items.push(entry);
      });
      render();
      if (opts.onQueueChange) opts.onQueueChange(items);
      if (autoStart) processQueue();
    }

    function uploadOne(entry) {
      return new Promise(function (resolve) {
        if (opts.validateBeforeUpload) {
          var errMsg = opts.validateBeforeUpload(entry.file);
          if (errMsg) {
            entry.status = 'error';
            entry.statusText = 'Failed';
            entry.error = errMsg;
            render();
            resolve();
            return;
          }
        }
        entry.status = 'uploading';
        entry.statusText = 'Uploading 0%';
        entry.progress = 0;
        entry.error = '';
        render();

        var xhr = new XMLHttpRequest();
        entry.xhr = xhr;
        var req = opts.buildRequest(entry.file);
        xhr.open(req.method || 'POST', req.url);
        xhr.upload.onprogress = function (ev) {
          if (ev.lengthComputable) {
            var pct = Math.min(100, Math.round((ev.loaded / ev.total) * 100));
            entry.progress = pct;
            entry.statusText = pct < 100 ? ('Uploading ' + pct + '%') : 'Saving...';
            render();
          }
        };
        xhr.onload = function () {
          entry.xhr = null;
          var data = null;
          try { data = JSON.parse(xhr.responseText); } catch (_) {}
          if (xhr.status >= 200 && xhr.status < 300) {
            entry.status = 'done';
            entry.progress = 100;
            entry.statusText = 'Uploaded';
            render();
            if (opts.onFileSuccess) opts.onFileSuccess(entry.file, data);
          } else {
            entry.status = 'error';
            entry.statusText = 'Failed';
            entry.error = (data && data.error) || ('Upload failed (HTTP ' + xhr.status + ').');
            render();
            if (opts.onFileError) opts.onFileError(entry.file, entry.error);
          }
          resolve();
        };
        xhr.onerror = function () {
          entry.xhr = null;
          entry.status = 'error';
          entry.statusText = 'Failed';
          entry.error = 'Network error. Click Retry to try again.';
          render();
          resolve();
        };
        xhr.onabort = function () {
          entry.xhr = null;
          resolve();
        };
        xhr.send(req.body);
      });
    }

    async function processQueue() {
      if (running) return;
      var next = items.find(function (x) { return x.status === 'queued'; });
      if (!next) return;
      running = true;
      notifyFavicon(true);
      try {
        while (true) {
          var current = items.find(function (x) { return x.status === 'queued'; });
          if (!current) break;
          await uploadOne(current);
        }
      } finally {
        running = false;
        notifyFavicon(false);
        if (opts.onBatchComplete) opts.onBatchComplete(items);
      }
    }

    if (input) {
      input.setAttribute('multiple', '');
      input.addEventListener('change', function () {
        if (input.files && input.files.length) {
          addFiles(input.files);
          input.value = '';
        }
      });
    }

    if (dropzone) {
      dropzone.addEventListener('dragover', function (e) {
        e.preventDefault();
        dropzone.classList.add('dragover');
      });
      dropzone.addEventListener('dragleave', function () {
        dropzone.classList.remove('dragover');
      });
      dropzone.addEventListener('drop', function (e) {
        e.preventDefault();
        dropzone.classList.remove('dragover');
        if (e.dataTransfer && e.dataTransfer.files && e.dataTransfer.files.length) {
          addFiles(e.dataTransfer.files);
        }
      });
    }

    if (opts.enablePaste !== false) {
      document.addEventListener('paste', function (e) {
        var dt = e.clipboardData;
        if (!dt || !dt.items) return;
        var pasted = [];
        for (var i = 0; i < dt.items.length; i++) {
          if (dt.items[i].kind === 'file') {
            var f = dt.items[i].getAsFile();
            if (f) pasted.push(f);
          }
        }
        if (pasted.length) {
          addFiles(pasted);
        }
      });
    }

    return {
      addFiles: addFiles,
      start: processQueue,
      getItems: function () { return items.slice(); },
      clearDone: function () {
        items = items.filter(function (x) { return x.status !== 'done'; });
        render();
      }
    };
  }

  window.AlienXMultiUpload = { attach: attach, formatSize: formatSize };
})();
