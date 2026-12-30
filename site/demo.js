/* Osprey Interactive Console Sandbox — pure browser 60fps canvas simulation. */
(function () {
  'use strict';

  const canvas = document.getElementById('ptzCanvas');
  if (!canvas) return;
  const ctx = canvas.getContext('2d');

  // Camera state (normalized pan/tilt -1..1, optical zoom 1..5)
  const state = {
    pan: 0,
    tilt: 0,
    zoom: 1.15,
    targetPan: 0,
    targetTilt: 0,
    targetZoom: 1.15,
    night: false,
    glare: false,
    frigateAuto: false,
    sentry: false,
    assistUntil: 0,
    manualHoldUntil: 0,
    activePreset: 'Home',
    drawMode: false,
    previewMask: true,
    draggingZone: null,
    zones: [
      { id: 1, x: 0.25, y: 0.29, w: 0.08, h: 0.14, label: 'Neighbour Window' }
    ],
    nextZoneId: 2,
    personX: 0.25,
    personDir: 1,
    carX: 0.88,
    ripple: null,
    frameCount: 0,
    lastFpsCheck: performance.now(),
    measuredFps: 60,
    keysDown: new Set(),
  };

  const PRESETS = {
    'Home': { pan: 0.0, tilt: 0.0, zoom: 1.15 },
    'Driveway': { pan: -0.18, tilt: -0.16, zoom: 1.9 },
    'Front Door': { pan: 0.34, tilt: 0.02, zoom: 2.35 },
    'Gate': { pan: 0.68, tilt: -0.05, zoom: 2.15 },
    'Night View': { pan: 0.22, tilt: 0.14, zoom: 1.45 },
  };

  // DOM refs
  const leasePill = document.getElementById('leasePill');
  const leaseText = document.getElementById('leaseText');
  const zoomSlider = document.getElementById('zoomSlider');
  const btnFrigate = document.getElementById('btnFrigate');
  const btnSentry = document.getElementById('btnSentry');
  const btnAssist = document.getElementById('btnAssist');
  const btnNight = document.getElementById('btnNight');
  const btnGlare = document.getElementById('btnGlare');
  const btnDrawZone = document.getElementById('btnDrawZone');
  const btnPreviewMask = document.getElementById('btnPreviewMask');
  const btnClearZones = document.getElementById('btnClearZones');
  const zoneList = document.getElementById('zoneList');
  const eventLog = document.getElementById('eventLog');
  const tFps = document.getElementById('tFps');
  const tBitrate = document.getElementById('tBitrate');
  const tPan = document.getElementById('tPan');
  const tTilt = document.getElementById('tTilt');
  const tZoom = document.getElementById('tZoom');
  const tRtt = document.getElementById('tRtt');

  const logEntries = [];
  function logEvent(msg) {
    const now = new Date();
    const ts = now.toTimeString().slice(0, 8);
    logEntries.unshift({ ts, msg });
    if (logEntries.length > 24) logEntries.pop();
    eventLog.innerHTML = logEntries
      .map(e => `<div class="event-row"><span class="ts">${e.ts}</span><span>${e.msg}</span></div>`)
      .join('');
  }

  function triggerManualHold(reason) {
    const wasManual = performance.now() < state.manualHoldUntil;
    state.manualHoldUntil = performance.now() + 30000;
    state.assistUntil = 0;
    if (!wasManual) {
      logEvent(`console: ${reason} → manual hold 30s`);
    }
  }

  function clamp(v, lo, hi) {
    return Math.max(lo, Math.min(hi, v));
  }

  function renderZoneList() {
    if (!state.zones.length) {
      zoneList.innerHTML = '<div style="font-size:12px;color:var(--fg-dim);">No privacy zones drawn.</div>';
      return;
    }
    zoneList.innerHTML = state.zones
      .map(z => `<div class="zone-item">
        <span>${z.label} (${Math.round(z.w * 100)}×${Math.round(z.h * 100)}%)</span>
        <button type="button" data-del-zone="${z.id}" aria-label="Delete ${z.label}">×</button>
      </div>`)
      .join('');
  }

  zoneList.addEventListener('click', e => {
    const btn = e.target.closest('[data-del-zone]');
    if (!btn) return;
    const id = Number(btn.getAttribute('data-del-zone'));
    state.zones = state.zones.filter(z => z.id !== id);
    renderZoneList();
    logEvent(`privacy: removed zone #${id}`);
  });

  // Preset buttons
  document.querySelectorAll('[data-preset]').forEach(btn => {
    btn.addEventListener('click', () => {
      const name = btn.getAttribute('data-preset');
      const p = PRESETS[name];
      if (!p) return;
      state.activePreset = name;
      state.targetPan = p.pan;
      state.targetTilt = p.tilt;
      state.targetZoom = p.zoom;
      zoomSlider.value = String(p.zoom);
      document.querySelectorAll('#presetButtons .mini-btn').forEach(b => {
        b.classList.toggle('active', b.getAttribute('data-preset') === name);
      });
      triggerManualHold(`preset "${name}"`);
    });
  });

  // Directional nudges
  document.querySelectorAll('[data-nudge]').forEach(btn => {
    btn.addEventListener('click', () => {
      const [dx, dy] = btn.getAttribute('data-nudge').split(',').map(Number);
      state.targetPan = clamp(state.targetPan + dx, -0.95, 0.95);
      state.targetTilt = clamp(state.targetTilt + dy, -0.75, 0.75);
      state.activePreset = 'Custom';
      triggerManualHold('step move');
    });
  });

  zoomSlider.addEventListener('input', () => {
    state.targetZoom = Number(zoomSlider.value);
    triggerManualHold(`zoom ${state.targetZoom.toFixed(2)}×`);
  });

  // Mode toggles
  btnFrigate.addEventListener('click', () => {
    state.frigateAuto = !state.frigateAuto;
    btnFrigate.classList.toggle('active', state.frigateAuto);
    logEvent(state.frigateAuto ? 'onvif: frigate autotracking armed' : 'onvif: frigate autotracking paused');
  });

  btnSentry.addEventListener('click', () => {
    state.sentry = !state.sentry;
    btnSentry.classList.toggle('active', state.sentry);
    logEvent(state.sentry ? 'sentry: patrol started (4 stops)' : 'sentry: patrol stopped');
  });

  btnAssist.addEventListener('click', () => {
    if (performance.now() < state.manualHoldUntil) {
      logEvent('assist: skipped (manual hold active)');
      return;
    }
    state.assistUntil = performance.now() + 6000;
    logEvent(state.night && state.glare
      ? 'assist: night glare detected → probing offset (-3%)'
      : 'assist: quality check running (local rules)');
  });

  btnNight.addEventListener('click', () => {
    state.night = !state.night;
    btnNight.classList.toggle('active', state.night);
    btnGlare.disabled = !state.night;
    if (!state.night) {
      state.glare = false;
      btnGlare.classList.remove('active');
    }
    logEvent(state.night ? 'camera: IR night mode engaged' : 'camera: daylight mode');
  });

  btnGlare.addEventListener('click', () => {
    state.glare = !state.glare;
    btnGlare.classList.toggle('active', state.glare);
    logEvent(state.glare ? 'scene: simulated wall-bounce IR glare' : 'scene: glare cleared');
  });

  btnDrawZone.addEventListener('click', () => {
    state.drawMode = !state.drawMode;
    btnDrawZone.classList.toggle('active', state.drawMode);
    canvas.style.cursor = state.drawMode ? 'cell' : 'crosshair';
    logEvent(state.drawMode ? 'privacy: drag on canvas to draw mask' : 'privacy: draw mode off');
  });

  btnPreviewMask.addEventListener('click', () => {
    state.previewMask = !state.previewMask;
    btnPreviewMask.classList.toggle('active', state.previewMask);
    btnPreviewMask.textContent = `Mask Preview: ${state.previewMask ? 'On' : 'Off'}`;
  });

  btnClearZones.addEventListener('click', () => {
    state.zones = [];
    renderZoneList();
    logEvent('privacy: cleared all local zones');
  });

  // Canvas pointer handling (Click-to-center OR Draw Privacy Zone)
  function canvasNorm(evt) {
    const r = canvas.getBoundingClientRect();
    return {
      x: clamp((evt.clientX - r.left) / r.width, 0, 1),
      y: clamp((evt.clientY - r.top) / r.height, 0, 1),
    };
  }

  function screenToWorld(nx, ny) {
    const viewW = 1.0 / state.zoom;
    const viewH = viewW;
    const cx = 0.5 + state.pan * 0.38;
    const cy = 0.5 - state.tilt * 0.28;
    return {
      wx: cx + (nx - 0.5) * viewW,
      wy: cy + (ny - 0.5) * viewH,
    };
  }

  canvas.addEventListener('pointerdown', evt => {
    const p = canvasNorm(evt);
    if (state.drawMode) {
      const w = screenToWorld(p.x, p.y);
      state.draggingZone = { x0: w.wx, y0: w.wy, x1: w.wx, y1: w.wy };
      canvas.setPointerCapture(evt.pointerId);
      return;
    }
    // Click-to-center
    const offsetPan = (p.x - 0.5) * (0.95 / state.zoom);
    const offsetTilt = -(p.y - 0.5) * (0.75 / state.zoom);
    state.targetPan = clamp(state.pan + offsetPan, -0.95, 0.95);
    state.targetTilt = clamp(state.tilt + offsetTilt, -0.75, 0.75);
    state.activePreset = 'Custom';
    state.ripple = { x: p.x, y: p.y, t: performance.now() };
    triggerManualHold('click-to-center');
  });

  canvas.addEventListener('pointermove', evt => {
    if (!state.draggingZone) return;
    const p = canvasNorm(evt);
    const w = screenToWorld(p.x, p.y);
    state.draggingZone.x1 = w.wx;
    state.draggingZone.y1 = w.wy;
  });

  canvas.addEventListener('pointerup', () => {
    if (!state.draggingZone) return;
    const z = state.draggingZone;
    state.draggingZone = null;
    const x = Math.min(z.x0, z.x1);
    const y = Math.min(z.y0, z.y1);
    const w = Math.abs(z.x1 - z.x0);
    const h = Math.abs(z.y1 - z.y0);
    if (w > 0.02 && h > 0.02) {
      const id = state.nextZoneId++;
      state.zones.push({ id, x, y, w, h, label: `Zone #${id}` });
      renderZoneList();
      logEvent(`privacy: added local Zone #${id}`);
    }
  });

  canvas.addEventListener('wheel', evt => {
    evt.preventDefault();
    const delta = evt.deltaY > 0 ? -0.18 : 0.18;
    state.targetZoom = clamp(state.targetZoom + delta, 1, 5);
    zoomSlider.value = String(state.targetZoom.toFixed(2));
    triggerManualHold('scroll zoom');
  }, { passive: false });

  // Joystick drag
  const joystick = document.getElementById('joystick');
  const joyKnob = document.getElementById('joyKnob');
  let joyVec = { x: 0, y: 0, active: false };

  function updateJoy(evt) {
    const r = joystick.getBoundingClientRect();
    const cx = r.left + r.width / 2;
    const cy = r.top + r.height / 2;
    const maxR = r.width * 0.34;
    let dx = evt.clientX - cx;
    let dy = evt.clientY - cy;
    const dist = Math.hypot(dx, dy);
    if (dist > maxR) {
      dx = dx * maxR / dist;
      dy = dy * maxR / dist;
    }
    joyKnob.style.transform = `translate(calc(-50% + ${dx}px), calc(-50% + ${dy}px))`;
    joyVec.x = dx / maxR;
    joyVec.y = dy / maxR;
  }

  joystick.addEventListener('pointerdown', evt => {
    joyVec.active = true;
    joystick.setPointerCapture(evt.pointerId);
    updateJoy(evt);
    triggerManualHold('joystick');
  });
  joystick.addEventListener('pointermove', evt => {
    if (joyVec.active) updateJoy(evt);
  });
  function releaseJoy() {
    joyVec.active = false;
    joyVec.x = 0;
    joyVec.y = 0;
    joyKnob.style.transform = 'translate(-50%, -50%)';
  }
  joystick.addEventListener('pointerup', releaseJoy);
  joystick.addEventListener('pointercancel', releaseJoy);

  // Keyboard shortcuts
  window.addEventListener('keydown', evt => {
    const tag = (evt.target && evt.target.tagName) || '';
    if (tag === 'INPUT' || tag === 'TEXTAREA') return;
    const k = evt.key.toLowerCase();
    if (['arrowup', 'arrowdown', 'arrowleft', 'arrowright', 'w', 'a', 's', 'd'].includes(k)) {
      state.keysDown.add(k);
    } else if (k === '+' || k === '=') {
      state.targetZoom = clamp(state.targetZoom + 0.25, 1, 5);
      zoomSlider.value = String(state.targetZoom);
      triggerManualHold('keyboard zoom');
    } else if (k === '-') {
      state.targetZoom = clamp(state.targetZoom - 0.25, 1, 5);
      zoomSlider.value = String(state.targetZoom);
      triggerManualHold('keyboard zoom');
    } else if (k === 'h') {
      document.querySelector('[data-preset="Home"]').click();
    } else if (k === ' ') {
      evt.preventDefault();
      state.targetPan = state.pan;
      state.targetTilt = state.tilt;
      logEvent('ptz: stop');
    }
  });
  window.addEventListener('keyup', evt => state.keysDown.delete(evt.key.toLowerCase()));

  // Scene rendering (world coordinates 0..1)
  function drawScene(now) {
    const W = canvas.width;
    const H = canvas.height;
    const night = state.night;

    // Background sky
    const skyGrad = ctx.createLinearGradient(0, 0, 0, H);
    if (night) {
      skyGrad.addColorStop(0, '#090d11');
      skyGrad.addColorStop(0.55, '#13181e');
      skyGrad.addColorStop(1, '#101419');
    } else {
      skyGrad.addColorStop(0, '#10203a');
      skyGrad.addColorStop(0.52, '#213a5e');
      skyGrad.addColorStop(1, '#172334');
    }
    ctx.fillStyle = skyGrad;
    ctx.fillRect(0, 0, W, H);

    // Apply PTZ camera transform
    const viewW = 1.0 / state.zoom;
    const cx = 0.5 + state.pan * 0.38;
    const cy = 0.5 - state.tilt * 0.28;
    const sx = w => ((w - cx) / viewW + 0.5) * W;
    const sy = h => ((h - cy) / viewW + 0.5) * H;
    const sw = w => (w / viewW) * W;
    const sh = h => (h / viewW) * H;

    // Ground & street
    ctx.fillStyle = night ? '#1c2026' : '#1b2b34';
    ctx.fillRect(sx(-0.2), sy(0.46), sw(1.4), sh(0.8));
    ctx.fillStyle = night ? '#12151a' : '#1a2230';
    ctx.fillRect(sx(-0.2), sy(0.72), sw(1.4), sh(0.5));
    // Lane dashes
    ctx.fillStyle = night ? '#2c333c' : '#405168';
    for (let x = -0.1; x < 1.2; x += 0.12) {
      ctx.fillRect(sx(x), sy(0.84), sw(0.055), sh(0.01));
    }

    // Driveway
    ctx.fillStyle = night ? '#252b33' : '#2b394e';
    ctx.beginPath();
    ctx.moveTo(sx(0.36), sy(0.58));
    ctx.lineTo(sx(0.62), sy(0.58));
    ctx.lineTo(sx(0.70), sy(1.05));
    ctx.lineTo(sx(0.24), sy(1.05));
    ctx.closePath();
    ctx.fill();

    // House facade
    ctx.fillStyle = night ? '#22272f' : '#24344d';
    ctx.fillRect(sx(0.20), sy(0.20), sw(0.56), sh(0.38));
    ctx.strokeStyle = night ? '#363f4a' : '#476184';
    ctx.lineWidth = 2;
    ctx.strokeRect(sx(0.20), sy(0.20), sw(0.56), sh(0.38));

    // Roof
    ctx.fillStyle = night ? '#151920' : '#182233';
    ctx.beginPath();
    ctx.moveTo(sx(0.17), sy(0.21));
    ctx.lineTo(sx(0.48), sy(0.08));
    ctx.lineTo(sx(0.79), sy(0.21));
    ctx.closePath();
    ctx.fill();

    // Neighbour window (default Privacy Zone target)
    ctx.fillStyle = night ? '#3a4048' : '#eab964';
    ctx.fillRect(sx(0.255), sy(0.30), sw(0.068), sh(0.12));

    // Garage door
    ctx.fillStyle = night ? '#191d24' : '#1b2638';
    ctx.fillRect(sx(0.39), sy(0.34), sw(0.21), sh(0.24));
    ctx.strokeStyle = night ? '#39424e' : '#4c6282';
    ctx.strokeRect(sx(0.39), sy(0.34), sw(0.21), sh(0.24));

    // Front porch & door
    ctx.fillStyle = night ? '#2e3744' : '#324d6e';
    ctx.fillRect(sx(0.64), sy(0.37), sw(0.07), sh(0.21));
    ctx.fillStyle = night ? '#94a3b8' : '#f7ca74';
    ctx.fillRect(sx(0.652), sy(0.39), sw(0.046), sh(0.07));

    // Fence line & Gate right
    ctx.fillStyle = night ? '#1e242c' : '#253247';
    for (let x = 0.78; x < 0.96; x += 0.022) {
      ctx.fillRect(sx(x), sy(0.42), sw(0.015), sh(0.18));
    }

    // Trees
    ctx.fillStyle = night ? '#1b2122' : '#163a37';
    [[0.09, 0.41, 0.08], [0.14, 0.36, 0.06], [0.93, 0.39, 0.09]].forEach(([tx, ty, tr]) => {
      ctx.beginPath();
      ctx.arc(sx(tx), sy(ty), sw(tr), 0, Math.PI * 2);
      ctx.fill();
    });

    // Moving vehicle on street
    const carScreenX = sx(state.carX);
    const carScreenY = sy(0.75);
    ctx.fillStyle = night ? '#697480' : '#4b6587';
    ctx.fillRect(carScreenX, carScreenY, sw(0.095), sh(0.055));
    ctx.fillStyle = night ? '#d9e0e6' : '#fef08a';
    ctx.fillRect(carScreenX - sw(0.008), carScreenY + sh(0.015), sw(0.012), sh(0.018));

    // Moving person walking across driveway/porch
    const px = sx(state.personX);
    const py = sy(0.61);
    const stride = Math.sin(now * 0.008) * sw(0.008);
    ctx.strokeStyle = night ? '#cbd5e1' : '#e2e8f0';
    ctx.lineWidth = Math.max(2, sw(0.004));
    ctx.beginPath();
    ctx.moveTo(px, py - sh(0.04));
    ctx.lineTo(px - stride, py);
    ctx.moveTo(px, py - sh(0.04));
    ctx.lineTo(px + stride, py);
    ctx.stroke();
    ctx.fillStyle = night ? '#e2e8f0' : '#38bdf8';
    ctx.fillRect(px - sw(0.009), py - sh(0.082), sw(0.018), sh(0.044));
    ctx.fillStyle = '#f1f5f9';
    ctx.beginPath();
    ctx.arc(px, py - sh(0.094), sw(0.008), 0, Math.PI * 2);
    ctx.fill();

    // Detection box when Frigate autotracking is active
    const manualActive = now < state.manualHoldUntil;
    if (state.frigateAuto && !manualActive) {
      ctx.strokeStyle = '#f59e0b';
      ctx.lineWidth = 2;
      const bw = sw(0.036);
      const bh = sh(0.115);
      ctx.strokeRect(px - bw / 2, py - bh + sh(0.01), bw, bh);
      ctx.fillStyle = '#f59e0b';
      ctx.fillRect(px - bw / 2, py - bh - 12, 92, 18);
      ctx.fillStyle = '#090d16';
      ctx.font = 'bold 11px "JetBrains Mono", monospace';
      ctx.fillText('person 0.93', px - bw / 2 + 5, py - bh + 1);
    }

    // Night IR glare simulation
    if (night && state.glare) {
      const gx = sx(0.76);
      const gy = sy(0.44);
      const gr = ctx.createRadialGradient(gx, gy, sw(0.01), gx, gy, sw(0.24));
      gr.addColorStop(0, 'rgba(255,255,255,0.92)');
      gr.addColorStop(0.45, 'rgba(235,240,245,0.48)');
      gr.addColorStop(1, 'rgba(235,240,245,0)');
      ctx.fillStyle = gr;
      ctx.fillRect(0, 0, W, H);
    }

    // Privacy zones rendered in world space
    if (state.previewMask) {
      state.zones.forEach(z => {
        ctx.fillStyle = '#020408';
        ctx.fillRect(sx(z.x), sy(z.y), sw(z.w), sh(z.h));
        ctx.strokeStyle = '#fb7185';
        ctx.lineWidth = 1.5;
        ctx.strokeRect(sx(z.x), sy(z.y), sw(z.w), sh(z.h));
        ctx.fillStyle = '#fb7185';
        ctx.font = 'bold 10px "JetBrains Mono", monospace';
        ctx.fillText('MASKED', sx(z.x) + 6, sy(z.y) + 14);
      });
    }
    if (state.draggingZone) {
      const d = state.draggingZone;
      const x = Math.min(d.x0, d.x1), y = Math.min(d.y0, d.y1);
      const w = Math.abs(d.x1 - d.x0), h = Math.abs(d.y1 - d.y0);
      ctx.fillStyle = 'rgba(251,113,133,0.22)';
      ctx.fillRect(sx(x), sy(y), sw(w), sh(h));
      ctx.strokeStyle = '#fb7185';
      ctx.lineWidth = 2;
      ctx.strokeRect(sx(x), sy(y), sw(w), sh(h));
    }

    // Monochrome IR tint
    if (night) {
      ctx.fillStyle = 'rgba(180,210,200,0.06)';
      ctx.fillRect(0, 0, W, H);
    }

    // Optical reticle center
    ctx.strokeStyle = manualActive ? '#fb7185' : (state.frigateAuto ? '#f59e0b' : '#38bdf8');
    ctx.lineWidth = 1.5;
    ctx.beginPath();
    ctx.moveTo(W / 2 - 22, H / 2); ctx.lineTo(W / 2 - 7, H / 2);
    ctx.moveTo(W / 2 + 7, H / 2); ctx.lineTo(W / 2 + 22, H / 2);
    ctx.moveTo(W / 2, H / 2 - 22); ctx.lineTo(W / 2, H / 2 - 7);
    ctx.moveTo(W / 2, H / 2 + 7); ctx.lineTo(W / 2, H / 2 + 22);
    ctx.stroke();

    // Click-to-center ripple
    if (state.ripple) {
      const age = (now - state.ripple.t) / 550;
      if (age < 1) {
        ctx.strokeStyle = `rgba(56,189,248,${1 - age})`;
        ctx.lineWidth = 2;
        ctx.beginPath();
        ctx.arc(state.ripple.x * W, state.ripple.y * H, 10 + age * 46, 0, Math.PI * 2);
        ctx.stroke();
      } else {
        state.ripple = null;
      }
    }

    // Corner OSD badge
    ctx.fillStyle = 'rgba(9,13,22,0.78)';
    ctx.fillRect(16, 16, 250, 32);
    ctx.fillStyle = night ? '#94a3b8' : '#34d399';
    ctx.beginPath();
    ctx.arc(32, 32, 4.5, 0, Math.PI * 2);
    ctx.fill();
    ctx.fillStyle = '#eef2f7';
    ctx.font = '600 12px "JetBrains Mono", monospace';
    ctx.fillText(`driveway-ptz · ${night ? 'IR NIGHT' : 'DAY'} · ${state.zoom.toFixed(2)}x`, 44, 36);
  }

  let sentryTimer = 0;
  const sentryOrder = ['Home', 'Driveway', 'Front Door', 'Gate'];
  let sentryIdx = 0;
  let lastFrame = performance.now();

  function tick(now) {
    const dt = Math.min(0.05, (now - lastFrame) / 1000);
    lastFrame = now;

    // Move targets
    state.personX += state.personDir * dt * 0.065;
    if (state.personX > 0.80 || state.personX < 0.22) state.personDir *= -1;
    state.carX -= dt * 0.095;
    if (state.carX < -0.15) state.carX = 1.15;

    // Joystick / keyboard velocity
    let vx = joyVec.x;
    let vy = -joyVec.y;
    if (state.keysDown.has('arrowleft') || state.keysDown.has('a')) vx -= 0.7;
    if (state.keysDown.has('arrowright') || state.keysDown.has('d')) vx += 0.7;
    if (state.keysDown.has('arrowup') || state.keysDown.has('w')) vy += 0.7;
    if (state.keysDown.has('arrowdown') || state.keysDown.has('s')) vy -= 0.7;
    if (vx !== 0 || vy !== 0) {
      state.targetPan = clamp(state.targetPan + vx * dt * 0.7, -0.95, 0.95);
      state.targetTilt = clamp(state.targetTilt + vy * dt * 0.55, -0.75, 0.75);
      if (!joyVec.active) triggerManualHold('keyboard pan');
    }

    const manualActive = now < state.manualHoldUntil;
    const assistActive = now < state.assistUntil;

    // Arbitration precedence: Manual Hold > Frigate Autotrack > Assist > Sentry > Free
    let leaseState = 'free';
    let leaseLabel = 'Camera free';
    if (manualActive) {
      const rem = Math.ceil((state.manualHoldUntil - now) / 1000);
      leaseState = 'manual';
      leaseLabel = `Hand control, ${rem} s`;
    } else if (state.frigateAuto) {
      leaseState = 'frigate';
      leaseLabel = 'Frigate is tracking';
      state.targetPan = clamp((state.personX - 0.5) / 0.38, -0.95, 0.95);
      state.targetTilt = clamp((0.5 - 0.55) / 0.28, -0.75, 0.75);
      state.targetZoom = Math.max(state.targetZoom, 1.9);
      zoomSlider.value = String(state.targetZoom.toFixed(2));
    } else if (assistActive) {
      leaseState = 'assist';
      leaseLabel = 'In use · Assist';
    } else if (state.sentry) {
      leaseState = 'sentry';
      sentryTimer += dt;
      if (sentryTimer > 4.2) {
        sentryTimer = 0;
        sentryIdx = (sentryIdx + 1) % sentryOrder.length;
        const pName = sentryOrder[sentryIdx];
        const p = PRESETS[pName];
        state.activePreset = pName;
        state.targetPan = p.pan;
        state.targetTilt = p.tilt;
        state.targetZoom = p.zoom;
        logEvent(`sentry: moving to ${pName}`);
      }
      leaseLabel = `In use · Sentry (${state.activePreset})`;
    }

    if (leasePill.getAttribute('data-state') !== leaseState) {
      leasePill.setAttribute('data-state', leaseState);
    }
    leaseText.textContent = leaseLabel;

    // Smooth motor interpolation
    const k = 1 - Math.exp(-dt * 6.5);
    state.pan += (state.targetPan - state.pan) * k;
    state.tilt += (state.targetTilt - state.tilt) * k;
    state.zoom += (state.targetZoom - state.zoom) * k;

    drawScene(now);

    // FPS & telemetry readout
    state.frameCount++;
    if (now - state.lastFpsCheck >= 500) {
      state.measuredFps = Math.round(state.frameCount * 1000 / (now - state.lastFpsCheck));
      state.frameCount = 0;
      state.lastFpsCheck = now;
      tFps.textContent = `${state.measuredFps} fps · H.264`;
      const br = Math.round(3900 + state.zoom * 140 + Math.sin(now * 0.002) * 180);
      tBitrate.textContent = `${br.toLocaleString()} kbps`;
      tRtt.textContent = `${Math.round(13 + Math.sin(now * 0.003) * 3)} ms`;
    }
    tPan.textContent = `${state.pan >= 0 ? '+' : ''}${(state.pan * 175).toFixed(1)}°`;
    tTilt.textContent = `${state.tilt >= 0 ? '+' : ''}${(state.tilt * 50).toFixed(1)}°`;
    tZoom.textContent = `${state.zoom.toFixed(2)}×`;

    requestAnimationFrame(tick);
  }

  renderZoneList();
  logEvent('ws: secure_transfer connected (G5 PTZ)');
  logEvent('rtsp: serving video1 (H.264) on :8554');
  requestAnimationFrame(tick);
})();
