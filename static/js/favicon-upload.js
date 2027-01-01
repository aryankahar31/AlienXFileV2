/* AlienXFile upload-only monochrome favicon animator (respects prefers-reduced-motion) */
(function () {
  'use strict';
  var STATIC_HREF = '/static/favicon.svg';
  var timer = null;
  var activeCount = 0;
  var angle = 0;

  function prefersReduced() {
    return Boolean(window.matchMedia && window.matchMedia('(prefers-reduced-motion: reduce)').matches);
  }

  function getIconLink() {
    var link = document.querySelector('link[rel="icon"]');
    if (!link) {
      link = document.createElement('link');
      link.rel = 'icon';
      link.type = 'image/svg+xml';
      document.head.appendChild(link);
    }
    return link;
  }

  function frameSvg(deg) {
    var svg =
      '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 64 64" fill="none">' +
      '<rect width="64" height="64" rx="15" fill="#000000"/>' +
      '<circle cx="32" cy="32" r="26" stroke="#FFFFFF" stroke-opacity="0.18" stroke-width="3"/>' +
      '<circle cx="32" cy="32" r="26" stroke="#FFFFFF" stroke-width="3.5" stroke-linecap="round" stroke-dasharray="42 122" transform="rotate(' + deg + ' 32 32)"/>' +
      '<path d="M21 21 L29 29 M35 35 L43 43 M43 21 L21 43" stroke="#FFFFFF" stroke-width="4.4" stroke-linecap="round"/>' +
      '</svg>';
    return 'data:image/svg+xml;charset=utf-8,' + encodeURIComponent(svg);
  }

  function start() {
    if (prefersReduced() || timer) return;
    var link = getIconLink();
    angle = 0;
    link.href = frameSvg(angle);
    timer = setInterval(function () {
      if (prefersReduced()) {
        stop();
        return;
      }
      angle = (angle + 45) % 360;
      link.href = frameSvg(angle);
    }, 180);
  }

  function stop() {
    if (timer) {
      clearInterval(timer);
      timer = null;
    }
    var link = document.querySelector('link[rel="icon"]');
    if (link) link.href = STATIC_HREF;
  }

  window.AlienXFavicon = {
    setUploading: function (isUploading) {
      if (isUploading) {
        activeCount += 1;
        start();
      } else {
        activeCount = Math.max(0, activeCount - 1);
        if (activeCount === 0) stop();
      }
    }
  };
})();
