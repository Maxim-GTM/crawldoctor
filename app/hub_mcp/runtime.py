"""Where Claude's calls run, kept apart from website tracking.

Website tracking (/track/*) is served on each app worker's event loop with the async engine. Claude's
reports can be slow, so they never run on that loop or in its pools:

- Each call runs in a worker thread, a few at a time per app worker (mcp_max_concurrent_calls). A call
  that can't start within mcp_queue_seconds is refused with "busy", instead of queuing behind the others.
- Its queries use their own small connection pool, never the tracker's or the dashboard's.
- Every transaction carries its own statement timeout (SET LOCAL, so it holds through Neon's
  transaction-mode pooler, where a session SET would land on someone else's connection), and reads run
  in READ ONLY transactions, so a read tool can't change anything even by mistake.
"""
from __future__ import annotations

import asyncio
import contextvars
import functools
from contextlib import contextmanager
from typing import Any, Callable, Iterator, Optional, TypeVar

import anyio
import anyio.to_thread
import structlog
from sqlalchemy import create_engine, event
from sqlalchemy.engine import Engine
from sqlalchemy.orm import Session, sessionmaker

from app.config import settings

logger = structlog.get_logger()

T = TypeVar("T")


class Busy(Exception):
    """Every slot for Claude's calls stayed taken for mcp_queue_seconds."""


class Refused(Exception):
    """A call that can't go ahead, with the reason in words for Claude."""


# ── Connections ───────────────────────────────────────────────────────────────

_engine: Optional[Engine] = None
_sessions: Optional[sessionmaker] = None


def pool_size() -> int:
    # One per call that may run at once, and one for an export link being downloaded.
    return max(1, settings.mcp_max_concurrent_calls) + 1


def engine() -> Engine:
    global _engine, _sessions
    if _engine is None:
        url = settings.database_url
        kwargs: dict[str, Any] = {"pool_pre_ping": True}
        if url.startswith("postgres"):
            kwargs.update(
                pool_size=pool_size(),
                max_overflow=0,
                pool_timeout=10,
                pool_recycle=1800,
                connect_args={"connect_timeout": 10},
                execution_options={"isolation_level": "READ COMMITTED"},
            )
        _engine = create_engine(url, **kwargs)
        _sessions = sessionmaker(bind=_engine, autoflush=False)
    return _engine


def use_engine(bind: Engine) -> None:
    """Tests: run Claude's calls on another database."""
    global _engine, _sessions
    _engine = bind
    _sessions = sessionmaker(bind=bind, autoflush=False)


@event.listens_for(Session, "after_begin")
def _limit_transaction(session: Session, transaction: Any, connection: Any) -> None:
    mode = session.info.get("gtm_mcp")
    if not mode or connection.dialect.name != "postgresql":
        return
    if mode == "read":
        connection.exec_driver_sql("SET TRANSACTION READ ONLY")
    connection.exec_driver_sql(f"SET LOCAL statement_timeout = {int(settings.mcp_statement_timeout_ms)}")
    connection.exec_driver_sql("SET LOCAL lock_timeout = 5000")


@contextmanager
def db_session(write: bool = False) -> Iterator[Session]:
    """A session on Claude's own pool. Read sessions refuse to write."""
    engine()
    assert _sessions is not None
    db = _sessions()
    db.info["gtm_mcp"] = "write" if write else "read"
    try:
        yield db
        if write:
            db.commit()
    except Exception:
        db.rollback()
        raise
    finally:
        db.close()


# ── Slots ─────────────────────────────────────────────────────────────────────

_limiters: dict[int, tuple[anyio.CapacityLimiter, anyio.CapacityLimiter]] = {}


def _limiters_for_loop() -> tuple[anyio.CapacityLimiter, anyio.CapacityLimiter]:
    loop = id(asyncio.get_running_loop())
    if loop not in _limiters:
        n = max(1, settings.mcp_max_concurrent_calls)
        # slots: who may run. threads: the threads they run in, never shared with FastAPI's own
        # thread pool (the dashboard's routes and dependencies), so neither can starve the other.
        _limiters[loop] = (anyio.CapacityLimiter(n), anyio.CapacityLimiter(n))
    return _limiters[loop]


def running_now() -> int:
    """Calls running on this worker's loop (for tests and logs)."""
    try:
        slots, _ = _limiters_for_loop()
    except RuntimeError:
        return 0
    return int(slots.borrowed_tokens)


async def in_slot(fn: Callable[[], T]) -> T:
    """Runs fn in a worker thread once a slot is free, with the caller's context (the hub member)."""
    slots, threads = _limiters_for_loop()
    try:
        with anyio.fail_after(settings.mcp_queue_seconds):
            await slots.acquire()
    except TimeoutError:
        raise Busy() from None
    try:
        return await anyio.to_thread.run_sync(contextvars.copy_context().run, fn, limiter=threads)
    finally:
        slots.release()


def bind(fn: Callable[..., T], *args: Any, **kwargs: Any) -> Callable[[], T]:
    return functools.partial(fn, *args, **kwargs)
