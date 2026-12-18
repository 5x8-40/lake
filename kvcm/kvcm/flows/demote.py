"""DemoteFlow：降层编排——把前缀 KV 从热层（DRAM）降到盘层（LOCAL_DISK）。

编排步骤（D2 §3，只调 L3 原子原语，全程持有 ``ops.prefix_lock(prefix)``）：
1. 前置校验：``ops.validate_demote(prefix)``（不碰保活行、零网络副作用）
2. 记录原保活时间戳 ``registered_at = ops.keepalive_registered_at(prefix)``
3. 停保活 ``ops.unregister_keepalive(prefix)``
4. 等待满一个 lease TTL（``wait_lease_s`` 或 ``ops.lease_ttl_s()``），期间因持有
   前缀锁，同前缀的 ``exists`` / ``renew_once`` / ``prefetch`` / ``promote`` /
   ``check_promote`` / ``pin(SOFT)`` 均被串行挡在锁外，不会续租打穿等待
5. 零副作用核验 ``ops.check_demote(prefix)``（Mooncake 走
   ``GET /batch_query_keys`` 查每 key 的 ``local_disk_replicas >= 1``）

完成与失败语义（D2 §1 / §3）：
- **无 READY**：降层后不能直接调度请求，成功返回 ``DemoteResult(demoted=True)``，
  不恢复保活行。
- 失败 / 超时 / 取消（``CancelledError``）：仅恢复原先就存在的保活行与原
  ``registered_at``（原先无行则不新建），不把窗口拨到现在；取消继续向上抛。
"""

from __future__ import annotations

import asyncio
import logging
import time
from dataclasses import dataclass

from kvcm.ops.base import KvOps, QueryError, VerifyError
from kvcm.ops.types import Prefix

logger = logging.getLogger(__name__)


class DemoteError(RuntimeError):
    """降层失败（盘副本未到位 / 超时 / 查询失败）。"""


@dataclass(frozen=True)
class DemoteResult:
    """降层结果（无 READY 语义；``demoted=True`` 表示盘副本已在册）。"""

    demoted: bool = True


class DemoteFlow:
    """降层流程。无状态，全部操作经注入的原子操作接口。"""

    def __init__(self, ops: KvOps) -> None:
        self._ops = ops

    async def run(
        self,
        prefix: Prefix,
        *,
        poll_s: float = 0.5,
        timeout_s: float | None = None,
        wait_lease_s: float | None = None,
    ) -> DemoteResult:
        """执行降层编排；失败/超时抛 ``DemoteError``，取消原样重抛。

        - ``wait_lease_s``：覆写等待的 lease TTL（None 时读 ``ops.lease_ttl_s()``）。
        - ``timeout_s``：总预算（含等前缀锁 + 等 lease TTL + 核验轮询）。
          ``None`` 表示等满 lease TTL 后单次核验，未到位即失败（写回模式池不满）。
        """
        if poll_s <= 0:
            raise ValueError("poll_s must be positive")
        if timeout_s is not None and timeout_s < 0:
            raise ValueError("timeout_s must be non-negative")
        if wait_lease_s is not None and wait_lease_s < 0:
            raise ValueError("wait_lease_s must be non-negative")

        deadline = None if timeout_s is None else time.monotonic() + timeout_s
        try:
            async with self._ops.prefix_lock(prefix, timeout_s=timeout_s):
                await self._ops.validate_demote(prefix)
                registered_at = await self._ops.keepalive_registered_at(prefix)
                await self._ops.unregister_keepalive(prefix)
                try:
                    wait_s = (
                        self._ops.lease_ttl_s()
                        if wait_lease_s is None
                        else wait_lease_s
                    )
                    await self._wait_lease(wait_s, deadline, timeout_s)
                    await self._verify_disk(
                        prefix, poll_s=poll_s, deadline=deadline, timeout_s=timeout_s
                    )
                    return DemoteResult(demoted=True)
                except asyncio.CancelledError:
                    try:
                        await self._restore(prefix, registered_at)
                    except BaseException:
                        pass
                    raise
                except (DemoteError, QueryError, VerifyError):
                    await self._restore(prefix, registered_at)
                    raise
        except TimeoutError:
            raise DemoteError(
                f"demote timeout after {timeout_s}s (waiting prefix lock)"
            ) from None

    async def _wait_lease(
        self,
        wait_s: float,
        deadline: float | None,
        timeout_s: float | None,
    ) -> None:
        if wait_s <= 0:
            return
        if deadline is None:
            await asyncio.sleep(wait_s)
            return
        remaining = deadline - time.monotonic()
        if remaining < wait_s:
            if remaining > 0:
                await asyncio.sleep(remaining)
            raise DemoteError(
                f"demote timeout after {timeout_s}s (waiting lease TTL {wait_s}s)"
            )
        await asyncio.sleep(wait_s)

    async def _verify_disk(
        self,
        prefix: Prefix,
        *,
        poll_s: float,
        deadline: float | None,
        timeout_s: float | None,
    ) -> None:
        if deadline is None:
            try:
                ok = await self._ops.check_demote(prefix)
            except (QueryError, VerifyError) as e:
                raise DemoteError(f"demote verify failed: {e}") from e
            if not ok:
                raise DemoteError(
                    "demote: 还没有 LOCAL_DISK 副本，降层未完成"
                )
            return

        last_query_error: QueryError | None = None
        while True:
            try:
                ok = await self._ops.check_demote(prefix)
            except VerifyError as e:
                raise DemoteError(f"demote verify failed: {e}") from e
            except QueryError as e:
                if last_query_error is None:
                    logger.warning(
                        "check_demote failed; retrying (prefix=%s): %s",
                        prefix,
                        e,
                    )
                last_query_error = e
                ok = False
            if ok:
                return
            left = deadline - time.monotonic()
            if left <= 0:
                detail = (
                    f"; last query error: {last_query_error}"
                    if last_query_error is not None
                    else ""
                )
                raise DemoteError(
                    f"demote timeout after {timeout_s}s: "
                    f"还没有 LOCAL_DISK 副本{detail}"
                )
            await asyncio.sleep(min(poll_s, left))

    async def _restore(
        self, prefix: Prefix, registered_at: float | None
    ) -> None:
        if registered_at is None:
            return
        await self._ops.restore_keepalive(prefix, registered_at)
