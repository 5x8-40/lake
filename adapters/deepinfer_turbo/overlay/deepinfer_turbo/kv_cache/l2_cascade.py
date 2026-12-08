# SPDX-License-Identifier: Apache-2.0
"""Self-contained L1->L2 cascade coordinator for DeepInfer-turbo ZeroCopyController.

Designed to plug into ``deepinfer_turbo/kv_cache/zero_copy.py`` with minimal
(~20-30 line) hook calls while keeping L1 HBM APC behavior unchanged when L2 is
disabled.

Core invariants enforced here:
1. **Cross-DP/CP Fingerprint Parity**: ``build_unified_model_fingerprint``
   omits ``cp_size``, ``shard_rank``, and ``shard_size`` when ``tp_size <= 1``
   (MLA cross-rank sharing), matching ``PrefixHasher.build_model_fingerprint``.
2. **Tail-Token Redline**: DeepInfer has no 0-token prefill path, so L2
   admission always enforces ``hit_tokens = k2 * 128 < len(token_ids)``.
3. **SWA State Alignment**: L2 writeback is triggered exclusively from
   ``engine.post_schedule(scheduler_outputs) -> _register_segment`` where
   ``num_cached_tokens == state coverage == KV coverage``.
4. **In-Flight Pin Protection**: ``_InflightStoreTracker`` defers L1 ``_evict``
   ``unpin_blocks`` and ``free_state_slot`` until HBM->staging copy finishes,
   preventing use-after-evict corruption during async L2 writes.
"""

from __future__ import annotations

import hashlib
import logging
import struct
import threading
from collections.abc import Callable, Sequence
from concurrent.futures import Future, ThreadPoolExecutor, wait
from dataclasses import dataclass
from typing import Any

logger = logging.getLogger(__name__)

KVSTORE_GRAIN: int = 128
DIGEST_SIZE: int = 16
DEFAULT_NAMESPACE: str = "di_v41"


def build_unified_model_fingerprint(
    *,
    model_id: str,
    revision: str = "",
    tokenizer_hash: str = "",
    block_size: int = KVSTORE_GRAIN,
    block_nbytes: int = 0,
    state_nbytes: int = 0,
    dtype: str = "",
    tp_size: int = 1,
    cp_size: int = 1,
    shard_rank: int = 0,
    shard_size: int = 1,
    extra_salt: str = "",
    prefix_hasher_cls: Any = None,
) -> str:
    """Compute a deterministic model/layout fingerprint shared across DP/CP ranks.

    When ``tp_size <= 1`` (e.g. MLA DP8xCP1), ``cp_size``, ``shard_rank``, and
    ``shard_size`` are intentionally omitted so every rank addresses the same
    canonical L2 keys.
    """
    if prefix_hasher_cls is not None and hasattr(prefix_hasher_cls, "build_model_fingerprint"):
        try:
            return str(
                prefix_hasher_cls.build_model_fingerprint(
                    model_id=model_id,
                    revision=revision,
                    tokenizer_hash=tokenizer_hash,
                    block_size=block_size,
                    block_nbytes=block_nbytes,
                    state_nbytes=state_nbytes,
                    dtype=dtype,
                    tp_size=tp_size,
                    cp_size=cp_size,
                    shard_rank=shard_rank,
                    shard_size=shard_size,
                    extra_salt=extra_salt,
                )
            )
        except TypeError:
            # Fall back to canonical local computation if upstream signature differs.
            pass

    parts = [
        f"model={model_id}",
        f"rev={revision}",
        f"tok={tokenizer_hash}",
        f"bs={block_size}",
        f"bn={block_nbytes}",
        f"sn={state_nbytes}",
        f"dt={dtype}",
        f"tp={tp_size}",
    ]
    if tp_size > 1:
        parts.extend(
            [
                f"cp={cp_size}",
                f"sr={shard_rank}",
                f"ss={shard_size}",
            ]
        )
    if extra_salt:
        parts.append(f"salt={extra_salt}")
    h = hashlib.blake2b("|".join(parts).encode("utf-8"), digest_size=8)
    return h.hexdigest()


def compute_chained_digests(
    token_ids: Sequence[int],
    *,
    start_block: int = 0,
    prev_digest: bytes = b"",
    grain: int = KVSTORE_GRAIN,
    extra_salt: bytes = b"",
) -> list[bytes]:
    """Compute chained 16-byte BLAKE2b digests for full *grain*-token blocks."""
    total_blocks = len(token_ids) // grain
    if start_block < 0 or start_block >= total_blocks:
        return []
    digests: list[bytes] = []
    prev = prev_digest
    for blk_idx in range(start_block, total_blocks):
        base = blk_idx * grain
        chunk = token_ids[base : base + grain]
        raw = struct.pack(f"<{grain}i", *(int(t) for t in chunk))
        h = hashlib.blake2b(digest_size=DIGEST_SIZE)
        if prev:
            h.update(prev)
        if extra_salt:
            h.update(extra_salt)
        h.update(raw)
        prev = h.digest()
        digests.append(prev)
    return digests


def format_kv_key(namespace: str, fingerprint: str, block_idx: int, digest: bytes) -> str:
    return f"{namespace}:kv:{fingerprint}:{block_idx}:{digest.hex()}"


def format_state_key(namespace: str, fingerprint: str, block_idx: int, digest: bytes) -> str:
    return f"{namespace}:st:{fingerprint}:{block_idx}:{digest.hex()}"


def longest_contiguous_hit(
    kv_exists: Sequence[int | bool],
    state_exists: Sequence[int | bool],
    *,
    require_state: bool,
) -> int:
    """Return longest contiguous hit length (in blocks) respecting SWA boundary state."""
    kv_run = 0
    for flag in kv_exists:
        if bool(flag):
            kv_run += 1
        else:
            break
    if kv_run == 0 or not require_state:
        return kv_run
    limit = min(kv_run, len(state_exists))
    for idx in range(limit - 1, -1, -1):
        if bool(state_exists[idx]):
            return idx + 1
    return 0


class _InflightStoreTracker:
    """Tracks HBM block_ids and SWA state_slots referenced by in-flight L2 stores.

    When L1 LRU ``_evict()`` attempts to unpin blocks or release a state slot
    that is currently being copied out of HBM, the release is deferred until the
    copy completes and ``complete(token_id)`` returns the newly releasable IDs.
    """

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._next_token = 1
        self._tokens: dict[int, tuple[tuple[int, ...], int | None]] = {}
        self._block_refs: dict[int, int] = {}
        self._state_refs: dict[int, int] = {}
        self._deferred_blocks: set[int] = set()
        self._deferred_states: set[int] = set()

    @property
    def inflight_count(self) -> int:
        with self._lock:
            return len(self._tokens)

    @property
    def deferred_block_count(self) -> int:
        with self._lock:
            return len(self._deferred_blocks)

    @property
    def deferred_state_count(self) -> int:
        with self._lock:
            return len(self._deferred_states)

    def acquire(self, block_ids: Sequence[int], state_slot: int | None) -> int:
        blks = tuple(int(b) for b in block_ids)
        st = int(state_slot) if (state_slot is not None and state_slot >= 0) else None
        with self._lock:
            token = self._next_token
            self._next_token += 1
            self._tokens[token] = (blks, st)
            for bid in blks:
                self._block_refs[bid] = self._block_refs.get(bid, 0) + 1
            if st is not None:
                self._state_refs[st] = self._state_refs.get(st, 0) + 1
            return token

    def defer_evict_blocks(self, block_ids: Sequence[int]) -> tuple[list[int], list[int]]:
        """Partition *block_ids* into ``(unpin_now, deferred)``."""
        release_now: list[int] = []
        deferred: list[int] = []
        with self._lock:
            for bid in block_ids:
                bid_int = int(bid)
                if self._block_refs.get(bid_int, 0) > 0:
                    self._deferred_blocks.add(bid_int)
                    deferred.append(bid_int)
                else:
                    release_now.append(bid_int)
        return release_now, deferred

    def defer_evict_state(self, state_slot: int | None) -> bool:
        """Return True if *state_slot* can be freed immediately, False if deferred."""
        if state_slot is None or state_slot < 0:
            return False
        st = int(state_slot)
        with self._lock:
            if self._state_refs.get(st, 0) > 0:
                self._deferred_states.add(st)
                return False
            return True

    def complete(self, token_id: int) -> tuple[list[int], list[int]]:
        """Release references for *token_id* and return newly unpinnable IDs."""
        ready_blocks: list[int] = []
        ready_states: list[int] = []
        with self._lock:
            entry = self._tokens.pop(token_id, None)
            if entry is None:
                return [], []
            blks, st = entry
            for bid in blks:
                rem = self._block_refs.get(bid, 0) - 1
                if rem <= 0:
                    self._block_refs.pop(bid, None)
                    if bid in self._deferred_blocks:
                        self._deferred_blocks.remove(bid)
                        ready_blocks.append(bid)
                else:
                    self._block_refs[bid] = rem
            if st is not None:
                rem_st = self._state_refs.get(st, 0) - 1
                if rem_st <= 0:
                    self._state_refs.pop(st, None)
                    if st in self._deferred_states:
                        self._deferred_states.remove(st)
                        ready_states.append(st)
                else:
                    self._state_refs[st] = rem_st
        return ready_blocks, ready_states


@dataclass(frozen=True)
class L2ProbeResult:
    k1: int
    k2: int
    hit_tokens: int
    kv_keys: tuple[str, ...]
    state_key: str | None


@dataclass(frozen=True)
class L2AdmitResult:
    status: str  # "l2_hit" | "l1_only" | "miss" | "load_failed" | "tail_redline_skip"
    k1: int
    k2: int
    hit_tokens: int
    internal_id: Any = None
    seq: Any = None


@dataclass
class L2StoreHandle:
    token_id: int
    kv_keys: tuple[str, ...]
    state_key: str | None
    future: Future[dict[str, Any]] | None = None
    ok: bool | None = None


class L2CascadeHook:
    """L1->L2 cascade read & state-aligned post_schedule writeback coordinator."""

    def __init__(
        self,
        *,
        fingerprint: str,
        namespace: str = DEFAULT_NAMESPACE,
        grain: int = KVSTORE_GRAIN,
        sync_write: bool = False,
        max_inflight_stores: int = 8,
        max_known_keys: int = 131072,
    ) -> None:
        if not fingerprint:
            raise ValueError("fingerprint must be non-empty")
        if grain <= 0:
            raise ValueError(f"grain must be > 0, got {grain}")
        if max_inflight_stores < 1:
            raise ValueError(f"max_inflight_stores must be >= 1, got {max_inflight_stores}")

        self.fingerprint = fingerprint
        self.namespace = namespace
        self.grain = grain
        self.sync_write = sync_write
        self.max_inflight_stores = max_inflight_stores
        self._max_known_keys = max_known_keys

        self.tracker = _InflightStoreTracker()
        self._executor = ThreadPoolExecutor(
            max_workers=2,
            thread_name_prefix="l2-cascade-store",
        )
        self._lock = threading.Lock()
        self._l2_known_keys: set[str] = set()
        self._futures: set[Future[dict[str, Any]]] = set()
        self._closed = False
        self._stats: dict[str, int] = {
            "probe_calls": 0,
            "l2_hits": 0,
            "l2_hit_blocks": 0,
            "l2_load_failures": 0,
            "store_submitted": 0,
            "store_skipped_known": 0,
            "store_dropped_backpressure": 0,
            "store_completed": 0,
            "store_errors": 0,
            "evict_deferred_blocks": 0,
            "evict_deferred_states": 0,
        }

    @classmethod
    def from_worker_info(
        cls,
        *,
        model_id: str,
        worker_info: Mapping[str, Any],
        revision: str = "",
        tokenizer_hash: str = "",
        namespace: str = DEFAULT_NAMESPACE,
        grain: int = KVSTORE_GRAIN,
        sync_write: bool = False,
        max_inflight_stores: int = 8,
        extra_salt: str = "",
        prefix_hasher_cls: Any = None,
    ) -> L2CascadeHook:
        """Build an ``L2CascadeHook`` with unified fingerprint from worker ``info``."""
        fp = build_unified_model_fingerprint(
            model_id=model_id,
            revision=revision,
            tokenizer_hash=tokenizer_hash,
            block_size=grain,
            block_nbytes=int(worker_info.get("block_nbytes", 0)),
            state_nbytes=int(worker_info.get("state_nbytes", 0)),
            dtype=str(worker_info.get("dtype", "")),
            tp_size=int(worker_info.get("tp_size", 1)),
            cp_size=int(worker_info.get("cp_size", 1)),
            shard_rank=int(worker_info.get("shard_rank", 0)),
            shard_size=int(worker_info.get("shard_size", 1)),
            extra_salt=extra_salt,
            prefix_hasher_cls=prefix_hasher_cls,
        )
        return cls(
            fingerprint=fp,
            namespace=namespace,
            grain=grain,
            sync_write=sync_write,
            max_inflight_stores=max_inflight_stores,
        )

    def stats(self) -> dict[str, int]:
        with self._lock:
            out = dict(self._stats)
        out["inflight_stores"] = self.tracker.inflight_count
        out["deferred_blocks"] = self.tracker.deferred_block_count
        out["deferred_states"] = self.tracker.deferred_state_count
        return out

    def _inc(self, **deltas: int) -> None:
        with self._lock:
            for k, v in deltas.items():
                self._stats[k] = self._stats.get(k, 0) + v

    def _remember_known(self, keys: Sequence[str]) -> None:
        with self._lock:
            if len(self._l2_known_keys) + len(keys) > self._max_known_keys:
                self._l2_known_keys.clear()
            self._l2_known_keys.update(keys)

    def _is_known(self, key: str) -> bool:
        with self._lock:
            return key in self._l2_known_keys

    def make_keys(
        self,
        digests: Sequence[bytes],
        start_block: int,
        end_block: int,
    ) -> tuple[list[str], list[str]]:
        """Build canonical ``(kv_keys, state_keys)`` for ``[start_block, end_block)``."""
        kv_keys = [
            format_kv_key(self.namespace, self.fingerprint, idx, digests[idx])
            for idx in range(start_block, end_block)
        ]
        st_keys = [
            format_state_key(self.namespace, self.fingerprint, idx, digests[idx])
            for idx in range(start_block, end_block)
        ]
        return kv_keys, st_keys

    # ------------------------------------------------------------------
    # L1 -> L2 Cascading Admission (ZeroCopyController.admit hook)
    # ------------------------------------------------------------------

    def probe_l2_suffix(
        self,
        digests: Sequence[bytes],
        *,
        l1_blocks: int,
        prompt_len: int,
        require_state: bool,
        kv_ext_call: Callable[..., dict[str, Any]],
    ) -> L2ProbeResult:
        """Probe L2 pools for blocks strictly beyond the L1 hit ``l1_blocks``."""
        # Tail-token redline: hit_tokens must stay strictly < prompt_len.
        max_usable_blocks = min(len(digests), max(0, (prompt_len - 1) // self.grain))
        k1 = min(max(0, l1_blocks), max_usable_blocks)
        if k1 >= max_usable_blocks:
            return L2ProbeResult(k1=k1, k2=k1, hit_tokens=k1 * self.grain, kv_keys=(), state_key=None)

        self._inc(probe_calls=1)
        suffix_kv_keys, suffix_st_keys = self.make_keys(digests, k1, max_usable_blocks)
        resp = kv_ext_call(
            "exists",
            kv_keys=suffix_kv_keys,
            state_keys=suffix_st_keys if require_state else [],
            require_state=require_state,
        )
        if not resp or not resp.get("ok", False):
            return L2ProbeResult(k1=k1, k2=k1, hit_tokens=k1 * self.grain, kv_keys=(), state_key=None)

        delta = longest_contiguous_hit(
            resp.get("kv_exists", ()),
            resp.get("state_exists", ()),
            require_state=require_state,
        )
        if delta <= 0:
            return L2ProbeResult(k1=k1, k2=k1, hit_tokens=k1 * self.grain, kv_keys=(), state_key=None)

        k2 = k1 + delta
        hit_tokens = k2 * self.grain
        # Double-check tail-token invariant defensively.
        if hit_tokens >= prompt_len:
            return L2ProbeResult(k1=k1, k2=k1, hit_tokens=k1 * self.grain, kv_keys=(), state_key=None)

        return L2ProbeResult(
            k1=k1,
            k2=k2,
            hit_tokens=hit_tokens,
            kv_keys=tuple(suffix_kv_keys[:delta]),
            state_key=suffix_st_keys[delta - 1] if require_state else None,
        )

    def admit_with_l2(
        self,
        adapter: Any,
        *,
        rid: str,
        token_ids: Sequence[int],
        sampling_params: Any,
        extra: Any,
        digests: Sequence[bytes],
        l1_hit: Any,
        has_state: bool,
        kv_ext_call: Callable[..., dict[str, Any]],
    ) -> L2AdmitResult:
        """Orchestrate L1 + L2 cascading admission with atomic rollback on error."""
        prompt_len = len(token_ids)
        l1_blocks = int(getattr(l1_hit, "blocks", 0) or 0)

        # Enforce tail-token redline even if caller passed an unclipped L1 hit.
        max_usable = max(0, (prompt_len - 1) // self.grain)
        if max_usable == 0:
            return L2AdmitResult(status="tail_redline_skip", k1=0, k2=0, hit_tokens=0)

        probe = self.probe_l2_suffix(
            digests,
            l1_blocks=l1_blocks,
            prompt_len=prompt_len,
            require_state=has_state,
            kv_ext_call=kv_ext_call,
        )
        if probe.k2 <= probe.k1:
            if l1_blocks > 0:
                if l1_blocks * self.grain >= prompt_len:
                    return L2AdmitResult(status="tail_redline_skip", k1=0, k2=0, hit_tokens=0)
                return L2AdmitResult(
                    status="l1_only",
                    k1=l1_blocks,
                    k2=l1_blocks,
                    hit_tokens=l1_blocks * self.grain,
                )
            return L2AdmitResult(status="miss", k1=0, k2=0, hit_tokens=0)

        add_res = adapter.add_request(rid, token_ids, sampling_params, extra, enqueue=False)
        if isinstance(add_res, tuple) and len(add_res) == 2:
            internal_id, seq = add_res
        else:
            internal_id, seq = rid, add_res

        if not adapter.try_allocate_seq(seq):
            adapter.free_seq(seq)
            self._inc(l2_load_failures=1)
            return L2AdmitResult(status="load_failed", k1=probe.k1, k2=probe.k2, hit_tokens=0)

        try:
            if probe.k1 > 0:
                l1_block_ids = list(getattr(l1_hit, "block_ids", ()))[: probe.k1]
                adapter.adopt_prefix_blocks(seq, l1_block_ids, -1)

            block_table = list(seq.block_table)
            l2_block_ids = block_table[probe.k1 : probe.k2]
            state_slot = getattr(seq, "state_id", None) if has_state else None
            if has_state and (state_slot is None or state_slot < 0):
                raise RuntimeError("seq.state_id not allocated for SWA state restore")

            load_resp = kv_ext_call(
                "load",
                block_ids=l2_block_ids,
                kv_keys=list(probe.kv_keys),
                state_slot=state_slot,
                state_key=probe.state_key,
            )
            if not load_resp or not load_resp.get("ok", False):
                raise RuntimeError(f"L2 load returned failure: {load_resp!r}")
        except Exception as exc:
            logger.warning("[L2Cascade] L2 load failed for rid=%s, rolling back: %s", rid, exc)
            adapter.free_seq(seq)
            self._inc(l2_load_failures=1)
            return L2AdmitResult(status="load_failed", k1=probe.k1, k2=probe.k2, hit_tokens=0)

        seq.num_cached_tokens = probe.hit_tokens
        try:
            seq.cached_hit_tokens = probe.hit_tokens
        except AttributeError:
            pass
        adapter.add_sequence(seq)

        # Record loaded prefix keys as already present in L2 to avoid redundant rewrites.
        loaded_keys = list(probe.kv_keys)
        if probe.state_key is not None:
            loaded_keys.append(probe.state_key)
        self._remember_known(loaded_keys)

        self._inc(l2_hits=1, l2_hit_blocks=(probe.k2 - probe.k1))
        return L2AdmitResult(
            status="l2_hit",
            k1=probe.k1,
            k2=probe.k2,
            hit_tokens=probe.hit_tokens,
            internal_id=internal_id,
            seq=seq,
        )

    # ------------------------------------------------------------------
    # State-Aligned L2 Writeback (engine.post_schedule -> _register_segment)
    # ------------------------------------------------------------------

    def on_register_segment(
        self,
        *,
        digests: Sequence[bytes],
        already: int,
        count: int,
        block_ids: Sequence[int],
        state_slot: int | None,
        has_state: bool,
        kv_ext_call: Callable[..., dict[str, Any]],
        on_release_deferred: Callable[[list[int], list[int]], None] | None = None,
    ) -> L2StoreHandle | None:
        """Schedule L2 writeback for ``[already, count)`` at a state-aligned boundary.

        MUST be invoked exclusively inside ``engine.post_schedule ->
        ZeroCopyController._register_segment`` while ``block_ids[already:count]``
        are pinned and ``state_slot`` holds the frozen ``clone_state_slot``
        snapshot.
        """
        if self._closed or count <= already:
            return None
        if has_state and (state_slot is None or state_slot < 0):
            return None

        new_block_ids = [int(b) for b in block_ids[already:count]]
        kv_keys, st_keys = self.make_keys(digests, already, count)
        boundary_st_key = st_keys[-1] if has_state else None

        # Filter out blocks already confirmed in L2 (zero redundant writes).
        write_block_ids: list[int] = []
        write_kv_keys: list[str] = []
        for bid, key in zip(new_block_ids, kv_keys):
            if not self._is_known(key):
                write_block_ids.append(bid)
                write_kv_keys.append(key)
        write_st_key = (
            boundary_st_key
            if (boundary_st_key is not None and not self._is_known(boundary_st_key))
            else None
        )
        if not write_block_ids and write_st_key is None:
            self._inc(store_skipped_known=1)
            return None

        if self.tracker.inflight_count >= self.max_inflight_stores:
            self._inc(store_dropped_backpressure=1)
            return None

        protected_state = state_slot if write_st_key is not None else None
        token_id = self.tracker.acquire(write_block_ids, protected_state)
        self._inc(store_submitted=1)

        released_once = threading.Event()

        def _release_pins() -> None:
            if released_once.is_set():
                return
            released_once.set()
            ready_blks, ready_sts = self.tracker.complete(token_id)
            if (ready_blks or ready_sts) and on_release_deferred is not None:
                on_release_deferred(ready_blks, ready_sts)

        def _run_store() -> dict[str, Any]:
            try:
                resp = kv_ext_call(
                    "store",
                    block_ids=write_block_ids,
                    kv_keys=write_kv_keys,
                    state_slot=protected_state,
                    state_key=write_st_key,
                    on_hbm_copied=_release_pins,
                )
                ok = bool(resp and resp.get("ok", False))
                if ok:
                    done_keys = list(write_kv_keys)
                    if write_st_key is not None:
                        done_keys.append(write_st_key)
                    self._remember_known(done_keys)
                    self._inc(store_completed=1)
                else:
                    self._inc(store_errors=1)
                return resp or {"ok": False}
            except Exception as exc:
                logger.warning("[L2Cascade] async L2 store failed: %s", exc)
                self._inc(store_errors=1)
                return {"ok": False, "error": str(exc)}
            finally:
                _release_pins()

        handle = L2StoreHandle(
            token_id=token_id,
            kv_keys=tuple(write_kv_keys),
            state_key=write_st_key,
        )
        if self.sync_write:
            res = _run_store()
            handle.ok = bool(res.get("ok", False))
            return handle

        fut = self._executor.submit(_run_store)
        handle.future = fut
        with self._lock:
            self._futures.add(fut)
        fut.add_done_callback(lambda f: self._futures.discard(f))
        return handle

    def on_evict_request(
        self,
        block_ids: Sequence[int],
        state_slot: int | None = None,
    ) -> tuple[list[int], int | None]:
        """Filter an L1 ``_evict()`` release through ``_InflightStoreTracker``.

        Returns ``(blocks_safe_to_unpin_now, state_slot_safe_to_free_now)``.
        Any deferred IDs will be delivered via ``on_release_deferred`` once the
        in-flight HBM->staging copy finishes.
        """
        unpin_now, deferred_blks = self.tracker.defer_evict_blocks(block_ids)
        if deferred_blks:
            self._inc(evict_deferred_blocks=len(deferred_blks))
        free_state_now: int | None = None
        if state_slot is not None and state_slot >= 0:
            if self.tracker.defer_evict_state(state_slot):
                free_state_now = state_slot
            else:
                self._inc(evict_deferred_states=1)
        return unpin_now, free_state_now

    def drain_and_close(
        self,
        kv_ext_call: Callable[..., dict[str, Any]] | None = None,
        *,
        timeout_s: float = 10.0,
    ) -> None:
        """Drain in-flight L2 writes and close the worker agent cleanly."""
        self._closed = True
        with self._lock:
            pending = list(self._futures)
        if pending:
            wait(pending, timeout=timeout_s)
        self._executor.shutdown(wait=True)
        if kv_ext_call is not None:
            try:
                kv_ext_call("close")
            except Exception as exc:  # pragma: no cover - defensive shutdown
                logger.debug("[L2Cascade] kv_ext_call('close') ignored: %s", exc)
