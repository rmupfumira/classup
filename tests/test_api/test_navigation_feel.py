"""Navigation feel (speed plan WP3): template contract.

Renders the shared layout and its components and checks the rules that
keep navigation fast *and* safe:

* speculation rules are valid JSON, prefetch-only (never prerender),
  conservative, menu links only, and exclude every side-effecting or
  download route;
* pinch-zoom is allowed (no ``user-scalable=no`` / ``maximum-scale=1``);
* the page loader is a thin progress bar, not a full-screen overlay;
* the UI_SPECULATION_ENABLED switch turns prefetch + view transitions off.
"""

from __future__ import annotations

import json
import re
from pathlib import Path
from types import SimpleNamespace

import pytest
from jinja2 import Environment, FileSystemLoader

ROOT = Path(__file__).resolve().parents[2]
TEMPLATES = ROOT / "app/templates"
STATIC = ROOT / "app/static"

# Every GET that has a side effect or downloads a file. None of these may
# ever be prefetched.
EXCLUDED_PATTERNS = [
    "/logout",
    "select-child",
    "/messages/thread/",
    "/rsvp",
    "/pdf",
    ".pdf",
    "/export",
    ".csv",
]


def _env() -> Environment:
    env = Environment(loader=FileSystemLoader(str(TEMPLATES)), autoescape=True)
    env.globals["url_for"] = lambda name, path="": f"/static/{path}"
    env.globals["t"] = lambda key, *a, **k: key
    env.globals["app_name"] = "ClassUp"
    return env


def _render(name: str, **ctx) -> str:
    return _env().get_template(name).render(**ctx)


def _rules_json(html: str) -> dict:
    m = re.search(
        r'<script type="application/json" id="cu-speculation-rules">(.*?)</script>', html, re.S
    )
    assert m, "speculation rules block missing"
    return json.loads(m.group(1))


def _flatten(node) -> list:
    """All leaf strings in a nested rules structure."""
    if isinstance(node, dict):
        return [x for v in node.values() for x in _flatten(v)]
    if isinstance(node, list):
        return [x for v in node for x in _flatten(v)]
    return [node]


def _negated_values(where: dict) -> list[str]:
    """Strings that sit under a `not` clause (href patterns + selectors)."""
    out: list[str] = []
    for clause in where["and"]:
        if "not" in clause:
            out += [v for v in _flatten(clause["not"]) if isinstance(v, str)]
    return out


class TestSpeculationRules:
    @pytest.fixture
    def rules(self):
        return _rules_json(_render("components/_speculation_rules.html"))

    def test_json_parses_and_is_prefetch_only(self, rules):
        assert set(rules) == {"prefetch"}
        assert "prerender" not in json.dumps(rules)

    def test_conservative_document_rules(self, rules):
        for rule in rules["prefetch"]:
            assert rule["source"] == "document"
            assert rule["eagerness"] == "conservative"

    def test_menu_links_only(self, rules):
        where = rules["prefetch"][0]["where"]
        selectors = [c["selector_matches"] for c in where["and"] if "selector_matches" in c]
        assert selectors, "rules must be limited to an allow-list of menu links"
        allowed = {s.strip() for s in selectors[0].split(",")}
        assert allowed == {"#cu-sidebar nav a", ".cu-tabbar a", "#mobile-menu a"}

    @pytest.mark.parametrize("pattern", EXCLUDED_PATTERNS)
    def test_every_side_effect_route_is_excluded(self, rules, pattern):
        negated = _negated_values(rules["prefetch"][0]["where"])
        assert any(pattern in v for v in negated), f"{pattern} is not excluded"

    def test_download_links_excluded(self, rules):
        negated = _negated_values(rules["prefetch"][0]["where"])
        assert any("[download]" in v for v in negated)

    @pytest.mark.parametrize("pattern", EXCLUDED_PATTERNS)
    def test_no_excluded_route_is_allowed(self, rules, pattern):
        where = rules["prefetch"][0]["where"]
        positive = [
            v for c in where["and"] if "not" not in c for v in _flatten(c)
            if isinstance(v, str)
        ]
        assert not any(pattern in v for v in positive)

    def test_patterns_are_absolute(self, rules):
        """Relative pathname patterns resolve against the current page."""
        pathnames = [
            v for k, v in _walk(rules) if k == "pathname"
        ]
        assert pathnames and all(p.startswith("/") for p in pathnames)


def _walk(node):
    if isinstance(node, dict):
        for k, v in node.items():
            yield k, v
            yield from _walk(v)
    elif isinstance(node, list):
        for v in node:
            yield from _walk(v)


class TestViewport:
    def test_pinch_zoom_allowed(self):
        html = _render("components/_pwa_head.html")
        metas = re.findall(r'<meta\s+name="viewport"\s+content="([^"]*)"', html)
        assert len(metas) == 1
        content = metas[0].replace(" ", "").lower()
        assert "user-scalable=no" not in content
        assert "user-scalable=0" not in content
        assert "maximum-scale=1" not in content
        assert "width=device-width" in content and "viewport-fit=cover" in content

    def test_no_template_disables_zoom(self):
        for path in TEMPLATES.rglob("*.html"):
            text = re.sub(r"{#.*?#}", "", path.read_text(encoding="utf-8"), flags=re.S)
            assert "user-scalable=no" not in text, path

    def test_double_tap_zoom_off_and_inputs_16px(self):
        css = (STATIC / "css/app.css").read_text(encoding="utf-8")
        assert "touch-action: manipulation" in css
        assert "font-size: 16px !important" in css


class TestPageLoader:
    def test_progress_bar_not_overlay(self):
        html = _render("components/_page_loader.html")
        assert 'id="page-loader"' in html
        assert "cu-navload" in html
        assert "page-loader-overlay" not in html
        assert "<svg" not in html  # the old full-screen brand mark

    def test_css_bar_is_thin_and_never_blocks(self):
        css = (STATIC / "css/app.css").read_text(encoding="utf-8")
        assert ".page-loader-overlay" not in css
        block = re.search(r"\.cu-navload \{(.*?)\}", css, re.S).group(1)
        assert "inset: 0" not in block
        assert "height: 3px" in block
        assert "pointer-events: none" in block

    def test_bar_class_does_not_clash_with_progress_meter(self):
        # .cu-progress is the exams/onboarding meter; the nav bar used the
        # same name once and hid every meter (fixed, opacity 0).
        css = (STATIC / "css/app.css").read_text(encoding="utf-8")
        blocks = re.findall(r"^\.cu-progress \{(.*?)\}", css, re.S | re.M)
        assert len(blocks) == 1
        assert "position: fixed" not in blocks[0]

    def test_loader_skips_non_navigations(self):
        js = (STATIC / "js/loader.js").read_text(encoding="utf-8")
        for needle in ("metaKey", "download", "'_self'", "startsWith('#')",
                       "javascript", "defaultPrevented", "pageshow", "url.hash"):
            assert needle in js, needle

    def test_loader_installs_rules_only_without_data_saver(self):
        js = (STATIC / "js/loader.js").read_text(encoding="utf-8")
        assert "saveData" in js
        assert "HTMLScriptElement.supports('speculationrules')" in js
        assert "speculationrules" in js
        assert "delete rules.prerender" in js


class TestTransitions:
    def test_no_transition_all_on_links_and_buttons(self):
        css = (STATIC / "css/app.css").read_text(encoding="utf-8")
        base = (TEMPLATES / "base.html").read_text(encoding="utf-8")
        assert "transition: all" not in css
        assert "transition: all" not in base

    def test_view_transition_names(self):
        css = (STATIC / "css/app.css").read_text(encoding="utf-8")
        assert "view-transition-name: cu-header" in css
        assert "view-transition-name: cu-tabbar" in css
        assert "prefers-reduced-motion: reduce" in css

    def test_page_overscroll_allows_pull_to_refresh(self):
        base = (TEMPLATES / "base.html").read_text(encoding="utf-8")
        assert "overscroll-behavior-y: none" not in base


# --------------------------------------------------------------------------
# Full layout render (base.html)
# --------------------------------------------------------------------------

def _fake_request(path="/dashboard"):
    return SimpleNamespace(
        url=SimpleNamespace(path=path, query=""),
        query_params={},
        cookies={},
        state=SimpleNamespace(tenant=None),
    )


def _base(user=None, settings=None) -> str:
    # Plain Settings stand-in without the flag attribute: like today's
    # app/config.py, where UI_SPECULATION_ENABLED is not defined yet.
    ctx = {"request": _fake_request(), "user": user,
           "settings": settings or SimpleNamespace(app_env="test")}
    return _render("base.html", **ctx)


class TestBaseLayout:
    def test_signed_out_has_progress_bar_and_zoomable_viewport(self):
        html = _base()
        assert 'id="page-loader"' in html and "cu-navload" in html
        assert "user-scalable" not in re.search(r'name="viewport"[^>]*>', html).group(0)
        # No menu, so no prefetch rules on public pages.
        assert "cu-speculation-rules" not in html

    def test_view_transitions_on_by_default(self):
        html = _base()
        assert "@view-transition" in html
        assert "prefers-reduced-motion: no-preference" in html

    def test_flag_off_disables_transitions(self):
        html = _base(settings=SimpleNamespace(app_env="test", ui_speculation_enabled=False))
        assert "@view-transition" not in html

    def test_flag_on_explicitly(self):
        html = _base(settings=SimpleNamespace(app_env="test", ui_speculation_enabled=True))
        assert "@view-transition" in html


class TestSignedInLayout:
    """Render the authenticated shell with the real template env."""

    @pytest.fixture
    def render_signed_in(self):
        from app.templates_config import templates

        user = SimpleNamespace(
            id="u1", role="SCHOOL_ADMIN", first_name="Ada", last_name="Admin",
            email="a@example.com", full_name="Ada Admin", avatar_path=None,
            tenant_id="t1", language="en",
        )
        tenant = SimpleNamespace(
            id="t1", name="Test School", features={}, settings={}, logo_path=None,
            education_type="PRIMARY_SCHOOL",
        )

        def _go(**extra):
            req = _fake_request()
            req.state.tenant = tenant
            env = templates.env.overlay()
            env.globals["url_for"] = lambda name, path="": f"/static/{path}"
            ctx = {"request": req, "user": user, "tenant": tenant, **extra}
            return env.get_template("base.html").render(**ctx)

        return _go

    def test_rules_present_and_valid(self, render_signed_in):
        html = render_signed_in()
        rules = _rules_json(html)
        assert "prerender" not in json.dumps(rules)
        negated = _negated_values(rules["prefetch"][0]["where"])
        for pattern in EXCLUDED_PATTERNS:
            assert any(pattern in v for v in negated), pattern
        # Inert until loader.js installs it.
        assert 'type="speculationrules"' not in html

    def test_render_blocks_until_tab_bar_parsed(self, render_signed_in):
        """The view transition must not capture the new page before the tab
        bar (near the end of <body>) exists, or the bar blinks out."""
        html = render_signed_in()
        m = re.search(r'<link rel="expect" href="#([\w-]+)" blocking="render">', html)
        assert m, "render-blocking expect link missing"
        target = m.group(1)
        assert f'id="{target}"' in html
        tabbar = html.index('class="cu-tabbar')
        assert html.index(f'id="{target}"') > tabbar  # last control in the bar

    def test_refresh_button_is_labelled(self, render_signed_in):
        html = render_signed_in()
        btn = re.search(r'<button[^>]*class="cu-refresh-btn"[^>]*>', html, re.S).group(0)
        assert 'aria-label="Refresh page"' in btn and "data-cu-refresh" in btn

    def test_flag_off_removes_rules(self, render_signed_in):
        html = render_signed_in(settings=SimpleNamespace(app_env="test", ui_speculation_enabled=False))
        assert "cu-speculation-rules" not in html
        assert "@view-transition" not in html
