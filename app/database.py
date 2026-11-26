"""Database configuration and session management."""

import time
from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager
from contextvars import ContextVar, Token

from sqlalchemy import event
from sqlalchemy.ext.asyncio import (
    AsyncEngine,
    AsyncSession,
    async_sessionmaker,
    create_async_engine,
)
from sqlalchemy.pool import NullPool

from app.config import settings


def create_engine() -> AsyncEngine:
    """Create the async database engine."""
    # Use NullPool in development for easier debugging
    pool_class = NullPool if settings.is_development else None

    engine_kwargs = {
        "echo": settings.app_debug,
        "future": True,
    }

    if pool_class:
        engine_kwargs["poolclass"] = pool_class
    else:
        engine_kwargs["pool_size"] = settings.database_pool_size
        engine_kwargs["max_overflow"] = settings.database_max_overflow
        engine_kwargs["pool_pre_ping"] = True

    return create_async_engine(settings.async_database_url, **engine_kwargs)


# Global engine instance
engine = create_engine()


# ---------------------------------------------------------------------------
# Per-request database timing (feeds the Server-Timing header).
#
# The response-headers middleware calls ``start_db_stats()`` at the start of
# each HTTP request. Every SQL statement run while that request is in flight
# adds its duration to the shared ``DbStats`` object, and every pool checkout
# bumps ``checkouts``. Outside a request (workers, scripts, tests) the
# contextvar is None and the hooks do nothing.
# ---------------------------------------------------------------------------


class DbStats:
    """Mutable counters for one request."""

    __slots__ = ("queries", "elapsed", "checkouts")

    def __init__(self) -> None:
        self.queries = 0
        self.elapsed = 0.0  # seconds
        self.checkouts = 0

    @property
    def elapsed_ms(self) -> float:
        return self.elapsed * 1000.0


_db_stats: ContextVar[DbStats | None] = ContextVar("classup_db_stats", default=None)


def start_db_stats() -> tuple[DbStats, Token]:
    """Begin collecting DB stats for the current request context."""
    stats = DbStats()
    return stats, _db_stats.set(stats)


def stop_db_stats(token: Token) -> None:
    """Stop collecting (restore the previous context value)."""
    _db_stats.reset(token)


def get_db_stats() -> DbStats | None:
    return _db_stats.get()


@event.listens_for(engine.sync_engine, "before_cursor_execute")
def _db_timing_before(conn, cursor, statement, parameters, context, executemany):
    if _db_stats.get() is not None and context is not None:
        context._classup_t0 = time.perf_counter()


@event.listens_for(engine.sync_engine, "after_cursor_execute")
def _db_timing_after(conn, cursor, statement, parameters, context, executemany):
    stats = _db_stats.get()
    if stats is None or context is None:
        return
    t0 = getattr(context, "_classup_t0", None)
    if t0 is not None:
        stats.queries += 1
        stats.elapsed += time.perf_counter() - t0


@event.listens_for(engine.sync_engine.pool, "checkout")
def _db_count_checkout(dbapi_connection, connection_record, connection_proxy):
    stats = _db_stats.get()
    if stats is not None:
        stats.checkouts += 1

# Session factory
async_session_factory = async_sessionmaker(
    engine,
    class_=AsyncSession,
    expire_on_commit=False,
    autocommit=False,
    autoflush=False,
)


async def get_db() -> AsyncGenerator[AsyncSession, None]:
    """Dependency that yields a database session."""
    async with async_session_factory() as session:
        try:
            yield session
            await session.commit()
        except Exception:
            await session.rollback()
            raise
        finally:
            await session.close()


@asynccontextmanager
async def get_db_context() -> AsyncGenerator[AsyncSession, None]:
    """Context manager for database session (for use outside of FastAPI dependencies)."""
    async with async_session_factory() as session:
        try:
            yield session
            await session.commit()
        except Exception:
            await session.rollback()
            raise
        finally:
            await session.close()


async def init_db() -> None:
    """Initialize database (create tables if needed)."""
    from app.models.base import Base

    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)


async def close_db() -> None:
    """Close database connections."""
    await engine.dispose()
