const CACHE_NAME = "questly-static-v67";
const STATIC_ASSETS = [
  "/static/css/style.css?v=38",
  "/static/js/app.js?v=11",
  "/static/manifest.webmanifest",
  "/static/icons/icon-192.png",
  "/static/icons/icon-512.png",
  "/static/icons/icon-maskable-512.png",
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
      !url.pathname.startsWith("/static/")) return;
  const cache = caches.open(CACHE_NAME);
  const hit = cache.then(store => store.match(request)).catch(() => undefined);
  // These large banners are also invalidated by CACHE_NAME on asset releases.
  const banner = /^\/static\/icons\/preview\/(meadow|companions)\.webp$/.test(url.pathname);
  const versioned = banner || (/^\d+$/.test(url.searchParams.get("v")) && /\.(js|css)$/.test(url.pathname));
  const reload = request.cache === "reload" || request.cache === "no-cache";
  const fresh = hit.then(cached => {
    if (!cached || !versioned || reload) return fetch(request);
  });
  // Keep the worker alive until the cache write finishes. An offline revalidation
  // must not reject a request already satisfied by the static cache.
  event.waitUntil(fresh.then(response => {
    if (!response?.ok || response.redirected) return;
    const copy = response.clone();
    return cache.then(store => store.put(request, copy));
  }).catch(() => {}));
  event.respondWith(hit.then(cached => (reload ? fresh : cached || fresh)));
});
