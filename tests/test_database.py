"""Database: queries, mapping and transactions against a real server."""

from __future__ import annotations

import dataclasses
import datetime as dt
import ipaddress
import logging
import sys
import threading
from typing import Any

import psycopg
import pytest

import poseidon
from conftest import SCHEMA
from poseidon import (
    Database,
    IsolationLevel,
    MappingError,
    MultipleResultsError,
    NoResultError,
    Queries,
    Rollback,
    UniqueViolation,
)

pytestmark = pytest.mark.db


@dataclasses.dataclass(frozen=True)
class Computer:
    name: str
    ip: ipaddress.IPv4Address
    infos: dict[str, Any] | None = None


@dataclasses.dataclass(frozen=True)
class Manager:
    username: str
    birth: dt.datetime
    is_admin: bool


COMPUTERS = "SELECT name, ip, additional_infos AS infos FROM computer"


# -- fetching -------------------------------------------------------------------


def test_fetch_all(db: Database) -> None:
    computers = db.fetch_all(
        Computer, COMPUTERS + " WHERE public = %s ORDER BY computer_id", [True]
    )
    assert [c.name for c in computers] == ["ci", "front1", "front2"]
    assert computers[0].ip == ipaddress.IPv4Address("192.168.0.8")
    assert computers[2].infos == {"mode": "degraded"}


def test_fetch_all_named_params_and_empty(db: Database) -> None:
    assert db.fetch_all(Computer, COMPUTERS + " WHERE name = %(name)s", {"name": "x"}) == []


def test_fetch_one(db: Database) -> None:
    manager = db.fetch_one(
        Manager, "SELECT username, birth, is_admin FROM manager WHERE user_id = %s", [1]
    )
    assert manager.username == "tadmin"
    assert manager.birth == dt.datetime(2012, 12, 24, 12, 22, 22, tzinfo=dt.UTC)
    assert manager.is_admin is True


def test_fetch_one_errors(db: Database) -> None:
    with pytest.raises(NoResultError, match="exactly one"):
        db.fetch_one(Computer, COMPUTERS + " WHERE false")
    with pytest.raises(MultipleResultsError):
        db.fetch_one(Computer, COMPUTERS)


def test_fetch_optional(db: Database) -> None:
    assert db.fetch_optional(Computer, COMPUTERS + " WHERE false") is None
    found = db.fetch_optional(Computer, COMPUTERS + " WHERE name = %s", ["ci"])
    assert found is not None
    assert found.name == "ci"
    with pytest.raises(MultipleResultsError, match="at most one"):
        db.fetch_optional(Computer, COMPUTERS)


def test_fetch_value(db: Database) -> None:
    assert db.fetch_value("SELECT count(*) FROM computer") == 7
    assert db.fetch_value("SELECT NULL::int") is None
    with pytest.raises(MappingError, match="2 columns"):
        db.fetch_value("SELECT 1, 2")
    with pytest.raises(NoResultError):
        db.fetch_value("SELECT 1 WHERE false")
    with pytest.raises(MappingError, match="does not return rows"):
        db.fetch_value("SET LOCAL timezone = 'UTC'")


def test_scalars_dicts_and_tuples(db: Database) -> None:
    assert db.fetch_all(str, "SELECT name FROM computer WHERE computer_id < 3 ORDER BY 1") == [
        "desktop",
        "laptop",
    ]
    assert db.fetch_one(dict, "SELECT 1 AS a, 'x' AS b") == {"a": 1, "b": "x"}
    assert db.fetch_one(tuple, "SELECT 1, 2") == (1, 2)


def test_mapping_checked_even_without_rows(db: Database) -> None:
    # Like Pymm's projections: a query drifting away from the type is an error,
    # even when it returns nothing.
    with pytest.raises(MappingError, match="unexpected column"):
        db.fetch_all(Computer, "SELECT computer_id, name, ip FROM computer WHERE false")


def test_named_queries(db: Database) -> None:
    queries = Queries.from_string(
        "-- name: by_name\nSELECT name, ip FROM computer WHERE name = %(name)s",
        origin="inline.sql",
    )
    assert db.fetch_one(Computer, queries.by_name, {"name": "ci"}).name == "ci"
    with pytest.raises(NoResultError, match=r"query 'by_name' \(inline.sql:1\)"):
        db.fetch_one(Computer, queries.by_name, {"name": "nope"})


def test_composed_sql(db: Database) -> None:
    query = psycopg.sql.SQL("SELECT count(*) FROM {}").format(psycopg.sql.Identifier("computer"))
    assert db.fetch_value(query) == 7


@pytest.mark.skipif(sys.version_info < (3, 14), reason="t-strings need Python 3.14")
def test_template_strings(db: Database) -> None:  # pragma: no cover - 3.14 only
    name = "ci'; DROP TABLE computer; --"  # noqa: F841 - used by the t-string
    template = eval('t"SELECT count(*) FROM computer WHERE name = {name}"')
    assert db.fetch_value(template) == 0
    with pytest.raises(TypeError, match="no separate params"):
        db.fetch_value(template, [1])


def test_invalid_query_type(db: Database) -> None:
    with pytest.raises(TypeError, match="query must be"):
        db.fetch_value(42)  # type: ignore[arg-type]


# -- writing --------------------------------------------------------------------


def test_execute_returns_rowcount(db: Database, table: str) -> None:
    assert db.execute(f"INSERT INTO {table} (value) VALUES ('a'), ('b')") == 2
    assert db.execute(f"UPDATE {table} SET n = n + 1") == 2
    assert db.execute(f"DELETE FROM {table} WHERE value = %s", ["zzz"]) == 0


def test_execute_many(db: Database, table: str) -> None:
    rows = [(f"v{i}", i) for i in range(50)]
    assert db.execute_many(f"INSERT INTO {table} (value, n) VALUES (%s, %s)", rows) == 50
    assert db.fetch_value(f"SELECT sum(n) FROM {table}") == sum(range(50))


def test_execute_many_is_atomic(db: Database, table: str) -> None:
    rows = [("a",), ("b",), ("a",)]
    with pytest.raises(UniqueViolation):
        db.execute_many(f"INSERT INTO {table} (value) VALUES (%s)", rows)
    assert db.fetch_value(f"SELECT count(*) FROM {table}") == 0


def test_copy_records(db: Database, table: str) -> None:
    records = ((f"v{i}", i) for i in range(1000))  # a generator: streamed, not retried
    assert db.copy_records(table, records, columns=["value", "n"]) == 1000
    assert db.copy_records((SCHEMA, table), [("w", 1)], columns=("value", "n")) == 1
    assert db.fetch_value(f"SELECT count(*) FROM {table}") == 1001


def test_errors_are_translated(db: Database, table: str) -> None:
    db.execute(f"INSERT INTO {table} (value) VALUES ('dup')")
    with pytest.raises(UniqueViolation) as info:
        db.execute(f"INSERT INTO {table} (value) VALUES ('dup')")
    error = info.value
    assert error.sqlstate == "23505"
    assert error.diag.constraint_name == f"{table}_value_key"
    assert error.diag.table_name == table
    assert isinstance(error.__cause__, psycopg.errors.UniqueViolation)
    with pytest.raises(poseidon.UndefinedTable):
        db.execute("SELECT * FROM does_not_exist")
    with pytest.raises(poseidon.SQLSyntaxError):
        db.execute("SELEC 1")


def test_custom_error_codes(db: Database) -> None:
    @poseidon.register_error("P1003")
    class JWTInvalid(poseidon.DatabaseError):
        pass

    with pytest.raises(JWTInvalid) as info:
        db.execute("DO $$ BEGIN RAISE EXCEPTION 'bad token' USING ERRCODE = 'P1003'; END $$")
    assert info.value.diag.message_primary == "bad token"


# -- streaming ------------------------------------------------------------------


def test_stream(db: Database) -> None:
    query = "SELECT g AS n FROM generate_series(1, 2500) AS g"
    total = sum(db.stream(int, query, chunk_size=100))
    assert total == sum(range(1, 2501))


def test_stream_stopped_early_releases_connection(db: Database) -> None:
    small = Database(db._config.conninfo, max_size=1, timeout=2)
    try:
        with small.stream(int, "SELECT generate_series(1, 1000000)") as rows:
            assert next(rows) == 1
        # The single connection is usable again: the query was cancelled.
        assert small.fetch_value("SELECT 42") == 42
    finally:
        small.close()


def test_stream_checks_mapping(db: Database) -> None:
    with pytest.raises(MappingError):
        list(db.stream(Computer, "SELECT 1 AS other"))


# -- transactions ---------------------------------------------------------------


def test_transaction_commit(db: Database, table: str) -> None:
    with db.transaction() as tx:
        tx.execute(f"INSERT INTO {table} (value) VALUES ('a')")
        assert tx.fetch_value(f"SELECT count(*) FROM {table}") == 1
    assert db.fetch_value(f"SELECT count(*) FROM {table}") == 1
    assert not tx.active


def test_transaction_rollback_on_error(db: Database, table: str) -> None:
    with pytest.raises(ZeroDivisionError), db.transaction() as tx:
        tx.execute(f"INSERT INTO {table} (value) VALUES ('a')")
        _ = 1 / 0
    assert db.fetch_value(f"SELECT count(*) FROM {table}") == 0


def test_transaction_explicit_rollback(db: Database, table: str) -> None:
    with db.transaction() as tx:
        tx.execute(f"INSERT INTO {table} (value) VALUES ('a')")
        raise Rollback
    assert db.fetch_value(f"SELECT count(*) FROM {table}") == 0


def test_transaction_force_rollback(db: Database, table: str) -> None:
    with db.transaction(force_rollback=True) as tx:
        tx.execute(f"INSERT INTO {table} (value) VALUES ('a')")
    assert db.fetch_value(f"SELECT count(*) FROM {table}") == 0


def test_savepoints(db: Database, table: str) -> None:
    with db.transaction() as tx:
        tx.execute(f"INSERT INTO {table} (value) VALUES ('kept')")
        with pytest.raises(UniqueViolation), tx.savepoint():
            tx.execute(f"INSERT INTO {table} (value) VALUES ('lost')")
            tx.execute(f"INSERT INTO {table} (value) VALUES ('kept')")
        tx.execute(f"INSERT INTO {table} (value) VALUES ('also kept')")
    values = db.fetch_all(str, f"SELECT value FROM {table} ORDER BY id")
    assert values == ["kept", "also kept"]


def test_transaction_options(db: Database, table: str) -> None:
    with db.transaction(isolation="serializable", read_only=True) as tx:
        assert tx.fetch_value("SHOW transaction_isolation") == "serializable"
        assert tx.fetch_value("SHOW transaction_read_only") == "on"
        with pytest.raises(poseidon.DatabaseError, match="read-only"):
            tx.execute(f"INSERT INTO {table} (value) VALUES ('a')")
    # The connection went back to the pool with its defaults restored.
    with db.transaction() as tx:
        assert tx.fetch_value("SHOW transaction_isolation") == "read committed"
        assert tx.fetch_value("SHOW transaction_read_only") == "off"
    with db.transaction(isolation=IsolationLevel.REPEATABLE_READ) as tx:
        assert tx.fetch_value("SHOW transaction_isolation") == "repeatable read"


def test_finished_transaction_cannot_be_used(db: Database) -> None:
    with db.transaction() as tx:
        pass
    with pytest.raises(poseidon.InterfaceError, match="finished"):
        tx.fetch_value("SELECT 1")


def test_stream_inside_transaction(db: Database) -> None:
    with db.transaction() as tx:
        rows = tx.stream(int, "SELECT generate_series(1, 10)")
        assert next(rows) == 1
        with pytest.raises(poseidon.InterfaceError, match="stream is still open"):
            tx.fetch_value("SELECT 1")
        assert sum(rows) == sum(range(2, 11))
        assert tx.fetch_value("SELECT 1") == 1


def test_raw_psycopg_connection(db: Database) -> None:
    with db.connection() as conn:
        assert conn.autocommit
        assert conn.execute("SELECT 1").fetchone() == (1,)
    with db.transaction() as tx:
        assert tx.connection.info.transaction_status == psycopg.pq.TransactionStatus.INTRANS


def test_run_transaction_returns_value(db: Database, table: str) -> None:
    def insert(tx: poseidon.Transaction) -> int:
        tx.execute(f"INSERT INTO {table} (value) VALUES ('a')")
        return tx.fetch_value(f"SELECT count(*) FROM {table}")

    assert db.run_transaction(insert) == 1


def test_run_transaction_rejects_coroutines(db: Database) -> None:
    async def fn(tx: Any) -> None:
        pass

    with pytest.raises(TypeError, match="AsyncDatabase"):
        db.run_transaction(fn)  # type: ignore[arg-type]


# -- configuration and lifecycle ------------------------------------------------


def test_settings_are_applied(dsn: str) -> None:
    with Database(
        dsn,
        statement_timeout=12,
        lock_timeout=3,
        idle_in_transaction_timeout=60,
        settings={"timezone": "Europe/Paris", "application_name": "custom"},
        max_size=1,
    ) as db:
        assert db.fetch_value("SHOW statement_timeout") == "12s"
        assert db.fetch_value("SHOW lock_timeout") == "3s"
        assert db.fetch_value("SHOW idle_in_transaction_session_timeout") == "1min"
        assert db.fetch_value("SHOW timezone") == "Europe/Paris"
        assert db.fetch_value("SHOW application_name") == "custom"


def test_default_application_name(db: Database) -> None:
    assert db.fetch_value("SHOW application_name") == "poseidon"


def test_configure_hook(dsn: str) -> None:
    seen: list[int] = []

    def configure(conn: psycopg.Connection[Any]) -> None:
        seen.append(conn.info.backend_pid)

    with Database(dsn, configure=configure, max_size=1) as db:
        pid = db.fetch_value("SELECT pg_backend_pid()")
    assert seen == [pid]


def test_password_provider(dsn: str) -> None:
    params = psycopg.conninfo.conninfo_to_dict(dsn)
    password = params.pop("password", None)
    calls: list[int] = []

    def provider() -> str:
        calls.append(1)
        return str(password or "")

    with Database(psycopg.conninfo.make_conninfo("", **params), password=provider) as db:
        assert db.fetch_value("SELECT 1") == 1
    assert calls


def test_lifecycle(dsn: str) -> None:
    db = Database(dsn)
    assert "not opened" in repr(db)
    db.open(wait=True, timeout=5)
    assert "(open)" in repr(db)
    assert db.ping() > 0
    assert db.stats()["pool_size"] >= 1
    db.close()
    db.close()  # idempotent
    assert db.closed
    with pytest.raises(poseidon.InterfaceError, match="closed"):
        db.fetch_value("SELECT 1")


def test_threads_share_a_database(db: Database) -> None:
    results: list[int] = []

    def work(i: int) -> None:
        results.append(db.fetch_value("SELECT %s::int FROM pg_sleep(0.01)", [i]))

    threads = [threading.Thread(target=work, args=(i,)) for i in range(20)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert sorted(results) == list(range(20))


def test_debug_logging(db: Database, caplog: pytest.LogCaptureFixture) -> None:
    with caplog.at_level(logging.DEBUG, logger="poseidon"):
        db.fetch_value("SELECT 1")
    assert any("'SELECT 1' ran in" in r.getMessage() for r in caplog.records)


def test_row_factory_with_raw_psycopg(db: Database) -> None:
    with db.connection() as conn, conn.cursor(row_factory=poseidon.row_factory(Computer)) as cur:
        cur.execute(COMPUTERS + " WHERE name = 'ci'")
        assert cur.fetchone() == Computer("ci", ipaddress.IPv4Address("192.168.0.8"))
