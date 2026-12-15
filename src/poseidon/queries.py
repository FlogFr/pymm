"""Keep SQL in ``.sql`` files and load it as named queries.

A file holds one query, named after the file, or several queries each
introduced by a ``-- name: <identifier>`` line. Comment lines right after the
name become the documentation of the query::

    -- name: computers_by_visibility
    -- Computers, filtered on their public flag.
    SELECT name, ip FROM computer WHERE public = %(public)s;

    -- name: computer_by_ip
    SELECT name, ip FROM computer WHERE ip = %s;

Then::

    queries = Queries.from_file("sql/computers.sql")
    db.fetch_all(Computer, queries.computers_by_visibility, {"public": True})

A :class:`NamedQuery` is a ``str``: it can be given to every Poseidon and
psycopg method. Its name and location appear in Poseidon error messages.
"""

from __future__ import annotations

import re
from collections.abc import Iterator, Mapping
from itertools import pairwise
from pathlib import Path
from typing import Self

__all__ = ["NamedQuery", "Queries", "QueryFileError"]

_NAME_RE = re.compile(r"^\s*--\s*name\s*:\s*(?P<name>\S+)\s*$", re.IGNORECASE)


class QueryFileError(ValueError):
    """A ``.sql`` file cannot be parsed into named queries."""


class NamedQuery(str):
    """A SQL query with a name, documentation and source location."""

    name: str
    doc: str
    source: str

    def __new__(cls, sql: str, *, name: str, doc: str = "", source: str = "") -> Self:
        query = super().__new__(cls, sql)
        query.name = name
        query.doc = doc
        query.source = source
        return query

    def __repr__(self) -> str:
        where = f" from {self.source}" if self.source else ""
        return f"<NamedQuery {self.name!r}{where}>"

    def __reduce__(self) -> tuple[object, ...]:
        return (_rebuild, (str(self), self.name, self.doc, self.source))


def _rebuild(sql: str, name: str, doc: str, source: str) -> NamedQuery:
    return NamedQuery(sql, name=name, doc=doc, source=source)


def _check_name(name: str, where: str) -> str:
    if not name.isidentifier():
        raise QueryFileError(f"{where}: invalid query name {name!r} (expected an identifier)")
    if name.startswith("_"):
        raise QueryFileError(f"{where}: query names cannot start with '_' ({name!r})")
    return name


def _parse(text: str, *, default_name: str | None, origin: str) -> list[NamedQuery]:
    lines = text.splitlines()
    starts = [(i, m.group("name")) for i, line in enumerate(lines) if (m := _NAME_RE.match(line))]

    if not starts:
        sql = text.strip()
        if default_name is None:
            raise QueryFileError(f"{origin}: no '-- name: <query>' marker found")
        if not sql:
            raise QueryFileError(f"{origin}: empty query")
        name = _check_name(default_name, origin)
        return [NamedQuery(sql, name=name, source=f"{origin}:1")]

    preamble = lines[: starts[0][0]]
    if any(line.strip() and not line.strip().startswith("--") for line in preamble):
        raise QueryFileError(f"{origin}: SQL found before the first '-- name:' marker")

    queries: list[NamedQuery] = []
    bounds = [*starts, (len(lines), "")]
    for (start, name), (end, _) in pairwise(bounds):
        where = f"{origin}:{start + 1}"
        _check_name(name, where)
        body = lines[start + 1 : end]
        doc_lines: list[str] = []
        while body and body[0].strip().startswith("--"):
            doc_lines.append(body.pop(0).strip()[2:].strip())
        sql = "\n".join(body).strip()
        if not sql:
            raise QueryFileError(f"{where}: query {name!r} is empty")
        queries.append(NamedQuery(sql, name=name, doc="\n".join(doc_lines), source=where))
    return queries


class Queries(Mapping[str, NamedQuery]):
    """A read-only collection of named queries, reachable as attributes or keys."""

    def __init__(self, queries: Mapping[str, str] | None = None) -> None:
        self._queries: dict[str, NamedQuery] = {}
        for name, sql in (queries or {}).items():
            query = sql if isinstance(sql, NamedQuery) else NamedQuery(sql, name=name)
            self._add(_check_name(name, "Queries()"), query)

    def _add(self, name: str, query: NamedQuery) -> None:
        if hasattr(Queries, name):
            where = query.source or "Queries()"
            raise QueryFileError(
                f"{where}: query name {name!r} clashes with a method of Queries, rename it"
            )
        if name in self._queries:
            previous = self._queries[name].source or "another source"
            here = query.source or "another source"
            raise QueryFileError(f"{here}: query {name!r} is already defined in {previous}")
        self._queries[name] = query

    @classmethod
    def from_string(cls, text: str, *, name: str | None = None, origin: str = "<string>") -> Self:
        """Parse ``text``; ``name`` names the query when there is no marker."""
        queries = cls()
        for query in _parse(text, default_name=name, origin=origin):
            queries._add(query.name, query)
        return queries

    @classmethod
    def from_file(cls, path: str | Path, *, encoding: str = "utf-8") -> Self:
        """Load the queries of one ``.sql`` file."""
        path = Path(path)
        return cls.from_string(path.read_text(encoding=encoding), name=path.stem, origin=str(path))

    @classmethod
    def from_directory(
        cls, path: str | Path, *, pattern: str = "*.sql", encoding: str = "utf-8"
    ) -> Self:
        """Load the queries of every file of ``path`` matching ``pattern``."""
        path = Path(path)
        if not path.is_dir():
            raise QueryFileError(f"{path}: not a directory")
        queries = cls()
        for file in sorted(path.glob(pattern)):
            if file.is_file():
                for query in cls.from_file(file, encoding=encoding).values():
                    queries._add(query.name, query)
        return queries

    def __getattr__(self, name: str) -> NamedQuery:
        if name.startswith("_"):
            raise AttributeError(name)
        try:
            return self._queries[name]
        except KeyError:
            raise AttributeError(f"no query named {name!r}") from None

    def __getitem__(self, name: str) -> NamedQuery:
        return self._queries[name]

    def __iter__(self) -> Iterator[str]:
        return iter(self._queries)

    def __len__(self) -> int:
        return len(self._queries)

    def __dir__(self) -> list[str]:
        return [*super().__dir__(), *self._queries]

    def __repr__(self) -> str:
        return f"<Queries {sorted(self._queries)}>"
