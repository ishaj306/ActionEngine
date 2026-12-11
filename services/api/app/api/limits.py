"""Per-user rate limits.

In-process, and therefore per-replica: two instances behind a load balancer
each allow the full quota. That is a real limitation and the honest place for
it to live is here rather than in a footnote -- the fix is a shared counter in
Redis or Postgres, and it belongs with the persistence work rather than ahead
of it.

What this does buy today is a bound on what one signed-in account can cost.
Analysis is CPU-bound and synchronous, so a loop uploading documents is enough
to make the service unusable for everyone else, and that needs no malice at all
-- a retry loop in somebody's script does it.
"""

from __future__ import annotations

import time
from collections import defaultdict, deque
from threading import Lock

from fastapi import HTTPException

__all__ = ["Limiter", "requests", "uploads"]

#: Checks between sweeps of users whose window has emptied. Without a sweep the
#: map keeps one entry per distinct caller for the life of the process.
_SWEEP_EVERY = 1024


class Limiter:
    """A fixed number of events per user per window."""

    def __init__(self, *, allowance: int, window_seconds: int, what: str) -> None:
        self.allowance = allowance
        self.window = window_seconds
        self.what = what
        self._events: dict[str, deque[float]] = defaultdict(deque)
        self._lock = Lock()
        self._checks = 0

    def check(self, user_id: str) -> None:
        """Record one event, or raise 429 with a retry hint."""
        now = time.monotonic()
        with self._lock:
            self._checks += 1
            if self._checks % _SWEEP_EVERY == 0:
                self._sweep(now)
            seen = self._events[user_id]
            while seen and now - seen[0] > self.window:
                seen.popleft()

            if len(seen) >= self.allowance:
                wait = int(self.window - (now - seen[0])) + 1
                raise HTTPException(
                    status_code=429,
                    detail=(
                        f"Too many {self.what}. The limit is {self.allowance} "
                        f"per {self.window // 60} minutes."
                    ),
                    headers={"Retry-After": str(wait)},
                )
            seen.append(now)

    def _sweep(self, now: float) -> None:
        """Forget users with no event inside the window. Caller holds the lock."""
        stale = [
            user
            for user, seen in self._events.items()
            if not seen or now - seen[-1] > self.window
        ]
        for user in stale:
            del self._events[user]

    def tracked_users(self) -> int:
        with self._lock:
            return len(self._events)

    def reset(self) -> None:
        with self._lock:
            self._events.clear()


#: Analysis is CPU-bound and runs synchronously, so uploads are the expensive
#: verb and get the tighter limit.
uploads = Limiter(allowance=30, window_seconds=3600, what="uploads")

#: Everything else is a dictionary lookup and a re-analysis of text already in
#: memory; the ceiling is here to stop a runaway client, not to ration use.
requests = Limiter(allowance=300, window_seconds=3600, what="requests")
