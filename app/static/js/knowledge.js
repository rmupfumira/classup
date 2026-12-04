/**
 * School knowledge pages (Settings → School knowledge).
 *
 * One script for the library, upload, write, approval settings and version
 * review pages; each page marks itself with data-kb-page. Every action goes
 * through /api/v1/knowledge (ClassUp.fetch). Strings come from the page's
 * <script type="application/json" id="kb-i18n">.
 */
(function () {
    'use strict';

    const API = '/api/v1/knowledge';
    const T = (() => {
        try { return JSON.parse(document.getElementById('kb-i18n').textContent); } catch { return {}; }
    })();
    const fill = (text, vars) => String(text || '').replace(/\{\{(\w+)\}\}/g, (_, k) => (vars && k in vars ? vars[k] : ''));
    const $ = (sel, root = document) => root.querySelector(sel);

    function announce(message) {
        const region = document.getElementById('kb-status');
        if (!region) return;
        region.textContent = '';
        window.setTimeout(() => { region.textContent = message; }, 50);
    }

    // ---- Field errors -----------------------------------------------------
    function setError(input, errorId, message) {
        const box = document.getElementById(errorId);
        if (input) {
            if (message) input.setAttribute('aria-invalid', 'true');
            else input.removeAttribute('aria-invalid');
        }
        if (box) {
            box.textContent = message || '';
            box.classList.toggle('hidden', !message);
        }
        return !message;
    }

    function showFormError(box, message) {
        if (!box) return;
        box.textContent = message || '';
        box.classList.toggle('hidden', !message);
        if (message) box.focus();
    }

    /** Effective-from / to / review date checks shared by the forms. */
    function checkDates(fromInput, toInput, reviewInput) {
        let ok = true;
        const from = fromInput ? fromInput.value : '';
        ok = setError(toInput, 'kb-to-error',
            from && toInput && toInput.value && toInput.value < from ? T.error_to_before_from : '') && ok;
        ok = setError(reviewInput, 'kb-review-error',
            from && reviewInput && reviewInput.value && reviewInput.value < from ? T.error_review_before_from : '') && ok;
        return ok;
    }

    function wireCounters(root = document) {
        for (const counter of root.querySelectorAll('[data-counter-for]')) {
            const area = document.getElementById(counter.dataset.counterFor);
            if (!area || area.dataset.counterWired) continue;
            area.dataset.counterWired = '1';
            const max = Number(area.getAttribute('maxlength')) || 8000;
            const out = counter.querySelector('[data-count]');
            const update = () => {
                out.textContent = area.value.length;
                counter.classList.toggle('text-rose-700', area.value.length > max * 0.95);
            };
            area.addEventListener('input', update);
            update();
        }
    }

    function busy(button, on, label) {
        if (!button) return;
        if (on) {
            button.dataset.prevLabel = button.innerHTML;
            button.disabled = true;
            button.setAttribute('aria-busy', 'true');
            if (label) {
                const span = button.querySelector('[data-label]');
                if (span) span.textContent = label; else button.textContent = label;
            }
        } else {
            button.disabled = false;
            button.removeAttribute('aria-busy');
            if (button.dataset.prevLabel) button.innerHTML = button.dataset.prevLabel;
        }
    }

    // ======================================================================
    // Library: filters + search preview
    // ======================================================================
    function initLibrary() {
        for (const select of document.querySelectorAll('[data-autosubmit]')) {
            select.addEventListener('change', () => select.form.submit());
        }
        const form = document.getElementById('kb-search-form');
        if (!form) return;
        const results = document.getElementById('kb-search-results');
        const tpl = document.getElementById('kb-hit-template');
        const note = (text) => {
            const p = document.createElement('p');
            p.className = 'rounded-xl bg-navy-50 p-3 text-sm text-navy-700';
            p.textContent = text;
            results.replaceChildren(p);
        };
        form.addEventListener('submit', async (e) => {
            e.preventDefault();
            const q = document.getElementById('kb-q').value.trim();
            if (!q) { note(T.search_empty_query); return; }
            const lang = document.getElementById('kb-q-lang').value;
            note(T.searching);
            const button = form.querySelector('button[type="submit"]');
            busy(button, true);
            try {
                const res = await ClassUp.fetch(`${API}/search?q=${encodeURIComponent(q)}&language=${encodeURIComponent(lang)}`);
                const data = res.data;
                if (data.no_answer) {
                    note(data.reason === 'NO_CONTENT' ? T.no_content : (data.reason === 'EMPTY_QUERY' ? T.no_answer_empty : T.no_answer));
                    return;
                }
                results.replaceChildren();
                const lead = document.createElement('p');
                lead.className = 'text-sm text-navy-600';
                lead.textContent = T.search_answer_from;
                results.appendChild(lead);
                for (const [index, hit] of data.hits.entries()) {
                    const node = tpl.content.cloneNode(true);
                    if (index === 0) {
                        const best = document.createElement('span');
                        best.className = 'cu-chip-emerald';
                        best.textContent = T.search_best;
                        node.querySelector('article').prepend(best);
                    }
                    node.querySelector('[data-field="title"]').textContent = hit.title + (hit.section_heading ? ' — ' + hit.section_heading : '');
                    const meta = [fill(T.version_short, { n: hit.version_no })];
                    if (hit.page_start) meta.push(hit.page_end && hit.page_end !== hit.page_start ? `pp. ${hit.page_start}–${hit.page_end}` : `p. ${hit.page_start}`);
                    if (hit.cross_language) meta.push(T.search_cross_language);
                    node.querySelector('[data-field="meta"]').textContent = meta.join(' · ');
                    node.querySelector('[data-field="excerpt"]').textContent = hit.excerpt;
                    const link = node.querySelector('[data-field="link"]');
                    link.href = `/settings/knowledge/versions/${encodeURIComponent(hit.version_id)}`;
                    link.textContent = T.open_version;
                    results.appendChild(node);
                }
            } catch { results.replaceChildren(); } finally { busy(button, false); }
        });
    }

    // ======================================================================
    // Upload
    // ======================================================================
    function initUpload() {
        const form = document.getElementById('kb-upload-form');
        if (!form) return;
        const fileInput = document.getElementById('kb-file');
        const titleInput = document.getElementById('kb-upload-title');
        const replaces = document.getElementById('kb-replaces');
        const errorBox = document.getElementById('kb-upload-error');
        const maxBytes = Number(form.dataset.maxBytes);
        const maxTitle = Number(form.dataset.maxTitle);
        // "pdf,docx" (or "pdf" while Word uploads are switched off).
        const extensions = (form.dataset.extensions || 'pdf').split(',').filter(Boolean);
        const mimes = { pdf: 'application/pdf', docx: 'application/vnd.openxmlformats-officedocument.wordprocessingml.document' };
        const extRe = new RegExp('\\.(' + extensions.join('|') + ')$', 'i');
        const allowed = (file) => extRe.test(file.name) || extensions.some((ext) => file.type === mimes[ext]);

        const syncReplaces = () => {
            const isNewVersion = Boolean(replaces.value);
            for (const el of form.querySelectorAll('[data-new-document-only]')) {
                el.classList.toggle('hidden', isNewVersion);
                for (const input of el.querySelectorAll('input, select')) input.disabled = isNewVersion;
            }
        };
        replaces.addEventListener('change', syncReplaces);
        syncReplaces();

        const checkFile = () => {
            const file = fileInput.files && fileInput.files[0];
            let message = '';
            if (!file) message = T.error_no_file;
            else if (!allowed(file)) message = T.error_bad_type;
            else if (file.size === 0) message = T.error_empty_file;
            else if (file.size > maxBytes) message = T.error_too_large;
            return setError(fileInput, 'kb-file-error', message);
        };
        fileInput.addEventListener('change', () => {
            showFormError(errorBox, '');
            if (checkFile() && !titleInput.value.trim()) {
                const name = fileInput.files[0].name.replace(/\.(pdf|docx)$/i, '').replace(/[_-]+/g, ' ').trim();
                titleInput.value = name.slice(0, maxTitle);
            }
        });

        form.addEventListener('submit', async (e) => {
            e.preventDefault();
            showFormError(errorBox, '');
            let ok = checkFile();
            if (!titleInput.disabled) {
                ok = setError(titleInput, 'kb-title-error', titleInput.value.trim().length > maxTitle ? T.error_title_long : '') && ok;
            }
            ok = checkDates(document.getElementById('kb-upload-from'), document.getElementById('kb-upload-to'),
                document.getElementById('kb-upload-review')) && ok;
            if (!ok) {
                const first = form.querySelector('[aria-invalid="true"]');
                if (first) first.focus();
                return;
            }
            const body = new FormData(form);
            for (const [key, value] of [...body.entries()]) {
                if (key !== 'file' && !String(value).trim()) body.delete(key);
            }
            const button = form.querySelector('button[type="submit"]');
            busy(button, true, T.uploading);
            try {
                const res = await ClassUp.fetch(`${API}/documents/upload`, { method: 'POST', body, rawBody: true });
                window.location.href = `/settings/knowledge/versions/${encodeURIComponent(res.data.id)}`;
            } catch (err) {
                const message = err && err.message && err.message !== 'Forbidden' ? err.message : '';
                const duplicate = /already in the library/i.test(message);
                showFormError(errorBox, duplicate ? `${message} ${T.error_duplicate_hint}` : message);
                busy(button, false);
            }
        });
    }

    // ======================================================================
    // Write a document
    // ======================================================================
    function initWrite() {
        const form = document.getElementById('kb-document-form');
        if (!form) return;
        wireCounters(form);
        const errorBox = document.getElementById('kb-write-error');
        const maxBody = Number(form.dataset.maxBody);
        const maxTitle = Number(form.dataset.maxTitle);
        form.addEventListener('submit', async (e) => {
            e.preventDefault();
            showFormError(errorBox, '');
            const title = document.getElementById('kb-title');
            const body = document.getElementById('kb-body');
            const from = document.getElementById('kb-effective-from');
            const to = document.getElementById('kb-effective-to');
            const review = document.getElementById('kb-review');
            let ok = setError(title, 'kb-title-error', !title.value.trim() ? T.error_title_required
                : (title.value.trim().length > maxTitle ? T.error_title_long : ''));
            ok = setError(body, 'kb-body-error', !body.value.trim() ? T.error_body_required
                : (body.value.trim().length > maxBody ? T.error_body_long : '')) && ok;
            ok = checkDates(from, to, review) && ok;
            if (!ok) {
                form.querySelector('[aria-invalid="true"]').focus();
                return;
            }
            const val = (id) => document.getElementById(id).value.trim();
            const payload = {
                title: title.value.trim(),
                body: body.value.trim(),
                language: val('kb-language'),
                category: val('kb-category') || null,
                effective_from: from.value || null,
                effective_to: to.value || null,
                review_due_at: review.value || null,
            };
            const button = form.querySelector('button[type="submit"]');
            busy(button, true, T.saving);
            try {
                const res = await ClassUp.fetch(`${API}/documents`, { method: 'POST', body: payload });
                window.location.href = `/settings/knowledge/versions/${encodeURIComponent(res.data.id)}`;
            } catch (err) {
                showFormError(errorBox, err && err.message !== 'Forbidden' ? err.message : '');
                busy(button, false);
            }
        });
    }

    // ======================================================================
    // Approval settings
    // ======================================================================
    function initApprovals() {
        const now = document.getElementById('kb-rule-now');
        for (const box of document.querySelectorAll('[data-setting]')) {
            box.addEventListener('change', async () => {
                box.disabled = true;
                try {
                    const res = await ClassUp.fetch(`${API}/settings`, { method: 'PUT', body: { [box.dataset.setting]: box.checked } });
                    ClassUp.toast(T.saved, 'success');
                    if (now && res.data) now.textContent = res.data.second_approver_required ? T.rule_now_second : T.rule_now_self;
                } catch {
                    box.checked = !box.checked;
                } finally {
                    box.disabled = false;
                }
            });
        }
    }

    // ======================================================================
    // Version review
    // ======================================================================
    const PROCESSING = new Set(['UPLOADED', 'EXTRACTING']);
    const POLL_FAST_MS = 3000;
    const POLL_SLOW_MS = 10000;
    const SLOW_AFTER_MS = 2 * 60 * 1000;
    const GIVE_UP_AFTER_MS = 20 * 60 * 1000;
    let pollTimer = null;

    const root = () => document.getElementById('kb-version-root');
    const versionUrl = () => `${API}/versions/${encodeURIComponent(root().dataset.versionId)}`;

    /** Re-render the page body from the server without a full reload. */
    async function refreshRoot(message) {
        try {
            const res = await fetch(window.location.pathname, { credentials: 'same-origin', headers: { Accept: 'text/html' } });
            if (res.redirected || !res.ok) { window.location.reload(); return; }
            const html = await res.text();
            const next = new DOMParser().parseFromString(html, 'text/html').getElementById('kb-version-root');
            if (!next) { window.location.reload(); return; }
            root().replaceWith(next);
            setupVersion();
            if (message) announce(message);
        } catch {
            window.location.reload();
        }
    }

    function startPolling() {
        const started = Date.now();
        const note = document.getElementById('kb-processing-note');
        const tick = async () => {
            const elapsed = Date.now() - started;
            if (elapsed > GIVE_UP_AFTER_MS) {
                if (note) note.textContent = T.processing_still;
                return;
            }
            if (!document.hidden) {
                try {
                    const res = await fetch(versionUrl(), { credentials: 'same-origin', headers: { Accept: 'application/json' } });
                    if (res.ok) {
                        const status = (await res.json()).data.status;
                        if (!PROCESSING.has(status)) {
                            await refreshRoot(status === 'EXTRACTION_FAILED' ? T.processing_failed : T.processing_done);
                            return;
                        }
                    }
                } catch { /* network blip: try again next tick */ }
            }
            if (elapsed > SLOW_AFTER_MS && note) note.textContent = T.processing_slow;
            pollTimer = window.setTimeout(tick, elapsed > SLOW_AFTER_MS ? POLL_SLOW_MS : POLL_FAST_MS);
        };
        pollTimer = window.setTimeout(tick, POLL_FAST_MS);
    }

    async function loadSimilar() {
        const box = document.getElementById('kb-similar');
        const list = document.getElementById('kb-similar-list');
        if (!box || root().dataset.similar !== '1') return;
        try {
            const res = await fetch(`${versionUrl()}/similar`, { credentials: 'same-origin', headers: { Accept: 'application/json' } });
            if (!res.ok) return;
            const rows = (await res.json()).data || [];
            list.replaceChildren();
            if (!rows.length) {
                const p = document.createElement('li');
                p.className = 'text-sm text-navy-500';
                p.textContent = T.similar_none;
                list.appendChild(p);
            }
            for (const row of rows) {
                const li = document.createElement('li');
                li.className = 'rounded-xl border border-navy-100 p-3 space-y-2';
                const head = document.createElement('a');
                head.href = `#section-${row.ordinal}`;
                head.className = 'inline-flex items-center min-h-[44px] text-sm font-semibold text-navy-900 underline break-words';
                head.textContent = fill(T.similar_section, { n: row.ordinal, heading: row.heading ? `“${row.heading}”` : '' }).replace(/\s+/g, ' ');
                li.appendChild(head);
                for (const hit of row.hits) {
                    const div = document.createElement('div');
                    div.className = 'border-l-4 border-gold-300 pl-3 space-y-1';
                    const where = hit.page_start ? (hit.page_end && hit.page_end !== hit.page_start ? ` · pp. ${hit.page_start}–${hit.page_end}` : ` · p. ${hit.page_start}`) : '';
                    const title = document.createElement('a');
                    title.href = `/settings/knowledge/versions/${encodeURIComponent(hit.version_id)}`;
                    title.className = 'inline-flex items-center min-h-[44px] text-sm font-semibold text-navy-800 underline break-words';
                    title.textContent = `${hit.title}${hit.section_heading ? ' — ' + hit.section_heading : ''}${where}`;
                    const excerpt = document.createElement('p');
                    excerpt.className = 'text-sm text-navy-700 whitespace-pre-line break-words';
                    excerpt.textContent = hit.excerpt;
                    div.append(title, excerpt);
                    li.appendChild(div);
                }
                list.appendChild(li);
            }
            box.classList.remove('hidden');
        } catch { /* the hint is optional */ }
    }

    const CONFIRMS = {
        submit: () => ({ msg: T.confirm_submit }),
        approve: () => ({ msg: T.confirm_approve }),
        publish: () => ({ msg: T.confirm_publish }),
        countersign: () => ({ msg: T.confirm_countersign }),
        archive: () => ({ msg: T.confirm_archive, danger: true, text: T.archive_document }),
        delete: () => ({ msg: T.confirm_delete, danger: true, text: T.delete }),
        replace_file: () => ({ msg: T.confirm_replace_file, danger: true, text: T.delete }),
    };

    async function runAction(action, button) {
        const r = root();
        const docId = r.dataset.documentId;
        const confirm = CONFIRMS[action] && CONFIRMS[action]();
        const label = (button && button.textContent.trim()) || T.confirm;
        if (confirm && !(await ClassUp.confirm(confirm.msg, { title: T.confirm, confirmText: confirm.text || label, danger: Boolean(confirm.danger) }))) return;
        busy(button, true);
        try {
            if (action === 'delete' || action === 'replace_file') {
                const res = await ClassUp.fetch(versionUrl(), { method: 'DELETE' });
                ClassUp.toast(res.message, 'success');
                const keepDoc = r.dataset.otherVersions === '1';
                if (action === 'replace_file') {
                    window.location.href = '/settings/knowledge/upload' + (keepDoc ? `?document=${encodeURIComponent(docId)}` : '');
                } else {
                    window.location.href = keepDoc ? `/settings/knowledge/${encodeURIComponent(docId)}` : '/settings/knowledge';
                }
                return;
            }
            if (action === 'archive') {
                const res = await ClassUp.fetch(`${API}/documents/${encodeURIComponent(docId)}/archive`, { method: 'POST', body: {} });
                ClassUp.toast(res.message, 'success');
                await refreshRoot(res.message);
                return;
            }
            if (action === 'new_typed_version') {
                const res = await ClassUp.fetch(`${API}/documents/${encodeURIComponent(docId)}/versions`, { method: 'POST', body: {} });
                window.location.href = `/settings/knowledge/versions/${encodeURIComponent(res.data.id)}`;
                return;
            }
            const res = await ClassUp.fetch(`${versionUrl()}/${action}`, { method: 'POST', body: {} });
            ClassUp.toast(res.message, 'success');
            await refreshRoot(res.message);
        } catch {
            busy(button, false);   // ClassUp.fetch has shown the reason
        }
    }

    async function submitPanel(form) {
        const kind = form.dataset.kbForm;
        const button = form.querySelector('button[type="submit"]');
        let url = `${versionUrl()}/${kind}`;
        let method = 'POST';
        let body = {};
        if (kind === 'withdraw') {
            const reason = document.getElementById('kb-withdraw-reason');
            if (!setError(reason, 'kb-withdraw-error', reason.value.trim() ? '' : T.error_reason_required)) { reason.focus(); return; }
            if (!(await ClassUp.confirm(T.confirm_withdraw, { title: T.confirm, confirmText: T.withdraw, danger: true }))) return;
            body = { reason: reason.value.trim() };
        } else if (kind === 'return') {
            const reason = document.getElementById('kb-return-reason').value.trim();
            body = reason ? { reason } : {};
        } else if (kind === 'renew-review') {
            const date = document.getElementById('kb-renew-date').value;
            body = date ? { review_due_at: date } : {};
        } else if (kind === 'dates') {
            const from = document.getElementById('kb-date-from');
            const to = document.getElementById('kb-date-to');
            const review = document.getElementById('kb-date-review');
            if (!checkDates(from, to, review)) return;
            url = versionUrl();
            method = 'PUT';
            body = { effective_from: from.value || null, effective_to: to.value || null, review_due_at: review.value || null };
            if (!from.value) delete body.effective_from;
        }
        busy(button, true);
        try {
            const res = await ClassUp.fetch(url, { method, body });
            ClassUp.toast(res.message, 'success');
            await refreshRoot(res.message);
        } catch { busy(button, false); }
    }

    function warningText(w) {
        return T['warning_' + w.code] || T.warning_other;
    }

    async function saveSection(form) {
        const article = form.closest('[data-section-id]');
        const area = form.querySelector('textarea');
        const text = area.value.trim();
        const max = Number(area.getAttribute('maxlength')) || 8000;
        if (!text || text.length > max) {
            ClassUp.toast(!text ? T.error_body_required : T.error_body_long, 'error');
            area.focus();
            return;
        }
        const button = form.querySelector('button[type="submit"]');
        busy(button, true);
        try {
            const res = await ClassUp.fetch(`${versionUrl()}/sections/${encodeURIComponent(article.dataset.sectionId)}`, { method: 'PUT', body: { body: text } });
            article.querySelector('[data-body]').textContent = res.data.body;
            const warnings = article.querySelector('[data-warnings]');
            warnings.replaceChildren(...(res.data.warnings || []).map((w) => {
                const li = document.createElement('li');
                li.className = 'cu-chip-gold';
                li.textContent = warningText(w);
                return li;
            }));
            warnings.hidden = !(res.data.warnings || []).length;
            toggleEdit(article, false);
            ClassUp.toast(T.section_saved, 'success');
            announce(T.section_saved);
        } catch { /* shown */ } finally { busy(button, false); }
    }

    function toggleEdit(article, open) {
        const form = article.querySelector('[data-kb-section-form]');
        const edit = article.querySelector('[data-kb-edit]');
        form.classList.toggle('hidden', !open);
        article.querySelector('[data-body]').classList.toggle('hidden', open);
        edit.classList.toggle('hidden', open);
        edit.setAttribute('aria-expanded', String(open));
        if (open) {
            const area = form.querySelector('textarea');
            area.value = article.querySelector('[data-body]').textContent;
            area.dispatchEvent(new Event('input'));
            area.focus();
        } else {
            edit.focus();
        }
    }

    function setupVersion() {
        if (pollTimer) { window.clearTimeout(pollTimer); pollTimer = null; }
        wireCounters(root());
        if (root().dataset.processing === '1') startPolling();
        loadSimilar();
    }

    function initVersion() {
        // Delegated: survives refreshRoot() swaps.
        document.addEventListener('click', (e) => {
            const target = e.target.closest('[data-kb-action], [data-kb-toggle], [data-kb-edit], [data-kb-cancel]');
            if (!target || !root() || !root().contains(target)) return;
            if (target.dataset.kbAction) {
                runAction(target.dataset.kbAction, target);
            } else if (target.dataset.kbToggle) {
                const panel = document.getElementById(target.dataset.kbToggle);
                const open = panel.classList.contains('hidden');
                panel.classList.toggle('hidden', !open);
                target.setAttribute('aria-expanded', String(open));
                if (open) {
                    const first = panel.querySelector('textarea, input');
                    if (first) first.focus();
                }
            } else if (target.hasAttribute('data-kb-edit')) {
                toggleEdit(target.closest('[data-section-id]'), true);
            } else if (target.hasAttribute('data-kb-cancel')) {
                toggleEdit(target.closest('[data-section-id]'), false);
            }
        });
        document.addEventListener('submit', (e) => {
            const form = e.target;
            if (!root() || !root().contains(form)) return;
            if (form.matches('[data-kb-section-form]')) { e.preventDefault(); saveSection(form); }
            else if (form.dataset.kbForm) { e.preventDefault(); submitPanel(form); }
        });
        setupVersion();
    }

    // ======================================================================
    const page = document.querySelector('[data-kb-page]');
    const init = {
        library: initLibrary, upload: initUpload, write: initWrite,
        approvals: initApprovals, version: initVersion,
    }[page && page.dataset.kbPage];
    if (init) init();
})();
