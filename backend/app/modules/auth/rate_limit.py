from math import ceil
from time import monotonic

from fastapi import HTTPException, Request

ATTEMPTS_PER_WINDOW = 10
WINDOW_SECONDS = 60
MAX_TRACKED_CLIENTS = 1024


class AuthAttemptLimiter:
    def __init__(self) -> None:
        self._windows: dict[str, tuple[float, int]] = {}

    def retry_after(self, address: str) -> int | None:
        now = monotonic()
        # Insertion order is deadline order because every window has the same duration.
        while self._windows:
            oldest = next(iter(self._windows))
            if self._windows[oldest][0] > now:
                break
            del self._windows[oldest]

        window = self._windows.get(address)
        if window is None:
            if len(self._windows) >= MAX_TRACKED_CLIENTS:
                earliest_deadline, _ = next(iter(self._windows.values()))
                return ceil(earliest_deadline - now)
            window = now + WINDOW_SECONDS, 0

        deadline, attempts = window
        if attempts >= ATTEMPTS_PER_WINDOW:
            return ceil(deadline - now)
        self._windows[address] = deadline, attempts + 1
        return None


async def limit_auth_attempts(request: Request) -> None:
    limiter: AuthAttemptLimiter = request.app.state.auth_attempts
    address = request.client.host if request.client else "unknown"
    retry_after = limiter.retry_after(address)
    if retry_after is not None:
        raise HTTPException(
            status_code=429,
            detail="Too many authentication attempts",
            headers={"Retry-After": str(retry_after)},
        )
