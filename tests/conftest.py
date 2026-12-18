"""Test configuration.

Tests marked ``db`` need a PostgreSQL server, given by ``POSEIDON_TEST_DSN``
(default: ``postgresql://postgres:postgres@localhost:5432/postgres``). They
are skipped when it cannot be reached, unless ``POSEIDON_TEST_REQUIRE_DB=1``
(set in CI) turns that into a failure. The role must be allowed to create a
schema and to terminate its own backends.
"""

from __future__ import annotations

import itertools
import os
from collections.abc import AsyncIterator, Iterator

import psycopg
import pytest

from poseidon import AsyncDatabase, Database

DSN = os.environ.get("POSEIDON_TEST_DSN", "postgresql://postgres:postgres@localhost:5432/postgres")
REQUIRE_DB = os.environ.get("POSEIDON_TEST_REQUIRE_DB") == "1"
SCHEMA = "poseidon_tests"

SCHEMA_SQL = f"""
DROP SCHEMA IF EXISTS {SCHEMA} CASCADE;
CREATE SCHEMA {SCHEMA};
SET search_path = {SCHEMA};

CREATE TABLE computer (
    computer_id bigint PRIMARY KEY,
    name text NOT NULL UNIQUE,
    ip inet NOT NULL,
    public boolean NOT NULL,
    additional_infos jsonb
);
INSERT INTO computer VALUES
    (1, 'desktop', '192.168.0.1', false, NULL),
    (2, 'laptop', '192.168.0.2', false, '{{"brand": "thinkpad"}}'),
    (3, 'ci', '192.168.0.8', true, NULL),
    (4, 'front1', '10.28.123.19', true, NULL),
    (5, 'front2', '10.28.123.9', true, '{{"mode": "degraded"}}'),
    (6, 'back1', '10.28.123.10', false, NULL),
    (7, 'back2', '192.168.0.6', false, NULL);

CREATE TABLE manager (
    user_id bigint PRIMARY KEY,
    username text NOT NULL UNIQUE,
    first_name text,
    last_name text,
    birth timestamptz,
    is_admin boolean NOT NULL DEFAULT false
);
INSERT INTO manager VALUES
    (1, 'tadmin', 'thibaut', 'claquetin', '2012-12-24 13:22:22+01', true),
    (2, 'simpleplan', 'simple', 'plan', '1989-12-12 13:22:22+01', false);
"""

_counter = itertools.count()


@pytest.fixture(scope="session")
def dsn() -> str:
    """The test server connection string, with the fixture schema loaded."""
    try:
        conn = psycopg.connect(DSN, connect_timeout=3, autocommit=True)
    except psycopg.OperationalError as exc:
        message = f"PostgreSQL is not reachable at POSEIDON_TEST_DSN: {exc}"
        if REQUIRE_DB:
            pytest.fail(message)
        pytest.skip(message)
    with conn:
        conn.execute(SCHEMA_SQL)
    return DSN


@pytest.fixture
def admin(dsn: str) -> Iterator[psycopg.Connection]:
    """A raw autocommit connection to inspect or sabotage the server."""
    with psycopg.connect(dsn, autocommit=True) as conn:
        conn.execute(f"SET search_path = {SCHEMA}")
        yield conn


@pytest.fixture
def server_version(admin: psycopg.Connection) -> int:
    return admin.info.server_version


@pytest.fixture
def db(dsn: str) -> Iterator[Database]:
    database = Database(dsn, settings={"search_path": SCHEMA}, max_size=4, timeout=5)
    yield database
    database.close()


@pytest.fixture
async def adb(dsn: str) -> AsyncIterator[AsyncDatabase]:
    database = AsyncDatabase(dsn, settings={"search_path": SCHEMA}, max_size=4, timeout=5)
    yield database
    await database.close()


@pytest.fixture
def table(admin: psycopg.Connection) -> Iterator[str]:
    """A fresh scratch table ``(id serial, value text unique, n int)``."""
    name = f"scratch_{os.getpid()}_{next(_counter)}"
    admin.execute(
        f"CREATE TABLE {name} (id serial PRIMARY KEY, value text UNIQUE, n int DEFAULT 0)"
    )
    yield name
    admin.execute(f"DROP TABLE IF EXISTS {name}")
