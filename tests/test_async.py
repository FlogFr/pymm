"""AsyncDatabase: the same API as Database, for asyncio."""

from __future__ import annotations

import asyncio
import dataclasses
import ipaddress
from typing import Any

import psycopg
import pytest

import poseidon
from conftest import SCHEMA
from poseidon import (
    AsyncDatabase,
    AsyncTransaction,
    MappingError,
    MultipleResultsError,
    NoResultError,
    Rollback,
    UniqueViolation,
)

pytestmark = pytest.mark.db


@dataclasses.dataclass(frozen=True)
class Computer:
    name: str
    ip: ipaddress.IPv4Address


COMPUTERS = "SELECT name, ip FROM computer"


async def test_fetch_family(adb: AsyncDatabase) -> None:
    computers = await adb.fetch_all(Computer, COMPUTERS + " WHERE public ORDER BY computer_id")
    assert [c.name for c in computers] == ["ci", "front1", "front2"]
    one = await adb.fetch_one(Computer, COMPUTERS + " WHERE name = %s", ["ci"])
    assert one.ip == ipaddress.IPv4Address("192.168.0.8")
    assert await adb.fetch_optional(Computer, COMPUTERS + " WHERE false") is None
    assert await adb.fetch_value("SELECT count(*) FROM computer") == 7
    with pytest.raises(NoResultError):
        await adb.fetch_one(Computer, COMPUTERS + " WHERE false")
    with pytest.raises(MultipleResultsError):
        await adb.fetch_optional(Computer, COMPUTERS)
    with pytest.raises(MappingError):
        await adb.fetch_all(Computer, "SELECT 1 AS nope")
    with pytest.raises(MappingError, match="does not return rows"):
        await adb.fetch_value("SET LOCAL timezone = 'UTC'")


async def test_writes(adb: AsyncDatabase, table: str) -> None:
    assert await adb.execute(f"INSERT INTO {table} (value) VALUES ('a')") == 1
    rows = [(f"v{i}",) for i in range(20)]
    assert await adb.execute_many(f"INSERT INTO {table} (value) VALUES (%s)", rows) == 20
    with pytest.raises(UniqueViolation):
        await adb.execute_many(f"INSERT INTO {table} (value) VALUES (%s)", [("x",), ("a",)])
    assert await adb.copy_records(table, [("c1", 1), ("c2", 2)], columns=["value", "n"]) == 2
    assert await adb.fetch_value(f"SELECT count(*) FROM {table}") == 23


async def test_stream(adb: AsyncDatabase) -> None:
    total = 0
    async for n in adb.stream(int, "SELECT generate_series(1, 3000)", chunk_size=500):
        total += n
    assert total == sum(range(1, 3001))


async def test_stream_stopped_early(dsn: str) -> None:
    async with AsyncDatabase(dsn, max_size=1, timeout=2) as db:
        async with db.stream(int, "SELECT generate_series(1, 1000000)") as rows:
            async for n in rows:
                assert n == 1
                break
        assert await db.fetch_value("SELECT 42") == 42


async def test_transactions(adb: AsyncDatabase, table: str) -> None:
    async with adb.transaction() as tx:
        await tx.execute(f"INSERT INTO {table} (value) VALUES ('kept')")
        with pytest.raises(UniqueViolation):
            async with tx.savepoint():
                await tx.execute(f"INSERT INTO {table} (value) VALUES ('kept')")
    with pytest.raises(ZeroDivisionError):
        async with adb.transaction() as tx:
            await tx.execute(f"INSERT INTO {table} (value) VALUES ('lost')")
            _ = 1 / 0
    async with adb.transaction() as tx:
        await tx.execute(f"INSERT INTO {table} (value) VALUES ('rolled back')")
        raise Rollback
    assert await adb.fetch_all(str, f"SELECT value FROM {table}") == ["kept"]
    with pytest.raises(poseidon.InterfaceError, match="finished"):
        await tx.fetch_value("SELECT 1")


async def test_transaction_options(adb: AsyncDatabase) -> None:
    async with adb.transaction(isolation="repeatable read", read_only=True) as tx:
        assert await tx.fetch_value("SHOW transaction_isolation") == "repeatable read"
        assert await tx.fetch_value("SHOW transaction_read_only") == "on"
    async with adb.transaction() as tx:
        assert await tx.fetch_value("SHOW transaction_isolation") == "read committed"
        assert tx.connection.info.transaction_status == psycopg.pq.TransactionStatus.INTRANS


async def test_stream_inside_transaction(adb: AsyncDatabase) -> None:
    async with adb.transaction() as tx:
        rows = tx.stream(int, "SELECT generate_series(1, 5)")
        assert await rows.__anext__() == 1
        with pytest.raises(poseidon.InterfaceError, match="stream is still open"):
            await tx.fetch_value("SELECT 1")
        await rows.aclose()
        assert await tx.fetch_value("SELECT 1") == 1


async def test_run_transaction(adb: AsyncDatabase, table: str) -> None:
    async def work(tx: AsyncTransaction) -> int:
        await tx.execute(f"INSERT INTO {table} (value) VALUES ('a')")
        return await tx.fetch_value(f"SELECT count(*) FROM {table}")

    assert await adb.run_transaction(work) == 1

    def not_async(tx: AsyncTransaction) -> int:
        return 1

    with pytest.raises(TypeError, match="async function"):
        await adb.run_transaction(not_async)  # type: ignore[arg-type]


async def test_concurrency(dsn: str) -> None:
    async with AsyncDatabase(dsn, max_size=5) as db:
        results = await asyncio.gather(
            *(db.fetch_value("SELECT %s::int FROM pg_sleep(0.05)", [i]) for i in range(20))
        )
        assert sorted(results) == list(range(20))
        assert db.stats()["pool_max"] == 5


async def test_cancellation_releases_connection(dsn: str) -> None:
    async with AsyncDatabase(dsn, max_size=1, timeout=2) as db:
        task = asyncio.create_task(db.execute("SELECT pg_sleep(5)"))
        await asyncio.sleep(0.2)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert await db.fetch_value("SELECT 1") == 1


async def test_settings_and_configure(dsn: str) -> None:
    seen: list[Any] = []

    async def configure(conn: psycopg.AsyncConnection[Any]) -> None:
        seen.append(conn.info.backend_pid)

    async with AsyncDatabase(
        dsn, statement_timeout=5, settings={"search_path": SCHEMA}, configure=configure, max_size=1
    ) as db:
        assert await db.fetch_value("SHOW statement_timeout") == "5s"
        assert await db.fetch_value("SELECT pg_backend_pid()") == seen[0]
        async with db.connection() as conn:
            assert conn.autocommit


async def test_lifecycle(dsn: str) -> None:
    db = AsyncDatabase(dsn)
    assert await db.fetch_value("SELECT 1") == 1  # opened lazily
    assert await db.ping() > 0
    await db.open(wait=True)
    await db.close()
    await db.close()
    with pytest.raises(poseidon.InterfaceError, match="closed"):
        await db.fetch_value("SELECT 1")
