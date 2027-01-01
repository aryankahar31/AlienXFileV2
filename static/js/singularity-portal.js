/* ==========================================================================
   SINGULARITY — Real-Time WebGL2 / GLSL Particle Portal Engine
   Zero external dependencies, adaptive quality, reduced-motion & 2D fallback.
   States: idle | file_detected | ready | processing | transferring | complete | error
   ========================================================================== */
(function () {
  'use strict';

  var STATES = {
    idle:          { label: 'STATE 01 · IDLE',         color: [0.0, 1.0, 0.533],  accent: [0.22, 0.74, 0.97], mode: 0 },
    file_detected: { label: 'STATE 02 · DETECTED',     color: [0.0, 1.0, 0.533],  accent: [0.55, 1.0, 0.78],  mode: 1 },
    ready:         { label: 'STATE 03 · READY',        color: [0.0, 1.0, 0.533],  accent: [0.22, 0.74, 0.97], mode: 2 },
    processing:    { label: 'STATE 04 · PROCESSING',   color: [0.22, 0.74, 0.97], accent: [0.0, 1.0, 0.533],  mode: 3 },
    transferring:  { label: 'STATE 05 · TRANSFERRING', color: [0.22, 0.74, 0.97], accent: [0.0, 1.0, 0.533],  mode: 4 },
    complete:      { label: 'STATE 06 · COMPLETE',     color: [0.0, 1.0, 0.533],  accent: [0.75, 1.0, 0.90],  mode: 5 },
    error:         { label: 'STATE 07 · ERROR',        color: [0.957, 0.247, 0.369], accent: [0.96, 0.62, 0.04], mode: 6 }
  };

  function SingularityPortal(canvas, stageEl) {
    this.canvas = canvas;
    this.stageEl = stageEl;
    this.stateKey = 'idle';
    this.targetMode = 0;
    this.currentMode = 0;
    this.progress = 0;
    this.pointer = { x: 0, y: 0, tx: 0, ty: 0 };
    this.rafId = null;
    this.disposed = false;
    this.paused = false;
    this.reducedMotion = window.matchMedia && window.matchMedia('(prefers-reduced-motion: reduce)').matches;
    this.startTime = performance.now();

    this.stateLabelEl = stageEl ? stageEl.querySelector('[data-portal-state-label]') : null;
    this.rendererEl = stageEl ? stageEl.querySelector('[data-portal-renderer]') : null;
    this.progressEl = stageEl ? stageEl.querySelector('[data-portal-progress]') : null;
    this.payloadEl = stageEl ? stageEl.querySelector('[data-portal-payload]') : null;

    this.isMobile = window.innerWidth < 768;
    this.particleCount = this.reducedMotion ? 320 : (this.isMobile ? 750 : 1800);

    this.gl = null;
    this.ctx2d = null;
    this.program = null;
    this.buffers = [];

    this._onResize = this.resize.bind(this);
    this._onPointerMove = this.onPointerMove.bind(this);
    this._onVisibility = this.onVisibility.bind(this);
    this._onStateEvent = this.onStateEvent.bind(this);
    this._onContextLost = this.onContextLost.bind(this);
    this._onContextRestored = this.onContextRestored.bind(this);
    this._tick = this.tick.bind(this);

    this.init();
  }

  SingularityPortal.prototype.init = function () {
    this.resize();
    if (!this.reducedMotion && this.initWebGL2()) {
      if (this.rendererEl) this.rendererEl.textContent = 'WebGL2 · ' + this.particleCount + ' pts';
    } else {
      this.initCanvas2D();
      if (this.rendererEl) {
        this.rendererEl.textContent = this.reducedMotion ? 'Static · Reduced Motion' : 'Canvas2D · Fallback';
      }
    }

    window.addEventListener('resize', this._onResize, { passive: true });
    window.addEventListener('pointermove', this._onPointerMove, { passive: true });
    document.addEventListener('visibilitychange', this._onVisibility);
    window.addEventListener('alienx:state', this._onStateEvent);
    this.canvas.addEventListener('webglcontextlost', this._onContextLost, false);
    this.canvas.addEventListener('webglcontextrestored', this._onContextRestored, false);

    this.applyHUD();
    if (this.reducedMotion) {
      this.renderFrame(0.0);
    } else {
      this.rafId = requestAnimationFrame(this._tick);
    }
  };

  SingularityPortal.prototype.buildGeometry = function () {
    var n = this.particleCount;
    var idlePos = new Float32Array(n * 3);
    var readyPos = new Float32Array(n * 3);
    var completePos = new Float32Array(n * 3);
    var seeds = new Float32Array(n * 3);

    for (var i = 0; i < n; i++) {
      var u = (i / n) * Math.PI * 2.0;
      var v = ((i * 2654435761) % 1000) / 1000 * Math.PI * 2.0;
      var rSeed = ((i * 1597334677) % 1000) / 1000;

      // STATE 01: Toroidal orbital singularity ring
      var R = 0.62 + (rSeed - 0.5) * 0.14;
      var r = 0.14 * (0.35 + 0.65 * Math.sin(v));
      idlePos[i * 3]     = (R + r * Math.cos(v)) * Math.cos(u);
      idlePos[i * 3 + 1] = (R + r * Math.cos(v)) * Math.sin(u);
      idlePos[i * 3 + 2] = r * Math.sin(v) * 1.4;

      // STATE 03: Geometric octahedral / file-frame lattice
      var face = i % 12;
      var t = rSeed * 2.0 - 1.0;
      var s = 0.54;
      var rx = 0, ry = 0, rz = 0;
      if (face < 4) {
        rx = (face % 2 === 0 ? -s : s);
        ry = (face < 2 ? -s : s);
        rz = t * s;
      } else if (face < 8) {
        rx = t * s;
        ry = ((face - 4) % 2 === 0 ? -s : s);
        rz = ((face - 4) < 2 ? -s : s);
      } else {
        rx = ((face - 8) % 2 === 0 ? -s : s);
        ry = t * s;
        rz = ((face - 8) < 2 ? -s : s);
      }
      readyPos[i * 3]     = rx;
      readyPos[i * 3 + 1] = ry;
      readyPos[i * 3 + 2] = rz;

      // STATE 06: ALIENXCODE X convergence emblem
      var arm = i % 2 === 0 ? 1.0 : -1.0;
      var diag = (rSeed * 2.0 - 1.0) * 0.62;
      var spread = (((i * 7919) % 100) / 100 - 0.5) * 0.09;
      completePos[i * 3]     = diag + spread;
      completePos[i * 3 + 1] = diag * arm - spread * arm;
      completePos[i * 3 + 2] = (((i * 104729) % 100) / 100 - 0.5) * 0.14;

      seeds[i * 3]     = rSeed;
      seeds[i * 3 + 1] = u;
      seeds[i * 3 + 2] = (i % 7) / 7.0;
    }

    return { idlePos: idlePos, readyPos: readyPos, completePos: completePos, seeds: seeds };
  };

  SingularityPortal.prototype.initWebGL2 = function () {
    var gl = this.canvas.getContext('webgl2', { alpha: true, antialias: true, powerPreference: 'high-performance' });
    if (!gl) return false;
    this.gl = gl;

    var vsSource = '#version 300 es\n' +
      'precision highp float;\n' +
      'layout(location=0) in vec3 aIdle;\n' +
      'layout(location=1) in vec3 aReady;\n' +
      'layout(location=2) in vec3 aComplete;\n' +
      'layout(location=3) in vec3 aSeed;\n' +
      'uniform float uTime;\n' +
      'uniform float uMode;\n' +
      'uniform float uProgress;\n' +
      'uniform vec2 uPointer;\n' +
      'uniform vec2 uResolution;\n' +
      'uniform vec3 uColorA;\n' +
      'uniform vec3 uColorB;\n' +
      'out vec3 vColor;\n' +
      'out float vAlpha;\n' +
      'mat2 rot(float a){ float c=cos(a), s=sin(a); return mat2(c,-s,s,c); }\n' +
      'void main() {\n' +
      '  float t = uTime * 0.45;\n' +
      '  vec3 p = aIdle;\n' +
      '  // File detected expansion (mode 1)\n' +
      '  float mDetect = clamp(1.0 - abs(uMode - 1.0), 0.0, 1.0);\n' +
      '  // Ready geometric cube (mode 2)\n' +
      '  float mReady = clamp(1.0 - abs(uMode - 2.0), 0.0, 1.0);\n' +
      '  // Processing vortex (mode 3)\n' +
      '  float mProc = clamp(1.0 - abs(uMode - 3.0), 0.0, 1.0);\n' +
      '  // Transferring stream (mode 4)\n' +
      '  float mTrans = clamp(1.0 - abs(uMode - 4.0), 0.0, 1.0);\n' +
      '  // Complete X emblem (mode 5)\n' +
      '  float mComp = clamp(1.0 - abs(uMode - 5.0), 0.0, 1.0);\n' +
      '  // Error ring (mode 6)\n' +
      '  float mErr = clamp(1.0 - abs(uMode - 6.0), 0.0, 1.0);\n' +
      '  p = mix(p, aReady, mReady);\n' +
      '  p = mix(p, aComplete, mComp);\n' +
      '  p *= (1.0 + mDetect * 0.22 * sin(t * 2.5 + aSeed.y));\n' +
      '  if (mProc > 0.01) {\n' +
      '    float swirl = t * 2.8 + aSeed.x * 6.2831;\n' +
      '    p.xy = rot(swirl * mProc) * p.xy * (1.0 - 0.3 * mProc);\n' +
      '  }\n' +
      '  if (mTrans > 0.01) {\n' +
      '    float zFlow = fract(aSeed.x + uTime * (0.4 + uProgress * 0.9)) * 2.0 - 1.0;\n' +
      '    vec3 streamP = vec3(cos(aSeed.y) * (0.28 + 0.16 * aSeed.z), sin(aSeed.y) * (0.28 + 0.16 * aSeed.z), zFlow);\n' +
      '    p = mix(p, streamP, mTrans);\n' +
      '  }\n' +
      '  if (mErr > 0.01) {\n' +
      '    p = mix(p, aIdle * 0.85, mErr);\n' +
      '  }\n' +
      '  // Subtle orbital rotation + pointer parallax\n' +
      '  float spin = t * (0.55 - mComp * 0.35 - mErr * 0.4);\n' +
      '  p.xz = rot(spin + uPointer.x * 0.35) * p.xz;\n' +
      '  p.yz = rot(0.32 + uPointer.y * 0.25) * p.yz;\n' +
      '  float z = p.z + 2.35;\n' +
      '  float fov = 1.55;\n' +
      '  float aspect = uResolution.x / max(uResolution.y, 1.0);\n' +
      '  vec2 proj = (p.xy * fov) / z;\n' +
      '  proj.x /= aspect;\n' +
      '  gl_Position = vec4(proj, p.z * 0.1, 1.0);\n' +
      '  float depthScale = clamp(2.6 / z, 0.7, 2.2);\n' +
      '  gl_PointSize = (2.2 + aSeed.z * 2.4) * depthScale;\n' +
      '  vColor = mix(uColorA, uColorB, aSeed.x);\n' +
      '  vAlpha = clamp(0.35 + 0.55 * (1.2 - p.z * 0.4), 0.18, 0.92);\n' +
      '}\n';

    var fsSource = '#version 300 es\n' +
      'precision highp float;\n' +
      'in vec3 vColor;\n' +
      'in float vAlpha;\n' +
      'out vec4 fragColor;\n' +
      'void main() {\n' +
      '  vec2 c = gl_PointCoord - vec2(0.5);\n' +
      '  float d = length(c);\n' +
      '  if (d > 0.5) discard;\n' +
      '  float core = smoothstep(0.5, 0.08, d);\n' +
      '  fragColor = vec4(vColor, core * vAlpha);\n' +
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

    var geom = this.buildGeometry();
    var arrays = [geom.idlePos, geom.readyPos, geom.completePos, geom.seeds];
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
      uColorA: gl.getUniformLocation(prog, 'uColorA'),
      uColorB: gl.getUniformLocation(prog, 'uColorB')
    };

    gl.enable(gl.BLEND);
    gl.blendFunc(gl.SRC_ALPHA, gl.ONE);
    return true;
  };

  SingularityPortal.prototype.compileShader = function (gl, type, src) {
    var sh = gl.createShader(type);
    gl.shaderSource(sh, src);
    gl.compileShader(sh);
    if (!gl.getShaderParameter(sh, gl.COMPILE_STATUS)) {
      gl.deleteShader(sh);
      return null;
    }
    return sh;
  };

  SingularityPortal.prototype.initCanvas2D = function () {
    this.gl = null;
    this.ctx2d = this.canvas.getContext('2d');
    this.geom2d = this.buildGeometry();
  };

  SingularityPortal.prototype.resize = function () {
    if (!this.canvas || !this.stageEl) return;
    var rect = this.stageEl.getBoundingClientRect();
    var dpr = Math.min(window.devicePixelRatio || 1, 2);
    this.canvas.width = Math.max(1, Math.floor(rect.width * dpr));
    this.canvas.height = Math.max(1, Math.floor(rect.height * dpr));
    if (this.gl) {
      this.gl.viewport(0, 0, this.canvas.width, this.canvas.height);
    }
  };

  SingularityPortal.prototype.onPointerMove = function (e) {
    if (!this.stageEl || this.reducedMotion) return;
    var rect = this.stageEl.getBoundingClientRect();
    if (!rect.width || !rect.height) return;
    this.pointer.tx = ((e.clientX - rect.left) / rect.width - 0.5) * 2.0;
    this.pointer.ty = ((e.clientY - rect.top) / rect.height - 0.5) * 2.0;
  };

  SingularityPortal.prototype.onVisibility = function () {
    this.paused = document.hidden;
    if (!this.paused && !this.reducedMotion && !this.disposed && !this.rafId) {
      this.rafId = requestAnimationFrame(this._tick);
    }
  };

  SingularityPortal.prototype.onContextLost = function (e) {
    e.preventDefault();
    this.paused = true;
  };

  SingularityPortal.prototype.onContextRestored = function () {
    this.paused = false;
    this.initWebGL2();
    if (!this.reducedMotion && !this.rafId) {
      this.rafId = requestAnimationFrame(this._tick);
    }
  };

  SingularityPortal.prototype.onStateEvent = function (e) {
    var d = (e && e.detail) || {};
    var nextKey = STATES[d.state] ? d.state : 'idle';
    this.stateKey = nextKey;
    this.targetMode = STATES[nextKey].mode;
    if (typeof d.progress === 'number' && !isNaN(d.progress)) {
      this.progress = Math.max(0, Math.min(1, d.progress));
    }
    if (typeof d.payload === 'string' && this.payloadEl) {
      this.payloadEl.textContent = d.payload;
    }
    this.applyHUD();
    if (this.reducedMotion) {
      this.currentMode = this.targetMode;
      this.renderFrame(0.0);
    }
  };

  SingularityPortal.prototype.applyHUD = function () {
    var cfg = STATES[this.stateKey] || STATES.idle;
    if (this.stageEl) this.stageEl.setAttribute('data-state', this.stateKey);
    if (this.stateLabelEl) this.stateLabelEl.textContent = cfg.label;
    if (this.progressEl) {
      this.progressEl.textContent = this.stateKey === 'transferring'
        ? Math.round(this.progress * 100) + '%'
        : (this.stateKey === 'complete' ? '100%' : '—');
    }
  };

  SingularityPortal.prototype.tick = function (now) {
    this.rafId = null;
    if (this.disposed || this.paused) return;
    var elapsed = (now - this.startTime) * 0.001;
    this.currentMode += (this.targetMode - this.currentMode) * 0.07;
    this.pointer.x += (this.pointer.tx - this.pointer.x) * 0.06;
    this.pointer.y += (this.pointer.ty - this.pointer.y) * 0.06;
    this.renderFrame(elapsed);
    this.rafId = requestAnimationFrame(this._tick);
  };

  SingularityPortal.prototype.renderFrame = function (elapsed) {
    var cfg = STATES[this.stateKey] || STATES.idle;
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
      gl.uniform3fv(this.uniforms.uColorA, cfg.color);
      gl.uniform3fv(this.uniforms.uColorB, cfg.accent);
      gl.drawArrays(gl.POINTS, 0, this.particleCount);
    } else if (this.ctx2d && this.geom2d) {
      var ctx = this.ctx2d;
      var w = this.canvas.width;
      var h = this.canvas.height;
      ctx.clearRect(0, 0, w, h);
      var cx = w * 0.5;
      var cy = h * 0.5;
      var scale = Math.min(w, h) * 0.44;
      var pos = this.stateKey === 'complete' ? this.geom2d.completePos
        : (this.stateKey === 'ready' ? this.geom2d.readyPos : this.geom2d.idlePos);
      var cosA = Math.cos(elapsed * 0.35);
      var sinA = Math.sin(elapsed * 0.35);
      ctx.fillStyle = this.stateKey === 'error' ? 'rgba(244, 63, 94, 0.72)' : 'rgba(0, 255, 136, 0.72)';
      for (var i = 0; i < this.particleCount; i++) {
        var x = pos[i * 3];
        var y = pos[i * 3 + 1];
        var z = pos[i * 3 + 2];
        var rx = x * cosA - z * sinA;
        var rz = x * sinA + z * cosA;
        var persp = 1.6 / (rz + 2.3);
        ctx.fillRect(cx + rx * scale * persp, cy + y * scale * persp, 2.2, 2.2);
      }
    }
  };

  SingularityPortal.prototype.dispose = function () {
    this.disposed = true;
    if (this.rafId) cancelAnimationFrame(this.rafId);
    window.removeEventListener('resize', this._onResize);
    window.removeEventListener('pointermove', this._onPointerMove);
    document.removeEventListener('visibilitychange', this._onVisibility);
    window.removeEventListener('alienx:state', this._onStateEvent);
    if (this.gl) {
      for (var i = 0; i < this.buffers.length; i++) this.gl.deleteBuffer(this.buffers[i]);
      if (this.program) this.gl.deleteProgram(this.program);
    }
  };

  function bootPortal() {
    var canvas = document.getElementById('singularityCanvas');
    var stage = document.getElementById('singularityStage');
    if (!canvas || !stage) return;
    window.AlienXPortal = new SingularityPortal(canvas, stage);
  }

  // Defer GPU init slightly so core file-sharing controls are interactive first.
  document.addEventListener('DOMContentLoaded', function () {
    if ('requestIdleCallback' in window) {
      window.requestIdleCallback(bootPortal, { timeout: 250 });
    } else {
      setTimeout(bootPortal, 30);
    }
  });
})();
