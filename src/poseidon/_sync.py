"""Synchronous API: :class:`Database` and :class:`Transaction`."""

from __future__ import annotations

import inspect
import threading
import time
from collections.abc import Callable, Generator, Iterable, Iterator, Mapping, Sequence
from contextlib import contextmanager
from typing import Any, Generic, TypeVar

import psycopg
from psycopg_pool import ConnectionPool

from ._common import (
    DEFAULT,
    DatabaseBase,
    Isolation,
    Params,
    ParamsSeq,
    Query,
    TransactionOptions,
    as_psycopg_query,
    at_most_one,
    copy_statement,
    describe_query,
    exactly_one,
    is_reiterable,
    log_retry,
    logger,
    single_value,
    stream_chunk_size,
)
from .errors import (
    DatabaseError,
    InterfaceError,
    TransactionOutcomeUnknown,
    is_connection_failure,
    translate,
    translating,
)
from .mapping import row_factory
from .retry import DEFAULT_RETRY, NO_RETRY, RetryPolicy

__all__ = ["Database", "RowStream", "Transaction"]

T = TypeVar("T")
R = TypeVar("R")

Connection = psycopg.Connection[Any]


class RowStream(Generic[T]):
    """Rows of a query, received from the server in chunks while you iterate.

    The connection is held until the stream is exhausted or closed: prefer
    ``with db.stream(...) as rows:`` when you may stop iterating early.
    """

    def __init__(self, rows: Generator[T, None, None]) -> None:
        self._rows = rows

    def __iter__(self) -> Iterator[T]:
        return self

    def __next__(self) -> T:
        return next(self._rows)

    def close(self) -> None:
        """Stop the query (if still running) and release the connection."""
        self._rows.close()

    def __enter__(self) -> RowStream[T]:
        return self

    def __exit__(self, *exc_info: object) -> None:
        self.close()


class _QueryMethods:
    """Query methods, built on ``_borrow()`` (get a connection) and ``_run()``."""

    def _borrow(self) -> Any:  # pragma: no cover - abstract
        """Context manager yielding a connection to run a statement on."""
        raise NotImplementedError

    def _run(
        self,
        op: Callable[[Connection], R],
        query: Query,
        *,
        retryable: bool = True,
        atomic: bool = False,
    ) -> R:  # pragma: no cover - abstract
        raise NotImplementedError

    def execute(self, query: Query, params: Params = None) -> int:
        """Run a statement; return the number of rows it affected (``-1`` if unknown)."""
        q = as_psycopg_query(query, params)

        def op(conn: Connection) -> int:
            with conn.cursor() as cur:
                cur.execute(q, params)
                return cur.rowcount

        return self._run(op, query)

    def execute_many(self, query: Query, params_seq: ParamsSeq) -> int:
        """Run a statement once per set of parameters, atomically and pipelined.

        Return the total number of rows affected.
        """
        q = as_psycopg_query(query)

        def op(conn: Connection) -> int:
            with conn.cursor() as cur:
                cur.executemany(q, params_seq)
                return cur.rowcount

        return self._run(op, query, retryable=is_reiterable(params_seq), atomic=True)

    def fetch_all(self, cls: type[T], query: Query, params: Params = None) -> list[T]:
        """Return every row of the query as a ``cls``."""
        q = as_psycopg_query(query, params)

        def op(conn: Connection) -> list[T]:
            with conn.cursor(row_factory=row_factory(cls)) as cur:
                cur.execute(q, params)
                return cur.fetchall()

        return self._run(op, query)

    def fetch_one(self, cls: type[T], query: Query, params: Params = None) -> T:
        """Return the single row of the query as a ``cls``.

        Raise :class:`NoResultError` or :class:`MultipleResultsError` if the
        query does not return exactly one row.
        """
        q = as_psycopg_query(query, params)

        def op(conn: Connection) -> list[T]:
            with conn.cursor(row_factory=row_factory(cls)) as cur:
                cur.execute(q, params)
                return cur.fetchmany(2)

        result: T = exactly_one(self._run(op, query), query)
        return result

    def fetch_optional(self, cls: type[T], query: Query, params: Params = None) -> T | None:
        """Return the row of the query as a ``cls``, or ``None`` if there is none.

        Raise :class:`MultipleResultsError` if the query returns several rows.
        """
        q = as_psycopg_query(query, params)

        def op(conn: Connection) -> list[T]:
            with conn.cursor(row_factory=row_factory(cls)) as cur:
                cur.execute(q, params)
                return cur.fetchmany(2)

        result: T | None = at_most_one(self._run(op, query), query)
        return result

    def fetch_value(self, query: Query, params: Params = None) -> Any:
        """Return the value of a query returning exactly one row of one column."""
        q = as_psycopg_query(query, params)

        def op(conn: Connection) -> tuple[list[Any], int | None]:
            with conn.cursor() as cur:
                cur.execute(q, params)
                ncolumns = len(cur.description) if cur.description is not None else None
                rows = cur.fetchmany(2) if ncolumns is not None else []
                return rows, ncolumns

        rows, ncolumns = self._run(op, query)
        return single_value(rows, ncolumns, query)

    def stream(
        self,
        cls: type[T],
        query: Query,
        params: Params = None,
        *,
        chunk_size: int | None = None,
    ) -> RowStream[T]:
        """Iterate over the rows of a large result without loading it in memory.

        Rows are received from the server ``chunk_size`` at a time (row by row
        when the libpq is older than 17). Streams are never retried.
        """
        size = stream_chunk_size(chunk_size)
        q = as_psycopg_query(query, params)

        def rows() -> Generator[T, None, None]:
            with (
                translating(),
                self._borrow() as conn,
                conn.cursor(row_factory=row_factory(cls)) as cur,
            ):
                yield from cur.stream(q, params, size=size)

        return RowStream(rows())

    def copy_records(
        self,
        table: str | Sequence[str],
        records: Iterable[Sequence[Any]],
        *,
        columns: Sequence[str] | None = None,
    ) -> int:
        """Bulk-load ``records`` into ``table`` with ``COPY``; return the number of rows.

        ``table`` is a name or a ``(schema, name)`` pair; ``columns`` defaults to
        every column of the table, in order.
        """
        statement = copy_statement(table, columns)

        def op(conn: Connection) -> int:
            with conn.cursor() as cur:
                with cur.copy(statement) as copy:
                    for record in records:
                        copy.write_row(record)
                return cur.rowcount

        return self._run(op, statement, retryable=is_reiterable(records))


class Transaction(_QueryMethods):
    """A transaction in progress, bound to one connection.

    Obtained from :meth:`Database.transaction` or :meth:`Database.run_transaction`.
    It offers the same query methods as :class:`Database`.
    """

    def __init__(self, conn: Connection) -> None:
        self._conn = conn
        self._active = True
        self._streaming = False

    @property
    def connection(self) -> Connection:
        """The underlying psycopg connection (inside the transaction)."""
        self._check_usable()
        return self._conn

    @property
    def active(self) -> bool:
        return self._active

    def _check_usable(self) -> None:
        if not self._active:
            raise InterfaceError("the transaction is finished: run queries inside its block")
        if self._streaming:
            raise InterfaceError(
                "a stream is still open on this transaction: exhaust or close it first"
            )

    @contextmanager
    def _borrow(self) -> Iterator[Connection]:
        self._check_usable()
        self._streaming = True
        try:
            yield self._conn
        finally:
            self._streaming = False

    def _run(
        self,
        op: Callable[[Connection], R],
        query: Query,
        *,
        retryable: bool = True,
        atomic: bool = False,
    ) -> R:
        self._check_usable()
        with translating():
            return op(self._conn)

    @contextmanager
    def savepoint(self) -> Iterator[Transaction]:
        """Nested block: if it raises, only its own changes are rolled back."""
        self._check_usable()
        with translating(), self._conn.transaction():
            yield self

    def __repr__(self) -> str:
        return f"<Transaction ({'active' if self._active else 'finished'})>"


class Database(DatabaseBase, _QueryMethods):
    """A PostgreSQL database, reached through a pool of connections.

    Creating a ``Database`` is cheap: connections are opened in the background
    on first use (or by :meth:`open`), checked before each use, recycled
    periodically and re-created when lost.

    Args:
        conninfo: libpq connection string or URL. Empty: use the ``PG*``
            environment variables, ``~/.pgpass`` and service files. Several
            hosts (``host=a,b``) and ``target_session_attrs`` give failover.
        min_size, max_size: number of connections kept / allowed in the pool.
        timeout: seconds to wait for a connection before :class:`PoolTimeout`.
        retry: default :class:`RetryPolicy`; ``None`` disables retries.
        connect_timeout: seconds allowed to establish a connection.
        statement_timeout, lock_timeout, idle_in_transaction_timeout: server
            side limits, in seconds, applied to every connection.
        settings: other server settings applied to every connection
            (``{"search_path": "app,public", "timezone": "UTC"}``).
        application_name: shown in ``pg_stat_activity`` (unless the
            connection string or ``PGAPPNAME`` sets it).
        password: password, or a function returning it, called for each new
            connection (rotating credentials, cloud IAM tokens...).
        prepare_threshold: executions of a query before it is prepared on the
            server; ``None`` disables prepared statements (old PgBouncer).
        check_connections: check each connection before handing it out.
        max_lifetime, max_idle: seconds after which connections are replaced
            or closed.
        reconnect_timeout: seconds spent trying to reconnect before giving up
            (new attempts start on the next request).
        configure: function called on every new connection, e.g. to register
            type adapters (PostGIS, pgvector, enums...).
        connect_kwargs: extra keyword arguments for ``psycopg.connect()``.
        name: name of the pool, shown in logs.
    """

    def __init__(
        self,
        conninfo: str = "",
        *,
        min_size: int = 1,
        max_size: int = 10,
        timeout: float = 30.0,
        retry: RetryPolicy | None = DEFAULT_RETRY,
        connect_timeout: float | None = 10.0,
        statement_timeout: float | None = None,
        lock_timeout: float | None = None,
        idle_in_transaction_timeout: float | None = None,
        settings: Mapping[str, Any] | None = None,
        application_name: str | None = "poseidon",
        password: str | Callable[[], str] | None = None,
        prepare_threshold: int | None = 5,
        check_connections: bool = True,
        max_lifetime: float = 3600.0,
        max_idle: float = 600.0,
        reconnect_timeout: float = 300.0,
        configure: Callable[[Connection], None] | None = None,
        connect_kwargs: Mapping[str, Any] | None = None,
        name: str | None = None,
    ) -> None:
        self._init_config(
            conninfo,
            name=name,
            min_size=min_size,
            max_size=max_size,
            timeout=timeout,
            retry=retry,
            connect_timeout=connect_timeout,
            application_name=application_name,
            prepare_threshold=prepare_threshold,
            statement_timeout=statement_timeout,
            lock_timeout=lock_timeout,
            idle_in_transaction_timeout=idle_in_transaction_timeout,
            settings=settings,
            password=password,
            connect_kwargs=connect_kwargs,
        )
        self._user_configure = configure
        self._lock = threading.Lock()
        self._pool: ConnectionPool[Connection] = ConnectionPool(
            self._config.conninfo,
            kwargs=self._config.pool_kwargs(),
            min_size=min_size,
            max_size=max_size,
            timeout=timeout,
            max_lifetime=max_lifetime,
            max_idle=max_idle,
            reconnect_timeout=reconnect_timeout,
            configure=self._configure_connection,
            reset=_reset_connection,
            check=ConnectionPool.check_connection if check_connections else None,
            name=name,
            open=False,
        )

    # -- lifecycle ---------------------------------------------------------

    def open(self, *, wait: bool = False, timeout: float = 30.0) -> None:
        """Start the pool; with ``wait=True``, block until a connection works.

        Waiting surfaces configuration errors (wrong host, password...) at
        startup instead of on the first query. If no connection can be made
        within ``timeout``, :class:`PoolTimeout` is raised and the pool keeps
        trying in the background: ``open(wait=True)`` can be called again.
        """
        with self._lock:
            self._check_not_closed()
            if not self._opened:
                self._pool.open(wait=False)
                self._opened = True
        if wait:
            # Not ConnectionPool.wait(): it closes the pool when it times out.
            with translating(), self._pool.connection(timeout=timeout):
                pass

    def close(self, timeout: float = 5.0) -> None:
        """Close every connection; the database cannot be used afterwards."""
        with self._lock:
            if self._closed:
                return
            self._closed = True
            if self._opened:
                self._pool.close(timeout=timeout)

    def __enter__(self) -> Database:
        self.open()
        return self

    def __exit__(self, *exc_info: object) -> None:
        self.close()

    @property
    def pool(self) -> ConnectionPool[Connection]:
        """The underlying ``psycopg_pool.ConnectionPool``."""
        return self._pool

    def stats(self) -> dict[str, int]:
        """Pool statistics (connections, requests, errors, waiting time...)."""
        return self._pool.get_stats()

    def ping(self) -> float:
        """Run a trivial query; return the round-trip time in seconds."""
        start = time.perf_counter()

        def op(conn: Connection) -> None:
            conn.execute("SELECT 1")

        self._run(op, "SELECT 1", retryable=False)
        return time.perf_counter() - start

    # -- connections -------------------------------------------------------

    def _ensure_open(self) -> ConnectionPool[Connection]:
        if not self._opened or self._closed:
            self.open()
        return self._pool

    def _configure_connection(self, conn: Connection) -> None:
        statement = self._config.settings_statement()
        if statement is not None:
            conn.execute(*statement)
        if self._user_configure is not None:
            self._user_configure(conn)

    @contextmanager
    def connection(self) -> Iterator[Connection]:
        """Borrow a raw psycopg connection (in autocommit mode) from the pool."""
        with translating(), self._ensure_open().connection() as conn:
            yield conn

    _borrow = connection

    def _run(
        self,
        op: Callable[[Connection], R],
        query: Query,
        *,
        retryable: bool = True,
        atomic: bool = False,
    ) -> R:
        pool = self._ensure_open()
        policy = self._retry if retryable else NO_RETRY
        attempt = 0
        while True:
            attempt += 1
            start = time.perf_counter()
            try:
                with translating(), pool.connection() as conn:
                    if atomic:
                        with conn.transaction():
                            result = op(conn)
                    else:
                        result = op(conn)
            except DatabaseError as exc:
                if not policy.should_retry(exc, attempt, in_transaction=False):
                    raise
                delay = policy.delay(attempt)
                log_retry(exc, attempt, policy.attempts, delay, describe_query(query))
                time.sleep(delay)
            else:
                if logger.isEnabledFor(10):  # DEBUG
                    elapsed = (time.perf_counter() - start) * 1000
                    logger.debug("%s ran in %.2f ms", describe_query(query), elapsed)
                return result

    # -- transactions ------------------------------------------------------

    @contextmanager
    def transaction(
        self,
        *,
        isolation: Isolation = None,
        read_only: bool | None = None,
        deferrable: bool | None = None,
        force_rollback: bool = False,
    ) -> Iterator[Transaction]:
        """Run a block in a transaction: committed if it succeeds, rolled back if it raises.

        ``isolation`` is ``"read committed"``, ``"repeatable read"`` or
        ``"serializable"`` (default: the server's). With ``force_rollback``
        the transaction is always rolled back (handy in tests).

        The block is not retried: use :meth:`run_transaction` for that. If the
        connection is lost while committing, :class:`TransactionOutcomeUnknown`
        is raised.
        """
        options = TransactionOptions.build(isolation, read_only, deferrable)
        with translating(), self._ensure_open().connection() as conn:
            if not options.is_default:
                conn.set_isolation_level(options.isolation)
                conn.set_read_only(options.read_only)
                conn.set_deferrable(options.deferrable)
            tx = Transaction(conn)
            body_done = False
            try:
                with conn.transaction(force_rollback=force_rollback):
                    yield tx
                    body_done = True
            except psycopg.Error as exc:
                if body_done and is_connection_failure(exc):
                    raise TransactionOutcomeUnknown(
                        "the connection was lost while committing: the transaction may or "
                        "may not have been committed"
                    ) from translate(exc)
                raise
            finally:
                tx._active = False

    def run_transaction(
        self,
        fn: Callable[[Transaction], R],
        *,
        isolation: Isolation = None,
        read_only: bool | None = None,
        deferrable: bool | None = None,
        retry: RetryPolicy | None = DEFAULT,
    ) -> R:
        """Run ``fn(tx)`` in a transaction, retrying it as a whole on transient errors.

        Serialization failures, deadlocks and connections lost before the
        commit are retried following ``retry`` (default: the database policy).
        ``fn`` must therefore have no side effect outside the database.
        Return what ``fn`` returns.
        """
        policy = self._retry if retry is DEFAULT else (retry or NO_RETRY)
        attempt = 0
        while True:
            attempt += 1
            try:
                with self.transaction(
                    isolation=isolation, read_only=read_only, deferrable=deferrable
                ) as tx:
                    result = fn(tx)
                    if inspect.isawaitable(result):
                        if inspect.iscoroutine(result):
                            result.close()
                        raise TypeError(
                            "run_transaction() got a coroutine: use AsyncDatabase for async code"
                        )
                    return result
            except DatabaseError as exc:
                if not policy.should_retry(exc, attempt, in_transaction=True):
                    raise
                delay = policy.delay(attempt)
                name = getattr(fn, "__qualname__", repr(fn))
                log_retry(exc, attempt, policy.attempts, delay, f"transaction {name}")
                time.sleep(delay)


def _reset_connection(conn: Connection) -> None:
    """Restore the defaults changed by transaction options before reuse."""
    if conn.isolation_level is not None:
        conn.set_isolation_level(None)
    if conn.read_only is not None:
        conn.set_read_only(None)
    if conn.deferrable is not None:
        conn.set_deferrable(None)
