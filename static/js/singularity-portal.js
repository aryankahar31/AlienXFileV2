/* ==========================================================================
   OBSIDIAN SKY v2 — Elory-Inspired Spring-Physics Starfield & Particle Emblem
   - Intro animation: stars spawn dispersed across space and spring-assemble
     into the razor-sharp star-formed ALIENXCODE X emblem.
   - Interactive fluid cursor repulsion: sweeping the pointer through the
     emblem smoothly parts & swirls particles, which spring back into form.
   - Transfer states: real upload progress drives upward star drift; complete
     triggers a clean scatter-and-reassemble celebration.
   Zero external dependencies; 60 FPS spring-damped physics; reduced-motion safe.
   ========================================================================== */
(function () {
  'use strict';

  function ObsidianSkyPhysics(canvas) {
    this.canvas = canvas;
    this.ctx = canvas.getContext('2d', { alpha: true });
    this.dpr = Math.min(window.devicePixelRatio || 1, 2);
    this.width = window.innerWidth;
    this.height = window.innerHeight;

    this.stateKey = 'idle';
    this.progress = 0;
    this.isLight = document.documentElement.getAttribute('data-theme') === 'light';
    this.reducedMotion = window.matchMedia && window.matchMedia('(prefers-reduced-motion: reduce)').matches;
    this.paused = false;
    this.disposed = false;
    this.rafId = null;
    this.startTime = performance.now();

    // Pointer / touch state with velocity tracking for silky fluid wake
    this.pointer = { x: -9999, y: -9999, vx: 0, vy: 0, active: false, isTouch: false };
    this.touchOnEmblem = false;
    this.touchStart = { x: 0, y: 0, moved: false };
    this.lastWidth = this.width;

    this.bgStars = [];
    this.emblemParticles = [];

    this._onResize = this.handleResize.bind(this);
    this._onPointerDown = this.handlePointerDown.bind(this);
    this._onPointerMove = this.handlePointerMove.bind(this);
    this._onPointerUp = this.handlePointerUp.bind(this);
    this._onPointerLeave = this.handlePointerLeave.bind(this);
    this._onTouchStart = this.handleTouchStart.bind(this);
    this._onTouchMove = this.handleTouchMove.bind(this);
    this._onTouchEnd = this.handleTouchEnd.bind(this);
    this._onClick = this.handleClick.bind(this);
    this._onVisibility = this.handleVisibility.bind(this);
    this._onStateEvent = this.handleStateEvent.bind(this);
    this._onThemeEvent = this.handleThemeEvent.bind(this);
    this._tick = this.tick.bind(this);

    this.init();
  }

  ObsidianSkyPhysics.prototype.init = function () {
    this.resizeCanvas();
    this.buildBackgroundStars();
    this.buildEmblemParticles(true); // true = start scattered for cinematic intro assembly!

    window.addEventListener('resize', this._onResize, { passive: true });
    window.addEventListener('pointerdown', this._onPointerDown, { passive: true });
    window.addEventListener('pointermove', this._onPointerMove, { passive: true });
    window.addEventListener('pointerup', this._onPointerUp, { passive: true });
    window.addEventListener('pointercancel', this._onPointerUp, { passive: true });
    window.addEventListener('pointerleave', this._onPointerLeave, { passive: true });
    window.addEventListener('touchstart', this._onTouchStart, { passive: true });
    window.addEventListener('touchmove', this._onTouchMove, { passive: false });
    window.addEventListener('touchend', this._onTouchEnd, { passive: true });
    window.addEventListener('touchcancel', this._onTouchEnd, { passive: true });
    window.addEventListener('click', this._onClick, { passive: true });
    document.addEventListener('visibilitychange', this._onVisibility);
    window.addEventListener('alienx:state', this._onStateEvent);
    window.addEventListener('alienx:theme', this._onThemeEvent);

    if (this.reducedMotion) {
      this.render(0);
    } else {
      this.rafId = requestAnimationFrame(this._tick);
    }
  };

  ObsidianSkyPhysics.prototype.getEmblemCenter = function () {
    var isMobile = this.width < 640;
    return {
      cx: this.width * 0.5,
      cy: isMobile ? 132 : Math.min(182, this.height * 0.205)
    };
  };

  ObsidianSkyPhysics.prototype.isNearEmblem = function (clientX, clientY) {
    var c = this.getEmblemCenter();
    var viewY = c.cy - (window.scrollY || 0);
    var hitRadius = this.width < 640 ? 105 : 130;
    return Math.hypot(clientX - c.cx, clientY - viewY) < hitRadius;
  };

  ObsidianSkyPhysics.prototype.resizeCanvas = function () {
    this.dpr = Math.min(window.devicePixelRatio || 1, 2);
    this.width = window.innerWidth;
    this.height = window.innerHeight;
    this.canvas.width = Math.max(1, Math.floor(this.width * this.dpr));
    this.canvas.height = Math.max(1, Math.floor(this.height * this.dpr));
    this.ctx.setTransform(this.dpr, 0, 0, this.dpr, 0, 0);
  };

  ObsidianSkyPhysics.prototype.handleResize = function () {
    var widthChanged = Math.abs(window.innerWidth - this.lastWidth) > 4;
    this.resizeCanvas();
    // Ignore mobile URL-bar height-only resize jank so particles never snap/reset on scroll.
    if (widthChanged) {
      this.lastWidth = this.width;
      this.buildBackgroundStars();
      this.buildEmblemParticles(false);
    }
    if (this.reducedMotion) this.render(0);
  };

  ObsidianSkyPhysics.prototype.buildBackgroundStars = function () {
    var count = this.reducedMotion ? 220 : (this.width < 768 ? 420 : 900);
    this.bgStars = new Array(count);
    var s = 133742;
    function rand() {
      s = (s * 1664525 + 1013904223) >>> 0;
      return s / 4294967296;
    }
    for (var i = 0; i < count; i++) {
      this.bgStars[i] = {
        x: rand() * this.width,
        y: rand() * this.height,
        r: 0.45 + Math.pow(rand(), 2.4) * 1.15,
        baseAlpha: 0.14 + rand() * 0.48,
        phase: rand() * Math.PI * 2,
        speed: 0.5 + rand() * 1.4,
        depth: 0.2 + rand() * 0.8
      };
    }
  };

  // Sample crisp target points from an offscreen canvas drawing of the ALIENXCODE X + ring
  ObsidianSkyPhysics.prototype.sampleEmblemTargets = function () {
    var isMobile = this.width < 640;
    var size = isMobile ? 148 : 186;
    var off = document.createElement('canvas');
    off.width = size;
    off.height = size;
    var octx = off.getContext('2d');

    octx.clearRect(0, 0, size, size);
    octx.strokeStyle = '#ffffff';
    octx.lineCap = 'round';

    // Crisp outer orbital ring
    octx.lineWidth = isMobile ? 5.5 : 7;
    octx.beginPath();
    octx.arc(size / 2, size / 2, size * 0.41, 0, Math.PI * 2);
    octx.stroke();

    // Razor-sharp ALIENXCODE X strokes
    var pad = size * 0.255;
    octx.lineWidth = isMobile ? 11 : 14;
    octx.beginPath();
    octx.moveTo(pad, pad);
    octx.lineTo(size - pad, size - pad);
    octx.moveTo(size - pad, pad);
    octx.lineTo(pad, size - pad);
    octx.stroke();

    var img = octx.getImageData(0, 0, size, size).data;
    var step = isMobile ? 3 : 2;
    var targets = [];
    var cx = this.width * 0.5;
    var cy = isMobile ? 132 : Math.min(182, this.height * 0.205);

    for (var y = 0; y < size; y += step) {
      for (var x = 0; x < size; x += step) {
        var alpha = img[(y * size + x) * 4 + 3];
        if (alpha > 90) {
          targets.push({
            tx: cx + (x - size * 0.5),
            ty: cy + (y - size * 0.5)
          });
        }
      }
    }
    return targets;
  };

  ObsidianSkyPhysics.prototype.buildEmblemParticles = function (scatterIntro) {
    var targets = this.sampleEmblemTargets();
    var maxCount = this.reducedMotion ? 500 : (this.width < 768 ? 900 : 1850);
    var stride = targets.length > maxCount ? targets.length / maxCount : 1;
    var particles = [];
    var cx = this.width * 0.5;
    var cy = this.width < 640 ? 132 : Math.min(182, this.height * 0.205);

    for (var idx = 0; idx < targets.length; idx += stride) {
      var t = targets[Math.floor(idx)];
      var angle = Math.atan2(t.ty - cy, t.tx - cx) + (Math.random() - 0.5) * 0.8;
      var dist = 140 + Math.random() * Math.max(this.width, this.height) * 0.42;
      var startX = (scatterIntro && !this.reducedMotion) ? (cx + Math.cos(angle) * dist) : t.tx;
      var startY = (scatterIntro && !this.reducedMotion) ? (cy + Math.sin(angle) * dist) : t.ty;

      particles.push({
        x: startX,
        y: startY,
        vx: (scatterIntro && !this.reducedMotion) ? (Math.random() - 0.5) * 2.5 : 0,
        vy: (scatterIntro && !this.reducedMotion) ? (Math.random() - 0.5) * 2.5 : 0,
        tx: t.tx,
        ty: t.ty,
        r: 0.7 + Math.random() * 0.95,
        alpha: 0.48 + Math.random() * 0.52,
        phase: Math.random() * Math.PI * 2,
        spring: 0.042 + Math.random() * 0.024,
        damping: 0.83 + Math.random() * 0.045,
        delay: scatterIntro ? Math.random() * 0.32 : 0
      });
    }
    this.emblemParticles = particles;
  };

  ObsidianSkyPhysics.prototype.triggerScatterBurst = function (strength) {
    if (this.reducedMotion) return;
    var cx = this.width * 0.5;
    var cy = this.width < 640 ? 132 : Math.min(182, this.height * 0.205);
    var p = this.emblemParticles;
    var power = strength || 14;
    for (var i = 0; i < p.length; i++) {
      var dx = p[i].x - cx;
      var dy = p[i].y - cy;
      var d = Math.hypot(dx, dy) || 1;
      var jitter = 0.65 + Math.random() * 0.8;
      p[i].vx += (dx / d) * power * jitter + (Math.random() - 0.5) * 4;
      p[i].vy += (dy / d) * power * jitter + (Math.random() - 0.5) * 4;
    }
  };

  ObsidianSkyPhysics.prototype._updatePointer = function (nx, ny, isTouch) {
    if (this.pointer.active) {
      var rawVx = (nx - this.pointer.x) * 0.35;
      var rawVy = (ny - this.pointer.y) * 0.35;
      this.pointer.vx = Math.max(-18, Math.min(18, rawVx));
      this.pointer.vy = Math.max(-18, Math.min(18, rawVy));
    } else {
      this.pointer.vx = 0;
      this.pointer.vy = 0;
    }
    this.pointer.x = nx;
    this.pointer.y = ny;
    this.pointer.isTouch = Boolean(isTouch);
    this.pointer.active = true;
  };

  ObsidianSkyPhysics.prototype._clearPointer = function () {
    this.pointer.active = false;
    this.pointer.isTouch = false;
    this.pointer.vx = 0;
    this.pointer.vy = 0;
    this.pointer.x = -9999;
    this.pointer.y = -9999;
  };

  ObsidianSkyPhysics.prototype.handlePointerDown = function (e) {
    if (e.pointerType === 'touch') return; // handled cleanly by touch* listeners
    this._updatePointer(e.clientX, e.clientY, false);
  };

  ObsidianSkyPhysics.prototype.handlePointerMove = function (e) {
    if (e.pointerType === 'touch') return; // handled cleanly by touch* listeners
    this._updatePointer(e.clientX, e.clientY, false);
  };

  ObsidianSkyPhysics.prototype.handlePointerUp = function (e) {
    if (e.pointerType === 'touch') {
      this._clearPointer();
    }
  };

  ObsidianSkyPhysics.prototype.handlePointerLeave = function () {
    this._clearPointer();
  };

  ObsidianSkyPhysics.prototype.handleTouchStart = function (e) {
    if (!e.touches || !e.touches.length) return;
    var t = e.touches[0];
    var target = e.target;
    var interactive = target && target.closest && target.closest('a, button, input, textarea, select, label, summary, form');
    if (interactive) {
      this.touchOnEmblem = false;
      return;
    }
    var near = this.isNearEmblem(t.clientX, t.clientY);
    this.touchOnEmblem = near;
    this.touchStart = { x: t.clientX, y: t.clientY, moved: false };
    if (near) {
      this._updatePointer(t.clientX, t.clientY, true);
    }
  };

  ObsidianSkyPhysics.prototype.handleTouchMove = function (e) {
    if (!this.touchOnEmblem || !e.touches || !e.touches.length) return;
    var t = e.touches[0];
    if (Math.hypot(t.clientX - this.touchStart.x, t.clientY - this.touchStart.y) > 8) {
      this.touchStart.moved = true;
    }
    // Prevent page scroll ONLY while actively dragging inside the top emblem area.
    if (e.cancelable) e.preventDefault();
    this._updatePointer(t.clientX, t.clientY, true);
  };

  ObsidianSkyPhysics.prototype.handleTouchEnd = function () {
    if (this.touchOnEmblem && !this.touchStart.moved) {
      this.triggerScatterBurst(11);
    }
    this.touchOnEmblem = false;
    this._clearPointer();
  };

  ObsidianSkyPhysics.prototype.handleClick = function (e) {
    // Mouse click near the constellation emblem gives a tactile scatter-and-reform burst
    if (this.pointer.isTouch) return;
    if (this.isNearEmblem(e.clientX, e.clientY)) {
      this.triggerScatterBurst(12);
    }
  };

  ObsidianSkyPhysics.prototype.handleVisibility = function () {
    this.paused = document.hidden;
    if (!this.paused && !this.reducedMotion && !this.disposed && !this.rafId) {
      this.rafId = requestAnimationFrame(this._tick);
    }
  };

  ObsidianSkyPhysics.prototype.handleThemeEvent = function (e) {
    this.isLight = e && e.detail && e.detail.theme === 'light';
    if (this.reducedMotion) this.render(0);
  };

  ObsidianSkyPhysics.prototype.handleStateEvent = function (e) {
    var d = (e && e.detail) || {};
    var prev = this.stateKey;
    this.stateKey = d.state || 'idle';
    if (typeof d.progress === 'number' && !isNaN(d.progress)) {
      this.progress = Math.max(0, Math.min(1, d.progress));
    }
    if (this.stateKey === 'complete' && prev !== 'complete') {
      this.triggerScatterBurst(16);
    } else if (this.stateKey === 'file_detected' && prev !== 'file_detected') {
      this.triggerScatterBurst(5);
    }
  };

  ObsidianSkyPhysics.prototype.tick = function (now) {
    this.rafId = null;
    if (this.disposed || this.paused) return;
    var elapsed = (now - this.startTime) * 0.001;
    this.render(elapsed);
    this.rafId = requestAnimationFrame(this._tick);
  };

  ObsidianSkyPhysics.prototype.render = function (elapsed) {
    var ctx = this.ctx;
    var w = this.width;
    var h = this.height;
    var scrollY = window.scrollY || 0;
    ctx.clearRect(0, 0, w, h);

    var rgb = this.stateKey === 'error'
      ? '244, 63, 94'
      : (this.isLight ? '15, 15, 20' : '255, 255, 255');

    // 1. Deep-space twinkling background starfield
    var transferBoost = this.stateKey === 'transferring' ? (1.8 + this.progress * 3.5) : 0.06;
    var bg = this.bgStars;
    for (var i = 0; i < bg.length; i++) {
      var st = bg[i];
      if (!this.reducedMotion) {
        st.y -= transferBoost * st.depth;
        if (st.y < -4) st.y = h + 4;
      }
      var twinkle = 0.58 + 0.42 * Math.sin(elapsed * st.speed + st.phase);
      var a = st.baseAlpha * twinkle;
      ctx.fillStyle = 'rgba(' + rgb + ',' + a.toFixed(3) + ')';
      ctx.fillRect(st.x, st.y, st.r, st.r);
    }

    // 2. Spring-physics ALIENXCODE X particle emblem with fluid cursor repulsion
    var px = this.pointer.x;
    var py = this.pointer.y + scrollY; // match emblem's document-scrolled Y
    var pvx = this.pointer.vx;
    var pvy = this.pointer.vy;
    this.pointer.vx *= 0.82;
    this.pointer.vy *= 0.82;

    var repelRadius = this.pointer.isTouch ? 92 : (w < 640 ? 84 : 112);
    var repelRadiusSq = repelRadius * repelRadius;
    var parts = this.emblemParticles;

    for (var j = 0; j < parts.length; j++) {
      var pt = parts[j];
      if (!this.reducedMotion && elapsed >= pt.delay) {
        // Subtle organic living shimmer around target
        var jx = Math.sin(elapsed * 1.3 + pt.phase) * 0.55;
        var jy = Math.cos(elapsed * 1.1 + pt.phase) * 0.55;
        var tx = pt.tx + jx;
        var ty = pt.ty + jy;

        // Spring pull back to razor-sharp emblem target
        pt.vx += (tx - pt.x) * pt.spring;
        pt.vy += (ty - pt.y) * pt.spring;

        // Elory-style silky fluid cursor repulsion + swirl wake
        if (this.pointer.active) {
          var dx = pt.x - px;
          var dy = pt.y - py;
          var distSq = dx * dx + dy * dy;
          if (distSq < repelRadiusSq && distSq > 0.01) {
            var dist = Math.sqrt(distSq);
            var falloff = (1.0 - dist / repelRadius);
            var force = falloff * falloff * 11.5;
            pt.vx += (dx / dist) * force + pvx * falloff * 0.45;
            pt.vy += (dy / dist) * force + pvy * falloff * 0.45;
          }
        }

        pt.vx *= pt.damping;
        pt.vy *= pt.damping;
        pt.x += pt.vx;
        pt.y += pt.vy;
      }

      var drawY = pt.y - scrollY;
      if (drawY < -20 || drawY > h + 20) continue;
      var shimmer = 0.65 + 0.35 * Math.sin(elapsed * 1.8 + pt.phase);
      ctx.fillStyle = 'rgba(' + rgb + ',' + (pt.alpha * shimmer).toFixed(3) + ')';
      ctx.fillRect(pt.x, drawY, pt.r, pt.r);
    }
  };

  ObsidianSkyPhysics.prototype.dispose = function () {
    this.disposed = true;
    if (this.rafId) cancelAnimationFrame(this.rafId);
    window.removeEventListener('resize', this._onResize);
    window.removeEventListener('pointerdown', this._onPointerDown);
    window.removeEventListener('pointermove', this._onPointerMove);
    window.removeEventListener('pointerup', this._onPointerUp);
    window.removeEventListener('pointercancel', this._onPointerUp);
    window.removeEventListener('pointerleave', this._onPointerLeave);
    window.removeEventListener('touchstart', this._onTouchStart);
    window.removeEventListener('touchmove', this._onTouchMove);
    window.removeEventListener('touchend', this._onTouchEnd);
    window.removeEventListener('touchcancel', this._onTouchEnd);
    window.removeEventListener('click', this._onClick);
    document.removeEventListener('visibilitychange', this._onVisibility);
    window.removeEventListener('alienx:state', this._onStateEvent);
    window.removeEventListener('alienx:theme', this._onThemeEvent);
  };

  function boot() {
    var canvas = document.getElementById('singularityCanvas');
    if (!canvas) return;
    window.AlienXPortal = new ObsidianSkyPhysics(canvas);
  }

  document.addEventListener('DOMContentLoaded', boot);
})();
