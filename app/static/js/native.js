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

        /** Sign out: native ends the session on the server, wipes its
         *  tokens and the web view's cookies, and shows the login screen. */
        logout() {
            const N = plugin();
            if (!N) { window.location.href = '/logout'; return Promise.resolve(); }
            return N.logout();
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

    // Sign-out from the web view: this phone stops getting this person's
    // pushes before the session ends.
    document.addEventListener('click', (e) => {
        const link = e.target.closest && e.target.closest('a[href="/logout"], a[href^="/logout?"]');
        const token = localStorage.getItem(TOKEN_KEY);
        if (!link || !token || !pushPlugin()) return;
        localStorage.removeItem(TOKEN_KEY);
        fetch('/api/v1/push/app-token/remove', {
            method: 'POST', credentials: 'same-origin', keepalive: true,
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({ token }),
        }).catch(() => {});
    }, true);

    if (document.readyState === 'loading') {
        document.addEventListener('DOMContentLoaded', setUpPush);
    } else {
        setUpPush();
    }
})();
