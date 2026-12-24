"""One index per (pool, layout) and independent clocks in each replica."""

import time
from dataclasses import dataclass
from enum import IntEnum
from struct import Struct
from typing import NamedTuple


def monotonic_ms() -> int:
    return time.monotonic_ns() // 1_000_000


@dataclass(frozen=True, slots=True)
class TableConfig:
    capacity: int
    ttl_ms: int
    negative_ttl_ms: int
    shards: int = 64
    scan_budget: int = 64

    def __post_init__(self) -> None:
        for n in (
            self.shards,
            self.capacity,
            self.ttl_ms,
            self.negative_ttl_ms,
            self.scan_budget,
        ):
            if type(n) is not int or n <= 0 or n >= 2**63:
                raise ValueError("expected positive table parameters")
        if self.shards > self.capacity or self.negative_ttl_ms >= self.ttl_ms:
            raise ValueError("check shards <= capacity and negative_ttl_ms < ttl_ms")


class Dram(IntEnum):
    UNKNOWN = 0
    ABSENT = 1
    PRESENT = 2


DISK, LOCAL_DISK, NOF = 1, 2, 4

# Key is the dictionary's bytes key. No object allocation per resident slice.
HEADER = Struct("<QQB7x")  # entry_id, view_id, referenced
SLICE = Struct("<QQQQBB6x")  # known, present, revision, deadline, pool_dram, media
REFERENCE_OFFSET = 16


class Ticket(NamedTuple):
    view_id: int
    entry_id: int
    expected_revision: int


@dataclass(frozen=True, slots=True)
class Snapshot:
    """An empty or failed response carries no evidence of absence."""

    sent_ms: int
    endpoints: tuple[str, ...] = ()
    media: int = 0
    error: str | None = None


class StaleView(Exception):
    """View changed during a scan, or an observation expired before reply."""
