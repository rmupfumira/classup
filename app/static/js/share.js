/**
 * ClassUp — PDF download + direct file sharing.
 *
 *   ClassUp.sharePdf(url, { filename, title, text, button })
 *   ClassUp.downloadPdf(url, filename, { button })
 *
 * Sharing always sends the actual PDF *file* (Web Share API level 2:
 * navigator.canShare({files}) + navigator.share({files})) so the person
 * picks WhatsApp / email / another app and the recipient gets an
 * attachment that opens without a ClassUp login. There is never a link
 * fallback: when file sharing isn't available we offer Download PDF and
 * explain how to attach it.
 *
 * Outcomes (also the resolved value of sharePdf):
 *   'shared'    — share() resolved → success toast
 *   'cancelled' — user closed the share sheet (AbortError) → silent
 *   'fallback'  — file sharing unavailable → explanation dialog
 *   'error'     — real failure → error toast, never a success toast
 *
 * Markup hooks (rendered by components/_pdf_actions.html):
 *   <a data-pdf-download data-pdf-url="..." data-pdf-filename="...">
 *   <button data-pdf-share data-pdf-url="..." data-pdf-title="..." data-pdf-text="...">
 */
(function () {
    'use strict';
    if (typeof ClassUp === 'undefined') return;

    const PDF_TYPE = 'application/pdf';
    const BUSY_LABEL = 'Preparing…';

    class PdfFetchError extends Error {
        constructor(message, kind) {
            super(message);
            this.name = 'PdfFetchError';
            this.kind = kind; // 'network' | 'auth' | 'denied' | 'server'
        }
    }

    function withIntent(url, intent) {
        const u = new URL(url, window.location.origin);
        u.searchParams.set('intent', intent);
        return u.pathname + u.search;
    }

    function filenameFromHeader(header) {
        if (!header) return '';
        const star = /filename\*=UTF-8''([^;]+)/i.exec(header);
        if (star) {
            try { return decodeURIComponent(star[1].trim()); } catch (_) { /* fall through */ }
        }
        const plain = /filename="?([^";]+)"?/i.exec(header);
        return plain ? plain[1].trim() : '';
    }

    function cleanFilename(name) {
        let n = String(name || '').split(/[\\/]/).pop().replace(/[^A-Za-z0-9._-]+/g, '-');
        n = n.replace(/^[-.]+/, '').replace(/-+/g, '-');
        if (!n) n = 'document.pdf';
        if (!/\.pdf$/i.test(n)) n += '.pdf';
        return n;
    }

    function isLoginUrl(url) {
        try { return new URL(url, window.location.origin).pathname.startsWith('/login'); }
        catch (_) { return false; }
    }

    function goToLogin() {
        const next = window.location.pathname + window.location.search;
        ClassUp.toast('Your session has expired. Please sign in again.', 'warning');
        setTimeout(() => {
            window.location.href = '/login?next=' + encodeURIComponent(next);
        }, 900);
    }

    /** Fetch an authorised PDF. Resolves {blob, filename}; rejects PdfFetchError. */
    async function fetchPdf(url, intent, fallbackName) {
        let resp;
        try {
            resp = await fetch(withIntent(url, intent), {
                credentials: 'same-origin',
                headers: { 'Accept': PDF_TYPE },
            });
        } catch (_) {
            throw new PdfFetchError('Network error. Check your connection and try again.', 'network');
        }
        if (resp.status === 401 || (resp.redirected && isLoginUrl(resp.url))) {
            throw new PdfFetchError('Your session has expired.', 'auth');
        }
        if (resp.status === 403 || resp.status === 404) {
            throw new PdfFetchError("This document isn't available to you.", 'denied');
        }
        if (!resp.ok) {
            throw new PdfFetchError("We couldn't prepare the PDF. Please try again.", 'server');
        }
        const type = (resp.headers.get('Content-Type') || '').split(';')[0].trim().toLowerCase();
        if (type !== PDF_TYPE) {
            // An out-of-scope report redirects to a normal page — that is
            // a "not available", not a PDF.
            throw new PdfFetchError(
                resp.redirected ? "This document isn't available to you." : "We couldn't prepare the PDF. Please try again.",
                resp.redirected ? 'denied' : 'server',
            );
        }
        const blob = await resp.blob();
        const filename = cleanFilename(filenameFromHeader(resp.headers.get('Content-Disposition')) || fallbackName);
        return { blob, filename };
    }

    function reportError(err) {
        if (err && err.kind === 'auth') { goToLogin(); return; }
        const msg = (err && err.name === 'PdfFetchError' && err.message)
            || "Sharing didn't work. Please try again or download the PDF.";
        ClassUp.toast(msg, 'error');
    }

    // ---------- busy state ----------

    function setBusy(el, busy) {
        if (!el) return;
        if (busy) {
            if (el.dataset.pdfBusy === '1') return;
            el.dataset.pdfBusy = '1';
            el.setAttribute('aria-busy', 'true');
            el.setAttribute('aria-disabled', 'true');
            if ('disabled' in el && el.tagName === 'BUTTON') el.disabled = true;
            const label = el.querySelector('[data-pdf-label]');
            if (label) {
                label.dataset.pdfLabelText = label.textContent;
                label.textContent = BUSY_LABEL;
            }
            el.classList.add('cu-pdf-btn--busy');
        } else {
            delete el.dataset.pdfBusy;
            el.removeAttribute('aria-busy');
            el.removeAttribute('aria-disabled');
            if (el.tagName === 'BUTTON') el.disabled = false;
            const label = el.querySelector('[data-pdf-label]');
            if (label && label.dataset.pdfLabelText !== undefined) {
                label.textContent = label.dataset.pdfLabelText;
                delete label.dataset.pdfLabelText;
            }
            el.classList.remove('cu-pdf-btn--busy');
        }
    }

    // ---------- feature detection ----------

    function canShareFiles(file) {
        try {
            if (!window.isSecureContext || typeof navigator.share !== 'function' || typeof navigator.canShare !== 'function') {
                return false;
            }
            const probe = file || new File([new Uint8Array([37, 80, 68, 70])], 'probe.pdf', { type: PDF_TYPE });
            return navigator.canShare({ files: [probe] }) === true;
        } catch (_) {
            return false;
        }
    }

    function saveBlob(blob, filename) {
        const href = URL.createObjectURL(blob);
        const a = document.createElement('a');
        a.href = href;
        a.download = filename;
        a.rel = 'noopener';
        a.style.display = 'none';
        document.body.appendChild(a);
        a.click();
        a.remove();
        setTimeout(() => URL.revokeObjectURL(href), 60000);
    }

    // ---------- fallback / retry dialog ----------

    function dialogEl() { return document.getElementById('pdf-share-dialog'); }

    /**
     * mode 'unsupported': file sharing not available → Download + explain.
     * mode 'ready': PDF prepared but the browser needs a fresh tap to open
     *               the share sheet (lost user activation) → Share now.
     */
    function openShareDialog(mode, { url, filename, file, title, text }) {
        const dlg = dialogEl();
        if (!dlg || typeof dlg.showModal !== 'function') {
            ClassUp.toast('This browser cannot send files directly. Download the PDF and attach it in WhatsApp or email.', 'info', 7000);
            return;
        }
        dlg.querySelector('[data-pdf-dialog-unsupported]').hidden = mode !== 'unsupported';
        dlg.querySelector('[data-pdf-dialog-ready]').hidden = mode !== 'ready';
        const nameEl = dlg.querySelector('[data-pdf-dialog-filename]');
        if (nameEl) nameEl.textContent = filename || '';
        const shareBtn = dlg.querySelector('[data-pdf-dialog-share]');
        shareBtn.hidden = mode !== 'ready';
        shareBtn.onclick = async () => {
            dlg.close();
            await shareFile(file, { title, text });
        };
        const dlBtn = dlg.querySelector('[data-pdf-dialog-download]');
        dlBtn.onclick = async () => {
            await ClassUp.downloadPdf(url, filename, { button: dlBtn });
            dlg.close();
        };
        dlg.showModal();
    }

    async function shareFile(file, { title, text }) {
        try {
            await navigator.share({ files: [file], title: title || file.name, text: text || '' });
        } catch (err) {
            if (err && err.name === 'AbortError') return 'cancelled';
            reportError(err);
            return 'error';
        }
        ClassUp.toast('PDF shared', 'success');
        return 'shared';
    }

    // ---------- public API ----------

    /**
     * Download an authorised PDF (audited server-side as intent=download).
     * @returns {Promise<boolean>} true when the file was handed to the browser.
     */
    ClassUp.downloadPdf = async function (url, filename, opts = {}) {
        const button = opts.button || null;
        if (button && button.dataset.pdfBusy === '1') return false;
        setBusy(button, true);
        try {
            const { blob, filename: name } = await fetchPdf(url, 'download', filename);
            saveBlob(blob, name);
            return true;
        } catch (err) {
            reportError(err);
            return false;
        } finally {
            setBusy(button, false);
        }
    };

    /**
     * Share the actual PDF file through the system share sheet.
     * @returns {Promise<'shared'|'cancelled'|'fallback'|'error'>}
     */
    ClassUp.sharePdf = async function (url, opts = {}) {
        const { title = '', text = '', button = null } = opts;
        const fallbackName = cleanFilename(opts.filename || 'document.pdf');
        if (!canShareFiles()) {
            openShareDialog('unsupported', { url, filename: opts.filename ? fallbackName : '' });
            return 'fallback';
        }
        if (button && button.dataset.pdfBusy === '1') return 'cancelled'; // double tap — already preparing
        setBusy(button, true);
        let file;
        try {
            const { blob, filename } = await fetchPdf(url, 'share', fallbackName);
            file = new File([blob], filename, { type: PDF_TYPE, lastModified: Date.now() });
        } catch (err) {
            setBusy(button, false);
            reportError(err);
            return 'error';
        }
        setBusy(button, false);
        if (!canShareFiles(file)) {
            openShareDialog('unsupported', { url, filename: file.name });
            return 'fallback';
        }
        try {
            await navigator.share({ files: [file], title: title || file.name, text });
        } catch (err) {
            if (err && err.name === 'AbortError') return 'cancelled';
            if (err && err.name === 'NotAllowedError') {
                // Safari drops the tap's "user activation" while the PDF was
                // being fetched. The file is ready — one more tap shares it.
                openShareDialog('ready', { url, filename: file.name, file, title, text });
                return 'fallback';
            }
            reportError(err);
            return 'error';
        }
        ClassUp.toast('PDF shared', 'success');
        return 'shared';
    };

    ClassUp.canSharePdfFiles = () => canShareFiles();

    // ---------- progressive enhancement ----------

    function markSupport() {
        const mode = canShareFiles() ? 'files' : 'fallback';
        const apple = /iPhone|iPad|iPod|Macintosh/.test(navigator.userAgent || '');
        document.documentElement.dataset.shareIcon = apple ? 'apple' : 'generic';
        document.querySelectorAll('button[data-pdf-share]').forEach((btn) => {
            btn.dataset.pdfShareMode = mode;
            if (mode === 'fallback') {
                btn.title = 'Download the PDF to attach it in WhatsApp or email';
            }
        });
    }

    document.addEventListener('click', (e) => {
        const share = e.target.closest('button[data-pdf-share]');
        if (share) {
            e.preventDefault();
            ClassUp.sharePdf(share.dataset.pdfUrl, {
                filename: share.dataset.pdfFilename,
                title: share.dataset.pdfTitle,
                text: share.dataset.pdfText,
                button: share,
            });
            return;
        }
        const dl = e.target.closest('a[data-pdf-download]');
        if (dl && !(e.metaKey || e.ctrlKey || e.shiftKey || e.altKey || e.button === 1)) {
            e.preventDefault();
            ClassUp.downloadPdf(dl.dataset.pdfUrl || dl.getAttribute('href'), dl.dataset.pdfFilename, { button: dl });
        }
    });

    if (document.readyState === 'loading') {
        document.addEventListener('DOMContentLoaded', markSupport);
    } else {
        markSupport();
    }
})();
