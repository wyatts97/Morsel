// Makes the app open fast, and keeps a shell for when the server can't be reached. API calls always go to the network.
const CACHE = 'morsel-v9';
const SHELL = ['/manifest.webmanifest', '/icon-192.png', '/icon-512.png', '/apple-touch-icon.png'];

self.addEventListener('install', (e) => {
  e.waitUntil(caches.open(CACHE).then(async (c) => {
    await c.addAll(SHELL);
    // The page carries your data when you're signed in, so the copy kept for offline is fetched signed out.
    const page = await fetch('/', { credentials: 'omit' });
    if (page.ok) await c.put('/', page);
  }).then(() => self.skipWaiting()));
});

self.addEventListener('activate', (e) => {
  e.waitUntil(
    caches.keys().then((keys) => Promise.all(keys.filter((k) => k !== CACHE).map((k) => caches.delete(k))))
      .then(() => self.clients.claim())
  );
});

// Keeps a copy, and drops older versions of the same file (app.js?v=old once app.js?v=new is in).
async function store(req, res) {
  const c = await caches.open(CACHE);
  const url = new URL(req.url);
  if (url.searchParams.has('v')) {
    for (const k of await c.keys()) {
      const u = new URL(k.url);
      if (u.pathname === url.pathname && u.search !== url.search) await c.delete(k);
    }
  }
  await c.put(req, res);
}

self.addEventListener('fetch', (e) => {
  const req = e.request;
  const url = new URL(req.url);
  if (req.method !== 'GET' || url.origin !== location.origin || url.pathname.startsWith('/api/')) return;

  // The page: always fresh, since it carries today's numbers. Never stored; the signed-out shell is the fallback.
  if (req.mode === 'navigate') {
    e.respondWith(fetch(req).catch(() => caches.match('/')));
    return;
  }

  // app.js?v=<hash>, style.css?v=<hash> and /vendor/<name>-<version>: a file at such an address never changes,
  // so a kept copy is used straight away, with no trip to the server.
  if (url.searchParams.has('v') || url.pathname.startsWith('/vendor/')) {
    e.respondWith(caches.match(req).then((hit) => hit || fetch(req).then((res) => {
      if (res.ok) e.waitUntil(store(req, res.clone()));
      return res;
    })));
    return;
  }

  // Everything else (icons, manifest): network first so updates show up, the kept copy when offline.
  e.respondWith(
    fetch(req)
      .then((res) => {
        if (res.ok) e.waitUntil(store(req, res.clone()));
        return res;
      })
      .catch(() => caches.match(req))
  );
});
