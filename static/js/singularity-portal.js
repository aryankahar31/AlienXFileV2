/* ==========================================================================
   OBSIDIAN SKY — Full-Viewport Deep-Space Starfield & Constellation Emblem
   Inspired by elory.ai: twinkling full-screen stars + star-formed ALIENXCODE X
   constellation that reacts in real time to upload & transfer states.
   Zero external dependencies; WebGL2 + Canvas2D + reduced-motion fallback.
   ========================================================================== */
(function () {
  'use strict';

  var STATES = {
    idle:          { mode: 0 },
    file_detected: { mode: 1 },
    ready:         { mode: 2 },
    processing:    { mode: 3 },
    transferring:  { mode: 4 },
    complete:      { mode: 5 },
    error:         { mode: 6 }
  };

  function ObsidianSky(canvas) {
    this.canvas = canvas;
    this.stateKey = 'idle';
    this.targetMode = 0;
    this.currentMode = 0;
    this.progress = 0;
    this.pointer = { x: 0, y: 0, tx: 0, ty: 0 };
    this.rafId = null;
    this.disposed = false;
    this.paused = false;
    this.isLight = document.documentElement.getAttribute('data-theme') === 'light';
    this.reducedMotion = window.matchMedia && window.matchMedia('(prefers-reduced-motion: reduce)').matches;
    this.startTime = performance.now();

    this.isMobile = window.innerWidth < 768;
    this.bgStars = this.reducedMotion ? 320 : (this.isMobile ? 650 : 1500);
    this.emblemStars = this.reducedMotion ? 220 : (this.isMobile ? 420 : 900);
    this.totalStars = this.bgStars + this.emblemStars;

    this.gl = null;
    this.ctx2d = null;
    this.program = null;
    this.buffers = [];

    this._onResize = this.resize.bind(this);
    this._onPointerMove = this.onPointerMove.bind(this);
    this._onVisibility = this.onVisibility.bind(this);
    this._onStateEvent = this.onStateEvent.bind(this);
    this._onThemeEvent = this.onThemeEvent.bind(this);
    this._onContextLost = this.onContextLost.bind(this);
    this._onContextRestored = this.onContextRestored.bind(this);
    this._tick = this.tick.bind(this);

    this.init();
  }

  ObsidianSky.prototype.init = function () {
    this.resize();
    if (!this.reducedMotion && this.initWebGL2()) {
      // WebGL2 active
    } else {
      this.initCanvas2D();
    }

    window.addEventListener('resize', this._onResize, { passive: true });
    window.addEventListener('pointermove', this._onPointerMove, { passive: true });
    document.addEventListener('visibilitychange', this._onVisibility);
    window.addEventListener('alienx:state', this._onStateEvent);
    window.addEventListener('alienx:theme', this._onThemeEvent);
    this.canvas.addEventListener('webglcontextlost', this._onContextLost, false);
    this.canvas.addEventListener('webglcontextrestored', this._onContextRestored, false);

    if (this.reducedMotion) {
      this.renderFrame(0.0);
    } else {
      this.rafId = requestAnimationFrame(this._tick);
    }
  };

  ObsidianSky.prototype.buildStars = function () {
    var total = this.totalStars;
    var bgCount = this.bgStars;
    var positions = new Float32Array(total * 3); // x, y (NDC -1..1), layer (0=bg, 1=emblem)
    var seeds = new Float32Array(total * 3);     // twinklePhase, size, speed

    // Deterministic PRNG for razor-clean repeatable star distribution
    var s = 421337;
    function rand() {
      s = (s * 1664525 + 1013904223) >>> 0;
      return s / 4294967296;
    }

    // 1. Deep-space background stars across the entire viewport
    for (var i = 0; i < bgCount; i++) {
      positions[i * 3]     = rand() * 2.0 - 1.0;
      positions[i * 3 + 1] = rand() * 2.0 - 1.0;
      positions[i * 3 + 2] = 0.0; // background layer

      seeds[i * 3]     = rand() * Math.PI * 2.0;
      seeds[i * 3 + 1] = 0.55 + Math.pow(rand(), 2.2) * 1.65;
      seeds[i * 3 + 2] = 0.25 + rand() * 0.9;
    }

    // 2. Constellation emblem stars forming the crisp ALIENXCODE X + orbital ring
    // Positioned above the centered title (around y = +0.58 in NDC)
    for (var j = 0; j < this.emblemStars; j++) {
      var idx = bgCount + j;
      var px = 0;
      var py = 0;
      if (j < this.emblemStars * 0.72) {
        // Two precision diagonal strokes forming the X
        var arm = (j % 2 === 0) ? 1.0 : -1.0;
        var t = (rand() * 2.0 - 1.0) * 0.145;
        var thickness = (rand() - 0.5) * 0.022;
        px = t + thickness;
        py = t * arm - thickness * arm;
      } else {
        // Delicate outer constellation ring framing the X
        var theta = rand() * Math.PI * 2.0;
        var rad = 0.195 + (rand() - 0.5) * 0.016;
        px = Math.cos(theta) * rad;
        py = Math.sin(theta) * rad;
      }
      positions[idx * 3]     = px;
      positions[idx * 3 + 1] = py;
      positions[idx * 3 + 2] = 1.0; // constellation emblem layer

      seeds[idx * 3]     = rand() * Math.PI * 2.0;
      seeds[idx * 3 + 1] = 0.9 + Math.pow(rand(), 1.6) * 1.5;
      seeds[idx * 3 + 2] = 0.4 + rand() * 0.8;
    }

    return { positions: positions, seeds: seeds };
  };

  ObsidianSky.prototype.initWebGL2 = function () {
    var gl = this.canvas.getContext('webgl2', { alpha: true, antialias: true, powerPreference: 'high-performance' });
    if (!gl) return false;
    this.gl = gl;

    var vsSource = '#version 300 es\n' +
      'precision highp float;\n' +
      'layout(location=0) in vec3 aPos;\n' +
      'layout(location=1) in vec3 aSeed;\n' +
      'uniform float uTime;\n' +
      'uniform float uMode;\n' +
      'uniform float uProgress;\n' +
      'uniform vec2 uPointer;\n' +
      'uniform vec2 uResolution;\n' +
      'uniform float uScrollY;\n' +
      'out float vAlpha;\n' +
      'out float vIsEmblem;\n' +
      'void main() {\n' +
      '  float aspect = uResolution.x / max(uResolution.y, 1.0);\n' +
      '  float isEmblem = aPos.z;\n' +
      '  vIsEmblem = isEmblem;\n' +
      '  float mDetect = clamp(1.0 - abs(uMode - 1.0), 0.0, 1.0);\n' +
      '  float mTrans  = clamp(1.0 - abs(uMode - 4.0), 0.0, 1.0);\n' +
      '  float mComp   = clamp(1.0 - abs(uMode - 5.0), 0.0, 1.0);\n' +
      '  vec2 p = aPos.xy;\n' +
      '  if (isEmblem < 0.5) {\n' +
      '    // Subtle cosmic drift + upward stream during transfer\n' +
      '    float driftY = uTime * (0.006 + mTrans * (0.12 + uProgress * 0.16)) * aSeed.z;\n' +
      '    p.y = mod(p.y + 1.0 + driftY + uScrollY * 0.00018 * aSeed.z, 2.0) - 1.0;\n' +
      '    p.x += uPointer.x * 0.015 * aSeed.z;\n' +
      '    p.y -= uPointer.y * 0.015 * aSeed.z;\n' +
      '  } else {\n' +
      '    // Aspect-corrected constellation emblem floating above headline\n' +
      '    float scale = (uResolution.x < 640.0) ? 0.62 : 0.72;\n' +
      '    float breath = 1.0 + 0.025 * sin(uTime * 1.1 + aSeed.x) + mDetect * 0.09 + mComp * 0.06;\n' +
      '    vec2 local = p * scale * breath;\n' +
      '    // Gentle orbital micro-shimmer\n' +
      '    float ang = sin(uTime * 0.35) * 0.04 + uPointer.x * 0.08;\n' +
      '    float c = cos(ang), s = sin(ang);\n' +
      '    local = mat2(c, -s, s, c) * local;\n' +
      '    local.x /= max(aspect, 0.55);\n' +
      '    float centerY = (uResolution.x < 640.0) ? 0.72 : 0.66;\n' +
      '    p = vec2(local.x + uPointer.x * 0.02, local.y + centerY - uPointer.y * 0.015 + uScrollY * 0.0012);\n' +
      '  }\n' +
      '  gl_Position = vec4(p, 0.0, 1.0);\n' +
      '  float twinkle = 0.55 + 0.45 * sin(uTime * (0.9 + aSeed.z * 1.6) + aSeed.x);\n' +
      '  float dpr = clamp(uResolution.x / 1280.0, 0.85, 1.6);\n' +
      '  gl_PointSize = aSeed.y * (isEmblem > 0.5 ? 2.1 : 1.55) * dpr;\n' +
      '  vAlpha = (isEmblem > 0.5 ? (0.42 + 0.54 * twinkle) : (0.14 + 0.52 * twinkle));\n' +
      '}\n';

    var fsSource = '#version 300 es\n' +
      'precision highp float;\n' +
      'in float vAlpha;\n' +
      'in float vIsEmblem;\n' +
      'uniform vec3 uColor;\n' +
      'out vec4 fragColor;\n' +
      'void main() {\n' +
      '  vec2 c = gl_PointCoord - vec2(0.5);\n' +
      '  float d = length(c);\n' +
      '  if (d > 0.5) discard;\n' +
      '  float core = smoothstep(0.5, 0.05, d);\n' +
      '  fragColor = vec4(uColor, core * vAlpha);\n' +
      '}\n';

    var vs = this.compileShader(gl, gl.VERTEX_SHADER, vsSource);
    var fs = this.compileShader(gl, gl.FRAGMENT_SHADER, fsSource);
    if (!vs || !fs) return false;

    var prog = gl.createProgram();
    gl.attachShader(prog, vs);
    gl.attachShader(prog, fs);
    gl.linkProgram(prog);
    gl.deleteShader(vs);
    gl.deleteShader(fs);
    if (!gl.getProgramParameter(prog, gl.LINK_STATUS)) {
      gl.deleteProgram(prog);
      return false;
    }
    this.program = prog;

    var data = this.buildStars();
    var arrays = [data.positions, data.seeds];
    for (var i = 0; i < arrays.length; i++) {
      var buf = gl.createBuffer();
      gl.bindBuffer(gl.ARRAY_BUFFER, buf);
      gl.bufferData(gl.ARRAY_BUFFER, arrays[i], gl.STATIC_DRAW);
      gl.enableVertexAttribArray(i);
      gl.vertexAttribPointer(i, 3, gl.FLOAT, false, 0, 0);
      this.buffers.push(buf);
    }

    this.uniforms = {
      uTime: gl.getUniformLocation(prog, 'uTime'),
      uMode: gl.getUniformLocation(prog, 'uMode'),
      uProgress: gl.getUniformLocation(prog, 'uProgress'),
      uPointer: gl.getUniformLocation(prog, 'uPointer'),
      uResolution: gl.getUniformLocation(prog, 'uResolution'),
      uScrollY: gl.getUniformLocation(prog, 'uScrollY'),
      uColor: gl.getUniformLocation(prog, 'uColor')
    };

    gl.enable(gl.BLEND);
    gl.blendFunc(gl.SRC_ALPHA, gl.ONE_MINUS_SRC_ALPHA);
    return true;
  };

  ObsidianSky.prototype.compileShader = function (gl, type, src) {
    var sh = gl.createShader(type);
    gl.shaderSource(sh, src);
    gl.compileShader(sh);
    if (!gl.getShaderParameter(sh, gl.COMPILE_STATUS)) {
      gl.deleteShader(sh);
      return null;
    }
    return sh;
  };

  ObsidianSky.prototype.initCanvas2D = function () {
    this.gl = null;
    this.ctx2d = this.canvas.getContext('2d');
    this.stars2d = this.buildStars();
  };

  ObsidianSky.prototype.resize = function () {
    var dpr = Math.min(window.devicePixelRatio || 1, 2);
    this.canvas.width = Math.max(1, Math.floor(window.innerWidth * dpr));
    this.canvas.height = Math.max(1, Math.floor(window.innerHeight * dpr));
    if (this.gl) {
      this.gl.viewport(0, 0, this.canvas.width, this.canvas.height);
    }
  };

  ObsidianSky.prototype.onPointerMove = function (e) {
    if (this.reducedMotion) return;
    this.pointer.tx = (e.clientX / Math.max(window.innerWidth, 1) - 0.5) * 2.0;
    this.pointer.ty = (e.clientY / Math.max(window.innerHeight, 1) - 0.5) * 2.0;
  };

  ObsidianSky.prototype.onVisibility = function () {
    this.paused = document.hidden;
    if (!this.paused && !this.reducedMotion && !this.disposed && !this.rafId) {
      this.rafId = requestAnimationFrame(this._tick);
    }
  };

  ObsidianSky.prototype.onThemeEvent = function (e) {
    this.isLight = e && e.detail && e.detail.theme === 'light';
    if (this.reducedMotion) this.renderFrame(0.0);
  };

  ObsidianSky.prototype.onContextLost = function (e) {
    e.preventDefault();
    this.paused = true;
  };

  ObsidianSky.prototype.onContextRestored = function () {
    this.paused = false;
    this.initWebGL2();
    if (!this.reducedMotion && !this.rafId) {
      this.rafId = requestAnimationFrame(this._tick);
    }
  };

  ObsidianSky.prototype.onStateEvent = function (e) {
    var d = (e && e.detail) || {};
    var nextKey = STATES[d.state] ? d.state : 'idle';
    this.stateKey = nextKey;
    this.targetMode = STATES[nextKey].mode;
    if (typeof d.progress === 'number' && !isNaN(d.progress)) {
      this.progress = Math.max(0, Math.min(1, d.progress));
    }
    if (this.reducedMotion) {
      this.currentMode = this.targetMode;
      this.renderFrame(0.0);
    }
  };

  ObsidianSky.prototype.tick = function (now) {
    this.rafId = null;
    if (this.disposed || this.paused) return;
    var elapsed = (now - this.startTime) * 0.001;
    this.currentMode += (this.targetMode - this.currentMode) * 0.07;
    this.pointer.x += (this.pointer.tx - this.pointer.x) * 0.05;
    this.pointer.y += (this.pointer.ty - this.pointer.y) * 0.05;
    this.renderFrame(elapsed);
    this.rafId = requestAnimationFrame(this._tick);
  };

  ObsidianSky.prototype.renderFrame = function (elapsed) {
    var starColor = this.stateKey === 'error'
      ? [0.957, 0.247, 0.369]
      : (this.isLight ? [0.12, 0.12, 0.16] : [1.0, 1.0, 1.0]);

    if (this.gl && this.program) {
      var gl = this.gl;
      gl.clearColor(0, 0, 0, 0);
      gl.clear(gl.COLOR_BUFFER_BIT);
      gl.useProgram(this.program);
      gl.uniform1f(this.uniforms.uTime, elapsed);
      gl.uniform1f(this.uniforms.uMode, this.currentMode);
      gl.uniform1f(this.uniforms.uProgress, this.progress);
      gl.uniform2f(this.uniforms.uPointer, this.pointer.x, this.pointer.y);
      gl.uniform2f(this.uniforms.uResolution, this.canvas.width, this.canvas.height);
      gl.uniform1f(this.uniforms.uScrollY, window.scrollY || 0);
      gl.uniform3fv(this.uniforms.uColor, starColor);
      gl.drawArrays(gl.POINTS, 0, this.totalStars);
    } else if (this.ctx2d && this.stars2d) {
      var ctx = this.ctx2d;
      var w = this.canvas.width;
      var h = this.canvas.height;
      ctx.clearRect(0, 0, w, h);
      var pos = this.stars2d.positions;
      ctx.fillStyle = this.isLight ? 'rgba(18, 18, 22, 0.55)' : 'rgba(255, 255, 255, 0.72)';
      var aspect = w / Math.max(h, 1);
      for (var i = 0; i < this.totalStars; i++) {
        var isEmblem = pos[i * 3 + 2] > 0.5;
        var nx = pos[i * 3];
        var ny = pos[i * 3 + 1];
        if (isEmblem) {
          nx = (nx * 0.7) / Math.max(aspect, 0.6);
          ny = ny * 0.7 + 0.66;
        }
        var sx = (nx * 0.5 + 0.5) * w;
        var sy = (0.5 - ny * 0.5) * h;
        ctx.fillRect(sx, sy, isEmblem ? 2.0 : 1.3, isEmblem ? 2.0 : 1.3);
      }
    }
  };

  ObsidianSky.prototype.dispose = function () {
    this.disposed = true;
    if (this.rafId) cancelAnimationFrame(this.rafId);
    window.removeEventListener('resize', this._onResize);
    window.removeEventListener('pointermove', this._onPointerMove);
    document.removeEventListener('visibilitychange', this._onVisibility);
    window.removeEventListener('alienx:state', this._onStateEvent);
    window.removeEventListener('alienx:theme', this._onThemeEvent);
    if (this.gl) {
      for (var i = 0; i < this.buffers.length; i++) this.gl.deleteBuffer(this.buffers[i]);
      if (this.program) this.gl.deleteProgram(this.program);
    }
  };

  function bootSky() {
    var canvas = document.getElementById('singularityCanvas');
    if (!canvas) return;
    window.AlienXPortal = new ObsidianSky(canvas);
  }

  document.addEventListener('DOMContentLoaded', function () {
    if ('requestIdleCallback' in window) {
      window.requestIdleCallback(bootSky, { timeout: 150 });
    } else {
      setTimeout(bootSky, 16);
    }
  });
})();
