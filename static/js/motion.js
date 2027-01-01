/* ==========================================================================
   OBSIDIAN Motion Engine — WAAPI, Spring Indicators, FLIP & Scroll Reveals
   Zero external dependencies; compositor-only transform/opacity animations.
   ========================================================================== */
(function () {
  'use strict';

  var prefersReduced = function () {
    return window.matchMedia && window.matchMedia('(prefers-reduced-motion: reduce)').matches;
  };

  var SPRING_EASING = 'cubic-bezier(0.22, 1, 0.36, 1)';

  /* 1. Sliding Active Pill Indicator for File / Folder / Text Mode Switch */
  function initModeIndicator() {
    var switcher = document.querySelector('.mode-switch');
    if (!switcher) return;
    var indicator = document.createElement('span');
    indicator.className = 'mode-indicator';
    indicator.setAttribute('aria-hidden', 'true');
    switcher.insertBefore(indicator, switcher.firstChild);

    function positionIndicator(animate) {
      var checked = switcher.querySelector('input[type="radio"]:checked');
      if (!checked) return;
      var label = switcher.querySelector('label[for="' + checked.id + '"]');
      if (!label) return;
      var left = label.offsetLeft;
      var width = label.offsetWidth;
      if (!animate || prefersReduced()) {
        indicator.style.transition = 'none';
        indicator.style.transform = 'translateX(' + left + 'px)';
        indicator.style.width = width + 'px';
        void indicator.offsetWidth;
        indicator.style.transition = '';
      } else {
        indicator.style.transform = 'translateX(' + left + 'px)';
        indicator.style.width = width + 'px';
      }
    }

    switcher.querySelectorAll('input[type="radio"]').forEach(function (radio) {
      radio.addEventListener('change', function () {
        positionIndicator(true);
        // Subtle panel fade-in on mode switch without resetting user input
        var target = radio.value === 'text'
          ? document.getElementById('textInputContainer')
          : document.getElementById('fileInputContainer');
        if (target && !prefersReduced() && target.animate) {
          target.animate(
            [
              { opacity: 0.45, transform: 'translateY(4px)' },
              { opacity: 1, transform: 'translateY(0)' }
            ],
            { duration: 220, easing: SPRING_EASING }
          );
        }
      });
    });

    window.addEventListener('resize', function () { positionIndicator(false); }, { passive: true });
    requestAnimationFrame(function () { positionIndicator(false); });
  }

  /* 2. Staggered Blur-to-Sharp Entrance for File Queue & Result Cards */
  function animateRowEntrance(el, index) {
    if (!el || prefersReduced() || !el.animate) return;
    el.animate(
      [
        { opacity: 0, transform: 'translateY(8px) scale(0.985)', filter: 'blur(3px)' },
        { opacity: 1, transform: 'translateY(0) scale(1)', filter: 'blur(0px)' }
      ],
      {
        duration: 240,
        delay: Math.min(index * 35, 175),
        easing: SPRING_EASING,
        fill: 'backwards'
      }
    );
  }

  function initDynamicRowAnimations() {
    var selectedList = document.getElementById('selectedFiles');
    if (selectedList) {
      new MutationObserver(function (mutations) {
        var addedIndex = 0;
        mutations.forEach(function (m) {
          m.addedNodes.forEach(function (node) {
            if (node.nodeType === 1) animateRowEntrance(node, addedIndex++);
          });
        });
      }).observe(selectedList, { childList: true });
    }

    var resultEl = document.getElementById('result');
    if (resultEl) {
      new MutationObserver(function (mutations) {
        var addedIndex = 0;
        mutations.forEach(function (m) {
          m.addedNodes.forEach(function (node) {
            if (node.nodeType === 1) animateRowEntrance(node, addedIndex++);
          });
        });
      }).observe(resultEl, { childList: true });
    }
  }

  /* 3. Password Visibility Toggle (Upload & Recipient Pages) */
  function initPasswordToggles() {
    var pwd = document.getElementById('sharePassword');
    if (!pwd || pwd.dataset.obsidianPwdEnhanced) return;
    pwd.dataset.obsidianPwdEnhanced = '1';

    var wrap = document.createElement('div');
    wrap.className = 'password-input-wrap';
    pwd.parentNode.insertBefore(wrap, pwd);
    wrap.appendChild(pwd);

    var btn = document.createElement('button');
    btn.type = 'button';
    btn.className = 'password-visibility-btn';
    btn.setAttribute('aria-label', 'Show password');
    btn.setAttribute('aria-pressed', 'false');
    btn.textContent = 'Show';
    btn.addEventListener('click', function () {
      var show = pwd.type === 'password';
      pwd.type = show ? 'text' : 'password';
      btn.textContent = show ? 'Hide' : 'Show';
      btn.setAttribute('aria-label', show ? 'Hide password' : 'Show password');
      btn.setAttribute('aria-pressed', show ? 'true' : 'false');
    });
    wrap.appendChild(btn);
  }

  /* 4. Restrained Scroll-Linked Section Reveals (No Scroll Hijacking) */
  function initScrollReveals() {
    var els = document.querySelectorAll('.reveal-on-scroll');
    if (!els.length) return;
    if (prefersReduced() || !('IntersectionObserver' in window)) {
      els.forEach(function (el) { el.classList.add('is-visible'); });
      return;
    }
    var io = new IntersectionObserver(function (entries) {
      entries.forEach(function (entry) {
        if (entry.isIntersecting) {
          entry.target.classList.add('is-visible');
          io.unobserve(entry.target);
        }
      });
    }, { threshold: 0.12, rootMargin: '0px 0px -30px 0px' });
    els.forEach(function (el) { io.observe(el); });
  }

  /* 5. Real Frame-Time Measurement Utility (No Unverified FPS Claims) */
  function measureFPS(durationMs) {
    return new Promise(function (resolve) {
      var frames = [];
      var start = performance.now();
      var prev = start;
      function step(now) {
        frames.push(now - prev);
        prev = now;
        if (now - start < (durationMs || 1500)) {
          requestAnimationFrame(step);
        } else {
          var valid = frames.slice(1);
          var avg = valid.reduce(function (a, b) { return a + b; }, 0) / Math.max(valid.length, 1);
          var dropped = valid.filter(function (dt) { return dt > 20; }).length;
          resolve({
            frames: valid.length,
            avgFrameMs: Number(avg.toFixed(2)),
            fps: Number((1000 / Math.max(avg, 0.1)).toFixed(1)),
            droppedFrames: dropped
          });
        }
      }
      requestAnimationFrame(step);
    });
  }

  document.addEventListener('DOMContentLoaded', function () {
    initModeIndicator();
    initDynamicRowAnimations();
    initPasswordToggles();
    initScrollReveals();
  });

  window.AlienXMotion = { measureFPS: measureFPS };
})();
