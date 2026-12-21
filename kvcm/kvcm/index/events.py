"""Separate Master and KVCM sockets: both use three frames, not the same schema."""

from collections.abc import Sequence

import msgspec
import zmq

from .reconcile import Reconciler


def decode(frames: Sequence[bytes]) -> tuple[int, list[dict]]:
    if len(frames) != 3 or frames[0] != b"" or len(frames[1]) != 8:
        raise ValueError("expected empty topic and big-endian u64 sequence")
    payload = msgspec.msgpack.decode(frames[2])
    if (
        not isinstance(payload, list)
        or len(payload) != 3
        or payload[2] != 0
        or not isinstance(payload[1], list)
        or not all(isinstance(e, dict) for e in payload[1])
    ):
        raise ValueError("invalid event batch")
    return int.from_bytes(frames[1], "big"), payload[1]


class EventStream:
    def __init__(self, reconcile: Reconciler, backend_id: str, *, ready: bool = False):
        self.reconcile = reconcile
        self.backend_id = backend_id
        self.ready = ready
        self.last_seq: int | None = None

    def consume(self, frames: Sequence[bytes]) -> None:
        r = self.reconcile
        try:
            seq, events = decode(frames)
        except (ValueError, msgspec.DecodeError):
            r.metrics["invalid_batches"] += 1
            if not self.ready:
                r.reset(r.table.directory)
            self.last_seq = None
            return
        if self.last_seq == seq:
            return
        if self.last_seq is not None and seq != self.last_seq + 1:
            r.metrics["ready_gaps" if self.ready else "master_gaps"] += 1
            if not self.ready:
                r.reset(r.table.directory)
        self.last_seq = seq
        for event in events:
            try:
                if self.ready:
                    self._ready(event)
                else:
                    self._master(event)
            except (ValueError, KeyError, TypeError):
                r.metrics["ignored_events"] += 1

    def _master(self, event: dict) -> None:
        r = self.reconcile
        if event["tenant_id"] != "default" or event["backend_id"] != self.backend_id:
            raise ValueError("foreign event")
        key = r.layout.parse_object_key(event["object_key"])
        if event["event_type"] == "stored":
            r.stored(key)
        elif event["event_type"] == "removed":
            r.removed(key)
        else:
            raise ValueError("unexpected event")

    def _ready(self, event: dict) -> None:
        layout = self.reconcile.layout
        if (
            event["type"] != "BlockStored"
            or event["medium"] != "CPU"
            or event["block_size"] != layout.block_size
            or event["group_idx"] != 0
            or event["kv_cache_spec_kind"] != "full_attention"
            or any(
                event.get(k) is not None
                for k in ("parent_block_hash", "lora_id", "lora_name", "extra_keys")
            )
        ):
            raise ValueError("incompatible READY")
        tokens = event["token_ids"]
        hashes = event["block_hashes"]
        if (
            not isinstance(hashes, list)
            or not hashes
            or len(tokens) != len(hashes) * layout.block_size
        ):
            raise ValueError("partial READY")
        chain = layout.hash_chain(tokens)
        for digest, value in zip(chain, hashes):
            if value != digest and not (
                type(value) is int and value == int.from_bytes(digest[-8:], "big")
            ):
                raise ValueError("READY digest mismatch")
        for digest in chain:
            self.reconcile.hint(digest, ready=True)


class Subscribers:
    """All SUB sockets and per-publisher sequence numbers live on the owner thread."""

    def __init__(
        self, reconcile: Reconciler, backend_id: str, master: str, ready: dict[str, str]
    ):
        self.poller = zmq.Poller()
        self.streams: dict[zmq.Socket, EventStream] = {}
        try:
            for endpoint in [master, *ready.values()]:
                sock: zmq.Socket = zmq.Context.instance().socket(zmq.SUB)
                self.streams[sock] = EventStream(
                    reconcile, backend_id, ready=endpoint != master
                )
                self.poller.register(sock, zmq.POLLIN)
                sock.setsockopt(zmq.MAXMSGSIZE, 8 * 1024 * 1024)
                sock.setsockopt(zmq.SUBSCRIBE, b"")
                sock.connect(endpoint)
        except Exception:
            self.close()
            raise

    def poll(self, timeout_ms: int) -> None:
        for sock, _ in self.poller.poll(timeout_ms):
            self.streams[sock].consume(sock.recv_multipart())

    def close(self) -> None:
        for sock in self.streams:
            self.poller.unregister(sock)
            sock.close(linger=0)
