"""Q1 discovery and Q2 verification. Only the subscriber thread mutates queues."""

from collections import Counter, OrderedDict
from concurrent.futures import Future, ThreadPoolExecutor
from dataclasses import dataclass
from http.client import HTTPException
from itertools import islice

from kvcm.backends.mooncake.admin_main import (
    AdminMainError,
    KeyReplicaQuery,
    MainlineAdmin,
)

from .budget import Budget, Limits
from .config import DISK, LOCAL_DISK, NOF, Snapshot, StaleView, Ticket
from .directory import Directory
from .table import IndexTable

Key = tuple[bytes, int]


def observation(result: KeyReplicaQuery | None, sent_ms: int) -> Snapshot:
    if result is None:
        return Snapshot(sent_ms, error="MISSING_RESULT")
    if not result.ok:
        return Snapshot(sent_ms, error=result.error or "INVALID_RESULT")
    media = DISK if result.disk_replicas > result.local_disk_replicas else 0
    if result.local_disk_replicas:
        media |= LOCAL_DISK
    if result.nof:
        media |= NOF
    return Snapshot(sent_ms, tuple(m.transport_endpoint for m in result.memory), media)


@dataclass(slots=True)
class Batch:
    requests: dict[str, tuple[Key, Ticket]]
    sent_ms: int
    future: Future[tuple[dict[str, KeyReplicaQuery], int]]
    expired: bool = False


class Reconciler:
    def __init__(self, table: IndexTable, admin: MainlineAdmin, limits: Limits):
        self.table = table
        self.layout = table.layout
        self.layout_id = self.layout.layout_id
        self.admin = admin
        self.limits = limits
        self.budget = Budget(limits)
        self.workers = ThreadPoolExecutor(max_workers=self.budget.max_inflight)
        self.q1: OrderedDict[Key, None] = OrderedDict()
        self.q2: OrderedDict[Key, None] = OrderedDict()
        self.inflight: set[Key] = set()
        self.dirty: set[Key] = set()
        self.hot: OrderedDict[Key, int] = OrderedDict()
        self.batches: list[Batch] = []
        self.prefer_q2 = True
        self.metrics: Counter[str] = Counter()

    def close(self) -> None:
        self.workers.shutdown(wait=True, cancel_futures=True)

    def reset(self, directory: Directory) -> None:
        self.table.switch_view(self.layout_id, self.table.view_id + 1, directory)
        self.q1.clear()
        self.q2.clear()
        self.hot.clear()
        self.dirty.clear()
        self.metrics["view_changes"] += 1
        # Retain reservations until the actual GET finishes. Old tickets fail CAS.

    def enqueue(self, key: Key, *, urgent: bool = False, first: bool = False) -> None:
        if key in self.inflight:
            if urgent or first:
                self.dirty.add(key)
            return
        if (
            key not in self.q1
            and key not in self.q2
            and len(self.q1) + len(self.q2) >= self.limits.queue_keys
        ):
            self.metrics["queue_drops"] += 1
            if urgent and self.q1:
                self.q1.popitem(last=True)
            else:
                return
        if urgent:
            self.q1.pop(key, None)
            self.q2[key] = None
            self.q2.move_to_end(key, last=False)
        elif key not in self.q1 and key not in self.q2:
            (self.q1 if first else self.q2)[key] = None

    def stored(self, key: Key) -> None:
        try:
            self.table.touch_unknown(
                self.layout_id, *key, self.table.view_id, stored=True
            )
        except BufferError:
            self.metrics["capacity_drops"] += 1
            return
        self.enqueue(key, first=True)
        self.metrics["stored"] += 1

    def removed(self, key: Key) -> None:
        self.table.invalidate_slice(self.layout_id, *key, self.table.view_id)
        self.q1.pop(key, None)
        self.q2.pop(key, None)
        self.dirty.discard(key)
        self.metrics["removed"] += 1

    def hint(self, digest: bytes, *, ready: bool = False) -> None:
        """Coalesce frequent reads; READY bypasses the sampling interval."""
        now = self.table.clock()
        for rank in range(self.layout.slices):
            key = (digest, rank)
            if not ready and self.hot.get(key, 0) > now:
                continue
            self.hot[key] = now + self.table.config.negative_ttl_ms
            self.hot.move_to_end(key)
            if len(self.hot) > self.limits.queue_keys:
                self.hot.popitem(last=False)
            self.enqueue(key, urgent=ready)
        if ready:
            self.metrics["ready_hints"] += 1

    def _apply(self, batch: Batch, results: dict[str, KeyReplicaQuery]) -> None:
        for wire, (key, ticket) in batch.requests.items():
            snap = observation(results.get(wire), batch.sent_ms)
            if not self.table.apply_slice_snapshot(self.layout_id, *key, ticket, snap):
                self.metrics["stale"] += 1
            elif snap.error:
                self.metrics[
                    "not_found" if snap.error == "OBJECT_NOT_FOUND" else "errors"
                ] += 1

    def _finish(self) -> None:
        for batch in self.batches.copy():
            if (
                not batch.expired
                and self.table.clock() - batch.sent_ms >= self.limits.timeout_ms
            ):
                batch.expired = True
                self._apply(batch, {})
                self.metrics["timeouts"] += 1
            if not batch.future.done():
                continue
            try:
                results, size = batch.future.result()
            except (AdminMainError, OSError, HTTPException, ValueError):
                self.metrics["get_errors"] += 1
                results, size = {}, None
            self.budget.finish(size)
            if not batch.expired:
                self._apply(batch, results)
            self.batches.remove(batch)
            for key, _ in batch.requests.values():
                self.inflight.remove(key)
                if key in self.dirty:
                    self.dirty.remove(key)
                    self.enqueue(key, urgent=True)

    def tick(self) -> None:
        self.table.reclaim()
        self._finish()
        while self.budget.inflight < self.budget.max_inflight and (self.q1 or self.q2):
            queue = (self.q2 or self.q1) if self.prefer_q2 else (self.q1 or self.q2)
            count = min(self.limits.batch_keys, int(self.budget.rates[0]))
            keys = list(islice(queue, count))
            wires = [self.layout.physical_key(*key) for key in keys]
            batch = next(self.admin.batches(wires))
            if not self.budget.reserve(len(batch), self.admin.request_line_len(batch)):
                break
            self.prefer_q2 = not self.prefer_q2
            requests = {}
            for key, wire in zip(keys, batch):
                del queue[key]
                try:
                    ticket = self.table.touch_unknown(
                        self.layout_id, *key, self.table.view_id
                    )
                except (BufferError, StaleView):
                    self.metrics["capacity_drops"] += 1
                    continue
                self.inflight.add(key)
                requests[wire] = (key, ticket)
            if not requests:
                self.budget.finish(0)
                continue
            sent = self.table.clock()
            future = self.workers.submit(
                self.admin.index_batch, list(requests), self.limits.response_bytes
            )
            self.batches.append(Batch(requests, sent, future))

    def stats(self) -> dict[str, int]:
        return dict(
            self.metrics,
            q1=len(self.q1),
            q2=len(self.q2),
            inflight=self.budget.inflight,
            gets=self.budget.gets,
            keys=self.budget.keys,
            charged_bytes=self.budget.charged_bytes,
        )
