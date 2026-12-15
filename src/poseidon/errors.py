"""Exceptions raised by Poseidon.

Every exception raised by the library derives from :class:`PoseidonError`.

Errors reported by PostgreSQL are translated into a small, stable hierarchy
rooted at :class:`DatabaseError`, selected from the SQLSTATE code of the error
(https://www.postgresql.org/docs/current/errcodes-appendix.html). The original
driver exception stays available as ``__cause__``.

The hierarchy is extensible: map your own SQLSTATE codes (for instance those
raised by your PL/pgSQL functions with ``RAISE ... USING ERRCODE = 'P1002'``)
to your own exception classes with :func:`register_error`::

    @poseidon.register_error("P1002")
    class JWTMalformed(poseidon.DatabaseError):
        pass
"""

from __future__ import annotations

import re
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass, fields
from typing import Any, ClassVar, TypeVar

import psycopg
import psycopg_pool

__all__ = [
    "AdminShutdown",
    "CannotConnectNow",
    "CheckViolation",
    "ConnectionFailure",
    "DataError",
    "DatabaseError",
    "DeadlockDetected",
    "Diagnostic",
    "ExclusionViolation",
    "ForeignKeyViolation",
    "IdleInTransactionTimeout",
    "InFailedTransaction",
    "InsufficientPrivilege",
    "IntegrityError",
    "InterfaceError",
    "InternalError",
    "LockNotAvailable",
    "MappingError",
    "MultipleResultsError",
    "NoResultError",
    "NotNullViolation",
    "NotSupportedError",
    "OperationalError",
    "PoolTimeout",
    "PoseidonError",
    "ProgrammingError",
    "QueryCanceled",
    "RaiseException",
    "ResultError",
    "SQLSyntaxError",
    "SerializationFailure",
    "TooManyConnections",
    "TransactionOutcomeUnknown",
    "TransactionRollbackError",
    "UndefinedColumn",
    "UndefinedTable",
    "UniqueViolation",
    "register_error",
]


class PoseidonError(Exception):
    """Base class of every error raised by Poseidon."""


class InterfaceError(PoseidonError):
    """The library was used incorrectly (closed database, finished transaction...)."""


class MappingError(PoseidonError, TypeError):
    """The columns returned by a query cannot be mapped onto the requested type."""


class ResultError(PoseidonError):
    """The query did not return the expected number of rows."""


class NoResultError(ResultError, LookupError):
    """A query expected to return exactly one row returned none."""


class MultipleResultsError(ResultError):
    """A query expected to return at most one row returned several."""


class PoolTimeout(PoseidonError, TimeoutError):
    """No connection could be obtained from the pool in time.

    Either every connection is busy (raise ``max_size`` or ``timeout``) or the
    server cannot be reached: the ``psycopg.pool`` logger reports the
    underlying connection errors.
    """


class TransactionOutcomeUnknown(PoseidonError):
    """The connection was lost while committing.

    The transaction may or may not have been committed: Poseidon never retries
    it automatically. Check the state of the database before trying again.
    """


# --------------------------------------------------------------------------
# Errors reported by the server (or the driver)
# --------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class Diagnostic:
    """Details attached by PostgreSQL to an error (all fields are optional)."""

    sqlstate: str | None = None
    severity: str | None = None
    message_primary: str | None = None
    message_detail: str | None = None
    message_hint: str | None = None
    statement_position: str | None = None
    internal_position: str | None = None
    internal_query: str | None = None
    context: str | None = None
    schema_name: str | None = None
    table_name: str | None = None
    column_name: str | None = None
    datatype_name: str | None = None
    constraint_name: str | None = None
    source_file: str | None = None
    source_line: str | None = None
    source_function: str | None = None

    @classmethod
    def from_psycopg(cls, diag: psycopg.errors.Diagnostic) -> Diagnostic:
        values: dict[str, Any] = {}
        for field in fields(cls):
            try:
                values[field.name] = getattr(diag, field.name)
            except Exception:  # pragma: no cover - defensive: diag of a closed result
                values[field.name] = None
        return cls(**values)


class DatabaseError(PoseidonError):
    """An error reported by PostgreSQL or by the driver while talking to it.

    Attributes:
        sqlstate: the five characters SQLSTATE code, when known.
        diag: the :class:`Diagnostic` sent by the server.
        transient: ``True`` when trying again may succeed. Poseidon retries
            transient errors only where it is safe (see :class:`RetryPolicy`).
    """

    transient: ClassVar[bool] = False

    def __init__(
        self,
        message: str,
        *,
        sqlstate: str | None = None,
        diag: Diagnostic | None = None,
    ) -> None:
        super().__init__(message)
        self.sqlstate = sqlstate
        self.diag = diag if diag is not None else Diagnostic(sqlstate=sqlstate)


class OperationalError(DatabaseError):
    """Errors related to the database operation, not to the query itself."""


class ConnectionFailure(OperationalError):
    """The connection was refused, broken or closed by the server.

    When it happens while a statement is running, the statement may or may
    not have been applied by the server.
    """

    transient = True


class AdminShutdown(ConnectionFailure):
    """The server terminated the connection (shutdown, ``pg_terminate_backend``)."""


class CannotConnectNow(ConnectionFailure):
    """The server is starting up or shutting down."""


class IdleInTransactionTimeout(ConnectionFailure):
    """``idle_in_transaction_session_timeout`` expired and the server closed the connection."""

    transient = False


class TooManyConnections(OperationalError):
    """The server refused the connection: ``max_connections`` reached."""

    transient = True


class QueryCanceled(OperationalError):
    """The statement was canceled (``statement_timeout`` expired or explicit cancel)."""


class LockNotAvailable(OperationalError):
    """A lock could not be acquired (``lock_timeout`` expired or ``NOWAIT``).

    The statement was not applied, so it is safe to try again.
    """

    transient = True


class TransactionRollbackError(OperationalError):
    """The server rolled back the transaction."""


class SerializationFailure(TransactionRollbackError):
    """Concurrent transactions conflicted; the transaction can be retried as a whole."""

    transient = True


class DeadlockDetected(TransactionRollbackError):
    """The server broke a deadlock by rolling back this transaction."""

    transient = True


class InFailedTransaction(DatabaseError):
    """A statement was sent in a transaction already aborted by a previous error."""


class IntegrityError(DatabaseError):
    """A constraint of the database would be violated."""


class UniqueViolation(IntegrityError):
    pass


class ForeignKeyViolation(IntegrityError):
    pass


class NotNullViolation(IntegrityError):
    pass


class CheckViolation(IntegrityError):
    pass


class ExclusionViolation(IntegrityError):
    pass


class DataError(DatabaseError):
    """Invalid data: bad input syntax, value out of range, division by zero..."""


class ProgrammingError(DatabaseError):
    """The query is invalid: syntax error, undefined object, wrong parameters..."""


class SQLSyntaxError(ProgrammingError):
    pass


class UndefinedTable(ProgrammingError):
    pass


class UndefinedColumn(ProgrammingError):
    pass


class InsufficientPrivilege(ProgrammingError):
    pass


class RaiseException(DatabaseError):
    """``RAISE EXCEPTION`` from PL/pgSQL without a specific ``ERRCODE``."""


class InternalError(DatabaseError):
    """The server reported an internal error."""


class NotSupportedError(DatabaseError):
    """The feature is not supported by the server or the driver."""


# --------------------------------------------------------------------------
# SQLSTATE registry
# --------------------------------------------------------------------------

_E = TypeVar("_E", bound=type[DatabaseError])

_SQLSTATE_RE = re.compile(r"^[0-9A-Z]{2}(?:[0-9A-Z]{3})?$")

# Exact SQLSTATE codes take precedence over their two-characters class.
_by_code: dict[str, type[DatabaseError]] = {
    "08000": ConnectionFailure,
    "23502": NotNullViolation,
    "23503": ForeignKeyViolation,
    "23505": UniqueViolation,
    "23514": CheckViolation,
    "23P01": ExclusionViolation,
    "25P02": InFailedTransaction,
    "25P03": IdleInTransactionTimeout,
    "40001": SerializationFailure,
    "40P01": DeadlockDetected,
    "42501": InsufficientPrivilege,
    "42601": SQLSyntaxError,
    "42703": UndefinedColumn,
    "42P01": UndefinedTable,
    "53300": TooManyConnections,
    "55P03": LockNotAvailable,
    "57014": QueryCanceled,
    "57P01": AdminShutdown,
    "57P02": AdminShutdown,
    "57P03": CannotConnectNow,
    "57P05": IdleInTransactionTimeout,  # idle_session_timeout
    "P0001": RaiseException,
}
_by_class: dict[str, type[DatabaseError]] = {
    "08": ConnectionFailure,
    "0A": NotSupportedError,
    "22": DataError,
    "23": IntegrityError,
    "40": TransactionRollbackError,
    "42": ProgrammingError,
    "53": OperationalError,
    "54": OperationalError,
    "55": OperationalError,
    "57": OperationalError,
    "58": OperationalError,
    "XX": InternalError,
}


def register_error(sqlstate: str) -> Callable[[_E], _E]:
    """Class decorator mapping a SQLSTATE code (or a two characters class) to an exception.

    The class must derive from :class:`DatabaseError`. Registering a code that
    is already mapped replaces the previous mapping::

        @register_error("P1002")
        class JWTMalformed(DatabaseError):
            pass
    """
    if not isinstance(sqlstate, str) or not _SQLSTATE_RE.match(sqlstate):
        raise ValueError(f"invalid SQLSTATE {sqlstate!r}: expected 5 (or 2) characters [0-9A-Z]")

    def decorator(cls: _E) -> _E:
        if not (isinstance(cls, type) and issubclass(cls, DatabaseError)):
            raise TypeError("register_error() expects a subclass of poseidon.DatabaseError")
        (_by_code if len(sqlstate) == 5 else _by_class)[sqlstate] = cls
        return cls

    return decorator


def _class_for(exc: psycopg.Error) -> type[DatabaseError]:
    sqlstate = exc.sqlstate
    if sqlstate:
        cls = _by_code.get(sqlstate) or _by_class.get(sqlstate[:2])
        if cls is not None:
            return cls
    # No (known) SQLSTATE: fall back on the class of the driver exception.
    # Errors without SQLSTATE raised as OperationalError/InterfaceError come
    # from the connection itself (refused, broken, closed...).
    if isinstance(exc, psycopg.OperationalError | psycopg.InterfaceError) and not sqlstate:
        return ConnectionFailure
    for psycopg_cls, cls in _FALLBACK:
        if isinstance(exc, psycopg_cls):
            return cls
    return DatabaseError


_FALLBACK: tuple[tuple[type[psycopg.Error], type[DatabaseError]], ...] = (
    (psycopg.IntegrityError, IntegrityError),
    (psycopg.DataError, DataError),
    (psycopg.ProgrammingError, ProgrammingError),
    (psycopg.NotSupportedError, NotSupportedError),
    (psycopg.InternalError, InternalError),
    (psycopg.OperationalError, OperationalError),
)


def translate(exc: BaseException) -> BaseException:
    """Return the Poseidon exception equivalent to a driver exception.

    Exceptions that do not come from the driver are returned unchanged.
    """
    if isinstance(exc, PoseidonError):
        return exc
    if isinstance(exc, psycopg_pool.PoolTimeout):
        new: BaseException = PoolTimeout(
            f"{exc} (all connections busy, or the server is unreachable: "
            "see the 'psycopg.pool' logger)"
        )
    elif isinstance(exc, psycopg.Error):
        diag = Diagnostic.from_psycopg(exc.diag)
        new = _class_for(exc)(str(exc).strip(), sqlstate=exc.sqlstate, diag=diag)
    else:
        return exc
    new.__cause__ = exc
    return new


def is_connection_failure(exc: BaseException) -> bool:
    return isinstance(translate(exc), ConnectionFailure)


@contextmanager
def translating() -> Iterator[None]:
    """Re-raise driver exceptions as Poseidon exceptions."""
    try:
        yield
    except (psycopg.Error, psycopg_pool.PoolTimeout) as exc:
        raise translate(exc) from exc
