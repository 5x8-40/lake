# SPDX-License-Identifier: Apache-2.0
"""Pure-CPU unit tests for WorkerKVAgent, HostStagingPool, and CP>1 collectives."""

from __future__ import annotations

import threading
import types

import pytest

from deepinfer_turbo.kv_cache.transfer.backends.mooncake_dual_pool import (
    DualPoolConfig,
    DualPoolMooncakeBackend,
)
from deepinfer_turbo.kv_cache.worker_agent import (
    ALIGN_2MIB,
    DirectHbmTransportAdapter,
    HostStagingPool,
    WorkerKVAgent,
    is_2mib_aligned,
)

from .conftest import FakeMooncakeStore

pytestmark = pytest.mark.cpu


class FakeCacheEngine:
    def __init__(self, num_blocks: int, block_bytes: int, num_states: int, state_bytes: int) -> None:
        self.gpu_blocks = [bytearray(block_bytes) for _ in range(num_blocks)]
        self.gpu_states = [bytearray(state_bytes) for _ in range(num_states)]


class FakeWorker:
    def __init__(
        self,
        *,
        num_blocks: int = 8,
        block_bytes: int = 256,
        num_states: int = 4,
        state_bytes: int = 512,
        cp_rank: int = 0,
        cp_size: int = 1,
        tp_size: int = 1,
        dp_rank: int = 0,
        cpu_cp_group: object = None,
    ) -> None:
        self.cache_engine = FakeCacheEngine(num_blocks, block_bytes, num_states, state_bytes)
        self.cp_rank = cp_rank
        self.cp_size = cp_size
        self.tp_size = tp_size
        self.dp_rank = dp_rank
        self.cpu_cp_group = cpu_cp_group


class FakeCpuCpGroup:
    """Thread-safe simulated CPU Gloo all_reduce(MIN) barrier across *world_size* ranks."""

    def __init__(self, world_size: int) -> None:
        self.world_size = world_size
        self._lock = threading.Lock()
        self._cond = threading.Condition(self._lock)
        self._round = 0
        self._inputs: list[list[int]] = []
        self._result: list[int] = []

    def all_reduce_min(self, values: list[int]) -> list[int]:
        with self._cond:
            my_round = self._round
            self._inputs.append(list(values))
            if len(self._inputs) == self.world_size:
                length = len(self._inputs[0])
                self._result = [
                    min(row[i] for row in self._inputs) for i in range(length)
                ]
                self._inputs.clear()
                self._round += 1
                self._cond.notify_all()
                return list(self._result)
            ok = self._cond.wait_for(lambda: self._round > my_round, timeout=5.0)
            if not ok:
                raise TimeoutError("CP collective barrier timed out (deadlock!)")
            return list(self._result)


def _make_backend(blk: FakeMooncakeStore, swa: FakeMooncakeStore, *, staging_mb: int = 4) -> DualPoolMooncakeBackend:
    cfg = DualPoolConfig.small_16g(staging_mb=staging_mb)
    return DualPoolMooncakeBackend(
        cfg,
        block_store_factory=lambda: blk,
        swa_store_factory=lambda: swa,
        acl_init_fn=lambda p, d: False,
        openssl_preload_fn=lambda: [],
    )


def test_host_staging_pool_2mib_alignment_and_bounds() -> None:
    pool = HostStagingPool(capacity_bytes=2 << 20)
    try:
        assert pool.is_aligned_2mib is True
        assert pool.base_ptr % ALIGN_2MIB == 0
        assert pool.capacity_bytes == 2 << 20

        with pool.acquire(1024) as s1:
            assert s1.ptr == pool.base_ptr
            assert len(s1.view) == 1024
            assert pool.in_use_bytes == 1024
            s1.view[:4] = b"TEST"
            with pool.acquire(1024) as s2:
                assert s2.ptr >= s1.ptr + 1024
                assert pool.in_use_bytes == 2048
        assert pool.in_use_bytes == 0

        with pytest.raises(MemoryError):
            with pool.acquire(4 << 20):
                pass
    finally:
        pool.close()


def test_worker_agent_store_exists_load_bit_exact_roundtrip(
    fake_store_pair: tuple[FakeMooncakeStore, FakeMooncakeStore],
) -> None:
    blk_store, swa_store = fake_store_pair
    worker_src = FakeWorker(num_blocks=6, block_bytes=256, num_states=4, state_bytes=512, dp_rank=0)
    worker_dst = FakeWorker(num_blocks=6, block_bytes=256, num_states=4, state_bytes=512, dp_rank=1)

    # Populate distinct deterministic payloads on DP0.
    worker_src.cache_engine.gpu_blocks[1][:] = bytes([0xA1] * 256)
    worker_src.cache_engine.gpu_blocks[2][:] = bytes([0xB2] * 256)
    worker_src.cache_engine.gpu_states[3][:] = bytes([(i * 7) & 0xFF for i in range(512)])

    agent_src = WorkerKVAgent.from_worker(worker_src, backend=_make_backend(blk_store, swa_store))
    agent_dst = WorkerKVAgent.from_worker(worker_dst, backend=_make_backend(blk_store, swa_store))
    try:
        info = agent_src.handle("info")
        assert info["ok"] is True
        assert info["ready"] is True
        assert info["block_nbytes"] == 256
        assert info["state_nbytes"] == 512
        assert info["has_state"] is True
        assert info["dp_rank"] == 0

        kv_keys = ["di_v41:kv:fp:0:k0", "di_v41:kv:fp:1:k1"]
        st_key = "di_v41:st:fp:1:k1"
        hbm_copied_events: list[str] = []

        store_res = agent_src.handle(
            "store",
            block_ids=[1, 2],
            kv_keys=kv_keys,
            state_slot=3,
            state_key=st_key,
            on_hbm_copied=lambda: hbm_copied_events.append("copied"),
        )
        assert store_res == {"ok": True, "stored_blocks": 2, "stored_state": True}
        assert hbm_copied_events == ["copied"]

        # DP1 probes existence and loads into different local slots.
        ex = agent_dst.handle(
            "exists",
            kv_keys=kv_keys + ["di_v41:kv:fp:2:miss"],
            state_keys=["di_v41:st:fp:0:k0", st_key, "di_v41:st:fp:2:miss"],
            require_state=True,
        )
        assert ex == {"ok": True, "kv_exists": [1, 1, 0], "state_exists": [0, 1, 0]}

        load_res = agent_dst.handle(
            "load",
            block_ids=[4, 5],
            kv_keys=kv_keys,
            state_slot=1,
            state_key=st_key,
        )
        assert load_res == {"ok": True, "loaded_blocks": 2, "loaded_state": True}
        assert bytes(worker_dst.cache_engine.gpu_blocks[4]) == bytes([0xA1] * 256)
        assert bytes(worker_dst.cache_engine.gpu_blocks[5]) == bytes([0xB2] * 256)
        assert bytes(worker_dst.cache_engine.gpu_states[1]) == bytes(worker_src.cache_engine.gpu_states[3])

        stats = agent_dst.handle("stats")
        assert stats["ok"] is True
        assert stats["agent"]["load_blocks"] == 2
        assert stats["transport"]["staging_aligned_2mib"] == 1
    finally:
        agent_src.handle("close")
        agent_dst.handle("close")


def test_cp_gt_1_atomic_failure_and_collective_fallback() -> None:
    cp_group = FakeCpuCpGroup(world_size=2)
    blk0, swa0 = FakeMooncakeStore(), FakeMooncakeStore()
    blk1, swa1 = FakeMooncakeStore(fail_get=True), FakeMooncakeStore()

    w0 = FakeWorker(cp_rank=0, cp_size=2, cpu_cp_group=cp_group)
    w1 = FakeWorker(cp_rank=1, cp_size=2, cpu_cp_group=cp_group)

    a0 = WorkerKVAgent.from_worker(w0, backend=_make_backend(blk0, swa0))
    a1 = WorkerKVAgent.from_worker(w1, backend=_make_backend(blk1, swa1))
    try:
        # Seed only rank 0's store; rank 1 will fail get -> both must get ok=False atomically.
        w0.cache_engine.gpu_blocks[0][:] = bytes([0x55] * 256)
        assert a0.handle("store", block_ids=[0], kv_keys=["di_v41:kv:fp:0:x"])["ok"] is True

        results: dict[int, dict[str, object]] = {}

        def _run_load(rank: int, agent: WorkerKVAgent) -> None:
            results[rank] = agent.handle("load", block_ids=[1], kv_keys=["di_v41:kv:fp:0:x"])

        t0 = threading.Thread(target=_run_load, args=(0, a0))
        t1 = threading.Thread(target=_run_load, args=(1, a1))
        t0.start()
        t1.start()
        t0.join(timeout=5.0)
        t1.join(timeout=5.0)
        assert not t0.is_alive() and not t1.is_alive()
        assert results[0]["ok"] is False
        assert results[1]["ok"] is False
        assert results[0]["loaded_blocks"] == 0

        # Now test participate_collective_fallback: slave rank crashes before calling agent,
        # calls fallback instead; rank 0 must complete cleanly without hanging.
        r0_fallback: dict[str, object] = {}

        def _rank0_load() -> None:
            r0_fallback.update(a0.handle("load", block_ids=[1], kv_keys=["di_v41:kv:fp:0:x"]))

        def _rank1_fallback() -> None:
            WorkerKVAgent.participate_collective_fallback("load", worker=w1)

        t0 = threading.Thread(target=_rank0_load)
        t1 = threading.Thread(target=_rank1_fallback)
        t0.start()
        t1.start()
        t0.join(timeout=5.0)
        t1.join(timeout=5.0)
        assert not t0.is_alive() and not t1.is_alive()
        assert r0_fallback["ok"] is False

        # Non-collective actions must be a no-op in fallback.
        WorkerKVAgent.participate_collective_fallback("store", worker=w1)
        WorkerKVAgent.participate_collective_fallback("info", worker=w1)
    finally:
        a0.handle("close")
        a1.handle("close")


def test_direct_hbm_adapter_enforces_2mib_alignment(
    fake_store_pair: tuple[FakeMooncakeStore, FakeMooncakeStore],
) -> None:
    blk, swa = fake_store_pair
    backend = _make_backend(blk, swa)
    backend.connect()
    try:
        unaligned = types.SimpleNamespace(data_ptr=lambda: (2 << 20) + 64, nbytes=4 << 20, shape=(16, 256))
        with pytest.raises(ValueError, match="2 MiB aligned"):
            DirectHbmTransportAdapter(unaligned).register(backend)

        aligned = types.SimpleNamespace(data_ptr=lambda: 8 << 20, nbytes=4 << 20, shape=(16, 256))
        assert is_2mib_aligned(aligned.data_ptr())
        adapter = DirectHbmTransportAdapter(aligned)
        assert adapter.register(backend) is True
        assert (8 << 20) in blk.registered and (8 << 20) in swa.registered
        adapter.unregister(backend)
        assert (8 << 20) not in blk.registered and (8 << 20) not in swa.registered
    finally:
        backend.close()


def test_worker_base_0002_patch_contract_verbatim(
    fake_store_pair: tuple[FakeMooncakeStore, FakeMooncakeStore],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Exercise the exact verbatim WorkerBase.kv_ext_call body from 0002-worker-py.patch."""
    blk, swa = fake_store_pair

    class PatchedWorkerBase(FakeWorker):
        def kv_ext_call(self, action: str, **kwargs: object) -> object:
            if action == "init":
                from deepinfer_turbo.kv_cache.worker_agent import WorkerKVAgent

                self._kv_ext_agent = WorkerKVAgent.from_worker(self, **kwargs)
                return True
            agent = getattr(self, "_kv_ext_agent", None)
            if agent is None:
                from deepinfer_turbo.kv_cache.worker_agent import (
                    participate_collective_fallback,
                )

                participate_collective_fallback(action)
                return None
            return agent.handle_action(action, **kwargs)

    # 1. Failed/uninitialized agent invokes module-level participate_collective_fallback(action)
    #    with a single positional argument and returns None safely for CP==1.
    uninit_worker = PatchedWorkerBase(cp_size=1)
    assert uninit_worker.kv_ext_call("exists") is None
    assert uninit_worker.kv_ext_call("load") is None
    assert uninit_worker.kv_ext_call("info") is None

    # Also verify best-effort CP>1 fallback discovery via deepinfer PG when called with 1 arg.
    reduced_calls: list[list[int]] = []

    class _MockCpuCpGroup:
        def all_reduce_min(self, vals: list[int]) -> list[int]:
            reduced_calls.append(list(vals))
            return list(vals)

    sys_mod = __import__("sys")
    for mod_name in (
        "deepinfer",
        "deepinfer.model_executor",
        "deepinfer.model_executor.parallel_utils",
        "deepinfer.model_executor.parallel_utils.parallel_state",
    ):
        monkeypatch.setitem(sys_mod.modules, mod_name, types.ModuleType(mod_name))
    sys_mod.modules[
        "deepinfer.model_executor.parallel_utils.parallel_state"
    ].PG = types.SimpleNamespace(cp_size=2, cpu_cp_group=_MockCpuCpGroup())  # type: ignore[attr-defined]
    assert uninit_worker.kv_ext_call("load") is None
    assert reduced_calls == [[0]]

    # 2. Full init (including unexpected extra kwargs!) -> handle_action dispatch.
    worker = PatchedWorkerBase(num_blocks=4, block_bytes=128, num_states=2, state_bytes=256)
    worker.cache_engine.gpu_blocks[0][:] = bytes([0x3C] * 128)
    worker.cache_engine.gpu_states[0][:] = bytes([0x5A] * 256)

    init_ret = worker.kv_ext_call(
        "init",
        backend=_make_backend(blk, swa),
        unexpected_upstream_kwarg="ignored",
        another_extra=42,
    )
    assert init_ret is True
    try:
        info = worker.kv_ext_call("info")
        assert isinstance(info, dict) and info["ok"] is True and info["block_nbytes"] == 128

        st = worker.kv_ext_call(
            "store",
            block_ids=[0],
            kv_keys=["di_v41:kv:fp:0:aa"],
            state_slot=0,
            state_key="di_v41:st:fp:0:aa",
        )
        assert st == {"ok": True, "stored_blocks": 1, "stored_state": True}

        ex = worker.kv_ext_call(
            "exists",
            kv_keys=["di_v41:kv:fp:0:aa"],
            state_keys=["di_v41:st:fp:0:aa"],
            require_state=True,
        )
        assert ex == {"ok": True, "kv_exists": [1], "state_exists": [1]}

        ld = worker.kv_ext_call(
            "load",
            block_ids=[1],
            kv_keys=["di_v41:kv:fp:0:aa"],
            state_slot=1,
            state_key="di_v41:st:fp:0:aa",
        )
        assert ld == {"ok": True, "loaded_blocks": 1, "loaded_state": True}
        assert bytes(worker.cache_engine.gpu_blocks[1]) == bytes([0x3C] * 128)
        assert bytes(worker.cache_engine.gpu_states[1]) == bytes([0x5A] * 256)
    finally:
        assert worker.kv_ext_call("close") == {"ok": True}

