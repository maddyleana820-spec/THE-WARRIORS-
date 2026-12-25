/* RTC Service Desk - service worker: installable app, offline start screen, phone notifications. */
const CACHE = 'rtc-desk-v2';
const SHELL = ['/', '/static/logo.png', '/manifest.webmanifest', '/static/icons/icon-192.png', '/static/icons/badge-96.png'];

self.addEventListener('install', event => {
  event.waitUntil(caches.open(CACHE).then(c => c.addAll(SHELL)).catch(() => {}).then(() => self.skipWaiting()));
});

self.addEventListener('activate', event => {
  event.waitUntil(caches.keys().then(keys => Promise.all(keys.filter(k => k !== CACHE).map(k => caches.delete(k))))
    .then(() => self.clients.claim()));
});

// Pages and static files only. API calls (tickets, login...) always go to the server, never to a cache.
self.addEventListener('fetch', event => {
  const req = event.request;
  if (req.method !== 'GET') return;
  const url = new URL(req.url);
  if (url.origin !== self.location.origin) return;
  const isPage = req.mode === 'navigate' || url.pathname === '/';
  const isStatic = url.pathname.startsWith('/static/') || url.pathname === '/manifest.webmanifest';
  if (isPage) {
    event.respondWith(fetch(req).then(res => {
      const copy = res.clone(); caches.open(CACHE).then(c => c.put('/', copy)); return res;
    }).catch(() => caches.match('/')));
  } else if (isStatic) {
    event.respondWith(caches.match(req).then(hit => {
      const net = fetch(req).then(res => { if (res.ok) { const copy = res.clone(); caches.open(CACHE).then(c => c.put(req, copy)); } return res; });
      return hit || net;
    }));
  }
});

function show(data) {
  const urgent = !!data.urgent;
  return self.registration.showNotification(data.title || 'RTC Service Desk', {
    body: data.body || '',
    icon: '/static/icons/icon-192.png',
    badge: '/static/icons/badge-96.png',
    tag: data.tag || undefined,
    renotify: urgent,
    requireInteraction: urgent,
    vibrate: urgent ? [400, 150, 400, 150, 800] : [120],
    data: { url: data.url || '/' },
  });
}

self.addEventListener('push', event => {
  let data = {};
  try { data = event.data ? event.data.json() : {}; } catch (e) { data = { body: event.data && event.data.text() }; }
  event.waitUntil(show(data));
});

// The open app asks the worker to show a notification (used for emergency alerts while the tab is hidden).
self.addEventListener('message', event => {
  if (event.data && event.data.type === 'notify') event.waitUntil(show(event.data));
});

self.addEventListener('notificationclick', event => {
  event.notification.close();
  const target = new URL(event.notification.data && event.notification.data.url || '/', self.location.origin).href;
  event.waitUntil(self.clients.matchAll({ type: 'window', includeUncontrolled: true }).then(list => {
    for (const c of list) {
      if (c.url.startsWith(self.location.origin)) { c.focus(); return c.navigate ? c.navigate(target) : null; }
    }
    return self.clients.openWindow(target);
  }));
});
