"""前缀级异步互斥锁（D2.1 同前缀操作串行化）。

解决的问题：
- ``TaskEngine._gate`` 是全局并发传输闸，不防同一前缀的操作交错。
- ``demote`` / ``remove(force=False)`` 停保活并等待 lease TTL 期间，同前缀的
  ``exists`` / ``renew_once`` / ``prefetch`` / ``promote`` / ``check_promote`` /
  ``pin(SOFT)`` 都会向 master 触发 ``batch_is_exist`` 或 ``GetReplicaList`` 续租，
  打穿等待窗口。

设计要点：
1. **按前缀互斥、不同前缀并行**：键为 ``Prefix``（frozen dataclass，含
   ``model_id`` 与完整 ``token_ids``，无 hash 截断碰撞风险）。
2. **基于 ``contextvars.ContextVar`` 的可重入**：
   - 外层 L2 Flow（如 ``PromoteFlow`` / ``DemoteFlow`` / ``MoveFlow`` /
     ``ReleaseFlow``）持有锁后，内层 L3/L4 调用（以及经 ``asyncio.create_task``
     派生的同上下文子任务，如 ``copy``/``move`` 的提交子协程）继承同一
     ``ContextVar``，识别为当前持有者直接重入，避免自死锁。
   - 其它并发协程（另一个 intent、``KeepaliveLoop.sweep_once``、或直接并发
     调用的业务协程）上下文里无此令牌，严格按 FIFO 排队串行执行。
3. **按事件循环分槽 + 空闲自动回收**：使用 ``WeakKeyDictionary`` 按
   ``asyncio.get_running_loop()`` 隔离（测试多次 ``asyncio.run`` 不跨循环炸），
   最后一个持有者/等待者退出时立即回收空闲条目，防长驻 daemon 内存泄漏。
4. **已知边界**：本锁只串行化经由 kvcm 发起的同前缀操作；外部引擎直接读写或
   offload 的竞态无法仅靠本地锁阻断。
"""

from __future__ import annotations

import asyncio
import contextvars
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from weakref import WeakKeyDictionary

from kvcm.ops.types import Prefix

# 当前协程上下文已持有的锁令牌：prefix -> owner_token（每张锁表用对象 id 隔离）。
_held_locks: contextvars.ContextVar[
    dict[tuple[int, Prefix], object] | None
] = contextvars.ContextVar("kvcm_held_prefix_locks", default=None)


class _LockEntry:
    __slots__ = ("lock", "waiters", "owner_token")

    def __init__(self) -> None:
        self.lock = asyncio.Lock()
        self.waiters = 0
        self.owner_token: object | None = None


class PrefixLockTable:
    """按 (event_loop, Prefix) 管理的 FIFO 可重入异步锁表。"""

    def __init__(self) -> None:
        self._by_loop: WeakKeyDictionary[
            asyncio.AbstractEventLoop, dict[Prefix, _LockEntry]
        ] = WeakKeyDictionary()

    def _loop_table(self) -> dict[Prefix, _LockEntry]:
        loop = asyncio.get_running_loop()
        table = self._by_loop.get(loop)
        if table is None:
            table = {}
            self._by_loop[loop] = table
        return table

    def is_locked(self, prefix: Prefix) -> bool:
        """观测用：当前事件循环里该前缀是否正在被占用。"""
        table = self._loop_table()
        entry = table.get(prefix)
        return entry is not None and entry.lock.locked()

    def active_count(self) -> int:
        """观测用：当前事件循环里活跃/等待中的前缀条目数（用于验证无泄漏）。"""
        return len(self._loop_table())

    @asynccontextmanager
    async def acquire(
        self,
        prefix: Prefix,
        *,
        timeout_s: float | None = None,
    ) -> AsyncIterator[None]:
        """获取指定前缀的互斥锁；同一执行上下文内可重入。

        - ``timeout_s is None``：无限等待，可被 ``CancelledError`` 取消。
        - ``timeout_s >= 0``：超时抛 ``TimeoutError``，不影响当前持有者。
        """
        if timeout_s is not None and timeout_s < 0:
            raise ValueError("timeout_s must be non-negative")

        table = self._loop_table()
        ctx_key = (id(self), prefix)
        held = _held_locks.get()
        existing = table.get(prefix)
        if (
            existing is not None
            and held is not None
            and held.get(ctx_key) is not None
            and held.get(ctx_key) is existing.owner_token
        ):
            # 同一协程（或其 create_task 派生子协程）已持有该前缀锁：直接重入。
            yield
            return

        entry = existing
        if timeout_s == 0:
            # 非阻塞快路径：避开 asyncio.wait_for(..., timeout=0) 的定时器竞态，
            # 同时保持 FIFO 公平性（已有等待者排队时不插队）。
            if entry is not None and (entry.lock.locked() or entry.waiters > 0):
                raise TimeoutError
        if entry is None:
            entry = _LockEntry()
            table[prefix] = entry

        entry.waiters += 1
        acquired = False
        try:
            if timeout_s is None or timeout_s == 0:
                await entry.lock.acquire()
            else:
                await asyncio.wait_for(entry.lock.acquire(), timeout=timeout_s)
            acquired = True
        except BaseException:
            entry.waiters -= 1
            if entry.waiters == 0 and not entry.lock.locked():
                if table.get(prefix) is entry:
                    del table[prefix]
            raise

        owner_token = object()
        entry.owner_token = owner_token
        new_held = dict(held) if held is not None else {}
        new_held[ctx_key] = owner_token
        ctx_token = _held_locks.set(new_held)
        try:
            yield
        finally:
            _held_locks.reset(ctx_token)
            entry.owner_token = None
            if acquired:
                entry.lock.release()
            entry.waiters -= 1
            if entry.waiters == 0 and not entry.lock.locked():
                if table.get(prefix) is entry:
                    del table[prefix]
