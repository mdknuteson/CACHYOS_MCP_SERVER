/* USCSS Nostromo // MU-TH-UR 6000 — Minimal Network-First PWA Service Worker
 * Enables native install prompts (Android / Windows Chrome & Edge) without ever
 * serving stale API/telemetry responses or interfering with SSE/WebSockets.
 */
const CACHE_NAME = "muthur-6000-shell-v1";
const SHELL_ASSETS = [
  "/manifest.json",
  "/matter/manifest.json",
  "/icon.svg",
  "/icon-192.png",
  "/icon-512.png",
  "/matter/icon-192.png",
  "/matter/icon-512.png",
  "/static/mainframe.css",
  "/static/mainframe.js",
];

self.addEventListener("install", (event) => {
  event.waitUntil(
    caches
      .open(CACHE_NAME)
      .then((cache) => cache.addAll(SHELL_ASSETS).catch(() => {}))
      .then(() => self.skipWaiting())
  );
});

self.addEventListener("activate", (event) => {
  event.waitUntil(
    caches
      .keys()
      .then((keys) =>
        Promise.all(keys.filter((k) => k !== CACHE_NAME).map((k) => caches.delete(k)))
      )
      .then(() => self.clients.claim())
  );
});

self.addEventListener("fetch", (event) => {
  const req = event.request;
  if (req.method !== "GET") return;
  const url = new URL(req.url);
  if (url.origin !== self.location.origin) return;
  // Never intercept API, auth, WebSocket, or streaming routes.
  if (
    url.pathname.startsWith("/api/") ||
    url.pathname.startsWith("/ws") ||
    url.pathname.startsWith("/health") ||
    url.pathname.startsWith("/ready")
  ) {
    return;
  }

  event.respondWith(
    fetch(req)
      .then((res) => {
        if (res && res.status === 200 && res.type === "basic") {
          const copy = res.clone();
          caches.open(CACHE_NAME).then((c) => c.put(req, copy)).catch(() => {});
        }
        return res;
      })
      .catch(() => caches.match(req))
  );
});
