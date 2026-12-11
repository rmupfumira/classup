// Settings → Automations editor: live preview (POST /api/v1/automations/preview,
// nothing written), save, turn on, pause, archive.
(() => {
    const API = '/api/v1/automations';
    const form = () => document.getElementById('automation-form');
    let timer = null;
    let seq = 0;

    const esc = (s) => String(s ?? '').replace(/[&<>"']/g, (c) => (
        { '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[c]));

    function values() {
        const f = form().elements;
        const days = Math.abs(parseInt(f.days.value || '0', 10)) || 0;
        const dir = f.direction.value;
        const action = f.action.value;
        const checked = (name) => Array.from(form().querySelectorAll(`input[name="${name}"]:checked`)).map((i) => i.value);
        let params = {};
        if (['comms.announce', 'staff.notify', 'billing.balance_notice'].includes(action)) {
            params = { title: f.p_title.value, body: f.p_body.value };
        }
        if (action === 'comms.announce') params.severity = f.p_severity.value;
        if (action === 'staff.notify') params.roles = checked('p_roles');
        if (action === 'billing.balance_notice') params.min_amount = f.p_min_amount.value;
        if (action === 'billing.invoice_term') {
            params = {
                which: f.p_which.value, send: f.p_send.checked,
                due_days: parseInt(f.p_due_days.value || '0', 10) || 0,
                fee_item_ids: f.p_fee_item_ids.value ? f.p_fee_item_ids.value.split(',') : [],
            };
        }
        const terms = checked('term_numbers').map((n) => parseInt(n, 10));
        return {
            name: f.name.value.trim(),
            trigger_event: f.trigger_event.value,
            offset_days: dir === 'on' ? 0 : (dir === 'before' ? -days : days),
            run_at_local: f.run_at_local.value,
            action,
            params,
            milestone_filter: terms.length ? { term_numbers: terms } : {},
            conditions: f.school_day.checked ? [{ type: 'school_day' }] : [],
            template_key: f.template_key.value || null,
        };
    }

    function showParams(action) {
        document.querySelectorAll('[data-params]').forEach((el) => {
            el.classList.toggle('hidden', !el.dataset.params.split(' ').includes(action));
        });
        document.querySelectorAll('[data-action-help]').forEach((el) => {
            el.classList.toggle('hidden', el.dataset.actionHelp !== action);
        });
    }

    function detailsList(details) {
        const words = {
            term: 'Term', due_date: 'Due date', learners: 'Learners', already_invoiced: 'Already invoiced',
            families: 'Families', recipients: 'People', fees: 'Fees', example: 'Example message',
            title: 'Title', severity: 'Importance',
        };
        const rows = Object.entries(details || {})
            .filter(([k]) => words[k])
            .map(([k, v]) => `<dt class="font-semibold">${esc(words[k])}</dt><dd>${esc(Array.isArray(v) ? v.join(', ') || 'none' : v)}</dd>`);
        return rows.length ? `<dl class="grid grid-cols-1 gap-1">${rows.join('')}</dl>` : '';
    }

    async function preview() {
        const box = document.getElementById('auto-preview');
        const mine = ++seq;
        const body = values();
        if (!body.name) body.name = 'Preview';
        let res;
        try {
            const r = await fetch(`${API}/preview`, {
                method: 'POST', credentials: 'same-origin',
                headers: { 'Content-Type': 'application/json', Accept: 'application/json' },
                body: JSON.stringify(body),
            });
            res = await r.json();
            if (mine !== seq) return;
            if (!r.ok) {
                const msg = (res.errors && res.errors[0] && res.errors[0].message) || res.message || res.detail || 'Check the fields.';
                box.innerHTML = `<p class="text-red-700">${esc(typeof msg === 'string' ? msg : 'Check the fields.')}</p>`;
                return;
            }
        } catch (_) {
            if (mine === seq) box.textContent = 'Preview not available right now.';
            return;
        }
        const d = res.data || {};
        const parts = [];
        if (!d.feature_on) parts.push('<p class="rounded-md bg-amber-50 p-2 text-amber-800">This needs a feature the school has switched off. It will be skipped until it is on.</p>');
        if (d.financial) parts.push('<p class="rounded-md bg-gold-50 p-2 text-navy-800">This changes school fees. Every run is recorded in the audit log as automatic.</p>');
        if (d.dates && d.dates.length) {
            parts.push('<p class="font-semibold">Next times it runs</p><ul class="list-disc pl-5">' +
                d.dates.map((x) => `<li>${esc(x.runs_on)} at ${esc(body.run_at_local)}: ${esc(x.title)}</li>`).join('') + '</ul>');
        } else {
            parts.push(`<p>${esc(d.note || 'No matching dates on the calendar yet.')}</p>`);
        }
        if (d.effect) parts.push(`<p class="font-semibold">The first time</p><p>${esc(d.effect.summary)}</p>${detailsList(d.effect.details)}`);
        box.innerHTML = parts.join('');
    }

    window.autoPreviewSoon = () => {
        clearTimeout(timer);
        timer = setTimeout(preview, 400);
    };

    window.autoActionChanged = (select) => {
        showParams(select.value);
        window.autoPreviewSoon();
    };

    async function post(path) {
        return ClassUp.fetch(`${API}/${form().dataset.id}/${path}`, { method: 'POST' });
    }

    window.autoSave = async (event) => {
        event.preventDefault();
        const f = form();
        const intent = (event.submitter && event.submitter.value) || 'save';
        const id = f.dataset.id;
        if (intent === 'activate') {
            const ok = await ClassUp.confirm('Turn this automation on? It will run by itself on the dates shown in the preview.',
                                             { confirmText: 'Turn on' });
            if (!ok) return;
        }
        f.querySelectorAll('button').forEach((b) => { b.disabled = true; });
        try {
            const res = await ClassUp.fetch(id ? `${API}/${id}` : API, { method: id ? 'PUT' : 'POST', body: values() });
            const saved = res.data;
            f.dataset.id = saved.id;
            if (intent === 'activate') await post('activate');
            ClassUp.toast(intent === 'activate' ? 'Automation is on.' : 'Saved.', 'success');
            window.location.href = `/settings/automations/${saved.id}`;
        } catch (_) {
            f.querySelectorAll('button').forEach((b) => { b.disabled = false; });
        }
    };

    window.autoPause = async () => {
        try {
            await post('pause');
            window.location.reload();
        } catch (_) { /* toast shown */ }
    };

    window.autoArchive = async () => {
        const ok = await ClassUp.confirm('Archive this automation? Planned runs are cancelled and it stops for good.',
                                         { confirmText: 'Archive', danger: true });
        if (!ok) return;
        try {
            await post('archive');
            window.location.href = '/settings/automations';
        } catch (_) { /* toast shown */ }
    };

    document.addEventListener('DOMContentLoaded', () => {
        if (!form()) return;
        showParams(form().elements.action.value);
        preview();
    });
})();
