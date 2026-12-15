"""Code shared by the synchronous and asynchronous implementations."""

from __future__ import annotations

import logging
import math
import os
import re
import sys
from collections.abc import Callable, Collection, Iterable, Mapping, Sequence
from dataclasses import dataclass
from typing import Any, Final, LiteralString, TypeAlias

import psycopg
from psycopg import IsolationLevel, sql
from psycopg.conninfo import conninfo_to_dict, make_conninfo

from .errors import InterfaceError, MappingError, MultipleResultsError, NoResultError
from .queries import NamedQuery
from .retry import NO_RETRY, RetryPolicy

logger = logging.getLogger("poseidon")

if sys.version_info >= (3, 14):
    from string.templatelib import Template

    Query: TypeAlias = str | bytes | sql.Composable | Template
    """A SQL statement: a string, bytes, a ``psycopg.sql`` composition or a t-string."""

    def _template_text(query: object) -> str | None:
        if not isinstance(query, Template):
            return None
        return "".join(
            part if isinstance(part, str) else "{" + part.expression + "}" for part in query
        )

else:
    Query: TypeAlias = str | bytes | sql.Composable
    """A SQL statement: a string, bytes, or a ``psycopg.sql`` composition."""

    def _template_text(query: object) -> str | None:
        return None


Params: TypeAlias = Sequence[Any] | Mapping[str, Any] | None
"""Values for the ``%s`` / ``%(name)s`` placeholders of a query."""

ParamsSeq: TypeAlias = Iterable[Sequence[Any] | Mapping[str, Any]]
"""Several sets of values, for ``execute_many()``."""

Isolation: TypeAlias = IsolationLevel | str | None

DEFAULT: Final[Any] = object()
"""Sentinel: use the value configured on the database."""

DEFAULT_STREAM_CHUNK: Final = 1000


def as_psycopg_query(query: object, params: Params = None) -> Any:
    """Validate a query for psycopg.

    psycopg types queries as ``LiteralString`` to prevent SQL injection by
    string formatting; Poseidon also accepts SQL loaded from files, hence the
    ``Any`` return type.
    """
    if isinstance(query, str | bytes | sql.Composable):
        return query
    if _template_text(query) is not None:
        # Python 3.14 t-strings: psycopg (>= 3.3) turns the interpolations
        # into query parameters, safely.
        if params is not None:
            raise TypeError("a template string query takes no separate params")
        return query
    raise TypeError(f"query must be str, bytes or a psycopg.sql object, got {type(query)}")


def describe_query(query: Query) -> str:
    """Short, single-line description of a query for messages and logs."""
    if isinstance(query, NamedQuery):
        where = f" ({query.source})" if query.source else ""
        return f"query {query.name!r}{where}"
    if isinstance(query, bytes):
        text = query.decode("utf-8", "replace")
    elif isinstance(query, str):
        text = query
    else:
        text = _template_text(query) or repr(query)
    text = " ".join(text.split())
    return repr(text if len(text) <= 120 else text[:117] + "...")


def redact_conninfo(conninfo: str) -> str:
    """Hide the password of a connection string."""
    if not conninfo:
        return conninfo
    try:
        params = conninfo_to_dict(conninfo)
    except psycopg.ProgrammingError:
        return "<invalid conninfo>"
    if "password" in params:
        params["password"] = "***"
    return make_conninfo("", **params)


# --------------------------------------------------------------------------
# Connection configuration
# --------------------------------------------------------------------------

_GUC_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_.]*$")


def _milliseconds(name: str, seconds: float) -> str:
    if seconds < 0 or not math.isfinite(seconds):
        raise ValueError(f"{name} must be a positive number of seconds")
    return str(max(1, round(seconds * 1000)))


@dataclass(frozen=True, slots=True)
class ConnectionConfig:
    """How every connection of a database is opened and configured."""

    conninfo: str
    connect_kwargs: dict[str, Any]
    password: str | Callable[[], str] | None
    session_settings: tuple[tuple[str, str], ...]

    @classmethod
    def build(
        cls,
        conninfo: str,
        *,
        connect_timeout: float | None,
        application_name: str | None,
        prepare_threshold: int | None,
        statement_timeout: float | None,
        lock_timeout: float | None,
        idle_in_transaction_timeout: float | None,
        settings: Mapping[str, Any] | None,
        password: str | Callable[[], str] | None,
        connect_kwargs: Mapping[str, Any] | None,
    ) -> ConnectionConfig:
        if not isinstance(conninfo, str):
            raise TypeError("conninfo must be a string (DSN or URL)")
        try:
            explicit = conninfo_to_dict(conninfo)
        except psycopg.ProgrammingError as exc:
            raise InterfaceError(f"invalid connection string: {exc}") from None

        kwargs: dict[str, Any] = {"autocommit": True, "prepare_threshold": prepare_threshold}
        if connect_timeout is not None and "connect_timeout" not in explicit:
            if connect_timeout <= 0:
                raise ValueError("connect_timeout must be > 0")
            # libpq expects whole seconds and treats values below 2 as 2.
            kwargs["connect_timeout"] = max(2, math.ceil(connect_timeout))
        if (
            application_name
            and "application_name" not in explicit
            and "PGAPPNAME" not in os.environ
        ):
            kwargs["application_name"] = application_name
        if connect_kwargs:
            if "autocommit" in connect_kwargs:
                raise ValueError(
                    "connections are always in autocommit mode: use transaction() blocks"
                )
            kwargs.update(connect_kwargs)

        gucs: dict[str, str] = {}
        if statement_timeout is not None:
            gucs["statement_timeout"] = _milliseconds("statement_timeout", statement_timeout)
        if lock_timeout is not None:
            gucs["lock_timeout"] = _milliseconds("lock_timeout", lock_timeout)
        if idle_in_transaction_timeout is not None:
            gucs["idle_in_transaction_session_timeout"] = _milliseconds(
                "idle_in_transaction_timeout", idle_in_transaction_timeout
            )
        for name, value in (settings or {}).items():
            if not _GUC_RE.match(name):
                raise ValueError(f"invalid setting name {name!r}")
            if isinstance(value, bool):
                value = "on" if value else "off"
            gucs[name] = str(value)
        return cls(
            conninfo=conninfo,
            connect_kwargs=kwargs,
            password=password,
            session_settings=tuple(gucs.items()),
        )

    def pool_kwargs(self) -> dict[str, Any] | Callable[[], dict[str, Any]]:
        """Keyword arguments for ``connect()``, resolved at each new connection."""
        password = self.password
        if password is None:
            return dict(self.connect_kwargs)
        if isinstance(password, str):
            return {**self.connect_kwargs, "password": password}

        provider = password

        def resolve() -> dict[str, Any]:
            # Called for every new connection: rotating credentials (cloud IAM
            # tokens, vault leases...) are picked up transparently.
            return {**self.connect_kwargs, "password": provider()}

        return resolve

    def settings_statement(self) -> tuple[LiteralString, list[str]] | None:
        """One statement applying every session setting (a single round-trip)."""
        if not self.session_settings:
            return None
        calls = ", ".join(["set_config(%s, %s, false)"] * len(self.session_settings))
        params = [item for pair in self.session_settings for item in pair]
        return f"SELECT {calls}", params


# --------------------------------------------------------------------------
# Transactions
# --------------------------------------------------------------------------

_ISOLATION_NAMES = {
    "read uncommitted": IsolationLevel.READ_UNCOMMITTED,
    "read committed": IsolationLevel.READ_COMMITTED,
    "repeatable read": IsolationLevel.REPEATABLE_READ,
    "serializable": IsolationLevel.SERIALIZABLE,
}


@dataclass(frozen=True, slots=True)
class TransactionOptions:
    isolation: IsolationLevel | None = None
    read_only: bool | None = None
    deferrable: bool | None = None

    @classmethod
    def build(
        cls, isolation: Isolation, read_only: bool | None, deferrable: bool | None
    ) -> TransactionOptions:
        level: IsolationLevel | None
        if isolation is None or isinstance(isolation, IsolationLevel):
            level = isolation
        elif isinstance(isolation, str):
            key = " ".join(isolation.replace("_", " ").lower().split())
            try:
                level = _ISOLATION_NAMES[key]
            except KeyError:
                choices = ", ".join(repr(n) for n in _ISOLATION_NAMES)
                raise ValueError(f"unknown isolation level {isolation!r}: use {choices}") from None
        else:
            raise TypeError(f"isolation must be a string or IsolationLevel, got {isolation!r}")
        return cls(level, read_only, deferrable)

    @property
    def is_default(self) -> bool:
        return self.isolation is None and self.read_only is None and self.deferrable is None


# --------------------------------------------------------------------------
# Results
# --------------------------------------------------------------------------


def exactly_one(rows: Sequence[Any], query: Query) -> Any:
    if not rows:
        raise NoResultError(f"{describe_query(query)} returned no row, exactly one expected")
    if len(rows) > 1:
        raise MultipleResultsError(
            f"{describe_query(query)} returned more than one row, exactly one expected"
        )
    return rows[0]


def at_most_one(rows: Sequence[Any], query: Query) -> Any:
    if len(rows) > 1:
        raise MultipleResultsError(
            f"{describe_query(query)} returned more than one row, at most one expected"
        )
    return rows[0] if rows else None


def single_value(rows: Sequence[Any], ncolumns: int | None, query: Query) -> Any:
    if ncolumns is None:
        raise MappingError(f"{describe_query(query)} does not return rows")
    if ncolumns != 1:
        raise MappingError(f"{describe_query(query)} returned {ncolumns} columns, one expected")
    row = exactly_one(rows, query)
    return row[0]


def stream_chunk_size(chunk_size: int | None) -> int:
    if chunk_size is None:
        chunk_size = DEFAULT_STREAM_CHUNK
    if chunk_size < 1:
        raise ValueError("chunk_size must be >= 1")
    if chunk_size > 1 and not psycopg.capabilities.has_stream_chunked():
        # Chunked streaming needs libpq >= 17: fall back to row-by-row.
        return 1
    return chunk_size


def copy_statement(table: str | Sequence[str], columns: Sequence[str] | None) -> sql.Composed:
    name = sql.Identifier(table) if isinstance(table, str) else sql.Identifier(*table)
    if columns:
        column_list = sql.SQL(", ").join(sql.Identifier(c) for c in columns)
        return sql.SQL("COPY {} ({}) FROM STDIN").format(name, column_list)
    return sql.SQL("COPY {} FROM STDIN").format(name)


def is_reiterable(values: Iterable[Any]) -> bool:
    """Values that can be read again when an operation is retried."""
    return isinstance(values, Collection)


# --------------------------------------------------------------------------
# Database configuration shared by Database and AsyncDatabase
# --------------------------------------------------------------------------


class DatabaseBase:
    """Validate and hold the configuration common to both database flavours."""

    _config: ConnectionConfig

    def _init_config(
        self,
        conninfo: str,
        *,
        name: str | None,
        min_size: int,
        max_size: int,
        timeout: float,
        retry: RetryPolicy | None,
        connect_timeout: float | None,
        application_name: str | None,
        prepare_threshold: int | None,
        statement_timeout: float | None,
        lock_timeout: float | None,
        idle_in_transaction_timeout: float | None,
        settings: Mapping[str, Any] | None,
        password: str | Callable[[], str] | None,
        connect_kwargs: Mapping[str, Any] | None,
    ) -> None:
        if min_size < 0 or max_size < 1 or max_size < min_size:
            raise ValueError("expected 0 <= min_size <= max_size and max_size >= 1")
        if timeout <= 0:
            raise ValueError("timeout must be > 0")
        if retry is not None and not isinstance(retry, RetryPolicy):
            raise TypeError("retry must be a RetryPolicy or None")
        self._config = ConnectionConfig.build(
            conninfo,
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
        self._name = name
        self._retry = retry if retry is not None else NO_RETRY
        self._opened = False
        self._closed = False

    @property
    def name(self) -> str | None:
        return self._name

    @property
    def retry(self) -> RetryPolicy:
        """The :class:`RetryPolicy` applied by default."""
        return self._retry

    @property
    def closed(self) -> bool:
        return self._closed

    def _check_not_closed(self) -> None:
        if self._closed:
            raise InterfaceError(f"{self!r} is closed")

    def __repr__(self) -> str:
        state = "closed" if self._closed else ("open" if self._opened else "not opened")
        name = f" {self._name!r}" if self._name else ""
        return f"<{type(self).__name__}{name} {redact_conninfo(self._config.conninfo)!r} ({state})>"


def log_retry(exc: BaseException, attempt: int, attempts: int, delay: float, what: str) -> None:
    logger.warning(
        "%s failed with %s (attempt %d/%d), retrying in %.3fs: %s",
        what,
        type(exc).__name__,
        attempt,
        attempts,
        delay,
        exc,
    )
