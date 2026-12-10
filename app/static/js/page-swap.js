/* ClassUp page swap: parent screens feel like an app.
 *
 * On the parent screens listed in PATHS, a tap on a link to another of
 * those screens does not reload the whole page. The page is fetched (it
 * starts when the finger lands, before the tap completes), and only the
 * <main> content is replaced: the header, sidebar and tab bar stay on
 * screen, CSS and shared scripts are not loaded again, and there is no
 * white flash. Back / forward work the same way (history.pushState).
 *
 * Anything unexpected falls back to a normal page load: a redirect to a
 * page not in PATHS (e.g. the login page), an error status, a different
 * user / school / language (body[data-cu-swap]), different page <head>
 * extras, a network error.
 *
 * Page scripts: inline scripts in the new content (and in base.html's
 * {% block scripts %}) are run again; each runs inside a block so its
 * top-level const / let / class don't clash with the previous visit.
 * Listeners a page adds to document / window, and intervals it starts,
 * are recorded while its scripts run (CUSwap.begin()/end() around them
 * on a full load) and removed when the page is swapped out, so nothing
 * piles up. DOMContentLoaded / load listeners added by a swapped page run
 * right after its scripts.
 *
 * Switches: off server-side with UI_PAGE_SWAP_ENABLED=false; only loaded
 * for parents; localStorage 'cu.noSwap' = '1' turns it off on a device.
 */
(function () {
    'use strict';
    if (window.CUSwap) return;

    const PATHS = [
        /^\/dashboard$/,
        /^\/messages$/,
        /^\/reports$/,
        /^\/billing\/statement$/,
        /^\/attendance\/my-child$/,
        /^\/attendance\/student\/[0-9a-f-]+$/i,
        /^\/school-calendar$/,
        /^\/timetable$/,
        /^\/notifications$/,
        /^\/events$/,
    ];
    const PREFETCH_TTL_MS = 10000;   // a page fetched on touch is used if tapped within this
    const BACK_TTL_MS = 60000;       // back / forward show the copy from this long ago at once
    const HOVER_DELAY_MS = 80;

    const NONCE = (document.currentScript && document.currentScript.nonce) || '';
    const SCRIPT_TYPES = ['', 'text/javascript', 'application/javascript', 'module'];

    let enabled = false;
    let scope = null;          // list collecting what the running page scripts add
    let pageTracked = [];      // what the current page added (removed on swap-out)
    let swapReady = null;      // during a swap: DOMContentLoaded / load callbacks to run
    let navToken = 0;
    let serverBodyClass = '';
    let headSig = '';
    let current = '';          // pathname + search of the page on screen
    const prefetched = new Map();
    const backCache = new Map();
    const ranExternal = new Set();

    /* ---------------------------------------------------------------
     * Recording what page scripts add to document / window
     * ------------------------------------------------------------- */
    const ET = EventTarget.prototype;
    const nativeAdd = ET.addEventListener;
    const nativeRemove = ET.removeEventListener;
    const nativeSetInterval = window.setInterval;
    const nativeClearInterval = window.clearInterval;

    function callListener(listener, ctx, ev) {
        if (typeof listener === 'function') return listener.call(ctx, ev);
        if (listener && typeof listener.handleEvent === 'function') return listener.handleEvent(ev);
    }

    function inScope(bucket, fn) {
        const prev = scope;
        scope = bucket;
        try { return fn(); } finally { scope = prev; }
    }

    ET.addEventListener = function (type, listener, options) {
        if (scope && listener && (this === document || this === window)) {
            const startup = type === 'DOMContentLoaded' || (type === 'load' && this === window);
            if (startup && swapReady) {
                // The document is long loaded: run it after the page's scripts.
                swapReady.push(listener);
                return;
            }
            let fn = listener;
            if (startup) {
                // Full load: what it adds later still belongs to the page.
                const bucket = scope;
                fn = function (ev) { return inScope(bucket, () => callListener(listener, this, ev)); };
            }
            scope.push({ target: this, type, fn, options });
            return nativeAdd.call(this, type, fn, options);
        }
        return nativeAdd.call(this, type, listener, options);
    };

    window.setInterval = function () {
        const id = nativeSetInterval.apply(window, arguments);
        if (scope) scope.push({ interval: id });
        return id;
    };

    function teardown() {
        for (const t of pageTracked) {
            try {
                if (t.interval != null) nativeClearInterval.call(window, t.interval);
                else nativeRemove.call(t.target, t.type, t.fn, t.options);
            } catch (e) { /* already gone */ }
        }
        pageTracked = [];
    }

    /* ---------------------------------------------------------------
     * Helpers
     * ------------------------------------------------------------- */
    function swappable(url) {
        return url.origin === location.origin && PATHS.some((re) => re.test(url.pathname));
    }

    function hard(href, replace) {
        if (replace) location.replace(href);
        else location.assign(href);
    }

    function between(parent, name) {
        // The nodes between <!--name--> and <!--/name--> (direct children).
        const out = [];
        let on = false;
        for (const n of Array.from(parent.childNodes)) {
            if (n.nodeType === Node.COMMENT_NODE) {
                const d = n.data.trim();
                if (d === name) { on = true; continue; }
                if (d === '/' + name) return { nodes: out, end: n };
            }
            if (on) out.push(n);
        }
        return { nodes: out, end: null };
    }

    function signature(doc) {
        return between(doc.head, 'cu:head').nodes
            .filter((n) => n.nodeType === Node.ELEMENT_NODE)
            .map((n) => {
                const c = n.cloneNode(true);
                c.removeAttribute('nonce');
                c.querySelectorAll('[nonce]').forEach((x) => x.removeAttribute('nonce'));
                return c.outerHTML;
            })
            .join('');
    }

    function syncNav(doc) {
        // Active tab / link state comes from the server render of the new
        // page; copy it onto the nav that stays on screen.
        for (const sel of ['.cu-tabbar', '#cu-sidebar', 'body > header', '#mobile-menu']) {
            const mine = document.querySelector(sel);
            const theirs = doc.querySelector(sel);
            if (!mine || !theirs) continue;
            const a = mine.querySelectorAll('a[href]');
            const b = theirs.querySelectorAll('a[href]');
            if (a.length !== b.length) continue;
            for (let i = 0; i < a.length; i++) {
                if (a[i].getAttribute('href') !== b[i].getAttribute('href')) continue;
                a[i].className = b[i].className;
                const cur = b[i].getAttribute('aria-current');
                if (cur) a[i].setAttribute('aria-current', cur);
                else a[i].removeAttribute('aria-current');
            }
        }
    }

    function swapBodyClass(next) {
        const cl = document.body.classList;
        serverBodyClass.split(/\s+/).filter(Boolean).forEach((c) => cl.remove(c));
        next.split(/\s+/).filter(Boolean).forEach((c) => cl.add(c));
        serverBodyClass = next;
    }

    function clearPressed() {
        document.querySelectorAll('.cu-link-pressed').forEach((el) => el.classList.remove('cu-link-pressed'));
    }

    function loader(on, link) {
        const L = window.ClassUpLoader;
        if (!L) return;
        if (on) L.start(link); else L.hide();
    }

    function fetchPage(href, speculative) {
        const headers = { 'X-ClassUp-Swap': '1' };
        // Purpose: prefetch tells the server this isn't a visit yet (it
        // declines side-effecting pages instead of running them).
        if (speculative) headers.Purpose = 'prefetch';
        return fetch(href, { credentials: 'same-origin', headers, redirect: 'follow' })
            .then(async (r) => {
                const isHtml = (r.headers.get('content-type') || '').includes('text/html');
                return { ok: r.ok, url: r.url || href, html: isHtml, text: r.ok && isHtml ? await r.text() : '' };
            });
    }

    function prefetch(href) {
        const hit = prefetched.get(href);
        if (hit && Date.now() - hit.t < PREFETCH_TTL_MS) return;
        const p = fetchPage(href, true);
        p.catch(() => prefetched.delete(href));
        prefetched.set(href, { t: Date.now(), p });
        if (prefetched.size > 8) prefetched.delete(prefetched.keys().next().value);
    }

    async function load(href) {
        const hit = prefetched.get(href);
        prefetched.delete(href);
        if (hit && Date.now() - hit.t < PREFETCH_TTL_MS) {
            try {
                const r = await hit.p;
                if (r.ok) return r;
            } catch (e) { /* fetch again below */ }
        }
        return fetchPage(href, false);
    }

    /* ---------------------------------------------------------------
     * Running the new page's scripts
     * ------------------------------------------------------------- */
    async function runScripts(list) {
        const bucket = [];
        const ready = [];
        pageTracked = bucket;
        for (const old of list) {
            const type = (old.getAttribute('type') || '').trim().toLowerCase();
            if (!SCRIPT_TYPES.includes(type)) continue;       // JSON data blocks stay as they are
            if (!old.isConnected) continue;
            const s = document.createElement('script');
            for (const a of Array.from(old.attributes)) {
                if (a.name !== 'nonce') s.setAttribute(a.name, a.value);
            }
            if (NONCE) s.nonce = NONCE;
            if (old.src) {
                const src = new URL(old.src, location.href);
                // Libraries from other hosts (Chart.js) load once; our own
                // files are wrapped in functions and safe to run again.
                if (src.origin !== location.origin && ranExternal.has(src.href)) { old.remove(); continue; }
                ranExternal.add(src.href);
                s.async = false;
                await new Promise((resolve) => {
                    s.onload = s.onerror = resolve;
                    swapReady = ready;
                    inScope(bucket, () => old.replaceWith(s));
                    swapReady = null;
                });
            } else {
                // A block keeps top-level const / let / class to this run.
                s.textContent = type === 'module' ? old.textContent : '{\n' + old.textContent + '\n}';
                swapReady = ready;
                inScope(bucket, () => old.replaceWith(s));   // inline scripts run on insertion
                swapReady = null;
            }
        }
        inScope(bucket, () => {
            for (const fn of ready) {
                try { callListener(fn, document, new Event('DOMContentLoaded')); }
                catch (e) { setTimeout(() => { throw e; }); }
            }
        });
    }

    /* ---------------------------------------------------------------
     * The swap
     * ------------------------------------------------------------- */
    async function go(url, opts) {
        const push = opts.push;
        const token = ++navToken;
        let r = opts.cached || null;
        try {
            if (!r) r = await load(url.href);
        } catch (e) {
            if (token === navToken) hard(url.href, !push);
            return;
        }
        if (token !== navToken) return;                    // a newer tap won
        const finalUrl = new URL(r.url, location.href);
        if (!r.ok || !r.html || !swappable(finalUrl)) { hard(finalUrl.href, !push); return; }

        let doc;
        try { doc = new DOMParser().parseFromString(r.text, 'text/html'); } catch (e) { doc = null; }
        const newMain = doc && doc.querySelector('.cu-shell > main');
        const oldMain = document.querySelector('.cu-shell > main');
        if (!newMain || !oldMain ||
            doc.body.getAttribute('data-cu-swap') !== document.body.getAttribute('data-cu-swap') ||
            signature(doc) !== headSig) {
            hard(finalUrl.href, !push);
            return;
        }

        if (push) {
            history.replaceState(Object.assign({}, history.state, { cuSwap: 1, y: window.scrollY }), '');
            history.pushState({ cuSwap: 1, y: 0 }, '', finalUrl.href);
        } else if (finalUrl.href !== location.href) {
            history.replaceState(Object.assign({}, history.state, { cuSwap: 1 }), '', finalUrl.href);
        }
        current = finalUrl.pathname + finalUrl.search;
        backCache.set(finalUrl.href, { ok: true, html: true, url: finalUrl.href, text: r.text, t: Date.now() });
        if (backCache.size > 12) backCache.delete(backCache.keys().next().value);

        teardown();
        if (typeof window.closeMobileMenu === 'function') {
            try { window.closeMobileMenu(); } catch (e) { /* not open */ }
        }
        document.title = doc.title;
        swapBodyClass(doc.body.getAttribute('class') || '');
        syncNav(doc);

        const main = document.importNode(newMain, true);
        main.setAttribute('tabindex', '-1');
        main.classList.add('outline-none');
        oldMain.replaceWith(main);
        window.scrollTo(0, opts.y || 0);

        // base.html {% block scripts %}: replace the old page's with the new.
        const mineTail = between(document.body, 'cu:scripts');
        const theirTail = between(doc.body, 'cu:scripts');
        mineTail.nodes.forEach((n) => n.remove());
        const tail = theirTail.nodes.map((n) => document.importNode(n, true));
        if (mineTail.end) tail.forEach((n) => mineTail.end.before(n));

        const scripts = Array.from(main.querySelectorAll('script'));
        tail.forEach((n) => {
            if (n.nodeType !== Node.ELEMENT_NODE) return;
            if (n.tagName === 'SCRIPT') scripts.push(n);
            else scripts.push(...n.querySelectorAll('script'));
        });

        clearPressed();
        loader(false);
        try { main.focus({ preventScroll: true }); } catch (e) { /* old browsers */ }
        await runScripts(scripts);
        document.dispatchEvent(new CustomEvent('classup:swapped', { detail: { url: finalUrl.href } }));
    }

    /* ---------------------------------------------------------------
     * Wiring (only once begin() found a swappable parent page)
     * ------------------------------------------------------------- */
    function linkFor(ev) {
        const t = ev.target;
        const a = t && t.closest ? t.closest('a[href]') : null;
        if (!a) return null;
        if (a.target && a.target !== '_self') return null;
        if (a.hasAttribute('download') || a.hasAttribute('data-no-swap') ||
            a.hasAttribute('data-onclick') || a.hasAttribute('data-pdf-download')) return null;
        let url;
        try { url = new URL(a.getAttribute('href'), location.href); } catch (e) { return null; }
        if (!swappable(url)) return null;
        // An in-page anchor is not a new page.
        if (url.hash && url.pathname + url.search === current) return null;
        return { a, url };
    }

    function wire() {
        if ('scrollRestoration' in history) history.scrollRestoration = 'manual';
        history.replaceState(Object.assign({}, history.state, { cuSwap: 1, y: window.scrollY }), '');

        document.addEventListener('click', (ev) => {
            if (ev.defaultPrevented || ev.button !== 0 ||
                ev.metaKey || ev.ctrlKey || ev.shiftKey || ev.altKey) return;
            const hit = linkFor(ev);
            if (!hit) return;
            ev.preventDefault();
            loader(true, hit.a);
            go(hit.url, { push: true }).catch(() => hard(hit.url.href));
        });

        // Start fetching when the finger lands (~100-150 ms before the tap
        // completes) and show the pressed state at once.
        document.addEventListener('pointerdown', (ev) => {
            if (ev.button !== 0) return;
            const hit = linkFor(ev);
            if (!hit) return;
            hit.a.classList.add('cu-link-pressed');
            prefetch(hit.url.href);
        }, { passive: true, capture: true });
        document.addEventListener('pointercancel', clearPressed, { passive: true, capture: true });

        let hoverTimer = null;
        document.addEventListener('mouseover', (ev) => {
            const hit = linkFor(ev);
            if (!hit) return;
            clearTimeout(hoverTimer);
            hoverTimer = setTimeout(() => prefetch(hit.url.href), HOVER_DELAY_MS);
        }, { passive: true });
        document.addEventListener('mouseout', () => clearTimeout(hoverTimer), { passive: true });

        window.addEventListener('popstate', (ev) => {
            const url = new URL(location.href);
            if (url.pathname + url.search === current) return;   // hash only
            if (!swappable(url)) { location.reload(); return; }
            const c = backCache.get(url.href);
            const cached = c && Date.now() - c.t < BACK_TTL_MS ? c : null;
            go(url, { push: false, y: (ev.state && ev.state.y) || 0, cached })
                .catch(() => location.reload());
        });

        // A page restored from the back/forward cache: forget prefetches.
        window.addEventListener('pageshow', (ev) => { if (ev.persisted) prefetched.clear(); });
    }

    let begun = false;
    window.CUSwap = {
        /* Called by base.html right before the page's own scripts run. */
        begin() {
            if (!begun) {
                begun = true;
                let off = false;
                try { off = localStorage.getItem('cu.noSwap') === '1'; } catch (e) { /* private mode */ }
                enabled = !off && !!document.body && document.body.hasAttribute('data-cu-swap') &&
                    'fetch' in window && 'DOMParser' in window && !!history.pushState &&
                    swappable(new URL(location.href));
                if (!enabled) return;
                serverBodyClass = document.body.getAttribute('class') || '';
                headSig = signature(document);
                current = location.pathname + location.search;
                Array.from(document.scripts).forEach((s) => { if (s.src) ranExternal.add(new URL(s.src, location.href).href); });
                wire();
            }
            if (enabled) scope = pageTracked;
        },
        /* Called right after them. */
        end() { scope = null; },
        get enabled() { return enabled; },
        /* Listeners / intervals the page on screen added (diagnostics). */
        get tracked() { return pageTracked.length; },
    };
})();
