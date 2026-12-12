/* Deliver this at the original URL for installations that opt out. */
self.addEventListener("install", event => event.waitUntil(self.skipWaiting()));
self.addEventListener("activate", event => {
  event.waitUntil((async () => {
    const keys = await caches.keys();
    await Promise.all(keys.filter(key => key.startsWith("questly-static-")).map(key => caches.delete(key)));
    await self.registration.unregister();
  })());
});
