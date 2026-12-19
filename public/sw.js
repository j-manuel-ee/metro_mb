// sw.js — Caché del "cascarón" de la app, catálogo offline y notificaciones.
// Regla de oro: los DATOS EN VIVO (ETA, avisos, auth, realtime) NUNCA se sirven
// de caché; un tiempo de llegada viejo presentado como actual es peor que nada.
const VERSION = 'v2';                       // súbelo al cambiar archivos del shell
const SHELL = `shell-${VERSION}`;
const RUNTIME = `runtime-${VERSION}`;

const SHELL_FILES = [
  './', 'index.html', 'manifest.webmanifest', 'css/main.css',
  'js/app.js', 'js/config.js', 'js/api.js', 'js/geo.js', 'js/eta.js', 'js/alerts.js', 'js/favorites.js',
  'icons/icon-192.png', 'icons/icon-512.png',
];

// Catálogo casi estático: red primero (datos nuevos al instante); la caché solo cubre el modo sin conexión.
const CATALOG_PATHS = /\/rest\/v1\/(lines|stations|line_stations|line_directions|service_intervals)\b/;

self.addEventListener('install', (e) => {
  e.waitUntil(caches.open(SHELL).then((c) => c.addAll(SHELL_FILES)).then(() => self.skipWaiting()));
});

self.addEventListener('activate', (e) => {
  e.waitUntil((async () => {
    for (const k of await caches.keys()) if (k !== SHELL && k !== RUNTIME) await caches.delete(k);
    await self.clients.claim();
  })());
});

self.addEventListener('fetch', (e) => {
  const req = e.request;
  if (req.method !== 'GET') return;
  const url = new URL(req.url);

  if (url.hostname.endsWith('.supabase.co') || url.port === '54321') {
    if (CATALOG_PATHS.test(url.pathname)) e.respondWith(networkFirst(req, RUNTIME));
    return;                                  // en vivo: directo a red, sin caché
  }
  if (url.hostname === 'esm.sh') return e.respondWith(cacheFirst(req, RUNTIME)); // supabase-js
  if (url.origin === self.location.origin) {
    if (req.mode === 'navigate') return e.respondWith(networkFirstShell(req));
    return e.respondWith(staleWhileRevalidate(req, SHELL));
  }
});

async function staleWhileRevalidate(req, cacheName) {
  const cache = await caches.open(cacheName);
  const hit = await cache.match(req);
  const net = fetch(req).then((res) => { if (res.ok) cache.put(req, res.clone()); return res; }).catch(() => null);
  return hit || (await net) || Response.error();
}

async function networkFirst(req, cacheName) {
  const cache = await caches.open(cacheName);
  try {
    const res = await fetch(req);
    if (res.ok) cache.put(req, res.clone());
    return res;
  } catch {
    return (await cache.match(req)) || Response.error();
  }
}

async function cacheFirst(req, cacheName) {
  const cache = await caches.open(cacheName);
  const hit = await cache.match(req);
  if (hit) return hit;
  const res = await fetch(req);
  if (res.ok) cache.put(req, res.clone());
  return res;
}

async function networkFirstShell(req) {
  try { return await fetch(req); }
  catch { return (await caches.match(new URL('index.html', self.registration.scope))) || Response.error(); }
}

// --- Notificaciones -----------------------------------------------------
// Hoy las dispara la página (alerts.js) con registration.showNotification().
// Este handler deja listo el camino para Web Push (VAPID) cuando se agregue.
self.addEventListener('push', (e) => {
  const d = e.data ? e.data.json() : {};
  e.waitUntil(self.registration.showNotification(d.title || 'Aviso de transporte', {
    body: d.body, tag: d.tag, icon: 'icons/icon-192.png', data: d,
  }));
});

self.addEventListener('notificationclick', (e) => {
  e.notification.close();
  e.waitUntil((async () => {
    const wins = await self.clients.matchAll({ type: 'window', includeUncontrolled: true });
    if (wins[0]) { await wins[0].focus(); wins[0].postMessage({ type: 'open-alerts' }); }
    else await self.clients.openWindow('./');
  })());
});