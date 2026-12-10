"""Parent page swap (static/js/page-swap.js): the layout contract.

On parent screens a tap replaces only <main>. The script relies on:

* page-swap.js loaded in <head> for parents only, behind
  UI_PAGE_SWAP_ENABLED;
* body[data-cu-swap] = user | school | language (a different value means
  a full page load);
* CUSwap.begin()/end() around the page's own scripts (content and
  {% block scripts %}) so what they add to document / window is removed
  on swap-out;
* <!--cu:head--> / <!--cu:scripts--> markers around the page blocks;
* every screen in PATHS renders the shared shell (.cu-shell > main) and
  answers a touch prefetch (Purpose: prefetch) with the page, not a
  decline, so the prefetched copy can be shown.
"""

from __future__ import annotations

import re
import uuid
from pathlib import Path

import httpx
import pytest

from app.config import settings
from app.main import app
from app.models import ParentStudent, Student, User
from app.models.user import Role
from app.utils.security import create_access_token, hash_password

ROOT = Path(__file__).resolve().parents[2]
JS = (ROOT / "app/static/js/page-swap.js").read_text(encoding="utf-8")

# Screens a parent reaches from the tab bar / menu that swap. Must match
# PATHS in page-swap.js (checked below).
SWAP_SCREENS = [
    "/dashboard",
    "/messages",
    "/reports",
    "/billing/statement",
    "/school-calendar",
    "/timetable",
    "/notifications",
    "/events",
]


def _client(user: User, **headers) -> httpx.AsyncClient:
    token = create_access_token(user.id, user.tenant_id, user.role, f"{user.first_name} {user.last_name}")
    return httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://testserver",
                             cookies={"access_token": token}, headers=headers)


@pytest.fixture
async def parent(db, test_tenant, test_class):
    p = User(id=uuid.uuid4(), tenant_id=test_tenant.id, email=f"p-{uuid.uuid4().hex[:6]}@swap.test",
             password_hash=hash_password("x"), first_name="Pat", last_name="Swap",
             role=Role.PARENT.value, is_active=True)
    kid = Student(id=uuid.uuid4(), tenant_id=test_tenant.id, first_name="Kid", last_name="Swap",
                  class_id=test_class.id, is_active=True)
    db.add_all([p, kid])
    await db.flush()
    db.add(ParentStudent(id=uuid.uuid4(), parent_id=p.id, student_id=kid.id,
                         relationship_type="PARENT", is_primary=True))
    await db.commit()
    p._kid_id = kid.id
    return p


def _js_paths() -> list[re.Pattern]:
    block = JS.split("const PATHS = [", 1)[1].split("];", 1)[0]
    return [re.compile(m.replace("\\/", "/")) for m in re.findall(r"/(\^.*?\$)/i?,", block)]


def _swappable(path: str) -> bool:
    return any(p.search(path) for p in _js_paths())


class TestLayoutContract:
    async def test_parent_page_has_swap_wiring(self, parent):
        async with _client(parent) as c:
            r = await c.get("/dashboard")
        assert r.status_code == 200
        html = r.text
        head = html.split("<body", 1)[0]
        assert "js/page-swap.js" in head, "page-swap.js must load in <head>, before page scripts"
        assert f'data-cu-swap="{parent.id}|{parent.tenant_id}|' in html
        assert "<!--cu:head-->" in head and "<!--/cu:head-->" in head
        assert "<!--cu:scripts-->" in html and "<!--/cu:scripts-->" in html
        # begin() before the content, end() after it; again around block scripts.
        shell = html.split('class="cu-shell', 1)[1]
        assert shell.index("CUSwap.begin()") < shell.index("<main") < shell.index("</main>") < shell.index("CUSwap.end()")
        tail = html.rsplit("<!--cu:scripts-->", 1)
        assert tail[0].rstrip().endswith("</script>") and "CUSwap.begin()" in tail[0][-200:]
        assert "CUSwap.end()" in tail[1]
        # Every inline control script carries the page nonce (strict CSP).
        for m in re.finditer(r"<script([^>]*)>window\.CUSwap", html):
            assert "nonce=" in m.group(1)

    async def test_staff_pages_do_not_swap(self, test_teacher):
        async with _client(test_teacher) as c:
            r = await c.get("/dashboard")
        assert r.status_code == 200
        assert "page-swap.js" not in r.text
        assert "data-cu-swap" not in r.text
        assert "CUSwap.begin" not in r.text

    async def test_switch_off(self, parent, monkeypatch):
        monkeypatch.setattr(settings, "ui_page_swap_enabled", False)
        async with _client(parent) as c:
            r = await c.get("/dashboard")
        assert r.status_code == 200
        assert "page-swap.js" not in r.text
        assert "data-cu-swap" not in r.text


class TestScreens:
    def test_paths_cover_the_screens(self):
        for path in SWAP_SCREENS:
            assert _swappable(path), path
        assert _swappable(f"/attendance/student/{uuid.uuid4()}")
        # Pages with side effects or downloads never swap.
        for path in ["/messages/thread/" + str(uuid.uuid4()), "/dashboard/select-child",
                     "/billing/statement/pdf", "/logout", "/messages/compose", "/profile"]:
            assert not _swappable(path), path

    @pytest.mark.parametrize("path", SWAP_SCREENS)
    async def test_screen_renders_the_shell_and_answers_prefetch(self, parent, path):
        async with _client(parent, Purpose="prefetch", **{"X-ClassUp-Swap": "1"}) as c:
            r = await c.get(path, follow_redirects=True)
        assert r.status_code == 200, (path, r.status_code)
        final = r.url.path
        if not _swappable(final):
            # e.g. fees switched off for this school: a full page load, fine.
            assert "data-cu-swap" not in r.text or final != path
            return
        assert re.search(r'class="cu-shell[^"]*"', r.text)
        assert re.search(r"<main class=\"flex-1 min-w-0", r.text), path
        assert f'data-cu-swap="{parent.id}|' in r.text

    async def test_my_child_attendance_lands_on_a_swappable_page(self, parent):
        async with _client(parent) as c:
            r = await c.get("/attendance/my-child", follow_redirects=True)
        assert r.status_code == 200
        assert _swappable(r.url.path), r.url.path


class TestScript:
    def test_inline_scripts_get_the_nonce_and_no_eval(self):
        assert "s.nonce = NONCE" in JS
        assert "eval(" not in JS and "new Function" not in JS

    def test_touch_prefetch_is_marked_as_prefetch(self):
        # The server declines side-effecting pages for Purpose: prefetch.
        assert "headers.Purpose = 'prefetch'" in JS

    def test_device_switch(self):
        assert "cu.noSwap" in JS

    def test_copy_guard_is_per_page_content(self):
        tpl = (ROOT / "app/templates/components/_parent_how_to_pay.html").read_text(encoding="utf-8")
        assert "window.__cuCopyBound = host" in tpl
