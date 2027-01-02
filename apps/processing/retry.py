from __future__ import annotations

import random
from collections.abc import Callable
from datetime import timedelta

from apps.core.errors import definition_for

BACKOFF_INITIAL_SECONDS = 1.0
BACKOFF_MAX_SECONDS = 300.0
BACKOFF_JITTER_FRACTION = 0.25


def is_retryable_error(code: str) -> bool:
    """Whether the catalogue marks this failure as worth repeating.

    Unknown codes are terminal. A policy that treats an unrecognised failure as
    transient can turn a programming error into an endless loop, so making a code
    retryable has to be deliberate.
    """

    return definition_for(code).retryable


def retry_delay(
    attempt_count: int,
    *,
    jitter: Callable[[float, float], float] = random.uniform,
) -> timedelta:
    """Return a bounded exponential delay with additive positive jitter."""

    if attempt_count < 1:
        raise ValueError("Attempt count must be positive.")
    base = min(
        BACKOFF_MAX_SECONDS,
        BACKOFF_INITIAL_SECONDS * (2 ** (attempt_count - 1)),
    )
    jitter_limit = min(
        base * BACKOFF_JITTER_FRACTION,
        max(BACKOFF_MAX_SECONDS - base, 0.0),
    )
    jitter_seconds = min(max(jitter(0.0, jitter_limit), 0.0), jitter_limit)
    return timedelta(seconds=min(base + jitter_seconds, BACKOFF_MAX_SECONDS))
