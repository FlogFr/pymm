"""Turn rows returned by PostgreSQL into Python objects.

A *target* is the type you pass to ``fetch_*`` methods. The columns of the
query are matched **by name** against the target fields:

* every column must match a field (catches ``SELECT *`` drifting away from the
  code), unless the target accepts ``**kwargs``;
* every field without a default value must have a column.

Supported targets:

==========================================  =======================================
Target                                      Each row becomes
==========================================  =======================================
``tuple``                                   a tuple (any columns)
``dict``                                    a ``dict`` keyed by column name
dataclasses, attrs classes, pydantic        an instance, built with
models, ``NamedTuple``, any class whose     ``Target(column=value, ...)``
``__init__`` takes the fields as arguments
``TypedDict``                               a ``dict`` with the declared keys
scalar types (``int``, ``str``, ``UUID``,   the value of the single column
``Decimal``, ``datetime``, enums...)
==========================================  =======================================

Register more scalar types (e.g. a geometry class produced by a custom
psycopg loader) with :func:`register_scalar_type`.

Row builders are generated once per (target, columns) pair and cached, so
the per-row cost is close to calling the constructor by hand.
"""

from __future__ import annotations

import dataclasses
import datetime as dt
import enum
import inspect
import ipaddress
import keyword
import uuid
from collections import Counter
from collections.abc import Callable, Sequence
from decimal import Decimal
from functools import lru_cache
from typing import TYPE_CHECKING, Any, TypeVar, is_typeddict

from .errors import MappingError

if TYPE_CHECKING:
    from psycopg.rows import BaseRowFactory

__all__ = ["make_row_maker", "register_scalar_type", "row_factory"]

T = TypeVar("T")

RowMaker = Callable[[Sequence[Any]], T]

_scalar_types: set[type] = {
    bool,
    int,
    float,
    complex,
    str,
    bytes,
    bytearray,
    memoryview,
    list,
    Decimal,
    uuid.UUID,
    dt.date,
    dt.datetime,
    dt.time,
    dt.timedelta,
    ipaddress.IPv4Address,
    ipaddress.IPv6Address,
    ipaddress.IPv4Interface,
    ipaddress.IPv6Interface,
    ipaddress.IPv4Network,
    ipaddress.IPv6Network,
}


def register_scalar_type(cls: type) -> None:
    """Declare ``cls`` (and its subclasses) as a single-column value type.

    ``db.fetch_all(cls, "SELECT one_column ...")`` then returns the column
    values instead of trying to build ``cls`` from named columns.
    """
    if not isinstance(cls, type):
        raise TypeError(f"expected a class, got {cls!r}")
    _scalar_types.add(cls)
    make_row_maker.cache_clear()


def _is_scalar(cls: type) -> bool:
    if issubclass(cls, enum.Enum):
        return True
    # NamedTuple derive from tuple: they are records, not scalars.
    if issubclass(cls, tuple):
        return False
    return any(issubclass(cls, scalar) for scalar in _scalar_types)


def _describe(cls: Any) -> str:
    return getattr(cls, "__qualname__", None) or repr(cls)


@dataclasses.dataclass(frozen=True, slots=True)
class _Fields:
    accepted: frozenset[str] | None  # None: any name is accepted (**kwargs)
    required: frozenset[str]
    positional: tuple[str, ...]  # parameters that can be passed positionally, in order


def _fields_from_signature(cls: type) -> _Fields:
    try:
        signature = inspect.signature(cls)
    except (TypeError, ValueError) as exc:
        raise MappingError(f"cannot map rows to {_describe(cls)}: {exc}") from None

    accepted: set[str] = set()
    required: set[str] = set()
    positional: list[str] = []
    var_keyword = False
    positional_open = True
    for param in signature.parameters.values():
        if param.kind is param.VAR_KEYWORD:
            var_keyword = True
            continue
        if param.kind is param.VAR_POSITIONAL:
            positional_open = False
            continue
        if param.kind is param.POSITIONAL_ONLY:
            if param.default is param.empty:
                raise MappingError(
                    f"cannot map rows to {_describe(cls)}: its parameter {param.name!r} "
                    "is positional-only"
                )
            positional_open = False
            continue
        accepted.add(param.name)
        if param.default is param.empty:
            required.add(param.name)
        if param.kind is param.POSITIONAL_OR_KEYWORD and positional_open:
            positional.append(param.name)
        else:
            positional_open = False
    return _Fields(
        accepted=None if var_keyword else frozenset(accepted),
        required=frozenset(required),
        positional=tuple(positional),
    )


def _fields_from_typeddict(cls: Any) -> _Fields:
    keys = frozenset(cls.__required_keys__) | frozenset(cls.__optional_keys__)
    return _Fields(accepted=keys, required=frozenset(cls.__required_keys__), positional=())


def _check_columns(cls: Any, names: tuple[str, ...], spec: _Fields) -> None:
    problems: list[str] = []
    duplicates = sorted(name for name, count in Counter(names).items() if count > 1)
    if duplicates:
        problems.append(f"duplicate column(s): {', '.join(duplicates)}")
    missing = sorted(spec.required.difference(names))
    if missing:
        problems.append(f"missing required field(s): {', '.join(missing)}")
    if spec.accepted is not None:
        unexpected = [n for n in names if n not in spec.accepted]
        if unexpected:
            problems.append(f"unexpected column(s): {', '.join(unexpected)}")
    if problems:
        hint = ""
        if "?column?" in names:
            hint = " (hint: name computed columns with AS)"
        raise MappingError(
            f"cannot map columns ({', '.join(names)}) to {_describe(cls)}: "
            f"{'; '.join(problems)}{hint}"
        )


def _compile_call(cls: Any, names: tuple[str, ...], spec: _Fields) -> RowMaker[Any]:
    """Build a function turning a row into ``cls(...)`` without per-row introspection."""
    if names == spec.positional[: len(names)]:
        # Columns come in the order of the constructor parameters.
        def by_position(row: Sequence[Any]) -> Any:
            return cls(*row)

        return by_position

    if all(n.isidentifier() and not keyword.iskeyword(n) for n in names):
        # Generate `lambda row: cls(a=row[0], b=row[1])`: names are validated
        # identifiers, so nothing from the database can inject code here.
        arguments = ", ".join(f"{name}=row[{i}]" for i, name in enumerate(names))
        namespace: dict[str, Any] = {"cls": cls}
        exec(f"def make(row):\n    return cls({arguments})\n", namespace)
        maker: RowMaker[Any] = namespace["make"]
        return maker

    def by_keyword(row: Sequence[Any]) -> Any:
        return cls(**dict(zip(names, row, strict=True)))

    return by_keyword


@lru_cache(maxsize=2048)
def make_row_maker(cls: Any, names: tuple[str, ...]) -> RowMaker[Any]:
    """Return a function building a ``cls`` from a row with columns ``names``.

    Raises :class:`~poseidon.MappingError` if the columns do not match ``cls``.
    """
    if cls is tuple:
        return tuple

    if cls is dict:
        _check_columns(cls, names, _Fields(accepted=None, required=frozenset(), positional=()))

        def as_dict(row: Sequence[Any]) -> dict[str, Any]:
            return dict(zip(names, row, strict=True))

        return as_dict

    if not isinstance(cls, type):
        raise MappingError(f"cannot map rows to {cls!r}: expected a class")

    if is_typeddict(cls):
        _check_columns(cls, names, _fields_from_typeddict(cls))

        def as_typeddict(row: Sequence[Any]) -> dict[str, Any]:
            return dict(zip(names, row, strict=True))

        return as_typeddict

    if _is_scalar(cls):
        if len(names) != 1:
            raise MappingError(
                f"cannot map columns ({', '.join(names)}) to {_describe(cls)}: "
                f"a scalar type needs exactly one column, got {len(names)}"
            )

        def first_column(row: Sequence[Any]) -> Any:
            return row[0]

        return first_column

    spec = _fields_from_signature(cls)
    _check_columns(cls, names, spec)
    return _compile_call(cls, names, spec)


def row_factory(cls: type[T]) -> BaseRowFactory[T]:
    """Return a psycopg row factory producing ``cls`` instances.

    Usable directly with psycopg: ``conn.cursor(row_factory=row_factory(User))``.
    The columns are checked as soon as the query is executed, even when it
    returns no row.
    """

    target: Any = cls

    def factory(cursor: Any) -> RowMaker[T]:
        description = cursor.description
        if description is None:
            return _no_result
        maker: RowMaker[T] = make_row_maker(target, tuple(c.name for c in description))
        return maker

    return factory


def _no_result(row: Sequence[Any]) -> Any:  # pragma: no cover - never called by psycopg
    raise MappingError("the statement did not return rows")
