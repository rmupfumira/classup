"""Prebuilt Tailwind in a real browser (speed plan WP4).

Against a running server in the default TAILWIND_MODE=built with
app/static/css/tailwind.css built (skips otherwise):

* signed-in pages make no request to the Tailwind CDN or Google Fonts;
* the prebuilt stylesheet is applied (navy colours, Inter loaded);
* the offline page is styled.
"""

from __future__ import annotations

import pytest

pytestmark = pytest.mark.e2e

THIRD_PARTY_STYLE = ("cdn.tailwindcss.com", "fonts.googleapis.com", "fonts.gstatic.com")


def _require_built(page):
    if not page.evaluate("() => !!document.querySelector('link[href*=\"/static/css/tailwind.css\"]')"):
        pytest.skip("server is not in TAILWIND_MODE=built (or tailwind.css not built)")


@pytest.mark.parametrize("role,path", [("admin", "/dashboard"), ("teacher", "/attendance"),
                                       ("parent", "/dashboard")])
def test_no_cdn_requests_and_styles_applied(browser, base_url, storage_states, role, path):
    ctx = browser.new_context(base_url=base_url, viewport={"width": 390, "height": 844},
                              storage_state=storage_states(role), service_workers="block")
    try:
        page = ctx.new_page()
        requested: list[str] = []
        page.on("request", lambda r: requested.append(r.url))
        page.goto(path, wait_until="networkidle")
        _require_built(page)
        assert [u for u in requested if any(h in u for h in THIRD_PARTY_STYLE)] == []
        assert page.evaluate("() => typeof window.tailwind") == "undefined"
        page.evaluate("document.fonts.ready")
        assert page.evaluate("() => document.fonts.check('600 16px Inter')")
        # A Tailwind utility from the custom theme resolves to the navy token.
        color = page.evaluate("""() => {
            const el = document.createElement('span');
            el.className = 'text-navy-600 rounded-3xl shadow-soft';
            document.body.appendChild(el);
            const cs = getComputedStyle(el);
            const out = [cs.color, cs.borderTopLeftRadius, cs.boxShadow !== 'none'];
            el.remove();
            return out;
        }""")
        assert color == ["rgb(27, 58, 107)", "24px", True]
    finally:
        ctx.close()


def test_offline_page_styled(browser, base_url):
    ctx = browser.new_context(base_url=base_url, viewport={"width": 390, "height": 844},
                              service_workers="block")
    try:
        page = ctx.new_page()
        page.goto("/offline", wait_until="networkidle")
        _require_built(page)
        page.evaluate("document.fonts.ready")
        styles = page.evaluate("""() => {
            const wrap = document.querySelector('div.min-h-screen.justify-center');
            const p = document.querySelector('p.text-navy-500');
            return {
                display: getComputedStyle(wrap).display,
                justify: getComputedStyle(wrap).justifyContent,
                color: getComputedStyle(p).color,
                font: getComputedStyle(document.body).fontFamily,
                inter: document.fonts.check('400 16px Inter'),
            };
        }""")
        assert styles["display"] == "flex" and styles["justify"] == "center"
        assert styles["color"] == "rgb(58, 95, 150)"
        assert styles["font"].startswith("Inter")
        assert styles["inter"] is True
    finally:
        ctx.close()
