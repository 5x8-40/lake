"""DrainFlow：计划下线迁移编排（D2 §4）。

承接 D2 §4 计划下线四步中的「迁 KV + 宽限期等待」：
1. 按给定源实例与前缀集合，把每条前缀经 ``MoveFlow``（默认，迁走并释放源
   副本）或 ``PrefetchFlow``（``COPY`` 模式，保留源副本至卸载）迁到目标实例
2. 全部迁移完成后，若指定 ``grace_period_s > 0``，等待宽限期收尾（受总预算
   与取消控制）
3. 返回 ``DrainResult``（含成功迁移列表与失败明细）；存在失败时抛
   ``DrainError(result=...)``

支持由 ``TaskEngine`` 注入带传输闸的 ``move_fn`` / ``prefetch_fn``，
保证批量下线迁移不会绕过进程级前缀传输闸与段容量准入。
"""

from __future__ import annotations

import asyncio
import enum
import time
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass

from kvcm.flows.move import MoveError, MoveFlow, MoveResult
from kvcm.flows.prefetch import PrefetchError, PrefetchFlow
from kvcm.ops.base import KvOps, QueryError, UnsupportedCapabilityError
from kvcm.ops.types import InstanceId, IntentInputError, Prefix

# (prefix, target, source, *, poll_s, timeout_s) -> MoveResult | None
MoveFn = Callable[..., Awaitable[MoveResult | None]]
# (prefix, target, *, poll_s, timeout_s) -> None
PrefetchFn = Callable[..., Awaitable[None]]
TargetSelector = InstanceId | Callable[[Prefix], InstanceId]


class DrainMode(enum.Enum):
    """下线迁移方式。"""

    MOVE = "move"  # 默认：搬迁并释放源副本
    COPY = "copy"  # 保留源副本，适合后续由卸载统一清理


@dataclass(frozen=True)
class DrainResult:
    """下线迁移结果。"""

    source: InstanceId
    mode: DrainMode
    migrated: tuple[tuple[Prefix, InstanceId], ...] = ()
    failed: tuple[tuple[Prefix, str], ...] = ()
    drained: bool = True


class DrainError(RuntimeError):
    """下线迁移未全部完成；``result`` 携带逐前缀明细。"""

    def __init__(
        self, message: str, *, result: DrainResult | None = None
    ) -> None:
        super().__init__(message)
        self.result = result


class DrainFlow:
    """计划下线迁移流程。无状态，经 MoveFlow / PrefetchFlow 编排。"""

    def __init__(
        self,
        ops: KvOps,
        *,
        move_fn: MoveFn | None = None,
        prefetch_fn: PrefetchFn | None = None,
    ) -> None:
        self._ops = ops
        self._move_flow = MoveFlow(ops)
        self._prefetch_flow = PrefetchFlow(ops)
        self._move_fn = move_fn
        self._prefetch_fn = prefetch_fn

    async def run(
        self,
        source: InstanceId,
        prefixes: Sequence[Prefix],
        target: TargetSelector,
        *,
        mode: DrainMode = DrainMode.MOVE,
        grace_period_s: float = 0.0,
        fail_fast: bool = False,
        poll_s: float = 0.5,
        timeout_s: float = 120.0,
    ) -> DrainResult:
        """把 ``source`` 上的一批前缀迁往目标实例，并在完成后等待宽限期。"""
        if poll_s < 0:
            raise ValueError("poll_s must be non-negative")
        if timeout_s < 0:
            raise ValueError("timeout_s must be non-negative")
        if grace_period_s < 0:
            raise ValueError("grace_period_s must be non-negative")

        items = tuple(prefixes)
        deadline = time.monotonic() + timeout_s
        migrated: list[tuple[Prefix, InstanceId]] = []
        failed: list[tuple[Prefix, str]] = []

        for prefix in items:
            dest = target(prefix) if callable(target) else target
            if dest == source:
                raise IntentInputError(
                    f"drain target must differ from source (instance={source})"
                )
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                failed.append((prefix, f"drain timeout after {timeout_s}s"))
                if fail_fast:
                    break
                continue
            try:
                if mode is DrainMode.MOVE:
                    if self._move_fn is not None:
                        await self._move_fn(
                            prefix,
                            dest,
                            source,
                            poll_s=poll_s,
                            timeout_s=remaining,
                        )
                    else:
                        await self._move_flow.run(
                            prefix,
                            dest,
                            source,
                            poll_s=poll_s,
                            timeout_s=remaining,
                        )
                elif mode is DrainMode.COPY:
                    if self._prefetch_fn is not None:
                        await self._prefetch_fn(
                            prefix, dest, poll_s=poll_s, timeout_s=remaining
                        )
                    else:
                        await self._prefetch_flow.run(
                            prefix, dest, poll_s=poll_s, timeout_s=remaining
                        )
                else:
                    raise ValueError(f"unknown drain mode: {mode!r}")
                migrated.append((prefix, dest))
            except (
                MoveError,
                PrefetchError,
                QueryError,
                IntentInputError,
                UnsupportedCapabilityError,
            ) as e:
                failed.append((prefix, f"{type(e).__name__}: {e}"))
                if fail_fast:
                    break

        if failed:
            res = DrainResult(
                source=source,
                mode=mode,
                migrated=tuple(migrated),
                failed=tuple(failed),
                drained=False,
            )
            sample = "; ".join(f"{p.model_id}:{msg}" for p, msg in failed[:3])
            raise DrainError(
                f"drain({source}) failed for {len(failed)}/{len(items)} "
                f"prefix(es): {sample}",
                result=res,
            )

        if grace_period_s > 0:
            remaining = deadline - time.monotonic()
            if remaining < grace_period_s:
                if remaining > 0:
                    await asyncio.sleep(remaining)
                res = DrainResult(
                    source=source,
                    mode=mode,
                    migrated=tuple(migrated),
                    failed=(),
                    drained=False,
                )
                raise DrainError(
                    f"drain({source}) timeout during grace period "
                    f"({grace_period_s}s) after {timeout_s}s",
                    result=res,
                )
            await asyncio.sleep(grace_period_s)

        return DrainResult(
            source=source,
            mode=mode,
            migrated=tuple(migrated),
            failed=(),
            drained=True,
        )
