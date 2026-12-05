/**
 * ClassUp Service Worker
 *
 * PRIVACY RULE — this worker never stores pages (HTML navigations), PDFs, CSV
 * exports or API responses. On a shared phone the next person must not be
 * able to see the last person's data from Cache Storage. Only versioned
 * static assets (css/js/fonts/images) and the offline fallback page are kept.
 *
 * Strategies:
 * - **Navigation requests** (HTML pages): network only. Uses navigation
 *   preload so the request starts while the worker boots. If the network
 *   fails, the precached offline page is shown. Pages are never cached.
 * - **Static css/js/fonts** (/static/…): stale-while-revalidate. Looks in the
 *   runtime cache first (exact URL), then the precache (ignoring `?v=` so the
 *   versioned URLs in templates match the precached ones).
 * - **Content-hashed static** (`?v=<12 hex>`, see asset_url()): exact URL
 *   from the runtime cache, else network; the precache (ignoring `?v=`)
 *   only when offline. Never serves an older build for a new hash.
 * - **Icons / images** under /static/img: cache-first, same lookup order.
 * - **API requests** (/api/…): network only, JSON error body when offline.
 * - **Everything else** (PDFs, CSV exports, downloads, …): not intercepted —
 *   the browser fetches it directly and nothing is stored.
 *
 * Login / logout wipe the runtime cache (never the precache), so nothing
 * picked up during one session survives into the next.
 *
 * Updates: a new worker installs and then WAITS. It only takes over when the
 * user taps "Reload" on the "New version available" toast (pwa.js posts
 * SKIP_WAITING), or when every ClassUp tab has been closed. This way an
 * update never reloads a page with a half-filled form.
 *
 * Bump CACHE_VERSION below on every meaningful UI/static asset change so
 * phones pick up the new worker and drop the old caches.
 */

const CACHE_VERSION = 'v11';
const PRECACHE = `classup-precache-${CACHE_VERSION}`;
const RUNTIME = `classup-runtime-${CACHE_VERSION}`;
const RUNTIME_PREFIX = 'classup-runtime-';
const OFFLINE_URL = '/offline';

// Files we want immediately available offline.
const PRECACHE_URLS = [
  OFFLINE_URL,
  '/static/css/app.css',
  // Prebuilt Tailwind + self-hosted Inter, so the offline page is styled.
  // (In TAILWIND_MODE=cdn the CSS file may not exist: a precache miss is
  // logged and ignored.)
  '/static/css/tailwind.css',
  '/static/fonts/inter-latin-var.woff2',
  '/static/fonts/inter-latin-ext-var.woff2',
  '/static/js/csp-actions.js',
  '/static/js/app.js',
  '/static/img/icons/icon-192.png',
  '/static/img/icons/icon-512.png',
  '/static/img/icons/apple-touch-icon-180.png',
  '/static/manifest.webmanifest',
];

// Requests that start or end a session. Any request to one of these (any
// method) wipes the runtime cache.
const AUTH_BOUNDARY_PATHS = new Set([
  '/login',
  '/logout',
  '/register',
  '/api/v1/auth/login',
  '/api/v1/auth/logout',
  '/api/v1/auth/register',
  '/api/v1/auth/trial-signup',
]);

// Only these static file types are ever stored. Anything else under /static
// (a PDF, a CSV, …) passes straight through to the network.
const CACHEABLE_STATIC = /\.(?:css|js|mjs|woff2?|ttf|otf|svg|png|jpe?g|gif|webp|avif|ico|webmanifest)$/i;

// ============================================================================
// Install — precache the shell. No skipWaiting: the new worker waits until
// the user asks for the update (see pwa.js).
// ============================================================================
self.addEventListener('install', (event) => {
  event.waitUntil(
    Promise.all([
      caches.open(PRECACHE).then((cache) =>
        // Individual adds with catch so one missing file doesn't fail the
        // install. The offline page is fetched without cookies so it never
        // carries anything user-specific.
        Promise.all(
          PRECACHE_URLS.map((url) => {
            const req = url === OFFLINE_URL
              ? new Request(url, { credentials: 'omit' })
              : url;
            return cache.add(req).catch((err) => {
              console.warn('[SW] Precache miss:', url, err);
            });
          })
        )
      ),
      // Older workers stored pages in their runtime cache. Drop those now,
      // even before this worker activates.
      clearRuntimeCaches({ keepCurrent: true }),
    ])
  );
});

// ============================================================================
// Activate — clean up old caches, turn on navigation preload
// ============================================================================
self.addEventListener('activate', (event) => {
  event.waitUntil(
    (async () => {
      const keys = await caches.keys();
      await Promise.all(
        keys
          .filter((k) => k !== PRECACHE && k !== RUNTIME)
          .map((k) => caches.delete(k))
      );
      if (self.registration.navigationPreload) {
        try {
          await self.registration.navigationPreload.enable();
        } catch (err) { /* not supported — plain fetch is used */ }
      }
      await self.clients.claim();
    })()
  );
});

// ============================================================================
// Fetch routing
// ============================================================================
self.addEventListener('fetch', (event) => {
  const { request } = event;
  const url = new URL(request.url);
  const sameOrigin = url.origin === self.location.origin;

  // Session boundary — wipe the runtime cache (any method).
  if (sameOrigin && AUTH_BOUNDARY_PATHS.has(url.pathname)) {
    event.waitUntil(clearRuntimeCaches());
  }

  // Only handle GETs — POST/PUT/DELETE always hit the network.
  if (request.method !== 'GET') return;

  // Cross-origin (CDN, fonts, analytics…) — let the browser handle it.
  if (!sameOrigin) return;

  // Server-Sent Events
  if ((request.headers.get('accept') || '').includes('text/event-stream')) return;

  // API — network only, never cached.
  if (url.pathname.startsWith('/api/')) {
    event.respondWith(networkOnlyWithJsonOffline(request));
    return;
  }

  // Page loads — network only (with navigation preload), offline fallback.
  if (request.mode === 'navigate') {
    event.respondWith(navigationNetworkOnly(event));
    return;
  }

  if (url.pathname.startsWith('/static/') && CACHEABLE_STATIC.test(url.pathname)) {
    if (isContentHashed(url)) {
      event.respondWith(hashedFirst(request));
    } else if (url.pathname.startsWith('/static/img/')) {
      event.respondWith(cacheFirst(request));
    } else {
      event.respondWith(staleWhileRevalidate(request));
    }
    return;
  }

  // Everything else (PDFs, CSV exports, downloads, HTML fragments…) is left
  // to the browser so nothing is stored.
});

// ============================================================================
// Cache helpers
// ============================================================================

/** Delete runtime caches. The precache is never touched here. */
async function clearRuntimeCaches(opts) {
  const keepCurrent = !!(opts && opts.keepCurrent);
  const keys = await caches.keys();
  await Promise.all(
    keys
      .filter((k) => k.startsWith(RUNTIME_PREFIX) && !(keepCurrent && k === RUNTIME))
      .map((k) => caches.delete(k))
  );
}

/**
 * Look up a static asset: runtime cache (exact URL, so a new `?v=` gets the
 * new file once fetched), then the precache ignoring the query string.
 */
async function lookupStatic(request) {
  const runtime = await caches.open(RUNTIME);
  const hit = await runtime.match(request);
  if (hit) return hit;
  const precache = await caches.open(PRECACHE);
  return (await precache.match(request)) || (await precache.match(request, { ignoreSearch: true }));
}

function isStorable(response) {
  if (!response || !response.ok || response.type !== 'basic') return false;
  const type = (response.headers.get('content-type') || '').toLowerCase();
  if (/no-store|private/i.test(response.headers.get('Cache-Control') || '')) return false;
  // Belt and braces: never store HTML, JSON, PDF or CSV, whatever the URL.
  return !/text\/html|application\/json|application\/pdf|text\/csv/.test(type);
}

async function putRuntime(request, response) {
  if (!isStorable(response)) return;
  try {
    const cache = await caches.open(RUNTIME);
    await cache.put(request, response);
  } catch (err) { /* quota etc. — ignore */ }
}

// ============================================================================
// Strategies
// ============================================================================

async function offlineResponse() {
  const offline = await caches.match(OFFLINE_URL, { cacheName: PRECACHE });
  if (offline) return offline;
  return new Response('Offline', {
    status: 503,
    headers: { 'Content-Type': 'text/plain' },
  });
}

async function navigationNetworkOnly(event) {
  try {
    const preloaded = await event.preloadResponse;
    if (preloaded) return preloaded;
    return await fetch(event.request);
  } catch (err) {
    return offlineResponse();
  }
}

async function networkOnlyWithJsonOffline(request) {
  try {
    return await fetch(request);
  } catch (err) {
    return new Response(
      JSON.stringify({
        status: 'error',
        message: 'You appear to be offline. Please check your connection and retry.',
        offline: true,
      }),
      {
        status: 503,
        headers: { 'Content-Type': 'application/json' },
      }
    );
  }
}

async function cacheFirst(request) {
  const cached = await lookupStatic(request);
  if (cached) return cached;
  try {
    const response = await fetch(request);
    await putRuntime(request, response.clone());
    return response;
  } catch (err) {
    return new Response('', { status: 504 });
  }
}

/**
 * Content-hashed URL (`?v=<12 hex>` from asset_url()): the bytes at this URL
 * never change, so an exact cached copy is always right. A new hash must
 * NOT be answered from the precache (that would serve the previous build's
 * CSS) unless the network is down.
 */
function isContentHashed(url) {
  return /^[0-9a-f]{12}$/.test(url.searchParams.get('v') || '');
}

async function hashedFirst(request) {
  const runtime = await caches.open(RUNTIME);
  const hit = await runtime.match(request);
  if (hit) return hit;
  try {
    const response = await fetch(request);
    await putRuntime(request, response.clone());
    return response;
  } catch (err) {
    const precache = await caches.open(PRECACHE);
    return (await precache.match(request, { ignoreSearch: true })) || new Response('', { status: 504 });
  }
}

async function staleWhileRevalidate(request) {
  const cached = await lookupStatic(request);
  const networkPromise = fetch(request)
    .then(async (response) => {
      await putRuntime(request, response.clone());
      return response;
    })
    .catch(() => null);
  if (cached) return cached;
  return (await networkPromise) || new Response('', { status: 504 });
}

// ============================================================================
// Messaging
//   SKIP_WAITING   — the user tapped "Reload" on the update toast
//   CLEAR_RUNTIME  — a page signalled a session boundary (login page shown)
// ============================================================================
self.addEventListener('message', (event) => {
  const data = event.data;
  const type = typeof data === 'string' ? data : data && data.type;
  if (type === 'SKIP_WAITING') {
    self.skipWaiting();
  } else if (type === 'CLEAR_RUNTIME') {
    event.waitUntil(clearRuntimeCaches());
  }
});

// ============================================================================
// Web Push
//
// Servers send an encrypted payload via the user's push service (Apple/FCM/
// Mozilla). The browser wakes the service worker and fires `push` even when
// the app isn't open. We MUST call showNotification() inside the event;
// silent push (where the SW does work without a visible notification) is
// allowed on Chrome but iOS Safari penalises apps that do it and will
// eventually revoke the push permission. So we always show something.
//
// Payload contract (what the server sends as JSON):
// {
//   "title":  string  (required-ish — falls back to "ClassUp")
//   "body":   string  (the main message)
//   "url":    string  (where notificationclick should navigate)
//   "tag":    string  (collapse-key — same tag replaces previous notification)
//   "icon":   string  (URL; defaults to /static/img/icons/icon-192.png)
// }
// ============================================================================
self.addEventListener('push', (event) => {
  let data = {};
  try {
    data = event.data ? event.data.json() : {};
  } catch (e) {
    // Server sent text/plain — wrap as a body so we still show something
    try { data = { title: 'ClassUp', body: event.data ? event.data.text() : '' }; }
    catch (_) { data = {}; }
  }

  const title = data.title || 'ClassUp';
  const options = {
    body: data.body || '',
    icon: data.icon || '/static/img/icons/icon-192.png',
    badge: '/static/img/icons/icon-192.png',
    tag: data.tag || undefined,
    // renotify=true makes a same-tag replacement still vibrate/sound; without
    // it, replacements are silent (good for "unread count goes from 1 → 2")
    renotify: !!data.tag,
    data: { url: data.url || '/' },
    // requireInteraction keeps the notification on screen until tapped on
    // Chrome desktop; iOS ignores this. Leave it false so the user isn't
    // forced to interact with every routine message.
    requireInteraction: false,
  };

  event.waitUntil(self.registration.showNotification(title, options));
});

// Clicking a notification — focus an existing window if it's already on the
// target URL, otherwise open a new one. Always close the notification first.
self.addEventListener('notificationclick', (event) => {
  event.notification.close();
  const targetUrl = (event.notification.data && event.notification.data.url) || '/';

  event.waitUntil(
    clients.matchAll({ type: 'window', includeUncontrolled: true }).then((windowClients) => {
      for (const client of windowClients) {
        try {
          // Match by pathname so query strings don't prevent reuse
          const clientPath = new URL(client.url).pathname;
          const targetPath = new URL(targetUrl, self.location.origin).pathname;
          if (clientPath === targetPath && 'focus' in client) {
            return client.focus();
          }
        } catch (e) { /* malformed URL — fall through to openWindow */ }
      }
      if (clients.openWindow) return clients.openWindow(targetUrl);
    })
  );
});

// Push service may revoke a subscription (expired auth, user reset, etc.).
// `pushsubscriptionchange` fires when that happens; we'd re-subscribe + tell
// the server. For now just log — the next regular subscribe call (from the
// notifications settings page) will refresh the row.
self.addEventListener('pushsubscriptionchange', (event) => {
  // Best-effort: re-subscribe using the old applicationServerKey and POST
  // the new endpoint to the server. The page-level fallback handles this
  // better since it knows the auth context.
  console.warn('[SW] pushsubscriptionchange — page will refresh subscription on next visit');
});
