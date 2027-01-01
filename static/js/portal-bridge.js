/* ==========================================================================
   SINGULARITY Portal State Bridge & Developer Copy Controls
   Observes real upload workspace DOM events/mutations without altering
   static/upload.js's verified EFM1 encryption & upload state machine.
   ========================================================================== */
(function () {
  'use strict';

  function emit(state, extra) {
    var detail = Object.assign({ state: state }, extra || {});
    window.dispatchEvent(new CustomEvent('alienx:state', { detail: detail }));
  }

  document.addEventListener('DOMContentLoaded', function () {
    var dropLabel = document.getElementById('fileInputLabel');
    var selectedList = document.getElementById('selectedFiles');
    var textInput = document.getElementById('textInput');
    var statusEl = document.getElementById('uploadStatus');
    var progressEl = document.getElementById('uploadProgress');
    var resultEl = document.getElementById('result');

    function syncSelectionState() {
      var count = selectedList ? selectedList.children.length : 0;
      var hasText = textInput && !textInput.disabled && textInput.value.trim().length > 0;
      if (count > 0) {
        emit('ready', { payload: count === 1 ? '1 file queued' : count + ' files queued' });
      } else if (hasText) {
        emit('ready', { payload: textInput.value.length + ' chars' });
      } else {
        emit('idle', { payload: 'None' });
      }
    }

    if (dropLabel) {
      dropLabel.addEventListener('dragenter', function () {
        emit('file_detected', { payload: 'Drop to stage' });
      });
      dropLabel.addEventListener('dragleave', function (e) {
        if (!dropLabel.contains(e.relatedTarget)) syncSelectionState();
      });
      dropLabel.addEventListener('drop', function () {
        setTimeout(syncSelectionState, 40);
      });
    }

    if (selectedList) {
      new MutationObserver(syncSelectionState).observe(selectedList, { childList: true });
    }

    if (textInput) {
      textInput.addEventListener('input', syncSelectionState);
    }

    if (progressEl) {
      new MutationObserver(function () {
        if (!progressEl.hidden) {
          var max = Number(progressEl.max) || 100;
          var val = Number(progressEl.value) || 0;
          emit('transferring', { progress: val / max });
        }
      }).observe(progressEl, { attributes: true, attributeFilter: ['value', 'hidden'] });
    }

    if (statusEl) {
      new MutationObserver(function () {
        var txt = (statusEl.textContent || '').toLowerCase();
        if (statusEl.classList.contains('error') || txt.indexOf('failed') !== -1 || txt.indexOf('error') !== -1) {
          emit('error', { payload: 'Action needed' });
        } else if (txt.indexOf('encrypt') !== -1 || txt.indexOf('prepar') !== -1) {
          emit('processing', { payload: 'Encrypting locally' });
        } else if (txt.indexOf('uploading') !== -1) {
          var val = progressEl && !progressEl.hidden ? (Number(progressEl.value) || 0) / (Number(progressEl.max) || 100) : 0;
          emit('transferring', { progress: val });
        } else if (resultEl && !resultEl.hidden && resultEl.children.length > 0) {
          emit('complete', { progress: 1, payload: 'Share ready' });
        }
      }).observe(statusEl, { childList: true, characterData: true, subtree: true, attributes: true });
    }

    if (resultEl) {
      new MutationObserver(function () {
        if (!resultEl.hidden && resultEl.children.length > 0) {
          emit('complete', { progress: 1, payload: 'Share ready' });
          // Inject instant phone-scannable QR code on every completed share card
          resultEl.querySelectorAll('a[href*="/share/"]').forEach(function (link) {
            var card = link.closest('div') || resultEl;
            if (card.querySelector('.result-instant-qr')) return;
            var match = (link.getAttribute('href') || '').match(/\/share\/([A-Za-z0-9]{3,20})/);
            if (!match) return;
            var key = match[1];
            var qrWrap = document.createElement('div');
            qrWrap.className = 'result-instant-qr';
            var img = document.createElement('img');
            img.src = '/qr/' + encodeURIComponent(key);
            img.alt = 'QR code for share ' + key;
            var caption = document.createElement('div');
            var strong = document.createElement('strong');
            strong.style.cssText = 'display:block;font-size:13px;margin-bottom:4px;';
            strong.textContent = 'Scan on phone for instant receive';
            var small = document.createElement('small');
            small.className = 'notice';
            small.style.margin = '0 0 8px';
            small.style.display = 'block';
            small.textContent = 'Code: ' + key;
            var fullUrl = new URL('/share/' + encodeURIComponent(key), window.location.origin).href;
            var actions = document.createElement('div');
            actions.style.cssText = 'display:flex;flex-wrap:wrap;gap:8px;';
            var copyLinkBtn = document.createElement('button');
            copyLinkBtn.type = 'button';
            copyLinkBtn.className = 'btn-secondary';
            copyLinkBtn.style.cssText = 'min-height:32px;font-size:12px;margin:0;';
            copyLinkBtn.textContent = 'Copy link';
            copyLinkBtn.addEventListener('click', function () {
              if (!navigator.clipboard) return;
              navigator.clipboard.writeText(fullUrl).then(function () {
                copyLinkBtn.textContent = 'Copied';
                setTimeout(function () { copyLinkBtn.textContent = 'Copy link'; }, 1500);
              });
            });
            var waLink = document.createElement('a');
            waLink.href = 'https://wa.me/?text=' + encodeURIComponent('Receive on AlienXFile (Code: ' + key + '): ' + fullUrl);
            waLink.target = '_blank';
            waLink.rel = 'noopener noreferrer';
            waLink.className = 'btn-secondary';
            waLink.style.cssText = 'min-height:32px;font-size:12px;margin:0;';
            waLink.textContent = 'Share on WhatsApp';
            actions.appendChild(copyLinkBtn);
            actions.appendChild(waLink);
            caption.appendChild(strong);
            caption.appendChild(small);
            caption.appendChild(actions);
            qrWrap.appendChild(img);
            qrWrap.appendChild(caption);
            card.appendChild(qrWrap);
          });
        }
      }).observe(resultEl, { childList: true, attributes: true, attributeFilter: ['hidden'] });
    }

    // Working copy buttons for Developer & MCP examples
    document.querySelectorAll('[data-copy-target]').forEach(function (btn) {
      btn.addEventListener('click', function () {
        var target = document.getElementById(btn.getAttribute('data-copy-target'));
        if (!target || !navigator.clipboard) return;
        navigator.clipboard.writeText(target.textContent || '').then(function () {
          var prev = btn.textContent;
          btn.textContent = 'Copied';
          setTimeout(function () { btn.textContent = prev; }, 1600);
        });
      });
    });
  });
})();
