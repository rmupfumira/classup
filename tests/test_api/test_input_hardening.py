"""Audit fixes F-12 (SSRF), F-19 (upload/import/page limits), F-25 (CSP)
and F-28 (no storage URLs in photo emails)."""

import io
import json
import re
import uuid
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock

import httpx
import pytest
from fastapi import FastAPI, File, UploadFile

from app.config import settings
from app.utils import url_safety
from app.utils.url_safety import UnsafeURLError, is_blocked_ip, safe_post, vet_url

ROOT = Path(__file__).resolve().parents[2]
TEMPLATES = ROOT / "app" / "templates"
STATIC_JS = ROOT / "app" / "static" / "js"


def _fake_dns(monkeypatch, *answers):
    """Each call to the resolver returns the next answer list."""
    calls = list(answers)

    async def fake(host, port):
        return calls.pop(0) if len(calls) > 1 else calls[0]

    monkeypatch.setattr(url_safety, "_resolve", fake)


# --------------------------------------------------------------- F-12 SSRF

@pytest.mark.parametrize("ip", [
    "127.0.0.1", "10.1.2.3", "172.16.0.1", "192.168.1.1", "169.254.169.254",
    "0.0.0.0", "100.100.100.200", "100.64.0.1", "224.0.0.1", "240.0.0.1",
    "255.255.255.255", "198.18.0.1",
    "::1", "::", "fe80::1", "fd12:3456::1", "fc00::1", "ff02::1",
    "::ffff:127.0.0.1", "::ffff:10.0.0.1", "::ffff:169.254.169.254",
    "64:ff9b::a9fe:a9fe", "2002:7f00:0001::", "fd00:ec2::254",
])
def test_blocked_addresses(ip):
    assert is_blocked_ip(ip)


@pytest.mark.parametrize("ip", ["8.8.8.8", "93.184.216.34", "2606:4700:4700::1111"])
def test_public_addresses_allowed(ip):
    assert not is_blocked_ip(ip)


@pytest.mark.asyncio
@pytest.mark.parametrize("url", [
    "ftp://example.com/x", "file:///etc/passwd", "gopher://example.com",
    "http://localhost/hook", "http://127.0.0.1/hook", "http://[::1]/hook",
    "http://169.254.169.254/latest/meta-data", "http://metadata.google.internal/",
    "http://api.railway.internal/", "http://user:pw@example.com/",
    "http://example.com:22/", "http://example.com:25/", "http:///nohost",
])
async def test_vet_url_rejects_without_dns(url, monkeypatch):
    _fake_dns(monkeypatch, ["93.184.216.34"])
    with pytest.raises(UnsafeURLError):
        await vet_url(url)


@pytest.mark.asyncio
async def test_vet_url_rejects_public_name_resolving_private(monkeypatch):
    _fake_dns(monkeypatch, ["93.184.216.34", "10.0.0.5"])  # any private answer fails
    with pytest.raises(UnsafeURLError):
        await vet_url("https://hooks.example.com/x")


@pytest.mark.asyncio
async def test_vet_url_rejects_ipv4_mapped_answer(monkeypatch):
    _fake_dns(monkeypatch, ["::ffff:127.0.0.1"])
    with pytest.raises(UnsafeURLError):
        await vet_url("https://hooks.example.com/x")


@pytest.mark.asyncio
async def test_vet_url_accepts_public(monkeypatch):
    _fake_dns(monkeypatch, ["93.184.216.34"])
    vetted = await vet_url("https://hooks.example.com:8443/x?y=1")
    assert vetted.ip == "93.184.216.34" and vetted.port == 8443


@pytest.mark.asyncio
async def test_safe_post_pins_vetted_ip_and_does_not_follow_redirects(monkeypatch):
    _fake_dns(monkeypatch, ["93.184.216.34"])
    seen = []

    def handler(request: httpx.Request):
        seen.append(request)
        return httpx.Response(302, headers={"Location": "http://127.0.0.1/admin"})

    resp = await safe_post(
        "https://hooks.example.com/in?a=1", content=b"{}",
        transport=httpx.MockTransport(handler),
    )
    assert resp.status_code == 302  # returned as-is, never followed
    assert len(seen) == 1
    req = seen[0]
    assert req.url.host == "93.184.216.34"
    assert req.url.path == "/in" and req.url.query == b"a=1"
    assert req.headers["host"] == "hooks.example.com"
    assert req.extensions.get("sni_hostname") == "hooks.example.com"


@pytest.mark.asyncio
async def test_safe_post_ipv6_pin_uses_brackets(monkeypatch):
    _fake_dns(monkeypatch, ["2606:4700:4700::1111"])
    seen = []
    await safe_post(
        "http://hooks.example.com:8080/", content=b"{}",
        transport=httpx.MockTransport(lambda r: seen.append(r) or httpx.Response(200)),
    )
    assert seen[0].url.host == "2606:4700:4700::1111"
    assert seen[0].url.port == 8080
    assert seen[0].headers["host"] == "hooks.example.com:8080"


@pytest.mark.asyncio
async def test_dns_rebinding_blocked_at_delivery(monkeypatch):
    """Public at save time, private at send time: nothing is sent."""
    from app.services.webhook_service import WebhookService

    _fake_dns(monkeypatch, ["93.184.216.34"], ["10.0.0.9"])
    service = WebhookService()
    await service._validate_webhook_url("https://rebind.example.com/hook")  # passes

    sent = []
    monkeypatch.setattr(
        "app.utils.url_safety.httpx.AsyncClient.send",
        AsyncMock(side_effect=lambda *a, **k: sent.append(a)),
    )
    endpoint = MagicMock(url="https://rebind.example.com/hook", secret="s" * 64)
    monkeypatch.setattr(service, "get_endpoint", AsyncMock(return_value=endpoint))
    result = await service.test_endpoint(MagicMock(), uuid.uuid4(), "student.created")
    assert result["success"] is False
    assert "private" in result["error"]
    assert sent == []


@pytest.mark.asyncio
async def test_webhook_test_never_returns_response_body(monkeypatch):
    from app.services import webhook_service as ws

    service = ws.WebhookService()
    endpoint = MagicMock(url="https://hooks.example.com/hook", secret="s" * 64)
    monkeypatch.setattr(service, "get_endpoint", AsyncMock(return_value=endpoint))
    monkeypatch.setattr(
        ws, "safe_post",
        AsyncMock(return_value=httpx.Response(200, text="internal secret page")),
    )
    result = await service.test_endpoint(MagicMock(), uuid.uuid4(), "student.created")
    assert result == {"success": True, "status_code": 200, "response_body": None}


@pytest.mark.asyncio
async def test_create_endpoint_rejects_private_resolving_url(monkeypatch):
    from app.services.webhook_service import WebhookService

    _fake_dns(monkeypatch, ["192.168.0.10"])
    db = MagicMock()
    with pytest.raises(UnsafeURLError):
        await WebhookService().create_endpoint(db, "https://intranet.example.com/x", ["student.created"])
    db.add.assert_not_called()


def test_weasyprint_fetcher_refuses_network():
    from app.services.report_pdf import _local_only_url_fetcher

    fake = MagicMock()
    fake.default_url_fetcher = MagicMock(return_value={"string": b""})
    root = ROOT / "app"
    fetch = _local_only_url_fetcher(fake, root)
    for url in ("http://169.254.169.254/", "https://example.com/a.png", "file:///etc/passwd"):
        with pytest.raises(ValueError):
            fetch(url)
    fetch("data:text/plain,hi")
    fetch((root / "static" / "css" / "app.css").as_uri())
    assert fake.default_url_fetcher.call_count == 2


# ------------------------------------------------- F-19 body + import limits

def _limited_app():
    from app.middleware.body_limit import BodySizeLimitMiddleware

    app = FastAPI()
    reached = []

    @app.post("/api/v1/imports/upload")
    async def upload(file: UploadFile = File(...)):
        reached.append(True)
        return {"ok": True}

    @app.post("/api/v1/other")
    async def other(file: UploadFile = File(...)):
        return {"ok": True}

    app.add_middleware(BodySizeLimitMiddleware)
    return app, reached


@pytest.mark.asyncio
async def test_import_upload_over_limit_refused_by_content_length(monkeypatch):
    monkeypatch.setattr(settings, "max_import_size_mb", 1)
    app, reached = _limited_app()
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://t") as c:
        r = await c.post("/api/v1/imports/upload",
                         files={"file": ("a.csv", b"x" * (2 * 1024 * 1024), "text/csv")})
        assert r.status_code == 413
        assert reached == []
        ok = await c.post("/api/v1/imports/upload",
                          files={"file": ("a.csv", b"first_name\nA\n", "text/csv")})
        assert ok.status_code == 200


@pytest.mark.asyncio
async def test_streamed_body_over_limit_stops_while_streaming(monkeypatch):
    monkeypatch.setattr(settings, "max_import_size_mb", 1)
    app, reached = _limited_app()
    boundary = "XyZ"
    sent_chunks = []

    async def body():
        yield (f"--{boundary}\r\nContent-Disposition: form-data; name=\"file\"; "
               f"filename=\"a.csv\"\r\nContent-Type: text/csv\r\n\r\n").encode()
        for _ in range(64):  # 4 MB in 64 KB chunks, no Content-Length
            sent_chunks.append(1)
            yield b"x" * 65536
        yield f"\r\n--{boundary}--\r\n".encode()

    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://t") as c:
        r = await c.post("/api/v1/imports/upload", content=body(),
                         headers={"Content-Type": f"multipart/form-data; boundary={boundary}"})
    assert r.status_code == 413
    assert reached == []


@pytest.mark.asyncio
async def test_general_body_cap(monkeypatch):
    monkeypatch.setattr(settings, "max_upload_size_mb", 1)
    app, _ = _limited_app()
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://t") as c:
        r = await c.post("/api/v1/other",
                         files={"file": ("a.bin", b"x" * (3 * 1024 * 1024), "application/octet-stream")})
    assert r.status_code == 413


@pytest.mark.asyncio
async def test_csv_row_cap(monkeypatch):
    from app.services.import_service import ImportService
    from app.utils.tenant_context import _current_user_id, _tenant_id

    t1 = _tenant_id.set(uuid.uuid4())
    t2 = _current_user_id.set(uuid.uuid4())
    try:
        csv_text = "first_name,last_name\n" + "".join(f"A{i},B\n" for i in range(11))
        db = MagicMock()
        with pytest.raises(ValueError, match="more than 10 rows"):
            await ImportService().create_job(db, "a.csv", "STUDENTS", csv_text, max_rows=10)
        db.add.assert_not_called()
    finally:
        _tenant_id.reset(t1)
        _current_user_id.reset(t2)


def test_enrollment_row_cap():
    from openpyxl import Workbook

    from app.services.enrollment_template_service import EnrollmentTemplateService

    wb = Workbook()
    ws = wb.active
    ws.append(["header"])
    ws.append(["header2"])
    for i in range(12):
        ws.append([f"First{i}", "Last"])
    buf = io.BytesIO()
    wb.save(buf)
    with pytest.raises(ValueError, match="more than 10"):
        EnrollmentTemplateService.parse_excel(buf.getvalue(), max_rows=10)
    rows, total = EnrollmentTemplateService.parse_excel(buf.getvalue(), max_rows=20)
    assert total == 12


def test_no_api_page_size_above_100():
    """Every list parameter on the JSON API is capped at MAX_PAGE_SIZE."""
    from app.utils.pagination import MAX_PAGE_SIZE

    offenders = []
    for path in (ROOT / "app" / "api" / "v1").glob("*.py"):
        src = path.read_text(encoding="utf-8")
        for m in re.finditer(r"(page_size|limit)\s*:\s*int\s*=\s*([^,\n]+)", src):
            default = m.group(2)
            if not default.startswith("Query("):
                offenders.append(f"{path.name}: {m.group(0)} (no bound)")
                continue
            le = re.search(r"\ble\s*=\s*(\w+)", src[m.start():m.start() + 200])
            if not le or (le.group(1) != "MAX_PAGE_SIZE" and int(le.group(1)) > MAX_PAGE_SIZE):
                offenders.append(f"{path.name}: {m.group(0)}")
    assert offenders == []


# ------------------------------------------------- API-level (real app)

async def _client(user=None):
    from app.main import app
    from app.utils.security import create_access_token

    cookies = {}
    if user is not None:
        cookies["access_token"] = create_access_token(
            user.id, user.tenant_id, user.role, f"{user.first_name} {user.last_name}",
        )
    return httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://testserver", cookies=cookies,
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("url", [
    "/api/v1/students?page_size=101",
    "/api/v1/imports?page_size=1000",
    "/api/v1/invitations?page_size=500",
    "/api/v1/events?limit=500",
])
async def test_oversized_page_size_is_422(url, test_admin):
    async with await _client(test_admin) as c:
        r = await c.get(url)
    assert r.status_code == 422, (url, r.status_code, r.text[:200])


# ----------------------------------------------------------------- F-25 CSP

@pytest.mark.asyncio
async def test_login_page_has_enforcing_csp_with_matching_nonce():
    async with await _client() as c:
        r1 = await c.get("/login")
        r2 = await c.get("/login")
    csp = r1.headers["content-security-policy"]
    assert "content-security-policy-report-only" not in r1.headers
    nonce = re.search(r"'nonce-([^']+)'", csp).group(1)
    for directive in ("frame-ancestors 'none'", "base-uri 'self'", "object-src 'none'",
                      "form-action 'self'", "script-src-attr 'none'"):
        assert directive in csp
    assert "'unsafe-inline'" not in csp.split("script-src", 1)[1].split(";", 1)[0]
    assert "unsafe-eval" not in csp
    scripts = re.findall(r"<script\b[^>]*>", r1.text)
    assert scripts
    for tag in scripts:
        if 'type="application/json"' in tag:
            continue  # inert data, never executed
        assert f'nonce="{nonce}"' in tag, tag
    nonce2 = re.search(r"'nonce-([^']+)'", r2.headers["content-security-policy"]).group(1)
    assert nonce2 != nonce


@pytest.mark.asyncio
async def test_json_api_has_no_html_csp():
    async with await _client() as c:
        r = await c.get("/health")
    assert "content-security-policy" not in r.headers


@pytest.mark.asyncio
async def test_csp_report_endpoint(caplog):
    report = {"csp-report": {"document-uri": "http://x/teachers?token=secret",
                             "violated-directive": "script-src-attr", "blocked-uri": "inline"}}
    async with await _client() as c:
        r = await c.post("/csp-report", content=json.dumps(report),
                         headers={"Content-Type": "application/csp-report"})
    assert r.status_code == 204
    assert any("CSP violation" in m and "secret" not in m for m in caplog.messages)


def _sources():
    files = list(TEMPLATES.rglob("*.html")) + list(STATIC_JS.glob("*.js"))
    return [(f, f.read_text(encoding="utf-8")) for f in files]


def test_no_inline_event_handler_attributes():
    rx = re.compile(r"(?<![\w.-])on[a-z]+=[\"']")
    offenders = [f"{f.relative_to(ROOT)}: {m.group(0)}"
                 for f, src in _sources() for m in rx.finditer(src)]
    assert offenders == []


def test_no_javascript_urls_in_templates():
    offenders = [str(f) for f in TEMPLATES.rglob("*.html")
                 if "javascript:" in f.read_text(encoding="utf-8")]
    assert offenders == []


def test_every_template_script_tag_has_nonce():
    offenders = []
    for f in TEMPLATES.rglob("*.html"):
        for line in f.read_text(encoding="utf-8").splitlines():
            stripped = line.strip()
            if not stripped.startswith("<script") or 'type="application/json"' in stripped:
                continue
            if ('nonce="{{ csp_nonce() }}"' not in stripped
                    and 'nonce="{{ csp_nonce() if csp_nonce is defined }}"' not in stripped):
                offenders.append(f"{f.relative_to(ROOT)}: {stripped[:80]}")
    assert offenders == []


# ------------------------------------------------ F-28 photo email links

def test_photo_email_links_to_gallery_not_storage():
    from app.services.email_service import get_email_service

    html = get_email_service()._render_template("photo_shared.html", {
        "sharer_name": "Ms T", "class_name": "Grade 1", "photo_count": 3,
        "caption": "Sports day", "tagged_students": [], "tenant_name": "Shumba",
        "view_url": "https://app.example.com/photos?class_id=abc",
    })
    assert 'href="https://app.example.com/photos?class_id=abc"' in html
    assert "Shared photo" not in html
    assert "r2.cloudflarestorage" not in html


def test_photo_service_puts_no_presigned_urls_in_email():
    src = (ROOT / "app" / "services" / "photo_service.py").read_text(encoding="utf-8")
    email_part = src.split("# Send emails to parent recipients", 1)[1].split("def get_photo_service", 1)[0]
    assert "generate_presigned_url" not in email_part
    assert '"view_url": view_url' in email_part


@pytest.mark.asyncio
async def test_photos_route_requires_login_and_keeps_next():
    async with await _client() as c:
        r = await c.get(f"/photos?class_id={uuid.uuid4()}", follow_redirects=False)
    assert r.status_code in (302, 303)
    assert "/login" in r.headers["location"] and "next=" in r.headers["location"]


@pytest.mark.asyncio
async def test_file_url_expiry_capped_at_one_hour(test_admin):
    async with await _client(test_admin) as c:
        r = await c.get(f"/api/v1/files/{uuid.uuid4()}/url?expires_in=86400")
    assert r.status_code == 422
