# Poseidon

**Simple, extensible, SQL-first PostgreSQL access for Python.**
Write SQL, get typed Python objects back. *Poseidon is not an ORM.*

```python
from dataclasses import dataclass
from ipaddress import IPv4Address

from poseidon import Database


@dataclass
class Computer:
    name: str
    ip: IPv4Address


db = Database("postgresql://app@localhost/app")

computers = db.fetch_all(Computer, "SELECT name, ip FROM computer WHERE public = %s", [True])
# -> list[Computer], checked and typed
```

- **SQL is the interface.** No query builder, no hidden queries: the SQL you
  write is the SQL that runs, so you keep the whole power of PostgreSQL.
- **Typed results.** Rows become your dataclasses, attrs classes, pydantic
  models, `NamedTuple`s, `TypedDict`s or plain classes. Columns are matched by
  name, and a query that drifts away from its type fails loudly, even when it
  returns no row.
- **Sync and async**, with the same API (`Database` / `AsyncDatabase`).
- **Resilient by default**: connection pool with health checks, transparent
  replacement of dead connections, safe automatic retries, timeouts, failover.
- **Fast**: built on [psycopg 3](https://www.psycopg.org/psycopg3/): binary
  protocol, prepared statements, pipelining, `COPY`, chunked streaming.
- **Extensible**: plug any PostgreSQL type (PostGIS, pgvector, enums...) and
  map your own SQLSTATE codes to your own exceptions.

> Poseidon started in 2016 as *Pymm* (inspired by [Pomm](http://www.pomm-project.org/)),
> and shares its design with the [Haskell Poseidon](https://github.com/FlogFr/poseidon) library.

## Installation

```console
pip install "poseidon-pg[binary]"
```

The `binary` extra brings a pre-compiled libpq. Use `poseidon-pg[c]` to build
against the system libpq, or plain `poseidon-pg` if psycopg is already set up.

Requirements: Python 3.11+, PostgreSQL 15+ (older servers usually work but are
not tested), psycopg 3.2+ and psycopg-pool 3.3+.

## Querying

| Method | Returns |
| --- | --- |
| `fetch_all(cls, sql, params)` | every row, as a `list[cls]` |
| `fetch_one(cls, sql, params)` | exactly one row (else `NoResultError` / `MultipleResultsError`) |
| `fetch_optional(cls, sql, params)` | one row or `None` (else `MultipleResultsError`) |
| `fetch_value(sql, params)` | the single value of a one-row, one-column result |
| `stream(cls, sql, params)` | an iterator over a large result, received in chunks |
| `execute(sql, params)` | the number of affected rows |
| `execute_many(sql, params_seq)` | runs a statement for each set of parameters, atomically, pipelined |
| `copy_records(table, records, columns=...)` | bulk-loads rows with `COPY` |

Parameters use psycopg placeholders, `%s` or `%(name)s`, and are always sent
separately from the SQL: values never get spliced into the query. On Python
3.14 (with psycopg 3.3+) you can also use template strings, which are turned
into parameters too:

```python
db.fetch_one(User, t"SELECT id, name FROM users WHERE email = {email}")
```

### What a row can become

| Target | Each row becomes |
| --- | --- |
| a dataclass, attrs class, pydantic model, `NamedTuple`, or any class taking the fields as arguments | an instance: `cls(column=value, ...)` |
| a `TypedDict` | a `dict` with the declared keys |
| `dict` / `tuple` | a `dict` keyed by column name / a tuple |
| a scalar type: `int`, `str`, `UUID`, `Decimal`, `datetime`, an `Enum`... | the value of the single column |

Columns are matched by name: every column must match a field (unless the
constructor takes `**kwargs`) and every field without a default needs a column.

```python
db.fetch_all(Computer, "SELECT computer_id, name, ip FROM computer")
# MappingError: cannot map columns (computer_id, name, ip) to Computer:
#               unexpected column(s): computer_id
```

### Async

```python
from poseidon import AsyncDatabase

async with AsyncDatabase("postgresql://app@localhost/app") as db:
    users = await db.fetch_all(User, "SELECT id, name FROM users")
    async for event in db.stream(Event, "SELECT * FROM events"):
        ...
```

### SQL files

Keep SQL in `.sql` files, where editors and linters understand it:

```sql
-- sql/computers.sql

-- name: by_visibility
-- Computers, filtered on their public flag.
SELECT name, ip FROM computer WHERE public = %(public)s;

-- name: by_ip
SELECT name, ip FROM computer WHERE ip = %s;
```

```python
from poseidon import Queries

queries = Queries.from_directory("sql")  # or Queries.from_file(...)
db.fetch_all(Computer, queries.by_visibility, {"public": True})
```

A file without `-- name:` markers holds a single query named after the file.
Error messages name the query and its location (`query 'by_ip' (sql/computers.sql:6)`).

## Transactions

```python
with db.transaction() as tx:  # committed at the end of the block,
    tx.execute("UPDATE account SET ...")  # rolled back if it raises
    with tx.savepoint():  # nested: rolls back on its own
        ...

with db.transaction(isolation="serializable", read_only=True) as tx:
    report = tx.fetch_all(Line, "...")
```

To retry a transaction when PostgreSQL asks for it (serialization failure,
deadlock...), give it as a function to `run_transaction()`:

```python
def transfer(tx):
    tx.execute("UPDATE account SET balance = balance - %s WHERE id = %s", [amount, src])
    tx.execute("UPDATE account SET balance = balance + %s WHERE id = %s", [amount, dst])
    return tx.fetch_value("SELECT balance FROM account WHERE id = %s", [src])


balance = db.run_transaction(transfer, isolation="serializable")
```

The function is re-run as a whole, so it must not have side effects outside
the database. If the connection is lost *while committing*, nobody can know
whether the transaction was applied: Poseidon raises `TransactionOutcomeUnknown`
and never retries it on its own.

## Resilience

Out of the box, a `Database`:

- opens its connections lazily, in the background, and keeps `min_size` of them ready;
- **checks each connection before handing it out**: connections killed by a
  server restart, a failover or a firewall are replaced transparently;
- recycles connections (`max_lifetime`, `max_idle`) and reconnects with backoff;
- uses `autocommit` connections: no forgotten transaction ever stays
  `idle in transaction`;
- limits the time to connect (`connect_timeout=10`) and to get a connection
  (`timeout=30`, then `PoolTimeout`).

**Retries** follow a `RetryPolicy` (default: 3 attempts, exponential backoff
with jitter) and only happen when trying again cannot apply a change twice:

| Error | Single statement | `run_transaction()` |
| --- | --- | --- |
| serialization failure, deadlock, lock not available | retried | retried |
| connection lost | retried only with `retry_on_connection_lost=True` (idempotent statements) | retried (nothing was committed) |
| connection lost during `COMMIT` | — | `TransactionOutcomeUnknown`, never retried |

```python
from poseidon import Database, RetryPolicy

db = Database(
    "host=pg1,pg2 target_session_attrs=read-write dbname=app",  # libpq failover
    statement_timeout=30,  # seconds, applied to every connection
    lock_timeout=5,
    idle_in_transaction_timeout=60,
    settings={"search_path": "app,public", "timezone": "UTC"},
    retry=RetryPolicy(attempts=5, max_delay=1.0),
    password=lambda: fetch_iam_token(),  # called for each new connection
)
```

## Errors

Errors from PostgreSQL are translated, from their SQLSTATE, into a small
stable hierarchy: `UniqueViolation`, `ForeignKeyViolation`, `SerializationFailure`,
`QueryCanceled`, `ConnectionFailure`, `UndefinedTable`... all subclasses of
`DatabaseError`, itself a `PoseidonError`. Each carries `sqlstate` and the
server's `diag` (constraint, table, column, detail, hint...). The psycopg
exception stays available as `__cause__`.

Map your own codes, e.g. those raised by your PL/pgSQL functions:

```python
import poseidon


@poseidon.register_error("P1002")  # RAISE ... USING ERRCODE = 'P1002'
class TokenExpired(poseidon.DatabaseError):
    pass
```

## Extending types

Anything psycopg can adapt, Poseidon can map. Register adapters on each new
connection with `configure`:

```python
from psycopg.types import TypeInfo
from psycopg.types.enum import EnumInfo, register_enum
from psycopg.types.shapely import register_shapely  # PostGIS <-> Shapely


def configure(conn):
    register_shapely(TypeInfo.fetch(conn, "geometry"), conn)
    register_enum(EnumInfo.fetch(conn, "mood"), conn, Mood)


db = Database(dsn, configure=configure)
db.fetch_all(Place, "SELECT name, geom FROM place")  # Place.geom is a shapely Point
```

To fetch values of such a type directly (`db.fetch_all(Point, "SELECT geom ...")`),
declare it as a scalar with `poseidon.register_scalar_type(Point)`.

## Escape hatches

Poseidon stays out of your way when you need psycopg itself:

```python
with db.connection() as conn:  # a raw psycopg connection from the pool
    ...
with db.transaction() as tx:
    tx.connection.execute(...)  # the raw connection, inside the transaction

cur = conn.cursor(row_factory=poseidon.row_factory(Computer))  # mapping with plain psycopg
```

## Compatibility notes

- **PgBouncer** in *transaction* pooling mode: session settings
  (`statement_timeout`, `settings=...`) cannot be applied per connection; set
  them on the role or database instead. With PgBouncer older than 1.21, pass
  `prepare_threshold=None`.
- Logs go to the `poseidon` logger (queries and timings at `DEBUG`, retries at
  `WARNING`) and to `psycopg.pool` for connection errors. Passwords are masked
  in `repr()`.

## Development

```console
uv sync                                                    # create .venv with dev tools
docker run -d -p 5432:5432 -e POSTGRES_PASSWORD=postgres postgres:18-alpine
uv run pytest                                              # POSEIDON_TEST_DSN to use another server
uv run ruff check . && uv run ruff format --check . && uv run mypy
```

Database tests are skipped when no server is reachable (CI sets
`POSEIDON_TEST_REQUIRE_DB=1` to make that an error).
`POSEIDON_TEST_RESTART_CMD` (e.g. `docker restart <container>`) enables the
server restart test.

## License

BSD 3-Clause, see [LICENSE](LICENSE).
