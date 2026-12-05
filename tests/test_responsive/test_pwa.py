"""Service worker / PWA behaviour, driven in a real browser.

Unlike the mobile-shell suite these tests run WITH the service worker
enabled, against a running ClassUp server. They cover the privacy rule
(the worker never stores pages, API responses, PDFs or CSVs, and the
runtime cache is wiped on login/logout), safe updates (a new worker never
reloads a page with a half-filled form), the de-duplicated push key fetch
and the offline fallback.

Opt-in and self-skipping, configured with the same environment variables
as ``tests/test_responsive/conftest.py``:

    CLASSUP_E2E_BASE_URL          default http://localhost:8010
    CLASSUP_E2E_<ROLE>_EMAIL      ROLE in ADMIN, TEACHER, PARENT, SUPER
    CLASSUP_E2E_<ROLE>_PASSWORD   falls back to CLASSUP_E2E_PASSWORD
    CLASSUP_E2E_PASSWORD          default password123 (local demo data)

Run:  pytest -m e2e tests/test_responsive/test_pwa.py
"""

from __future__ import annotations

import json
import os
import re
import urllib.error
import urllib.request
from pathlib import Path

import pytest

STATIC = Path(__file__).resolve().parents[2] / "app" / "static"

BASE_URL = os.environ.get("CLASSUP_E2E_BASE_URL", "http://localhost:8010").rstrip("/")
DEFAULT_PASSWORD = os.environ.get("CLASSUP_E2E_PASSWORD", "password123")
_DEFAULT_EMAILS = {
    "admin": "head@shumba.co.zw",
    "teacher": "teacher1@shumba.co.zw",
    "parent": "parent003@shumba.co.zw",
    "super": "superadmin@classup.example.com",
}

PAGES = {
    "admin": ["/dashboard", "/students", "/attendance", "/billing", "/messages", "/reports"],
    "teacher": ["/dashboard", "/attendance", "/reports", "/messages"],
    "parent": ["/dashboard", "/reports", "/messages", "/billing"],
    "super": ["/admin", "/admin/tenants"],
}
PHONE = {"width": 390, "height": 844}

# Every cache entry with the content type of its stored response.
DUMP_CACHES_JS = """async () => {
    const out = [];
    for (const name of await caches.keys()) {
        const cache = await caches.open(name);
        for (const req of await cache.keys()) {
            const res = await cache.match(req);
            out.push({cache: name, url: req.url,
                      type: (res && res.headers.get('content-type')) || ''});
        }
    }
    return out;
}"""

WAIT_CONTROLLED_JS = """async () => {
    await navigator.serviceWorker.ready;
    if (!navigator.serviceWorker.controller) {
        await new Promise(r => navigator.serviceWorker.addEventListener(
            'controllerchange', r, {once: true}));
    }
    return !!navigator.serviceWorker.controller;
}"""


def creds(role: str) -> tuple[str, str]:
    key = role.upper()
    email = os.environ.get(f"CLASSUP_E2E_{key}_EMAIL", _DEFAULT_EMAILS[role])
    password = os.environ.get(f"CLASSUP_E2E_{key}_PASSWORD", DEFAULT_PASSWORD)
    return email, password


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------


@pytest.fixture(scope="module")
def pwa_base_url() -> str:
    try:
        urllib.request.urlopen(f"{BASE_URL}/health", timeout=3)  # noqa: S310 - local URL
    except urllib.error.HTTPError:
        pass
    except Exception as exc:  # noqa: BLE001
        pytest.skip(f"ClassUp server not reachable at {BASE_URL}: {exc}")
    return BASE_URL


@pytest.fixture(scope="module")
def pwa_browser(pwa_base_url):
    sync_api = pytest.importorskip("playwright.sync_api", reason="playwright is not installed")
    try:
        pw = sync_api.sync_playwright().start()
    except Exception as exc:  # noqa: BLE001
        pytest.skip(f"Playwright could not start: {exc}")
    try:
        b = pw.chromium.launch()
    except Exception as exc:  # noqa: BLE001
        pw.stop()
        pytest.skip(f"Chromium not available (run `playwright install chromium`): {exc}")
    yield b
    b.close()
    pw.stop()


@pytest.fixture
def new_context(pwa_browser, pwa_base_url):
    """Fresh context with the service worker ALLOWED (it is the subject)."""
    contexts = []

    def _new(**kwargs):
        ctx = pwa_browser.new_context(
            base_url=pwa_base_url, viewport=PHONE, service_workers="allow", **kwargs,
        )
        contexts.append(ctx)
        return ctx

    yield _new
    for ctx in contexts:
        ctx.close()


def _controlled_page(ctx, path: str = "/login"):
    page = ctx.new_page()
    page.goto(path, wait_until="load")
    assert page.evaluate(WAIT_CONTROLLED_JS), "service worker never took control"
    return page


def _login_in_page(page, role: str) -> None:
    """Log in with fetch() from the page so the request passes the worker."""
    email, password = creds(role)
    status = page.evaluate(
        """async ([email, password]) => {
            const r = await fetch('/api/v1/auth/login', {
                method: 'POST', credentials: 'same-origin',
                headers: {'Content-Type': 'application/json'},
                body: JSON.stringify({email, password}),
            });
            return r.status;
        }""",
        [email, password],
    )
    if status != 200:
        pytest.skip(f"login failed for {role} ({email}): HTTP {status}")


def _private_entries(entries: list[dict]) -> list[dict]:
    bad = []
    for e in entries:
        url, ctype = e["url"], e["type"].lower()
        path = url.split("://", 1)[-1].split("/", 1)[-1]
        path = "/" + path.split("?", 1)[0]
        is_offline_page = path == "/offline" and e["cache"].startswith("classup-precache-")
        if (
            ("text/html" in ctype and not is_offline_page)
            or path.startswith("/api/")
            or "application/json" in ctype
            or "application/pdf" in ctype or path.endswith(".pdf") or "/pdf" in path
            or "text/csv" in ctype or path.endswith(".csv") or "/export" in path
        ):
            bad.append(e)
    return bad


# ---------------------------------------------------------------------------
# Tests
# ---------------------------------------------------------------------------


@pytest.mark.e2e
@pytest.mark.parametrize("role", list(PAGES))
def test_cache_holds_no_private_entries_after_session(new_context, role):
    ctx = new_context()
    page = _controlled_page(ctx)
    _login_in_page(page, role)

    for path in PAGES[role]:
        page.goto(path, wait_until="load")
        if "/login" in page.url:
            pytest.skip(f"{role} session not accepted for {path}")
        page.wait_for_timeout(300)  # let idle-time API calls run

    # Exercise one PDF / export link through the worker if the pages had any.
    href = page.evaluate(
        """() => { const a = document.querySelector('a[href*="/pdf"], a[href*="/export"], a[href$=".pdf"], a[href$=".csv"]');
                   return a ? a.getAttribute('href') : null; }"""
    )
    if href:
        page.evaluate("async (u) => { try { await fetch(u); } catch (e) {} }", href)
    # And one API call, explicitly.
    page.evaluate("async () => { try { await fetch('/api/v1/auth/me'); } catch (e) {} }")

    during = page.evaluate(DUMP_CACHES_JS)
    assert not _private_entries(during), f"{role}: private entries cached mid-session: {_private_entries(during)}"

    # Plant a marker in the runtime cache; logout must wipe it, but keep the precache.
    runtime = page.evaluate(
        """async () => {
            const name = (await caches.keys()).find(k => k.startsWith('classup-runtime-'))
                         || 'classup-runtime-probe';
            const c = await caches.open(name);
            await c.put('/static/__runtime_probe__.css',
                        new Response('x', {headers: {'Content-Type': 'text/css'}}));
            return name;
        }"""
    )
    page.goto("/logout", wait_until="load")
    page.wait_for_timeout(300)

    after = page.evaluate(DUMP_CACHES_JS)
    assert not _private_entries(after), f"{role}: private entries cached after logout: {_private_entries(after)}"
    assert not any("__runtime_probe__" in e["url"] for e in after), (
        f"{role}: runtime cache {runtime} was not wiped on logout"
    )
    assert any(e["cache"].startswith("classup-precache-") and e["url"].endswith("/offline") for e in after), (
        "precache (offline page) must survive logout"
    )


@pytest.mark.e2e
def test_login_wipes_runtime_cache(new_context):
    ctx = new_context()
    page = _controlled_page(ctx)
    page.evaluate(
        """async () => {
            const c = await caches.open('classup-runtime-probe');
            await c.put('/static/__login_probe__.css', new Response('x'));
        }"""
    )
    _login_in_page(page, "admin")
    page.wait_for_timeout(200)
    entries = page.evaluate(DUMP_CACHES_JS)
    assert not any("__login_probe__" in e["url"] for e in entries)
    assert any(e["cache"].startswith("classup-precache-") for e in entries)


@pytest.mark.e2e
def test_new_worker_does_not_reload_half_filled_form(new_context):
    ctx = new_context()
    page = _controlled_page(ctx)
    _login_in_page(page, "admin")
    page.goto("/students/create", wait_until="load")
    if "/login" in page.url:
        pytest.skip("admin session not accepted")
    page.evaluate(WAIT_CONTROLLED_JS)

    field = page.locator("form input[type=text]:visible, form input:not([type]):visible").first
    if not field.count():
        page.evaluate(
            """() => { const f = document.createElement('form');
                       f.innerHTML = '<input id="probe-input" type="text">';
                       document.body.prepend(f); }"""
        )
        field = page.locator("#probe-input")
    field.fill("Half-typed name")
    page.evaluate("() => { window.__notReloaded = true; }")
    old_script = page.evaluate("() => navigator.serviceWorker.controller.scriptURL")

    # Install a "new version": same scope, different script URL -> update.
    page.evaluate(
        """async () => {
            const reg = await navigator.serviceWorker.register('/sw.js?e2e-update=' + Date.now(), {scope: '/'});
            await new Promise((resolve) => {
                const check = () => reg.waiting ? resolve() : setTimeout(check, 100);
                check();
            });
        }"""
    )
    page.wait_for_timeout(1500)

    assert page.evaluate("() => window.__notReloaded === true"), "page reloaded on its own"
    assert field.input_value() == "Half-typed name"
    # The new worker takes over quietly: no toast, no reload, form intact.
    page.wait_for_function(
        "() => navigator.serviceWorker.controller && "
        "navigator.serviceWorker.controller.scriptURL.includes('e2e-update')",
        timeout=15000,
    )
    assert page.evaluate("() => window.__notReloaded === true"), "page reloaded on its own"
    assert field.input_value() == "Half-typed name"
    assert page.locator("#pwa-update-toast").count() == 0
    assert old_script != page.evaluate("() => navigator.serviceWorker.controller.scriptURL")
    # Leave the registration on the canonical script for later tests.
    page.evaluate("() => navigator.serviceWorker.register('/sw.js', {scope: '/'})")


@pytest.mark.e2e
@pytest.mark.parametrize("role", ["admin", "teacher", "parent"])
def test_push_public_key_fetched_at_most_once_per_page(new_context, role):
    ctx = new_context()
    page = _controlled_page(ctx)
    _login_in_page(page, role)

    hits: list[str] = []
    page.on("request", lambda r: hits.append(r.url) if "/api/v1/push/public-key" in r.url else None)
    page.goto("/dashboard", wait_until="load")
    if "/login" in page.url:
        pytest.skip(f"{role} session not accepted")
    page.wait_for_function("() => !!window.ClassUpPush")
    # Several callers at once, as the dashboard prompt + sheet (state and
    # diagnostics panel) do.
    page.evaluate(
        """() => Promise.all([
            ClassUpPush.detectState(), ClassUpPush.detectState(),
            ClassUpPush.getServerKey(), ClassUpPush.getServerKey(),
            ClassUp.fetch('/api/v1/push/public-key'),
        ])"""
    )
    # The sheet's diagnostics fire after detectState resolves; give them time.
    page.wait_for_timeout(1500)
    assert len(hits) <= 1, f"public-key fetched {len(hits)} times on one page"


@pytest.mark.e2e
def test_offline_page_served_when_network_down(new_context):
    ctx = new_context()
    page = _controlled_page(ctx)
    _login_in_page(page, "admin")
    page.goto("/dashboard", wait_until="load")
    page.evaluate(WAIT_CONTROLLED_JS)

    preload = page.evaluate(
        "async () => { const r = await navigator.serviceWorker.ready;"
        " return r.navigationPreload ? (await r.navigationPreload.getState()).enabled : null; }"
    )
    assert preload in (True, None), "navigation preload should be enabled"

    ctx.set_offline(True)
    try:
        page.goto("/students", wait_until="load")
        assert "offline" in page.content().lower()
        assert page.locator("h1", has_text="offline").count() >= 1

        api = page.evaluate(
            "async () => { const r = await fetch('/api/v1/auth/me'); return [r.status, await r.json()]; }"
        )
        assert api[0] == 503 and api[1].get("offline") is True

        # Precached static files are found even with a different ?v=.
        css = page.evaluate(
            "async () => { const r = await fetch('/static/css/app.css?v=e2e-offline'); return r.status; }"
        )
        assert css == 200
    finally:
        ctx.set_offline(False)


# ---------------------------------------------------------------------------
# Static checks (no browser, no server)
# ---------------------------------------------------------------------------


def _manifest() -> dict:
    return json.loads((STATIC / "manifest.webmanifest").read_text(encoding="utf-8"))


def _static_file(src: str) -> Path:
    assert src.startswith("/static/"), src
    return STATIC / src[len("/static/"):]


def test_manifest_background_matches_light_app_background():
    assert _manifest()["background_color"].lower() == "#f4f7fb"


def test_manifest_shortcuts_have_distinct_existing_icons():
    shortcuts = _manifest()["shortcuts"]
    assert len(shortcuts) == 4
    first_icons = [s["icons"][0]["src"] for s in shortcuts]
    assert len(set(first_icons)) == 4, "each shortcut needs its own icon"
    for s in shortcuts:
        for icon in s["icons"]:
            assert _static_file(icon["src"]).is_file(), icon["src"]


def test_manifest_screenshots_exist_with_declared_sizes():
    pil = pytest.importorskip("PIL.Image")
    shots = _manifest().get("screenshots") or []
    assert {s["form_factor"] for s in shots} == {"narrow", "wide"}
    for s in shots:
        path = _static_file(s["src"])
        assert path.is_file(), s["src"]
        w, h = (int(x) for x in s["sizes"].split("x"))
        with pil.open(path) as im:
            assert im.size == (w, h), s["src"]
        assert s.get("label")


def test_service_worker_never_skips_waiting_on_install_and_never_caches_pages():
    sw = (STATIC / "sw.js").read_text(encoding="utf-8")
    install = sw.split("addEventListener('install'", 1)[1].split("addEventListener('activate'", 1)[0]
    assert "skipWaiting" not in install, "install must not skip waiting"
    assert "navigationPreload.enable" in sw
    assert "preloadResponse" in sw
    assert "ignoreSearch: true" in sw
    # The navigation handler never writes to a cache.
    nav = sw.split("async function navigationNetworkOnly", 1)[1].split("\n}\n", 1)[0]
    assert "cache.put" not in nav and "putRuntime" not in nav
    # Responses of these types are never stored, whatever the URL.
    assert re.search(r"text\\/html\|application\\/json\|application\\/pdf\|text\\/csv", sw)


def test_pwa_js_updates_quietly_and_never_reloads():
    """No "New version available" prompt: a waiting worker is told to take
    over (no toast), and a controller change never reloads the page."""
    js = (STATIC / "js" / "pwa.js").read_text(encoding="utf-8")
    assert "New version available" not in js and "pwa-update-toast" not in js
    assert "SKIP_WAITING" in js
    assert "location.reload" not in js


def test_push_js_shares_the_in_flight_key_request():
    js = (STATIC / "js" / "push.js").read_text(encoding="utf-8")
    assert "_rawKeyPromise" in js
    assert "getServerKey," in js
