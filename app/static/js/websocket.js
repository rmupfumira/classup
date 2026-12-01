/**
 * ClassUp realtime client.
 *
 * Opens /api/v1/ws/{ticket}. The ticket comes from POST /api/v1/ws/ticket
 * (cookie auth), is single use and lives 60 seconds — the session JWT never
 * goes into a URL (F-22). Every (re)connect fetches a fresh ticket.
 *
 * Usage:
 *   ClassUp.realtime.connect((event) => { ... event.type, event.data ... });
 *   ClassUp.realtime.close();
 *
 * Reconnects with exponential backoff, at most 5 attempts in a row.
 */
(() => {
    const MAX_ATTEMPTS = 5;
    let socket = null;
    let attempts = 0;
    let stopped = false;
    let pingTimer = null;

    async function fetchTicket() {
        const res = await fetch('/api/v1/ws/ticket', {
            method: 'POST',
            credentials: 'same-origin',
            headers: { 'Accept': 'application/json' },
        });
        if (!res.ok) throw new Error(`ticket ${res.status}`);
        const body = await res.json();
        return body.data.ticket;
    }

    function scheduleReconnect(onEvent) {
        if (stopped || attempts >= MAX_ATTEMPTS) return;
        const delay = Math.min(30000, 1000 * 2 ** attempts);
        attempts += 1;
        setTimeout(() => open(onEvent), delay);
    }

    async function open(onEvent) {
        let ticket;
        try {
            ticket = await fetchTicket();
        } catch (err) {
            scheduleReconnect(onEvent);
            return;
        }
        const scheme = window.location.protocol === 'https:' ? 'wss' : 'ws';
        socket = new WebSocket(`${scheme}://${window.location.host}/api/v1/ws/${encodeURIComponent(ticket)}`);
        socket.addEventListener('open', () => {
            attempts = 0;
            clearInterval(pingTimer);
            pingTimer = setInterval(() => {
                if (socket && socket.readyState === WebSocket.OPEN) {
                    socket.send(JSON.stringify({ type: 'ping' }));
                }
            }, 25000);
        });
        socket.addEventListener('message', (msg) => {
            try {
                onEvent(JSON.parse(msg.data));
            } catch (err) { /* ignore malformed frames */ }
        });
        socket.addEventListener('close', () => {
            clearInterval(pingTimer);
            scheduleReconnect(onEvent);
        });
    }

    const realtime = {
        connect(onEvent) {
            stopped = false;
            attempts = 0;
            open(onEvent || (() => {}));
        },
        close() {
            stopped = true;
            clearInterval(pingTimer);
            if (socket) socket.close();
        },
    };

    // app.js declares `const ClassUp` (a global lexical binding, not a
    // window property), so attach to it when it is there.
    // eslint-disable-next-line no-undef
    const host = typeof ClassUp !== 'undefined' ? ClassUp : (window.ClassUp = window.ClassUp || {});
    host.realtime = realtime;
})();
