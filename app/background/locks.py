"""Advisory locks that hold through Neon's connection pooler.

Production connects through PgBouncer in transaction mode: a server connection belongs to a
client only while a transaction is open. A session-level pg_advisory_lock that is taken and
committed stays on whichever server connection ran it, and the pg_advisory_unlock can then run
on another one. The lock stays held on an idle pooled connection until PgBouncer happens to hand
that connection back, and every sweep that needs it is skipped meanwhile. On 2026-12-10 the
locks of sync_maxdar_leads and recompute_journey were held by idle pgbouncer backends between
sweeps, and a 5-minute sweep ran 4 minutes late.

So the lock here is transaction-level, and its transaction stays open on a connection of its
own until release: the pooler keeps that server connection with this client meanwhile, and the
rollback that ends the transaction releases the lock on it. If the worker dies, its connection
drops, the transaction aborts and the lock goes with it.
"""
from __future__ import annotations

from typing import Any, Optional

from sqlalchemy import text
from sqlalchemy.engine import Connection, Engine
import structlog

logger = structlog.get_logger()

# The lock's transaction sits idle while the work runs on other connections. Production ends
# idle transactions after 5 minutes (idle_in_transaction_session_timeout), shorter than an IP
# enrichment batch can take, so the lock's transaction allows this long. It also bounds how
# long a stuck worker can keep the lock.
LOCK_IDLE_TIMEOUT_MS = 30 * 60 * 1000

# Stands in for the lock on databases without advisory locks (SQLite in tests).
NO_LOCK: Any = object()


def try_advisory_lock(bind: Engine | Connection, key: int) -> Optional[Any]:
    """Take advisory lock `key` until release_advisory_lock; None if another worker holds it."""
    if bind.dialect.name != "postgresql":
        return NO_LOCK
    engine = bind.engine if isinstance(bind, Connection) else bind
    conn = engine.connect()
    try:
        conn.execute(
            text("SELECT set_config('idle_in_transaction_session_timeout', :ms, true)"),
            {"ms": str(LOCK_IDLE_TIMEOUT_MS)},
        )
        acquired = conn.execute(text("SELECT pg_try_advisory_xact_lock(:key)"), {"key": key}).scalar()
    except Exception:
        conn.close()
        raise
    if not acquired:
        conn.close()  # ends the transaction
        return None
    return conn  # transaction left open: it holds the lock


def release_advisory_lock(lock: Optional[Any]) -> None:
    """End the lock's transaction, which releases the lock. Never raises."""
    if lock is None or lock is NO_LOCK:
        return
    try:
        lock.rollback()
    except Exception as exc:
        # The connection is gone (idle timeout, network): its transaction, and the lock, ended with it.
        logger.warning("Advisory lock connection lost before release", error=str(exc))
    finally:
        try:
            lock.close()
        except Exception:
            pass
