"""Prebuilt Tailwind + hashed static assets (speed plan WP4).

* tailwind.config.js is a verbatim port of the inline CDN config in base.html
  (including the duplicate ``boxShadow`` key);
* the built stylesheet contains the classes the app relies on;
* pages that extend base.html never load the Tailwind CDN in built mode;
* ``TAILWIND_MODE=cdn`` and a missing build both fall back to the CDN;
* only content-hashed static URLs are served ``immutable``;
* the offline page is styled (prebuilt CSS + self-hosted Inter, precached).
"""

from __future__ import annotations

import json
import logging
import re
import shutil
import subprocess
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest

from app.main import app
from app.utils import static_assets
from app.utils.static_assets import IMMUTABLE, asset_hash, asset_url, tailwind_built

ROOT = Path(__file__).resolve().parents[2]
TEMPLATES = ROOT / "app/templates"
STATIC = ROOT / "app/static"
BUILT_CSS = STATIC / "css/tailwind.css"
CDN = "cdn.tailwindcss.com"


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _strip_js(text: str) -> str:
    text = re.sub(r"//[^\n]*", "", text)
    text = re.sub(r"/\*.*?\*/", "", text, flags=re.S)
    return re.sub(r"\s+", "", text)


def _extend_block(text: str) -> str:
    """The `extend: { ... }` object literal, brace-matched."""
    start = text.index("extend:")
    i = text.index("{", start)
    depth = 0
    for j in range(i, len(text)):
        if text[j] == "{":
            depth += 1
        elif text[j] == "}":
            depth -= 1
            if depth == 0:
                return text[i : j + 1]
    raise AssertionError("unbalanced extend block")


def _fake_request(path="/login"):
    return SimpleNamespace(
        url=SimpleNamespace(path=path, query=""),
        query_params={},
        cookies={},
        state=SimpleNamespace(tenant=None),
    )


def _render(name: str, **ctx) -> str:
    from app.templates_config import templates

    env = templates.env.overlay()
    env.globals["url_for"] = lambda name, path="": f"/static/{path}"
    ctx.setdefault("request", _fake_request())
    ctx.setdefault("user", None)
    return env.get_template(name).render(**ctx)


@pytest.fixture
def mode(monkeypatch):
    """Set TAILWIND_MODE for one test."""

    def _set(value: str):
        monkeypatch.setattr(static_assets.settings, "tailwind_mode", value)

    return _set


@pytest.fixture
def built_css(monkeypatch) -> str:
    """The built stylesheet (built on demand; skipped only if it can't be)."""
    if not BUILT_CSS.exists():
        import importlib.util

        spec = importlib.util.spec_from_file_location("build_css", ROOT / "scripts/build_css.py")
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        try:
            rc = mod.build()
        except Exception as exc:  # noqa: BLE001 - e.g. no network for the binary
            pytest.skip(f"could not build tailwind.css: {exc}")
        if rc != 0:
            pytest.skip("tailwind build failed")
    monkeypatch.setattr(static_assets.settings, "tailwind_mode", "built")
    return BUILT_CSS.read_text(encoding="utf-8")


@pytest.fixture
def missing_build(monkeypatch):
    """Pretend app/static/css/tailwind.css was never built."""
    real = static_assets.asset_hash

    def fake(path):
        return None if path.endswith(static_assets.TAILWIND_CSS) else real(path)

    monkeypatch.setattr(static_assets, "asset_hash", fake)
    monkeypatch.setattr(static_assets, "_warned_missing", False)
    monkeypatch.setattr(static_assets.settings, "tailwind_mode", "built")


# ---------------------------------------------------------------------------
# Config port
# ---------------------------------------------------------------------------


class TestConfigPort:
    def test_theme_extend_matches_the_inline_cdn_config(self):
        base = (TEMPLATES / "base.html").read_text(encoding="utf-8")
        inline = base.split("tailwind.config = {", 1)[1]
        js = (ROOT / "tailwind.config.js").read_text(encoding="utf-8")
        assert _strip_js(_extend_block(inline)) == _strip_js(_extend_block(js))

    def test_duplicate_box_shadow_kept(self):
        """The later boxShadow wins in JS — keep the CDN's effective result."""
        js = _strip_js(_extend_block((ROOT / "tailwind.config.js").read_text(encoding="utf-8")))
        assert js.count("boxShadow:") == 2
        assert js.rindex("boxShadow:") > js.index("'soft':") - 40

    def test_content_scans_templates_js_and_python(self):
        js = (ROOT / "tailwind.config.js").read_text(encoding="utf-8")
        for glob in ("./app/templates/**/*.html", "./app/static/js/**/*.js", "./app/**/*.py"):
            assert glob in js

    def test_built_css_is_not_committed(self):
        ignored = (ROOT / ".gitignore").read_text(encoding="utf-8")
        assert "app/static/css/tailwind.css" in ignored
        assert ".tailwind/" in ignored


# ---------------------------------------------------------------------------
# Built stylesheet
# ---------------------------------------------------------------------------


class TestBuiltCss:
    @pytest.mark.parametrize(
        "selector",
        [
            ".bg-navy-600{",
            ".shadow-soft{",
            r".z-\[100\]{",
            ".rounded-3xl{",
            ".text-gold-500{",
            ".rounded-4xl{",
            ".shadow-soft-gold{",
            ".font-extrabold{",
            # Classes only built in JS / Python strings
            ".text-violet-600{",  # reports/create.html getSectionColorClass
            ".justify-end{",  # messages/thread.html className concat
        ],
    )
    def test_contains(self, built_css, selector):
        assert selector in built_css

    def test_duplicate_box_shadow_result(self, built_css):
        # soft shadows from the second boxShadow block ...
        assert "rgba(27,58,107,.08)" in built_css
        # ... and the stock Tailwind shadow-md, not the first block's override.
        md = re.search(r"\.shadow-md\{--tw-shadow:([^;]*);", built_css).group(1)
        assert md == "0 4px 6px -1px rgba(0,0,0,.1),0 2px 4px -2px rgba(0,0,0,.1)"

    def test_custom_radius(self, built_css):
        assert re.search(r"\.rounded-lg\{border-radius:12px\}", built_css)

    def test_inter_is_the_sans_font(self, built_css):
        assert "font-family:Inter," in built_css

    def test_status_modifiers_come_from_app_css(self):
        """`cu-status--*` (built from template variables) are app.css rules,
        not Tailwind utilities, so they need no safelist entry."""
        css = (STATIC / "css/app.css").read_text(encoding="utf-8")
        for mod in ("paid", "present", "due", "late", "overdue", "absent", "info", "excused", "unmarked"):
            assert f".cu-status--{mod}" in css


# ---------------------------------------------------------------------------
# Template modes
# ---------------------------------------------------------------------------


def _templates_extending_base() -> list[str]:
    out = []
    for path in TEMPLATES.rglob("*.html"):
        text = path.read_text(encoding="utf-8", errors="ignore")
        if re.search(r"""\{%\s*extends\s+["']base\.html["']""", text):
            out.append(path.relative_to(TEMPLATES).as_posix())
    return sorted(out)


class TestTemplates:
    def test_no_page_extending_base_loads_the_cdn_itself(self):
        pages = _templates_extending_base()
        assert len(pages) > 50
        offenders = [p for p in pages if CDN in (TEMPLATES / p).read_text(encoding="utf-8")]
        assert offenders == []

    def test_built_mode_base_has_no_cdn(self, built_css):
        html = _render("base.html")
        assert CDN not in html
        assert "fonts.googleapis.com" not in html
        assert f'href="{asset_url("css/tailwind.css")}"' in html
        assert asset_url("fonts/inter-latin-var.woff2") in html

    def test_built_stylesheet_after_app_css(self, built_css):
        """Same cascade as the CDN, which injected its <style> last in <head>."""
        html = _render("base.html")
        head = html.split("</head>", 1)[0]
        assert head.index("css/app.css") < head.index("css/tailwind.css")
        assert "css/tailwind.css" in head[-400:]

    @pytest.mark.parametrize("page", ["offline.html", "auth/login.html"])
    def test_built_mode_pages_have_no_cdn(self, built_css, page):
        html = _render(page)
        assert CDN not in html and "css/tailwind.css" in html

    def test_cdn_mode(self, built_css, mode):
        mode("cdn")
        html = _render("base.html")
        assert re.search(rf'<script nonce="[^"]*" src="https://{re.escape(CDN)}"></script>', html)
        assert "tailwind.config = {" in html
        assert "fonts.googleapis.com" in html
        assert "css/tailwind.css" not in html

    def test_missing_build_falls_back_to_cdn_with_warning(self, missing_build, caplog):
        with caplog.at_level(logging.WARNING, logger="app.utils.static_assets"):
            assert tailwind_built() is False
            html = _render("base.html")
        assert CDN in html and "css/tailwind.css" not in html
        assert any("falling back" in r.getMessage() for r in caplog.records)

    def test_bare_environment_without_helpers_uses_cdn(self):
        """Older render paths without the globals keep working."""
        from jinja2 import Environment, FileSystemLoader

        env = Environment(loader=FileSystemLoader(str(TEMPLATES)), autoescape=True)
        env.globals["url_for"] = lambda name, path="": f"/static/{path}"
        env.globals["t"] = lambda key, *a, **k: key
        html = env.get_template("base.html").render(request=_fake_request(), user=None,
                                                    settings=SimpleNamespace(app_env="test"))
        assert CDN in html

    def test_unsubscribe_built_and_cdn(self, built_css, mode):
        html = _render("unsubscribe.html", changed=True, email="a@example.com")
        assert CDN not in html and "css/tailwind.css" in html
        mode("cdn")
        html = _render("unsubscribe.html", changed=True, email="a@example.com")
        assert CDN in html and "css/tailwind.css" not in html


# ---------------------------------------------------------------------------
# asset_url + immutable caching
# ---------------------------------------------------------------------------


async def _get(path: str, **kw) -> httpx.Response:
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
        return await client.get(path, **kw)


class TestAssetUrl:
    def test_hash_in_url(self):
        url = asset_url("css/app.css")
        assert re.fullmatch(r"/static/css/app\.css\?v=[0-9a-f]{12}", url)
        assert url.endswith(asset_hash("css/app.css"))

    def test_hash_changes_with_content(self, tmp_path, monkeypatch):
        monkeypatch.setattr(static_assets, "STATIC_DIR", tmp_path)
        f = tmp_path / "x.css"
        f.write_text("a{}")
        first = asset_url("x.css")
        f.write_text("b{color:red}")
        assert asset_url("x.css") != first

    def test_missing_file_has_no_version(self):
        assert asset_url("css/does-not-exist.css") == "/static/css/does-not-exist.css"

    def test_path_traversal_rejected(self):
        assert asset_hash("../config.py") is None


class TestImmutableHeader:
    async def test_hashed_url_is_immutable(self):
        resp = await _get(asset_url("css/app.css"))
        assert resp.status_code == 200
        assert resp.headers["cache-control"] == IMMUTABLE

    async def test_hashed_font_is_immutable(self):
        resp = await _get(asset_url("fonts/inter-latin-var.woff2"))
        assert resp.status_code == 200
        assert resp.headers["cache-control"] == IMMUTABLE

    @pytest.mark.parametrize("suffix", ["", "?v=15", "?v=000000000000", "?x=1"])
    async def test_other_urls_not_immutable(self, suffix):
        resp = await _get("/static/css/app.css" + suffix)
        assert resp.status_code == 200
        assert "immutable" not in resp.headers.get("cache-control", "")

    async def test_conditional_request_keeps_immutable(self):
        url = asset_url("css/app.css")
        first = await _get(url)
        resp = await _get(url, headers={"If-None-Match": first.headers["etag"]})
        assert resp.status_code == 304
        assert resp.headers["cache-control"] == IMMUTABLE


# ---------------------------------------------------------------------------
# Offline page + service worker
# ---------------------------------------------------------------------------


class TestOfflinePage:
    async def test_offline_page_uses_prebuilt_css(self, built_css):
        resp = await _get("/offline")
        assert resp.status_code == 200
        assert CDN not in resp.text
        assert asset_url("css/tailwind.css") in resp.text
        assert asset_url("fonts/inter-latin-var.woff2") in resp.text

    def test_offline_page_classes_are_built(self, built_css):
        html = (TEMPLATES / "offline.html").read_text(encoding="utf-8")
        classes = {c for attr in re.findall(r'class="([^"{]*)"', html) for c in attr.split()}
        tailwind_like = {c for c in classes if not c.startswith("cu-")}
        assert tailwind_like
        missing = [c for c in sorted(tailwind_like)
                   if "." + re.sub(r"([:\[\]/.])", r"\\\1", c) not in built_css]
        assert missing == []

    def test_service_worker_precaches_css_and_fonts(self):
        sw = (STATIC / "sw.js").read_text(encoding="utf-8")
        assert "const CACHE_VERSION = 'v10';" in sw
        urls = sw.split("const PRECACHE_URLS = [", 1)[1].split("];", 1)[0]
        for url in ("/static/css/tailwind.css", "/static/fonts/inter-latin-var.woff2",
                    "/static/fonts/inter-latin-ext-var.woff2", "OFFLINE_URL",
                    "/static/js/csp-actions.js"):
            assert url in urls


class TestServiceWorkerHashed:
    """Runs the real sw.js in Node with a fake cache holding a precached copy."""

    HARNESS = """
const fs = require('fs'), vm = require('vm'), [,, file, scenario] = process.argv, s = JSON.parse(scenario);
const put = [], fetched = [], handlers = {};
const cache = (name) => ({
  put: async (r) => { put.push(name); },
  match: async (r, o) => (name.includes('precache') && o && o.ignoreSearch) ? 'PRECACHED' : undefined,
  add: async () => {} });
const caches = { open: async (n) => cache(n), match: async () => undefined, keys: async () => [], delete: async () => {} };
const self = { addEventListener: (n, h) => { handlers[n] = h; }, location: { origin: 'https://x' }, clients: { claim() {} }, skipWaiting() {},
  registration: { navigationPreload: { enable: async () => {} } } };
const fetch = async (r) => { fetched.push(r.url); if (s.offline) throw new Error('offline');
  return { ok: true, type: 'basic', body: 'NETWORK', headers: { get: () => null }, clone() { return this; } }; };
vm.runInNewContext(fs.readFileSync(file, 'utf8'), { self, caches, fetch, URL, console, Promise, clients: {}, Response: function (b) { this.body = b; } });
(async () => {
  let responded = null; const waits = [];
  handlers.fetch({ request: { url: 'https://x' + s.path, method: 'GET', mode: 'cors', headers: { get: () => '' } },
    respondWith: (p) => { responded = p; }, waitUntil: (p) => waits.push(p) });
  const body = await responded; await Promise.all(waits); await new Promise(r => setTimeout(r, 5));
  console.log(JSON.stringify({ put, fetched, body: typeof body === 'string' ? body : (body && body.body) }));
})();
"""

    def run(self, tmp_path, **scenario):
        node = shutil.which("node")
        if not node:
            pytest.skip("node is needed to run the service worker test")
        harness = tmp_path / "h.js"
        harness.write_text(self.HARNESS, encoding="utf-8")
        out = subprocess.run([node, str(harness), str(STATIC / "sw.js"), json.dumps(scenario)],
                             capture_output=True, text=True, check=True).stdout
        return json.loads(out)

    def test_new_hash_goes_to_network_not_the_old_precached_build(self, tmp_path):
        r = self.run(tmp_path, path="/static/css/tailwind.css?v=0123456789ab")
        assert r["body"] == "NETWORK"
        assert r["put"]  # stored under its exact URL for next time

    def test_hashed_offline_falls_back_to_precache(self, tmp_path):
        r = self.run(tmp_path, path="/static/css/tailwind.css?v=0123456789ab", offline=True)
        assert r["body"] == "PRECACHED"

    def test_hand_versioned_url_still_stale_while_revalidate(self, tmp_path):
        r = self.run(tmp_path, path="/static/css/app.css?v=15")
        assert r["body"] == "PRECACHED"
