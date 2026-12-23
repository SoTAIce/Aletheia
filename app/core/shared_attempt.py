"""One thread tries at a time; the threads that waited for a failed try get that failure (D-142)."""

from collections.abc import Iterator
from contextlib import contextmanager
import threading


class SharedAttempt:
    """A lock for work that is slow to fail, such as connecting to a service that is down.

    With a plain lock every waiting thread would try again and wait out the same deadline in turn.
    Someone who arrives after the failure does try again. `lock` is for short work on the same state.
    """

    def __init__(self, share: type[Exception] = Exception) -> None:
        self.lock = threading.RLock()
        self._share = share
        self._failures = 0
        self._error: Exception | None = None

    @contextmanager
    def __call__(self) -> Iterator[None]:
        arrived = self._failures
        with self.lock:
            if self._failures != arrived and self._error is not None:
                raise self._error
            try:
                yield
            except self._share as exc:
                self._failures += 1
                self._error = exc
                raise
            self._error = None
