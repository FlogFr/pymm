"""When and how Poseidon tries an operation again."""

from __future__ import annotations

import random
from dataclasses import dataclass

from .errors import ConnectionFailure, DatabaseError

__all__ = ["DEFAULT_RETRY", "NO_RETRY", "RetryPolicy"]


@dataclass(frozen=True, slots=True)
class RetryPolicy:
    """Retry transient errors with exponential backoff and jitter.

    Poseidon only retries when doing it again cannot apply a change twice:

    * **serialization failures, deadlocks and unavailable locks**: the server
      rolled the statement (or transaction) back, so it is always safe;
    * **a lost connection inside** :meth:`~poseidon.Database.run_transaction`:
      the transaction was not committed, so it is safe;
    * **a lost connection during a single statement** (``fetch_*``,
      ``execute``...): the server may have applied it, so it is retried only
      when ``retry_on_connection_lost`` is ``True`` — enable it if your
      statements are idempotent (reads, upserts...);
    * **a lost connection during COMMIT** is never retried: Poseidon raises
      :class:`~poseidon.TransactionOutcomeUnknown` instead.

    Attributes:
        attempts: total number of attempts, the first one included (``1``
            disables retries).
        initial_delay: maximum delay, in seconds, before the second attempt.
        max_delay: upper bound of the delay between two attempts.
        multiplier: growth factor of the delay after each attempt.
        jitter: randomise delays ("full jitter") so that clients that failed
            together do not retry together.
        retry_on_connection_lost: also retry single statements interrupted by
            a connection failure.
    """

    attempts: int = 3
    initial_delay: float = 0.05
    max_delay: float = 2.0
    multiplier: float = 2.0
    jitter: bool = True
    retry_on_connection_lost: bool = False

    def __post_init__(self) -> None:
        if self.attempts < 1:
            raise ValueError("attempts must be >= 1")
        if self.initial_delay < 0 or self.max_delay < 0:
            raise ValueError("delays must be >= 0")
        if self.multiplier < 1:
            raise ValueError("multiplier must be >= 1")

    def delay(self, attempt: int) -> float:
        """Seconds to wait after the failed attempt number ``attempt`` (1-based)."""
        ceiling = min(self.max_delay, self.initial_delay * self.multiplier ** (attempt - 1))
        if self.jitter:
            return random.uniform(0, ceiling)  # not cryptographic
        return ceiling

    def should_retry(self, exc: BaseException, attempt: int, *, in_transaction: bool) -> bool:
        """Whether to try again after ``exc`` ended the attempt number ``attempt``.

        ``in_transaction`` is ``True`` when ``exc`` interrupted the body of a
        transaction that was therefore not committed.
        """
        if attempt >= self.attempts:
            return False
        if not isinstance(exc, DatabaseError) or not exc.transient:
            return False
        if isinstance(exc, ConnectionFailure):
            return in_transaction or self.retry_on_connection_lost
        return True


NO_RETRY = RetryPolicy(attempts=1)
"""A policy that never retries."""

DEFAULT_RETRY = RetryPolicy()
"""The default policy: up to 3 attempts, only when it is safe."""
