from __future__ import annotations

import threading
import time
from dataclasses import dataclass
from typing import Dict, Optional, Tuple


@dataclass
class RateLimitError(Exception):
    code: str
    message: str
    data: Dict[str, object]


class FixedWindowRateLimiter:
    """
    Simple fixed-window limiter: max N events per window_seconds per key.
    In-memory only (resets on restart). Expired windows are evicted; when the
    store is full, new keys are rejected.
    """

    def __init__(self, max_keys: int = 10_000) -> None:
        # key -> (window_start_epoch_sec, count)
        self._lock = threading.Lock()
        self._state: Dict[str, Tuple[int, int]] = {}
        self._expires_at: Dict[str, int] = {}
        self._max_keys = max(0, max_keys)
        self._last_sweep: Optional[int] = None

    def _evict_expired(self, now: int) -> None:
        for key in [k for k, expires in self._expires_at.items() if now >= expires]:
            self._expires_at.pop(key, None)
            self._state.pop(key, None)
        self._last_sweep = now

    def check(self, *, key: str, limit: int, window_seconds: int) -> None:
        if limit <= 0:
            return
        with self._lock:
            now = int(time.time())
            window_start = now - (now % window_seconds)
            if self._last_sweep != now:
                self._evict_expired(now)
            prev = self._state.get(key)
            if not prev or prev[0] != window_start:
                if key not in self._state and len(self._state) >= self._max_keys:
                    self._evict_expired(now)
                    if len(self._state) >= self._max_keys:
                        raise RateLimitError(
                            code="rate_limited",
                            message="Rate limit exceeded.",
                            data={"key": key, "limit": limit, "window_seconds": window_seconds, "count": 0},
                        )
                self._state[key] = (window_start, 1)
                self._expires_at[key] = window_start + window_seconds
                return
            count = prev[1] + 1
            self._state[key] = (window_start, count)
            if count > limit:
                raise RateLimitError(
                    code="rate_limited",
                    message="Rate limit exceeded.",
                    data={"key": key, "limit": limit, "window_seconds": window_seconds, "count": count},
                )
