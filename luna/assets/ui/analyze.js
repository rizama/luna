/* Analyze & Curate (P0) - standalone page logic. No framework, DOM-safe text rendering. */
(function () {
  'use strict';

  var THEME_KEY = 'luna_ui_theme';
  var NAV_LAYOUT_KEY = 'luna_nav_layout';
  var FRAMING_KEY = 'luna_analyze_framing_v1';
  var FRAMING_MODES = {
    center: { label: 'Center Crop', use_face_detect: false, framing_mode: 'auto' },
    face_track: { label: 'Face Track', use_face_detect: true, framing_mode: 'auto' },
    dual_face: { label: 'Dual Split (2 pembicara)', use_face_detect: true, framing_mode: 'dual_face' },
    gaming: { label: 'Gaming Split', use_face_detect: true, framing_mode: 'gaming' }
  };
  var MAX_UPLOAD_BYTES = 2 * 1024 * 1024 * 1024;
  var MAX_TRANSCRIPT_BYTES = 5 * 1024 * 1024;

  function $(id) {
    return document.getElementById(id);
  }

  function el(tag, options) {
    var node = document.createElement(tag);
    var opts = options || {};
    if (opts.className) node.className = opts.className;
    if (opts.text !== undefined) node.textContent = String(opts.text);
    if (opts.attrs) {
      Object.keys(opts.attrs).forEach(function (key) {
        var value = opts.attrs[key];
        if (value !== null && value !== undefined) node.setAttribute(key, String(value));
      });
    }
    return node;
  }

  var state = {
    analysis: null,
    selectedOrder: [],
    renderMode: 'individual',
    preferredFraming: 'center',
    transcript: null,
    filters: { search: '', score: 'all', sort: 'virality', markedOnly: false },
    playhead: 0,
    heatmapDuration: 0,
    jobPoll: null,
    jobId: null,
    renderPoll: null,
    upload: null,
    trim: null,
    historyQuery: ''
  };

  /* ---------------- helpers ---------------- */

  function pad2(value) {
    return String(Math.floor(value)).padStart(2, '0');
  }

  function fmtTs(seconds) {
    var total = Math.max(0, Math.floor(Number(seconds) || 0));
    var hours = Math.floor(total / 3600);
    var minutes = Math.floor((total % 3600) / 60);
    var secs = total % 60;
    return hours > 0 ? hours + ':' + pad2(minutes) + ':' + pad2(secs) : pad2(minutes) + ':' + pad2(secs);
  }

  function fmtDuration(seconds) {
    var total = Math.max(0, Math.round(Number(seconds) || 0));
    var hours = Math.floor(total / 3600);
    var minutes = Math.floor((total % 3600) / 60);
    var secs = total % 60;
    if (hours > 0) return hours + 'h ' + pad2(minutes) + 'm ' + pad2(secs) + 's';
    if (minutes > 0) return minutes + 'm ' + pad2(secs) + 's';
    return secs + 's';
  }

  function fmtDate(value) {
    if (!value) return '';
    var date = new Date(value);
    if (isNaN(date.getTime())) return String(value);
    return date.toLocaleString();
  }

  function clamp(value, min, max) {
    return Math.min(max, Math.max(min, value));
  }

  function parseTimeInput(raw) {
    var value = String(raw === null || raw === undefined ? '' : raw).trim();
    if (!value) return null;
    var parts = value.split(':');
    if (parts.length > 3) return NaN;
    var total = 0;
    for (var index = 0; index < parts.length; index += 1) {
      var part = parts[index];
      if (!/^\d+(\.\d+)?$/.test(part)) return NaN;
      var number = Number(part);
      if (index > 0 && number >= 60) return NaN;
      total = total * 60 + number;
    }
    return total;
  }

  function readRange() {
    var start = parseTimeInput($('anRangeStart').value);
    var end = parseTimeInput($('anRangeEnd').value);
    if (Number.isNaN(start)) throw new Error('Range start must be MM:SS, HH:MM:SS, or seconds.');
    if (Number.isNaN(end)) throw new Error('Range end must be MM:SS, HH:MM:SS, or seconds.');
    if (start !== null && end !== null && end - start < 15) {
      throw new Error('The selected range must be at least 15 seconds.');
    }
    return { start: start, end: end };
  }

  function toast(message, tone) {
    var node = $('anToast');
    node.textContent = message;
    node.hidden = false;
    node.setAttribute('data-tone', tone === 'error' ? 'error' : 'info');
    clearTimeout(toast._timer);
    toast._timer = setTimeout(function () {
      node.hidden = true;
    }, 4200);
  }

  async function api(path, options) {
    var response = await fetch(path, options);
    var contentType = response.headers.get('content-type') || '';
    var body = null;
    if (contentType.indexOf('application/json') !== -1) {
      body = await response.json().catch(function () {
        return null;
      });
    } else {
      body = await response.text().catch(function () {
        return '';
      });
    }
    if (!response.ok) {
      var detail = body && typeof body === 'object' ? body.detail || body.error : body;
      throw new Error(typeof detail === 'string' && detail ? detail : 'Request failed (' + response.status + ')');
    }
    return body;
  }

  async function copyText(text) {
    if (navigator.clipboard && navigator.clipboard.writeText) {
      try {
        await navigator.clipboard.writeText(text);
        return;
      } catch (_) {
        /* fall through */
      }
    }
    var area = document.createElement('textarea');
    area.value = text;
    area.setAttribute('readonly', 'readonly');
    area.style.position = 'fixed';
    area.style.opacity = '0';
    document.body.appendChild(area);
    area.select();
    var ok = false;
    try {
      ok = document.execCommand('copy');
    } catch (_) {
      ok = false;
    }
    area.remove();
    if (!ok) throw new Error('Clipboard is not available in this browser.');
  }

  /* ---------------- theme ---------------- */

  function currentTheme() {
    return document.documentElement.getAttribute('data-theme') === 'light' ? 'light' : 'dark';
  }

  function syncThemeUI() {
    var isLight = currentTheme() === 'light';
    var row = $('sbThemeRow');
    if (row) row.setAttribute('data-tooltip', isLight ? 'Theme: Light' : 'Theme: Dark');
    var iconBtn = $('sbThemeIconBtn');
    if (iconBtn) iconBtn.setAttribute('aria-label', isLight ? 'Switch to Dark mode' : 'Switch to Light mode');
    var darkBtn = $('sbThemeDarkBtn');
    if (darkBtn) {
      darkBtn.classList.toggle('is-active', !isLight);
      darkBtn.setAttribute('aria-pressed', !isLight ? 'true' : 'false');
    }
    var lightBtn = $('sbThemeLightBtn');
    if (lightBtn) {
      lightBtn.classList.toggle('is-active', isLight);
      lightBtn.setAttribute('aria-pressed', isLight ? 'true' : 'false');
    }
    var topBtn = $('anTopThemeBtn');
    if (topBtn) topBtn.setAttribute('aria-label', isLight ? 'Switch to Dark mode' : 'Switch to Light mode');
  }

  function applyTheme(theme, persist) {
    var next = theme === 'light' ? 'light' : 'dark';
    document.documentElement.setAttribute('data-theme', next);
    try {
      window.localStorage.setItem(THEME_KEY, next);
    } catch (_) {
      /* ignore */
    }
    syncThemeUI();
    if (typeof window.syncStudioBackgroundForTheme === 'function') {
      window.syncStudioBackgroundForTheme();
    }
    if (persist) {
      fetch('/api/settings', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ ui_theme: next })
      }).catch(function () {
        /* theme still applies for this page */
      });
    }
  }

  /* ---------------- Luna shell navigation ---------------- */

  function activeNavLayout() {
    var attr = document.documentElement.getAttribute('data-nav-layout');
    if (attr === 'side' || attr === 'top') return attr;
    try {
      var saved = window.localStorage.getItem(NAV_LAYOUT_KEY);
      if (saved === 'side' || saved === 'top') return saved;
    } catch (_) {}
    return 'side';
  }

  function openSidebar() {
    if (activeNavLayout() !== 'side') return;
    var sb = $('lunaSidebar');
    var scrim = $('lunaSidebarScrim');
    var brandBtn = $('sbBrandToggleBtn');
    var spaceTip = $('lunaRailSpaceTooltip');
    if (sb) sb.classList.add('is-open');
    if (scrim) scrim.classList.add('is-open');
    if (brandBtn) {
      brandBtn.setAttribute('aria-expanded', 'true');
      brandBtn.setAttribute('aria-label', 'Luna Studio');
    }
    if (spaceTip) spaceTip.classList.remove('is-visible');
  }

  function closeSidebar() {
    var sb = $('lunaSidebar');
    var scrim = $('lunaSidebarScrim');
    var brandBtn = $('sbBrandToggleBtn');
    var spaceTip = $('lunaRailSpaceTooltip');
    if (sb) sb.classList.remove('is-open');
    if (scrim) scrim.classList.remove('is-open');
    if (brandBtn) {
      brandBtn.setAttribute('aria-expanded', 'false');
      brandBtn.setAttribute('aria-label', 'Open sidebar');
    }
    if (spaceTip) spaceTip.classList.remove('is-visible');
  }

  function sidebarBadgeLabel(proj) {
    var act = String((proj && proj.action) || '').toLowerCase();
    var cat = String((proj && proj.category) || '').toLowerCase();
    var plat = String((proj && proj.platform) || '').toLowerCase();
    if (act.indexOf('ai_clip') !== -1 || cat.indexOf('01-ai-clips') !== -1) return 'AI Clips';
    if (act.indexOf('mp3') !== -1 || cat.indexOf('audio') !== -1 || plat.indexOf('audio') !== -1) return 'Audio MP3';
    if (act.indexOf('clip') !== -1 || act.indexOf('trim') !== -1 || cat.indexOf('trim') !== -1) return 'Trimmer';
    if (plat.indexOf('instagram') !== -1 || cat.indexOf('reels') !== -1) return 'Reels';
    if (plat.indexOf('tiktok') !== -1 || cat.indexOf('tiktok') !== -1) return 'TikTok';
    return 'Workspace';
  }

  function projectTimestamp(proj) {
    var raw = proj && (proj.created_at !== undefined ? proj.created_at : proj.saved_at);
    if (typeof raw === 'number' && isFinite(raw)) return raw;
    if (typeof raw === 'string' && raw.trim()) {
      var num = Number(raw);
      if (isFinite(num)) return num;
      var parsed = Date.parse(raw);
      if (!isNaN(parsed)) return parsed / 1000;
    }
    return 0;
  }

  function renderSidebarWorkspaces(projects) {
    var listEl = $('sbWorkspacesList');
    if (!listEl) return;
    var list = Array.isArray(projects)
      ? projects.filter(function (proj) { return proj && proj.project_id; })
      : [];
    listEl.textContent = '';
    if (!list.length) {
      listEl.appendChild(el('div', { className: 'luna-sb-ws-empty', text: 'No workspaces yet' }));
      return;
    }
    list.sort(function (a, b) { return projectTimestamp(b) - projectTimestamp(a); });
    list.slice(0, 12).forEach(function (proj) {
      var btn = el('button', { className: 'luna-sb-ws-item', attrs: { type: 'button' } });
      btn.appendChild(el('span', {
        className: 'luna-sb-ws-title',
        text: proj.workspace_name || proj.source_title || 'Workspace'
      }));
      btn.appendChild(el('span', { className: 'luna-sb-ws-chip', text: sidebarBadgeLabel(proj) }));
      btn.addEventListener('click', function () {
        closeSidebar();
        window.location.href = '/#vault-project/' + encodeURIComponent(proj.project_id);
      });
      listEl.appendChild(btn);
    });
  }

  async function loadSidebarWorkspaces() {
    renderSidebarWorkspaces([]);
    try {
      var response = await fetch('/api/vault/projects');
      if (!response.ok) return;
      var data = await response.json().catch(function () { return null; });
      renderSidebarWorkspaces(data && Array.isArray(data.projects) ? data.projects : []);
    } catch (_) {
      /* empty state already rendered */
    }
  }

  function positionAnalyzeTabPill(immediate) {
    var pill = $('mainTabsPill');
    var tab = $('tabBtnAnalyze');
    if (!pill || !tab || !tab.offsetWidth) return;
    if (immediate) pill.style.transition = 'none';
    pill.style.opacity = '1';
    pill.style.transform = 'translateX(' + tab.offsetLeft + 'px)';
    pill.style.width = tab.offsetWidth + 'px';
    if (immediate) {
      void pill.offsetHeight;
      pill.style.transition = '';
    }
  }

  function initShell() {
    var sidebar = $('lunaSidebar');
    var trigger = $('lunaMobileMenuTrigger');
    var scrim = $('lunaSidebarScrim');
    var brandBtn = $('sbBrandToggleBtn');
    var closeBtn = $('sbCloseBtn');
    var middle = $('lunaSbMiddle');
    var spaceTip = $('lunaRailSpaceTooltip');

    if (trigger) trigger.addEventListener('click', openSidebar);
    if (scrim) scrim.addEventListener('click', closeSidebar);
    if (closeBtn) closeBtn.addEventListener('click', closeSidebar);
    if (brandBtn) {
      brandBtn.addEventListener('click', function () {
        if (!sidebar || !sidebar.classList.contains('is-open')) openSidebar();
        else window.location.href = '/';
      });
    }

    if ($('sbThemeIconBtn')) {
      $('sbThemeIconBtn').addEventListener('click', function () {
        applyTheme(currentTheme() === 'light' ? 'dark' : 'light', true);
      });
    }
    if ($('anTopThemeBtn')) {
      $('anTopThemeBtn').addEventListener('click', function () {
        applyTheme(currentTheme() === 'light' ? 'dark' : 'light', true);
      });
    }
    if ($('sbThemeDarkBtn')) {
      $('sbThemeDarkBtn').addEventListener('click', function () { applyTheme('dark', true); });
    }
    if ($('sbThemeLightBtn')) {
      $('sbThemeLightBtn').addEventListener('click', function () { applyTheme('light', true); });
    }

    document.addEventListener('keydown', function (event) {
      if (event.key === 'Escape' && sidebar && sidebar.classList.contains('is-open')) closeSidebar();
    });

    if (middle && sidebar) {
      middle.addEventListener('click', function () {
        if (!sidebar.classList.contains('is-open')) openSidebar();
      });
    }

    if (middle && spaceTip) {
      middle.addEventListener('mousemove', function (event) {
        if ((sidebar && sidebar.classList.contains('is-open')) || activeNavLayout() !== 'side') {
          spaceTip.classList.remove('is-visible');
          return;
        }
        var scale = typeof window.__getLunaUiScale === 'function' ? window.__getLunaUiScale() : 1;
        var scaledY = event.clientY / (scale || 1);
        var maxHeight = window.innerHeight / (scale || 1);
        var clampedY = Math.min(Math.max(scaledY, 72), Math.max(88, maxHeight - 64));
        spaceTip.style.top = clampedY + 'px';
        spaceTip.classList.add('is-visible');
      });
      middle.addEventListener('mouseleave', function () {
        spaceTip.classList.remove('is-visible');
      });
    }

    if (activeNavLayout() !== 'side') closeSidebar();
    syncThemeUI();

    positionAnalyzeTabPill(true);
    requestAnimationFrame(function () { positionAnalyzeTabPill(true); });
    window.addEventListener('load', function () { positionAnalyzeTabPill(true); });
    window.addEventListener('resize', function () { positionAnalyzeTabPill(false); });
    if (document.fonts && document.fonts.ready) {
      document.fonts.ready.then(function () { positionAnalyzeTabPill(false); }).catch(function () {});
    }
    loadSidebarWorkspaces();
  }

  /* ---------------- upload ---------------- */

  function renderUploadChip() {
    var chip = $('anUploadChip');
    if (!state.upload) {
      chip.hidden = true;
      return;
    }
    $('anUploadName').textContent = state.upload.filename || 'Local video';
    var meta = [];
    if (state.upload.duration) meta.push(fmtDuration(state.upload.duration));
    if (state.upload.width && state.upload.height) meta.push(state.upload.width + 'x' + state.upload.height);
    $('anUploadMeta').textContent = meta.length ? '· ' + meta.join(' · ') : '';
    chip.hidden = false;
  }

  async function uploadFile(file) {
    if (!file) return;
    if (!/\.(mp4|mov|mkv|webm)$/i.test(file.name)) {
      toast('Unsupported video format. Use MP4, MOV, MKV, or WebM.', 'error');
      return;
    }
    if (file.size > MAX_UPLOAD_BYTES) {
      toast('Video is larger than the 2 GB upload limit.', 'error');
      return;
    }
    var button = $('anUploadBtn');
    button.disabled = true;
    button.textContent = 'Uploading...';
    try {
      var response = await fetch('/api/upload-video?filename=' + encodeURIComponent(file.name), {
        method: 'POST',
        body: file
      });
      var data = null;
      try {
        data = await response.json();
      } catch (_) {
        data = null;
      }
      if (!response.ok) {
        throw new Error((data && data.detail) || 'Upload failed (' + response.status + ')');
      }
      state.upload = data;
      $('anUrl').value = '';
      renderUploadChip();
      $('anFormError').hidden = true;
    } catch (error) {
      toast(error.message || 'Upload failed.', 'error');
    } finally {
      button.disabled = false;
      button.textContent = 'Upload';
      $('anFileInput').value = '';
    }
  }

  /* ---------------- manual transcript ---------------- */

  function renderTranscriptChip() {
    var chip = $('anTranscriptChip');
    if (!state.transcript) {
      chip.hidden = true;
      return;
    }
    $('anTranscriptName').textContent = state.transcript.filename || 'Transcript';
    var meta = [];
    if (state.transcript.format) meta.push(String(state.transcript.format).toUpperCase());
    if (state.transcript.segment_count) meta.push(state.transcript.segment_count + ' segments');
    $('anTranscriptMeta').textContent = meta.length ? '· ' + meta.join(' · ') : '';
    chip.hidden = false;
  }

  async function uploadTranscript(file) {
    if (!file) return;
    if (!/\.(srt|txt)$/i.test(file.name)) {
      toast('Unsupported transcript format. Use .srt or .txt.', 'error');
      return;
    }
    if (file.size > MAX_TRANSCRIPT_BYTES) {
      toast('Transcript is larger than the 5 MB limit.', 'error');
      return;
    }
    var button = $('anTranscriptBtn');
    button.disabled = true;
    button.textContent = 'Uploading...';
    try {
      var response = await fetch('/api/analyze/upload-transcript?filename=' + encodeURIComponent(file.name), {
        method: 'POST',
        body: file
      });
      var data = null;
      try {
        data = await response.json();
      } catch (_) {
        data = null;
      }
      if (!response.ok) {
        throw new Error((data && data.detail) || 'Transcript upload failed (' + response.status + ')');
      }
      state.transcript = data;
      renderTranscriptChip();
      toast('Transcript ready: ' + (data.segment_count || 0) + ' segments.');
    } catch (error) {
      toast(error.message || 'Transcript upload failed.', 'error');
    } finally {
      button.disabled = false;
      button.textContent = 'Upload transcript (.srt / .txt)';
      $('anTranscriptInput').value = '';
    }
  }

  async function removeTranscript() {
    var current = state.transcript;
    if (!current) return;
    state.transcript = null;
    renderTranscriptChip();
    if (!current.transcript_id) return;
    try {
      await api('/api/analyze/transcripts/' + encodeURIComponent(current.transcript_id), { method: 'DELETE' });
    } catch (error) {
      toast(error.message || 'Could not remove the uploaded transcript.', 'error');
    }
  }

  /* ---------------- analysis job ---------------- */

  function setFormError(message) {
    var node = $('anFormError');
    node.textContent = message || '';
    node.hidden = !message;
  }

  function renderJob(job) {
    var percent = clamp(Number(job.progress) || 0, 0, 100);
    $('anJobPanel').hidden = false;
    $('anJobStage').textContent = String(job.stage || job.status || 'working').replace(/_/g, ' ');
    $('anJobPercent').textContent = Math.round(percent) + '%';
    $('anJobProgressFill').style.width = percent + '%';
    $('anJobProgressBar').setAttribute('aria-valuenow', String(Math.round(percent)));
    $('anJobMessage').textContent = job.message || job.error || '';
  }

  function stopJobPoll() {
    if (state.jobPoll) {
      clearInterval(state.jobPoll);
      state.jobPoll = null;
    }
  }

  function pollJob(jobId) {
    stopJobPoll();
    state.jobId = jobId;
    var tick = async function () {
      var job = null;
      try {
        job = await api('/api/analyze/jobs/' + encodeURIComponent(jobId));
      } catch (error) {
        stopJobPoll();
        $('anStartBtn').disabled = false;
        setFormError(error.message || 'Could not read the analysis job.');
        return;
      }
      renderJob(job);
      if (job.status === 'completed') {
        stopJobPoll();
        $('anStartBtn').disabled = false;
        if (job.analysis_id) {
          try {
            await loadAnalysis(job.analysis_id);
            toast('Analysis ready.');
          } catch (error) {
            setFormError(error.message || 'Could not load the analysis.');
          }
        }
        await loadHistory();
        return;
      }
      if (job.status === 'failed' || job.status === 'cancelled') {
        stopJobPoll();
        $('anStartBtn').disabled = false;
        if (job.status === 'failed') setFormError(job.error || job.message || 'Analysis failed.');
        else toast('Analysis cancelled.');
      }
    };
    tick();
    state.jobPoll = setInterval(tick, 1200);
  }

  async function startAnalysis(event) {
    event.preventDefault();
    setFormError('');
    var url = $('anUrl').value.trim();
    var upload = state.upload;
    if (!url && !upload) {
      setFormError('Add a YouTube link or upload a local video.');
      return;
    }
    if (url && upload) {
      setFormError('Use either a YouTube link or a local upload, not both.');
      return;
    }
    var range = null;
    try {
      range = readRange();
    } catch (error) {
      setFormError(error.message);
      return;
    }
    var zeroChoice = $('anZeroApi').value;
    var payload = {
      url: url || '',
      local_video_id: upload ? upload.upload_id : null,
      num_clips: Number($('anNumClips').value) || 5,
      clip_language: $('anLanguage').value,
      zero_api: zeroChoice === 'auto' ? null : zeroChoice === 'true',
      range_start: range.start,
      range_end: range.end,
      custom_transcript_id: state.transcript ? state.transcript.transcript_id : null
    };
    var button = $('anStartBtn');
    button.disabled = true;
    try {
      var job = await api('/api/analyze/start', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify(payload)
      });
      $('anJobPanel').hidden = false;
      $('anJobStage').textContent = 'Queued';
      $('anJobPercent').textContent = '0%';
      $('anJobProgressFill').style.width = '0%';
      $('anJobMessage').textContent = 'Starting analysis...';
      pollJob(job.job_id);
    } catch (error) {
      button.disabled = false;
      setFormError(error.message || 'Could not start the analysis.');
    }
  }

  /* ---------------- players & seeking ---------------- */

  function ytUrl(videoId, seconds) {
    return 'https://www.youtube.com/watch?v=' + encodeURIComponent(videoId) + '&t=' + Math.max(0, Math.floor(seconds || 0)) + 's';
  }

  function mountPlayer(host, analysis) {
    host.textContent = '';
    if (analysis.source_type === 'local' && analysis.local_video_url) {
      var video = document.createElement('video');
      video.controls = true;
      video.preload = 'metadata';
      video.src = analysis.local_video_url;
      host.appendChild(video);
      video.addEventListener('loadedmetadata', function () {
        if (state.playhead) {
          try {
            video.currentTime = state.playhead;
          } catch (_) {
            /* ignore */
          }
        }
      });
      return;
    }
    if (analysis.video_id) {
      var wrap = el('div', { className: 'an-yt-preview', attrs: { 'data-video-id': analysis.video_id } });
      wrap.style.backgroundImage = 'url("https://i.ytimg.com/vi/' + encodeURIComponent(analysis.video_id) + '/hqdefault.jpg")';
      var time = el('span', { className: 'an-yt-time', text: fmtTs(state.playhead) });
      var link = el('a', {
        className: 'an-yt-link',
        text: 'Open at timestamp',
        attrs: { href: ytUrl(analysis.video_id, state.playhead), target: '_blank', rel: 'noopener noreferrer' }
      });
      wrap.appendChild(time);
      wrap.appendChild(link);
      host.appendChild(wrap);
      host.appendChild(
        el('p', {
          className: 'an-preview-caption',
          text:
            'In-page YouTube playback is blocked by Luna\'s Content-Security-Policy (frame-src). The thumbnail follows the playhead; "Open at timestamp" starts playback on YouTube.'
        })
      );
      return;
    }
    host.appendChild(el('p', { className: 'an-preview-caption', text: 'No preview is available for this source.' }));
  }

  function updatePlayhead() {
    var duration = state.heatmapDuration || 0;
    var time = Math.max(0, Number(state.playhead) || 0);
    $('anPlayheadLabel').textContent = fmtTs(time);
    var bar = $('anHeatmapPlayhead');
    if (duration > 0) {
      bar.hidden = false;
      bar.style.left = (clamp(time / duration, 0, 1) * 100).toFixed(3) + '%';
    } else {
      bar.hidden = true;
    }
    $('anHeatmap').setAttribute('aria-valuenow', String(Math.round(time)));
    var analysis = state.analysis;
    if (analysis && analysis.video_id) {
      document.querySelectorAll('.an-yt-time').forEach(function (node) {
        node.textContent = fmtTs(time);
      });
      document.querySelectorAll('.an-yt-link').forEach(function (node) {
        node.href = ytUrl(analysis.video_id, time);
      });
    }
  }

  function seekTo(seconds, options) {
    var opts = options || {};
    var analysis = state.analysis;
    if (!analysis) return;
    var duration = Number(analysis.duration) || state.heatmapDuration || 0;
    var time = Math.max(0, Number(seconds) || 0);
    if (duration > 0) time = Math.min(time, duration);
    state.playhead = time;
    updatePlayhead();
    document.querySelectorAll('.an-preview video').forEach(function (video, index) {
      try {
        video.currentTime = time;
        if (opts.play && index === 0) video.play().catch(function () {});
      } catch (_) {
        /* ignore */
      }
    });
  }

  function initHeatmapEvents() {
    var heatmap = $('anHeatmap');
    heatmap.addEventListener('click', function (event) {
      var duration = state.heatmapDuration;
      if (!duration) return;
      var rect = heatmap.getBoundingClientRect();
      if (!rect.width) return;
      var ratio = clamp((event.clientX - rect.left) / rect.width, 0, 1);
      seekTo(ratio * duration, { play: true });
    });
    heatmap.addEventListener('keydown', function (event) {
      var duration = state.heatmapDuration;
      if (!duration) return;
      var next = null;
      if (event.key === 'ArrowRight') next = state.playhead + 5;
      else if (event.key === 'ArrowLeft') next = state.playhead - 5;
      else if (event.key === 'Home') next = 0;
      else if (event.key === 'End') next = duration;
      if (next === null) return;
      event.preventDefault();
      seekTo(next, { play: true });
    });
  }

  function renderHeatmap(analysis) {
    var svg = $('anHeatmapSvg');
    while (svg.firstChild) svg.removeChild(svg.firstChild);
    var blocks = Array.isArray(analysis.heatmap) ? analysis.heatmap.filter(function (block) {
      return block && isFinite(Number(block.end)) && Number(block.end) > Number(block.start);
    }) : [];
    var duration = Number(analysis.duration) || 0;
    blocks.forEach(function (block) {
      duration = Math.max(duration, Number(block.end) || 0);
    });
    state.heatmapDuration = duration;
    $('anHeatmapEmpty').hidden = blocks.length > 0 || duration <= 0;
    $('anHeatmap').setAttribute('aria-valuemax', String(Math.round(duration)));
    if (blocks.length && duration > 0) {
      var ns = 'http://www.w3.org/2000/svg';
      blocks.forEach(function (block) {
        var start = Math.max(0, Number(block.start) || 0);
        var end = Math.max(start, Number(block.end) || 0);
        var value = clamp(Number(block.value) || 0, 0, 1);
        var width = Math.max(1.5, ((end - start) / duration) * 1000);
        var height = 18 + value * 94;
        var rect = document.createElementNS(ns, 'rect');
        rect.setAttribute('x', ((start / duration) * 1000).toFixed(2));
        rect.setAttribute('y', (120 - height).toFixed(2));
        rect.setAttribute('width', width.toFixed(2));
        rect.setAttribute('height', height.toFixed(2));
        rect.setAttribute('rx', '1.5');
        rect.style.fill = 'rgba(var(--an-heat), ' + (0.16 + value * 0.74).toFixed(2) + ')';
        svg.appendChild(rect);
      });
    }
    renderHeatmapRange(analysis, duration);
    updatePlayhead();
  }

  function renderHeatmapRange(analysis, duration) {
    var range = analysis.analysis_range;
    if (!range || typeof range !== 'object' || !(duration > 0)) return;
    var start = clamp(Number(range.start) || 0, 0, duration);
    var end = clamp(Number(range.end) || 0, 0, duration);
    if (!(end > start)) return;
    var svg = $('anHeatmapSvg');
    var ns = 'http://www.w3.org/2000/svg';
    [[0, start], [end, duration]].forEach(function (pair) {
      var width = pair[1] - pair[0];
      if (width <= 0) return;
      var dim = document.createElementNS(ns, 'rect');
      dim.setAttribute('x', ((pair[0] / duration) * 1000).toFixed(2));
      dim.setAttribute('y', '0');
      dim.setAttribute('width', ((width / duration) * 1000).toFixed(2));
      dim.setAttribute('height', '120');
      dim.setAttribute('class', 'an-heatmap-dim');
      svg.appendChild(dim);
    });
    [start, end].forEach(function (mark) {
      var line = document.createElementNS(ns, 'line');
      line.setAttribute('x1', ((mark / duration) * 1000).toFixed(2));
      line.setAttribute('x2', ((mark / duration) * 1000).toFixed(2));
      line.setAttribute('y1', '0');
      line.setAttribute('y2', '120');
      line.setAttribute('class', 'an-heatmap-range-line');
      svg.appendChild(line);
    });
  }

  /* ---------------- analysis rendering ---------------- */

  function markedCount(analysis) {
    return (analysis.clips || []).filter(function (clip) {
      return clip.marked;
    }).length;
  }

  function rangeLabel(range) {
    if (!range || typeof range !== 'object') return '';
    var start = Number(range.start);
    var end = Number(range.end);
    if (!isFinite(start) || !isFinite(end)) return '';
    return 'Range ' + fmtTs(start) + ' - ' + fmtTs(end);
  }

  function transcriptSourceLabel(source) {
    if (source === 'manual_srt') return 'Manual SRT';
    if (source === 'manual_txt') return 'Manual TXT';
    return '';
  }

  function metaBadgeLabels(item) {
    return [rangeLabel(item.analysis_range), transcriptSourceLabel(item.transcript_source)].filter(Boolean);
  }

  function buildBadgeRow(labels) {
    var row = el('div', { className: 'an-meta-badges' });
    labels.forEach(function (label) {
      row.appendChild(el('span', { className: 'an-badge an-badge-info', text: label }));
    });
    return row;
  }

  function renderAnalysisMeta() {
    var analysis = state.analysis;
    if (!analysis) return;
    var parts = [];
    if (analysis.channel) parts.push(analysis.channel);
    if (analysis.duration) parts.push(fmtDuration(analysis.duration));
    parts.push((analysis.clips || []).length + ' clips');
    parts.push(markedCount(analysis) + ' marked');
    $('anMeta').textContent = parts.join(' · ');
    var host = $('anMetaBadges');
    while (host.firstChild) host.removeChild(host.firstChild);
    var labels = metaBadgeLabels(analysis);
    labels.forEach(function (label) {
      host.appendChild(el('span', { className: 'an-badge an-badge-info', text: label }));
    });
    host.hidden = labels.length === 0;
  }

  function showAnalysis(analysis) {
    state.analysis = analysis;
    state.selectedOrder = [];
    state.playhead = 0;
    $('anAnalysisView').hidden = false;
    $('anTitle').textContent = analysis.video_title || 'Video';
    renderAnalysisMeta();
    $('anSummary').textContent = analysis.video_summary || 'No summary was returned for this video.';
    var sourceLink = $('anSourceLink');
    if (analysis.source_url) {
      sourceLink.href = analysis.source_url;
      sourceLink.hidden = false;
    } else {
      sourceLink.hidden = true;
    }
    renderHeatmap(analysis);
    mountPlayer($('anPreview'), analysis);
    renderClipList();
    updateRenderBar();
    try {
      history.replaceState(null, '', '#a=' + encodeURIComponent(analysis.analysis_id));
    } catch (_) {
      /* ignore */
    }
  }

  function clearAnalysisView() {
    state.analysis = null;
    state.selectedOrder = [];
    $('anAnalysisView').hidden = true;
    $('anClipList').textContent = '';
    try {
      history.replaceState(null, '', window.location.pathname);
    } catch (_) {
      /* ignore */
    }
  }

  async function loadAnalysis(analysisId) {
    var analysis = await api('/api/analyze/' + encodeURIComponent(analysisId));
    showAnalysis(analysis);
    return analysis;
  }

  /* ---------------- clip list ---------------- */

  function filteredClips() {
    var analysis = state.analysis;
    if (!analysis) return [];
    var query = state.filters.search.trim().toLowerCase();
    var clips = (analysis.clips || []).slice();
    if (state.filters.markedOnly) clips = clips.filter(function (clip) { return !!clip.marked; });
    if (query) {
      clips = clips.filter(function (clip) {
        var haystack = [clip.title, clip.reason, clip.transcript_text].concat(clip.key_quotes || []).join(' ').toLowerCase();
        return haystack.indexOf(query) !== -1;
      });
    }
    if (state.filters.score === 'high') clips = clips.filter(function (clip) { return Number(clip.score) >= 90; });
    if (state.filters.score === 'midlow') clips = clips.filter(function (clip) { return Number(clip.score) < 90; });
    var sort = state.filters.sort;
    clips.sort(function (a, b) {
      if (sort === 'chronological') return Number(a.start) - Number(b.start);
      if (sort === 'duration') return Number(b.duration) - Number(a.duration);
      if (sort === 'marked') {
        return (Number(!!b.marked) - Number(!!a.marked)) || (Number(b.score) - Number(a.score));
      }
      return (Number(b.score) - Number(a.score)) || (Number(a.start) - Number(b.start));
    });
    return clips;
  }

  function scoreTier(score) {
    var value = Number(score) || 0;
    if (value >= 90) return 'high';
    if (value >= 70) return 'mid';
    return 'low';
  }

  function smallButton(label, onClick, ariaLabel) {
    var button = el('button', { className: 'an-btn an-btn-soft an-btn-xs', text: label });
    button.type = 'button';
    if (ariaLabel) button.setAttribute('aria-label', ariaLabel);
    button.addEventListener('click', onClick);
    return button;
  }

  function buildClipCard(clip) {
    var card = el('article', { className: 'an-clip' });
    card.setAttribute('data-marked', String(!!clip.marked));
    card.setAttribute('data-clip-id', clip.clip_id);

    var top = el('div', { className: 'an-clip-top' });

    var selectWrap = el('label', { className: 'an-clip-select' });
    var checkbox = document.createElement('input');
    checkbox.type = 'checkbox';
    checkbox.checked = state.selectedOrder.indexOf(clip.clip_id) !== -1;
    checkbox.title = 'Select for rendering (order kept for Merge)';
    checkbox.setAttribute('aria-label', 'Select clip for rendering: ' + (clip.title || clip.clip_id));
    checkbox.addEventListener('change', function () {
      if (checkbox.checked) {
        if (state.selectedOrder.indexOf(clip.clip_id) === -1) state.selectedOrder.push(clip.clip_id);
      } else {
        state.selectedOrder = state.selectedOrder.filter(function (id) { return id !== clip.clip_id; });
      }
      updateRenderBar();
    });
    selectWrap.appendChild(checkbox);

    var main = el('div', { className: 'an-clip-main' });
    var titleRow = el('div', { className: 'an-clip-title-row' });
    var titleText = clip.title || 'Highlight';
    var titleEl = el('h4', { className: 'an-clip-title', text: titleText });
    titleEl.title = titleText;
    titleRow.appendChild(titleEl);
    var badge = el('span', { className: 'an-badge', text: Math.round(Number(clip.score) || 0) + '%' });
    badge.setAttribute('data-tier', scoreTier(clip.score));
    badge.title = 'Virality score';
    titleRow.appendChild(badge);
    if (clip.marked) titleRow.appendChild(el('span', { className: 'an-badge an-badge-marked', text: 'Marked' }));
    main.appendChild(titleRow);

    var meta = el('div', { className: 'an-clip-meta' });
    meta.appendChild(el('span', { text: fmtTs(clip.start) + ' - ' + fmtTs(clip.end) + ' \u00b7 ' + fmtDuration(clip.duration) }));
    main.appendChild(meta);

    if (clip.reason) main.appendChild(el('p', { className: 'an-clip-reason', text: clip.reason }));

    var quotes = Array.isArray(clip.key_quotes) ? clip.key_quotes.filter(Boolean) : [];
    var hasTranscript = !!clip.transcript_text;
    if (quotes.length || hasTranscript) {
      var summaryLabel;
      if (quotes.length && hasTranscript) {
        summaryLabel = 'Details \u00b7 ' + quotes.length + (quotes.length === 1 ? ' quote' : ' quotes') + ' \u00b7 Transcript';
      } else if (quotes.length) {
        summaryLabel = 'Quotes (' + quotes.length + ')';
      } else {
        summaryLabel = 'Transcript';
      }
      var details = el('details', { className: 'an-clip-details' });
      details.appendChild(el('summary', { text: summaryLabel }));
      var detailsBody = el('div', { className: 'an-clip-details-body' });
      if (quotes.length) {
        var list = el('ul', { className: 'an-quotes' });
        quotes.forEach(function (quote) {
          list.appendChild(el('li', { text: quote }));
        });
        detailsBody.appendChild(list);
      }
      if (hasTranscript) {
        detailsBody.appendChild(el('p', { className: 'an-transcript-text', text: clip.transcript_text }));
      }
      details.appendChild(detailsBody);
      main.appendChild(details);
    }

    top.appendChild(selectWrap);
    top.appendChild(main);

    var actions = el('div', { className: 'an-clip-actions' });
    actions.appendChild(smallButton('Hook ' + fmtTs(clip.hook_time), function () {
      seekTo(clip.hook_time, { play: true });
    }, 'Jump to hook time ' + fmtTs(clip.hook_time)));
    var markButton = smallButton(clip.marked ? 'Unmark' : 'Mark', function () {
      toggleMark(clip, markButton);
    });
    markButton.title = 'Bookmark clip (saved for filter & export)';
    markButton.setAttribute('aria-pressed', clip.marked ? 'true' : 'false');
    actions.appendChild(markButton);
    actions.appendChild(smallButton('Trim', function () { openTrimmer(clip); }, 'Trim clip bounds'));
    actions.appendChild(smallButton('Raw 1080p', function (event) {
      downloadRaw(clip, event.currentTarget);
    }, 'Download raw clean clip in 1080p'));
    top.appendChild(actions);
    card.appendChild(top);

    return card;
  }

  function renderClipList() {
    var list = $('anClipList');
    while (list.firstChild) list.removeChild(list.firstChild);
    var analysis = state.analysis;
    $('anClipCount').textContent = analysis ? '(' + (analysis.clips || []).length + ')' : '';
    var clips = filteredClips();
    $('anClipsEmpty').hidden = clips.length > 0 || !analysis;
    clips.forEach(function (clip) {
      list.appendChild(buildClipCard(clip));
    });
  }

  async function toggleMark(clip, button) {
    var analysis = state.analysis;
    if (!analysis) return;
    button.disabled = true;
    try {
      var updated = await api('/api/analyze/' + encodeURIComponent(analysis.analysis_id) + '/clips/' + encodeURIComponent(clip.clip_id), {
        method: 'PATCH',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ marked: !clip.marked })
      });
      applyClipUpdate(updated);
      toast(updated.marked ? 'Clip marked.' : 'Clip unmarked.');
    } catch (error) {
      button.disabled = false;
      toast(error.message || 'Could not update the clip.', 'error');
    }
  }

  function applyClipUpdate(updated) {
    var analysis = state.analysis;
    if (!analysis || !updated || !updated.clip_id) return;
    analysis.clips = (analysis.clips || []).map(function (clip) {
      return clip.clip_id === updated.clip_id ? updated : clip;
    });
    if (!updated.marked) {
      state.selectedOrder = state.selectedOrder.filter(function (id) { return id !== updated.clip_id; });
    }
    renderAnalysisMeta();
    renderClipList();
    updateRenderBar();
    if (state.trim && state.trim.clip.clip_id === updated.clip_id) state.trim.clip = updated;
  }

  async function downloadRaw(clip, button) {
    var analysis = state.analysis;
    if (!analysis) return;
    button.disabled = true;
    var original = button.textContent;
    button.textContent = 'Cutting...';
    try {
      var result = await api('/api/analyze/' + encodeURIComponent(analysis.analysis_id) + '/download-raw', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ clip_id: clip.clip_id, start: clip.start, end: clip.end })
      });
      var link = document.createElement('a');
      link.href = result.download_url;
      link.download = result.filename || 'clip.mp4';
      document.body.appendChild(link);
      link.click();
      link.remove();
      toast('Raw clip ready: ' + (result.filename || 'clip.mp4'));
    } catch (error) {
      toast(error.message || 'Could not produce the raw clip.', 'error');
    } finally {
      button.disabled = false;
      button.textContent = original;
    }
  }

  /* ---------------- export ---------------- */

  async function exportAnalysis(format, options) {
    var opts = options || {};
    var analysis = state.analysis;
    if (!analysis) return;
    var params = new URLSearchParams({
      format: format,
      scope: $('anExportScope').value
    });
    if (format === 'timestamps') params.set('ts_style', $('anTsStyle').value);
    var response = await fetch('/api/analyze/' + encodeURIComponent(analysis.analysis_id) + '/export?' + params.toString());
    if (!response.ok) {
      var detail = '';
      try {
        var body = await response.json();
        detail = body && body.detail;
      } catch (_) {
        detail = '';
      }
      throw new Error(detail || 'Export failed (' + response.status + ')');
    }
    var text = await response.text();
    if (opts.copy) {
      await copyText(text);
      toast('Copied to clipboard.');
      return;
    }
    var disposition = response.headers.get('content-disposition') || '';
    var match = /filename="([^"]+)"/.exec(disposition);
    var fallback = 'analysis.' + (format === 'markdown' ? 'md' : format);
    var filename = match ? match[1] : fallback;
    var blob = new Blob([text], { type: response.headers.get('content-type') || 'text/plain' });
    var url = URL.createObjectURL(blob);
    var link = document.createElement('a');
    link.href = url;
    link.download = filename;
    document.body.appendChild(link);
    link.click();
    link.remove();
    setTimeout(function () { URL.revokeObjectURL(url); }, 1500);
    toast('Downloaded ' + filename);
  }

  /* ---------------- render selected ---------------- */

  function selectedClips() {
    var analysis = state.analysis;
    if (!analysis) return [];
    var byId = {};
    (analysis.clips || []).forEach(function (clip) {
      byId[clip.clip_id] = clip;
    });
    return state.selectedOrder.map(function (id) {
      return byId[id];
    }).filter(Boolean);
  }

  function selectedDuration() {
    return selectedClips().reduce(function (sum, clip) {
      return sum + (Number(clip.duration) || 0);
    }, 0);
  }

  function queueButton(label, name, disabled, onClick) {
    var button = el('button', { className: 'an-queue-btn', text: label });
    button.type = 'button';
    button.setAttribute('aria-label', name);
    button.title = name;
    button.disabled = !!disabled;
    button.addEventListener('click', onClick);
    return button;
  }

  function moveSelected(index, delta) {
    var next = index + delta;
    if (next < 0 || next >= state.selectedOrder.length) return;
    var ids = state.selectedOrder.slice();
    var moved = ids.splice(index, 1)[0];
    ids.splice(next, 0, moved);
    state.selectedOrder = ids;
    updateRenderBar();
    var items = $('anMergeQueue').querySelectorAll('.an-merge-item');
    var target = items[next];
    if (!target) return;
    var buttons = target.querySelectorAll('.an-queue-btn');
    var button = buttons[delta < 0 ? 0 : 1];
    if (button && !button.disabled) button.focus();
  }

  function removeSelected(clipId) {
    state.selectedOrder = state.selectedOrder.filter(function (id) { return id !== clipId; });
    renderClipList();
    updateRenderBar();
  }

  function renderMergeQueue() {
    var host = $('anMergeQueue');
    while (host.firstChild) host.removeChild(host.firstChild);
    if (state.renderMode !== 'merged') return;
    var clips = selectedClips();
    if (!clips.length) {
      host.appendChild(el('p', { className: 'an-empty', text: 'No clips in the merge queue yet.' }));
      return;
    }
    var list = el('ol', { className: 'an-merge-list' });
    clips.forEach(function (clip, index) {
      var item = el('li', { className: 'an-merge-item' });
      item.appendChild(el('span', { className: 'an-merge-index', text: String(index + 1) }));
      var body = el('div', { className: 'an-merge-body' });
      body.appendChild(el('span', { className: 'an-merge-title', text: clip.title || 'Highlight' }));
      body.appendChild(el('span', {
        className: 'an-merge-meta',
        text: fmtTs(clip.start) + ' - ' + fmtTs(clip.end) + ' (' + fmtDuration(clip.duration) + ')'
      }));
      item.appendChild(body);
      var actions = el('div', { className: 'an-merge-actions' });
      actions.appendChild(queueButton('\u2191', 'Move up', index === 0, function () {
        moveSelected(index, -1);
      }));
      actions.appendChild(queueButton('\u2193', 'Move down', index === clips.length - 1, function () {
        moveSelected(index, 1);
      }));
      actions.appendChild(queueButton('\u00d7', 'Remove', false, function () {
        removeSelected(clip.clip_id);
      }));
      item.appendChild(actions);
      list.appendChild(item);
    });
    host.appendChild(list);
    host.appendChild(el('p', {
      className: 'an-merge-total',
      text: clips.length + (clips.length === 1 ? ' clip' : ' clips') + ' · total ' + fmtDuration(selectedDuration())
    }));
  }

  function normalizeFramingPref(value) {
    var raw = String(value === null || value === undefined ? '' : value).trim().toLowerCase();
    return Object.prototype.hasOwnProperty.call(FRAMING_MODES, raw) ? raw : 'center';
  }

  function readFramingPref() {
    try {
      return normalizeFramingPref(window.localStorage.getItem(FRAMING_KEY));
    } catch (_) {
      return 'center';
    }
  }

  function saveFramingPref(value) {
    try {
      window.localStorage.setItem(FRAMING_KEY, normalizeFramingPref(value));
    } catch (_) {
      /* ignore storage errors */
    }
  }

  function effectiveFramingKey(ratio, preferred) {
    var safe = normalizeFramingPref(preferred);
    if (ratio === '16:9' || ratio === 'original') return 'center';
    if ((ratio === '3:4' || ratio === '1:1') && (safe === 'dual_face' || safe === 'gaming')) {
      return 'face_track';
    }
    return safe;
  }

  function framingPayloadFor(key) {
    var entry = FRAMING_MODES[normalizeFramingPref(key)];
    return {
      use_face_detect: !!entry.use_face_detect,
      framing_mode: entry.framing_mode
    };
  }

  function framingLabelFromJob(job) {
    if (!job || !job.use_face_detect) return 'Center Crop';
    if (job.framing_mode === 'dual_face') return 'Dual Split';
    if (job.framing_mode === 'gaming') return 'Gaming Split';
    return 'Face Track';
  }

  function framingHintText(ratio, effective) {
    if (ratio === '16:9' || ratio === 'original') {
      return '16:9 / Original memakai frame asli tanpa crop pembicara.';
    }
    if (ratio === '3:4' || ratio === '1:1') {
      var base = 'Dual Split & Gaming Split hanya tersedia untuk 9:16.';
      if (effective === 'face_track') {
        return base + ' Analisis wajah membuat render sedikit lebih lama.';
      }
      return base;
    }
    if (effective === 'face_track') {
      return 'Mengikuti 1 pembicara utama. Analisis wajah membuat render sedikit lebih lama.';
    }
    if (effective === 'dual_face') {
      return 'Menumpuk atas-bawah 2 pembicara. Analisis wajah membuat render sedikit lebih lama.';
    }
    if (effective === 'gaming') {
      return 'Facecam atas, gameplay bawah. Analisis wajah membuat render sedikit lebih lama.';
    }
    return 'Crop statis di tengah (paling cepat).';
  }

  function syncFramingControl() {
    var ratioEl = $('anAspectRatio');
    var select = $('anFramingMode');
    if (!ratioEl || !select) return;
    var ratio = ratioEl.value;
    var lockedToCenter = ratio === '16:9' || ratio === 'original';
    var splitAllowed = ratio === '9:16';
    select.disabled = lockedToCenter;
    Array.prototype.forEach.call(select.options, function (option) {
      if (option.value === 'dual_face' || option.value === 'gaming') {
        option.disabled = !splitAllowed;
      } else {
        option.disabled = false;
      }
    });
    var effective = effectiveFramingKey(ratio, state.preferredFraming);
    select.value = effective;
    var hint = $('anFramingHint');
    if (hint) hint.textContent = framingHintText(ratio, effective);
  }

  function updateRenderBar() {
    var count = state.selectedOrder.length;
    var merged = state.renderMode === 'merged';
    $('anSelectedCount').textContent = count
      ? count + (count === 1 ? ' clip selected.' : ' clips selected.')
      : 'No clips selected.';
    $('anCompilationField').hidden = !merged;
    $('anMergeQueue').hidden = !merged;
    $('anMergeHint').hidden = !(merged && count < 2);
    $('anRenderBtn').disabled = count === 0 || !!state.renderPoll || (merged && count < 2);
    renderMergeQueue();
    renderHeadlineTitles();
    syncBrandingValues();
    updateBrandingSummary();
    updateBrandingPreview();
  }

  function setRenderProgress(percent, status, isError) {
    var wrap = $('anRenderProgressWrap');
    wrap.hidden = false;
    var value = clamp(Number(percent) || 0, 0, 100);
    $('anRenderProgressFill').style.width = value + '%';
    $('anRenderProgressBar').setAttribute('aria-valuenow', String(Math.round(value)));
    var statusNode = $('anRenderStatus');
    statusNode.textContent = status || '';
    statusNode.style.color = isError ? 'var(--an-danger)' : '';
  }

  async function startRender() {
    var analysis = state.analysis;
    if (!analysis) return;
    var clipIds = state.selectedOrder.slice();
    if (!clipIds.length) {
      toast('Select at least one clip to render.', 'error');
      return;
    }
    var merged = state.renderMode === 'merged';
    if (merged && clipIds.length < 2) {
      toast('Select at least 2 clips to merge.', 'error');
      return;
    }
    var ratio = $('anAspectRatio').value;
    var framingOpt = framingPayloadFor(effectiveFramingKey(ratio, state.preferredFraming));
    var payload = {
      clip_ids: clipIds,
      aspect_ratio: ratio,
      workspace_name: $('anWorkspaceName').value.trim() || 'Analyze Picks',
      render_mode: merged ? 'merged' : 'individual',
      use_face_detect: framingOpt.use_face_detect,
      framing_mode: framingOpt.framing_mode
    };
    if (merged) {
      var title = $('anCompilationTitle').value.trim();
      if (title) payload.compilation_title = title;
    }
    var brandError = brandingValidationError();
    if (brandError) {
      if (branding.open) setBrandingError(brandError);
      toast(brandError, 'error');
      return;
    }
    setBrandingError('');
    var brandingBody = brandingPayload();
    if (brandingBody) payload.branding = brandingBody;
    var button = $('anRenderBtn');
    button.disabled = true;
    $('anRenderResults').hidden = true;
    $('anRenderResults').textContent = '';
    setRenderProgress(0, 'Starting render...');
    try {
      var job = await api('/api/analyze/' + encodeURIComponent(analysis.analysis_id) + '/render-selected', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify(payload)
      });
      pollRender(job.job_id);
    } catch (error) {
      setRenderProgress(0, error.message || 'Could not start rendering.', true);
      button.disabled = false;
    }
  }

  function stopRenderPoll() {
    if (state.renderPoll) {
      clearInterval(state.renderPoll);
      state.renderPoll = null;
    }
  }

  function pollRender(jobId) {
    stopRenderPoll();
    var tick = async function () {
      var job = null;
      try {
        job = await api('/api/analyze/render-jobs/' + encodeURIComponent(jobId));
      } catch (error) {
        stopRenderPoll();
        $('anRenderBtn').disabled = false;
        setRenderProgress(0, error.message || 'Could not read the render job.', true);
        return;
      }
      var stage = String(job.stage || job.status || 'rendering').replace(/_/g, ' ');
      setRenderProgress(job.progress, stage.charAt(0).toUpperCase() + stage.slice(1) + '...');
      if (job.status === 'completed') {
        stopRenderPoll();
        $('anRenderBtn').disabled = false;
        setRenderProgress(100, 'Rendered with ' + framingLabelFromJob(job) + '.');
        renderRenderResults(job);
        return;
      }
      if (job.status === 'failed') {
        stopRenderPoll();
        $('anRenderBtn').disabled = false;
        setRenderProgress(0, job.error || 'Render failed.', true);
        return;
      }
    };
    tick();
    state.renderPoll = setInterval(tick, 1500);
    updateRenderBar();
  }

  function renderRenderResults(job) {
    var host = $('anRenderResults');
    while (host.firstChild) host.removeChild(host.firstChild);
    host.appendChild(el('span', { className: 'an-render-info', text: 'Rendered with ' + framingLabelFromJob(job) }));
    if (job.branding_applied) {
      host.appendChild(el('span', { className: 'an-render-info', text: 'Branding applied' }));
    }
    var results = Array.isArray(job.results) ? job.results : [];
    results.forEach(function (result) {
      var link = el('a', {
        text: result.title || result.filename || 'Clip',
        attrs: { href: result.url || '#', target: '_blank', rel: 'noopener noreferrer' }
      });
      host.appendChild(link);
      var info = [];
      if (Array.isArray(result.merged_clip_ids) && result.merged_clip_ids.length) {
        info.push(result.merged_clip_ids.length + ' clips merged');
      }
      if (result.duration) info.push(fmtDuration(result.duration));
      if (info.length) host.appendChild(el('span', { className: 'an-render-info', text: info.join(' · ') }));
    });
    if (job.workspace_id) {
      var workspaceLink = el('a', {
        text: 'Open rendered clips in Workspace',
        attrs: { href: '/#vault-project/' + encodeURIComponent(job.workspace_id) }
      });
      host.appendChild(workspaceLink);
    }
    host.hidden = false;
  }

  /* ---------------- trimmer ---------------- */

  function clipSegments(analysis, from, to) {
    return (analysis.transcript || []).filter(function (segment) {
      return Number(segment.end) > from && Number(segment.start) < to;
    });
  }

  function setTrimValues(start, end) {
    var trim = state.trim;
    if (!trim) return;
    var lo = trim.lo;
    var hi = trim.hi;
    var safeStart = clamp(Number(start) || 0, lo, Math.max(lo, hi - 1));
    var safeEnd = clamp(Number(end) || 0, safeStart + 1, hi);
    $('anTrimStart').value = safeStart.toFixed(1);
    $('anTrimEnd').value = safeEnd.toFixed(1);
    $('anTrimStartRange').value = safeStart.toFixed(1);
    $('anTrimEndRange').value = safeEnd.toFixed(1);
    var video = $('anTrimPreview').querySelector('video');
    if (video) {
      try {
        video.currentTime = safeStart;
      } catch (_) {
        /* metadata not ready */
      }
    }
    var ytTime = $('anTrimPreview').querySelector('.an-yt-time');
    var ytLink = $('anTrimPreview').querySelector('.an-yt-link');
    if (ytTime) ytTime.textContent = fmtTs(safeStart);
    if (ytLink && state.analysis && state.analysis.video_id) {
      ytLink.href = ytUrl(state.analysis.video_id, safeStart);
    }
  }

  function renderTranscriptNav(analysis, clip) {
    var host = $('anTranscriptList');
    while (host.firstChild) host.removeChild(host.firstChild);
    var trim = state.trim;
    var from = Math.max(0, Number(clip.start) - 30);
    var to = Number(clip.end) + 30;
    if (trim) {
      from = Math.max(trim.lo, from);
      to = Math.min(trim.hi, to);
    }
    var segments = clipSegments(analysis, from, to).slice(0, 80);
    if (!segments.length) {
      host.appendChild(el('p', { className: 'an-empty', text: 'No transcript segments near this clip.' }));
      return;
    }
    segments.forEach(function (segment) {
      var row = el('div', { className: 'an-seg' });
      row.appendChild(el('span', { className: 'an-seg-time', text: fmtTs(segment.start) }));
      row.appendChild(el('span', { className: 'an-seg-text', text: segment.text }));
      var actions = el('div', { className: 'an-seg-actions' });
      var startBtn = el('button', { text: 'Set start', attrs: { type: 'button' } });
      startBtn.addEventListener('click', function () {
        setTrimValues(Number(segment.start), Number($('anTrimEnd').value));
      });
      var endBtn = el('button', { text: 'Set end', attrs: { type: 'button' } });
      endBtn.addEventListener('click', function () {
        setTrimValues(Number($('anTrimStart').value), Number(segment.end));
      });
      actions.appendChild(startBtn);
      actions.appendChild(endBtn);
      row.appendChild(actions);
      host.appendChild(row);
    });
  }

  function openTrimmer(clip) {
    var analysis = state.analysis;
    if (!analysis) return;
    var duration = Number(analysis.duration) || 0;
    var originalStart = Number(clip.original_start !== undefined ? clip.original_start : clip.start) || 0;
    var originalEnd = Number(clip.original_end !== undefined ? clip.original_end : clip.end) || originalStart + 1;
    var lo = Math.max(0, originalStart - 120);
    var hi = originalEnd + 120;
    if (duration > 0) hi = Math.min(duration, hi);
    state.trim = { clip: clip, lo: lo, hi: hi };

    $('anTrimTitle').value = clip.title || '';
    $('anTrimError').hidden = true;
    $('anTrimError').textContent = '';
    $('anTrimStart').min = lo.toFixed(1);
    $('anTrimStart').max = hi.toFixed(1);
    $('anTrimEnd').min = lo.toFixed(1);
    $('anTrimEnd').max = hi.toFixed(1);
    $('anTrimStartRange').min = lo.toFixed(1);
    $('anTrimStartRange').max = hi.toFixed(1);
    $('anTrimEndRange').min = lo.toFixed(1);
    $('anTrimEndRange').max = hi.toFixed(1);
    $('anTrimRangeHint').textContent =
      'Allowed window: ' + fmtTs(lo) + ' - ' + fmtTs(hi) + ' (up to 120s beyond the original clip bounds).';

    mountPlayer($('anTrimPreview'), analysis);
    setTrimValues(clip.start, clip.end);
    renderTranscriptNav(analysis, clip);

    var dialog = $('anTrimmerModal');
    if (typeof dialog.showModal === 'function') {
      if (!dialog.open) dialog.showModal();
    } else {
      dialog.setAttribute('open', 'open');
    }
    $('anTrimTitle').focus();
  }

  function closeTrimmer() {
    var dialog = $('anTrimmerModal');
    if (typeof dialog.close === 'function' && dialog.open) dialog.close();
    else dialog.removeAttribute('open');
    state.trim = null;
  }

  function applyTrimPreset(seconds) {
    var trim = state.trim;
    if (!trim) return;
    var start = Number($('anTrimStart').value);
    var end = Number($('anTrimEnd').value);
    setTrimValues(Math.max(trim.lo, start - seconds), Math.min(trim.hi, end + seconds));
  }

  async function saveTrim() {
    var trim = state.trim;
    var analysis = state.analysis;
    if (!trim || !analysis) return;
    var start = Number($('anTrimStart').value);
    var end = Number($('anTrimEnd').value);
    var errorNode = $('anTrimError');
    errorNode.hidden = true;
    if (!isFinite(start) || !isFinite(end)) {
      errorNode.textContent = 'Start and end must be numbers.';
      errorNode.hidden = false;
      return;
    }
    if (end - start < 1) {
      errorNode.textContent = 'The clip must be at least 1 second long.';
      errorNode.hidden = false;
      return;
    }
    var button = $('anTrimSaveBtn');
    button.disabled = true;
    try {
      var updated = await api('/api/analyze/' + encodeURIComponent(analysis.analysis_id) + '/clips/' + encodeURIComponent(trim.clip.clip_id), {
        method: 'PATCH',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({
          start: Number(start.toFixed(3)),
          end: Number(end.toFixed(3)),
          title: $('anTrimTitle').value.trim()
        })
      });
      applyClipUpdate(updated);
      closeTrimmer();
      toast('Clip updated.');
    } catch (error) {
      errorNode.textContent = error.message || 'Could not save the clip.';
      errorNode.hidden = false;
    } finally {
      button.disabled = false;
    }
  }

  /* ---------------- history ---------------- */

  function renderHistory(items) {
    var host = $('anHistoryList');
    while (host.firstChild) host.removeChild(host.firstChild);
    $('anHistoryEmpty').hidden = items.length > 0;
    if (!items.length) {
      $('anHistoryEmpty').textContent = state.historyQuery
        ? 'No saved analysis matches that search.'
        : 'No saved analyses yet. Start one above.';
      return;
    }
    items.forEach(function (item) {
      var card = el('div', { className: 'an-history-item' });
      card.appendChild(el('h4', { className: 'an-history-title', text: item.video_title || 'Video' }));
      var meta = [item.clip_count + ' clips'];
      if (item.marked_count) meta.push(item.marked_count + ' marked');
      if (item.duration) meta.push(fmtDuration(item.duration));
      if (item.created_at) meta.push(fmtDate(item.created_at));
      card.appendChild(el('p', { className: 'an-history-meta', text: meta.join(' · ') }));
      var badges = metaBadgeLabels(item);
      if (badges.length) card.appendChild(buildBadgeRow(badges));
      var snippets = (item.matched_snippets || []).slice(0, 2);
      if (snippets.length) {
        var box = el('div', { className: 'an-history-snippets' });
        snippets.forEach(function (snippet) {
          box.appendChild(el('span', { text: snippet }));
        });
        card.appendChild(box);
      }
      var actions = el('div', { className: 'an-history-actions' });
      actions.appendChild(smallButton('Load', async function (event) {
        var button = event.currentTarget;
        button.disabled = true;
        try {
          await loadAnalysis(item.analysis_id);
          window.scrollTo({ top: 0, behavior: 'smooth' });
        } catch (error) {
          toast(error.message || 'Could not load that analysis.', 'error');
        } finally {
          button.disabled = false;
        }
      }));
      actions.appendChild(smallButton('Delete', async function (event) {
        if (!window.confirm('Delete the saved analysis "' + (item.video_title || 'Video') + '"?')) return;
        var button = event.currentTarget;
        button.disabled = true;
        try {
          await api('/api/analyze/' + encodeURIComponent(item.analysis_id), { method: 'DELETE' });
          if (state.analysis && state.analysis.analysis_id === item.analysis_id) clearAnalysisView();
          await loadHistory();
          toast('Analysis deleted.');
        } catch (error) {
          button.disabled = false;
          toast(error.message || 'Could not delete that analysis.', 'error');
        }
      }));
      card.appendChild(actions);
      host.appendChild(card);
    });
  }

  async function loadHistory() {
    try {
      var data = await api('/api/analyze/history?q=' + encodeURIComponent(state.historyQuery));
      renderHistory(Array.isArray(data.items) ? data.items : []);
    } catch (error) {
      toast(error.message || 'Could not load analysis history.', 'error');
    }
  }

  /* ---------------- branding & audio (P2) ---------------- */

  var BRANDING_KEY = 'luna_analyze_branding_v1';
  var ASSET_SPECS = {
    watermark: {
      bytes: 5 * 1024 * 1024,
      ext: /\.(png|webp|jpe?g)$/i,
      url: '/api/analyze/assets/watermark'
    },
    sfx: {
      bytes: 5 * 1024 * 1024,
      ext: /\.(mp3|wav|m4a|ogg)$/i,
      url: '/api/analyze/assets/sfx'
    },
    fonts: {
      bytes: 10 * 1024 * 1024,
      ext: /\.(ttf|otf)$/i,
      url: '/api/analyze/assets/fonts'
    }
  };
  var WM_PRESETS = [
    { id: 'top_left', icon: '\u2196', label: 'Top left' },
    { id: 'top_center', icon: '\u2191', label: 'Top center' },
    { id: 'top_right', icon: '\u2197', label: 'Top right' },
    { id: 'middle_left', icon: '\u2190', label: 'Middle left' },
    { id: 'center', icon: '\u00b7', label: 'Center' },
    { id: 'middle_right', icon: '\u2192', label: 'Middle right' },
    { id: 'bottom_left', icon: '\u2199', label: 'Bottom left' },
    { id: 'bottom_center', icon: '\u2193', label: 'Bottom center' },
    { id: 'bottom_right', icon: '\u2198', label: 'Bottom right' }
  ];
  var WM_PRESET_IDS = WM_PRESETS.map(function (preset) { return preset.id; }).concat(['custom']);
  var TEXT_CASES = ['original', 'uppercase', 'capitalize', 'lowercase'];

  function brandingDefaults() {
    return {
      headline: {
        enabled: false,
        prefix: '',
        suffix: '',
        duration_mode: '5s',
        font_id: 'bundled:poppins_extrabold',
        font_size: 48,
        text_case: 'uppercase',
        pos_x: 50,
        pos_y: 14,
        bg_style: 'pill_dark',
        clip_titles: {}
      },
      watermark: {
        enabled: false,
        mode: 'image',
        asset_id: '',
        text: '',
        font_id: 'bundled:montserrat_bold',
        scale_pct: 18,
        opacity_pct: 70,
        preset: 'top_right',
        pos_x: 88,
        pos_y: 8
      },
      audio: {
        voice_volume_pct: 100,
        hook_sfx_enabled: false,
        hook_sfx_asset_id: '',
        hook_sfx_volume_pct: 100
      },
      subtitle: {
        enabled: true,
        offset_seconds: 0,
        text_case: 'original',
        font_id: '',
        font_size: 56,
        pos_y: 84
      },
      filename: { prefix: '', suffix: '' }
    };
  }

  var branding = {
    open: false,
    assetsOk: false,
    assets: { fonts: [], watermarks: [], sfx: [] },
    families: {},
    fontLoads: {},
    desiredFonts: { headline: 'bundled:poppins_extrabold', watermark: 'bundled:montserrat_bold', subtitle: '' },
    wmAssetId: '',
    wmPreset: 'top_right',
    sfxAssetId: '',
    clipTitles: {},
    titlesSig: ''
  };

  function clearNode(node) {
    if (!node) return;
    while (node.firstChild) node.removeChild(node.firstChild);
  }

  function readEnum(id, allowed, fallback) {
    var node = $(id);
    var value = node ? node.value : '';
    return allowed.indexOf(value) !== -1 ? value : fallback;
  }

  function readRange(id, min, max, fallback) {
    var node = $(id);
    var value = Number(node && node.value);
    if (!isFinite(value)) value = fallback;
    return clamp(value, min, max);
  }

  function readText(id, maxLength) {
    var node = $(id);
    var value = node ? String(node.value || '') : '';
    return value.slice(0, maxLength);
  }

  function readBrandingConfig() {
    var cfg = brandingDefaults();
    cfg.headline = {
      enabled: !!($('anBrHeadlineEnabled') && $('anBrHeadlineEnabled').checked),
      prefix: readText('anBrHeadlinePrefix', 40),
      suffix: readText('anBrHeadlineSuffix', 40),
      duration_mode: readEnum('anBrHeadlineDuration', ['5s', '10s', 'entire'], '5s'),
      font_id: readFontId('anBrHeadlineFont', branding.desiredFonts.headline),
      font_size: Math.round(readRange('anBrHeadlineSize', 24, 96, 48)),
      text_case: readEnum('anBrHeadlineCase', TEXT_CASES, 'uppercase'),
      pos_x: readRange('anBrHeadlinePosX', 0, 100, 50),
      pos_y: readRange('anBrHeadlinePosY', 0, 100, 14),
      bg_style: readEnum('anBrHeadlineBg', ['pill_dark', 'pill_light', 'none'], 'pill_dark'),
      clip_titles: Object.assign({}, branding.clipTitles)
    };
    cfg.watermark = {
      enabled: !!($('anBrWmEnabled') && $('anBrWmEnabled').checked),
      mode: readWatermarkMode(),
      asset_id: branding.wmAssetId,
      text: readText('anBrWmText', 60),
      font_id: readFontId('anBrWmFont', branding.desiredFonts.watermark),
      scale_pct: readRange('anBrWmScale', 5, 50, 18),
      opacity_pct: Math.round(readRange('anBrWmOpacity', 10, 100, 70)),
      preset: WM_PRESET_IDS.indexOf(branding.wmPreset) !== -1 ? branding.wmPreset : 'top_right',
      pos_x: readRange('anBrWmPosX', 0, 100, 88),
      pos_y: readRange('anBrWmPosY', 0, 100, 8)
    };
    cfg.audio = {
      voice_volume_pct: Math.round(readRange('anBrVoiceVolume', 0, 200, 100)),
      hook_sfx_enabled: !!($('anBrSfxEnabled') && $('anBrSfxEnabled').checked),
      hook_sfx_asset_id: branding.sfxAssetId,
      hook_sfx_volume_pct: Math.round(readRange('anBrSfxVolume', 0, 150, 100))
    };
    cfg.subtitle = {
      enabled: !!($('anBrSubEnabled') && $('anBrSubEnabled').checked),
      offset_seconds: Math.round(readRange('anBrSubOffset', -2, 2, 0) * 100) / 100,
      text_case: readEnum('anBrSubCase', TEXT_CASES, 'original'),
      font_id: readFontId('anBrSubFont', branding.desiredFonts.subtitle, true),
      font_size: Math.round(readRange('anBrSubSize', 20, 96, 56)),
      pos_y: readRange('anBrSubPosY', 10, 95, 84)
    };
    cfg.filename = {
      prefix: readText('anBrFilePrefix', 40),
      suffix: readText('anBrFileSuffix', 40)
    };
    return cfg;
  }

  function readWatermarkMode() {
    var text = $('anBrWmModeText');
    return text && text.checked ? 'text' : 'image';
  }

  function readFontId(id, fallback, allowEmpty) {
    var node = $(id);
    var value = node ? String(node.value || '') : '';
    if (value) return value;
    if (allowEmpty && !fallback) return '';
    return fallback || '';
  }

  function applyBrandingConfig(cfg) {
    var value = Object.assign(brandingDefaults(), cfg || {});
    var headline = Object.assign(brandingDefaults().headline, value.headline || {});
    var watermark = Object.assign(brandingDefaults().watermark, value.watermark || {});
    var audio = Object.assign(brandingDefaults().audio, value.audio || {});
    var subtitle = Object.assign(brandingDefaults().subtitle, value.subtitle || {});
    var filename = Object.assign(brandingDefaults().filename, value.filename || {});

    $('anBrHeadlineEnabled').checked = !!headline.enabled;
    $('anBrHeadlinePrefix').value = String(headline.prefix || '').slice(0, 40);
    $('anBrHeadlineSuffix').value = String(headline.suffix || '').slice(0, 40);
    $('anBrHeadlineDuration').value = headline.duration_mode || '5s';
    if (!$('anBrHeadlineDuration').value) $('anBrHeadlineDuration').value = '5s';
    $('anBrHeadlineSize').value = String(headline.font_size || 48);
    $('anBrHeadlineCase').value = TEXT_CASES.indexOf(headline.text_case) !== -1 ? headline.text_case : 'uppercase';
    $('anBrHeadlinePosX').value = String(headline.pos_x);
    $('anBrHeadlinePosY').value = String(headline.pos_y);
    $('anBrHeadlineBg').value = ['pill_dark', 'pill_light', 'none'].indexOf(headline.bg_style) !== -1
      ? headline.bg_style
      : 'pill_dark';
    branding.desiredFonts.headline = headline.font_id || 'bundled:poppins_extrabold';
    branding.clipTitles = {};
    if (headline.clip_titles && typeof headline.clip_titles === 'object') {
      Object.keys(headline.clip_titles).forEach(function (clipId) {
        var custom = headline.clip_titles[clipId];
        if (custom !== null && custom !== undefined && String(custom).trim() !== '') {
          branding.clipTitles[clipId] = String(custom).slice(0, 180);
        }
      });
    }

    $('anBrWmEnabled').checked = !!watermark.enabled;
    $('anBrWmModeImage').checked = watermark.mode !== 'text';
    $('anBrWmModeText').checked = watermark.mode === 'text';
    $('anBrWmText').value = String(watermark.text || '').slice(0, 60);
    $('anBrWmScale').value = String(watermark.scale_pct);
    $('anBrWmOpacity').value = String(watermark.opacity_pct);
    $('anBrWmPosX').value = String(watermark.pos_x);
    $('anBrWmPosY').value = String(watermark.pos_y);
    branding.desiredFonts.watermark = watermark.font_id || 'bundled:montserrat_bold';
    branding.wmAssetId = watermark.asset_id ? String(watermark.asset_id) : '';
    branding.wmPreset = WM_PRESET_IDS.indexOf(watermark.preset) !== -1 ? watermark.preset : 'top_right';

    $('anBrVoiceVolume').value = String(audio.voice_volume_pct);
    $('anBrSfxEnabled').checked = !!audio.hook_sfx_enabled;
    $('anBrSfxVolume').value = String(audio.hook_sfx_volume_pct);
    branding.sfxAssetId = audio.hook_sfx_asset_id ? String(audio.hook_sfx_asset_id) : '';

    $('anBrSubEnabled').checked = subtitle.enabled !== false;
    $('anBrSubOffset').value = String(subtitle.offset_seconds);
    $('anBrSubCase').value = TEXT_CASES.indexOf(subtitle.text_case) !== -1 ? subtitle.text_case : 'original';
    $('anBrSubSize').value = String(subtitle.font_size || 56);
    $('anBrSubPosY').value = String(subtitle.pos_y);
    branding.desiredFonts.subtitle = subtitle.font_id ? String(subtitle.font_id) : '';

    $('anBrFilePrefix').value = String(filename.prefix || '').slice(0, 40);
    $('anBrFileSuffix').value = String(filename.suffix || '').slice(0, 40);
  }

  function saveBrandingConfig() {
    try {
      window.localStorage.setItem(BRANDING_KEY, JSON.stringify({
        open: branding.open,
        value: readBrandingConfig()
      }));
    } catch (_) {
      /* storage may be unavailable */
    }
  }

  function restoreBranding() {
    var saved = null;
    try {
      saved = JSON.parse(window.localStorage.getItem(BRANDING_KEY) || 'null');
    } catch (_) {
      saved = null;
    }
    if (!saved || typeof saved !== 'object') {
      applyBrandingConfig(brandingDefaults());
      return;
    }
    branding.open = !!saved.open;
    applyBrandingConfig(saved.value && typeof saved.value === 'object' ? saved.value : saved);
  }

  function normalizeFont(item) {
    if (!item || typeof item !== 'object') return null;
    var id = item.font_id || item.asset_id || item.id;
    if (!id) return null;
    var key = String(id);
    var builtin = !!item.builtin;
    var url = typeof item.url === 'string' ? item.url : '';
    if (!url && !builtin) url = '/api/analyze/assets/fonts/' + encodeURIComponent(key) + '/file';
    return {
      id: key,
      name: String(item.name || item.label || item.filename || key),
      builtin: builtin,
      url: url,
      filename: item.filename ? String(item.filename) : ''
    };
  }

  function normalizeWatermark(item) {
    if (!item || typeof item !== 'object') return null;
    var id = item.asset_id || item.id;
    if (!id) return null;
    var key = String(id);
    return {
      id: key,
      filename: String(item.filename || key),
      width: Number(item.width) || 0,
      height: Number(item.height) || 0,
      url: typeof item.url === 'string' && item.url
        ? item.url
        : '/api/analyze/assets/watermark/' + encodeURIComponent(key) + '/file'
    };
  }

  function normalizeSfx(item) {
    if (!item || typeof item !== 'object') return null;
    var id = item.asset_id || item.id;
    if (!id) return null;
    var key = String(id);
    return {
      id: key,
      filename: String(item.filename || key),
      duration: Number(item.duration) || 0,
      url: '/api/analyze/assets/sfx/' + encodeURIComponent(key) + '/file',
      is_custom_dir: !!item.is_custom_dir,
      saved_dir: item.saved_dir ? String(item.saved_dir) : '',
      source_url: item.source_url ? String(item.source_url) : ''
    };
  }

  var sfxStorage = { path: '', default_path: '', is_custom: false, writable: true };

  function normalizeAssets(data) {
    var source = data && typeof data === 'object' ? data : {};
    function mapList(list, mapper) {
      return (Array.isArray(list) ? list : []).map(mapper).filter(Boolean);
    }
    return {
      fonts: mapList(source.fonts, normalizeFont),
      watermarks: mapList(source.watermarks, normalizeWatermark),
      sfx: mapList(source.sfx, normalizeSfx)
    };
  }

  async function loadBrandingAssets() {
    try {
      var data = await api('/api/analyze/assets');
      branding.assets = normalizeAssets(data);
      branding.assetsOk = true;
    } catch (error) {
      branding.assetsOk = false;
    }
    if (branding.assetsOk) {
      if (branding.wmAssetId && !findAsset('watermarks', branding.wmAssetId)) {
        branding.wmAssetId = '';
        $('anBrWmEnabled').checked = false;
      }
      if (branding.sfxAssetId && !findAsset('sfx', branding.sfxAssetId)) {
        branding.sfxAssetId = '';
        $('anBrSfxEnabled').checked = false;
      }
      saveBrandingConfig();
    }
    renderFontSelects();
    renderWatermarkList();
    renderSfxList();
    renderFontList();
    syncBrandingValues();
    updateBrandingPreview();
    updateBrandingSummary();
  }

  function findAsset(kind, id) {
    var list = branding.assets[kind] || [];
    for (var i = 0; i < list.length; i += 1) {
      if (list[i].id === id) return list[i];
    }
    return null;
  }

  function fillFontSelect(id, desired, allowEmpty) {
    var select = $(id);
    if (!select) return;
    clearNode(select);
    if (allowEmpty) {
      var empty = el('option', { text: 'Luna default' });
      empty.value = '';
      select.appendChild(empty);
    }
    branding.assets.fonts.forEach(function (font) {
      var option = el('option', { text: font.name + (font.builtin ? ' (bundled)' : '') });
      option.value = font.id;
      select.appendChild(option);
    });
    var value = desired || '';
    var found = false;
    for (var i = 0; i < select.options.length; i += 1) {
      if (select.options[i].value === value) found = true;
    }
    if (!found) {
      value = allowEmpty ? '' : (select.options.length ? select.options[0].value : '');
    }
    select.value = value;
    if (value) branding.desiredFonts[fontKeyFor(id)] = value;
  }

  function fontKeyFor(selectId) {
    if (selectId === 'anBrHeadlineFont') return 'headline';
    if (selectId === 'anBrWmFont') return 'watermark';
    return 'subtitle';
  }

  function renderFontSelects() {
    fillFontSelect('anBrHeadlineFont', branding.desiredFonts.headline, false);
    fillFontSelect('anBrWmFont', branding.desiredFonts.watermark, false);
    fillFontSelect('anBrSubFont', branding.desiredFonts.subtitle, true);
  }

  async function ensureFont(fontId) {
    if (!fontId || !window.FontFace || !document.fonts) return null;
    if (branding.families[fontId]) return branding.families[fontId];
    var font = findAsset('fonts', fontId);
    if (!font || !font.url) return null;
    if (branding.fontLoads[fontId]) return branding.fontLoads[fontId];
    var family = 'anbr_' + fontId.replace(/[^a-zA-Z0-9]+/g, '_');
    branding.fontLoads[fontId] = (async function () {
      try {
        var face = new FontFace(family, 'url("' + font.url.replace(/"/g, '%22') + '")');
        await face.load();
        document.fonts.add(face);
        branding.families[fontId] = family;
        return family;
      } catch (_) {
        return null;
      }
    })();
    return branding.fontLoads[fontId];
  }

  function applyFontToNode(node, fontId) {
    if (!node) return;
    var family = fontId ? branding.families[fontId] : null;
    node.style.fontFamily = family ? '"' + family + '", sans-serif' : '';
    if (fontId) {
      ensureFont(fontId).then(function (loaded) {
        if (loaded && node.style.fontFamily.indexOf(loaded) === -1) {
          node.style.fontFamily = '"' + loaded + '", sans-serif';
        }
      });
    }
  }

  function renderWatermarkList() {
    var host = $('anBrWmList');
    if (!host) return;
    clearNode(host);
    var list = branding.assets.watermarks;
    $('anBrWmEmpty').hidden = list.length > 0;
    list.forEach(function (asset) {
      var active = asset.id === branding.wmAssetId;
      var item = el('div', { className: 'an-asset-item' });
      item.setAttribute('data-active', String(active));
      item.appendChild(el('span', { className: 'an-asset-name', text: asset.filename }));
      if (asset.width && asset.height) {
        item.appendChild(el('span', { className: 'an-asset-meta', text: asset.width + '\u00d7' + asset.height }));
      }
      var useBtn = el('button', { className: 'an-asset-btn', text: active ? 'Selected' : 'Use' });
      useBtn.type = 'button';
      useBtn.setAttribute('aria-pressed', String(active));
      useBtn.setAttribute('aria-label', 'Use ' + asset.filename + ' as watermark');
      useBtn.addEventListener('click', function () {
        branding.wmAssetId = asset.id;
        branding.wmPreset = branding.wmPreset || 'top_right';
        saveBrandingConfig();
        renderWatermarkList();
        syncBrandingValues();
        updateBrandingPreview();
        updateBrandingSummary();
      });
      item.appendChild(useBtn);
      item.appendChild(assetDeleteButton('watermark', asset.id, asset.filename, function () {
        if (branding.wmAssetId === asset.id) {
          branding.wmAssetId = '';
          $('anBrWmEnabled').checked = false;
        }
      }));
      host.appendChild(item);
    });
    setSectionDisabled('anBrWmFields', !$('anBrWmEnabled').checked);
  }

  function renderSfxList() {
    var host = $('anBrSfxList');
    if (!host) return;
    clearNode(host);
    var list = branding.assets.sfx;
    $('anBrSfxEmpty').hidden = list.length > 0;
    list.forEach(function (asset) {
      var active = asset.id === branding.sfxAssetId;
      var item = el('div', { className: 'an-asset-item' });
      item.setAttribute('data-active', String(active));
      item.appendChild(el('span', { className: 'an-asset-name', text: asset.filename }));
      if (asset.is_custom_dir) {
        var customTag = el('span', { className: 'an-asset-tag', text: 'Custom' });
        if (asset.saved_dir) customTag.title = asset.saved_dir;
        item.appendChild(customTag);
      }
      if (asset.duration) {
        item.appendChild(el('span', { className: 'an-asset-meta', text: asset.duration.toFixed(2) + 's' }));
      }
      var playBtn = el('button', { className: 'an-asset-btn', text: 'Preview' });
      playBtn.type = 'button';
      playBtn.setAttribute('aria-label', 'Preview ' + asset.filename);
      playBtn.addEventListener('click', function () {
        var player = $('anBrSfxPlayer');
        player.hidden = false;
        player.src = asset.url;
        player.play().catch(function () {
          toast('Press play to hear the SFX.', 'error');
        });
      });
      item.appendChild(playBtn);
      var useBtn = el('button', { className: 'an-asset-btn', text: active ? 'Selected' : 'Use' });
      useBtn.type = 'button';
      useBtn.setAttribute('aria-pressed', String(active));
      useBtn.setAttribute('aria-label', 'Use ' + asset.filename + ' as hook SFX');
      useBtn.addEventListener('click', function () {
        branding.sfxAssetId = asset.id;
        $('anBrSfxEnabled').checked = true;
        saveBrandingConfig();
        renderSfxList();
        syncBrandingValues();
        updateBrandingSummary();
      });
      item.appendChild(useBtn);
      var removeMsg = asset.is_custom_dir
        ? 'Remove ' + asset.filename + ' from Luna? The file in your custom folder will be kept.'
        : 'Remove ' + asset.filename + '?';
      item.appendChild(assetDeleteButton('sfx', asset.id, asset.filename, function () {
        if (branding.sfxAssetId === asset.id) {
          branding.sfxAssetId = '';
          $('anBrSfxEnabled').checked = false;
        }
      }, removeMsg));
      host.appendChild(item);
    });
    setSectionDisabled('anBrSfxFields', !$('anBrSfxEnabled').checked);
  }

  function renderFontList() {
    var host = $('anBrFontList');
    if (!host) return;
    clearNode(host);
    branding.assets.fonts.forEach(function (font) {
      var item = el('div', { className: 'an-asset-item' });
      item.appendChild(el('span', { className: 'an-asset-name', text: font.name }));
      item.appendChild(el('span', {
        className: 'an-asset-tag',
        text: font.builtin ? 'Bundled' : 'Custom'
      }));
      if (!font.builtin) {
        item.appendChild(assetDeleteButton('fonts', font.id, font.name, function () {
          Object.keys(branding.desiredFonts).forEach(function (key) {
            if (branding.desiredFonts[key] === font.id) branding.desiredFonts[key] = '';
          });
        }));
      }
      host.appendChild(item);
    });
  }

  function assetDeleteButton(kind, assetId, label, onDone, confirmMessage) {
    var button = el('button', { className: 'an-asset-btn an-asset-btn-danger', text: 'Remove' });
    button.type = 'button';
    button.setAttribute('aria-label', 'Remove ' + label);
    button.addEventListener('click', async function () {
      if (!window.confirm(confirmMessage || ('Remove ' + label + '?'))) return;
      button.disabled = true;
      try {
        await api('/api/analyze/assets/' + kind + '/' + encodeURIComponent(assetId), { method: 'DELETE' });
        if (typeof onDone === 'function') onDone();
        saveBrandingConfig();
        await loadBrandingAssets();
        updateBrandingPreview();
        toast('Asset removed.');
      } catch (error) {
        button.disabled = false;
        toast(error.message || 'Could not remove that asset.', 'error');
      }
    });
    return button;
  }

  function renderWatermarkPresets() {
    var host = $('anBrWmPresets');
    clearNode(host);
    WM_PRESETS.forEach(function (preset) {
      var button = el('button', { className: 'an-brpreset', text: preset.icon });
      button.type = 'button';
      button.setAttribute('data-wm-preset', preset.id);
      button.setAttribute('aria-label', preset.label);
      button.setAttribute('aria-pressed', 'false');
      button.title = preset.label;
      button.addEventListener('click', function () {
        branding.wmPreset = preset.id;
        saveBrandingConfig();
        syncBrandingValues();
        updateBrandingPreview();
      });
      host.appendChild(button);
    });
    var custom = el('button', { className: 'an-brpreset an-brpreset-custom', text: 'Custom position' });
    custom.type = 'button';
    custom.setAttribute('data-wm-preset', 'custom');
    custom.setAttribute('aria-pressed', 'false');
    custom.addEventListener('click', function () {
      branding.wmPreset = 'custom';
      saveBrandingConfig();
      syncBrandingValues();
      updateBrandingPreview();
    });
    host.appendChild(custom);
    setSectionDisabled('anBrWmFields', !$('anBrWmEnabled').checked);
  }

  function setSectionDisabled(containerId, disabled) {
    var container = $(containerId);
    if (!container) return;
    var isDisabled = !!disabled;
    container.setAttribute('data-disabled', String(isDisabled));
    container.setAttribute('aria-disabled', String(isDisabled));
    if ('inert' in container) container.inert = isDisabled;
    Array.prototype.forEach.call(
      container.querySelectorAll('input, select, textarea, button'),
      function (control) {
        control.disabled = isDisabled;
      }
    );
    Array.prototype.forEach.call(container.querySelectorAll('audio'), function (audio) {
      if (isDisabled) {
        try {
          if (!audio.paused) audio.pause();
        } catch (_) {
          /* ignore playback errors */
        }
        audio.setAttribute('tabindex', '-1');
      } else {
        audio.removeAttribute('tabindex');
      }
    });
    if (containerId === 'anBrSfxFields' && !isDisabled) {
      var resetBtn = $('anBrSfxDirResetBtn');
      if (resetBtn) resetBtn.disabled = !sfxStorage.is_custom;
    }
  }

  function renderSfxStorage() {
    var badge = $('anBrSfxDirBadge');
    var input = $('anBrSfxDirInput');
    var resetBtn = $('anBrSfxDirResetBtn');
    if (badge) {
      badge.textContent = sfxStorage.is_custom ? 'Custom' : 'Default';
      badge.title = sfxStorage.path || sfxStorage.default_path || '';
    }
    if (input) {
      input.value = sfxStorage.is_custom ? (sfxStorage.path || '') : '';
      input.placeholder = sfxStorage.default_path || 'Default internal folder';
    }
    if (resetBtn) {
      resetBtn.disabled = !$('anBrSfxEnabled').checked || !sfxStorage.is_custom;
    }
  }

  async function loadSfxStorage() {
    try {
      var data = await api('/api/analyze/assets/sfx/storage');
      if (data && typeof data === 'object') {
        sfxStorage = {
          path: String(data.path || ''),
          default_path: String(data.default_path || ''),
          is_custom: !!data.is_custom,
          writable: data.writable !== false
        };
      }
    } catch (_) {
      /* keep existing storage display */
    }
    renderSfxStorage();
  }

  async function saveSfxStorage(nextPath) {
    var saveBtn = $('anBrSfxDirSaveBtn');
    var browseBtn = $('anBrSfxDirBrowseBtn');
    var resetBtn = $('anBrSfxDirResetBtn');
    if (saveBtn) saveBtn.disabled = true;
    if (browseBtn) browseBtn.disabled = true;
    if (resetBtn) resetBtn.disabled = true;
    try {
      var data = await api('/api/analyze/assets/sfx/storage', {
        method: 'PUT',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ path: String(nextPath || '') })
      });
      sfxStorage = {
        path: String((data && data.path) || ''),
        default_path: String((data && data.default_path) || ''),
        is_custom: !!(data && data.is_custom),
        writable: !data || data.writable !== false
      };
      renderSfxStorage();
      toast(sfxStorage.is_custom ? 'SFX save folder updated.' : 'SFX save folder reset to default.');
    } catch (error) {
      toast(error.message || 'Could not update SFX save folder.', 'error');
    } finally {
      setSectionDisabled('anBrSfxFields', !$('anBrSfxEnabled').checked);
      renderSfxStorage();
    }
  }

  async function browseSfxStorage() {
    var browseBtn = $('anBrSfxDirBrowseBtn');
    if (browseBtn) browseBtn.disabled = true;
    try {
      var data = await api('/api/settings/browse-folder', { method: 'POST' });
      if (data && data.status === 'success' && data.path) {
        var input = $('anBrSfxDirInput');
        if (input) input.value = String(data.path);
        await saveSfxStorage(String(data.path));
      }
    } catch (error) {
      toast(error.message || 'Could not open folder picker.', 'error');
    } finally {
      setSectionDisabled('anBrSfxFields', !$('anBrSfxEnabled').checked);
      renderSfxStorage();
    }
  }

  async function importSfxFromUrl() {
    var input = $('anBrSfxUrlInput');
    var button = $('anBrSfxImportBtn');
    if (!input || !button) return;
    var url = input.value.trim();
    if (!url) {
      toast('Paste a sound link first.', 'error');
      return;
    }
    var original = button.textContent;
    button.disabled = true;
    button.textContent = 'Importing...';
    try {
      var data = await api('/api/analyze/assets/sfx/import-url', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ url: url })
      });
      await loadBrandingAssets();
      if (data && data.asset_id) {
        branding.sfxAssetId = String(data.asset_id);
        $('anBrSfxEnabled').checked = true;
        renderSfxList();
      }
      input.value = '';
      saveBrandingConfig();
      syncBrandingValues();
      updateBrandingSummary();
      updateBrandingPreview();
      toast('SFX imported.');
    } catch (error) {
      toast(error.message || 'Could not import SFX from link.', 'error');
    } finally {
      button.textContent = original;
      setSectionDisabled('anBrSfxFields', !$('anBrSfxEnabled').checked);
    }
  }

  function syncBrandingValues() {
    var cfg = readBrandingConfig();
    $('anBrHeadlineSizeVal').textContent = String(cfg.headline.font_size);
    $('anBrHeadlinePosXVal').textContent = String(Math.round(cfg.headline.pos_x));
    $('anBrHeadlinePosYVal').textContent = String(Math.round(cfg.headline.pos_y));
    $('anBrWmScaleVal').textContent = Math.round(cfg.watermark.scale_pct) + '%';
    $('anBrWmOpacityVal').textContent = Math.round(cfg.watermark.opacity_pct) + '%';
    $('anBrWmPosXVal').textContent = String(Math.round(cfg.watermark.pos_x));
    $('anBrWmPosYVal').textContent = String(Math.round(cfg.watermark.pos_y));
    $('anBrVoiceVolumeVal').textContent = Math.round(cfg.audio.voice_volume_pct) + '%';
    $('anBrSfxVolumeVal').textContent = Math.round(cfg.audio.hook_sfx_volume_pct) + '%';
    $('anBrSubOffsetVal').textContent = (cfg.subtitle.offset_seconds >= 0 ? '+' : '') +
      cfg.subtitle.offset_seconds.toFixed(2) + 's';
    $('anBrSubSizeVal').textContent = String(cfg.subtitle.font_size);
    $('anBrSubPosYVal').textContent = String(Math.round(cfg.subtitle.pos_y));

    var isText = cfg.watermark.mode === 'text';
    $('anBrWmImageFields').hidden = isText;
    $('anBrWmTextFields').hidden = !isText;
    $('anBrWmCustom').hidden = cfg.watermark.preset !== 'custom';

    Array.prototype.forEach.call($('anBrWmPresets').querySelectorAll('[data-wm-preset]'), function (button) {
      var id = button.getAttribute('data-wm-preset');
      button.setAttribute('aria-pressed', String(id === cfg.watermark.preset));
    });

    setSectionDisabled('anBrHeadlineFields', !cfg.headline.enabled);
    setSectionDisabled('anBrWmFields', !cfg.watermark.enabled);
    setSectionDisabled('anBrSfxFields', !cfg.audio.hook_sfx_enabled);
    setSectionDisabled('anBrSubFields', !cfg.subtitle.enabled);

    updateFileNamePreview(cfg);
  }

  function safeNamePart(value) {
    return String(value || '')
      .replace(/[\\/:*?"<>|]/g, '')
      .replace(/\.\./g, '')
      .trim()
      .slice(0, 40);
  }

  function slugify(value, fallback) {
    var slug = String(value || '')
      .replace(/[^A-Za-z0-9]+/g, '_')
      .replace(/^_+|_+$/g, '')
      .slice(0, 60);
    return slug || fallback;
  }

  function updateFileNamePreview(cfg) {
    var prefix = safeNamePart(cfg.filename.prefix);
    var suffix = safeNamePart(cfg.filename.suffix);
    var name;
    if (state.renderMode === 'merged') {
      var title = $('anCompilationTitle').value.trim() || 'compilation';
      name = prefix + slugify(title, 'compilation') + suffix + '.mp4';
    } else {
      var clips = selectedClips();
      var first = clips[0] || (state.analysis && state.analysis.clips ? state.analysis.clips[0] : null);
      var clipTitle = first ? (first.title || 'highlight') : 'highlight';
      name = prefix + '01_' + slugify(clipTitle, 'highlight') + suffix + '.mp4';
    }
    $('anBrFileNamePreview').textContent = name;
  }

  function transformCase(text, mode) {
    var value = String(text || '');
    if (mode === 'uppercase') return value.toUpperCase();
    if (mode === 'lowercase') return value.toLowerCase();
    if (mode === 'capitalize') {
      return value.replace(/(^|[\s\-])([a-z])/g, function (_, space, letter) {
        return space + letter.toUpperCase();
      });
    }
    return value;
  }

  function previewFrameSize() {
    var stage = $('anBrandingPreview');
    var width = stage ? stage.clientWidth : 0;
    if (!width) width = 244;
    var height = stage ? stage.clientHeight : 0;
    if (!height) height = 434;
    return { width: width, height: height };
  }

  function originalRatio() {
    var analysis = state.analysis || {};
    var width = Number(analysis.width || analysis.video_width || 0);
    var height = Number(analysis.height || analysis.video_height || 0);
    if (width > 0 && height > 0) return width + ' / ' + height;
    return '16 / 9';
  }

  function headlinePreviewText(cfg) {
    var title = '';
    if (state.renderMode === 'merged') {
      title = $('anCompilationTitle').value.trim() || 'Compilation title';
    } else {
      var clips = selectedClips();
      var clip = clips[0] || (state.analysis && state.analysis.clips ? state.analysis.clips[0] : null);
      if (clip) {
        var custom = cfg.headline.clip_titles[clip.clip_id];
        title = custom !== undefined && String(custom).trim() !== '' ? String(custom) : (clip.title || '');
      }
    }
    if (!title) title = 'Your hook headline';
    return cfg.headline.prefix + title + cfg.headline.suffix;
  }

  function watermarkAnchor(preset) {
    var map = {
      top_left: [4, 4, '0%', '0%'],
      top_center: [50, 4, '-50%', '0%'],
      top_right: [96, 4, '-100%', '0%'],
      middle_left: [4, 50, '0%', '-50%'],
      center: [50, 50, '-50%', '-50%'],
      middle_right: [96, 50, '-100%', '-50%'],
      bottom_left: [4, 96, '0%', '-100%'],
      bottom_center: [50, 96, '-50%', '-100%'],
      bottom_right: [96, 96, '-100%', '-100%']
    };
    return map[preset] || map.top_right;
  }

  function updateBrandingPreview() {
    var stage = $('anBrandingPreview');
    if (!stage) return;
    var cfg = readBrandingConfig();
    var ratioValue = $('anAspectRatio') ? $('anAspectRatio').value : '9:16';
    var ratioCss = {
      '9:16': '9 / 16',
      '3:4': '3 / 4',
      '1:1': '1 / 1',
      '16:9': '16 / 9'
    }[ratioValue] || originalRatio();
    stage.style.aspectRatio = ratioCss;
    $('anBrPreviewRatio').textContent = ratioValue === 'original' ? 'Original' : ratioValue;

    var frame = previewFrameSize();
    var unit = frame.width / 1080;

    var headlineNode = $('anPreviewHeadline');
    var headlineText = headlinePreviewText(cfg);
    if (cfg.headline.enabled && headlineText.trim()) {
      headlineNode.hidden = false;
      headlineNode.textContent = transformCase(headlineText, cfg.headline.text_case);
      headlineNode.setAttribute('data-bg', cfg.headline.bg_style);
      headlineNode.style.left = cfg.headline.pos_x + '%';
      headlineNode.style.top = cfg.headline.pos_y + '%';
      headlineNode.style.fontSize = Math.max(8, cfg.headline.font_size * unit) + 'px';
      applyFontToNode(headlineNode, cfg.headline.font_id);
    } else {
      headlineNode.hidden = true;
    }

    var wmNode = $('anPreviewWatermark');
    var wmImg = $('anPreviewWatermarkImg');
    var wm = cfg.watermark;
    var showWm = wm.enabled;
    var wmImage = showWm && wm.mode === 'image' && wm.asset_id ? findAsset('watermarks', wm.asset_id) : null;
    if (showWm && wm.mode === 'image') {
      wmNode.hidden = true;
      if (wmImage) {
        wmImg.hidden = false;
        wmImg.src = wmImage.url;
        wmImg.style.width = Math.max(10, frame.width * wm.scale_pct / 100) + 'px';
        wmImg.style.height = 'auto';
        wmImg.style.opacity = String(wm.opacity_pct / 100);
        applyWatermarkPosition(wmImg, wm);
      } else {
        wmImg.hidden = true;
      }
    } else if (showWm && wm.mode === 'text' && wm.text.trim()) {
      wmImg.hidden = true;
      wmNode.hidden = false;
      wmNode.textContent = wm.text.trim();
      wmNode.style.fontSize = Math.max(7, frame.width * wm.scale_pct / 100 * 0.28) + 'px';
      wmNode.style.opacity = String(wm.opacity_pct / 100);
      applyWatermarkPosition(wmNode, wm);
      applyFontToNode(wmNode, wm.font_id);
    } else {
      wmNode.hidden = true;
      wmImg.hidden = true;
    }

    var subtitleNode = $('anPreviewSubtitle');
    if (cfg.subtitle.enabled) {
      subtitleNode.hidden = false;
      subtitleNode.textContent = transformCase('This is how burned captions look', cfg.subtitle.text_case);
      subtitleNode.style.top = cfg.subtitle.pos_y + '%';
      subtitleNode.style.fontSize = Math.max(7, cfg.subtitle.font_size * unit) + 'px';
      applyFontToNode(subtitleNode, cfg.subtitle.font_id);
    } else {
      subtitleNode.hidden = true;
    }
  }

  function applyWatermarkPosition(node, wm) {
    if (wm.preset === 'custom') {
      node.style.left = wm.pos_x + '%';
      node.style.top = wm.pos_y + '%';
      node.style.transform = 'translate(-50%, -50%)';
      return;
    }
    var anchor = watermarkAnchor(wm.preset);
    node.style.left = anchor[0] + '%';
    node.style.top = anchor[1] + '%';
    node.style.transform = 'translate(' + anchor[2] + ', ' + anchor[3] + ')';
  }

  function updateBrandingSummary() {
    var cfg = readBrandingConfig();
    var parts = [];
    if (cfg.headline.enabled) parts.push('Headline');
    if (cfg.watermark.enabled) parts.push('Watermark');
    if (cfg.audio.voice_volume_pct !== 100) parts.push('Voice ' + cfg.audio.voice_volume_pct + '%');
    if (cfg.audio.hook_sfx_enabled) parts.push('Hook SFX');
    if (brandingSubtitleChanged(cfg.subtitle)) parts.push('Subtitles');
    if (cfg.filename.prefix || cfg.filename.suffix) parts.push('Filenames');
    $('anBrandingSummary').textContent = parts.length ? parts.join(' · ') : 'Off';
  }

  function brandingSubtitleChanged(subtitle) {
    return subtitle.enabled !== true ||
      Number(subtitle.offset_seconds) !== 0 ||
      subtitle.text_case !== 'original' ||
      (subtitle.font_id && subtitle.font_id !== 'bundled:montserrat_bold') ||
      Number(subtitle.font_size) !== 56 ||
      Number(subtitle.pos_y) !== 84;
  }

  function renderHeadlineTitles(force) {
    var clips = selectedClips();
    var signature = state.renderMode + '|' + state.selectedOrder.join(',');
    if (!force && branding.titlesSig === signature) return;
    branding.titlesSig = signature;

    var host = $('anBrHeadlineTitles');
    clearNode(host);
    $('anBrHeadlineTitlesEmpty').hidden = clips.length > 0;
    clips.forEach(function (clip, index) {
      var wrap = el('label', { className: 'an-brtitle-item' });
      wrap.appendChild(el('span', {
        className: 'an-brtitle-label',
        text: (index + 1) + '. ' + (clip.title || 'Highlight')
      }));
      var input = el('input', { className: 'an-input' });
      input.type = 'text';
      input.maxLength = 180;
      input.value = branding.clipTitles[clip.clip_id] !== undefined
        ? branding.clipTitles[clip.clip_id]
        : (clip.title || '');
      input.placeholder = clip.title || 'Headline override';
      input.setAttribute('aria-label', 'Headline for clip ' + (clip.title || index + 1));
      input.addEventListener('input', function () {
        branding.clipTitles[clip.clip_id] = input.value.slice(0, 180);
        saveBrandingConfig();
        updateBrandingPreview();
      });
      wrap.appendChild(input);
      host.appendChild(wrap);
    });
    setSectionDisabled('anBrHeadlineFields', !$('anBrHeadlineEnabled').checked);
  }

  function brandingValidationError() {
    var cfg = readBrandingConfig();
    if (cfg.watermark.enabled) {
      if (cfg.watermark.mode === 'image' && !cfg.watermark.asset_id) {
        return 'Choose a watermark logo or switch to text.';
      }
      if (cfg.watermark.mode === 'text' && !cfg.watermark.text.trim()) {
        return 'Enter a watermark handle or switch to a logo.';
      }
    }
    if (cfg.audio.hook_sfx_enabled && !cfg.audio.hook_sfx_asset_id) {
      return 'Choose a hook SFX or turn it off.';
    }
    if (cfg.headline.enabled && state.selectedOrder.length === 0) {
      return 'Select at least one clip before rendering a headline banner.';
    }
    return null;
  }

  function brandingPayload() {
    var cfg = readBrandingConfig();
    var payload = {};
    var active = false;

    if (cfg.headline.enabled) {
      payload.headline = {
        enabled: true,
        prefix: cfg.headline.prefix,
        suffix: cfg.headline.suffix,
        duration_mode: cfg.headline.duration_mode,
        font_id: cfg.headline.font_id,
        font_size: cfg.headline.font_size,
        text_case: cfg.headline.text_case,
        pos_x: cfg.headline.pos_x,
        pos_y: cfg.headline.pos_y,
        bg_style: cfg.headline.bg_style
      };
      var titles = {};
      selectedClips().forEach(function (clip) {
        var custom = cfg.headline.clip_titles[clip.clip_id];
        if (custom !== undefined && String(custom).trim() !== '' &&
          String(custom).trim() !== String(clip.title || '').trim()) {
          titles[clip.clip_id] = String(custom).trim().slice(0, 180);
        }
      });
      if (state.renderMode !== 'merged' && Object.keys(titles).length) {
        payload.headline.clip_titles = titles;
      }
      active = true;
    }

    if (cfg.watermark.enabled) {
      payload.watermark = {
        enabled: true,
        mode: cfg.watermark.mode,
        asset_id: cfg.watermark.asset_id,
        text: cfg.watermark.mode === 'text' ? cfg.watermark.text : '',
        font_id: cfg.watermark.font_id,
        scale_pct: cfg.watermark.scale_pct,
        opacity_pct: cfg.watermark.opacity_pct,
        preset: cfg.watermark.preset,
        pos_x: cfg.watermark.pos_x,
        pos_y: cfg.watermark.pos_y
      };
      active = true;
    }

    if (cfg.audio.voice_volume_pct !== 100 || cfg.audio.hook_sfx_enabled) {
      payload.audio = {
        voice_volume_pct: cfg.audio.voice_volume_pct,
        hook_sfx_enabled: cfg.audio.hook_sfx_enabled,
        hook_sfx_asset_id: cfg.audio.hook_sfx_asset_id,
        hook_sfx_volume_pct: cfg.audio.hook_sfx_volume_pct
      };
      active = true;
    }

    if (brandingSubtitleChanged(cfg.subtitle)) {
      payload.subtitle = {
        enabled: cfg.subtitle.enabled,
        offset_seconds: cfg.subtitle.offset_seconds,
        text_case: cfg.subtitle.text_case,
        font_id: cfg.subtitle.font_id,
        font_size: cfg.subtitle.font_size,
        pos_y: cfg.subtitle.pos_y
      };
      active = true;
    }

    var prefix = safeNamePart(cfg.filename.prefix);
    var suffix = safeNamePart(cfg.filename.suffix);
    if (prefix || suffix) {
      payload.filename = { prefix: prefix, suffix: suffix };
      active = true;
    }

    return active ? payload : null;
  }

  function setBrandingError(message) {
    var node = $('anBrError');
    node.textContent = message || '';
    node.hidden = !message;
  }

  async function uploadBrandingAsset(kind, file) {
    var spec = ASSET_SPECS[kind];
    if (!spec || !file) return;
    if (!spec.ext.test(file.name)) {
      var label = kind === 'fonts' ? '.ttf or .otf' : kind === 'sfx' ? 'MP3, WAV, M4A, or OGG' : 'PNG, WebP, or JPG';
      toast('Unsupported format. Use ' + label + '.', 'error');
      return;
    }
    if (file.size > spec.bytes) {
      toast('File is larger than the ' + Math.round(spec.bytes / (1024 * 1024)) + ' MB limit.', 'error');
      return;
    }
    var buttonId = kind === 'watermark' ? 'anBrWmUploadBtn' : kind === 'sfx' ? 'anBrSfxUploadBtn' : 'anBrFontUploadBtn';
    var inputId = kind === 'watermark' ? 'anBrWmFileInput' : kind === 'sfx' ? 'anBrSfxFileInput' : 'anBrFontFileInput';
    var button = $(buttonId);
    var original = button.textContent;
    button.disabled = true;
    button.textContent = 'Uploading...';
    try {
      var response = await fetch(spec.url + '?filename=' + encodeURIComponent(file.name), {
        method: 'POST',
        body: file
      });
      var data = null;
      try {
        data = await response.json();
      } catch (_) {
        data = null;
      }
      if (!response.ok) {
        throw new Error((data && data.detail) || 'Upload failed (' + response.status + ')');
      }
      await loadBrandingAssets();
      if (kind === 'watermark' && data && data.asset_id) {
        branding.wmAssetId = String(data.asset_id);
        if (!$('anBrWmEnabled').checked) $('anBrWmEnabled').checked = true;
        $('anBrWmModeImage').checked = true;
        renderWatermarkList();
      } else if (kind === 'sfx' && data && data.asset_id) {
        branding.sfxAssetId = String(data.asset_id);
        if (!$('anBrSfxEnabled').checked) $('anBrSfxEnabled').checked = true;
        renderSfxList();
      }
      if (kind === 'watermark' || kind === 'sfx') {
        saveBrandingConfig();
        syncBrandingValues();
        updateBrandingPreview();
        updateBrandingSummary();
      }
      toast(kind === 'fonts' ? 'Font uploaded.' : 'Asset uploaded.');
    } catch (error) {
      toast(error.message || 'Upload failed.', 'error');
    } finally {
      button.disabled = false;
      button.textContent = original;
      $(inputId).value = '';
    }
  }

  function onBrandingChange() {
    ['headline', 'watermark', 'subtitle'].forEach(function (key) {
      var selectId = key === 'headline' ? 'anBrHeadlineFont' : key === 'watermark' ? 'anBrWmFont' : 'anBrSubFont';
      var node = $(selectId);
      if (node && node.value) branding.desiredFonts[key] = node.value;
    });
    saveBrandingConfig();
    syncBrandingValues();
    updateBrandingSummary();
    updateBrandingPreview();
  }

  function toggleBranding(open) {
    branding.open = !!open;
    $('anBrandingBody').hidden = !branding.open;
    $('anBrandingToggle').setAttribute('aria-expanded', String(branding.open));
    saveBrandingConfig();
    if (branding.open) {
      updateBrandingPreview();
      syncBrandingValues();
    }
  }

  function initBranding() {
    restoreBranding();
    renderWatermarkPresets();
    toggleBranding(branding.open);
    syncBrandingValues();
    renderHeadlineTitles(true);
    updateBrandingSummary();
    updateBrandingPreview();

    $('anBrandingToggle').addEventListener('click', function () {
      toggleBranding(!branding.open);
    });
    $('anBrandingPanel').addEventListener('input', onBrandingChange);
    $('anBrandingPanel').addEventListener('change', onBrandingChange);

    $('anBrWmUploadBtn').addEventListener('click', function () {
      $('anBrWmFileInput').click();
    });
    $('anBrWmFileInput').addEventListener('change', function (event) {
      var file = event.target.files && event.target.files[0];
      if (file) uploadBrandingAsset('watermark', file);
    });
    $('anBrSfxUploadBtn').addEventListener('click', function () {
      $('anBrSfxFileInput').click();
    });
    $('anBrSfxFileInput').addEventListener('change', function (event) {
      var file = event.target.files && event.target.files[0];
      if (file) uploadBrandingAsset('sfx', file);
    });
    $('anBrSfxImportBtn').addEventListener('click', importSfxFromUrl);
    $('anBrSfxUrlInput').addEventListener('keydown', function (event) {
      if (event.key === 'Enter') {
        event.preventDefault();
        importSfxFromUrl();
      }
    });
    $('anBrSfxDirBrowseBtn').addEventListener('click', browseSfxStorage);
    $('anBrSfxDirSaveBtn').addEventListener('click', function () {
      saveSfxStorage($('anBrSfxDirInput').value.trim());
    });
    $('anBrSfxDirResetBtn').addEventListener('click', function () {
      saveSfxStorage('');
    });
    $('anBrFontUploadBtn').addEventListener('click', function () {
      $('anBrFontFileInput').click();
    });
    $('anBrFontFileInput').addEventListener('change', function (event) {
      var file = event.target.files && event.target.files[0];
      if (file) uploadBrandingAsset('fonts', file);
    });

    document.querySelectorAll('[data-nudge]').forEach(function (button) {
      button.addEventListener('click', function () {
        var delta = Number(button.getAttribute('data-nudge'));
        var input = $('anBrSubOffset');
        var next = delta === 0 ? 0 : clamp(Number(input.value) + delta, -2, 2);
        input.value = String(Math.round(next * 100) / 100);
        onBrandingChange();
      });
    });

    window.addEventListener('resize', function () {
      updateBrandingPreview();
    });

    loadBrandingAssets();
    loadSfxStorage();
  }

  /* ---------------- events & init ---------------- */

  function initEvents() {
    $('anForm').addEventListener('submit', startAnalysis);

    $('anUploadBtn').addEventListener('click', function () {
      $('anFileInput').click();
    });
    $('anFileInput').addEventListener('change', function (event) {
      var file = event.target.files && event.target.files[0];
      if (file) uploadFile(file);
    });
    $('anUploadClear').addEventListener('click', function () {
      state.upload = null;
      renderUploadChip();
    });

    $('anTranscriptBtn').addEventListener('click', function () {
      $('anTranscriptInput').click();
    });
    $('anTranscriptInput').addEventListener('change', function (event) {
      var file = event.target.files && event.target.files[0];
      if (file) uploadTranscript(file);
    });
    $('anTranscriptClear').addEventListener('click', removeTranscript);

    $('anRenderMode').addEventListener('change', function (event) {
      state.renderMode = event.target.value === 'merged' ? 'merged' : 'individual';
      updateRenderBar();
    });

    state.preferredFraming = readFramingPref();
    syncFramingControl();

    $('anAspectRatio').addEventListener('change', function () {
      syncFramingControl();
      updateBrandingPreview();
    });
    $('anFramingMode').addEventListener('change', function (event) {
      var next = normalizeFramingPref(event.target.value);
      state.preferredFraming = next;
      saveFramingPref(next);
      syncFramingControl();
    });
    $('anCompilationTitle').addEventListener('input', function () {
      updateFileNamePreview(readBrandingConfig());
      updateBrandingPreview();
    });

    $('anJobCancelBtn').addEventListener('click', async function () {
      var jobId = state.jobId;
      if (!jobId) {
        toast('No active job to cancel.', 'error');
        return;
      }
      try {
        await api('/api/analyze/jobs/' + encodeURIComponent(jobId) + '/cancel', { method: 'POST' });
        toast('Cancelling analysis...');
      } catch (error) {
        toast(error.message || 'Could not cancel the job.', 'error');
      }
    });

    $('anClipSearch').addEventListener('input', function (event) {
      state.filters.search = event.target.value;
      renderClipList();
    });
    $('anScoreFilter').addEventListener('change', function (event) {
      state.filters.score = event.target.value;
      renderClipList();
    });
    $('anSort').addEventListener('change', function (event) {
      state.filters.sort = event.target.value;
      renderClipList();
    });
    $('anMarkedOnly').addEventListener('change', function (event) {
      state.filters.markedOnly = event.target.checked;
      renderClipList();
    });

    $('anCopyTimestampsBtn').addEventListener('click', async function () {
      try {
        await exportAnalysis('timestamps', { copy: true });
      } catch (error) {
        toast(error.message || 'Could not copy timestamps.', 'error');
      }
    });
    $('anCopyMarkdownBtn').addEventListener('click', async function () {
      try {
        await exportAnalysis('markdown', { copy: true });
      } catch (error) {
        toast(error.message || 'Could not copy the Markdown.', 'error');
      }
    });
    $('anDownloadJsonBtn').addEventListener('click', async function () {
      try {
        await exportAnalysis('json');
      } catch (error) {
        toast(error.message || 'Could not export JSON.', 'error');
      }
    });
    $('anDownloadSrtBtn').addEventListener('click', async function () {
      try {
        await exportAnalysis('srt');
      } catch (error) {
        toast(error.message || 'Could not export SRT.', 'error');
      }
    });

    $('anDeleteAnalysisBtn').addEventListener('click', async function () {
      var analysis = state.analysis;
      if (!analysis) return;
      if (!window.confirm('Delete this saved analysis?')) return;
      try {
        await api('/api/analyze/' + encodeURIComponent(analysis.analysis_id), { method: 'DELETE' });
        clearAnalysisView();
        await loadHistory();
        toast('Analysis deleted.');
      } catch (error) {
        toast(error.message || 'Could not delete the analysis.', 'error');
      }
    });

    $('anRenderBtn').addEventListener('click', startRender);

    $('anHistorySearch').addEventListener('input', function (event) {
      state.historyQuery = event.target.value;
      clearTimeout(state.historyTimer);
      state.historyTimer = setTimeout(loadHistory, 260);
    });

    $('anTrimStart').addEventListener('change', function (event) {
      setTrimValues(Number(event.target.value), Number($('anTrimEnd').value));
    });
    $('anTrimEnd').addEventListener('change', function (event) {
      setTrimValues(Number($('anTrimStart').value), Number(event.target.value));
    });
    $('anTrimStartRange').addEventListener('input', function (event) {
      setTrimValues(Number(event.target.value), Number($('anTrimEnd').value));
    });
    $('anTrimEndRange').addEventListener('input', function (event) {
      setTrimValues(Number($('anTrimStart').value), Number(event.target.value));
    });
    document.querySelectorAll('[data-preset]').forEach(function (button) {
      button.addEventListener('click', function () {
        applyTrimPreset(Number(button.getAttribute('data-preset')) || 15);
      });
    });
    $('anTrimSaveBtn').addEventListener('click', saveTrim);
    $('anTrimCancelBtn').addEventListener('click', closeTrimmer);
    $('anTrimmerCloseBtn').addEventListener('click', closeTrimmer);
    $('anTrimmerModal').addEventListener('close', function () {
      state.trim = null;
    });

    initHeatmapEvents();
    initBranding();
  }

  function initBackToTop() {
    var btn = $('anBackToTopBtn');
    if (!btn) return;
    var THRESHOLD = 360;
    function syncVisibility() {
      var y = window.scrollY || document.documentElement.scrollTop || 0;
      var show = y > THRESHOLD;
      btn.classList.toggle('is-visible', show);
      btn.setAttribute('aria-hidden', show ? 'false' : 'true');
      btn.setAttribute('tabindex', show ? '0' : '-1');
    }
    btn.addEventListener('click', function () {
      var reduce = window.matchMedia && window.matchMedia('(prefers-reduced-motion: reduce)').matches;
      window.scrollTo({ top: 0, behavior: reduce ? 'auto' : 'smooth' });
    });
    window.addEventListener('scroll', syncVisibility, { passive: true });
    window.addEventListener('resize', syncVisibility, { passive: true });
    syncVisibility();
  }

  function init() {
    applyTheme(currentTheme(), false);
    initShell();
    initEvents();
    initBackToTop();
    loadHistory();

    var hash = window.location.hash || '';
    var match = /(?:^#a=|^#an-)([0-9a-f]{8,32})$/i.exec(hash);
    if (match) {
      loadAnalysis(match[1]).catch(function (error) {
        toast(error.message || 'Could not load that analysis.', 'error');
      });
    }
  }

  if (document.readyState === 'loading') document.addEventListener('DOMContentLoaded', init);
  else init();
})();
