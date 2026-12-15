"""Poseidon — simple, extensible, SQL-first access to PostgreSQL.

Write SQL, get typed Python objects back. **Not an ORM.**

    from dataclasses import dataclass
    from poseidon import Database

    @dataclass
    class User:
        id: int
        name: str

    db = Database("postgresql://app@localhost/app")
    users = db.fetch_all(User, "SELECT id, name FROM users WHERE active = %s", [True])
"""

from psycopg import IsolationLevel, Rollback

from ._async import AsyncDatabase, AsyncRowStream, AsyncTransaction
from ._common import Params, Query
from ._sync import Database, RowStream, Transaction
from .errors import (
    AdminShutdown,
    CannotConnectNow,
    CheckViolation,
    ConnectionFailure,
    DatabaseError,
    DataError,
    DeadlockDetected,
    Diagnostic,
    ExclusionViolation,
    ForeignKeyViolation,
    IdleInTransactionTimeout,
    InFailedTransaction,
    InsufficientPrivilege,
    IntegrityError,
    InterfaceError,
    InternalError,
    LockNotAvailable,
    MappingError,
    MultipleResultsError,
    NoResultError,
    NotNullViolation,
    NotSupportedError,
    OperationalError,
    PoolTimeout,
    PoseidonError,
    ProgrammingError,
    QueryCanceled,
    RaiseException,
    ResultError,
    SerializationFailure,
    SQLSyntaxError,
    TooManyConnections,
    TransactionOutcomeUnknown,
    TransactionRollbackError,
    UndefinedColumn,
    UndefinedTable,
    UniqueViolation,
    register_error,
)
from .mapping import register_scalar_type, row_factory
from .queries import NamedQuery, Queries, QueryFileError
from .retry import DEFAULT_RETRY, NO_RETRY, RetryPolicy

__version__ = "0.1.0.dev0"

__all__ = [
    "DEFAULT_RETRY",
    "NO_RETRY",
    "AdminShutdown",
    "AsyncDatabase",
    "AsyncRowStream",
    "AsyncTransaction",
    "CannotConnectNow",
    "CheckViolation",
    "ConnectionFailure",
    "DataError",
    "Database",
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
    "IsolationLevel",
    "LockNotAvailable",
    "MappingError",
    "MultipleResultsError",
    "NamedQuery",
    "NoResultError",
    "NotNullViolation",
    "NotSupportedError",
    "OperationalError",
    "Params",
    "PoolTimeout",
    "PoseidonError",
    "ProgrammingError",
    "Queries",
    "Query",
    "QueryCanceled",
    "QueryFileError",
    "RaiseException",
    "ResultError",
    "RetryPolicy",
    "Rollback",
    "RowStream",
    "SQLSyntaxError",
    "SerializationFailure",
    "TooManyConnections",
    "Transaction",
    "TransactionOutcomeUnknown",
    "TransactionRollbackError",
    "UndefinedColumn",
    "UndefinedTable",
    "UniqueViolation",
    "register_error",
    "register_scalar_type",
    "row_factory",
]
