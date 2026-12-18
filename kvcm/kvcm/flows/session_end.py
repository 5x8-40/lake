"""SessionEndFlow：会话结束编排（D1 §6 / D2 §1）。

默认策略（D2 §1 复合流程表）：会话结束 → 降层（``ReleaseLevel.DEMOTE``），
让前缀 KV 留 SSD 等待会话回来；也支持按策略指定 ``SOFT``（仅停保活）或
``REMOVE``（确认不再回来直接清池）。

可选 ``fallback_to_soft=True``：当 ``DEMOTE`` 因写回模式池不满失败时，显式
退回 ``SOFT``（仅停保活，让池按冷热自然淘汰）并记入 ``soft_fallback``；
默认 ``False`` 不静默吞错。

本流程只调 L2 ``ReleaseFlow`` / L3 ``KvOps``，不直接持有 Ledger（遵守 L2
不碰 L5 原则）；若调用方需在会话结束后清理会话绑定，可传可选回调
``on_complete``。
"""

from __future__ import annotations

import time
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass

from kvcm.flows.release import ReleaseError, ReleaseFlow, ReleaseLevel
from kvcm.ops.base import KvOps, QueryError, UnsupportedCapabilityError
from kvcm.ops.types import IntentInputError, Prefix


@dataclass(frozen=True)
class SessionEndResult:
    """会话结束批量释放结果（无 READY）。"""

    level: ReleaseLevel
    succeeded: tuple[Prefix, ...] = ()
    soft_fallback: tuple[Prefix, ...] = ()
    failed: tuple[tuple[Prefix, str], ...] = ()

    @property
    def ok(self) -> bool:
        return not self.failed


class SessionEndError(RuntimeError):
    """会话结束编排存在失败前缀；``result`` 带逐前缀明细。"""

    def __init__(
        self, message: str, *, result: SessionEndResult | None = None
    ) -> None:
        super().__init__(message)
        self.result = result


class SessionEndFlow:
    """会话结束流程。无状态，经 ``ReleaseFlow`` 编排。"""

    def __init__(
        self,
        ops: KvOps,
        *,
        on_complete: Callable[[SessionEndResult], Awaitable[None] | None] | None = None,
    ) -> None:
        self._ops = ops
        self._release = ReleaseFlow(ops)
        self._on_complete = on_complete

    async def run(
        self,
        prefixes: Prefix | Sequence[Prefix],
        *,
        level: ReleaseLevel = ReleaseLevel.DEMOTE,
        force: bool = False,
        fallback_to_soft: bool = False,
        fail_fast: bool = False,
        poll_s: float = 0.5,
        timeout_s: float | None = None,
        wait_lease_s: float | None = None,
    ) -> SessionEndResult:
        """对会话关联的一条或多条前缀执行结束释放。

        ``timeout_s`` 是整批的总预算（跨前缀递减剩余预算）。
        """
        if poll_s <= 0:
            raise ValueError("poll_s must be positive")
        if timeout_s is not None and timeout_s < 0:
            raise ValueError("timeout_s must be non-negative")
        if wait_lease_s is not None and wait_lease_s < 0:
            raise ValueError("wait_lease_s must be non-negative")

        items: tuple[Prefix, ...] = (
            (prefixes,) if isinstance(prefixes, Prefix) else tuple(prefixes)
        )
        if not items:
            res = SessionEndResult(level=level)
            await self._notify(res)
            return res

        deadline = None if timeout_s is None else time.monotonic() + timeout_s
        succeeded: list[Prefix] = []
        soft_fallback: list[Prefix] = []
        failed: list[tuple[Prefix, str]] = []

        for prefix in items:
            rem = (
                None
                if deadline is None
                else max(0.0, deadline - time.monotonic())
            )
            if deadline is not None and rem is not None and rem <= 0 and wait_lease_s != 0:
                failed.append(
                    (prefix, f"session_end timeout after {timeout_s}s")
                )
                if fail_fast:
                    break
                continue
            try:
                await self._release.run(
                    prefix,
                    level=level,
                    force=force,
                    poll_s=poll_s,
                    timeout_s=rem,
                    wait_lease_s=wait_lease_s,
                )
                succeeded.append(prefix)
            except (
                ReleaseError,
                QueryError,
                IntentInputError,
                UnsupportedCapabilityError,
            ) as e:
                if (
                    level is ReleaseLevel.DEMOTE
                    and fallback_to_soft
                    and not isinstance(e, IntentInputError)
                ):
                    try:
                        await self._release.run(
                            prefix,
                            level=ReleaseLevel.SOFT,
                            poll_s=poll_s,
                            timeout_s=(
                                None
                                if deadline is None
                                else max(0.0, deadline - time.monotonic())
                            ),
                        )
                        soft_fallback.append(prefix)
                        continue
                    except Exception as soft_err:
                        failed.append(
                            (
                                prefix,
                                f"demote failed ({e}); soft fallback failed ({soft_err})",
                            )
                        )
                else:
                    failed.append((prefix, f"{type(e).__name__}: {e}"))
                if fail_fast:
                    break

        res = SessionEndResult(
            level=level,
            succeeded=tuple(succeeded),
            soft_fallback=tuple(soft_fallback),
            failed=tuple(failed),
        )
        await self._notify(res)
        if failed:
            sample = "; ".join(f"{p.model_id}:{msg}" for p, msg in failed[:3])
            raise SessionEndError(
                f"session_end failed for {len(failed)}/{len(items)} prefix(es): {sample}",
                result=res,
            )
        return res

    async def _notify(self, result: SessionEndResult) -> None:
        if self._on_complete is None:
            return
        maybe = self._on_complete(result)
        if maybe is not None:
            await maybe
