"""ReleaseFlow：三级主动释放编排（D1 §6 / D2 §4）。

三级语义：
1. ``ReleaseLevel.SOFT``（软释放）：只停保活（``unregister_keepalive``），
   副本留池按冷热自然淘汰。
2. ``ReleaseLevel.DEMOTE``（降层释放）：委托 ``DemoteFlow``（停保活 → 等
   lease TTL → 零副作用确认 LOCAL_DISK 副本）。
3. ``ReleaseLevel.REMOVE``（主动删除）：停保活 →（``force=False`` 等满
   lease TTL；``force=True`` 立即）→ ``ops.remove_keys(prefix, force=force)``。

失败/取消收尾（D2 §4）：
- ``DEMOTE`` 级沿用 ``DemoteFlow`` 语义（失败/取消恢复原保活行）。
- ``REMOVE`` 级失败/超时/取消**不恢复**保活行（停过就留停，租约自然过期）。
- **无 READY**：释放的语义是「不再调度过来」。
- 全流程受 ``ops.prefix_lock(prefix)`` 保护（D2.1）。
"""

from __future__ import annotations

import asyncio
import enum
import logging
import time
from dataclasses import dataclass

from kvcm.flows.demote import DemoteError, DemoteFlow
from kvcm.ops.base import KvOps, QueryError, UnsupportedCapabilityError
from kvcm.ops.types import IntentInputError, Prefix

logger = logging.getLogger(__name__)


class ReleaseLevel(enum.Enum):
    """三级释放粒度（D1 §6）。"""

    SOFT = "soft"
    DEMOTE = "demote"
    REMOVE = "remove"


class ReleaseError(RuntimeError):
    """释放失败（降层未完成 / 删除 RPC 失败 / 超时）。"""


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
        poll_s: float = 0.5,
        timeout_s: float | None = None,
        wait_lease_s: float | None = None,
    ) -> ReleaseResult:
        """按指定释放级别执行；失败/超时抛 ``ReleaseError``，取消原样重抛。"""
        if poll_s <= 0:
            raise ValueError("poll_s must be positive")
        if timeout_s is not None and timeout_s < 0:
            raise ValueError("timeout_s must be non-negative")
        if wait_lease_s is not None and wait_lease_s < 0:
            raise ValueError("wait_lease_s must be non-negative")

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
                        await self._demote.run(
                            prefix,
                            poll_s=poll_s,
                            timeout_s=rem,
                            wait_lease_s=wait_lease_s,
                        )
                    except DemoteError as e:
                        raise ReleaseError(f"release(demote) failed: {e}") from e
                    return ReleaseResult(level=ReleaseLevel.DEMOTE, released=True)

                if level is ReleaseLevel.REMOVE:
                    await self._run_remove(
                        prefix,
                        force=force,
                        poll_s=poll_s,
                        deadline=deadline,
                        timeout_s=timeout_s,
                        wait_lease_s=wait_lease_s,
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
        poll_s: float,
        deadline: float | None,
        timeout_s: float | None,
        wait_lease_s: float | None,
    ) -> None:
        # 无论 force，先注销保活；按 D2 §4，失败/取消均不加回。
        await self._ops.unregister_keepalive(prefix)
        if not force:
            wait_s = (
                self._ops.lease_ttl_s()
                if wait_lease_s is None
                else wait_lease_s
            )
            if wait_s > 0:
                if deadline is None:
                    await asyncio.sleep(wait_s)
                else:
                    remaining = deadline - time.monotonic()
                    if remaining < wait_s:
                        if remaining > 0:
                            await asyncio.sleep(remaining)
                        raise ReleaseError(
                            f"release(remove) timeout after {timeout_s}s "
                            f"(waiting lease TTL {wait_s}s)"
                        )
                    await asyncio.sleep(wait_s)

        last_query_error: QueryError | None = None
        while True:
            try:
                await self._ops.remove_keys(prefix, force=force)
                return
            except (IntentInputError, UnsupportedCapabilityError):
                raise
            except QueryError as e:
                if deadline is None:
                    raise ReleaseError(f"remove failed: {e}") from e
                if last_query_error is None:
                    logger.warning(
                        "remove_keys failed; retrying (prefix=%s): %s",
                        prefix,
                        e,
                    )
                last_query_error = e
                left = deadline - time.monotonic()
                if left <= 0:
                    raise ReleaseError(
                        f"release(remove) timeout after {timeout_s}s; "
                        f"last error: {last_query_error}"
                    ) from e
                await asyncio.sleep(min(poll_s, left))
            except Exception as e:
                raise ReleaseError(f"remove failed: {e}") from e
