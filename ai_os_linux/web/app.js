let ALL_WORKFLOWS = {};
let ALL_GALLERY_ITEMS = []; // flattened [{url, thumb, mime, path, prompt, workflow, seed, status}]
let GALLERY_FILTER = 'all';
let FAVORITES = new Set();
let PENDING_REFS = [];
let LIGHTBOX_LIST = [];
let LIGHTBOX_IDX = 0;
let TOAST_TIMER = null;
let GALLERY_POLL = null;
let TTS_ENABLED = false;
let VOICE_ID = localStorage.getItem('aios_voice_id') || 'am_fenrir';
let ACTIVE_AUDIO = null;
let MEDIA_REC = null;
let MEDIA_CHUNKS = [];
let MEDIA_STREAM = null;
let SOUND_ENABLED = localStorage.getItem('aios_sound') !== '0';
let VOICE_REC = null;
let ACTIVE_PERSONA = 'ginger';
let AVATAR_THUMB_URL = '/api/personal/avatar/file?slot=persona&thumb=1';
let LAST_RENDER_PATH = null;

function escHtml(s) {
  return String(s || '').replace(/[&<>"']/g, c => ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
}

function formatRichText(raw) {
  const safe = escHtml(raw || '');
  const paras = safe.split(/\n{2,}/);
  return paras.map(p => {
    let h = p
      .replace(/`([^`]+)`/g, '<code>$1</code>')
      .replace(/\*\*([^*]+)\*\*/g, '<strong>$1</strong>')
      .replace(/(^|[^*])\*([^*\n]+)\*/g, '$1<em>$2</em>')
      .replace(/\n/g, '<br/>');
    return `<p>${h}</p>`;
  }).join('');
}

function haptic(ms = 12) {
  try { if (navigator.vibrate) navigator.vibrate(ms); } catch (e) {}
}

function playChime(freq = 528) {
  if (!SOUND_ENABLED) return;
  try {
    const ctx = new (window.AudioContext || window.webkitAudioContext)();
    const o = ctx.createOscillator();
    const g = ctx.createGain();
    o.type = 'sine';
    o.frequency.setValueAtTime(freq, ctx.currentTime);
    o.frequency.exponentialRampToValueAtTime(freq * 1.45, ctx.currentTime + 0.16);
    g.gain.setValueAtTime(0.06, ctx.currentTime);
    g.gain.exponentialRampToValueAtTime(0.001, ctx.currentTime + 0.34);
    o.connect(g); g.connect(ctx.destination);
    o.start(); o.stop(ctx.currentTime + 0.35);
  } catch (e) {}
}

function toggleSound() {
  SOUND_ENABLED = !SOUND_ENABLED;
  localStorage.setItem('aios_sound', SOUND_ENABLED ? '1' : '0');
  updateSoundBtn();
  if (SOUND_ENABLED) playChime(600);
  showToast(SOUND_ENABLED ? 'Render chime ON' : 'Render chime muted');
}

function updateSoundBtn() {
  const b = document.getElementById('sound-btn');
  if (!b) return;
  b.textContent = SOUND_ENABLED ? '🔔' : '🔕';
  b.classList.toggle('primary', SOUND_ENABLED);
}

function setVibe(vibe) {
  document.body.setAttribute('data-vibe', vibe);
  localStorage.setItem('aios_vibe', vibe);
  document.querySelectorAll('.vibe-dot').forEach(d => d.classList.toggle('active', d.getAttribute('data-vibe') === vibe));
  haptic(10);
}

function setPresenceLive(isLive) {
  const ring = document.getElementById('hdr-avatar-ring');
  if (ring) ring.classList.toggle('live', !!isLive);
}

function showToast(msg) {
  const el = document.getElementById('toast');
  if (!el) return;
  el.textContent = msg;
  el.classList.add('show');
  if (TOAST_TIMER) clearTimeout(TOAST_TIMER);
  TOAST_TIMER = setTimeout(() => el.classList.remove('show'), 2600);
}

async function copyText(text) {
  if (!text) return false;
  let ok = false;
  if (navigator.clipboard && window.isSecureContext) {
    try { await navigator.clipboard.writeText(text); ok = true; } catch (e) {}
  }
  if (!ok) {
    try {
      const ta = document.createElement('textarea');
      ta.value = text;
      ta.setAttribute('readonly', '');
      ta.style.cssText = 'position:fixed;top:-9999px;left:-9999px';
      document.body.appendChild(ta);
      ta.select();
      ok = document.execCommand('copy');
      document.body.removeChild(ta);
    } catch (e) {}
  }
  fetch('/api/clipboard', { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ text: String(text) }) }).catch(() => {});
  return ok;
}

function setMobileTab(tab) {
  document.body.setAttribute('data-active-tab', tab);
  document.querySelectorAll('.mobile-nav button[data-nav]').forEach(b => {
    b.classList.toggle('active', b.getAttribute('data-nav') === tab);
  });
  haptic(8);
  window.scrollTo({ top: 0, behavior: 'instant' });
}

function toggleChatControls(forceOpen) {
  const box = document.getElementById('chat-controls');
  const btn = document.getElementById('mob-ctrl-btn');
  if (!box || !btn) return;
  const collapsed = typeof forceOpen === 'boolean' ? !forceOpen : !box.classList.contains('collapsed');
  box.classList.toggle('collapsed', collapsed);
  btn.textContent = collapsed ? 'Controls ▸' : 'Controls ▾';
}

/* ==================== PIN AUTH ==================== */
async function checkAuth() {
  try {
    const r = await fetch('/api/auth/status').then(x => x.json());
    if ((r.pin_enabled || r.locked) && !r.authenticated) {
      const hint = document.querySelector('#pin-gate .pin-card div');
      const noPin = !r.pin_enabled;
      if (hint) hint.textContent = noPin ? (r.locked_reason || 'LAN access is locked. Set a PIN from the tailnet or localhost (Ops -> Security).') : 'Enter your PIN to unlock this session';
      document.getElementById('pin-input').style.display = noPin ? 'none' : '';
      document.querySelector('#pin-gate .pin-card button').style.display = noPin ? 'none' : '';
      document.getElementById('pin-gate').classList.add('open');
      if (!noPin) document.getElementById('pin-input').focus();
      return false;
    }
    document.getElementById('pin-gate').classList.remove('open');
    return true;
  } catch (e) { return true; }
}

async function submitPinLogin() {
  const pin = document.getElementById('pin-input').value.trim();
  const r = await fetch('/api/auth/login', {
    method: 'POST', headers: {'Content-Type': 'application/json'},
    body: JSON.stringify({ pin })
  }).then(x => x.json());
  if (r.ok) {
    document.getElementById('pin-input').value = '';
    document.getElementById('pin-gate').classList.remove('open');
    bootStudio();
  } else { showToast(r.error || 'Wrong PIN'); haptic(40); }
}

/* ==================== FAVORITES ==================== */
async function loadFavorites() {
  try {
    const r = await fetch('/api/media/favorites').then(x => x.json());
    FAVORITES = new Set(r.favorites || []);
  } catch (e) {}
}

async function toggleFavorite(pathStr, btnEl) {
  if (!pathStr) return;
  haptic(14);
  const r = await fetch('/api/media/favorites', {
    method: 'POST', headers: {'Content-Type': 'application/json'},
    body: JSON.stringify({ path: pathStr })
  }).then(x => x.json());
  if (r.ok) {
    FAVORITES = new Set(r.favorites || []);
    if (btnEl) {
      btnEl.classList.toggle('liked', r.liked);
      btnEl.textContent = r.liked ? '♥' : '♡';
    }
    renderGalleryDom();
    if (document.getElementById('media-lightbox').classList.contains('open')) renderLightboxCurrent();
    showToast(r.liked ? 'Saved to ♥ Favorites' : 'Removed from Favorites');
  }
}

/* ==================== SWIPEABLE LIGHTBOX ==================== */
function openGalleryLightbox(pathStr) {
  const filtered = getFilteredGalleryItems();
  const idx = Math.max(0, filtered.findIndex(x => x.path === pathStr));
  LIGHTBOX_LIST = filtered.length ? filtered : [];
  LIGHTBOX_IDX = idx;
  renderLightboxCurrent();
  document.getElementById('media-lightbox').classList.add('open');
}

function openSingleLightbox(url, mime, pathStr, caption) {
  if (pathStr && ALL_GALLERY_ITEMS.some(x => x.path === pathStr)) {
    openGalleryLightbox(pathStr);
    return;
  }
  LIGHTBOX_LIST = [{ url, mime: mime || 'image/png', path: pathStr || null, prompt: caption || '' }];
  LIGHTBOX_IDX = 0;
  renderLightboxCurrent();
  document.getElementById('media-lightbox').classList.add('open');
}

function renderLightboxCurrent() {
  const item = LIGHTBOX_LIST[LIGHTBOX_IDX];
  if (!item) return;
  const wrap = document.getElementById('lb-media-wrap');
  const isVid = (item.mime || '').startsWith('video/');
  wrap.innerHTML = isVid
    ? `<video src="${item.url}" controls autoplay playsinline></video>`
    : `<img src="${item.url}" alt="Full render" />`;
  document.getElementById('lb-open').href = item.url;
  document.getElementById('lb-caption').textContent = item.prompt || '';
  document.getElementById('lb-counter').textContent = LIGHTBOX_LIST.length > 1 ? `${LIGHTBOX_IDX + 1} / ${LIGHTBOX_LIST.length}` : '';
  document.getElementById('lb-meta').textContent = item.workflow ? `${item.workflow} · seed ${item.seed || '?'}` : '';
  document.getElementById('lb-prev').style.display = LIGHTBOX_LIST.length > 1 ? 'flex' : 'none';
  document.getElementById('lb-next').style.display = LIGHTBOX_LIST.length > 1 ? 'flex' : 'none';
  document.getElementById('lb-ref').style.display = item.path ? 'inline-block' : 'none';
  document.getElementById('lb-anim').style.display = (item.path && !isVid) ? 'inline-block' : 'none';
  const favBtn = document.getElementById('lb-fav');
  if (item.path) {
    const liked = FAVORITES.has(item.path);
    favBtn.style.display = 'inline-block';
    favBtn.classList.toggle('liked', liked);
    favBtn.textContent = liked ? '♥ Fav' : '♡ Fav';
  } else {
    favBtn.style.display = 'none';
  }
}

function stepLightbox(dir) {
  if (LIGHTBOX_LIST.length < 2) return;
  LIGHTBOX_IDX = (LIGHTBOX_IDX + dir + LIGHTBOX_LIST.length) % LIGHTBOX_LIST.length;
  haptic(8);
  renderLightboxCurrent();
}

function closeLightbox() {
  document.getElementById('media-lightbox').classList.remove('open');
  document.getElementById('lb-media-wrap').innerHTML = '';
}

function toggleLightboxFav() {
  const item = LIGHTBOX_LIST[LIGHTBOX_IDX];
  if (item && item.path) toggleFavorite(item.path, null);
}

function useLightboxAsRef() {
  const item = LIGHTBOX_LIST[LIGHTBOX_IDX];
  if (!item || !item.path) return;
  addPendingRef(item.path, item.thumb || item.url, item.path.split('/').pop());
  closeLightbox();
  setMobileTab('chat');
  document.getElementById('pm-in').focus();
}

async function animateLightboxMedia() {
  const item = LIGHTBOX_LIST[LIGHTBOX_IDX];
  if (!item || !item.path) return;
  const path = item.path;
  closeLightbox();
  await triggerAnimatePath(path, null, null);
}

/* Touch swipe support in Lightbox */
let _touchX = 0;
document.getElementById('lightbox-stage').addEventListener('touchstart', e => {
  _touchX = e.changedTouches[0].clientX;
}, { passive: true });
document.getElementById('lightbox-stage').addEventListener('touchend', e => {
  const dx = e.changedTouches[0].clientX - _touchX;
  if (Math.abs(dx) > 48) stepLightbox(dx < 0 ? 1 : -1);
}, { passive: true });

/* ==================== PENDING PHOTO REFS ==================== */
function addPendingRef(path, thumbUrl, name) {
  if (!path || PENDING_REFS.some(x => x.path === path)) return;
  PENDING_REFS.push({ path, thumbUrl: thumbUrl || ('/api/media/file?path=' + encodeURIComponent(path)), name: name || path.split('/').pop() });
  renderPendingRefs();
  haptic(10);
  showToast('Attached frame to next message');
}

function removePendingRef(path) {
  PENDING_REFS = PENDING_REFS.filter(x => x.path !== path);
  renderPendingRefs();
}

function renderPendingRefs() {
  const el = document.getElementById('pending-refs');
  if (!PENDING_REFS.length) { el.innerHTML = ''; return; }
  el.innerHTML = PENDING_REFS.map(r =>
    `<span class="ref-chip"><img src="${r.thumbUrl}" alt="" /><span>${escHtml(r.name.slice(0, 18))}</span>` +
    `<button class="sm ghost" style="padding:1px 6px;min-height:24px" onclick='removePendingRef(${JSON.stringify(r.path)})'>✕</button></span>`
  ).join('');
}

function uploadChatPhoto(ev) {
  const f = ev.target.files && ev.target.files[0];
  ev.target.value = '';
  if (!f) return;
  const reader = new FileReader();
  reader.onload = async () => {
    showToast('Uploading photo...');
    const r = await fetch('/api/media/upload_ref', {
      method: 'POST', headers: {'Content-Type': 'application/json'},
      body: JSON.stringify({ image_b64: reader.result, filename: f.name })
    }).then(x => x.json());
    if (r.ok && r.path) {
      addPendingRef(r.path, '/api/media/file?path=' + encodeURIComponent(r.thumb || r.path), r.filename);
    } else { showToast('Upload error: ' + (r.error || 'failed')); }
  };
  reader.readAsDataURL(f);
}

/* ==================== LOCAL NEURAL VOICE (KOKORO TTS + WHISPER STT) ==================== */
function setVoiceId(v) {
  VOICE_ID = v || 'am_fenrir';
  localStorage.setItem('aios_voice_id', VOICE_ID);
  showToast('Neural voice set: ' + VOICE_ID);
}

function toggleTts() {
  TTS_ENABLED = !TTS_ENABLED;
  const b = document.getElementById('tts-btn');
  b.textContent = TTS_ENABLED ? '🔊' : '🔇';
  b.classList.toggle('primary', TTS_ENABLED);
  if (!TTS_ENABLED) {
    if (ACTIVE_AUDIO) { try { ACTIVE_AUDIO.pause(); } catch (e) {} ACTIVE_AUDIO = null; }
    if (window.speechSynthesis) window.speechSynthesis.cancel();
  }
  showToast(TTS_ENABLED ? `Neural Voice ON (${VOICE_ID})` : 'Neural Voice OFF');
}

async function speakText(text, force = false) {
  if ((!TTS_ENABLED && !force) || !text) return;
  try {
    if (ACTIVE_AUDIO) { ACTIVE_AUDIO.pause(); ACTIVE_AUDIO = null; }
    const resp = await fetch('/api/voice/tts', {
      method: 'POST', headers: {'Content-Type': 'application/json'},
      body: JSON.stringify({ text: text.slice(0, 1100), voice: VOICE_ID, speed: 0.96 })
    });
    if (resp.ok) {
      const blob = await resp.blob();
      const url = URL.createObjectURL(blob);
      const audio = new Audio(url);
      ACTIVE_AUDIO = audio;
      audio.onended = () => { URL.revokeObjectURL(url); if (ACTIVE_AUDIO === audio) ACTIVE_AUDIO = null; };
      await audio.play();
      return;
    }
  } catch (e) {}
  if (window.speechSynthesis) {
    try {
      window.speechSynthesis.cancel();
      const u = new SpeechSynthesisUtterance(text.replace(/[*_`#]+/g, '').slice(0, 600));
      u.rate = 0.96; u.pitch = 0.86;
      window.speechSynthesis.speak(u);
    } catch (e) {}
  }
}

async function toggleVoiceMic() {
  const btn = document.getElementById('mic-btn');
  // Stop active recording -> send to private local Whisper STT
  if (MEDIA_REC && MEDIA_REC.state === 'recording') {
    MEDIA_REC.stop();
    btn.classList.remove('mic-live');
    return;
  }
  if (navigator.mediaDevices && navigator.mediaDevices.getUserMedia && window.MediaRecorder) {
    try {
      MEDIA_STREAM = await navigator.mediaDevices.getUserMedia({ audio: true });
      MEDIA_CHUNKS = [];
      const mimeType = MediaRecorder.isTypeSupported('audio/webm;codecs=opus')
        ? 'audio/webm;codecs=opus'
        : (MediaRecorder.isTypeSupported('audio/mp4') ? 'audio/mp4' : '');
      const rec = mimeType ? new MediaRecorder(MEDIA_STREAM, { mimeType }) : new MediaRecorder(MEDIA_STREAM);
      MEDIA_REC = rec;
      rec.ondataavailable = e => { if (e.data && e.data.size > 0) MEDIA_CHUNKS.push(e.data); };
      rec.onstop = async () => {
        if (MEDIA_STREAM) { MEDIA_STREAM.getTracks().forEach(t => t.stop()); MEDIA_STREAM = null; }
        const blob = new Blob(MEDIA_CHUNKS, { type: rec.mimeType || 'audio/webm' });
        MEDIA_CHUNKS = [];
        MEDIA_REC = null;
        if (blob.size < 200) return;
        showToast('Transcribing locally (Whisper)...');
        const reader = new FileReader();
        reader.onload = async () => {
          const ext = (blob.type || '').includes('mp4') ? 'mic.mp4' : 'mic.webm';
          const r = await fetch('/api/voice/stt', {
            method: 'POST', headers: {'Content-Type': 'application/json'},
            body: JSON.stringify({ audio_b64: reader.result, filename: ext })
          }).then(x => x.json());
          if (r.ok && r.text) {
            const inp = document.getElementById('pm-in');
            inp.value = (inp.value ? inp.value + ' ' : '') + r.text;
            inp.focus();
            showToast(`Heard (${r.elapsed_ms}ms)`);
          } else {
            showToast('STT: ' + (r.error || 'no speech detected'));
          }
        };
        reader.readAsDataURL(blob);
      };
      rec.start();
      btn.classList.add('mic-live');
      haptic(15);
      showToast('Listening — tap 🎙 again to stop');
      return;
    } catch (e) {
      showToast('Mic permission required (use Tailscale HTTPS URL)');
      return;
    }
  }
  // Fallback to browser SpeechRecognition
  const SR = window.SpeechRecognition || window.webkitSpeechRecognition;
  if (!SR) { showToast('Voice mic requires Tailscale HTTPS URL'); return; }
  if (VOICE_REC) { VOICE_REC.stop(); VOICE_REC = null; btn.classList.remove('mic-live'); return; }
  const rec = new SR();
  rec.lang = 'en-US'; rec.interimResults = true; rec.continuous = false;
  VOICE_REC = rec;
  btn.classList.add('mic-live'); haptic(15);
  const inp = document.getElementById('pm-in');
  const base = inp.value ? inp.value + ' ' : '';
  rec.onresult = e => {
    let t = '';
    for (let i = 0; i < e.results.length; i++) t += e.results[i][0].transcript;
    inp.value = (base + t).trim();
  };
  rec.onend = () => { VOICE_REC = null; btn.classList.remove('mic-live'); };
  rec.onerror = () => { VOICE_REC = null; btn.classList.remove('mic-live'); showToast('Mic blocked — use Tailscale HTTPS'); };
  rec.start();
}

/* ==================== SHIMMER + INLINE VISUAL REVEAL ==================== */
function showShimmerSlot(slotEl, label) {
  const start = Date.now();
  slotEl.innerHTML = `<div class="render-shimmer"><div>✨ ${escHtml(label || 'Developing NSFW frame...')}</div><div class="sh-t" style="font-size:0.72rem;opacity:0.75">0.0s</div></div>`;
  const timer = setInterval(() => {
    const tEl = slotEl.querySelector('.sh-t');
    if (!tEl) { clearInterval(timer); return; }
    tEl.textContent = ((Date.now() - start) / 1000).toFixed(1) + 's · Venice uncensored';
  }, 200);
  slotEl._shimmerTimer = timer;
}

function clearShimmerSlot(slotEl) {
  if (slotEl && slotEl._shimmerTimer) { clearInterval(slotEl._shimmerTimer); slotEl._shimmerTimer = null; }
}

function renderMediaSlot(slotEl, m, msgId, notifyOnDone = false) {
  const outs = m.outputs || [];
  if (m.status === 'done' && outs.length) {
    clearShimmerSlot(slotEl);
    setPresenceLive(false);
    const o = outs[0];
    LAST_RENDER_PATH = o.path;
    const fullUrl = '/api/media/file?path=' + encodeURIComponent(o.path);
    const thumbUrl = '/api/media/file?path=' + encodeURIComponent(o.thumb || o.path);
    const isVid = (o.mime || '').startsWith('video/');
    const liked = FAVORITES.has(o.path);
    const mediaTag = isVid
      ? `<video src="${fullUrl}" controls playsinline onclick='openSingleLightbox(${JSON.stringify(fullUrl)},${JSON.stringify(o.mime)},${JSON.stringify(o.path)},${JSON.stringify(m.prompt||"")})'></video>`
      : `<img src="${thumbUrl}" loading="lazy" onclick='openSingleLightbox(${JSON.stringify(fullUrl)},${JSON.stringify(o.mime||"image/png")},${JSON.stringify(o.path)},${JSON.stringify(m.prompt||"")})' title="Tap for swipeable full screen" />`;
    slotEl.innerHTML =
      `<div class="mhdr"><span>${escHtml(m.workflow || m.backend)} · seed ${(m.params||{}).seed || '?'}</span><span>NSFW ✓</span></div>` +
      mediaTag +
      `<div class="msg-actions">` +
      `<button class="sm ${liked ? 'liked' : 'ghost'}" onclick='toggleFavorite(${JSON.stringify(o.path)}, this)'>${liked ? '♥' : '♡'}</button>` +
      `<button class="sm" onclick='rerollMedia(${JSON.stringify(m.prompt||"")},${JSON.stringify(m.kind||"image")},${JSON.stringify(msgId||"")},this)'>🎲 Re-roll</button>` +
      (!isVid ? `<button class="sm" onclick='addPendingRef(${JSON.stringify(o.path)},${JSON.stringify(thumbUrl)},${JSON.stringify(o.path.split("/").pop())});document.getElementById("pm-in").focus()'>✏️ Edit</button>` : '') +
      (!isVid ? `<button class="sm accent" onclick='triggerAnimatePath(${JSON.stringify(o.path)},${JSON.stringify(msgId||"")},this)'>🎬 Animate 5s</button>` : '') +
      `</div>`;
    if (notifyOnDone) { playChime(587); haptic(20); }
    return true;
  }
  if (m.status === 'failed' || m.status === 'canceled') {
    clearShimmerSlot(slotEl);
    setPresenceLive(false);
    slotEl.innerHTML = `<div class="mhdr" style="color:var(--red)">Render ${escHtml(m.status)}: ${escHtml(m.error || '')}</div>`;
    return true;
  }
  if (!slotEl.querySelector('.render-shimmer')) showShimmerSlot(slotEl, `Rendering ${m.workflow || m.kind || 'image'}...`);
  return false;
}

function pollInlineMedia(mediaJobId, slotEl, msgId) {
  setPresenceLive(true);
  const tick = async () => {
    try {
      const m = await fetch('/api/media/jobs/' + encodeURIComponent(mediaJobId)).then(x => x.json());
      if (renderMediaSlot(slotEl, m, msgId, true)) {
        await refreshGallery();
        const log = document.getElementById('pm-log');
        log.scrollTop = log.scrollHeight;
        return;
      }
      setTimeout(tick, 1800);
    } catch (e) { setTimeout(tick, 3000); }
  };
  setTimeout(tick, 1100);
}

async function rerollMedia(prompt, kind, msgId, btnEl) {
  if (btnEl.disabled) return;
  btnEl.disabled = true; btnEl.textContent = 'Rolling...'; haptic(12);
  const slot = document.createElement('div');
  slot.className = 'inline-media';
  showShimmerSlot(slot, 'Re-rolling new seed...');
  btnEl.closest('.msg').appendChild(slot);
  const r = await fetch('/api/media/generate', {
    method: 'POST', headers: {'Content-Type': 'application/json'},
    body: JSON.stringify({
      prompt, kind: kind || 'image', backend: 'venice',
      use_self_ref: document.getElementById('media-use-self').checked,
      use_user_ref: document.getElementById('pm-use-user-ref').checked,
      job_id: document.getElementById('pm-conv').value.trim() || 'ginger-main',
      attach_msg_id: msgId || null
    })
  }).then(x => x.json());
  if (r.media_job_id) { pollInlineMedia(r.media_job_id, slot, msgId); scheduleGalleryPoll(); }
  else { clearShimmerSlot(slot); slot.innerHTML = `<div class="mhdr" style="color:var(--red)">${escHtml(r.error || 'failed')}</div>`; }
  setTimeout(() => { btnEl.disabled = false; btnEl.textContent = '🎲 Re-roll'; }, 3500);
}

async function triggerAnimatePath(imgPath, msgId, btnEl) {
  if (btnEl && btnEl.disabled) return;
  if (btnEl) { btnEl.disabled = true; btnEl.textContent = 'Animating...'; }
  haptic(15);
  let slot = null;
  if (btnEl && btnEl.closest('.msg')) {
    slot = document.createElement('div');
    slot.className = 'inline-media';
    showShimmerSlot(slot, 'Generating 5s Wan 3.0 NSFW video...');
    btnEl.closest('.msg').appendChild(slot);
  } else {
    showToast('Generating 5s Wan 3.0 NSFW video...');
  }
  const r = await fetch('/api/media/generate', {
    method: 'POST', headers: {'Content-Type': 'application/json'},
    body: JSON.stringify({
      prompt: 'smooth natural cinematic motion, realistic breathing, warm drifting cigar smoke, intimate candid realism',
      kind: 'video', backend: 'venice', workflow: 'venice_i2v',
      use_self_ref: false, refs: [imgPath],
      job_id: document.getElementById('pm-conv').value.trim() || 'ginger-main',
      attach_msg_id: msgId || null
    })
  }).then(x => x.json());
  if (r.media_job_id) {
    if (slot) pollInlineMedia(r.media_job_id, slot, msgId);
    else { setMobileTab('gallery'); await refreshGallery(); }
    scheduleGalleryPoll();
  } else {
    if (slot) { clearShimmerSlot(slot); slot.innerHTML = `<div class="mhdr" style="color:var(--red)">${escHtml(r.error || 'failed')}</div>`; }
    else showToast('Video error: ' + (r.error || 'failed'));
  }
  if (btnEl) setTimeout(() => { btnEl.disabled = false; btnEl.textContent = '🎬 Animate 5s'; }, 4000);
}

function animateLatestRender() {
  const target = LAST_RENDER_PATH || (ALL_GALLERY_ITEMS.find(x => !(x.mime || '').startsWith('video/')) || {}).path;
  if (!target) { showToast('Draw a picture first, then hit Animate!'); return; }
  triggerAnimatePath(target, null, null);
}

async function drawFromMessage(replyText, msgId, btnEl) {
  if (btnEl.disabled) return;
  btnEl.disabled = true;
  const orig = btnEl.textContent;
  btnEl.textContent = 'Directing...'; haptic(12);
  const slot = document.createElement('div');
  slot.className = 'inline-media';
  showShimmerSlot(slot, 'Visual Director framing NSFW shot...');
  btnEl.closest('.msg').appendChild(slot);
  const r = await fetch('/api/media/generate', {
    method: 'POST', headers: {'Content-Type': 'application/json'},
    body: JSON.stringify({
      prompt: replyText, direct_prompt: true, kind: 'image', backend: 'venice',
      use_self_ref: document.getElementById('media-use-self').checked,
      use_user_ref: document.getElementById('pm-use-user-ref').checked,
      refs: PENDING_REFS.map(x => x.path),
      job_id: document.getElementById('pm-conv').value.trim() || 'ginger-main',
      attach_msg_id: msgId || null
    })
  }).then(x => x.json());
  if (r.media_job_id) {
    pollInlineMedia(r.media_job_id, slot, msgId);
    scheduleGalleryPoll();
    btnEl.textContent = 'Rendered ✓';
    setTimeout(() => { btnEl.disabled = false; btnEl.textContent = orig; }, 4000);
  } else {
    clearShimmerSlot(slot);
    slot.innerHTML = `<div class="mhdr" style="color:var(--red)">${escHtml(r.error || 'failed')}</div>`;
    btnEl.disabled = false; btnEl.textContent = orig;
  }
}

/* ==================== CHAT TIMELINE & SSE STREAMING ==================== */
function appendFollowUpBar(msgDiv, cleanText, msgId) {
  const acts = document.createElement('div');
  acts.className = 'msg-actions';
  const bSpeak = document.createElement('button');
  bSpeak.className = 'sm ghost';
  bSpeak.textContent = '🔊 Hear';
  bSpeak.onclick = () => { haptic(8); speakText(cleanText, true); };
  const bDraw = document.createElement('button');
  bDraw.className = 'sm';
  bDraw.textContent = '🎨 Draw this';
  bDraw.onclick = () => drawFromMessage(cleanText, msgId, bDraw);
  const bCloser = document.createElement('button');
  bCloser.className = 'sm ghost';
  bCloser.textContent = '🔍 Closer';
  bCloser.onclick = () => fireSpark('Move in closer — stay right in this moment, keep going, and draw a tighter intimate angle.');
  const bMore = document.createElement('button');
  bMore.className = 'sm ghost';
  bMore.textContent = '🔥 Keep going';
  bMore.onclick = () => fireSpark('Don\'t stop there — keep going, turn up the heat.');
  acts.appendChild(bSpeak);
  acts.appendChild(bDraw);
  acts.appendChild(bCloser);
  acts.appendChild(bMore);
  msgDiv.appendChild(acts);
}

function createMsgEl(role, headerLeft, headerRight, bodyText, msgId, attachments, showFollowUps = true) {
  const log = document.getElementById('pm-log');
  const row = document.createElement('div');
  row.className = 'msg-row ' + (role === 'user' ? 'user' : 'bot');

  if (role === 'bot') {
    const av = document.createElement('img');
    av.className = 'msg-mini-av';
    av.src = AVATAR_THUMB_URL;
    av.onerror = () => { av.style.display = 'none'; };
    av.onclick = () => openSingleLightbox(`/api/personal/avatar/file?slot=persona&persona_id=${encodeURIComponent(ACTIVE_PERSONA)}`, 'image/png', null, ACTIVE_PERSONA);
    row.appendChild(av);
  }

  const div = document.createElement('div');
  div.className = 'msg ' + (role === 'user' ? 'user' : 'bot');
  const hdr = document.createElement('div');
  hdr.className = 'mhdr';
  hdr.innerHTML = `<span>${escHtml(headerLeft)}</span><span>${escHtml(headerRight || '')}</span>`;
  const body = document.createElement('div');
  body.className = 'mbody';
  body.innerHTML = bodyText ? formatRichText(bodyText) : '';
  div.appendChild(hdr);
  div.appendChild(body);

  if (role === 'user' && (attachments || []).length) {
    const strip = document.createElement('div');
    strip.className = 'user-upload-strip';
    for (const a of attachments) {
      if (a.path) {
        const u = '/api/media/file?path=' + encodeURIComponent(a.path);
        const img = document.createElement('img');
        img.src = u;
        img.onclick = () => openSingleLightbox(u, 'image/png', a.path, 'Attached reference');
        strip.appendChild(img);
      }
    }
    div.appendChild(strip);
  }

  if (role === 'bot' && bodyText && showFollowUps) {
    appendFollowUpBar(div, bodyText, msgId);
  }

  if (role === 'bot' && (attachments || []).length) {
    for (const a of attachments) {
      if (a.type === 'media_job' && a.media_job_id) {
        const slot = document.createElement('div');
        slot.className = 'inline-media';
        div.appendChild(slot);
        if (!renderMediaSlot(slot, a, msgId, false)) {
          pollInlineMedia(a.media_job_id, slot, msgId);
        }
      }
    }
  }

  row.appendChild(div);
  log.appendChild(row);
  log.scrollTop = log.scrollHeight;
  return { row, div, hdr, body };
}

function fireSpark(promptText) {
  setMobileTab('chat');
  haptic(12);
  document.getElementById('pm-in').value = promptText;
  sendStreamingChat();
}

async function sendStreamingChat() {
  const inp = document.getElementById('pm-in');
  const btn = document.getElementById('send-btn');
  const prompt = inp.value.trim();
  if (!prompt || btn.disabled) return;
  const model = document.getElementById('pm-model').value || 'personal:auto';
  const conv_id = document.getElementById('pm-conv').value.trim() || 'ginger-main';
  const use_user_ref = document.getElementById('pm-use-user-ref').checked;
  const refs = PENDING_REFS.map(x => x.path);
  const userAtts = PENDING_REFS.map(x => ({ type: 'upload_ref', path: x.path }));

  inp.value = '';
  PENDING_REFS = [];
  renderPendingRefs();
  btn.disabled = true;
  haptic(10);
  setPresenceLive(true);

  createMsgEl('user', 'You', conv_id, prompt, null, userAtts, false);
  const bot = createMsgEl('bot', `${ACTIVE_PERSONA} · typing...`, '', '', null, [], false);
  const log = document.getElementById('pm-log');

  try {
    const resp = await fetch('/api/chat/stream', {
      method: 'POST', headers: {'Content-Type': 'application/json'},
      body: JSON.stringify({ prompt, model, conv_id, extra_refs: refs, use_user_ref })
    });
    if (!resp.ok || !resp.body) {
      bot.body.textContent = 'Stream HTTP ' + resp.status;
      btn.disabled = false; setPresenceLive(false);
      return;
    }
    const reader = resp.body.getReader();
    const dec = new TextDecoder();
    let buf = '';
    let acc = '';
    let finalMsgId = null;
    let hasMedia = false;

    while (true) {
      const { value, done } = await reader.read();
      if (done) break;
      buf += dec.decode(value, { stream: true });
      const parts = buf.split('\n\n');
      buf = parts.pop() || '';
      for (const chunk of parts) {
        const line = chunk.split('\n').find(l => l.startsWith('data:'));
        if (!line) continue;
        let ev;
        try { ev = JSON.parse(line.slice(5).trim()); } catch (e) { continue; }
        if (ev.type === 'meta') {
          bot.hdr.innerHTML = `<span>${escHtml(ACTIVE_PERSONA)} · ${escHtml(ev.route)}</span><span>live</span>`;
        } else if (ev.type === 'token') {
          acc += ev.delta || '';
          const visible = acc.split(/\n###\s+(?:DRAW|MEDIA_RUN|SCRATCHPAD|PROPOSAL|STONE_CANDIDATE)|VENICE_IMAGE_REQUEST/)[0];
          bot.body.innerHTML = formatRichText(visible);
          log.scrollTop = log.scrollHeight;
        } else if (ev.type === 'media' && ev.media_job && ev.media_job.media_job_id) {
          hasMedia = true;
          finalMsgId = ev.msg_id || finalMsgId;
          const slot = document.createElement('div');
          slot.className = 'inline-media';
          showShimmerSlot(slot, `Developing ${ev.media_job.workflow || 'NSFW frame'}...`);
          bot.div.appendChild(slot);
          pollInlineMedia(ev.media_job.media_job_id, slot, finalMsgId);
          scheduleGalleryPoll();
          log.scrollTop = log.scrollHeight;
        } else if (ev.type === 'done') {
          finalMsgId = ev.msg_id || finalMsgId;
          const clean = ev.clean_reply || acc;
          bot.body.innerHTML = formatRichText(clean);
          bot.hdr.innerHTML = `<span>${escHtml(ev.model || model)}</span><span>${escHtml(ev.route_reason || '')}</span>`;
          appendFollowUpBar(bot.div, clean, finalMsgId);
          speakText(clean);
          refreshThreads();
          if (!hasMedia) setPresenceLive(false);
        } else if (ev.type === 'error') {
          bot.body.textContent = 'Error: ' + (ev.error || 'unknown');
          setPresenceLive(false);
        }
      }
    }
  } catch (e) {
    bot.body.textContent = 'Network error: ' + e;
    setPresenceLive(false);
  } finally {
    btn.disabled = false;
    log.scrollTop = log.scrollHeight;
  }
}

async function loadThreadHistory(convId) {
  const cid = (convId || document.getElementById('pm-conv').value || '').trim();
  if (!cid) return;
  const log = document.getElementById('pm-log');
  try {
    const r = await fetch('/api/personal/conversations/' + encodeURIComponent(cid) + '?limit=50').then(x => x.json());
    const msgs = r.messages || [];
    log.innerHTML = '';
    if (!msgs.length) {
      createMsgEl('bot', ACTIVE_PERSONA, 'ready', '*Click.*\n\nPour a heavy glass and tell me what you\'re in the mood for, handsome — tap any spark below or talk straight into the box.', null, [], false);
      return;
    }
    msgs.forEach((m, idx) => {
      const role = m.role === 'user' ? 'user' : 'bot';
      createMsgEl(
        role,
        role === 'user' ? 'You' : (m.model || ACTIVE_PERSONA),
        (m.create_time || '').slice(11, 16) + 'Z',
        m.content || '',
        m.msg_id,
        m.attachments || [],
        idx >= msgs.length - 4
      );
    });
    log.scrollTop = log.scrollHeight;
  } catch (e) {}
}

async function refreshThreads() {
  try {
    const r = await fetch('/api/personal/conversations?limit=30').then(x => x.json());
    const convs = r.conversations || [];
    const cur = document.getElementById('pm-conv').value.trim();
    const sel = document.getElementById('pm-thread-select');
    sel.innerHTML = '<option value="">Switch rolling thread...</option>' + convs.map(c => {
      const dot = c.source === 'local_chat' ? '● ' : '';
      return `<option value="${escHtml(c.conv_id)}"${c.conv_id === cur ? ' selected' : ''}>${escHtml(dot + (c.title || c.conv_id).slice(0, 34))} (${c.msg_count || 0})</option>`;
    }).join('');
  } catch (e) {}
}

function switchThread(cid) {
  if (!cid) return;
  document.getElementById('pm-conv').value = cid;
  loadThreadHistory(cid);
  showToast('Loaded rolling story');
}

function startNewThread() {
  const ts = new Date().toISOString().replace(/[-:T]/g, '').slice(0, 14);
  const cid = `${ACTIVE_PERSONA || 'chat'}-${ts}`;
  document.getElementById('pm-conv').value = cid;
  loadThreadHistory(cid);
  showToast('Fresh rolling story opened');
}

async function activateGrokVeniceSession() {
  await fetch('/api/personal/personas', {
    method: 'POST', headers: {'Content-Type': 'application/json'},
    body: JSON.stringify({ active: 'grok_venice_operator' })
  });
  const pr = await fetch('/api/personal/personas/prompt?id=grok_venice_operator').then(x => x.json());
  const copied = pr.ok && pr.prompt ? await copyText(pr.prompt) : false;
  await refreshPersonasAndStudio();
  document.getElementById('pm-conv').value = 'grok-venice-rolling';
  await loadThreadHistory('grok-venice-rolling');
  setVibe('neon');
  setMobileTab('chat');
  document.getElementById('pm-in').focus();
  showToast(copied ? 'Grok + Venice Armed · Prompt Copied' : 'Grok + Venice Armed');
}

async function openGeminiWebWithPrompt() {
  try {
    const pr = await fetch('/api/personal/personas/prompt?id=grok_venice_operator').then(x => x.json());
    if (pr.ok && pr.prompt && await copyText(pr.prompt)) showToast('Core System Prompt copied for Gemini');
  } catch (e) {}
  window.open('https://gemini.google.com/app', '_blank');
}

/* ==================== PERSONA & CASTING STUDIO ==================== */
async function refreshPersonasAndStudio() {
  try {
    const [pr, avHim, avYou, st] = await Promise.all([
      fetch('/api/personal/personas').then(x => x.json()),
      fetch('/api/personal/avatar?slot=persona').then(x => x.json()),
      fetch('/api/personal/avatar?slot=user').then(x => x.json()),
      fetch('/api/personal/status').then(x => x.json()),
    ]);
    ACTIVE_PERSONA = pr.active || 'ginger';
    const sel = document.getElementById('pm-persona');
    sel.innerHTML = (pr.personas || []).map(p => `<option value="${escHtml(p.id)}">${escHtml(p.label)}</option>`).join('');
    sel.value = ACTIVE_PERSONA;
    document.getElementById('hdr-name').textContent = ACTIVE_PERSONA.replace(/_/g, ' ').toUpperCase();
    document.getElementById('hdr-session-stat').textContent = `🔥 ${st.conversations || 0} threads`;
    document.getElementById('hdr-meta').textContent = `${st.vec_chunks || 0} memory vectors · Venice NSFW Director`;

    const ts = Date.now();
    AVATAR_THUMB_URL = `/api/personal/avatar/file?slot=persona&persona_id=${encodeURIComponent(ACTIVE_PERSONA)}&thumb=1&t=${ts}`;
    const hdrImg = document.getElementById('hdr-avatar');
    const himImg = document.getElementById('cast-him-img');
    const youImg = document.getElementById('cast-you-img');
    if (avHim && avHim.has_avatar) {
      hdrImg.style.visibility = himImg.style.visibility = 'visible';
      hdrImg.src = himImg.src = AVATAR_THUMB_URL;
    } else { hdrImg.style.visibility = himImg.style.visibility = 'hidden'; }
    if (avYou && avYou.has_avatar) {
      youImg.style.visibility = 'visible';
      youImg.src = `/api/personal/avatar/file?slot=user&thumb=1&t=${ts}`;
    } else { youImg.style.visibility = 'hidden'; }

    document.getElementById('studio-him-bio').value = (avHim && avHim.visual_bio) || '';
    document.getElementById('studio-you-bio').value = (avYou && avYou.visual_bio) || '';
    document.getElementById('studio-persona-id').value = ACTIVE_PERSONA;
    const pData = await fetch('/api/personal/personas/prompt?id=' + encodeURIComponent(ACTIVE_PERSONA)).then(x => x.json());
    document.getElementById('studio-persona-prompt').value = (pData && pData.prompt) || '';
  } catch (e) {}
}

async function switchPersona() {
  const active = document.getElementById('pm-persona').value;
  await fetch('/api/personal/personas', {
    method: 'POST', headers: {'Content-Type': 'application/json'},
    body: JSON.stringify({ active })
  });
  await refreshPersonasAndStudio();
  haptic(10);
  showToast('Active persona: ' + active);
}

function uploadCastAvatar(ev, slot) {
  const f = ev.target.files && ev.target.files[0];
  ev.target.value = '';
  if (!f) return;
  const reader = new FileReader();
  reader.onload = async () => {
    const bio = slot === 'user' ? document.getElementById('studio-you-bio').value : document.getElementById('studio-him-bio').value;
    const r = await fetch('/api/personal/avatar', {
      method: 'POST', headers: {'Content-Type': 'application/json'},
      body: JSON.stringify({ image_b64: reader.result, filename: f.name, slot, persona_id: ACTIVE_PERSONA, visual_bio: bio })
    }).then(x => x.json());
    if (r.ok) {
      await refreshPersonasAndStudio();
      showToast(slot === 'user' ? 'Your portrait uploaded (Ref 2)' : `Portrait updated for ${ACTIVE_PERSONA}`);
    } else { showToast('Upload failed: ' + (r.error || 'error')); }
  };
  reader.readAsDataURL(f);
}

async function clearUserPortrait() {
  await fetch('/api/personal/avatar?slot=user', { method: 'DELETE' });
  await refreshPersonasAndStudio();
  showToast('Removed Ref 2 portrait');
}

async function savePersonaStudio() {
  const pid = document.getElementById('studio-persona-id').value.trim() || ACTIVE_PERSONA;
  const prompt_text = document.getElementById('studio-persona-prompt').value;
  const visual_bio = document.getElementById('studio-him-bio').value;
  const user_bio = document.getElementById('studio-you-bio').value;
  const default_motor = document.getElementById('studio-persona-motor').value;
  const r = await fetch('/api/personal/personas/edit', {
    method: 'POST', headers: {'Content-Type': 'application/json'},
    body: JSON.stringify({ persona_id: pid, prompt_text: pid === 'bruder' ? null : prompt_text, visual_bio, user_bio, default_motor })
  }).then(x => x.json());
  if (r.ok) {
    if (pid !== ACTIVE_PERSONA) {
      await fetch('/api/personal/personas', { method: 'POST', headers: {'Content-Type': 'application/json'}, body: JSON.stringify({ active: pid }) });
    }
    await refreshPersonasAndStudio();
    showToast('Saved character pack: ' + pid);
  } else { showToast('Save error: ' + (r.error || 'failed')); }
}

/* ==================== VISUAL VAULT (GALLERY) ==================== */
async function refreshWorkflows() {
  const wf = await fetch('/api/media/workflows').then(x => x.json());
  ALL_WORKFLOWS = wf.workflows || {};
  populateWorkflows();
}

function populateWorkflows() {
  const kind = document.getElementById('media-kind').value;
  const sel = document.getElementById('media-workflow');
  const opts = ['<option value="">Auto (Best Uncensored NSFW)</option>'];
  for (const [wid, spec] of Object.entries(ALL_WORKFLOWS)) {
    if (spec.kind === kind && (spec.backend === 'venice' || spec.backend === 'fixture')) {
      opts.push(`<option value="${escHtml(wid)}">${escHtml(wid)} — ${escHtml((spec.description || '').slice(0, 42))}</option>`);
    }
  }
  sel.innerHTML = opts.join('');
}

function setGalleryFilter(f) {
  GALLERY_FILTER = f;
  document.querySelectorAll('.filter-pills button[data-gfilter]').forEach(b => b.classList.toggle('active', b.getAttribute('data-gfilter') === f));
  renderGalleryDom();
}

function getFilteredGalleryItems() {
  if (GALLERY_FILTER === 'fav') return ALL_GALLERY_ITEMS.filter(x => FAVORITES.has(x.path));
  if (GALLERY_FILTER === 'video') return ALL_GALLERY_ITEMS.filter(x => (x.mime || '').startsWith('video/'));
  return ALL_GALLERY_ITEMS;
}

let _RAW_GALLERY_JOBS = [];

function renderGalleryDom() {
  const grid = document.getElementById('gallery-grid');
  const cards = [];
  for (const m of _RAW_GALLERY_JOBS) {
    const outs = m.outputs || [];
    if (!outs.length) {
      if (GALLERY_FILTER === 'all') {
        cards.push(`<div class="gcard"><div><span class="tag ${m.status==='failed'?'failed':'busy'}">${escHtml(m.status)}</span><span>${escHtml(m.workflow||m.kind)}</span></div><div style="padding:26px 6px;text-align:center;color:${m.status==='failed'?'var(--red)':'var(--amber)'}">${escHtml(m.error||m.status)}</div><div class="gprompt">${escHtml(m.prompt)}</div></div>`);
      }
      continue;
    }
    for (const o of outs) {
      const isVid = (o.mime || '').startsWith('video/');
      const liked = FAVORITES.has(o.path);
      if (GALLERY_FILTER === 'fav' && !liked) continue;
      if (GALLERY_FILTER === 'video' && !isVid) continue;
      const fullUrl = '/api/media/file?path=' + encodeURIComponent(o.path);
      const thumbUrl = '/api/media/file?path=' + encodeURIComponent(o.thumb || o.path);
      const vis = isVid
        ? `<video src="${fullUrl}" muted playsinline onclick='openGalleryLightbox(${JSON.stringify(o.path)})'></video>`
        : `<img src="${thumbUrl}" loading="lazy" onclick='openGalleryLightbox(${JSON.stringify(o.path)})' />`;
      cards.push(
        `<div class="gcard">` +
        `<button class="fav-float ${liked ? 'liked' : ''}" onclick='event.stopPropagation();toggleFavorite(${JSON.stringify(o.path)}, this)'>${liked ? '♥' : '♡'}</button>` +
        vis +
        `<div class="row" style="gap:4px"><button class="sm" style="flex:1" onclick='openGalleryLightbox(${JSON.stringify(o.path)})'>View</button>` +
        `<button class="sm" onclick='addPendingRef(${JSON.stringify(o.path)},${JSON.stringify(thumbUrl)},${JSON.stringify(o.path.split("/").pop())});setMobileTab("chat")'>✏️ Ref</button></div>` +
        `<div class="gprompt" title="${escHtml(m.prompt)}">${escHtml(m.prompt)}</div>` +
        `</div>`
      );
    }
  }
  grid.innerHTML = cards.join('') || '<div class="item">Nothing in this view yet. Hit a spark in Chat or Render above.</div>';
}

async function generateDirectMedia() {
  const prompt = document.getElementById('media-prompt').value.trim();
  if (!prompt) { showToast('Enter a prompt first'); return; }
  const kind = document.getElementById('media-kind').value;
  const workflow = document.getElementById('media-workflow').value || null;
  const aspect_ratio = document.getElementById('media-aspect').value || null;
  const seedRaw = document.getElementById('media-seed').value.trim();
  const seed = seedRaw ? parseInt(seedRaw, 10) : null;
  haptic(12);
  const r = await fetch('/api/media/generate', {
    method: 'POST', headers: {'Content-Type': 'application/json'},
    body: JSON.stringify({
      prompt, kind, backend: 'venice', workflow, aspect_ratio, seed,
      use_self_ref: document.getElementById('media-use-self').checked,
      use_user_ref: document.getElementById('media-use-user').checked,
      refs: PENDING_REFS.map(x => x.path),
      job_id: document.getElementById('pm-conv').value.trim() || 'studio-gallery'
    })
  }).then(x => x.json());
  if (r.media_job_id) {
    showToast('Rendering via Venice NSFW...');
    await refreshGallery();
    scheduleGalleryPoll();
  } else { showToast('Error: ' + (r.error || 'failed')); }
}

function scheduleGalleryPoll() {
  if (GALLERY_POLL) { clearTimeout(GALLERY_POLL); GALLERY_POLL = null; }
  GALLERY_POLL = setTimeout(async () => {
    GALLERY_POLL = null;
    if (await refreshGallery()) scheduleGalleryPoll();
  }, 2200);
}

async function refreshGallery() {
  const r = await fetch('/api/media/jobs?limit=40').then(x => x.json());
  _RAW_GALLERY_JOBS = r.jobs || [];
  ALL_GALLERY_ITEMS = [];
  for (const m of _RAW_GALLERY_JOBS) {
    for (const o of (m.outputs || [])) {
      ALL_GALLERY_ITEMS.push({
        url: '/api/media/file?path=' + encodeURIComponent(o.path),
        thumb: '/api/media/file?path=' + encodeURIComponent(o.thumb || o.path),
        mime: o.mime || 'image/png',
        path: o.path,
        prompt: m.prompt || '',
        workflow: m.workflow || m.kind || '',
        seed: (m.params || {}).seed || '?',
      });
    }
  }
  if (!LAST_RENDER_PATH && ALL_GALLERY_ITEMS.length) LAST_RENDER_PATH = ALL_GALLERY_ITEMS[0].path;
  renderGalleryDom();
  return _RAW_GALLERY_JOBS.some(m => m.status === 'queued' || m.status === 'running');
}

/* ==================== STONES ==================== */
async function refreshStones() {
  const r = await fetch('/api/personal/stones').then(x => x.json());
  document.getElementById('stone-list').innerHTML = (r.stones || []).map(s =>
    `<button class="stone-btn" onclick='loadStone(${JSON.stringify(s.name)})'><b>${escHtml(s.name)}</b> <span style="color:var(--muted)">(${s.bytes} B)</span></button>`
  ).join('') || '<div class="item">No stones yet.</div>';
}

async function loadStone(name) {
  const r = await fetch('/api/personal/stones?name=' + encodeURIComponent(name)).then(x => x.json());
  if (r.ok) {
    document.getElementById('stone-name').value = r.name;
    document.getElementById('stone-body').value = r.content || '';
  }
}

async function saveStone(append) {
  const name = document.getElementById('stone-name').value.trim();
  const content = document.getElementById('stone-body').value;
  if (!name) { showToast('Enter stone filename'); return; }
  const r = await fetch('/api/personal/stones', {
    method: 'POST', headers: {'Content-Type': 'application/json'},
    body: JSON.stringify({ name, content, append })
  }).then(x => x.json());
  if (r.ok) { await refreshStones(); showToast('Saved ' + r.name); if (append) await loadStone(r.name); }
  else { showToast('Stone error: ' + (r.error || '')); }
}

async function syncStonesDrive() {
  showToast('Syncing Google Drive Stones...');
  const r = await fetch('/api/personal/stones/sync', {
    method: 'POST', headers: {'Content-Type': 'application/json'},
    body: JSON.stringify({ direction: 'both' })
  }).then(x => x.json());
  if (r.ok) { await refreshStones(); showToast(`Synced ${r.stones_count} stones`); }
  else { showToast('Sync failed: ' + (r.error || '')); }
}

/* ==================== BOOT ==================== */
async function refreshStudioModels() {
  const sel = document.getElementById('pm-model');
  if (!sel) return;
  try {
    const models = await fetch('/api/chat/models').then(x => x.json());
    if (!Array.isArray(models)) return;
    const prev = sel.value || 'personal:auto';
    const personal = models.filter(m => m && typeof m.id === 'string' && m.id.startsWith('personal:'));
    if (personal.length) {
      sel.innerHTML = personal.map(m =>
        `<option value="${escHtml(m.id)}">${escHtml((m.label || m.id).replace(/^Personal Mind \((.*)\)$/, '$1'))}</option>`
      ).join('');
      if (personal.some(m => m.id === prev)) sel.value = prev;
    }
  } catch (e) {}
}

async function bootStudio() {
  const savedVibe = localStorage.getItem('aios_vibe') || 'ember';
  setVibe(savedVibe);
  const vSel = document.getElementById('studio-voice');
  if (vSel) vSel.value = VOICE_ID;
  updateSoundBtn();
  await Promise.all([
    refreshStudioModels(),
    loadFavorites(),
    refreshPersonasAndStudio(),
    refreshWorkflows(),
    refreshThreads(),
    refreshGallery(),
    refreshStones(),
  ]);
  const sel = document.getElementById('pm-thread-select');
  const firstLocal = Array.from(sel.options).find(o => o.textContent.startsWith('● '));
  if (firstLocal && firstLocal.value) {
    document.getElementById('pm-conv').value = firstLocal.value;
    sel.value = firstLocal.value;
    await loadThreadHistory(firstLocal.value);
  } else {
    await loadThreadHistory(document.getElementById('pm-conv').value);
  }
  if (window.matchMedia && window.matchMedia('(max-width: 920px)').matches) {
    toggleChatControls(false);
  }
}

document.addEventListener('keydown', e => {
  if (!document.getElementById('media-lightbox').classList.contains('open')) return;
  if (e.key === 'Escape') closeLightbox();
  else if (e.key === 'ArrowLeft') stepLightbox(-1);
  else if (e.key === 'ArrowRight') stepLightbox(1);
});

checkAuth().then(ok => { if (ok) bootStudio(); });
