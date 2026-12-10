/**
 * ClassUpApp — the page side of the Android/iOS app (docs/mobile-architecture-assessment.md §3.3).
 *
 * In a normal browser `window.Capacitor` is undefined, `ClassUpApp.available`
 * is false and every caller keeps today's browser behaviour.
 *
 * Inside the app, pages only *ask* the native layer for things; anything
 * that must be dependable (refreshing tokens, push taps, the back button)
 * lives in native code. Pages never see a refresh token: renewSession()
 * gets a one-time code from native and swaps it for an HttpOnly cookie.
 */
(function () {
    'use strict';

    function plugin() {
        const cap = window.Capacitor;
        if (!cap || typeof cap.isNativePlatform !== 'function' || !cap.isNativePlatform()) return null;
        return (cap.Plugins && cap.Plugins.ClassUpNative) || null;
    }

    let renewing = null;

    async function exchange(code) {
        const resp = await fetch('/api/v1/auth/app-session/exchange', {
            method: 'POST',
            credentials: 'same-origin',
            headers: { 'Content-Type': 'application/json', 'X-ClassUp-App': '1' },
            body: JSON.stringify({ code }),
        });
        if (resp.status !== 204) throw new Error('exchange failed: ' + resp.status);
    }

    window.ClassUpApp = {
        get available() { return !!plugin(); },

        /** Native refreshes (signed) and returns a one-time code; the page
         *  exchanges it for a fresh access cookie. Concurrent callers share
         *  one renewal so the native refresh token is rotated once. */
        renewSession() {
            const N = plugin();
            if (!N) return Promise.reject(new Error('not in the app'));
            if (!renewing) {
                renewing = (async () => {
                    const { code } = await N.renewSession();
                    await exchange(code);
                })().finally(() => { renewing = null; });
            }
            return renewing;
        },

        /** Sign out: native ends the session on the server and wipes its
         *  tokens and the web view's cookies; then the login page. */
        async logout() {
            const N = plugin();
            if (N) { try { await N.logout(); } catch (_) { /* local wipe done */ } }
            window.location.href = '/logout';
        },
    };

    // ------------------------------------------------------------------
    // Push notifications (Firebase). Only inside the app, only signed in.
    // ------------------------------------------------------------------
    const TOKEN_KEY = 'cu_push_token';

    function pushPlugin() {
        const cap = window.Capacitor;
        if (!cap || typeof cap.isNativePlatform !== 'function' || !cap.isNativePlatform()) return null;
        return (cap.Plugins && cap.Plugins.PushNotifications) || null;
    }

    function platform() {
        const p = window.Capacitor && window.Capacitor.getPlatform && window.Capacitor.getPlatform();
        return p === 'ios' ? 'IOS' : 'ANDROID';
    }

    function sameSitePath(url) {
        try {
            const u = new URL(url, window.location.origin);
            return u.origin === window.location.origin ? u.pathname + u.search + u.hash : null;
        } catch (_) { return null; }
    }

    async function setUpPush() {
        const P = pushPlugin();
        if (!P) return;
        const signedIn = !!document.querySelector('meta[name="cu-signed-in"]');

        // Tapping a notification opens its page (same site only).
        P.addListener('pushNotificationActionPerformed', (action) => {
            const data = (action && action.notification && action.notification.data) || {};
            const path = sameSitePath(data.url || '');
            if (path) window.location.href = path;
        });

        if (!signedIn) return;

        P.addListener('registration', async ({ value }) => {
            try {
                const resp = await fetch('/api/v1/push/app-token', {
                    method: 'POST',
                    credentials: 'same-origin',
                    headers: { 'Content-Type': 'application/json' },
                    body: JSON.stringify({ token: value, platform: platform() }),
                });
                if (resp.ok) localStorage.setItem(TOKEN_KEY, value);
            } catch (_) { /* tried again on the next page load */ }
        });
        P.addListener('registrationError', (err) => console.warn('Push registration failed', err));

        try {
            if (platform() === 'ANDROID' && P.createChannel) {
                await P.createChannel({
                    id: 'classup', name: 'School notifications',
                    description: 'Attendance, fees, reports, messages and events',
                    importance: 4, visibility: 1,
                });
            }
            let perm = await P.checkPermissions();
            if (perm.receive === 'prompt' || perm.receive === 'prompt-with-rationale') {
                perm = await P.requestPermissions();
            }
            if (perm.receive === 'granted') await P.register();
        } catch (err) {
            console.warn('Push set-up failed', err);
        }
    }

    // ------------------------------------------------------------------
    // Sign-in held by the app (ClassUpNative; iPhone today). The login
    // form posts through native, which keeps the refresh token in the
    // Keychain; the page only gets a one-time code for an access cookie.
    // Without the plugin, or with app sign-in off on the server, the form
    // works exactly as in a browser.
    // ------------------------------------------------------------------

    function safeNext(value) {
        const v = value || '';
        return v.startsWith('/') && !v.startsWith('//') && !v.startsWith('/\\') ? v : '/';
    }

    function showLoginMessage(form, text, kind) {
        let box = document.getElementById('cu-login-message');
        if (!box) {
            box = document.createElement('div');
            box.id = 'cu-login-message';
            box.setAttribute('role', 'alert');
            form.parentNode.insertBefore(box, form);
        }
        box.className = kind === 'info'
            ? 'mb-4 rounded-lg border border-amber-200 bg-amber-50 p-3 text-sm text-amber-900'
            : 'mb-6 p-4 bg-red-50 border border-red-200 rounded-lg text-red-700';
        box.textContent = text;
    }

    function showSchoolChooser(form, button, tenants) {
        const wrap = document.createElement('div');
        const label = document.createElement('label');
        label.htmlFor = 'cu-tenant';
        label.className = 'block text-sm font-medium text-navy-700 mb-1';
        label.textContent = 'School';
        const select = document.createElement('select');
        select.id = 'cu-tenant';
        select.className = 'cu-select';
        tenants.forEach((t) => {
            const o = document.createElement('option');
            o.value = t.slug;
            o.textContent = t.name;
            select.appendChild(o);
        });
        wrap.append(label, select);
        button.parentNode.insertBefore(wrap, button);
        showLoginMessage(form, 'This email is registered at ' + tenants.length
            + ' schools. Pick the school, then sign in again.', 'info');
        return select;
    }

    function showMfaStep(form, button) {
        ['email', 'password'].forEach((id) => {
            const el = form.querySelector('#' + id);
            if (el && el.parentElement) el.parentElement.hidden = true;
        });
        const remember = form.querySelector('#remember_me');
        const row = remember && remember.closest('.justify-between');
        if (row) row.hidden = true;
        const wrap = document.createElement('div');
        const label = document.createElement('label');
        label.htmlFor = 'cu-mfa-code';
        label.className = 'block text-sm font-medium text-navy-700 mb-1';
        label.textContent = 'Code from your authenticator app (or a backup code)';
        const input = document.createElement('input');
        input.id = 'cu-mfa-code';
        input.className = 'cu-input';
        input.required = true;
        input.autocomplete = 'one-time-code';
        input.inputMode = 'numeric';
        wrap.append(label, input);
        button.parentNode.insertBefore(wrap, button);
        showLoginMessage(form, 'Enter the 6-digit code from your authenticator app.', 'info');
        input.focus();
        return input;
    }

    function setUpAppLogin() {
        const N = plugin();
        const form = document.querySelector('form[action="/login"]');
        if (!N || !form) return;
        const nextInput = form.querySelector('input[name="next"]');
        const next = safeNext((nextInput && nextInput.value)
            || new URLSearchParams(window.location.search).get('next'));

        // Still signed in on this phone (the web view only lost its
        // cookie, e.g. after the app was closed): carry on, no password.
        N.status().then(({ signedIn }) => {
            if (!signedIn) return;
            form.classList.add('opacity-50', 'pointer-events-none');
            form.setAttribute('aria-busy', 'true');
            window.ClassUpApp.renewSession()
                .then(() => window.location.replace(next))
                .catch(() => {
                    form.classList.remove('opacity-50', 'pointer-events-none');
                    form.removeAttribute('aria-busy');
                });
        }).catch(() => {});

        const password = form.querySelector('#password');
        const button = form.querySelector('button[type="submit"]');
        if (!password || !button) return; // the web school chooser: unchanged

        let mfaToken = null;
        let mfaInput = null;
        let school = null;
        let busy = false;
        form.addEventListener('submit', async (e) => {
            e.preventDefault();
            if (busy) return;
            busy = true;
            button.disabled = true;
            try {
                const result = mfaToken
                    ? await N.loginMfa({ mfa_token: mfaToken, code: mfaInput.value.trim() })
                    : await N.login({
                        email: form.querySelector('#email').value.trim(),
                        password: password.value,
                        remember: !!(form.querySelector('#remember_me') || {}).checked,
                        tenant_slug: school ? school.value : '',
                    });
                if (result.status === 'ok') {
                    await exchange(result.code);
                    window.location.replace(next);
                    return;
                }
                if (result.status === 'choose_tenant' && !school) {
                    school = showSchoolChooser(form, button, result.tenants || []);
                } else if (result.status === 'mfa_required') {
                    mfaToken = result.mfa_token;
                    mfaInput = mfaInput || showMfaStep(form, button);
                }
            } catch (err) {
                if (err && err.code === 'UNAVAILABLE') {
                    form.submit(); // app sign-in is off on the server: the web way
                    return;
                }
                showLoginMessage(form, (err && err.message) || 'Sign-in failed. Please try again.');
            } finally {
                busy = false;
                button.disabled = false;
            }
        });
    }

    // Sign-out from the web view: this phone stops getting this person's
    // pushes, and in the app the native sign-in ends too, before the
    // server session ends.
    document.addEventListener('click', async (e) => {
        const link = e.target.closest && e.target.closest('a[href="/logout"], a[href^="/logout?"]');
        if (!link) return;
        const token = localStorage.getItem(TOKEN_KEY);
        const N = plugin();
        if (N) e.preventDefault();
        if (token && pushPlugin()) {
            localStorage.removeItem(TOKEN_KEY);
            const removal = fetch('/api/v1/push/app-token/remove', {
                method: 'POST', credentials: 'same-origin', keepalive: true,
                headers: { 'Content-Type': 'application/json' },
                body: JSON.stringify({ token }),
            }).catch(() => {});
            if (N) await removal;
        }
        if (!N) return;
        try { await N.logout(); } catch (_) { /* signed out locally anyway */ }
        window.location.replace(link.getAttribute('href'));
    }, true);

    // ---------- files (PDF / CSV) inside the app ----------
    //
    // The app's web view can't open a download as a page: iOS cancels the
    // load and the app shows its "Can't reach ClassUp" screen. So in the
    // app a tap on a file link fetches the file and hands it to the phone's
    // share sheet (Save to Files, WhatsApp, Mail, ...), the same rule as
    // PDF sharing everywhere else: the actual file, never a link.

    function inApp() {
        const cap = window.Capacitor;
        return !!(cap && typeof cap.isNativePlatform === 'function' && cap.isNativePlatform());
    }

    const FILE_PATH = /(\.(pdf|csv|xlsx)$)|(\/(pdf|csv|xlsx)$)|(\/export(\/|\.|$))/i;

    function fileLink(a) {
        if (!a || !a.getAttribute('href')) return null;
        let url;
        try { url = new URL(a.getAttribute('href'), window.location.href); } catch (_) { return null; }
        if (url.origin !== window.location.origin) return null;
        if (!a.hasAttribute('download') && !a.hasAttribute('data-pdf-download') && !FILE_PATH.test(url.pathname)) {
            return null;
        }
        if (a.dataset.pdfUrl) url = new URL(a.dataset.pdfUrl, window.location.href);
        return url;
    }

    function nameFrom(resp, url) {
        const cd = resp.headers.get('Content-Disposition') || '';
        const star = /filename\*=UTF-8''([^;]+)/i.exec(cd);
        const plain = /filename="?([^";]+)"?/i.exec(cd);
        let name = '';
        try { name = star ? decodeURIComponent(star[1].trim()) : (plain ? plain[1].trim() : ''); } catch (_) { /* ignore */ }
        if (!name) name = url.pathname.split('/').filter(Boolean).pop() || 'document';
        return name.replace(/[^A-Za-z0-9._-]+/g, '-') || 'document';
    }

    async function shareFile(file) {
        try {
            await navigator.share({ files: [file], title: file.name });
            return;
        } catch (err) {
            if (err && err.name === 'AbortError') return;
            if (!(err && err.name === 'NotAllowedError')) throw err;
        }
        // The fetch used up the tap; one more tap opens the share sheet.
        const ok = await ClassUp.confirm(file.name + ' is ready.', {
            title: 'Your file is ready', confirmText: 'Share or save', cancelText: 'Close',
        });
        if (ok) {
            try { await navigator.share({ files: [file], title: file.name }); }
            catch (err) { if (!(err && err.name === 'AbortError')) throw err; }
        }
    }

    async function openFileInApp(url, link) {
        if (link.dataset.appBusy === '1') return;
        link.dataset.appBusy = '1';
        link.setAttribute('aria-busy', 'true');
        try {
            if (url.pathname.match(/pdf/i) && !url.searchParams.has('intent')) url.searchParams.set('intent', 'download');
            const resp = await fetch(url.pathname + url.search, { credentials: 'same-origin' });
            const type = (resp.headers.get('Content-Type') || '').split(';')[0].trim().toLowerCase();
            if (!resp.ok || type === 'text/html') {
                // Not a file after all (signed out, not allowed, an error page): show it.
                window.location.href = resp.redirected ? resp.url : url.href;
                return;
            }
            const blob = await resp.blob();
            const file = new File([blob], nameFrom(resp, url), { type: type || blob.type });
            if (!(navigator.canShare && navigator.canShare({ files: [file] }))) {
                ClassUp.toast("This phone can't save files from the app yet. Open ClassUp in Safari to download it.", 'warning');
                return;
            }
            await shareFile(file);
        } catch (_) {
            ClassUp.toast("We couldn't get the file. Please try again.", 'error');
        } finally {
            delete link.dataset.appBusy;
            link.removeAttribute('aria-busy');
        }
    }

    function setUpFiles() {
        if (!inApp()) return;
        // Capture phase: runs before share.js's download handler and the
        // page loader, which would otherwise navigate to the file.
        document.addEventListener('click', (e) => {
            if (e.defaultPrevented || e.button > 0 || e.metaKey || e.ctrlKey || e.shiftKey || e.altKey) return;
            const a = e.target.closest && e.target.closest('a[href]');
            const url = fileLink(a);
            if (!url) return;
            e.preventDefault();
            e.stopImmediatePropagation();
            openFileInApp(url, a);
        }, true);
    }

    window.ClassUpApp.isFileLink = (a) => !!fileLink(a);

    function setUp() {
        setUpAppLogin();
        setUpPush();
        setUpFiles();
    }

    if (document.readyState === 'loading') {
        document.addEventListener('DOMContentLoaded', setUp);
    } else {
        setUp();
    }
})();
