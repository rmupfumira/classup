"""Navigation feel (speed plan WP3) in a real browser.

Progress bar + pressed link, speculation rules (prefetch only, Data Saver
respected), fixed view-transition names for the header and tab bar,
pinch-zoom, 16px fields on phones, page-level pull-to-refresh, and the
installed-app refresh button (44px). See conftest.py for setup.
"""

from __future__ import annotations

import json

import pytest

from .conftest import MOBILE_BREAKPOINT

pytestmark = pytest.mark.e2e

PHONE = (390, 844)
SMALL_PHONE = (320, 640)
DESKTOP = (1280, 800)


def _bar_state(page):
    return page.evaluate("""() => {
        const bar = document.getElementById('page-loader');
        const r = bar.getBoundingClientRect();
        return {visible: bar.classList.contains('visible'), height: r.height, width: r.width,
                pointer: getComputedStyle(bar).pointerEvents,
                opacity: getComputedStyle(bar).opacity};
    }""")


def _stop_navigation(page):
    """Let the loader see the click, then cancel the navigation.

    The loader listens on document; a window listener runs after it in the
    bubble phase, so the loader reacts to a real-looking click while no
    request goes out. (Holding a navigation with page.route hangs or crashes
    the page in Playwright 1.65 / headless Chromium, even on a blank page.)
    """
    page.evaluate("window.addEventListener('click', e => e.preventDefault())")


@pytest.mark.parametrize("viewport", [PHONE, DESKTOP], ids=["phone", "desktop"])
def test_progress_bar_and_pressed_link(open_page, viewport):
    page = open_page("admin", viewport, "/dashboard")
    # Keep the page in place so the in-flight state can be inspected.
    _stop_navigation(page)
    link = ".cu-tabbar a[href='/students']" if viewport[0] < MOBILE_BREAKPOINT \
        else "#cu-sidebar nav a[href='/students']"
    if not page.locator(link).count():
        pytest.skip("no /students menu link for this role")
    page.click(link, no_wait_after=True)
    assert page.evaluate("""() => new Promise(resolve => {
        const t0 = performance.now();
        (function tick() {
            if (document.getElementById('page-loader').classList.contains('visible')) return resolve(true);
            if (performance.now() - t0 > 3000) return resolve(false);
            setTimeout(tick, 20);
        })();
    })"""), "progress bar never appeared"
    page.wait_for_timeout(250)  # let the fade-in finish before measuring
    state = _bar_state(page)
    assert state["height"] <= 4, f"loader should be a thin bar, got {state}"
    assert state["width"] >= viewport[0] - 1
    assert state["pointer"] == "none"
    assert page.evaluate(f"document.querySelector(\"{link}\").classList.contains('cu-link-pressed')")

    # bfcache restore hides both again.
    page.evaluate("window.dispatchEvent(new PageTransitionEvent('pageshow', {persisted: true}))")
    assert not _bar_state(page)["visible"]
    assert page.evaluate("document.querySelectorAll('.cu-link-pressed').length") == 0


@pytest.mark.parametrize("href, attrs", [
    ("#section", ""),
    ("#", ""),
    ("javascript:void(0)", ""),
    ("/manifest.webmanifest", "download"),
    ("/students", "data-no-loader"),
    ("/reports/abc/pdf", ""),
    ("/students/export/csv.csv", ""),
], ids=["hash", "bare-hash", "javascript", "download", "opt-out", "pdf", "csv"])
def test_no_bar_for_non_navigations(open_page, href, attrs):
    page = open_page("admin", PHONE, "/dashboard")
    _stop_navigation(page)
    page.evaluate(
        """([href, attrs]) => {
            const a = document.createElement('a');
            a.id = 'wp3-probe'; a.href = href; a.textContent = 'probe';
            if (attrs) a.setAttribute(attrs, '');
            a.style.cssText = 'position:fixed;top:120px;left:20px;z-index:99999;padding:20px;background:#fff';
            document.body.appendChild(a);
        }""",
        [href, attrs],
    )
    page.click("#wp3-probe", no_wait_after=True)
    page.wait_for_timeout(400)
    assert not _bar_state(page)["visible"]


def test_no_bar_for_script_handled_link(open_page):
    page = open_page("admin", PHONE, "/dashboard")
    page.evaluate("""() => {
        const a = document.createElement('a');
        a.id = 'wp3-probe'; a.href = '/students'; a.textContent = 'probe';
        a.style.cssText = 'position:fixed;top:120px;left:20px;z-index:99999;padding:20px;background:#fff';
        a.addEventListener('click', e => e.preventDefault());
        document.body.appendChild(a);
    }""")
    page.click("#wp3-probe")
    page.wait_for_timeout(400)
    assert not _bar_state(page)["visible"]


def test_no_full_screen_overlay(open_page):
    page = open_page("admin", PHONE, "/dashboard")
    assert page.locator(".page-loader-overlay").count() == 0
    assert page.locator("#page-loader svg").count() == 0


def test_speculation_rules_installed_prefetch_only(open_page):
    page = open_page("admin", PHONE, "/dashboard")
    if not page.evaluate("HTMLScriptElement.supports && HTMLScriptElement.supports('speculationrules')"):
        pytest.skip("browser has no speculation rules support")
    texts = page.eval_on_selector_all("script[type=speculationrules]", "els => els.map(e => e.textContent)")
    assert len(texts) == 1
    rules = json.loads(texts[0])
    assert set(rules) == {"prefetch"}
    assert rules["prefetch"][0]["eagerness"] == "conservative"


def test_data_saver_skips_speculation_rules(browser, base_url, storage_states):
    ctx = browser.new_context(
        base_url=base_url, viewport={"width": PHONE[0], "height": PHONE[1]},
        storage_state=storage_states("admin"), service_workers="block",
    )
    try:
        ctx.add_init_script("""Object.defineProperty(Navigator.prototype, 'connection',
            {get() { return {saveData: true, addEventListener() {}}; }, configurable: true});""")
        page = ctx.new_page()
        page.goto("/dashboard", wait_until="load")
        if "/login" in page.url:
            pytest.skip("admin session not accepted")
        assert page.locator("script[type=speculationrules]").count() == 0
        assert page.locator("#cu-speculation-rules").count() == 1  # inert data only
    finally:
        ctx.close()


@pytest.mark.parametrize("viewport", [PHONE, DESKTOP], ids=["phone", "desktop"])
def test_view_transition_names_unique(open_page, viewport):
    page = open_page("admin", viewport, "/dashboard")
    names = page.evaluate("""() => [...document.querySelectorAll('body *')]
        .filter(el => el.getClientRects().length)
        .map(el => getComputedStyle(el).viewTransitionName)
        .filter(n => n && n !== 'none')""")
    assert len(names) == len(set(names)), f"duplicate view-transition-name: {names}"
    assert "cu-header" in names
    if viewport[0] < MOBILE_BREAKPOINT:
        assert "cu-tabbar" in names
    else:
        assert "cu-tabbar" not in names  # tab bar is display:none on desktop


def test_zoom_and_overscroll(open_page):
    page = open_page("admin", PHONE, "/dashboard")
    content = page.get_attribute("meta[name=viewport]", "content").replace(" ", "")
    assert "user-scalable=no" not in content and "maximum-scale=1" not in content
    styles = page.evaluate("""() => ({
        html: getComputedStyle(document.documentElement).overscrollBehaviorY,
        body: getComputedStyle(document.body).overscrollBehaviorY,
        touch: getComputedStyle(document.documentElement).touchAction,
    })""")
    assert styles["html"] == "auto" and styles["body"] == "auto", styles
    assert styles["touch"] == "manipulation"


@pytest.mark.parametrize("path", ["/students", "/attendance"])
def test_fields_are_16px_on_phones(open_page, path):
    page = open_page("admin", PHONE, path)
    small = page.evaluate("""() => [...document.querySelectorAll('input, select, textarea')]
        .filter(el => el.getClientRects().length)
        .filter(el => !['checkbox','radio','range','color','file','hidden','submit','button','reset','image'].includes(el.type))
        .map(el => [el.name || el.id || el.type, parseFloat(getComputedStyle(el).fontSize)])
        .filter(([, size]) => size < 16)""")
    assert small == [], f"fields under 16px would make iOS zoom: {small}"


@pytest.mark.parametrize("viewport", [SMALL_PHONE, PHONE, DESKTOP], ids=["320", "390", "1280"])
def test_standalone_refresh_button(open_page, viewport):
    page = open_page("admin", viewport, "/dashboard")
    btn = page.locator(".cu-refresh-btn")
    assert not btn.is_visible(), "refresh button must only show in the installed app"
    page.evaluate("document.body.classList.add('is-standalone')")
    assert btn.is_visible()
    assert btn.get_attribute("aria-label") == "Refresh page"
    box = btn.bounding_box()
    assert box["width"] >= 44 and box["height"] >= 44, box
    assert box["x"] >= 0 and box["x"] + box["width"] <= viewport[0]
    if viewport[0] < MOBILE_BREAKPOINT:
        tab = page.locator(".cu-tabbar-inner").bounding_box()
        assert box["y"] + box["height"] <= tab["y"], "refresh button overlaps the tab bar"


@pytest.mark.parametrize("viewport", [SMALL_PHONE, PHONE], ids=["320", "390"])
def test_touch_targets_still_44(open_page, viewport):
    page = open_page("admin", viewport, "/dashboard")
    sizes = page.eval_on_selector_all(
        ".cu-tabbar a, .cu-tabbar button, #mobile-menu-toggle",
        "els => els.map(e => { const r = e.getBoundingClientRect(); return [e.textContent.trim(), r.width, r.height]; })",
    )
    assert sizes
    for label, w, h in sizes:
        assert w >= 44 and h >= 44, f"{label!r} is {w}x{h}"
