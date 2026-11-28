/**
 * Notifications inbox (P-COMM-01).
 *
 * - Badge: GET /api/v1/notifications/unread-count on page load and every
 *   time the tab becomes visible again. No WebSocket dependency.
 * - Sheet (#notifications-sheet, opened by ClassUp.openNotificationsSheet):
 *   rows grouped Today / This week / Earlier, child filter chips (when a
 *   parent has more than one child), "Mark all read" for the active filter.
 * - Rows with a target link to /notifications/{id}/open — the server marks
 *   the row read and redirects to a path it computes itself. Rows without
 *   a target are buttons that mark the row read in place.
 *
 * Every class name below appears in full (the Tailwind build scans this file).
 */
(function () {
    'use strict';

    const API = '/api/v1/notifications';
    const PAGE_SIZE = 30;

    const state = {
        filter: '',          // '' = all, 'school', or a child id
        counts: null,        // last unread-count payload
        children: [],
        loading: false,
    };

    // ------------------------------------------------------------------
    // Category icons (Heroicons outline paths) + tile colours
    // ------------------------------------------------------------------
    const ICONS = {
        attendance: 'M9 12h3.75M9 15h3.75M9 18h3.75m3 .75H18a2.25 2.25 0 002.25-2.25V6.108c0-1.135-.845-2.098-1.976-2.192a48.424 48.424 0 00-1.123-.08m-5.801 0c-.065.21-.1.433-.1.664 0 .414.336.75.75.75h4.5a.75.75 0 00.75-.75 2.25 2.25 0 00-.1-.664m-5.8 0A2.251 2.251 0 0113.5 2.25H15c1.012 0 1.867.668 2.15 1.586m-5.8 0c-.376.023-.75.05-1.124.08C9.095 4.01 8.25 4.973 8.25 6.108V8.25m0 0H4.875c-.621 0-1.125.504-1.125 1.125v11.25c0 .621.504 1.125 1.125 1.125h9.75c.621 0 1.125-.504 1.125-1.125V9.375c0-.621-.504-1.125-1.125-1.125H8.25zM6.75 12h.008v.008H6.75V12zm0 3h.008v.008H6.75V15zm0 3h.008v.008H6.75V18z',
        report: 'M19.5 14.25v-2.625a3.375 3.375 0 00-3.375-3.375h-1.5A1.125 1.125 0 0113.5 7.125v-1.5a3.375 3.375 0 00-3.375-3.375H8.25m0 12.75h7.5m-7.5 3H12M10.5 2.25H5.625c-.621 0-1.125.504-1.125 1.125v17.25c0 .621.504 1.125 1.125 1.125h12.75c.621 0 1.125-.504 1.125-1.125V11.25a9 9 0 00-9-9z',
        fees: 'M2.25 18.75a60.07 60.07 0 0115.797 2.101c.727.198 1.453-.342 1.453-1.096V18.75M3.75 4.5v.75A.75.75 0 013 6h-.75m0 0v-.375c0-.621.504-1.125 1.125-1.125H20.25M2.25 6v9m18-10.5v.75c0 .414.336.75.75.75h.75m-1.5-1.5h.375c.621 0 1.125.504 1.125 1.125v9.75c0 .621-.504 1.125-1.125 1.125h-.375m1.5-1.5H21a.75.75 0 00-.75.75v.75m0 0H3.75m0 0h-.375a1.125 1.125 0 01-1.125-1.125V15m1.5 1.5v-.75A.75.75 0 003 15h-.75M15 10.5a3 3 0 11-6 0 3 3 0 016 0zm3 0h.008v.008H18V10.5zm-12 0h.008v.008H6V10.5z',
        event: 'M6.75 3v2.25M17.25 3v2.25M3 18.75V7.5a2.25 2.25 0 012.25-2.25h13.5A2.25 2.25 0 0121 7.5v11.25m-18 0A2.25 2.25 0 005.25 21h13.5A2.25 2.25 0 0021 18.75m-18 0v-7.5A2.25 2.25 0 015.25 9h13.5A2.25 2.25 0 0121 11.25v7.5',
        message: 'M8.625 12a.375.375 0 11-.75 0 .375.375 0 01.75 0zm0 0H8.25m4.125 0a.375.375 0 11-.75 0 .375.375 0 01.75 0zm0 0H12m4.125 0a.375.375 0 11-.75 0 .375.375 0 01.75 0zm0 0h-.375M21 12c0 4.556-4.03 8.25-9 8.25a9.764 9.764 0 01-2.555-.337A5.972 5.972 0 015.41 20.97a5.969 5.969 0 01-.474-.065 4.48 4.48 0 00.978-2.025c.09-.457-.133-.901-.467-1.226C3.93 16.178 3 14.189 3 12c0-4.556 4.03-8.25 9-8.25s9 3.694 9 8.25z',
        announcement: 'M10.34 15.84c-.688-.06-1.386-.09-2.09-.09H7.5a4.5 4.5 0 110-9h.75c.704 0 1.402-.03 2.09-.09m0 9.18c.253.962.584 1.892.985 2.783.247.55.06 1.21-.463 1.511l-.657.38c-.551.318-1.26.117-1.527-.461a20.845 20.845 0 01-1.44-4.282m3.102.069a18.03 18.03 0 01-.59-4.59c0-1.586.205-3.124.59-4.59m0 9.18a23.848 23.848 0 018.835 2.535M10.34 6.66a23.847 23.847 0 008.835-2.535m0 0A23.74 23.74 0 0018.795 3m.38 1.125a23.91 23.91 0 011.014 5.395m-1.014 8.855c-.118.38-.245.754-.38 1.125m.38-1.125a23.91 23.91 0 001.014-5.395m0-3.46c.495.413.811 1.035.811 1.73 0 .695-.316 1.317-.811 1.73m0-3.46a24.347 24.347 0 010 3.46',
        photo: 'M2.25 15.75l5.159-5.159a2.25 2.25 0 013.182 0l5.159 5.159m-1.5-1.5l1.409-1.409a2.25 2.25 0 013.182 0l2.909 2.909m-18 3.75h16.5a1.5 1.5 0 001.5-1.5V6a1.5 1.5 0 00-1.5-1.5H3.75A1.5 1.5 0 002.25 6v12a1.5 1.5 0 001.5 1.5zm10.5-11.25h.008v.008h-.008V8.25zm.375 0a.375.375 0 11-.75 0 .375.375 0 01.75 0z',
        document: 'M18.375 12.739l-7.693 7.693a4.5 4.5 0 01-6.364-6.364l10.94-10.94A3 3 0 1119.5 7.372L8.552 18.32m.009-.01l-.01.01m5.699-9.941l-7.81 7.81a1.5 1.5 0 002.112 2.13',
        other: 'M14.857 17.082a23.848 23.848 0 005.454-1.31A8.967 8.967 0 0118 9.75v-.7V9A6 6 0 006 9v.75a8.967 8.967 0 01-2.312 6.022c1.733.64 3.56 1.085 5.455 1.31m5.714 0a24.255 24.255 0 01-5.714 0m5.714 0a3 3 0 11-5.714 0',
    };
    const TILES = {
        attendance: 'bg-emerald-50 text-emerald-700',
        report: 'bg-sky-50 text-sky-700',
        fees: 'bg-gold-50 text-gold-700',
        event: 'bg-violet-50 text-violet-700',
        message: 'bg-navy-50 text-navy-700',
        announcement: 'bg-rose-50 text-rose-700',
        photo: 'bg-navy-50 text-navy-600',
        document: 'bg-navy-50 text-navy-600',
        other: 'bg-navy-50 text-navy-600',
    };
    const LABELS = {
        attendance: 'Attendance', report: 'Report', fees: 'Fees', event: 'Event',
        message: 'Message', announcement: 'Announcement', photo: 'Photos',
        document: 'Document', other: 'Notification',
    };

    const $ = (id) => document.getElementById(id);

    function el(tag, className, text) {
        const node = document.createElement(tag);
        if (className) node.className = className;
        if (text !== undefined && text !== null) node.textContent = text;
        return node;
    }

    function icon(category) {
        const ns = 'http://www.w3.org/2000/svg';
        const svg = document.createElementNS(ns, 'svg');
        svg.setAttribute('class', 'w-5 h-5');
        svg.setAttribute('fill', 'none');
        svg.setAttribute('stroke', 'currentColor');
        svg.setAttribute('stroke-width', '1.6');
        svg.setAttribute('viewBox', '0 0 24 24');
        svg.setAttribute('aria-hidden', 'true');
        const path = document.createElementNS(ns, 'path');
        path.setAttribute('stroke-linecap', 'round');
        path.setAttribute('stroke-linejoin', 'round');
        path.setAttribute('d', ICONS[category] || ICONS.other);
        svg.appendChild(path);
        return svg;
    }

    async function getJSON(url, options) {
        // Plain fetch: a background badge refresh must never toast.
        const resp = await fetch(url, Object.assign({
            credentials: 'same-origin',
            headers: { 'Accept': 'application/json', 'Content-Type': 'application/json' },
        }, options || {}));
        if (!resp.ok) {
            const err = new Error('HTTP ' + resp.status);
            err.status = resp.status;
            throw err;
        }
        return resp.json();
    }

    // ------------------------------------------------------------------
    // Time helpers (device-local)
    // ------------------------------------------------------------------
    function startOfDay(d) { const x = new Date(d); x.setHours(0, 0, 0, 0); return x; }

    function groupOf(date, now) {
        const today = startOfDay(now);
        if (date >= today) return 'Today';
        const weekAgo = new Date(today); weekAgo.setDate(weekAgo.getDate() - 6);
        if (date >= weekAgo) return 'This week';
        return 'Earlier';
    }

    function relTime(date, now) {
        const secs = Math.max(0, Math.round((now - date) / 1000));
        if (secs < 60) return 'now';
        const mins = Math.round(secs / 60);
        if (mins < 60) return mins + 'm';
        const hours = Math.round(mins / 60);
        if (hours < 24 && date >= startOfDay(now)) return hours + 'h';
        const days = Math.round((startOfDay(now) - startOfDay(date)) / 86400000);
        if (days < 7) return date.toLocaleDateString(undefined, { weekday: 'short' });
        return date.toLocaleDateString(undefined, { day: 'numeric', month: 'short' });
    }

    // ------------------------------------------------------------------
    // Badge
    // ------------------------------------------------------------------
    function badgeText(n) { return n > 9 ? '9+' : String(n); }

    function applyCounts(counts) {
        state.counts = counts;
        state.children = counts.children || [];
        const total = counts.total || 0;

        const badge = $('notification-badge');
        if (badge) {
            badge.textContent = total ? badgeText(total) : '';
            badge.classList.toggle('hidden', !total);
        }
        document.querySelectorAll('[data-notifications-bell]').forEach((bell) => {
            bell.setAttribute('aria-label', total
                ? `Notifications, ${total} unread`
                : 'Notifications');
        });

        // Mobile More menu row.
        const menuCount = $('menu-notifications-count');
        if (menuCount) {
            menuCount.textContent = total ? badgeText(total) : '';
            menuCount.classList.toggle('hidden', !total);
        }
        const menuSub = $('menu-notifications-subtitle');
        if (menuSub) menuSub.textContent = total ? `${total} unread` : 'All caught up';

        const subtitle = $('ns-inbox-subtitle');
        if (subtitle) subtitle.textContent = total ? `${total} unread` : 'All caught up';

        renderChips();
        document.dispatchEvent(new CustomEvent('classup:notifications-count', { detail: counts }));
    }

    async function refreshBadge() {
        if (!$('notification-badge')) return;
        try {
            const body = await getJSON(`${API}/unread-count`);
            if (body && body.data) applyCounts(body.data);
        } catch (_) { /* offline / signed out — keep the last value */ }
    }

    // ------------------------------------------------------------------
    // Chips
    // ------------------------------------------------------------------
    function chipCount(key) {
        const c = state.counts;
        if (!c) return 0;
        if (key === '') return c.total || 0;
        if (key === 'school') return c.school || 0;
        return (c.by_child || {})[key] || 0;
    }

    function renderChips() {
        const wrap = $('ns-chips');
        if (!wrap) return;
        wrap.textContent = '';
        if (state.children.length < 2) {
            wrap.classList.add('hidden');
            if (state.filter && state.filter !== 'school') state.filter = '';
            return;
        }
        const chips = [{ key: '', label: 'All' }]
            .concat(state.children.map((c) => ({ key: c.id, label: c.first_name })))
            .concat([{ key: 'school', label: 'School' }]);
        for (const chip of chips) {
            const active = state.filter === chip.key;
            const btn = el('button', active
                ? 'cu-pill cu-pill-active shrink-0 min-h-[44px]'
                : 'cu-pill shrink-0 min-h-[44px]');
            btn.type = 'button';
            btn.dataset.filter = chip.key;
            btn.setAttribute('aria-pressed', active ? 'true' : 'false');
            btn.appendChild(el('span', '', chip.label));
            const n = chipCount(chip.key);
            if (n) {
                const count = el('span', 'cu-pill-count', badgeText(n));
                count.setAttribute('aria-label', `${n} unread`);
                btn.appendChild(count);
            }
            btn.addEventListener('click', () => {
                state.filter = chip.key;
                renderChips();
                load();
            });
            wrap.appendChild(btn);
        }
        const alerts = $('ns-alerts');
        wrap.classList.toggle('hidden', !!(alerts && !alerts.classList.contains('hidden')));
    }

    // ------------------------------------------------------------------
    // Rows
    // ------------------------------------------------------------------
    function rowNode(n, now) {
        const created = n.created_at ? new Date(n.created_at) : now;
        const unread = !n.is_read;
        // Quiet rows (present, checked out, routine notices) never get the
        // unread treatment: they don't count toward the badge either.
        const loud = unread && !n.is_quiet;
        const isLink = !!n.open_url;
        const row = el(isLink ? 'a' : 'button',
            'w-full flex items-start gap-3 px-4 py-3 min-h-[64px] text-left hover:bg-navy-50 focus-visible:bg-navy-50');
        if (isLink) {
            row.href = n.open_url;
            row.setAttribute('data-no-prefetch', '');
        } else {
            row.type = 'button';
        }
        row.dataset.notificationId = n.id;
        row.dataset.unread = unread ? '1' : '0';

        const tile = el('span', 'w-10 h-10 rounded-xl flex items-center justify-center shrink-0 ' + (TILES[n.category] || TILES.other));
        tile.appendChild(icon(n.category));
        row.appendChild(tile);

        const text = el('span', 'flex-1 min-w-0');
        if (n.child) text.appendChild(el('span', 'block text-[10px] font-bold uppercase tracking-wider text-navy-500', n.child.first_name));
        text.appendChild(el('span', loud
            ? 'block text-sm font-semibold text-navy-900 truncate'
            : 'block text-sm font-medium text-navy-700 truncate', n.title));
        if (n.body) text.appendChild(el('span', 'block text-xs text-navy-500 line-clamp-2', n.body));
        row.appendChild(text);

        const meta = el('span', 'flex flex-col items-end gap-1.5 shrink-0 pt-0.5');
        const time = el('time', 'text-[11px] text-navy-400', relTime(created, now));
        time.dateTime = n.created_at || '';
        meta.appendChild(time);
        if (loud) meta.appendChild(el('span', 'w-2.5 h-2.5 rounded-full bg-navy-700'));
        row.appendChild(meta);

        const who = n.child ? `${n.child.first_name}: ` : '';
        row.setAttribute('aria-label',
            `${loud ? 'Unread. ' : ''}${LABELS[n.category] || 'Notification'}. ${who}${n.title}. ${relTime(created, now)}`);

        if (!isLink) {
            row.addEventListener('click', () => markRead(n.id, row));
        } else if (loud) {
            // The open route marks it read; reflect that if they come back.
            row.addEventListener('click', () => {
                row.dataset.unread = '0';
                if (state.counts && !n.is_quiet && state.counts.total) {
                    applyCounts(Object.assign({}, state.counts, { total: state.counts.total - 1 }));
                }
            });
        }
        return row;
    }

    function renderList(items) {
        const list = $('ns-list');
        if (!list) return;
        list.textContent = '';
        list.setAttribute('aria-busy', 'false');
        if (!items.length) {
            const empty = el('div', 'px-6 py-12 text-center');
            empty.appendChild(el('p', 'text-sm font-semibold text-navy-800', "You're all caught up."));
            empty.appendChild(el('p', 'mt-1 text-sm text-navy-500', "We'll put school updates here."));
            list.appendChild(empty);
            return;
        }
        const now = new Date();
        let current = null;
        let ul = null;
        for (const n of items) {
            const created = n.created_at ? new Date(n.created_at) : now;
            const group = groupOf(created, now);
            if (group !== current) {
                current = group;
                list.appendChild(el('h3', 'px-4 pt-3 pb-1 text-[11px] font-bold uppercase tracking-wider text-navy-400', group));
                ul = el('ul', 'divide-y divide-navy-50');
                list.appendChild(ul);
            }
            const li = el('li');
            li.appendChild(rowNode(n, now));
            ul.appendChild(li);
        }
    }

    function filterQuery() {
        return state.filter ? `&child_id=${encodeURIComponent(state.filter)}` : '';
    }

    async function load() {
        const list = $('ns-list');
        if (!list || state.loading) return;
        state.loading = true;
        list.setAttribute('aria-busy', 'true');
        try {
            const [rows] = await Promise.all([
                getJSON(`${API}?page=1&page_size=${PAGE_SIZE}${filterQuery()}`),
                refreshBadge(),
            ]);
            renderList((rows && rows.data) || []);
            const markAll = $('ns-mark-all');
            if (markAll) markAll.disabled = !chipCount(state.filter) && !((rows && rows.data) || []).some((r) => !r.is_read);
        } catch (err) {
            if (err && err.status === 403) state.filter = '';
            list.textContent = '';
            list.appendChild(el('p', 'px-6 py-12 text-center text-sm text-navy-500', "Couldn't load notifications. Try again in a moment."));
        } finally {
            state.loading = false;
        }
    }

    async function markRead(id, row) {
        try {
            await getJSON(`${API}/${encodeURIComponent(id)}/read`, { method: 'PUT' });
        } catch (_) { return; }
        if (row) {
            row.dataset.unread = '0';
            const dot = row.querySelector('.rounded-full.bg-navy-700');
            if (dot) dot.remove();
        }
        refreshBadge();
    }

    async function markAll() {
        const btn = $('ns-mark-all');
        if (btn) btn.disabled = true;
        try {
            const q = state.filter ? `?child_id=${encodeURIComponent(state.filter)}` : '';
            await getJSON(`${API}/read-all${q}`, { method: 'PUT' });
            if (window.ClassUp && ClassUp.toast) ClassUp.toast('All caught up.', 'success');
        } catch (_) {
            if (window.ClassUp && ClassUp.toast) ClassUp.toast("Couldn't mark notifications read.", 'error');
        }
        await load();
    }

    function init() {
        const btn = $('ns-mark-all');
        if (btn) btn.addEventListener('click', markAll);
        refreshBadge();
        document.addEventListener('visibilitychange', () => {
            if (document.visibilityState === 'visible') refreshBadge();
        });
        // bfcache restores (back button) show a stale badge otherwise.
        window.addEventListener('pageshow', (e) => { if (e.persisted) refreshBadge(); });
    }

    window.ClassUpInbox = { load, refreshBadge, markRead, markAll, applyCounts };

    if (document.readyState === 'loading') {
        document.addEventListener('DOMContentLoaded', init);
    } else {
        init();
    }
})();
