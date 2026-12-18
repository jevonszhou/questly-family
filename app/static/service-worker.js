const CACHE_NAME = "questly-static-v69";
const STATIC_ASSETS = [
  "/static/css/style.css?v=38",
  "/static/js/app.js?v=11",
  "/static/manifest.webmanifest?v=1",
  "/static/icons/icon-192.png?v=1",
  "/static/icons/icon-512.png?v=1",
  "/static/icons/icon-maskable-512.png?v=1",
];

self.addEventListener("install", (event) => {
  event.waitUntil(caches.open(CACHE_NAME).then((cache) => cache.addAll(STATIC_ASSETS)));
  self.skipWaiting();
});

self.addEventListener("activate", (event) => {
  event.waitUntil(caches.keys().then((keys) => Promise.all(
    keys.filter((key) => key.startsWith("questly-") && key !== CACHE_NAME)
      .map((key) => caches.delete(key))
  )));
  self.clients.claim();
});

self.addEventListener("fetch", (event) => {
  const request = event.request;
  const url = new URL(request.url);
  if (request.method !== "GET" || url.origin !== self.location.origin ||
      !url.pathname.startsWith("/static/") || request.headers.has("Range")) return;
  const cache = caches.open(CACHE_NAME);
  const hit = cache.then(store => store.match(request)).catch(() => undefined);
  // Versioned static resources also have immutable HTTP caching on first visit.
  const versioned = /^\d+$/.test(url.searchParams.get("v"));
  const reload = request.cache === "reload" || request.cache === "no-cache";
  const fresh = hit.then(cached => {
    if (!cached || !versioned || reload) return fetch(request);
  });
  // Keep the worker alive until the cache write finishes. An offline revalidation
  // must not reject a request already satisfied by the static cache.
  event.waitUntil(fresh.then(response => {
    if (response?.status !== 200 || response.redirected || response.headers.get("Cache-Control")?.includes("no-store")) return;
    const copy = response.clone();
    return cache.then(store => store.put(request, copy));
  }).catch(() => {}));
  event.respondWith(hit.then(cached => (reload ? fresh : cached || fresh)));
});
