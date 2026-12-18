"""Resilience: broken connections, retries, timeouts, failover, server restarts.

These tests kill connections on purpose. The server restart test runs only
when ``POSEIDON_TEST_RESTART_CMD`` holds a shell command restarting the test
server (CI sets it to ``docker restart <container>``).
"""

from __future__ import annotations

import logging
import os
import subprocess
import time
from typing import Any

import psycopg
import pytest
from psycopg.conninfo import conninfo_to_dict, make_conninfo

import poseidon
from conftest import SCHEMA
from poseidon import (
    AsyncDatabase,
    AsyncTransaction,
    ConnectionFailure,
    Database,
    RetryPolicy,
    SerializationFailure,
    Transaction,
    TransactionOutcomeUnknown,
)

pytestmark = [pytest.mark.db, pytest.mark.chaos]

FAST_RETRY = RetryPolicy(attempts=3, initial_delay=0.01, max_delay=0.05)


def terminate(admin: psycopg.Connection, pid: int) -> None:
    assert admin.execute("SELECT pg_terminate_backend(%s)", [pid]).fetchone() == (True,)
    # Wait until the backend is gone, so the client sees a dead socket.
    for _ in range(100):
        alive = admin.execute("SELECT 1 FROM pg_stat_activity WHERE pid = %s", [pid]).fetchone()
        if not alive:
            return
        time.sleep(0.01)


def single_connection_db(dsn: str, **kwargs: Any) -> Database:
    kwargs.setdefault("retry", FAST_RETRY)
    kwargs.setdefault("timeout", 5)
    return Database(dsn, min_size=1, max_size=1, settings={"search_path": SCHEMA}, **kwargs)


# -- broken connections -----------------------------------------------------------


def test_pool_replaces_a_killed_connection(dsn: str, admin: psycopg.Connection) -> None:
    with single_connection_db(dsn) as db:
        pid = db.fetch_value("SELECT pg_backend_pid()")
        terminate(admin, pid)
        # The pool checks the connection before handing it out: the dead one
        # is replaced transparently and the query succeeds.
        new_pid = db.fetch_value("SELECT pg_backend_pid()")
        assert new_pid != pid
        assert db.stats().get("connections_lost", 0) >= 1


def test_without_check_a_killed_connection_fails_once(dsn: str, admin: psycopg.Connection) -> None:
    with single_connection_db(dsn, check_connections=False) as db:
        terminate(admin, db.fetch_value("SELECT pg_backend_pid()"))
        # A single statement may have been applied before the connection
        # broke: it is not retried by default...
        with pytest.raises(ConnectionFailure):
            db.fetch_value("SELECT 1")
        # ...and the pool has already replaced the broken connection.
        assert db.fetch_value("SELECT 1") == 1


def test_idempotent_statements_can_be_retried(dsn: str, admin: psycopg.Connection) -> None:
    policy = RetryPolicy(attempts=2, initial_delay=0.01, retry_on_connection_lost=True)
    with single_connection_db(dsn, check_connections=False, retry=policy) as db:
        terminate(admin, db.fetch_value("SELECT pg_backend_pid()"))
        assert db.fetch_value("SELECT 1") == 1


def test_run_transaction_retries_lost_connection(
    dsn: str, admin: psycopg.Connection, table: str
) -> None:
    attempts: list[int] = []

    def work(tx: Transaction) -> int:
        attempts.append(1)
        tx.execute(f"INSERT INTO {table} (value) VALUES ('a')")
        if len(attempts) == 1:
            terminate(admin, tx.connection.info.backend_pid)
        tx.execute(f"INSERT INTO {table} (value) VALUES ('b')")
        return tx.fetch_value(f"SELECT count(*) FROM {table}")

    with single_connection_db(dsn) as db:
        assert db.run_transaction(work) == 2
    assert len(attempts) == 2
    assert admin.execute(f"SELECT count(*) FROM {table}").fetchone() == (2,)


def test_lost_commit_is_reported_not_retried(
    dsn: str, admin: psycopg.Connection, table: str
) -> None:
    attempts: list[int] = []

    def work(tx: Transaction) -> None:
        attempts.append(1)
        tx.execute(f"INSERT INTO {table} (value) VALUES ('a')")
        # The body succeeds, then the connection dies right before COMMIT.
        terminate(admin, tx.connection.info.backend_pid)

    with single_connection_db(dsn) as db:
        with pytest.raises(TransactionOutcomeUnknown) as info:
            db.run_transaction(work)
        assert isinstance(info.value.__cause__, ConnectionFailure)
        assert len(attempts) == 1
        # The database is still usable.
        assert db.fetch_value("SELECT 1") == 1


# -- transient errors ---------------------------------------------------------------

RAISE = "DO $$ BEGIN RAISE EXCEPTION 'conflict' USING ERRCODE = %s; END $$"


def raise_sqlstate(sqlstate: str) -> str:
    return RAISE.replace("%s", f"'{sqlstate}'")


@pytest.mark.parametrize("sqlstate", ["40001", "40P01", "55P03"])
def test_run_transaction_retries_transient_errors(
    db: Database, table: str, sqlstate: str, caplog: pytest.LogCaptureFixture
) -> None:
    attempts: list[int] = []

    def work(tx: Transaction) -> int:
        attempts.append(1)
        tx.execute(f"INSERT INTO {table} (value) VALUES (%s)", [f"try {len(attempts)}"])
        if len(attempts) < 3:
            tx.execute(raise_sqlstate(sqlstate))
        return len(attempts)

    with caplog.at_level(logging.WARNING, logger="poseidon"):
        assert db.run_transaction(work, retry=FAST_RETRY) == 3
    # Only the last attempt was committed.
    assert db.fetch_all(str, f"SELECT value FROM {table}") == ["try 3"]
    assert sum("retrying" in r.getMessage() for r in caplog.records) == 2


def test_run_transaction_gives_up(db: Database) -> None:
    attempts: list[int] = []

    def work(tx: Transaction) -> None:
        attempts.append(1)
        tx.execute(raise_sqlstate("40001"))

    with pytest.raises(SerializationFailure):
        db.run_transaction(work, retry=FAST_RETRY)
    assert len(attempts) == 3
    attempts.clear()
    with pytest.raises(SerializationFailure):
        db.run_transaction(work, retry=None)
    assert len(attempts) == 1


def test_single_statements_retry_serialization_failures(dsn: str) -> None:
    with single_connection_db(dsn) as db:
        # Sequences ignore rollbacks: the function fails twice, then succeeds.
        db.execute("CREATE TEMPORARY SEQUENCE flaky_seq")
        db.execute(
            """
            CREATE FUNCTION pg_temp.flaky() RETURNS int LANGUAGE plpgsql AS $$
            BEGIN
                IF nextval('flaky_seq') < 3 THEN
                    RAISE EXCEPTION 'conflict' USING ERRCODE = '40001';
                END IF;
                RETURN 42;
            END $$
            """
        )
        assert db.fetch_value("SELECT pg_temp.flaky()") == 42


def test_real_serialization_conflict(dsn: str, table: str) -> None:
    """Two serializable transactions writing each other's read set."""
    with Database(dsn, settings={"search_path": SCHEMA}, max_size=2) as db:
        db.execute(f"INSERT INTO {table} (value, n) VALUES ('x', 0), ('y', 0)")
        with (
            pytest.raises(SerializationFailure),
            db.transaction(isolation="serializable") as t1,
        ):
            t1.fetch_value(f"SELECT sum(n) FROM {table}")
            with db.transaction(isolation="serializable") as t2:
                t2.fetch_value(f"SELECT sum(n) FROM {table}")
                t2.execute(f"UPDATE {table} SET n = 1 WHERE value = 'x'")
            t1.execute(f"UPDATE {table} SET n = 1 WHERE value = 'y'")


# -- timeouts -----------------------------------------------------------------------


def test_statement_timeout(dsn: str) -> None:
    with single_connection_db(dsn, statement_timeout=0.1) as db:
        with pytest.raises(poseidon.QueryCanceled, match="statement timeout"):
            db.execute("SELECT pg_sleep(2)")
        assert db.fetch_value("SELECT 1") == 1


def test_lock_timeout(dsn: str, admin: psycopg.Connection, table: str) -> None:
    with single_connection_db(dsn, lock_timeout=0.1, retry=None) as db, admin.transaction():
        admin.execute(f"LOCK TABLE {table}")
        with pytest.raises(poseidon.LockNotAvailable):
            db.execute(f"INSERT INTO {table} (value) VALUES ('a')")


def test_idle_in_transaction_timeout(dsn: str) -> None:
    with single_connection_db(dsn, idle_in_transaction_timeout=0.2) as db:
        # Recent psycopg versions report the server's SQLSTATE (25P03 ->
        # IdleInTransactionTimeout); older ones only see the socket closing.
        with pytest.raises(ConnectionFailure), db.transaction() as tx:
            tx.execute("SELECT 1")
            time.sleep(0.6)
            tx.execute("SELECT 1")
        assert db.fetch_value("SELECT 1") == 1


def test_pool_timeout_when_exhausted(dsn: str) -> None:
    with (
        Database(dsn, max_size=1, timeout=0.2) as db,
        db.transaction(),
        pytest.raises(poseidon.PoolTimeout, match=r"psycopg\.pool"),
    ):
        db.fetch_value("SELECT 1")


def test_unreachable_server_fails_fast(caplog: pytest.LogCaptureFixture) -> None:
    db = Database("host=127.0.0.1 port=1 dbname=x user=x", timeout=0.5, connect_timeout=2)
    try:
        start = time.monotonic()
        with pytest.raises(poseidon.PoolTimeout):
            db.fetch_value("SELECT 1")
        assert time.monotonic() - start < 3
        with pytest.raises(poseidon.PoolTimeout):
            db.open(wait=True, timeout=0.5)
        # The pool is not closed: it keeps trying in the background.
        assert not db.closed
        with pytest.raises(poseidon.PoolTimeout):
            db.open(wait=True, timeout=0.2)
    finally:
        db.close(timeout=0)


# -- failover -----------------------------------------------------------------------


def test_multi_host_failover(dsn: str) -> None:
    params = conninfo_to_dict(dsn)
    host = params.get("host", "localhost")
    port = str(params.get("port", 5432))
    params.update(host=f"127.0.0.1,{host}", port=f"1,{port}")
    with Database(make_conninfo("", **params), max_size=1) as db:
        # The first host refuses connections: libpq moves on to the next one.
        assert db.fetch_value("SELECT 1") == 1


# -- server restart -------------------------------------------------------------------


@pytest.mark.skipif(
    not os.environ.get("POSEIDON_TEST_RESTART_CMD"), reason="POSEIDON_TEST_RESTART_CMD not set"
)
def test_survives_server_restart(dsn: str) -> None:  # pragma: no cover - CI only
    with single_connection_db(dsn, timeout=30) as db:
        before = db.fetch_value("SELECT pg_postmaster_start_time()")
        subprocess.run(os.environ["POSEIDON_TEST_RESTART_CMD"], shell=True, check=True)
        # The dead connection is detected and replaced while the server
        # comes back: the request waits for it instead of failing.
        after = db.fetch_value("SELECT pg_postmaster_start_time()")
        assert after > before


# -- async flavour --------------------------------------------------------------------


async def test_async_pool_replaces_a_killed_connection(dsn: str, admin: psycopg.Connection) -> None:
    async with AsyncDatabase(dsn, min_size=1, max_size=1, timeout=5) as db:
        pid = await db.fetch_value("SELECT pg_backend_pid()")
        terminate(admin, pid)
        assert await db.fetch_value("SELECT pg_backend_pid()") != pid


async def test_async_run_transaction_retries(dsn: str, table: str) -> None:
    attempts: list[int] = []

    async def work(tx: AsyncTransaction) -> int:
        attempts.append(1)
        await tx.execute(f"INSERT INTO {table} (value) VALUES (%s)", [f"try {len(attempts)}"])
        if len(attempts) < 2:
            await tx.execute(raise_sqlstate("40P01"))
        return len(attempts)

    async with AsyncDatabase(dsn, settings={"search_path": SCHEMA}, retry=FAST_RETRY) as db:
        assert await db.run_transaction(work) == 2
        assert await db.fetch_all(str, f"SELECT value FROM {table}") == ["try 2"]


async def test_async_lost_commit(dsn: str, admin: psycopg.Connection, table: str) -> None:
    async def work(tx: AsyncTransaction) -> None:
        await tx.execute(f"INSERT INTO {table} (value) VALUES ('a')")
        terminate(admin, tx.connection.info.backend_pid)

    async with AsyncDatabase(dsn, settings={"search_path": SCHEMA}, max_size=1) as db:
        with pytest.raises(TransactionOutcomeUnknown):
            await db.run_transaction(work)
        assert await db.fetch_value("SELECT 1") == 1
