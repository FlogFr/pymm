"""Errors, retry policy, configuration helpers (no database needed)."""

from __future__ import annotations

import pickle
from pathlib import Path

import psycopg
import psycopg_pool
import pytest

import poseidon
from poseidon import (
    NO_RETRY,
    ConnectionFailure,
    DatabaseError,
    DeadlockDetected,
    IntegrityError,
    NamedQuery,
    Queries,
    QueryFileError,
    RetryPolicy,
    SerializationFailure,
    UniqueViolation,
    register_error,
)
from poseidon._common import (
    ConnectionConfig,
    TransactionOptions,
    describe_query,
    redact_conninfo,
)
from poseidon.errors import translate

# -- errors -------------------------------------------------------------------


def pg_error(sqlstate: str) -> psycopg.Error:
    cls = psycopg.errors.lookup(sqlstate)
    return cls(f"boom {sqlstate}")


@pytest.mark.parametrize(
    ("sqlstate", "expected"),
    [
        ("23505", poseidon.UniqueViolation),
        ("23503", poseidon.ForeignKeyViolation),
        ("23000", poseidon.IntegrityError),
        ("40001", poseidon.SerializationFailure),
        ("40P01", poseidon.DeadlockDetected),
        ("42P01", poseidon.UndefinedTable),
        ("42601", poseidon.SQLSyntaxError),
        ("22012", poseidon.DataError),
        ("57014", poseidon.QueryCanceled),
        ("57P01", poseidon.AdminShutdown),
        ("55P03", poseidon.LockNotAvailable),
        ("08006", poseidon.ConnectionFailure),
        ("25P02", poseidon.InFailedTransaction),
        ("P0001", poseidon.RaiseException),
        ("XX000", poseidon.InternalError),
    ],
)
def test_translate_by_sqlstate(sqlstate: str, expected: type[DatabaseError]) -> None:
    original = pg_error(sqlstate)
    translated = translate(original)
    assert type(translated) is expected
    assert isinstance(translated, DatabaseError)
    assert translated.sqlstate == sqlstate
    assert translated.__cause__ is original
    assert "boom" in str(translated)


def test_translate_without_sqlstate() -> None:
    assert type(translate(psycopg.OperationalError("server closed"))) is ConnectionFailure
    assert type(translate(psycopg.ProgrammingError("bad params"))) is poseidon.ProgrammingError
    assert type(translate(psycopg_pool.PoolTimeout("nope"))) is poseidon.PoolTimeout
    other = ValueError("not mine")
    assert translate(other) is other


def test_transient_flags() -> None:
    assert SerializationFailure.transient
    assert DeadlockDetected.transient
    assert ConnectionFailure.transient
    assert not poseidon.IdleInTransactionTimeout.transient
    assert not UniqueViolation.transient
    assert not poseidon.QueryCanceled.transient


def test_register_error() -> None:
    @register_error("P1002")
    class JWTMalformed(DatabaseError):
        pass

    @register_error("P2")
    class AppError(DatabaseError):
        pass

    assert type(translate(psycopg.errors.lookup("P0001")("x"))) is poseidon.RaiseException
    err = psycopg.DatabaseError("x")
    err.sqlstate = "P1002"  # type: ignore[misc]
    assert type(translate(err)) is JWTMalformed
    err.sqlstate = "P2001"  # type: ignore[misc]
    assert type(translate(err)) is AppError


def test_register_error_validation() -> None:
    with pytest.raises(ValueError, match="invalid SQLSTATE"):
        register_error("1234")
    with pytest.raises(TypeError):
        register_error("P9999")(ValueError)  # type: ignore[type-var]


def test_hierarchy() -> None:
    assert issubclass(UniqueViolation, IntegrityError)
    assert issubclass(poseidon.MappingError, TypeError)
    assert issubclass(poseidon.NoResultError, LookupError)
    assert issubclass(poseidon.PoolTimeout, TimeoutError)
    for name in poseidon.errors.__all__:
        obj = getattr(poseidon.errors, name)
        if isinstance(obj, type) and issubclass(obj, Exception):
            assert issubclass(obj, poseidon.PoseidonError), name


# -- retry policy ---------------------------------------------------------------


def test_retry_policy_decisions() -> None:
    policy = RetryPolicy(attempts=3)
    serialization = SerializationFailure("x", sqlstate="40001")
    lost = ConnectionFailure("x")
    unique = UniqueViolation("x", sqlstate="23505")

    assert policy.should_retry(serialization, 1, in_transaction=False)
    assert policy.should_retry(serialization, 2, in_transaction=False)
    assert not policy.should_retry(serialization, 3, in_transaction=False)
    assert not policy.should_retry(unique, 1, in_transaction=True)
    assert not policy.should_retry(ValueError(), 1, in_transaction=True)
    # A lost connection is ambiguous for a single statement...
    assert not policy.should_retry(lost, 1, in_transaction=False)
    # ...but safe for a transaction body (it was not committed)...
    assert policy.should_retry(lost, 1, in_transaction=True)
    # ...or when the statements are declared idempotent.
    idempotent = RetryPolicy(retry_on_connection_lost=True)
    assert idempotent.should_retry(lost, 1, in_transaction=False)
    assert not NO_RETRY.should_retry(serialization, 1, in_transaction=True)


def test_retry_policy_delays() -> None:
    policy = RetryPolicy(initial_delay=0.1, max_delay=0.3, multiplier=2, jitter=False)
    assert [policy.delay(n) for n in (1, 2, 3, 4)] == [0.1, 0.2, 0.3, 0.3]
    jittered = RetryPolicy(initial_delay=0.1, max_delay=1)
    assert all(0 <= jittered.delay(2) <= 0.2 for _ in range(100))


@pytest.mark.parametrize("kwargs", [{"attempts": 0}, {"initial_delay": -1}, {"multiplier": 0.5}])
def test_retry_policy_validation(kwargs: dict[str, float]) -> None:
    with pytest.raises(ValueError):  # noqa: PT011
        RetryPolicy(**kwargs)  # type: ignore[arg-type]


# -- configuration ----------------------------------------------------------------


def build_config(conninfo: str = "", **overrides: object) -> ConnectionConfig:
    options: dict[str, object] = {
        "connect_timeout": 10.0,
        "application_name": "poseidon",
        "prepare_threshold": 5,
        "statement_timeout": None,
        "lock_timeout": None,
        "idle_in_transaction_timeout": None,
        "settings": None,
        "password": None,
        "connect_kwargs": None,
    }
    options.update(overrides)
    return ConnectionConfig.build(conninfo, **options)  # type: ignore[arg-type]


def test_connection_config_defaults(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("PGAPPNAME", raising=False)
    config = build_config("dbname=app")
    assert config.connect_kwargs == {
        "autocommit": True,
        "prepare_threshold": 5,
        "connect_timeout": 10,
        "application_name": "poseidon",
    }
    assert config.settings_statement() is None


def test_connection_config_respects_conninfo(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("PGAPPNAME", raising=False)
    config = build_config("dbname=app application_name=mine connect_timeout=3")
    assert "application_name" not in config.connect_kwargs
    assert "connect_timeout" not in config.connect_kwargs
    monkeypatch.setenv("PGAPPNAME", "from-env")
    assert "application_name" not in build_config("dbname=app").connect_kwargs


def test_connection_config_settings() -> None:
    config = build_config(
        statement_timeout=1.5,
        idle_in_transaction_timeout=60,
        settings={"search_path": "app", "jit": False},
    )
    statement = config.settings_statement()
    assert statement is not None
    query, params = statement
    assert query.count("set_config") == 4
    assert params == [
        "statement_timeout",
        "1500",
        "idle_in_transaction_session_timeout",
        "60000",
        "search_path",
        "app",
        "jit",
        "off",
    ]
    with pytest.raises(ValueError, match="invalid setting"):
        build_config(settings={"bad name; DROP": "x"})
    with pytest.raises(ValueError, match="positive"):
        build_config(statement_timeout=-1)
    with pytest.raises(ValueError, match="autocommit"):
        build_config(connect_kwargs={"autocommit": False})


def test_connection_config_password_provider() -> None:
    calls = iter(["t1", "t2"])
    kwargs = build_config(password=lambda: next(calls)).pool_kwargs()
    assert callable(kwargs)
    assert kwargs()["password"] == "t1"
    assert kwargs()["password"] == "t2"
    static = build_config(password="secret").pool_kwargs()
    assert isinstance(static, dict)
    assert static["password"] == "secret"


def test_invalid_conninfo() -> None:
    with pytest.raises(poseidon.InterfaceError, match="invalid connection string"):
        build_config("this is = not valid =")


def test_redact_conninfo() -> None:
    assert "s3cret" not in redact_conninfo("postgresql://bob:s3cret@db.example/app")
    assert "***" in redact_conninfo("host=db password=s3cret dbname=app")
    assert redact_conninfo("") == ""
    db = poseidon.Database("postgresql://bob:s3cret@db.example/app", name="main")
    assert "s3cret" not in repr(db)
    assert "main" in repr(db)
    assert "not opened" in repr(db)


def test_isolation_parsing() -> None:
    build = TransactionOptions.build
    assert build("serializable", None, None).isolation is poseidon.IsolationLevel.SERIALIZABLE
    assert build("REPEATABLE_READ", None, None).isolation is poseidon.IsolationLevel.REPEATABLE_READ
    assert build(None, None, None).is_default
    with pytest.raises(ValueError, match="unknown isolation"):
        build("snapshot", None, None)


def test_describe_query() -> None:
    assert describe_query("SELECT\n  1") == "'SELECT 1'"
    assert describe_query("x" * 500).endswith("...'")
    named = NamedQuery("SELECT 1", name="one", source="q.sql:3")
    assert describe_query(named) == "query 'one' (q.sql:3)"


def test_database_argument_validation() -> None:
    with pytest.raises(ValueError, match="min_size"):
        poseidon.Database(min_size=5, max_size=2)
    with pytest.raises(TypeError, match="RetryPolicy"):
        poseidon.Database(retry=3)  # type: ignore[arg-type]
    with pytest.raises(TypeError, match="async function"):
        poseidon.AsyncDatabase(configure=lambda conn: None)  # type: ignore[arg-type,return-value]


# -- named queries ------------------------------------------------------------------

QUERIES = """\
-- Computers queries
-- name: by_visibility
-- Computers, filtered on their public flag.
-- Second line of documentation.
SELECT name, ip
FROM computer
WHERE public = %(public)s;

-- name: by_ip
SELECT name, ip FROM computer WHERE ip = %s;
"""


def test_queries_from_string() -> None:
    queries = Queries.from_string(QUERIES, origin="computers.sql")
    assert list(queries) == ["by_visibility", "by_ip"]
    query = queries.by_visibility
    assert isinstance(query, str)
    assert query.startswith("SELECT name, ip\nFROM computer")
    assert query.doc == "Computers, filtered on their public flag.\nSecond line of documentation."
    assert query.source == "computers.sql:2"
    assert queries["by_ip"] == "SELECT name, ip FROM computer WHERE ip = %s;"
    assert "by_ip" in dir(queries)
    with pytest.raises(AttributeError, match="no query named"):
        _ = queries.missing


def test_queries_single_file_and_directory(tmp_path: Path) -> None:
    (tmp_path / "computers.sql").write_text(QUERIES)
    (tmp_path / "count_managers.sql").write_text("SELECT count(*) FROM manager\n")
    (tmp_path / "notes.txt").write_text("ignored")
    queries = Queries.from_directory(tmp_path)
    assert sorted(queries) == ["by_ip", "by_visibility", "count_managers"]
    assert queries.count_managers.source.endswith("count_managers.sql:1")
    assert Queries.from_file(tmp_path / "count_managers.sql").count_managers


def test_queries_errors(tmp_path: Path) -> None:
    with pytest.raises(QueryFileError, match="before the first"):
        Queries.from_string("SELECT 1;\n-- name: a\nSELECT 2;")
    with pytest.raises(QueryFileError, match="is empty"):
        Queries.from_string("-- name: a\n-- only a comment\n")
    with pytest.raises(QueryFileError, match="already defined"):
        Queries.from_string("-- name: a\nSELECT 1;\n-- name: a\nSELECT 2;")
    with pytest.raises(QueryFileError, match="invalid query name"):
        Queries.from_string("-- name: not-valid\nSELECT 1;")
    with pytest.raises(QueryFileError, match="no '-- name"):
        Queries.from_string("SELECT 1")
    with pytest.raises(QueryFileError, match="clashes with a method"):
        Queries.from_string("-- name: items\nSELECT 1;")
    (tmp_path / "a.sql").write_text("-- name: dup\nSELECT 1;")
    (tmp_path / "b.sql").write_text("-- name: dup\nSELECT 2;")
    with pytest.raises(QueryFileError, match="already defined"):
        Queries.from_directory(tmp_path)
    with pytest.raises(QueryFileError, match="not a directory"):
        Queries.from_directory(tmp_path / "a.sql")


def test_named_query_pickles() -> None:
    query = NamedQuery("SELECT 1", name="one", doc="d", source="s")
    copy = pickle.loads(pickle.dumps(query))
    assert (copy, copy.name, copy.doc, copy.source) == ("SELECT 1", "one", "d", "s")
    assert repr(copy) == "<NamedQuery 'one' from s>"


def test_queries_mapping_constructor() -> None:
    queries = Queries({"one": "SELECT 1"})
    assert queries.one.name == "one"
    assert len(queries) == 1
