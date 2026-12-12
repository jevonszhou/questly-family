/* Only immutable public files belong here. Bump the cache on asset changes. */
const CACHE_NAME = "questly-static-v29";
const OFFLINE = "/static/offline.html";
const STATIC_ASSETS = [
  OFFLINE, "/static/css/style.css?v=20", "/static/css/family.css?v=2",
  "/static/css/history.css?v=3", "/static/css/partial-navigation.css?v=2",
  "/static/css/mobile.css?v=3", "/static/js/pwa.js?v=1", "/static/js/app.js?v=6",
  "/static/js/family.js?v=3", "/static/js/partial-navigation.js?v=4", "/static/js/session-watch.js?v=1",
  "/static/icons/meadow.webp", "/static/manifest.webmanifest", "/static/icons/icon.svg",
  "/static/icons/icon-192.png", "/static/icons/icon-512.png", "/static/icons/icon-maskable-512.png",
  "/static/icons/apple-touch-icon.png", "/static/icons/favicon-32.png"
];

self.addEventListener("install", event => {
  const resources = STATIC_ASSETS.map(path => new Request(new URL(path, self.location.origin),
    { credentials: "omit", redirect: "error", cache: "reload" }));
  event.waitUntil(caches.open(CACHE_NAME).then(cache => cache.addAll(resources)));
});

self.addEventListener("message", event => {
  if (event.data === "questly:activate") event.waitUntil(self.skipWaiting());
});

self.addEventListener("activate", event => {
  event.waitUntil((async () => {
    const keys = await caches.keys();
    await Promise.all(keys.filter(k => k.startsWith("questly-static-") && k !== CACHE_NAME)
      .map(k => caches.delete(k)));
    await self.clients.claim();
  })());
});

self.addEventListener("fetch", event => {
  const request = event.request;
  const url = new URL(request.url);
  if (url.origin !== self.location.origin) return;
  if (request.mode === "navigate") {
    // One attempt only. Never queue a POST or cache a dynamic page, even on success.
    event.respondWith(fetch(request).catch(async () => {
      const fallback = await caches.match(OFFLINE, { cacheName: CACHE_NAME });
      return new Response(fallback ? fallback.body : "暂时无法连接，请联网后返回首页。",
        { status: 503, headers: { "Content-Type": fallback ? "text/html; charset=utf-8" : "text/plain; charset=utf-8",
                                  "Cache-Control": "no-store" } });
    }));
    return;
  }
  if (request.method === "GET" && STATIC_ASSETS.includes(url.pathname + url.search)) {
    event.respondWith(caches.match(request, { cacheName: CACHE_NAME })
      .then(cached => cached || fetch(request)));
  }
});
