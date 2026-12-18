"""ReleaseFlow：三级主动释放编排（D1 §6 / D2 §4）。

三级语义：
1. ``ReleaseLevel.SOFT``（软释放）：只停保活（``unregister_keepalive``），
   副本留池按冷热自然淘汰。
2. ``ReleaseLevel.DEMOTE``（降层释放）：委托 ``DemoteFlow``（调 L3 ``demote``）。
3. ``ReleaseLevel.REMOVE``（主动删除）：调 L3 ``remove(prefix, force=force)``。

不感知后端租约或盘副本细节（封装在 L4 适配层）。**无 READY**，全程持有
``ops.prefix_lock(prefix)``。
"""

from __future__ import annotations

import asyncio
import enum
import time
from dataclasses import dataclass

from kvcm.flows.demote import DemoteError, DemoteFlow
from kvcm.ops.base import KvOps, UnsupportedCapabilityError
from kvcm.ops.types import IntentInputError, Prefix


class ReleaseLevel(enum.Enum):
    """三级释放粒度（D1 §6）。"""

    SOFT = "soft"
    DEMOTE = "demote"
    REMOVE = "remove"


class ReleaseError(RuntimeError):
    """释放失败（降层失败 / 删除失败 / 超时）。"""


@dataclass(frozen=True)
class ReleaseResult:
    """释放结果（无 READY）。"""

    level: ReleaseLevel
    force: bool = False
    released: bool = True


class ReleaseFlow:
    """主动释放流程。无状态，全部操作经注入的原子操作接口。"""

    def __init__(self, ops: KvOps) -> None:
        self._ops = ops
        self._demote = DemoteFlow(ops)

    async def run(
        self,
        prefix: Prefix,
        *,
        level: ReleaseLevel = ReleaseLevel.REMOVE,
        force: bool = False,
        timeout_s: float | None = None,
    ) -> ReleaseResult:
        """按指定释放级别执行；失败/超时抛 ``ReleaseError``，取消原样重抛。"""
        if timeout_s is not None and timeout_s < 0:
            raise ValueError("timeout_s must be non-negative")

        deadline = None if timeout_s is None else time.monotonic() + timeout_s
        try:
            async with self._ops.prefix_lock(prefix, timeout_s=timeout_s):
                if level is ReleaseLevel.SOFT:
                    await self._ops.unregister_keepalive(prefix)
                    return ReleaseResult(level=ReleaseLevel.SOFT, released=True)

                if level is ReleaseLevel.DEMOTE:
                    rem = (
                        None
                        if deadline is None
                        else max(0.0, deadline - time.monotonic())
                    )
                    try:
                        await self._demote.run(prefix, timeout_s=rem)
                    except DemoteError as e:
                        raise ReleaseError(f"release(demote) failed: {e}") from e
                    return ReleaseResult(level=ReleaseLevel.DEMOTE, released=True)

                if level is ReleaseLevel.REMOVE:
                    await self._run_remove(
                        prefix, force=force, deadline=deadline, timeout_s=timeout_s
                    )
                    return ReleaseResult(
                        level=ReleaseLevel.REMOVE, force=force, released=True
                    )

                raise ValueError(f"unknown release level: {level!r}")
        except TimeoutError:
            raise ReleaseError(
                f"release({level.value}) timeout after {timeout_s}s "
                "(waiting prefix lock)"
            ) from None

    async def _run_remove(
        self,
        prefix: Prefix,
        *,
        force: bool,
        deadline: float | None,
        timeout_s: float | None,
    ) -> None:
        coro = self._ops.remove(prefix, force=force)
        try:
            if deadline is None:
                await coro
                return
            left = deadline - time.monotonic()
            if left <= 0:
                coro.close()
                raise ReleaseError(f"release(remove) timeout after {timeout_s}s")
            try:
                await asyncio.wait_for(coro, timeout=left)
            except asyncio.TimeoutError:
                raise ReleaseError(
                    f"release(remove) timeout after {timeout_s}s"
                ) from None
        except (IntentInputError, UnsupportedCapabilityError, ReleaseError):
            raise
        except Exception as e:
            raise ReleaseError(f"remove failed: {e}") from e
