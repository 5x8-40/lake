"""零外部依赖端到端测试：Mock 引擎 + 内存模拟 Mooncake 池 + 真 kvcm 全五层。

不需要 GPU、不需要安装 mooncake / vllm / docker，本机 pytest 直接跑通：
- L1: 真 IntentGrpcServer（ephemeral 端口）+ gRPC Stub
- L2: 真 TaskEngine（FlowRegistry + 传输闸 + 段准入）+ 真 KeepaliveLoop + 全部 Flow
- L3: 真 KvOps + PrefixLockTable（同前缀串行化）
- L4: 真 MooncakeBackend + 真 KeyComputer（TP=2 rank 展开）+ InstanceDirectory
- L5: 真 sqlite Ledger（任务状态机 + 保活表）

模拟池（MockMooncakePool）实现 Mooncake Store 的核心物理语义：
- 多实例多段内存副本 + 真实段容量占用统计（/query_segment）
- 真实 lease TTL 计时：到期自动从内存驱逐并 offload 到 LOCAL_DISK
- 读操作（is_exist / GetReplicaList）自动续租；GetReplicaList 累计命中触发 promotion
- admin /batch_query_keys 零副作用（不续租、不计命中）
- create_copy_task / create_move_task / batch_remove 真实增删段副本
"""

from __future__ import annotations

import asyncio
import enum
import os
import sys
import tempfile
import threading
import time
import types
from dataclasses import dataclass, field

import grpc
import pytest

from kvcm.api.grpc_server import IntentGrpcServer
from kvcm.api.pb import kvcm_intent_pb2 as pb
from kvcm.api.pb import kvcm_intent_pb2_grpc as pb_grpc
from kvcm.backends.mooncake.admin_main import KeyReplicaQuery, MemoryReplicaView
from kvcm.backends.mooncake.backend import MooncakeBackend
from kvcm.backends.mooncake.capability import mooncake_main
from kvcm.backends.mooncake.client import StoreClient
from kvcm.engines.vllm.keys import KeyComputer
from kvcm.flows import DrainMode, ReleaseLevel
from kvcm.instances import InstanceDirectory
from kvcm.ledger import Ledger
from kvcm.loops import KeepaliveLoop
from kvcm.ops.types import InstanceId, Prefix
from kvcm.task_engine import IntentSpec, IntentStatus, TaskEngine


class _MockTaskStatus(enum.Enum):
    PENDING = 0
    RUNNING = 1
    SUCCESS = 2
    FAILED = 3


@dataclass
class _TaskResp:
    status: _MockTaskStatus
    message: str = ""


@dataclass
class _KeyEntry:
    size: int
    memory_segs: set[str] = field(default_factory=set)
    local_disk: bool = False
    disk_origin_seg: str | None = None
    lease_until: float = 0.0
    promote_hits: int = 0


class MockMooncakePool:
    """线程安全的内存模拟 Mooncake Store（含真实 lease TTL / offload / 容量配额）。"""

    def __init__(
        self,
        segment_capacities: dict[str, int],
        *,
        lease_ttl_s: float = 0.12,
        promote_threshold: int = 2,
        offload_enabled: bool = True,
    ) -> None:
        self._lock = threading.RLock()
        self._cap = dict(segment_capacities)
        self._lease_ttl_s = lease_ttl_s
        self._promote_threshold = promote_threshold
        self._offload_enabled = offload_enabled
        self._keys: dict[str, _KeyEntry] = {}
        self._tasks: dict[tuple[int, int], _TaskResp] = {}
        self._next_tid = 1

    def _evict_expired_locked(self) -> None:
        now = time.monotonic()
        for entry in self._keys.values():
            if entry.memory_segs and now >= entry.lease_until:
                if self._offload_enabled:
                    if entry.disk_origin_seg is None:
                        entry.disk_origin_seg = sorted(entry.memory_segs)[0]
                    entry.local_disk = True
                entry.memory_segs.clear()
                entry.promote_hits = 0

    def _seg_used_locked(self, seg: str) -> int:
        return sum(
            e.size for e in self._keys.values() if seg in e.memory_segs
        )

    # ---- Mock 引擎侧写入接口 ----
    def engine_put_prefix(
        self,
        kc: KeyComputer,
        directory: InstanceDirectory,
        instance: InstanceId,
        prefix: Prefix,
        *,
        bytes_per_key: int = 1024,
    ) -> list[str]:
        """模拟推理引擎把前缀 KV 写入本机各 rank 对应的段。"""
        keys = kc.keys_for_tokens(prefix.token_ids)
        plan = kc.build_plan(keys, list(directory.locate(instance)))
        with self._lock:
            self._evict_expired_locked()
            now = time.monotonic()
            for key, seg in plan:
                if self._seg_used_locked(seg) + bytes_per_key > self._cap[seg]:
                    raise RuntimeError(f"mock engine put overflow on {seg}")
                entry = self._keys.get(key)
                if entry is None:
                    entry = _KeyEntry(
                        size=bytes_per_key,
                        memory_segs={seg},
                        disk_origin_seg=seg,
                        lease_until=now + self._lease_ttl_s,
                    )
                    self._keys[key] = entry
                else:
                    entry.memory_segs.add(seg)
                    entry.lease_until = now + self._lease_ttl_s
        return keys

    def snapshot_memory_segs(self, key: str) -> set[str]:
        with self._lock:
            self._evict_expired_locked()
            entry = self._keys.get(key)
            return set(entry.memory_segs) if entry else set()

    def has_local_disk(self, key: str) -> bool:
        with self._lock:
            self._evict_expired_locked()
            entry = self._keys.get(key)
            return bool(entry and entry.local_disk)

    # ---- 供 MooncakeBackend.client 调用的 RPC 通道 ----
    def make_client(self) -> StoreClient:
        pool = self

        class _Client(StoreClient):
            def is_exist(self, keys: list[str]) -> list[bool]:
                with pool._lock:
                    pool._evict_expired_locked()
                    now = time.monotonic()
                    out: list[bool] = []
                    for k in keys:
                        e = pool._keys.get(k)
                        present = e is not None and (bool(e.memory_segs) or e.local_disk)
                        if present and e is not None and e.memory_segs:
                            # 读即续租（Mooncake F9）
                            e.lease_until = now + pool._lease_ttl_s
                        out.append(present)
                    return out

            def batch_memory_replica_endpoints(
                self, keys: list[str]
            ) -> dict[str, list[str]]:
                with pool._lock:
                    pool._evict_expired_locked()
                    now = time.monotonic()
                    res: dict[str, list[str]] = {}
                    for k in keys:
                        e = pool._keys.get(k)
                        if e is None:
                            res[k] = []
                            continue
                        if not e.memory_segs and e.local_disk:
                            # GetReplicaList 累计命中触发提回
                            e.promote_hits += 1
                            if e.promote_hits >= pool._promote_threshold and e.disk_origin_seg:
                                e.memory_segs.add(e.disk_origin_seg)
                                e.lease_until = now + pool._lease_ttl_s
                        elif e.memory_segs:
                            e.lease_until = now + pool._lease_ttl_s
                        res[k] = sorted(e.memory_segs)
                    return res

            def batch_memory_replica_sizes(
                self, keys: list[str]
            ) -> dict[str, list[tuple[str, int, tuple[int, ...]]]]:
                with pool._lock:
                    pool._evict_expired_locked()
                    now = time.monotonic()
                    res: dict[str, list[tuple[str, int, tuple[int, ...]]]] = {}
                    for k in keys:
                        e = pool._keys.get(k)
                        if e is None or not e.memory_segs:
                            res[k] = []
                        else:
                            e.lease_until = now + pool._lease_ttl_s
                            res[k] = [(seg, e.size, (0x1000,)) for seg in sorted(e.memory_segs)]
                    return res

            def create_copy_task(self, key: str, targets: list[str]):
                with pool._lock:
                    pool._evict_expired_locked()
                    tid = (1, pool._next_tid)
                    pool._next_tid += 1
                    e = pool._keys.get(key)
                    target = targets[0]
                    if e is None or not e.memory_segs:
                        pool._tasks[tid] = _TaskResp(_MockTaskStatus.FAILED, "no source")
                        return tid
                    if target not in e.memory_segs:
                        if pool._seg_used_locked(target) + e.size > pool._cap[target]:
                            pool._tasks[tid] = _TaskResp(
                                _MockTaskStatus.FAILED, "NO_AVAILABLE_HANDLE"
                            )
                            return tid
                        e.memory_segs.add(target)
                    e.lease_until = time.monotonic() + pool._lease_ttl_s
                    pool._tasks[tid] = _TaskResp(_MockTaskStatus.SUCCESS)
                    return tid

            def create_move_task(self, key: str, source: str, target: str):
                with pool._lock:
                    pool._evict_expired_locked()
                    tid = (2, pool._next_tid)
                    pool._next_tid += 1
                    e = pool._keys.get(key)
                    if e is None or source not in e.memory_segs:
                        pool._tasks[tid] = _TaskResp(_MockTaskStatus.FAILED, "source missing")
                        return tid
                    if target not in e.memory_segs:
                        if pool._seg_used_locked(target) + e.size > pool._cap[target]:
                            pool._tasks[tid] = _TaskResp(
                                _MockTaskStatus.FAILED, "NO_AVAILABLE_HANDLE"
                            )
                            return tid
                        e.memory_segs.add(target)
                    e.memory_segs.discard(source)
                    e.lease_until = time.monotonic() + pool._lease_ttl_s
                    pool._tasks[tid] = _TaskResp(_MockTaskStatus.SUCCESS)
                    return tid

            def query_task(self, task_id):
                with pool._lock:
                    return pool._tasks[task_id]

            def batch_remove(self, keys: list[str], force: bool) -> None:
                with pool._lock:
                    pool._evict_expired_locked()
                    now = time.monotonic()
                    for k in keys:
                        e = pool._keys.get(k)
                        if e is None:
                            continue
                        if not force and e.memory_segs and now < e.lease_until:
                            # force=False 遇到有效 lease 拒绝删除（与真实 Mooncake 一致）
                            raise RuntimeError(f"lease still active for {k}")
                        pool._keys.pop(k, None)

        return _Client()

    # ---- 供 MooncakeBackend.admin 调用的零副作用 HTTP admin 通道 ----
    def make_admin(self):
        pool = self

        class _Admin:
            def query_segment(self, seg: str) -> tuple[int, int]:
                with pool._lock:
                    pool._evict_expired_locked()
                    if seg not in pool._cap:
                        raise RuntimeError(f"segment not found: {seg}")
                    return (pool._seg_used_locked(seg), pool._cap[seg])

            def batch_query_keys(self, keys: list[str]) -> dict[str, KeyReplicaQuery]:
                # 零副作用：只推进过期驱逐，绝不延长 lease_until 或增加 promote_hits
                with pool._lock:
                    pool._evict_expired_locked()
                    out: dict[str, KeyReplicaQuery] = {}
                    for k in keys:
                        e = pool._keys.get(k)
                        if e is None:
                            out[k] = KeyReplicaQuery(
                                key=k, ok=False, memory=(), disk_replicas=0, local_disk_replicas=0
                            )
                            continue
                        mem = tuple(
                            MemoryReplicaView(seg, size=e.size, buffer_address=0x1000)
                            for seg in sorted(e.memory_segs)
                        )
                        out[k] = KeyReplicaQuery(
                            key=k,
                            ok=True,
                            memory=mem,
                            disk_replicas=1 if e.local_disk else 0,
                            local_disk_replicas=1 if e.local_disk else 0,
                        )
                    return out

        return _Admin()


class _LoopThread:
    def __init__(self) -> None:
        self.loop = asyncio.new_event_loop()
        self._ready = threading.Event()
        self._thread = threading.Thread(target=self._run, daemon=True)
        self._thread.start()
        self._ready.wait(timeout=5)

    def _run(self) -> None:
        asyncio.set_event_loop(self.loop)
        self._ready.set()
        self.loop.run_forever()

    def call(self, coro, timeout: float = 10.0):
        return asyncio.run_coroutine_threadsafe(coro, self.loop).result(timeout=timeout)

    def stop(self) -> None:
        self.loop.call_soon_threadsafe(self.loop.stop)
        self._thread.join(timeout=5)
        self.loop.close()


@pytest.fixture()
def fake_mooncake_mod(monkeypatch):
    mod = types.ModuleType("mooncake.store")
    mod.TaskStatus = _MockTaskStatus  # type: ignore[attr-defined]
    pkg = types.ModuleType("mooncake")
    pkg.store = mod  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "mooncake", pkg)
    monkeypatch.setitem(sys.modules, "mooncake.store", mod)
    return mod


def _wait_intent(engine: TaskEngine, intent_id: str, timeout: float = 5.0) -> IntentStatus:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        st = engine.intent_status(intent_id)
        if st is not None and st is not IntentStatus.PENDING:
            return st
        time.sleep(0.01)
    raise AssertionError(f"intent {intent_id} stuck at {engine.intent_status(intent_id)}")


def test_mock_engine_full_lifecycle_grpc_prefetch_demote_promote_drain_remove(
    fake_mooncake_mod, monkeypatch
) -> None:
    """Mock 引擎 + 模拟池 + 真 kvcm 全五层闭环：
    gRPC Prefetch → Keepalive 续租 → 并发 Demote 防续租打穿 → Promote 提回 → Drain MOVE → SessionEnd REMOVE。
    """
    lease_ttl_s = 0.12
    pool = MockMooncakePool(
        {
            "seg-A0": 64 * 1024,
            "seg-A1": 64 * 1024,
            "seg-B0": 64 * 1024,
            "seg-B1": 64 * 1024,
        },
        lease_ttl_s=lease_ttl_s,
        promote_threshold=2,
    )
    directory = InstanceDirectory()
    inst_a = InstanceId("inst-A")
    inst_b = InstanceId("inst-B")
    directory.register(inst_a, ["seg-A0", "seg-A1"])
    directory.register(inst_b, ["seg-B0", "seg-B1"])

    kc = KeyComputer(model_name="qwen", tp_size=2)
    monkeypatch.setattr(
        kc, "keys_for_tokens", lambda ids: kc.expand([f"blk-{ids[0]}"])
    )

    p1 = Prefix(model_id="qwen", token_ids=(10, 11, 12))
    p2 = Prefix(model_id="qwen", token_ids=(20, 21, 22))
    p1_keys = pool.engine_put_prefix(kc, directory, inst_a, p1, bytes_per_key=1024)
    p2_keys = pool.engine_put_prefix(kc, directory, inst_a, p2, bytes_per_key=1024)

    with tempfile.NamedTemporaryFile(suffix=".sqlite", delete=False) as f:
        ledger_path = f.name

    lt = _LoopThread()
    led = Ledger(ledger_path)
    server = None
    channel = None
    engine = None
    keepalive = None
    try:
        backend = MooncakeBackend(
            client=pool.make_client(),
            key_computer=kc,
            locate=directory.locate,
            capability=mooncake_main(),
            ledger=led,
            admin=pool.make_admin(),
            lease_ttl_s=lease_ttl_s,
            promote_hits=2,
            list_instances=lambda: [inst_a, inst_b],
        )

        async def _boot():
            ka = KeepaliveLoop(backend, led, interval_s=0.04, window_s=60.0)
            eng = TaskEngine(backend, keepalive=ka, max_concurrent=2)
            ka.start()
            eng.start()
            return eng, ka

        engine, keepalive = lt.call(_boot())
        server = IntentGrpcServer(("127.0.0.1", 0), engine)
        server.start()
        channel = grpc.insecure_channel(f"127.0.0.1:{server.port}")
        grpc.channel_ready_future(channel).result(timeout=5)
        stub = pb_grpc.KvcmIntentStub(channel)

        # 1. gRPC SubmitIntent → PrefetchFlow 搬 P1 到 inst-B + 自动登记保活
        resp = stub.SubmitIntent(
            pb.SubmitIntentRequest(
                prefix=pb.Prefix(model_id=p1.model_id, token_ids=p1.token_ids),
                target=str(inst_b),
            )
        )
        assert _wait_intent(engine, resp.intent_id) is IntentStatus.READY
        assert (
            stub.GetTask(pb.GetTaskRequest(intent_id=resp.intent_id)).status
            == pb.GetTaskResponse.READY
        )
        assert led.has_keepalive(p1)
        for k, seg in zip(p1_keys, ["seg-B0", "seg-B1"]):
            assert seg in pool.snapshot_memory_segs(k)

        # 2. KeepaliveLoop 持续续租：超过 1.6× lease_ttl 后 P1 仍在内存未落盘
        time.sleep(lease_ttl_s * 1.6)
        assert all(pool.snapshot_memory_segs(k) for k in p1_keys)

        # 3. 并发 DEMOTE(P1) 与 KeepaliveLoop.sweep_once()：前缀锁防续租打穿，真实到期落盘
        async def _demote_with_concurrent_sweep():
            t_dem = asyncio.create_task(
                engine.run_spec(IntentSpec.demote(p1, wait_lease_s=lease_ttl_s + 0.03, poll_s=0.01))
            )
            await asyncio.sleep(0.02)
            t_sweep = asyncio.create_task(keepalive.sweep_once())
            st, _ = await asyncio.gather(t_dem, t_sweep)
            return st

        assert lt.call(_demote_with_concurrent_sweep()) is IntentStatus.DONE
        assert not led.has_keepalive(p1)
        assert all(pool.has_local_disk(k) and not pool.snapshot_memory_segs(k) for k in p1_keys)

        # 4. PROMOTE(P1, target=inst-B)：触发池提回 + 搬到 inst-B
        k_pro = engine.submit(IntentSpec.promote(p1, target=inst_b, poll_s=0.01, timeout_s=3.0))
        assert _wait_intent(engine, k_pro) is IntentStatus.READY
        for k, seg in zip(p1_keys, ["seg-B0", "seg-B1"]):
            assert seg in pool.snapshot_memory_segs(k)

        # 5. 先确保 P2 在 inst-A 内存（刷新一次 lease），再 DRAIN(inst-A → inst-B, MOVE)
        pool.engine_put_prefix(kc, directory, inst_a, p2, bytes_per_key=1024)
        k_dr = engine.submit(
            IntentSpec.drain(inst_a, [p2], inst_b, mode=DrainMode.MOVE, poll_s=0.01, timeout_s=3.0)
        )
        assert _wait_intent(engine, k_dr) is IntentStatus.DONE
        for k, src_seg, tgt_seg in zip(p2_keys, ["seg-A0", "seg-A1"], ["seg-B0", "seg-B1"]):
            segs = pool.snapshot_memory_segs(k)
            assert src_seg not in segs
            assert tgt_seg in segs

        # 6. SESSION_END([P1, P2], REMOVE, force=False)：等 lease 到期后真删池中全部副本
        k_se = engine.submit(
            IntentSpec.session_end(
                [p1, p2],
                level=ReleaseLevel.REMOVE,
                force=False,
                wait_lease_s=lease_ttl_s + 0.03,
                poll_s=0.01,
                timeout_s=5.0,
            )
        )
        assert _wait_intent(engine, k_se) is IntentStatus.DONE
        assert lt.call(backend.exists(p1)) is False
        assert lt.call(backend.exists(p2)) is False
    finally:
        if channel is not None:
            channel.close()
        if server is not None:
            server.stop()
        if keepalive is not None:
            lt.call(keepalive.stop())
        if engine is not None:
            lt.call(engine.shutdown(timeout_s=2.0))
        lt.stop()
        led.close()
        os.unlink(ledger_path)


def test_mock_engine_segment_admission_blocks_move_until_remove_frees_room(
    fake_mooncake_mod, monkeypatch
) -> None:
    """段容量准入全链路：inst-B 满时 MOVE 在闸外等待，REMOVE 释放空间后自动放行到达 READY。"""
    # inst-B 每段仅 1024B，刚好放 1 条前缀（每 key 1024B）
    pool = MockMooncakePool(
        {
            "seg-A0": 8192,
            "seg-A1": 8192,
            "seg-B0": 1024,
            "seg-B1": 1024,
        },
        lease_ttl_s=5.0,
    )
    directory = InstanceDirectory()
    inst_a = InstanceId("inst-A")
    inst_b = InstanceId("inst-B")
    directory.register(inst_a, ["seg-A0", "seg-A1"])
    directory.register(inst_b, ["seg-B0", "seg-B1"])

    kc = KeyComputer(model_name="qwen", tp_size=2)
    monkeypatch.setattr(
        kc, "keys_for_tokens", lambda ids: kc.expand([f"blk-{ids[0]}"])
    )
    p1 = Prefix(model_id="qwen", token_ids=(1, 2, 3))
    p2 = Prefix(model_id="qwen", token_ids=(4, 5, 6))
    pool.engine_put_prefix(kc, directory, inst_a, p1, bytes_per_key=1024)
    p2_keys = pool.engine_put_prefix(kc, directory, inst_a, p2, bytes_per_key=1024)

    with tempfile.NamedTemporaryFile(suffix=".sqlite", delete=False) as f:
        ledger_path = f.name
    led = Ledger(ledger_path)

    async def scenario() -> None:
        backend = MooncakeBackend(
            client=pool.make_client(),
            key_computer=kc,
            locate=directory.locate,
            capability=mooncake_main(),
            ledger=led,
            admin=pool.make_admin(),
            lease_ttl_s=5.0,
        )
        eng = TaskEngine(backend, max_concurrent=2)
        eng.start()
        try:
            # 先把 P1 预热到 inst-B，占满 seg-B0/seg-B1
            k_pre = eng.submit_intent(p1, inst_b, poll_s=0.01)
            while eng.intent_status(k_pre) is IntentStatus.PENDING:
                await asyncio.sleep(0.01)
            assert eng.intent_status(k_pre) is IntentStatus.READY

            # 再提交 MOVE(P2, inst-A → inst-B)：inst-B 已满，应在闸外持续等待而非失败
            k_move = eng.submit(IntentSpec.move(p2, inst_b, inst_a, poll_s=0.01, timeout_s=3.0))
            await asyncio.sleep(0.08)
            assert eng.intent_status(k_move) is IntentStatus.PENDING

            # 强删 P1 腾出 inst-B 空间：MOVE(P2) 自动放行并成功 READY
            k_rem = eng.submit(IntentSpec.remove(p1, force=True, poll_s=0.01))
            while eng.intent_status(k_rem) is IntentStatus.PENDING:
                await asyncio.sleep(0.01)
            assert eng.intent_status(k_rem) is IntentStatus.DONE

            deadline = time.monotonic() + 2.0
            while eng.intent_status(k_move) is IntentStatus.PENDING and time.monotonic() < deadline:
                await asyncio.sleep(0.01)
            assert eng.intent_status(k_move) is IntentStatus.READY
            for k, tgt_seg in zip(p2_keys, ["seg-B0", "seg-B1"]):
                assert tgt_seg in pool.snapshot_memory_segs(k)
        finally:
            await eng.shutdown(timeout_s=2.0)

    try:
        asyncio.run(scenario())
    finally:
        led.close()
        os.unlink(ledger_path)
