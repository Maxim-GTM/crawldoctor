"""Advisory locks through a transaction-mode pooler (app/background/locks.py). No Postgres needed.

FakePooler models what production has: PgBouncer in transaction mode in front of Postgres. A
client gets a server backend when its transaction starts and gives it back when the transaction
ends; transaction-level advisory locks belong to the backend's open transaction.
"""
from types import SimpleNamespace

import pytest
from sqlalchemy import create_engine

from app.background import locks
from app.background.locks import NO_LOCK, release_advisory_lock, try_advisory_lock


class FakePooler:
    def __init__(self, backends=3):
        self.dialect = SimpleNamespace(name="postgresql")
        self.free = list(range(backends))
        self.xact_locks = {}  # key -> backend whose open transaction holds it
        self.clients = []

    def connect(self):
        client = FakeClient(self)
        self.clients.append(client)
        return client


class FakeClient:
    def __init__(self, pooler):
        self.pooler = pooler
        self.backend = None
        self.closed = False
        self.commits = 0
        self.settings = {}
        self.fail_on_rollback = False

    def execute(self, stmt, params=None):
        assert not self.closed
        if self.backend is None:  # transaction starts: borrow a backend
            self.backend = self.pooler.free.pop(0)
        sql = str(stmt)
        params = params or {}
        if "set_config" in sql:
            assert "true" in sql  # transaction-local
            self.settings["idle_in_transaction_session_timeout"] = params["ms"]
            return SimpleNamespace(scalar=lambda: params["ms"])
        if "pg_try_advisory_xact_lock" in sql:
            holder = self.pooler.xact_locks.get(params["key"])
            ok = holder is None or holder == self.backend
            if ok:
                self.pooler.xact_locks[params["key"]] = self.backend
            return SimpleNamespace(scalar=lambda: ok)
        return SimpleNamespace(scalar=lambda: None)

    def _end(self):
        if self.backend is None:
            return
        for key, backend in list(self.pooler.xact_locks.items()):
            if backend == self.backend:
                del self.pooler.xact_locks[key]
        self.pooler.free.append(self.backend)  # back to the pool, for any client
        self.backend = None

    def commit(self):
        self.commits += 1
        self._end()

    def rollback(self):
        if self.fail_on_rollback:
            self._end()  # the server ended it: the connection was dropped
            raise ConnectionError("server closed the connection unexpectedly")
        self._end()

    def close(self):
        self._end()
        self.closed = True


def _other_clients_run_transactions(pooler, n=10):
    for _ in range(n):
        c = pooler.connect()
        c.execute("SELECT 1")
        c.commit()
        c.close()


def test_lock_holds_while_other_clients_use_the_pool():
    pooler = FakePooler()
    lock = try_advisory_lock(pooler, 4147118971)
    assert lock is not None

    _other_clients_run_transactions(pooler)
    assert try_advisory_lock(pooler, 4147118971) is None  # another worker
    assert lock.commits == 0  # its transaction never ended

    release_advisory_lock(lock)
    assert lock.closed and pooler.xact_locks == {}
    assert try_advisory_lock(pooler, 4147118971) is not None


def test_lock_not_acquired_gives_its_connection_back():
    pooler = FakePooler(backends=2)
    held = try_advisory_lock(pooler, 7)

    assert try_advisory_lock(pooler, 7) is None
    loser = pooler.clients[-1]
    assert loser.closed and loser.backend is None
    assert pooler.free == [1]  # only the holder's backend is out
    release_advisory_lock(held)


def test_other_keys_are_independent():
    pooler = FakePooler()
    a = try_advisory_lock(pooler, 1)
    b = try_advisory_lock(pooler, 2)
    assert a is not None and b is not None
    release_advisory_lock(a)
    release_advisory_lock(b)


def test_lock_transaction_outlasts_the_idle_transaction_timeout():
    # Production ends transactions idle for 5 minutes; an IP enrichment batch can take longer.
    pooler = FakePooler()
    lock = try_advisory_lock(pooler, 7)
    assert lock.settings["idle_in_transaction_session_timeout"] == str(30 * 60 * 1000)
    assert locks.LOCK_IDLE_TIMEOUT_MS > 5 * 60 * 1000
    release_advisory_lock(lock)


def test_release_survives_a_dropped_connection():
    pooler = FakePooler()
    lock = try_advisory_lock(pooler, 7)
    lock.fail_on_rollback = True

    release_advisory_lock(lock)  # does not raise

    assert lock.closed
    assert try_advisory_lock(pooler, 7) is not None


def test_failed_lock_query_closes_the_connection():
    pooler = FakePooler()

    def boom(stmt, params=None):
        raise RuntimeError("network")

    pooler.connect = lambda: SimpleNamespace(execute=boom, close=lambda: closed.append(True))
    closed = []
    with pytest.raises(RuntimeError):
        try_advisory_lock(pooler, 7)
    assert closed == [True]


def test_databases_without_advisory_locks_get_a_stand_in():
    engine = create_engine("sqlite://")
    lock = try_advisory_lock(engine, 7)
    assert lock is NO_LOCK
    release_advisory_lock(lock)
    release_advisory_lock(None)
    engine.dispose()
