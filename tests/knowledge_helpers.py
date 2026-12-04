"""Test helpers for the knowledge document model (K1): act as a user,
publish an authored document in one call, build real PDFs with reportlab,
and stand in for R2 (the only external piece)."""

from __future__ import annotations

import io
from contextlib import contextmanager
from datetime import date, timedelta

from app.models.user import User
from app.utils.tenant_context import _current_user_id, _current_user_role, _tenant_id


@contextmanager
def acting_as(user: User, tenant_id=None):
    tokens = (_current_user_id.set(user.id), _current_user_role.set(user.role),
              _tenant_id.set(tenant_id or user.tenant_id))
    try:
        yield
    finally:
        _current_user_id.reset(tokens[0])
        _current_user_role.reset(tokens[1])
        _tenant_id.reset(tokens[2])


async def publish_authored(db, user: User, *, title: str, body: str, language: str = "en",
                           category: str | None = None, effective_from: date | None = None,
                           **kw):
    """create → submit → approve → publish, as ``user`` (a single-admin
    school, so self-approval is allowed). Returns the published version."""
    from app.services.knowledge_service import get_knowledge_service

    svc = get_knowledge_service()
    with acting_as(user):
        version = await svc.create_authored(
            db, title=title, body=body, language=language, category=category,
            effective_from=effective_from or date.today() - timedelta(days=1), **kw)
        await svc.submit(db, version.id)
        await svc.approve(db, version.id)
        return await svc.publish(db, version.id)


def make_pdf(pages: list[str | None], *, title: str | None = "Parent Handbook",
             image_pages: tuple[int, ...] = (), encrypt: str | None = None) -> bytes:
    """A real PDF (reportlab). ``pages``: text per page (None/"" = no
    text); ``image_pages``: 1-based pages that get an embedded image (a
    "scan"). Long lines are wrapped; ``\\n`` starts a new line."""
    from PIL import Image
    from reportlab.lib.pagesizes import A4
    from reportlab.lib.utils import ImageReader
    from reportlab.pdfgen import canvas

    buf = io.BytesIO()
    kwargs = {}
    if encrypt:
        from reportlab.lib import pdfencrypt

        kwargs["encrypt"] = pdfencrypt.StandardEncryption(encrypt, canPrint=1)
    c = canvas.Canvas(buf, pagesize=A4, **kwargs)
    if title:
        c.setTitle(title)
    width, height = A4
    for number, text in enumerate(pages, start=1):
        if number in image_pages:
            img = Image.new("RGB", (400, 500), (240, 240, 230))
            for x in range(0, 400, 7):
                for y in range(0, 500, 11):
                    img.putpixel((x, y), (20, 20, 20))
            c.drawImage(ImageReader(img), 50, 150, width=400, height=500)
        if text:
            y = height - 50
            c.setFont("Helvetica", 9)
            for raw_line in text.split("\n"):
                words, line = raw_line.split(" "), ""
                for word in words:
                    candidate = f"{line} {word}".strip()
                    if c.stringWidth(candidate, "Helvetica", 9) > width - 100:
                        c.drawString(50, y, line)
                        y -= 12
                        line = word
                    else:
                        line = candidate
                c.drawString(50, y, line)
                y -= 12
                if y < 50:
                    break
        c.showPage()
    c.save()
    return buf.getvalue()


def make_table_pdf(rows: list[tuple[str, ...]], *, before: str = "", after: str = "",
                   columns: tuple[int, ...] = (50, 220, 390)) -> bytes:
    """A one-page PDF with a table drawn cell by cell at fixed columns
    (as Word / Google Docs exports do), with prose before and after."""
    from reportlab.lib.pagesizes import A4
    from reportlab.pdfgen import canvas

    buf = io.BytesIO()
    c = canvas.Canvas(buf, pagesize=A4)
    c.setFont("Helvetica", 9)
    y = A4[1] - 50
    for line in (before.split("\n") if before else []):
        c.drawString(50, y, line)
        y -= 14
    for row in rows:
        for x, cell in zip(columns, row, strict=False):
            c.drawString(x, y, cell)
        y -= 14
    for line in (after.split("\n") if after else []):
        c.drawString(50, y, line)
        y -= 14
    c.showPage()
    c.save()
    return buf.getvalue()


def make_docx(blocks: list[tuple], *, header: str | None = None, footer: str | None = None,
              core_title: str | None = None) -> bytes:
    """A real DOCX (python-docx). ``blocks``: ``(style, text)`` for a
    paragraph (``"p"``, ``"Title"``, ``"Heading 1"``…, ``"List Bullet"``)
    or ``("table", [[cell, …], …])``."""
    from docx import Document

    doc = Document()
    for kind, value in blocks:
        if kind == "table":
            width = max(len(r) for r in value)
            table = doc.add_table(rows=len(value), cols=width)
            for r, row in enumerate(value):
                for col, cell in enumerate(row):
                    table.cell(r, col).text = cell
        elif kind == "p":
            doc.add_paragraph(value)
        else:
            doc.add_paragraph(value, style=kind)
    if header:
        doc.sections[0].header.paragraphs[0].text = header
    if footer:
        doc.sections[0].footer.paragraphs[0].text = footer
    if core_title:
        doc.core_properties.title = core_title
    buf = io.BytesIO()
    doc.save(buf)
    return buf.getvalue()


def zip_bytes(parts: dict[str, bytes]) -> bytes:
    """A zip with the given members (DOCX look-alikes and broken DOCX)."""
    import zipfile

    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
        for name, data in parts.items():
            zf.writestr(name, data)
    return buf.getvalue()


DOCX_CONTENT_TYPES = (
    b'<?xml version="1.0" encoding="UTF-8"?><Types xmlns="http://schemas.openxmlformats.org/'
    b'package/2006/content-types"><Override PartName="/word/document.xml" ContentType="'
    b'application/vnd.openxmlformats-officedocument.wordprocessingml.document.main+xml"/>'
    b'</Types>'
)


class FakeR2:
    """``FileService.put_object`` / ``read_bytes`` stand-ins."""

    def __init__(self):
        self.objects: dict[str, bytes] = {}
        self.fail_reads = False
        self.fail_puts = False

    def install(self, monkeypatch) -> FakeR2:
        from app.services.file_service import FileService

        store = self

        async def put_object(_self, path, content, content_type):
            if store.fail_puts:
                raise ConnectionError("R2 unavailable")
            store.objects[path] = content

        async def read_bytes(_self, file_entity):
            if store.fail_reads:
                raise ConnectionError("R2 unavailable")
            return store.objects[file_entity.storage_path]

        monkeypatch.setattr(FileService, "put_object", put_object)
        monkeypatch.setattr(FileService, "read_bytes", read_bytes)
        return self
