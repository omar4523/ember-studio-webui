/* Ember Studio WebUI V2 - SPA Logic & Telemetry Wiring */
(() => {
  'use strict';

  // ==================== STATE ====================
  const state = {
    route: 'whisper',
    whisper: {
      audioPath: '',
      imagesDir: '',
      imagesDirs: [],
      scriptPath: '',
      scriptPaths: [],
      outputDir: '',
      timelinePath: '',
      audioDuration: 0,
      matchAccuracy: 0,
      waveform: [],
      scenes: [],
      running: false,
      modified: false,
    },
    render: {
      status: 'IDLE',
      maxWorkers: 5,
      autoHeal: true,
      autoFallback: true,
      speedHistory: [],
      lastTelemetry: null,
    },
    queue: {
      autoStartNext: true,
      items: [],
      draggedId: null,
    },
    checker: {
      filter: 'all',
      checkDuplicates: true,
      promptPaths: [],
      imageDirs: [],
      result: null,
    },
    analyze: {
      filter: 'all',
      syncAudio: true,
      result: null,
    },
    arrange: {
      promptPaths: [],
      imageDirs: [],
      copyMode: true,
      result: null,
    },
  };

  let speedChart = null;
  let sparklineChart = null;
  let pacingChart = null;
  let telemetryWs = null;
  let wsReconnectTimer = null;
  let queuePollTimer = null;

  // ==================== HELPERS ====================
  const $ = (id) => document.getElementById(id);

  function showToast(message, type = 'info') {
    const container = $('toast-container');
    if (!container) return;
    const colors = {
      info: 'border-slate-700 bg-[#0F131C] text-slate-100',
      success: 'border-emerald-500/50 bg-[#0F131C] text-emerald-300',
      amber: 'border-amber-500/50 bg-[#0F131C] text-amber-300',
      error: 'border-rose-500/50 bg-[#0F131C] text-rose-300',
    };
    const toast = document.createElement('div');
    toast.className = `pointer-events-auto px-4 py-2.5 rounded-xl border shadow-xl text-xs font-medium flex items-center gap-2 transition-all duration-200 ${colors[type] || colors.info}`;
    toast.textContent = message;
    container.appendChild(toast);
    setTimeout(() => {
      toast.style.opacity = '0';
      toast.style.transform = 'translateY(6px)';
      setTimeout(() => toast.remove(), 220);
    }, 3400);
  }

  async function apiJson(url, options = {}) {
    const res = await fetch(url, {
      headers: { 'Content-Type': 'application/json', ...(options.headers || {}) },
      ...options,
    });
    const data = await res.json().catch(() => ({}));
    if (!res.ok || data.ok === false) {
      throw new Error(data.detail || data.error || `Request failed (${res.status})`);
    }
    return data;
  }

  function formatTimestamp(sec) {
    const s = Math.max(0, Number(sec) || 0);
    const mins = Math.floor(s / 60);
    const rem = s % 60;
    return `${String(mins).padStart(2, '0')}:${rem.toFixed(1).padStart(4, '0')}`;
  }

  function formatDuration(sec) {
    const s = Math.max(0, Math.round(Number(sec) || 0));
    const h = Math.floor(s / 3600);
    const m = Math.floor((s % 3600) / 60);
    const r = s % 60;
    if (h > 0) return `${h}h ${String(m).padStart(2, '0')}m`;
    if (m > 0) return `${m}m ${String(r).padStart(2, '0')}s`;
    return `${r}s`;
  }

  function parseTimestampInput(val) {
    const raw = String(val || '').trim();
    if (!raw) return null;
    if (raw.includes(':')) {
      const parts = raw.split(':');
      if (parts.length === 2) {
        const m = parseFloat(parts[0]);
        const s = parseFloat(parts[1]);
        if (!isNaN(m) && !isNaN(s)) return Math.max(0, m * 60 + s);
      }
    }
    const num = parseFloat(raw);
    return isNaN(num) ? null : Math.max(0, num);
  }

  function escapeHtml(str) {
    return String(str || '')
      .replace(/&/g, '&amp;')
      .replace(/</g, '&lt;')
      .replace(/>/g, '&gt;')
      .replace(/"/g, '&quot;');
  }

  function setToggleState(el, isOn) {
    if (!el) return;
    el.classList.toggle('on', Boolean(isOn));
    el.setAttribute('aria-pressed', String(Boolean(isOn)));
  }

  // ==================== ROUTING ====================
  function resolveRouteFromLocation() {
    const hash = window.location.hash.replace(/^#\/?/, '').toLowerCase();
    if (['whisper', 'render', 'queue', 'checker', 'analyze', 'profiles', 'arrange'].includes(hash)) return hash;
    const path = window.location.pathname.replace(/^\/+|\/+$/g, '').toLowerCase();
    if (['whisper', 'render', 'queue', 'checker', 'analyze', 'profiles', 'arrange'].includes(path)) return path;
    return 'whisper';
  }

  function navigateTo(route) {
    if (!['whisper', 'render', 'queue', 'checker', 'analyze', 'profiles', 'arrange'].includes(route)) route = 'whisper';
    state.route = route;
    if (window.location.hash !== `#/${route}`) {
      window.location.hash = `#/${route}`;
    }

    document.querySelectorAll('.page-view').forEach((el) => el.classList.add('hidden'));
    const activePage = $(`page-${route}`);
    if (activePage) activePage.classList.remove('hidden');

    document.querySelectorAll('.nav-item').forEach((el) => {
      el.classList.toggle('active', el.dataset.route === route);
    });

    if (route === 'whisper') {
      drawWaveform();
    } else if (route === 'render') {
      initRenderCharts();
      fetchRenderStatus();
    } else if (route === 'queue') {
      fetchQueueList();
    } else if (route === 'profiles') {
      fetchSavedProfiles();
    }
  }

  function initRouter() {
    window.addEventListener('hashchange', () => navigateTo(resolveRouteFromLocation()));
    document.querySelectorAll('.nav-item').forEach((link) => {
      link.addEventListener('click', (e) => {
        e.preventDefault();
        navigateTo(link.dataset.route);
      });
    });
    navigateTo(resolveRouteFromLocation());
  }

  // ==================== PAGE 1: WHISPER SYNC ====================
  function updateWhisperCardStates() {
    const hasAudio = Boolean(state.whisper.audioPath.trim());
    const hasImages = state.whisper.imagesDirs.length > 0 || Boolean(state.whisper.imagesDir.trim());
    const hasScript = state.whisper.scriptPaths.length > 0 || Boolean(state.whisper.scriptPath.trim());

    $('dropzone-audio').classList.toggle('loaded', hasAudio);
    $('badge-audio-ok').classList.toggle('hidden', !hasAudio);

    $('dropzone-images').classList.toggle('loaded', hasImages);
    $('badge-images-ok').classList.toggle('hidden', !hasImages);

    $('dropzone-script').classList.toggle('loaded', hasScript);
    $('badge-script-ok').classList.toggle('hidden', !hasScript);

    $('btn-lock-send').disabled = state.whisper.scenes.length === 0;
  }

  function renderWhisperChips(containerId, list, colorCls, onRemove) {
    const box = $(containerId);
    if (!box) return;
    box.innerHTML = '';
    list.forEach((p, idx) => {
      const label = p.split(/[\\/]/).filter(Boolean).pop() || p;
      const chip = document.createElement('span');
      chip.className = `inline-flex items-center gap-1 px-2 py-0.5 rounded-md border text-[10px] font-mono-num ${colorCls}`;
      chip.title = p;
      chip.innerHTML = `<span class="truncate max-w-[110px]">${escapeHtml(label)}</span><button type="button" class="hover:text-rose-400 font-bold leading-none cursor-pointer">&times;</button>`;
      chip.querySelector('button').addEventListener('click', () => onRemove(idx));
      box.appendChild(chip);
    });
  }

  function addWhisperImageDir(raw) {
    const cleaned = String(raw || '').trim().replace(/^["']|["']$/g, '');
    if (!cleaned) return;
    if (!state.whisper.imagesDirs.includes(cleaned)) {
      state.whisper.imagesDirs.push(cleaned);
      state.whisper.imagesDir = state.whisper.imagesDirs[0];
      renderWhisperChips('whisper-imgdirs-chips', state.whisper.imagesDirs, 'bg-cyan-500/10 border-cyan-500/30 text-cyan-300', (idx) => {
        state.whisper.imagesDirs.splice(idx, 1);
        state.whisper.imagesDir = state.whisper.imagesDirs[0] || '';
        renderWhisperChips('whisper-imgdirs-chips', state.whisper.imagesDirs, 'bg-cyan-500/10 border-cyan-500/30 text-cyan-300', arguments.callee);
        updateWhisperCardStates();
      });
      scanImagesFolder(cleaned);
      updateWhisperCardStates();
    }
  }

  function addWhisperScriptPath(raw) {
    const cleaned = String(raw || '').trim().replace(/^["']|["']$/g, '');
    if (!cleaned) return;
    if (!state.whisper.scriptPaths.includes(cleaned)) {
      state.whisper.scriptPaths.push(cleaned);
      state.whisper.scriptPath = state.whisper.scriptPaths[0];
      renderWhisperChips('whisper-scripts-chips', state.whisper.scriptPaths, 'bg-amber-500/10 border-amber-500/30 text-amber-300', (idx) => {
        state.whisper.scriptPaths.splice(idx, 1);
        state.whisper.scriptPath = state.whisper.scriptPaths[0] || '';
        renderWhisperChips('whisper-scripts-chips', state.whisper.scriptPaths, 'bg-amber-500/10 border-amber-500/30 text-amber-300', arguments.callee);
        updateWhisperCardStates();
      });
      updateWhisperCardStates();
    }
  }

  async function uploadWhisperFile(file, kind) {
    const fd = new FormData();
    fd.append('file', file);
    if (kind) fd.append('kind', kind);
    const res = await fetch('/api/whisper/upload', { method: 'POST', body: fd });
    const data = await res.json();
    if (!res.ok || !data.ok) {
      throw new Error(data.detail || data.error || 'Upload failed');
    }
    return data;
  }

  async function scanImagesFolder(dirPath) {
    if (!dirPath.trim()) return;
    try {
      const data = await apiJson(`/api/browse?path=${encodeURIComponent(dirPath.trim())}&kind=images`);
      const count = data.image_count ?? (data.entries ? data.entries.length : 0);
      $('images-card-sub').textContent = `${count} panels found`;
      $('whisper-scene-count').textContent = String(count);
      updateWhisperCardStates();
    } catch (err) {
      $('images-card-sub').textContent = 'Folder not found or inaccessible';
      showToast(err.message, 'error');
    }
  }

  function drawWaveform() {
    const canvas = $('whisper-waveform');
    if (!canvas) return;
    const dpr = window.devicePixelRatio || 1;
    const rect = canvas.getBoundingClientRect();
    const width = Math.max(300, rect.width || 800);
    const height = Math.max(100, rect.height || 126);

    canvas.width = width * dpr;
    canvas.height = height * dpr;
    const ctx = canvas.getContext('2d');
    ctx.scale(dpr, dpr);
    ctx.clearRect(0, 0, width, height);

    const samples = state.whisper.waveform && state.whisper.waveform.length
      ? state.whisper.waveform
      : Array.from({ length: 120 }, (_, i) => {
          const wave = Math.sin(i * 0.22) * 0.3 + Math.cos(i * 0.09) * 0.25 + 0.45;
          return Math.max(0.08, Math.min(0.95, wave * (state.whisper.audioPath ? 0.85 : 0.35)));
        });

    const grad = ctx.createLinearGradient(0, 0, width, 0);
    grad.addColorStop(0.0, '#F59E0B');
    grad.addColorStop(0.45, '#F59E0B');
    grad.addColorStop(0.65, '#10B981');
    grad.addColorStop(1.0, '#06B6D4');

    const barCount = Math.min(samples.length, Math.floor(width / 5));
    const step = samples.length / barCount;
    const barW = Math.max(2, (width / barCount) * 0.58);
    const centerY = height / 2;

    // Center baseline
    ctx.strokeStyle = 'rgba(30, 36, 48, 0.9)';
    ctx.lineWidth = 1;
    ctx.beginPath();
    ctx.moveTo(0, centerY);
    ctx.lineTo(width, centerY);
    ctx.stroke();

    ctx.fillStyle = grad;
    for (let i = 0; i < barCount; i++) {
      const val = Math.max(0.05, Math.min(1, Number(samples[Math.floor(i * step)]) || 0.1));
      const barH = Math.max(4, val * (height * 0.84));
      const x = (i / barCount) * width;
      const y = centerY - barH / 2;
      ctx.beginPath();
      ctx.roundRect(x, y, barW, barH, 2);
      ctx.fill();
    }

    // Scene boundary ticks at bottom
    if (state.whisper.scenes.length > 0 && state.whisper.audioDuration > 0) {
      ctx.fillStyle = 'rgba(245, 158, 11, 0.85)';
      state.whisper.scenes.slice(0, 60).forEach((sc) => {
        const x = (sc.start / state.whisper.audioDuration) * width;
        ctx.beginPath();
        ctx.arc(x, height - 5, 2.2, 0, Math.PI * 2);
        ctx.fill();
      });
    }
  }

  function renderWhisperScenes() {
    const strip = $('whisper-scenes-strip');
    const scenes = state.whisper.scenes;

    if (!scenes || scenes.length === 0) {
      strip.innerHTML = `
        <div class="w-full py-12 text-center text-sm text-slate-500">
          No aligned scenes yet. Load Voiceover Audio &amp; Scene Images Folder, then click <span class="text-amber-400 font-medium">Run Whisper Sync</span>.
        </div>`;
      return;
    }

    strip.innerHTML = scenes.map((sc, idx) => {
      const confPct = Math.round((Number(sc.confidence) || 0) * 100);
      const isGood = confPct >= 75;
      const badgeClass = isGood
        ? 'bg-emerald-500/15 text-emerald-400 border-emerald-500/30'
        : 'bg-amber-500/15 text-amber-400 border-amber-500/30';
      const badgeLabel = isGood ? `${confPct}% Match` : `${confPct}% Review`;
      const thumbSrc = sc.image_path
        ? `/api/browse?path=${encodeURIComponent(sc.image_path)}&thumbnail=1`
        : '';

      return `
        <div class="w-[216px] shrink-0 bg-[#0B0E14] border border-[#1E2430] hover:border-[#283142] rounded-xl p-2.5 space-y-2.5 transition">
          <div class="relative aspect-video rounded-lg overflow-hidden bg-[#0F131C] border border-[#1E2430]">
            ${thumbSrc
              ? `<img src="${thumbSrc}" alt="Scene ${sc.index}" class="w-full h-full object-cover" loading="lazy" />`
              : `<div class="w-full h-full flex items-center justify-center text-xs text-slate-600">Scene ${sc.index}</div>`
            }
            <span class="absolute top-1.5 left-1.5 px-1.5 py-0.5 rounded bg-black/75 text-[10px] font-mono-num text-slate-200">#${String(sc.index).padStart(2, '0')}</span>
          </div>
          <div class="flex items-center justify-between gap-2">
            <button type="button" data-scene-idx="${idx}" class="btn-edit-ts px-2.5 py-1 rounded-md bg-[#131823] border border-[#1E2430] hover:border-amber-500/60 text-xs font-mono-num text-slate-200 cursor-pointer transition" title="Click to adjust start timestamp">
              ${formatTimestamp(sc.start)}
            </button>
            <span class="px-2 py-0.5 rounded-md border text-[11px] font-medium ${badgeClass}">
              ${badgeLabel}
            </span>
          </div>
          <div class="text-[11px] text-slate-400 truncate" title="${escapeHtml(sc.text || sc.image)}">
            ${escapeHtml(sc.text || sc.image || '')}
          </div>
        </div>
      `;
    }).join('');

    // Wire click-to-adjust timestamp pills
    strip.querySelectorAll('.btn-edit-ts').forEach((btn) => {
      btn.addEventListener('click', () => {
        const idx = Number(btn.dataset.sceneIdx);
        const sc = state.whisper.scenes[idx];
        if (!sc) return;

        const input = document.createElement('input');
        input.type = 'text';
        input.value = formatTimestamp(sc.start);
        input.className = 'w-[76px] px-2 py-0.5 rounded-md bg-[#0F131C] border border-amber-500 text-xs font-mono-num text-amber-300 focus:outline-none';
        btn.replaceWith(input);
        input.focus();
        input.select();

        const commit = () => {
          const parsed = parseTimestampInput(input.value);
          if (parsed !== null) {
            const minAllowed = idx > 0 ? state.whisper.scenes[idx - 1].start + 0.5 : 0;
            const maxAllowed = idx < state.whisper.scenes.length - 1
              ? state.whisper.scenes[idx + 1].end - 0.5
              : (state.whisper.audioDuration || parsed + 2);
            const clamped = Math.max(minAllowed, Math.min(maxAllowed, parsed));
            sc.start = Number(clamped.toFixed(2));
            sc.duration = Number(Math.max(0.5, sc.end - sc.start).toFixed(2));
            if (idx > 0) {
              state.whisper.scenes[idx - 1].end = sc.start;
              state.whisper.scenes[idx - 1].duration = Number(
                Math.max(0.5, state.whisper.scenes[idx - 1].end - state.whisper.scenes[idx - 1].start).toFixed(2)
              );
            }
            state.whisper.modified = true;
            $('whisper-sync-status').textContent = 'Adjusted';
            drawWaveform();
          }
          renderWhisperScenes();
        };

        input.addEventListener('blur', commit);
        input.addEventListener('keydown', (ev) => {
          if (ev.key === 'Enter') commit();
          if (ev.key === 'Escape') renderWhisperScenes();
        });
      });
    });
  }

  function updateWhisperSummaryBar() {
    const acc = Math.round((Number(state.whisper.matchAccuracy) || 0) * 100);
    $('whisper-accuracy').textContent = state.whisper.scenes.length ? `${acc}%` : '--';
    $('whisper-scene-count').textContent = String(state.whisper.scenes.length || 0);
    $('whisper-duration').textContent = formatDuration(state.whisper.audioDuration);
    $('waveform-end-time').textContent = formatTimestamp(state.whisper.audioDuration);
  }

  async function runWhisperSync() {
    const audioPath = $('input-audio-path').value.trim();
    const imgInpVal = $('input-images-dir').value.trim();
    if (imgInpVal) {
      addWhisperImageDir(imgInpVal);
      $('input-images-dir').value = '';
    }
    const scriptInpVal = $('input-script-path').value.trim();
    if (scriptInpVal) {
      addWhisperScriptPath(scriptInpVal);
      $('input-script-path').value = '';
    }
    const modelSize = $('whisper-model-select').value;
    const syncStartVal = parseTimestampInput($('whisper-sync-start').value);
    const syncEndRaw = $('whisper-sync-end').value.trim();
    const syncEndVal = syncEndRaw ? parseTimestampInput(syncEndRaw) : null;

    if (!audioPath || state.whisper.imagesDirs.length === 0) {
      showToast('Please provide Voiceover Audio and at least one Scene Images Folder.', 'amber');
      return;
    }

    state.whisper.audioPath = audioPath;
    state.whisper.imagesDir = state.whisper.imagesDirs[0];
    state.whisper.scriptPath = state.whisper.scriptPaths[0] || '';
    state.whisper.running = true;

    const btn = $('btn-run-whisper');
    btn.disabled = true;
    $('whisper-run-text').textContent = 'Aligning with Whisper...';
    $('whisper-run-icon').classList.add('animate-spin');
    $('whisper-sync-status').textContent = 'Running...';
    $('waveform-status-text').textContent = 'Transcribing & aligning scenes (VRAM will auto-unload)...';

    try {
      const data = await apiJson('/api/whisper/run', {
        method: 'POST',
        body: JSON.stringify({
          audio_path: audioPath,
          images_dir: state.whisper.imagesDirs[0],
          images_dirs: state.whisper.imagesDirs,
          prompt_path: state.whisper.scriptPaths[0] || '',
          prompt_paths: state.whisper.scriptPaths,
          output_dir: state.whisper.outputDir || '',
          model_size: modelSize,
          no_shake: false,
          sync_start: syncStartVal ?? 0.0,
          sync_end: syncEndVal,
        }),
      });

      state.whisper.timelinePath = data.timeline_path || '';
      state.whisper.audioDuration = data.audio_duration || 0;
      state.whisper.matchAccuracy = data.match_accuracy || 0;
      state.whisper.waveform = data.waveform || [];
      state.whisper.scenes = data.scenes || [];
      state.whisper.modified = false;

      $('whisper-sync-status').textContent = data.vram_released ? 'Synced (VRAM Free)' : 'Synced';
      $('waveform-status-text').textContent = `Aligned ${state.whisper.scenes.length} scenes • Click any timestamp to adjust`;
      updateWhisperSummaryBar();
      updateWhisperCardStates();
      drawWaveform();
      renderWhisperScenes();
      showToast(`Whisper aligned ${state.whisper.scenes.length} scenes (${Math.round(state.whisper.matchAccuracy * 100)}% accuracy)`, 'success');
    } catch (err) {
      $('whisper-sync-status').textContent = 'Error';
      $('waveform-status-text').textContent = err.message;
      showToast(err.message, 'error');
    } finally {
      state.whisper.running = false;
      btn.disabled = false;
      $('whisper-run-text').textContent = 'Run Whisper Sync';
      $('whisper-run-icon').classList.remove('animate-spin');
    }
  }

  async function lockAndSendToRenderer() {
    if (state.whisper.scenes.length === 0) return;
    const btn = $('btn-lock-send');
    btn.disabled = true;

    try {
      const saved = await apiJson('/api/whisper/timeline', {
        method: 'POST',
        body: JSON.stringify({
          timeline_path: state.whisper.timelinePath,
          audio_path: state.whisper.audioPath,
          images_dir: state.whisper.imagesDir,
          audio_duration: state.whisper.audioDuration,
          scenes: state.whisper.scenes,
        }),
      });
      state.whisper.timelinePath = saved.timeline_path || state.whisper.timelinePath;
      state.whisper.modified = false;
      $('whisper-sync-status').textContent = 'Locked';

      // Start render immediately on Page 2
      await apiJson('/api/render/start', {
        method: 'POST',
        body: JSON.stringify({
          timeline_path: state.whisper.timelinePath,
          audio_path: state.whisper.audioPath,
          output_dir: state.whisper.outputDir || '',
          max_workers: state.render.maxWorkers,
          auto_heal: state.render.autoHeal,
          auto_fallback: state.render.autoFallback,
          no_shake: false,
        }),
      });

      showToast('Timestamps locked! Sent to NVENC Renderer.', 'success');
      navigateTo('render');
    } catch (err) {
      showToast(err.message, 'error');
    } finally {
      btn.disabled = false;
    }
  }

  function initWhisperPage() {
    // Audio Dropzone
    const dzAudio = $('dropzone-audio');
    const fileAudio = $('file-input-audio');
    dzAudio.addEventListener('click', () => fileAudio.click());
    fileAudio.addEventListener('change', async (e) => {
      if (!e.target.files.length) return;
      try {
        const res = await uploadWhisperFile(e.target.files[0], 'audio');
        state.whisper.audioPath = res.path;
        state.whisper.audioDuration = res.duration || 0;
        $('input-audio-path').value = res.path;
        $('audio-card-sub').textContent = `${res.filename} (${formatDuration(res.duration)})`;
        updateWhisperCardStates();
        updateWhisperSummaryBar();
        drawWaveform();
        showToast(`Loaded audio: ${res.filename}`, 'success');
      } catch (err) {
        showToast(err.message, 'error');
      }
    });

    // Script Dropzone (supports multiple .txt files)
    const dzScript = $('dropzone-script');
    const fileScript = $('file-input-script');
    dzScript.addEventListener('click', () => fileScript.click());
    fileScript.addEventListener('change', async (e) => {
      if (!e.target.files.length) return;
      for (const f of Array.from(e.target.files)) {
        try {
          const res = await uploadWhisperFile(f, 'script');
          addWhisperScriptPath(res.path);
          $('script-card-sub').textContent = `${state.whisper.scriptPaths.length} script file(s) added`;
          showToast(`Loaded script: ${res.filename}`, 'success');
        } catch (err) {
          showToast(err.message, 'error');
        }
      }
      e.target.value = '';
    });

    // Drag & drop visual + file handling
    [
      { el: dzAudio, kind: 'audio', input: 'input-audio-path', sub: 'audio-card-sub' },
      { el: dzScript, kind: 'script', input: 'input-script-path', sub: 'script-card-sub' },
    ].forEach(({ el, kind, input, sub }) => {
      el.addEventListener('dragover', (e) => {
        e.preventDefault();
        el.classList.add('drag-over');
      });
      el.addEventListener('dragleave', () => el.classList.remove('drag-over'));
      el.addEventListener('drop', async (e) => {
        e.preventDefault();
        el.classList.remove('drag-over');
        const files = Array.from(e.dataTransfer?.files || []);
        if (files.length === 0) return;
        for (const f of files) {
          try {
            const res = await uploadWhisperFile(f, kind);
            if (kind === 'audio') {
              state.whisper.audioPath = res.path;
              state.whisper.audioDuration = res.duration || 0;
              $(input).value = res.path;
              $(sub).textContent = res.filename;
              break;
            } else {
              addWhisperScriptPath(res.path);
              $(sub).textContent = `${state.whisper.scriptPaths.length} script file(s) added`;
            }
            updateWhisperCardStates();
            updateWhisperSummaryBar();
            showToast(`Uploaded ${res.filename}`, 'success');
          } catch (err) {
            showToast(err.message, 'error');
          }
        }
      });
    });

    // Multi-folder / multi-script + Add buttons & Enter key
    $('btn-whisper-add-imgdir').addEventListener('click', () => {
      const inp = $('input-images-dir');
      addWhisperImageDir(inp.value);
      inp.value = '';
    });
    $('input-images-dir').addEventListener('keydown', (e) => {
      if (e.key === 'Enter') {
        e.preventDefault();
        addWhisperImageDir(e.target.value);
        e.target.value = '';
      }
    });
    $('btn-whisper-add-script').addEventListener('click', () => {
      const inp = $('input-script-path');
      addWhisperScriptPath(inp.value);
      inp.value = '';
    });
    $('input-script-path').addEventListener('keydown', (e) => {
      if (e.key === 'Enter') {
        e.preventDefault();
        addWhisperScriptPath(e.target.value);
        e.target.value = '';
      }
    });
    $('btn-whisper-full-audio').addEventListener('click', () => {
      $('whisper-sync-start').value = '00:00.0';
      $('whisper-sync-end').value = '';
    });

    // Direct path inputs
    $('input-audio-path').addEventListener('input', (e) => {
      state.whisper.audioPath = e.target.value.trim();
      updateWhisperCardStates();
    });
    $('input-script-path').addEventListener('input', (e) => {
      state.whisper.scriptPath = e.target.value.trim();
      updateWhisperCardStates();
    });
    $('input-images-dir').addEventListener('change', (e) => {
      state.whisper.imagesDir = e.target.value.trim();
      if (state.whisper.imagesDir) scanImagesFolder(state.whisper.imagesDir);
    });
    $('input-images-dir').addEventListener('input', (e) => {
      state.whisper.imagesDir = e.target.value.trim();
      updateWhisperCardStates();
    });

    $('btn-run-whisper').addEventListener('click', runWhisperSync);
    $('btn-lock-send').addEventListener('click', lockAndSendToRenderer);
    window.addEventListener('resize', () => {
      if (state.route === 'whisper') drawWaveform();
    });

    renderWhisperScenes();
    drawWaveform();
    updateWhisperCardStates();
  }

  // ==================== PAGE 2: RENDER MONITOR ====================
  function buildSegmentedMeters() {
    ['gpu-seg-meter', 'ram-seg-meter'].forEach((id) => {
      const el = $(id);
      if (!el || el.children.length > 0) return;
      for (let i = 0; i < 24; i++) {
        const seg = document.createElement('div');
        seg.className = 'seg-bar';
        el.appendChild(seg);
      }
    });
  }

  function updateSegmentedMeter(id, ratio, cls = 'filled') {
    const el = $(id);
    if (!el) return;
    const filledCount = Math.round(Math.max(0, Math.min(1, ratio)) * 24);
    Array.from(el.children).forEach((seg, idx) => {
      seg.className = 'seg-bar' + (idx < filledCount ? ` ${cls}` : '');
    });
  }

  function initRenderCharts() {
    if (typeof Chart === 'undefined') return;

    if (!sparklineChart && $('kpi-sparkline')) {
      const ctxS = $('kpi-sparkline').getContext('2d');
      sparklineChart = new Chart(ctxS, {
        type: 'line',
        data: {
          labels: Array(15).fill(''),
          datasets: [{
            data: Array(15).fill(0),
            borderColor: '#F59E0B',
            borderWidth: 1.8,
            tension: 0.4,
            pointRadius: 0,
            fill: false,
          }],
        },
        options: {
          responsive: true,
          maintainAspectRatio: false,
          animation: false,
          plugins: { legend: { display: false }, tooltip: { enabled: false } },
          scales: { x: { display: false }, y: { display: false, min: 0 } },
        },
      });
    }

    if (!speedChart && $('render-speed-chart')) {
      const ctx = $('render-speed-chart').getContext('2d');
      const gradient = ctx.createLinearGradient(0, 0, 0, 280);
      gradient.addColorStop(0, 'rgba(245, 158, 11, 0.34)');
      gradient.addColorStop(1, 'rgba(245, 158, 11, 0.0)');

      const glowPlugin = {
        id: 'amberGlow',
        beforeDatasetDraw(chart) {
          const { ctx: c } = chart;
          c.save();
          c.shadowColor = 'rgba(245, 158, 11, 0.65)';
          c.shadowBlur = 12;
        },
        afterDatasetDraw(chart) {
          chart.ctx.restore();
        },
      };

      speedChart = new Chart(ctx, {
        type: 'line',
        data: {
          labels: [],
          datasets: [{
            label: 'seg/min',
            data: [],
            borderColor: '#F59E0B',
            borderWidth: 2.5,
            backgroundColor: gradient,
            fill: true,
            tension: 0.38,
            pointRadius: 0,
            pointHoverRadius: 5,
            pointHoverBackgroundColor: '#F59E0B',
            pointHoverBorderColor: '#FEF3C7',
          }],
        },
        options: {
          responsive: true,
          maintainAspectRatio: false,
          animation: { duration: 250 },
          interaction: { mode: 'index', intersect: false },
          plugins: {
            legend: { display: false },
            tooltip: {
              backgroundColor: '#0F131C',
              borderColor: '#283142',
              borderWidth: 1,
              titleColor: '#94A3B8',
              bodyColor: '#F59E0B',
              callbacks: {
                label: (item) => `${Number(item.raw).toFixed(1)} seg/min`,
              },
            },
          },
          scales: {
            x: {
              grid: { color: 'rgba(30, 36, 48, 0.55)' },
              ticks: { color: '#64748B', font: { size: 10, family: 'JetBrains Mono' }, maxTicksLimit: 6 },
            },
            y: {
              beginAtZero: true,
              grid: { color: 'rgba(30, 36, 48, 0.55)' },
              ticks: { color: '#64748B', font: { size: 10, family: 'JetBrains Mono' } },
            },
          },
        },
        plugins: [glowPlugin],
      });
    }
  }

  function renderWorkersList(workers, maxWorkers) {
    const list = $('workers-list');
    if (!list) return;

    const count = Math.max(1, maxWorkers || 5);
    const rows = workers && workers.length
      ? workers
      : Array.from({ length: count }, (_, i) => ({
          id: i + 1,
          label: `Worker ${String(i + 1).padStart(2, '0')}`,
          state: 'IDLE',
          scene_index: 0,
          scene_name: 'Standby',
          thumbnail_url: '',
          progress: 0,
        }));

    list.innerHTML = rows.map((w) => {
      const st = String(w.state || 'IDLE').toUpperCase();
      const pct = Math.max(0, Math.min(100, Math.round(Number(w.progress) || 0)));
      const pillCls = st === 'RENDERING'
        ? 'bg-emerald-500/15 text-emerald-400 border-emerald-500/35'
        : st === 'DONE'
          ? 'bg-cyan-500/15 text-cyan-400 border-cyan-500/35'
          : st === 'ERROR'
            ? 'bg-rose-500/15 text-rose-400 border-rose-500/35'
            : 'bg-slate-800 text-slate-400 border-slate-700';
      const dotCls = st === 'RENDERING' ? 'bg-emerald-400 live-dot' : 'bg-slate-600';
      const segText = w.scene_index ? `Seg ${String(w.scene_index).padStart(3, '0')} • ${pct}%` : `Idle • 0%`;
      const sceneTitle = w.scene_name ? `Rendering ${w.scene_name}` : 'Waiting for segment';

      return `
        <div class="space-y-2 pb-2.5 border-b border-[#1E2430]/70 last:border-b-0 last:pb-0">
          <div class="flex items-center justify-between gap-2">
            <div class="text-xs font-medium text-slate-200 truncate">
              <span class="font-semibold text-white">${escapeHtml(w.label)}</span>
              <span class="text-slate-500 mx-1">-</span>
              <span class="text-slate-300">${escapeHtml(sceneTitle)}</span>
            </div>
            <div class="flex items-center gap-2 shrink-0">
              <span class="px-2 py-0.5 rounded text-[10px] font-mono-num font-semibold border ${pillCls}">${st}</span>
              <span class="w-2 h-2 rounded-full ${dotCls}"></span>
            </div>
          </div>
          <div class="flex items-center gap-3">
            <div class="w-14 h-8 rounded bg-[#0B0E14] border border-[#1E2430] overflow-hidden shrink-0 flex items-center justify-center">
              ${w.thumbnail_url
                ? `<img src="${escapeHtml(w.thumbnail_url)}" alt="" class="w-full h-full object-cover" />`
                : `<svg class="w-3.5 h-3.5 text-slate-600" viewBox="0 0 24 24" fill="currentColor"><polygon points="8 5 19 12 8 19 8 5"/></svg>`
              }
            </div>
            <div class="flex-1 min-w-0 space-y-1">
              <div class="w-full h-2 rounded-full bg-[#0B0E14] overflow-hidden border border-[#1E2430]/70">
                <div class="h-full bg-amber-500 transition-all duration-300 rounded-full" style="width: ${pct}%"></div>
              </div>
              <div class="text-[11px] font-mono-num text-slate-400">${segText}</div>
            </div>
          </div>
        </div>
      `;
    }).join('');
  }

  function applyTelemetry(data) {
    if (!data) return;
    state.render.lastTelemetry = data;
    state.render.status = data.status || 'IDLE';
    state.render.maxWorkers = data.max_workers ?? state.render.maxWorkers;
    state.render.autoHeal = data.auto_heal ?? state.render.autoHeal;
    state.render.autoFallback = data.auto_fallback ?? state.render.autoFallback;

    const isRendering = ['RENDERING', 'STITCHING', 'WHISPER'].includes(state.render.status);

    // Sidebar status
    $('sidebar-status-label').textContent = isRendering ? 'Rendering' : 'Online';
    $('sidebar-status-sub').textContent = isRendering
      ? `${data.active_workers || 0}/${data.max_workers || 5} NVENC • ${Number(data.seg_per_min || 0).toFixed(1)}/m`
      : `${state.render.status} • Ready`;

    // Page 2 Header & Buttons
    $('render-active-pill').textContent = `${state.render.status} [${data.active_workers || 0}/${data.max_workers || 5}]`;
    $('btn-start-render').classList.toggle('hidden', isRendering);
    $('btn-stop-render').classList.toggle('hidden', !isRendering);

    // KPI 1: Speed
    const speed = Number(data.seg_per_min || 0);
    $('kpi-speed').textContent = speed.toFixed(1);

    // KPI 2: Active Workers
    $('kpi-workers-active').textContent = String(data.active_workers || 0);
    $('kpi-workers-max').textContent = `/ ${data.max_workers || 5}`;
    $('kpi-workers-dot').className = `w-2.5 h-2.5 rounded-full ${isRendering ? 'bg-emerald-400 live-dot' : 'bg-slate-600'}`;
    $('kpi-workers-sub').textContent = data.fallback_triggered
      ? 'Auto-fallback active (4 workers)'
      : isRendering ? 'All threads active' : 'Standby';

    // KPI 3: ETA
    $('kpi-eta').textContent = isRendering && data.eta_sec > 0 ? formatDuration(data.eta_sec) : '--:--';
    const compSeg = data.completed_segments || 0;
    const totSeg = data.total_segments || 0;
    $('kpi-eta-sub').textContent = `${compSeg} / ${totSeg} segments`;

    // KPI 4: GPU & RAM
    const gpuPct = Number(data.gpu_util || 0);
    const ramUsed = Number(data.ram_used_gb || 0);
    const ramTotal = Number(data.ram_total_gb || 16);
    $('kpi-gpu').textContent = `${Math.round(gpuPct)}%`;
    $('kpi-ram').textContent = `${ramUsed.toFixed(1)} GB`;
    updateSegmentedMeter('gpu-seg-meter', gpuPct / 100, 'filled');
    updateSegmentedMeter('ram-seg-meter', ramUsed / Math.max(1, ramTotal), 'filled-cyan');

    // Overall progress & Config panel
    const pct = totSeg > 0 ? Math.round((compSeg / totSeg) * 100) : 0;
    $('overall-render-pct').textContent = `${pct}%`;
    $('render-overall-bar').style.width = `${pct}%`;
    $('render-job-name').textContent = data.project_name || 'No active render';
    $('render-job-output').textContent = data.output_file ? `Output: ${data.output_file}` : 'Output: --';

    // Sync config controls
    $('slider-max-workers').value = String(state.render.maxWorkers);
    $('config-max-workers-val').textContent = String(state.render.maxWorkers);
    setToggleState($('toggle-auto-heal'), state.render.autoHeal);
    setToggleState($('toggle-auto-fallback'), state.render.autoFallback);

    // Workers list
    renderWorkersList(data.workers, state.render.maxWorkers);

    // Charts
    const hist = Array.isArray(data.speed_history) && data.speed_history.length
      ? data.speed_history.slice(-30)
      : [...(state.render.speedHistory.slice(-29)), speed];
    state.render.speedHistory = hist;

    if (sparklineChart) {
      sparklineChart.data.labels = hist.map((_, i) => i);
      sparklineChart.data.datasets[0].data = hist;
      sparklineChart.update('none');
    }

    if (speedChart) {
      speedChart.data.labels = hist.map((_, i) => `-${(hist.length - 1 - i) * 2}s`);
      speedChart.data.datasets[0].data = hist;
      speedChart.update('none');
      $('chart-subtitle').textContent = `${speed.toFixed(1)} seg/min (current) • 2s telemetry`;
    }
  }

  async function fetchRenderStatus() {
    try {
      const data = await apiJson('/api/render/status');
      applyTelemetry(data);
    } catch (_) {
      // ignore initial offline error
    }
  }

  async function updateRenderConfig(patch) {
    try {
      const res = await apiJson('/api/render/config', {
        method: 'POST',
        body: JSON.stringify(patch),
      });
      if (res.config) {
        state.render.maxWorkers = res.config.max_workers ?? state.render.maxWorkers;
        state.render.autoHeal = res.config.auto_heal ?? state.render.autoHeal;
        state.render.autoFallback = res.config.auto_fallback ?? state.render.autoFallback;
      }
      showToast('Render configuration updated', 'success');
    } catch (err) {
      showToast(err.message, 'error');
    }
  }

  function initTelemetryWebSocket() {
    if (telemetryWs && telemetryWs.readyState <= 1) return;
    const proto = window.location.protocol === 'https:' ? 'wss:' : 'ws:';
    const wsUrl = `${proto}//${window.location.host}/ws/telemetry`;
    telemetryWs = new WebSocket(wsUrl);

    telemetryWs.onmessage = (ev) => {
      try {
        const data = JSON.parse(ev.data);
        applyTelemetry(data);
      } catch (_) {}
    };

    telemetryWs.onclose = () => {
      clearTimeout(wsReconnectTimer);
      wsReconnectTimer = setTimeout(initTelemetryWebSocket, 2500);
    };
  }

  function initRenderPage() {
    buildSegmentedMeters();
    renderWorkersList([], 5);

    $('slider-max-workers').addEventListener('input', (e) => {
      $('config-max-workers-val').textContent = e.target.value;
    });
    $('slider-max-workers').addEventListener('change', (e) => {
      const val = Number(e.target.value);
      state.render.maxWorkers = val;
      updateRenderConfig({
        max_workers: val,
        auto_heal: state.render.autoHeal,
        auto_fallback: state.render.autoFallback,
      });
    });

    $('toggle-auto-heal').addEventListener('click', () => {
      state.render.autoHeal = !state.render.autoHeal;
      setToggleState($('toggle-auto-heal'), state.render.autoHeal);
      updateRenderConfig({
        max_workers: state.render.maxWorkers,
        auto_heal: state.render.autoHeal,
        auto_fallback: state.render.autoFallback,
      });
    });

    $('toggle-auto-fallback').addEventListener('click', () => {
      state.render.autoFallback = !state.render.autoFallback;
      setToggleState($('toggle-auto-fallback'), state.render.autoFallback);
      updateRenderConfig({
        max_workers: state.render.maxWorkers,
        auto_heal: state.render.autoHeal,
        auto_fallback: state.render.autoFallback,
      });
    });

    $('btn-start-render').addEventListener('click', async () => {
      if (!state.whisper.timelinePath) {
        showToast('Lock a Whisper timeline first on Page 1, or start a job from Page 3 Auto Queue.', 'amber');
        return;
      }
      try {
        await apiJson('/api/render/start', {
          method: 'POST',
          body: JSON.stringify({
            timeline_path: state.whisper.timelinePath,
            audio_path: state.whisper.audioPath,
            output_dir: state.whisper.outputDir || '',
            max_workers: state.render.maxWorkers,
            auto_heal: state.render.autoHeal,
            auto_fallback: state.render.autoFallback,
          }),
        });
        showToast('NVENC Render started!', 'success');
      } catch (err) {
        showToast(err.message, 'error');
      }
    });

    $('btn-stop-render').addEventListener('click', async () => {
      try {
        await apiJson('/api/render/stop', { method: 'POST' });
        showToast('Stopping render...', 'amber');
      } catch (err) {
        showToast(err.message, 'error');
      }
    });
  }

  // ==================== PAGE 3: AUTO QUEUE ====================
  async function fetchQueueList() {
    try {
      const data = await apiJson('/api/queue/list');
      state.queue.autoStartNext = Boolean(data.auto_start_next);
      state.queue.items = data.items || [];
      setToggleState($('toggle-auto-next'), state.queue.autoStartNext);
      $('auto-next-label').textContent = state.queue.autoStartNext ? 'ON' : 'OFF';
      $('auto-next-label').className = state.queue.autoStartNext ? 'text-amber-400 ml-1' : 'text-slate-500 ml-1';
      renderQueueList();
    } catch (_) {}
  }

  function renderQueueList() {
    const container = $('queue-list');
    if (!container) return;

    const items = state.queue.items;
    if (!items.length) {
      container.innerHTML = `
        <div class="studio-card p-10 text-center text-sm text-slate-400">
          Your render queue is empty. Click <strong class="text-amber-400">+ Add Project to Queue</strong> to schedule overnight batch renders.
        </div>`;
      return;
    }

    let upNextMarked = false;
    container.innerHTML = items.map((item) => {
      const st = String(item.status || 'QUEUED').toUpperCase();
      const isActive = st === 'RENDERING' || st === 'WHISPER' || st === 'STITCHING';
      const isCompleted = st === 'COMPLETED';
      const isError = st === 'ERROR';
      const isUpNext = st === 'QUEUED' && !upNextMarked;
      if (isUpNext) upNextMarked = true;

      let cardCls = 'queue-card p-4 flex flex-col gap-3';
      let badgeHtml = '';
      let rightHtml = '';

      if (isActive) {
        cardCls += ' active-job';
        const pct = Math.round(Number(item.progress) || 0);
        const stageText = item.stage === 'WHISPER' ? 'WHISPER SYNC' : `RENDERING NOW (${pct}%)`;
        badgeHtml = `<span class="px-2.5 py-0.5 rounded-full text-[11px] font-semibold bg-emerald-500/15 text-emerald-400 border border-emerald-500/35">${stageText}</span>`;
        rightHtml = `
          <span class="px-3 py-1 rounded-lg text-xs font-mono-num font-semibold bg-[#6366F1]/25 text-indigo-300 border border-[#6366F1]/45">
            ${Number(item.seg_per_min || 0).toFixed(1)} seg/min
          </span>`;
      } else if (isUpNext) {
        cardCls += ' up-next-job';
        const mode = item.run_whisper ? 'UP NEXT - Whisper + Render' : 'UP NEXT - Render Only';
        badgeHtml = `<span class="px-2.5 py-0.5 rounded-full text-[11px] font-semibold bg-amber-500/15 text-amber-400 border border-amber-500/35">${mode}</span>`;
        rightHtml = `
          <div class="flex items-center gap-3 text-xs text-slate-400">
            <span class="font-mono-num">${item.eta_sec ? `Est: ${formatDuration(item.eta_sec)}` : 'Ready'}</span>
            <button data-remove-id="${escapeHtml(item.id)}" class="btn-remove-q px-2 py-1 rounded hover:bg-rose-500/15 text-slate-400 hover:text-rose-400 cursor-pointer" title="Remove">&times;</button>
          </div>`;
      } else if (isCompleted) {
        cardCls += ' completed-job';
        badgeHtml = `<span class="px-2.5 py-0.5 rounded-full text-[11px] font-semibold bg-emerald-500/15 text-emerald-400 border border-emerald-500/35">COMPLETED</span>`;
        rightHtml = `
          <button data-open-folder="${escapeHtml(item.output_dir)}" class="btn-open-folder px-3.5 py-1.5 rounded-lg bg-[#0B0E14] hover:bg-[#192030] border border-[#1E2430] hover:border-emerald-500/45 text-xs font-medium text-slate-200 flex items-center gap-2 cursor-pointer transition">
            <svg class="w-3.5 h-3.5 text-emerald-400" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2">
              <path d="M22 19a2 2 0 0 1-2 2H4a2 2 0 0 1-2-2V5a2 2 0 0 1 2-2h5l2 3h9a2 2 0 0 1 2 2z"></path>
            </svg>
            <span>Open Folder</span>
          </button>`;
      } else if (isError) {
        cardCls += ' error-job';
        badgeHtml = `<span class="px-2.5 py-0.5 rounded-full text-[11px] font-semibold bg-rose-500/15 text-rose-400 border border-rose-500/35">ERROR</span>`;
        rightHtml = `
          <button data-remove-id="${escapeHtml(item.id)}" class="btn-remove-q px-2.5 py-1 rounded bg-rose-500/10 hover:bg-rose-500/20 text-xs text-rose-300 cursor-pointer">Remove</button>`;
      } else {
        badgeHtml = `<span class="px-2.5 py-0.5 rounded-full text-[11px] font-semibold bg-slate-800 text-slate-300 border border-slate-700">QUEUED</span>`;
        rightHtml = `
          <div class="flex items-center gap-3 text-xs text-slate-400">
            <span class="font-mono-num">${item.run_whisper ? 'Whisper + Render' : 'Render'}</span>
            <button data-remove-id="${escapeHtml(item.id)}" class="btn-remove-q px-2 py-1 rounded hover:bg-rose-500/15 text-slate-400 hover:text-rose-400 cursor-pointer" title="Remove">&times;</button>
          </div>`;
      }

      const draggableAttr = (!isActive && !isCompleted) ? 'draggable="true"' : '';
      const activeBar = isActive
        ? `<div class="w-full h-1.5 rounded-full bg-[#0B0E14] overflow-hidden">
             <div class="h-full bg-emerald-500 transition-all duration-300" style="width: ${Math.min(100, Math.round(Number(item.progress) || 0))}%"></div>
           </div>`
        : '';

      const errorLine = isError && item.error
        ? `<div class="text-xs text-rose-400 font-mono-num">${escapeHtml(item.error)}</div>`
        : '';

      return `
        <div class="${cardCls}" data-job-id="${escapeHtml(item.id)}" ${draggableAttr}>
          <div class="flex flex-wrap items-center justify-between gap-3">
            <div class="flex items-center gap-3.5 min-w-0">
              <span class="text-slate-600 cursor-grab select-none text-sm tracking-tighter" title="Drag to reorder">⋮⋮</span>
              <h3 class="text-[15px] font-semibold text-white truncate">${escapeHtml(item.project_name)}</h3>
              ${badgeHtml}
            </div>
            <div class="shrink-0">${rightHtml}</div>
          </div>
          ${activeBar}
          ${errorLine}
          <div class="flex flex-wrap items-center gap-4 text-xs text-slate-400 pl-6">
            <span class="font-mono-num">${item.total_scenes ? `${item.total_scenes} scenes` : 'Pending scan'}</span>
            ${item.match_accuracy ? `<span class="text-cyan-400 font-mono-num">${Math.round(item.match_accuracy * 100)}% match</span>` : ''}
            <span class="truncate max-w-[420px] text-slate-500 font-mono-num">${escapeHtml(item.output_dir || '')}</span>
          </div>
        </div>
      `;
    }).join('');

    // Wire Open Folder
    container.querySelectorAll('.btn-open-folder').forEach((btn) => {
      btn.addEventListener('click', async () => {
        try {
          await apiJson('/api/open-folder', {
            method: 'POST',
            body: JSON.stringify({ path: btn.dataset.openFolder }),
          });
        } catch (err) {
          showToast(err.message, 'error');
        }
      });
    });

    // Wire Remove
    container.querySelectorAll('.btn-remove-q').forEach((btn) => {
      btn.addEventListener('click', async () => {
        try {
          await apiJson('/api/queue/remove', {
            method: 'POST',
            body: JSON.stringify({ id: btn.dataset.removeId }),
          });
          fetchQueueList();
          showToast('Removed from queue', 'info');
        } catch (err) {
          showToast(err.message, 'error');
        }
      });
    });

    // Wire Drag-and-Drop Reorder
    container.querySelectorAll('.queue-card[draggable="true"]').forEach((card) => {
      card.addEventListener('dragstart', () => {
        state.queue.draggedId = card.dataset.jobId;
        card.classList.add('dragging');
      });
      card.addEventListener('dragend', () => {
        card.classList.remove('dragging');
        container.querySelectorAll('.queue-card').forEach((c) => c.classList.remove('drag-target'));
      });
      card.addEventListener('dragover', (e) => {
        e.preventDefault();
        if (card.dataset.jobId !== state.queue.draggedId) {
          card.classList.add('drag-target');
        }
      });
      card.addEventListener('dragleave', () => card.classList.remove('drag-target'));
      card.addEventListener('drop', async (e) => {
        e.preventDefault();
        card.classList.remove('drag-target');
        const targetId = card.dataset.jobId;
        const draggedId = state.queue.draggedId;
        if (!draggedId || draggedId === targetId) return;

        const ids = state.queue.items.map((x) => x.id);
        const fromIdx = ids.indexOf(draggedId);
        const toIdx = ids.indexOf(targetId);
        if (fromIdx === -1 || toIdx === -1) return;

        ids.splice(fromIdx, 1);
        ids.splice(toIdx, 0, draggedId);

        try {
          await apiJson('/api/queue/reorder', {
            method: 'POST',
            body: JSON.stringify({ ordered_ids: ids }),
          });
          fetchQueueList();
        } catch (err) {
          showToast(err.message, 'error');
        }
      });
    });
  }

  function initQueuePage() {
    $('toggle-auto-next').addEventListener('click', async () => {
      const nextVal = !state.queue.autoStartNext;
      try {
        const res = await apiJson('/api/queue/toggle-auto', {
          method: 'POST',
          body: JSON.stringify({ auto_start_next: nextVal }),
        });
        state.queue.autoStartNext = Boolean(res.auto_start_next);
        setToggleState($('toggle-auto-next'), state.queue.autoStartNext);
        $('auto-next-label').textContent = state.queue.autoStartNext ? 'ON' : 'OFF';
        $('auto-next-label').className = state.queue.autoStartNext ? 'text-amber-400 ml-1' : 'text-slate-500 ml-1';
      } catch (err) {
        showToast(err.message, 'error');
      }
    });

    // Modal controls
    const modal = $('modal-add-queue');
    const closeModal = () => modal.classList.add('hidden');
    $('btn-open-add-modal').addEventListener('click', () => modal.classList.remove('hidden'));
    $('btn-close-add-modal').addEventListener('click', closeModal);
    $('btn-cancel-add-modal').addEventListener('click', closeModal);

    let runWhisperModal = true;
    $('q-run-whisper').addEventListener('click', () => {
      runWhisperModal = !runWhisperModal;
      setToggleState($('q-run-whisper'), runWhisperModal);
    });

    $('form-add-queue').addEventListener('submit', async (e) => {
      e.preventDefault();
      try {
        await apiJson('/api/queue/add', {
          method: 'POST',
          body: JSON.stringify({
            project_name: $('q-name').value.trim(),
            audio_path: $('q-audio').value.trim(),
            images_dir: $('q-images').value.trim(),
            prompt_path: $('q-script').value.trim(),
            output_dir: $('q-output').value.trim(),
            run_whisper: runWhisperModal,
            model_size: $('whisper-model-select')?.value || 'small',
            no_shake: false,
            timeline_path: '',
          }),
        });
        closeModal();
        $('form-add-queue').reset();
        runWhisperModal = true;
        setToggleState($('q-run-whisper'), true);
        fetchQueueList();
        showToast('Project added to Auto Queue', 'success');
      } catch (err) {
        showToast(err.message, 'error');
      }
    });

    queuePollTimer = setInterval(() => {
      if (state.route === 'queue') fetchQueueList();
    }, 3000);
  }

  // ==================== PAGE 4: SCENE CHECKER ====================
  function renderCheckerResults() {
    const grid = $('checker-results-grid');
    const data = state.checker.result;
    if (!data || !Array.isArray(data.items)) return;

    $('chk-kpi-total').textContent = String(data.total_expected ?? 0);
    $('chk-kpi-healthy').textContent = String(data.healthy_count ?? 0);
    $('chk-kpi-missing').textContent = String(data.missing_count ?? 0);
    $('chk-kpi-flagged').textContent = String(Math.max(0, (data.flagged_count ?? 0) - (data.missing_count ?? 0)) + (data.duplicate_count ? 0 : 0));
    $('chk-kpi-flagged').textContent = String(data.flagged_count ?? 0);

    const hasRetry = Boolean(data.retry_text && data.retry_text.trim());
    $('btn-copy-retry').disabled = !hasRetry;
    $('btn-open-retry-dir').disabled = !data.retry_file_path;
    const retryPathEl = $('chk-retry-path');
    if (data.retry_file_path) {
      retryPathEl.textContent = `Saved: ${data.retry_file_path}`;
      retryPathEl.classList.remove('hidden');
    } else {
      retryPathEl.classList.add('hidden');
    }

    const filter = state.checker.filter;
    const filtered = data.items.filter((item) => {
      if (filter === 'issues') return item.status !== 'OK';
      if (filter === 'ok') return item.status === 'OK';
      return true;
    });

    if (filtered.length === 0) {
      grid.innerHTML = `<div class="col-span-full bg-[#131823] border border-[#1E2430] rounded-xl p-8 text-center text-sm text-slate-400">No scenes match the current filter.</div>`;
      return;
    }

    grid.innerHTML = '';
    filtered.forEach((item) => {
      const card = document.createElement('div');
      const isOk = item.status === 'OK';
      const isMissing = item.status === 'MISSING';
      const borderCls = isOk
        ? 'border-[#1E2430]'
        : isMissing
        ? 'border-rose-500/45 bg-rose-500/[0.03]'
        : 'border-amber-500/45 bg-amber-500/[0.03]';
      const badgeCls = isOk
        ? 'bg-emerald-500/15 text-emerald-400 border-emerald-500/30'
        : isMissing
        ? 'bg-rose-500/15 text-rose-400 border-rose-500/30'
        : 'bg-amber-500/15 text-amber-400 border-amber-500/30';

      const thumbHtml = item.image_path
        ? `<img src="/api/browse?path=${encodeURIComponent(item.image_path)}&thumbnail=1" alt="${escapeHtml(item.tag)}" class="w-16 h-16 rounded-lg object-cover border border-[#1E2430] bg-[#0B0E14] shrink-0" />`
        : `<div class="w-16 h-16 rounded-lg border border-dashed border-rose-500/40 bg-[#0B0E14] flex items-center justify-center text-[10px] font-mono-num text-rose-400 shrink-0">NO IMG</div>`;

      const metaLine = item.image_path
        ? `${item.width}x${item.height} • ${item.size_kb} KB • ${item.expected_ar}`
        : `Expected ${item.expected_ar} • ${escapeHtml(item.source_file)}`;

      const issuesHtml = (item.issues || []).length
        ? `<div class="flex flex-wrap gap-1 mt-1.5">${item.issues
            .map((iss) => `<span class="px-1.5 py-0.5 rounded bg-[#0B0E14] border border-[#283142] text-[10px] font-mono-num text-amber-300">${escapeHtml(iss)}</span>`)
            .join('')}</div>`
        : '';

      card.className = `bg-[#131823] border ${borderCls} rounded-xl p-3.5 flex items-start gap-3.5 transition hover:border-[#283142]`;
      card.innerHTML = `
        ${thumbHtml}
        <div class="min-w-0 flex-1">
          <div class="flex items-center justify-between gap-2">
            <span class="text-sm font-semibold font-mono-num text-white truncate">#${escapeHtml(item.tag)}</span>
            <span class="px-2 py-0.5 rounded-md border text-[10px] font-semibold tracking-wide ${badgeCls}">${escapeHtml(item.status)}</span>
          </div>
          <div class="text-[11px] text-slate-400 font-mono-num mt-1 truncate">${metaLine}</div>
          ${issuesHtml}
        </div>
      `;
      grid.appendChild(card);
    });
  }

  function renderCheckerPromptChips() {
    const bar = $('checker-files-bar');
    const chips = $('checker-files-chips');
    const countEl = $('checker-files-count');
    const list = state.checker.promptPaths;
    countEl.textContent = String(list.length);
    if (list.length === 0) {
      bar.classList.add('hidden');
      chips.innerHTML = '';
      return;
    }
    bar.classList.remove('hidden');
    chips.innerHTML = '';
    list.forEach((p, idx) => {
      const label = p.split(/[\\/]/).filter(Boolean).pop() || p;
      const chip = document.createElement('span');
      chip.className = 'inline-flex items-center gap-1.5 px-2.5 py-1 rounded-lg bg-amber-500/10 border border-amber-500/30 text-xs font-mono-num text-amber-300';
      chip.title = p;
      chip.innerHTML = `<span>${escapeHtml(label)}</span><button type="button" data-idx="${idx}" class="text-amber-400/70 hover:text-rose-400 font-bold leading-none cursor-pointer">&times;</button>`;
      chip.querySelector('button').addEventListener('click', () => {
        state.checker.promptPaths.splice(idx, 1);
        renderCheckerPromptChips();
      });
      chips.appendChild(chip);
    });
  }

  function addCheckerPromptPath(rawPath) {
    const cleaned = String(rawPath || '').trim().replace(/^["']|["']$/g, '');
    if (!cleaned) return;
    if (!state.checker.promptPaths.includes(cleaned)) {
      state.checker.promptPaths.push(cleaned);
      renderCheckerPromptChips();
    }
  }

  function renderCheckerImageDirChips() {
    const bar = $('checker-imgdirs-bar');
    const chips = $('checker-imgdirs-chips');
    const countEl = $('checker-imgdirs-count');
    const list = state.checker.imageDirs;
    countEl.textContent = String(list.length);
    if (list.length === 0) {
      bar.classList.add('hidden');
      chips.innerHTML = '';
      return;
    }
    bar.classList.remove('hidden');
    chips.innerHTML = '';
    list.forEach((p, idx) => {
      const label = p.split(/[\\/]/).filter(Boolean).pop() || p;
      const chip = document.createElement('span');
      chip.className = 'inline-flex items-center gap-1.5 px-2.5 py-1 rounded-lg bg-cyan-500/10 border border-cyan-500/30 text-xs font-mono-num text-cyan-300';
      chip.title = p;
      chip.innerHTML = `<span>${escapeHtml(label)}</span><button type="button" data-idx="${idx}" class="text-cyan-400/70 hover:text-rose-400 font-bold leading-none cursor-pointer">&times;</button>`;
      chip.querySelector('button').addEventListener('click', () => {
        state.checker.imageDirs.splice(idx, 1);
        renderCheckerImageDirChips();
      });
      chips.appendChild(chip);
    });
  }

  function addCheckerImageDir(rawPath) {
    const cleaned = String(rawPath || '').trim().replace(/^["']|["']$/g, '');
    if (!cleaned) return;
    if (!state.checker.imageDirs.includes(cleaned)) {
      state.checker.imageDirs.push(cleaned);
      renderCheckerImageDirChips();
    }
  }

  async function uploadCheckerFiles(fileList) {
    const files = Array.from(fileList || []).filter((f) => f.name.toLowerCase().endsWith('.txt'));
    if (files.length === 0) {
      showToast('Please select .txt prompt files', 'amber');
      return;
    }
    const fd = new FormData();
    files.forEach((f) => fd.append('files', f));
    try {
      const res = await fetch('/api/checker/upload', { method: 'POST', body: fd });
      const data = await res.json();
      if (!res.ok || !data.ok) throw new Error(data.detail || 'Upload failed');
      (data.files || []).forEach((f) => addCheckerPromptPath(f.path));
      showToast(`Added ${data.files.length} prompt file(s)`, 'success');
    } catch (err) {
      showToast(err.message, 'error');
    }
  }

  function initCheckerPage() {
    $('checker-dup-toggle').addEventListener('click', () => {
      state.checker.checkDuplicates = !state.checker.checkDuplicates;
      setToggleState($('checker-dup-toggle'), state.checker.checkDuplicates);
    });

    $('btn-add-prompt-path').addEventListener('click', () => {
      const inp = $('checker-prompts-path');
      addCheckerPromptPath(inp.value);
      inp.value = '';
    });

    $('checker-prompts-path').addEventListener('keydown', (e) => {
      if (e.key === 'Enter') {
        e.preventDefault();
        const inp = $('checker-prompts-path');
        addCheckerPromptPath(inp.value);
        inp.value = '';
      }
    });

    $('btn-clear-prompt-paths').addEventListener('click', () => {
      state.checker.promptPaths = [];
      renderCheckerPromptChips();
    });

    $('btn-add-image-dir').addEventListener('click', () => {
      const inp = $('checker-images-dir');
      addCheckerImageDir(inp.value);
      inp.value = '';
    });

    $('checker-images-dir').addEventListener('keydown', (e) => {
      if (e.key === 'Enter') {
        e.preventDefault();
        const inp = $('checker-images-dir');
        addCheckerImageDir(inp.value);
        inp.value = '';
      }
    });

    $('btn-clear-image-dirs').addEventListener('click', () => {
      state.checker.imageDirs = [];
      renderCheckerImageDirChips();
    });

    $('checker-file-input').addEventListener('change', (e) => {
      uploadCheckerFiles(e.target.files);
      e.target.value = '';
    });

    const dz = $('checker-dropzone');
    dz.addEventListener('dragover', (e) => {
      e.preventDefault();
      dz.classList.add('border-amber-500/60');
    });
    dz.addEventListener('dragleave', () => dz.classList.remove('border-amber-500/60'));
    dz.addEventListener('drop', (e) => {
      e.preventDefault();
      dz.classList.remove('border-amber-500/60');
      if (e.dataTransfer?.files?.length) {
        uploadCheckerFiles(e.dataTransfer.files);
      }
    });

    document.querySelectorAll('.chk-filter-btn').forEach((btn) => {
      btn.addEventListener('click', () => {
        state.checker.filter = btn.dataset.chkFilter;
        document.querySelectorAll('.chk-filter-btn').forEach((b) => {
          const active = b.dataset.chkFilter === state.checker.filter;
          b.className = active
            ? 'chk-filter-btn px-3 py-1.5 rounded-lg text-xs font-medium bg-amber-500/15 text-amber-400 border border-amber-500/40 cursor-pointer'
            : 'chk-filter-btn px-3 py-1.5 rounded-lg text-xs font-medium bg-[#0B0E14] text-slate-400 border border-[#1E2430] hover:text-white cursor-pointer';
        });
        renderCheckerResults();
      });
    });

    $('btn-run-checker').addEventListener('click', async () => {
      const inp = $('checker-prompts-path');
      if (inp.value.trim()) {
        addCheckerPromptPath(inp.value);
        inp.value = '';
      }
      const imgInp = $('checker-images-dir');
      if (imgInp.value.trim()) {
        addCheckerImageDir(imgInp.value);
        imgInp.value = '';
      }
      if (state.checker.promptPaths.length === 0 || state.checker.imageDirs.length === 0) {
        showToast('Add at least one Prompts file/folder and one Scene Images folder', 'amber');
        return;
      }
      const btn = $('btn-run-checker');
      btn.disabled = true;
      btn.textContent = 'Checking...';
      try {
        const res = await apiJson('/api/checker/run', {
          method: 'POST',
          body: JSON.stringify({
            prompts_path: '',
            prompts_paths: state.checker.promptPaths,
            images_dir: '',
            images_dirs: state.checker.imageDirs,
            expected_ar: $('checker-ar').value,
            min_kb: parseInt($('checker-min-kb').value || '30', 10),
            check_duplicates: state.checker.checkDuplicates,
          }),
        });
        state.checker.result = res;
        renderCheckerResults();
        showToast(
          `Checked ${res.total_expected} scenes: ${res.healthy_count} OK, ${res.flagged_count} flagged`,
          res.flagged_count === 0 ? 'success' : 'amber'
        );
      } catch (err) {
        showToast(err.message, 'error');
      } finally {
        btn.disabled = false;
        btn.textContent = 'Run Scene Check';
      }
    });

    $('btn-copy-retry').addEventListener('click', async () => {
      const txt = state.checker.result?.retry_text || '';
      if (!txt) return;
      try {
        await navigator.clipboard.writeText(txt);
        showToast('Copied RETRY prompts to clipboard', 'success');
      } catch {
        showToast('Clipboard copy failed', 'error');
      }
    });

    $('btn-open-retry-dir').addEventListener('click', async () => {
      const fp = state.checker.result?.retry_file_path;
      if (!fp) return;
      const dir = fp.replace(/[\\/][^\\/]+$/, '');
      try {
        await apiJson('/api/open-folder', {
          method: 'POST',
          body: JSON.stringify({ path: dir }),
        });
      } catch (err) {
        showToast(err.message, 'error');
      }
    });
  }

  // ==================== PAGE 5: VIDEO ANALYZER ====================
  function renderAnalyzePacingChart(cutsPerMin) {
    const canvas = $('analyze-pacing-chart');
    if (!canvas || typeof Chart === 'undefined') return;
    const labels = (cutsPerMin || []).map((_, i) => `Min ${i + 1}`);
    const values = cutsPerMin || [];

    if (!pacingChart) {
      const ctx = canvas.getContext('2d');
      pacingChart = new Chart(ctx, {
        type: 'bar',
        data: {
          labels,
          datasets: [{
            label: 'Cuts / min',
            data: values,
            backgroundColor: values.map((v) => (v >= 15 ? 'rgba(245, 158, 11, 0.85)' : 'rgba(6, 182, 212, 0.65)')),
            borderRadius: 4,
          }],
        },
        options: {
          responsive: true,
          maintainAspectRatio: false,
          animation: false,
          plugins: { legend: { display: false } },
          scales: {
            x: { grid: { display: false }, ticks: { color: '#64748B', font: { size: 10 } } },
            y: { beginAtZero: true, grid: { color: 'rgba(30,36,48,0.6)' }, ticks: { color: '#64748B', font: { size: 10 } } },
          },
        },
      });
    } else {
      pacingChart.data.labels = labels;
      pacingChart.data.datasets[0].data = values;
      pacingChart.data.datasets[0].backgroundColor = values.map((v) => (v >= 15 ? 'rgba(245, 158, 11, 0.85)' : 'rgba(6, 182, 212, 0.65)'));
      pacingChart.update('none');
    }
  }

  function renderAnalyzeResults() {
    const data = state.analyze.result;
    const grid = $('analyze-scenes-grid');
    if (!data || !Array.isArray(data.scenes)) return;

    $('an-kpi-total').textContent = String(data.total_scenes ?? 0);
    $('an-kpi-avg').textContent = `${data.avg_shot_sec ?? 0}s`;
    $('an-kpi-fight').textContent = String(data.fight_scenes ?? 0);
    $('an-kpi-calm').textContent = String(data.calm_scenes ?? 0);
    $('an-meta-sub').textContent = `${data.video_name} • ${data.width}x${data.height} @ ${data.fps}fps • Median ${data.median_shot_sec}s • Grid: scene_grid_all.jpg`;
    $('btn-an-open-dir').disabled = !data.output_dir;
    $('btn-an-export-txt').disabled = !data.scenes.length;
    $('btn-an-export-json').disabled = !data.scenes.length;

    renderAnalyzePacingChart(data.cuts_per_min || []);

    const filter = state.analyze.filter;
    const filtered = data.scenes.filter((s) => (filter === 'all' ? true : s.pacing === filter));
    if (filtered.length === 0) {
      grid.innerHTML = `<div class="col-span-full bg-[#131823] border border-[#1E2430] rounded-xl p-8 text-center text-sm text-slate-400">No scenes match this pacing filter.</div>`;
      return;
    }

    grid.innerHTML = '';
    filtered.forEach((sc) => {
      const isFight = sc.pacing === 'FIGHT';
      const isCalm = sc.pacing === 'CALM';
      const borderCls = isFight ? 'border-amber-500/45' : isCalm ? 'border-emerald-500/40' : 'border-[#1E2430]';
      const badgeCls = isFight
        ? 'bg-amber-500/15 text-amber-400 border-amber-500/35'
        : isCalm
        ? 'bg-emerald-500/15 text-emerald-400 border-emerald-500/35'
        : 'bg-slate-700/30 text-slate-300 border-slate-600/40';

      const card = document.createElement('div');
      card.className = `bg-[#131823] border ${borderCls} rounded-xl overflow-hidden flex flex-col transition hover:border-[#283142]`;
      card.innerHTML = `
        <div class="relative aspect-video bg-[#0B0E14]">
          <img src="/api/browse?path=${encodeURIComponent(sc.thumb_path)}&thumbnail=1" alt="Scene ${sc.index}" class="w-full h-full object-cover" loading="lazy" />
          <span class="absolute top-2 left-2 px-2 py-0.5 rounded bg-black/75 text-[10px] font-mono-num text-white font-semibold">#${String(sc.index).padStart(2, '0')} • ${formatTimestamp(sc.start)}</span>
          <span class="absolute top-2 right-2 px-2 py-0.5 rounded border text-[10px] font-semibold ${badgeCls}">${escapeHtml(sc.pacing)}</span>
          <span class="absolute bottom-2 right-2 px-1.5 py-0.5 rounded bg-black/75 text-[10px] font-mono-num text-cyan-300">${sc.duration}s</span>
        </div>
        <div class="p-3 text-xs text-slate-300 leading-relaxed flex-1">
          ${sc.transcript ? escapeHtml(sc.transcript) : '<span class="text-slate-600 italic">No spoken dialogue in this cut</span>'}
        </div>
      `;
      grid.appendChild(card);
    });
  }

  function initAnalyzePage() {
    $('analyze-sync-toggle').addEventListener('click', () => {
      state.analyze.syncAudio = !state.analyze.syncAudio;
      setToggleState($('analyze-sync-toggle'), state.analyze.syncAudio);
    });

    document.querySelectorAll('.an-filter-btn').forEach((btn) => {
      btn.addEventListener('click', () => {
        state.analyze.filter = btn.dataset.anFilter;
        document.querySelectorAll('.an-filter-btn').forEach((b) => {
          const active = b.dataset.anFilter === state.analyze.filter;
          b.className = active
            ? 'an-filter-btn px-3 py-1.5 rounded-lg text-xs font-medium bg-amber-500/15 text-amber-400 border border-amber-500/40 cursor-pointer'
            : 'an-filter-btn px-3 py-1.5 rounded-lg text-xs font-medium bg-[#0B0E14] text-slate-400 border border-[#1E2430] hover:text-white cursor-pointer';
        });
        renderAnalyzeResults();
      });
    });

    let analyzePollTimer = null;

    const setAnalyzeRunningUI = (running, keepCard = false) => {
      const btn = $('btn-run-analyze');
      const stopBtn = $('btn-stop-analyze');
      const card = $('analyze-progress-card');
      btn.disabled = running;
      btn.textContent = running ? 'Analyzing...' : 'Analyze Video';
      stopBtn.classList.toggle('hidden', !running);
      if (running || keepCard) {
        card.classList.remove('hidden');
      } else {
        card.classList.add('hidden');
      }
    };

    const pollAnalyzeStatus = async () => {
      try {
        const st = await apiJson('/api/analyze/status');
        $('analyze-progress-stage').textContent = st.stage || 'Working...';
        const pct = Math.max(0, Math.min(100, Number(st.progress || 0)));
        $('analyze-progress-pct').textContent = `${pct.toFixed(0)}%`;
        $('analyze-progress-bar').style.width = `${pct}%`;

        if (st.status === 'COMPLETED' && st.result) {
          clearInterval(analyzePollTimer);
          analyzePollTimer = null;
          setAnalyzeRunningUI(false, true);
          state.analyze.result = st.result;
          renderAnalyzeResults();
          showToast(`Analyzed ${st.result.total_scenes} scenes (${st.result.fight_scenes} FIGHT, ${st.result.calm_scenes} CALM)`, 'success');
        } else if (st.status === 'ERROR') {
          clearInterval(analyzePollTimer);
          analyzePollTimer = null;
          setAnalyzeRunningUI(false);
          showToast(st.error || 'Analysis failed', 'error');
        } else if (st.status === 'STOPPED') {
          clearInterval(analyzePollTimer);
          analyzePollTimer = null;
          setAnalyzeRunningUI(false);
          showToast('Video analysis stopped', 'amber');
        }
      } catch {
        // ignore transient poll errors
      }
    };

    $('btn-clear-analyze').addEventListener('click', () => {
      if (analyzePollTimer) {
        clearInterval(analyzePollTimer);
        analyzePollTimer = null;
      }
      state.analyze.result = null;
      state.analyze.filter = 'all';
      $('analyze-video-path').value = '';
      $('analyze-start').value = '00:00';
      $('analyze-end').value = '';
      setAnalyzeRunningUI(false, false);
      $('an-kpi-total').textContent = '--';
      $('an-kpi-avg').textContent = '--';
      $('an-kpi-fight').textContent = '--';
      $('an-kpi-calm').textContent = '--';
      $('an-meta-sub').textContent = 'Analyze a video to see pacing curve & scene grid';
      $('btn-an-open-dir').disabled = true;
      $('btn-an-export-txt').disabled = true;
      $('btn-an-export-json').disabled = true;
      if (pacingChart) {
        pacingChart.data.labels = [];
        pacingChart.data.datasets[0].data = [];
        pacingChart.update('none');
      }
      $('analyze-scenes-grid').innerHTML = `<div class="col-span-full bg-[#131823] border border-[#1E2430] rounded-xl p-8 text-center text-sm text-slate-500">Enter a video path above and click <span class="text-amber-400 font-medium">Analyze Video</span> to build the full scene grid synced to story audio.</div>`;
      showToast('Cleared analyzer for a new video', 'info');
    });

    // Shared File / Folder Browser Modal
    let browseParentPath = '';
    let browseCurrentDir = '';
    let browseOpts = { kind: 'video', allowFolderSelect: false, onSelect: null };

    const loadBrowseDir = async (dirPath) => {
      const listEl = $('browse-entries-list');
      listEl.innerHTML = '<div class="p-4 text-xs text-slate-400">Loading...</div>';
      try {
        const data = await apiJson(`/api/browse?path=${encodeURIComponent(dirPath || '')}&kind=${encodeURIComponent(browseOpts.kind || 'all')}`);
        browseCurrentDir = data.path || '';
        $('browse-current-path').textContent = browseCurrentDir;
        browseParentPath = data.parent || '';
        listEl.innerHTML = '';
        if (!data.entries || data.entries.length === 0) {
          listEl.innerHTML = '<div class="p-4 text-xs text-slate-500">No matching files or folders here.</div>';
          return;
        }
        data.entries.forEach((ent) => {
          const row = document.createElement('button');
          row.type = 'button';
          row.className = 'w-full text-left px-3 py-2 rounded-lg hover:bg-[#131823] border border-transparent hover:border-[#283142] flex items-center justify-between gap-3 text-xs cursor-pointer';
          const icon = ent.is_dir ? '📁' : (browseOpts.kind === 'video' ? '🎬' : '📄');
          const sizeTxt = ent.is_dir ? 'Folder' : `${(ent.size / 1024).toFixed(1)} KB`;
          row.innerHTML = `<span class="flex items-center gap-2.5 min-w-0"><span class="shrink-0">${icon}</span><span class="truncate text-slate-200 font-mono-num">${escapeHtml(ent.name)}</span></span><span class="text-[11px] text-slate-500 font-mono-num shrink-0">${sizeTxt}</span>`;
          row.addEventListener('click', () => {
            if (ent.is_dir) {
              loadBrowseDir(ent.path);
            } else if (browseOpts.onSelect) {
              browseOpts.onSelect(ent.path, ent.name, false);
              $('modal-browse-video').classList.add('hidden');
            }
          });
          listEl.appendChild(row);
        });
      } catch (err) {
        listEl.innerHTML = `<div class="p-4 text-xs text-rose-400">${escapeHtml(err.message)}</div>`;
      }
    };

    window._openStudioBrowser = (opts) => {
      browseOpts = opts;
      $('browse-modal-title').textContent = opts.title || 'Browse Files';
      $('btn-browse-select-folder').classList.toggle('hidden', !opts.allowFolderSelect);
      $('modal-browse-video').classList.remove('hidden');
      loadBrowseDir(opts.initialPath || '');
    };

    $('btn-browse-select-folder').addEventListener('click', () => {
      if (browseCurrentDir && browseOpts.onSelect) {
        browseOpts.onSelect(browseCurrentDir, browseCurrentDir.split(/[\\/]/).pop(), true);
        $('modal-browse-video').classList.add('hidden');
      }
    });

    $('btn-browse-video').addEventListener('click', () => {
      window._openStudioBrowser({
        title: 'Choose Reference / Story Video',
        kind: 'video',
        allowFolderSelect: false,
        initialPath: $('analyze-video-path').value.trim(),
        onSelect: (p, name) => {
          $('analyze-video-path').value = p;
          showToast(`Selected: ${name}`, 'success');
        },
      });
    });
    $('btn-close-browse').addEventListener('click', () => $('modal-browse-video').classList.add('hidden'));
    $('btn-browse-up').addEventListener('click', () => {
      if (browseParentPath) loadBrowseDir(browseParentPath);
    });

    $('btn-load-analyze').addEventListener('click', async () => {
      const p = $('analyze-video-path').value.trim();
      if (!p) {
        showToast('Enter video path, _analysis folder, or video_analysis.json path', 'amber');
        return;
      }
      try {
        const res = await apiJson('/api/analyze/load', {
          method: 'POST',
          body: JSON.stringify({ path: p }),
        });
        state.analyze.result = res;
        renderAnalyzeResults();
        showToast(`Loaded saved analysis: ${res.total_scenes} scenes`, 'success');
      } catch (err) {
        showToast(err.message, 'error');
      }
    });

    $('btn-stop-analyze').addEventListener('click', async () => {
      try {
        await apiJson('/api/analyze/stop', { method: 'POST' });
        $('analyze-progress-stage').textContent = 'Stopping...';
      } catch (err) {
        showToast(err.message, 'error');
      }
    });

    $('btn-run-analyze').addEventListener('click', async () => {
      const videoPath = $('analyze-video-path').value.trim();
      if (!videoPath) {
        showToast('Enter a Reference / Story Video path', 'amber');
        return;
      }
      setAnalyzeRunningUI(true);
      $('analyze-progress-stage').textContent = 'Starting video analysis...';
      $('analyze-progress-pct').textContent = '1%';
      $('analyze-progress-bar').style.width = '1%';
      try {
        const startSec = parseTimestampInput($('analyze-start').value) ?? 0.0;
        const endRaw = $('analyze-end').value.trim();
        const endSec = endRaw ? parseTimestampInput(endRaw) : null;
        await apiJson('/api/analyze/run', {
          method: 'POST',
          body: JSON.stringify({
            video_path: videoPath,
            threshold: parseFloat($('analyze-threshold').value || '0.28'),
            sync_audio: state.analyze.syncAudio,
            model_size: $('analyze-model-select')?.value || 'tiny',
            start_sec: startSec,
            end_sec: endSec,
          }),
        });
        if (analyzePollTimer) clearInterval(analyzePollTimer);
        analyzePollTimer = setInterval(pollAnalyzeStatus, 1200);
        pollAnalyzeStatus();
      } catch (err) {
        setAnalyzeRunningUI(false);
        showToast(err.message, 'error');
      }
    });

    $('btn-an-open-dir').addEventListener('click', async () => {
      const dir = state.analyze.result?.output_dir;
      if (!dir) return;
      try {
        await apiJson('/api/open-folder', {
          method: 'POST',
          body: JSON.stringify({ path: dir }),
        });
      } catch (err) {
        showToast(err.message, 'error');
      }
    });

    const downloadBlob = (content, filename, mime) => {
      const blob = new Blob([content], { type: mime });
      const url = URL.createObjectURL(blob);
      const a = document.createElement('a');
      a.href = url;
      a.download = filename;
      document.body.appendChild(a);
      a.click();
      a.remove();
      URL.revokeObjectURL(url);
    };

    $('btn-an-export-txt').addEventListener('click', () => {
      const d = state.analyze.result;
      if (!d || !d.scenes?.length) return;
      const lines = [
        `VIDEO ANALYSIS: ${d.video_name}`,
        `Total Scenes: ${d.total_scenes} | Avg Shot: ${d.avg_shot_sec}s | Fight: ${d.fight_scenes} | Calm: ${d.calm_scenes}`,
        '',
      ];
      d.scenes.forEach((sc) => {
        lines.push(`=== Scene #${String(sc.index).padStart(2, '0')} | ${formatTimestamp(sc.start)} -> ${formatTimestamp(sc.end)} (${sc.duration}s) | ${sc.pacing} ===`);
        lines.push(sc.transcript || '(no spoken audio)');
        lines.push('');
      });
      const base = (d.video_name || 'video').replace(/\.[^.]+$/, '');
      downloadBlob(lines.join('\n'), `${base}_scenes_audio.txt`, 'text/plain;charset=utf-8');
      showToast('Exported scenes + audio .TXT', 'success');
    });

    $('btn-an-export-json').addEventListener('click', () => {
      const d = state.analyze.result;
      if (!d || !d.scenes?.length) return;
      const base = (d.video_name || 'video').replace(/\.[^.]+$/, '');
      downloadBlob(JSON.stringify(d, null, 2), `${base}_analysis.json`, 'application/json;charset=utf-8');
      showToast('Exported analysis .JSON', 'success');
    });
  }

  // ==================== PAGE 6: SAVED PROFILES ====================
  async function fetchSavedProfiles() {
    const grid = $('profiles-grid');
    if (!grid) return;
    try {
      const data = await apiJson('/api/analyze/profiles');
      const list = data.profiles || [];
      if (list.length === 0) {
        grid.innerHTML = `<div class="col-span-full bg-[#131823] border border-[#1E2430] rounded-xl p-8 text-center text-sm text-slate-400">No saved video analyses found yet. Run an analysis in <span class="text-amber-400 font-medium">5. Video Analyzer</span> first.</div>`;
        return;
      }

      grid.innerHTML = '';
      list.forEach((prof) => {
        const card = document.createElement('div');
        card.className = 'bg-[#131823] border border-[#1E2430] hover:border-amber-500/45 rounded-xl overflow-hidden flex flex-col transition';
        const thumbHtml = prof.thumb_path
          ? `<img src="/api/browse?path=${encodeURIComponent(prof.thumb_path)}&thumbnail=1" alt="${escapeHtml(prof.video_name)}" class="w-full h-36 object-cover bg-[#0B0E14]" />`
          : `<div class="w-full h-36 bg-[#0B0E14] flex items-center justify-center text-xs text-slate-500">No preview</div>`;

        card.innerHTML = `
          <div class="relative">
            ${thumbHtml}
            <span class="absolute top-2.5 right-2.5 px-2 py-0.5 rounded bg-black/80 text-[10px] font-mono-num text-cyan-300">${formatDuration(prof.duration)}</span>
          </div>
          <div class="p-4 flex-1 flex flex-col justify-between gap-3">
            <div>
              <h3 class="text-sm font-semibold text-white line-clamp-2" title="${escapeHtml(prof.video_name)}">${escapeHtml(prof.video_name)}</h3>
              <div class="mt-2 flex flex-wrap gap-2 text-[11px] font-mono-num">
                <span class="px-2 py-0.5 rounded bg-[#0B0E14] border border-[#1E2430] text-slate-200">${prof.total_scenes} scenes</span>
                <span class="px-2 py-0.5 rounded bg-[#0B0E14] border border-[#1E2430] text-cyan-400">${prof.avg_shot_sec}s avg</span>
                <span class="px-2 py-0.5 rounded bg-amber-500/10 border border-amber-500/30 text-amber-400">${prof.fight_scenes} FIGHT</span>
                <span class="px-2 py-0.5 rounded bg-emerald-500/10 border border-emerald-500/30 text-emerald-400">${prof.calm_scenes} CALM</span>
              </div>
            </div>
            <div class="flex items-center gap-2 pt-2 border-t border-[#1E2430]">
              <button type="button" class="btn-open-profile flex-1 px-3 py-2 rounded-lg bg-[#F59E0B] hover:bg-[#D97706] text-[#0B0E14] text-xs font-semibold cursor-pointer">Open Profile</button>
              <button type="button" class="btn-folder-profile px-3 py-2 rounded-lg bg-[#0B0E14] hover:bg-[#192030] border border-[#283142] text-xs text-slate-300 cursor-pointer">Folder</button>
            </div>
          </div>
        `;

        card.querySelector('.btn-open-profile').addEventListener('click', async () => {
          try {
            const res = await apiJson('/api/analyze/load', {
              method: 'POST',
              body: JSON.stringify({ path: prof.json_path }),
            });
            state.analyze.result = res;
            $('analyze-video-path').value = res.video_path || prof.json_path;
            navigateTo('analyze');
            renderAnalyzeResults();
            showToast(`Opened profile: ${prof.video_name}`, 'success');
          } catch (err) {
            showToast(err.message, 'error');
          }
        });

        card.querySelector('.btn-folder-profile').addEventListener('click', async () => {
          try {
            await apiJson('/api/open-folder', {
              method: 'POST',
              body: JSON.stringify({ path: prof.output_dir }),
            });
          } catch (err) {
            showToast(err.message, 'error');
          }
        });

        grid.appendChild(card);
      });
    } catch (err) {
      grid.innerHTML = `<div class="col-span-full bg-[#131823] border border-rose-500/40 rounded-xl p-6 text-sm text-rose-300">${escapeHtml(err.message)}</div>`;
    }
  }

  function initProfilesPage() {
    $('btn-refresh-profiles').addEventListener('click', fetchSavedProfiles);
  }

  // ==================== PAGE 7: IMAGE ARRANGER ====================
  function renderArrangeChips(barId, chipsId, countId, list, colorCls, onRemove) {
    const bar = $(barId);
    const chips = $(chipsId);
    $(countId).textContent = String(list.length);
    if (list.length === 0) {
      bar.classList.add('hidden');
      chips.innerHTML = '';
      return;
    }
    bar.classList.remove('hidden');
    chips.innerHTML = '';
    list.forEach((p, idx) => {
      const label = p.split(/[\\/]/).filter(Boolean).pop() || p;
      const chip = document.createElement('span');
      chip.className = `inline-flex items-center gap-1.5 px-2.5 py-1 rounded-lg border text-xs font-mono-num ${colorCls}`;
      chip.title = p;
      chip.innerHTML = `<span>${escapeHtml(label)}</span><button type="button" class="hover:text-rose-400 font-bold leading-none cursor-pointer">&times;</button>`;
      chip.querySelector('button').addEventListener('click', () => onRemove(idx));
      chips.appendChild(chip);
    });
  }

  function addArrangePrompt(raw) {
    const cleaned = String(raw || '').trim().replace(/^["']|["']$/g, '');
    if (!cleaned || state.arrange.promptPaths.includes(cleaned)) return;
    state.arrange.promptPaths.push(cleaned);
    renderArrangeChips('arrange-files-bar', 'arrange-files-chips', 'arrange-files-count', state.arrange.promptPaths, 'bg-amber-500/10 border-amber-500/30 text-amber-300', (i) => {
      state.arrange.promptPaths.splice(i, 1);
      addArrangePrompt('');
      renderArrangeChips('arrange-files-bar', 'arrange-files-chips', 'arrange-files-count', state.arrange.promptPaths, 'bg-amber-500/10 border-amber-500/30 text-amber-300', arguments.callee);
    });
  }

  function addArrangeImageDir(raw) {
    const cleaned = String(raw || '').trim().replace(/^["']|["']$/g, '');
    if (!cleaned || state.arrange.imageDirs.includes(cleaned)) return;
    state.arrange.imageDirs.push(cleaned);
    if (!$('arrange-output-dir').value.trim()) {
      const parent = cleaned.replace(/[\\/][^\\/]+$/, '');
      if (parent) $('arrange-output-dir').value = `${parent}\\arranged_scenes`;
    }
    renderArrangeChips('arrange-imgdirs-bar', 'arrange-imgdirs-chips', 'arrange-imgdirs-count', state.arrange.imageDirs, 'bg-cyan-500/10 border-cyan-500/30 text-cyan-300', (i) => {
      state.arrange.imageDirs.splice(i, 1);
      renderArrangeChips('arrange-imgdirs-bar', 'arrange-imgdirs-chips', 'arrange-imgdirs-count', state.arrange.imageDirs, 'bg-cyan-500/10 border-cyan-500/30 text-cyan-300', arguments.callee);
    });
  }

  function renderArrangeResults() {
    const data = state.arrange.result;
    const grid = $('arrange-results-grid');
    if (!data) return;

    $('arr-kpi-total').textContent = String(data.total_expected ?? 0);
    $('arr-kpi-ok').textContent = String(data.arranged_count ?? 0);
    $('arr-kpi-miss').textContent = String(data.missing_count ?? 0);
    $('arr-out-label').textContent = data.output_dir ? `Arranged in: ${data.output_dir}` : 'Ready';
    $('btn-arr-open-dir').disabled = !data.output_dir;
    $('btn-arr-send-whisper').disabled = !(data.arranged_count > 0);

    const items = data.items || [];
    if (items.length === 0) {
      grid.innerHTML = `<div class="col-span-full bg-[#131823] border border-[#1E2430] rounded-xl p-8 text-center text-sm text-slate-400">No matching images were arranged.</div>`;
      return;
    }

    grid.innerHTML = '';
    items.forEach((it) => {
      const card = document.createElement('div');
      card.className = 'bg-[#131823] border border-[#1E2430] rounded-xl overflow-hidden flex flex-col';
      card.innerHTML = `
        <div class="relative aspect-[9/12] bg-[#0B0E14]">
          <img src="/api/browse?path=${encodeURIComponent(it.arranged_path)}&thumbnail=1" alt="${escapeHtml(it.arranged_name)}" class="w-full h-full object-cover" loading="lazy" />
          <span class="absolute top-1.5 left-1.5 px-1.5 py-0.5 rounded bg-black/80 text-[10px] font-mono-num text-amber-400 font-semibold">#${String(it.seq).padStart(3, '0')}</span>
          <span class="absolute bottom-1.5 right-1.5 px-1.5 py-0.5 rounded bg-black/80 text-[10px] font-mono-num text-cyan-300">#${escapeHtml(it.tag)}</span>
        </div>
        <div class="p-2 text-[10px] font-mono-num text-slate-300 truncate" title="${escapeHtml(it.arranged_name)}">${escapeHtml(it.arranged_name)}</div>
      `;
      grid.appendChild(card);
    });
  }

  function initArrangePage() {
    $('arrange-copy-toggle').addEventListener('click', () => {
      state.arrange.copyMode = !state.arrange.copyMode;
      setToggleState($('arrange-copy-toggle'), state.arrange.copyMode);
    });

    $('btn-arr-browse-prompts').addEventListener('click', () => {
      window._openStudioBrowser({
        title: 'Choose Prompt .TXT File or Folder',
        kind: 'txt',
        allowFolderSelect: true,
        initialPath: $('arrange-prompts-path').value.trim(),
        onSelect: (p, name) => {
          addArrangePrompt(p);
          showToast(`Added prompt source: ${name}`, 'success');
        },
      });
    });

    $('btn-arr-browse-imgdir').addEventListener('click', () => {
      window._openStudioBrowser({
        title: 'Choose Scene Images Folder (Click "Use This Folder")',
        kind: 'images',
        allowFolderSelect: true,
        initialPath: $('arrange-images-dir').value.trim(),
        onSelect: (p, name) => {
          addArrangeImageDir(p);
          showToast(`Added image folder: ${name}`, 'success');
        },
      });
    });

    $('btn-arr-browse-out').addEventListener('click', () => {
      window._openStudioBrowser({
        title: 'Choose Output Folder (Click "Use This Folder")',
        kind: 'all',
        allowFolderSelect: true,
        initialPath: $('arrange-output-dir').value.trim(),
        onSelect: (p) => {
          $('arrange-output-dir').value = p;
        },
      });
    });

    const arrDz = $('arrange-dropzone');
    arrDz.addEventListener('dragover', (e) => { e.preventDefault(); arrDz.classList.add('border-amber-500/60'); });
    arrDz.addEventListener('dragleave', () => arrDz.classList.remove('border-amber-500/60'));
    arrDz.addEventListener('drop', async (e) => {
      e.preventDefault();
      arrDz.classList.remove('border-amber-500/60');
      const files = Array.from(e.dataTransfer?.files || []).filter((f) => f.name.toLowerCase().endsWith('.txt'));
      if (!files.length) return;
      const fd = new FormData();
      files.forEach((f) => fd.append('files', f));
      try {
        const res = await fetch('/api/checker/upload', { method: 'POST', body: fd });
        const data = await res.json();
        if (!res.ok || !data.ok) throw new Error(data.detail || 'Upload failed');
        (data.files || []).forEach((f) => addArrangePrompt(f.path));
        showToast(`Added ${data.files.length} prompt file(s)`, 'success');
      } catch (err) {
        showToast(err.message, 'error');
      }
    });

    $('btn-arr-add-prompt').addEventListener('click', () => {
      const inp = $('arrange-prompts-path');
      addArrangePrompt(inp.value);
      inp.value = '';
    });
    $('arrange-prompts-path').addEventListener('keydown', (e) => {
      if (e.key === 'Enter') {
        e.preventDefault();
        addArrangePrompt(e.target.value);
        e.target.value = '';
      }
    });
    $('btn-arr-clear-prompts').addEventListener('click', () => {
      state.arrange.promptPaths = [];
      renderArrangeChips('arrange-files-bar', 'arrange-files-chips', 'arrange-files-count', [], '', () => {});
    });

    $('btn-arr-add-imgdir').addEventListener('click', () => {
      const inp = $('arrange-images-dir');
      addArrangeImageDir(inp.value);
      inp.value = '';
    });
    $('arrange-images-dir').addEventListener('keydown', (e) => {
      if (e.key === 'Enter') {
        e.preventDefault();
        addArrangeImageDir(e.target.value);
        e.target.value = '';
      }
    });
    $('btn-arr-clear-imgdirs').addEventListener('click', () => {
      state.arrange.imageDirs = [];
      renderArrangeChips('arrange-imgdirs-bar', 'arrange-imgdirs-chips', 'arrange-imgdirs-count', [], '', () => {});
    });

    $('arrange-file-input').addEventListener('change', async (e) => {
      const files = Array.from(e.target.files || []).filter((f) => f.name.toLowerCase().endsWith('.txt'));
      if (!files.length) return;
      const fd = new FormData();
      files.forEach((f) => fd.append('files', f));
      try {
        const res = await fetch('/api/checker/upload', { method: 'POST', body: fd });
        const data = await res.json();
        if (!res.ok || !data.ok) throw new Error(data.detail || 'Upload failed');
        (data.files || []).forEach((f) => addArrangePrompt(f.path));
        showToast(`Added ${data.files.length} prompt file(s)`, 'success');
      } catch (err) {
        showToast(err.message, 'error');
      }
      e.target.value = '';
    });

    $('btn-run-arrange').addEventListener('click', async () => {
      const pInp = $('arrange-prompts-path');
      if (pInp.value.trim()) { addArrangePrompt(pInp.value); pInp.value = ''; }
      const iInp = $('arrange-images-dir');
      if (iInp.value.trim()) { addArrangeImageDir(iInp.value); iInp.value = ''; }

      if (state.arrange.promptPaths.length === 0 || state.arrange.imageDirs.length === 0) {
        showToast('Add at least one Prompt file and one Scene Images folder', 'amber');
        return;
      }
      const btn = $('btn-run-arrange');
      btn.disabled = true;
      btn.textContent = 'Arranging...';
      try {
        const res = await apiJson('/api/arrange/run', {
          method: 'POST',
          body: JSON.stringify({
            prompts_paths: state.arrange.promptPaths,
            images_dirs: state.arrange.imageDirs,
            output_dir: $('arrange-output-dir').value.trim(),
            sort_mode: $('arrange-sort-mode').value,
            copy_mode: state.arrange.copyMode,
          }),
        });
        state.arrange.result = res;
        renderArrangeResults();
        showToast(`Arranged ${res.arranged_count} scenes (${res.missing_count} missing)`, res.missing_count === 0 ? 'success' : 'amber');
      } catch (err) {
        showToast(err.message, 'error');
      } finally {
        btn.disabled = false;
        btn.textContent = 'Arrange Images';
      }
    });

    $('btn-arr-open-dir').addEventListener('click', async () => {
      const dir = state.arrange.result?.output_dir;
      if (!dir) return;
      try {
        await apiJson('/api/open-folder', { method: 'POST', body: JSON.stringify({ path: dir }) });
      } catch (err) {
        showToast(err.message, 'error');
      }
    });

    $('btn-arr-send-whisper').addEventListener('click', () => {
      const dir = state.arrange.result?.output_dir;
      if (!dir) return;
      addWhisperImageDir(dir);
      navigateTo('whisper');
      showToast('Arranged folder sent to Whisper Sync!', 'success');
    });
  }

  // ==================== BOOT ====================
  document.addEventListener('DOMContentLoaded', () => {
    initWhisperPage();
    initRenderPage();
    initQueuePage();
    initCheckerPage();
    initAnalyzePage();
    initProfilesPage();
    initArrangePage();
    initRouter();
    initTelemetryWebSocket();
    fetchRenderStatus();
  });
})();
