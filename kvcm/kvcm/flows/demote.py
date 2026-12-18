"""DemoteFlow：降层编排——放弃前缀 KV 的热层位置（D2 §1 / §3）。

只调用 L3 ``KvOps.demote(prefix)``，不感知后端降层机制（如租约等待或盘副本
查询，均封装在 L4 适配层）。全程持有 ``ops.prefix_lock(prefix)``。

完成与失败语义：
- **无 READY**：降层后不能直接调度请求，成功返回 ``DemoteResult(demoted=True)``。
- 失败 / 超时抛 ``DemoteError``；前置输入或能力错误、取消（``CancelledError``）
  原样向上抛（保活恢复由 L4 在失败/取消路径内完成）。
"""

from __future__ import annotations

import asyncio
import time
from dataclasses import dataclass

from kvcm.ops.base import KvOps, QueryError, VerifyError
from kvcm.ops.types import Prefix


class DemoteError(RuntimeError):
    """降层失败（核验未通过 / 查询失败 / 超时）。"""


@dataclass(frozen=True)
class DemoteResult:
    """降层结果（无 READY 语义）。"""

    demoted: bool = True


class DemoteFlow:
    """降层流程。无状态，全部操作经注入的原子操作接口。"""

    def __init__(self, ops: KvOps) -> None:
        self._ops = ops

    async def run(
        self,
        prefix: Prefix,
        *,
        timeout_s: float | None = None,
    ) -> DemoteResult:
        """执行降层；失败/超时抛 ``DemoteError``，取消原样重抛。"""
        if timeout_s is not None and timeout_s < 0:
            raise ValueError("timeout_s must be non-negative")

        deadline = None if timeout_s is None else time.monotonic() + timeout_s
        try:
            async with self._ops.prefix_lock(prefix, timeout_s=timeout_s):
                coro = self._ops.demote(prefix)
                if deadline is None:
                    await coro
                else:
                    left = deadline - time.monotonic()
                    if left <= 0:
                        coro.close()
                        raise DemoteError(f"demote timeout after {timeout_s}s")
                    try:
                        await asyncio.wait_for(coro, timeout=left)
                    except asyncio.TimeoutError:
                        raise DemoteError(
                            f"demote timeout after {timeout_s}s"
                        ) from None
                return DemoteResult(demoted=True)
        except TimeoutError:
            raise DemoteError(
                f"demote timeout after {timeout_s}s (waiting prefix lock)"
            ) from None
        except (QueryError, VerifyError) as e:
            raise DemoteError(f"demote failed: {e}") from e
