// GNKER 工作台 service worker — minimal shell cache only.
// NEVER caches logged-in pages, API responses, or any business data:
// only the PWA manifest and brand icons are cached; everything else
// goes straight to the network.
const CACHE = "gnker-crm-shell-v1";
const SHELL = [
  "/static/manifest.webmanifest",
  "/brand/logo.png",
  "/brand/icon-192.png",
  "/brand/icon-512.png"
];

self.addEventListener("install", (event) => {
  event.waitUntil(
    caches.open(CACHE).then((cache) => cache.addAll(SHELL)).then(() => self.skipWaiting())
  );
});

self.addEventListener("activate", (event) => {
  event.waitUntil(
    caches.keys()
      .then((keys) => Promise.all(keys.filter((k) => k !== CACHE).map((k) => caches.delete(k))))
      .then(() => self.clients.claim())
  );
});

self.addEventListener("fetch", (event) => {
  const url = new URL(event.request.url);
  if (event.request.method !== "GET" || !SHELL.includes(url.pathname)) {
    return; // network only for pages, API, and everything else
  }
  event.respondWith(
    caches.match(event.request).then((hit) => hit || fetch(event.request))
  );
});
