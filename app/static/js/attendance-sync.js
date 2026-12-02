/**
 * ClassUp attendance sync: offline-first queue for register actions.
 *
 * Every tap on the register becomes an event with its own id, saved in
 * IndexedDB *before* anything is sent. Events are sent in batches to
 * POST /api/v1/attendance/events/sync and stay on the device until the
 * server answers for them:
 *
 *   ACCEPTED / ALREADY_PROCESSED / DUPLICATE  -> done ("synced")
 *   CONFLICT / REJECTED                       -> done, shown to the teacher ("attention")
 *   RETRY, no answer, timeout, offline, 5xx   -> kept, retried with backoff
 *
 * A retry always sends the same event id and payload, so the server can
 * recognise it. Loaded on every staff page (base.html), so marks waiting
 * from an earlier visit (closed tab, phone restart) go out as soon as any
 * ClassUp page opens with a connection.
 *
 * Without IndexedDB (some private-browsing modes) the queue lives in memory
 * only; ClassUpAttendance.persistent is then false and the register says so.
 *
 * Privacy: events hold ids, statuses and staff notes, never names, and are
 * tagged with the signed-in user; another user's waiting events are never
 * sent with this user's session. Synced events are pruned after 36 hours.
 */
(() => {
    'use strict';

    const DB_NAME = 'classup-attendance';
    const DB_VERSION = 1;
    const ENDPOINT = '/api/v1/attendance/events/sync';
    const BATCH = 50;
    const REQUEST_TIMEOUT_MS = 20000;
    const MAX_BACKOFF_MS = 5 * 60 * 1000;
    const KEEP_SYNCED_MS = 36 * 3600 * 1000;
    const AUTO_SYNC_DELAY_MS = 800;
    const DONE = new Set(['ACCEPTED', 'ALREADY_PROCESSED', 'DUPLICATE']);
    const ATTENTION = new Set(['CONFLICT', 'REJECTED']);

    const script = document.currentScript;
    const userId = (script && script.dataset.userId) || '';

    // ------------------------------------------------------------------
    // Storage: IndexedDB, or memory when it isn't available
    // ------------------------------------------------------------------
    let dbPromise = null;
    let persistent = typeof indexedDB !== 'undefined';
    const memEvents = new Map();
    const memMeta = new Map();

    function openDb() {
        if (!persistent) return Promise.resolve(null);
        if (!dbPromise) {
            dbPromise = new Promise((resolve) => {
                let request;
                try {
                    request = indexedDB.open(DB_NAME, DB_VERSION);
                } catch (_) {
                    persistent = false;
                    resolve(null);
                    return;
                }
                request.onupgradeneeded = () => {
                    const db = request.result;
                    if (!db.objectStoreNames.contains('events')) {
                        const store = db.createObjectStore('events', { keyPath: 'event_id' });
                        store.createIndex('by_user', 'user_id');
                    }
                    if (!db.objectStoreNames.contains('meta')) db.createObjectStore('meta');
                };
                request.onsuccess = () => resolve(request.result);
                request.onerror = () => { persistent = false; resolve(null); };
                request.onblocked = () => { persistent = false; resolve(null); };
            });
        }
        return dbPromise;
    }

    function wrap(request) {
        return new Promise((resolve, reject) => {
            request.onsuccess = () => resolve(request.result);
            request.onerror = () => reject(request.error);
        });
    }

    async function store(name, mode) {
        const db = await openDb();
        if (!db) return null;
        return db.transaction(name, mode).objectStore(name);
    }

    async function putEvent(ev) {
        const s = await store('events', 'readwrite');
        if (!s) { memEvents.set(ev.event_id, ev); return; }
        await wrap(s.put(ev));
    }

    async function deleteEvent(id) {
        const s = await store('events', 'readwrite');
        if (!s) { memEvents.delete(id); return; }
        await wrap(s.delete(id));
    }

    async function allEvents() {
        const s = await store('events', 'readonly');
        const rows = s ? await wrap(s.index('by_user').getAll(userId)) : [...memEvents.values()];
        return rows.filter(e => e.user_id === userId);
    }

    async function getMeta(key) {
        const s = await store('meta', 'readonly');
        return s ? wrap(s.get(key)) : memMeta.get(key);
    }

    async function setMeta(key, value) {
        const s = await store('meta', 'readwrite');
        if (!s) { memMeta.set(key, value); return; }
        await wrap(s.put(value, key));
    }

    function newId() {
        if (crypto.randomUUID) return crypto.randomUUID();
        const b = crypto.getRandomValues(new Uint8Array(16));
        b[6] = (b[6] & 0x0f) | 0x40;
        b[8] = (b[8] & 0x3f) | 0x80;
        const h = [...b].map(x => x.toString(16).padStart(2, '0')).join('');
        return `${h.slice(0, 8)}-${h.slice(8, 12)}-${h.slice(12, 16)}-${h.slice(16, 20)}-${h.slice(20)}`;
    }

    let deviceIdCache = null;
    async function deviceId() {
        if (deviceIdCache) return deviceIdCache;
        let id = null;
        try { id = await getMeta('device_id'); } catch (_) { /* memory */ }
        if (!id) {
            id = 'web-' + newId();
            try { await setMeta('device_id', id); } catch (_) { /* memory */ }
        }
        deviceIdCache = id;
        return id;
    }

    // ------------------------------------------------------------------
    // Status + events for the page
    // ------------------------------------------------------------------
    const state = { syncing: false, lastSyncAt: null, lastError: null, authNeeded: false };

    function emit(name, detail) {
        window.dispatchEvent(new CustomEvent(name, { detail }));
    }

    async function status() {
        const events = await allEvents();
        const count = s => events.filter(e => e.state === s).length;
        return {
            pending: count('pending'),
            attention: count('attention'),
            synced: count('synced'),
            online: navigator.onLine,
            syncing: state.syncing,
            persistent,
            lastSyncAt: state.lastSyncAt,
            lastError: state.lastError,
            authNeeded: state.authNeeded,
        };
    }

    async function announce() {
        try { emit('classup:attendance-status', await status()); } catch (_) { /* storage gone */ }
    }

    // ------------------------------------------------------------------
    // Recording
    // ------------------------------------------------------------------
    /**
     * Save one action locally and queue it. Returns the stored event.
     * input: {student_id, class_id, attendance_date, action, status?, note?}
     */
    async function record(input) {
        const ev = {
            event_id: newId(),
            user_id: userId,
            student_id: input.student_id,
            class_id: input.class_id || null,
            attendance_date: input.attendance_date,
            action: input.action,
            status: input.status || null,
            note: input.note === undefined ? null : input.note,
            occurred_at: new Date().toISOString(),
            source: 'MANUAL',
            offline: !navigator.onLine,
            state: 'pending',
            attempts: 0,
            next_try_at: 0,
            created_at: Date.now(),
            result: null,
        };
        await putEvent(ev);
        await announce();
        scheduleSync(AUTO_SYNC_DELAY_MS);
        return ev;
    }

    async function list(filter = {}) {
        const events = await allEvents();
        return events
            .filter(e => (!filter.class_id || e.class_id === filter.class_id)
                && (!filter.attendance_date || e.attendance_date === filter.attendance_date))
            .sort((a, b) => a.created_at - b.created_at);
    }

    async function dismiss(eventId) {
        await deleteEvent(eventId);
        await announce();
    }

    // ------------------------------------------------------------------
    // Sync
    // ------------------------------------------------------------------
    let timer = null;
    let running = null;

    function scheduleSync(delay) {
        clearTimeout(timer);
        timer = setTimeout(() => { sync().catch(() => {}); }, delay);
    }

    function backoff(attempts) {
        const base = Math.min(MAX_BACKOFF_MS, 2000 * 2 ** Math.max(0, attempts - 1));
        return base * (0.5 + Math.random());
    }

    function wireEvent(e) {
        return {
            event_id: e.event_id, student_id: e.student_id, class_id: e.class_id,
            attendance_date: e.attendance_date, action: e.action, status: e.status,
            occurred_at: e.occurred_at, source: e.source, offline: e.offline, note: e.note,
        };
    }

    async function postBatch(batch, device) {
        const controller = new AbortController();
        const t = setTimeout(() => controller.abort(), REQUEST_TIMEOUT_MS);
        try {
            const response = await fetch(ENDPOINT, {
                method: 'POST',
                credentials: 'same-origin',
                headers: { 'Content-Type': 'application/json', 'Accept': 'application/json' },
                body: JSON.stringify({ device_id: device, events: batch.map(wireEvent) }),
                signal: controller.signal,
            });
            let body = null;
            try { body = await response.json(); } catch (_) { /* not JSON */ }
            return { status: response.status, body };
        } catch (err) {
            return { status: 0, error: err && err.name === 'AbortError' ? 'timeout' : 'network' };
        } finally {
            clearTimeout(t);
        }
    }

    async function retryLater(events, why) {
        const now = Date.now();
        for (const e of events) {
            e.attempts += 1;
            e.next_try_at = now + backoff(e.attempts);
            e.last_error = why;
            await putEvent(e);
        }
    }

    async function syncOnce(force) {
        if (!userId) return { sent: 0 };
        if (!navigator.onLine && !force) {
            state.lastError = 'offline';
            return { sent: 0 };
        }
        const now = Date.now();
        const due = (await allEvents())
            .filter(e => e.state === 'pending' && (force || (e.next_try_at || 0) <= now))
            .sort((a, b) => a.created_at - b.created_at);
        if (!due.length) return { sent: 0 };

        const device = await deviceId();
        const results = [];
        let sent = 0;
        for (let i = 0; i < due.length; i += BATCH) {
            const batch = due.slice(i, i + BATCH);
            const res = await postBatch(batch, device);
            if (res.status === 401) {
                // Signed out: keep everything; it goes once they sign in.
                state.authNeeded = true;
                state.lastError = 'signed-out';
                return { sent, results };
            }
            state.authNeeded = false;
            if (res.status === 200 && res.body && res.body.data) {
                const byId = new Map(res.body.data.results.map(r => [r.event_id, r]));
                for (const e of batch) {
                    const r = byId.get(e.event_id);
                    if (!r || r.status === 'RETRY') {
                        await retryLater([e], (r && r.reason) || 'no answer');
                        continue;
                    }
                    e.result = r;
                    e.synced_at = Date.now();
                    e.state = DONE.has(r.status) ? 'synced' : (ATTENTION.has(r.status) ? 'attention' : 'pending');
                    await putEvent(e);
                    results.push({ event: e, result: r });
                    sent += 1;
                }
                state.lastError = null;
                continue;
            }
            if (res.status === 0 || res.status === 429 || res.status >= 500) {
                state.lastError = res.status === 0 ? (res.error || 'network') : 'server';
                await retryLater(batch, state.lastError);
                return { sent, results };
            }
            // 400 / 403 / 422: the whole batch was refused. Keep it for the
            // teacher to see rather than retrying forever.
            const msg = (res.body && res.body.message) || `Not accepted (${res.status})`;
            for (const e of batch) {
                e.state = 'attention';
                e.result = { event_id: e.event_id, status: 'REJECTED', reason: msg };
                await putEvent(e);
                results.push({ event: e, result: e.result });
            }
        }
        return { sent, results };
    }

    async function prune() {
        const cutoff = Date.now() - KEEP_SYNCED_MS;
        for (const e of await allEvents()) {
            if (e.state === 'synced' && (e.synced_at || 0) < cutoff) await deleteEvent(e.event_id);
        }
    }

    /** Send what's waiting. force: ignore backoff (the Submit button). */
    async function sync(options = {}) {
        if (running) return running;
        running = (async () => {
            state.syncing = true;
            await announce();
            let outcome = { sent: 0, results: [] };
            try {
                outcome = await syncOnce(!!options.force);
                state.lastSyncAt = Date.now();
                if (outcome.results && outcome.results.length) {
                    emit('classup:attendance-results', outcome.results);
                }
                await prune();
            } finally {
                state.syncing = false;
                running = null;
                await announce();
                const st = await status();
                if (st.pending) {
                    const next = Math.min(...(await allEvents())
                        .filter(e => e.state === 'pending').map(e => e.next_try_at || 0));
                    scheduleSync(Math.max(1000, next - Date.now()));
                }
            }
            return outcome;
        })();
        return running;
    }

    // ------------------------------------------------------------------
    // Triggers
    // ------------------------------------------------------------------
    window.addEventListener('online', () => sync({ force: true }));
    window.addEventListener('offline', () => announce());
    document.addEventListener('visibilitychange', () => {
        if (document.visibilityState === 'visible') sync();
    });
    window.addEventListener('pageshow', () => sync());
    setInterval(() => { status().then(s => { if (s.pending) sync(); }).catch(() => {}); }, 30000);

    window.ClassUpAttendance = {
        record, list, sync, status, dismiss, deviceId,
        get persistent() { return persistent; },
        get userId() { return userId; },
    };

    // Waiting marks from an earlier visit: send them, and say so on pages
    // other than the register (the register shows its own status).
    openDb().then(async () => {
        await announce();
        const before = (await status()).pending;
        if (!before) return;
        const result = await sync();
        if (result && result.sent && !document.querySelector('[data-attendance-register]')
                && window.ClassUp && ClassUp.toast) {
            ClassUp.toast(`${result.sent} attendance ${result.sent === 1 ? 'mark' : 'marks'} synced.`, 'success');
        }
    });
})();
