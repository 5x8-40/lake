"""D2.1 同前缀操作串行化测试：PrefixLockTable、MooncakeBackend 与 KeepaliveLoop 协同。"""

from __future__ import annotations

import asyncio
import os
import tempfile

import pytest

from conftest import run
from kvcm.backends.mooncake.admin_main import KeyReplicaQuery, MemoryReplicaView
from kvcm.backends.mooncake.backend import MooncakeBackend
from kvcm.backends.mooncake.capability import mooncake_main
from kvcm.engines.vllm.keys import KeyComputer
from kvcm.flows.demote import DemoteFlow
from kvcm.flows.prefetch import PrefetchFlow
from kvcm.flows.release import ReleaseFlow, ReleaseLevel
from kvcm.ledger import Ledger
from kvcm.loops import KeepaliveLoop
from kvcm.ops.base import KvOps, OpKind, TaskHandle, TaskStatus
from kvcm.ops.capability import BackendCapability
from kvcm.ops.locks import PrefixLockTable
from kvcm.ops.types import InstanceId, PinKind, Prefix

_P1 = Prefix(model_id="qwen", token_ids=(1, 2, 3))
_P2 = Prefix(model_id="qwen", token_ids=(4, 5, 6))
_T = InstanceId("inst-B")


# ---------------------------------------------------------------------------
# PrefixLockTable 基础语义
# ---------------------------------------------------------------------------


def test_prefix_lock_serializes_same_prefix_fifo() -> None:
    """同前缀并发获取严格串行且按 FIFO 顺序进入。"""
    table = PrefixLockTable()
    events: list[str] = []

    async def worker(name: str, hold_s: float) -> None:
        async with table.acquire(_P1):
            events.append(f"enter:{name}")
            await asyncio.sleep(hold_s)
            events.append(f"exit:{name}")

    async def scenario() -> None:
        t1 = asyncio.create_task(worker("A", 0.04))
        await asyncio.sleep(0.005)
        t2 = asyncio.create_task(worker("B", 0.01))
        await asyncio.sleep(0.005)
        t3 = asyncio.create_task(worker("C", 0.01))
        await asyncio.gather(t1, t2, t3)
        assert table.active_count() == 0

    run(scenario())
    assert events == [
        "enter:A",
        "exit:A",
        "enter:B",
        "exit:B",
        "enter:C",
        "exit:C",
    ]


def test_prefix_lock_allows_different_prefixes_in_parallel() -> None:
    """不同前缀互不阻塞，可同时处于临界区内。"""
    table = PrefixLockTable()
    both_inside = asyncio.Event()
    in_count = 0

    async def worker(prefix: Prefix) -> None:
        nonlocal in_count
        async with table.acquire(prefix):
            in_count += 1
            if in_count == 2:
                both_inside.set()
            await asyncio.wait_for(both_inside.wait(), timeout=1.0)
            in_count -= 1

    async def scenario() -> None:
        await asyncio.gather(worker(_P1), worker(_P2))
        assert table.active_count() == 0

    run(scenario())


def test_prefix_lock_reentrant_in_same_task_and_child_task() -> None:
    """同一协程嵌套及 create_task 派生子任务均识别为当前持有者，不自死锁。"""
    table = PrefixLockTable()
    seen: list[str] = []

    async def child() -> None:
        async with table.acquire(_P1):
            seen.append("child")

    async def scenario() -> None:
        async with table.acquire(_P1):
            seen.append("outer")
            async with table.acquire(_P1):
                seen.append("nested")
                t = asyncio.create_task(child())
                await t
        assert table.active_count() == 0

    run(scenario())
    assert seen == ["outer", "nested", "child"]


def test_prefix_lock_timeout_and_cancel_do_not_leak_or_break_holder() -> None:
    """等待超时与取消不破坏持有者，且全部退出后条目清理归零。"""
    table = PrefixLockTable()
    entered = asyncio.Event()
    release = asyncio.Event()

    async def holder() -> None:
        async with table.acquire(_P1):
            entered.set()
            await release.wait()

    async def waiter_cancel() -> None:
        async with table.acquire(_P1):
            raise AssertionError("canceled waiter should not acquire")

    async def scenario() -> None:
        h = asyncio.create_task(holder())
        await entered.wait()

        with pytest.raises(TimeoutError):
            async with table.acquire(_P1, timeout_s=0.02):
                pass

        c = asyncio.create_task(waiter_cancel())
        await asyncio.sleep(0.01)
        c.cancel()
        with pytest.raises(asyncio.CancelledError):
            await c

        assert table.is_locked(_P1)
        release.set()
        await h
        assert not table.is_locked(_P1)
        assert table.active_count() == 0

    run(scenario())


def test_prefix_lock_safe_across_multiple_event_loops() -> None:
    """同一 PrefixLockTable 跨多次 asyncio.run 复用不报 different event loop。"""
    table = PrefixLockTable()

    async def once() -> None:
        async with table.acquire(_P1):
            assert table.is_locked(_P1)
        assert table.active_count() == 0

    run(once())
    run(once())


# ---------------------------------------------------------------------------
# MooncakeBackend + KeepaliveLoop 真实竞态回归（D2.1 核心验收）
# ---------------------------------------------------------------------------


def _make_concurrent_backend(monkeypatch, led: Ledger, log: list[str], *, lease_ttl_s: float = 0.05):
    class _FakeTaskStatus:
        RUNNING = 1
        SUCCESS = 2
        FAILED = 3

    class _FakeResp:
        def __init__(self, status):
            self.status = status
            self.message = ""

    class _FakeClient:
        def __init__(self) -> None:
            self._next = 1

        def is_exist(self, keys):
            log.append("exists")
            return [True for _ in keys]

        def create_copy_task(self, key, targets):
            log.append("copy")
            tid = (1, self._next)
            self._next += 1
            return tid

        def query_task(self, tid):
            return _FakeResp(_FakeTaskStatus.SUCCESS)

        def batch_memory_replica_endpoints(self, keys):
            log.append("get_replica_list")
            return {k: ["seg-A"] for k in keys}

        def batch_memory_replica_sizes(self, keys):
            return {k: [("seg-A", 64, ())] for k in keys}

        def soft_pin(self, keys, sizes, addresses, *, enable=True):
            log.append(f"pin:{enable}")

        def batch_remove(self, keys, force):
            log.append(f"remove:{force}")

    class _FakeAdmin:
        def __init__(self) -> None:
            self.disk_ready = True

        def query_segment(self, seg):
            return (0, 1024 * 1024)

        def batch_query_keys(self, keys):
            log.append("admin_query")
            return {
                k: KeyReplicaQuery(
                    key=k,
                    ok=True,
                    memory=(
                        MemoryReplicaView("seg-A", size=64, buffer_address=0x1000),
                    ),
                    local_disk_replicas=1 if self.disk_ready else 0,
                )
                for k in keys
            }

    import sys
    import types

    mod = types.ModuleType("mooncake.store")
    mod.TaskStatus = _FakeTaskStatus  # type: ignore[attr-defined]
    pkg = types.ModuleType("mooncake")
    pkg.store = mod  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "mooncake", pkg)
    monkeypatch.setitem(sys.modules, "mooncake.store", mod)

    kc = KeyComputer(model_name="qwen", tp_size=1)
    monkeypatch.setattr(
        kc, "keys_for_tokens", lambda ids: kc.expand([f"h-{ids[0]}"])
    )
    admin = _FakeAdmin()
    backend = MooncakeBackend(
        client=_FakeClient(),  # type: ignore[arg-type]
        key_computer=kc,
        locate=lambda _inst: ["seg-A"],
        capability=mooncake_main(),
        ledger=led,
        admin=admin,  # type: ignore[arg-type]
        lease_ttl_s=lease_ttl_s,
    )
    return backend, admin


def test_demote_blocks_concurrent_lease_granting_ops_on_same_prefix(monkeypatch) -> None:
    """demote 等待 lease TTL 期间，同前缀的 exists/promote/check_promote/pin 均不能插队续租。"""
    with tempfile.NamedTemporaryFile(suffix=".sqlite", delete=False) as f:
        path = f.name
    led = Ledger(path)
    log: list[str] = []
    try:
        backend, admin = _make_concurrent_backend(monkeypatch, led, log, lease_ttl_s=0.06)
        run(backend.register_keepalive(_P1))

        async def scenario() -> None:
            demote_task = asyncio.create_task(DemoteFlow(backend).run(_P1))
            # 等 demote 拿到前缀锁并进入 lease TTL sleep
            await asyncio.sleep(0.015)
            assert not led.has_keepalive(_P1)

            # 并发打会授 lease 的操作：全部必须排在 demote 核验（admin_query）之后
            t_exists = asyncio.create_task(backend.exists(_P1))
            t_promote = asyncio.create_task(backend.promote(_P1))
            t_check = asyncio.create_task(backend.check_promote(_P1))
            # pin 要求无盘副本，测试只关心调用顺序在 demote 完之后
            admin.disk_ready = True

            await demote_task
            assert await t_exists is True
            await t_promote
            assert await t_check is True

        run(scenario())
        # demote 核验（admin_query）必须发生在所有续租 RPC（exists / get_replica_list）之前
        assert log[0] == "admin_query", f"demote 被并发续租打穿: {log}"
        assert set(log[1:]) == {"exists", "get_replica_list"}
    finally:
        led.close()
        os.unlink(path)


def test_keepalive_sweep_does_not_renew_during_or_after_demote(monkeypatch) -> None:
    """KeepaliveLoop.sweep_once 撞上同前缀 demote：等 demote 完后复查 has_keepalive=False，零续租。"""
    with tempfile.NamedTemporaryFile(suffix=".sqlite", delete=False) as f:
        path = f.name
    led = Ledger(path)
    log: list[str] = []
    try:
        backend, _ = _make_concurrent_backend(monkeypatch, led, log, lease_ttl_s=0.06)
        run(backend.register_keepalive(_P1))
        loop_obj = KeepaliveLoop(backend, led, interval_s=1.0, window_s=600.0)

        async def scenario() -> None:
            demote_task = asyncio.create_task(DemoteFlow(backend).run(_P1))
            await asyncio.sleep(0.015)
            # demote 正在等 lease TTL，期间触发一轮 keepalive sweep
            sweep_task = asyncio.create_task(loop_obj.sweep_once())
            await asyncio.gather(demote_task, sweep_task)

        run(scenario())
        # sweep 等到锁后看到 keepalive 行已被 demote 删除，绝不调 exists/renew_once
        assert "exists" not in log, f"keepalive 在 demote 期间/之后误续租: {log}"
        assert log == ["admin_query"]
        assert not led.has_keepalive(_P1)
    finally:
        led.close()
        os.unlink(path)


def test_concurrent_prefetch_demote_remove_pin_on_same_prefix_are_serialized(monkeypatch) -> None:
    """并发 prefetch / demote / remove / pin(SOFT) 共享同一前缀（不套外层锁）：
    各操作自身的 prefix_lock 保证整段执行严格串行、无续租交错。"""
    with tempfile.NamedTemporaryFile(suffix=".sqlite", delete=False) as f:
        path = f.name
    led = Ledger(path)
    log: list[str] = []
    try:
        backend, admin = _make_concurrent_backend(monkeypatch, led, log, lease_ttl_s=0.03)
        admin.disk_ready = False
        run(backend.register_keepalive(_P1))

        # 给各阶段埋点，验证每个操作内部步骤在 log 里紧邻连续，不发生交错
        orig_copy = backend._client.create_copy_task

        def slow_copy(key, targets):
            import time as _t

            _t.sleep(0.02)
            return orig_copy(key, targets)

        backend._client.create_copy_task = slow_copy

        async def run_prefetch() -> None:
            await PrefetchFlow(backend).run(_P1, _T, poll_s=0.005, timeout_s=2.0)

        async def run_pin() -> None:
            await backend.pin(_P1, PinKind.SOFT, enable=True)

        async def run_demote() -> None:
            orig_demote = backend.demote

            async def _dem(p):
                admin.disk_ready = True
                return await orig_demote(p)

            backend.demote = _dem  # type: ignore[method-assign]
            await DemoteFlow(backend).run(_P1)

        async def run_remove() -> None:
            await ReleaseFlow(backend).run(
                _P1, level=ReleaseLevel.REMOVE, force=True
            )

        async def scenario() -> None:
            t1 = asyncio.create_task(run_prefetch())
            await asyncio.sleep(0.005)
            t2 = asyncio.create_task(run_pin())
            await asyncio.sleep(0.005)
            t3 = asyncio.create_task(run_demote())
            await asyncio.sleep(0.005)
            t4 = asyncio.create_task(run_remove())
            await asyncio.gather(t1, t2, t3, t4)

        run(scenario())
        # 顺序：
        # 1. prefetch: exists → copy → admin_query(verify)
        # 2. pin(SOFT): admin_query(size) → pin:True
        # 3. demote: admin_query(disk)
        # 4. remove(force=True): remove:True
        assert log == [
            "exists",
            "copy",
            "admin_query",
            "admin_query",
            "pin:True",
            "admin_query",
            "remove:True",
        ], f"同前缀并发操作发生交错: {log}"
    finally:
        led.close()
        os.unlink(path)


def test_demote_on_p1_does_not_block_exists_on_p2(monkeypatch) -> None:
    """不同前缀互相隔离：P1 降层等 lease 时，P2 立即完成 exists。"""
    with tempfile.NamedTemporaryFile(suffix=".sqlite", delete=False) as f:
        path = f.name
    led = Ledger(path)
    log: list[str] = []
    try:
        backend, _ = _make_concurrent_backend(monkeypatch, led, log, lease_ttl_s=0.08)
        run(backend.register_keepalive(_P1))

        async def scenario() -> None:
            t1 = asyncio.create_task(DemoteFlow(backend).run(_P1))
            await asyncio.sleep(0.01)
            # P2 不应等待 P1 的 0.08s sleep
            ok = await asyncio.wait_for(backend.exists(_P2), timeout=0.03)
            assert ok is True
            assert not t1.done()
            await t1

        run(scenario())
        assert log == ["exists", "admin_query"]
    finally:
        led.close()
        os.unlink(path)


def test_prefix_lock_try_acquire_zero_timeout() -> None:
    """timeout_s=0 非阻塞快路径：空闲立得、被占立抛 TimeoutError、可重入。"""

    async def scenario() -> None:
        table = PrefixLockTable()
        entered = asyncio.Event()
        release = asyncio.Event()

        # 空闲时 timeout_s=0 立即拿到，且同上下文可重入
        async with table.acquire(_P1, timeout_s=0):
            assert table.is_locked(_P1)
            async with table.acquire(_P1, timeout_s=0):
                assert table.is_locked(_P1)
        assert table.active_count() == 0

        # 另一协程持锁时，timeout_s=0 立即抛 TimeoutError、不阻塞且不漏条目
        async def holder() -> None:
            async with table.acquire(_P1):
                entered.set()
                await release.wait()

        t = asyncio.create_task(holder())
        await entered.wait()
        with pytest.raises(TimeoutError):
            async with table.acquire(_P1, timeout_s=0):
                pass
        release.set()
        await t
        assert table.active_count() == 0

    run(scenario())

