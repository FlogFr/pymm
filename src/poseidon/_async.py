"""Asynchronous API: :class:`AsyncDatabase` and :class:`AsyncTransaction`.

Same semantics as the synchronous API (see :mod:`poseidon._sync`), with
``async``/``await``.
"""

from __future__ import annotations

import asyncio
import inspect
import time
from collections.abc import (
    AsyncGenerator,
    AsyncIterator,
    Awaitable,
    Callable,
    Iterable,
    Mapping,
    Sequence,
)
from contextlib import asynccontextmanager
from typing import Any, Generic, TypeVar

import psycopg
from psycopg_pool import AsyncConnectionPool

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

__all__ = ["AsyncDatabase", "AsyncRowStream", "AsyncTransaction"]

T = TypeVar("T")
R = TypeVar("R")

AsyncConnection = psycopg.AsyncConnection[Any]


class AsyncRowStream(Generic[T]):
    """Rows of a query, received from the server in chunks while you iterate.

    The connection is held until the stream is exhausted or closed: prefer
    ``async with db.stream(...) as rows:`` when you may stop iterating early.
    """

    def __init__(self, rows: AsyncGenerator[T, None]) -> None:
        self._rows = rows

    def __aiter__(self) -> AsyncIterator[T]:
        return self

    async def __anext__(self) -> T:
        return await self._rows.__anext__()

    async def aclose(self) -> None:
        """Stop the query (if still running) and release the connection."""
        await self._rows.aclose()

    async def __aenter__(self) -> AsyncRowStream[T]:
        return self

    async def __aexit__(self, *exc_info: object) -> None:
        await self.aclose()


class _AsyncQueryMethods:
    """Query methods, built on ``_borrow()`` (get a connection) and ``_run()``."""

    def _borrow(self) -> Any:  # pragma: no cover - abstract
        raise NotImplementedError

    async def _run(
        self,
        op: Callable[[AsyncConnection], Awaitable[R]],
        query: Query,
        *,
        retryable: bool = True,
        atomic: bool = False,
    ) -> R:  # pragma: no cover - abstract
        raise NotImplementedError

    async def execute(self, query: Query, params: Params = None) -> int:
        """Run a statement; return the number of rows it affected (``-1`` if unknown)."""
        q = as_psycopg_query(query, params)

        async def op(conn: AsyncConnection) -> int:
            async with conn.cursor() as cur:
                await cur.execute(q, params)
                return cur.rowcount

        return await self._run(op, query)

    async def execute_many(self, query: Query, params_seq: ParamsSeq) -> int:
        """Run a statement once per set of parameters, atomically and pipelined."""
        q = as_psycopg_query(query)

        async def op(conn: AsyncConnection) -> int:
            async with conn.cursor() as cur:
                await cur.executemany(q, params_seq)
                return cur.rowcount

        return await self._run(op, query, retryable=is_reiterable(params_seq), atomic=True)

    async def fetch_all(self, cls: type[T], query: Query, params: Params = None) -> list[T]:
        """Return every row of the query as a ``cls``."""
        q = as_psycopg_query(query, params)

        async def op(conn: AsyncConnection) -> list[T]:
            async with conn.cursor(row_factory=row_factory(cls)) as cur:
                await cur.execute(q, params)
                return await cur.fetchall()

        return await self._run(op, query)

    async def fetch_one(self, cls: type[T], query: Query, params: Params = None) -> T:
        """Return the single row of the query as a ``cls`` (exactly one row expected)."""
        q = as_psycopg_query(query, params)

        async def op(conn: AsyncConnection) -> list[T]:
            async with conn.cursor(row_factory=row_factory(cls)) as cur:
                await cur.execute(q, params)
                return await cur.fetchmany(2)

        result: T = exactly_one(await self._run(op, query), query)
        return result

    async def fetch_optional(self, cls: type[T], query: Query, params: Params = None) -> T | None:
        """Return the row of the query as a ``cls``, or ``None`` if there is none."""
        q = as_psycopg_query(query, params)

        async def op(conn: AsyncConnection) -> list[T]:
            async with conn.cursor(row_factory=row_factory(cls)) as cur:
                await cur.execute(q, params)
                return await cur.fetchmany(2)

        result: T | None = at_most_one(await self._run(op, query), query)
        return result

    async def fetch_value(self, query: Query, params: Params = None) -> Any:
        """Return the value of a query returning exactly one row of one column."""
        q = as_psycopg_query(query, params)

        async def op(conn: AsyncConnection) -> tuple[list[Any], int | None]:
            async with conn.cursor() as cur:
                await cur.execute(q, params)
                ncolumns = len(cur.description) if cur.description is not None else None
                rows = await cur.fetchmany(2) if ncolumns is not None else []
                return rows, ncolumns

        rows, ncolumns = await self._run(op, query)
        return single_value(rows, ncolumns, query)

    def stream(
        self,
        cls: type[T],
        query: Query,
        params: Params = None,
        *,
        chunk_size: int | None = None,
    ) -> AsyncRowStream[T]:
        """Iterate over the rows of a large result without loading it in memory."""
        size = stream_chunk_size(chunk_size)
        q = as_psycopg_query(query, params)

        async def rows() -> AsyncGenerator[T, None]:
            with translating():
                async with (
                    self._borrow() as conn,
                    conn.cursor(row_factory=row_factory(cls)) as cur,
                ):
                    async for row in cur.stream(q, params, size=size):
                        yield row

        return AsyncRowStream(rows())

    async def copy_records(
        self,
        table: str | Sequence[str],
        records: Iterable[Sequence[Any]],
        *,
        columns: Sequence[str] | None = None,
    ) -> int:
        """Bulk-load ``records`` into ``table`` with ``COPY``; return the number of rows."""
        statement = copy_statement(table, columns)

        async def op(conn: AsyncConnection) -> int:
            async with conn.cursor() as cur:
                async with cur.copy(statement) as copy:
                    for record in records:
                        await copy.write_row(record)
                return cur.rowcount

        return await self._run(op, statement, retryable=is_reiterable(records))


class AsyncTransaction(_AsyncQueryMethods):
    """A transaction in progress, bound to one connection (async flavour)."""

    def __init__(self, conn: AsyncConnection) -> None:
        self._conn = conn
        self._active = True
        self._streaming = False

    @property
    def connection(self) -> AsyncConnection:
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

    @asynccontextmanager
    async def _borrow(self) -> AsyncIterator[AsyncConnection]:
        self._check_usable()
        self._streaming = True
        try:
            yield self._conn
        finally:
            self._streaming = False

    async def _run(
        self,
        op: Callable[[AsyncConnection], Awaitable[R]],
        query: Query,
        *,
        retryable: bool = True,
        atomic: bool = False,
    ) -> R:
        self._check_usable()
        with translating():
            return await op(self._conn)

    @asynccontextmanager
    async def savepoint(self) -> AsyncIterator[AsyncTransaction]:
        """Nested block: if it raises, only its own changes are rolled back."""
        self._check_usable()
        with translating():
            async with self._conn.transaction():
                yield self

    def __repr__(self) -> str:
        return f"<AsyncTransaction ({'active' if self._active else 'finished'})>"


class AsyncDatabase(DatabaseBase, _AsyncQueryMethods):
    """A PostgreSQL database for asyncio code, reached through a pool of connections.

    Takes the same arguments as :class:`Database`; ``configure`` must be an
    ``async`` function. Connections are opened on first use, by
    ``await db.open()``, or by ``async with AsyncDatabase(...) as db``.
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
        configure: Callable[[AsyncConnection], Awaitable[None]] | None = None,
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
        if configure is not None and not inspect.iscoroutinefunction(configure):
            raise TypeError("AsyncDatabase(configure=...) expects an async function")
        self._user_configure = configure
        self._lock = asyncio.Lock()
        self._pool: AsyncConnectionPool[AsyncConnection] = AsyncConnectionPool(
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
            check=AsyncConnectionPool.check_connection if check_connections else None,
            name=name,
            open=False,
        )

    # -- lifecycle ---------------------------------------------------------

    async def open(self, *, wait: bool = False, timeout: float = 30.0) -> None:
        """Start the pool; with ``wait=True``, wait until a connection works.

        On timeout, :class:`PoolTimeout` is raised and the pool keeps trying in
        the background.
        """
        async with self._lock:
            self._check_not_closed()
            if not self._opened:
                await self._pool.open(wait=False)
                self._opened = True
        if wait:
            # Not AsyncConnectionPool.wait(): it closes the pool when it times out.
            with translating():
                async with self._pool.connection(timeout=timeout):
                    pass

    async def close(self, timeout: float = 5.0) -> None:
        """Close every connection; the database cannot be used afterwards."""
        async with self._lock:
            if self._closed:
                return
            self._closed = True
            if self._opened:
                await self._pool.close(timeout=timeout)

    async def __aenter__(self) -> AsyncDatabase:
        await self.open()
        return self

    async def __aexit__(self, *exc_info: object) -> None:
        await self.close()

    @property
    def pool(self) -> AsyncConnectionPool[AsyncConnection]:
        """The underlying ``psycopg_pool.AsyncConnectionPool``."""
        return self._pool

    def stats(self) -> dict[str, int]:
        """Pool statistics (connections, requests, errors, waiting time...)."""
        return self._pool.get_stats()

    async def ping(self) -> float:
        """Run a trivial query; return the round-trip time in seconds."""
        start = time.perf_counter()

        async def op(conn: AsyncConnection) -> None:
            await conn.execute("SELECT 1")

        await self._run(op, "SELECT 1", retryable=False)
        return time.perf_counter() - start

    # -- connections -------------------------------------------------------

    async def _ensure_open(self) -> AsyncConnectionPool[AsyncConnection]:
        if not self._opened or self._closed:
            await self.open()
        return self._pool

    async def _configure_connection(self, conn: AsyncConnection) -> None:
        statement = self._config.settings_statement()
        if statement is not None:
            await conn.execute(*statement)
        if self._user_configure is not None:
            await self._user_configure(conn)

    @asynccontextmanager
    async def connection(self) -> AsyncIterator[AsyncConnection]:
        """Borrow a raw psycopg connection (in autocommit mode) from the pool."""
        with translating():
            pool = await self._ensure_open()
            async with pool.connection() as conn:
                yield conn

    _borrow = connection

    async def _run(
        self,
        op: Callable[[AsyncConnection], Awaitable[R]],
        query: Query,
        *,
        retryable: bool = True,
        atomic: bool = False,
    ) -> R:
        pool = await self._ensure_open()
        policy = self._retry if retryable else NO_RETRY
        attempt = 0
        while True:
            attempt += 1
            start = time.perf_counter()
            try:
                with translating():
                    async with pool.connection() as conn:
                        if atomic:
                            async with conn.transaction():
                                result = await op(conn)
                        else:
                            result = await op(conn)
            except DatabaseError as exc:
                if not policy.should_retry(exc, attempt, in_transaction=False):
                    raise
                delay = policy.delay(attempt)
                log_retry(exc, attempt, policy.attempts, delay, describe_query(query))
                await asyncio.sleep(delay)
            else:
                if logger.isEnabledFor(10):  # DEBUG
                    elapsed = (time.perf_counter() - start) * 1000
                    logger.debug("%s ran in %.2f ms", describe_query(query), elapsed)
                return result

    # -- transactions ------------------------------------------------------

    @asynccontextmanager
    async def transaction(
        self,
        *,
        isolation: Isolation = None,
        read_only: bool | None = None,
        deferrable: bool | None = None,
        force_rollback: bool = False,
    ) -> AsyncIterator[AsyncTransaction]:
        """Run a block in a transaction: committed if it succeeds, rolled back if it raises."""
        options = TransactionOptions.build(isolation, read_only, deferrable)
        with translating():
            pool = await self._ensure_open()
            async with pool.connection() as conn:
                if not options.is_default:
                    await conn.set_isolation_level(options.isolation)
                    await conn.set_read_only(options.read_only)
                    await conn.set_deferrable(options.deferrable)
                tx = AsyncTransaction(conn)
                body_done = False
                try:
                    async with conn.transaction(force_rollback=force_rollback):
                        yield tx
                        body_done = True
                except psycopg.Error as exc:
                    if body_done and is_connection_failure(exc):
                        raise TransactionOutcomeUnknown(
                            "the connection was lost while committing: the transaction may "
                            "or may not have been committed"
                        ) from translate(exc)
                    raise
                finally:
                    tx._active = False

    async def run_transaction(
        self,
        fn: Callable[[AsyncTransaction], Awaitable[R]],
        *,
        isolation: Isolation = None,
        read_only: bool | None = None,
        deferrable: bool | None = None,
        retry: RetryPolicy | None = DEFAULT,
    ) -> R:
        """Run ``await fn(tx)`` in a transaction, retrying it as a whole on transient errors."""
        policy = self._retry if retry is DEFAULT else (retry or NO_RETRY)
        attempt = 0
        while True:
            attempt += 1
            try:
                async with self.transaction(
                    isolation=isolation, read_only=read_only, deferrable=deferrable
                ) as tx:
                    result = fn(tx)
                    if not inspect.isawaitable(result):
                        raise TypeError("run_transaction() expects an async function")
                    return await result
            except DatabaseError as exc:
                if not policy.should_retry(exc, attempt, in_transaction=True):
                    raise
                delay = policy.delay(attempt)
                name = getattr(fn, "__qualname__", repr(fn))
                log_retry(exc, attempt, policy.attempts, delay, f"transaction {name}")
                await asyncio.sleep(delay)


async def _reset_connection(conn: AsyncConnection) -> None:
    """Restore the defaults changed by transaction options before reuse."""
    if conn.isolation_level is not None:
        await conn.set_isolation_level(None)
    if conn.read_only is not None:
        await conn.set_read_only(None)
    if conn.deferrable is not None:
        await conn.set_deferrable(None)
