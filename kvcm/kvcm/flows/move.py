"""MoveFlow：搬迁编排——把前缀 KV 从源实例迁到目标实例并释放源副本。

编排步骤（只调原子操作层）：
1. 前置校验：``source != target``、参数合法；前置 ``exists(prefix)`` 检查
2. ``ops.move(prefix, target, source)`` 发起搬迁（返回任务句柄）
3. ``ops.query_task(handle)`` 轮询到 ``TaskStatus.READY``（任务成功 + 目标副本核验）
4. 返回 ``MoveResult(source, target, ready=True)``

与 ``PrefetchFlow`` 的关键差异（D2 §1）：
- ``source`` 必填（mooncake ``CreateMoveTask`` 唯一能指定源的路径），完成后源副本删除。
- 复用 ``_task.run_task_handle``：提交失败/超时/取消均按同一纪律排空并 ``abandon``；
  ``AdmissionWait`` / ``AdmissionStop`` / ``IntentInputError`` 原样上抛供 ``TaskEngine`` 闸路径处理。
- 全流程受 ``ops.prefix_lock(prefix)`` 保护（D2.1）。
"""

from __future__ import annotations

import time
from dataclasses import dataclass

from kvcm.flows._task import run_task_handle
from kvcm.ops.base import KvOps
from kvcm.ops.types import InstanceId, IntentInputError, Prefix


class MoveError(RuntimeError):
    """搬迁失败（前缀不在池 / 提交失败 / 任务失败 / 核验失败 / 超时）。"""


@dataclass(frozen=True)
class MoveResult:
    """搬迁完成；``ready=True`` 表示目标实例已可调度且源副本已释放。"""

    source: InstanceId
    target: InstanceId
    ready: bool = True


class MoveFlow:
    """搬迁流程。无状态，全部操作经注入的原子操作接口。"""

    def __init__(self, ops: KvOps) -> None:
        self._ops = ops

    async def run(
        self,
        prefix: Prefix,
        target: InstanceId,
        source: InstanceId,
        *,
        poll_s: float = 0.5,
        timeout_s: float = 120.0,
        handle_sink=None,
    ) -> MoveResult:
        """执行 ``exists → move → query_task`` 到 READY。

        ``exists`` 的 ``QueryError`` 不包装、直接传播（可重试）；不在池抛 ``MoveError``。
        """
        if poll_s < 0:
            raise ValueError("poll_s must be non-negative")
        if timeout_s < 0:
            raise ValueError("timeout_s must be non-negative")
        if source == target:
            raise IntentInputError(
                f"move source and target must differ (instance={source})"
            )
        deadline = time.monotonic() + timeout_s
        try:
            async with self._ops.prefix_lock(prefix, timeout_s=timeout_s):
                if not await self._ops.exists(prefix):
                    raise MoveError(
                        "prefix not fully in pool — 没有可搬迁的副本"
                    )
                remaining = max(0.0, deadline - time.monotonic())
                return await self.run_after_exists(
                    prefix,
                    target,
                    source,
                    poll_s=poll_s,
                    timeout_s=remaining,
                    handle_sink=handle_sink,
                )
        except TimeoutError:
            raise MoveError(
                f"move not READY after {timeout_s}s (waiting prefix lock)"
            ) from None

    async def run_after_exists(
        self,
        prefix: Prefix,
        target: InstanceId,
        source: InstanceId,
        *,
        poll_s: float = 0.5,
        timeout_s: float = 120.0,
        handle_sink=None,
    ) -> MoveResult:
        """存在性检查已通过之后的步骤：move 提交 → 轮询到 READY。

        供 ``TaskEngine`` 闸路径注入调用（闸外等段空间 → 过前缀闸 → 本方法）。
        """
        if poll_s < 0:
            raise ValueError("poll_s must be non-negative")
        if timeout_s < 0:
            raise ValueError("timeout_s must be non-negative")
        if source == target:
            raise IntentInputError(
                f"move source and target must differ (instance={source})"
            )
        deadline = time.monotonic() + timeout_s
        try:
            async with self._ops.prefix_lock(prefix, timeout_s=timeout_s):
                await run_task_handle(
                    self._ops,
                    lambda: self._ops.move(prefix, target, source),
                    op_label="move",
                    error_cls=MoveError,
                    poll_s=poll_s,
                    timeout_s=timeout_s,
                    deadline=deadline,
                    handle_sink=handle_sink,
                )
                return MoveResult(source=source, target=target, ready=True)
        except TimeoutError:
            raise MoveError(
                f"move not READY after {timeout_s}s (waiting prefix lock)"
            ) from None
