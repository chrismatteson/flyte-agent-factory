"""The test lane's wall budget, queue bounds and uncertain-outcome error.

Shared by the launcher and the controller.
"""

from __future__ import annotations

import time
from collections.abc import Callable
from datetime import timedelta

#: How long a shard's spot placement may queue before it goes on-demand. Short on purpose: spot places
#: quickly or not at all (2 CPUs in 5 s, 4 in 12 s, 8 in 160 s on this cluster).
QUEUE_BOUND = timedelta(minutes=2)
#: The on-demand placement after that: the scarce pool, so a longer wait, but still bounded.
ON_DEMAND_QUEUE_BOUND = timedelta(minutes=3)


class LaneUncertain(RuntimeError):
    """The child may still run, so another attempt is unsafe."""


class Budget:
    """The lane's wall budget; a placement's `max_runtime` is what is left of it after its queue bound."""

    def __init__(self, total_s: float, clock: Callable[[], float] = time.monotonic) -> None:
        self.total_s = total_s
        self._end = clock() + total_s
        self._clock = clock

    def left_s(self) -> float:
        """Return the seconds left of the budget now."""
        return self._end - self._clock()

    def runtime_s(self, spot: bool) -> int:
        """Return the seconds an attempt placed on spot (or on-demand) now may run, in whole minutes.

        What is left now less the attempt's queue bound, so that an attempt that waits its whole bound and
        then runs its whole runtime still ends within the budget. Below `MIN_RUNTIME_S` (even negative) there
        is no time for the attempt: the caller does not submit it.
        """
        bound = QUEUE_BOUND if spot else ON_DEMAND_QUEUE_BOUND
        return int((self.left_s() - bound.total_seconds()) // 60) * 60

    def runtime_after_spot_wait_s(self) -> int:
        """Return the seconds an on-demand attempt would get if it were submitted after a full spot wait."""
        waited = QUEUE_BOUND + ON_DEMAND_QUEUE_BOUND
        return int((self.left_s() - waited.total_seconds()) // 60) * 60
