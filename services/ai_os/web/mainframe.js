/* ============================================================================
   AI_OS // AMBER HULL (v5.1) — SHARED MAINFRAME SHELL, HOME ICONS & BOOT GATE
   ============================================================================ */
(function () {
  if (window.__AIOS_MAINFRAME_INIT__) return;
  window.__AIOS_MAINFRAME_INIT__ = true;

  const HOME_SVG =
    '<svg viewBox="0 0 16 16" aria-hidden="true">' +
    '<polyline points="2,8 8,2 14,8"></polyline>' +
    '<polyline points="4,7 4,14 12,14 12,7"></polyline>' +
    '<line x1="8" y1="14" x2="8" y2="10"></line>' +
    '</svg>';

  const BOARD_URL = (function () {
    const h = window.location.hostname || "127.0.0.1";
    const host = h.includes(":") && !h.startsWith("[") ? "[" + h + "]" : h;
    return "http://" + host + ":8110/board";
  })();

  const SUBSYSTEMS = [
    { key: "F1", id: "ops", label: "OPS", href: "/ops", desc: "Hardware Telemetry · Services · Backchannel Ledger" },
    { key: "F2", id: "studio", label: "STUDIO", href: "/", desc: "Companion Chat · Visual Vault · Stones Archive" },
    { key: "F3", id: "antigravity", label: "ANTIGRAVITY", href: "/antigravity", desc: "Multi-LLM Hub & Agent Orchestration" },
    { key: "F4", id: "stash", label: "STASH", href: "/stash", desc: "Media Archive · Ollama Vision · MCP Bridge" },
    { key: "F5", id: "console", label: "CONSOLE", href: "/console", desc: "Live Interactive PTY · tmux · Shared Clipboard" },
    { key: "F6", id: "rea", label: "REA", href: "/rea", desc: "Reverse Engineer Anything Console" },
    { key: "F7", id: "iot", label: "IOT/HOME", href: "/home", desc: "Google Home · Matter Fabric · Wireless MIDI" },
    { key: "MTR", id: "matter", label: "MATTER", href: "/matter", desc: "Custom Matter Console · Google Home · Apple HomeKit · Thread · Bonjour" },
    { key: "F8", id: "piano", label: "PIANO", href: "/piano", desc: "Roland KR-177 Bench & MIDI Accompanist" },
    { key: "F9", id: "hmi", label: "HMI", href: "/hmi", desc: "CrowPanel 7.0 Remote Touch Mirror" },
    { key: "F10", id: "eye", label: "EYE", href: "/eye", desc: "Mobile Sensing & Vision Node (Note 4)" },
    { key: "F11", id: "google", label: "DRIVE/PHOTOS", href: "/google", desc: "Google Drive · Google Photos · rclone FUSE Sync" },
    { key: "F12", id: "cloud", label: "CLOUD VAULT", href: "/cloud", desc: "Unified Google Drive · Google Photos · iCloud (Drive + Photos)" },
    { key: "EXT", id: "board", label: "BOARD ↗", href: BOARD_URL, desc: "Antigravity Bulletin Board (:8110)", external: true },
  ];

  function currentPath() {
    const p = window.location.pathname || "/";
    return p.length > 1 && p.endsWith("/") ? p.slice(0, -1) : p;
  }

  function isActiveRoute(href) {
    if (!href || href.startsWith("http")) return false;
    return currentPath() === href;
  }

  function makeHomeButton(label, targetHref) {
    const a = document.createElement("a");
    a.className = "mf-home-btn";
    a.href = targetHref || "/";
    a.title = "Return to AI_OS Mainframe Home (/)";
    a.innerHTML = HOME_SVG + (label ? "<span>" + label + "</span>" : "");
    return a;
  }

  function buildTopbar() {
    const nav = document.createElement("div");
    nav.id = "mf-topbar";

    const path = currentPath();
    const activeSub = SUBSYSTEMS.find((s) => !s.external && s.href === path);
    const activeTag = activeSub ? activeSub.label : "ROOT";

    const railLinks = SUBSYSTEMS.map((s) => {
      const cls = "mf-nav-item" + (isActiveRoute(s.href) ? " active" : "");
      const ext = s.external ? ' target="_blank" rel="noopener"' : "";
      return (
        '<a class="' + cls + '" href="' + s.href + '"' + ext + ' title="' + s.desc + '">' +
        '<span class="mf-fkey">[' + s.key + "]</span>" +
        "<span>" + s.label + "</span>" +
        "</a>"
      );
    }).join("");

    nav.innerHTML =
      '<div class="mf-sys-strip">' +
      '<div class="mf-id-group">' +
      '<a class="mf-corp-badge" href="/" title="USCSS Nostromo // MU-TH-UR 6000 Mainframe Root">' +
      HOME_SVG +
      "<span>NOSTROMO // MU-TH-UR 6000</span>" +
      "</a>" +
      '<span class="mf-node-meta">CORP: <b>WEYLAND-YUTANI</b></span>' +
      '<span class="mf-node-meta">REV: <b id="mf-rev-label">v5.1 // AMBER HULL</b></span>' +
      '<span class="mf-node-meta">DECK: <b>' + activeTag + "</b></span>" +
      "</div>" +
      '<div class="mf-telemetry-group">' +
      '<span class="mf-chip" id="mf-svc-chip">SVC: --</span>' +
      '<span class="mf-chip" id="mf-drift-chip">DRIFT: --</span>' +
      '<span class="mf-chip" id="mf-auth-chip">AUTH: --</span>' +
      '<span class="mf-chip" id="mf-clock-chip">--:--:--</span>' +
      '<button type="button" class="mf-ctrl-btn" id="mf-sfx-btn" title="1979 MU-TH-UR Computing Audio (OFF / COMPUTE / AMBIENT)">SFX: OFF</button>' +
      '<button type="button" class="mf-ctrl-btn" id="mf-dev-btn" title="Switch CRT Device Edition (AUTO / IPAD / ANDROID / IOS)">DEV: AUTO</button>' +
      '<button type="button" class="mf-ctrl-btn" id="mf-install-btn" title="Install MU-TH-UR 6000 as a standalone app (Android / Windows / iOS / iPadOS)">INSTALL</button>' +
      '<button type="button" class="mf-ctrl-btn" id="mf-crt-btn" title="Toggle CRT scanline filter">CRT: ON</button>' +
      '<button type="button" class="mf-ctrl-btn" id="mf-cmd-btn" title="Open Command Prompt (Ctrl+K)">CMD ^K</button>' +
      '<button type="button" class="mf-ctrl-btn" id="mf-lock-btn" title="Open Mainframe Boot / Login Terminal">LOCK</button>' +
      "</div>" +
      "</div>" +
      '<nav class="mf-nav-rail" aria-label="AI_OS Mainframe Subsystems">' +
      '<a class="mf-nav-item mf-home-root' + (path === "/" ? " active" : "") + '" href="/" title="Home — AI_OS Mainframe Root">' +
      HOME_SVG + "<span>HOME</span>" +
      "</a>" +
      railLinks +
      "</nav>";

    return nav;
  }

  function injectSubmenuHomeIcons() {
    // Inject a crisp monochrome phosphor Home icon into every sub-toolbar / submenu bar
    // across all pages so the user can always jump straight home from any submenu.
    const selectors = [
      "header.topbar .topbar-actions",
      "header.bar .grp:first-of-type",
      "header.p-topbar",
      "header.rea-topbar",
      "header.stash-topbar .stash-group:first-of-type",
      ".top > div:last-child",
      ".con-bar",
      ".vd-head",
      ".filter-pills",
      ".mobile-nav"
    ];

    selectors.forEach((sel) => {
      document.querySelectorAll(sel).forEach((el) => {
        if (el.closest("#mf-topbar") || el.querySelector(".mf-home-btn")) return;
        if (el.classList.contains("mobile-nav")) {
          const btn = document.createElement("button");
          btn.type = "button";
          btn.className = "mf-home-btn";
          btn.style.cssText = "border:none !important;background:transparent !important;flex-direction:column !important;";
          btn.innerHTML = HOME_SVG + "<span>HOME</span>";
          btn.onclick = () => { window.location.href = "/"; };
          el.prepend(btn);
          return;
        }
        const compact = el.classList.contains("filter-pills") || el.classList.contains("vd-head");
        const homeBtn = makeHomeButton(compact ? "" : "HOME", "/");
        el.prepend(homeBtn);
      });
    });

    // Also add a Home icon inside any modal header (.modal h3 / .card-head / #ops-fairy-modal)
    document.querySelectorAll("#ops-fairy-modal .card h2, #ops-bc-modal .card h2").forEach((h) => {
      if (h.querySelector(".mf-home-btn")) return;
      h.prepend(makeHomeButton("", "/"));
    });
  }

  function initCrtOverlay() {
    const crt = document.createElement("div");
    crt.id = "mf-crt-overlay";
    document.body.appendChild(crt);

    const saved = localStorage.getItem("aios_mf_crt");
    if (saved === "off") document.body.classList.add("mf-crt-off");

    const btn = document.getElementById("mf-crt-btn");
    function syncBtn() {
      const off = document.body.classList.contains("mf-crt-off");
      if (btn) btn.textContent = off ? "CRT: OFF" : "CRT: ON";
    }
    syncBtn();
    if (btn) {
      btn.addEventListener("click", () => {
        document.body.classList.toggle("mf-crt-off");
        const off = document.body.classList.contains("mf-crt-off");
        localStorage.setItem("aios_mf_crt", off ? "off" : "on");
        syncBtn();
      });
    }
  }

  function startClock() {
    const el = document.getElementById("mf-clock-chip");
    function tick() {
      if (!el) return;
      const d = new Date();
      const hh = String(d.getHours()).padStart(2, "0");
      const mm = String(d.getMinutes()).padStart(2, "0");
      const ss = String(d.getSeconds()).padStart(2, "0");
      el.textContent = hh + ":" + mm + ":" + ss;
    }
    tick();
    setInterval(tick, 1000);
  }

  async function refreshMainframeTelemetry() {
    const authChip = document.getElementById("mf-auth-chip");
    const svcChip = document.getElementById("mf-svc-chip");
    const driftChip = document.getElementById("mf-drift-chip");
    const revLbl = document.getElementById("mf-rev-label");

    let authData = null;
    try {
      const r = await fetch("/api/auth/status", { cache: "no-store" });
      if (r.ok) authData = await r.json();
    } catch (_) { }

    if (authData && authChip) {
      const tier = String(authData.tier || "unknown").toUpperCase();
      const locked = Boolean(authData.locked || (authData.pin_enabled && !authData.authenticated && authData.tier === "lan"));
      authChip.textContent = locked ? "AUTH: LOCKED" : "AUTH: " + tier;
      authChip.className = "mf-chip " + (locked ? "crit" : "ok");
    }

    try {
      const r = await fetch("/api/ops/rollup", { cache: "no-store" });
      if (r.ok) {
        const d = await r.json();
        if (d.release && revLbl) {
          const nextRev = (d.release.version || "v5.1") + " // " + String(d.release.codename || "AMBER HULL").toUpperCase();
          if (revLbl.dataset.mfTarget !== nextRev) {
            revLbl.dataset.mfTarget = nextRev;
            MuthurType.write(revLbl, nextRev, { speed: 34, jitter: 16, cursor: true });
          }
        }
        if (d.services_summary && svcChip) {
          const up = d.services_summary.up ?? 0;
          const tot = d.services_summary.total ?? 0;
          svcChip.textContent = "SVC: " + up + "/" + tot;
          svcChip.className = "mf-chip " + (tot > 0 && up === tot ? "ok" : "warn");
        }
        if (d.backchannel && driftChip) {
          const dr = d.backchannel.drift_count ?? 0;
          driftChip.textContent = "DRIFT: " + dr;
          driftChip.className = "mf-chip " + (dr === 0 ? "ok" : "warn");
        }
      }
    } catch (_) { }

    return authData;
  }

  /* ==========================================================================
     MAINFRAME BOOT & OPERATOR LOGIN TERMINAL GATE
     ========================================================================== */
  function buildBootGate() {
    const gate = document.createElement("div");
    gate.id = "mf-boot-gate";
    gate.innerHTML =
      '<div class="mf-terminal-box">' +
      '<div class="mf-term-hdr">' +
      "<span>USCSS NOSTROMO // MU-TH-UR 6000 // INTERFACE 2037</span>" +
      '<span id="mf-term-node">WEYLAND-YUTANI CORP.</span>' +
      "</div>" +
      '<div class="mf-term-body">' +
      '<pre class="mf-ascii-banner">' +
      "███╗   ███╗██╗   ██╗   ████████╗██╗  ██╗   ██╗   ██╗██████╗    //  6000\n" +
      "████╗ ████║██║   ██║   ╚══██╔══╝██║  ██║   ██║   ██║██╔══██╗   //  USCSS NOSTROMO\n" +
      "██╔████╔██║██║   ██║█████╗██║   ███████║   ██║   ██║██████╔╝   //  INTERFACE 2037\n" +
      "██║╚██╔╝██║██║   ██║╚════╝██║   ██╔══██║   ██║   ██║██╔══██╗   //  AMBER HULL v5.1\n" +
      "██║ ╚═╝ ██║╚██████╔╝      ██║   ██║  ██║   ╚██████╔╝██║  ██║   //  13 DECKS ONLINE" +
      "</pre>" +
      '<pre class="mf-post-log" id="mf-post-log"></pre>' +
      '<div class="mf-login-panel" id="mf-login-panel">' +
      '<div class="mf-login-status">' +
      '<span id="mf-clearance-line">STATUS: PROBING MAINFRAME BUS...</span>' +
      '<span id="mf-policy-line">POLICY: --</span>' +
      "</div>" +
      '<div class="mf-pin-row" id="mf-pin-row" style="display:none">' +
      '<input id="mf-pin-input" type="password" inputmode="numeric" maxlength="16" placeholder="ENTER OPERATOR PIN" autocomplete="off" />' +
      '<button type="button" class="primary" id="mf-pin-submit">AUTHENTICATE ↵</button>' +
      "</div>" +
      '<div class="mf-pin-error" id="mf-pin-error"></div>' +
      '<div class="mf-pin-row" id="mf-enter-row">' +
      '<button type="button" class="primary" id="mf-enter-btn" style="flex:1;padding:9px 14px">ENTER ACTIVE DECK (' +
      (SUBSYSTEMS.find((s) => !s.external && s.href === currentPath())?.label || "ROOT") +
      ') ↵ <span class="mf-cursor" style="background:#080705;margin-left:6px"></span></button>' +
      "</div>" +
      '<div class="mf-quick-grid" id="mf-quick-grid">' +
      SUBSYSTEMS.slice(0, 8).map((s) =>
        '<a class="mf-quick-btn" href="' + s.href + '">[' + s.key + "] " + s.label + "</a>"
      ).join("") +
      "</div>" +
      "</div>" +
      "</div>" +
      '<div class="mf-term-foot">' +
      "<span>[ENTER] PROCEED  ·  [CTRL+K] COMMAND PROMPT  ·  [ALT+1..0] SWITCH DECK</span>" +
      "<span>AI_OS // AMBER HULL</span>" +
      "</div>" +
      "</div>";
    document.body.appendChild(gate);
    return gate;
  }

  let bootGateEl = null;
  let bootRequiresPin = false;

  async function openBootGate(forceShow) {
    if (!bootGateEl) bootGateEl = buildBootGate();
    const postEl = document.getElementById("mf-post-log");
    const clrEl = document.getElementById("mf-clearance-line");
    const polEl = document.getElementById("mf-policy-line");
    const pinRow = document.getElementById("mf-pin-row");
    const enterRow = document.getElementById("mf-enter-row");
    const pinErr = document.getElementById("mf-pin-error");
    const pinInp = document.getElementById("mf-pin-input");
    const quickGrid = document.getElementById("mf-quick-grid");

    let auth = null;
    try {
      const r = await fetch("/api/auth/status", { cache: "no-store" });
      if (r.ok) auth = await r.json();
    } catch (_) { }

    const locked = Boolean(auth && (auth.locked || (auth.pin_enabled && !auth.authenticated && auth.tier === "lan")));
    bootRequiresPin = locked;

    if (!forceShow && !locked && sessionStorage.getItem("aios_mf_booted") === "1") {
      return;
    }

    bootGateEl.classList.add("open");
    pinErr.textContent = "";

    const lines = [
      "[00.04] INITIALIZING MU-TH-UR TELEMETRY BUS .................. [OK]",
      "[00.19] MOUNTING AI_OS KERNEL // AMBER HULL v5.1 ............. [OK]",
      "[00.38] VERIFYING ANTIGRAVITY BACKCHANNEL LEDGER ............. [OK]",
      "[00.61] SYNCING SUBSYSTEM INTERLOCKS (OPS/STASH/PTY/MCP) ..... [OK]",
      locked
        ? "[00.84] LAN SECURITY INTERLOCK ENGAGED ....................... [PIN REQUIRED]"
        : "[00.84] OPERATOR TERMINAL CLEARANCE VERIFIED ................. [AUTHORIZED]",
    ];

    MuthurType.write(postEl, lines.join("\n"), {
      speed: forceShow ? 8 : 22,
      jitter: forceShow ? 4 : 10,
      maxChars: 900,
      cursor: true,
    });

    const tier = auth ? String(auth.tier || "local").toUpperCase() : "LOCAL";
    const pol = auth ? String(auth.lan_policy || "open").toUpperCase() : "OPEN";
    polEl.textContent = "POLICY: " + pol;

    if (locked) {
      MuthurType.write(clrEl, "STATUS: OPERATOR AUTHENTICATION REQUIRED (" + tier + ")", { speed: 24, jitter: 10, cursor: false });
      pinRow.style.display = "flex";
      enterRow.style.display = "none";
      quickGrid.style.opacity = "0.4";
      quickGrid.style.pointerEvents = "none";
      setTimeout(() => pinInp && pinInp.focus(), 60);
    } else {
      MuthurType.write(clrEl, "STATUS: CLEARANCE GRANTED [" + tier + "]", { speed: 24, jitter: 10, cursor: false });
      pinRow.style.display = "none";
      enterRow.style.display = "flex";
      quickGrid.style.opacity = "1";
      quickGrid.style.pointerEvents = "auto";
    }
  }

  function closeBootGate() {
    if (bootRequiresPin) return;
    sessionStorage.setItem("aios_mf_booted", "1");
    if (bootGateEl) bootGateEl.classList.remove("open");
  }

  async function submitMainframePin() {
    const pinInp = document.getElementById("mf-pin-input");
    const pinErr = document.getElementById("mf-pin-error");
    const pin = (pinInp?.value || "").trim();
    if (!pin) {
      pinErr.textContent = "ERR: PIN REQUIRED";
      return;
    }
    pinErr.textContent = "VERIFYING CLEARANCE...";
    try {
      const r = await fetch("/api/auth/login", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ pin }),
      });
      const d = await r.json().catch(() => ({}));
      if (r.ok && d.ok !== false) {
        bootRequiresPin = false;
        sessionStorage.setItem("aios_mf_booted", "1");
        pinErr.textContent = "";
        if (bootGateEl) bootGateEl.classList.remove("open");
        const legacyGate = document.getElementById("pin-gate");
        if (legacyGate) legacyGate.classList.remove("open");
        refreshMainframeTelemetry();
        window.dispatchEvent(new CustomEvent("aios-auth-unlocked"));
      } else {
        pinErr.textContent = "ACCESS DENIED // " + String(d.error || "INVALID PIN").toUpperCase();
        pinInp.value = "";
        pinInp.focus();
      }
    } catch (e) {
      pinErr.textContent = "BUS FAULT // " + String(e);
    }
  }

  /* ==========================================================================
     MAINFRAME COMMAND PALETTE (Ctrl+K)
     ========================================================================== */
  let cmdModalEl = null;

  function buildCmdModal() {
    const modal = document.createElement("div");
    modal.id = "mf-cmd-modal";
    modal.innerHTML =
      '<div class="mf-cmd-box">' +
      '<div class="mf-cmd-head">' +
      "<span>MAINFRAME COMMAND DISPATCH</span>" +
      "<span>[ESC] CLOSE</span>" +
      "</div>" +
      '<div class="mf-cmd-input-wrap">' +
      "<span>&gt;</span>" +
      '<input id="mf-cmd-input" type="text" placeholder="Type subsystem or command (ops, cloud, icloud, drive, photos, stash, console, lock, crt)..." autocomplete="off" />' +
      "</div>" +
      '<div class="mf-cmd-list" id="mf-cmd-list"></div>' +
      "</div>";
    modal.addEventListener("click", (e) => {
      if (e.target === modal) closeCmdModal();
    });
    document.body.appendChild(modal);
    return modal;
  }

  const EXTRA_CMDS = [
    { label: "HOME — Return to Mainframe Root (/)", kw: "home root index", run: () => { window.location.href = "/"; } },
    { label: "LOCK — Open Mainframe Boot / Login Terminal", kw: "lock login boot terminal", run: () => { closeCmdModal(); openBootGate(true); } },
    { label: "SFX — Cycle 1979 MU-TH-UR Computing Audio (OFF / COMPUTE / AMBIENT)", kw: "sfx sound audio 1979 alien muthur compute", run: () => { closeCmdModal(); document.getElementById("mf-sfx-btn")?.click(); } },
    { label: "CRT — Toggle CRT Scanline Overlay", kw: "crt scanlines filter", run: () => { closeCmdModal(); document.getElementById("mf-crt-btn")?.click(); } },
  ];

  function allCommands() {
    return SUBSYSTEMS.map((s) => ({
      label: "[" + s.key + "] " + s.label + " — " + s.desc,
      kw: (s.key + " " + s.id + " " + s.label + " " + s.desc + " " + s.href).toLowerCase(),
      run: () => {
        if (s.external) window.open(s.href, "_blank", "noopener");
        else window.location.href = s.href;
      },
    })).concat(EXTRA_CMDS);
  }

  function renderCmdList(query) {
    const list = document.getElementById("mf-cmd-list");
    if (!list) return;
    const q = (query || "").trim().toLowerCase();
    const matches = allCommands().filter((c) => !q || c.kw.includes(q) || c.label.toLowerCase().includes(q));
    list.innerHTML = "";
    matches.forEach((c, idx) => {
      const btn = document.createElement("button");
      btn.type = "button";
      btn.className = "mf-cmd-row" + (idx === 0 ? " selected" : "");
      btn.innerHTML = "<span>" + c.label + "</span><small>↵</small>";
      btn.onclick = () => c.run();
      list.appendChild(btn);
    });
    list._matches = matches;
  }

  function openCmdModal() {
    if (!cmdModalEl) cmdModalEl = buildCmdModal();
    cmdModalEl.classList.add("open");
    const inp = document.getElementById("mf-cmd-input");
    inp.value = "";
    renderCmdList("");
    setTimeout(() => inp.focus(), 20);
  }

  function closeCmdModal() {
    if (cmdModalEl) cmdModalEl.classList.remove("open");
  }

  function bindGlobalEvents() {
    document.getElementById("mf-cmd-btn")?.addEventListener("click", openCmdModal);
    document.getElementById("mf-lock-btn")?.addEventListener("click", () => openBootGate(true));

    document.addEventListener("click", (e) => {
      if (e.target && e.target.id === "mf-enter-btn") closeBootGate();
      if (e.target && e.target.id === "mf-pin-submit") submitMainframePin();
      if (e.target && e.target.closest && e.target.closest(".mf-quick-btn")) {
        sessionStorage.setItem("aios_mf_booted", "1");
      }
    });

    document.addEventListener("input", (e) => {
      if (e.target && e.target.id === "mf-cmd-input") renderCmdList(e.target.value);
    });

    document.addEventListener("keydown", (e) => {
      if (e.target && e.target.id === "mf-pin-input" && e.key === "Enter") {
        e.preventDefault();
        submitMainframePin();
        return;
      }
      if (e.target && e.target.id === "mf-cmd-input") {
        if (e.key === "Escape") { closeCmdModal(); return; }
        if (e.key === "Enter") {
          e.preventDefault();
          const list = document.getElementById("mf-cmd-list");
          if (list && list._matches && list._matches.length) list._matches[0].run();
          return;
        }
      }
      if (bootGateEl && bootGateEl.classList.contains("open")) {
        if (e.key === "Enter" && !bootRequiresPin) {
          e.preventDefault();
          closeBootGate();
        }
        return;
      }
      if ((e.ctrlKey || e.metaKey) && e.key.toLowerCase() === "k") {
        e.preventDefault();
        if (cmdModalEl && cmdModalEl.classList.contains("open")) closeCmdModal();
        else openCmdModal();
        return;
      }
      if (e.key === "Escape" && cmdModalEl && cmdModalEl.classList.contains("open")) {
        closeCmdModal();
        return;
      }
      if (e.altKey && !e.ctrlKey && !e.metaKey) {
        const tag = (document.activeElement && document.activeElement.tagName) || "";
        if (tag === "INPUT" || tag === "TEXTAREA" || tag === "SELECT") return;
        const map = { "1": 0, "2": 1, "3": 2, "4": 3, "5": 4, "6": 5, "7": 6, "8": 7, "9": 8, "0": 9, "-": 10 };
        if (map[e.key] !== undefined && SUBSYSTEMS[map[e.key]]) {
          e.preventDefault();
          window.location.href = SUBSYSTEMS[map[e.key]].href;
        }
      }
    });
  }

  /* ==========================================================================
     1979 MU-TH-UR 6000 COMPUTING SOUND ENGINE (Web Audio API + Optional Sample)
     Modes: "off" | "compute" (triggers on API/LLM activity & UI clicks) | "ambient"
     ========================================================================== */
  const MuthurAudio = (function () {
    const MODES = ["off", "compute", "ambient"];
    let mode = localStorage.getItem("aios_mf_sfx") || "off";
    if (!MODES.includes(mode)) mode = "off";

    let ctx = null;
    let masterGain = null;
    let humOsc = null;
    let humOsc2 = null;
    let humGain = null;
    let computeTimer = null;
    let ambientTimer = null;
    let activeComputes = 0;
    let customAudio = null;
    let customSampleChecked = false;
    let customSampleAvailable = false;

    // Classic 1979 Nostromo MU-TH-UR telemetry pitch table (Hz)
    const PITCHES = [680, 880, 1046, 1244, 1480, 1760, 2093, 2349, 2637, 2960];

    function ensureCtx() {
      if (ctx) {
        if (ctx.state === "suspended") ctx.resume().catch(() => { });
        return ctx;
      }
      const AC = window.AudioContext || window.webkitAudioContext;
      if (!AC) return null;
      ctx = new AC();
      masterGain = ctx.createGain();
      masterGain.gain.value = 0.22;

      // Warm 1979 CRT / analog speaker bandpass coloration
      const bp = ctx.createBiquadFilter();
      bp.type = "bandpass";
      bp.frequency.value = 1550;
      bp.Q.value = 0.65;

      masterGain.connect(bp);
      bp.connect(ctx.destination);
      checkCustomSample();
      return ctx;
    }

    function checkCustomSample() {
      if (customSampleChecked) return;
      customSampleChecked = true;
      fetch("/static/muthur-compute.mp3", { method: "HEAD" })
        .then((r) => {
          if (r.ok) {
            customSampleAvailable = true;
            customAudio = new Audio("/static/muthur-compute.mp3");
            customAudio.loop = true;
            customAudio.volume = 0.35;
          }
        })
        .catch(() => { });
    }

    function playTone(freq, durMs, type, vol, delaySec) {
      const c = ensureCtx();
      if (!c) return;
      const now = c.currentTime + (delaySec || 0);
      const osc = c.createOscillator();
      const g = c.createGain();
      osc.type = type || "square";
      osc.frequency.setValueAtTime(freq, now);
      g.gain.setValueAtTime(0.0001, now);
      g.gain.linearRampToValueAtTime(vol || 0.28, now + 0.004);
      g.gain.exponentialRampToValueAtTime(0.0001, now + durMs / 1000);
      osc.connect(g);
      g.connect(masterGain);
      osc.start(now);
      osc.stop(now + durMs / 1000 + 0.01);
    }

    function playBurst(pulses) {
      if (mode === "off") return;
      const count = pulses || (4 + Math.floor(Math.random() * 7));
      let t = 0;
      for (let i = 0; i < count; i++) {
        const f = PITCHES[Math.floor(Math.random() * PITCHES.length)];
        const dur = 20 + Math.floor(Math.random() * 28);
        const type = Math.random() > 0.3 ? "square" : "triangle";
        playTone(f, dur, type, 0.20 + Math.random() * 0.14, t);
        // Occasional dual-harmonic mainframe chirp
        if (Math.random() > 0.72) {
          playTone(f * 1.5, dur * 0.7, "sine", 0.12, t + 0.005);
        }
        t += (dur + 12 + Math.floor(Math.random() * 26)) / 1000;
      }
    }

    function playKeyClick() {
      if (mode === "off") return;
      playTone(1320 + Math.random() * 320, 18, "square", 0.16, 0);
    }

    function playConfirm() {
      if (mode === "off") return;
      playTone(1046, 42, "triangle", 0.22, 0);
      playTone(1568, 65, "triangle", 0.22, 0.05);
    }

    function startHum() {
      const c = ensureCtx();
      if (!c || humOsc) return;
      humGain = c.createGain();
      humGain.gain.value = 0.045;
      humOsc = c.createOscillator();
      humOsc.type = "sawtooth";
      humOsc.frequency.value = 60;
      humOsc2 = c.createOscillator();
      humOsc2.type = "sine";
      humOsc2.frequency.value = 120;
      const lp = c.createBiquadFilter();
      lp.type = "lowpass";
      lp.frequency.value = 180;
      humOsc.connect(lp);
      humOsc2.connect(lp);
      lp.connect(humGain);
      humGain.connect(c.destination);
      humOsc.start();
      humOsc2.start();
    }

    function stopHum() {
      try { humOsc && humOsc.stop(); } catch (_) { }
      try { humOsc2 && humOsc2.stop(); } catch (_) { }
      humOsc = null;
      humOsc2 = null;
      humGain = null;
    }

    function syncLoops() {
      if (computeTimer) { clearInterval(computeTimer); computeTimer = null; }
      if (ambientTimer) { clearInterval(ambientTimer); ambientTimer = null; }

      if (mode === "off") {
        stopHum();
        if (customAudio) { customAudio.pause(); }
        return;
      }

      if (mode === "ambient") {
        startHum();
        if (customSampleAvailable && customAudio) {
          customAudio.play().catch(() => { });
        } else {
          ambientTimer = setInterval(() => {
            if (activeComputes === 0 && Math.random() > 0.35) {
              playBurst(3 + Math.floor(Math.random() * 5));
            }
          }, 950);
        }
      } else {
        stopHum();
        if (customAudio && activeComputes === 0) customAudio.pause();
      }

      if (activeComputes > 0) {
        if (customSampleAvailable && customAudio) {
          customAudio.play().catch(() => { });
        } else {
          playBurst(6);
          computeTimer = setInterval(() => playBurst(5 + Math.floor(Math.random() * 5)), 380);
        }
      }
    }

    function beginCompute() {
      activeComputes++;
      if (activeComputes === 1 && mode !== "off") syncLoops();
    }

    function endCompute() {
      activeComputes = Math.max(0, activeComputes - 1);
      if (activeComputes === 0 && mode !== "off") {
        syncLoops();
        playConfirm();
      }
    }

    function syncButton() {
      const btn = document.getElementById("mf-sfx-btn");
      if (!btn) return;
      const labels = { off: "SFX: OFF", compute: "SFX: COMPUTE", ambient: "SFX: AMBIENT" };
      btn.textContent = labels[mode] || "SFX: OFF";
      btn.style.background = mode === "off" ? "" : "#ffb000";
      btn.style.color = mode === "off" ? "" : "#080705";
    }

    function cycleMode() {
      mode = MODES[(MODES.indexOf(mode) + 1) % MODES.length];
      localStorage.setItem("aios_mf_sfx", mode);
      syncButton();
      if (mode !== "off") {
        ensureCtx();
        playBurst(6);
      }
      syncLoops();
    }

    function installFetchHook() {
      const origFetch = window.fetch;
      if (!origFetch || origFetch.__mfWrapped) return;
      const POLL_SKIP = ["/api/auth/status", "/api/ops/rollup", "/api/hmi/frame", "/api/eye/snap", "/api/hmi/status", "/api/pulse", "/api/services", "/api/watchdog", "/static/"];
      window.fetch = function (input, init) {
        const url = typeof input === "string" ? input : (input && input.url) || "";
        const method = ((init && init.method) || "GET").toUpperCase();
        const isCompute = (method !== "GET" && method !== "HEAD") || !POLL_SKIP.some((p) => url.includes(p));
        if (isCompute) beginCompute();
        return origFetch.apply(this, arguments).finally(() => {
          if (isCompute) endCompute();
        });
      };
      window.fetch.__mfWrapped = true;
    }

    function init() {
      syncButton();
      installFetchHook();
      document.getElementById("mf-sfx-btn")?.addEventListener("click", cycleMode);
      // Resume audio context on first user gesture if previously enabled
      const unlock = () => {
        if (mode !== "off") {
          ensureCtx();
          syncLoops();
        }
        window.removeEventListener("pointerdown", unlock);
        window.removeEventListener("keydown", unlock);
      };
      window.addEventListener("pointerdown", unlock);
      window.addEventListener("keydown", unlock);
      document.addEventListener("click", (e) => {
        if (e.target && e.target.closest && e.target.closest("button, a.mf-nav-item, a.mf-home-btn, a.mf-quick-btn")) {
          if (e.target.id !== "mf-sfx-btn") playKeyClick();
        }
      });
    }

    return { init, playBurst, playKeyClick, playConfirm, beginCompute, endCompute, cycleMode };
  })();
  window.MuthurAudio = MuthurAudio;

  const DeviceEdition = (function () {
    const MODES = ["auto", "ipad", "android", "ios"];
    const STORE_KEY = "aios_mf_device";

    function ensureMeta(name, content) {
      let el = document.querySelector('meta[name="' + name + '"]');
      if (!el) {
        el = document.createElement("meta");
        el.setAttribute("name", name);
        document.head.appendChild(el);
      }
      el.setAttribute("content", content);
    }

    function injectPwaHead() {
      const vp = document.querySelector('meta[name="viewport"]');
      if (vp && !(vp.getAttribute("content") || "").includes("viewport-fit=cover")) {
        vp.setAttribute("content", (vp.getAttribute("content") || "width=device-width,initial-scale=1") + ",viewport-fit=cover");
      }
      ensureMeta("theme-color", "#080705");
      ensureMeta("apple-mobile-web-app-capable", "yes");
      ensureMeta("apple-mobile-web-app-status-bar-style", "black-translucent");
      ensureMeta("apple-mobile-web-app-title", "MU-TH-UR 6000");
      ensureMeta("mobile-web-app-capable", "yes");
      if (!document.querySelector('link[rel="manifest"]')) {
        const lk = document.createElement("link");
        lk.rel = "manifest";
        lk.href = "/manifest.json";
        document.head.appendChild(lk);
      }
      if (!document.querySelector('link[rel="apple-touch-icon"]')) {
        const ic = document.createElement("link");
        ic.rel = "apple-touch-icon";
        ic.sizes = "180x180";
        ic.href = "/apple-touch-icon.png";
        document.head.appendChild(ic);
      } else {
        const existing = document.querySelector('link[rel="apple-touch-icon"]');
        if (existing && (existing.getAttribute("href") || "").endsWith(".svg")) {
          existing.setAttribute("href", "/apple-touch-icon.png");
        }
      }
    }

    function detectUA() {
      const p = currentPath().toLowerCase();
      if (p === "/ipad" || p.endsWith("/ipad")) return "ipad";
      if (p === "/android" || p.endsWith("/android")) return "android";
      if (p === "/ios" || p.endsWith("/ios")) return "ios";
      const ua = navigator.userAgent || "";
      const isIPad = /iPad/i.test(ua) || (navigator.platform === "MacIntel" && navigator.maxTouchPoints > 1);
      if (isIPad) return "ipad";
      if (/iPhone|iPod/i.test(ua)) return "ios";
      if (/Android/i.test(ua)) return "android";
      return "desktop";
    }

    function apply(mode) {
      const safe = MODES.includes(mode) ? mode : "auto";
      const resolved = safe === "auto" ? detectUA() : safe;
      document.body.dataset.mfDevice = resolved;
      try { localStorage.setItem(STORE_KEY, safe); } catch (_) {}
      const btn = document.getElementById("mf-dev-btn");
      if (btn) {
        btn.textContent = "DEV: " + (safe === "auto" ? "AUTO/" + resolved.toUpperCase() : safe.toUpperCase());
        btn.classList.toggle("active", safe !== "auto");
      }
    }

    function buildMobileDock() {
      if (document.getElementById("mf-mobile-dock")) return;
      const dock = document.createElement("nav");
      dock.id = "mf-mobile-dock";
      dock.setAttribute("aria-label", "MU-TH-UR Mobile Thumb Deck");
      const p = currentPath();
      const items = [
        { label: "STUDIO", href: "/" },
        { label: "MATTER", href: "/matter" },
        { label: "OPS", href: "/ops" },
        { label: "CONSOLE", href: "/console" },
      ];
      dock.innerHTML =
        items
          .map(
            (it) =>
              '<a class="mf-dock-btn' +
              (p === it.href ? " active" : "") +
              '" href="' +
              it.href +
              '">' +
              it.label +
              "</a>"
          )
          .join("") +
        '<button type="button" class="mf-dock-btn" id="mf-dock-cmd">DECKS ☰</button>';
      document.body.appendChild(dock);
      dock.querySelector("#mf-dock-cmd")?.addEventListener("click", () => {
        document.getElementById("mf-cmd-btn")?.click();
      });
    }

    function init() {
      injectPwaHead();
      buildMobileDock();
      const qs = new URLSearchParams(window.location.search).get("device");
      const p = currentPath().toLowerCase();
      let initial = "auto";
      if (qs && MODES.includes(qs.toLowerCase())) initial = qs.toLowerCase();
      else if (p === "/ipad" || p.endsWith("/ipad")) initial = "ipad";
      else if (p === "/android" || p.endsWith("/android")) initial = "android";
      else if (p === "/ios" || p.endsWith("/ios")) initial = "ios";
      else {
        try { initial = localStorage.getItem(STORE_KEY) || "auto"; } catch (_) {}
      }
      apply(initial);

      document.getElementById("mf-dev-btn")?.addEventListener("click", () => {
        let cur = "auto";
        try { cur = localStorage.getItem(STORE_KEY) || "auto"; } catch (_) {}
        const next = MODES[(MODES.indexOf(cur) + 1) % MODES.length];
        apply(next);
      });

      document.addEventListener("click", (e) => {
        if (document.body.dataset.mfDevice === "android" && navigator.vibrate) {
          if (e.target && e.target.closest && e.target.closest("button, a.mf-nav-item, a.mf-dock-btn")) {
            try { navigator.vibrate(10); } catch (_) {}
          }
        }
      });
    }

    return { init, apply };
  })();
  window.MuthurDevice = DeviceEdition;

  const MuthurType = (function () {
    const ACTIVE = new WeakMap();

    function write(el, text, opts) {
      if (!el) return;
      const o = opts || {};
      const str = String(text ?? "");
      const speed = Number(o.speed ?? 28);
      const jitter = Number(o.jitter ?? 14);
      const maxChars = Number(o.maxChars ?? 650);
      const keepCursor = o.cursor !== false;

      const prev = ACTIVE.get(el);
      if (prev) {
        prev.dead = true;
        clearTimeout(prev.timer);
      }

      if (window.matchMedia && window.matchMedia("(prefers-reduced-motion: reduce)").matches) {
        el.textContent = str;
        return;
      }

      el.textContent = "";
      const cursor = keepCursor ? document.createElement("span") : null;
      if (cursor) {
        cursor.className = "mf-type-cursor";
        cursor.textContent = "█";
        el.appendChild(cursor);
      }

      const token = { timer: null, dead: false };
      ACTIVE.set(el, token);
      const head = str.slice(0, maxChars);
      const tail = str.slice(maxChars);
      let idx = 0;

      function step() {
        if (token.dead) return;
        if (idx >= head.length) {
          if (tail) {
            const rest = document.createTextNode(tail);
            if (cursor && cursor.parentNode === el) el.insertBefore(rest, cursor);
            else el.appendChild(rest);
          }
          return;
        }
        const ch = head[idx++];
        const span = document.createElement("span");
        span.className = "mf-char-flash";
        span.textContent = ch;
        if (cursor && cursor.parentNode === el) el.insertBefore(span, cursor);
        else el.appendChild(span);
        const delay = Math.max(8, speed + Math.floor((Math.random() - 0.35) * jitter));
        token.timer = setTimeout(step, ch === "\n" ? delay * 2.2 : delay);
      }
      step();
    }

    return { write };
  })();
  window.MuthurType = MuthurType;

  const MuthurInstall = (function () {
    const DISMISS_KEY = "aios_mf_install_dismissed_v1";
    let deferredPrompt = null;
    let barEl = null;
    let modalEl = null;

    function isStandalone() {
      return (
        (window.matchMedia &&
          (window.matchMedia("(display-mode: standalone)").matches ||
            window.matchMedia("(display-mode: window-controls-overlay)").matches)) ||
        window.navigator.standalone === true
      );
    }

    function detectEnv() {
      const ua = navigator.userAgent || "";
      const isIPad = /iPad/i.test(ua) || (navigator.platform === "MacIntel" && navigator.maxTouchPoints > 1);
      const isIPhone = /iPhone|iPod/i.test(ua);
      const isAndroid = /Android/i.test(ua);
      const isWindows = /Windows NT|Win64|Win32/i.test(ua);
      const isMac = !isIPad && /Macintosh|Mac OS X/i.test(ua);

      let os = "linux";
      if (isIPad) os = "ipados";
      else if (isIPhone) os = "ios";
      else if (isAndroid) os = "android";
      else if (isWindows) os = "windows";
      else if (isMac) os = "macos";

      const isAndroidWv = isAndroid && (/; wv\)/i.test(ua) || (/Version\/\d+\.\d+/i.test(ua) && /Chrome\//i.test(ua)));
      const isIosWv = (isIPad || isIPhone) && /AppleWebKit/i.test(ua) && !/Safari/i.test(ua) && !/CriOS|FxiOS|EdgiOS/i.test(ua);
      const isWebView = isAndroidWv || isIosWv;

      let browser = "browser";
      if (isWebView) browser = "webview";
      else if (/Edg|EdgA|EdgiOS/i.test(ua)) browser = "edge";
      else if (/SamsungBrowser/i.test(ua)) browser = "samsung";
      else if (/CriOS|Chrome/i.test(ua)) browser = "chrome";
      else if (/FxiOS|Firefox/i.test(ua)) browser = "firefox";
      else if (/Safari/i.test(ua)) browser = "safari";

      return { os, browser, isWebView, isSecure: Boolean(window.isSecureContext) };
    }

    function buildSteps(env) {
      const url = window.location.origin + "/";
      const lines = [];
      if (env.isWebView) {
        lines.push("EMBEDDED WEBVIEW DETECTED (" + env.os.toUpperCase() + ").");
        lines.push("HOST WEBVIEW SANDBOXES BLOCK DIRECT HOME-SCREEN INSTALL.");
        lines.push("");
        if (env.os === "ios" || env.os === "ipados") {
          lines.push("1. TAP THE COMPASS / 'OPEN IN SAFARI' ICON.");
          lines.push("2. IN SAFARI, TAP SHARE (↑) -> 'ADD TO HOME SCREEN'.");
          lines.push("3. TAP 'ADD' TO LAUNCH FULL-SCREEN MU-TH-UR 6000.");
        } else {
          lines.push("1. TAP MENU (⋮) -> 'OPEN IN CHROME' OR 'OPEN IN BROWSER'.");
          lines.push("2. TAP 'INSTALL APP' (OR ⋮ -> 'ADD TO HOME SCREEN').");
          lines.push("3. CONFIRM TO DEPLOY STANDALONE MU-TH-UR ICON.");
        }
        return lines.join("\n");
      }

      if (deferredPrompt) {
        lines.push("NATIVE OS INSTALL HOOK ARMED [" + env.os.toUpperCase() + " // " + env.browser.toUpperCase() + "].");
        lines.push("");
        lines.push("PRESS [INSTALL NOW] BELOW TO DEPLOY MU-TH-UR 6000 AS A");
        lines.push("STANDALONE TERMINAL APP WITH HOME SCREEN / START MENU ICON.");
        return lines.join("\n");
      }

      if (env.os === "ios" || env.os === "ipados") {
        lines.push("APPLE " + env.os.toUpperCase() + " DEPLOYMENT SEQUENCE:");
        lines.push("");
        if (env.browser !== "safari") {
          lines.push("0. FOR BEST FULL-SCREEN CRT MODE, OPEN THIS URL IN SAFARI:");
          lines.push("   " + url);
        }
        lines.push("1. TAP THE SHARE BUTTON (↑ SQUARE WITH ARROW) IN TOOLBAR.");
        lines.push("2. SCROLL AND SELECT 'ADD TO HOME SCREEN'.");
        lines.push("3. CONFIRM NAME 'MU-TH-UR' AND TAP 'ADD'.");
        lines.push("");
        lines.push("LAUNCH FROM HOME SCREEN FOR FULL-SCREEN NO-CHROME CRT MODE.");
        return lines.join("\n");
      }

      if (env.os === "android") {
        lines.push("ANDROID CHROME / EDGE DEPLOYMENT SEQUENCE:");
        lines.push("");
        lines.push("1. TAP BROWSER MENU (⋮ OR ☰) IN THE TOP/BOTTOM CORNER.");
        lines.push("2. SELECT 'INSTALL APP' OR 'ADD TO HOME SCREEN'.");
        lines.push("3. CONFIRM TO PLACE THE MU-TH-UR 6000 ICON ON YOUR DECK.");
        if (!env.isSecure) {
          lines.push("");
          lines.push("TIP: PLAIN HTTP LAN USES 'ADD TO HOME SCREEN'. FOR ONE-TAP");
          lines.push("NATIVE PWA INSTALL, OPEN OVER TAILSCALE HTTPS.");
        }
        return lines.join("\n");
      }

      if (env.os === "windows") {
        lines.push("WINDOWS DESKTOP APP DEPLOYMENT SEQUENCE:");
        lines.push("");
        lines.push("EDGE:   CLICK MENU (⋯) -> APPS -> 'INSTALL THIS SITE AS AN APP'");
        lines.push("CHROME: CLICK MENU (⋮) -> CAST, SAVE, AND SHARE -> 'INSTALL PAGE AS APP…'");
        lines.push("");
        lines.push("PINS MU-TH-UR 6000 TO START MENU & TASKBAR AS ITS OWN WINDOW.");
        if (!env.isSecure) {
          lines.push("");
          lines.push("TIP: OPEN VIA HTTPS (TAILSCALE) OR LOCALHOST FOR ONE-CLICK");
          lines.push("NATIVE INSTALL PROMPT.");
        }
        return lines.join("\n");
      }

      lines.push("DESKTOP STANDALONE TERMINAL DEPLOYMENT (" + env.os.toUpperCase() + "):");
      lines.push("");
      lines.push("CHROME / EDGE: MENU -> 'INSTALL PAGE AS APP' / 'APPS -> INSTALL'");
      lines.push("SAFARI (MAC):  FILE -> 'ADD TO DOCK…'");
      return lines.join("\n");
    }

    function ensureModal() {
      if (modalEl) return modalEl;
      modalEl = document.createElement("div");
      modalEl.id = "mf-install-modal";
      modalEl.setAttribute("role", "dialog");
      modalEl.setAttribute("aria-modal", "true");
      modalEl.innerHTML =
        '<div class="mf-inst-box">' +
        '<div class="mf-inst-hdr">' +
        "<span>MU-TH-UR 6000 // TERMINAL APP DEPLOYMENT</span>" +
        '<button type="button" id="mf-inst-close-x" style="background:#080705;color:#ffb000;border:1px solid #080705;padding:2px 8px;cursor:pointer;font-family:inherit;font-weight:800">✕</button>' +
        "</div>" +
        '<div class="mf-inst-body">' +
        '<div class="mf-inst-meta" id="mf-inst-meta">HOST: --</div>' +
        '<pre class="mf-inst-steps" id="mf-inst-steps"></pre>' +
        '<div class="mf-inst-foot">' +
        '<button type="button" id="mf-inst-copy">COPY URL</button>' +
        '<button type="button" class="primary" id="mf-inst-native" style="display:none">INSTALL NOW</button>' +
        '<button type="button" id="mf-inst-close">CLOSE</button>' +
        "</div>" +
        "</div>" +
        "</div>";
      document.body.appendChild(modalEl);

      const close = () => modalEl.classList.remove("open");
      modalEl.addEventListener("click", (e) => {
        if (e.target === modalEl) close();
      });
      modalEl.querySelector("#mf-inst-close")?.addEventListener("click", close);
      modalEl.querySelector("#mf-inst-close-x")?.addEventListener("click", close);
      modalEl.querySelector("#mf-inst-copy")?.addEventListener("click", () => {
        const url = window.location.href;
        if (navigator.clipboard && navigator.clipboard.writeText) {
          navigator.clipboard.writeText(url).then(() => {
            const b = modalEl.querySelector("#mf-inst-copy");
            if (b) {
              b.textContent = "URL COPIED";
              setTimeout(() => (b.textContent = "COPY URL"), 1800);
            }
          }).catch(() => {});
        }
      });
      modalEl.querySelector("#mf-inst-native")?.addEventListener("click", triggerNativeInstall);
      return modalEl;
    }

    async function triggerNativeInstall() {
      if (!deferredPrompt) {
        openModal();
        return;
      }
      const promptEv = deferredPrompt;
      deferredPrompt = null;
      syncUI();
      try {
        await promptEv.prompt();
        const choice = await promptEv.userChoice;
        if (choice && choice.outcome === "accepted") {
          hideAll();
          if (modalEl) modalEl.classList.remove("open");
        }
      } catch (_) {}
    }

    function openModal() {
      const m = ensureModal();
      const env = detectEnv();
      const meta = m.querySelector("#mf-inst-meta");
      const stepsEl = m.querySelector("#mf-inst-steps");
      const nativeBtn = m.querySelector("#mf-inst-native");
      if (meta) {
        meta.innerHTML =
          "TARGET OS: <b>" + env.os.toUpperCase() + "</b> // ENGINE: <b>" + env.browser.toUpperCase() +
          "</b> // TRANSPORT: <b>" + (env.isSecure ? "HTTPS / SECURE" : "LAN HTTP") + "</b>";
      }
      if (nativeBtn) nativeBtn.style.display = deferredPrompt ? "inline-flex" : "none";
      m.classList.add("open");
      MuthurType.write(stepsEl, buildSteps(env), { speed: 14, jitter: 6, cursor: true });
    }

    function buildBanner() {
      if (barEl) return barEl;
      const env = detectEnv();
      barEl = document.createElement("div");
      barEl.id = "mf-install-bar";
      const label =
        env.os === "ios" || env.os === "ipados"
          ? "ADD MU-TH-UR 6000 TO " + env.os.toUpperCase() + " HOME SCREEN FOR FULL-SCREEN CRT APP"
          : env.os === "android"
            ? "INSTALL MU-TH-UR 6000 AS AN ANDROID STANDALONE CRT APP"
            : env.os === "windows"
              ? "INSTALL MU-TH-UR 6000 AS A WINDOWS DESKTOP TERMINAL APP"
              : "INSTALL MU-TH-UR 6000 AS A STANDALONE TERMINAL APP";
      barEl.innerHTML =
        '<div class="mf-inst-msg">' +
        '<span class="mf-inst-badge">DEPLOY APP</span>' +
        '<span id="mf-inst-banner-txt">' + label + "</span>" +
        "</div>" +
        '<div class="mf-inst-actions">' +
        '<button type="button" class="mf-inst-go" id="mf-inst-bar-go">INSTALL APP</button>' +
        '<button type="button" class="mf-inst-dismiss" id="mf-inst-bar-no" title="Dismiss banner">LATER</button>' +
        "</div>";
      const topbar = document.getElementById("mf-topbar");
      if (topbar && topbar.parentNode) topbar.parentNode.insertBefore(barEl, topbar.nextSibling);
      else document.body.prepend(barEl);

      barEl.querySelector("#mf-inst-bar-go")?.addEventListener("click", () => {
        if (deferredPrompt) triggerNativeInstall();
        else openModal();
      });
      barEl.querySelector("#mf-inst-bar-no")?.addEventListener("click", () => {
        barEl.classList.remove("open");
        try { localStorage.setItem(DISMISS_KEY, "1"); } catch (_) {}
      });
      return barEl;
    }

    function hideAll() {
      if (barEl) barEl.classList.remove("open");
      const btn = document.getElementById("mf-install-btn");
      if (btn) btn.style.display = "none";
    }

    function syncUI() {
      const btn = document.getElementById("mf-install-btn");
      if (isStandalone()) {
        hideAll();
        return;
      }
      if (btn) {
        btn.style.display = "";
        btn.classList.toggle("mf-install-ready", Boolean(deferredPrompt));
        btn.textContent = deferredPrompt ? "INSTALL ⬇" : "INSTALL";
      }
      let dismissed = false;
      try { dismissed = localStorage.getItem(DISMISS_KEY) === "1"; } catch (_) {}
      const env = detectEnv();
      const autoOffer = deferredPrompt || env.os === "android" || env.os === "windows" || env.os === "ios" || env.os === "ipados" || env.isWebView;
      if (autoOffer && !dismissed) {
        const b = buildBanner();
        const goBtn = b.querySelector("#mf-inst-bar-go");
        if (goBtn) goBtn.textContent = deferredPrompt ? "INSTALL NOW ⬇" : "INSTALL APP";
        b.classList.add("open");
      }
    }

    function init() {
      if ("serviceWorker" in navigator) {
        navigator.serviceWorker.register("/sw.js", { scope: "/" }).catch(() => {});
      }
      document.getElementById("mf-install-btn")?.addEventListener("click", () => {
        if (deferredPrompt) triggerNativeInstall();
        else openModal();
      });
      window.addEventListener("beforeinstallprompt", (e) => {
        e.preventDefault();
        deferredPrompt = e;
        syncUI();
      });
      window.addEventListener("appinstalled", () => {
        deferredPrompt = null;
        hideAll();
      });
      syncUI();
    }

    return { init, openModal, triggerNativeInstall, isStandalone, detectEnv };
  })();
  window.MuthurInstall = MuthurInstall;

  function init() {
    document.body.classList.add("mf-active");
    const p = currentPath();
    if (p === "/stash" || p === "/console") {
      document.body.classList.add("mf-fullheight");
    }

    document.body.prepend(buildTopbar());
    initCrtOverlay();
    DeviceEdition.init();
    MuthurInstall.init();
    injectSubmenuHomeIcons();
    startClock();
    bindGlobalEvents();
    MuthurAudio.init();
    const revEl = document.getElementById("mf-rev-label");
    if (revEl) {
      const initRev = revEl.textContent || "v5.1 // AMBER HULL";
      revEl.dataset.mfTarget = initRev;
      MuthurType.write(revEl, initRev, { speed: 34, jitter: 16, cursor: true });
    }
    refreshMainframeTelemetry();
    setInterval(refreshMainframeTelemetry, 15000);
    openBootGate(false);
  }

  if (document.readyState === "loading") {
    document.addEventListener("DOMContentLoaded", init);
  } else {
    init();
  }
})();
