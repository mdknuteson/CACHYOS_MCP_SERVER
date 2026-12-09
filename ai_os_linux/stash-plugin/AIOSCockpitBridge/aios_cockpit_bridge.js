/* AIOS Cockpit Bridge for Stash (v2)
 * - Standalone mode (window.parent === window, e.g. http://<host>:9999):
 *     Injects a sleek AI_OS Cockpit quick-launch bar so you can jump straight to the
 *     consistently styled AI Cockpit Stash studio (/stash?path=...), trigger Venice analysis
 *     & metadata update on the exact scene/image you are viewing, or open the REA tab.
 * - Embedded mode (inside AI_OS Cockpit /stash iframe):
 *     1. Injects the AI_OS Cockpit dark theme polish so Stash matches the Cockpit palette.
 *     2. Posts {src:'aios-stash', type:'context'} whenever route / playback position changes.
 *     3. Answers {src:'aios-cockpit', type:'capture', req} with current video frame or image JPEG.
 *     4. Answers {src:'aios-cockpit', type:'reload'} to refresh after metadata updates.
 */
(function () {
  'use strict';
  if (window.__aiosCockpitBridge) return;
  window.__aiosCockpitBridge = true;

  const IS_EMBEDDED = window.parent !== window;
  const MAX_EDGE = 1280;
  const ROUTE_RE = /^\/(scenes|images|galleries|performers|studios|tags|groups)\/(\d+)/;

  function hostAllowed(origin) {
    try {
      const h = new URL(origin).hostname;
      if (h === location.hostname || h === 'localhost') return true;
      if (/^(127\.|10\.|192\.168\.|172\.(1[6-9]|2\d|3[01])\.)/.test(h)) return true;
      if (/^100\.(6[4-9]|[7-9]\d|1[01]\d|12[0-7])\./.test(h)) return true;
      return /\.(local|ts\.net)$/.test(h);
    } catch (e) { return false; }
  }

  function cockpitOrigin() {
    const h = location.hostname || '192.168.8.222';
    if (/\.ts\.net$/i.test(h)) return `https://${h}:10000`;
    return `http://${h}:8100`;
  }

  /* ==================== STANDALONE STASH LAUNCHER BAR ==================== */
  if (!IS_EMBEDDED) {
    const injectLauncher = () => {
      if (document.getElementById('aios-cockpit-launcher')) return;
      const bar = document.createElement('div');
      bar.id = 'aios-cockpit-launcher';
      bar.style.cssText = [
        'position:fixed', 'right:14px', 'bottom:14px', 'z-index:99999',
        'display:flex', 'align-items:center', 'gap:6px', 'padding:6px 8px',
        'background:rgba(8,12,20,0.94)', 'backdrop-filter:blur(8px)',
        'border:1px solid rgba(56,189,248,0.45)', 'border-radius:999px',
        'box-shadow:0 8px 24px rgba(0,0,0,0.48)', 'font-family:system-ui,sans-serif',
      ].join(';');

      const mkBtn = (label, accent, onClick, title) => {
        const b = document.createElement('button');
        b.type = 'button';
        b.textContent = label;
        b.title = title;
        b.style.cssText = [
          'cursor:pointer', 'border-radius:999px', 'padding:5px 11px',
          'font-size:12px', 'font-weight:700', 'line-height:1.2',
          accent === 'neon'
            ? 'background:rgba(0,255,159,0.16);color:#00ff9f;border:1px solid rgba(0,255,159,0.55)'
            : accent === 'cyan'
              ? 'background:rgba(56,189,248,0.18);color:#38bdf8;border:1px solid rgba(56,189,248,0.55)'
              : 'background:rgba(30,41,59,0.9);color:#e2e8f0;border:1px solid rgba(148,163,184,0.3)',
        ].join(';');
        b.onclick = onClick;
        return b;
      };

      const curPath = () => encodeURIComponent(location.pathname + location.search);

      bar.appendChild(mkBtn(
        '🎬 AI Cockpit Stash',
        'cyan',
        () => window.open(`${cockpitOrigin()}/stash?path=${curPath()}`, '_blank', 'noopener'),
        'Open this exact Stash view inside the consistently styled AI_OS Cockpit'
      ));
      bar.appendChild(mkBtn(
        '👁 Venice Analyze & Tag',
        'neon',
        () => window.open(`${cockpitOrigin()}/stash?path=${curPath()}&vision=1&analyze=1`, '_blank', 'noopener'),
        'Open AI Cockpit Stash with Venice Vision & Stash Metadata updater on this item'
      ));
      bar.appendChild(mkBtn(
        '🔬 REA',
        'ghost',
        () => window.open(`${cockpitOrigin()}/rea`, '_blank', 'noopener'),
        'Open REA Reverse Engineering tab in AI_OS Cockpit'
      ));

      document.body && document.body.appendChild(bar);
    };

    if (document.readyState === 'loading') {
      document.addEventListener('DOMContentLoaded', injectLauncher);
    } else {
      injectLauncher();
    }
    setInterval(injectLauncher, 3000);
    return;
  }

  /* ==================== EMBEDDED MODE: AI_OS COCKPIT THEME POLISH ==================== */
  const injectCockpitTheme = () => {
    if (document.getElementById('aios-cockpit-stash-theme')) return;
    const style = document.createElement('style');
    style.id = 'aios-cockpit-stash-theme';
    style.textContent = `
      body, .main, .container-fluid { background-color: #080c14 !important; color: #e2e8f0 !important; }
      .top-nav, .navbar, .bg-dark { background-color: #0b111d !important; border-bottom: 1px solid rgba(56,189,248,0.22) !important; }
      .card, .modal-content, .dropdown-menu, .popover, .scene-card, .image-card, .performer-card {
        background-color: #0f172a !important;
        border-color: rgba(148,163,184,0.2) !important;
        color: #e2e8f0 !important;
      }
      .btn-primary { background-color: #0284c7 !important; border-color: #38bdf8 !important; }
      .btn-primary:hover { background-color: #0369a1 !important; }
      .nav-tabs .nav-link.active, .nav-pills .nav-link.active {
        background-color: rgba(56,189,248,0.2) !important;
        border-color: #38bdf8 !important;
        color: #38bdf8 !important;
      }
      .form-control, .custom-select, .text-input, .react-select__control {
        background-color: #080c14 !important;
        border-color: rgba(148,163,184,0.28) !important;
        color: #e2e8f0 !important;
      }
      .tag-item, .badge-secondary {
        background-color: rgba(56,189,248,0.16) !important;
        border: 1px solid rgba(56,189,248,0.32) !important;
        color: #bae6fd !important;
      }
      ::-webkit-scrollbar { width: 8px; height: 8px; }
      ::-webkit-scrollbar-track { background: #080c14; }
      ::-webkit-scrollbar-thumb { background: rgba(56,189,248,0.3); border-radius: 6px; }
    `;
    (document.head || document.documentElement).appendChild(style);
  };
  injectCockpitTheme();

  /* ==================== EMBEDDED MODE: CONTEXT & CAPTURE BRIDGE ==================== */
  function currentVideo() {
    const vids = Array.from(document.querySelectorAll('video'));
    return vids.find((v) => v.videoWidth > 0 && v.readyState >= 2) || vids[0] || null;
  }

  function mainImage() {
    const imgs = Array.from(document.querySelectorAll('img')).filter((i) => {
      const r = i.getBoundingClientRect();
      return i.naturalWidth > 200 && r.width > 150 && r.height > 150 && r.bottom > 0 && r.top < innerHeight;
    });
    const pref = imgs.find((i) => i.closest('.Lightbox, .image-container, .image-image, .lightbox-image'));
    if (pref) return pref;
    imgs.sort((a, b) => b.getBoundingClientRect().width * b.getBoundingClientRect().height - a.getBoundingClientRect().width * a.getBoundingClientRect().height);
    return imgs[0] || null;
  }

  function context() {
    const m = ROUTE_RE.exec(location.pathname);
    const kind = m ? m[1] : 'other';
    const id = m ? Number(m[2]) : null;
    const v = currentVideo();
    const hasVideo = !!(v && v.videoWidth > 0 && kind === 'scenes');
    const img = !hasVideo ? mainImage() : null;
    return {
      src: 'aios-stash', type: 'context',
      kind, id, path: location.pathname + location.search,
      title: (document.title || '').replace(/\s*\|\s*Stash\s*$/i, ''),
      has_video: hasVideo,
      t: hasVideo ? Math.round(v.currentTime * 100) / 100 : null,
      duration: hasVideo && isFinite(v.duration) ? Math.round(v.duration) : null,
      paused: hasVideo ? v.paused : null,
      has_image: !!img,
    };
  }

  let lastSig = '';
  function publish(force) {
    const c = context();
    const sig = [c.kind, c.id, c.has_video, c.has_image, c.t === null ? '' : Math.floor(c.t), c.paused].join('|');
    if (!force && sig === lastSig) return;
    lastSig = sig;
    try { window.parent.postMessage(c, '*'); } catch (e) { /* parent gone */ }
  }

  function drawToJpeg(source, w, h) {
    const scale = Math.min(1, MAX_EDGE / Math.max(w, h));
    const cw = Math.max(1, Math.round(w * scale)), ch = Math.max(1, Math.round(h * scale));
    const canvas = document.createElement('canvas');
    canvas.width = cw; canvas.height = ch;
    canvas.getContext('2d').drawImage(source, 0, 0, cw, ch);
    return { data_url: canvas.toDataURL('image/jpeg', 0.85), w: cw, h: ch };
  }

  function capture(req) {
    const c = context();
    const reply = { src: 'aios-stash', type: 'frame', req, kind: c.kind, id: c.id, t: c.t, title: c.title, path: c.path, ok: false };
    try {
      if (c.has_video) {
        const v = currentVideo();
        Object.assign(reply, drawToJpeg(v, v.videoWidth, v.videoHeight), { ok: true, source: 'video' });
      } else {
        const img = mainImage();
        if (!img) { reply.error = 'No video or large image is visible in Stash right now'; }
        else { Object.assign(reply, drawToJpeg(img, img.naturalWidth, img.naturalHeight), { ok: true, source: 'image' }); }
      }
    } catch (e) {
      reply.error = 'Capture failed: ' + (e && e.message ? e.message : e);
    }
    return reply;
  }

  window.addEventListener('message', (ev) => {
    if (ev.source !== window.parent || !hostAllowed(ev.origin)) return;
    const d = ev.data;
    if (!d || d.src !== 'aios-cockpit') return;
    if (d.type === 'hello') { injectCockpitTheme(); publish(true); }
    else if (d.type === 'capture') ev.source.postMessage(capture(d.req), ev.origin);
    else if (d.type === 'reload') location.reload();
  });

  setInterval(() => publish(false), 800);
  window.addEventListener('popstate', () => publish(true));
  document.addEventListener('play', () => publish(true), true);
  document.addEventListener('pause', () => publish(true), true);
  document.addEventListener('seeked', () => publish(true), true);
  publish(true);
})();
