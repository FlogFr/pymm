# Changelog

All notable changes to this project are documented here. The project follows
[Semantic Versioning](https://semver.org/).

## 0.1.0 — unreleased

Complete rewrite of Pymm 0.1.1a0 (2016) as **Poseidon** (`poseidon-pg` on PyPI,
`import poseidon`), aligned with the Haskell Poseidon library. Nothing from the
Pymm API is kept.

### Added

- `Database` and `AsyncDatabase`: same API in sync and asyncio flavours, on top
  of psycopg 3 and psycopg-pool.
- Query methods: `fetch_all`, `fetch_one`, `fetch_optional`, `fetch_value`,
  `stream` (chunked, cancellable), `execute`, `execute_many` (atomic,
  pipelined), `copy_records` (`COPY`).
- Row mapping, by column name, to dataclasses, attrs classes, pydantic models,
  `NamedTuple`, `TypedDict`, plain classes, `dict`, `tuple` and scalar types,
  with strict column checks (`MappingError`) and cached row builders;
  `register_scalar_type()` and `row_factory()` for plain psycopg.
- Transactions: `transaction()` (isolation level, read-only, deferrable,
  `force_rollback`), savepoints, `Rollback`, and `run_transaction()` which
  retries the whole transaction on transient errors.
- Resilience: connection health checks, transparent replacement of dead
  connections, `RetryPolicy` (exponential backoff with jitter, safe-only by
  default), `TransactionOutcomeUnknown` for commits interrupted by a connection
  loss, `connect_timeout` / `statement_timeout` / `lock_timeout` /
  `idle_in_transaction_timeout`, rotating credentials (`password=callable`),
  libpq multi-host failover.
- Error hierarchy translated from SQLSTATE codes, with server diagnostics, and
  `register_error()` to map custom codes to custom exceptions.
- Named queries loaded from `.sql` files (`Queries`).
- Python 3.14 template strings (t-strings) as queries.
- Typed package (`py.typed`), checked with `mypy --strict`.
- CI on GitHub Actions: Python 3.11 to 3.14, PostgreSQL 15 to 18, oldest
  supported dependencies, server restart test.

### Changed

- License: BSD 3-Clause (was GPLv3, "CC" in some files).
- Packaging: `pyproject.toml` (hatchling), `src/` layout; Python 2, `six`,
  Travis CI and the custom `setup.py test` command are gone.

### Removed

- The Pymm API (`Pymm`, `PymmSession`, `PymmProjection`, `PymmDjango`) and the
  `pymm` command, which did nothing yet.
