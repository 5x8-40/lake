"""任务型操作（copy / move）的公共编排辅助（L2 内部件）。

把「提交（含超时/取消排空）→ query_task 轮询到 READY → 失败/超时/取消
abandon 收口」的公共状态机收束在一处，由 ``PrefetchFlow`` 与 ``MoveFlow``
共享，避免两套流程各自维护容易漂移的取消/超时分支。

关于核验归属（D2.2 决策）：
- copy / move 的目标副本核验与 ``_watch``（``OBJECT_HAS_REPLICATION_TASK``
  在途冲突观测态）及 Ledger 终态迁移保留在 L4 ``query_task`` 内：
  ``plan``（key→seg 映射）属 L4 私有状态，L2 不得泄漏 seg/key 概念；
  ``TaskStatus.READY`` 在 D2 §1 的定义本身即「任务完成 + 目标侧副本核验通过」。
"""

from __future__ import annotations

import asyncio
import logging
import sqlite3
import time
from collections.abc import Awaitable, Callable

from kvcm.ops.base import (
    KvOps,
    QueryError,
    SubmitError,
    TaskHandle,
    TaskStatus,
    VerifyError,
)

logger = logging.getLogger(__name__)

# 退出时 Ledger 线程池已关，`_in_ledger` 抛的是这两句之一：
# `cannot schedule new futures after shutdown`，或解释器退出时的
# `cannot schedule new futures after interpreter shutdown`。
# 其它 RuntimeError 是编程错误，不能跟这两句混在一起吞掉。
_LEDGER_SHUTDOWN = "cannot schedule new futures after"


async def abandon_handle(ops: KvOps, handle: TaskHandle | None) -> None:
    """放弃跟踪。池里的传输不取消。

    句柄已经不在（KeyError）忽略。账本写失败（sqlite，或退出时线程池已关）
    记日志后返回，调用方照旧抛自己的结局。编程错误继续抛。
    """
    if handle is None:
        return
    try:
        await ops.abandon(handle)
    except asyncio.CancelledError:
        raise
    except KeyError:
        pass
    except sqlite3.Error:
        logger.exception("abandon ledger write failed (handle=%s)", handle)
    except RuntimeError as e:
        if _LEDGER_SHUTDOWN not in str(e):
            raise
        logger.exception("abandon ledger write failed (handle=%s)", handle)


async def _abandon_if_handed(
    ops: KvOps, submit_task: asyncio.Task, handle: TaskHandle | None
) -> None:
    """关闭信号打断排空时，已经交回来的句柄先 abandon。"""
    if handle is None and submit_task.done() and not submit_task.cancelled():
        if submit_task.exception() is None:
            result = submit_task.result()
            if isinstance(result, TaskHandle):
                handle = result
    await abandon_handle(ops, handle)


async def drain_submit_task(submit_task: asyncio.Task) -> TaskHandle | None:
    """取消还在跑的 submit（copy/move），并把收尾结果交给调用方。

    有任务号时 submit 返回句柄；没有任务号时它以 CancelledError 结束。
    只有「子任务自己以 CancelledError 结束」且当前任务
    ``cancelling() == 0`` 时才吞掉。``cancelling() > 0``（进程正在关闭）
    继续抛出，不把这次等待罩进最长 30 秒的 RPC。
    """
    # 已经在取消中就不要再 cancel 一次：第二次会把「return 句柄」
    # 丢掉，调用方拿不到、也就 abandon 不了。
    if not submit_task.done() and submit_task.cancelling() == 0:
        submit_task.cancel()
    try:
        return await submit_task
    except asyncio.CancelledError:
        current = asyncio.current_task()
        if current is not None and current.cancelling() > 0:
            raise
        return None


async def run_task_handle(
    ops: KvOps,
    submit_coro: Callable[[], Awaitable[TaskHandle]],
    *,
    op_label: str,
    error_cls: type[RuntimeError],
    poll_s: float,
    timeout_s: float,
    deadline: float | None = None,
    handle_sink: Callable[[TaskHandle], None] | None = None,
) -> TaskHandle:
    """提交任务型操作并轮询 ``query_task`` 到 ``TaskStatus.READY``。

    - ``SubmitError`` → 先 abandon 已落账部分句柄，再抛 ``error_cls``。
    - ``AdmissionWait`` / ``AdmissionStop`` / ``IntentInputError`` → 原样上抛。
    - ``VerifyError`` / ``TaskStatus.FAILED`` → 终态，抛 ``error_cls``。
    - ``QueryError``（轮询阶段）→ 可重试，超时兜底。
    - 超时 / ``CancelledError`` → 排空提交并 abandon 已拿到的句柄；
      超时抛 ``error_cls``，取消原样重抛。
    """
    if poll_s < 0:
        raise ValueError("poll_s must be non-negative")
    if timeout_s < 0:
        raise ValueError("timeout_s must be non-negative")
    end = time.monotonic() + timeout_s if deadline is None else deadline
    submit_task = asyncio.create_task(submit_coro())
    try:
        remaining = end - time.monotonic()
        if remaining <= 0:
            raise TimeoutError
        # shield：超时取消的是这次等待，不是 submit。真正取消 submit 的是
        # 下面的 drain_submit_task。不 shield 在飞的建链 RPC。
        handle = await asyncio.wait_for(
            asyncio.shield(submit_task), timeout=remaining
        )
    except SubmitError as e:
        await abandon_handle(ops, e.handle)
        raise error_cls(f"{op_label} submit failed: {e}") from e
    except TimeoutError:
        handle = None
        try:
            handle = await drain_submit_task(submit_task)
        except SubmitError as e:
            await abandon_handle(ops, e.handle)
            raise error_cls(f"{op_label} submit failed: {e}") from e
        except asyncio.CancelledError:
            await _abandon_if_handed(ops, submit_task, handle)
            raise
        await abandon_handle(ops, handle)
        if handle is not None:
            raise error_cls(
                f"{op_label} not READY after {timeout_s}s (handle={handle})"
            )
        raise error_cls(
            f"{op_label} not READY after {timeout_s}s (cancelled before handle)"
        )
    except asyncio.CancelledError:
        # 进程退出。句柄交回来之后先 abandon，再把取消抛出去。
        handle = None
        try:
            handle = await drain_submit_task(submit_task)
        except asyncio.CancelledError:
            await _abandon_if_handed(ops, submit_task, handle)
            raise
        await abandon_handle(ops, handle)
        raise

    if handle_sink is not None:
        handle_sink(handle)

    last_query_error: QueryError | None = None
    try:
        while True:
            try:
                status = await ops.query_task(handle)
            except VerifyError as e:
                # 任务完成但副本不到位：终态，带明细
                raise error_cls(f"replica verify failed: {e}") from e
            except QueryError as e:
                # 查询 RPC 失败：可重试，超时兜底。只捕获 QueryError——
                # 编程错误（KeyError/TypeError 等）直接传播，不得吞成超时。
                if last_query_error is None:
                    logger.warning(
                        "query_task failed; retrying (handle=%s): %s",
                        handle,
                        e,
                    )
                last_query_error = e
                status = None
            if status is TaskStatus.READY:
                return handle
            if status is TaskStatus.FAILED:
                raise error_cls(f"{op_label} task failed (handle={handle})")
            if time.monotonic() >= end:
                # 超时收口：放弃跟踪（删登记 + 记 abandoned）；后端任务
                # 可能仍在进行，副本清理由 remove 负责。
                await abandon_handle(ops, handle)
                detail = (
                    f"; last query error: {last_query_error}"
                    if last_query_error is not None
                    else ""
                )
                raise error_cls(
                    f"{op_label} not READY after {timeout_s}s "
                    f"(handle={handle}){detail}"
                )
            await asyncio.sleep(poll_s)
    except asyncio.CancelledError:
        # 进程退出取消：断开跟踪并记账（Ledger 记 abandoned）。
        await abandon_handle(ops, handle)
        raise
