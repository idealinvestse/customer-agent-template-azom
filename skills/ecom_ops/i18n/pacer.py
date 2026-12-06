"""Thread-safe RPM/TPM token-bucket pacer with Retry-After backoff & jitter.

Prevents bulk localization runs from tripping the shared cross-process
``model_router.circuit_breaker`` 429 route lock used by live support/chat.
"""

from __future__ import annotations

import random
import threading
import time
from collections.abc import Callable


class TokenBucketPacer:
    """Dual token bucket enforcing requests-per-minute (RPM) and tokens-per-minute (TPM)."""

    def __init__(
        self,
        *,
        rpm_limit: int = 20,
        tpm_limit: int = 80000,
        base_backoff_s: float = 2.0,
        max_backoff_s: float = 60.0,
        clock: Callable[[], float] | None = None,
        sleep_fn: Callable[[float], None] | None = None,
        jitter_fn: Callable[[float, float], float] | None = None,
    ) -> None:
        self.rpm_limit = max(1, int(rpm_limit))
        self.tpm_limit = max(100, int(tpm_limit))
        self.base_backoff_s = max(0.01, float(base_backoff_s))
        self.max_backoff_s = max(self.base_backoff_s, float(max_backoff_s))
        self._clock = clock or time.monotonic
        self._sleep = sleep_fn or time.sleep
        self._jitter = jitter_fn or random.uniform

        self._lock = threading.Lock()
        now = self._clock()
        self._req_tokens: float = float(self.rpm_limit)
        self._tok_tokens: float = float(self.tpm_limit)
        self._last_refill: float = now
        self._cooldown_until: float = 0.0
        self._consecutive_429: int = 0
        self.total_slept_s: float = 0.0
        self.total_acquires: int = 0

    def _refill_locked(self, now: float) -> None:
        elapsed = max(0.0, now - self._last_refill)
        if elapsed <= 0:
            return
        self._req_tokens = min(
            float(self.rpm_limit),
            self._req_tokens + elapsed * (self.rpm_limit / 60.0),
        )
        self._tok_tokens = min(
            float(self.tpm_limit),
            self._tok_tokens + elapsed * (self.tpm_limit / 60.0),
        )
        self._last_refill = now

    def acquire(self, estimated_tokens: int = 1000) -> float:
        """Block until RPM, TPM, and any active 429 cooldown allow one call.

        Returns total seconds waited during this acquire.
        """
        needed_tokens = float(max(1, min(int(estimated_tokens), self.tpm_limit)))
        waited = 0.0
        while True:
            wait_s = 0.0
            with self._lock:
                now = self._clock()
                self._refill_locked(now)
                if now < self._cooldown_until:
                    wait_s = self._cooldown_until - now
                elif self._req_tokens >= 1.0 and self._tok_tokens >= needed_tokens:
                    self._req_tokens -= 1.0
                    self._tok_tokens -= needed_tokens
                    self.total_acquires += 1
                    return waited
                else:
                    req_wait = (
                        (1.0 - self._req_tokens) / (self.rpm_limit / 60.0)
                        if self._req_tokens < 1.0
                        else 0.0
                    )
                    tok_wait = (
                        (needed_tokens - self._tok_tokens) / (self.tpm_limit / 60.0)
                        if self._tok_tokens < needed_tokens
                        else 0.0
                    )
                    wait_s = max(req_wait, tok_wait, 0.01)
            self._sleep(wait_s)
            waited += wait_s
            with self._lock:
                self.total_slept_s += wait_s

    def record_success(self) -> None:
        with self._lock:
            self._consecutive_429 = 0

    def record_rate_limit(self, retry_after_s: float | None = None) -> float:
        """Apply Retry-After or exponential backoff + jitter cooldown; returns cooldown seconds."""
        with self._lock:
            self._consecutive_429 += 1
            if retry_after_s is not None and retry_after_s > 0:
                base = min(float(retry_after_s), self.max_backoff_s)
            else:
                base = min(
                    self.base_backoff_s * (2 ** (self._consecutive_429 - 1)),
                    self.max_backoff_s,
                )
            jitter = max(0.0, float(self._jitter(0.0, min(1.0, base * 0.25))))
            cooldown = min(self.max_backoff_s, base + jitter)
            self._cooldown_until = max(self._cooldown_until, self._clock() + cooldown)
            return cooldown
