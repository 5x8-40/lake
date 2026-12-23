"""D8c table. A view owns its shards, so a swapped-out writer cannot reach the new table."""

import itertools
import threading
from collections import deque
from collections.abc import Callable, Iterable, Sequence
from dataclasses import dataclass
from typing import Any

from kvcm.engines.vllm.keys import IndexLayout

from .config import (
    HEADER,
    REFERENCE_OFFSET,
    SLICE,
    Dram,
    Snapshot,
    StaleView,
    TableConfig,
    Ticket,
    monotonic_ms,
)
from .directory import Directory
from .matcher import match


class _Shard:
    def __init__(self, capacity: int):
        self.capacity = capacity
        self.lock = threading.Lock()
        self.rows: dict[bytes, bytearray] = {}
        self.clock: deque[bytes] = deque()
        self.evictions = 0

    def evict(self, now: int, budget: int) -> int:
        """Caller holds lock. Check at most budget slots, giving cold live entries second priority."""
        victim = None
        examined = min(budget, len(self.clock))
        for _ in range(examined):
            key = self.clock.popleft()
            row = self.rows[key]
            if all(
                SLICE.unpack_from(row, off)[3] <= now
                for off in range(HEADER.size, len(row), SLICE.size)
            ):
                if victim is not None:
                    self.clock.append(victim)
                victim = key
                break
            if not row[REFERENCE_OFFSET] and victim is None:
                victim = key
            else:
                row[REFERENCE_OFFSET] = 0
                self.clock.append(key)
        if victim is None:
            return 0
        del self.rows[victim]
        self.evictions += 1
        return 1


@dataclass(frozen=True, slots=True)
class _View:
    version: int
    directory: Directory
    shards: tuple[_Shard, ...]


class IndexTable:
    """One layout per table. Six public operations; only apply can publish a hit."""

    def __init__(
        self,
        layout: IndexLayout,
        directory: Directory,
        config: TableConfig,
        clock: Callable[[], int] = monotonic_ms,
    ):
        self.layout = layout
        self.config = config
        self.clock = clock
        self._entries = itertools.count(1)
        self._view_lock = threading.Lock()
        self._retired: deque[_Shard] = deque()
        self._view = self._empty(1, directory)

    def _empty(self, version: int, directory: Directory) -> _View:
        if any(len(i.endpoints) != self.layout.slices for i in directory.instances):
            raise ValueError("one target endpoint per physical slice required")
        cap, extra = divmod(self.config.capacity, self.config.shards)
        return _View(
            version,
            directory,
            tuple(_Shard(cap + int(i < extra)) for i in range(self.config.shards)),
        )

    @property
    def view_id(self) -> int:
        return self._view.version

    @property
    def directory(self) -> Directory:
        return self._view.directory

    def stats(self) -> dict[str, int]:
        view = self._view
        return {
            "view_id": view.version,
            "entries": sum(len(s.rows) for s in view.shards),
            "retired_shards": len(self._retired),
            "evictions": sum(s.evictions for s in view.shards),
        }

    def switch_view(
        self, layout_id: str, new_view_id: int, new_directory: Directory
    ) -> None:
        self._check_layout(layout_id)
        new = self._empty(new_view_id, new_directory)
        with self._view_lock:
            old = self._view
            if new_view_id <= old.version:
                raise StaleView()
            self._view = new
        # Keep CPython from destroying a million rows on the switching thread
        # (or on the last HTTP reader). The owner drains retired shards on tick.
        self._retired.extend(s for s in old.shards if s.rows)

    def reclaim(self, budget: int = 2048) -> None:
        """Single background owner. Old-view scans are rejected before return."""
        while self._retired and budget > 0:
            shard = self._retired[0]
            with shard.lock:
                count = min(budget, len(shard.clock))
                for _ in range(count):
                    del shard.rows[shard.clock.popleft()]
                budget -= count
                if not shard.clock:
                    self._retired.popleft()

    def _check_layout(self, layout_id: str) -> None:
        if layout_id != self.layout.layout_id:
            raise ValueError("layout mismatch")

    def _shard(self, view: _View, digest: bytes) -> _Shard:
        if not isinstance(digest, bytes) or len(digest) != 32:
            raise ValueError("expected 32 byte digest")
        return view.shards[hash(digest) % len(view.shards)]

    def _offset(self, slice_idx: int) -> int:
        if type(slice_idx) is not int or not 0 <= slice_idx < self.layout.slices:
            raise ValueError("invalid slice")
        return HEADER.size + SLICE.size * slice_idx

    def touch_unknown(
        self,
        layout_id: str,
        digest: bytes,
        slice_idx: int,
        view_id: int,
        *,
        stored: bool = False,
    ) -> Ticket:
        self._check_layout(layout_id)
        view = self._view
        shard = self._shard(view, digest)
        offset = self._offset(slice_idx)
        with shard.lock:
            if view is not self._view or view.version != view_id:
                raise StaleView()
            row = shard.rows.get(digest)
            if row is None:
                if len(shard.rows) >= shard.capacity and not shard.evict(
                    self.clock(), self.config.scan_budget
                ):
                    raise BufferError("shard full")
                entry = next(self._entries)
                row = bytearray(HEADER.size + self.layout.slices * SLICE.size)
                HEADER.pack_into(row, 0, entry, view_id, 0)
                shard.rows[digest] = row
                shard.clock.append(digest)
                revision = 0
            else:
                entry = HEADER.unpack_from(row)[0]
                revision = SLICE.unpack_from(row, offset)[2]
                if not stored:
                    row[REFERENCE_OFFSET] = 1
            if stored:
                revision += 1
                SLICE.pack_into(row, offset, 0, 0, revision, 0, Dram.UNKNOWN, 0)
            return Ticket(view_id, entry, revision)

    def apply_slice_snapshot(
        self,
        layout_id: str,
        digest: bytes,
        slice_idx: int,
        ticket: Ticket,
        snapshot: Snapshot,
    ) -> bool:
        self._check_layout(layout_id)
        view = self._view
        shard = self._shard(view, digest)
        offset = self._offset(slice_idx)
        directory = view.directory
        present = directory.positions(snapshot.endpoints, slice_idx)
        with shard.lock:
            row = shard.rows.get(digest)
            if (
                view is not self._view
                or row is None
                or view.version != ticket.view_id
                or HEADER.unpack_from(row)[0] != ticket.entry_id
                or SLICE.unpack_from(row, offset)[2] != ticket.expected_revision
            ):
                return False
            now = self.clock()
            negative = snapshot.error == "OBJECT_NOT_FOUND" and not (
                snapshot.endpoints or snapshot.media
            )
            valid = (
                snapshot.error is None
                and present is not None
                and 0 <= snapshot.media <= 7
                and bool(snapshot.endpoints or snapshot.media)
            )
            expires = snapshot.sent_ms + (
                self.config.negative_ttl_ms if negative else self.config.ttl_ms
            )
            rev = ticket.expected_revision + 1
            if (valid or negative) and snapshot.sent_ms <= now < expires:
                dram = Dram.PRESENT if snapshot.endpoints else Dram.ABSENT
                SLICE.pack_into(
                    row,
                    offset,
                    directory.mask,
                    present or 0,
                    rev,
                    expires,
                    dram,
                    snapshot.media,
                )
            else:
                SLICE.pack_into(row, offset, 0, 0, rev, 0, Dram.UNKNOWN, 0)
            return True

    def invalidate_slice(
        self,
        layout_id: str,
        digest: bytes,
        slice_idx: int,
        view_id: int,
        target_slot: int | None = None,
    ) -> bool:
        self._check_layout(layout_id)
        view = self._view
        shard = self._shard(view, digest)
        offset = self._offset(slice_idx)
        with shard.lock:
            row = shard.rows.get(digest)
            if view is not self._view or view.version != view_id or row is None:
                return False
            known, present, rev, expires, dram, media = SLICE.unpack_from(row, offset)
            if target_slot is None:
                SLICE.pack_into(row, offset, 0, 0, rev + 1, 0, Dram.UNKNOWN, 0)
            else:
                if not 0 <= target_slot < 64 or not view.directory.mask & (
                    1 << target_slot
                ):
                    raise ValueError("invalid target slot")
                bit = 1 << target_slot
                if present == bit:
                    dram = Dram.UNKNOWN
                SLICE.pack_into(
                    row,
                    offset,
                    known & ~bit,
                    present & ~bit,
                    rev + 1,
                    expires,
                    dram,
                    media,
                )
            return True

    def evict(self, shard_id: int, budget: int) -> int:
        view = self._view
        if not 0 <= shard_id < len(view.shards) or budget < 0:
            raise ValueError("invalid shard or scan budget")
        shard = view.shards[shard_id]
        with shard.lock:
            return shard.evict(self.clock(), budget)

    def query(
        self,
        layout_id: str,
        seq_hashes: Iterable[bytes],
        candidates: Sequence[tuple[str, str]],
        now_ms: int | None = None,
        *,
        include_ranges: bool = True,
    ) -> dict[str, Any]:
        self._check_layout(layout_id)
        view = self._view
        now = self.clock() if now_ms is None else now_ms

        def rows():
            for digest in seq_hashes:
                shard = self._shard(view, digest)
                with shard.lock:
                    row = shard.rows.get(digest)
                    if row is not None:
                        row[REFERENCE_OFFSET] = 1  # CLOCK only, never extends TTL
                        copy = bytes(row)
                    else:
                        copy = None
                yield copy

        result, deadline = match(
            rows(),
            view.directory,
            candidates,
            self.layout.slices,
            self.layout.block_size,
            now,
            include_ranges=include_ranges,
        )
        if view is not self._view or (
            deadline is not None and self.clock() >= deadline
        ):
            raise StaleView()
        return result
