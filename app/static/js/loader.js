/*
 * Navigation feel — progress bar, pressed links, speculation rules,
 * standalone refresh button.
 *
 * Navigation stays a normal full page load (no SPA / content swap).
 * This file only adds feedback around it:
 *
 *  - Pressed state: the tapped link gets .cu-link-pressed at once, so
 *    the tap is acknowledged before the server answers.
 *  - Progress bar: #page-loader (components/_page_loader.html) shows a
 *    thin top bar after SHOW_DELAY_MS, so fast navigations never flash.
 *    The next document starts without it; we only hide it again when
 *    this page comes back from bfcache (pageshow) or a safety timeout
 *    passes (a navigation that turned into a download never unloads).
 *  - Skipped: modified clicks, non-left buttons, target != _self,
 *    [download], [data-no-loader], role=button, href="#..." and other
 *    same-page anchors, javascript:/mailto:/tel:, cross-origin, links a
 *    script already handled (defaultPrevented), and PDF/CSV/export
 *    routes (they download, the page never unloads).
 *  - Speculation rules: copies the inert JSON from
 *    components/_speculation_rules.html into a real
 *    <script type="speculationrules"> when supported and Data Saver is
 *    off. Prefetch only; never prerender.
 */
(function () {
    'use strict';

    const SHOW_DELAY_MS = 120;
    // A navigation that becomes a download (Content-Disposition) never
    // unloads this page, so nothing else would clear the bar.
    const SAFETY_HIDE_MS = 20000;
    const DOWNLOAD_RE = /(\/pdf(\/|$)|\.pdf$|\/export(\/|$)|\.csv$)/i;

    const bar = document.getElementById('page-loader');

    let pendingShow = null;
    let safetyHide = null;
    let pressed = null;

    function show() {
        pendingShow = null;
        if (!bar) return;
        bar.classList.add('visible');
        bar.setAttribute('aria-hidden', 'false');
    }

    function hide() {
        if (pendingShow) { clearTimeout(pendingShow); pendingShow = null; }
        if (safetyHide) { clearTimeout(safetyHide); safetyHide = null; }
        if (bar) {
            bar.classList.remove('visible');
            bar.setAttribute('aria-hidden', 'true');
        }
        if (pressed) { pressed.classList.remove('cu-link-pressed'); pressed = null; }
    }

    function start(link) {
        if (link) {
            if (pressed && pressed !== link) pressed.classList.remove('cu-link-pressed');
            pressed = link;
            link.classList.add('cu-link-pressed');
        }
        if (!pendingShow && !(bar && bar.classList.contains('visible'))) {
            pendingShow = setTimeout(show, SHOW_DELAY_MS);
        }
        if (safetyHide) clearTimeout(safetyHide);
        safetyHide = setTimeout(hide, SAFETY_HIDE_MS);
    }

    function shouldSkipLink(link, ev) {
        if (ev.defaultPrevented) return true;   // a script handled it
        if (ev.metaKey || ev.ctrlKey || ev.shiftKey || ev.altKey) return true;
        if (ev.button !== 0) return true;
        if (link.target && link.target !== '_self') return true;
        if (link.hasAttribute('download')) return true;
        if (link.hasAttribute('data-no-loader')) return true;
        if (link.getAttribute('role') === 'button') return true;

        const href = (link.getAttribute('href') || '').trim();
        if (!href || href.startsWith('#')) return true;
        if (/^(javascript|mailto|tel|sms):/i.test(href)) return true;

        let url;
        try {
            url = new URL(href, window.location.href);
        } catch (e) {
            return true;
        }
        if (url.origin !== window.location.origin) return true;
        // Same document, different (or same) hash: no navigation.
        if (url.hash && url.pathname === window.location.pathname &&
            url.search === window.location.search) return true;
        if (DOWNLOAD_RE.test(url.pathname)) return true;
        return false;
    }

    document.addEventListener('click', (ev) => {
        const link = ev.target instanceof Element ? ev.target.closest('a[href]') : null;
        if (!link || shouldSkipLink(link, ev)) return;
        start(link);
    });

    document.addEventListener('submit', (ev) => {
        const form = ev.target;
        if (!(form instanceof HTMLFormElement)) return;
        if (ev.defaultPrevented) return;        // fetch-driven form
        if (form.hasAttribute('data-no-loader')) return;
        const submitter = ev.submitter;
        const method = ((submitter && submitter.getAttribute('formmethod')) ||
                        form.getAttribute('method') || '').toLowerCase();
        if (method === 'dialog') return;        // closes a <dialog>, no navigation
        const target = (submitter && submitter.getAttribute('formtarget')) || form.target;
        if (target && target !== '_self') return;
        const action = (submitter && submitter.getAttribute('formaction')) ||
                       form.getAttribute('action') || '';
        try {
            if (DOWNLOAD_RE.test(new URL(action, window.location.href).pathname)) return;
        } catch (e) { /* fall through */ }
        start(null);
    });

    // bfcache restore (back/forward) brings this page back exactly as it
    // was left — bar visible, link pressed. Reset both.
    window.addEventListener('pageshow', hide);
    window.addEventListener('DOMContentLoaded', hide);

    // For page-swap.js, which replaces only the content on parent screens.
    window.ClassUpLoader = { start, hide };

    // ---- Standalone (installed app) refresh button --------------------
    document.addEventListener('click', (ev) => {
        const btn = ev.target instanceof Element ? ev.target.closest('[data-cu-refresh]') : null;
        if (!btn) return;
        ev.preventDefault();
        start(null);
        window.location.reload();
    });

    // ---- Speculation rules (prefetch only) ----------------------------
    function installSpeculationRules() {
        const source = document.getElementById('cu-speculation-rules');
        if (!source) return;                    // flag off, or signed out
        if (!(window.HTMLScriptElement && HTMLScriptElement.supports &&
              HTMLScriptElement.supports('speculationrules'))) return;
        const conn = navigator.connection;
        if (conn && conn.saveData === true) return;
        let rules;
        try {
            rules = JSON.parse(source.textContent);
        } catch (e) {
            return;
        }
        if (rules.prerender) delete rules.prerender;  // never prerender
        const script = document.createElement('script');
        script.type = 'speculationrules';
        // The CSP only runs inline scripts that carry the page's nonce.
        const nonced = document.querySelector('script[nonce]');
        if (nonced && nonced.nonce) script.nonce = nonced.nonce;
        script.textContent = JSON.stringify(rules);
        document.head.appendChild(script);
    }
    installSpeculationRules();
})();
