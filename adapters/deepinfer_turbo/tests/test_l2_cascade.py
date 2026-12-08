# SPDX-License-Identifier: Apache-2.0
"""Pure-CPU unit tests for L2CascadeHook, _InflightStoreTracker, and fingerprints."""

from __future__ import annotations

import threading
import types
from typing import Any

import pytest

from deepinfer_turbo.kv_cache.l2_cascade import (
    KVSTORE_GRAIN,
    L2CascadeHook,
    _InflightStoreTracker,
    build_unified_model_fingerprint,
    compute_chained_digests,
    longest_contiguous_hit,
)

pytestmark = pytest.mark.cpu


class FakeSeq:
    def __init__(self, rid: str, num_blocks: int, state_id: int = 0) -> None:
        self.rid = rid
        self.block_table = list(range(100, 100 + num_blocks))
        self.state_id = state_id
        self.num_cached_tokens = 0
        self.cached_hit_tokens = 0


class FakeAdapter:
    def __init__(self, *, allocate_ok: bool = True) -> None:
        self.allocate_ok = allocate_ok
        self.added_requests: list[tuple[str, bool]] = []
        self.adopted: list[tuple[str, list[int], int]] = []
        self.enqueued: list[FakeSeq] = []
        self.freed: list[FakeSeq] = []

    def add_request(
        self,
        rid: str,
        token_ids: list[int],
        sampling_params: Any,
        extra: Any,
        *,
        enqueue: bool = True,
    ) -> tuple[str, FakeSeq]:
        self.added_requests.append((rid, enqueue))
        num_blocks = (len(token_ids) + KVSTORE_GRAIN - 1) // KVSTORE_GRAIN + 1
        return f"int-{rid}", FakeSeq(rid, num_blocks=num_blocks, state_id=7)

    def try_allocate_seq(self, seq: FakeSeq) -> bool:
        return self.allocate_ok

    def adopt_prefix_blocks(self, seq: FakeSeq, block_ids: list[int], state_id: int) -> None:
        self.adopted.append((seq.rid, list(block_ids), state_id))
        for i, bid in enumerate(block_ids):
            seq.block_table[i] = bid

    def add_sequence(self, seq: FakeSeq) -> None:
        self.enqueued.append(seq)

    def free_seq(self, seq: FakeSeq) -> None:
        self.freed.append(seq)


def test_fingerprint_parity_for_mla_tp1_and_isolation_for_tp_gt_1() -> None:
    fp_dp0 = build_unified_model_fingerprint(
        model_id="DeepSeek-V4.1-Flash",
        revision="rev1",
        tokenizer_hash="tokA",
        block_nbytes=114048,
        state_nbytes=3059232,
        dtype="uint8",
        tp_size=1,
        cp_size=1,
        shard_rank=0,
        shard_size=1,
    )
    fp_dp7_cp4 = build_unified_model_fingerprint(
        model_id="DeepSeek-V4.1-Flash",
        revision="rev1",
        tokenizer_hash="tokA",
        block_nbytes=114048,
        state_nbytes=3059232,
        dtype="uint8",
        tp_size=1,
        cp_size=4,
        shard_rank=3,
        shard_size=4,
    )
    # MLA tp_size <= 1 omits cp_size/shard_rank/shard_size for cross-rank sharing.
    assert fp_dp0 == fp_dp7_cp4

    # Changing tp_size > 1 isolates by shard_rank.
    fp_tp2_r0 = build_unified_model_fingerprint(
        model_id="DeepSeek-V4.1-Flash",
        revision="rev1",
        tokenizer_hash="tokA",
        block_nbytes=114048,
        state_nbytes=3059232,
        dtype="uint8",
        tp_size=2,
        shard_rank=0,
        shard_size=2,
    )
    fp_tp2_r1 = build_unified_model_fingerprint(
        model_id="DeepSeek-V4.1-Flash",
        revision="rev1",
        tokenizer_hash="tokA",
        block_nbytes=114048,
        state_nbytes=3059232,
        dtype="uint8",
        tp_size=2,
        shard_rank=1,
        shard_size=2,
    )
    assert fp_tp2_r0 != fp_tp2_r1
    assert fp_tp2_r0 != fp_dp0


def test_chained_digests_and_longest_contiguous_hit() -> None:
    tokens = list(range(KVSTORE_GRAIN * 4 + 5))
    full = compute_chained_digests(tokens)
    assert len(full) == 4
    suffix = compute_chained_digests(tokens, start_block=2, prev_digest=full[1])
    assert suffix == full[2:]

    # Without state requirement: stops at first missing kv block.
    assert longest_contiguous_hit([1, 1, 1, 0], [0, 0, 0, 0], require_state=False) == 3
    # With state requirement: truncates back to largest index where state exists.
    assert longest_contiguous_hit([1, 1, 1, 1], [1, 1, 0, 0], require_state=True) == 2
    assert longest_contiguous_hit([1, 1, 0, 1], [0, 0, 0, 1], require_state=True) == 0


def test_admit_l1_miss_to_l2_hit_and_tail_token_redline() -> None:
    hook = L2CascadeHook(fingerprint="fp1234", sync_write=True)
    # 3 full blocks + 1 tail token = 385 tokens -> max 3 usable blocks (384 < 385).
    tokens = list(range(KVSTORE_GRAIN * 3 + 1))
    digests = compute_chained_digests(tokens)
    adapter = FakeAdapter()
    load_calls: list[dict[str, Any]] = []

    def kv_ext_call(action: str, **kwargs: Any) -> dict[str, Any]:
        if action == "exists":
            assert len(kwargs["kv_keys"]) == 3
            return {"ok": True, "kv_exists": [1, 1, 1], "state_exists": [0, 1, 1]}
        if action == "load":
            load_calls.append(kwargs)
            return {"ok": True, "loaded_blocks": 3, "loaded_state": True}
        raise AssertionError(f"unexpected action {action}")

    res = hook.admit_with_l2(
        adapter,
        rid="req-1",
        token_ids=tokens,
        sampling_params=None,
        extra=None,
        digests=digests,
        l1_hit=types.SimpleNamespace(blocks=0, block_ids=()),
        has_state=True,
        kv_ext_call=kv_ext_call,
    )
    assert res.status == "l2_hit"
    assert res.k1 == 0 and res.k2 == 3 and res.hit_tokens == 384
    assert res.seq.num_cached_tokens == 384
    assert len(adapter.enqueued) == 1
    assert len(load_calls) == 1
    assert load_calls[0]["state_slot"] == 7
    assert ":st:" in load_calls[0]["state_key"]

    # Exact multiple of 128 tokens (256 tokens): redline leaves >= 1 tail token -> max 1 block (128).
    exact_256 = list(range(KVSTORE_GRAIN * 2))
    digests_256 = compute_chained_digests(exact_256)
    probe_256 = hook.probe_l2_suffix(
        digests_256,
        l1_blocks=0,
        prompt_len=len(exact_256),
        require_state=True,
        kv_ext_call=lambda action, **kw: {"ok": True, "kv_exists": [1] * len(kw["kv_keys"]), "state_exists": [1] * len(kw["state_keys"])},
    )
    assert probe_256.k2 == 1
    assert probe_256.hit_tokens == 128 < len(exact_256)

    # Prompt of exactly 128 tokens cannot reuse 128 tokens -> tail_redline_skip.
    exact_128 = list(range(KVSTORE_GRAIN))
    res_128 = hook.admit_with_l2(
        FakeAdapter(),
        rid="req-128",
        token_ids=exact_128,
        sampling_params=None,
        extra=None,
        digests=compute_chained_digests(exact_128),
        l1_hit=types.SimpleNamespace(blocks=1, block_ids=(10,)),
        has_state=True,
        kv_ext_call=kv_ext_call,
    )
    assert res_128.status == "tail_redline_skip"


def test_admit_l1_partial_hit_cascades_to_l2_suffix_and_rolls_back_on_error() -> None:
    hook = L2CascadeHook(fingerprint="fp5678", sync_write=True)
    tokens = list(range(KVSTORE_GRAIN * 4 + 10))
    digests = compute_chained_digests(tokens)
    adapter = FakeAdapter()
    l1_hit = types.SimpleNamespace(blocks=2, block_ids=(11, 12))
    load_seen: list[dict[str, Any]] = []

    def kv_ext_ok(action: str, **kwargs: Any) -> dict[str, Any]:
        if action == "exists":
            # Only suffix blocks [2, 3] should be probed (not [0, 1] already in L1).
            assert len(kwargs["kv_keys"]) == 2
            assert ":2:" in kwargs["kv_keys"][0]
            assert ":3:" in kwargs["kv_keys"][1]
            return {"ok": True, "kv_exists": [1, 1], "state_exists": [1, 0]}
        if action == "load":
            load_seen.append(kwargs)
            return {"ok": True, "loaded_blocks": 1, "loaded_state": True}
        raise AssertionError(action)

    res = hook.admit_with_l2(
        adapter,
        rid="req-partial",
        token_ids=tokens,
        sampling_params=None,
        extra=None,
        digests=digests,
        l1_hit=l1_hit,
        has_state=True,
        kv_ext_call=kv_ext_ok,
    )
    # state_exists=[1, 0] truncates L2 suffix to delta=1 -> k2 = 2 + 1 = 3.
    assert res.status == "l2_hit"
    assert res.k1 == 2 and res.k2 == 3 and res.hit_tokens == 384
    assert adapter.adopted == [("req-partial", [11, 12], -1)]
    assert len(load_seen[0]["block_ids"]) == 1
    assert load_seen[0]["block_ids"][0] == res.seq.block_table[2]

    # Failure in L2 load must atomically call free_seq and not enqueue.
    adapter_fail = FakeAdapter()
    res_fail = hook.admit_with_l2(
        adapter_fail,
        rid="req-fail",
        token_ids=tokens,
        sampling_params=None,
        extra=None,
        digests=digests,
        l1_hit=l1_hit,
        has_state=True,
        kv_ext_call=lambda action, **kw: (
            {"ok": True, "kv_exists": [1, 1], "state_exists": [1, 1]}
            if action == "exists"
            else {"ok": False}
        ),
    )
    assert res_fail.status == "load_failed"
    assert len(adapter_fail.freed) == 1
    assert len(adapter_fail.enqueued) == 0


def test_post_schedule_writeback_and_inflight_eviction_deferral() -> None:
    hook = L2CascadeHook(fingerprint="fp9999", sync_write=False, max_inflight_stores=2)
    tokens = list(range(KVSTORE_GRAIN * 3 + 3))
    digests = compute_chained_digests(tokens)

    copy_started = threading.Event()
    allow_copy_finish = threading.Event()
    deferred_releases: list[tuple[list[int], list[int]]] = []
    store_calls: list[dict[str, Any]] = []

    def kv_ext_call(action: str, **kwargs: Any) -> dict[str, Any]:
        if action == "store":
            store_calls.append(kwargs)
            copy_started.set()
            assert allow_copy_finish.wait(timeout=5.0)
            kwargs["on_hbm_copied"]()
            return {"ok": True, "stored_blocks": len(kwargs["block_ids"]), "stored_state": True}
        if action == "close":
            return {"ok": True}
        raise AssertionError(action)

    handle = hook.on_register_segment(
        digests=digests,
        already=0,
        count=2,
        block_ids=[20, 21],
        state_slot=5,
        has_state=True,
        kv_ext_call=kv_ext_call,
        on_release_deferred=lambda blks, sts: deferred_releases.append((blks, sts)),
    )
    assert handle is not None
    assert copy_started.wait(timeout=5.0)

    # While HBM->staging copy is in flight, L1 LRU tries to evict blocks [20, 21, 99] and state 5.
    unpin_now, free_state_now = hook.on_evict_request([20, 21, 99], state_slot=5)
    assert unpin_now == [99]  # only unreferenced block 99 can be unpinned immediately
    assert free_state_now is None  # state 5 must be deferred
    assert hook.tracker.deferred_block_count == 2
    assert hook.tracker.deferred_state_count == 1

    # Complete copy -> deferred blocks [20, 21] and state [5] are released exactly once.
    allow_copy_finish.set()
    assert handle.future is not None
    handle.future.result(timeout=5.0)

    assert len(deferred_releases) == 1
    assert sorted(deferred_releases[0][0]) == [20, 21]
    assert deferred_releases[0][1] == [5]
    assert hook.tracker.inflight_count == 0
    assert hook.tracker.deferred_block_count == 0
    assert hook.tracker.deferred_state_count == 0

    # Re-registering the exact same segment must skip redundant L2 write.
    skipped = hook.on_register_segment(
        digests=digests,
        already=0,
        count=2,
        block_ids=[20, 21],
        state_slot=5,
        has_state=True,
        kv_ext_call=kv_ext_call,
    )
    assert skipped is None
    assert hook.stats()["store_skipped_known"] == 1

    hook.drain_and_close(kv_ext_call)


def test_inflight_tracker_shared_block_refcount() -> None:
    tracker = _InflightStoreTracker()
    t1 = tracker.acquire([10, 11], state_slot=1)
    t2 = tracker.acquire([11, 12], state_slot=1)
    now, deferred = tracker.defer_evict_blocks([10, 11, 12])
    assert now == []
    assert deferred == [10, 11, 12]
    assert tracker.defer_evict_state(1) is False

    # Completing t1 releases only block 10; block 11 and state 1 still held by t2.
    blks1, sts1 = tracker.complete(t1)
    assert blks1 == [10]
    assert sts1 == []

    # Completing t2 releases blocks 11, 12 and state 1.
    blks2, sts2 = tracker.complete(t2)
    assert sorted(blks2) == [11, 12]
    assert sts2 == [1]


def test_from_engine_core_and_controller_hook_callbacks() -> None:
    stored_kv: set[str] = set()
    stored_st: set[str] = set()
    copy_started = threading.Event()
    allow_copy = threading.Event()

    def kv_ext_call(action: str, **kwargs: Any) -> dict[str, Any]:
        if action == "init":
            return {"ok": True}
        if action == "info":
            return {
                "ok": True,
                "block_nbytes": 114048,
                "state_nbytes": 3059232,
                "dtype": "uint8",
                "tp_size": 1,
                "cp_size": 1,
                "has_state": True,
            }
        if action == "store":
            copy_started.set()
            assert allow_copy.wait(timeout=5.0)
            stored_kv.update(kwargs["kv_keys"])
            if kwargs.get("state_key"):
                stored_st.add(kwargs["state_key"])
            if kwargs.get("on_hbm_copied"):
                kwargs["on_hbm_copied"]()
            return {"ok": True, "stored_blocks": len(kwargs["block_ids"]), "stored_state": True}
        if action == "exists":
            return {
                "ok": True,
                "kv_exists": [1 if k in stored_kv else 0 for k in kwargs["kv_keys"]],
                "state_exists": [1 if k in stored_st else 0 for k in kwargs["state_keys"]],
            }
        if action == "load":
            return {"ok": True, "loaded_blocks": len(kwargs["block_ids"]), "loaded_state": True}
        if action == "close":
            return {"ok": True}
        raise AssertionError(action)

    adapter = FakeAdapter()
    adapter.engine = types.SimpleNamespace(state_manager=object())
    adapter.kv_ext_call = kv_ext_call
    engine_core = types.SimpleNamespace(model="DeepSeek-V4.1-Flash")

    class MiniController:
        def __init__(self) -> None:
            self._grain = KVSTORE_GRAIN
            self._hit_tokens: dict[str, int] = {}
            self._pending: dict[str, tuple[tuple[bytes, ...], Any]] = {}

        def _digests(self, ids: list[int]) -> tuple[bytes, ...]:
            return tuple(compute_chained_digests(ids, grain=self._grain))

        def _track_pending(self, internal: str, digests: tuple[bytes, ...], seq: Any) -> None:
            self._pending[internal] = (digests, seq)

    ctrl = MiniController()
    hook = L2CascadeHook.from_engine_core(
        engine_core=engine_core,
        adapter=adapter,
        controller=ctrl,
        kv_transfer_config={"kv_connector": "MooncakeStoreConnector"},
    )
    assert hook.fingerprint

    # 1. Controller-mode on_register_segment + callback-mode on_evict_request deferral.
    tokens = list(range(KVSTORE_GRAIN * 2 + 3))
    digests = ctrl._digests(tokens)
    seq = FakeSeq("r1", num_blocks=3, state_id=4)
    handle = hook.on_register_segment(
        ctrl,
        seq=seq,
        digests=digests,
        already=0,
        count=2,
        block_ids=(30, 31),
        state_slot=4,
    )
    assert handle is not None
    assert copy_started.wait(timeout=5.0)

    unpinned: list[list[int]] = []
    released_states: list[int] = []
    hook.on_evict_request(
        [30, 31, 99],
        [4, 8],
        unpin_fn=lambda blks: unpinned.append(list(blks)),
        release_state_fn=lambda slot: released_states.append(slot),
    )
    # Non-inflight block 99 and state 8 are released immediately; 30/31/4 are deferred.
    assert unpinned == [[99]]
    assert released_states == [8]

    allow_copy.set()
    assert handle.future is not None
    handle.future.result(timeout=5.0)
    assert sorted(b for batch in unpinned for b in batch) == [30, 31, 99]
    assert sorted(released_states) == [4, 8]

    # 2. Controller-mode admit_with_l2 hits L2 and updates controller hit/pending state.
    seq_hit = hook.admit_with_l2(ctrl, adapter, "ext-1", tokens, {}, {})
    assert seq_hit is not None
    assert seq_hit.num_cached_tokens == KVSTORE_GRAIN * 2
    assert ctrl._hit_tokens["ext-1"] == KVSTORE_GRAIN * 2
    assert "int-ext-1" in ctrl._pending

    # 3. Controller-mode admit_with_l2 returns None on L2 miss (fail-open to _cold_add).
    miss_tokens = list(range(5000, 5000 + KVSTORE_GRAIN * 2 + 3))
    assert hook.admit_with_l2(ctrl, adapter, "ext-miss", miss_tokens, {}, {}) is None

    hook.drain_and_close()


def test_collective_rpc_dispatch_omits_unpicklable_on_hbm_copied() -> None:
    """When dispatching over model_executor.collective_rpc, kwargs must be 100% pickleable."""
    import pickle

    from deepinfer_turbo.kv_cache.l2_cascade import _resolve_kv_ext_call

    rpc_calls: list[tuple[str, tuple[Any, ...], dict[str, Any]]] = []
    rpc_started = threading.Event()
    allow_rpc_return = threading.Event()

    def collective_rpc(method: str, args: tuple[Any, ...] = (), kwargs: dict[str, Any] | None = None) -> list[Any]:
        kw = dict(kwargs or {})
        # Must be strictly pickleable (no local closures like on_hbm_copied).
        pickle.dumps((method, args, kw))
        rpc_calls.append((method, args, kw))
        action = args[0]
        if action == "store":
            assert "on_hbm_copied" not in kw
            rpc_started.set()
            assert allow_rpc_return.wait(timeout=5.0)
            return [{"ok": True, "stored_blocks": len(kw["block_ids"]), "stored_state": True}]
        if action == "close":
            return [{"ok": True}]
        return [{"ok": True}]

    engine = types.SimpleNamespace(
        model_executor=types.SimpleNamespace(collective_rpc=collective_rpc)
    )
    adapter = types.SimpleNamespace(engine=engine)
    engine_core = types.SimpleNamespace()

    call_fn = _resolve_kv_ext_call(engine_core, adapter)
    assert getattr(call_fn, "_is_rpc", False) is True

    hook = L2CascadeHook(
        fingerprint="fp-rpc",
        sync_write=False,
        kv_ext_call=call_fn,
    )
    tokens = list(range(KVSTORE_GRAIN * 2 + 5))
    digests = compute_chained_digests(tokens)
    handle = hook.on_register_segment(
        digests=digests,
        already=0,
        count=2,
        block_ids=[41, 42],
        state_slot=6,
        has_state=True,
    )
    assert handle is not None
    assert rpc_started.wait(timeout=5.0)

    # Trigger deferred eviction while RPC store is in flight.
    unpinned: list[list[int]] = []
    released_states: list[int] = []
    hook.on_evict_request(
        [41, 42],
        [6],
        unpin_fn=lambda blks: unpinned.append(list(blks)),
        release_state_fn=lambda slot: released_states.append(slot),
    )
    assert unpinned == []
    assert released_states == []

    # Returning from RPC triggers finally: _release_pins() cleanly.
    allow_rpc_return.set()
    assert handle.future is not None
    handle.future.result(timeout=5.0)
    assert sorted(b for batch in unpinned for b in batch) == [41, 42]
    assert released_states == [6]
    assert any(args == ("store",) for _, args, _ in rpc_calls)

    hook.drain_and_close()


def test_resolve_kv_ext_call_deepinfer_run_workers() -> None:
    """DeepInfer LLMEngine dispatches via _run_workers('kv_ext_call', action=..., **kwargs)."""
    import pickle

    from deepinfer_turbo.kv_cache.l2_cascade import _resolve_kv_ext_call

    calls: list[tuple[str, dict[str, Any]]] = []

    def fake_run_workers(method: str, driver_kwargs: dict[str, Any] | None = None, **kwargs: Any) -> Any:
        assert method == "kv_ext_call"
        pickle.dumps((method, driver_kwargs, kwargs))
        action = kwargs["action"]
        calls.append((action, dict(kwargs)))
        if action == "init":
            # 0002-worker-py.patch returns bool True on init, not a dict!
            return True
        if action == "info":
            return {
                "ok": True,
                "block_nbytes": 114048,
                "state_nbytes": 3059232,
                "dtype": "uint8",
                "tp_size": 1,
                "cp_size": 1,
                "has_state": True,
            }
        if action == "store":
            assert "on_hbm_copied" not in kwargs
            return [{"ok": True, "stored_blocks": len(kwargs["block_ids"]), "stored_state": True}]
        if action == "close":
            return [True]
        return {"ok": True}

    engine = types.SimpleNamespace(_run_workers=fake_run_workers)
    adapter = types.SimpleNamespace(engine=engine)
    engine_core = types.SimpleNamespace(model="DeepSeek-V4.1-Flash")

    call_fn = _resolve_kv_ext_call(engine_core, adapter)
    assert getattr(call_fn, "_is_rpc", False) is True
    assert call_fn("init", config={"kv_connector": "MooncakeStoreConnector"}) == {"ok": True}

    # Build L2CascadeHook via from_engine_core using _run_workers end-to-end.
    ctrl = types.SimpleNamespace(_grain=KVSTORE_GRAIN, _hasher=None)
    hook = L2CascadeHook.from_engine_core(
        engine_core=engine_core,
        adapter=adapter,
        controller=ctrl,
        kv_transfer_config={"kv_connector": "MooncakeStoreConnector", "kv_pool": {"sync_write": True}},
    )
    tokens = list(range(KVSTORE_GRAIN * 2 + 3))
    digests = compute_chained_digests(tokens)
    handle = hook.on_register_segment(
        digests=digests,
        already=0,
        count=2,
        block_ids=[11, 12],
        state_slot=3,
        has_state=True,
    )
    assert handle is not None and handle.ok is True
    assert hook.tracker.inflight_count == 0
    hook.drain_and_close()

    # Also verify driver_worker.run_workers fallback when engine._run_workers is absent.
    dw_calls: list[str] = []

    def dw_run_workers(method: str, driver_kwargs: dict[str, Any] | None = None, **kwargs: Any) -> Any:
        assert method == "kv_ext_call"
        dw_calls.append(kwargs["action"])
        return True if kwargs["action"] == "init" else {"ok": True}

    engine_dw = types.SimpleNamespace(driver_worker=types.SimpleNamespace(run_workers=dw_run_workers))
    call_dw = _resolve_kv_ext_call(types.SimpleNamespace(), types.SimpleNamespace(engine=engine_dw))
    assert getattr(call_dw, "_is_rpc", False) is True
    assert call_dw("init") == {"ok": True}
    assert dw_calls == ["init"]



