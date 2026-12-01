"""Pagination bounds shared by every list endpoint (audit F-19).

Rule: a client may ask for at most ``MAX_PAGE_SIZE`` rows per page. A
larger ``page_size`` (or ``limit``) is rejected with 422 by FastAPI's
query validation, never silently served. Declare list parameters with
``page_query()`` / ``page_size_query()`` (or ``Query(..., le=MAX_PAGE_SIZE)``)
so the bound lives in one place.

Server-side callers (web views building a page, CSV exports) call the
services directly and are not bound by this; the limit is for what the
HTTP API will serve in one response.
"""

from fastapi import Query

MAX_PAGE_SIZE = 100
DEFAULT_PAGE_SIZE = 20


def page_query(default: int = 1):
    return Query(default, ge=1, description="Page number (1-based)")


def page_size_query(default: int = DEFAULT_PAGE_SIZE):
    if not 1 <= default <= MAX_PAGE_SIZE:
        raise ValueError(f"default page size must be 1..{MAX_PAGE_SIZE}")
    return Query(default, ge=1, le=MAX_PAGE_SIZE, description=f"Items per page (max {MAX_PAGE_SIZE})")


def total_pages(total_items: int, page_size: int) -> int:
    return (total_items + page_size - 1) // page_size if page_size else 0
