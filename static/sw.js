/* AlienXFile PWA Service Worker — Minimal network-first, never caches private shares. */
self.addEventListener('install', function () {
  self.skipWaiting();
});

self.addEventListener('activate', function (event) {
  event.waitUntil(self.clients.claim());
});

self.addEventListener('fetch', function (event) {
  /* Pass all requests directly to network; never cache private share URLs or API responses. */
  return;
});
