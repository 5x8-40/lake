"""PrefetchFlow：预热编排——把已有前缀的 KV 预复制到目标实例本机层级。

编排步骤（只调原子操作层）：
1. 前置检查：前缀完整在池（warm 未覆盖或 key 口径漂移则 fail fast，
   复制无意义）
2. copy 发起（返回任务句柄）
3. query_task 轮询到 READY
4. 保活注册与 READY 事件补发归上层：`TaskEngine` 在本流程返回后
   注册保活，并按目标实例补发 BlockStored

失败分类（统一出口 = PrefetchError；编程错误除外，直接传播）：
- 前置检查不过（前缀确实不在池）/ copy 提交失败（SubmitError）——
  已落账的句柄先 abandon，再终态上抛；池里的传输不取消
- 前置检查查询失败（QueryError：RPC/单 key 查询错误）——**不经
  PrefetchError 包装，直接传播**：「查不出来」可重试，「不存在」
  才终态，两者不得混
- 核验失败（VerifyError：任务完成但副本不到位）——终态，带明细上抛
- 任务状态查询失败（QueryError：RPC 错误）——可重试，继续轮询到
  超时兜底
- 任务 FAILED / 超时——终态上抛；超时先 abandon 收口（删登记 + 记
  abandoned），再抛

全流程受 ``ops.prefix_lock(prefix)`` 保护（D2.1 同前缀操作串行化，同上下文
可重入），防止并发 demote/remove/pin 与本流程交错。
"""

from __future__ import annotations

import time

from kvcm.flows._task import abandon_handle, drain_submit_task, run_task_handle
from kvcm.ops.base import KvOps, TaskHandle
from kvcm.ops.types import InstanceId, Prefix

# 兼容旧测试/内部符号引用
_drain_copy = drain_submit_task


class PrefetchError(RuntimeError):
    """预热失败（前置检查不过 / 任务失败 / 核验失败 / 超时）。"""


class PrefetchFlow:
    """预热流程。无状态，全部操作经注入的原子操作接口。"""

    def __init__(self, ops: KvOps) -> None:
        self._ops = ops

    async def run(
        self,
        prefix: Prefix,
        target: InstanceId,
        *,
        poll_s: float = 0.5,
        timeout_s: float = 120.0,
        handle_sink=None,
    ) -> None:
        """执行到 READY；失败抛 PrefetchError（协程：等待期间不占线程）。"""
        if poll_s < 0:
            raise ValueError("poll_s must be non-negative")
        if timeout_s < 0:
            raise ValueError("timeout_s must be non-negative")
        deadline = time.monotonic() + timeout_s
        try:
            async with self._ops.prefix_lock(prefix, timeout_s=timeout_s):
                if not await self._ops.exists(prefix):
                    raise PrefetchError(
                        "prefix not fully in pool — warm 未覆盖该前缀、key 口径与引擎漂移，"
                        "或异构前提未满足（源引擎未开 tp_mismatch / PEER_TP_SIZE 两端错位，"
                        "则 effective 空间 key 全 miss）"
                    )
                remaining = max(0.0, deadline - time.monotonic())
                await self.run_after_exists(
                    prefix,
                    target,
                    poll_s=poll_s,
                    timeout_s=remaining,
                    handle_sink=handle_sink,
                )
        except TimeoutError:
            raise PrefetchError(
                f"copy not READY after {timeout_s}s (waiting prefix lock)"
            ) from None

    async def run_after_exists(
        self,
        prefix: Prefix,
        target: InstanceId,
        *,
        poll_s: float = 0.5,
        timeout_s: float = 120.0,
        handle_sink=None,
    ) -> None:
        """存在性检查已通过之后的步骤：copy 提交 → 轮询到终态。

        单独成方法是为了让编排层决定**传输闸的范围**：exists 和等空间
        在闸外；这段「提交 → 等终态」占一个前缀名额，直到终态才还。
        """
        if poll_s < 0:
            raise ValueError("poll_s must be non-negative")
        if timeout_s < 0:
            raise ValueError("timeout_s must be non-negative")
        deadline = time.monotonic() + timeout_s
        try:
            async with self._ops.prefix_lock(prefix, timeout_s=timeout_s):
                await run_task_handle(
                    self._ops,
                    lambda: self._ops.copy(prefix, target),
                    op_label="copy",
                    error_cls=PrefetchError,
                    poll_s=poll_s,
                    timeout_s=timeout_s,
                    deadline=deadline,
                    handle_sink=handle_sink,
                )
        except TimeoutError:
            raise PrefetchError(
                f"copy not READY after {timeout_s}s (waiting prefix lock)"
            ) from None

    async def _abandon(self, handle: TaskHandle | None) -> None:
        await abandon_handle(self._ops, handle)
