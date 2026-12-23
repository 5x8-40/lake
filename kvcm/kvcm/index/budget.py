"""Single event-loop owner. Rates are pool totals; each replica has a fixed share."""

import time
from collections.abc import Callable
from dataclasses import dataclass


@dataclass(frozen=True, slots=True)
class Limits:
    keys_per_s: int
    gets_per_s: int
    bytes_per_s: int
    inflight: int
    response_bytes: int
    replicas: int = 2
    queue_keys: int = 16384
    batch_keys: int = 64
    timeout_ms: int = 1000

    def __post_init__(self) -> None:
        for name in self.__slots__:
            n = getattr(self, name)
            if type(n) is not int or n <= 0:
                raise ValueError(f"invalid budget: {name}")
        if self.replicas > 8:
            raise ValueError("at most 8 replica processes per pool")
        if min(self.gets_per_s, self.keys_per_s, self.inflight) < self.replicas:
            raise ValueError("each replica needs at least one GET, key and worker")
        if self.bytes_per_s // self.replicas < 8192 + self.response_bytes + 1:
            raise ValueError("per replica byte budget must cover one bounded GET")


class Budget:
    """Reserve the request line and maximum response body, refund unused bytes."""

    def __init__(self, limits: Limits, clock: Callable[[], float] = time.monotonic):
        self.limits = limits
        self.clock = clock
        self.max_inflight = limits.inflight // limits.replicas
        self.rates = tuple(
            x / limits.replicas
            for x in (limits.keys_per_s, limits.gets_per_s, limits.bytes_per_s)
        )
        self.tokens = list(self.rates)
        self.last = clock()
        self.inflight = 0
        self.keys = self.gets = self.charged_bytes = 0

    def reserve(self, keys: int, request_bytes: int) -> bool:
        if self.inflight >= self.max_inflight:
            return False
        now = self.clock()
        size = request_bytes + self.limits.response_bytes + 1
        costs = (keys, 1, size)
        for i, rate in enumerate(self.rates):
            self.tokens[i] = min(rate, self.tokens[i] + (now - self.last) * rate)
        self.last = now
        if any(t < c for t, c in zip(self.tokens, costs)):
            return False
        for i, cost in enumerate(costs):
            self.tokens[i] -= cost
        self.keys += keys
        self.gets += 1
        self.charged_bytes += size
        self.inflight += 1
        return True

    def finish(self, body_bytes: int | None) -> None:
        self.inflight -= 1
        if body_bytes is not None:
            refund = self.limits.response_bytes + 1 - body_bytes
            self.tokens[2] = min(self.rates[2], self.tokens[2] + refund)
            self.charged_bytes -= refund
