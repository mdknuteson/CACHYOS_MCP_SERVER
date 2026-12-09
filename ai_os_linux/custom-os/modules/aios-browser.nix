{ config, lib, pkgs, ... }:

let
  browserPy = pkgs.python3.withPackages (ps: [ ps.playwright ]);
  chromiumBin = "${pkgs.chromium}/bin/chromium";
  xvfbBin = "${pkgs."xorg-server"}/bin/Xvfb";
  websockifyBin = "${pkgs.python3Packages.websockify}/bin/websockify";
  novncWeb = "${pkgs.novnc}/share/webapps/novnc";

  browserApiScript = pkgs.writeScript "aios-browser-api" ''
    #!${browserPy}/bin/python3
    import base64
    import hmac
    import http.server
    import json
    import os
    import queue
    import re
    import shutil
    import socket
    import sys
    import threading
    import time
    import urllib.parse
    from pathlib import Path

    from playwright.sync_api import sync_playwright

    API_PORT = int(os.environ.get("AIOS_BROWSER_PORT", "8108"))
    PROFILE_DIR = Path(os.environ.get("AIOS_BROWSER_PROFILE", "/var/lib/aios-browser/profile"))
    CHROMIUM_BIN = os.environ.get("AIOS_CHROMIUM_BIN", "${chromiumBin}")
    NOVNC_URL = os.environ.get("AIOS_NOVNC_URL", "http://127.0.0.1:6080/vnc.html?autoconnect=1&resize=scale")

    # Detection markers for human verification / CAPTCHA / anti-bot gates.
    # Policy: NEVER attempt to solve, spoof, or bypass any gate. Always pause and
    # hand control to the human operator in the live noVNC browser window.
    GATE_TITLE_PATTERNS = (
        "just a moment",
        "attention required",
        "verify you are human",
        "are you a robot",
        "security check",
        "human verification",
        "access denied",
        "bot or not",
    )
    GATE_TEXT_PATTERNS = (
        "verify you are human",
        "checking if the site connection is secure",
        "enable javascript and cookies to continue",
        "please complete the security check",
        "i'm not a robot",
        "i am not a robot",
        "complete the captcha",
        "press and hold",
    )
    GATE_SELECTORS = (
        "iframe[src*='challenges.cloudflare.com']",
        "iframe[src*='recaptcha']",
        "iframe[src*='hcaptcha.com']",
        "iframe[title*='reCAPTCHA']",
        "iframe[title*='hCaptcha']",
        ".cf-turnstile",
        "#cf-challenge-running",
        ".g-recaptcha",
        ".h-captcha",
        "altcha-widget",
    )

    def load_token() -> str:
        cred_dir = os.environ.get("CREDENTIALS_DIRECTORY", "")
        if cred_dir:
            p = Path(cred_dir) / "bridge_token"
            if p.is_file():
                return p.read_text(encoding="utf-8").strip()
        fallback = Path("/etc/aios-mesh/token")
        if fallback.is_file():
            return fallback.read_text(encoding="utf-8").strip()
        raise RuntimeError("Missing bridge_token credential")

    TOKEN = load_token()

    def validate_url(url: str) -> str:
        u = str(url or "").strip()
        parsed = urllib.parse.urlparse(u)
        if parsed.scheme not in ("http", "https") or not parsed.netloc:
            raise ValueError("URL must be a valid http:// or https:// address")
        return u

    def detect_human_gate(page) -> str | None:
        try:
            title = (page.title() or "").lower()
        except Exception:
            title = ""
        for pat in GATE_TITLE_PATTERNS:
            if pat in title:
                return f"Verification/challenge page detected in title: '{page.title()}'"
        for sel in GATE_SELECTORS:
            try:
                if page.locator(sel).count() > 0:
                    return f"Human verification or CAPTCHA widget detected ({sel})"
            except Exception:
                pass
        try:
            body_head = (page.inner_text("body", timeout=2000) or "")[:3000].lower()
        except Exception:
            body_head = ""
        for pat in GATE_TEXT_PATTERNS:
            if pat in body_head:
                return f"Human verification prompt detected ('{pat}')"
        return None

    def extract_snapshot(page, max_chars: int = 12000, include_screenshot: bool = False) -> dict:
        gate_reason = detect_human_gate(page)
        title = ""
        text = ""
        links = []
        try:
            title = page.title()
        except Exception:
            pass
        try:
            raw_text = page.inner_text("body", timeout=5000) or ""
            text = re.sub(r"\n{3,}", "\n\n", raw_text).strip()[:max_chars]
        except Exception:
            text = ""
        try:
            links = page.evaluate(
                """() => {
                    const out = [];
                    const seen = new Set();
                    for (const a of document.querySelectorAll("a[href]")) {
                        const href = a.href || "";
                        const label = (a.innerText || a.getAttribute("aria-label") || "").trim().slice(0, 120);
                        if (!href.startsWith("http") || seen.has(href)) continue;
                        seen.add(href);
                        out.push({text: label, href});
                        if (out.length >= 40) break;
                    }
                    return out;
                }"""
            )
        except Exception:
            links = []

        result = {
            "status": "human_action_required" if gate_reason else "ok",
            "url": page.url,
            "title": title,
            "text": text,
            "links": links,
            "novnc_url": NOVNC_URL,
        }
        if gate_reason:
            result["reason"] = gate_reason
            result["guidance"] = (
                "Automated browsing paused cleanly. Open the live noVNC browser window "
                f"({NOVNC_URL}) to complete verification or login directly, then call "
                "GET /v1/browse/state to continue."
            )
        if include_screenshot:
            try:
                png = page.screenshot(type="png", full_page=False)
                result["screenshot_b64"] = base64.b64encode(png).decode("ascii")
            except Exception as exc:
                result["screenshot_error"] = str(exc)
        return result

    class BrowserWorker:
        def __init__(self):
            self._q: queue.Queue = queue.Queue()
            self._ready = threading.Event()
            self._status = {"ready": False, "error": None, "url": "about:blank", "title": ""}
            self._thread = threading.Thread(target=self._run, daemon=True)
            self._thread.start()

        def _launch_context(self, pw):
            PROFILE_DIR.mkdir(parents=True, exist_ok=True)
            # Clear stale Chromium singleton locks (e.g. after VM reboot, hostname change, or CoW rollback)
            for stale in ("SingletonLock", "SingletonCookie", "SingletonSocket"):
                try:
                    (PROFILE_DIR / stale).unlink(missing_ok=True)
                except Exception:
                    pass
            ctx = pw.chromium.launch_persistent_context(
                user_data_dir=str(PROFILE_DIR),
                executable_path=CHROMIUM_BIN,
                headless=False,
                viewport={"width": 1400, "height": 860},
                args=[
                    "--no-first-run",
                    "--no-default-browser-check",
                    "--disable-gpu",
                    "--disable-dev-shm-usage",
                    "--window-position=0,0",
                    "--window-size=1440,900",
                ],
            )
            page = ctx.pages[0] if ctx.pages else ctx.new_page()
            page.set_default_timeout(20000)
            return ctx, page

        def _run(self):
            pw = None
            ctx = None
            page = None
            try:
                pw = sync_playwright().start()
                ctx, page = self._launch_context(pw)
                self._status = {"ready": True, "error": None, "url": page.url, "title": ""}
                self._ready.set()
                print(f"[browser] Chromium persistent session ready on DISPLAY={os.environ.get('DISPLAY')}", flush=True)
            except Exception as exc:
                self._status = {"ready": False, "error": str(exc), "url": "", "title": ""}
                self._ready.set()
                print(f"[browser] startup failed: {exc}", file=sys.stderr, flush=True)
                return

            while True:
                op, payload, reply_q = self._q.get()
                try:
                    if page.is_closed():
                        page = ctx.pages[0] if ctx.pages else ctx.new_page()
                        page.set_default_timeout(20000)

                    if op == "state":
                        max_chars = min(max(int(payload.get("max_chars", 12000)), 500), 60000)
                        shot = bool(payload.get("screenshot", False))
                        res = extract_snapshot(page, max_chars=max_chars, include_screenshot=shot)
                        self._status.update({"url": res["url"], "title": res["title"]})
                        reply_q.put((True, res))

                    elif op == "fetch":
                        url = validate_url(payload.get("url", ""))
                        wait_ms = min(max(int(payload.get("wait_ms", 800)), 0), 10000)
                        max_chars = min(max(int(payload.get("max_chars", 12000)), 500), 60000)
                        shot = bool(payload.get("screenshot", False))
                        t0 = time.perf_counter()
                        resp = page.goto(url, wait_until="domcontentloaded", timeout=30000)
                        if wait_ms:
                            page.wait_for_timeout(wait_ms)
                        res = extract_snapshot(page, max_chars=max_chars, include_screenshot=shot)
                        res["http_status"] = resp.status if resp else None
                        res["duration_sec"] = round(time.perf_counter() - t0, 3)
                        self._status.update({"url": res["url"], "title": res["title"]})
                        reply_q.put((True, res))

                    elif op == "interact":
                        t0 = time.perf_counter()
                        actions = payload.get("actions") or []
                        if not isinstance(actions, list) or len(actions) > 25:
                            raise ValueError("actions must be a list of 1..25 steps")
                        start_url = payload.get("url")
                        if start_url:
                            page.goto(validate_url(start_url), wait_until="domcontentloaded", timeout=30000)
                            gate = detect_human_gate(page)
                            if gate:
                                res = extract_snapshot(page, include_screenshot=bool(payload.get("screenshot", True)))
                                res["completed_steps"] = 0
                                res["duration_sec"] = round(time.perf_counter() - t0, 3)
                                self._status.update({"url": res["url"], "title": res["title"]})
                                reply_q.put((True, res))
                                continue

                        completed = 0
                        for step in actions:
                            kind = str(step.get("type", "")).lower()
                            if kind == "goto":
                                page.goto(validate_url(step.get("url", "")), wait_until="domcontentloaded", timeout=30000)
                            elif kind == "click":
                                sel = str(step.get("selector", "")).strip()
                                if not sel:
                                    raise ValueError("click requires selector")
                                page.locator(sel).first.click(timeout=10000)
                            elif kind == "fill":
                                sel = str(step.get("selector", "")).strip()
                                val = str(step.get("value", ""))
                                if not sel:
                                    raise ValueError("fill requires selector")
                                page.locator(sel).first.fill(val, timeout=10000)
                            elif kind == "press":
                                key = str(step.get("key", "Enter"))
                                sel = str(step.get("selector", "")).strip()
                                if sel:
                                    page.locator(sel).first.press(key, timeout=10000)
                                else:
                                    page.keyboard.press(key)
                            elif kind == "scroll":
                                dy = int(step.get("dy", 600))
                                page.mouse.wheel(0, dy)
                            elif kind == "wait":
                                ms = min(max(int(step.get("ms", 1000)), 50), 10000)
                                page.wait_for_timeout(ms)
                            else:
                                raise ValueError(f"Unsupported action type: {kind}")
                            completed += 1
                            gate = detect_human_gate(page)
                            if gate:
                                break

                        max_chars = min(max(int(payload.get("max_chars", 12000)), 500), 60000)
                        shot = bool(payload.get("screenshot", False))
                        res = extract_snapshot(page, max_chars=max_chars, include_screenshot=shot)
                        res["completed_steps"] = completed
                        res["total_steps"] = len(actions)
                        res["duration_sec"] = round(time.perf_counter() - t0, 3)
                        self._status.update({"url": res["url"], "title": res["title"]})
                        reply_q.put((True, res))

                    elif op == "reset":
                        clear_profile = bool(payload.get("clear_profile", False))
                        if clear_profile:
                            try:
                                ctx.close()
                            except Exception:
                                pass
                            shutil.rmtree(PROFILE_DIR, ignore_errors=True)
                            ctx, page = self._launch_context(pw)
                        else:
                            for p in list(ctx.pages)[1:]:
                                try:
                                    p.close()
                                except Exception:
                                    pass
                            page.goto("about:blank", wait_until="load", timeout=10000)
                        self._status.update({"url": page.url, "title": ""})
                        reply_q.put((True, {"status": "ok", "url": page.url, "cleared_profile": clear_profile}))
                    else:
                        reply_q.put((False, f"Unknown op: {op}"))
                except Exception as exc:
                    reply_q.put((False, str(exc)))

        def call(self, op: str, payload: dict, timeout: float = 60.0):
            if not self._ready.wait(timeout=15.0) or not self._status.get("ready"):
                raise RuntimeError(f"Browser worker not ready: {self._status.get('error')}")
            reply_q: queue.Queue = queue.Queue(maxsize=1)
            self._q.put((op, payload, reply_q))
            ok, data = reply_q.get(timeout=timeout)
            if not ok:
                raise RuntimeError(data)
            return data

        def health(self) -> dict:
            return {
                "status": "ok" if self._status.get("ready") else "starting",
                "service": "aios-browser-api",
                "node": socket.gethostname(),
                "os": "AI_OS Nix v0.6",
                "display": os.environ.get("DISPLAY", ":99"),
                "novnc_url": NOVNC_URL,
                "current_url": self._status.get("url", ""),
                "current_title": self._status.get("title", ""),
                "error": self._status.get("error"),
            }

    WORKER = BrowserWorker()

    class Handler(http.server.BaseHTTPRequestHandler):
        def _json(self, code: int, obj: dict):
            raw = json.dumps(obj).encode("utf-8")
            self.send_response(code)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

        def _check_auth(self) -> bool:
            hdr = self.headers.get("Authorization", "")
            if not hdr.startswith("Bearer ") or not hmac.compare_digest(hdr[7:].strip(), TOKEN):
                self._json(403, {"ok": False, "error": "unauthorized"})
                return False
            return True

        def do_GET(self):
            parsed = urllib.parse.urlparse(self.path)
            if parsed.path == "/health":
                self._json(200, WORKER.health())
                return
            if parsed.path == "/v1/browse/state":
                if not self._check_auth():
                    return
                qs = urllib.parse.parse_qs(parsed.query)
                shot = qs.get("screenshot", ["0"])[0] in ("1", "true", "yes")
                max_chars = int(qs.get("max_chars", ["12000"])[0])
                try:
                    res = WORKER.call("state", {"screenshot": shot, "max_chars": max_chars})
                    self._json(200, {"ok": True, "result": res})
                except Exception as exc:
                    self._json(500, {"ok": False, "error": str(exc)})
                return
            self._json(404, {"ok": False, "error": "not found"})

        def do_POST(self):
            if not self._check_auth():
                return
            parsed = urllib.parse.urlparse(self.path)
            ln = int(self.headers.get("Content-Length", "0"))
            raw = self.rfile.read(ln).decode("utf-8", errors="replace") if ln > 0 else "{}"
            try:
                body = json.loads(raw) if raw.strip() else {}
            except Exception:
                self._json(400, {"ok": False, "error": "invalid json"})
                return

            op_map = {
                "/v1/browse/fetch": "fetch",
                "/v1/browse/interact": "interact",
                "/v1/browse/reset": "reset",
            }
            op = op_map.get(parsed.path)
            if not op:
                self._json(404, {"ok": False, "error": "not found"})
                return
            try:
                res = WORKER.call(op, body, timeout=75.0)
                self._json(200, {"ok": True, "result": res})
            except ValueError as exc:
                self._json(400, {"ok": False, "error": str(exc)})
            except Exception as exc:
                self._json(500, {"ok": False, "error": str(exc)})

        def log_message(self, *args):
            pass

    print(f"[browser] AI_OS Browser API listening on 0.0.0.0:{API_PORT}", flush=True)
    http.server.ThreadingHTTPServer(("0.0.0.0", API_PORT), Handler).serve_forever()
  '';
in {
  # Readable fonts for real browser rendering (overrides headless profile defaults)
  fonts = {
    fontconfig.enable = lib.mkForce true;
    packages = with pkgs; [
      dejavu_fonts
      liberation_ttf
      noto-fonts
    ];
  };

  # Dedicated unprivileged browser sandbox account
  users.groups.aios-browser = {};
  users.users.aios-browser = {
    isSystemUser = true;
    group = "aios-browser";
    home = "/var/lib/aios-browser";
    createHome = true;
  };

  # Guest firewall: allow API (:8108) and noVNC (:6080); host QEMU SLIRP binds BOTH strictly to 127.0.0.1
  networking.firewall.allowedTCPPorts = [ 6080 8108 ];

  environment.systemPackages = with pkgs; [
    chromium
    openbox
    x11vnc
    novnc
    browserPy
  ];

  # 1. Virtual X11 Display (:99, 1440x900x24)
  systemd.services.aios-browser-xvfb = {
    description = "AI_OS Browser Sandbox Virtual Display (Xvfb :99)";
    after = [ "network.target" ];
    wantedBy = [ "multi-user.target" ];
    serviceConfig = {
      User = "aios-browser";
      Group = "aios-browser";
      Slice = "aios.slice";
      ExecStart = "${xvfbBin} :99 -screen 0 1440x900x24 -nolisten tcp -ac";
      ExecStartPost = "${pkgs.bash}/bin/bash -c 'for i in $(seq 1 30); do [ -S /tmp/.X11-unix/X99 ] && exit 0; sleep 0.2; done; exit 1'";
      Restart = "always";
      RestartSec = 2;
    };
  };

  # 2. Lightweight Window Manager (Openbox on :99)
  systemd.services.aios-browser-wm = {
    description = "AI_OS Browser Sandbox Window Manager (Openbox on :99)";
    after = [ "aios-browser-xvfb.service" ];
    requires = [ "aios-browser-xvfb.service" ];
    wantedBy = [ "multi-user.target" ];
    environment = {
      DISPLAY = ":99";
      HOME = "/var/lib/aios-browser";
    };
    serviceConfig = {
      User = "aios-browser";
      Group = "aios-browser";
      Slice = "aios.slice";
      ExecStart = "${pkgs.openbox}/bin/openbox";
      Restart = "always";
      RestartSec = 2;
    };
  };

  # 3. Local-only VNC server bridged to :99 (127.0.0.1:5900 inside guest)
  systemd.services.aios-browser-vnc = {
    description = "AI_OS Browser Sandbox VNC Server (127.0.0.1:5900)";
    after = [ "aios-browser-wm.service" ];
    requires = [ "aios-browser-xvfb.service" ];
    wantedBy = [ "multi-user.target" ];
    environment = {
      DISPLAY = ":99";
      HOME = "/var/lib/aios-browser";
    };
    serviceConfig = {
      User = "aios-browser";
      Group = "aios-browser";
      Slice = "aios.slice";
      ExecStart = "${pkgs.x11vnc}/bin/x11vnc -display :99 -localhost -nopw -forever -shared -rfbport 5900 -noxdamage";
      Restart = "always";
      RestartSec = 2;
    };
  };

  # 4. noVNC Web Viewer (:6080 -> guest 127.0.0.1:5900; host-bound to 127.0.0.1:6080)
  systemd.services.aios-browser-novnc = {
    description = "AI_OS Browser Sandbox noVNC Web Viewer (:6080)";
    after = [ "aios-browser-vnc.service" "network-online.target" ];
    wants = [ "aios-browser-vnc.service" "network-online.target" ];
    wantedBy = [ "multi-user.target" ];
    serviceConfig = {
      User = "aios-browser";
      Group = "aios-browser";
      Slice = "aios.slice";
      ExecStart = "${websockifyBin} --web ${novncWeb} 0.0.0.0:6080 127.0.0.1:5900";
      Restart = "always";
      RestartSec = 2;
    };
  };

  # 5. Authenticated Playwright + Chromium Browser API (:8108)
  systemd.services.aios-browser-api = {
    description = "AI_OS Authenticated Browser Automation API (:8108)";
    after = [ "aios-browser-wm.service" "network-online.target" ];
    requires = [ "aios-browser-xvfb.service" ];
    wants = [ "aios-browser-wm.service" "network-online.target" ];
    wantedBy = [ "multi-user.target" ];
    unitConfig.ConditionPathExists = "/etc/aios-mesh/token";
    environment = {
      DISPLAY = ":99";
      HOME = "/var/lib/aios-browser";
      XDG_CONFIG_HOME = "/var/lib/aios-browser/.config";
      XDG_CACHE_HOME = "/var/lib/aios-browser/.cache";
      AIOS_BROWSER_PORT = "8108";
      AIOS_BROWSER_PROFILE = "/var/lib/aios-browser/profile";
      AIOS_CHROMIUM_BIN = chromiumBin;
      AIOS_NOVNC_URL = "http://127.0.0.1:6080/vnc.html?autoconnect=1&resize=scale";
      PLAYWRIGHT_SKIP_VALIDATE_HOST_REQUIREMENTS = "1";
    };
    serviceConfig = {
      User = "aios-browser";
      Group = "aios-browser";
      Slice = "aios.slice";
      ExecStart = "${browserApiScript}";
      LoadCredential = [ "bridge_token:/etc/aios-mesh/token" ];
      Restart = "always";
      RestartSec = 3;
      NoNewPrivileges = true;
    };
  };

  users.motd = lib.mkForce ''
    ==================================================================
      AI_OS Browser VM (AI_OS Nix v0.6 — Isolated Chromium + noVNC)
      Live Human View: http://127.0.0.1:6080/vnc.html?autoconnect=1&resize=scale
      Browser API:     http://127.0.0.1:8108/health
    ==================================================================
  '';
}
