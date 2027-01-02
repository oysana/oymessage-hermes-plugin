// OyMessage service worker. It shows the pushes Hermes sends and opens their chat. On the website it caches
// nothing and handles no fetch, so the site behaves exactly as without it. Inside Hermes the worker also caches the
// page: Hermes answers plugin files with no-store, so hashed files under assets/ are served cache-first and
// index.html network-first with a cached fallback, in one cache per build.
const scopeUrl = new URL(self.registration.scope);
const base = scopeUrl.pathname.endsWith('/') ? scopeUrl.pathname : `${scopeUrl.pathname}/`;
const inHermes = base !== '/';
const CACHE_PREFIX = 'oymessage-hermes-';
const META_CACHE = 'oymessage-hermes-meta';
const VERSION_KEY = new URL('__oymessage_version__', self.registration.scope).href;
const INDEX_KEY = new URL(`${base}index.html`, self.location.origin).href;

self.addEventListener('install', () => self.skipWaiting());
self.addEventListener('activate', (event) => event.waitUntil(self.clients.claim()));

function assetUrl(path) {
  return new URL(path, self.location.origin).href;
}

function targetUrl(path) {
  let url;
  try {
    url = new URL(typeof path === 'string' && path ? path : '/home', self.location.origin);
  } catch {
    url = new URL('/home', self.location.origin);
  }
  if (url.origin !== self.location.origin) url = new URL('/home', self.location.origin);
  if (!inHermes) return url.href;
  if (url.pathname.startsWith(base) && url.pathname.endsWith('index.html')) return url.href;
  const route = `${url.pathname}${url.search}`;
  if (route.startsWith('/api/') || route.startsWith('/login')) return assetUrl(`${base}index.html#/home`);
  return assetUrl(`${base}index.html#${route}`);
}

// The demo lives under /demo and knows nothing of the paired Hermes.
const isDemo = (client) => /^\/demo(\/|$)/.test(new URL(client.url).pathname);

self.addEventListener('push', (event) => {
  let data = {};
  try { data = event.data ? event.data.json() : {}; } catch { data = {}; }
  const title = typeof data.title === 'string' && data.title ? data.title : 'OyMessage';
  event.waitUntil((async () => {
    const windows = await self.clients.matchAll({ type: 'window', includeUncontrolled: true });
    // The person is looking at OyMessage right now: the page itself shows what happened.
    if (windows.some((client) => client.visibilityState === 'visible' && client.focused && !isDemo(client))) return;
    const icon = assetUrl(`${base}assets/brand/oy-app-192.png`);
    await self.registration.showNotification(title, {
      body: typeof data.body === 'string' ? data.body : '',
      tag: typeof data.tag === 'string' ? data.tag : undefined,
      renotify: typeof data.tag === 'string',
      icon,
      badge: icon,
      data: { url: targetUrl(data.url) },
    });
  })());
});

self.addEventListener('notificationclick', (event) => {
  event.notification.close();
  const url = targetUrl(event.notification.data && event.notification.data.url);
  event.waitUntil((async () => {
    const windows = await self.clients.matchAll({ type: 'window', includeUncontrolled: true });
    const open = windows.find((client) => {
      const target = new URL(client.url);
      return target.origin === self.location.origin && !isDemo(client) && (!inHermes || target.pathname.startsWith(base));
    });
    if (open) {
      // The open app routes in place, so its connection and drafts stay.
      open.postMessage({ type: 'oy:open', url });
      await open.focus();
      return;
    }
    await self.clients.openWindow(url);
  })());
});

// ---- Hermes only: the page's files ----

async function digest(text) {
  const buffer = await crypto.subtle.digest('SHA-256', new TextEncoder().encode(text));
  return [...new Uint8Array(buffer)].map((byte) => byte.toString(16).padStart(2, '0')).join('');
}

async function currentCacheName() {
  const meta = await caches.open(META_CACHE);
  const answer = await meta.match(VERSION_KEY);
  return answer ? answer.text() : null;
}

async function rememberCache(name) {
  const meta = await caches.open(META_CACHE);
  await meta.put(VERSION_KEY, new Response(name));
}

async function dropOlderCaches(current) {
  for (const name of await caches.keys()) {
    if (name.startsWith(CACHE_PREFIX) && name !== current) await caches.delete(name);
  }
}

async function cachedIndex() {
  const current = await currentCacheName();
  const names = [...(current ? [current] : []), ...(await caches.keys()).filter((name) => name.startsWith(CACHE_PREFIX) && name !== current)];
  for (const name of names) {
    const cached = await (await caches.open(name)).match(INDEX_KEY);
    if (cached) {
      if (name !== current) await rememberCache(name);
      return cached;
    }
  }
  return undefined;
}

async function serveIndex(request) {
  try {
    const response = await fetch(request);
    const finalUrl = new URL(response.url);
    // Signed out (Hermes sent /login) or another origin: never cache or replace the app page.
    if (finalUrl.origin !== self.location.origin || !finalUrl.pathname.startsWith(base)) return response;
    if (!response.ok) return (await cachedIndex()) || response;
    const text = await response.clone().text();
    const name = CACHE_PREFIX + (await digest(text)).slice(0, 16);
    const cache = await caches.open(name);
    await cache.put(INDEX_KEY, response.clone());
    await rememberCache(name);
    await dropOlderCaches(name);
    return response;
  } catch {
    return (await cachedIndex()) || Response.error();
  }
}

async function serveAsset(request) {
  const name = await currentCacheName();
  if (name) {
    const cached = await (await caches.open(name)).match(request);
    if (cached) return cached;
  }
  const response = await fetch(request);
  if (response.ok && name) {
    const cache = await caches.open(name);
    await cache.put(request, response.clone());
  }
  return response;
}

self.addEventListener('fetch', (event) => {
  if (!inHermes) return;
  const request = event.request;
  if (request.method !== 'GET') return;
  let url;
  try { url = new URL(request.url); } catch { return; }
  if (url.origin !== self.location.origin) return;
  if (url.pathname.startsWith('/api') || url.pathname.startsWith('/login')) return;
  if (!url.pathname.startsWith(base)) return;
  const path = url.pathname.slice(base.length);
  if (path === 'index.html' || path === '') {
    event.respondWith(serveIndex(request));
    return;
  }
  if (path.startsWith('assets/')) event.respondWith(serveAsset(request));
});
